# Capability: explore and export

Status: partially current.

Export is the stable analysis surface. The experimental DuckDB/MCP projection
remains deliberately frozen. Both consume the article store; neither becomes an
authority for runs, reviews, or schema history.

## Implementation status

Live today: `litschema export --format jsonl|csv [--output PATH]
[--audit-output PATH] [--values-output PATH] [--all-runs] [--allow-stale]`.
Data output is the all-data view. The audit sidecar is live with the
provenance, drift and summary keys below, and export refuses stale runs as
described under Stale runs. The values table is live. Also live: the frozen
DuckDB store and the `litschema mcp` server and its three tools.

Pending: `--view audited`, so there is no audited-data projection yet.

## Record resolution

For each article, consumers read extraction, reasoning and metadata from one
run, called the review run. It is the base run when the article has a curated
file, and the active run otherwise. They never combine artifacts from different
runs. An unreviewed article with no active run is skipped.

- WHEN a curated file is broken (`specs/reviews/spec.md`), THEN export and
  `mcp` stop, name the article, and exit 1.
- WHEN an unreviewed article's active pointer is broken, THEN they do the same.
  A reviewed article is read without its pointer.
- WHEN export refuses, THEN it writes no output and leaves earlier files
  alone.

The data record is the effective document of `specs/reviews/spec.md`: the
review run's extraction with the article's curated file applied. Approved
values replace the run's, cleared values and removed list items are dropped,
and added items and values are appended. Approved values that no longer fit the
schema are left out and counted, and the run's own value does not replace them.
Raw values remain in the immutable run artifact.

## Stale runs

A run is stale when the project has moved on from what the run was extracted
against. Export checks every included article before writing anything:

- **schema drift**: the run's `schema_hash` differs from the current schema's
  hash, or the run records no usable hash. CSV columns come from today's
  schema, so a slot the run used and the schema no longer names has no column:
  its value, and any reviewer correction on it, would leave the CSV without a
  trace. JSONL keeps the old key but `validate` rejects the record.
- **source drift**: the article's `article.md` differs from the hash the run
  records in `inputs.prepared_text`, so the run's line citations may name
  other lines now. An article with no `article.md`, or a run that records no
  text hash, is not drift.

WHEN any included article has schema drift and `--allow-stale` is absent, THEN
export exits 2 before writing data or audit output, names how many runs and
which articles, and points at `--allow-stale` and `--audit-output`. It says to
re-extract the unreviewed ones. For a reviewed one it says that the review
keeps this run, and that using a new run means undoing the review first.
WHEN `--allow-stale` is given, THEN export writes as usual and prints a warning
with the count. Re-extracting fixes an unreviewed paper. A reviewed paper
keeps its base run, so it needs the flag until its review is redone on a new
run.
WHEN any included article has source drift, THEN export writes as usual and
prints a warning with the count. The values are what the run extracted; only
their line citations may be off.
Each article's audit record says why it is stale under `drift`.

## Export views

`litschema export --view all|audited [--format jsonl|csv] [--output PATH]
[--audit-output PATH] [--allow-stale]` defaults to
`--view all`.

### All-data

All-data contains every review-run value with the curated file applied.
Unreviewed values remain present. A removed list item is dropped, and a
cleared property is absent.

### Audited-data

Not built. Audited-data contains only values a person approved: verified,
corrected, or added. Containers needed to hold them are reconstructed, and
the root identifier is kept. A partly approved list element contains its
approved values. Articles with no approved value are omitted and counted.

## Compact audit output

`--audit-output PATH` writes JSONL independently of the data format. Each article included by the selected view has one compact record. Audited
remove-only articles are included:

```json
{
  "article_id": "beerling-2024",
  "doi": "10.1038/s41586-020-2448-9",
  "run_id": "01J2Q4Y7Y9K0M3T6W8X1Z5A9BC",
  "schema_hash": "sha256:…",
  "drift": {"schema": null, "source": null},
  "extraction": {
    "provider": "anthropic",
    "model": "claude-opus-5-5",
    "litschema_version": "0.1.2",
    "created_at": "2026-10-05T15:41:12+00:00"
  },
  "review": {
    "status": "partial",
    "n_fields": 40,
    "n_reviewed": 12,
    "n_verified": 10,
    "n_overridden": 2
  },
  "grade": {
    "grade_id": "01M46C…",
    "model": "claude-opus-5-5",
    "flagged": 5,
    "high": 35, "medium": 3, "low": 1, "cannot_verify": 1
  },
  "fields": {
    "experiments[0].depth_cm": {},
    "experiments[0].ph": {
      "override": {"op": "replace", "value": 6.5}
    },
    "experiments[4]": {
      "override": {"op": "add", "value": {"id": "E5", "ph": 7.1}}
    }
  },
  "unfit": {}
}
```

Each key comes from one place. `doi` comes from the article's `bib_metadata`.
`run_id`, `schema_hash`, and `extraction` come from the review run's
`run.json`, never from the installed litschema. `drift` holds the reason the
run is stale in each way (see Stale runs), or `null` for a run that still
matches; `schema` is `null` for every record an export without `--allow-stale`
writes. `review` counts leaves as the review app does (`review_progress`, the
root identifier excluded): `unreviewed` when none are reviewed, `complete` when
all are, `partial` otherwise. `grade` counts bands from the run's current grade
(`specs/grading/spec.md`); `flagged` is medium + low + cannot_verify. A value
the store doesn't hold is `null`: no DOI, no recorded model, or no current
grade. A broken curated file or grade fails the export.

