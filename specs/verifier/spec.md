# Capability: verifier

Status: partially current.

## Implementation status

Live today: `litschema verify` serving a single-page app with a document
switcher, the `?filter=` queue expression, the Audit/Data toggle for one
article's extraction, Markdown and PDF panes, review editing, and
ORCID lookup. Its read API is the `/api/...` surface named under API ownership
below.

The app bar reads `litschema / <project>` on every route, with theme and
settings on the right. A document page adds a navigation group after a
divider: an Overview button, a document switcher, and previous/next with an
`n/N` counter. The switcher shows a short citation ("Paessler 2024 · title")
and opens a searchable list of the queue with each document's status; arrows
move, Enter opens, Esc closes. Overview and Esc (when no dialog, switcher, or
inline editor is open and focus is not in a text field) return to the
overview with its hash query and `?filter=` intact. The Audit/Data toggle sits
in the review pane's header, beside "Extraction Review".
The overview has a summary strip, one filter bar, status chips, sortable
columns including Status and Flags, and a header that stays visible while
scrolling. The text filter, status chip, and sort live in the URL hash
(`#/?q=…&status=…&sort=…&dir=…`), so reload and shared links keep them. The
filter bar switches between Search (the text filter) and Expression (the
`?filter=` queue expression, with a live match count; Enter or Apply runs it).
An applied expression shows as a chip in both modes and combines with the text
filter; it also governs prev/next on a document. Document pages have no filter
UI. An article whose run extracted no fields reads "Nothing extracted".

Live today: both routes, the dataset overview with progress aggregation, the
document review of the active run, deep links that survive reload
and the back button, and explicit reporting of a broken curated file.

Live today also: one-by-one review of simple lists, Add item and Add field, and
view-only pages. Pending: adding or removing a whole record.

Browser coverage lives in `tests/browser_verify_flow.py`, which drives the real
click path and asserts both what lands in `curated.json` and what the page
renders. It runs against a copy of a fixture project in a temp directory,
serving it itself, so it never touches a real one. It is not in the pytest
suite because playwright is not a project dependency.

Every behavioural requirement below is pinned there. `tests/test_verifier_static.py`
asserts only that removed surfaces stay removed: a substring in index.html
cannot detect a control that renders but does nothing, which is how a v1 status
key, a parse-time dead zone, and a `?view=review` routing bug all shipped past
a green suite.

`litschema verify` is the loopback-only human review application. It reads runs
and curated files, and owns the storage of neither. Source metadata is owned by
`specs/bib-metadata/spec.md`.

## Launch and distribution

`litschema verify [--port/-p 8000]` binds `127.0.0.1` and opens one browser
window. There is no public-bind flag. Project configuration is injected through
application state; invalid article and run IDs return 404 rather than escaping
the store.

The port is claimed before the URL is announced or a browser opened, and the
listening socket is handed to the server. Announcing first meant that when the
port was already held — most often by a verifier left running for another
project — the reviewer was sent to that other project's data, which is
indistinguishable from their own being empty. A port already in use is now a
non-zero exit naming the port and suggesting another, not a traceback.

Shutdown is bounded. Without a limit the server waits indefinitely for open
connections to drain, and an idle browser tab holding a keep-alive socket never
does, so Ctrl+C appeared to do nothing.

The extraction schema is resolved once at startup, so the first page load does
not pay for it and an unresolvable schema is reported immediately rather than
one article at a time. Failure to resolve is a warning, not a fatal error: the
verifier still serves headers, PDFs and prepared text, and says per article why
counts are unavailable. Resolution is memoized against a stamp of the schema
files rather than held, so a schema edited while the verifier runs is picked up
on the next request — a held snapshot would report no drift after a change.

The frontend has no framework and no build step. The current static monolith is
split into native ES modules. Third-party JavaScript, components, fonts, and
styles previously loaded from CDNs are pinned, vendored with license/source
records, included in distributions, and served locally. Core summary, document,
review, and run views work without network access. Explicit ORCID lookup may
remain an optional outbound action and must fail without breaking offline
review.

## Hash routes

One application shell exposes two route-level pages:

| route | purpose |
|---|---|
| `#/` | dataset summary and work queue |
| `#/doc/{article-id}` | one document's active run, with its review if that is the base run |

The hash-route shell is also where future run-level visibility will hang — a
route showing each article's runs and their states. That surface is planned
multirun work and is not specified here.

