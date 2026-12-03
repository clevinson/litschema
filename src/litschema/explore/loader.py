"""LinkML extraction JSON → DuckDB loader for `litschema mcp`.

Schema-driven and domain-agnostic: introspects the project's extraction
schema (root class detected via `tree_root: true`) and generates a
DuckDB `articles` table with one column per top-level slot. Scalar
slots become typed columns; multivalued or class-ranged slots become
JSON columns. Every column is queryable directly — LLMs use SQL for
scalars and DuckDB JSON functions (`json_extract`, `->`, `->>`) for
nested structures.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from linkml_runtime.utils.schemaview import SchemaView

from ..articles import ArticleFiles, article_files
from ..config import LitSchemaConfig
from ..curated import review_run
from ..reviews import (
    ReviewCorruptError,
    effective_extraction,
    read_curated,
    read_reviews,
    unfit_entries,
)
from ..schema_resolution import resolve_extraction_schema


@dataclass
class LoadSummary:
    extractions_loaded: int
    reviews_applied: int
    overrides_applied: int
    article_columns: list[tuple[str, str]]  # (column_name, sql_type)
    db_path: Path


# ── Review-override application (review.json, one entry per field) ────────


_PATH_SEG = re.compile(r"(?:^|\.)([A-Za-z_][A-Za-z0-9_]*)|\[(\d+)\]")


def _parse_path(path: str) -> list[str | int]:
    """Parse `a.b[2].c` (or legacy `.a.b[2].c`) into ['a', 'b', 2, 'c']."""
    segs: list[str | int] = []
    for m in _PATH_SEG.finditer(path):
        if m.group(1) is not None:
            segs.append(m.group(1))
        else:
            segs.append(int(m.group(2)))
    return segs


#: Reviewer sentinel meaning "this field should not exist" (see
#: specs/reviews/spec.md) — applied as a field removal, never as a value.
REMOVE_SENTINEL = "__remove__"


# ── Schema-driven column-shape derivation ──────────────────────────────────


def _linkml_scalar_to_duckdb(range_name: str | None) -> str:
    """Map a LinkML scalar range to a DuckDB column type.

    Anything not recognized falls back to VARCHAR — DuckDB will accept
    string-coerced values without complaint.
    """
    return {
        "integer": "BIGINT",
        "float": "DOUBLE",
        "double": "DOUBLE",
        "decimal": "DOUBLE",
        "boolean": "BOOLEAN",
        "date": "DATE",
        "datetime": "TIMESTAMP",
        "time": "TIME",
    }.get(range_name or "string", "VARCHAR")


def _derive_columns(
    sv: SchemaView,
    class_name: str,
) -> list[tuple[str, str, bool]]:
    """Return [(column_name, sql_type, is_json), ...] for a class.

    Schema rules:
    - Multivalued slot (any range) → JSON column
    - Class-ranged slot (nested object) → JSON column
    - Scalar slot → typed column (VARCHAR fallback for unknown types)
    """
    induced = sv.class_induced_slots(class_name)
    columns: list[tuple[str, str, bool]] = []
    classes = set(sv.all_classes().keys())
    for slot in induced:
        slot_range = slot.range
        is_class_ref = slot_range in classes
        is_json = bool(slot.multivalued) or is_class_ref
        if is_json:
            columns.append((slot.name, "JSON", True))
        else:
            columns.append((slot.name, _linkml_scalar_to_duckdb(slot_range), False))
    return columns


def _identifier_slot(sv: SchemaView, class_name: str) -> str | None:
    """Return the slot marked `identifier: true` for the class, if any."""
    for slot in sv.class_induced_slots(class_name):
        if slot.identifier:
            return slot.name
    return None


# ── Table-creation and inserts ─────────────────────────────────────────────


def _create_articles_table(
    con: Any,
    columns: list[tuple[str, str, bool]],
    id_slot: str | None,
) -> None:
    con.execute("DROP TABLE IF EXISTS articles")
    col_defs = []
    for name, sql_type, _is_json in columns:
        suffix = " PRIMARY KEY" if name == id_slot else ""
        col_defs.append(f'  "{name}" {sql_type}{suffix}')
    ddl = "CREATE TABLE articles (\n" + ",\n".join(col_defs) + "\n)"
    con.execute(ddl)


def _insert_articles(
    con: Any,
    columns: list[tuple[str, str, bool]],
    records: list[dict],
) -> None:
    placeholders = ", ".join(["?"] * len(columns))
    col_list = ", ".join(f'"{name}"' for name, _t, _j in columns)
    sql = f"INSERT INTO articles ({col_list}) VALUES ({placeholders})"
    rows = []
    for r in records:
        row = []
        for name, _sql_type, is_json in columns:
            v = r.get(name)
            if is_json:
                # NULL stays NULL; everything else gets serialized.
                row.append(json.dumps(v) if v is not None else None)
            else:
                row.append(v)
        rows.append(tuple(row))
    if rows:
        con.executemany(sql, rows)


# ── Rebuild detection + main entry ─────────────────────────────────────────


def _needs_rebuild(db_path: Path, source_paths: list[Path]) -> bool:
    if not db_path.exists():
        return True
    db_mtime = db_path.stat().st_mtime
    for p in source_paths:
        if not p.exists():
            continue
        if p.stat().st_mtime > db_mtime:
            return True
        if not p.is_dir():
            continue
        # A deletion shows up only in its directory's mtime.
        for f in p.rglob("*"):
            try:
                newer = f.stat().st_mtime > db_mtime
            except OSError:
                continue
            if newer:
                return True
    return False


def build_store(
    cfg: LitSchemaConfig,
    db_path: Path | None = None,
    force_rebuild: bool = False,
) -> LoadSummary:
    """Build (or reuse) the DuckDB explore store.

    Reuses an existing DuckDB if all source files are older than it and
    `force_rebuild=False`.
    """
    import duckdb

    if db_path is None:
        db_path = cfg.project_root / ".litschema" / "explore.duckdb"
    db_path.parent.mkdir(parents=True, exist_ok=True)

    sources = [cfg.article_store_dir]
    if not force_rebuild and not _needs_rebuild(db_path, sources):
        con = duckdb.connect(str(db_path))
        try:

            def _count(table: str) -> int:
                try:
                    return con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                except Exception:
                    return 0

            n_articles = _count("articles")
            cols = con.execute(
                "SELECT column_name, data_type FROM information_schema.columns "
                "WHERE table_name='articles' ORDER BY ordinal_position"
            ).fetchall()
        finally:
            con.close()
        if n_articles > 0:
            return LoadSummary(
                extractions_loaded=n_articles,
                reviews_applied=0,  # unknown on cache-hit
                overrides_applied=0,
                article_columns=[(c[0], c[1]) for c in cols],
                db_path=db_path,
            )

    # Full rebuild: schema introspection drives column shape.
    extraction_schema = resolve_extraction_schema(cfg)
    columns = _derive_columns(extraction_schema.view, extraction_schema.root_class)
    id_slot = _identifier_slot(extraction_schema.view, extraction_schema.root_class)

    records, reviews_applied, overrides_applied = load_reviewed_records(cfg, id_slot=id_slot)

    if db_path.exists():
        db_path.unlink()
    con = duckdb.connect(str(db_path))
    try:
        _create_articles_table(con, columns, id_slot)
        _insert_articles(con, columns, records)
    finally:
        con.close()

    return LoadSummary(
        extractions_loaded=len(records),
        reviews_applied=reviews_applied,
        overrides_applied=overrides_applied,
        article_columns=[(name, sql_type) for name, sql_type, _j in columns],
        db_path=db_path,
    )


@dataclass
class ReviewedRecord:
    """One article's review run with its review applied."""

    article_id: str
    run: Any
    fields: dict[str, dict]
    data: dict
    # Curated entries that no longer fit the schema, with the reason.
    unfit: dict[str, str] = field(default_factory=dict)


