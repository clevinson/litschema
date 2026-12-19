---
name: extract-article
description: "Extract structured metadata and per-field reasoning from a research paper using schema and domain context. Use when asked to extract, process, or analyze an article for a litschema project."
context: fork
allowed-tools: Read, Write, Bash, Glob, Grep
---

# Extract Article Metadata

You are extracting structured research metadata from a paper for a systematic review meta-analysis.

## Setup Gate

Before running extraction, verify you are in a litschema project by checking for `litschema.yaml` in the current directory or a parent directory.

Run every command as `litschema`, the CLI on PATH. Confirm it works before continuing:

```bash
litschema status
```

- **Exit code 127 (command not found):** stop and tell the user to install it with `uv tool install litschema`.
- **Exit code 3 (version mismatch):** the project pins a different litschema version, or its installed skills are out of date. Stop and show the user the message exactly as printed. Do not edit `litschema.yaml`, reinstall litschema, or reinstall skills yourself; which version a project runs is the user's decision.

Any later command that exits 3 means the same thing: stop and relay it.

If `litschema.yaml` is missing, stop and tell the user this skill must be run from a litschema project directory. Ask them to either point you to the folder containing `litschema.yaml`, or run `litschema init <project-directory>` before extraction.

## Input

The user will provide an `article_id` (e.g., `bell-2024`). You must:
1. Read the domain context from `domain_context.md`
2. Generate runtime schema context:
   ```bash
   litschema agent prepare-schema-context
   ```
3. Read `.litschema/runtime/extraction_schema.json` and `.litschema/runtime/reasoning_schema.json`
4. Ensure full-text markdown exists for this article:
   ```bash
   litschema prepare-text {article_id}
   ```
5. Read the full-text markdown from `data/papers/{article_id}/article.md`

If the markdown file still doesn't exist or is < 100 characters after running
`litschema prepare-text {article_id}`, write an error marker:
```json
{"article_id": "{article_id}", "error": true, "reason": "markdown file missing or empty"}
```
to `data/papers/{article_id}/agent-extraction.json`.

## How to Extract

1. **Domain context** (`domain_context.md`) tells you what the research domain is and gives domain-specific extraction rules and field guidance. Follow these rules exactly.
2. **Extraction schema** (`.litschema/runtime/extraction_schema.json`) is already generated with the correct top-level root object. Read it for fields, types, enums, and descriptions; do not infer a different root from `$defs`.
3. **Reasoning schema** (`.litschema/runtime/reasoning_schema.json`) defines the format for your reasoning output.
4. **The article markdown** and the figures it links are your sole data source. Extract ONLY from them.

**CRITICAL: Extract ONLY from the markdown file provided and the figures it links. Do NOT use any information from memory files, conversation context, prior knowledge about this paper, or other articles. Every extracted value must come from the text of this specific paper.**

Extract ONLY non-bibliographic fields. Bibliographic fields (title, DOI, year, authors, publisher, journal, abstract, keywords) are source metadata (what the document IS, not what it SAYS). The backfill step at the end of this skill handles them, never the schema extraction.

## Figures

Lines like `![](figures/NAME)` are figures from the PDF. When a value may sit in a figure or an image-only table (often right after a "Table N" or "Figure N" caption line), open `data/papers/{article_id}/figures/NAME` with the Read tool and read it. Cite the figure's line, and the caption line, in `source_lines`. If you can't read a value from the image, leave it out; never guess.

## Output 1: Extraction JSON

Write valid JSON to `data/papers/{article_id}/agent-extraction.json`. Create the
article directory first if needed.

The output must conform to the extraction schema. Include `article_id` when the schema requires it. Do not add top-level `confidence` or `reasoning` fields unless the project schema explicitly defines them; extraction rationale belongs in `agent-reasoning.json`.

**Missing values:** Omit the key when the paper does not mention the value. Do not write `null` or an empty array in its place.

## Output 2: Extraction Reasoning

Write a SEPARATE reasoning file to `data/papers/{article_id}/agent-reasoning.json`.

This file records, for each value, where it came from and how you got it. Every non-identifier leaf field in the extraction MUST have an entry. A separate grader later checks each value against the lines you cite, and your `basis` and `note` tell it what to check.

```json
{
  "fields": [
    {"path": "site_name", "value": "Nsukka Research Farm", "source_lines": "L5", "basis": "stated"},
    {"path": "latitude", "value": "6.87", "source_lines": "L6", "basis": "converted",
     "note": "Converted 6°52' N to decimal degrees."}
  ]
}
```

### Reasoning format rules

- **path**: the field's path from the extraction root, with no leading dot: property names joined by `.` and array positions in brackets (e.g., `foo.bar[0].baz`)
- **value**: the extracted value rendered as text for cross-reference with the extraction JSON
- **source_lines**: comma-separated line references from the markdown. Use `L{n}` for single lines, `L{start}-L{end}` for ranges. Example: `L23-L34,L55,L80-L90`
- **basis** (required): how you got the value from the cited lines. One of:
  - `stated`: read directly from the cited lines
  - `converted`: stated, then converted between units or formats
  - `normalized`: mapped onto a schema enum value or controlled list
  - `calculated`: computed from other numbers in the paper
  - `inferred`: reasoned from context rather than stated
  - `assumed`: a default or outside knowledge filled it
