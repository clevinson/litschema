# Changelog

Notable changes to litschema, newest first.

## Before you upgrade

**litschema is early software. Extracted data may need regenerating
when you update it.**

Until version 1.0, an update can change the format of the files litschema
writes: the extraction JSON, the review file, the metadata manifest. When that
happens, litschema does not convert your old files. It expects you to
re-run the step that produced them, which is why every step is repeatable from
your PDFs.

What this means in practice:

- **Your PDFs and your schema are safe.** They are your inputs; litschema never
  rewrites them.
- **Extractions and prepared text can be regenerated** by re-running the
  pipeline. Doing so costs model time, not work.
- **Human review is the thing to protect.** Reviews are the one artifact you
  cannot regenerate. Keep your project in Git, and read the **Breaking
  changes** section of any release before you update a project you have
  reviewed.

Each release below says plainly whether it breaks a format. Once litschema
reaches 1.0, formats stop changing without a migration path.

______________________________________________________________________

## What goes in this file

Changes that affect someone *using* litschema: new capability, changed
behaviour, removed surface, fixed defect. Anything implemented and then
reverted before a release does not appear.

Work with no user-visible effect (refactors, test and build infrastructure,
performance) is listed under **Internal**, kept separate so the sections above
stay readable as a record of what changed for you. It is here because this
project asks people to trust extracted data, and how the thing is tested and
kept honest is part of that case.

Specs follow the same rule. A spec edit is listed only when it changes what the
product does or admits; correcting a spec to match code that never moved is
bookkeeping, not a release note. Where a spec described unbuilt behaviour,
that belongs under **Known limits** rather than **Removed**, since nothing
anyone relied on went away.

Format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Breaking changes

- `review.json` inside a run is no longer read, and litschema does not
  convert it. Reviews made with earlier versions need redoing.
- Publishing a new run of a reviewed paper no longer activates it. The paper
  keeps the run its review is based on. Other runs of it are view only in the
  review app, and the server refuses decisions on them.
- Review notes are gone. The review endpoints no longer take a `note`. The
  extractor's notes stay.

### Added

- Each paper's review is one `curated.json`, based on one run. It holds the
  values a person approved, corrected, removed or added, and the run each
  approved value came from. The first decision picks the run. Undoing the last
  one deletes the file and frees the paper. The base run must be active to undo
  in the review app. Commit the file to git first to keep a copy.
- The review app reviews simple lists item by item. A checkmark beside a list's
  name accepts what is left, in lists of two or more. A removed item stays
  crossed out and can be restored.
- The review app has Add item, for simple lists, and Add field, for simple
  fields the run left out.
- `litschema validate` checks every curated file and lists approved values
  that no longer fit the schema.
- `litschema validate` reports a `null` list that is both approved as empty and
  given items.
- `litschema export --values-output PATH` writes one row per value: article,
  run, model, path, value, review state, approved value, basis, cited lines,
  the extractor's note, grade band and confidence, and reviewer. `--all-runs`
  covers every published run of each paper. Once a paper has a review, only
  the run it is based on has a review state.
- A graded paper shows a counter of unreviewed values the grader flagged,
  beside the review progress. Each click jumps to the next flagged value in
  document order, opening its section if collapsed.
- The review endpoints take an optional `expected` value, and refuse a change
  to an added item that has moved.

### Changed

- `export` and `mcp` read the run a review is based on, and the active run for
  other papers. `status` counts review decisions the same way. After upgrading,
  run `litschema mcp --rebuild` once.
- A broken `curated.json`, or one whose run is missing, blocks its paper.
  `export` and `mcp` stop and name the paper. `status` and `runs list` report
  it and continue.
- A schema change no longer drops approved values from the review. Export
  and the values table leave out the ones that no longer fit, and export says
  how many. The run's own values do not replace them.
- For a reviewed paper on an older schema or changed text, `export` and the
  review app say the review keeps its run, and no longer suggest re-extracting.
- A refused export leaves the earlier output files as they were.
- Blank corrections are refused. Clearing an object that holds an
  identifier is refused.
- Identifier slots are reviewed and counted like any value. Only the root
  record's identifier, the article's ID, is skipped.
