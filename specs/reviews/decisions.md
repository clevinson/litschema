# Decisions: reviews

Append-only. Newer entries supersede older ones.

## 2026-06-11 — review.json replaces the append-only event log

**Context:** review state lived in `reviews.jsonl`, an append-only event log
(save = append, clear = append a `cleared` marker). Reading current state
meant replaying the log; git diffs showed noise, not state; and the file
grew without bound.

**Decision:** one `review.json` per article whose content IS the current
verification state: `{version, base_extraction_sha256?, fields: {path ->
entry}}`. Writes are atomic, keys sorted, empty files deleted. The webapp
API keeps its historical field names and maps at the endpoint boundary, so
the frontend contract is unchanged.

**Rationale:** state-as-file makes git the audit log — a diff of review.json
is exactly "what changed in the review" — and reading is trivial.

**Rejected:** replaying the event log at read time (complexity without a
consumer); converting old logs (see the no-legacy entry below).

## 2026-06-11 — One review per field, total

**Context:** the first review.json draft kept a list of entries per field
(one per reviewer), with per-reviewer views and author-scoped clearing.

**Decision:** at most ONE entry per field path. Any save replaces whatever
is there, regardless of author; `author` on the entry is git-diff
attribution. Clearing drops the entry (not an attributable action).
Multi-reviewer disagreement is resolved where it is visible: in PR diffs of
review.json.

**Rationale:** the review workflow runs through git anyway; an in-app
multi-reviewer model duplicated what PRs already do, with UI complexity
(whose view am I seeing?) and no consumer for the stacked opinions.

**Rejected:** per-reviewer entry stacks (the deleted draft); recording
`cleared` tombstones (state file, not event log).

## 2026-06-11 — Reviews stamp the extraction they reviewed

**Context:** a review of `experiments[0].ph` silently misattaches if the
article is re-extracted and the experiments reorder — same path, different
meaning.

**Decision:** non-empty review.json writes carry `base_extraction_sha256`,
the hash of `agent-extraction.json` at write time. The annotations API
reports `base_stale: true` on mismatch; the verifier warns. Stale reviews
are served, not discarded — a human decides what still applies.

**Rejected:** blocking review writes on stale bases (reviewers often want to
re-verify right after re-extraction); per-field hashes (cost without
precision — reordering is the failure mode, and it invalidates wholesale).

## 2026-07-07 — No reviews.jsonl handling at all

**Context:** the branch originally set leftover `reviews.jsonl` logs aside
as `.bak` on first read (unconverted — the owner confirmed all existing logs
were dummy data). Post-#15/#17, the framework's alpha policy is explicit: no
legacy-format awareness; domain repos clean up their own files. The erw-lit
migration deleted every `reviews.jsonl` at the source.

**Decision:** all `reviews.jsonl` handling is removed — no lazy rename, no
`.bak`, no `reviews_legacy` path on `ArticleFiles`. A stray `reviews.jsonl`
is an unknown file the framework neither reads nor touches.

**Rationale:** the set-aside guarded a state that no longer exists anywhere;
keeping it meant carrying vocabulary ("legacy", ".bak") the specs forbid.
Renaming user files as a side effect of a GET was also a write the reader
never asked for.

**Rejected:** keeping the rename as a safety net (a special case with no
remaining trigger); converting old logs (throwaway data, alpha policy).

## 2026-07-07 — Staleness stamps move onto each entry

**Context:** the stamp was file-level, recomputed on every write. An
adversarial review reproduced the consequence: review a field, re-extract
(warning on), verify one unrelated field — the write re-stamped the file
with the new hash and silently disarmed the warning for the entries actually
written against the old extraction. A save while the extraction file was
absent likewise erased the stamp permanently.

**Decision:** each entry carries `base_extraction_sha256` from ITS write
time; `base_stale` is true when any entry's stamp mismatches the current
extraction. Older entries keep their stamps, so saves cannot disarm the
warning for entries they did not touch, and the warning self-heals as stale
fields are re-reviewed or cleared.

**Rejected:** preserving the file-level stamp across writes (the warning
would then never clear, and fresh post-re-extraction reviews would be
wrongly flagged stale); blocking writes while stale (reviewers re-verify
immediately after re-extraction — that is the healing path).

## 2026-07-07 — Corrupt review.json refuses writes instead of being destroyed

**Context:** reads treat an unreadable review.json as empty and leave it in
place — but the write paths built on that same lenient read: a PUT rebuilt
the file from the empty map (destroying the evidence), and a DELETE removed
the file entirely via the empty-means-absent rule.

**Decision:** write paths read strictly: an unreadable file (bad JSON, bad
encoding, wrong shape) raises, and the API answers 409 telling the user to
fix or remove the file by hand. Reads stay lenient.

