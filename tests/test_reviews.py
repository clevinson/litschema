"""Decisions against one base run, and the review state they produce."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from litschema.articles import article_files
from litschema.curated import (
    ReviewCorruptError,
    curated_path,
    read_curated,
    validation_problems,
)
from litschema.review_paths import InvalidReviewPathError, leaf_paths, parse_path
from litschema.reviews import (
    OVERRIDDEN,
    UNREVIEWED,
    VERIFIED,
    NotBaseRunError,
    ReviewContractError,
    StaleItemError,
    backfill_reviewer,
    decision_entries,
    effective_extraction,
    effective_state,
    read_reviews,
    review_progress,
    unfit_entries,
    unreview_subtree,
    upsert_review,
)
from litschema.runs import run_files

from .helpers import RUN_B, TEST_RUN_ID, make_cfg, make_run, publish_test_run

EX = {"article_id": "a", "title": "T", "tags": ["x", "y"], "plots": [{"ph": 6.1}, {"ph": 7.0}]}

NESTED = {
    "article_id": "a",
    "title": "T",
    "tags": ["x", "y"],
    "experiments": [
        {"id": "E1", "ph": 6.1, "yield": 3.2},
        {"id": "E2", "ph": 7.0},
    ],
}

REMOVE = {"override": {"op": "remove"}}


def _add(value) -> dict:
    return {"override": {"op": "add", "value": value}}


def _replace(value) -> dict:
    return {"override": {"op": "replace", "value": value}}


def _stored(run) -> dict:
    return json.loads(curated_path(run.article).read_text())


# ── paths ────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("path", "parts"),
    [
        ("title", ("title",)),
        ("experiments[0]", ("experiments", 0)),
        ("experiments[0].ph", ("experiments", 0, "ph")),
        (".experiments[10].a.b", ("experiments", 10, "a", "b")),
    ],
)
def test_parse_path_accepts_canonical_forms(path, parts) -> None:
    assert parse_path(path) == parts


@pytest.mark.parametrize("bad", ["", ".", "a..b", "a.", "[0]x", "a[b]", "a[]", "[0"])
def test_parse_path_rejects_malformed(bad) -> None:
    with pytest.raises(InvalidReviewPathError):
        parse_path(bad)


def test_leaf_paths_skips_containers() -> None:
    assert leaf_paths({"a": 1, "b": [{"c": 2}], "d": {}}) == ["a", "b[0].c"]


# ── stored decisions ─────────────────────────────────────────────────────────


def test_accept_stores_the_value_and_its_source_run(tmp_path: Path) -> None:
    run = make_run(tmp_path, NESTED)
    assert upsert_review(run, "title", {}) == {"title": {}}
    assert _stored(run) == {
        "version": 2,
        "run": TEST_RUN_ID,
        "values": {"title": {"value": "T", "source": TEST_RUN_ID}},
        "removed": [],
        "added": [],
    }


def test_nested_list_paths_are_stored_as_positions(tmp_path: Path) -> None:
    run = make_run(tmp_path, {"article_id": "a", "outer": [{"inner": [{"v": 1}, {"v": 2}]}]})
    upsert_review(run, "outer[0].inner[1].v", {})
    assert list(_stored(run)["values"]) == ["outer[0].inner[1].v"]
    assert read_reviews(run) == {"outer[0].inner[1].v": {}}


def test_keys_are_written_sorted(tmp_path: Path) -> None:
    run = make_run(tmp_path, {"article_id": "a", "b": 1, "a": 2})
    upsert_review(run, "b", {})
    upsert_review(run, "a", {})
    assert list(_stored(run)["values"]) == ["a", "b"]


def test_correct_stores_a_differing_value(tmp_path: Path) -> None:
    run = make_run(tmp_path, NESTED)
    fields = upsert_review(run, "experiments[0].ph", _replace(6.5))
    assert fields == {"experiments[0].ph": _replace(6.5)}
    assert effective_state("experiments[0].ph", fields) == OVERRIDDEN
    assert effective_state("title", fields) == UNREVIEWED


def test_correcting_back_to_the_runs_value_reads_as_verified(tmp_path: Path) -> None:
    run = make_run(tmp_path, NESTED)
    fields = upsert_review(run, "title", _replace("T"))
    assert fields == {"title": {}}
    assert effective_state("title", fields) == VERIFIED


def test_clearing_a_value_is_a_correction_to_null(tmp_path: Path) -> None:
    run = make_run(tmp_path, NESTED)
    assert upsert_review(run, "title", REMOVE) == {"title": REMOVE}
    assert _stored(run)["values"]["title"] == {"value": None, "source": TEST_RUN_ID}
    assert "title" not in effective_extraction(run)


def test_removing_an_item_drops_every_decision_beneath_it(tmp_path: Path) -> None:
    data = {"article_id": "a", "plots": [{"ph": 1, "tags": ["x", "y"]}, {"ph": 2}]}
    run = make_run(tmp_path, data)
    upsert_review(run, "plots[0].ph", {})
    upsert_review(run, "plots[0].tags[0]", REMOVE)
    upsert_review(run, "plots[0].tags[2]", _add("z"))
    upsert_review(run, "plots[0].depth", _add(5))
    upsert_review(run, "plots[1].ph", {})

    fields = upsert_review(run, "plots[0]", REMOVE)

    assert fields == {"plots[0]": REMOVE, "plots[1].ph": {}}
    assert _stored(run)["removed"] == [{"path": "plots[0]", "run": TEST_RUN_ID}]
    assert _stored(run)["added"] == []
    assert effective_state("plots[0].ph", fields) == OVERRIDDEN


def test_removing_an_object_clears_everything_in_it(tmp_path: Path) -> None:
    data = {"article_id": "a", "site": {"name": "N", "tags": ["x"]}}
    run = make_run(tmp_path, data)
    upsert_review(run, "site.country", _add("CA"))
    upsert_review(run, "site.tags[1]", _add("z"))

    fields = upsert_review(run, "site", REMOVE)

    assert fields == {"site.name": REMOVE, "site.tags[0]": REMOVE}
    assert _stored(run)["added"] == []
    assert effective_extraction(run)["site"] == {"tags": []}


@pytest.mark.parametrize("path", ["experiments[1].ph", "experiments[1]"])
@pytest.mark.parametrize("entry", [{}, _replace(1)])
def test_a_removed_item_must_be_restored_before_review(tmp_path, path, entry) -> None:
    run = make_run(tmp_path, NESTED)
    upsert_review(run, "experiments[1]", REMOVE)
    with pytest.raises(ReviewContractError, match="removed"):
        upsert_review(run, path, entry)


@pytest.mark.parametrize("act", [lambda r, p: upsert_review(r, p, {}), unreview_subtree])
@pytest.mark.parametrize(
    ("whole", "entry", "beneath"),
    [
        ("experiments[1]", REMOVE, "experiments[1].ph"),
        ("experiments[2]", _add({"id": "E3"}), "experiments[2].id"),
    ],
)
def test_nothing_beneath_a_removed_or_added_record_is_decided(
    tmp_path, act, whole, entry, beneath
) -> None:
    run = make_run(tmp_path, NESTED)
    upsert_review(run, whole, entry)
    before = _stored(run)
    with pytest.raises(ReviewContractError, match="separately"):
        act(run, beneath)
    assert _stored(run) == before


@pytest.mark.parametrize("op", ["add", "replace"])
def test_editing_an_added_item_replaces_its_value(tmp_path: Path, op) -> None:
    run = make_run(tmp_path, NESTED)
    upsert_review(run, "experiments[2]", _add({"id": "E3"}))
    upsert_review(run, "experiments[2]", {"override": {"op": op, "value": {"id": "E9"}}})
    assert [e["id"] for e in effective_extraction(run)["experiments"]] == ["E1", "E2", "E9"]


def test_filling_a_blank_field_has_no_source(tmp_path: Path) -> None:
    run = make_run(tmp_path, NESTED)
    path = "experiments[1].yield"
    assert upsert_review(run, path, _add(4.4)) == {path: _add(4.4)}
    assert _stored(run)["values"] == {path: {"value": 4.4, "run": TEST_RUN_ID}}
    assert effective_extraction(run)["experiments"][1] == {"id": "E2", "ph": 7.0, "yield": 4.4}

    assert upsert_review(run, path, _replace(5)) == {path: _add(5)}
    assert _stored(run)["values"] == {path: {"value": 5, "run": TEST_RUN_ID}}

    assert upsert_review(run, path, REMOVE) == {}
    assert not curated_path(run.article).exists()


@pytest.mark.parametrize(
    ("path", "entry", "match"),
    [
        ("experiments[4]", _add({"id": "X"}), "one past the end"),
        ("title", _add("X"), "already exists"),
        ("tags[0]", _add("X"), "already exists"),
        ("missing", {}, "does not resolve"),
        ("missing", _replace("X"), "does not resolve"),
        ("missing", REMOVE, "does not resolve"),
        ("missing.deeper", _add("X"), "does not resolve"),
        ("title[0]", _add("X"), "not a list"),
        ("title.x", _add("X"), "not an object"),
        ("missing[0]", _add("X"), "schema"),
        ("missing", _add(["X"]), "one at a time"),
        ("missing", _add(""), "blank"),
        ("missing", _add("  "), "blank"),
        ("experiments[0]", _replace({"id": "X"}), "container"),
        ("title", _replace(["X"]), "one at a time"),
        ("title", _replace(None), "non-null"),
        ("title", {"override": {"op": "remove", "value": 1}}, "carries a value"),
        ("title", {"reviewer": " "}, "empty reviewer"),
    ],
)
def test_contract_violations_store_nothing(tmp_path: Path, path, entry, match) -> None:
    run = make_run(tmp_path, NESTED)
    with pytest.raises(ReviewContractError, match=match):
        upsert_review(run, path, entry)
    assert not curated_path(run.article).exists()


def test_accepting_a_container_writes_one_entry_per_undecided_leaf(tmp_path: Path) -> None:
    run = make_run(tmp_path, NESTED)
    upsert_review(run, "experiments[0].ph", _replace(6.5))
    upsert_review(run, "experiments[0].yield", REMOVE)
    upsert_review(run, "tags[0]", REMOVE)

    upsert_review(run, "tags", {})
    fields = upsert_review(run, "experiments", {"reviewer": "0000-0002-1825-0097"})

    assert fields == {
        "experiments[0].id": {"reviewer": "0000-0002-1825-0097"},
        "experiments[0].ph": _replace(6.5),
        "experiments[0].yield": REMOVE,
        "experiments[1].id": {"reviewer": "0000-0002-1825-0097"},
        "experiments[1].ph": {"reviewer": "0000-0002-1825-0097"},
        "tags[0]": REMOVE,
        "tags[1]": {},
    }


# ── one base run ─────────────────────────────────────────────────────────────


def test_list_items_are_approved_one_by_one(tmp_path):
    run = make_run(tmp_path, EX)
    upsert_review(run, "tags[0]", {})
    c = read_curated(run.article)
    assert c.run == TEST_RUN_ID
    assert c.values == {"tags[0]": {"value": "x", "source": TEST_RUN_ID}}
    assert effective_state("tags[1]", read_reviews(run)) == UNREVIEWED


def test_checking_the_rest_keeps_a_correction(tmp_path):
    run = make_run(tmp_path, EX)
    upsert_review(run, "tags[0]", {"override": {"op": "replace", "value": "q"}})
    upsert_review(run, "tags", {})
    assert effective_extraction(run)["tags"] == ["q", "y"]


def test_another_run_is_view_only(tmp_path):
    a = make_run(tmp_path, EX)
    upsert_review(a, "title", {})
    before = curated_path(a.article).read_bytes()
    b = make_run(tmp_path, {**EX, "title": "U"}, run_id=RUN_B)
    assert read_reviews(b) == {}
    assert effective_extraction(b)["title"] == "U"
    with pytest.raises(NotBaseRunError):
        upsert_review(b, "title", {})
    with pytest.raises(NotBaseRunError):
        unreview_subtree(b, "title")
    assert curated_path(a.article).read_bytes() == before


def test_undoing_the_last_decision_frees_the_paper(tmp_path):
    a = make_run(tmp_path, EX)
    upsert_review(a, "title", {})
    unreview_subtree(a, "title")
    assert not curated_path(a.article).exists()
    b = make_run(tmp_path, EX, run_id=RUN_B)
    upsert_review(b, "title", {})
    assert read_curated(b.article).run == RUN_B


def test_removed_items_leave_the_document_and_can_come_back(tmp_path):
    run = make_run(tmp_path, EX)
    upsert_review(run, "plots[0].ph", {})
    upsert_review(run, "plots[0]", {"override": {"op": "remove"}})
    assert read_curated(run.article).values == {}
    assert effective_extraction(run)["plots"] == [{"ph": 7.0}]
    unreview_subtree(run, "plots[0]")
    assert effective_extraction(run)["plots"] == EX["plots"]


def test_added_items_follow_the_runs_own(tmp_path):
    run = make_run(tmp_path, EX)
    for i, v in ((2, "z"), (3, "w")):
        upsert_review(run, f"tags[{i}]", {"override": {"op": "add", "value": v}})
    assert read_curated(run.article).added == [
        {"list": "tags", "value": "z", "run": TEST_RUN_ID},
        {"list": "tags", "value": "w", "run": TEST_RUN_ID},
    ]
    upsert_review(run, "tags[2]", {"override": {"op": "remove"}})
    assert effective_extraction(run)["tags"] == ["x", "y", "w"]


@pytest.mark.parametrize("value", ["", "   ", "x"])
def test_blank_or_repeated_items_are_refused(tmp_path, value):
    run = make_run(tmp_path, EX)
    with pytest.raises(ReviewContractError):
        upsert_review(run, "tags[2]", {"override": {"op": "add", "value": value}})
    assert not curated_path(run.article).exists()


def test_notes_are_refused(tmp_path):
    with pytest.raises(ReviewContractError):
        upsert_review(make_run(tmp_path, EX), "title", {"note": "n"})


def test_the_refusal_names_the_base_run(tmp_path: Path) -> None:
    upsert_review(make_run(tmp_path, EX), "title", {})
    other = make_run(tmp_path, EX, run_id=RUN_B)
    with pytest.raises(NotBaseRunError, match=TEST_RUN_ID):
        upsert_review(other, "title", {})


@pytest.mark.parametrize("damage", ["run.json", "agent-extraction.json", "error"])
def test_only_a_published_run_can_start_a_review(tmp_path: Path, damage) -> None:
    run = make_run(tmp_path, EX)
    if damage == "error":
        run.extraction.write_text(
            json.dumps({"article_id": "a", "error": True, "reason": "no text"})
        )
    else:
        (run.run_dir / damage).unlink()
    with pytest.raises(ReviewContractError, match="published"):
        upsert_review(run, "title", {})
    assert not curated_path(run.article).exists()


def test_correcting_an_added_item_to_a_repeat_or_blank_is_refused(tmp_path: Path) -> None:
    run = make_run(tmp_path, EX)
    upsert_review(run, "tags[2]", _add("z"))
    upsert_review(run, "tags[2]", _replace("z"))
    for value in ("x", " "):
        with pytest.raises(ReviewContractError):
            upsert_review(run, "tags[2]", _replace(value))
    assert read_curated(run.article).added == [{"list": "tags", "value": "z", "run": TEST_RUN_ID}]


def test_repeats_are_judged_against_the_effective_list(tmp_path: Path) -> None:
    run = make_run(tmp_path, EX)
    upsert_review(run, "tags[0]", _replace("q"))
    upsert_review(run, "tags[1]", REMOVE)
    upsert_review(run, "tags[2]", _add("x"))
    upsert_review(run, "tags[3]", _add("y"))
    for value in ("q", "x"):
        with pytest.raises(ReviewContractError, match="already"):
            upsert_review(run, "tags[4]", _add(value))


def test_a_boolean_does_not_repeat_a_number(tmp_path: Path) -> None:
    run = make_run(tmp_path, {"article_id": "a", "mixed": [1, 0]})
    upsert_review(run, "mixed[2]", _add(True))
    assert effective_extraction(run)["mixed"] == [1, 0, True]


# ── unreview ─────────────────────────────────────────────────────────────────


def test_unreview_clears_a_section_and_its_removals(tmp_path: Path) -> None:
    run = make_run(tmp_path, NESTED)
    upsert_review(run, "title", {})
    upsert_review(run, "experiments[0]", {})
    upsert_review(run, "experiments[0].depth", _add(5))
    upsert_review(run, "experiments[1]", REMOVE)
    upsert_review(run, "experiments[2]", _add({"id": "E3"}))
    assert unreview_subtree(run, "experiments") == {"title": {}}
    assert (_stored(run)["removed"], _stored(run)["added"]) == ([], [])


def test_unreviewing_an_added_item_shifts_the_later_ones(tmp_path: Path) -> None:
    run = make_run(tmp_path, EX)
    upsert_review(run, "tags[2]", _add("z"))
    upsert_review(run, "plots[2]", _add({"ph": 1}))
    upsert_review(run, "tags[3]", _add("w"))
    fields = unreview_subtree(run, "tags[2]")
    assert fields == {"tags[2]": _add("w"), "plots[2]": _add({"ph": 1})}


def test_unreview_does_not_match_on_a_name_prefix(tmp_path: Path) -> None:
    run = make_run(tmp_path, {"article_id": "a", "t": 1, "title": "T"})
    upsert_review(run, "t", {})
    upsert_review(run, "title", {})
    assert unreview_subtree(run, "t") == {"title": {}}


# ── derived state ────────────────────────────────────────────────────────────


def test_booleans_and_numbers_do_not_compare_equal(tmp_path: Path) -> None:
    run = make_run(tmp_path, {"article_id": "a", "flag": True})
    assert upsert_review(run, "flag", _replace(1)) == {"flag": _replace(1)}


def test_progress_counts_verified_corrected_removed_and_added(tmp_path: Path) -> None:
    run = make_run(tmp_path, NESTED)
    upsert_review(run, "title", {})
    upsert_review(run, "experiments[0].ph", _replace(6.5))
    upsert_review(run, "experiments[1]", REMOVE)
    upsert_review(run, "experiments[2]", _add({"id": "E3"}))

    progress = review_progress(run, exclude={"article_id"})

    # 9 run leaves less the root identifier, plus one added leaf.
    assert progress["n_fields"] == 9
    assert progress["n_verified"] == 1
    assert progress["n_overridden"] == 4
    assert progress["n_unreviewed"] == 4
    assert not progress["is_complete"]


def test_identifiers_inside_elements_are_review_work(tmp_path: Path) -> None:
    run = make_run(tmp_path, NESTED)
    progress = review_progress(run, exclude={"article_id"})
    assert progress["n_fields"] == 8  # experiments[*].id are counted


def test_backfill_reaches_every_kind_of_decision(tmp_path: Path) -> None:
    run = make_run(tmp_path, EX)
    upsert_review(run, "title", {"reviewer": "kept"})
    upsert_review(run, "plots[0].ph", {})
    upsert_review(run, "tags[0]", REMOVE)
    upsert_review(run, "tags[2]", _add("z"))

    assert backfill_reviewer(run.article, "r") == 3

    assert _stored(run)["removed"] == [{"path": "tags[0]", "run": TEST_RUN_ID, "reviewer": "r"}]
    assert _stored(run)["added"] == [
        {"list": "tags", "value": "z", "run": TEST_RUN_ID, "reviewer": "r"}
    ]
    assert _stored(run)["values"]["plots[0].ph"]["source"] == TEST_RUN_ID
    reviewers = [e["reviewer"] for e in decision_entries(read_curated(run.article))]
    assert sorted(reviewers) == ["kept", "r", "r", "r"]
    assert backfill_reviewer(run.article, "r") == 0


# ── corrupt files ────────────────────────────────────────────────────────────


def _file(**parts) -> str:
    base = {"version": 2, "run": TEST_RUN_ID, "values": {}, "removed": [], "added": []}
    return json.dumps({**base, **parts})


@pytest.mark.parametrize(
    "payload",
    [
        "{not json",
        _file(version=1),
        _file(values={"title": {"value": "T", "source": "OTHER"}}),
        _file(values={"tags[9]": {"value": "q", "source": TEST_RUN_ID}}),
        _file(run="01GONE", values={"title": {"value": "T", "source": "01GONE"}}),
    ],
)
def test_a_corrupt_file_is_explicit_and_protected(tmp_path: Path, payload) -> None:
    run = make_run(tmp_path, NESTED)
    curated_path(run.article).write_text(payload)
    for act in (
        read_reviews,
        effective_extraction,
        lambda r: upsert_review(r, "title", {}),
        lambda r: unreview_subtree(r, "title"),
    ):
        with pytest.raises(ReviewCorruptError):
            act(run)
    assert curated_path(run.article).read_text() == payload


# ── schema ───────────────────────────────────────────────────────────────────


SCHEMA = """id: https://example.org/v
name: v
prefixes:
  linkml: https://w3id.org/linkml/
