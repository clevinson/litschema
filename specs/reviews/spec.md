# Capability: reviews

Status: partially current.

Each article has at most one review, saved in `curated.json`. The review is
based on one run, called the base run. This spec owns the file's format, the
decisions a person can make, the review states litschema works out from them,
and the effective document that other commands read.

## Principles

1. **Two records.** A run records what a model extracted, with its citations.
   The curated file records what a person decided. litschema works out review
   state, progress and exported data from the two and never stores them.
2. **Only a person's decision changes the file.** Publishing a run, changing
   the schema, grading and upgrading litschema never write it. A coding agent
   may edit it when a person asks for a specific change. When a person asks,
   litschema may fill in a missing reviewer. A grade never counts as approval.
3. **One base run.** litschema never guesses that values in two runs are the
   same.
4. **Git is the history.** The file holds current state only.
5. **A broken file is never an empty one.** It blocks its own article until a
   person fixes or removes it.
6. **Plain files and a check.** The file is plain JSON. `litschema validate`
   checks it after a hand edit.

## Implementation status

Live today: everything below.

Not built:

- moving a review to another run;
- matching records between runs;
- scoring other runs against a review;
- clearing a whole review in one step;
- choosing one extraction for the whole project;
- adding or removing a whole record in the review app. The review endpoint
  can do both;
- approving an empty list, or a field the run left out, as truly empty. A
  `null` the run holds can be approved.

litschema does not read or convert `review.json`, the older file inside a run.

## Stored model

`data/papers/<article-id>/curated.json`:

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

- The top-level `run` names the base run. Every path is a position in that run.
  Runs never change, so paths stay correct.
- Every entry names the run its path refers to, and it must equal the base
  run. A git merge of two reviews based on different runs then leaves a broken
  file, so no decision lands on the wrong run.
- A value the run holds names it as `source`: the run the person was looking
  at. A filled field, a `removed` entry and an `added` entry name it as `run`.
  In version 2, no entry has both.
- `values` holds approved and corrected values, one per leaf path. Each is a
  single value or `null`, never a list or object. `null` means a person decided
  the paper reports no value. A filled field can't be `null`.
- `removed` lists the list items a person removed. Nothing else may sit at or
  beneath one.
- `added` lists the items a person added. Each is stored whole.
- Order in `added` sets position. The first item added to a list comes right
  after the run's last item, and the next one follows it.
- `values` never holds a whole list. A list the run left out, left empty or
  holds as `null` gets one `added` entry per item.
- `reviewer` is optional on any entry and can't be blank. The review endpoint
  accepts an ORCID iD and stores it in standard form.
- There are no review notes. The extractor's `note` in `agent-reasoning.json`
  is separate.

The file is UTF-8. litschema replaces it atomically, with `values` and `removed` sorted by
path. It deletes a file with no decisions.

## Base run

- WHEN an article has no curated file, THEN its first decision picks the base
  run: the run that decision was made on. It must be published and not an
  error marker.
- WHEN an article has a curated file, THEN only its base run can be reviewed.
  Other runs are view only. The server refuses a decision on one with 409 and
  changes nothing.
- WHEN the last decision is undone, THEN the file is deleted, and the next
  decision picks a base run again. The base run must be active for a person to
  undo decisions in the review app. Undoing them all deletes the review, so
  commit the file to git first.

Publishing or activating a run never changes the base run
(`specs/article-store/spec.md`).

## Decisions

| decision | stored as |
|---|---|
| accept a value | a `values` entry equal to the run's value |
| correct a value | a `values` entry that differs from the run's value |
| clear a value | a `values` entry of `null` |
| fill in a field the run left out | a `values` entry with `run` and no `source` |
| remove a list item | a `removed` entry |
| add a list item | an `added` entry |

- litschema converts each value to its slot's type, because a browser sends
  every edit as text. It refuses a value that doesn't fit, and an added record
  that doesn't fit its class.
- litschema refuses a blank correction, filled field or added item.
- Only a list item can be given as a whole object. litschema refuses to fill in
  a missing object.
- litschema refuses a simple added item that is already in the list, as
  reviewed so far. A person may correct one of the run's items to match
  another.
- Accepting a section or a list accepts every leaf beneath it that has no
  decision yet. Corrections and removals inside it stay.
- Clearing an object clears each value in it and removes each list item in it,
  records included. A removed record goes whole. Added items and filled fields
  inside the object are deleted.
- Removing a list item deletes the decisions beneath it. A removed item must
  be restored before it can be reviewed.
- Nothing beneath an added record is reviewed on its own.
- A `null` the run holds for a list can be approved as empty or given items,
  like a list the run left out. It can't have both.
- Undoing a path deletes every decision at and beneath it. A removed item
  comes back. An added item or filled field goes away.

### Simple lists

A simple list holds single values, such as words or numbers. Each item in the
base run is approved, corrected or removed on its own. The list is finished
when every one has a decision. Finishing it means nothing is missing, and no
extra flag is stored.

### Identifiers

The root record's identifier is the article's ID. It is not reviewed or
counted. Every other `identifier: true` slot is an ordinary value, except that
it can't be emptied. litschema also refuses to clear an object that holds one.
Correcting an identifier does not change references to it elsewhere.

### Items that move

