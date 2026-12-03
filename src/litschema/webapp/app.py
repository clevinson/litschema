"""Extraction verification webapp — FastAPI backend.

Usage:
    uv run litschema verify
"""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.request
import webbrowser
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from linkml_runtime.utils.schemaview import SchemaView

from ..article_registry import is_valid_doi, normalize_doi
from ..articles import (
    ArticleFiles,
    InvalidArticleIdError,
    article_files,
    iter_metadata_paths,
    read_article_metadata,
)
from ..bib_metadata import (
    BIB_FIELDS,
    read_bib_metadata,
    update_bib_metadata,
)
from ..config import LitSchemaConfig
from ..curated import base_run, has_curated, read_curated
from ..grading import FLAG_BANDS, GradeCorruptError, band_counts, current_grade, with_bands
from ..ingest.openalex_harvest import RegistryUnavailableError, sync_article
from ..review_paths import InvalidReviewPathError, canonical_review_path
from ..reviews import (
    REVIEW_KEEPS_RUN,
    UNSET,
    NotBaseRunError,
    ReviewContractError,
    ReviewCorruptError,
    StaleItemError,
    decision_entries,
    effective_state,
    read_reviews,
    require_base_run,
    require_expected,
    review_progress,
    unfit_entries,
    unreview_subtree,
    upsert_review,
    validation_problems,
)
from ..runs import RunFiles
from ..schema_resolution import resolve_extraction_schema, root_identifier_path
from .render import render_blocks
from .search import strip_references

STATIC_DIR = Path(__file__).resolve().parent / "static"

app = FastAPI(title="litschema")
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

ORCID_RE = re.compile(r"^\d{4}-\d{4}-\d{4}-\d{3}[0-9X]$")


@app.exception_handler(InvalidArticleIdError)
async def _invalid_article_id_handler(request: Request, exc: InvalidArticleIdError):
    return JSONResponse(status_code=404, content={"detail": str(exc)})


def get_config() -> LitSchemaConfig:
    """FastAPI dependency yielding the active litschema config.

    Tests override via ``app.dependency_overrides[get_config] = ...``
    (the documented FastAPI pattern). Production use must launch through
    ``litschema verify``, which sets ``app.state`` before uvicorn starts.
    """
    try:
        return app.state.litschema_config
    except AttributeError as exc:
        raise RuntimeError(
            "Verification app config is not initialized; launch with "
            "`litschema verify` or override get_config in tests."
        ) from exc


CfgDep = Annotated[LitSchemaConfig, Depends(get_config)]


def _article_meta(cfg: LitSchemaConfig, article_id: str) -> dict:
    """Return the provenance-tagged source metadata for an article id.

    ``editable`` tells the header which render mode to use — everything is
    editable except registry-locked (``doi``) records; an assembled article
    with no metadata yet comes back as an empty editable record.
    """
    manifest = read_article_metadata(article_files(cfg, article_id))
    if not manifest:
        return {}
    meta = read_bib_metadata(manifest) or {"bib_source": "auto"}
    meta["editable"] = meta.get("bib_source") != "doi"
    return meta


def _article_pdf_filename(cfg: LitSchemaConfig, article_id: str) -> str | None:
    """Look up PDF filename from per-article metadata."""
    files = article_files(cfg, article_id)
    if files.pdf.exists():
        return files.pdf.name
    a = read_article_metadata(files)
    if not a:
        return None
    filename = a.get("filename") or a.get("standard_filename")
    if filename:
        return filename
    return None


def _article_pdf_path(cfg: LitSchemaConfig, article_id: str) -> Path | None:
    filename = _article_pdf_filename(cfg, article_id)
    if not filename:
        return None
    files = article_files(cfg, article_id)
    article_pdf = files.article_dir / filename
    if article_pdf.exists():
        return article_pdf
    inbox_pdf = cfg.paper_inbox_dir / filename
    if inbox_pdf.exists():
        return inbox_pdf
    return article_pdf


def _annotation(path: str, entry: dict) -> dict:
    """One stored review entry, in the vocabulary the spec defines.

    The wire shape IS the stored shape — there is no translation layer, so a
    reader of `specs/reviews/spec.md` sees the same names here.
    """
    annotation: dict = {"path": path, "state": "overridden" if entry.get("override") else "verified"}
    if entry.get("override") is not None:
        annotation["override"] = entry["override"]
    if entry.get("reviewer") is not None:
        annotation["reviewer"] = entry["reviewer"]
    return annotation


@dataclass
class _ReviewBasis:
    """The run a paper's review is based on, if any, and why it can't be used."""

    run: RunFiles | None = None
    error: str | None = None

    def view_only(self, run_id: str | None) -> bool:
        if self.error is not None:
            return True
        return self.run is not None and self.run.run_id != run_id

    def summary(self, run_id: str | None) -> dict:
        return {
            "base_run_id": self.run.run_id if self.run else None,
            "view_only": self.view_only(run_id),
        }


def _review_basis(files: ArticleFiles) -> _ReviewBasis:
    if not has_curated(files):
        return _ReviewBasis()
    try:
        run = base_run(files)
    except ReviewCorruptError as exc:
        return _ReviewBasis(error=str(exc))
    problems = validation_problems(files)
    return _ReviewBasis(run, problems[0] if problems else None)


