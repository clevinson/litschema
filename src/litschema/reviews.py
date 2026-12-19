"""Review decisions against one base run, and the state worked out from them.

A fields map has one entry per decision, keyed by run path: ``{}`` means the
run's value was approved; ``override`` says it was replaced, removed or added.
The i-th added item of a list appears at index ``len(base list) + i``.
"""

from __future__ import annotations

import copy
import json
from collections.abc import Iterable
from dataclasses import dataclass

from .articles import ArticleFiles
from .curated import (
    Curated,
    ReviewCorruptError,
    curated_path,
    read_curated,
    structural_problems,
    validation_problems,
    write_curated,
)
from .review_paths import (
    canonical_review_path,
    format_path,
    leaf_paths,
    nearest_stored_ancestor,
    parse_path,
    path_resolves,
    resolve,
)
from .runs import RunFiles, is_error_run

OVERRIDE_OPS = ("replace", "remove", "add")

VERIFIED = "verified"
OVERRIDDEN = "overridden"
UNREVIEWED = "unreviewed"

Parts = tuple[str | int, ...]


#: What to tell someone whose reviewed run no longer matches the project.
REVIEW_KEEPS_RUN = "the review keeps this run; using a new run means undoing the review first."


class ReviewContractError(Exception):
    """A proposed decision violates the review contract."""


class NotBaseRunError(ReviewContractError):
    """The paper's review is based on a different run."""


#: No expected value was given.
UNSET: object = object()


class StaleItemError(ReviewContractError):
    """The added item the caller means is no longer at that position."""


# ── reading ──────────────────────────────────────────────────────────────────


@dataclass
class _Review:
    """The curated file with its base run's extraction."""

    curated: Curated
    data: dict

    def node(self, parts: Parts):
        return resolve(self.data, format_path(parts)) if parts else self.data

    def is_blank(self, path: str) -> bool:
        """Whether the run lacks the property or holds null there."""
        return not path_resolves(self.data, path) or resolve(self.data, path) is None

    def base_items(self, list_path: str) -> list:
        return [] if self.is_blank(list_path) else resolve(self.data, list_path)

    def has_added(self, list_path: str) -> bool:
        return any(entry["list"] == list_path for entry in self.curated.added)

    def added_paths(self) -> list[Parts]:
        """The run path of each added entry, in file order."""
        counts: dict[str, int] = {}
        found: list[Parts] = []
        for entry in self.curated.added:
            path = entry["list"]
            index = counts.get(path, len(self.base_items(path)))
            counts[path] = index + 1
            found.append((*parse_path(path), index))
        return found

    def enclosing_decision(self, parts: Parts) -> str | None:
        """The removed item or added record that ``parts`` lies beneath."""
        added = {format_path(p) for p in self.added_paths()}
        for end in range(1, len(parts)):
            path = format_path(parts[:end])
            if path in self.curated.removed or path in self.curated.values or path in added:
                return path
        return None

    def require_separate(self, parts: Parts) -> None:
        blocked = self.enclosing_decision(parts)
        if blocked is not None:
            raise ReviewContractError(
                f"{blocked} was removed, added or reviewed whole, so {format_path(parts)} cannot be "
                f"reviewed separately"
            )

    def drop_beneath(self, parts: Parts) -> None:
        """Delete every decision at or beneath ``parts``."""
        size = len(parts)
        added = self.added_paths()
        self.curated.added = [
            entry
            for entry, path in zip(self.curated.added, added, strict=True)
            if path[:size] != parts
        ]
        for entries in (self.curated.values, self.curated.removed):
            for path in [p for p in entries if parse_path(p)[:size] == parts]:
                del entries[path]


def _checked_curated(article: ArticleFiles) -> Curated:
    curated = read_curated(article)
    if curated.run is not None:
        problems = validation_problems(article)
        if problems:
            raise ReviewCorruptError(f"{curated_path(article)}: {problems[0]}")
    return curated


def _load(run: RunFiles) -> _Review | None:
    """The review based on ``run``, or None when there isn't one."""
    curated = _checked_curated(run.article)
    if curated.run != run.run_id:
        return None
    return _Review(curated, json.loads(run.extraction.read_text()))


def require_base_run(run: RunFiles) -> Curated:
    """The paper's curated file, refusing a run it isn't based on."""
    curated = _checked_curated(run.article)
    if curated.run not in (None, run.run_id):
        raise NotBaseRunError(
            f"this paper's review is based on run {curated.run}, so run {run.run_id} is view only"
        )
    return curated


