# File formats

Every file is JSON. The [specs](https://github.com/clevinson/litschema/tree/main/specs)
define each format; these examples are shortened.

## `agent-reasoning.json`

One entry per extracted value. `note` is required unless `basis` is `stated`.

```json
{
  "fields": [
    {"path": "site_name", "value": "Nsukka Research Farm",
     "source_lines": "L5", "basis": "stated"},
    {"path": "latitude", "value": "6.87", "source_lines": "L6",
     "basis": "converted", "note": "Converted 6°52' N to decimal degrees."}
  ]
}
```

## `run.json`

Written by litschema when it publishes a run. The agent never writes this file.
`provider` and `model` are there only when whoever published the run named them.

```json
{
  "version": 1,
  "run_id": "01J2Q4Y7Y9K0M3T6W8X1Z5A9BC",
  "article_id": "beerling-2024",
  "created_at": "2026-07-26T18:04:11Z",
  "schema_hash": "sha256:9f2a…",
  "inputs": {
    "prepared_text": "sha256:c41d…",
    "domain_context": "sha256:7be0…",
    "skill": "sha256:1a88…"
  },
  "agent": {
    "harness": "claude-code", "harness_version": "2.1.219",
    "provider": "anthropic", "model": "claude-opus-5", "effort": "high"
  },
  "litschema": {"version": "0.1.3", "source": "release"},
  "conversion": {
    "tool": "pymupdf4llm", "tool_version": "1.28.2",
    "pdf_sha256": "sha256:5e0a…", "text_sha256": "sha256:c41d…"
  }
}
```

## `grades/<grade-id>.json`

One file per grading pass. The newest grade whose input hashes still match the
run is the current one.

```json
{
  "version": 2,
  "grader": {"harness": "claude-code", "model": "claude-sonnet-5",
             "rubric_sha256": "sha256:…", "bands": {"high": 0.9, "medium": 0.6}},
  "inputs": {"extraction": "sha256:…", "reasoning": "sha256:…",
             "prepared_text": "sha256:…"},
  "fields": [
    {"path": "experiments[0].ph", "confidence": 0.72,
     "issue": "pH read from a figure axis, not the text."},
    {"path": "experiments[0].depth_cm", "confidence": 0.97}
  ]
}
```

## `curated.json`

One file per paper, holding a person's approvals, corrections, removals and
additions. The top-level `run` names the base run, and every path is a position
in that run. Each entry also names the run. If a git merge mixes entries from
two runs, `litschema validate` reports it.

```json
{
  "version": 2,
  "run": "RUN_1",
  "values": {
    "focus_areas[0]": {"value": "soil_health", "source": "RUN_1"},
    "site.country": {"value": "Canada", "source": "RUN_1"},
    "tillage": {"value": "no_till", "run": "RUN_1"},
    "treatments[2].rate": {"value": null, "source": "RUN_1"}
  },
  "removed": [
    {"path": "focus_areas[1]", "run": "RUN_1"},
    {"path": "treatments[3]", "run": "RUN_1"}
  ],
  "added": [{"list": "focus_areas", "value": "agronomic", "run": "RUN_1"}]
}
```

- `values` holds single values, approved or corrected. `null` means the paper
  doesn't report it. `source` is the run the value was reviewed on. A field a
  person filled in has `run` instead, like `tillage` here, and is never `null`.
- `removed` lists the list items a person removed. Each has `run`.
- `added` lists the items a person added. They follow the run's own items, in
  the order shown. Each has `run`.
- `reviewer` is optional on any entry.

Review state is not stored. A value is verified when it equals the base run's
value and corrected when it differs. litschema deletes a file with no
decisions. After a hand edit, run `litschema validate`.
