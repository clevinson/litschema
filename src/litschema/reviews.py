"""Human review: one ``curated.json`` per article (`specs/reviews/spec.md`).

The curated file holds what a person approved: values at leaf paths, and list
elements with a permanent ID linked to their position in each run. Review
state is never stored. It is derived by comparing the curated file with a run.

Callers work in run paths (``experiments[2].ph``). This module translates to
curated paths (``experiments[kfqzmbtx].ph``) and back, so a run-relative
"fields" map has one entry per decision as it applies to that run:

- ``{}``: the run's value equals the approved value (verified);
- ``{"override": {"op": "replace", "value": v}}``: the approved value differs;
- ``{"override": {"op": "remove"}}``: approved empty, or a removed element;
- ``{"override": {"op": "add", "value": v}}``: supplied by a person.
"""

from __future__ import annotations

import contextlib
import copy
import hashlib
import json
import logging
import re
import secrets
from dataclasses import dataclass, field

from .articles import ArticleFiles
from .review_paths import (
    InvalidReviewPathError,
    canonical_review_path,
    format_path,
    is_ancestor,
    leaf_paths,
    nearest_stored_ancestor,
    parse_path,
    path_resolves,
    resolve,
)
from .runs import RunFiles

logger = logging.getLogger(__name__)

CURATED_VERSION = 1
OVERRIDE_OPS = ("replace", "remove", "add")

VERIFIED = "verified"
OVERRIDDEN = "overridden"
UNREVIEWED = "unreviewed"

_ID_LETTERS = "abcdefghijklmnopqrstuvwxyz"
_ID_LENGTH = 8
_CURATED_SEGMENT = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)|\[([a-z]{8})\]")
_VALUE_KEYS = {"value", "source", "note", "reviewer"}
_ELEMENT_KEYS = {"origins", "removed", "value", "order", "note", "reviewer"}


class ReviewCorruptError(Exception):
    """curated.json is unreadable, malformed, or breaks an invariant.

    Corrupt is never treated as empty: reads surface it and writes refuse.
    """


class ReviewContractError(Exception):
    """A proposed decision violates the review contract."""


class Eid(str):
    """An element ID segment of a curated path."""


@dataclass
class Curated:
    elements: dict[str, dict] = field(default_factory=dict)
    values: dict[str, dict] = field(default_factory=dict)

    def __bool__(self) -> bool:
        return bool(self.elements or self.values)


# ── curated paths and element IDs ────────────────────────────────────────────


def element_id(run_id: str, run_path: str) -> str:
    """The ID of an element first approved at ``run_path`` in ``run_id``.

    Derived from a hash so separate clones mint the same ID.
    """
    number = int.from_bytes(hashlib.sha256(f"{run_id}\n{run_path}".encode()).digest()[:8], "big")
    letters = []
    for _ in range(_ID_LENGTH):
        number, digit = divmod(number, len(_ID_LETTERS))
        letters.append(_ID_LETTERS[digit])
    return "".join(letters)


def _random_id() -> str:
    return "".join(secrets.choice(_ID_LETTERS) for _ in range(_ID_LENGTH))


def parse_curated_path(path: str) -> tuple[str | Eid, ...]:
    """Split a curated path into property names and element IDs."""
    parts: list[str | Eid] = []
    position = 0
    expect_property = True
    while position < len(path):
        if path[position] == ".":
            if expect_property:
                raise InvalidReviewPathError(f"malformed curated path: {path!r}")
            position += 1
            expect_property = True
            continue
        match = _CURATED_SEGMENT.match(path, position)
        if match is None:
            raise InvalidReviewPathError(f"malformed curated path: {path!r}")
        name, ident = match.group(1), match.group(2)
        if name is not None:
            if not expect_property:
                raise InvalidReviewPathError(f"malformed curated path: {path!r}")
            parts.append(name)
        else:
            if expect_property:
                raise InvalidReviewPathError(f"malformed curated path: {path!r}")
            parts.append(Eid(ident))
        expect_property = False
        position = match.end()
    if expect_property or not parts:
        raise InvalidReviewPathError(f"malformed curated path: {path!r}")
    return tuple(parts)


def _element_ancestors(path: str) -> list[str]:
    """Curated paths of the elements enclosing ``path``, outermost first."""
    found = [path[: match.end()] for match in re.finditer(r"\[[a-z]{8}\]", path)]
    return [ancestor for ancestor in found if ancestor != path]


