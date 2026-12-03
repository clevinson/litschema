from __future__ import annotations

import csv
import io
import json
import shutil
from pathlib import Path

import pytest
from typer.testing import CliRunner

from litschema import cli
from litschema.config import load_config

from .helpers import UNOPENABLE, make_unopenable

runner = CliRunner()


def _project(tmp_path: Path) -> Path:
    project = tmp_path / "project"
    schema_dir = project / "schema"
    schema_dir.mkdir(parents=True)
    template = (
        Path(__file__).parent.parent
        / "src"
        / "litschema"
        / "templates"
        / "agriculture"
        / "agriculture_extraction.yaml"
    )
    (schema_dir / "agriculture_extraction.yaml").write_text(template.read_text())
    (project / "litschema.yaml").write_text(
        'project_root: "."\n'
        'schema_dir: "schema"\n'
        'extraction_schema_file: "agriculture_extraction.yaml"\n'
        'article_store_dir: "data/papers"\n'
        'paper_inbox_dir: "papers-inbox"\n'
    )
    return project


def _write_article(project: Path, article_id: str, extraction: dict) -> Path:
    from .helpers import publish_test_run

    paper_dir = project / "data" / "papers" / article_id
    paper_dir.mkdir(parents=True, exist_ok=True)
    (paper_dir / "article-metadata.json").write_text(json.dumps({"id": article_id}))
    publish_test_run(paper_dir, extraction)
    return paper_dir


def test_export_jsonl_is_the_reviewed_truth(tmp_path: Path) -> None:
    from .helpers import review_test_run

    project = _project(tmp_path)
    _write_article(
        project,
        "smith-2024",
        {"article_id": "smith-2024", "study_type": "field_trial", "sample_size": 12},
    )
    review_test_run(
        project / "data" / "papers" / "smith-2024",
        {"sample_size": {"override": {"op": "replace", "value": 18}}},
    )
    # Error markers never export.
    _write_article(project, "broken", {"article_id": "broken", "error": True, "reason": "x"})
    # A record missing its identifier gets it backfilled from the dir name.
    _write_article(project, "jones-2023", {"study_type": "meta_analysis"})

    result = runner.invoke(
        cli.app, ["--config", str(project / "litschema.yaml"), "export"]
    )

    assert result.exit_code == 0, result.output
    records = {
        r["article_id"]: r
        for r in (json.loads(line) for line in result.output.splitlines() if line.startswith("{"))
    }
    assert set(records) == {"smith-2024", "jones-2023"}
    assert records["smith-2024"]["sample_size"] == 18  # override applied
    assert records["jones-2023"]["study_type"] == "meta_analysis"


def test_export_csv_shapes_columns_like_the_explore_store(tmp_path: Path) -> None:
    project = _project(tmp_path)
    _write_article(
        project,
        "smith-2024",
        {
            "article_id": "smith-2024",
            "study_type": "field_trial",
            "crops": ["maize", "wheat"],
            "sample_size": 12,
        },
    )
    out_file = tmp_path / "out.csv"

    result = runner.invoke(
        cli.app,
        [
            "--config", str(project / "litschema.yaml"),
            "export", "--format", "csv", "--output", str(out_file),
        ],
    )

    assert result.exit_code == 0, result.output
    rows = list(csv.DictReader(io.StringIO(out_file.read_text())))
    (row,) = rows
    assert row["article_id"] == "smith-2024"
    assert row["sample_size"] == "12"
    assert json.loads(row["crops"]) == ["maize", "wheat"]  # multivalued -> JSON cell
    assert row["experiments"] == ""  # absent slot -> empty cell


def test_export_rejects_unknown_format_and_missing_schema(tmp_path: Path) -> None:
    project = _project(tmp_path)

    bad_fmt = runner.invoke(
        cli.app,
        ["--config", str(project / "litschema.yaml"), "export", "--format", "parquet"],
    )
    assert bad_fmt.exit_code == 2

    (project / "schema" / "agriculture_extraction.yaml").unlink()
    load_config(project / "litschema.yaml", reload=True)
    no_schema = runner.invoke(
        cli.app, ["--config", str(project / "litschema.yaml"), "export"]
    )
    assert no_schema.exit_code == 2
    assert "Traceback" not in no_schema.output


def _audit(project: Path, tmp_path: Path, *extra: str) -> tuple[dict, str]:
    audit_file = tmp_path / "audit.jsonl"
    result = runner.invoke(
        cli.app,
        [
            "--config", str(project / "litschema.yaml"),
            "export", "--format", "csv", "--output", str(tmp_path / "out.csv"),
            "--audit-output", str(audit_file), *extra,
        ],
    )
    assert result.exit_code == 0, result.output
    records = {
        r["article_id"]: r for r in map(json.loads, audit_file.read_text().splitlines())
    }
    return records, result.output


