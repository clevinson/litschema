from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

import duckdb
import pytest
from typer.testing import CliRunner

from litschema import cli
from litschema.config import load_config
from litschema.explore.loader import build_store

from .helpers import (
    RUN_B,
    TEST_RUN_ID,
    UNOPENABLE,
    make_unopenable,
    publish_test_run,
    review_test_run,
)


def _reviewed_project(tmp_path: Path) -> tuple[Path, Path]:
    project = tmp_path / "project"
    paper_dir = project / "data" / "papers" / "smith-2024"
    schema_dir = project / "schema"
    paper_dir.mkdir(parents=True)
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
    (paper_dir / "article-metadata.json").write_text(json.dumps({"id": "smith-2024"}))
    publish_test_run(
        paper_dir,
        {
            "article_id": "smith-2024",
            "study_type": "field_trial",
            "crops": ["maize"],
            "sample_size": 12,
        },
    )
    review_test_run(paper_dir, {"sample_size": {"override": {"op": "replace", "value": 18}}})
    (project / "litschema.yaml").write_text(
        'project_root: "."\n'
        'schema_dir: "schema"\n'
        'extraction_schema_file: "agriculture_extraction.yaml"\n'
        'data_dir: "data"\n'
        'article_store_dir: "data/papers"\n'
        'paper_inbox_dir: "papers-inbox"\n'
    )

    return project, paper_dir


def test_loader_reads_per_article_folder_and_review_json(tmp_path: Path) -> None:
    project, _ = _reviewed_project(tmp_path)

    cfg = load_config(project / "litschema.yaml")
    db_path = tmp_path / "layout.duckdb"
    summary = build_store(cfg, db_path=db_path, force_rebuild=True)

    assert summary.extractions_loaded == 1
    assert summary.reviews_applied == 1
    assert summary.overrides_applied == 1

    con = duckdb.connect(str(db_path), read_only=True)
    try:
        row = con.execute("SELECT article_id, sample_size FROM articles").fetchone()
    finally:
        con.close()

    assert row == ("smith-2024", 18)


def test_loader_reads_the_base_run_when_another_is_active(tmp_path: Path) -> None:
    project, paper_dir = _reviewed_project(tmp_path)
    publish_test_run(paper_dir, {"article_id": "smith-2024", "sample_size": 99}, run_id=RUN_B)

    db_path = tmp_path / "layout.duckdb"
    build_store(load_config(project / "litschema.yaml"), db_path=db_path, force_rebuild=True)

    with duckdb.connect(str(db_path), read_only=True) as con:
        assert con.execute("SELECT sample_size FROM articles").fetchone() == (18,)


@pytest.mark.parametrize("cached", [False, True])
@pytest.mark.parametrize("how", ["corrupt", "missing base"])
def test_mcp_stops_on_a_broken_review(tmp_path: Path, how: str, cached: bool) -> None:
    project, paper_dir = _reviewed_project(tmp_path)
    publish_test_run(paper_dir, {"article_id": "smith-2024", "sample_size": 99}, run_id=RUN_B)
    db_path = tmp_path / "layout.duckdb"
    if cached:
        build_store(load_config(project / "litschema.yaml"), db_path=db_path)
        # Age every path so only the break below looks newer than the store.
        for path in [project, *project.rglob("*")]:
            os.utime(path, (1, 1))
        os.utime(db_path, (2, 2))
    if how == "corrupt":
        (paper_dir / "curated.json").write_text("{not json")
    else:
        shutil.rmtree(paper_dir / "extraction-runs" / TEST_RUN_ID)

    result = CliRunner().invoke(
        cli.app,
        ["--config", str(project / "litschema.yaml"), "mcp", "--db-path", str(db_path)],
    )

    assert result.exit_code == 1, result.output
    assert isinstance(result.exception, SystemExit)
    assert f"smith-2024: {paper_dir / 'curated.json'}" in result.output
    assert db_path.exists() == cached


@pytest.mark.parametrize("how", UNOPENABLE)
def test_mcp_stops_on_a_curated_file_that_cannot_be_opened(tmp_path: Path, how: str) -> None:
    project, paper_dir = _reviewed_project(tmp_path)
    make_unopenable(paper_dir / "curated.json", how)

    result = CliRunner().invoke(
        cli.app,
        ["--config", str(project / "litschema.yaml"), "mcp", "--db-path", str(tmp_path / "x.duckdb")],
    )

    assert result.exit_code == 1, result.output
    assert isinstance(result.exception, SystemExit)
    assert f"smith-2024: {paper_dir / 'curated.json'}" in result.output


def test_loader_ignores_a_broken_symlink_in_the_article_folder(tmp_path: Path) -> None:
    project, paper_dir = _reviewed_project(tmp_path)
    cfg = load_config(project / "litschema.yaml")
    build_store(cfg, db_path=tmp_path / "layout.duckdb")
    (paper_dir / "paper.pdf").symlink_to(paper_dir / "nowhere.pdf")
    # Age everything else so the check reaches the symlink.
    for path in [project, *project.rglob("*")]:
        os.utime(path, (1, 1), follow_symlinks=False)

    summary = build_store(cfg, db_path=tmp_path / "layout.duckdb")

    assert summary.extractions_loaded == 1