def _at_or_below(path: str, base: str) -> bool:
    return path == base or path.startswith(base + ".") or path.startswith(base + "[")


def _list_of(element_path: str) -> str:
    return element_path[: element_path.rindex("[")]


def _same(a, b) -> bool:
    """Value equality that keeps booleans apart from numbers."""
    if isinstance(a, bool) != isinstance(b, bool):
        return False
    return a == b


# ── storage ──────────────────────────────────────────────────────────────────


def curated_path(article: ArticleFiles):
    return article.article_dir / "curated.json"


def read_curated(article: ArticleFiles) -> Curated:
    """The article's curated file, or an empty one when absent."""
    path = curated_path(article)
    if not path.is_file():
        return Curated()
    try:
        data = json.loads(path.read_bytes())
    except ValueError as exc:
        raise ReviewCorruptError(f"{path} is unreadable — fix or remove it by hand") from exc
    if not isinstance(data, dict) or data.get("version") != CURATED_VERSION:
        raise ReviewCorruptError(f"{path} is not a version {CURATED_VERSION} curated file")
    elements, values = data.get("elements", {}), data.get("values", {})
    if not isinstance(elements, dict) or not isinstance(values, dict):
        raise ReviewCorruptError(f"{path} has no usable elements and values maps")
    curated = Curated(elements, values)
    problems = structural_problems(curated)
    if problems:
        raise ReviewCorruptError(f"{path}: {problems[0]}")
    return curated


def write_curated(article: ArticleFiles, curated: Curated) -> None:
    """Atomically replace curated.json, removing it when no entries remain."""
    _prune(curated)
    path = curated_path(article)
    if not curated:
        with contextlib.suppress(FileNotFoundError):
            path.unlink()
        return
    payload = {
        "version": CURATED_VERSION,
        "elements": {k: curated.elements[k] for k in sorted(curated.elements)},
        "values": {k: curated.values[k] for k in sorted(curated.values)},
    }
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n")
    tmp.replace(path)


def _prune(curated: Curated) -> None:
    """Drop element entries that record nothing and enclose nothing."""
    for key in sorted(curated.elements, key=len, reverse=True):
        entry = curated.elements[key]
        if entry.get("removed") or "value" in entry:
            continue
        used = any(_at_or_below(p, key) for p in curated.values) or any(
            p != key and _at_or_below(p, key) for p in curated.elements
        )
        if not used:
            del curated.elements[key]


def structural_problems(curated: Curated) -> list[str]:
    """Every broken invariant that can be seen without reading a run."""
    problems: list[str] = []
    positions: dict[tuple[str, str], str] = {}

    for key, entry in curated.elements.items():
        try:
            parts = parse_curated_path(key)
        except InvalidReviewPathError as exc:
            problems.append(str(exc))
            continue
        if not isinstance(parts[-1], Eid):
            problems.append(f"element entry {key!r} does not end in an element ID")
            continue
        if not isinstance(entry, dict) or set(entry) - _ELEMENT_KEYS:
            problems.append(f"element entry {key!r} has unknown keys")
            continue
        problems.extend(_reviewer_problems(key, entry))
        origins = entry.get("origins", [])
        if "value" in entry:
            if origins or entry.get("removed") or not isinstance(entry.get("order"), int):
                problems.append(f"added element {key!r} needs a value and an order only")
            continue
        if entry.get("removed") not in (None, True):
            problems.append(f"element {key!r} has an invalid removed flag")
        if not isinstance(origins, list) or not origins:
            problems.append(f"element {key!r} has no origins and no value")
            continue
        runs_seen: set[str] = set()
        for origin in origins:
            if (
                not isinstance(origin, dict)
                or set(origin) != {"run", "path"}
                or not isinstance(origin["run"], str)
                or not isinstance(origin["path"], str)
            ):
                problems.append(f"element {key!r} has a malformed origin")
                continue
            try:
                origin_parts = parse_path(origin["path"])
            except InvalidReviewPathError:
                origin_parts = ()
            if not origin_parts or not isinstance(origin_parts[-1], int):
                problems.append(f"element {key!r} has an origin that names no list element")
            if origin["run"] in runs_seen:
                problems.append(f"element {key!r} has two origins in run {origin['run']}")
            runs_seen.add(origin["run"])
            position = (origin["run"], origin["path"])
            if position in positions:
                problems.append(
                    f"elements {positions[position]!r} and {key!r} both claim "
                    f"{origin['path']} in run {origin['run']}"
                )
            positions[position] = key

    for key, entry in curated.values.items():
        try:
            parse_curated_path(key)
        except InvalidReviewPathError as exc:
            problems.append(str(exc))
            continue
        if not isinstance(entry, dict) or set(entry) - _VALUE_KEYS or "value" not in entry:
            problems.append(f"value entry {key!r} needs a value and no unknown keys")
            continue
        problems.extend(_reviewer_problems(key, entry))
        if "source" in entry and not isinstance(entry["source"], str):
            problems.append(f"value entry {key!r} has an invalid source")

    for key in [*curated.elements, *curated.values]:
        for ancestor in _element_ancestors(key):
            enclosing = curated.elements.get(ancestor)
            if enclosing is None:
                problems.append(f"{key!r} sits in element {ancestor!r}, which has no entry")
            elif enclosing.get("removed"):
                problems.append(f"{key!r} sits beneath the removed element {ancestor!r}")
            elif "value" in enclosing:
                problems.append(f"{key!r} sits beneath the added element {ancestor!r}")
    for key in curated.values:
        for other in curated.values:
            if other != key and _at_or_below(key, other):
                problems.append(f"value entry {key!r} sits beneath the value entry {other!r}")
        if key in curated.elements and curated.elements[key].get("removed"):
            problems.append(f"value entry {key!r} names a removed element")
    return problems