def test_export_audit_reports_review_status_per_article(tmp_path: Path) -> None:
    project = _project(tmp_path)
    record = {"article_id": "x", "study_type": "field_trial", "sample_size": 12}
    done = _write_article(project, "done", {**record, "article_id": "done"})
    part = _write_article(project, "part", {**record, "article_id": "part"})
    _write_article(project, "none", {**record, "article_id": "none"})
    from .helpers import review_test_run

    review_test_run(done, {
        "study_type": {},
        "sample_size": {"override": {"op": "replace", "value": 18}},
    })
    review_test_run(part, {"study_type": {}})

    audit, output = _audit(project, tmp_path)

    # The identifier slot is identity, not review work.
    assert audit["done"]["review"] == {
        "status": "complete", "n_fields": 2, "n_reviewed": 2,
        "n_verified": 1, "n_overridden": 1,
    }
    assert audit["part"]["review"]["status"] == "partial"
    assert audit["none"]["review"]["status"] == "unreviewed"
    assert audit["part"]["fields"] == {"study_type": {}}
    assert "1 complete, 1 partial, 1 unreviewed; 1 with corrections" in output
    rows = {r["article_id"]: r for r in csv.DictReader(io.StringIO((tmp_path / "out.csv").read_text()))}
    assert rows["done"]["sample_size"] == "18"
    assert "status" not in rows["done"]  # data rows keep the schema's shape


def test_export_audit_provenance_comes_from_the_active_run(tmp_path: Path) -> None:
    from .helpers import publish_test_run

    project = _project(tmp_path)
    paper = _write_article(project, "smith-2024", {"article_id": "smith-2024", "sample_size": 1})
    newer = publish_test_run(
        paper, {"article_id": "smith-2024", "sample_size": 2}, run_id="01TESTRUN0000000000000000B"
    )
    run_json = json.loads((newer / "run.json").read_text())
    run_json["agent"] = {"provider": "anthropic", "model": "claude-x"}
    run_json["litschema"] = {"version": "0.1.2"}
    (newer / "run.json").write_text(json.dumps(run_json))
    (paper / "article-metadata.json").write_text(
        json.dumps({"id": "smith-2024", "bib_metadata": {"doi": "10.1/abc", "bib_source": "openalex"}})
    )
    _write_article(project, "no-doi", {"article_id": "no-doi"})

    audit, _ = _audit(project, tmp_path)

    smith = audit["smith-2024"]
    assert smith["run_id"] == "01TESTRUN0000000000000000B"
    assert smith["doi"] == "10.1/abc"
    assert smith["extraction"]["model"] == "claude-x"
    assert smith["extraction"]["litschema_version"] == "0.1.2"
    assert smith["schema_hash"].startswith("sha256:")
    # Missing provenance is null, not a default.
    assert audit["no-doi"]["doi"] is None
    assert audit["no-doi"]["extraction"]["model"] is None
    assert audit["no-doi"]["grade"] is None


def test_export_audit_counts_grade_flags(tmp_path: Path) -> None:
    from litschema.articles import article_files
    from litschema.grading import BANDS, GRADE_VERSION, input_hashes, write_grade
    from litschema.runs import active_run

    project = _project(tmp_path)
    paper = project / "data" / "papers" / "smith-2024"
    paper.mkdir(parents=True)
    (paper / "article.md").write_text("text\n")  # before the run, so the run cites it
    _write_article(project, "smith-2024", {"article_id": "smith-2024", "sample_size": 1})
    cfg = load_config(project / "litschema.yaml", reload=True)
    run = active_run(article_files(cfg, "smith-2024"))
    write_grade(run, {
        "version": GRADE_VERSION, "grade_id": "01G", "article_id": "smith-2024",
        "run_id": run.run_id, "created_at": "2026-10-01T00:00:00+00:00",
        "grader": {"model": "m", "requested_model": "m", "bands": dict(BANDS)},
        "inputs": input_hashes(run),
        "fields": [
            {"path": "sample_size", "confidence": 0.95, "issue": "ok"},
            {"path": "study_type", "confidence": 0.7, "issue": "maybe"},
            {"path": "crops", "confidence": None, "issue": "figure only"},
        ],
        "ungraded": [], "usage": {},
    })

    audit, _ = _audit(project, tmp_path)

    assert audit["smith-2024"]["grade"] == {
        "grade_id": "01G", "model": "m", "flagged": 2,
        "high": 1, "medium": 1, "low": 0, "cannot_verify": 1,
    }