def _require_run(cfg: LitSchemaConfig, article_id: str, run_id: str):
    """Resolve an explicit run, 404ing rather than escaping the store."""
    from ..runs import BrokenActiveRunError, run_files

    files = article_files(cfg, article_id)
    try:
        run = run_files(files, run_id)
    except BrokenActiveRunError as exc:
        raise HTTPException(404, str(exc)) from exc
    if not run.run_json.is_file() or not run.extraction.is_file():
        raise HTTPException(404, f"no published run {run_id} for {article_id}")
    return run


def _active_artifact(files: ArticleFiles, name: str, run_id: str | None = None):
    """Path of an artifact inside a run, or None.

    ``run_id`` names the run explicitly; without it the active run is resolved.
    A document must be read through the same run its reviews are written to —
    resolving the pointer independently on each read let the page render one
    run's extraction while writing reviews against another.

    A broken pointer yields None rather than raising, so list and read
    endpoints surface the article as unextracted instead of 500ing the listing.
    """
    from ..runs import BrokenActiveRunError, active_run, run_files

    if run_id is not None:
        try:
            run = run_files(files, run_id)
        except BrokenActiveRunError:
            return None
        return getattr(run, name) if run.run_json.is_file() else None
    try:
        run = active_run(files)
    except BrokenActiveRunError:
        return None
    if run is None:
        return None
    return getattr(run, name)


def _extraction_confidence(files: ArticleFiles, run=None) -> float | None:
    """The extractor's overall self-rated confidence from agent-reasoning.json."""
    reasoning_path = run.reasoning if run is not None else _active_artifact(files, "reasoning")
    if reasoning_path is None or not reasoning_path.exists():
        return None
    try:
        reasoning = json.loads(reasoning_path.read_bytes())
    except ValueError:
        return None
    value = reasoning.get("confidence") if isinstance(reasoning, dict) else None
    return value if isinstance(value, (int, float)) else None


def _leaf_paths(obj, base_path: str = "") -> list[str]:
    """Return reviewable extraction leaf paths in verifier path syntax."""
    if obj is None or not isinstance(obj, (dict, list)):
        return [base_path] if base_path else []
    if isinstance(obj, list):
        paths = []
        for idx, item in enumerate(obj):
            paths.extend(_leaf_paths(item, f"{base_path}[{idx}]"))
        return paths

    paths = []
    for key, value in obj.items():
        if not base_path and key == "article_id":
            continue
        child_path = f"{base_path}.{key}" if base_path else key
        paths.extend(_leaf_paths(value, child_path))
    return paths


def _run_summary_for(run) -> dict | None:
    """What produced this run, for display.

    Takes an already-resolved run rather than resolving the pointer itself, so
    every field a listing entry reports describes the same run. The run id is
    opaque by contract, so it identifies but does not inform — a reviewer
    judging an extraction wants to know what produced it and when; the id is
    carried along only because run-level CLI commands take it.
    """
    if run is None:
        return None
    try:
        record = run.read_run_json()
    except (OSError, ValueError):
        return {"run_id": run.run_id}
    if not isinstance(record, dict):
        return {"run_id": run.run_id}
    agent = record.get("agent")
    if not isinstance(agent, dict):
        agent = {}
    return {
        "run_id": run.run_id,
        "created_at": record.get("created_at"),
        "provider": agent.get("provider"),
        "model": agent.get("model"),
        "effort": agent.get("effort"),
        "harness": agent.get("harness"),
    }


def _grade_summary(run) -> tuple[dict | None, str | None]:
    """Band counts from the run's current grade, and any error reading it."""
    if run is None:
        return None, None
    try:
        status = current_grade(run)
    except (GradeCorruptError, OSError) as exc:
        return None, str(exc)
    grade = status.grade
    if grade is None:
        return None, None
    counts = band_counts(grade)
    grader = grade.get("grader") or {}
    return {
        "grade_id": grade.get("grade_id"),
        "created_at": grade.get("created_at"),
        "model": grader.get("model") or grader.get("requested_model"),
        "flags": sum(counts[name] for name in FLAG_BANDS),
        "low": counts["low"],
        "medium": counts["medium"],
        "cannot_verify": counts["cannot_verify"],
    }, None


def _count_unattributed(cfg: LitSchemaConfig) -> int:
    """Review decisions carrying no reviewer, across every article."""
    total = 0
    for metadata_path in iter_metadata_paths(cfg):
        files = article_files(cfg, metadata_path.parent.name)
        if validation_problems(files):
            continue
        entries = decision_entries(read_curated(files))
        total += sum(1 for entry in entries if not entry.get("reviewer"))
    return total


REQUIRE_REVIEWER_KEY = "require_reviewer"


def _require_reviewer(cfg: LitSchemaConfig) -> bool:
    """Whether this project demands attribution on every review.

    Read from config on each request rather than cached: the file is the
    authority, and it may be edited by hand or arrive through a pull while the
    server is running.
    """
    import yaml

    try:
        raw = yaml.safe_load(cfg.config_path.read_text()) or {}
    except (OSError, yaml.YAMLError):
        return False
    return bool(raw.get(REQUIRE_REVIEWER_KEY, False))