imports: [linkml:types]
default_range: string
enums:
  Tillage:
    permissible_values:
      no_till:
      conventional:
classes:
  Study:
    tree_root: true
    attributes:
      article_id:
        identifier: true
      title: {}
      replicates:
        range: integer
      irrigated:
        range: boolean
      tags:
        multivalued: true
      counts:
        range: integer
        multivalued: true
      experiments:
        range: Experiment
        multivalued: true
        inlined_as_list: true
  Experiment:
    attributes:
      label:
        identifier: true
      ph:
        range: float
      tillage:
        range: Tillage
"""

DATA = {
    "article_id": "a",
    "title": "T",
    "replicates": 3,
    "irrigated": False,
    "experiments": [{"label": "E1", "ph": 6.1, "tillage": "no_till"}],
}


def _schema_run(tmp_path: Path, schema_text: str = SCHEMA):
    from litschema.schema_resolution import resolve_extraction_schema

    cfg = make_cfg(tmp_path)
    (tmp_path / "schema").mkdir(parents=True, exist_ok=True)
    (tmp_path / "schema" / "extraction.yaml").write_text(schema_text)
    files = article_files(cfg, "a")
    files.article_dir.mkdir(parents=True, exist_ok=True)
    files.metadata.write_text(json.dumps({"id": "a"}))
    if not files.runs_dir.exists():
        publish_test_run(files.article_dir, DATA)
    return run_files(files, TEST_RUN_ID), resolve_extraction_schema(cfg)


@pytest.mark.parametrize(
    ("path", "value", "stored"),
    [
        ("replicates", "23", 23),
        ("experiments[0].ph", "6.85", 6.85),
        ("irrigated", "true", True),
        ("title", "New", "New"),
        ("experiments[0].tillage", "conventional", "conventional"),
    ],
)
def test_corrections_are_coerced_to_the_slot_type(tmp_path, path, value, stored) -> None:
    run, schema = _schema_run(tmp_path)
    fields = upsert_review(
        run, path, {"override": {"op": "replace", "value": value}}, schema=schema
    )
    assert fields[path]["override"]["value"] == stored
    assert type(fields[path]["override"]["value"]) is type(stored)


@pytest.mark.parametrize(
    ("path", "value"),
    [
        ("replicates", "many"),
        ("experiments[0].ph", [1, 2, 3]),
        ("experiments[0].ph", True),
        ("replicates", 2.5),
        ("experiments[0].tillage", "ploughed"),
        ("experiments[0].tillage", ["no_till"]),
        ("experiments[0].tillage", {"no_till": 1}),
        ("title", 7),
    ],
)
def test_values_the_slot_forbids_are_refused(tmp_path, path, value) -> None:
    run, schema = _schema_run(tmp_path)
    with pytest.raises(ReviewContractError):
        upsert_review(run, path, {"override": {"op": "replace", "value": value}}, schema=schema)
    assert read_reviews(run) == {}


def test_an_added_element_must_fit_its_class(tmp_path) -> None:
    run, schema = _schema_run(tmp_path)
    with pytest.raises(ReviewContractError):
        upsert_review(
            run,
            "experiments[1]",
            {"override": {"op": "add", "value": {"label": "E2", "invented": 1}}},
            schema=schema,
        )
    fields = upsert_review(
        run,
        "experiments[1]",
        {"override": {"op": "add", "value": {"label": "E2", "ph": 7}}},
        schema=schema,
    )
    assert "experiments[1]" in fields


def test_an_identifier_cannot_be_emptied_but_can_be_corrected(tmp_path) -> None:
    run, schema = _schema_run(tmp_path)

    with pytest.raises(ReviewContractError, match="identifier"):
        upsert_review(run, "experiments[0].label", {"override": {"op": "remove"}}, schema=schema)

    fields = upsert_review(
        run, "experiments[0].label", {"override": {"op": "replace", "value": "T3"}}, schema=schema
    )
    assert fields["experiments[0].label"]["override"]["value"] == "T3"


def test_a_schema_change_keeps_entries_and_reports_them_unfit(tmp_path) -> None:
    run, schema = _schema_run(tmp_path)
    upsert_review(run, "title", {}, schema=schema)
    upsert_review(run, "experiments[0].tillage", {}, schema=schema)
    upsert_review(run, "replicates", {}, schema=schema)
    before = curated_path(run.article).read_text()

    changed = SCHEMA.replace("      title: {}\n", "      heading: {}\n").replace(
        "      no_till:\n", "      strip_till:\n"
    )
    _, moved = _schema_run(tmp_path, changed)
    curated = read_curated(run.article)
    unfit = unfit_entries(curated, moved)

    assert set(unfit) == {"title", "experiments[0].tillage"}
    assert "not a property of Study" in unfit["title"]
    assert curated_path(run.article).read_text() == before
    upsert_review(run, "replicates", {"override": {"op": "replace", "value": 5}}, schema=moved)
    effective = effective_extraction(run, unfit=set(unfit))
    assert effective["replicates"] == 5
    assert "title" not in effective
    assert effective["experiments"] == [{"label": "E1", "ph": 6.1}]


def test_unfit_added_items_are_named_by_position_and_left_out(tmp_path) -> None:
    run, schema = _schema_run(tmp_path)
    upsert_review(run, "tags[0]", _add("z"), schema=schema)
    upsert_review(run, "counts[0]", _add("4"), schema=schema)
    upsert_review(run, "tags[1]", _add("12"), schema=schema)
    _, moved = _schema_run(
        tmp_path,
        SCHEMA.replace("      tags:\n", "      tags:\n        range: Tillage\n"),
    )
    unfit = unfit_entries(read_curated(run.article), moved)
    assert set(unfit) == {"added:0", "added:2"}
    effective = effective_extraction(run, unfit=set(unfit))
    assert effective["counts"] == [4]
    assert "tags" not in effective


@pytest.mark.parametrize("value", [{"no_till": 1}, ["no_till"]])
def test_a_list_or_object_in_an_enum_slot_is_unfit(tmp_path, value) -> None:
    run, _ = _schema_run(tmp_path)
    _, schema = _schema_run(
        tmp_path, SCHEMA.replace("      tags:\n", "      tags:\n        range: Tillage\n")
    )
    added = [{"list": "tags", "value": value, "run": TEST_RUN_ID}]
    curated_path(run.article).write_text(_file(added=added))
    unfit = unfit_entries(read_curated(run.article), schema)
    assert list(unfit) == ["added:0"]
    assert "not one of the Tillage values" in unfit["added:0"]


OBJECT = {"code": "C"}


@pytest.mark.parametrize("entry", [_add(OBJECT), _replace(OBJECT)])
@pytest.mark.parametrize("site", ["missing", "null", "filled"])
def test_a_missing_object_is_not_filled_whole(tmp_path, site, entry) -> None:
    run = make_run(tmp_path, {"article_id": "a", **({"site": None} if site == "null" else {})})
    if site == "filled":
        upsert_review(run, "site", _add("text"))
    before = curated_path(run.article).exists() and curated_path(run.article).read_bytes()
    with pytest.raises(ReviewContractError) as refused:
        upsert_review(run, "site", entry)
    # Two pairs are already refused: `add` on a present path, `replace` on a missing one.
    if (site, entry["override"]["op"]) not in (("null", "add"), ("missing", "replace")):
        assert "cannot take a whole object" in str(refused.value)
    after = curated_path(run.article).exists() and curated_path(run.article).read_bytes()
    assert after == before


def test_an_added_record_is_still_stored_whole(tmp_path) -> None:
    run = make_run(tmp_path, EX)
    upsert_review(run, "plots[2]", _add({"ph": 5.0}))
    upsert_review(run, "plots[2]", _replace({"ph": 5.5}))
    assert _stored(run)["added"] == [
        {"list": "plots", "value": {"ph": 5.5}, "run": TEST_RUN_ID}
    ]


def test_an_item_of_a_field_that_is_no_longer_a_list_is_unfit(tmp_path) -> None:
    run, schema = _schema_run(tmp_path)
    upsert_review(run, "tags[0]", _add("z"), schema=schema)
    _, moved = _schema_run(
        tmp_path, SCHEMA.replace("      tags:\n        multivalued: true\n", "      tags: {}\n")
    )
    assert "added:0" in unfit_entries(read_curated(run.article), moved)


def test_an_unfit_correction_does_not_bring_the_runs_item_back(tmp_path) -> None:
    run = make_run(tmp_path, EX)
    upsert_review(run, "tags[0]", _replace("q"))
    assert effective_extraction(run, unfit={"tags[0]"})["tags"] == ["y"]


def test_adding_to_a_list_the_run_left_out(tmp_path) -> None:
    run, schema = _schema_run(tmp_path)
    fields = upsert_review(run, "tags[0]", _add("z"), schema=schema)
    assert fields == {"tags[0]": _add("z")}
    assert _stored(run)["values"] == {}
    assert _stored(run)["added"] == [{"list": "tags", "value": "z", "run": TEST_RUN_ID}]
    assert effective_extraction(run)["tags"] == ["z"]
    assert validation_problems(run.article) == []


def test_adding_to_an_empty_list(tmp_path) -> None:
    run = make_run(tmp_path, {"article_id": "a", "tags": []})
    upsert_review(run, "tags[0]", _add("z"))
    assert effective_extraction(run)["tags"] == ["z"]


@pytest.mark.parametrize(
    ("path", "value", "match"),
    [
        ("tags", ["z"], "one at a time"),
        ("title[0]", "z", "not a list"),
        ("nothing[0]", "z", "not a property"),
        ("tags[1]", "z", "one past the end"),
    ],
)
def test_a_missing_list_is_only_filled_item_by_item(tmp_path, path, value, match) -> None:
    run, schema = _schema_run(tmp_path)
    with pytest.raises(ReviewContractError, match=match):
        upsert_review(run, path, _add(value), schema=schema)
    assert not curated_path(run.article).exists()


def test_a_missing_single_value_is_not_filled_as_a_list(tmp_path) -> None:
    run, schema = _schema_run(tmp_path, SCHEMA.replace("title: {}", "title: {}\n      place: {}"))
    with pytest.raises(ReviewContractError, match="not a list"):
        upsert_review(run, "place[0]", _add("z"), schema=schema)


def test_repeats_are_compared_after_coercion(tmp_path) -> None:
    run, schema = _schema_run(tmp_path)
    upsert_review(run, "counts[0]", _add("4"), schema=schema)
    with pytest.raises(ReviewContractError, match="already"):
        upsert_review(run, "counts[1]", _add(" 4 "), schema=schema)


def test_a_field_filled_as_one_value_takes_no_items(tmp_path) -> None:
    run, schema = _schema_run(tmp_path)
    upsert_review(run, "tags", _add("z"))
    with pytest.raises(ReviewContractError, match="separately"):
        upsert_review(run, "tags[0]", _add("w"), schema=schema)


def test_a_list_with_added_items_takes_no_whole_value(tmp_path) -> None:
    run, schema = _schema_run(tmp_path)
    upsert_review(run, "tags[0]", _add("z"), schema=schema)
    with pytest.raises(ReviewContractError, match="added items"):
        upsert_review(run, "tags", _add("w"))


# ── blanks, identifiers and null lists ───────────────────────────────────────


@pytest.mark.parametrize("value", ["", "  "])
@pytest.mark.parametrize("path", ["experiments[0].label", "title", "tags[0]"])
def test_a_run_value_is_not_replaced_with_blank_text(tmp_path, path, value) -> None:
    _, schema = _schema_run(tmp_path)
    run = make_run(tmp_path, {**DATA, "tags": ["x"]})
    with pytest.raises(ReviewContractError, match="blank"):
        upsert_review(run, path, _replace(value), schema=schema)
    assert not curated_path(run.article).exists()


SITE_SCHEMA = (
    SCHEMA.replace(
        "      tags:\n",
        "      site:\n        range: Site\n        inlined: true\n      tags:\n",
    )
    + """  Place:
    attributes:
      code:
        identifier: true
      name: {}
  Site:
    attributes:
      note: {}
      place:
        range: Place
        inlined: true
      places:
        range: Place
        multivalued: true
        inlined_as_list: true