def _load_for_write(run: RunFiles) -> _Review:
    curated = require_base_run(run)
    if not run.run_json.is_file() or is_error_run(run):
        raise ReviewContractError(f"{run.run_id} is not a published run with data to review")
    curated.run = run.run_id
    return _Review(curated, json.loads(run.extraction.read_text()))


def _same(a, b) -> bool:
    """Value equality that keeps booleans apart from numbers."""
    if isinstance(a, bool) != isinstance(b, bool):
        return False
    return a == b


def _meta(entry: dict) -> dict:
    return {"reviewer": entry["reviewer"]} if entry.get("reviewer") else {}


def _fields(review: _Review) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for path, entry in review.curated.values.items():
        value, meta = entry["value"], _meta(entry)
        if not path_resolves(review.data, path):
            out[path] = {"override": {"op": "add", "value": value}, **meta}
        elif _same(resolve(review.data, path), value):
            out[path] = meta
        elif value is None:
            out[path] = {"override": {"op": "remove"}, **meta}
        else:
            out[path] = {"override": {"op": "replace", "value": value}, **meta}
    for path, entry in review.curated.removed.items():
        out[path] = {"override": {"op": "remove"}, **_meta(entry)}
    for parts, entry in zip(review.added_paths(), review.curated.added, strict=True):
        out[format_path(parts)] = {
            "override": {"op": "add", "value": entry["value"]},
            **_meta(entry),
        }
    return {path: out[path] for path in sorted(out)}


def read_reviews(run: RunFiles) -> dict[str, dict]:
    """The decisions keyed by run path; empty when ``run`` isn't the base run."""
    review = _load(run)
    return _fields(review) if review else {}


def controlling_entry(path: str, fields: dict[str, dict]) -> tuple[str | None, dict | None]:
    """The entry governing ``path``: the exact one, else a removed or added
    record that encloses it."""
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


# ── writing ──────────────────────────────────────────────────────────────────


def _check_expected(review: _Review, parts: Parts, expected) -> None:
    """Refuse a caller whose idea of the added item at ``parts`` is out of date.

    ``None`` means the caller expects no added item there.
    """
    if expected is UNSET or not isinstance(parts[-1], int):
        return
    if path_resolves(review.data, format_path(parts)):
        return
    added = review.added_paths()
    if parts in added:
        stored = review.curated.added[added.index(parts)]["value"]
        stale = expected is None or not _same(stored, expected)
    else:
        size = len(parts) - 1
        indexes = [p[-1] for p in added if p[:size] == parts[:size] and len(p) == len(parts)]
        items = review.base_items(format_path(parts[:size]))
        end = max(indexes, default=len(items) - 1 if isinstance(items, list) else -1) + 1
        stale = expected is not None or parts[-1] > end
    if stale:
        raise StaleItemError(
            f"{format_path(parts[:-1])} has changed since this page was loaded; reload and try again"
        )


def require_expected(run: RunFiles, path: str, expected) -> None:
    """Raise StaleItemError when the added item at ``path`` isn't ``expected``."""
    _check_expected(_load_for_write(run), parse_path(canonical_review_path(path)), expected)


def _validate_entry_shape(key: str, entry: dict) -> None:
    unknown = set(entry) - {"override", "reviewer"}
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
        return
    if override.get("value") is None:
        raise ReviewContractError(f"{override['op']} override at {key!r} needs a non-null value")
    if isinstance(override["value"], list):
        raise ReviewContractError(f"{key} cannot take a whole list; add its items one at a time")


def _typed_value(value, key: str, schema):
    """Coerce a value to its slot's type, then check it against the slot."""
    if schema is None:
        return value
    from .schema_resolution import check_value_against_slot, coerce_to_slot, slot_for_path

    parts = parse_path(key)
    slot = slot_for_path(schema.view, schema.root_class, parts)
    try:
        coerced = coerce_to_slot(schema.view, slot, value)
        check_value_against_slot(schema.view, schema.root_class, parts, coerced)
    except ValueError as exc:
        raise ReviewContractError(f"{key}: {exc}") from None
    return coerced


def _slot(schema, parts: Parts):
    if schema is None:
        return None
    from .schema_resolution import slot_for_path

    return slot_for_path(schema.view, schema.root_class, parts)


def _save(run: RunFiles, review: _Review) -> dict[str, dict]:
    problems = structural_problems(review.curated)
    if problems:
        raise ReviewContractError(problems[0])
    write_curated(run.article, review.curated)
    return read_reviews(run)