def test_export_is_deterministic_and_hints_at_audit(tmp_path: Path) -> None:
    project = _project(tmp_path)
    _write_article(project, "smith-2024", {"article_id": "smith-2024", "sample_size": 1})
    args = ["--config", str(project / "litschema.yaml"), "export"]

    first = runner.invoke(cli.app, args)
    second = runner.invoke(cli.app, args)

    assert first.output == second.output
    assert "--audit-output" in first.output


# ── stale runs: an older schema or a changed article.md ──────────────────────


def _export(project: Path, tmp_path: Path, *extra: str):
    return runner.invoke(
        cli.app,
        [
            "--config", str(project / "litschema.yaml"),
            "export", "--format", "csv", "--output", str(tmp_path / "out.csv"),
            "--audit-output", str(tmp_path / "audit.jsonl"), *extra,
        ],
    )


def test_export_refuses_a_run_extracted_against_an_older_schema(tmp_path: Path) -> None:
    """A CSV shaped by today's schema has no column for yesterday's slot.

    Renaming `country` to `study_country` made export exit 0 with an empty
    `study_country` column and no `country` column: the value and a reviewer's
    correction were gone and nothing said so. Refusing is the default; the
    flag is the user saying they know.
    """
    from .helpers import publish_test_run

    project = _project(tmp_path)
    paper = project / "data" / "papers" / "old"
    paper.mkdir(parents=True)
    (paper / "article-metadata.json").write_text(json.dumps({"id": "old"}))
    publish_test_run(
        paper,
        {"article_id": "old", "study_type": "field_trial", "country": "Kenya"},
        schema_hash="sha256:the-schema-before-the-rename",
    )
    _write_article(project, "fresh", {"article_id": "fresh", "study_type": "field_trial"})

    refused = _export(project, tmp_path)

    assert refused.exit_code == 2, refused.output
    assert "1 run(s) extracted against an older schema" in refused.output
    assert "old" in refused.output
    assert "--allow-stale" in refused.output
    # Nothing half-written: a refused export leaves no files behind.
    assert not (tmp_path / "out.csv").exists()
    assert not (tmp_path / "audit.jsonl").exists()

    allowed = _export(project, tmp_path, "--allow-stale")

    assert allowed.exit_code == 0, allowed.output
    assert "stale: 1 article(s) on an older schema exported anyway" in allowed.output
    audit = {r["article_id"]: r for r in map(json.loads, (tmp_path / "audit.jsonl").read_text().splitlines())}
    assert "different schema" in audit["old"]["drift"]["schema"]
    assert audit["old"]["drift"]["source"] is None
    assert audit["fresh"]["drift"] == {"schema": None, "source": None}


def test_export_warns_about_a_run_whose_article_text_changed(tmp_path: Path) -> None:
    """Line citations index into the text the run was extracted from.

    Re-converting or editing article.md after the run leaves every `L<n>`
    pointing somewhere else, but the values are still what the run extracted,
    so export warns and writes.
    """
    from .helpers import publish_test_run

    project = _project(tmp_path)
    paper = project / "data" / "papers" / "moved"
    paper.mkdir(parents=True)
    (paper / "article-metadata.json").write_text(json.dumps({"id": "moved"}))
    (paper / "article.md").write_text("# Moved\n\nThe text the run cited.\n")
    publish_test_run(paper, {"article_id": "moved", "study_type": "field_trial"})

    assert _export(project, tmp_path).exit_code == 0

    (paper / "article.md").write_text("# Moved\n\nA fresh conversion with other line numbers.\n")

    warned = _export(project, tmp_path)

    assert warned.exit_code == 0, warned.output
    assert "changed: 1 article(s) whose article.md changed" in warned.output
    (record,) = map(json.loads, (tmp_path / "audit.jsonl").read_text().splitlines())
    assert "article.md changed after run" in record["drift"]["source"]
    assert record["drift"]["schema"] is None


def test_export_summary_refuses_schema_drift_and_counts_source_drift(tmp_path: Path) -> None:
    from litschema.config import load_config as _load
    from litschema.export import ExportSummary, StaleRunsError, export_records

    from .helpers import publish_test_run

    project = _project(tmp_path)
    paper = _write_article(project, "a", {"article_id": "a", "study_type": "field_trial"})
    (paper / "article.md").write_text("new text\n")
    old = project / "data" / "papers" / "old"
    old.mkdir(parents=True)
    (old / "article-metadata.json").write_text(json.dumps({"id": "old"}))
    publish_test_run(
        old, {"article_id": "old", "study_type": "field_trial"}, schema_hash="sha256:older"
    )
    cfg = _load(project / "litschema.yaml", reload=True)

    try:
        export_records(cfg, "jsonl", io.StringIO())
    except StaleRunsError as exc:
        summary: ExportSummary = exc.summary
    else:  # pragma: no cover - the assertion below reports it
        raise AssertionError("export did not refuse a run on an older schema")

    assert summary.stale_articles == ["old"]
    assert (summary.schema_drift, summary.source_drift) == (1, 1)
    out = io.StringIO()
    assert export_records(cfg, "jsonl", out, allow_stale=True).stale_articles == ["old"]
    assert {json.loads(line)["article_id"] for line in out.getvalue().splitlines()} == {"a", "old"}