"""
)


def _site_run(tmp_path: Path, site: dict):
    _, schema = _schema_run(tmp_path, SITE_SCHEMA)
    return make_run(tmp_path, {**DATA, "site": site}), schema


@pytest.mark.parametrize("path", ["site", "site.place"])
def test_clearing_an_object_does_not_empty_an_identifier(tmp_path, path) -> None:
    run, schema = _site_run(tmp_path, {"note": "n", "place": {"code": "C", "name": "N"}})
    upsert_review(run, "site.note", {}, schema=schema)
    before = curated_path(run.article).read_bytes()
    with pytest.raises(ReviewContractError, match=r"site\.place\.code is an identifier"):
        upsert_review(run, path, REMOVE, schema=schema)
    assert curated_path(run.article).read_bytes() == before


def test_an_object_without_identifiers_still_clears(tmp_path) -> None:
    run, schema = _site_run(tmp_path, {"note": "n"})
    assert upsert_review(run, "site", REMOVE, schema=schema) == {"site.note": REMOVE}


def test_identifiers_in_removed_records_do_not_stop_a_clear(tmp_path) -> None:
    run, schema = _site_run(tmp_path, {"note": "n", "places": [{"code": "C"}]})
    fields = upsert_review(run, "site", REMOVE, schema=schema)
    assert fields == {"site.note": REMOVE, "site.places[0]": REMOVE}


def _null_list_run(tmp_path: Path):
    _, schema = _schema_run(tmp_path)
    return make_run(tmp_path, {**DATA, "tags": None}), schema


def test_items_can_be_added_to_a_null_list(tmp_path) -> None:
    run, schema = _null_list_run(tmp_path)
    upsert_review(run, "tags[0]", _add("z"), schema=schema)
    assert upsert_review(run, "tags[1]", _add("w"), schema=schema) == {
        "tags[0]": _add("z"),
        "tags[1]": _add("w"),
    }
    assert effective_extraction(run)["tags"] == ["z", "w"]
    assert validation_problems(run.article) == []
    with pytest.raises(ReviewContractError, match="already"):
        upsert_review(run, "tags[2]", _add("z"), schema=schema)


@pytest.mark.parametrize(
    ("path", "with_schema", "match"),
    [("tags[0]", False, "schema"), ("title[0]", True, "not a list")],
)
def test_a_null_needs_a_multivalued_slot_to_take_items(tmp_path, path, with_schema, match) -> None:
    _, schema = _schema_run(tmp_path)
    run = make_run(tmp_path, {**DATA, "tags": None, "title": None})
    with pytest.raises(ReviewContractError, match=match):
        upsert_review(run, path, _add("z"), schema=schema if with_schema else None)
    assert not curated_path(run.article).exists()


def test_a_null_list_is_either_approved_empty_or_added_to(tmp_path) -> None:
    run, schema = _null_list_run(tmp_path)
    upsert_review(run, "tags", {}, schema=schema)
    with pytest.raises(ReviewContractError, match="separately"):
        upsert_review(run, "tags[0]", _add("z"), schema=schema)
    unreview_subtree(run, "tags")
    upsert_review(run, "tags[0]", _add("z"), schema=schema)
    with pytest.raises(ReviewContractError, match="added items"):
        upsert_review(run, "tags", {}, schema=schema)


def test_a_filled_null_list_can_be_finished(tmp_path) -> None:
    _, schema = _schema_run(tmp_path)
    run = make_run(tmp_path, {"article_id": "a", "tags": None})
    upsert_review(run, "tags[0]", _add("z"), schema=schema)
    progress = review_progress(run, exclude={"article_id"})
    assert (progress["n_fields"], progress["is_complete"]) == (1, True)


def test_accepting_a_section_skips_a_filled_null_list(tmp_path) -> None:
    run, _ = _site_run(tmp_path, {"note": "n", "places": None})
    _, schema = _schema_run(tmp_path, SITE_SCHEMA)
    upsert_review(run, "site.places[0]", _add({"code": "C"}), schema=schema)
    upsert_review(run, "site", {}, schema=schema)
    assert list(read_curated(run.article).values) == ["site.note"]


# ── naming the added item a caller means ─────────────────────────────────────

RECORD = {"ph": 1, "label": "new"}


def _with_added(tmp_path: Path):
    run = make_run(tmp_path, EX)
    upsert_review(run, "tags[2]", _add("z"))
    upsert_review(run, "tags[3]", _add("w"))
    upsert_review(run, "plots[2]", _add(RECORD))
    return run


@pytest.mark.parametrize(
    "act",
    [
        lambda r, p, e: upsert_review(r, p, _replace("changed"), expected=e),
        lambda r, p, e: upsert_review(r, p, _add("changed"), expected=e),
        lambda r, p, e: upsert_review(r, p, REMOVE, expected=e),
        lambda r, p, e: unreview_subtree(r, p, expected=e),
    ],
    ids=["replace", "add", "remove", "unreview"],
)
@pytest.mark.parametrize(
    ("path", "expected", "ok"),
    [
        ("tags[2]", "z", True),
        ("tags[2]", "w", False),
        ("tags[2]", None, False),
        ("tags[4]", "w", False),
        ("plots[2]", dict(reversed(RECORD.items())), True),
        ("plots[2]", {"ph": 1}, False),
        ("plots[3]", RECORD, False),
    ],
)
def test_an_expected_value_must_match_the_added_item(tmp_path, act, path, expected, ok) -> None:
    run = _with_added(tmp_path)
    before = curated_path(run.article).read_bytes()
    if ok:
        act(run, path, expected)
        assert curated_path(run.article).read_bytes() != before
        return
    with pytest.raises(StaleItemError, match="reload and try again"):
        act(run, path, expected)
    assert curated_path(run.article).read_bytes() == before


def test_expecting_nothing_lets_a_new_item_in(tmp_path: Path) -> None:
    run = _with_added(tmp_path)
    upsert_review(run, "tags[4]", _add("v"), expected=None)
    assert read_reviews(run)["tags[4]"] == _add("v")
    before = curated_path(run.article).read_bytes()
    for taken_or_past_the_end in ("tags[4]", "tags[6]"):
        with pytest.raises(StaleItemError):
            upsert_review(run, taken_or_past_the_end, _add("u"), expected=None)
    assert curated_path(run.article).read_bytes() == before


def test_expecting_nothing_lets_the_first_item_of_a_missing_list_in(tmp_path: Path) -> None:
    run, schema = _schema_run(tmp_path)
    upsert_review(run, "tags[0]", _add("v"), schema=schema, expected=None)
    with pytest.raises(StaleItemError):
        upsert_review(run, "tags[0]", _add("u"), schema=schema, expected=None)
    assert [e["value"] for e in _stored(run)["added"]] == ["v"]


def test_expected_keeps_booleans_apart_from_numbers(tmp_path: Path) -> None:
    run = make_run(tmp_path, {"article_id": "a", "flags": [0]})
    upsert_review(run, "flags[1]", _add(True))
    with pytest.raises(StaleItemError):
        unreview_subtree(run, "flags[1]", expected=1)


def test_expected_is_ignored_off_added_items(tmp_path: Path) -> None:
    run = _with_added(tmp_path)
    upsert_review(run, "title", {}, expected="other")
    upsert_review(run, "tags[0]", {}, expected="other")
    upsert_review(run, "note", _add("n"), expected="other")
    assert {"title", "tags[0]"} <= set(unreview_subtree(run, "note", expected="other"))


def test_omitting_expected_still_changes_whatever_is_there(tmp_path: Path) -> None:
    run = _with_added(tmp_path)
    upsert_review(run, "tags[2]", _replace("changed"))
    assert unreview_subtree(run, "tags[2]")["tags[2]"] == _add("w")


def test_the_base_run_is_checked_before_expected(tmp_path: Path) -> None:
    run = _with_added(tmp_path)
    publish_test_run(run.article.article_dir, EX, run_id=RUN_B)
    with pytest.raises(NotBaseRunError):
        unreview_subtree(run_files(run.article, RUN_B), "tags[2]", expected="w")