def _set_require_reviewer(cfg: LitSchemaConfig, value: bool) -> None:
    """Write the policy into the project config, preserving everything else.

    Rewritten key-by-key rather than dumped wholesale so unknown keys, which
    the config contract preserves for domain repositories, survive untouched.
    """
    import yaml

    raw = yaml.safe_load(cfg.config_path.read_text()) or {}
    if value:
        raw[REQUIRE_REVIEWER_KEY] = True
    else:
        raw.pop(REQUIRE_REVIEWER_KEY, None)
    tmp = cfg.config_path.with_suffix(".yaml.tmp")
    tmp.write_text(yaml.safe_dump(raw, sort_keys=False, default_flow_style=False))
    tmp.replace(cfg.config_path)


def _resolved_schema(cfg: LitSchemaConfig):
    """The project schema, or None when it cannot be resolved."""
    from ..schema_resolution import resolve_extraction_schema

    try:
        return resolve_extraction_schema(cfg)
    except Exception:
        return None


def _schema_status(files: ArticleFiles, run) -> tuple[str | None, str | None]:
    """How this run stands against the current schema: (unreadable, drifted).

    Two very different situations, which this used to collapse into one string:

    `unreadable` — the schema will not resolve, or the run does not say which
    schema it was extracted against. Nothing about this run can be computed, so
    counts are reported as unknown rather than zero.

    `drifted` — the schema resolves and the run names a hash, they simply
    differ. Everything is still readable: the extraction, the reasoning, and
    the review file all parse, and every count is exactly as true as it was
    before the schema moved. Treating this as a failure blanked an entire
    326-paper project over one added comment line, since the hash is over bytes.

    Only overrides genuinely depend on the schema matching — a changed slot
    range could retype an edit — so that is where drift is enforced (see
    `put_annotation`). Verification needs no schema at all, and the listing
    needs none either. `specs/verifier/spec.md` owns the distinction.
    """
    from ..schema_resolution import schema_hash

    resolved = _resolved_schema(files.cfg)
    if resolved is None:
        return "the project's extraction schema cannot be resolved", None
    try:
        current = schema_hash(files.cfg)
    except OSError:
        return "the project's extraction schema cannot be read", None
    try:
        record = run.read_run_json()
    except (OSError, ValueError):
        return f"run {run.run_id} has an unreadable run.json", None
    if not isinstance(record, dict):
        return f"run {run.run_id} has a run.json that is not an object", None
    recorded = record.get("schema_hash")
    # A run that does not say which schema it was extracted against cannot be
    # judged against one. Treating a missing or malformed hash as "compatible"
    # is the same silent assumption this check exists to remove.
    if not isinstance(recorded, str) or not recorded.strip():
        return f"run {run.run_id} records no usable schema hash", None
    if current != recorded:
        return None, (
            f"run {run.run_id} was extracted against a different schema "
            f"({recorded[:14]}…, now {current[:14]}…)"
        )
    return None, None


def _schema_blocker(files: ArticleFiles, run) -> str | None:
    """Why an override cannot be typed against this run, or None.

    Both halves block an edit: an unresolvable schema switches typing off, and
    a drifted one could type the edit against a slot the run never used.
    """
    unreadable, drifted = _schema_status(files, run)
    return unreadable or drifted


def _identifier_paths(files: ArticleFiles, run) -> set[str]:
    """The root record's identifier, which is the article's ID and not review
    work. Every other identifier is reviewed like any value.

    Excludes nothing when the schema cannot be resolved.
    """
    try:
        resolved = resolve_extraction_schema(files.cfg)
    except Exception:
        return set()
    path = root_identifier_path(resolved.view, resolved.root_class)
    return {path} if path else set()


def _article_progress(files: ArticleFiles, run, *, review_error: str | None = None) -> dict:
    """Review progress for one already-resolved run.

    ``review_error`` says why the review can't be read, which nulls the counts.

    `specs/reviews/spec.md` owns effective state; this only aggregates. A
    corrupt review file nulls the counts rather than reporting them as zero —
    zero would read as "nothing reviewed yet", which is a different and much
    more comfortable claim than "we cannot tell".
    """
    empty = {
        "n_fields": 0,
        "n_reviewed": 0,
        "n_verified": 0,
        "n_overridden": 0,
        "n_unreviewed": 0,
        "review_progress": 0.0,
        "is_complete": False,
        "review_error": None,
        "schema_error": None,
        "schema_drift": None,
        "source_drift": None,
    }
    reported = ("review_error", "schema_error", "schema_drift", "source_drift")
    if run is None and review_error is None:
        return empty

    def unknown(key: str, message: str, **extra) -> dict:
        """Counts we cannot stand behind are null, never zero.

        Zero reads as "nothing reviewed yet" — a confident claim about the
        work. Null says we cannot tell, which is what is actually true.
        """
        return {
            **{k: None for k in empty if k not in reported},
            **{k: None for k in reported},
            key: message,
            **extra,
        }

    if run is None:
        return unknown("review_error", review_error)

    from ..runs import source_drift as _source_drift

    # Source drift is reported whatever else is wrong: a reviewer reading
    # citations against text the run never saw needs to know first.
    source_drift = _source_drift(files, run)
    schema_error, schema_drift = _schema_status(files, run)
    if schema_error is not None:
        return unknown(
            "schema_error", schema_error, review_error=review_error, source_drift=source_drift
        )
    if review_error is not None:
        return unknown(
            "review_error", review_error, schema_drift=schema_drift, source_drift=source_drift
        )
    # Drift is reported alongside real counts, not instead of them. The run is
    # fully readable; only editing it is gated, and that gate lives on the
    # write path where the risk actually is.
    try:
        progress = review_progress(run, exclude=_identifier_paths(files, run))
    except ReviewCorruptError as exc:
        return unknown(
            "review_error", str(exc), schema_drift=schema_drift, source_drift=source_drift
        )
    return {
        **progress,
        "review_error": None,
        "schema_error": None,
        "schema_drift": schema_drift,
        "source_drift": source_drift,
    }