def _two_runs(tmp_path: Path) -> tuple[Path, Path]:
    """Run A is reviewed; run B is active."""
    from .helpers import RUN_B, publish_test_run, review_test_run

    project = _project(tmp_path)
    schema = project / "schema" / "agriculture_extraction.yaml"
    schema.write_text(
        schema.read_text().replace("      sample_size:\n", "      title: {}\n      sample_size:\n", 1)
    )
    record = {"article_id": "a", "study_type": "field_trial", "title": "Title A"}
    article = _write_article(project, "a", record)
    review_test_run(article, {"title": {}})
    publish_test_run(article, {**record, "title": "Title B"}, run_id=RUN_B)
    return project, article


def _break(article: Path, how: str) -> None:
    from .helpers import TEST_RUN_ID

    if how == "corrupt":
        (article / "curated.json").write_text("{not json")
    elif how == "unsound":
        data = json.loads((article / "curated.json").read_text())
        data["removed"] = [{"path": "crops[7]"}]
        (article / "curated.json").write_text(json.dumps(data))
    else:
        shutil.rmtree(article / "extraction-runs" / TEST_RUN_ID)


BREAKS = pytest.mark.parametrize("how", ["corrupt", "unsound", "missing base"])


def test_export_uses_the_base_run_when_another_is_active(tmp_path: Path) -> None:
    from .helpers import TEST_RUN_ID

    project, _ = _two_runs(tmp_path)

    audit, _ = _audit(project, tmp_path)

    assert audit["a"]["run_id"] == TEST_RUN_ID
    assert audit["a"]["fields"] == {"title": {}}
    assert "unlinked" not in audit["a"]
    (row,) = csv.DictReader(io.StringIO((tmp_path / "out.csv").read_text()))
    assert row["title"] == "Title A"


@BREAKS
def test_export_names_a_paper_with_a_broken_file(tmp_path: Path, how: str) -> None:
    project, article = _two_runs(tmp_path)
    _write_article(project, "0-sound", {"article_id": "0-sound"})
    _break(article, how)

    result = _export(project, tmp_path, "--values-output", str(tmp_path / "values.csv"))

    assert result.exit_code == 1, result.output
    assert isinstance(result.exception, SystemExit)
    (line,) = [line for line in result.output.splitlines() if "curated.json" in line]
    assert "exported" not in result.output
    assert f" a: {article / 'curated.json'}" in line
    for name in ("out.csv", "audit.jsonl", "values.csv"):
        assert not (tmp_path / name).exists()


@pytest.mark.parametrize("how", UNOPENABLE)
def test_export_names_a_paper_whose_file_cannot_be_opened(tmp_path: Path, how: str) -> None:
    project, article = _two_runs(tmp_path)
    make_unopenable(article / "curated.json", how)

    result = _export(project, tmp_path)

    assert result.exit_code == 1, result.output
    assert isinstance(result.exception, SystemExit)
    assert f" a: {article / 'curated.json'}" in result.output
    assert not (tmp_path / "out.csv").exists()
    assert not (tmp_path / "audit.jsonl").exists()


@pytest.mark.parametrize("how", UNOPENABLE)
def test_validate_reports_a_curated_file_that_cannot_be_opened(tmp_path: Path, how: str) -> None:
    project, article = _two_runs(tmp_path)
    make_unopenable(article / "curated.json", how)

    result = runner.invoke(cli.app, ["--config", str(project / "litschema.yaml"), "validate"])

    assert result.exit_code == 1, result.output
    assert f"INVALID: {article / 'curated.json'}" in result.output
    assert "0/1 curated files sound" in result.output


def test_a_failed_export_keeps_the_previous_files(tmp_path: Path) -> None:
    project, article = _two_runs(tmp_path)
    assert _export(project, tmp_path).exit_code == 0
    before = (tmp_path / "out.csv").read_bytes()
    _break(article, "corrupt")

    assert _export(project, tmp_path).exit_code == 1
    assert (tmp_path / "out.csv").read_bytes() == before