Each route states where the user is and offers a marked way out. A document
shows an Overview button in the app bar, and Esc does the same, so leaving
never depends on the browser's back button. Controls scoped to a document (the
Overview button, the document switcher, and previous/next) are hidden on the
overview rather than shown inert, since a visible control implies a context the
user is not in.

Provenance is reported where it can be acted on. The document view names the
model that produced the extraction being reviewed — enough context while
weighing one value. Effort and extraction time are comparative: they answer
whether a document is unlike its neighbours, which is a question about the
whole set, so they appear on the overview where documents sit side by side. The
run identifier is opaque by contract and so identifies without informing; it
stays available for the run-level commands that take it, and is not
foregrounded anywhere.

No word names two things. The per-document render toggle switches how one
document's *data* is displayed and is labelled accordingly; "overview" names
the dataset route and nothing else. A control labelled for the route but wired
to something else is worse than a missing control, because it silently does the
wrong thing.

Routes are deep-linkable and survive reload. Filter, sort, and view state use
fragment query parameters and travel from the summary to a document route.
Next/previous follows that encoded queue. A direct document link without queue
state falls back to article-ID order. If a later filter excludes the open
article, the document remains open and next/previous enters the new queue.
Unknown routes render a recoverable not-found view.

### Dataset summary

The summary lists every assembled article, including articles with no active
run. It reports source metadata, what produced the active run (model, effort,
extraction time), active schema hash, extraction and reasoning availability,
review progress and override count. Progress and drift come from the base run
when the article has a review. The drift marks name that run when it isn't the
active one. Reporting provenance per row is what makes an inconsistent
extraction visible: one document run by a different model, at a different
effort, or long apart from the rest shows up by comparison, which no single
document view can reveal. Extraction time is its own column so dates align and
can be scanned; counts are right-aligned so magnitudes compare at a glance.

An article whose active run produced no reviewable field is reported as having
nothing extracted, not as complete, and does not count toward the completed
tally. Completion by arithmetic over an empty set is true but reads as audited
work, which is the opposite of what it means.
Metrics are schema-derived; no ERW field names are hard-coded.

### Progress metrics

`specs/reviews/spec.md` owns effective state for a path. The verifier API owns
aggregation. It reads the base run when the article has a review, and the
active run otherwise, through the current schema. Two things can go wrong.

**Unresolvable** — the project schema does not resolve, or the run records no
usable schema hash. Nothing can be computed, so the API sets `schema_error` and
makes field counts, progress, completion, and typed editor metadata `null`
rather than silently aggregating against a schema it cannot read.

**Drifted** — the schema resolves and the run names a hash; they simply differ.
The run is fully readable, so the API sets `schema_drift` to the reason and
reports every count normally. Drifted articles keep their progress and stay in
project totals; the client marks them as extracted against an older schema.
Reporting drift as an error blanked every document in a project over a single
added comment line, because schema identity is a hash over bytes — a change of
identity is not a loss of meaning.

Only overrides depend on the schema still matching, since a changed slot range
could retype an edit. Both conditions therefore block an override on the write
path (see Document review), and neither blocks verification, which asserts what
the extractor already produced and needs no schema at all.

**Source drift** is the third condition, and independent of the schema. The
run records the hash of the `article.md` it cited (`inputs.prepared_text`).
WHEN the article's current `article.md` hashes differently, THEN the API sets
`source_drift` to the reason on the article's listing entry, and on the
`/api/markdown/{id}` and `/api/rendered/{id}` payloads. The listing checks the
run its progress comes from, and the text routes check the active run. The
client marks the article in the overview and shows a warning mark beside the
Extraction Review heading, with the reason in its tooltip. Counts are
unaffected and nothing is blocked: the values are what they were, only the
lines they cite may have moved. An article with no `article.md`, no active run,
or a run without a text hash reports `null`.

For a valid run with a resolved schema, it returns:

- `field_paths`: canonical leaf paths in that run's extraction plus the
  leaves of items and fields a person added, excluding the root record's
  identifier; containers are not leaves. Slots the extraction omitted and no
  reviewer has supplied never enter the denominator;
- `n_fields = len(field_paths)`;
- `n_verified`: paths whose approved value equals the run's;
- `n_overridden`: paths whose approved value differs, removed items and paths
  inside them, and added paths;
