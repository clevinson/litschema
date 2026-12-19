"""Export extractions as flat files (`litschema export`).

The data records are the all-data view of `specs/explore/spec.md`: every
review-run value with review corrections applied, error markers skipped,
identifier backfilled. JSONL writes one record per line verbatim; CSV uses the
same schema-driven shaping as the DuckDB columns (scalar slots as plain cells,
multivalued/class-ranged slots as JSON strings).

Provenance and review state go to a separate audit file, one JSONL record per
article, so data rows keep the schema's shape and can't collide with its slots.
"""

from __future__ import annotations

import csv
import json
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import TextIO

from .bib_metadata import read_bib_metadata
from .config import LitSchemaConfig
from .curated import has_curated
from .explore.loader import ReviewedRecord, _derive_columns, _identifier_slot, iter_reviewed_records
from .grading import (
    BAND_NAMES,
    FLAG_BANDS,
    band_counts,
    current_grade,
    field_band,
    grade_bands,
)
from .reviews import REVIEW_KEEPS_RUN, review_progress
from .runs import RunDrift, run_drift
from .schema_resolution import (
    ResolvedExtractionSchema,
    resolve_extraction_schema,
    root_identifier_path,
    schema_hash,
)

FORMATS = ("jsonl", "csv")


@dataclass
class ExportSummary:
    records: int = 0
    with_overrides: int = 0
    complete: int = 0
    partial: int = 0
    unreviewed: int = 0
    schema_drift: int = 0
    source_drift: int = 0
    stale_articles: list[str] = field(default_factory=list)
    stale_reviewed: list[str] = field(default_factory=list)
    unfit_entries: int = 0
    value_rows: int = 0
    audit: list[dict] = field(default_factory=list)


class StaleRunsError(Exception):
    """Some review runs were extracted against an older schema; nothing was written.

    Their values can lose their column in a CSV shaped by today's schema, and a
    reviewer's correction with them. A changed `article.md` only moves line
    citations, so it warns instead.
    """

    def __init__(self, summary: ExportSummary):
        self.summary = summary
        reviewed = summary.stale_reviewed
        unreviewed = [a for a in summary.stale_articles if a not in reviewed]
        advice = f"Re-extract {_names(unreviewed)}. " if unreviewed else ""
        if reviewed:
            advice += f"{_names(reviewed)}: {REVIEW_KEEPS_RUN} "
        super().__init__(
            f"{len(summary.stale_articles)} run(s) extracted against an older "
            f"schema. {advice}--allow-stale exports anyway; --audit-output marks "
            f"each stale article."
        )


def _names(articles: list[str]) -> str:
    more = len(articles) - 5
    return ", ".join(articles[:5]) + (f" and {more} more" if more > 0 else "")


def export_records(
    cfg: LitSchemaConfig,
    fmt: str,
    out: TextIO,
    audit_out: TextIO | None = None,
    *,
    allow_stale: bool = False,
    values_out: TextIO | None = None,
    all_runs: bool = False,
) -> ExportSummary:
    """Write the records to ``out`` and, when given, one audit record per article.

    Every article is read and checked before anything is written, so a refusal
    leaves the outputs untouched.
    """
    schema = resolve_extraction_schema(cfg)
    id_slot = _identifier_slot(schema.view, schema.root_class)
    items = list(iter_reviewed_records(cfg, id_slot=id_slot))
    current_schema = schema_hash(cfg)

    summary = ExportSummary(records=len(items))
    for item in items:
        drift = run_drift(cfg, item.run.article, item.run, current_schema=current_schema)
        audit = audit_record(schema, item, drift)
        if item.fields and any(e.get("override") for e in item.fields.values()):
            summary.with_overrides += 1
        status = audit["review"]["status"]
        if status == "complete":
            summary.complete += 1
        elif status == "partial":
            summary.partial += 1
        else:
            summary.unreviewed += 1
        if drift.schema:
            summary.schema_drift += 1
        if drift.source:
            summary.source_drift += 1
        if drift.schema:
            summary.stale_articles.append(item.article_id)
            if has_curated(item.run.article):
                summary.stale_reviewed.append(item.article_id)
        summary.unfit_entries += len(item.unfit)
        summary.audit.append(audit)

    if summary.stale_articles and not allow_stale:
        raise StaleRunsError(summary)

    rows: list[dict] = []
    if values_out is not None:
        root_id = root_identifier_path(schema.view, schema.root_class)
        rows = [
            row
            for item in items
            for row in value_rows(item.run, root_id=root_id, all_runs=all_runs, unfit=item.unfit)
        ]
        summary.value_rows = len(rows)

    if fmt == "jsonl":
        for item in items:
            out.write(json.dumps(item.data, ensure_ascii=False, sort_keys=True) + "\n")
    else:
        _write_csv(schema, [item.data for item in items], out)

    if audit_out is not None:
        for audit in summary.audit:
            audit_out.write(json.dumps(audit, ensure_ascii=False, sort_keys=True) + "\n")
    if values_out is not None:
        _write_value_rows(rows, fmt, values_out)
    return summary