def _reviewer_problems(key: str, entry: dict) -> list[str]:
    reviewer = entry.get("reviewer")
    if reviewer is not None and (not isinstance(reviewer, str) or not reviewer.strip()):
        return [f"entry {key!r} has an empty reviewer"]
    note = entry.get("note")
    if note is not None and not isinstance(note, str):
        return [f"entry {key!r} has a note that is not text"]
    return []


# ── one run seen through the curated file ────────────────────────────────────


class _View:
    """Translates between a run's positional paths and curated paths."""

    def __init__(self, curated: Curated, run_id: str, extraction) -> None:
        self.curated = curated
        self.run_id = run_id
        self.extraction = extraction
        self.linked: dict[str, str] = {}
        self.added: dict[str, list[str]] = {}
        for key, entry in curated.elements.items():
            for origin in entry.get("origins", ()):
                if origin["run"] == run_id:
                    self.linked[origin["path"]] = key
            if "value" in entry:
                self.added.setdefault(_list_of(key), []).append(key)
        for keys in self.added.values():
            keys.sort(key=lambda k: (curated.elements[k]["order"], k))

    def _raw_length(self, run_list_path: str) -> int | None:
        try:
            node = resolve(self.extraction, run_list_path)
        except (KeyError, InvalidReviewPathError):
            return None
        return len(node) if isinstance(node, list) else None

    def to_curated(self, parts: tuple, mint: list | None = None) -> str | None:
        """The curated path for a run path, or None when nothing links it.

        With ``mint``, an unlinked element that exists in the run gets its ID,
        and ``(curated path, run path)`` is appended for the caller to store.
        """
        current = ""
        for position, part in enumerate(parts):
            if not isinstance(part, int):
                current = f"{current}.{part}" if current else part
                continue
            run_key = format_path(parts[: position + 1])
            hit = self.linked.get(run_key)
            if hit is None:
                length = self._raw_length(format_path(parts[:position]))
                added = self.added.get(current, [])
                if length is not None and 0 <= part - length < len(added):
                    hit = added[part - length]
            if hit is None:
                if mint is None or not path_resolves(self.extraction, run_key):
                    return None
                hit = f"{current}[{element_id(self.run_id, run_key)}]"
                mint.append((hit, run_key))
                self.linked[run_key] = hit
            current = hit
        return current

    def to_run(self, key: str) -> str | None:
        """The run path for a curated path, or None when the run has no link."""
        current = ""
        run = ""
        for part in parse_curated_path(key):
            if not isinstance(part, Eid):
                current = f"{current}.{part}" if current else part
                run = f"{run}.{part}" if run else part
                continue
            list_run = run
            current = f"{current}[{part}]"
            entry = self.curated.elements.get(current)
            if entry is None:
                return None
            if "value" in entry:
                length = self._raw_length(list_run)
                if length is None:
                    return None
                run = f"{list_run}[{length + self.added[_list_of(current)].index(current)}]"
                continue
            origin = next((o for o in entry["origins"] if o["run"] == self.run_id), None)
            if origin is None:
                return None
            run = origin["path"]
        return run

    def fields(self) -> dict[str, dict]:
        out: dict[str, dict] = {}
        for key, entry in self.curated.elements.items():
            run_path = self.to_run(key)
            if run_path is None:
                continue
            if entry.get("removed"):
                out[run_path] = {"override": {"op": "remove"}, **_meta(entry)}
            elif "value" in entry:
                out[run_path] = {
                    "override": {"op": "add", "value": entry["value"]},
                    **_meta(entry),
                }
        for key, entry in self.curated.values.items():
            run_path = self.to_run(key)
            if run_path is None:
                continue
            value = entry["value"]
            try:
                raw = resolve(self.extraction, run_path)
            except KeyError:
                if value is not None:
                    out[run_path] = {"override": {"op": "add", "value": value}, **_meta(entry)}
                continue
            if isinstance(raw, dict | list):
                continue
            if _same(raw, value):
                out[run_path] = _meta(entry)
            elif value is None:
                out[run_path] = {"override": {"op": "remove"}, **_meta(entry)}
            else:
                out[run_path] = {"override": {"op": "replace", "value": value}, **_meta(entry)}
        return {key: out[key] for key in sorted(out)}

    def unlinked(self) -> list[str]:
        """Approved elements from other runs with no origin in this one."""
        found = []
        for key, entry in self.curated.elements.items():
            origins = entry.get("origins")
            if not origins or entry.get("removed"):
                continue
            if any(o["run"] == self.run_id for o in origins):
                continue
            ancestors = _element_ancestors(key)
            if ancestors and self.to_run(ancestors[-1]) is None:
                continue  # its enclosing element is the unlinked one
            found.append(key)
        return sorted(found)


