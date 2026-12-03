# Capability: reviews

Status: partially current.

Each article has one curated file, `curated.json`, holding the values and list
elements a person has approved. Runs are immutable and written by machines; the
curated file changes only when a person decides something. This spec owns the
curated file's format, element identity, the review states derived from it,
and the effective document that consumers read.

## Principles

1. **Two records, everything else derived.** A run records what a model
   extracted, with its citations. The curated file records what a person
   approved. Review state, progress, and exported data are computed from the
   two and never stored.
2. **litschema never writes the curated file on its own.** Publishing a run,
   changing the schema, grading, and upgrading litschema never write it. It
   changes when a person decides something, in the review app or through a
   coding agent acting on that person's instruction. A grade is a machine's
   opinion of a run and never counts as approval.
3. **The file stores decisions, not states.** An entry holds a value and the
   run it was approved from. "Verified" and "corrected" come from comparing
   the entry with a run.
4. **Git is the history.** The file holds current state only. In a Git
   repository, `git blame` and the diff say who approved a value and when.
5. **A schema change never drops an approved value.** Entries that no longer
   fit the schema stay in the file, are left out of the effective document,
   and are counted in a warning.
6. **Every exported value says whether a person approved it.**
7. **Integrity over tooling.** People work on a project together with coding
   agents such as Claude Code or Codex. The formats are plain JSON, the rules
   for deriving state are stated here, and `litschema validate` checks every
   invariant of the curated file. A coding agent can then answer a question
   litschema has no screen for, or make a bulk edit litschema has no command
   for, and `validate` says whether the result is sound. litschema adds a
   screen or a command only where a deterministic check or a person's
   judgment needs one.

## Implementation status

Live today: the stored model, element IDs and origins for the run a value was
approved from, the four decisions, derived state for any run, the effective
document, unlinked-element refusal in export, schema-fit warnings, curated
checks in `litschema validate`, and the review endpoints. The run-bound
`review.json` overlay is gone and is not migrated.

Not built:

- matching a later run's list elements to curated elements, the "same as"
  action, and carried-over removals. Until then a link to a second run is an
  origin added by hand or by a coding agent, and checked by `validate`;
- cited lines on a correction;
- a note on a value that stays unreviewed;
- approving that a field the run left out is truly empty, in the review app;
- element IDs for a list a run stores as a dict keyed by an identifier. Such
  a list is addressed by its keys.

## Stored model

`data/papers/<article-id>/curated.json`:

```json
{
  "version": 1,
  "elements": {
    "experiments[kfqzmbtx]": {
      "origins": [{"run": "01J2Q4Y7", "path": "experiments[2]"}]
    },
    "experiments[pdwhcvsa]": {
      "removed": true,
      "origins": [{"run": "01J2Q4Y7", "path": "experiments[3]"}]
    },
    "experiments[trnglmoe]": {
      "value": {"ph": 7.1, "tillage": "no_till"},
      "order": 0
    },
    "focus_areas[wqhzjcbn]": {
      "origins": [{"run": "01J2Q4Y7", "path": "focus_areas[1]"}]
    }
  },
  "values": {
    "site_name": {"value": "Nsukka Research Farm", "source": "01J2Q4Y7"},
    "experiments[kfqzmbtx].ph": {
      "value": 6.5,
      "source": "01J2Q4Y7",
      "note": "table 2 corrects the prose"
    },
    "experiments[kfqzmbtx].yield": {"value": null, "source": "01J2Q4Y7"},
    "focus_areas[wqhzjcbn]": {"value": "soil_health", "source": "01J2Q4Y7"}
  }
}
```

Keys sort and writes replace the file atomically. A file with no entries is
absent. There is at most one entry per path.

### Values

A value entry sits at a leaf path: a scalar slot, or one member of a list of
scalars.

- `value` is the approved value. It is coerced to the slot's declared type and
  refused when it cannot be, because a browser submits every edit as a string.
  `null` means a person confirmed the article reports no value.
- `source` names the run the value was approved from. Its citation in that
  run's reasoning is the evidence for the value. A value a person supplied
  with no run behind it has no `source`.
- `note` and `reviewer` are optional. `reviewer` holds an identifier for the
  person, validated as an ORCID iD in this release. `doctor` reports entries
  with no reviewer only inside a Git repository.

Container paths carry no entries. Approving a section in the review app
writes one entry per leaf, and a note belongs on one value, not on a section.

A value a person supplies for a property the run lacks is stored whole at
that path, with no `source`. Nothing beneath it is addressed separately.