`fields` holds the decisions, keyed by base-run paths: `{}` for a verified
value, and an `override` for a correction (`replace`), a cleared value or
removed item (`remove`), or something a person supplied (`add`). It is empty
for an unreviewed article. `unfit` maps each entry that no longer fits the
schema to the reason. Its keys are value paths, and `added:i` for the i-th
added entry. Data output never embeds per-leaf audit flags. The run ID and
schema hash make the sidecar reproducible against the local store and Git
history.

The `add` op is what distinguishes a human-supplied value from an agent value
a human confirmed or corrected. No agent reasoning stands behind it, so a
consumer that requires model-produced values with line citations can exclude
adds using the sidecar alone.

JSONL data records retain schema-root shape and sorted keys. CSV uses
schema-derived scalar columns and JSON strings for multivalued or class-valued
slots. An empty CSV cell means the top-level slot is absent. Repeated export
against unchanged runs, active selections and curated files is
byte-deterministic.

## Values table

`--values-output PATH` writes one row per value, in the chosen format, after
the same refusals as the data output. `--all-runs` covers every published
non-error run of each included article; without it the table covers the
review run. `--all-runs` without `--values-output` exits 2.

Columns: `article_id`, `run_id`, `model`, `active`, `path`, `value`, `state`,
`approved_value`, `basis`, `source_lines`, `note`, `grade_band`,
`grade_confidence`, `grade_issue`, `reviewer`.

- Rows follow each run's leaves in document order, without the root
  identifier, then the values a person added.
- `state` is `verified`, `corrected`, `removed`, `added`, or `unreviewed`.
  Once an article has a review, only its base run's rows have a `state`; it is
  empty for other runs. Without a review, every row is `unreviewed`.
- `approved_value` holds the approved value of a corrected or added row. It is
  empty for a cleared value, which reads as `corrected`.
- An approved, corrected or added value that no longer fits the schema has no
  row, and the run's own value does not take its place. An added record with
  one such value inside is left out whole. A removed item
  keeps its row, even when its field is gone from the schema.
  Unreviewed values and rows of other runs are not checked.
- `note` is the extractor's note. `active` says whether the row's run is the
  active run.
- `basis`, `source_lines` and `note` come from the run's reasoning, and the
  grade columns from its current grade. Both resolve the exact path, else the
  nearest ancestor's entry, as the review app does.
- A value the store does not hold is `null` in JSONL and empty in CSV.

## DuckDB and MCP

`.litschema/explore.duckdb` is derived and disposable. The `articles` table
uses the all-data view: one review run per article, identifier backfilled,
schema scalar slots typed, and nested slots stored as JSON. Review provenance
is not added to DuckDB while the experimental freeze remains; audited analysis
uses export.

`litschema mcp [--rebuild] [--db-path PATH] [--transport stdio|http]
[--port 8765] [--max-rows 200]` builds or reuses the store, then serves:

- `run_sql(query)`, returning bounded TSV and engine errors as data;
- `describe_schema()`, returning tables, columns, counts, and samples;
- `get_linkml_schema()`, returning the current raw schema YAML.

Read-only enforcement belongs at the database connection, not query-text
filtering. Load summaries stay off stdout under stdio so MCP framing remains
valid. Schema-edit cache invalidation remains a separate deferred explore
concern; required schema provenance in `run.json` does not unfreeze it.

## Invariants

- Each record comes from exactly one run of one article: the base run when
  there is a review, the active run otherwise.
- A broken curated file fails loudly, as does an unreviewed article's broken
  pointer.
- All-data applies the curated file without dropping unreviewed values.
- Audited-data excludes unreviewed values.
- Raw run artifacts remain unchanged and recoverable.
- Export is deterministic.
- A stale run is never exported silently: export refuses schema drift unless
  `--allow-stale`, warns on source drift, and marks both in the audit sidecar.
- DuckDB remains derived, read-only, and non-authoritative.

## Test obligations

Implementation coverage must pin:

- review-run resolution, including a base run that isn't the active run, and
  mixed run IDs across a corpus;
- skipping an unreviewed article with no active run; a broken pointer failing
  for an unreviewed article and not for a reviewed one;
- a broken curated file stopping export with the article named and earlier
  files kept;
- refusal to combine extraction or reasoning from different runs;
- all-data with corrected, cleared and added values, removed elements
  dropped, and added elements appended;
- audited inclusion of verified, corrected and added values, object
  reconstruction, and omission of articles with no approved value;
- audit sidecars with run and schema provenance, the decisions, and unfit
  entries;
- deterministic JSONL and CSV, empty top-level cells, summaries, and repeated
  exports;
- the values table: one row per leaf with evidence resolved through ancestors,
  each state, added rows, no row for a value that no longer fits, no state off
  the base run under `--all-runs`, and refusal of `--all-runs` alone;
- refusal with exit 2 and no files written when a run's schema hash differs
  from the current schema, export with a warning under `--allow-stale`, a
  warning and no refusal when `article.md` differs from what the run records,
  per-article `drift` reasons, and null `drift` for a matching run;
- schema-derived CSV/DuckDB shaping;
- read-only MCP rejection and separation of deferred DuckDB schema staleness
  from required run provenance.