def _meta(entry: dict) -> dict:
    return {k: entry[k] for k in ("note", "reviewer") if entry.get(k)}


def _load(run: RunFiles) -> tuple[Curated, _View]:
    curated = read_curated(run.article)
    try:
        extraction = json.loads(run.extraction.read_text())
    except (OSError, ValueError):
        extraction = {}
    return curated, _View(curated, run.run_id, extraction)


def read_reviews(run: RunFiles) -> dict[str, dict]:
    """The curated decisions as they apply to this run, keyed by run path."""
    _, view = _load(run)
    return view.fields()


def unlinked_elements(run: RunFiles) -> list[str]:
    _, view = _load(run)
    return view.unlinked()


# ── derived state ────────────────────────────────────────────────────────────


def controlling_entry(path: str, fields: dict[str, dict]) -> tuple[str | None, dict | None]:
    """The entry governing ``path``: the exact one, else a removed or added
    element that encloses it."""
    if path in fields:
        return path, fields[path]
    ancestor = nearest_stored_ancestor(path, fields)
    if ancestor is None:
        return None, None
    return ancestor, fields[ancestor]


def effective_state(path: str, fields: dict[str, dict]) -> str:
    """verified / overridden / unreviewed for ``path``."""
    _, entry = controlling_entry(path, fields)
    if entry is None:
        return UNREVIEWED
    return OVERRIDDEN if entry.get("override") else VERIFIED


# ── writes ───────────────────────────────────────────────────────────────────


def _validate_entry_shape(key: str, entry: dict) -> None:
    unknown = set(entry) - {"override", "note", "reviewer"}
    if unknown:
        raise ReviewContractError(f"entry at {key!r} has unknown keys {sorted(unknown)}")
    reviewer = entry.get("reviewer")
    if reviewer is not None and (not isinstance(reviewer, str) or not reviewer.strip()):
        raise ReviewContractError(f"entry at {key!r} has an empty reviewer")
    override = entry.get("override")
    if override is None:
        return
    if not isinstance(override, dict) or override.get("op") not in OVERRIDE_OPS:
        raise ReviewContractError(f"entry at {key!r} has an invalid override")
    if override["op"] == "remove":
        if "value" in override:
            raise ReviewContractError(f"remove override at {key!r} carries a value")
    elif "value" not in override or override["value"] is None:
        raise ReviewContractError(f"{override['op']} override at {key!r} needs a non-null value")


def _typed_entry(entry: dict, key: str, schema) -> dict:
    """Coerce a replace/add value to its slot's type, then validate it.

    A browser submits every edit as a string, and other clients can send any
    JSON, so both steps run on every value.
    """
    override = entry.get("override")
    if schema is None or not override or override.get("op") == "remove":
        return entry
    from .schema_resolution import check_value_against_slot, coerce_to_slot, slot_for_path

    parts = parse_path(key)
    slot = slot_for_path(schema.view, schema.root_class, parts)
    try:
        coerced = coerce_to_slot(schema.view, slot, override["value"])
        check_value_against_slot(schema.view, schema.root_class, parts, coerced)
    except ValueError as exc:
        raise ReviewContractError(f"{key}: {exc}") from None
    if coerced is override["value"]:
        return entry
    return {**entry, "override": {**override, "value": coerced}}