#: LinkML scalar range -> editor "kind" reported by /api/schema/fields.
_SCALAR_KINDS = {
    "integer": "integer",
    "float": "float",
    "double": "float",
    "decimal": "float",
    "boolean": "boolean",
}


def _enum_permissible_values(sv: SchemaView, enum_name: str) -> list[dict]:
    enum = sv.get_enum(enum_name)
    if not enum:
        return []
    values = []
    for value, pv in (enum.permissible_values or {}).items():
        values.append(
            {
                "value": value,
                "description": getattr(pv, "description", None) or "",
            }
        )
    return values


def _schema_field_metadata(cfg: LitSchemaConfig) -> dict:
    """Return editor metadata keyed by verifier path pattern.

    ``classes`` lists each object's simple fields, keyed the same way.
    Multivalued path components use [] so the frontend can normalize
    concrete paths such as experiments[0].treatments[1].type.
    """
    extraction_schema = resolve_extraction_schema(cfg)
    sv = extraction_schema.view
    root_class = extraction_schema.root_class
    classes = set(sv.all_classes())
    enums = set(sv.all_enums())
    fields: dict[str, dict] = {}
    simple_fields: dict[str, list[str]] = {}
    root_identifier = root_identifier_path(sv, root_class)

    def walk(class_name: str, base_path: str = "", stack: tuple[str, ...] = ()) -> None:
        if class_name in stack:
            return
        simple = simple_fields.setdefault(base_path, [])
        for slot in sv.class_induced_slots(class_name):
            slot_path = f"{base_path}.{slot.name}" if base_path else slot.name
            path_pattern = f"{slot_path}[]" if slot.multivalued else slot_path
            slot_range = slot.range
            if slot_range not in classes and slot_path != root_identifier:
                simple.append(slot.name)
            if slot_range in enums:
                fields[path_pattern] = {
                    "kind": "enum",
                    "range": slot_range,
                    "multivalued": bool(slot.multivalued),
                    "permissible_values": _enum_permissible_values(sv, slot_range),
                }
            elif slot_range in classes:
                walk(
                    slot_range,
                    path_pattern if slot.multivalued else slot_path,
                    (*stack, class_name),
                )
            else:
                fields[path_pattern] = {
                    "kind": _SCALAR_KINDS.get(slot_range or "string", "string"),
                    "range": slot_range or "string",
                    "multivalued": bool(slot.multivalued),
                }

    walk(root_class)
    return {"root_class": root_class, "fields": fields, "classes": simple_fields}


def _normalize_orcid_id(orcid_id: str) -> str:
    """Return a canonical ORCID iD or raise 400."""
    value = re.sub(r"^https?://orcid\.org/", "", orcid_id.strip(), flags=re.IGNORECASE).rstrip("/")
    value = value.upper()
    if not ORCID_RE.match(value):
        raise HTTPException(400, "Invalid ORCID iD")
    return value


def _orcid_display_name(person: dict) -> str | None:
    """Extract a readable public name from an ORCID person payload."""
    name = (person.get("name") or {}) if isinstance(person, dict) else {}
    credit = ((name.get("credit-name") or {}).get("value") or "").strip()
    given = ((name.get("given-names") or {}).get("value") or "").strip()
    family = ((name.get("family-name") or {}).get("value") or "").strip()
    if credit:
        return credit
    full = " ".join(part for part in [given, family] if part).strip()
    return full or None


@app.get("/", response_class=HTMLResponse)
async def index():
    return (STATIC_DIR / "index.html").read_text()


def _read_valid_extraction(files: ArticleFiles, run=None) -> dict | None:
    """Return the parsed extraction JSON, or None if absent, invalid, or errored."""
    extraction_path = run.extraction if run is not None else _active_artifact(files, "extraction")
    if extraction_path is None or not extraction_path.exists():
        return None
    try:
        data = json.loads(extraction_path.read_text())
    except json.JSONDecodeError:
        return None
    # Share the publisher's predicate. Testing `data.get("error")` for
    # truthiness hid any extraction whose schema defines an `error` slot — a
    # measurement error of 0.42 made the whole document read as unextracted.
    from ..runs import is_error_marker

    if not isinstance(data, dict) or is_error_marker(data):
        return None
    return data