def test_export_names_a_paper_with_a_broken_active_pointer(tmp_path: Path) -> None:
    project = _project(tmp_path)
    article = _write_article(project, "a", {"article_id": "a"})
    (article / "active-run.json").write_text("{not json")

    result = _export(project, tmp_path)

    assert result.exit_code == 1, result.output
    assert isinstance(result.exception, SystemExit)
    assert "a: " in result.output
    assert not (tmp_path / "out.csv").exists()


def test_a_reviewed_paper_exports_with_a_broken_active_pointer(tmp_path: Path) -> None:
    project, article = _two_runs(tmp_path)
    (article / "active-run.json").write_text("{not json")
    values = tmp_path / "values.jsonl"

    result = _export(project, tmp_path, "--values-output", str(values))

    assert result.exit_code == 0, result.output
    (row,) = csv.DictReader(io.StringIO((tmp_path / "out.csv").read_text()))
    assert row["title"] == "Title A"


def test_stale_check_judges_the_review_run(tmp_path: Path) -> None:
    from .helpers import RUN_B, TEST_RUN_ID, publish_test_run

    project, article = _two_runs(tmp_path)
    record = {"article_id": "a", "title": "Title B"}
    publish_test_run(article, record, run_id=RUN_B, schema_hash="sha256:older")
    assert _export(project, tmp_path).exit_code == 0

    run_json = article / "extraction-runs" / TEST_RUN_ID / "run.json"
    run_json.write_text(json.dumps({**json.loads(run_json.read_text()), "schema_hash": "sha256:older"}))
    publish_test_run(article, record, run_id=RUN_B)
    assert _export(project, tmp_path).exit_code == 2
    assert _export(project, tmp_path, "--allow-stale").exit_code == 0


def test_allow_stale_leaves_out_and_counts_unfit_values(tmp_path: Path) -> None:
    from .helpers import publish_test_run, review_test_run

    project = _project(tmp_path)
    article = _write_article(project, "a", {"article_id": "a"})
    publish_test_run(
        article, {"article_id": "a", "sample_size": 12}, schema_hash="sha256:older"
    )
    review_test_run(article, {"sample_size": {"override": {"op": "replace", "value": "many"}}})

    result = _export(project, tmp_path, "--allow-stale")

    assert result.exit_code == 0, result.output
    assert "unfit: 1 approved value(s)" in result.output
    (row,) = csv.DictReader(io.StringIO((tmp_path / "out.csv").read_text()))
    assert row["sample_size"] == ""


@pytest.mark.parametrize("how", ["reviewed", "unreviewed", "both"])
def test_the_stale_error_gives_each_paper_its_own_fix(tmp_path: Path, how: str) -> None:
    from .helpers import publish_test_run, review_test_run

    project = _project(tmp_path)
    for article_id in ("done", "todo"):
        if how == ("unreviewed" if article_id == "done" else "reviewed"):
            continue
        article = _write_article(project, article_id, {"article_id": article_id})
        publish_test_run(
            article, {"article_id": article_id, "sample_size": 1}, schema_hash="sha256:older"
        )
        if article_id == "done":
            review_test_run(article, {"sample_size": {}})

    result = _export(project, tmp_path)

    assert result.exit_code == 2
    assert ("Re-extract todo." in result.output) == (how != "reviewed")
    assert result.output.count("Re-extract") == (how != "reviewed")
    kept = "done: the review keeps this run; using a new run means undoing the review first."
    assert (kept in result.output) == (how != "unreviewed")
    assert "--allow-stale" in result.output


def _reviewed_under_a_new_schema(tmp_path: Path) -> tuple[Path, Path, str]:
    """One paper with fitting and unfit decisions, its schema, and the old schema text."""
    from .helpers import review_test_run

    project = _project(tmp_path)
    schema = project / "schema" / "agriculture_extraction.yaml"
    original = schema.read_text().replace(
        "      sample_size:\n", "      country: {}\n      region: {}\n      title: {}\n"
        "      sites:\n        multivalued: true\n      sample_size:\n", 1
    )
    schema.write_text(original)
    article = _write_article(project, "a", {
        "article_id": "a", "study_type": "field_trial", "country": "Kenya", "title": "T",
        "sample_size": 12, "crops": ["maize"], "sites": None, "experiments": [{"soil": {"sand_pct": 4.0}}],
    })
    review_test_run(article, {
        "study_type": {},
        "country": {},
        "title": {"override": {"op": "remove"}},
        "sample_size": {"override": {"op": "replace", "value": 18}},
        "region": {"override": {"op": "add", "value": "North"}},
        "crops[0]": {"override": {"op": "remove"}},
        "crops[1]": {"override": {"op": "add", "value": "rice"}},
        "sites[0]": {"override": {"op": "add", "value": "plot"}},
        "experiments[1]": {"override": {"op": "add", "value": {"soil": {"sand_pct": 9.0}}}},
    }, schema=_schema(project))
    changed = original.replace("      country: {}\n      region: {}\n      title: {}\n"
        "      sites:\n        multivalued: true\n", "", 1)
    changed = changed.replace("      sample_size:\n        range: integer", "      sample_size:\n        range: boolean", 1)
    changed = changed.replace("      sand_pct:\n        range: float", "      sand_pct:\n        range: boolean", 1)
    schema.write_text(changed)
    return project, schema, original