def _is_identifier(schema, parts: tuple) -> bool:
    if schema is None:
        return False
    from .schema_resolution import slot_for_path

    slot = slot_for_path(schema.view, schema.root_class, parts)
    return slot is not None and bool(getattr(slot, "identifier", False))


def _blocked_by(view: _View, parts: tuple) -> str | None:
    """A removed or added element enclosing the run path, if any."""
    for position, part in enumerate(parts[:-1]):
        if not isinstance(part, int):
            continue
        key = view.to_curated(parts[: position + 1])
        entry = view.curated.elements.get(key) if key else None
        if entry and (entry.get("removed") or "value" in entry):
            return format_path(parts[: position + 1])
    return None


def _store_minted(curated: Curated, run_id: str, minted: list) -> None:
    for key, run_path in minted:
        entry = curated.elements.setdefault(key, {"origins": []})
        entry["origins"].append({"run": run_id, "path": run_path})


def _drop_below(curated: Curated, key: str, *, keep_self: bool = False) -> None:
    for path in [p for p in curated.values if _at_or_below(p, key)]:
        del curated.values[path]
    for path in [p for p in curated.elements if _at_or_below(p, key)]:
        if keep_self and path == key:
            continue
        del curated.elements[path]


def upsert_review(
    run: RunFiles,
    path: str,
    entry: dict,
    *,
    schema: object | None = None,
) -> dict[str, dict]:
    """Record one decision made against ``run`` and return its fields map.

    No override accepts the run's value; on a container it accepts every leaf
    beneath that has no decision yet. ``replace`` corrects a leaf, ``remove``
    clears a value or removes a list element, and ``add`` supplies a list
    element or a property the run lacks.
    """
    key = canonical_review_path(path)
    parts = parse_path(key)
    _validate_entry_shape(key, entry)
    entry = _typed_entry(entry, key, schema)
    curated, view = _load(run)
    override = entry.get("override")
    op = override["op"] if override else None
    meta = _meta(entry)

    blocked = _blocked_by(view, parts)
    if blocked is not None:
        raise ReviewContractError(
            f"{blocked} was removed or added whole, so {key} cannot be reviewed separately"
        )

    resolves = path_resolves(view.extraction, key)
    target = view.to_curated(parts)
    added_element = bool(target) and "value" in curated.elements.get(target, {})

    if op == "add":
        if resolves:
            raise ReviewContractError(f"{key} already exists in this run — use replace, not add")
        _record_add(curated, view, parts, key, override["value"], meta)
    elif added_element:
        if op != "replace":
            raise ReviewContractError(f"{key} was added by a person — edit it or clear it")
        curated.elements[target]["value"] = override["value"]
        curated.elements[target].update(meta)
    elif not resolves:
        raise ReviewContractError(f"{key} does not resolve against this run's extraction")
    else:
        node = resolve(view.extraction, key)
        minted: list = []
        target = view.to_curated(parts, minted)
        _store_minted(curated, run.run_id, minted)
        if op is None:
            _accept(curated, view, run.run_id, key, node, meta)
        elif op == "replace":
            if isinstance(node, dict | list):
                raise ReviewContractError(f"{key} is a container — correct its values one at a time")
            curated.values[target] = {"value": override["value"], "source": run.run_id, **meta}
        else:
            if _is_identifier(schema, parts):
                raise ReviewContractError(f"{key} is an identifier and cannot be emptied")
            _remove(curated, view, run.run_id, key, node, meta)

    problems = structural_problems(curated)
    if problems:
        raise ReviewContractError(problems[0])
    write_curated(run.article, curated)
    return read_reviews(run)


