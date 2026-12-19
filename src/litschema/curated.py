"""The curated file: one person's review of one paper, as positions in a base run.

``curated.json`` names the run it was made against, and so does every entry;
each path is a position in that run, and runs never change.
"""

from __future__ import annotations

import contextlib
import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from .articles import ArticleFiles
from .review_paths import InvalidReviewPathError, format_path, parse_path, path_resolves, resolve

if TYPE_CHECKING:
    from .runs import RunFiles

CURATED_VERSION = 2

_TOP_KEYS = {"version", "run", "values", "removed", "added"}
_VALUE_KEYS = {"value", "source", "run", "reviewer"}
_REMOVED_KEYS = {"path", "run", "reviewer"}
_ADDED_KEYS = {"list", "value", "run", "reviewer"}


class ReviewCorruptError(Exception):
    """curated.json is unreadable, malformed, or breaks an invariant.

    Corrupt is never treated as empty: reads surface it and writes refuse.
    """


@dataclass
class Curated:
    run: str | None = None
    values: dict[str, dict] = field(default_factory=dict)
    removed: dict[str, dict] = field(default_factory=dict)
    added: list[dict] = field(default_factory=list)

    def __bool__(self) -> bool:
        return bool(self.values or self.removed or self.added)


def curated_path(article: ArticleFiles) -> Path:
    return article.article_dir / "curated.json"


def has_curated(article: ArticleFiles) -> bool:
    """Whether anything is at the curated path, readable or not."""
    try:
        os.lstat(curated_path(article))
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return True


def _read_bytes(article: ArticleFiles) -> bytes | None:
    """The file's bytes, or None when nothing is at the path."""
    path = curated_path(article)
    try:
        return path.read_bytes()
    except OSError as exc:
        if isinstance(exc, FileNotFoundError) and not has_curated(article):
            return None
        raise ReviewCorruptError(f"{path} can't be opened: {exc.strerror}") from exc


def _unique_keys(pairs: list[tuple[str, object]]) -> dict:
    found: dict[str, object] = {}
    for key, value in pairs:
        if key in found:
            raise ValueError(f"repeated key {key!r}")
        found[key] = value
    return found


def read_curated(article: ArticleFiles) -> Curated:
    """The article's curated file, or an empty one when absent."""
    path = curated_path(article)
    raw = _read_bytes(article)
    if raw is None:
        return Curated()
    try:
        data = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=_unique_keys)
    except ValueError as exc:
        raise ReviewCorruptError(f"{path} is unreadable ({exc}): fix or remove it by hand") from exc
    if not isinstance(data, dict):
        raise ReviewCorruptError(f"{path} is not a JSON object")
    if data.get("version") != CURATED_VERSION:
        raise ReviewCorruptError(
            f"{path} has unsupported version {data.get('version')!r}; expected {CURATED_VERSION}"
        )
    unknown = sorted(set(data) - _TOP_KEYS)
    if unknown:
        raise ReviewCorruptError(f"{path} has unknown keys: {', '.join(unknown)}")
    run = data.get("run")
    if not isinstance(run, str) or not run:
        raise ReviewCorruptError(f"{path} names no base run")
    values, removed, added = data.get("values", {}), data.get("removed", []), data.get("added", [])
    if not isinstance(values, dict):
        raise ReviewCorruptError(f"{path}: values must be an object")
    if not isinstance(removed, list):
        raise ReviewCorruptError(f"{path}: removed must be a list")
    if not isinstance(added, list):
        raise ReviewCorruptError(f"{path}: added must be a list")
    removed_map: dict[str, dict] = {}
    for entry in removed:
        if not isinstance(entry, dict) or not isinstance(entry.get("path"), str):
            raise ReviewCorruptError(f"{path}: each removed entry needs a string path")
        if entry["path"] in removed_map:
            raise ReviewCorruptError(f"{path}: removed lists {entry['path']} twice")
        removed_map[entry["path"]] = {k: v for k, v in entry.items() if k != "path"}
    curated = Curated(run, values, removed_map, added)
    problems = structural_problems(curated)
    if problems:
        raise ReviewCorruptError(f"{path}: {problems[0]}")
    return curated


