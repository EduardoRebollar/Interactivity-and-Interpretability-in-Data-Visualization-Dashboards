# Interactivity and Interpretability in Data Visualization Dashboards

Senior comprehensive project, Occidental College, CS (Fall 2026). Does interactivity improve how
accurately and deeply people interpret time-series data, or does it mainly make interpretation
feel easier? The study compares a static and an interactive version of the same charts of
WHO/UNICEF childhood vaccination coverage (1985–2024), in a within-subjects user study. The two
versions are visually identical by construction, so a difference between them can be attributed to
interactivity rather than to design. Both are built in one framework, Plotly Dash, so the findings
make no claim beyond it.

- **The paper:** [paper/main.tex](paper/main.tex), with its replication instructions (Appendix A)
  and code architecture overview (Appendix B). Build it with `latexmk -pdf main` from `paper/`.
- **The study's data**, de-identified: [data/release/](data/release/).
- **The protocol:** [docs/study-design.md](docs/study-design.md). The visual specification:
  [docs/visual-spec.md](docs/visual-spec.md). The grading rules:
  [docs/grading-rules.md](docs/grading-rules.md).
- **The project's constraints and working history:** [CLAUDE.md](CLAUDE.md).

## Findings

24 participants (6 in each counterbalancing cell) answered 6 questions with each version, on five
chart types, using parallel question forms. The three main tests, Holm-corrected, detected no
difference between the versions:

| Research question | Interactive minus static | 95% CI | Holm p |
|---|---|---|---|
| RQ1, accuracy (questions correct of 6) | +0.33 | −0.21 to +0.88 | .433 |
| RQ2, reasoning depth (0–2) | +0.05 | −0.13 to +0.23 | .560 |
| RQ3, rated mental effort (Paas, 1–9) | −0.63 | −1.35 to +0.10 | .264 |

With 24 participants, the study could reliably detect only medium to large effects, so these are
differences not detected, not evidence of no effect. Two results were not tested: a question took
about 17% longer with the interactive version (95% CI 5% to 30%), and 22 of 24 participants
preferred it. The numbers come from [paper/numbers.tex](paper/numbers.tex), which
`scripts/paper_numbers.py` generates.

## Repository layout

| Path | What it holds |
|---|---|
| `src/` | The study app: the data loader, one builder per chart type, the screens, the session flow, the questions (without their answers) and the event logger. Deployed to Vercel. |
| `analysis/` | Offline scoring: the answer key derived from the data, events to tidy frames, the exclusion rules and the blind coding sheets. Never deployed. |
| `notebooks/significance.py` | The confirmatory tests. They ran once, on 2026-11-11. |
| `scripts/` | Every other step: database setup, scoring, coding, the paper's numbers, tables and figures, the data release, and the checks below. |
| `tests/` | The test suite. |
| `data/deploy/coverage.csv` | The data participants saw. Do not regenerate it (below). |
| `data/release/` | The de-identified study data, with a README saying what was removed and why. |
| `docs/` | The protocol, the visual specification, the grading rules and the two design handoffs. |
| `paper/` | The paper's LaTeX source and its generated numbers, tables and figures. |

Appendix B of the paper explains how the parts fit together; [CLAUDE.md](CLAUDE.md) lists every
file.

## Local setup

