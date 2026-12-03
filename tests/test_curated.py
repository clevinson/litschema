"""The version 2 curated file: storage and validation against a base run."""

from __future__ import annotations

import json
import re

import pytest

from litschema.curated import (
    Curated,
    ReviewCorruptError,
    base_run,
    curated_path,
    read_curated,
    review_run,
    structural_problems,
    validation_problems,
    write_curated,
)

from .helpers import RUN_B, TEST_RUN_ID, UNOPENABLE, make_run, make_unopenable


def _put(article_run, **parts) -> None:
    payload = {"version": 2, "run": TEST_RUN_ID, "values": {}, "removed": [], "added": []}
    payload.update(parts)
    curated_path(article_run.article).write_text(json.dumps(payload))


def test_the_file_round_trips_in_the_spec_shape(tmp_path):
    run = make_run(tmp_path, {"article_id": "a", "site": {"country": "CA"}, "tags": ["x", "y"]})
    write_curated(
        run.article,
        Curated(
            run=TEST_RUN_ID,
            values={"site.country": {"value": "Canada", "source": TEST_RUN_ID}},
            removed={"tags[1]": {}},
            added=[{"list": "tags", "value": "z"}],
        ),
    )
    assert json.loads(curated_path(run.article).read_text()) == {
        "version": 2,
        "run": TEST_RUN_ID,
        "values": {"site.country": {"value": "Canada", "source": TEST_RUN_ID}},
        "removed": [{"path": "tags[1]"}],
        "added": [{"list": "tags", "value": "z"}],
    }
    assert validation_problems(run.article) == []
    assert read_curated(run.article).removed == {"tags[1]": {}}


@pytest.mark.parametrize(
    "payload",
    [
        "{not json",
        '{"version": 1, "elements": {}, "values": {}}',
        '{"version": 2, "values": {}, "removed": [], "added": []}',
        '{"version": 2, "run": "../x", "values": {}, "removed": [], "added": []}',
    ],
)
def test_a_bad_file_is_never_empty(tmp_path, payload):
    run = make_run(tmp_path, {"article_id": "a"})
    curated_path(run.article).write_text(payload)
    with pytest.raises(ReviewCorruptError):
        review_run(run.article)
    assert curated_path(run.article).read_text() == payload


def test_a_missing_base_run_is_an_error_not_a_fallback(tmp_path):
    run = make_run(tmp_path, {"article_id": "a", "t": 1})
    write_curated(
        run.article, Curated(run="01GONE", values={"t": {"value": 1, "source": "01GONE"}})
    )
    with pytest.raises(ReviewCorruptError):
        review_run(run.article)


@pytest.mark.parametrize(
    "change, message",
    [
        (dict(values={"t": {"value": 1, "source": "OTHER"}}), "source"),
        (dict(values={"t": {"value": 1, "source": TEST_RUN_ID, "note": "n"}}), "unknown"),
        (dict(values={"t": {"value": 1}}), "source"),
        (dict(values={"tags": {"value": ["x"], "source": TEST_RUN_ID}}), "list"),
        (dict(values={"tags[9]": {"value": "x", "source": TEST_RUN_ID}}), "tags[9]"),
        (dict(removed={"t": {}}), "list item"),
        (
            dict(
                removed={"tags[0]": {}},
                values={"tags[0]": {"value": "x", "source": TEST_RUN_ID}},
            ),
            "removed",
        ),
    ],
)
def test_validation_names_each_problem(tmp_path, change, message):
    run = make_run(tmp_path, {"article_id": "a", "t": 1, "tags": ["x", "y"]})
    _put(
        run,
        values=change.get("values", {}),
        removed=[{"path": p, **m} for p, m in change.get("removed", {}).items()],
    )
    assert any(message in p for p in validation_problems(run.article))


