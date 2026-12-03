# Concepts

## The pipeline

```text
LinkML schema -> generated JSON Schema -> runs (values + cited lines) -> your decisions -> export
```

Your LinkML schema is the source. litschema generates a JSON Schema from it
and validates every extraction against that. A run holds a model's candidate
values and the lines it cites for each; nothing edits a run after it is
published. A grade is a second model's score for a value. Your decisions
(verify, correct, remove, add) are saved separately from the extracted values.
An export starts from the run you reviewed, or the active run if you haven't
reviewed the paper, and applies your decisions.

A cited line shows where a value came from. It doesn't show that the value
answers the question the field asks, or that nothing was left out. Those are
what review is for.

## One folder per paper

```text
data/papers/<article-id>/
  <article-id>.pdf
  article-metadata.json        title, authors, DOI; provenance-tagged
  article.md                   prepared text, one line per paragraph
  prepared-text.json           how the PDF was converted, with hashes
  figures/                     images pulled from the PDF
  active-run.json              the run the review app shows
  curated.json                 your approvals, corrections, removals, additions
  extraction-runs/<run-id>/
    agent-extraction.json      the values (valid against your schema)
    agent-reasoning.json       per value: cited lines, basis, note
    run.json                   input hashes, model, litschema version
    grades/<grade-id>.json     the grader's confidence per value
```

It's all plain JSON, so you can diff it in git. You can commit everything
except the PDFs, text, and figures, which the default `.gitignore` excludes.
See [What goes in git](git.md).

## Runs never change

Re-extracting a paper creates a new run beside the old one; nothing gets
overwritten. `run.json` records the SHA-256 of the prepared text, the domain
context, the prompt (skill), and the schema, plus the litschema version and,
when known, the model and effort that produced the run. Publishing refuses if
`article.md` no longer matches the conversion record.

The project can move on from a run: the schema changes, or `article.md` is
re-converted. litschema reports both: the review app marks the article and
`status` counts it. `export` refuses runs on an older schema until you pass
`--allow-stale`, because a CSV shaped by the new schema has no column for an
old value. A changed `article.md` only warns, since old line citations may name
other lines but the values are unchanged. Re-extracting fixes both for a paper
you haven't reviewed. A reviewed paper keeps its old run.

## A review is based on one run

Your first decision on a paper picks its base run: the run you were looking at.
Every later decision on that paper belongs to the same run.

- Other runs of the paper are view only.
- Publishing a new run of a reviewed paper doesn't activate it.
- `export`, `mcp` and the review counts in `status` use the base run. `grade`
  and `runs activate` work on the active run.
- To review another run, undo every decision on the paper, then run
  `litschema runs activate`. Undoing them all deletes the review, so commit
  `curated.json` to git first. The base run must be active while you undo.
  litschema can't move a review to another run, or clear one in a single step,
  yet.

If `curated.json` can't be read or its run is missing, litschema blocks that
paper until you fix or remove the file. Removing it deletes the review, so
commit the file to git first. `export` stops and names the paper.

If a schema change means an approved value no longer fits, the value stays in
`curated.json`. Export leaves the field out, says how many it left out, and
doesn't use the run's own value instead. The values table leaves it out too.

## How each value was extracted

For each value, the extractor writes the lines it cites and a `basis`:

| basis | meaning |
|---|---|
| `stated` | the text says it |
| `converted` | a unit or format conversion (6°52′ N to 6.87) |
| `normalized` | mapped onto a schema term ("sandy loam" to an enum) |
| `calculated` | computed from stated numbers |
| `inferred` | follows from the text, but the text doesn't say it |
| `assumed` | a default the paper doesn't support |

Any basis other than `stated` needs a one-line `note` saying how the extractor
got the value.

## Grading

`litschema grade` gives each value and its evidence to a separate model, which
returns the probability that the value is correct. That's a score for the
value; the grader doesn't rate its own judgment. The review app turns the
probability into bands:

| band | confidence |
|---|---|
| high | ≥ 0.9 |
| medium | 0.6 to 0.9 |
| low | < 0.6 |
| can't verify | no score |

Values below 0.9 carry a one-line `issue`. In an 18-paper pilot, 85% of
`stated` values scored high and none scored low, while 29% of `inferred` values
scored low. Grades sit beside the run and never change the extraction.

## Metadata

Bibliographic fields fetched from a DOI registry are marked with their source
and locked. litschema may replace a machine-written value with registry data;
it overwrites a human edit only when you sync that paper from its DOI or pass
`--force`. Papers without a DOI work the
same way.

## Schemas

You define the extraction schema in LinkML YAML, and it marks its root class
with `tree_root: true`. litschema generates a JSON Schema from it with LinkML's
generator and validates against that. Validation is closed-world: litschema
rejects any field the schema doesn't define. `litschema mcp` (experimental)
builds a DuckDB database from the schema and the same runs `export` reads, with
your decisions applied, and serves it read-only over MCP.

## Known limits

Tables that a PDF stores as images arrive as figures, so a value from one cites
the figure rather than a row. The
[changelog](https://github.com/clevinson/litschema/blob/main/CHANGELOG.md)
lists the rest for each release.
