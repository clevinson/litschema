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

One file per article, holding what a person approved. `values` has one entry
per approved value, with the run it was approved from. `elements` gives each
list element a permanent ID and links it to its position in a run, so paths
do not depend on one run's ordering. A removed element is marked, and an
element a person added carries its whole value.

```json
{
  "version": 1,
  "elements": {
    "experiments[kfqzmbtx]": {
      "origins": [{"run": "01J2Q4Y7…", "path": "experiments[0]"}]
    },
    "experiments[pdwhcvsa]": {
      "origins": [{"run": "01J2Q4Y7…", "path": "experiments[1]"}],
      "removed": true
    }
  },
  "values": {
    "site_name": {"value": "Nsukka Research Farm", "source": "01J2Q4Y7…"},
    "experiments[kfqzmbtx].ph": {
      "value": 6.5, "source": "01J2Q4Y7…",
      "note": "table 2 corrects the prose"
    }
  }
}
```

Review state is not stored. A value is verified when the run's value equals
the approved one and corrected when it differs, for whichever run you compare.
`litschema validate` checks the file after a hand edit.
