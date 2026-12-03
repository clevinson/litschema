# What goes in git

A litschema project is meant to live in a git repository. `init` writes a
`.gitignore` for keeping paper PDFs, `article.md`, and figures out of the
commit history.

**Committed:**

- `litschema.yaml`, your schema, `domain_context.md`, and
  `.codex/config.toml` (if you use Codex)
- per paper: `article-metadata.json`, `prepared-text.json`, `active-run.json`,
  and `curated.json`
- per run: the extraction, reasoning, `run.json`, and grades

**Kept local:**

- PDFs, in `papers-inbox/` and `data/papers/`
- `article.md` and `figures/`, which `litschema prepare-text` rebuilds from the
  PDF
- `.litschema/`, the cache for the DuckDB store and the schema files the
  skills read
- litschema's skills in `.claude/skills/` and `.agents/skills/`, which
  `litschema skills install --project` installs

Most papers can't be redistributed, so the repository stays shareable. A
collaborator installs the pinned litschema version, runs
`litschema skills install --project` for their agent, adds their own copies of
the PDFs, and runs `litschema prepare-text --all`. `prepared-text.json`
records the hashes of the PDF and the text, so you can both check you're
reading the same thing.

Extracted values, the extractor's notes, and the grader's issues can quote
short passages from the papers. Check them before you make the repository
public.
