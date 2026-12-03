from __future__ import annotations

import csv
import io
import json
from pathlib import Path

from typer.testing import CliRunner

from litschema import cli
from litschema.config import load_config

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
    assert "1 active run(s) extracted against an older schema" in refused.output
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


def test_export_refuses_approved_elements_the_active_run_has_no_link_to(tmp_path: Path) -> None:
    """Approved from one run, then a second run activated: both sets or neither."""
    from .helpers import publish_test_run, review_test_run

    project = _project(tmp_path)
    record = {"article_id": "a", "study_type": "field_trial", "crops": ["maize", "wheat"]}
    article = _write_article(project, "a", record)
    review_test_run(article, {"crops[0]": {}, "study_type": {}})
    publish_test_run(article, record, run_id="01TESTRUN0000000000000000B")
    args = ["--config", str(project / "litschema.yaml"), "export"]

    refused = runner.invoke(cli.app, [*args, "--output", str(tmp_path / "out.jsonl")])

    assert refused.exit_code == 2
    assert "no link to the active run (a)" in refused.output
    assert "--allow-unlinked" in refused.output
    assert not (tmp_path / "out.jsonl").exists()

    audit_file = tmp_path / "audit.jsonl"
    allowed = runner.invoke(
        cli.app,
        [*args, "--allow-unlinked", "--output", str(tmp_path / "out.jsonl"),
         "--audit-output", str(audit_file)],
    )

    assert allowed.exit_code == 0, allowed.output
    assert "unlinked: 1 article(s)" in allowed.output
    exported = json.loads((tmp_path / "out.jsonl").read_text())
    assert exported["crops"] == ["maize", "wheat", "maize"]
    audit = json.loads(audit_file.read_text())
    assert len(audit["unlinked"]) == 1 and audit["unlinked"][0].startswith("crops[")
    # Values outside lists carry across runs.
    assert audit["fields"] == {"study_type": {}}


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
    (key,) = data["elements"]
    data["elements"][key]["origins"][0]["path"] = "crops[7]"
    curated.write_text(json.dumps(data))

    broken = runner.invoke(cli.app, args)
    assert broken.exit_code == 1
    assert "crops[7] does not exist" in broken.output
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
        "sample_size": {"override": {"op": "replace", "value": 18}, "note": "table 1"},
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
        "reviewer": None, "review_note": None,
    }
    assert (rows["sample_size"]["state"], rows["sample_size"]["approved_value"]) == ("corrected", 18)
    assert rows["sample_size"]["review_note"] == "table 1"
    assert rows["crops[0]"]["state"] == "unreviewed"
    # Evidence cited on the list reaches each member.
    assert rows["crops[0]"]["basis"] == "inferred"
    assert rows["crops[1]"]["state"] == "removed"
    assert (rows["crops[2]"]["state"], rows["crops[2]"]["approved_value"]) == ("added", "rice")

    # Every run, scored against the same approvals.
    result = runner.invoke(cli.app, [*args, "--all-runs", "--format", "csv"])
    assert result.exit_code == 0, result.output
    table = list(csv.DictReader(io.StringIO(values.read_text())))
    by_run = {(r["run_id"], r["path"]): r for r in table}
    assert by_run[(second, "sample_size")]["state"] == "verified"
    assert by_run[(second, "sample_size")]["active"] == "false"
    assert by_run[(second, "study_type")]["state"] == "verified"
    assert len({r["run_id"] for r in table}) == 2

    alone = runner.invoke(cli.app, ["--config", str(project / "litschema.yaml"), "export", "--all-runs"])
    assert alone.exit_code == 2
    assert "--all-runs needs --values-output" in alone.output