def _values(project: Path, tmp_path: Path, *extra: str) -> tuple[str, dict]:
    values = tmp_path / "values.jsonl"
    result = runner.invoke(cli.app, [
        "--config", str(project / "litschema.yaml"), "export", "--output",
        str(tmp_path / "out.jsonl"), "--values-output", str(values), "--allow-stale", *extra,
    ])
    assert result.exit_code == 0, result.output
    rows = [json.loads(line) for line in values.read_text().splitlines()]
    return result.output, {(r["run_id"], r["path"]): r for r in rows}


def test_the_values_table_leaves_out_values_that_no_longer_fit(tmp_path: Path) -> None:
    project, _, _ = _reviewed_under_a_new_schema(tmp_path)

    output, rows = _values(project, tmp_path)

    assert {path: r["state"] for (_, path), r in rows.items()} == {
        "study_type": "verified",
        "crops[0]": "removed",
        "crops[1]": "added",
        "experiments[0].soil.sand_pct": "unreviewed",
    }
    assert "unfit: 6 approved value(s)" in output


def test_a_removed_item_stays_when_its_field_is_gone(tmp_path: Path) -> None:
    project, schema, _ = _reviewed_under_a_new_schema(tmp_path)
    schema.write_text(schema.read_text().replace("      crops:\n", "      plants:\n", 1))

    _, rows = _values(project, tmp_path)

    crops = {path: r["state"] for (_, path), r in rows.items() if path.startswith("crops")}
    assert crops == {"crops[0]": "removed"}


def test_a_value_returns_when_the_schema_changes_back(tmp_path: Path) -> None:
    project, schema, original = _reviewed_under_a_new_schema(tmp_path)
    before = _values(project, tmp_path)[1]
    schema.write_text(original)

    output, rows = _values(project, tmp_path)

    assert len(rows) == len(before) + 6
    states = {path: (r["state"], r["approved_value"]) for (_, path), r in rows.items()}
    assert states["country"] == ("verified", None)
    assert states["title"] == ("corrected", None)
    assert states["sample_size"] == ("corrected", 18)
    assert states["region"] == ("added", "North")
    assert states["sites[0]"] == ("added", "plot")
    assert states["experiments[1]"] == ("added", {"soil": {"sand_pct": 9.0}})
    assert "unfit" not in output


def test_an_unreviewed_value_is_not_affected(tmp_path: Path) -> None:
    from .helpers import RUN_B, publish_test_run

    project, _, _ = _reviewed_under_a_new_schema(tmp_path)
    article = project / "data" / "papers" / "a"
    publish_test_run(article, {"article_id": "a", "country": "Kenya", "sample_size": 12}, run_id=RUN_B)
    other = _write_article(project, "b", {"article_id": "b", "country": "Kenya"})

    _, rows = _values(project, tmp_path, "--all-runs")

    assert rows[(RUN_B, "country")]["state"] is None
    assert rows[(RUN_B, "sample_size")]["value"] == 12
    assert not (other / "curated.json").exists()
    assert [r["state"] for (_, p), r in rows.items() if r["article_id"] == "b"] == ["unreviewed"]


_ADDED_SLOTS = {
    name: f"      {name}:\n        multivalued: true\n" for name in ("added", "tags")
}


def _with_a_field_named_added(tmp_path: Path) -> tuple[Path, Path]:
    from .helpers import review_test_run

    project = _project(tmp_path)
    schema = project / "schema" / "agriculture_extraction.yaml"
    slots = "".join(_ADDED_SLOTS.values())
    schema.write_text(schema.read_text().replace("      sample_size:\n", slots + "      sample_size:\n", 1))
    article = _write_article(project, "a", {"article_id": "a", "added": ["x"], "tags": ["t"]})
    review_test_run(article, {
        "added[0]": {}, "tags[0]": {}, "tags[1]": {"override": {"op": "add", "value": "new"}},
    }, schema=_schema(project))
    return project, schema


