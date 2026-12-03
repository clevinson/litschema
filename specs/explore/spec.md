# Capability: explore and export

Status: partially current.

Export is the stable analysis surface. The experimental DuckDB/MCP projection
remains deliberately frozen. Both consume the article store; neither becomes an
authority for runs, reviews, or schema history.

## Implementation status

Live today: `litschema export --format jsonl|csv [--output PATH]
[--audit-output PATH] [--values-output PATH] [--all-runs] [--allow-stale]
[--allow-unlinked]`. Data output is the all-data view. The audit sidecar is
live with the provenance, drift and summary keys below, and export refuses
stale runs and unlinked elements as described under Stale runs and Unlinked
elements. The values table is live. Also live: the frozen DuckDB store and
the `litschema mcp` server and its three tools.

Pending: `--view audited`, so there is no audited-data projection yet.

## Record resolution

For each article, consumers resolve `active-run.json` and read extraction,
reasoning and metadata from that one run. They never combine artifacts from
different runs. An article with no active run is skipped and counted. A
broken active pointer is an integrity error and fails the operation.

The data record is the effective document of `specs/reviews/spec.md`: the
active run's extraction with the article's curated file applied. Approved
values replace the run's, approved-empty values and removed list elements are
dropped, and added elements and values are appended. Curated entries that no
longer fit the schema are left out and counted. Raw values remain in the
immutable run artifact.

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
which articles, and points at `--allow-stale` and `--audit-output`.
WHEN `--allow-stale` is given, THEN export writes as usual and prints a warning
with the count. Re-extraction is the fix; the flag is the user saying they
know.
WHEN any included article has source drift, THEN export writes as usual and
prints a warning with the count. The values are what the run extracted; only
their line citations may be off.
Each article's audit record says why it is stale under `drift`.

## Unlinked elements

An article has unlinked elements when its curated file holds list elements
approved from another run that the active run has no link to
(`specs/reviews/spec.md`). Exporting both sets could count an element twice.

WHEN any included article has unlinked elements and `--allow-unlinked` is
absent, THEN export exits 2 before writing data or audit output and names
the articles.
WHEN `--allow-unlinked` is given, THEN export writes the active run's
elements followed by the unlinked approved ones, built from their approved
values alone, and prints a warning with the count. Each article's audit
record lists its unlinked elements.

## Export views

`litschema export --view all|audited [--format jsonl|csv] [--output PATH]
[--audit-output PATH] [--allow-stale] [--allow-unlinked]` defaults to
`--view all`.

### All-data

All-data contains every active-run value with the curated file applied.
Unreviewed values remain present. A removed list element is dropped, and an
approved-empty property is absent.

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
    "experiments[0]": {},
    "experiments[0].ph": {
      "override": {"op": "replace", "value": 6.5}
    },
    "experiments[4]": {
      "override": {"op": "add", "value": {"id": "E5", "ph": 7.1}}
    }
  }
}
```

Each key comes from one place. `doi` comes from the article's
`bib_metadata`. `run_id`, `schema_hash`, and `extraction` come from the active
run's `run.json`, never from the installed litschema. `drift` holds the reason
the run is stale in each way (see Stale runs), or `null` for a run that still
matches; `schema` is `null` for every record an export without
`--allow-stale` writes. `review` counts leaves as
the review app does (`review_progress`, the root identifier excluded):
`unreviewed` when none are reviewed, `complete` when all are, `partial`
otherwise. `grade`
counts bands from the run's current grade (`specs/grading/spec.md`); `flagged`
is check + low + cannot_verify. A value the store doesn't hold is `null`: no
DOI, no recorded model, or no current grade. A corrupt review or grade fails
the export.

`fields` holds the curated decisions as they apply to the active run, keyed
by that run's paths: `{}` for a verified value, and an `override` for a
correction (`replace`), an approved-empty value or removed element
(`remove`), or something a person supplied (`add`). `unlinked` lists the
curated paths of unlinked elements. `unfit` maps curated entries that no
longer fit the schema to the reason. Data output never embeds per-leaf audit
flags. The run ID and schema hash make the sidecar reproducible against the
local store and Git history.

The `add` op is what distinguishes a human-supplied value from an agent value
a human confirmed or corrected. No agent reasoning stands behind it, so a
consumer that requires model-produced values with line citations can exclude
adds using the sidecar alone.

JSONL data records retain schema-root shape and sorted keys. CSV uses
schema-derived scalar columns and JSON strings for multivalued or class-valued
slots. An empty CSV cell means the top-level slot is absent. Repeated export
against unchanged active selections and curated files is byte-deterministic.

## Values table

`--values-output PATH` writes one row per value, in the chosen format, after
the same refusals as the data output. `--all-runs` covers every published
non-error run of each included article; without it the table covers the
active run. `--all-runs` without `--values-output` exits 2.

Columns: `article_id`, `run_id`, `model`, `active`, `path`, `value`, `state`,
`approved_value`, `basis`, `source_lines`, `note`, `grade_band`,
`grade_confidence`, `grade_issue`, `reviewer`, `review_note`.

- Rows follow each run's leaves in document order, without the root
  identifier, then the values a person added.
- `state` compares that run's value with the curated file: `verified`,
  `corrected`, `removed`, `added`, or `unreviewed`. `approved_value` holds the
  approved value of a corrected or added row.
- `basis`, `source_lines` and `note` come from the run's reasoning, and the
  grade columns from its current grade. Both resolve the exact path, else the
  nearest ancestor's entry, as the review app does.
- A value the store does not hold is `null` in JSONL and empty in CSV.

## DuckDB and MCP

`.litschema/explore.duckdb` is derived and disposable. The `articles` table
uses the all-data view: one active run per article, identifier backfilled,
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

- Each record comes from exactly one article's active run.
- Missing active selection is counted; a broken pointer fails loudly.
- All-data applies the curated file without dropping unreviewed values.
- Audited-data excludes unreviewed values.
- Raw run artifacts remain unchanged and recoverable.
- An approved list element is never dropped: export refuses unlinked
  elements unless `--allow-unlinked`, and marks them in the audit sidecar.
- Export is deterministic.
- A stale run is never exported silently: export refuses schema drift unless
  `--allow-stale`, warns on source drift, and marks both in the audit sidecar.
- DuckDB remains derived, read-only, and non-authoritative.

## Test obligations

Implementation coverage must pin:

- per-article active-run resolution and mixed run IDs across a corpus;
- skip/count behavior for no active run and failure for broken pointers;
- refusal to combine extraction or reasoning from different runs;
- all-data with corrected, emptied and added values, removed elements
  dropped, and added elements appended;
- refusal with exit 2 and no files written for unlinked elements, both sets
  written under `--allow-unlinked`, and the audit record listing them;
- audited inclusion of verified, corrected and added values, object
  reconstruction, and omission of articles with no approved value;
- audit sidecars with run and schema provenance, the decisions as they apply
  to the active run, and unfit entries;
- deterministic JSONL and CSV, empty top-level cells, summaries, and repeated
  exports;
- the values table: one row per leaf with evidence resolved through
  ancestors, each state, added rows, every run under `--all-runs` scored
  against the same approvals, and refusal of `--all-runs` alone;
- refusal with exit 2 and no files written when a run's schema hash differs
  from the current schema, export with a warning under `--allow-stale`, a
  warning and no refusal when `article.md` differs from what the run records,
  per-article `drift` reasons, and null `drift` for a matching run;
- schema-derived CSV/DuckDB shaping;
- read-only MCP rejection and separation of deferred DuckDB schema staleness
  from required run provenance.