VALUE_COLUMNS = (
    "article_id",
    "run_id",
    "model",
    "active",
    "path",
    "value",
    "state",
    "approved_value",
    "basis",
    "source_lines",
    "note",
    "grade_band",
    "grade_confidence",
    "grade_issue",
    "reviewer",
)


def value_rows(
    review,
    *,
    root_id: str | None = None,
    all_runs: bool = False,
    unfit: Iterable[str] = (),
):
    """One row per value of an article's runs, with its evidence and state.

    Covers the review run, or every published run with ``all_runs``. ``state``
    is ``verified``, ``corrected``, ``removed``, ``added`` or ``unreviewed``;
    None for other runs of a paper whose review has a base run. ``unfit`` names
    entries, as :func:`unfit_entries` does, whose rows are left out.
    """
    from .curated import base_run
    from .review_paths import format_path, leaf_paths, parse_path
    from .reviews import controlling_entry, read_reviews, unfit_paths
    from .runs import BrokenActiveRunError, active_run_id, is_error_run, iter_run_ids, run_files

    article = review.article
    base = base_run(article)
    try:
        active_id = active_run_id(article)
    except BrokenActiveRunError:
        # A reviewed paper is read without its active pointer.
        active_id = None
    run_ids = sorted(iter_run_ids(article)) if all_runs else [review.run_id]
    for run_id in run_ids:
        run = run_files(article, run_id)
        if is_error_run(run):
            continue
        extraction = json.loads(run.extraction.read_text())
        fields = read_reviews(run)
        left_out = unfit_paths(run, unfit)
        has_state = base is None or base.run_id == run_id
        reasoning = _by_path(_read_json(run.reasoning).get("fields"))
        grade = current_grade(run).grade
        bands = grade_bands(grade) if grade else None
        grades = _by_path(grade.get("fields") if grade else None)
        model = ((run.read_run_json().get("agent")) or {}).get("model")

        def row(
            path: str,
            value,
            state: str | None,
            entry: dict | None,
            approved=None,
            *,
            run_id=run_id,
            model=model,
            reasoning=reasoning,
            grades=grades,
            bands=bands,
        ):
            evidence = _nearest(reasoning, path) or {}
            graded = _nearest(grades, path)
            return {
                "article_id": article.article_id,
                "run_id": run_id,
                "model": model,
                "active": run_id == active_id,
                "path": path,
                "value": value,
                "state": state,
                "approved_value": approved,
                "basis": evidence.get("basis"),
                "source_lines": evidence.get("source_lines"),
                "note": evidence.get("note"),
                "grade_band": field_band(graded, bands) if graded else None,
                "grade_confidence": graded.get("confidence") if graded else None,
                "grade_issue": graded.get("issue") if graded else None,
                "reviewer": (entry or {}).get("reviewer"),
            }

        # Added items stand in for a null or empty list.
        filled_lists = {
            format_path(parse_path(path)[:-1])
            for path, entry in fields.items()
            if (entry.get("override") or {}).get("op") == "add" and path.endswith("]")
        }
        for path in leaf_paths(extraction):
            if path == root_id or path in filled_lists or path in left_out:
                continue
            key, entry = controlling_entry(path, fields)
            value = _resolve(extraction, path)
            override = (entry or {}).get("override")
            if entry is None:
                yield row(path, value, "unreviewed" if has_state else None, None)
            elif not override:
                yield row(path, value, "verified", entry)
            elif key != path:
                yield row(path, value, "removed", entry)
            elif override["op"] == "remove":
                state = "removed" if path.endswith("]") else "corrected"
                yield row(path, value, state, entry)
            else:
                yield row(path, value, "corrected", entry, override["value"])
        for path, entry in fields.items():
            override = entry.get("override")
            if override and override["op"] == "add" and path not in left_out:
                yield row(path, None, "added", entry, override["value"])