def upsert_review(
    run: RunFiles,
    path: str,
    entry: dict,
    *,
    schema: object | None = None,
    expected: object = UNSET,
) -> dict[str, dict]:
    """Record one decision made against ``run`` and return its fields map.

    No override accepts the run's value; on a container it accepts every leaf
    beneath that has no decision yet. ``expected`` is the value the caller
    thinks an added item at ``path`` has, or None for a position with no item.
    """
    key = canonical_review_path(path)
    parts = parse_path(key)
    review = _load_for_write(run)
    curated = review.curated
    _check_expected(review, parts, expected)
    _validate_entry_shape(key, entry)
    override = entry.get("override")
    op = override["op"] if override else None
    meta = _meta(entry)
    value = _typed_value(override["value"], key, schema) if op in ("add", "replace") else None

    review.require_separate(parts)
    if key in curated.removed and op in (None, "replace"):
        raise ReviewContractError(f"{key} was removed; restore it before reviewing it")

    added = review.added_paths()
    if parts in added:
        _change_added(review, added.index(parts), key, op, value, meta)
    elif op == "add":
        _add(review, parts, value, meta, schema)
    elif key in curated.values and not path_resolves(review.data, key):
        _change_filled(curated, key, op, value, meta)
    elif not path_resolves(review.data, key):
        raise ReviewContractError(f"{key} does not resolve against this run's extraction")
    elif op is None:
        _accept(review, key, meta)
    elif op == "replace":
        if isinstance(resolve(review.data, key), dict | list):
            raise ReviewContractError(f"{key} is a container; correct its values one at a time")
        _refuse_blank(key, value)
        _refuse_object(key, value)
        _refuse_added_items(review, key)
        curated.values[key] = {"value": value, "source": curated.run, **meta}
    else:
        _remove(review, parts, meta, schema)
    return _save(run, review)


def _accept(review: _Review, key: str, meta: dict) -> None:
    curated = review.curated
    is_leaf = not isinstance(resolve(review.data, key), dict | list)
    if is_leaf:
        _refuse_added_items(review, key)
    for leaf in leaf_paths(review.data, key):
        if not is_leaf and (
            leaf in curated.values
            or leaf in curated.removed
            or review.has_added(leaf)
            or review.enclosing_decision(parse_path(leaf))
        ):
            continue
        curated.values[leaf] = {
            "value": resolve(review.data, leaf),
            "source": curated.run,
            **meta,
        }


def _remove(review: _Review, parts: Parts, meta: dict, schema) -> None:
    curated = review.curated
    review.drop_beneath(parts)
    node = review.node(parts)
    if isinstance(parts[-1], int):
        curated.removed[format_path(parts)] = {"run": curated.run, **meta}
    elif isinstance(node, dict):
        for name in node:
            _remove(review, (*parts, name), meta, schema)
    elif isinstance(node, list):
        for index in range(len(node)):
            _remove(review, (*parts, index), meta, schema)
    else:
        if getattr(_slot(schema, parts), "identifier", False):
            raise ReviewContractError(
                f"{format_path(parts)} is an identifier and cannot be emptied"
            )
        curated.values[format_path(parts)] = {"value": None, "source": curated.run, **meta}


def _refuse_blank(key: str, value) -> None:
    if isinstance(value, str) and not value.strip():
        raise ReviewContractError(f"{key} cannot be blank")


def _refuse_object(key: str, value) -> None:
    if isinstance(value, dict):
        raise ReviewContractError(f"{key} cannot take a whole object; only a list item can")


def _refuse_added_items(review: _Review, key: str) -> None:
    if review.has_added(key):
        raise ReviewContractError(f"{key} is a list with added items; add to it instead")


def _refuse_repeat(review: _Review, list_path: str, value, *, editing: int | None = None) -> None:
    """Refuse a simple value already in the list as reviewed so far."""
    if isinstance(value, dict):
        return
    curated = review.curated
    present = []
    for index, item in enumerate(review.base_items(list_path)):
        path = f"{list_path}[{index}]"
        if path not in curated.removed:
            present.append(curated.values.get(path, {"value": item})["value"])
    for index, entry in enumerate(curated.added):
        if entry["list"] == list_path and index != editing:
            present.append(entry["value"])
    if any(_same(item, value) for item in present):
        raise ReviewContractError(f"{value!r} is already in {list_path}")