- `n_reviewed = n_verified + n_overridden`;
- `n_unreviewed = n_fields - n_reviewed`;
- `review_progress = n_reviewed / n_fields` when `n_fields > 0`, otherwise
  `1.0` for a valid zero-leaf extraction;
- `is_complete = true` only when a valid run exists and `n_reviewed ==
  n_fields`.

A removed item counts each of its leaves once. A broken curated file
(`specs/reviews/spec.md`) sets `review_error` and makes all review counts,
progress, and completion `null`; the API never reports them as zero. An article
with no valid run reports `n_fields = 0`, review counts `0`, progress `0.0`,
and `is_complete = false`.

### Document pane

The left pane has two tabs: Markdown (the default) and PDF. The choice
persists per browser and can be set with `pane=` in the hash (`rendered` or
`pdf`).

Markdown shows prepared text as paragraphs, headings, tables, and figures from
`/api/rendered`. Selecting a field highlights the cited paragraph or figure, or
only the cited rows of a table unless the citation covers the whole table. When
the extracted value appears verbatim it is marked: a table cell that holds
exactly the value gets a fill, otherwise the first match in the text gets an
inline mark. A paraphrased value gets the highlight and no mark. If a citation
falls outside every rendered block, the pane says so and points to the PDF.
Text blocks keep a 64ch measure; tables and figures use the full pane width.
Jumps farther than one viewport scroll instantly; nearer ones animate.

The evidence box and source labels name the source ("source", "2 sources")
instead of line ranges.

If `/api/rendered` fails, the Markdown tab falls back to raw lines:
article.md one numbered line at a time, with HTML shown as escaped text.
`docPane()` reports that fallback as the pane in use, so the document stays
readable and line-based labels follow what is shown. Raw lines is not a tab.
Find in document searches whichever text view is showing.