def _accept(curated: Curated, view: _View, run_id: str, key: str, node, meta: dict) -> None:
    if not isinstance(node, dict | list):
        target = view.to_curated(parse_path(key))
        curated.values[target] = {"value": node, "source": run_id, **meta}
        return
    if meta.get("note"):
        raise ReviewContractError(f"{key} is a container — put the note on one of its values")
    reviewer = {k: v for k, v in meta.items() if k == "reviewer"}
    for leaf in leaf_paths(view.extraction, key):
        minted: list = []
        leaf_parts = parse_path(leaf)
        if _blocked_by(view, leaf_parts) is not None:
            continue
        target = view.to_curated(leaf_parts, minted)
        if curated.elements.get(target, {}).get("removed") or target in curated.values:
            continue
        _store_minted(curated, run_id, minted)
        curated.values[target] = {
            "value": resolve(view.extraction, leaf),
            "source": run_id,
            **reviewer,
        }


def _remove(curated: Curated, view: _View, run_id: str, key: str, node, meta: dict) -> None:
    parts = parse_path(key)
    minted: list = []
    target = view.to_curated(parts, minted)
    _store_minted(curated, run_id, minted)
    if isinstance(parts[-1], int):
        _drop_below(curated, target, keep_self=True)
        curated.elements[target] = {
            "origins": curated.elements[target]["origins"],
            "removed": True,
            **meta,
        }
    elif isinstance(node, dict):
        for child in node:
            _remove(curated, view, run_id, f"{key}.{child}", node[child], meta)
    elif isinstance(node, list):
        for index, item in enumerate(node):
            _remove(curated, view, run_id, f"{key}[{index}]", item, meta)
    else:
        curated.values[target] = {"value": None, "source": run_id, **meta}


def _record_add(curated: Curated, view: _View, parts: tuple, key: str, value, meta: dict) -> None:
    parent_parts, last = parts[:-1], parts[-1]
    parent_key = format_path(parent_parts) if parent_parts else None
    try:
        parent = view.extraction if parent_key is None else resolve(view.extraction, parent_key)
    except KeyError:
        raise ReviewContractError(f"the parent of {key} does not resolve") from None
    minted: list = []
    parent_target = view.to_curated(parent_parts, minted) if parent_parts else ""
    if not isinstance(last, int):
        if not isinstance(parent, dict):
            raise ReviewContractError(f"the parent of {key} is not an object")
        _store_minted(curated, view.run_id, minted)
        target = f"{parent_target}.{last}" if parent_target else last
        curated.values[target] = {"value": value, **meta}
        return
    if not isinstance(parent, list):
        raise ReviewContractError(f"{key} indexes something that is not an array")
    existing = view.added.get(parent_target, [])
    offset = last - len(parent)
    if 0 <= offset < len(existing):
        curated.elements[existing[offset]].update({"value": value, **meta})
        return
    if offset != len(existing):
        raise ReviewContractError(
            f"{key} must append one past the end of the array "
            f"(index {len(parent) + len(existing)})"
        )
    _store_minted(curated, view.run_id, minted)
    order = max((curated.elements[k]["order"] for k in existing), default=-1) + 1
    target = f"{parent_target}[{_random_id()}]"
    curated.elements[target] = {"value": value, "order": order, **meta}


def unreview_subtree(run: RunFiles, path: str, *, discard_note: bool = False) -> dict[str, dict]:
    """Delete every decision at and below ``path`` as this run addresses it.

    A note on an entry below ``path`` is deleted only with ``discard_note``.
    """
    key = canonical_review_path(path)
    parts = parse_path(key)
    curated, view = _load(run)

    blocked = _blocked_by(view, parts)
    if blocked is not None:
        raise ReviewContractError(
            f"{blocked} was removed or added whole; clear it before unreviewing {key}"
        )
    target = view.to_curated(parts)
    if target is None:
        # Nothing links this path; its elements were never reviewed.
        doomed_values: list[str] = []
        doomed_elements: list[str] = []
    else:
        doomed_values = [p for p in curated.values if _at_or_below(p, target)]
        doomed_elements = [
            p
            for p in curated.elements
            if _at_or_below(p, target)
            and (curated.elements[p].get("removed") or "value" in curated.elements[p])
        ]
    if not discard_note:
        noted = [
            p
            for p in (*doomed_values, *doomed_elements)
            if p != target and (curated.values.get(p) or curated.elements.get(p, {})).get("note")
        ]
        if noted:
            raise ReviewContractError(
                f"{len(noted)} note(s) below {key} would be discarded — confirm explicitly"
            )
    for doomed in doomed_values:
        del curated.values[doomed]
    for doomed in doomed_elements:
        entry = curated.elements[doomed]
        if "value" in entry:
            del curated.elements[doomed]
        else:
            curated.elements[doomed] = {"origins": entry["origins"]}
    write_curated(run.article, curated)
    return read_reviews(run)