Requires Python 3.11+ and [uv](https://docs.astral.sh/uv/), which installs the exact versions
recorded in `uv.lock`. uv's own installer sets it up; these commands install 0.12.11, the version
the study used:

```bash
curl -LsSf https://astral.sh/uv/0.12.11/install.sh | sh                                    # macOS, Linux
powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/0.12.11/install.ps1 | iex"  # Windows
```

From the repository's root:

```bash
uv sync                     # install the locked environment
uv run python -m src.app    # the study at http://127.0.0.1:8050
uv run pytest               # the test suite
```

The app reads `data/deploy/coverage.csv`, which is committed: it is the data participants saw, the
WHO/UNICEF estimates as Our World in Data served them on 2026-09-08. Our World in Data now serves a
later release, in which 524 of the study's 10,880 values differ. **Do not run the scripts that made
the file** (`scripts/download_data.py`, `src/data.py` and `scripts/export_deploy_data.py`): they
would replace it, and with it the charts and the answer keys. Without the download, the tests that
check the cleaning against it are skipped.

Run locally without a database, the app logs to files under `data/study_logs/`. It also serves a
preview at http://127.0.0.1:8050/preview: any item of either form, in
either condition, on the participant's own task screen. It logs nothing and Submit saves nothing.
Only a local run has it — the deployed app does not — so a change can be tried without committing.
Set `DASH_DEBUG=1` to have the page reload as you edit.

One URL serves both conditions. Which one a participant gets is assigned per session from the 2×2
counterbalancing, not chosen from the URL — so to review a particular condition, start a session with
a participant ID that draws it (assignment is deterministic without a database, so an ID always lands
in the same cell).

## Checks

```bash
uv run pytest                               # full suite
uv run ruff check . && uv run ruff format --check .
uv run python scripts/check_contrast.py     # WCAG ratios and colour-blind separation
uv run python scripts/check_bundle.py       # app runs on the deployment subset alone
uv run python scripts/derive_keys.py        # answer key, derived from the data, checked vs the docs
uv run python scripts/export_questionnaire.py  # every screen -> irb/questionnaire.pdf (IRB item 18)
```

`derive_keys.py` also enforces the item acceptance rule in `docs/study-design.md` §4. An item is
refused if its answer turns on:
- a difference under 5 points on an axis, or under 10 on a colour scale;
- a year read one off landing on another option;
- a scatter dot hidden behind another;
- a crossing that happens more than once, sits near the edge of its answer band, or has a third
  line running through it;
- a missing value.
`export_questionnaire.py` renders the app's own screen functions, so the PDF says exactly what
participants see. It needs Chrome or Edge to print; `--html-only` skips that.

`check_bundle.py` builds a throwaway virtualenv from `requirements.txt` only and serves the app
through it, proving the deployment works with pandas, numpy and pyarrow uninstalled. Those three are
146 MB of the 268 MB development environment; excluding them puts the bundle at ~109 MB.

## Reproducing the paper

The paper's Appendix A, in brief. The study's de-identified data is in
[data/release/](data/release/), and its README lists every file and what was removed from it.
Without a database, it regenerates every number and table in the paper, and every figure but
Figure 1:

```bash
uv run python scripts/paper_numbers.py --derived data/release/derived \
    --coding data/release/coding --about data/release/about_you_counts.csv --out numbers.tex
uv run python scripts/paper_figures.py --derived data/release/derived \
    --coding data/release/coding --about data/release/about_you_counts.csv \
    --numbers numbers.tex --out paper-out --no-browser
```

These write `numbers.tex` and `paper-out/` at the repository's root, not into `paper/`. The
release does not say which participant had heard about the study beforehand, so the descriptives
of accuracy without them cannot be recomputed from it. The estimate, interval and p-value the paper
reports for that analysis come from the confirmatory run's output, which the release includes.

The full pipeline needs the database of study events, or a CSV exported from it, and ran in this
order:

```bash
uv run python scripts/score_study.py                        # score; mark the exclusions
uv run python scripts/code_justifications.py rubric-sheets  # blind sheets for T1 ...
uv run python scripts/code_justifications.py sheets         # ... and for the justifications
#   grade both sheets by docs/grading-rules.md
uv run python scripts/code_justifications.py rubric         # T1's verdicts
uv run python scripts/code_justifications.py depth          # reasoning depth
uv run python scripts/score_study.py                        # score again, with T1 coded
uv run python notebooks/significance.py                     # the confirmatory tests: once only
uv run python scripts/paper_descriptives.py                 # the exploratory descriptives
uv run python scripts/paper_numbers.py                      # paper/numbers.tex
uv run python scripts/paper_figures.py                      # paper/tables/ and paper/figures/
```

The confirmatory script ran once on this study's data, on 2026-11-11, and is not to be run on it
again; `uv run python notebooks/significance.py --simulate` shows its output on made-up data. Each
later step checks itself against that run and refuses to write if it disagrees. Figure 1 needs no
study data, only Chrome or Edge: `uv run python scripts/paper_figures.py --versions-only` draws it
from the app's own screen code.

The paper, `paper/main.tex`, builds with `latexmk -pdf main` from `paper/`, or on Overleaf, using
the template's `oxycomps.sty`, biblatex with Biber, and pgfplots for the figures. (The paper calls
the items Q1–Q6; the app, the data and the scripts call them T1–T6.)

## Deployment

The study ran on Vercel, with participant data in Neon Postgres. The app's filesystem on Vercel
is ephemeral, so event logs **must** go to the database — a file sink there silently loses the
study data. To deploy it again:

```bash
vercel login
vercel link

# Provision Neon. This injects DATABASE_URL into the Vercel project automatically.
vercel integration add neon

# Bring the connection string down locally (gitignored).
vercel env pull .env.local

# Create the tables, then prove the whole path works before any participant uses it.
uv run python scripts/init_db.py
uv run python scripts/verify_deployment.py

vercel deploy            # preview URL
vercel deploy --prod     # once the preview checks out
```