- Accepting a section writes one entry per value.
- The review endpoints moved from `/api/annotations/` to `/api/curation/`.
  The audit sidecar gains `unfit`.

## [0.1.3] — 2026-12-02

### Breaking changes

- The `check` grade band is now `medium`, in grade files, `grade` output and
  the review app. The grading rubric changed too, so `grade --all` regrades
  every run graded before 0.1.3. Reviews load unchanged.
  ([#43](https://github.com/clevinson/litschema/pull/43))
- The `litschema-onboard` skill is now `litschema` (`/litschema` in Claude
  Code, `$litschema` in Codex). It starts from wherever the project stands:
  schema design on a first run, then preparing and extracting new papers,
  grading, and review. In existing projects, run
  `litschema skills install --project --force` and delete the old
  `litschema-onboard` skill folders. ([#38](https://github.com/clevinson/litschema/pull/38))
- Project skills are gitignored: the pinned litschema version already fixes
  their text, and each collaborator installs them for their own coding
  agent. In existing projects, run `git rm -r --cached` on
  `.claude/skills/<skill>` and `.agents/skills/<skill>` for litschema's
  skills to stop tracking them. The version pin checks every project copy.
  ([#34](https://github.com/clevinson/litschema/pull/34))
- `litschema export` exits 2 on a project whose active runs were extracted
  against an older schema. Re-extract those articles, or pass
  `--allow-stale`. ([#41](https://github.com/clevinson/litschema/pull/41))

### Added

- `litschema export` refuses to write when an active run was extracted against
  an older schema, and names the articles. `--allow-stale` exports anyway. A
  run whose `article.md` changed since extraction exports with a warning. The
  audit sidecar's new `drift` key says why each article is stale. Before this,
  a renamed slot made export exit 0 with the value and its reviewer correction
  missing from the CSV.
  ([#41](https://github.com/clevinson/litschema/pull/41))
- The review app marks articles whose `article.md` changed after their run
  was extracted, in the overview and beside the Extraction Review heading,
  since their line citations may point at other lines now. `/api/articles`,
  `/api/markdown` and `/api/rendered` carry `source_drift`. `litschema status`
  reports the count.
  ([#41](https://github.com/clevinson/litschema/pull/41),
  [#44](https://github.com/clevinson/litschema/pull/44))
- `litschema assemble` recognises the same PDF under another filename and
  reports the article that already holds it, instead of creating a second
  article with the same content hash.
  ([#41](https://github.com/clevinson/litschema/pull/41))
- `litschema grade` can run through Codex (`codex exec`) with GPT models as
  well as Claude Code. Pin the harness and model with `models.grade` in
  `litschema.yaml`; `--harness` and `--model` override it. `init` writes
  Claude Code with Sonnet. Codex needs a model set, gets cited figures as
  attached images, and records usage but no cost.
  ([#33](https://github.com/clevinson/litschema/pull/33))
- `litschema export --audit-output PATH` writes one JSONL record per article:
  DOI, run, model, litschema version, schema hash, review status (`complete`,
  `partial`, `unreviewed`) with counts, the current grade's flags, and the
  review entries. Data rows keep the schema's shape.
  ([#30](https://github.com/clevinson/litschema/pull/30))
- Sections in the review app's Audit table collapse. A collapsed section shows
  a one-line summary: field count, verified, edited, unreviewed, and grader
  flags. A section whose fields are all reviewed starts collapsed. One you
  finish during a visit collapses when you select a field outside it.
  Previous and Next open a collapsed section to reach its field.
  ([#43](https://github.com/clevinson/litschema/pull/43))
- Free-text fields edit in a box that wraps and grows with the value. Enter
  saves, Shift+Enter adds a line break. Value cells keep line breaks.
  ([#43](https://github.com/clevinson/litschema/pull/43))
- A docs page on what goes in git: the files a project commits and the ones
  `init` ignores. ([#32](https://github.com/clevinson/litschema/pull/32))

### Changed

- The `extract-article` skill writes reasoning paths in the canonical form,
  `experiments[0].ph` with no leading dot. Older runs with a leading dot stay
  valid.
  ([#41](https://github.com/clevinson/litschema/pull/41))
- litschema requires Python 3.13 or 3.14. `onnxruntime`, which PDF conversion
  needs, has no wheels for 3.15 yet, and uv picks the newest Python it can.
  ([#40](https://github.com/clevinson/litschema/pull/40))
- The Claude Code grader no longer removes `ANTHROPIC_API_KEY`,
  `ANTHROPIC_AUTH_TOKEN`, or `ANTHROPIC_BASE_URL` from its environment. It
  pays the way your `claude` does, like extraction, so API-key and gateway
  users can grade. `grade` prints a note when a key will bill the API.
  ([#36](https://github.com/clevinson/litschema/pull/36))
- The `litschema` skill follows the user's request. A task that departs from
  the usual order (a schema change after review, a batch without a pilot) gets
  one message on what happens and a confirming question, then the skill does
  what the user decides. It still refuses to hand-edit published runs, publish
  an extraction that failed validation, or invent values.
  ([#38](https://github.com/clevinson/litschema/pull/38))
- `init` and `skills install --project` set the project up for each coding
  agent whose config folder exists, as roborev does: `~/.claude` (or
  `$CLAUDE_CONFIG_DIR`) for Claude Code, `~/.codex` (or `$CODEX_HOME`) or
  `~/.agents` for Codex. When it finds neither, it asks for `--agent`, which
  also overrides detection. Skills go where each agent looks:
  `.claude/skills/` for Claude Code, `.agents/skills/` for Codex. For Codex,
  `init` also writes `.codex/config.toml` allowing network access so DOI
  lookups work.
  ([#34](https://github.com/clevinson/litschema/pull/34))
- `skills install --local` is now `skills install --project` (`--local` still
  works), matching the project/user scopes other agent tools use.
  ([#34](https://github.com/clevinson/litschema/pull/34))
- Global installs honor `$CLAUDE_CONFIG_DIR` and `$CODEX_HOME`. For Codex they
  use `~/.codex/skills`, or `~/.agents/skills` when only `~/.agents` exists.
  ([#34](https://github.com/clevinson/litschema/pull/34))
- When a project already has a `.codex/config.toml` without network access,
  `init` and `skills install --project` leave it alone and warn that DOI
  lookups will fail inside Codex.
  ([#34](https://github.com/clevinson/litschema/pull/34))
- Docs, `init`'s next steps, and the onboarding skill name Claude Code and
  Codex instead of Claude Code alone.
  ([#34](https://github.com/clevinson/litschema/pull/34))
- A run published from a Codex shell records `harness: codex` and its version
  from `CODEX_VERSION`.
  ([#34](https://github.com/clevinson/litschema/pull/34))
- `export` help and docs say what it writes: every value with review
  corrections applied, including unreviewed ones. It prints how many articles
  are fully, partly, and not reviewed.
  ([#30](https://github.com/clevinson/litschema/pull/30))
- The document pane's Rendered tab is called Markdown. It shows the formatted
  text, or raw lines when a document can't be rendered.
  ([#43](https://github.com/clevinson/litschema/pull/43))
- The evidence box groups what the extraction said under "Extraction" and
  shows the grade in a separate "Independent grader" block that names the
  grader model and is ruled in its band colour.
  ([#43](https://github.com/clevinson/litschema/pull/43))

### Removed

- The review app's "Flagged first" order. It pulled a document's flagged
  fields out of their experiments and sections, so related values were read
  apart. Fields keep document order; the Flags column and chip on the overview
  still find graded documents with flags.
  ([#43](https://github.com/clevinson/litschema/pull/43))
- The Raw lines tab. The rendered view replaces it; raw lines still show when
  a document can't be rendered.
  ([#43](https://github.com/clevinson/litschema/pull/43))

### Fixed

- `prepare-text` no longer marks table text as struck out. pymupdf4llm reads a
  table rule drawn through a row as a strikeout and wrapped those cells in
  `~~`; `prepare-text` now strips the markers and keeps the text. Re-run
  `prepare-text --force` to regenerate affected articles. Line numbers don't
  change, but the prepared-text hash does.
  ([#43](https://github.com/clevinson/litschema/pull/43))
- The version-pin error suggests `uv tool install litschema==<pin>` only when
  the pin is a release. For a dev-build pin it says the build isn't on PyPI.
  Its other option now works in either direction and includes the skills
  reinstall, so the skills check doesn't stop the next command.
  ([#31](https://github.com/clevinson/litschema/pull/31))

### Internal

Test and build changes with no effect on what the tool does.

- Tests pass when the checkout sits inside another git repository: the
  repo check honors `GIT_CEILING_DIRECTORIES`. ([#41](https://github.com/clevinson/litschema/pull/41))
- CI pins Python 3.13. ([#40](https://github.com/clevinson/litschema/pull/40))
- The browser flow test covers collapsing sections, multiline edits and the
  grader block. ([#43](https://github.com/clevinson/litschema/pull/43))

## [0.1.2] — 2026-10-05

### Breaking changes

- New extractions record a `basis` for every value, plus a `note` unless the
  basis is `stated`. After moving a project's pin to 0.1.2, run
  `litschema skills install --local --force` so the `extract-article` skill
  matches. Existing runs and reviews load unchanged.
- `prepare-text` output changed (no OCR, no page headers or footers, figures
  extracted), so line numbers in re-converted text differ from the old text.
  Existing runs keep their own citations; re-convert before extracting again.
- Existing projects need `data/papers/*/article.md` and
  `data/papers/*/figures/` added to `.gitignore` by hand.

### Added

- The app's document pane renders prepared text as formatted paragraphs,
  tables, and figures, and highlights the cited paragraph, table row, or
  figure; the extracted value is marked when it appears verbatim. Raw lines
  and the PDF are tabs beside it. If a document fails to render, the pane
  shows Raw lines. ([#23](https://github.com/clevinson/litschema/pull/23))
- Overview: summary strip, text filter and status chips, a Status column,
  sortable columns, and a header that stays visible while scrolling.
  The filter, chip, and sort are kept in the URL, so reload keeps them.
  ([#23](https://github.com/clevinson/litschema/pull/23))
- `litschema grade` checks each extracted value against the lines it cites,
  using a separate model through your own `claude` CLI, and stores per field
  the probability that the value is right (`confidence`, null when it can't be
  judged) and a one-line `issue` below 0.9. Bands are derived: high >= 0.9,
  check >= 0.6, low below, can't verify for null. `--all` skips runs already
  graded by the same model; `--model claude-haiku-4-5` is a cheap pass (about
  $0.09 a paper in the pilot). See `specs/grading/spec.md`.
  ([#26](https://github.com/clevinson/litschema/pull/26))
- The app marks check, low, and can't-verify fields in the audit table, shows
  the band, confidence, and issue in the evidence box ("Check · 72%"), and
  orders a graded document's fields flagged first (low, check, can't verify,
  then inferred or assumed values), with a toggle beside Audit/Data. The
  overview has a Flags column and a Flagged chip. Grade files from before this
  change still display, with verdicts mapped to bands.
  ([#26](https://github.com/clevinson/litschema/pull/26))
- Reasoning entries carry a required `basis` (stated, converted, normalized,
  calculated, inferred, assumed) and a one-line `note` on how the value was
  derived, required unless the basis is stated. The evidence box shows both.
  The `extract-article` skill no longer asks for per-field or overall
  confidence or free-text reasoning; the schema still accepts them from older
  runs. ([#26](https://github.com/clevinson/litschema/pull/26))
- `prepare-text` writes the PDF's figures to `figures/` beside `article.md`
  and links them as `![](figures/<name>)`. It drops logos repeated on 3 or more
  pages and images under 150x100 px. The `extract-article` skill opens a
  figure when a value may sit in it or in an image-only table.
  ([#25](https://github.com/clevinson/litschema/pull/25))
- `prepare-text` writes `prepared-text.json`: converter name and version,
  options, and hashes of the PDF, the markdown, and each figure. Commit it; it
  holds no paper text. ([#25](https://github.com/clevinson/litschema/pull/25))
- `agent record-extraction` copies that record into `run.json` as
  `conversion`, and refuses to publish when `article.md` no longer matches the
  record's hash. ([#25](https://github.com/clevinson/litschema/pull/25))
- `init` gitignores prepared text (`article.md`) and extracted figures along
  with PDFs, since most papers can't be redistributed. Existing
  projects need `data/papers/*/article.md` and `data/papers/*/figures/` added
  to `.gitignore` by hand ([#24](https://github.com/clevinson/litschema/pull/24)).
- Documentation at [litschema.readthedocs.io](https://litschema.readthedocs.io/),
  and screenshots in the README ([#27](https://github.com/clevinson/litschema/pull/27)).

### Changed

- The review app is titled "litschema", with a persistent top bar naming the
  project. ([#23](https://github.com/clevinson/litschema/pull/23))
- On a document page the app bar has an Overview button, a document switcher
  you can search by title, author, year, or id, and previous/next. Esc
  returns to the overview. The native article dropdown and the "All
  documents" link are gone, and the Audit/Data toggle moved into the review
  pane's header. ([#23](https://github.com/clevinson/litschema/pull/23))
- The app loads nothing from the network: icons, fonts, and scripts are
  bundled. ([#23](https://github.com/clevinson/litschema/pull/23))
- In the formatted view, evidence and source labels name the source instead
  of line numbers; Raw lines still shows them.
  ([#23](https://github.com/clevinson/litschema/pull/23))
- The overview has one filter bar with Search and Expression modes. The
  toolbar Filter button and the "Advanced filter" popover are gone.
  ([#23](https://github.com/clevinson/litschema/pull/23))
- `prepare-text` no longer runs OCR, and drops page headers and footers and
  `<mark>` highlight tags. Scanned PDFs now convert as `empty`. Re-run
  `prepare-text --all --force` to regenerate existing text; runs extracted
  from the old text keep citing its line numbers. ([#25](https://github.com/clevinson/litschema/pull/25))
- `prepare-text` falls back to the canonical `<article-id>.pdf` when the
  manifest's `filename` names a file that isn't in the article directory. ([#25](https://github.com/clevinson/litschema/pull/25))
- pymupdf4llm 1.28.2 (lockfile; the dependency range is unchanged). ([#25](https://github.com/clevinson/litschema/pull/25))
- `agent validate-reasoning` and `agent record-extraction` reject reasoning
  entries whose `path` names a field the extraction schema doesn't define.
  The verifier finds evidence by path, so such an entry left its field with no
  visible evidence. Outside a project, `validate-reasoning` checks shape and
  citations as before. ([#22](https://github.com/clevinson/litschema/pull/22))

### Fixed

- HTML inside prepared text is sanitized in the formatted view and shown as
  text in Raw lines. ([#23](https://github.com/clevinson/litschema/pull/23))

### Known limits

- Prepared text converted with old pymupdf4llm versions splits paragraphs at
  PDF line breaks, so formatted paragraphs can break mid-sentence. Re-convert
  the document to fix it. ([#23](https://github.com/clevinson/litschema/pull/23))

## [0.1.1] — 2026-09-27

First release on PyPI.

### Breaking changes

- Agent skills call `litschema` from PATH. The `.litschema/dev-cli` override
  and its approval markers are gone; to run against a checkout, install it with
  `uv tool install --editable <path>`.
- Projects pin the litschema version they run with (`litschema_version` in
  `litschema.yaml`). Commands refuse to run under a different version, exiting
  3. Projects created before 0.1.1 have no pin and get a warning until you add
  one.

No data formats changed. Existing extractions, runs, and reviews load as
before.

### Added

- `pip install litschema` / `uv tool install litschema`
- `litschema --version`, naming the install source for local builds
- `run.json` records the litschema version and install source that produced
  each run
- Installed skills carry the litschema version they came from; a mismatch
  with the project pin stops the CLI with a prompt to run `skills install`
- `CITATION.cff`

### Fixed

- `doctor` no longer reports a working global install as broken; it names the
  `litschema` on PATH with its version

### Internal

Build and packaging changes with no effect on what the tool does.

- Version comes from git tags via hatch-vcs
- Dropped the redundant license classifier (PEP 639)
- README links point at GitHub so they resolve on PyPI

## [0.1.0] — 2026-08-01

First tagged release. Not published to PyPI; install from a checkout (see
the README). There is no prior tag, so this entry describes what the release
*is* rather than what changed.

### Breaking changes

None — this is the first release.

### Added

**The article store**

- One directory per document under `data/papers/<article-id>/`: the source PDF,
  its prepared text, a bibliographic manifest, and one directory per extraction
  run. Plain JSON, readable and diffable without the tool ([#9](https://github.com/clevinson/litschema/pull/9))
- Offline, content-addressed intake: `assemble` derives a stable article id
  from each PDF and re-dropping the same file is a no-op ([`3776036`](https://github.com/clevinson/litschema/commit/3776036))

**Extraction runs**

- Immutable runs under `extraction-runs/<run-id>/`. `run.json` records the
  SHA-256 of every input — prepared text, domain context, and the conducting
  skill — with the schema hash and the model that produced it. Re-extracting
  creates a new run instead of overwriting ([`ab82e2d`](https://github.com/clevinson/litschema/commit/ab82e2d))
- `litschema runs list` and `runs activate` inspect published runs and choose
  the active one ([`0afef89`](https://github.com/clevinson/litschema/commit/0afef89))
- The conductor publishes the run, so the model recorded is the model that
  actually ran rather than one an agent reported about itself ([`ce047ed`](https://github.com/clevinson/litschema/commit/ce047ed))

**Schema and validation**

- One LinkML schema per project, validated closed-world — nothing the schema
  does not define gets in ([#9](https://github.com/clevinson/litschema/pull/9))
- The `tree_root` class must declare `article_id` as an identifier, so every
  consumer addresses a document the same way. Schemas may span multiple files;
  identity is the hash of the whole closure ([`6dc1290`](https://github.com/clevinson/litschema/commit/6dc1290), [`b7a6c5e`](https://github.com/clevinson/litschema/commit/b7a6c5e))
- `doctor` warns when a schema slot would silently store only identifiers and
  discard the rest of an object ([`ca20259`](https://github.com/clevinson/litschema/commit/ca20259))

**Reasoning and citations**

- Optional overall and per-field confidence in the reasoning file ([#14](https://github.com/clevinson/litschema/pull/14))
- `validate-reasoning` opens the prepared text and rejects citations naming
  lines outside the document, ranges that run backwards, and citations landing
  wholly on blank lines ([`d0145b6`](https://github.com/clevinson/litschema/commit/d0145b6))

**Review**

- Version 2 review model: one entry per field, stored inside the run it
  reviews, with verify / correct / remove and a run-explicit API ([`2369396`](https://github.com/clevinson/litschema/commit/2369396))
- `litschema verify` serves a loopback-only app with a dataset overview and a
  per-document review route ([`440e5c8`](https://github.com/clevinson/litschema/commit/440e5c8))
- The document view names the model and effort that produced what you are
  reviewing ([`f393868`](https://github.com/clevinson/litschema/commit/f393868))
- Optional ORCID attribution, and a project policy that can require a reviewer
  on every review ([`fa643b0`](https://github.com/clevinson/litschema/commit/fa643b0), [`b9f2b0e`](https://github.com/clevinson/litschema/commit/b9f2b0e))

**Bibliographic metadata**

- A `bib_metadata` block tagged `doi`, `auto`, or `manual`. Registry values
  lock the record; machines never overwrite a human edit without explicit
  consent ([#15](https://github.com/clevinson/litschema/pull/15))

**Output**

- `litschema export` writes review-applied extractions as JSONL or CSV
  ([`bf9d688`](https://github.com/clevinson/litschema/commit/bf9d688))
- `litschema mcp` derives a DuckDB database from the schema and serves it
  read-only over MCP. Experimental and frozen ([`1187b4e`](https://github.com/clevinson/litschema/commit/1187b4e))

**Getting started**

- `litschema init` scaffolds a project and installs the agent skills ([#9](https://github.com/clevinson/litschema/pull/9))
- `/litschema-onboard` drafts your schema from your own papers, runs intake,
  pilots one article, then batches the rest ([#17](https://github.com/clevinson/litschema/pull/17))
- `doctor` reports a schema it cannot resolve instead of passing silently
  ([`43f0c6f`](https://github.com/clevinson/litschema/commit/43f0c6f))
- `verify --no-browser` for scripted and headless use ([`a115eec`](https://github.com/clevinson/litschema/commit/a115eec))

### Security

- Dev-override approval is recorded in your own config, keyed by project path
  and content hash. An approval marker committed inside a repository grants
  nothing, so a hostile checkout cannot approve its own command ([`391376f`](https://github.com/clevinson/litschema/commit/391376f), [`77ce8c9`](https://github.com/clevinson/litschema/commit/77ce8c9))
- A `?filter=` expression arriving in a URL is displayed but never evaluated,
  including by the live preview, until you press Apply ([`fc61b79`](https://github.com/clevinson/litschema/commit/fc61b79), [`27c091e`](https://github.com/clevinson/litschema/commit/27c091e))
- Overrides are refused when the run's schema identity cannot be established,
  rather than typed against the wrong schema ([`2bdd0d9`](https://github.com/clevinson/litschema/commit/2bdd0d9))

### Internal

No user-visible effect. Recorded because how this project is tested is part of
why its output can be trusted.

**Vocabulary**

- `source_metadata` renamed to `bib_metadata` throughout, so one word means one
  thing across config, manifests, API, and specs ([`be55ecd`](https://github.com/clevinson/litschema/commit/be55ecd))
- The dead `schema_root` config key is no longer written by `init` ([`0d80a10`](https://github.com/clevinson/litschema/commit/0d80a10))

**Performance**

- Schema resolution is memoized against a stamp of the schema files rather than
  recomputed per article. The verifier's listing was resolving the same schema
  975 times to render one page: 19 seconds over a 326-paper project, now
  under half a second. The stamp is checked on every call, so a schema edited
  while the verifier runs is still picked up ([`715f569`](https://github.com/clevinson/litschema/commit/715f569))

**Tests**

- End-to-end smoke over a complete fixture project: doctor, status, validate,
  export, every verifier read endpoint, and a review round trip asserted
  through both the API and the CLI ([`1e6007f`](https://github.com/clevinson/litschema/commit/1e6007f))
- The browser flow runs against an isolated copy of a fixture project and
  serves it itself, so it can never touch real review work ([`e1f9b3a`](https://github.com/clevinson/litschema/commit/e1f9b3a))
- Verifier behaviour is pinned by driving the real click path rather than by
  matching substrings in `index.html`, which had let a dead status key, a
  parse-time dead zone, and a routing bug all ship past a green suite ([`196059c`](https://github.com/clevinson/litschema/commit/196059c))
- Every fixture's schema hash is derived through `schema_hash` itself and
  guarded against drift ([`27cc313`](https://github.com/clevinson/litschema/commit/27cc313), [`3d6d7de`](https://github.com/clevinson/litschema/commit/3d6d7de))
- Fixture projects that the `data/` ignore rule had been silently dropping are
  now tracked ([`ca5ec24`](https://github.com/clevinson/litschema/commit/ca5ec24))

**Build and CI**

- Test workflow with a wheel build and a public-surface import smoke, so a
  package that cannot be imported fails before it is published ([`9c1b1c7`](https://github.com/clevinson/litschema/commit/9c1b1c7))
- `pymupdf4llm` pinned to 1.28: conversion output feeds every citation, so it
  must not drift under an unattended upgrade ([`8480de9`](https://github.com/clevinson/litschema/commit/8480de9))
- Complete package metadata and a trusted-publishing workflow, currently manual
  only so a `v0.1.0` tag does not fire an unconfigured release ([`8f79d5b`](https://github.com/clevinson/litschema/commit/8f79d5b), [`4af1a62`](https://github.com/clevinson/litschema/commit/4af1a62))

### Known limits

- **Tables lose row-level provenance.** PDF conversion collapses some tables
  onto a single line, so a citation into a table names the table, not the row.
  Measured at ~10% of citations in a measurement-heavy corpus, ~2% in a
  prose-heavy one. The row structure is gone before extraction sees it.
- **Supplying omitted values is API-only.** The `add` override works through
  the annotation API; the verifier has no control for it, and added values do
  not yet render distinctly from extracted ones.
- **Multi-run selection is minimal.** `runs list` and `runs activate` ship;
  trash, restore, purge, and review reconciliation between runs do not.
- **One registry.** Bibliographic sync reads OpenAlex only. A DOI it does not
  hold fails rather than falling back.
- **No PyPI release.** Install from a checkout.