def iter_reviewed_records(cfg: LitSchemaConfig, id_slot: str | None = None):
    """Yield a `ReviewedRecord` per article, read through its review run.

    Error-marked extractions are skipped; an absent ``id_slot`` is backfilled
    from the article directory name. A broken curated file or active pointer
    raises with the article's name. The explore store and ``litschema export``
    share this definition.
    """
    from ..articles import iter_metadata_paths
    from ..runs import BrokenActiveRunError

    try:
        schema = resolve_extraction_schema(cfg)
    except Exception:
        schema = None
    for metadata_path in iter_metadata_paths(cfg):
        article_id = metadata_path.parent.name
        try:
            item = _reviewed_record(article_files(cfg, article_id), schema)
        except (ReviewCorruptError, BrokenActiveRunError) as exc:
            raise type(exc)(f"{article_id}: {exc}") from exc
        if item is None:
            continue
        # Honor either an in-record id or fall back to the directory name when
        # the schema's id_slot isn't `article_id`.
        if id_slot and id_slot not in item.data:
            item.data[id_slot] = article_id
        yield item


def _reviewed_record(files: ArticleFiles, schema) -> ReviewedRecord | None:
    """None when the article has no extraction to read."""
    from ..runs import is_error_marker

    run = review_run(files)
    if run is None:
        return None
    # Same predicate as the publisher: a truthiness test silently dropped
    # any document whose schema has an `error` slot from the export.
    if is_error_marker(json.loads(run.extraction.read_text())):
        return None
    fields = read_reviews(run)
    unfit = unfit_entries(read_curated(files), schema) if schema else {}
    data = effective_extraction(run, unfit=set(unfit))
    return ReviewedRecord(files.article_id, run, fields, data, unfit)


def load_reviewed_records(
    cfg: LitSchemaConfig,
    id_slot: str | None = None,
) -> tuple[list[dict], int, int]:
    """Returns ``(records, reviews_applied, overrides_applied)``."""
    records: list[dict] = []
    reviews_applied = 0
    overrides_applied = 0
    for item in iter_reviewed_records(cfg, id_slot):
        if item.fields:
            reviews_applied += 1
            overrides_applied += sum(1 for e in item.fields.values() if e.get("override"))
        records.append(item.data)
    return records, reviews_applied, overrides_applied


__all__ = [
    "LoadSummary",
    "ReviewedRecord",
    "build_store",
    "iter_reviewed_records",
    "load_reviewed_records",
]