@pytest.mark.parametrize(
    "gone, record, states, unfit",
    [
        (["tags"], {"added": ["x"], "tags": []}, {"added[0]": "verified"}, 2),
        (["added"], {"added": [], "tags": ["t", "new"]},
         {"tags[0]": "verified", "tags[1]": "added"}, 1),
        (["added", "tags"], {"added": [], "tags": []}, {}, 3),
    ],
)
def test_added_entries_are_apart_from_a_field_named_added(
    tmp_path: Path, gone, record, states, unfit
) -> None:
    project, schema = _with_a_field_named_added(tmp_path)
    text = schema.read_text()
    for name in gone:
        assert _ADDED_SLOTS[name] in text
        text = text.replace(_ADDED_SLOTS[name], "", 1)
    schema.write_text(text)

    output, rows = _values(project, tmp_path)

    assert json.loads((tmp_path / "out.jsonl").read_text()) == {"article_id": "a", **record}
    assert {path: r["state"] for (_, path), r in rows.items()} == states
    assert f"unfit: {unfit} approved value(s)" in output


@pytest.mark.parametrize("change", ["deleted", "type"])
@pytest.mark.parametrize("held", [{"tags": None}, {}], ids=["null", "absent"])
def test_a_list_whose_added_items_are_all_unfit_is_left_out(tmp_path: Path, change, held) -> None:
    from .helpers import review_test_run

    project = _project(tmp_path)
    schema = project / "schema" / "agriculture_extraction.yaml"
    slot = _ADDED_SLOTS["tags"]
    original = schema.read_text().replace("      sample_size:\n", slot + "      sample_size:\n", 1)
    schema.write_text(original)
    article = _write_article(project, "a", {"article_id": "a", "crops": None, **held})
    review_test_run(article, {
        "tags[0]": {"override": {"op": "add", "value": "one"}},
        "tags[1]": {"override": {"op": "add", "value": "two"}},
    }, schema=_schema(project))
    new_slot = "" if change == "deleted" else slot + "        range: integer\n"
    schema.write_text(original.replace(slot, new_slot, 1))

    _, rows = _values(project, tmp_path)

    # The null list with no added items stays.
    record = json.loads((tmp_path / "out.jsonl").read_text())
    assert record == {"article_id": "a", "crops": None}
    assert {path: r["state"] for (_, path), r in rows.items()} == {"crops": "unreviewed"}


def _all_rows(project: Path, tmp_path: Path) -> list[dict]:
    values = tmp_path / "values.jsonl"
    result = runner.invoke(
        cli.app,
        ["--config", str(project / "litschema.yaml"), "export", "--output",
         str(tmp_path / "out.jsonl"), "--values-output", str(values), "--all-runs"],
    )
    assert result.exit_code == 0, result.output
    return [json.loads(line) for line in values.read_text().splitlines()]


def test_all_runs_rows_have_no_state_off_the_base(tmp_path: Path) -> None:
    from .helpers import RUN_B, review_test_run

    project, article = _two_runs(tmp_path)
    review_test_run(article, {"crops[0]": {"override": {"op": "add", "value": "rice"}}},
                    schema=_schema(project))

    rows = _all_rows(project, tmp_path)

    b_rows = [r for r in rows if r["run_id"] == RUN_B]
    assert {r["path"] for r in b_rows} == {"study_type", "title"}
    assert all(r["state"] is None and r["approved_value"] is None for r in b_rows)
    a_rows = [r for r in rows if r["run_id"] != RUN_B]
    assert {r["path"]: r["state"] for r in a_rows} == {
        "study_type": "unreviewed", "title": "verified", "crops[0]": "added",
    }
    assert all(r["active"] for r in b_rows) and not any(r["active"] for r in a_rows)
    assert "review_note" not in rows[0]


def test_all_runs_rows_are_unreviewed_without_a_curated_file(tmp_path: Path) -> None:
    from .helpers import RUN_B

    project, article = _two_runs(tmp_path)
    (article / "curated.json").unlink()

    rows = _all_rows(project, tmp_path)

    assert {r["run_id"] for r in rows} > {RUN_B}
    assert {r["state"] for r in rows} == {"unreviewed"}


def test_added_items_stand_in_for_a_null_list_in_value_rows(tmp_path: Path) -> None:
    from .helpers import review_test_run

    project = _project(tmp_path)
    article = _write_article(project, "a", {"article_id": "a", "crops": None})
    review_test_run(article, {"crops[0]": {"override": {"op": "add", "value": "rice"}}},
                    schema=_schema(project))

    assert [(r["path"], r["state"]) for r in _all_rows(project, tmp_path)] == [
        ("crops[0]", "added")
    ]