Known limit: prepared text converted with old pymupdf4llm versions (for
example erw-lit's April 2026 conversions) splits paragraphs at PDF line
breaks, so rendered paragraphs can break mid-sentence until the document is
re-converted with the current converter (`litschema prepare-text <id>
--force`).

### Document review

The document route shows article metadata, prepared text/PDF, active
extraction, reasoning evidence, and review controls. It names the model that
produced the run, and the Data and JSON views show the reviewed values.

Every write names the displayed run. If `active-run.json` changes, an open page
keeps writing to the run it shows. Articles without an active run
retain metadata/PDF access and show a clear extraction placeholder.

An override is refused with 409 when the run's schema is unresolvable *or*
drifted, because typing a value or judging a removal against the wrong schema
is how an edit gets silently retyped. Verification is always available: it
asserts the extractor was right about what is already there and consults no
schema, so a schema edit that never touched the field in front of a reviewer
does not strand them mid-audit. The document view disables typed editors and
says why before the reviewer starts, rather than after an edit fails.

For an unreviewed paper, the drift messages suggest re-extracting. For a
reviewed paper, the overview tooltips, both drift banners and the 409 say that
the review keeps this run, and that using a new run means undoing the review
first.

#### Feedback

A successful review needs no message: the field control moves between
unreviewed, verified, and edited, and narrating that in the header is chatter.
A failure is the opposite — it has no other signal, so it is stated in words
and stays until the next action. Writing failures nowhere is how a rejected
edit can look identical to a saved one.

The same rule governs bulk actions. Everything a bulk verification succeeds at
is already on screen: the controls it changed turn verified, and clearing
reverts them. A field it deliberately left alone shows that its evidence is
missing in its own row, permanently and beside the value the decision concerns
— which is both more durable and better placed than a count that disappears.
Only failures are stated, in the same place a single failure is stated.

#### Verification affordances

A verified control is armed to clear on the next click, and shows that by
swapping its check for a clear icon under the cursor. Arming is suppressed for
the control the pointer is on at the moment it becomes verified, until the
pointer leaves it, so the click that verified a field cannot immediately undo
it.

Suppression follows the pointer, not the write. A bulk action leaves the
pointer on the section control, having never touched the fields it verified,
so those fields stay armed and accept their next click. Suppressing them
instead would make each one silently swallow a genuine click and appear
unresponsive.

Bulk verification covers the unreviewed leaves in scope that have evidence
behind them, resolving evidence through ancestors under
`specs/extraction/spec.md`. It never overwrites an existing override: a value a
human already corrected is not re-verified by a section-wide action.

#### View only

A page is view only when the review is based on another run, when the curated
file is broken, or when the review can't be loaded. It shows no check, edit,
delete or Add controls and no review state, and shortcuts save nothing.

- When the review is based on another run, the page names that run and gives
  the `litschema runs activate` command that makes it active again.
- When the curated file is broken or the review didn't load, a banner gives the
  reason.

The server also refuses the write (`specs/reviews/spec.md`). After any 409 the
page reloads the review.

#### Lists, Add item and Add field

- A simple list has one row per item, with its own source, grade and control.
  A list of two or more has a checkmark beside its name. One click accepts
  what is left, with or without citations, and keeps corrections. When every
  item is decided, the checkmark clears the verified ones.
- A removed item stays in its row, crossed out, with a visible restore button.
  The Data and JSON views leave it out.
- Add item sits under a simple list. Add field sits under the paper and each
  record, and offers only simple fields it lacks or holds as empty lists.
- Enter saves and Esc cancels. A refused save shows the server's message and
  keeps the typed text.
- An added value counts as verified on the page, shows no evidence, and can be
  edited or deleted. Clicking its check opens the editor.
- Add is off when the schema has changed since the run. Only added values can
  then be deleted. Restore and the checkmarks still work.

#### Loading and items that move

- While a paper loads, the page shows no controls. Late answers for an earlier
  paper are dropped.
- While an added item is being saved or deleted, its list takes no other
  decision. A bulk action blocks every other decision until it ends.
- A change to an added item sends the value its row was showing as `expected`.
  If the item moved, the server refuses, the rows reload, and the typed text
  follows the item. If the item is gone, the text waits in the Add box, which
  can't be saved until someone clicks into it.

#### Editing free text

A string field without permissible values edits in a textarea that wraps and
grows with its content, so a paragraph-long value can be read and changed
whole. Enter saves, Shift+Enter adds a line break, Esc cancels. Value cells
keep line breaks. While a row is edited, its last column holds save, cancel,
and remove in place of the status controls, so the editor takes the whole
value cell. The app shows no keyboard hints.

#### Collapsible sections

Every headed section of the Audit table (an object, or one item of an array
of objects) has a toggle beside its label. A collapsed section hides its rows
and shows one line: its field count, then verified, edited, and unreviewed
counts, and flags (unreviewed fields graded low, medium, or can't verify).
Clicking the line opens the section. The section control stays in the heading
either way.

A section whose fields are all reviewed starts collapsed. A section finished
during the visit stays open until the reviewer selects a field outside it,
because a bulk verification leaves its fields armed to clear on the next click
and a collapse would hide them. The reviewer's own toggle holds until the
section is finished. Selecting a field, by click, Previous/Next, or evidence
navigation, opens every collapsed section that holds it. Collapse state resets
when the document changes.

## Queue filter trust boundary

The local power-user queue filter may evaluate JavaScript against article
summaries. It is not a sandbox. A filter typed locally may run immediately. A
filter loaded from a URL is displayed but never evaluated during navigation;
the user must explicitly confirm its first execution. Core navigation and
review do not depend on the filter.

## Settings and project policy

Reviewer identity is a property of the person, not of the document on screen,
so it lives in a settings dialog reachable from either route rather than in a
per-document header. It is entered inline there: collecting one value should
not open a dialog on top of a dialog. A connected identity displays as a name
beside its identifier, with an explicit control to change it that returns to
the input without discarding the current identity until a new one is confirmed.
Registry lookup is a convenience, not a gate — an unreachable registry records
the identifier as entered rather than blocking the reviewer.

`require_reviewer` is project policy: when set, every review must name a
reviewer. Its wording states what is required and whom it binds — everyone
auditing extractions in the project, not only people on the machine that set
it — because a policy read as a local preference will be set with the wrong
expectations. It is stored in `litschema.yaml` and enforced at the write endpoint,
so it binds every caller — scripts and agents included — rather than being a
rule the browser politely follows. Writing it is the one place the verifier
mutates project configuration; the write preserves unknown keys, and clearing
the policy removes the key rather than recording a false value.

Backfilling attribution onto previously anonymous reviews never reassigns an
entry that already names someone. Whether the offer carries a warning follows
the same signal used elsewhere: outside a Git repository the project is
presumed local and its anonymous reviews the reviewer's own; inside one they
may be a collaborator's, and the dialog says so with a count before proceeding,
because the file cannot distinguish afterwards.

## Grader bands

When the active run has a current grade (`specs/grading/spec.md`), the verifier
shows it beside the extractor's evidence. A field's grade is its own entry,
else the nearest ancestor's, the same resolution evidence uses. The band comes
from the server (`band` on each field of `/api/grades`), so the review app and
`litschema grade` use the same thresholds.

- Labels: the app shows the bands as High, Medium, Low, and Can't verify. The
  stored keys are `high`, `medium`, `low` and `cannot_verify`.
- Audit table: the Source cell carries a small band label. High shows nothing;
  medium is amber (`--accent`), low red (`--red`), can't verify grey
  (`--text-dim`). A table row graded as a whole shows the label once, in its
  own Source cell.
- Evidence box: two groups. "Extraction" holds what the extraction said: the
  value, "How it was extracted: <basis>" and, when the basis is not stated,
  the extractor's `note`, shown open. Old runs without a basis show their
  free-text reasoning plainly when ungraded and behind a collapsed "How it was
  extracted" disclosure when graded. Only an ungraded old run shows the
  extractor's own confidence score.
- Below it, a graded field gets a separate "Independent grader" block, ruled
  in its band colour. Its label names the grader model from the grade file.
  Then the band and the grader's confidence as a percentage ("Medium · 72%"),
  naming the ancestor when the grade is inherited, then the grader's `issue`
  if any. Can't verify and version-1 grades show no percentage.
- When a current grade exists, the run chip's tooltip reads "Extracted by
  <model> · checked by <grader model>".
- Review order: document order, graded or not. Previous/Next follow the
  table.
- Flag counter: beside the review progress, the number of unreviewed fields
  whose grade is medium, low, or can't verify, hidden when there are none.
  Each click selects the next one in document order, opens its section if
  collapsed, and wraps after the last.
- Overview: a sortable Flags column counts medium, low, and can't-verify fields
  in the current grade, with a dash for ungraded documents and `?` when the
  grade file is unreadable. A "Flagged" chip, shown when any document has
  flags, keeps only those documents and lives in the hash like the other chips.

## Extractor explanations

The reasoning artifact's overall confidence and its accompanying explanation
are shown together, the explanation behind a visible affordance rather than a
bare tooltip — an explanation nobody knows is there is not an explanation. This
is the only place a run states why it extracted little or nothing, which is
exactly when a reviewer most needs it.

## API ownership

The target read surface retains `GET /api/articles`, `/api/markdown/{id}`,
`/api/pdf/{id}`, `/api/schema/fields`, and optional ORCID lookup.

`GET /api/rendered/{id}` returns `{text_sha256, blocks, source_drift}`, and
`/api/markdown/{id}` returns `{markdown, source_drift}`; `source_drift` is the
reason the text is not what the active run cited, or `null`. Each block has a
`kind`, 1-based inclusive `lines`, and sanitized `html`; table rows carry
`data-line` with their source line. Figure blocks carry `src` and, when the
preceding paragraph reads as a caption, `caption_html` and `caption_lines`.
HTML is sanitized with nh3 against a tag allowlist (text, tables, lists, `a`
with `href`, `tr` with `data-line`). A missing article.md is 404; a render
failure is 422, and the client falls back to raw lines.

`GET /api/figure/{id}/{name}` serves a bare image name (png, jpg, jpeg, webp)
from the article's `figures/` folder. Anything else, including a path, is 404.

`GET /api/grades/{id}` returns `{run_id, grade, stale}` for the active run, or
the run named by `run_id`: `grade` is the current grade record, each field with
a derived `band`, or `null`, and
`stale` lists the ids of newer grades ignored because their inputs changed. No
run is 404; a corrupt grade file is 409. `/api/articles` carries a `grade`
summary per article (`grade_id`, `created_at`, `model`, `flags`, `low`,
`medium`, `cannot_verify`) or `null`, and `grade_error` when the grade file is
unreadable; a bad grade never fails the listing.

`/api/settings` includes `project_name`, the project directory's name, for the
top bar. Extraction and
reasoning reads accept an explicit run ID. Review endpoints follow
`specs/reviews/spec.md` and always carry a run ID. Project settings are read and written at `/api/settings`; attribution
backfill posts to its own endpoint. After a review write, the document and
summary use server-recomputed effective state. Route entry and explicit refresh reread disk state so CLI run
changes appear without restarting the server. Run mutation endpoints are out of
scope. Server handlers call Python APIs in process and never shell out to CLI
commands.

No network at runtime: scripts, styles, fonts (DM Sans and DM Mono as woff2),
and icons (a Lucide SVG sprite at `/static/icons.svg`) are bundled.
`tests/test_verifier_static.py` pins that no script or stylesheet loads from a
remote URL and that Google Fonts and Shoelace stay out.

## Invariants

- The server binds loopback only.
- Core UI assets and behavior are local and offline.
- All assembled articles remain visible, including those without active runs.
- Each document edit is bound to the run displayed when the edit began.
- A paper's review changes only through its base run.
- Route state is deep-linkable and recoverable.
- Traversal-shaped IDs fail as 404s.

## Test obligations

Implementation coverage must replace brittle source-substring assertions with:

- structural checks for the application shell, native module graph, pinned
  local assets and licenses, packaged-wheel inclusion, semantic landmarks,
  labels, and route containers;
- browser behavior on `#/` and `#/doc/{id}`, including direct load, fragment
  query state, filtered next/previous, exclusion of the open article,
  navigation, back/forward, and reload;
- a marked exit from every document route (Overview button and Esc), and hiding of
  document-scoped controls on the overview;
- displayed run provenance (model, effort, extraction time) with the opaque
  identifier available but not foregrounded, and its absence for an
  unextracted article;
- the absence of any label naming both a route and a view mode;
- silence on successful saves and a visible, persistent message on failure;
- server-side refusal of an unattributed review under `require_reviewer`,
  preservation of unknown config keys across a policy write, and removal rather
  than falsification when the policy is cleared;
- backfill touching only unattributed entries, and warning inside a repository;
- the extractor explanation surfacing behind its own affordance, including for
  a run that extracted nothing;
- grader band markers (none for high, inherited by a row's cells), the
  evidence box showing band, percentage, and issue, the extractor's basis and
  open note, no percentage for can't verify, the grader block naming the
  grader model, the run chip tooltip naming the grader model, document order with no
  flagged-first toggle, the Flags column count, sort, and chip, and a
  version-1 grade rendering as a band with the old extractor note behind a
  closed disclosure;
- collapsible sections: the toggle and status summary, a fully reviewed
  section starting collapsed, a section finished during the visit staying open
  until a field outside it is selected, and Previous/Next opening a collapsed
  section to reach its field;
- silence from a bulk action that succeeds, and a stated failure when one does
  not;
- clear-arming suppressed for a single verification's own control and not for
  fields written by a bulk action, which accept their next click directly;
- bulk verification of a section whose evidence is cited only on an ancestor,
  and preservation of existing overrides within it;
- unavailable-schema errors, and review counts for no-run, zero-leaf, verified,
  overridden, added, and broken-file cases;
- `source_drift` reported on the listing, markdown and rendered routes once
  `article.md` changes after the run, with counts intact, and `null` without a
  run or without text;
- document selection, corrections, removals, and no-active-run placeholders;
- view only: the notice and command, no controls, no writes from shortcuts,
  a 409 turning an old tab view only with its typed text kept, and a broken or
  unloaded review;
- progress from the base run when another run is active;
- the list checkmark accepting what is left with one request and keeping
  corrections, and a removed item crossed out, left out of Data, and restored;
- Add item and Add field: the fields offered, refused blank and repeated items,
  editing, deleting, and Add off after a schema change;
- no writes while a paper loads, no write to the wrong paper, and busy lists
  and bulk actions blocking other decisions;
- a moved or deleted added item refused, with its text kept;
- server-recomputed summaries after review writes, explicit refresh after CLI
  file changes;
- offline startup with external network blocked, zero core external requests,
  and graceful optional ORCID failure;
- parity for document loading, typed filters, keyboard navigation, view modes,
  bibliography editing, review round trips, evidence navigation, PDF/markdown
  views, theme, and URL persistence;
- typed editors from the current schema, refusal of edits when the run's schema
  differs, and accessibility-oriented DOM checks;
- independent API contract tests for IDs, active and explicit run reads, review
  writes, and absence of run mutation endpoints;
- loopback CLI wiring and concise launch failures.