**Rejected:** quarantine-and-continue (renaming a user's file as a side
effect of a write is the same overreach in a different costume).

## 2026-07-07 — Canonical paths only strip the leading dot

**Context:** `canonical_review_path` also rewrote dotted-numeric segments to
bracket form (`.experiments.0.ph` → `experiments[0].ph`) — a leftover from
the event-log era. The current frontend always sends bracket-form paths, so
the rewrite's only remaining effect was a bug: a dict key that happens to be
digits (`yields.2023`) was misrouted to `yields[2023]`, orphaning the review.

**Decision:** canonicalization is `lstrip(".")`, nothing else. Keys are also
canonicalized on read, so hand-edited dotted keys round-trip through upsert
and delete instead of DELETE reporting success while removing nothing.

**Rejected:** shape-aware normalization against the extraction (complexity
serving only hand-authored path styles the frontend never produces).


## 2026-07-14 — Run-bound path overlays supersede signals and hash staleness

**Context:** immutable extraction runs make an extraction hash stamp a second,
weaker run identity. The MVP also does not need reviewer stacks or a separate
flag state; Git and pull requests already record attribution and disagreement.

**Decision:** `review.json` lives inside its run and stores at most one entry per
exact path. Entry presence without an override means verified; an explicit
replace or remove means overridden; absence means unreviewed unless an ancestor
covers the path. Notes are independent. Parent coverage is stored as a compact
canonical frontier. Reconciliation transfers only deterministic unchanged
state; ambiguous LLM-proposed mappings require user confirmation.

This supersedes the 2026-06-11 file-level article location, `signal` vocabulary,
extraction-hash binding, and the 2026-07-07 per-entry staleness stamps. It
preserves the 2026-06-11 one-review-per-field decision.

**Rejected:** retaining `base_stale` beside first-class run IDs; storing
multiple reviewers in-app; auto-accepting array mappings; expanding parent
coverage into redundant leaf entries.


## 2026-07-14 — Conservative reconstruction and explicit container semantics

**Context:** review migration was ambiguous when historical schema commits were
missing, arrays nested, overrides targeted containers, or review files were
corrupt. Subtree unreview also lacked a precise deletion and compaction rule.

**Decision:** source schemas resolve only from bytes matching the run's schema
hash, using the recorded commit, Git history, or the exact current file. No
entry transfers automatically when those bytes are unavailable. Container
overrides migrate only under explicit structural and equality gates. Array
identity resolves recursively at every boundary. Element removal uses a
non-splicing null tombstone. Subtree unreview removes all target descendants,
expands only verifying ancestor coverage, and never splits a container
override. Ambiguous proposals persist in the refinement ledger before
confirmation. Corrupt reviews remain explicit and lifecycle-protected.

**Rejected:** trusting commit labels without rehashing; primitive-type guesses
without the source schema; positional nested-array mapping; splicing element
removals; treating corrupt review as empty; implicit proposal confirmation.


## 2026-07-25 — An `add` op for omitted values; absence stays unreviewable

**Context:** the extraction contract omits missing values rather than writing
`null`, review paths had to resolve against the extraction, and the verifier's
progress denominator counted only raw extraction leaves. Together those made an
omitted field invisible end to end: not counted, not reviewable, not fillable.
A reviewer looking at the PDF could see a value the agent missed and had no way
to record it. Re-extraction is a reliable fix for systematic misses, where the
schema or domain context was unclear, but not for idiosyncratic ones, where a
model will miss the same appendix table the same way again.

**Decision:** add a third override op. Its motivating case is a missing array
entity — structure is missed more often than a slot on structure the agent
already found, because once the agent is reading an entity it fills that
entity's slots. Adds validate against the schema exactly as replaces do,
including required slots, and are refused at a path that already resolves.
Array adds append past the raw basis so appended indexes never collide with
tombstones. Added leaves enter the progress denominator; merely revealing
omitted slots in the UI does not. Reconciliation turns on identity, not
position: an add transfers only when the target still omits the value, is
superseded rather than converted when the target now supplies it, and never
transfers automatically for an item class with no `identifier: true` slot.
Because no line-cited reasoning stands behind a human-supplied value, adds stay
identifiable as human-origin through to the export audit sidecar.

**Rejected:** a verified-absent state recording that a human confirmed an
omission — absence carries no review state, and distinguishing "not reported"
from "not checked" was judged not worth the model complexity. Also rejected:
writing `null` or empty values into the extraction so paths would resolve;
overloading `replace` to reach absent paths, which would make human-supplied
values indistinguishable from agent corrections without diffing the run;
hand-authoring nested structure through inline tree editing rather than a
form over the item class; and positional matching of added elements across runs.


## 2026-07-26 — Version 2 lands; the wire shape is the stored shape