def _schema(project: Path):
    from litschema.schema_resolution import resolve_extraction_schema

    return resolve_extraction_schema(load_config(project / "litschema.yaml", reload=True))


def test_export_has_no_allow_unlinked_option(tmp_path: Path) -> None:
    result = _export(_project(tmp_path), tmp_path, "--allow-unlinked")

    assert result.exit_code == 2


def test_validate_checks_curated_files(tmp_path: Path) -> None:
    from .helpers import review_test_run

    project = _project(tmp_path)
    article = _write_article(
        project, "a", {"article_id": "a", "study_type": "field_trial", "crops": ["maize"]}
    )
    review_test_run(article, {"crops[0]": {}})
    args = ["--config", str(project / "litschema.yaml"), "validate"]

    sound = runner.invoke(cli.app, args)
    assert sound.exit_code == 0, sound.output
    assert "1/1 curated files sound" in sound.output

    curated = article / "curated.json"
    data = json.loads(curated.read_text())
    data["values"]["crops[7]"] = data["values"].pop("crops[0]")
    curated.write_text(json.dumps(data))

    broken = runner.invoke(cli.app, args)
    assert broken.exit_code == 1
    assert "values crops[7] names nothing in the base run" in broken.output
    assert "0/1 curated files sound" in broken.output


def test_values_output_has_one_row_per_value_with_evidence_and_state(tmp_path: Path) -> None:
    from .helpers import publish_test_run, review_test_run

    project = _project(tmp_path)
    record = {"article_id": "a", "study_type": "field_trial", "sample_size": 12,
              "crops": ["maize", "wheat"]}
    reasoning = {"fields": [
        {"path": ".study_type", "source_lines": "L3", "basis": "stated"},
        {"path": "crops", "source_lines": "L9", "basis": "inferred", "note": "from the title"},
    ]}
    article = project / "data" / "papers" / "a"
    article.mkdir(parents=True)
    (article / "article-metadata.json").write_text(json.dumps({"id": "a"}))
    publish_test_run(article, record, reasoning=reasoning)
    review_test_run(article, {
        "study_type": {},
        "sample_size": {"override": {"op": "replace", "value": 18}},
        "crops[1]": {"override": {"op": "remove"}},
        "crops[2]": {"override": {"op": "add", "value": "rice"}},
    })
    second = "01TESTRUN0000000000000000B"
    publish_test_run(article, {**record, "sample_size": 18}, run_id=second, activate=False)
    values = tmp_path / "values.jsonl"
    args = ["--config", str(project / "litschema.yaml"), "export",
            "--output", str(tmp_path / "out.jsonl"), "--values-output", str(values)]

    result = runner.invoke(cli.app, args)

    assert result.exit_code == 0, result.output
    rows = {r["path"]: r for r in map(json.loads, values.read_text().splitlines())}
    assert list(rows) == ["study_type", "sample_size", "crops[0]", "crops[1]", "crops[2]"]
    assert rows["study_type"] | {"run_id": None, "model": None} == {
        "article_id": "a", "run_id": None, "model": None, "active": True,
        "path": "study_type", "value": "field_trial", "state": "verified",
        "approved_value": None, "basis": "stated", "source_lines": "L3", "note": None,
        "grade_band": None, "grade_confidence": None, "grade_issue": None,
        "reviewer": None,
    }
    assert (rows["sample_size"]["state"], rows["sample_size"]["approved_value"]) == ("corrected", 18)
    assert rows["crops[0]"]["state"] == "unreviewed"
    # Evidence cited on the list reaches each member.
    assert rows["crops[0]"]["basis"] == "inferred"
    assert rows["crops[1]"]["state"] == "removed"
    assert (rows["crops[2]"]["state"], rows["crops[2]"]["approved_value"]) == ("added", "rice")

    # Every run; only the base run's rows have a state.
    result = runner.invoke(cli.app, [*args, "--all-runs", "--format", "csv"])
    assert result.exit_code == 0, result.output
    table = list(csv.DictReader(io.StringIO(values.read_text())))
    by_run = {(r["run_id"], r["path"]): r for r in table}
    assert by_run[(second, "sample_size")]["state"] == ""
    assert by_run[(second, "sample_size")]["active"] == "false"
    assert by_run[(second, "study_type")]["state"] == ""
    assert len({r["run_id"] for r in table}) == 2

    alone = runner.invoke(cli.app, ["--config", str(project / "litschema.yaml"), "export", "--all-runs"])
    assert alone.exit_code == 2
    assert "--all-runs needs --values-output" in alone.output