### Elements

Every list element gets an entry the first time a person approves a value
inside it, removes it, or adds it. That covers elements of a list of classes
and members of a list of scalars: extraction cites each member on its own
lines, so each is reviewed on its own. The entry's key replaces the positional
index with an element ID: `experiments[kfqzmbtx]`. Nested lists nest IDs:
`experiments[kfqzmbtx].treatments[bnxwuqjc].rate`. A scalar member's value
entry sits at the element's own path: `focus_areas[wqhzjcbn]`.

- An element ID is eight lowercase letters and never changes.
- The ID of an element taken from a run is derived from a hash of the run ID
  and the element's path in that run. Two reviewers who approve the same
  element in separate clones mint the same ID, so their files merge.
- `origins` links the element to its counterpart in each run that has one, at
  most one per run. The first origin is the run the element was approved
  from.
- `removed: true` records that a person removed the element. It keeps its
  origins so the removal can be recognized in a later run.
- An element a person added has a random ID and no origins. It carries its
  whole `value` and an `order` that keeps added elements in the order they
  were added. Nothing beneath it is addressed separately.

A single-valued class slot needs no ID: `site.climate.rainfall` is already a
stable path.

An element entry exists only while the element is removed, added, or has a
value entry at or beneath it.

## Decisions

A person makes four kinds of decision. The first two apply to values and the
last two to list elements.

| decision | stored as |
|---|---|
| accept a value | a value entry equal to the run's value |
| correct a value | a value entry that differs from the run's value |
| add an element | an element entry with a `value` and no origins |
| remove an element | `removed: true` on the element entry |

Clearing a wrong value is a correction to `null`. Removing a whole nested
object clears each value beneath it and removes each list element.

An added element must validate against its item class, required slots
included. A removed element's value entries are deleted, and nothing beneath
a removed or added element can be reviewed until it is cleared.

Unreviewing a path deletes the value entries at and below it, restores
removed elements, and deletes added ones. A note on an entry below the path
being unreviewed is deleted only with explicit confirmation.

## Derived state

State is computed for one run at a time. For a leaf at run path `p`:

1. Translate `p` to a curated path by replacing each list index with the ID
   of the element whose origins name that run and position.
2. WHEN an enclosing element is removed, THEN the leaf is `removed`.
3. WHEN a value entry with a `value` exists at the curated path and equals
   the run's value, THEN the leaf is `verified`.
4. WHEN that entry differs from the run's value, THEN the leaf is
   `corrected`.
5. Otherwise the leaf is `unreviewed`.

Values and elements in the curated file with no counterpart in the run are
`added`.

Equality is by value after type coercion. A boolean never equals a number.

The same rule serves every run. A run extracted by another model, compared
with values approved from the first run, shows a matching value as `verified`
and a differing one as `corrected`. The count of corrected values is that
run's score against the curated file.

Review progress for an article counts the active run's leaves that are
verified, corrected, or removed, over all its leaves.

### Identifiers

The root record's identifier is the article's ID, which litschema sets. It is
not a value to review and is not counted. Every other `identifier: true` slot
is a value like any other: a name from the paper, an ontology term, or a label
other values refer to. It is reviewed and counted.

An identifier cannot be corrected to `null`. Correcting one does not rewrite
references to it elsewhere in the document.

## Effective document

Consumers that want one document per article read the effective document. It
is built from the curated file and one run. Which run is the article's active
selection, owned by `specs/article-store/spec.md`.

1. start from the run's extraction;
2. replace each leaf that has a value entry with the approved value, and omit
   the property where the approved value is `null`;
3. drop removed elements;
4. append added elements and set added values.

Unreviewed values stay in. Each leaf's derived state travels with it, so an
export can mark approved values or keep only those.

### Unlinked elements

An element is unlinked when it was approved from another run and has no origin
in the run the document is built from. litschema cannot tell whether one of
that run's elements is the same thing, so keeping both risks counting an
element twice and keeping one loses data.

- An approved element is never dropped.
- WHEN an article has an unlinked element, THEN `litschema export` refuses,
  names the article, and exits 2.
- WHEN `--allow-unlinked` is given, THEN export writes both the approved
  elements and the run's elements, and the audit sidecar marks each unlinked
  one.
- The state clears when the elements are linked, by adding an origin, or when
  the active run is one the elements have an origin in.

The review app is unaffected: it shows the run's elements with their derived
state and lists unlinked approved elements beside them.

## Schema changes

The curated file is read through the project's current schema.