`verify_deployment.py` writes a complete synthetic session, reads it back, checks every field
survived including nested JSONB answers and null browser timings, confirms the database refuses a
second answer for the same task and ignores a replayed event, then deletes exactly what it wrote.
It passed against a local Postgres 16 on 2026-09-16, and again for schema v6 on 2026-09-21. On
2026-09-22 it passed against the production Neon database, after `init_db.py` had upgraded that
database from v5 in place. The test suite executes no SQL at all, so re-run the script after any
schema change.

`init_db.py` also checks that every column the logger writes exists on the table. `CREATE TABLE IF
NOT EXISTS` does nothing to a table created under an older schema, so a missed migration would
otherwise drop a column's worth of data silently.

Use Neon's **pooled** connection string. Serverless functions churn connections; the direct endpoint
runs out.

### When the database is unreachable

A participant's session does not stop. Event writes retry connection failures within an 8-second
budget, then spool: into the participant's browser session storage, replayed automatically on their
next click once the database answers, and into a JSONL file. After one failure the app skips the
database for 20 seconds, so an outage costs one wait, not one per click. A `sink_recovered` event
marks every session that went through this.

Measured against a genuinely unreachable Postgres: the first write of an outage took ~10 s (two 5 s
connect timeouts), later ones ~0 s. Once the 20-second pause lapses, the next interaction waits one
5 s connect timeout **inside the task's measured time**, in the interactive condition only. That is
why `docs/study-design.md` §7 reports degraded sessions and re-runs timing analyses without them.

Participant assignment cannot be spooled — inventing one would break the counterbalancing — so if
the database is down when someone enters their ID, they see "We could not start your session" and
can press Continue again.

The file copy of the spool is recoverable only where the filesystem persists:

```bash
uv run python scripts/recover_spool.py           # dry run: what is spooled
uv run python scripts/recover_spool.py --apply   # replay into Postgres, idempotent
```

On Vercel it lives in `/tmp`, which is per-instance and cannot be read back out of a running
function; there, the browser copy is the one that counts. Write-ups should say *the session
continues and the loss is recorded*, not that no data can be lost.

### Getting the data back out

```bash
uv run python scripts/export_logs.py                 # everything, to CSV
uv run python scripts/export_logs.py --participant P07
```

Reads from Postgres when `DATABASE_URL` is set and from local JSONL sessions otherwise.

### Viewing collected data

```bash
uv run python scripts/view_data.py                          # local JSONL sessions
uv run --env-file .env.local python scripts/view_data.py    # Neon
uv run python scripts/view_data.py --events data/study_logs/events.csv
```

Opens a local dashboard at http://127.0.0.1:8051. It has four tabs:

- **Health:** collection checks (manipulation check, consent, duplicate answers, unfinished
  sessions, outages, schema version, answer key) and the 2×2 cell balance.
- **Participants:** progress, Paas and accuracy per condition. Select a row to see each answer and
  the session's event timeline.
- **Events:** every raw event, with filtering.
- **Summary:** the §7 report, plus CSV downloads in the `export_logs.py` / `score_study.py`
  formats.

It is read-only and serves on localhost only. It never deploys, because it lives in `analysis/`
with the answer key. Justifications are hidden unless you tick the box, since reading them beside
their condition breaks the blind coding in §7. The downloads always include them. Data loads when
the page opens and again when you press Reload; the page doesn't poll, so it won't keep Neon
awake.

### Scoring

Offline, against the pre-registration in `docs/study-design.md` §7. Everything below writes under
`data/study_logs/`, which is gitignored: it is participant data, including free text.

```bash
uv run python scripts/score_study.py                        # accuracy, Paas, timing, exclusions
uv run python scripts/score_study.py --events data/study_logs/events.csv

uv run python scripts/code_justifications.py sheets         # the blind RQ2 sheet
uv run python scripts/code_justifications.py depth          # depth and each code, with and without T1

uv run python scripts/code_justifications.py rubric-sheets  # T1's descriptions, the blind sheet
uv run python scripts/code_justifications.py rubric         # T1 verdicts and parts scores
```

One grader codes everything (2026-11-11; `SINGLE_GRADER` in `analysis/coding.py`), by
[docs/grading-rules.md](docs/grading-rules.md), reviewing every code of a draft by Claude, which
is kept beside each sheet as `*_draft.csv`. With it set to None, the pre-registered two-coder
procedure runs instead: second sheets, `kappa`, and settling T1's disagreements.

Run the rubric steps before `score_study.py`'s final run: a participant's T1–T6 accuracy is not
computed while their T1 is uncoded.