def _read_json(path) -> dict:
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _by_path(entries) -> dict[str, dict]:
    from .review_paths import InvalidReviewPathError, canonical_review_path

    found: dict[str, dict] = {}
    for entry in entries or []:
        if not isinstance(entry, dict) or not isinstance(entry.get("path"), str):
            continue
        try:
            found[canonical_review_path(entry["path"])] = entry
        except InvalidReviewPathError:
            continue
    return found


def _nearest(entries: dict[str, dict], path: str) -> dict | None:
    """The entry at ``path``, else the nearest ancestor's, as the review app does."""
    from .review_paths import nearest_stored_ancestor

    if path in entries:
        return entries[path]
    ancestor = nearest_stored_ancestor(path, entries)
    return entries[ancestor] if ancestor else None


def _resolve(data, path: str):
    from .review_paths import resolve

    return resolve(data, path)


def _write_value_rows(rows: list[dict], fmt: str, out: TextIO) -> None:
    if fmt == "jsonl":
        for row in rows:
            out.write(json.dumps(row, ensure_ascii=False) + "\n")
        return
    writer = csv.writer(out)
    writer.writerow(VALUE_COLUMNS)
    for row in rows:
        cells = []
        for name in VALUE_COLUMNS:
            value = row[name]
            if value is None:
                cells.append("")
            elif isinstance(value, bool):
                cells.append("true" if value else "false")
            elif isinstance(value, dict | list):
                cells.append(json.dumps(value, ensure_ascii=False, sort_keys=True))
            else:
                cells.append(value)
        writer.writerow(cells)


def _write_csv(schema: ResolvedExtractionSchema, records: list[dict], out: TextIO) -> None:
    columns = _derive_columns(schema.view, schema.root_class)
    writer = csv.writer(out)
    writer.writerow([name for name, _sql, _is_json in columns])
    for record in records:
        row = []
        for name, _sql, is_json in columns:
            value = record.get(name)
            if value is None:
                row.append("")
            elif is_json:
                row.append(json.dumps(value, ensure_ascii=False, sort_keys=True))
            else:
                row.append(value)
        writer.writerow(row)


def audit_record(
    schema: ResolvedExtractionSchema, item: ReviewedRecord, drift: RunDrift | None = None
) -> dict:
    """Where one article's values came from and how far review got.

    Missing provenance is null, never a default: a run without a recorded model
    or an article without a DOI says so. ``drift`` names why the run no longer
    matches the project, or holds None for both when it does.
    """
    run = item.run
    run_json = run.read_run_json()
    agent = run_json.get("agent") or {}
    bib = read_bib_metadata(run.article.read_metadata())
    if drift is None:
        drift = RunDrift(schema=None, source=None)
    return {
        "article_id": item.article_id,
        "doi": bib.get("doi"),
        "run_id": run.run_id,
        "schema_hash": run_json.get("schema_hash"),
        "drift": {"schema": drift.schema, "source": drift.source},
        "extraction": {
            "provider": agent.get("provider"),
            "model": agent.get("model"),
            "litschema_version": (run_json.get("litschema") or {}).get("version"),
            "created_at": run_json.get("created_at"),
        },
        "review": _review_summary(schema, item),
        "grade": _grade_summary(run),
        "fields": item.fields,
        "unfit": item.unfit,
    }


def _review_summary(schema: ResolvedExtractionSchema, item: ReviewedRecord) -> dict:
    # Same counting as the review app: the root identifier is not review work.
    root_id = root_identifier_path(schema.view, schema.root_class)
    progress = review_progress(item.run, item.fields, exclude={root_id} if root_id else None)
    if progress["n_reviewed"] == 0:
        status = "unreviewed"
    elif progress["is_complete"]:
        status = "complete"
    else:
        status = "partial"
    return {
        "status": status,
        "n_fields": progress["n_fields"],
        "n_reviewed": progress["n_reviewed"],
        "n_verified": progress["n_verified"],
        "n_overridden": progress["n_overridden"],
    }


def _grade_summary(run) -> dict | None:
    """Band counts from the run's current grade; null when it has none."""
    grade = current_grade(run).grade
    if grade is None:
        return None
    counts = band_counts(grade)
    grader = grade.get("grader") or {}
    return {
        "grade_id": grade.get("grade_id"),
        "model": grader.get("model") or grader.get("requested_model"),
        "flagged": sum(counts[name] for name in FLAG_BANDS),
        **{name: counts[name] for name in BAND_NAMES},
    }
