"""The curated file: stored model, element IDs, decisions and derived state."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from litschema.articles import article_files
from litschema.config import LitSchemaConfig
from litschema.review_paths import InvalidReviewPathError, leaf_paths, parse_path
from litschema.reviews import (
    OVERRIDDEN,
    UNREVIEWED,
    VERIFIED,
    ReviewContractError,
    ReviewCorruptError,
    curated_path,
    effective_extraction,
    effective_state,
    element_id,
    parse_curated_path,
    read_curated,
    read_reviews,
    review_progress,
    unfit_entries,
    unlinked_elements,
    unreview_subtree,
    upsert_review,
    validation_problems,
)
from litschema.runs import run_files

from .helpers import TEST_RUN_ID, publish_test_run

RUN_B = "01TESTRUN0000000000000000B"


def _cfg(project: Path) -> LitSchemaConfig:
    return LitSchemaConfig(
        config_path=project / "litschema.yaml",
        project_root=project,
        data_dir=project / "data",
        schema_dir=project / "schema",
        references_dir=project / "references",
        tracking_xlsx=project / "t.xlsx",
        paper_inbox_dir=project / "papers-inbox",
        static_site_dir=project / "static-site",
        article_store_dir=project / "data" / "papers",
        raw={},
    )


def _run(tmp_path: Path, extraction: dict, run_id: str = TEST_RUN_ID):
    cfg = _cfg(tmp_path)
    files = article_files(cfg, "a")
    files.article_dir.mkdir(parents=True, exist_ok=True)
    files.metadata.write_text(json.dumps({"id": "a"}))
    publish_test_run(files.article_dir, extraction, run_id=run_id)
    return run_files(files, run_id)


def _stored(run) -> dict:
    return json.loads(curated_path(run.article).read_text())


NESTED = {
    "article_id": "a",
    "title": "T",
    "tags": ["x", "y"],
    "experiments": [
        {"id": "E1", "ph": 6.1, "yield": 3.2},
        {"id": "E2", "ph": 7.0},
    ],
}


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


def test_curated_paths_use_element_ids() -> None:
    assert parse_curated_path("experiments[kfqzmbtx].ph") == ("experiments", "kfqzmbtx", "ph")
    for bad in ["experiments[0].ph", "experiments[short]", "a..b", ""]:
        with pytest.raises(InvalidReviewPathError):
            parse_curated_path(bad)


def test_leaf_paths_skips_containers() -> None:
    assert leaf_paths({"a": 1, "b": [{"c": 2}], "d": {}}) == ["a", "b[0].c"]


# ── stored model ─────────────────────────────────────────────────────────────


def test_accept_stores_the_value_and_its_source_run(tmp_path: Path) -> None:
    run = _run(tmp_path, NESTED)

    fields = upsert_review(run, "title", {})

    assert fields == {"title": {}}
    assert _stored(run) == {
        "version": 1,
        "elements": {},
        "values": {"title": {"value": "T", "source": TEST_RUN_ID}},
    }


def test_a_value_inside_a_list_element_mints_the_element_id(tmp_path: Path) -> None:
    run = _run(tmp_path, NESTED)

    upsert_review(run, "experiments[1].ph", {})

    eid = element_id(TEST_RUN_ID, "experiments[1]")
    stored = _stored(run)
    assert stored["elements"] == {
        f"experiments[{eid}]": {"origins": [{"run": TEST_RUN_ID, "path": "experiments[1]"}]}
    }
    assert stored["values"] == {
        f"experiments[{eid}].ph": {"value": 7.0, "source": TEST_RUN_ID}
    }


def test_element_ids_are_stable_and_letters_only() -> None:
    first = element_id("run", "experiments[2]")
    assert first == element_id("run", "experiments[2]")
    assert first != element_id("run", "experiments[3]")
    assert len(first) == 8 and first.isalpha() and first.islower()


def test_scalar_list_members_are_elements_too(tmp_path: Path) -> None:
    run = _run(tmp_path, NESTED)

    fields = upsert_review(run, "tags[1]", {})

    eid = element_id(TEST_RUN_ID, "tags[1]")
    assert fields == {"tags[1]": {}}
    assert _stored(run)["values"] == {f"tags[{eid}]": {"value": "y", "source": TEST_RUN_ID}}


def test_nested_lists_nest_ids(tmp_path: Path) -> None:
    run = _run(tmp_path, {"article_id": "a", "outer": [{"inner": [{"v": 1}, {"v": 2}]}]})

    upsert_review(run, "outer[0].inner[1].v", {})

    outer = element_id(TEST_RUN_ID, "outer[0]")
    inner = element_id(TEST_RUN_ID, "outer[0].inner[1]")
    assert f"outer[{outer}].inner[{inner}].v" in _stored(run)["values"]
    assert read_reviews(run) == {"outer[0].inner[1].v": {}}


def test_a_file_with_no_entries_is_removed(tmp_path: Path) -> None:
    run = _run(tmp_path, NESTED)
    upsert_review(run, "experiments[0].ph", {})
    assert curated_path(run.article).is_file()

    unreview_subtree(run, "experiments[0].ph")

    assert not curated_path(run.article).exists()


def test_keys_are_written_sorted(tmp_path: Path) -> None:
    run = _run(tmp_path, {"article_id": "a", "b": 1, "a": 2})
    upsert_review(run, "b", {})
    upsert_review(run, "a", {})
    assert list(_stored(run)["values"]) == ["a", "b"]


# ── decisions ────────────────────────────────────────────────────────────────


def test_correct_stores_a_differing_value(tmp_path: Path) -> None:
    run = _run(tmp_path, NESTED)

    fields = upsert_review(
        run, "experiments[0].ph", {"override": {"op": "replace", "value": 6.5}, "note": "table 2"}
    )

    assert fields["experiments[0].ph"] == {
        "override": {"op": "replace", "value": 6.5},
        "note": "table 2",
    }
    assert effective_state("experiments[0].ph", fields) == OVERRIDDEN
    assert effective_state("title", fields) == UNREVIEWED


def test_correcting_back_to_the_runs_value_reads_as_verified(tmp_path: Path) -> None:
    run = _run(tmp_path, NESTED)
    fields = upsert_review(run, "title", {"override": {"op": "replace", "value": "T"}})
    assert fields == {"title": {}}
    assert effective_state("title", fields) == VERIFIED


def test_clearing_a_value_is_a_correction_to_null(tmp_path: Path) -> None:
    run = _run(tmp_path, NESTED)

    fields = upsert_review(run, "title", {"override": {"op": "remove"}})

    assert fields == {"title": {"override": {"op": "remove"}}}
    assert _stored(run)["values"]["title"] == {"value": None, "source": TEST_RUN_ID}
    assert "title" not in effective_extraction(run)


def test_removing_an_element_marks_it_and_drops_its_values(tmp_path: Path) -> None:
    run = _run(tmp_path, NESTED)
    upsert_review(run, "experiments[1].ph", {})

    fields = upsert_review(run, "experiments[1]", {"override": {"op": "remove"}})

    eid = element_id(TEST_RUN_ID, "experiments[1]")
    assert _stored(run) == {
        "version": 1,
        "elements": {
            f"experiments[{eid}]": {
                "origins": [{"run": TEST_RUN_ID, "path": "experiments[1]"}],
                "removed": True,
            }
        },
        "values": {},
    }
    assert fields == {"experiments[1]": {"override": {"op": "remove"}}}
    assert effective_state("experiments[1].ph", fields) == OVERRIDDEN
    assert [e["id"] for e in effective_extraction(run)["experiments"]] == ["E1"]


def test_nothing_is_reviewed_beneath_a_removed_element(tmp_path: Path) -> None:
    run = _run(tmp_path, NESTED)
    upsert_review(run, "experiments[1]", {"override": {"op": "remove"}})

    with pytest.raises(ReviewContractError, match="removed"):
        upsert_review(run, "experiments[1].ph", {})
    with pytest.raises(ReviewContractError, match="removed"):
        unreview_subtree(run, "experiments[1].ph")


def test_adding_elements_appends_in_the_order_given(tmp_path: Path) -> None:
    run = _run(tmp_path, NESTED)

    upsert_review(run, "experiments[2]", {"override": {"op": "add", "value": {"id": "E3"}}})
    fields = upsert_review(
        run, "experiments[3]", {"override": {"op": "add", "value": {"id": "E4"}}}
    )

    assert fields["experiments[2]"]["override"] == {"op": "add", "value": {"id": "E3"}}
    assert fields["experiments[3]"]["override"] == {"op": "add", "value": {"id": "E4"}}
    assert [e["id"] for e in effective_extraction(run)["experiments"]] == ["E1", "E2", "E3", "E4"]
    added = [e for e in _stored(run)["elements"].values() if "value" in e]
    assert sorted(e["order"] for e in added) == [0, 1]
    assert all("origins" not in e for e in added)


def test_re_adding_at_an_added_index_edits_that_element(tmp_path: Path) -> None:
    run = _run(tmp_path, NESTED)
    upsert_review(run, "experiments[2]", {"override": {"op": "add", "value": {"id": "E3"}}})

    upsert_review(run, "experiments[2]", {"override": {"op": "add", "value": {"id": "E9"}}})

    assert [e["id"] for e in effective_extraction(run)["experiments"]] == ["E1", "E2", "E9"]


@pytest.mark.parametrize(
    ("path", "entry", "match"),
    [
        ("experiments[4]", {"override": {"op": "add", "value": {"id": "X"}}}, "one past the end"),
        ("title", {"override": {"op": "add", "value": "X"}}, "already exists"),
        ("missing", {}, "does not resolve"),
        ("experiments[0]", {"override": {"op": "replace", "value": {"id": "X"}}}, "container"),
        ("title", {"override": {"op": "replace", "value": None}}, "non-null"),
        ("title", {"override": {"op": "remove", "value": 1}}, "carries a value"),
        ("experiments", {"note": "n"}, "note"),
        ("title", {"reviewer": " "}, "empty reviewer"),
    ],
)
def test_contract_violations_store_nothing(tmp_path: Path, path, entry, match) -> None:
    run = _run(tmp_path, NESTED)

    with pytest.raises(ReviewContractError, match=match):
        upsert_review(run, path, entry)

    assert not curated_path(run.article).exists()


def test_adding_a_property_the_run_lacks(tmp_path: Path) -> None:
    run = _run(tmp_path, NESTED)

    fields = upsert_review(
        run, "experiments[1].yield", {"override": {"op": "add", "value": 4.4}}
    )

    assert fields == {"experiments[1].yield": {"override": {"op": "add", "value": 4.4}}}
    assert effective_extraction(run)["experiments"][1] == {"id": "E2", "ph": 7.0, "yield": 4.4}
    eid = element_id(TEST_RUN_ID, "experiments[1]")
    assert _stored(run)["values"] == {f"experiments[{eid}].yield": {"value": 4.4}}


def test_accepting_a_container_writes_one_entry_per_leaf(tmp_path: Path) -> None:
    run = _run(tmp_path, NESTED)
    upsert_review(run, "experiments[0].ph", {"override": {"op": "replace", "value": 6.5}})

    fields = upsert_review(run, "experiments", {"reviewer": "0000-0002-1825-0097"})

    assert set(fields) == {
        "experiments[0].id",
        "experiments[0].ph",
        "experiments[0].yield",
        "experiments[1].id",
        "experiments[1].ph",
    }
    # The earlier correction is kept.
    assert fields["experiments[0].ph"]["override"]["value"] == 6.5
    assert fields["experiments[1].ph"] == {"reviewer": "0000-0002-1825-0097"}


# ── unreview ─────────────────────────────────────────────────────────────────


def test_unreview_clears_a_section_and_its_removals(tmp_path: Path) -> None:
    run = _run(tmp_path, NESTED)
    upsert_review(run, "title", {})
    upsert_review(run, "experiments[0]", {})
    upsert_review(run, "experiments[1]", {"override": {"op": "remove"}})
    upsert_review(run, "experiments[2]", {"override": {"op": "add", "value": {"id": "E3"}}})

    fields = unreview_subtree(run, "experiments")

    assert fields == {"title": {}}
    assert _stored(run)["elements"] == {}


def test_unreview_needs_confirmation_to_discard_a_note_below(tmp_path: Path) -> None:
    run = _run(tmp_path, NESTED)
    upsert_review(run, "experiments[0].ph", {"note": "checked"})

    with pytest.raises(ReviewContractError, match="confirm"):
        unreview_subtree(run, "experiments[0]")
    assert read_reviews(run) == {"experiments[0].ph": {"note": "checked"}}

    assert unreview_subtree(run, "experiments[0]", discard_note=True) == {}


def test_unreview_restores_a_removed_element(tmp_path: Path) -> None:
    run = _run(tmp_path, NESTED)
    upsert_review(run, "experiments[1]", {"override": {"op": "remove"}})

    assert unreview_subtree(run, "experiments[1]") == {}
    assert len(effective_extraction(run)["experiments"]) == 2


def test_unreview_deletes_an_added_element(tmp_path: Path) -> None:
    run = _run(tmp_path, NESTED)
    upsert_review(run, "experiments[2]", {"override": {"op": "add", "value": {"id": "E3"}}})

    assert unreview_subtree(run, "experiments[2]") == {}
    assert not curated_path(run.article).exists()


# ── derived state across runs ────────────────────────────────────────────────


def test_a_second_run_is_scored_against_the_approved_values(tmp_path: Path) -> None:
    first = _run(tmp_path, {"article_id": "a", "title": "T", "year": 2020, "n": 3})
    upsert_review(first, "title", {})
    upsert_review(first, "year", {"override": {"op": "replace", "value": 2021}})
    second = _run(tmp_path, {"article_id": "a", "title": "T", "year": 2020, "n": 4}, RUN_B)

    fields = read_reviews(second)

    assert fields == {
        "title": {},
        "year": {"override": {"op": "replace", "value": 2021}},
    }
    assert effective_state("n", fields) == UNREVIEWED
    assert effective_extraction(second) == {"article_id": "a", "title": "T", "year": 2021, "n": 4}


def test_booleans_and_numbers_do_not_compare_equal(tmp_path: Path) -> None:
    first = _run(tmp_path, {"article_id": "a", "flag": True})
    upsert_review(first, "flag", {})
    second = _run(tmp_path, {"article_id": "a", "flag": 1}, RUN_B)

    assert read_reviews(second)["flag"] == {"override": {"op": "replace", "value": True}}


def test_elements_approved_from_another_run_are_unlinked(tmp_path: Path) -> None:
    first = _run(tmp_path, NESTED)
    upsert_review(first, "experiments[0].ph", {})
    upsert_review(first, "title", {})
    second = _run(tmp_path, NESTED, RUN_B)

    eid = element_id(TEST_RUN_ID, "experiments[0]")
    assert unlinked_elements(first) == []
    assert unlinked_elements(second) == [f"experiments[{eid}]"]
    # Values outside lists still compare; list elements wait for a link.
    assert read_reviews(second) == {"title": {}}
    # Both sets, when asked for.
    both = effective_extraction(second, include_unlinked=True)["experiments"]
    assert both == [*NESTED["experiments"], {"ph": 6.1}]
    assert effective_extraction(second)["experiments"] == NESTED["experiments"]


def test_linking_an_element_to_a_second_run_clears_the_unlinked_state(tmp_path: Path) -> None:
    first = _run(tmp_path, NESTED)
    upsert_review(first, "experiments[0].ph", {})
    second = _run(tmp_path, {**NESTED, "experiments": list(reversed(NESTED["experiments"]))}, RUN_B)
    stored = _stored(first)
    (key,) = stored["elements"]
    stored["elements"][key]["origins"].append({"run": RUN_B, "path": "experiments[1]"})
    curated_path(first.article).write_text(json.dumps(stored))

    assert unlinked_elements(second) == []
    assert read_reviews(second) == {"experiments[1].ph": {}}
    assert validation_problems(first.article) == []


# ── progress ─────────────────────────────────────────────────────────────────


def test_progress_counts_verified_corrected_removed_and_added(tmp_path: Path) -> None:
    run = _run(tmp_path, NESTED)
    upsert_review(run, "title", {})
    upsert_review(run, "experiments[0].ph", {"override": {"op": "replace", "value": 6.5}})
    upsert_review(run, "experiments[1]", {"override": {"op": "remove"}})
    upsert_review(run, "experiments[2]", {"override": {"op": "add", "value": {"id": "E3"}}})

    progress = review_progress(run, exclude={"article_id"})

    # 9 run leaves less the root identifier, plus one added leaf.
    assert progress["n_fields"] == 9
    assert progress["n_verified"] == 1
    assert progress["n_overridden"] == 4
    assert progress["n_unreviewed"] == 4
    assert not progress["is_complete"]


def test_identifiers_inside_elements_are_review_work(tmp_path: Path) -> None:
    run = _run(tmp_path, NESTED)
    progress = review_progress(run, exclude={"article_id"})
    assert progress["n_fields"] == 8  # experiments[*].id are counted


# ── corrupt files and validation ─────────────────────────────────────────────


@pytest.mark.parametrize(
    ("payload", "match"),
    [
        ("{not json", "unreadable"),
        (json.dumps({"version": 2, "fields": {}}), "not a version 1"),
        (json.dumps({"version": 1, "elements": [], "values": {}}), "no usable"),
        (json.dumps({"version": 1, "elements": {}, "values": {"a..b": {"value": 1}}}), "malformed"),
        (json.dumps({"version": 1, "elements": {}, "values": {"a": {"note": "n"}}}), "needs a value"),
        (
            json.dumps({"version": 1, "elements": {}, "values": {"e[abcdefgh].x": {"value": 1}}}),
            "has no entry",
        ),
        (
            json.dumps({
                "version": 1,
                "elements": {
                    "e[abcdefgh]": {"origins": [{"run": "r", "path": "e[0]"}], "removed": True}
                },
                "values": {"e[abcdefgh].x": {"value": 1}},
            }),
            "removed element",
        ),
        (
            json.dumps({
                "version": 1,
                "elements": {
                    "e[abcdefgh]": {"origins": [{"run": "r", "path": "e[0]"}], "removed": True},
                    "e[bbcdefgh]": {"origins": [{"run": "r", "path": "e[0]"}], "removed": True},
                },
                "values": {},
            }),
            "both claim",
        ),
    ],
)
def test_a_corrupt_file_is_explicit_and_protected(tmp_path: Path, payload, match) -> None:
    run = _run(tmp_path, NESTED)
    curated_path(run.article).write_text(payload)

    with pytest.raises(ReviewCorruptError, match=match):
        read_reviews(run)
    with pytest.raises(ReviewCorruptError):
        upsert_review(run, "title", {})
    assert curated_path(run.article).read_text() == payload


def test_validation_names_each_broken_link(tmp_path: Path) -> None:
    run = _run(tmp_path, NESTED)
    upsert_review(run, "experiments[0].ph", {})
    assert validation_problems(run.article) == []

    stored = _stored(run)
    (key,) = stored["elements"]
    stored["elements"]["experiments[zzzzzzzz]"] = {
        "origins": [{"run": TEST_RUN_ID, "path": "experiments[9]"}],
        "removed": True,
    }
    stored["elements"][key]["origins"].append({"run": "GONE", "path": "experiments[0]"})
    stored["values"]["title"] = {"value": "T", "source": "GONE"}
    curated_path(run.article).write_text(json.dumps(stored))

    problems = "\n".join(validation_problems(run.article))
    assert "source names run GONE" in problems
    assert "an origin names run GONE" in problems
    assert "experiments[9] does not exist" in problems
    assert "does not match its first origin" in problems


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

    cfg = _cfg(tmp_path)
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

    eid = element_id(TEST_RUN_ID, "experiments[0]")
    assert set(unfit) == {"title", f"experiments[{eid}].tillage"}
    assert "not a property of Study" in unfit["title"]
    assert curated_path(run.article).read_text() == before
    # Unfit entries are left out of the effective document; the rest apply.
    upsert_review(run, "replicates", {"override": {"op": "replace", "value": 5}}, schema=moved)
    effective = effective_extraction(run, unfit=set(unfit))
    assert effective["replicates"] == 5