def _change_added(review: _Review, position: int, key: str, op, value, meta: dict) -> None:
    curated = review.curated
    if op is None:
        raise ReviewContractError(f"{key} was added by a person; edit it or remove it")
    if op == "remove":
        del curated.added[position]
        return
    list_path = curated.added[position]["list"]
    _refuse_blank(key, value)
    _refuse_repeat(review, list_path, value, editing=position)
    curated.added[position] = {"list": list_path, "value": value, "run": curated.run, **meta}


def _change_filled(curated: Curated, key: str, op, value, meta: dict) -> None:
    if op is None:
        raise ReviewContractError(f"{key} was filled in by a person; edit it or remove it")
    if op == "remove":
        del curated.values[key]
        return
    _refuse_blank(key, value)
    _refuse_object(key, value)
    curated.values[key] = {"value": value, "run": curated.run, **meta}


def _add(review: _Review, parts: Parts, value, meta: dict, schema) -> None:
    curated = review.curated
    key = format_path(parts)
    if path_resolves(review.data, key):
        raise ReviewContractError(f"{key} already exists in this run; use replace, not add")
    _refuse_blank(key, value)
    parent_parts, last = parts[:-1], parts[-1]

    if isinstance(last, str):
        _refuse_object(key, value)
        _require_object(review, parent_parts, key)
        _refuse_added_items(review, key)
        curated.values[key] = {"value": value, "run": curated.run, **meta}
        return

    list_path = format_path(parent_parts)
    if review.is_blank(list_path):
        _require_missing_list(review, parent_parts, schema)
    elif not isinstance(resolve(review.data, list_path), list):
        raise ReviewContractError(f"{list_path} is not a list in this run")
    end = len(review.base_items(list_path)) + sum(e["list"] == list_path for e in curated.added)
    if last != end:
        raise ReviewContractError(f"{key} must be one past the end of the list (index {end})")
    _refuse_repeat(review, list_path, value)
    curated.added.append({"list": list_path, "value": value, "run": curated.run, **meta})


def _require_object(review: _Review, parts: Parts, key: str) -> None:
    try:
        parent = review.node(parts)
    except KeyError:
        raise ReviewContractError(f"the parent of {key} does not resolve") from None
    if not isinstance(parent, dict):
        raise ReviewContractError(f"the parent of {key} is not an object")


def _require_missing_list(review: _Review, parts: Parts, schema) -> None:
    """A list the run left out or holds as null must be a property the schema says is a list."""
    path = format_path(parts)
    _require_object(review, parts[:-1], path)
    if not isinstance(parts[-1], str):
        raise ReviewContractError(f"{path} does not resolve against this run's extraction")
    if schema is None:
        raise ReviewContractError(f"{path} is empty in this run; adding to it needs a schema")
    if not getattr(_slot(schema, parts), "multivalued", False):
        raise ReviewContractError(f"{path} is not a list in the schema")


def unreview_subtree(
    run: RunFiles, path: str, *, expected: object = UNSET
) -> dict[str, dict]:
    """Delete every decision at and below ``path``.

    ``expected`` works as in :func:`upsert_review`.
    """
    parts = parse_path(canonical_review_path(path))
    review = _load_for_write(run)
    _check_expected(review, parts, expected)
    review.require_separate(parts)
    review.drop_beneath(parts)
    return _save(run, review)


def decision_entries(curated: Curated) -> list[dict]:
    """Every decision's stored entry, which callers may change."""
    return [*curated.values.values(), *curated.removed.values(), *curated.added]


def backfill_reviewer(article: ArticleFiles, reviewer: str) -> int:
    """Attribute every entry that has no reviewer. Returns how many changed."""
    curated = _checked_curated(article)
    missing = [e for e in decision_entries(curated) if not e.get("reviewer")]
    for entry in missing:
        entry["reviewer"] = reviewer
    if missing:
        problems = structural_problems(curated)
        if problems:
            raise ReviewContractError(problems[0])
        write_curated(article, curated)
    return len(missing)


# ── effective document, progress and schema fit ──────────────────────────────