def write_curated(article: ArticleFiles, curated: Curated) -> None:
    """Atomically replace curated.json, removing it when no decisions remain.

    Refuses to replace a file that can't be opened.
    """
    path = curated_path(article)
    _read_bytes(article)
    if not curated:
        with contextlib.suppress(FileNotFoundError):
            path.unlink()
        return
    payload = {
        "version": CURATED_VERSION,
        "run": curated.run,
        "values": {k: curated.values[k] for k in sorted(curated.values)},
        "removed": [{"path": k, **curated.removed[k]} for k in sorted(curated.removed)],
        "added": curated.added,
    }
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.replace(path)


def _parse(path: str) -> tuple[str | int, ...] | None:
    try:
        parts = parse_path(path)
    except InvalidReviewPathError:
        return None
    return parts if format_path(parts) == path else None


def _reviewer_problem(label: str, entry: dict) -> list[str]:
    reviewer = entry.get("reviewer")
    if "reviewer" in entry and (not isinstance(reviewer, str) or not reviewer.strip()):
        return [f"{label}: reviewer must be a non-empty string"]
    return []


def _run_problem(label: str, entry: dict, base: str | None, keys: tuple[str, ...]) -> list[str]:
    """Why the entry doesn't name the base run under exactly one of ``keys``."""
    named = [key for key in keys if key in entry]
    if not named:
        return [f"{label} needs a {' or a '.join(map(repr, keys))}"]
    if len(named) > 1:
        return [f"{label} has both a {' and a '.join(keys)}"]
    (key,) = named
    if entry[key] != base:
        return [f"{label} has {key} {entry[key]!r}, not the base run {base!r}"]
    return []


def structural_problems(curated: Curated) -> list[str]:
    """Problems visible in the file alone, without reading the run."""
    problems: list[str] = []
    removed_items: dict[str, tuple[str | int, ...]] = {}

    for path, entry in curated.removed.items():
        parts = _parse(path)
        if parts is None:
            problems.append(f"removed: invalid or non-canonical path {path!r}")
            continue
        if not isinstance(parts[-1], int):
            problems.append(f"removed {path} must name a list item")
            continue
        extra = sorted(set(entry) - (_REMOVED_KEYS - {"path"}))
        if extra:
            problems.append(f"removed {path} has unknown keys: {', '.join(extra)}")
        problems.extend(_run_problem(f"removed {path}", entry, curated.run, ("run",)))
        problems.extend(_reviewer_problem(f"removed {path}", entry))
        removed_items[path] = parts

    def under_removed(parts: tuple[str | int, ...], *, proper: bool) -> str | None:
        for item, item_parts in removed_items.items():
            if parts[: len(item_parts)] == item_parts and not (proper and parts == item_parts):
                return item
        return None

    for path, entry in curated.values.items():
        parts = _parse(path)
        if parts is None:
            problems.append(f"values: invalid or non-canonical path {path!r}")
            continue
        if not isinstance(entry, dict) or "value" not in entry:
            problems.append(f"values {path} needs a 'value' key")
            continue
        extra = sorted(set(entry) - _VALUE_KEYS)
        if extra:
            problems.append(f"values {path} has unknown keys: {', '.join(extra)}")
        problems.extend(_run_problem(f"values {path}", entry, curated.run, ("source", "run")))
        if isinstance(entry["value"], dict | list):
            problems.append(f"values {path} must be a single value or null, not a list or object")
        elif entry["value"] is None and "source" not in entry:
            problems.append(f"values {path} is filled in with null")
        problems.extend(_reviewer_problem(f"values {path}", entry))
        item = under_removed(parts, proper=False)
        if item:
            problems.append(f"values {path} is at or beneath removed item {item}")

    for path, parts in ((p, _parse(p)) for p in curated.removed):
        if parts is not None:
            item = under_removed(parts, proper=True)
            if item:
                problems.append(f"removed {path} is beneath removed item {item}")

    for entry in curated.added:
        if not isinstance(entry, dict) or not isinstance(entry.get("list"), str):
            problems.append("added entries need a string 'list' path")
            continue
        label = f"added {entry['list']}"
        if "value" not in entry:
            problems.append(f"{label} needs a 'value' key")
        extra = sorted(set(entry) - _ADDED_KEYS)
        if extra:
            problems.append(f"{label} has unknown keys: {', '.join(extra)}")
        problems.extend(_run_problem(label, entry, curated.run, ("run",)))
        problems.extend(_reviewer_problem(label, entry))
        parts = _parse(entry["list"])
        if parts is None:
            problems.append(f"added: invalid or non-canonical path {entry['list']!r}")
            continue
        item = under_removed(parts, proper=False)
        if item:
            problems.append(f"{label} is at or beneath removed item {item}")
    return problems