The answer key is in `analysis/keys.py`, **derived from the data** by each item's stated rule and
checked against §4; `score_study.py` refuses to run if they disagree. `analysis/` is excluded from
the Vercel bundle and never imported by the app, so the key does not ship. The coding sheets carry
only an opaque id and the text, shuffled with a recorded seed; `key.csv`, which unblinds them, is for
the analyst and must not go to a coder.

The public release in `data/release/` is built from these outputs by `scripts/export_release.py`
(`review`, then `build`, then `check`). Free text is held back until its review decision is made,
and `tests/test_release.py` checks the result.

## Secrets

This repo is public. `DATABASE_URL` belongs in Vercel's environment variables and in `.env.local`
only; `.env` and `.env.*` are gitignored. See [.env.example](.env.example).

## How the study was run

Sessions were run in person, with the researcher script in `docs/study-design.md` §8. Each
participant was assigned their counterbalancing cell from the database sequence. The first study
participant was seq 14 (interactive first, form A); seq 13 and below were tests and the pilot.

```bash
# During collection: cell balance, unfinished sessions, outages, the manipulation check (Health tab)
uv run --env-file .env.local python scripts/view_data.py

# After each session: signed consent forms -> encrypted 7-Zip on the Drive, then out of Neon
uv run --env-file .env.local python scripts/archive_consents.py

# A withdrawal request, within two weeks of a session: dry run first, then --apply
uv run --env-file .env.local python scripts/withdraw_participant.py P07
uv run --env-file .env.local python scripts/withdraw_participant.py P07 --apply
```

Without `--env-file .env.local`, `withdraw_participant.py` touches local files only and leaves the
participant's data in Neon. The last withdrawal window closed on 2026-11-24, two weeks after the
last session.

Analysis refuses to pool records logged under different schema versions, except v22 and v23, which
`analysis/reshape.py` declares poolable (`docs/study-design.md` §10).

## Status

**Complete.** Data collection ran from 2026-10-13 to 2026-11-10, in person, and closed at 24
participants, 6 in each counterbalancing cell, one short of the target of 25. The three main tests
ran once, on 2026-11-11, after the inference plan was committed (`docs/study-design.md` §7,
"Inference"). Their output is `data/release/derived/significance.txt`. The paper reports the
results. Its Table 1, also in [paper/deviations.md](paper/deviations.md), lists how the study as
run departed from the plan.

Occidental's HSRRC approved the study on 2026-10-12. The consent form in `src/consent.py` is the
approved form, word for word. The first participant answered under log schema v22. Form A's T6 was
then reworded, naming the same crossing from the other line with the same key, under v23.

A participant takes the whole session from one URL: a signed consent form (or a decline),
participant ID, instructions, practice, six tasks, a survey, a break, then the second condition on
the other form, a second survey, and a few questions about themselves. Any question may be skipped,
after a confirmation.

One pilot session was run on 2026-10-12. Its data is kept out of the study, and the changes it led
to are listed in `docs/study-design.md` §10. There was no second pilot, so the pilot checks in §10
were read from the study's own data after collection (`analysis/report.py`).

Built and tested (1,635 tests passing on 2026-12-10, one skipped; before collection, full sessions
in all four counterbalancing cells driven through the UI in headless Chrome):
- the data layer, 1985–2024;
- the event logger (Postgres or JSONL), with retry and spooling through a database outage;
- five chart types (line, bar, scatter, heatmap, map) carrying twelve items over two parallel
  forms, on a palette checked for contrast and for colour-blind separation;
- the session flow state machine and the study screens;
- the interactive controls, with their interaction logging:
  - country chips and Reset view on every chart;
  - on line charts: a Years slider, Show all, focusing a line, and year-over-year change in the
    tooltip;
  - sorting the bar chart and the heatmap's rows;
  - on the scatter, heatmap and map, a click on a colour in the key highlights its band;
  - hover on every chart;
  - on T1 only, four further controls it does not need, named to participants nowhere
    (`docs/study-design.md` §4, §7);
- the signed consent record, kept apart from the study data and archived encrypted to the Drive,
  with a two-week withdrawal script;
- duplicate-submit protection, and flagged rather than wrong durations after a reload;
- the offline scoring pipeline: derived answer key, pre-registered exclusions, T1's rubric and
  blind RQ2 coding, graded by one grader reviewing every code of a draft by Claude
  (`docs/grading-rules.md`);
- the confirmatory tests (`notebooks/significance.py`), the scripts that generate the paper's
  numbers, tables and figures, and the de-identified release.

Known limits:
- Session resume is not implemented; the participant-ID screen asks for one sitting in one tab
  (`docs/study-design.md` §8).
- Hover and focusing a line are mouse-only. Every other control works from the keyboard
  (`docs/visual-spec.md` §8).