def test_a_null_list_is_not_both_approved_and_added_to(tmp_path):
    run = make_run(tmp_path, {"article_id": "a", "tags": None})
    approved = {"tags": {"value": None, "source": TEST_RUN_ID}}
    added = [{"list": "tags", "value": "x"}]
    _put(run, values=approved)
    assert validation_problems(run.article) == []
    _put(run, added=added)
    assert validation_problems(run.article) == []

    _put(run, values=approved, added=added)

    assert validation_problems(run.article) == ["added tags is also approved as empty in values"]


def test_an_empty_file_is_deleted(tmp_path):
    run = make_run(tmp_path, {"article_id": "a"})
    curated_path(run.article).write_text("{}")
    write_curated(run.article, Curated(run=TEST_RUN_ID))
    assert not curated_path(run.article).exists()


def test_no_file_means_no_base_run_and_the_active_run_reviews(tmp_path):
    run = make_run(tmp_path, {"article_id": "a"})
    assert base_run(run.article) is None
    assert not read_curated(run.article)
    assert review_run(run.article) == run


def test_review_run_is_the_base_run_even_when_another_is_active(tmp_path):
    run = make_run(tmp_path, {"article_id": "a", "t": 1})
    make_run(tmp_path, {"article_id": "a", "t": 2}, RUN_B)
    _put(run, values={"t": {"value": 1, "source": TEST_RUN_ID}})
    assert review_run(run.article).run_id == TEST_RUN_ID


@pytest.mark.parametrize(
    "extraction, run_id",
    [
        ({"article_id": "a", "error": True, "reason": "bad pdf"}, RUN_B),
        (None, "01UNPUBLISHED"),
    ],
)
def test_an_error_or_unpublished_base_run_is_corrupt(tmp_path, extraction, run_id):
    run = make_run(tmp_path, {"article_id": "a"})
    if extraction:
        make_run(tmp_path, extraction, run_id)
    _put(run, run=run_id)
    with pytest.raises(ReviewCorruptError):
        base_run(run.article)


def test_an_unsupported_version_says_so(tmp_path):
    run = make_run(tmp_path, {"article_id": "a"})
    _put(run, version=1)
    with pytest.raises(ReviewCorruptError, match="unsupported"):
        read_curated(run.article)


@pytest.mark.parametrize(
    "change, message",
    [
        (dict(values=[]), "values"),
        (dict(removed={}), "removed"),
        (dict(added={}), "added"),
        (dict(extra=1), "unknown"),
        (dict(values={"t": {"source": TEST_RUN_ID}}), "value"),
        (dict(values={"t": {"value": 1, "source": "OTHER"}}), "source"),
        (dict(values={"[": {"value": 1}}), "path"),
        (dict(removed=[{"path": "tags[0]", "x": 1}]), "unknown"),
        (dict(removed=[{"path": "t"}]), "list item"),
        (dict(added=[{"list": "tags"}]), "value"),
        (dict(added=[{"list": "tags", "value": 1, "x": 1}]), "unknown"),
        (dict(added=[{"list": "tags", "value": 1, "reviewer": ""}]), "reviewer"),
        (dict(removed=[{"path": "a[0]"}], values={"a[0].b": {"value": 1}}), "removed"),
        (dict(removed=[{"path": "a[0]"}], added=[{"list": "a[0].c", "value": 1}]), "removed"),
    ],
)
def test_read_rejects_structural_problems(tmp_path, change, message):
    run = make_run(tmp_path, {"article_id": "a"})
    _put(run, **change)
    with pytest.raises(ReviewCorruptError, match=message):
        read_curated(run.article)
    assert any(message in p for p in validation_problems(run.article))


def test_structural_problems_work_on_a_value_in_memory():
    curated = Curated(run="R", values={"a": {"value": 1}}, removed={"a[0]": {}})
    assert structural_problems(curated) == []
    curated.removed["a[0].b"] = {}
    assert structural_problems(curated)


def test_a_value_may_fill_a_property_the_run_left_out(tmp_path):
    run = make_run(tmp_path, {"article_id": "a", "site": {}})
    _put(run, values={"site.country": {"value": "CA"}})
    assert validation_problems(run.article) == []