@app.get("/api/articles")
async def list_articles(cfg: CfgDep):
    """List all assembled articles; extracted ones carry review progress.

    Articles without a (valid) extraction still appear so the verifier can
    show their header and PDF with a "not yet extracted" placeholder.
    Missing markdown never excludes an article — the PDF tab still works.
    """
    articles = []
    for metadata_path in iter_metadata_paths(cfg):
        article_id = metadata_path.parent.name
        files = article_files(cfg, article_id)
        # Look up bibliographic fields from article metadata.
        bib = _article_meta(cfg, article_id)
        entry = {
            "article_id": article_id,
            "doi": bib.get("doi"),
            "title": bib.get("title"),
            "year": bib.get("year"),
            "journal": bib.get("journal"),
            "authors": bib.get("authors", []),
            "corporate_author": bib.get("corporate_author"),
            "bib_source": bib.get("bib_source"),
        }

        # One snapshot of the active run per article. Resolving the pointer
        # separately for the extraction, the progress, the confidence, and the
        # provenance let a listing entry combine data from one run with
        # metadata from another if activation moved mid-request.
        from ..runs import BrokenActiveRunError as _Broken
        from ..runs import active_run as _active_run

        try:
            run = _active_run(files)
            run_error = None
        except _Broken as exc:
            run, run_error = None, str(exc)

        # Progress describes the base run; a broken pointer can't hide it.
        basis = _review_basis(files)
        progress = _article_progress(files, basis.run or run, review_error=basis.error)
        if run_error and basis.run is None and basis.error is None:
            progress["review_error"] = run_error
        entry.update({**progress, **basis.summary(run.run_id if run else None)})

        data = None if run is None else _read_valid_extraction(files, run)
        if data is None:
            entry.update(
                {
                    "has_extraction": False,
                    "confidence": None,
                    "n_setups": 0,
                    "active_run_id": None,
                    "active_run": None,
                    "grade": None,
                    "grade_error": None,
                }
            )
        else:
            setups = data.get("experimental_setups") or []
            run_summary = _run_summary_for(run)
            grade, grade_error = _grade_summary(run)
            entry.update(
                {
                    "grade": grade,
                    "grade_error": grade_error,
                    "has_extraction": True,
                    "confidence": _extraction_confidence(files, run),
                    "study_types": data.get("study_types", []),
                    "focus_areas": data.get("focus_areas", []),
                    "document_type": data.get("document_type"),
                    "n_setups": len(setups),
                    "active_run_id": (run_summary or {}).get("run_id"),
                    "active_run": run_summary,
                }
            )
        articles.append(entry)

    return {"articles": articles, "total": len(articles)}


@app.get("/api/schema/fields")
async def get_schema_fields(cfg: CfgDep):
    """Return schema-driven field editor metadata for the verifier."""
    try:
        return _schema_field_metadata(cfg)
    except Exception as exc:
        raise HTTPException(404, "schema metadata unavailable") from exc