Deleting an added item moves the later added items up one position. A client
can send `expected` to say what it thinks is there: the added item's value, or
`null` for no item. WHEN it is wrong, THEN the server refuses with 409 and
changes nothing. Without `expected` the server doesn't check. It ignores
`expected` for fields and for items the base run holds.

## Derived state

For a leaf of the base run:

1. WHEN its `values` entry equals the run's value, THEN it is `verified`.
2. WHEN its `values` entry differs, THEN it is `overridden`.
3. WHEN it is a removed item or lies beneath one, THEN it is `overridden`.
4. Otherwise it is `unreviewed`.

Added items and filled fields are `overridden`, with the op `add`. A boolean
never equals a number. A run that isn't the base run has no decisions.

Progress counts the base run's leaves plus the leaves a person added. Added
items take the place of a `null` list. Empty lists and fields the run left out
don't count.

## Effective document

`litschema export` and `litschema mcp` read one document per article:

1. start from the base run, or the active run when there is no curated file;
2. use each approved value, and leave out a field whose approved value is
   `null`;
3. drop removed items;
4. append added items and set filled fields.

Values nobody has reviewed stay in.

## Schema changes

litschema reads the curated file through the current schema.

- WHEN an approved value's field is gone, or the value is no longer valid for
  it, THEN the value stays in the file, is left out of the effective document,
  and is counted in a warning.
- The run's own value does not take its place. The field is left out.
- WHEN none of the items added to a `null` or missing list fit, THEN the list
  is left out.
- `litschema validate` lists each such value with the reason. The review app
  shows the count.

Export still refuses a run extracted against an older schema unless you pass
`--allow-stale` (`specs/explore/spec.md`). The values table leaves the same
values out.

## Validation

`litschema validate` with no target checks every curated file:

- its version, shape, keys and reviewers;
- that `run` names a published run of that article, not an error marker;
- that no key appears twice in one object;
- that every entry's `source` or `run` equals the file's `run`;
- that a value the run holds has a `source`, and a filled field has `run`;
- that no `values` entry holds a list or object, and no filled field is `null`;
- that every path is in standard form;
- that each `values` path names a leaf of the base run, or a field missing
  from one of its objects;
- that each `removed` path names a list item in the base run;
- that each `added` list is a list, `null` or missing in the base run;
- that a `null` list is not both approved as empty and given items;
- that nothing sits at or beneath a removed item.

A broken file makes it exit 1. Values that no longer fit the schema are
warnings.

## Broken files

A file is broken when litschema can't open or parse it, its version isn't 2
(version 1 is unsupported), it fails a check above, or its base run is missing
or is an error marker.

- It blocks its own article. The review app shows the reason and is view only,
  and the server refuses writes with 409.
- It is never treated as unreviewed. `litschema export` and `litschema mcp`
  stop and name the article.
- `litschema status` and `litschema runs list` report it and continue.
  `runs list` exits 1 at the end.
- Publishing a run of that article does not activate it.
- litschema never rewrites it.
- Removing the file deletes the review, so commit it to git first.

## User surface

Review endpoints name the article and the run. Each entry is one decision at a
path in that run. With no `override` it approves the run's value. The
`override` is `{"op": "replace", "value": ...}` for a correction,
`{"op": "remove"}` for a cleared value or removed item, and
`{"op": "add", "value": ...}` for something a person added.

- `GET /api/curation/{article-id}/{run-id}` returns `annotations`, `unfit`,
  `base_run_id`, `view_only` and `review_error`. `annotations` is `null` for a
  broken file and empty for a run that isn't the base run.
- `PUT /api/curation/{article-id}/{run-id}` takes `path`, `override`,
  `reviewer` and `expected`. Any other key is a 400.
- `DELETE /api/curation/{article-id}/{run-id}/{path}` undoes the path. It
  takes `expected` as JSON in the query.

The server returns 409 for a run that isn't the base run, a broken file or a
moved item. It checks these before the schema. A decision that breaks another
rule here is a 400.

## Invariants

- litschema writes the curated file only to record a person's decision, or to
  fill in a missing reviewer when a person asks.
- A curated file has one base run, and every entry names it.
- Only the base run can be reviewed.
- A schema change, a new run or an upgrade never drops an approved value.
- A broken file blocks its article and is never read as empty.

## Test obligations

Implementation coverage must pin:

- the file's shape, sorting, deletion when empty, and refusal of each bad
  shape, including version 1;
- the first decision picking the base run, 409 for another run, and the last
  undo freeing the article;
- accept, correct, clear, fill, add, remove, restore and undo, with type
  conversion and refusal of values that don't fit;
- list items decided one by one, and accepting a list keeping its corrections;
- refusal of blank corrections, blank or repeated added items, an emptied
  identifier, and clearing an object that holds one;
- a missing, empty or `null` list taking items, and a `null` list either
  approved as empty or added to;
- `expected`: a match accepted, a moved item refused, and no check without it;
- the effective document and progress, with added items after the run's own;
- an approved value that no longer fits kept in the file and left out, without
  the run's value coming back;
- a git merge of reviews based on two runs reported as broken, for removed,
  added and filled entries, and a merge on one run staying sound;
- refusal of a whole object, except as a list item;
- each validation problem;
- a broken, unopenable or missing-run file blocking its article, and stopping
  export with the article named;
- no write to the curated file from publishing or a schema change.