**Context:** version 1 keyed entries by author with `signal: verified|flagged`
and carried an extraction-hash staleness stamp. The API spoke a third
vocabulary again (`status`/`reviewer`/`correct_value`) with a translation layer
bridging it to storage for a single consumer, our own frontend.

**Decision:** version 2 ships as specified. Verification is an empty object;
`override` carries replace/remove/add; a note never changes state. Run binding
replaces staleness entirely, because a review now binds to a payload that
cannot change. The HTTP surface uses the spec's own names, so the translation
layer is deleted rather than ported — a reader of this spec sees the same
words on the wire. Reads and writes name their run explicitly, so switching the
active run can never silently retarget an edit in progress.

Corrupt review state is explicit everywhere: the API returns
`annotations: null` with a `review_error` rather than an empty list, because an
empty list reads as "nothing reviewed yet" — a materially different and more
reassuring claim than "we cannot tell what was reviewed".

**Rejected:** migrating version-1 files, which the alpha policy forbids and
which would require guessing whether a `flagged` entry meant an override or a
note; keeping the API's historical field names behind a mapping layer; and
reporting corrupt reviews as zero counts.


## 2026-07-26 — Attribution is optional, and Git is not assumed

**Context:** the earlier entry gave attribution entirely to Git diffs. That
answer stops working once Git is optional, which it now is — the framework
shells out to `git` nowhere, and a whole eight-document corpus was built,
extracted, exported, and audited outside any repository. Attribution then had
no home at all for that user. The alternative first considered was requiring an
ORCID before any review could be saved, prompting for it automatically.

**Decision:** `reviewer` is an optional entry key. A review saves without it;
when a reviewer has identified themselves, it is recorded. No gate: someone
auditing their own documents gains nothing from asserting who they are, and a
login in front of the first action contradicts an onboarding flow built to be
frictionless. Canonicalization will not absorb a descendant whose reviewer
differs from its covering ancestor, since that would silently reassign one
person's work to another. `doctor` reports unattributed entries only inside a
Git repository, taking the repository as the available signal that work may be
shared; outside one, a project is presumed local and anonymous review is
unremarkable.

**Rejected:** requiring an ORCID before auditing, which taxes the common
solo case to serve the uncommon shared one; removing ORCID support entirely,
which would have to be rebuilt for dual review and abandons the non-Git user;
and treating a self-typed identifier as equivalent to Git history, which it is
not — it carries no timestamp and nothing verifies it.


## 2026-11-28 — A curated file per article replaces the run-bound overlay

**Context:** `review.json` lives inside one run and stores a verification as
an empty entry, so the approved value exists only as long as that run does and
the reviewed dataset is never a file anyone can read. Positional array paths
tie every entry to one run's ordering. Most of the overlay's rules exist to
work around that: array tombstones, appends past the raw length, terminal
container overrides, the canonical frontier, and review transfer between runs.
No project holds reviews that need keeping, so a format change costs nothing
now and a migration later.

**Decision:** each article has one `curated.json` holding only what a person
approved: values at leaf paths, and list elements with a permanent ID and
links to their position in each run. Runs and the curated file are the two
records; review state, progress, and exports are derived by comparing them.
litschema never writes the curated file on its own. A person accepts or
corrects a value, and adds or removes an element. Git is the history.

List identity follows two rules. Identity is assigned once and stored: an
element ID is derived from the first run and position it was approved from,
so separate clones mint the same ID. Matching a later run's elements is a
separate step that proposes links, by declared key and then by similarity,
and a confirmed link is stored instead of recomputed. Members of a list of
scalars are elements too, matched on equal value: extraction cites and grades
each member on its own lines, so each is reviewed on its own.

This supersedes the 2026-07-14 run-bound overlay and container semantics and
the 2026-07-25 `add` op. It reverses the 2026-07-14 rejection of leaf entries
under an approved parent: approving a section now writes each leaf, which
removes the frontier and subtree-unreview rules. It keeps one entry per path,
optional attribution, and explicit corrupt state.

**Rationale:** storing the value makes an approval outlive its run and lets
a second model's run be scored against it with the same comparison used for
a first review. Stable element IDs are how list CRDTs such as Automerge keep
identity through inserts and deletes, and the three ways to match a list
(by value, by key, keyless) follow Kubernetes server-side apply.

**Rejected:** seeding the curated file with a full copy of a run, which puts
machine values in the person's file and leaves two copies of every unreviewed
value; a separate file for provenance, which a partial document gains nothing
from; random element IDs, which duplicate an element approved in two clones;
natural keys as element IDs, which break when a person corrects the key;
recomputing matches on each load, which lets a correction change which
elements pair up; and approving a list of scalars as one value, which would
drop the per-member citations and grades every run already records.