def backfill_reviewer(article: ArticleFiles, reviewer: str) -> int:
    """Attribute every entry that has no reviewer. Returns how many changed."""
    curated = read_curated(article)
    changed = 0
    for entry in curated.values.values():
        if not entry.get("reviewer"):
            entry["reviewer"] = reviewer
            changed += 1
    for entry in curated.elements.values():
        if (entry.get("removed") or "value" in entry) and not entry.get("reviewer"):
            entry["reviewer"] = reviewer
            changed += 1
    if changed:
        write_curated(article, curated)
    return changed


def decision_entries(curated: Curated) -> list[dict]:
    """Every entry that records a decision: values, removals and additions."""
    return [
        *curated.values.values(),
        *(e for e in curated.elements.values() if e.get("removed") or "value" in e),
    ]


# ── read helpers for consumers ───────────────────────────────────────────────


def effective_extraction(
    run: RunFiles,
    fields: dict[str, dict] | None = None,
    *,
    unfit: set[str] | None = None,
    include_unlinked: bool = False,
) -> dict:
    """The run's extraction with the curated file applied.

    Approved values replace the run's, approved-empty values and removed
    elements are dropped, and added elements and values are appended.
    ``unfit`` names curated paths to ignore because they no longer fit the
    schema. ``fields`` is accepted for callers that already hold the map.
    """
    curated, view = _load(run)
    skip = unfit or set()
    values = {k: v for k, v in curated.values.items() if k not in skip}
    unlinked = view.unlinked() if include_unlinked else []

    def build(node, run_path: str, current: str | None):
        if current is None:
            return copy.deepcopy(node)
        if isinstance(node, dict):
            out = {}
            for name, child in node.items():
                child_key = f"{current}.{name}" if current else name
                entry = values.get(child_key)
                if entry is not None and not isinstance(child, dict | list):
                    if entry["value"] is not None:
                        out[name] = copy.deepcopy(entry["value"])
                    continue
                out[name] = build(child, f"{run_path}.{name}" if run_path else name, child_key)
            prefix = f"{current}." if current else ""
            for key, entry in values.items():
                rest = key[len(prefix) :]
                if not key.startswith(prefix) or "[" in rest or "." in rest:
                    continue
                if rest not in node and entry["value"] is not None:
                    out[rest] = copy.deepcopy(entry["value"])
            return out
        if isinstance(node, list):
            out = []
            for index, item in enumerate(node):
                item_run = f"{run_path}[{index}]"
                item_key = view.linked.get(item_run)
                element = curated.elements.get(item_key) if item_key else None
                if element is not None and element.get("removed") and item_key not in skip:
                    continue
                if not isinstance(item, dict | list):
                    entry = values.get(item_key) if item_key else None
                    if entry is None:
                        out.append(item)
                    elif entry["value"] is not None:
                        out.append(copy.deepcopy(entry["value"]))
                    continue
                out.append(build(item, item_run, item_key))
            for key in view.added.get(current, []):
                if key not in skip:
                    out.append(copy.deepcopy(curated.elements[key]["value"]))
            for key in unlinked:
                if _list_of(key) == current:
                    out.append(_assemble(values, curated.elements, key))
            return out
        return node

    return build(view.extraction, "", "")


def _assemble(values: dict[str, dict], elements: dict[str, dict], key: str):
    """The approved content of one element, from its entries alone."""
    if key in values:
        return copy.deepcopy(values[key]["value"])
    out: dict = {}
    lists: dict[str, list[str]] = {}
    for path, entry in values.items():
        if not path.startswith(key + "."):
            continue
        rest = path[len(key) + 1 :]
        if "[" in rest:
            continue
        if "." not in rest and entry["value"] is not None:
            out[rest] = copy.deepcopy(entry["value"])
    for path, entry in elements.items():
        if entry.get("removed") or not path.startswith(key + "."):
            continue
        rest = path[len(key) + 1 :]
        if rest.count("[") == 1 and rest.endswith("]") and "." not in rest:
            lists.setdefault(rest[: rest.index("[")], []).append(path)
    for name, members in lists.items():
        out[name] = [
            copy.deepcopy(elements[m]["value"]) if "value" in elements[m]
            else _assemble(values, elements, m)
            for m in sorted(members)
        ]
    return out