@app.get("/api/orcid/{orcid_id}")
async def get_orcid_profile(orcid_id: str):
    """Resolve an ORCID iD to a public profile name."""
    canonical_id = _normalize_orcid_id(orcid_id)
    request = urllib.request.Request(
        f"https://pub.orcid.org/v3.0/{canonical_id}/person",
        headers={
            "Accept": "application/json",
            "User-Agent": "litschema-verifier/0.1",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=8) as response:
            person = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            raise HTTPException(404, "User not found") from exc
        raise HTTPException(502, "ORCID lookup failed") from exc
    except Exception as exc:
        raise HTTPException(502, "ORCID lookup failed") from exc

    name = _orcid_display_name(person)
    if not name:
        raise HTTPException(404, "User not found")
    return {"orcid": canonical_id, "name": name, "url": f"https://orcid.org/{canonical_id}"}


@app.get("/api/article/{article_id}")
async def get_article(article_id: str, cfg: CfgDep, run_id: str | None = None):
    """Return a run's raw extraction JSON for an article.

    Raw, not effective: the document view renders the review overlay itself so
    it can show what the agent said alongside what a human changed it to.

    ``run_id`` pins the read to one run, so the payload on screen is the one
    the reviewer's annotations will be written against; omitted, the active
    run is used.
    """
    path = _active_artifact(article_files(cfg, article_id), "extraction", run_id)
    if path is None or not path.exists():
        raise HTTPException(404, f"No extraction for {article_id}")
    return json.loads(path.read_text())


@app.get("/api/bibliography/{article_id}")
async def get_bibliography(article_id: str, cfg: CfgDep):
    """Return provenance-tagged source metadata for the verify header."""
    meta = _article_meta(cfg, article_id)
    if not meta:
        raise HTTPException(404, f"Unknown article {article_id}")
    return meta


@app.put("/api/bibliography/{article_id}")
async def put_bibliography(article_id: str, request: Request, cfg: CfgDep):
    """Apply a human edit to the verify header; provenance becomes 'manual'.

    Accepts a partial record of BIB_FIELDS. ``null`` clears a field.
    Header metadata lives in the article manifest; header edits never
    touch the curated file (distinct layers; see specs/bib-metadata/spec.md).
    """
    body = await request.json()
    if not isinstance(body, dict):
        raise HTTPException(400, "body must be a JSON object")
    unknown = set(body) - set(BIB_FIELDS)
    if unknown:
        raise HTTPException(400, f"unknown fields: {', '.join(sorted(unknown))}")
    if not body:
        raise HTTPException(400, "no fields to update")

    # An explicit empty string clears the field (same convention as the CLI).
    fields = {key: (None if value == "" else value) for key, value in body.items()}
    if isinstance(fields.get("authors"), str):
        fields["authors"] = [
            n.strip() for n in fields["authors"].split(",") if n.strip()
        ] or None
    if fields.get("year") is not None:
        try:
            fields["year"] = int(fields["year"])
        except (TypeError, ValueError) as exc:
            raise HTTPException(400, "year must be an integer") from exc
    if fields.get("doi") is not None:
        normalized = normalize_doi(str(fields["doi"]))
        if not is_valid_doi(normalized):
            raise HTTPException(400, f"not a valid DOI: {fields['doi']}")
        fields["doi"] = normalized

    files = article_files(cfg, article_id)
    if not files.metadata.exists():
        raise HTTPException(404, f"Unknown article {article_id}")
    block = update_bib_metadata(files, fields, source="manual")
    block["editable"] = True
    return block


@app.post("/api/bibliography/{article_id}/sync")
async def sync_bibliography(article_id: str, cfg: CfgDep):
    """Re-fetch the header from the DOI registry and lock it.

    Overwrites ANY provenance, including ``manual`` — the explicit button
    press (or CLI call) is the consent that batch harvest never has.
    """
    files = article_files(cfg, article_id)
    if not files.metadata.exists():
        raise HTTPException(404, f"Unknown article {article_id}")
    try:
        block = sync_article(cfg, article_id)
    except LookupError as exc:
        raise HTTPException(400, str(exc)) from exc
    except RegistryUnavailableError as exc:
        raise HTTPException(502, "DOI registry unavailable — try again") from exc
    if block is None:
        raise HTTPException(502, "the registry has no usable record for this DOI")
    block["editable"] = False
    return block


def _active_source_drift(files: ArticleFiles) -> str | None:
    """Why the article's text is not what its active run cites, or None.

    An article with no active run, or a broken pointer, has no run to drift
    from; the listing reports the pointer problem itself.
    """
    from ..runs import BrokenActiveRunError, active_run, source_drift

    try:
        run = active_run(files)
    except BrokenActiveRunError:
        return None
    return None if run is None else source_drift(files, run)


@app.get("/api/markdown/{article_id}")
async def get_markdown(article_id: str, cfg: CfgDep):
    """Return raw markdown text for an article, and whether its active run cites it."""
    files = article_files(cfg, article_id)
    path = files.markdown
    if not path.exists():
        raise HTTPException(404, f"No markdown for {article_id}")
    text = path.read_text()
    return {"markdown": strip_references(text), "source_drift": _active_source_drift(files)}


FIGURE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp"}


@app.get("/api/rendered/{article_id}")
async def get_rendered(article_id: str, cfg: CfgDep):
    """Prepared text as sanitized blocks with their source line ranges.

    `source_drift` says when this text is not the one the active run cites, so
    the client can warn before a reviewer reads line numbers against it.
    """
    files = article_files(cfg, article_id)
    path = files.markdown
    if not path.exists():
        raise HTTPException(404, f"No markdown for {article_id}")
    text = strip_references(path.read_text())
    try:
        rendered = render_blocks(text)
    except Exception as exc:  # the client falls back to raw lines
        raise HTTPException(422, f"could not render {article_id}: {exc}") from exc
    return {**rendered, "source_drift": _active_source_drift(files)}


@app.get("/api/figure/{article_id}/{name}")
async def get_figure(article_id: str, name: str, cfg: CfgDep):
    """Serve one extracted figure from the article's figures/ folder."""
    folder = (article_files(cfg, article_id).article_dir / "figures").resolve()
    candidate = (folder / name).resolve()
    if (
        Path(name).name != name
        or candidate.suffix.lower() not in FIGURE_SUFFIXES
        or candidate.parent != folder
        or not candidate.is_file()
    ):
        raise HTTPException(404, f"No figure {name!r} for {article_id}")
    return FileResponse(candidate)


@app.get("/api/pdf/{article_id}")
async def get_pdf(article_id: str, cfg: CfgDep):
    """Serve the PDF file for an article."""
    pdf_path = _article_pdf_path(cfg, article_id)
    if not pdf_path:
        raise HTTPException(404, f"No PDF filename found for {article_id}")
    if not pdf_path.exists():
        raise HTTPException(404, f"PDF not found: {pdf_path.name}")

    return FileResponse(pdf_path, media_type="application/pdf")


@app.get("/api/reasoning/{article_id}")
async def get_reasoning(article_id: str, cfg: CfgDep, run_id: str | None = None):
    """Return per-field extraction reasoning if it exists.

    ``run_id`` pins the read to one run, matching `/api/article`: evidence must
    describe the same extraction the reviewer is looking at.
    """
    path = _active_artifact(article_files(cfg, article_id), "reasoning", run_id)
    if path is None or not path.exists():
        raise HTTPException(404, f"No reasoning for {article_id}")
    return json.loads(path.read_text())


@app.get("/api/grades/{article_id}")
async def get_grades(article_id: str, cfg: CfgDep, run_id: str | None = None):
    """The run's current grade, or null, plus the newer grades ignored as stale.

    Each field carries a derived `band`; version-1 verdicts map onto bands.

    ``run_id`` pins the read like `/api/reasoning`; omitted, the active run.
    """
    from ..runs import BrokenActiveRunError, active_run

    files = article_files(cfg, article_id)
    if run_id is not None:
        run = _require_run(cfg, article_id, run_id)
    else:
        try:
            run = active_run(files)
        except BrokenActiveRunError as exc:
            raise HTTPException(404, str(exc)) from exc
        if run is None:
            raise HTTPException(404, f"No extraction for {article_id}")
    try:
        status = current_grade(run)
    except (GradeCorruptError, OSError) as exc:
        raise HTTPException(409, str(exc)) from exc
    return {
        "run_id": run.run_id,
        "grade": with_bands(status.grade) if status.grade else None,
        "stale": [g.get("grade_id") for g in status.stale],
    }


@app.get("/api/settings")
async def get_settings(cfg: CfgDep):
    """Project-level review settings and the context needed to explain them."""
    from ..cli import _in_git_repo

    shared = _in_git_repo(cfg.project_root)
    return {
        "require_reviewer": _require_reviewer(cfg),
        # A repository is the available signal that the work may be shared,
        # which is what makes attribution matter and backfill risky.
        "in_git_repo": shared,
        "unattributed_reviews": _count_unattributed(cfg),
        "project_name": cfg.project_root.name,
    }


@app.put("/api/settings")
async def put_settings(request: Request, cfg: CfgDep):
    """Update project review policy. Writes litschema.yaml."""
    body = await request.json()
    if not isinstance(body, dict):
        raise HTTPException(400, "body must be a JSON object")
    if REQUIRE_REVIEWER_KEY in body:
        value = body[REQUIRE_REVIEWER_KEY]
        if not isinstance(value, bool):
            raise HTTPException(400, f"{REQUIRE_REVIEWER_KEY} must be true or false")
        try:
            _set_require_reviewer(cfg, value)
        except OSError as exc:
            raise HTTPException(500, f"could not write {cfg.config_path}: {exc}") from exc
    return await get_settings(cfg)


@app.post("/api/reviews/backfill-reviewer")
async def backfill_reviewer(request: Request, cfg: CfgDep):
    """Attribute previously anonymous reviews to a reviewer.

    Only entries with no reviewer are touched. Corrupt curated files are
    skipped, not rewritten.
    """
    from ..reviews import backfill_reviewer as backfill_article

    body = await request.json()
    reviewer = str((body or {}).get("reviewer") or "").strip()
    if not reviewer:
        raise HTTPException(400, "reviewer is required")
    reviewer = _normalize_orcid_id(reviewer)

    updated = 0
    skipped_corrupt = 0
    for metadata_path in iter_metadata_paths(cfg):
        files = article_files(cfg, metadata_path.parent.name)
        try:
            updated += backfill_article(files, reviewer)
        except ReviewCorruptError:
            skipped_corrupt += 1
    return {"updated": updated, "skipped_corrupt": skipped_corrupt, "reviewer": reviewer}


@app.get("/api/curation/{article_id}/{run_id}")
async def get_annotations(article_id: str, run_id: str, cfg: CfgDep):
    """The paper's review as it applies to one explicit run.

    A run other than the base has no decisions and is view only. ``unfit`` maps
    decisions that no longer fit the schema to the reason.
    """
    run = _require_run(cfg, article_id, run_id)
    basis = _review_basis(run.article)
    annotations, unfit = None, {}
    if basis.error is None:
        fields = read_reviews(run)
        annotations = [_annotation(path, entry) for path, entry in sorted(fields.items())]
        schema = _resolved_schema(cfg)
        if schema and not basis.view_only(run_id):
            unfit = unfit_entries(read_curated(run.article), schema)
    return {
        "article_id": article_id,
        "run_id": run_id,
        "annotations": annotations,
        "unfit": unfit,
        "review_error": basis.error,
        **basis.summary(run_id),
    }


@app.put("/api/curation/{article_id}/{run_id}")
async def put_annotation(article_id: str, run_id: str, request: Request, cfg: CfgDep):
    """Upsert one path. No override means verify; an override replaces/removes/adds."""
    run = _require_run(cfg, article_id, run_id)
    body = await request.json()
    if not isinstance(body, dict):
        raise HTTPException(400, "body must be a JSON object")
    # Reject unknown keys rather than ignoring them. A typo or a version-1 name
    # like `override_value` otherwise fell through to an entry with no override
    # at all — recording "the extractor got this right" for a value the caller
    # was trying to correct. Silence is the worst possible answer here.
    unknown = sorted(set(body) - {"path", "override", "reviewer", "expected"})
    if unknown:
        raise HTTPException(400, f"unknown fields: {', '.join(unknown)}")

    field_path = body.get("path")
    if not isinstance(field_path, str) or not field_path.strip():
        raise HTTPException(400, "path is required")

    entry: dict = {}
    override = body.get("override")
    if override is not None:
        if not isinstance(override, dict) or override.get("op") not in ("replace", "remove", "add"):
            raise HTTPException(400, "override.op must be replace, remove, or add")
        unknown_override = sorted(set(override) - {"op", "value"})
        if unknown_override:
            raise HTTPException(400, f"unknown override fields: {', '.join(unknown_override)}")
        entry["override"] = override
    # Attribution is optional: a lone reviewer gains nothing from asserting who
    # they are. When supplied it is normalized so the stored form is canonical.
    reviewer = body.get("reviewer")
    if reviewer and str(reviewer).strip():
        entry["reviewer"] = _normalize_orcid_id(str(reviewer).strip())
    # A policy only the browser respects is not a policy: enforce it here so it
    # binds every caller, including scripts and agents.
    if _require_reviewer(cfg) and "reviewer" not in entry:
        raise HTTPException(
            400,
            "this project requires a reviewer on every review "
            f"(set {REQUIRE_REVIEWER_KEY}: false in litschema.yaml to change that)",
        )

    # The value the caller thinks an added item at this path has; null for none.
    expected = body.get("expected", UNSET)
    # Checked first so schema drift can't hide these refusals.
    try:
        curated = require_base_run(run)
        require_expected(run, field_path, expected)
    except (NotBaseRunError, ReviewCorruptError, StaleItemError) as exc:
        raise HTTPException(409, str(exc)) from exc
    except (InvalidReviewPathError, ReviewContractError) as exc:
        raise HTTPException(400, str(exc)) from exc

    # Any override is judged against the schema: a value by its slot type, a
    # removal by whether that slot is an identifier. Neither is safe once the
    # run's schema identity cannot be established — a changed schema could
    # permit removing what used to be an identifier, or refuse a removal that
    # was legitimate when the run was extracted.
    #
    # Plain verification needs no schema at all: it asserts the agent was right
    # about what is already there. Refusing it too would strand a reviewer
    # mid-audit over a schema edit that never touched the field in front of them.
    schema = _resolved_schema(cfg)
    if entry.get("override") is not None:
        blocker = _schema_blocker(article_files(cfg, article_id), run)
        if blocker is not None:
            if curated.run is not None:
                advice = f"restore the schema to edit again. {REVIEW_KEEPS_RUN.capitalize()}"
            else:
                advice = "restore the schema or re-extract to edit again."
            raise HTTPException(
                409,
                f"cannot judge this override against the run's schema: {blocker}. "
                f"Verification still works; {advice}",
            )

    try:
        fields = upsert_review(run, field_path, entry, schema=schema, expected=expected)
        key = canonical_review_path(field_path)
    except (NotBaseRunError, ReviewCorruptError, StaleItemError) as exc:
        raise HTTPException(409, str(exc)) from exc
    except (InvalidReviewPathError, ReviewContractError) as exc:
        raise HTTPException(400, str(exc)) from exc
    return {
        "annotation": _annotation(key, fields[key]) if key in fields else None,
        "state": effective_state(key, fields),
    }


@app.delete("/api/curation/{article_id}/{run_id}/{field_path:path}")
async def delete_annotation(
    article_id: str,
    run_id: str,
    field_path: str,
    cfg: CfgDep,
    expected: str | None = None,
):
    """Unreview the whole subtree at ``field_path``.

    ``expected`` is JSON: the value the caller thinks an added item there has.
    """
    run = _require_run(cfg, article_id, run_id)
    if not field_path.strip("."):
        raise HTTPException(400, "field path is required")
    try:
        value = UNSET if expected is None else json.loads(expected)
    except ValueError as exc:
        raise HTTPException(400, "expected must be JSON") from exc
    try:
        unreview_subtree(run, field_path, expected=value)
    except (NotBaseRunError, ReviewCorruptError, StaleItemError) as exc:
        raise HTTPException(409, str(exc)) from exc
    except (InvalidReviewPathError, ReviewContractError) as exc:
        raise HTTPException(400, str(exc)) from exc
    return {"unreviewed": canonical_review_path(field_path)}


def run_app(cfg: LitSchemaConfig, *, port: int = 8000, open_browser: bool = True) -> None:
    """Serve the verifier, announcing the URL only once the port is ours.

    Announcing first meant that when the port was already taken — a verifier
    left running for another project, most likely — uvicorn logged a bind error
    and exited while the user had already been sent to http://localhost:<port>,
    where somebody else's project was serving. That is indistinguishable from
    your own project being empty. Even without a collision, the browser could
    beat startup and land on a connection refused.
    """
    import socket

    import uvicorn

    app.state.litschema_config = cfg

    # Claim the port before saying anything, and report the conflict in terms
    # of the fix rather than as a traceback.
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.bind(("127.0.0.1", port))
    except OSError as exc:
        sock.close()
        raise SystemExit(
            f"port {port} is already in use, so litschema verify cannot start "
            f"({exc.strerror}).\nSomething else is serving there — quite possibly "
            f"another `litschema verify`. Stop it, or pick another port with "
            f"`--port {port + 1}`."
        ) from exc
    sock.listen()

    # Warm the schema so the first page load does not pay for it and an
    # unresolvable schema is reported now rather than one article at a time.
    try:
        from ..schema_resolution import resolve_extraction_schema, schema_hash

        resolve_extraction_schema(cfg)
        schema_hash(cfg)
    except Exception as exc:  # noqa: BLE001 - degraded serving is the contract
        # Deliberately not fatal: the verifier still shows headers, PDFs and
        # prepared text for every article, and says per-article why counts are
        # unavailable. Refusing to start would take that away too.
        print(f"warning: the extraction schema could not be resolved ({exc})")
        print("         the verifier will start, but review progress is unavailable")

    print(f"Article store: {cfg.article_store_dir}")
    print(f"Paper inbox: {cfg.paper_inbox_dir}")
    url = f"http://localhost:{port}"
    if open_browser:
        webbrowser.open(url)
    else:
        print(f"Open {url}")

    # Without a bound on graceful shutdown, uvicorn waits forever for open
    # connections to drain, and an idle browser tab holding a keep-alive socket
    # never does — so Ctrl+C appeared to do nothing at all.
    config = uvicorn.Config(app, timeout_graceful_shutdown=5)
    try:
        uvicorn.Server(config).run(sockets=[sock])
    finally:
        sock.close()