def test_a_value_under_a_missing_parent_is_a_problem(tmp_path):
    run = make_run(tmp_path, {"article_id": "a"})
    _put(run, values={"site.country": {"value": "CA"}})
    assert any("site.country" in p for p in validation_problems(run.article))


def test_a_removed_path_must_resolve(tmp_path):
    run = make_run(tmp_path, {"article_id": "a", "tags": ["x"]})
    _put(run, removed=[{"path": "tags[3]"}])
    assert any("tags[3]" in p for p in validation_problems(run.article))


def test_added_list_must_be_a_list_or_a_missing_property(tmp_path):
    run = make_run(tmp_path, {"article_id": "a", "t": 1, "site": {}})
    _put(
        run,
        added=[
            {"list": "t", "value": 1},
            {"list": "site.tags", "value": "x"},
            {"list": "nope.tags", "value": "x"},
        ],
    )
    problems = validation_problems(run.article)
    assert any("added t is not a list" in p for p in problems)
    assert not any("site.tags" in p for p in problems)
    assert any("nope.tags" in p for p in problems)


def test_a_corrupt_file_is_the_one_problem(tmp_path):
    run = make_run(tmp_path, {"article_id": "a"})
    curated_path(run.article).write_text("{not json")
    assert len(validation_problems(run.article)) == 1


def test_removed_paths_are_sorted_on_disk_and_added_keeps_order(tmp_path):
    run = make_run(tmp_path, {"article_id": "a", "tags": ["x", "y"], "k": ["p"]})
    write_curated(
        run.article,
        Curated(
            run=TEST_RUN_ID,
            removed={"tags[1]": {}, "k[0]": {"reviewer": "me"}},
            added=[{"list": "tags", "value": "b"}, {"list": "tags", "value": "a"}],
        ),
    )
    stored = json.loads(curated_path(run.article).read_text())
    assert stored["removed"] == [{"path": "k[0]", "reviewer": "me"}, {"path": "tags[1]"}]
    assert [a["value"] for a in stored["added"]] == ["b", "a"]


def test_a_source_on_a_missing_property_is_a_problem(tmp_path):
    run = make_run(tmp_path, {"article_id": "a"})
    _put(run, values={"z": {"value": 1, "source": TEST_RUN_ID}})
    assert any("z" in p and "source" in p for p in validation_problems(run.article))


@pytest.mark.parametrize(
    "change",
    [
        dict(values={".t": {"value": 1}}),
        dict(values={"tags[01]": {"value": 1}}),
        dict(removed=[{"path": "tags[01]"}]),
        dict(added=[{"list": ".tags", "value": 1}]),
        dict(added=[{"list": "a.tags[00]", "value": 1}]),
    ],
)
def test_a_path_must_be_in_canonical_form(tmp_path, change):
    run = make_run(tmp_path, {"article_id": "a"})
    _put(run, **change)
    with pytest.raises(ReviewCorruptError, match="canonical"):
        read_curated(run.article)


@pytest.mark.parametrize("how", UNOPENABLE)
def test_a_file_that_cannot_be_opened_is_corrupt(tmp_path, how):
    files = make_run(tmp_path, {"article_id": "a", "title": "T"}).article
    make_unopenable(curated_path(files), how)

    with pytest.raises(ReviewCorruptError, match=re.escape(str(curated_path(files)))):
        read_curated(files)


@pytest.mark.parametrize("empty", [False, True])
@pytest.mark.parametrize("how", UNOPENABLE)
def test_writing_over_a_file_that_cannot_be_opened_changes_nothing(tmp_path, how, empty):
    run = make_run(tmp_path, {"article_id": "a", "title": "T"})
    path = curated_path(run.article)
    make_unopenable(path, how)

    def snapshot():
        info = path.lstat()
        return info.st_ino, info.st_mode, info.st_size, sorted(path.parent.iterdir())

    before = snapshot()
    values = {} if empty else {"title": {"value": "T", "source": run.run_id}}

    with pytest.raises(ReviewCorruptError):
        write_curated(run.article, Curated(run.run_id, values))

    assert snapshot() == before