def _added_leaf_paths(path: str, value) -> list[str]:
    """The leaf paths an ``add`` contributes beneath its target path."""
    if not isinstance(value, dict | list):
        return [path]
    parts = parse_path(path)
    if isinstance(value, list):
        out: list[str] = []
        for index, item in enumerate(value):
            out.extend(_added_leaf_paths(format_path((*parts, index)), item))
        return out
    return [format_path((*parts, *parse_path(leaf))) for leaf in leaf_paths(value)]


def review_progress(
    run: RunFiles,
    fields: dict[str, dict] | None = None,
    *,
    exclude: set[str] | None = None,
) -> dict:
    """Counts over the run's leaves plus any leaves an ``add`` contributed.

    ``exclude`` drops paths from the denominator: the root record's
    identifier, which is the article's ID and not a value to review.
    """
    fields = read_reviews(run) if fields is None else fields
    extraction = json.loads(run.extraction.read_text())

    skip = exclude or set()
    paths = [p for p in leaf_paths(extraction) if p not in skip]
    for path, entry in fields.items():
        override = entry.get("override")
        if not override or override["op"] != "add":
            continue
        for added in _added_leaf_paths(path, override.get("value")):
            if added not in paths and added not in skip:
                paths.append(added)

    verified = overridden = 0
    for path in paths:
        state = effective_state(path, fields)
        if state == VERIFIED:
            verified += 1
        elif state == OVERRIDDEN:
            overridden += 1
    reviewed = verified + overridden
    total = len(paths)
    return {
        "n_fields": total,
        "n_verified": verified,
        "n_overridden": overridden,
        "n_reviewed": reviewed,
        "n_unreviewed": total - reviewed,
        "review_progress": (reviewed / total) if total else 1.0,
        "is_complete": total == reviewed,
    }


# ── schema fit and validation ────────────────────────────────────────────────


def unfit_entries(curated: Curated, schema) -> dict[str, str]:
    """Entries that no longer fit the schema, with the reason for each."""
    from .schema_resolution import check_value_against_slot, resolve_slot

    unfit: dict[str, str] = {}
    candidates = [(k, e["value"]) for k, e in curated.values.items()]
    candidates += [(k, e.get("value")) for k, e in curated.elements.items()]
    for key, value in candidates:
        parts = tuple(0 if isinstance(p, Eid) else p for p in parse_curated_path(key))
        resolution = resolve_slot(schema.view, schema.root_class, parts)
        if resolution.kind == "unknown":
            unfit[key] = f"{resolution.segment!r} is not a property of {resolution.owner_class}"
            continue
        if value is None:
            continue
        try:
            check_value_against_slot(schema.view, schema.root_class, parts, value)
        except ValueError as exc:
            unfit[key] = str(exc)
    return unfit


def validation_problems(article: ArticleFiles) -> list[str]:
    """Every broken invariant of the article's curated file, runs included."""
    from .runs import run_files

    try:
        curated = read_curated(article)
    except ReviewCorruptError as exc:
        return [str(exc)]
    problems: list[str] = []
    extractions: dict[str, object] = {}

    def extraction_of(run_id: str):
        if run_id not in extractions:
            path = run_files(article, run_id).extraction
            try:
                extractions[run_id] = json.loads(path.read_text())
            except (OSError, ValueError):
                extractions[run_id] = None
        return extractions[run_id]

    for key, entry in curated.values.items():
        source = entry.get("source")
        if source is not None and extraction_of(source) is None:
            problems.append(f"{key}: source names run {source}, which is not published")
    for key, entry in curated.elements.items():
        origins = entry.get("origins", [])
        for origin in origins:
            extraction = extraction_of(origin["run"])
            if extraction is None:
                problems.append(f"{key}: an origin names run {origin['run']}, which is not published")
            elif not path_resolves(extraction, origin["path"]):
                problems.append(
                    f"{key}: origin {origin['path']} does not exist in run {origin['run']}"
                )
        if origins:
            first = origins[0]
            expected = element_id(first["run"], first["path"])
            if not key.endswith(f"[{expected}]"):
                problems.append(f"{key}: the ID does not match its first origin (expected {expected})")
    return problems


__all__ = [
    "Curated",
    "ReviewContractError",
    "ReviewCorruptError",
    "backfill_reviewer",
    "controlling_entry",
    "curated_path",
    "decision_entries",
    "effective_extraction",
    "effective_state",
    "element_id",
    "is_ancestor",
    "read_curated",
    "read_reviews",
    "review_progress",
    "unfit_entries",
    "unlinked_elements",
    "unreview_subtree",
    "upsert_review",
    "validation_problems",
    "write_curated",
]
