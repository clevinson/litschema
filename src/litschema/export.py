"""Export extractions as flat files (`litschema export`).

The data records are the all-data view of `specs/explore/spec.md`: every
active-run value with review corrections applied, error markers skipped,
identifier backfilled. JSONL writes one record per line verbatim; CSV uses the
same schema-driven shaping as the DuckDB columns (scalar slots as plain cells,
multivalued/class-ranged slots as JSON strings).

Provenance and review state go to a separate audit file, one JSONL record per
article, so data rows keep the schema's shape and can't collide with its slots.
"""

from __future__ import annotations

import csv
import json
from dataclasses import dataclass, field
from typing import TextIO

from .bib_metadata import read_bib_metadata
from .config import LitSchemaConfig
from .explore.loader import ReviewedRecord, _derive_columns, _identifier_slot, iter_reviewed_records
from .grading import BAND_NAMES, FLAG_BANDS, band_counts, current_grade
from .reviews import review_progress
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
    unlinked_articles: list[str] = field(default_factory=list)
    unfit_entries: int = 0
    audit: list[dict] = field(default_factory=list)


class StaleRunsError(Exception):
    """Some active runs were extracted against an older schema; nothing was written.

    Their values can lose their column in a CSV shaped by today's schema, and a
    reviewer's correction with them. A changed `article.md` only moves line
    citations, so it warns instead.
    """

    def __init__(self, summary: ExportSummary):
        self.summary = summary
        shown = ", ".join(summary.stale_articles[:5])
        more = len(summary.stale_articles) - 5
        if more > 0:
            shown += f" and {more} more"
        super().__init__(
            f"{len(summary.stale_articles)} active run(s) extracted against an older "
            f"schema ({shown}). Re-extract them, or pass --allow-stale to export "
            f"anyway; --audit-output marks each stale article."
        )


class UnlinkedElementsError(Exception):
    """Some articles hold approved list elements the active run has no link to.

    litschema cannot tell whether the run's own elements are the same things,
    so exporting both could count an element twice. Nothing was written.
    """

    def __init__(self, summary: ExportSummary):
        self.summary = summary
        shown = ", ".join(summary.unlinked_articles[:5])
        more = len(summary.unlinked_articles) - 5
        if more > 0:
            shown += f" and {more} more"
        super().__init__(
            f"{len(summary.unlinked_articles)} article(s) hold approved list elements "
            f"with no link to the active run ({shown}). Link them, activate the run "
            f"they were approved from, or pass --allow-unlinked to export both sets; "
            f"--audit-output marks each unlinked element."
        )


def export_records(
    cfg: LitSchemaConfig,
    fmt: str,
    out: TextIO,
    audit_out: TextIO | None = None,
    *,
    allow_stale: bool = False,
    allow_unlinked: bool = False,
) -> ExportSummary:
    """Write the records to ``out`` and, when given, one audit record per article.

    Drift is checked for every article before anything is written, so a
    refusal leaves both files untouched.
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
        if item.unlinked:
            summary.unlinked_articles.append(item.article_id)
        summary.unfit_entries += len(item.unfit)
        summary.audit.append(audit)

    if summary.stale_articles and not allow_stale:
        raise StaleRunsError(summary)
    if summary.unlinked_articles and not allow_unlinked:
        raise UnlinkedElementsError(summary)

    if fmt == "jsonl":
        for item in items:
            out.write(json.dumps(item.data, ensure_ascii=False, sort_keys=True) + "\n")
    else:
        _write_csv(schema, [item.data for item in items], out)

    if audit_out is not None:
        for audit in summary.audit:
            audit_out.write(json.dumps(audit, ensure_ascii=False, sort_keys=True) + "\n")
    return summary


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
        "unlinked": item.unlinked,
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