def base_run(article: ArticleFiles) -> RunFiles | None:
    """The run the file was made against, None when there is no file."""
    from .runs import BrokenActiveRunError, is_error_run, run_files

    curated = read_curated(article)
    if curated.run is None:
        return None
    try:
        run = run_files(article, curated.run)
    except BrokenActiveRunError as exc:
        raise ReviewCorruptError(f"{curated_path(article)}: {exc}") from exc
    if not run.run_json.is_file() or not run.extraction.is_file():
        raise ReviewCorruptError(
            f"{curated_path(article)} names base run {curated.run}, which is not a published run"
        )
    if is_error_run(run):
        raise ReviewCorruptError(
            f"{curated_path(article)} names base run {curated.run}, which is an error run"
        )
    return run


def review_run(article: ArticleFiles) -> RunFiles | None:
    """The base run when a curated file exists, otherwise the active run."""
    from .runs import active_run

    return base_run(article) or active_run(article)


def _parent_is_object(data, parts: tuple[str | int, ...]) -> bool:
    if not isinstance(parts[-1], str):
        return False
    parent = format_path(parts[:-1])
    if not parent:
        return isinstance(data, dict)
    return path_resolves(data, parent) and isinstance(resolve(data, parent), dict)


def validation_problems(article: ArticleFiles) -> list[str]:
    """Everything wrong with the file, checked against its base run."""
    try:
        curated = read_curated(article)
        run = base_run(article)
    except ReviewCorruptError as exc:
        return [str(exc)]
    if run is None:
        return []
    data = json.loads(run.extraction.read_text())
    problems: list[str] = []

    for path, entry in curated.values.items():
        if path_resolves(data, path):
            node = resolve(data, path)
            if isinstance(node, list):
                problems.append(f"values {path} names a list in the base run; set its items")
            elif isinstance(node, dict):
                problems.append(f"values {path} names an object in the base run; set its fields")
            elif "source" not in entry:
                problems.append(f"values {path} has a value but no source")
        elif not _parent_is_object(data, parse_path(path)):
            problems.append(f"values {path} names nothing in the base run")
        elif "source" in entry:
            problems.append(f"values {path} has a source but the base run lacks the property")

    for path in curated.removed:
        if not path_resolves(data, path):
            problems.append(f"removed {path} names nothing in the base run")

    for entry in curated.added:
        path = entry["list"]
        if path_resolves(data, path):
            node = resolve(data, path)
            if node is None and path in curated.values:
                problems.append(f"added {path} is also approved as empty in values")
            elif node is not None and not isinstance(node, list):
                problems.append(f"added {path} is not a list in the base run")
        elif not _parent_is_object(data, parse_path(path)):
            problems.append(f"added {path} names no list or missing property in the base run")
    return problems