- **note**: one line saying HOW the value was derived (the conversion, the mapping, the calculation, the inference). Required when `basis` is not `stated`; omit it when it is. Don't restate the cited text.
- Pick the most honest basis. A value you had to choose among alternatives or read between the lines for is `inferred`, not `stated`.
- Don't add `confidence` or `reasoning` keys, per field or at the top level.
- Skip `article_id`; document every extracted domain data field

## Validation

After writing both JSON files, run these validation commands. A file is valid only if the corresponding command exits 0.

```bash
# Validate extraction against schema
litschema validate data/papers/{article_id}/agent-extraction.json

# Validate reasoning against schema
litschema agent validate-reasoning data/papers/{article_id}/agent-reasoning.json
```

If either command exits nonzero, read the errors, fix the JSON, and re-run the failed command. Max 3 attempts. Common errors:
- Invalid enum value: check the runtime JSON Schema for allowed values
- Extra property: field name not in the schema
- Wrong type: e.g., string where number expected
- Missing `fields` or `path`/`source_lines`/`basis`: every reasoning entry needs these
- `basis X needs a note`: add a one-line `note` for any basis other than `stated`

Do NOT finish until both validation commands exit 0 or you have exhausted retries.

After both validation commands exit 0, the staged files are ready to publish.

**If your instructions say a conductor will publish, stop here** and report
that the article is staged and validated. Do not run `record-extraction`. The
conductor publishes because it chose the model you are running on, and it is
the only party that knows that with certainty.

**Otherwise publish the run yourself:**

```bash
litschema agent record-extraction {article_id}
```

This consumes the two staged files into an immutable run directory
(`data/papers/{article_id}/extraction-runs/<run-id>/`), records the schema and
input hashes in `run.json`, and activates the run (`active-run.json`). If the
paper has been reviewed, the run is published and not activated, and the
command says so. If it exits nonzero, read the error; publication refuses to
proceed rather than recording an incomplete run.

**Never pass `--model` or `--provider` describing yourself.** You cannot
observe which model you are; a model's belief about its own identity is not
reliable, and a wrong value here silently misattributes the extraction. Pass
those flags only to relay a value your instructions gave you verbatim, and
omit them entirely otherwise. An absent model is correct and honest; a guessed
one is a false record that nothing downstream can detect.

## Backfill Bibliographic Metadata

After recording provenance, backfill what the document IS (as opposed to what
it SAYS, the extraction above). The contract is defined in
`specs/bib-metadata/spec.md` in the litschema source repository (it is not
copied into user projects); everything you need is below. Two rules apply
throughout: never edit `article-metadata.json` by hand, and never invent
values not visible in the document.

1. Check the document's front matter / title page for a printed DOI.
2. **DOI found: registry first.** Record it and lock from the registry in
   one guarded command; do NOT transcribe bibliography yet:

   ```bash
   litschema meta set {article_id} --source auto --doi 10.1234/example --sync
   ```

   - Output says the metadata is **locked** → done; skip step 3 entirely. The
     registry's values outrank anything you could read off the page.
   - Output says **NOT locked** (registry down, or no usable record) → the
     DOI is recorded and a later sweep will retry the lock; continue to
     step 3 so the record has readable metadata meanwhile.
   - Error starts with **refusing:** (the metadata is human-edited or
     registry-locked) → that is the guard working. STOP; skip step 3 as
     well, and do NOT retry with `--force`. The existing metadata outranks
     your reading.
   - Error says **not a valid DOI** → re-check your transcription against the
     document and retry once; if it still fails, treat the document as having
     no usable DOI and go to step 3 (without `--doi`).
3. **No DOI on the document, or the sync half failed.** Transcribe the
   bibliographic fields you can see (title, authors OR corporate author,
   year, journal/venue if applicable) and write them in one guarded command
   (include only the options you have values for):

   ```bash
   litschema meta set {article_id} --source auto \
     --title "..." --authors "A. Author, B. Author" --year 2024 --journal "..."
   ```

   Same guard rules: an error starting with *refusing:* means skip silently
   (never `--force`); a *rejected value* (e.g. malformed input) means drop
   the offending option and retry once so the good fields still land.

## Checklist

Before finishing, verify:
- [ ] the staged extraction passed validation before publishing
- [ ] `data/papers/{article_id}/agent-reasoning.json` exists and passes reasoning validation
- [ ] `agent record-extraction` exited 0 (run published, and activated unless
  the paper has been reviewed; staged files consumed)
- [ ] Bibliographic backfill was attempted via `meta set --source auto` (with `--doi ... --sync` when a DOI was visible; transcription only as the fallback)
- [ ] Every non-identifier leaf field in the extraction has a corresponding reasoning entry with a `basis`, and a `note` when the basis is not `stated`
- [ ] All `source_lines` reference real line numbers from the markdown
- [ ] No data was extracted from the References/Bibliography section
