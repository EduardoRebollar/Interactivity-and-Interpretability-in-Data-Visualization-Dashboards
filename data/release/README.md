# De-identified study data

The data of the user study in this repository's paper: 24 participants, each of whom
answered six questions on a static dashboard and six on an interactive one, in a within-subjects
design. Everything here is written by `scripts/export_release.py` from the private study data;
nothing is edited by hand.

## What participants were promised

The consent form says: "De-identified data will be shared in a public repository on GitHub. No
information that could identify you will be included in any public release." Every choice below
follows from that sentence. Participant IDs are the numbers participants were given at their
sessions. Nothing here links an ID to a person; the researcher's own record that does is never
released.

## Files

### `events.csv`: every logged study event (2284 rows)

One row per event, each participant's in the order they were logged.

| Column | Meaning |
|---|---|
| `participant_id` | the participant's ID, as given at the session |
| `session_id` | one condition's session (a random UUID); a participant has two |
| `condition` | `static` or `interactive` |
| `condition_order` | 1 or 2: which half of the session |
| `form` | `A` or `B`, the parallel form of the questions (never the same form twice) |
| `schema_version` | the log's schema version (22 and 23 only; v23 rewords one question) |
| `event_index` | the event's position among this participant's events, from 1 |
| `task_id` | `T1` to `T6` on a question's events, else empty |
| `event` | what happened (vocabulary in `src/logging.py`, `EVENTS`) |
| `client_elapsed_ms` | unused, always empty |
| `task_elapsed_ms` | milliseconds since the question's screen appeared, where logged |
| `server_elapsed_ms` | the server's own milliseconds since its logger opened, a cross-check only |
| `payload` | the event's details as JSON: the answer, ratings, control used and its values |

Durations on task are in the `answer_submit` and `task_end` payloads (`duration_ms`), measured in
the participant's browser.

### `derived/tasks.csv`: one row per question answered (288 rows)

Scored from `events.csv` exactly as `scripts/score_study.py` scores: the answer, whether it is
correct (T1 by its rubric verdict), the skips, the time on task, every interaction count, the
window size, and the pre-registered exclusion flags `use_accuracy` and `use_timing`.

### `derived/conditions.csv`: one row per participant and condition (49 rows)

The Paas mental-effort rating, the survey items a1-a9, b1-b4 (after the interactive half) and
c1-c3 (after the second half), the proportion correct, and the session's status (`ended`,
`degraded`). One participant (19) has a third, empty session: their interactive half was opened
twice within a second. The paper's main analysis drops it and keeps them; the pre-registered
rules exclude them.

### `derived/significance.txt`

The confirmatory tests, run once on the private data, as printed. The paper's effects, intervals
and p-values come from it.

### `coding/`

T1's rubric verdicts (`rubric_verdicts.csv`), the reasoning-depth codes of every justification
(`depth.csv`), the keys from each blind unit to its answer (`key*.csv`, `rubric_key*.csv`), and the
coding sheets: Claude's blind drafts (`*_draft.csv`) and the reviewed codes the analysis used.
Participant 19's units are on sheets of their own (`*_p19*`). The sheets' text is the released text
of the same answer, and Claude's drafting notes are left out.

### `about_you_counts.csv`: the background questions, as counts

Never per person, and never with an ID. Age is given as a median and range. Every other question
gives groups of five or more people, each naming the answers it holds (joined by ` | `), out of
those who answered; a question that cannot be split that way gives only its total. E1 ("had you
heard any details about this study") gives every answer, because the paper reports it. E2 and E3
give only how many wrote something.

| Column | Meaning |
|---|---|
| `code`, `question` | the question's code (A1-E3) and key; the tools question has a row per tool |
| `statistic` | `participants`, `answered`, `count`, `median`, `min`, `max` or `written` |
| `answers` | for a `count`, the answers the group holds |
| `value` | the number |
| `note` | why a question shows less |

## What was removed, and why

- **Absolute time.** No date or time of any kind: the database's timestamps, the consent time, the
  event's row number in the database (which orders sessions across people) and its unique ID are
  dropped. Durations and elapsed times are kept.
- **Consent.** The consent event is dropped whole: it carries the consent time and how the form was
  signed. Signed consent records, names and signatures were never in the study data.
- **About you per person.** Released only as counts with no ID, with groups under five merged, as
  `docs/study-design.md` section 6.2 requires: age, role and field together could single someone
  out in a small campus sample.
- **The practice question.** Unscored, so not released.
- **Free text under review.** Every written answer (T1's descriptions, the justifications, c3) was
  scanned for anything that could identify someone, and read in full. A flagged answer is withheld
  until the researcher decides on it. Where text is held back, the files say so:
  - `[withheld for review]`: flagged, not yet decided (0 answers);
  - `[withheld after review]`: withheld whole after review (0);
  - `[redacted]`: a span taken out after review (0).

  A skipped answer is empty, so a skip and a withholding never look alike.

## What is never released

- Session recordings, transcripts (raw or cleaned) and the researcher's notes, and anything
  derived from them, including their qualitative coding.
- Signed consent records, signatures, names, email addresses and the file linking IDs to people.
- Absolute timestamps of any kind.
- The answers to E2 ("Was anything confusing?") and E3 ("Anything else?"): the paper states they
  are never quoted, so only how many wrote something is here.
- The text typed beside "Other" in About you: the approved IRB form says it will not be quoted.
- The practice question, and every About-you answer per person.

## Regenerating the paper's numbers

From the repository's root, with `uv sync` done:

```
uv run python scripts/paper_numbers.py --derived data/release/derived \
    --coding data/release/coding --about data/release/about_you_counts.csv --out numbers.tex
uv run python scripts/paper_figures.py --derived data/release/derived \
    --coding data/release/coding --about data/release/about_you_counts.csv \
    --numbers numbers.tex --out paper-out --no-browser
```

Every number the paper prints comes out as it is in `paper/numbers.tex`, and every table and figure
as in `paper/`, but Figure 1, which shows the app and reads no study data: leave out `--no-browser`
to draw it with Chrome or Edge.

Two kinds of key, none of which the paper prints, cannot be computed from these files, because they
need to know who answered E1 "Yes" or which About-you answers are participant 19's: the
descriptives of the accuracy without E1 "Yes" (34 keys), and the pre-registered analysis's
sample size and E1 count (2 keys). The accuracy without E1 "Yes" itself, its estimate, interval and
p-value, which the paper does print, is in `significance.txt`, and comes out as in the paper.

To score the events again into the two frames in `derived/`, line for line:

```
uv run python scripts/export_release.py score --to <folder>
```

It scores as `scripts/score_study.py` does. That script itself needs a `server_ts` column, which the
release does not have; the file's own order stands in for it, which changes nothing.

The confirmatory tests were run once, before these files existed. `notebooks/significance.py` will
run on them (`--derived data/release/derived --depth data/release/coding/depth.csv`), but finds no
E1 here, so it prints the accuracy without E1 "Yes" as not available.

## License and citation

These files are released under the Creative Commons Attribution 4.0 International license
(CC BY 4.0, https://creativecommons.org/licenses/by/4.0/): anyone may share and adapt them, for any
purpose, as long as they credit the study. To cite it, use the repository's `CITATION.cff` (GitHub's
"Cite this repository"). The repository's code is under the MIT license, in its `LICENSE`. The
vaccination coverage data the charts were drawn from is WHO and UNICEF's, and is not part of this
release: the repository's README says where it comes from and how to credit it.