def effective_extraction(run: RunFiles, *, unfit: set[str] | None = None) -> dict:
    """The run's extraction with its review applied.

    ``unfit`` names entries, as :func:`unfit_entries` does, to leave out of the
    document.
    """
    review = _load(run)
    if review is None:
        return json.loads(run.extraction.read_text())
    curated, skip = review.curated, unfit or set()

    # Properties and lists the run lacks, by parent path.
    new_values: dict[Parts, dict[str, object]] = {}
    for path, entry in curated.values.items():
        if path_resolves(review.data, path) or path in skip:
            continue
        *parent, name = parse_path(path)
        new_values.setdefault(tuple(parent), {})[name] = copy.deepcopy(entry["value"])
    added: dict[str, list] = {}
    for index, entry in enumerate(curated.added):
        if _added_key(index) not in skip:
            added.setdefault(entry["list"], []).append(copy.deepcopy(entry["value"]))
    # Blank lists whose added items are all left out.
    emptied = {e["list"] for e in curated.added if review.is_blank(e["list"])} - set(added)
    for path, items in added.items():
        if review.is_blank(path):
            *parent, name = parse_path(path)
            new_values.setdefault(tuple(parent), {})[name] = items

    def children(pairs, parts: Parts):
        """Each child that stays, with its review applied."""
        for part, child in pairs:
            child_parts = (*parts, part)
            path = format_path(child_parts)
            if path in curated.removed or path in emptied:
                continue
            entry = curated.values.get(path)
            if entry is None:
                yield part, build(child, child_parts)
            elif path not in skip and entry["value"] is not None:
                yield part, copy.deepcopy(entry["value"])

    def build(node, parts: Parts):
        if isinstance(node, dict):
            return {**dict(children(node.items(), parts)), **new_values.get(parts, {})}
        if isinstance(node, list):
            kept = [value for _, value in children(enumerate(node), parts)]
            return kept + added.get(format_path(parts), [])
        return node

    return build(review.data, ())


def _added_leaf_paths(path: str, value) -> list[str]:
    """The leaf paths an ``add`` contributes at or beneath its path."""
    if not isinstance(value, dict | list):
        return [path]
    parts = parse_path(path)
    return [format_path((*parts, *parse_path(leaf))) for leaf in leaf_paths(value)]


def review_progress(
    run: RunFiles, fields: dict[str, dict] | None = None, *, exclude: set[str] | None = None
) -> dict:
    """Counts over the run's leaves plus any leaves an ``add`` contributed.

    ``exclude`` drops paths from the total, such as the root identifier.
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
        # Added items stand in for a null list.
        *parent, last = parse_path(path)
        if isinstance(last, int) and format_path(tuple(parent)) in paths:
            paths.remove(format_path(tuple(parent)))

    states = [effective_state(path, fields) for path in paths]
    verified, overridden = states.count(VERIFIED), states.count(OVERRIDDEN)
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


def _added_key(index: int) -> str:
    """The unfit key of an added entry, which no value path can equal."""
    return f"added:{index}"


def unfit_paths(run: RunFiles, unfit: Iterable[str]) -> set[str]:
    """The run path of each of the base run's ``unfit`` entries."""
    review = _load(run)
    if review is None:
        return set()
    keys = set(unfit)
    paths = keys & set(review.curated.values)
    added = enumerate(review.added_paths())
    return paths | {format_path(parts) for i, parts in added if _added_key(i) in keys}


def unfit_entries(curated: Curated, schema) -> dict[str, str]:
    """Values that no longer fit the schema, with the reason for each.

    Keys are value paths, and ``added:i`` for the i-th added entry.
    """
    from .schema_resolution import check_value_against_slot, resolve_slot

    candidates = [(path, parse_path(path), e["value"]) for path, e in curated.values.items()]
    candidates += [
        (_added_key(i), (*parse_path(e["list"]), 0), e["value"])
        for i, e in enumerate(curated.added)
    ]
    unfit: dict[str, str] = {}
    for key, parts, value in candidates:
        resolution = resolve_slot(schema.view, schema.root_class, parts)
        if resolution.kind == "unknown":
            unfit[key] = f"{resolution.segment!r} is not a property of {resolution.owner_class}"
            continue
        if (
            isinstance(parts[-1], int)
            and resolution.slot is not None
            and not resolution.slot.multivalued
        ):
            unfit[key] = f"{resolution.slot.name} is not a list"
            continue
        if value is None:
            continue
        try:
            check_value_against_slot(schema.view, schema.root_class, parts, value)
        except ValueError as exc:
            unfit[key] = str(exc)
    return unfit


__all__ = [
    "REVIEW_KEEPS_RUN",
    "NotBaseRunError",
    "ReviewContractError",
    "StaleItemError",
    "UNSET",
    "backfill_reviewer",
    "controlling_entry",
    "decision_entries",
    "effective_extraction",
    "effective_state",
    "read_reviews",
    "require_base_run",
    "require_expected",
    "review_progress",
    "unfit_entries",
    "unfit_paths",
    "unreview_subtree",
    "upsert_review",
]