- WHEN an entry's path names a slot the schema no longer has, or its value is
  not valid for the slot, THEN the entry is kept, left out of the effective
  document, and counted in a warning.
- `litschema validate` lists each such entry with its path and reason.
- The review app shows the count above the article.

Required slots are checked on the effective document, not on the curated
file, which is partial by design.

## Validation

`litschema validate` checks the curated file of each article it is given:

- the file's shape, and that every path parses and names a leaf or a list
  element under the current schema;
- that every `source` and origin names a published run, and every origin's
  path resolves to a list element in that run;
- that an element has at most one origin per run, that no two elements claim
  the same run position, and that an ID derived from a run matches its first
  origin;
- that no value entry sits beneath a removed element, and every element
  entry is removed, added, or has a value entry beneath it;
- each entry that no longer fits the schema, reported as a warning.

A file edited by hand or by a coding agent is sound when `validate` passes.

## Matching a later run

Not built. Matching proposes links between a new run's list elements and
curated elements. A confirmed link is stored as an origin and never
recomputed.

- Members of a list of scalars match on equal value.
- Elements with an `identifier` slot or `unique_keys` match on equal keys.
- Elements with neither match by similarity of their values. A clear match
  links automatically. An ambiguous one shows as new until a person links it
  with a "same as" action.
- Each origin records how it was made: by key, by similarity, or by a person.
- A key match to a removed element carries the removal over. A similarity
  match to a removed element asks the person to confirm.

Keys are used for matching only. Correcting an identifier's value leaves the
element's ID and origins unchanged.

## Corrupt files and deleting runs

An unreadable file, a bad shape, a malformed path, or an entry beneath a
removed element makes the curated file `corrupt`. Corrupt is never treated as
empty: writes fail without changing the file, and the review app and export
report an error for the article.

A run named by a `source` or an origin cannot be deleted.

## User surface

Review endpoints name the article and the run being reviewed, and speak in
that run's paths. The server translates to curated paths and mints element
IDs. Each entry they exchange is one decision as it applies to that run: no
`override` means the run's value is approved, and an `override` is
`{"op": "replace", "value": ...}` for a correction, `{"op": "remove"}` for an
approved-empty value or a removed element, or `{"op": "add", "value": ...}`
for something a person supplied.

- `GET /api/curation/{article-id}/{run-id}` returns those entries with each
  one's derived state, the unlinked elements, and the entries that no longer
  fit the schema with the reason for each, or an explicit corrupt state.
- `PUT /api/curation/{article-id}/{run-id}` records one decision at a run
  path, with an optional note and reviewer. On a container, no override
  accepts every leaf beneath it that has no decision yet.
- `DELETE /api/curation/{article-id}/{run-id}/{path}` unreviews the path and
  accepts the note-discard confirmation.

## Invariants

- litschema writes the curated file only to record a person's decision.
- `litschema validate` checks every invariant in this list.
- One entry exists per path, and value entries exist only at leaves.
- Element IDs never change, and an element has at most one origin per run.
- State is derived from the curated file and a run, and never stored.
- No approved value is dropped by a schema change, a new run, or an upgrade.
- A corrupt curated file is explicit and protected from writes.

## Test obligations

Implementation coverage must pin:

- atomic sorted writes, empty-file deletion, and duplicate and malformed
  path rejection;
- accept, correct, correct to `null`, add, and remove; type coercion of a
  string to integer, float, and boolean slots; refusal of an uncoercible
  value and of an added element that fails its item class;
- element IDs: the same ID from the same run and path, a stable ID after a
  sibling is added or removed, nested lists, and members of scalar lists;
- derived state for each rule, booleans kept apart from numbers, and a second
  run's differing value reported as corrected;
- identifiers: the root identifier not counted, every other identifier
  reviewed and counted, and refusal of a correction to `null`;
- the effective document: approved values over the active run, removed
  elements dropped, added elements appended, unreviewed values kept, and
  an unlinked element refusing export, and `--allow-unlinked` writing both
  sets with each unlinked element marked;
- schema changes: a renamed slot and a dropped enum value kept in the file,
  left out of the effective document, counted, and listed by `validate`;
- unreview of a leaf, a section, a removed element, and an added element,
  with note confirmation;
- corrupt parse, shape, and path states, write refusal, and consumer errors;
- `validate` failing on each broken invariant: an origin naming a missing
  run or position, two elements on one run position, an ID that does not
  match its first origin, and an entry beneath a removed element;
- no write to the curated file from publish, grade, or a schema change.
