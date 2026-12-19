# Reviewing

```bash
litschema verify
```

The review app runs on `127.0.0.1` only, and its pages load nothing from the
network. It goes online only to look up an ORCID iD or fetch a paper's metadata
by DOI.

## Overview

The overview lists every paper with its review progress, its flag count (medium,
low, and can't-verify values from the latest grade), and its status. You can
filter by text or with an expression, and sort by any column. The filter and
sort stay in the URL.

![Overview](assets/overview.png)

## A paper

The left pane shows the paper's prepared text with its tables and figures. The
lines cited by the selected value are highlighted, and the PDF sits in a tab
beside the text. If the text was re-converted after this run was extracted, a
warning mark beside the Extraction Review heading says so: the cited line
numbers may be off. The right pane lists the extracted values in document
order. Each section collapses to a one-line summary of its review status, and
a section whose fields are all reviewed starts collapsed. When the paper is
graded, a counter beside the progress shows how many unreviewed values the
grader flagged. Click it to jump to the next one.

![Reviewing a paper](assets/audit.png)

Select a value to see its evidence:

- **Extraction**: the value, the basis and the extractor's note.
- **Independent grader**: the grader's model, the band, the probability
  ("Medium · 72%"), and the issue, in its own block below.

Then **verify** the value, **correct** it with a typed editor, or **remove**
it. Free text edits in a box that grows with the value; Shift+Enter adds a
line break. The review app saves each decision in the paper's `curated.json`.
Press `Esc` to go back to the overview.

### Lists and missing values

Each item in a simple list, such as words or numbers, has its own checkmark.
In a list of two or more items, the checkmark beside its name accepts what is
left and keeps your corrections. Checking the last item means nothing is
missing from the list.

A removed item stays crossed out, and you can restore it. Press **Add item** to
add to a simple list, or **Add field** to fill in a simple field the run left
out. The review app refuses blank items and items already in the list.

The review app can't add or remove a whole record yet. It also can't mark an
empty list, or a field the run left out, as truly empty.

### One run per review

Your first decision on a paper ties its review to that run. If another run is
active, the page is view only and shows the `litschema runs activate` command
that brings the reviewed run back. To free the paper for another
run, make the reviewed run active and undo every decision. Undoing them all
deletes the review, so commit `curated.json` to git first.

If the paper's `curated.json` is broken, a banner gives the reason and the page
is view only until you fix or remove the file. Removing it deletes the review,
so commit the file to git first.

![Review flow](assets/review.gif)
