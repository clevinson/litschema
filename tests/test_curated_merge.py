"""Git merges of two branches that each changed one paper's review."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from litschema import cli
from litschema.articles import article_files
from litschema.config import load_config
from litschema.curated import ReviewCorruptError, curated_path, read_curated, validation_problems
from litschema.review_paths import resolve
from litschema.reviews import effective_extraction, read_reviews, unreview_subtree, upsert_review
from litschema.runs import run_files

from .helpers import RUN_B, TEST_RUN_ID, publish_test_run

SCHEMA = """id: https://example.org/m
name: m
prefixes:
  linkml: https://w3id.org/linkml/
imports: [linkml:types]
default_range: string
classes:
  Study:
    tree_root: true
    attributes:
      article_id:
        identifier: true
      title: {}
      tags:
        multivalued: true
      plots:
        range: Plot
        multivalued: true
        inlined_as_list: true
  Plot:
    attributes:
      ph:
        range: float
      crop: {}
      tags:
        multivalued: true
"""

DATA = {
    "article_id": "a",
    "title": "T",
    "tags": ["x", "y"],
    "plots": [{"ph": 6.1, "tags": ["p"]}, {"ph": 7.0}],
}
REMOVE = {"override": {"op": "remove"}}


def _add(value) -> dict:
    return {"override": {"op": "add", "value": value}}


def _git(project: Path, *args: str) -> None:
    identity = ["-c", "user.name=T", "-c", "user.email=t@example.org", "-c", "commit.gpgsign=false"]
    subprocess.run(
        ["git", *identity, *args], cwd=project, check=True, capture_output=True, text=True
    )


def _project(tmp_path: Path):
    """A committed project with runs A and B of one paper, its review based on A."""
    project = tmp_path / "project"
    (project / "schema").mkdir(parents=True)
    (project / "schema" / "m.yaml").write_text(SCHEMA)
    (project / "litschema.yaml").write_text(
        'project_root: "."\nschema_dir: "schema"\nextraction_schema_file: "m.yaml"\n'
        'article_store_dir: "data/papers"\npaper_inbox_dir: "papers-inbox"\n'
    )
    files = article_files(load_config(project / "litschema.yaml", reload=True), "a")
    files.article_dir.mkdir(parents=True)
    files.metadata.write_text(json.dumps({"id": "a"}))
    publish_test_run(files.article_dir, DATA)
    # Run B has the same paths with its records in another order.
    other = {**DATA, "tags": ["y", "x"], "plots": DATA["plots"][::-1]}
    publish_test_run(files.article_dir, other, run_id=RUN_B)
    run = run_files(files, TEST_RUN_ID)
    upsert_review(run, "title", {})
    _git(project, "init", "-q", "-b", "main")
    _git(project, "add", "-A")
    _git(project, "commit", "-qm", "base")
    return project, run


def _merge(project: Path, left, right) -> None:
    for name, change in (("left", left), ("right", right)):
        _git(project, "checkout", "-q", "-b", name, "main")
        change()
        _git(project, "commit", "-qam", name)
    _git(project, "merge", "-q", "--no-edit", "left")


def _cli(project: Path, *args: str):
    return CliRunner().invoke(cli.app, ["--config", str(project / "litschema.yaml"), *args])


@pytest.mark.parametrize(
    "path, entry, label",
    [
        ("tags[1]", REMOVE, "removed tags[1]"),
        ("plots[0].tags[1]", _add("q"), "added plots[0].tags"),
        ("plots[0].crop", _add("maize"), "values plots[0].crop"),
    ],
)
def test_a_merge_across_base_runs_is_reported(tmp_path, path, entry, label) -> None:
    project, run = _project(tmp_path)
    other = run_files(run.article, RUN_B)

    def move_to_b() -> None:
        unreview_subtree(run, "title")
        upsert_review(other, "title", {})

    _merge(project, move_to_b, lambda: upsert_review(run, path, entry))

    stored = json.loads(curated_path(run.article).read_text())
    assert stored["run"] == RUN_B
    problems = validation_problems(run.article)
    assert any(label in p and TEST_RUN_ID in p and RUN_B in p for p in problems), problems
    validated = _cli(project, "validate")
    assert validated.exit_code == 1
    assert label in validated.output
    for act in (read_reviews, effective_extraction):
        with pytest.raises(ReviewCorruptError):
            act(other)
    with pytest.raises(ReviewCorruptError):
        read_curated(run.article)
    exported = _cli(project, "export", "-o", str(tmp_path / "out.jsonl"))
    assert exported.exit_code == 1
    assert label in exported.output
    assert not (tmp_path / "out.jsonl").exists()


def test_branches_on_the_same_run_merge_cleanly(tmp_path) -> None:
    project, run = _project(tmp_path)

    _merge(
        project,
        lambda: upsert_review(run, "plots[0].crop", _add("maize")),
        lambda: upsert_review(run, "tags[2]", _add("z")),
    )

    assert validation_problems(run.article) == []
    assert set(read_reviews(run)) == {"plots[0].crop", "tags[2]", "title"}
    document = effective_extraction(run)
    assert resolve(document, "plots[0].crop") == "maize"
    assert document["tags"] == ["x", "y", "z"]
    validated = _cli(project, "validate")
    assert "1/1 curated files sound" in validated.output
