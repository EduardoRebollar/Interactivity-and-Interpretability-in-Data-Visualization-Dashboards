# Interactivity and Interpretability in Data Visualization Dashboards

[![Tests](https://github.com/EduardoRebollar/Interactivity-and-Interpretability-in-Data-Visualization-Dashboards/actions/workflows/tests.yml/badge.svg)](https://github.com/EduardoRebollar/Interactivity-and-Interpretability-in-Data-Visualization-Dashboards/actions/workflows/tests.yml)

Senior comprehensive project, Occidental College, CS (Fall 2026). Does interactivity improve how
accurately and deeply people interpret time-series data, or does it mainly make interpretation
feel easier? The study compares a static and an interactive version of the same charts of
WHO/UNICEF childhood vaccination coverage (1985–2024), in a within-subjects user study. The two
versions are visually identical by construction, so a difference between them can be attributed to
interactivity rather than to design. Both are built in one framework, Plotly Dash, so the findings
make no claim beyond it.

![One line-chart question shown twice. Static: the chart alone. Interactive: the same chart, with
country buttons, a Years slider, Show all and Reset view beneath it.](docs/images/versions.png)

*One question (form A's T6) as participants saw it in each version, cropped to the chart's card.
The chart is the same figure in both. The interactive version adds the controls beneath it, a
tooltip on hover, and focusing a line by clicking it. This is the paper's Figure 1.*

- **The paper:** [paper/main.pdf](paper/main.pdf) (source: [paper/main.tex](paper/main.tex)). Its
  Appendix A gives the replication steps and Appendix B an overview of the code.
- **The study's data**, de-identified: [data/release/](data/release/), with a README saying what
  was removed and why.
- **The protocol and the other documents:** [docs/](docs/README.md), which says what each one is.
  The protocol itself is [docs/study-design.md](docs/study-design.md).
- **Every file, and what it does:** [docs/repository.md](docs/repository.md).
- **How it was built:** [CLAUDE.md](CLAUDE.md) holds the instructions given to Claude Code, the AI
  coding assistant used to write and test the software, and a dated log of the work. It is written
  for the assistant, not as an introduction.

**Status: complete.** Occidental's HSRRC approved the study on 2026-10-12. Data collection ran
from 2026-10-13 to 2026-11-10, in person, and closed at 24 participants, 6 in each counterbalancing
cell, one short of the target of 25. The three main tests ran once, on 2026-11-11, after the
inference plan was committed (`docs/study-design.md` §7, "Inference"); their output is
`data/release/derived/significance.txt`. The paper's Table 1 (also
[paper/deviations.md](paper/deviations.md)) lists how the study as run departed from the plan.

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

## Glossary

The terms the code, the data and the documents use.

| Term | Meaning |
|---|---|
| Static, interactive | The two conditions, which the paper calls versions. Both draw the identical figure. The static one is an inert image (no hover, zoom or controls); the interactive one adds hover, zoom on line charts, and controls beneath the chart. |
| T1–T6 | The six questions of a form. **The paper calls them Q1–Q6**; the app, the data and the scripts call them T1–T6. T1 asks for a written description of two trends. T2–T6 are multiple choice, with six options and a one-sentence justification each. A practice question before the first half is not scored. |
| Form A, form B | Two parallel sets of the six questions, on the same chart types, with different countries or years. Each participant answered one form with each version, never the same form twice. A question is named with its form, as in A-T6. |
| Cell | One of the four orders a participant could get: static or interactive first, crossed with form A or B first (2×2 counterbalancing). |
| seq | The database sequence number that assigned a participant's cell (`seq % 4`). The first study participant was seq 14; lower numbers were tests and the pilot. |
| RQ1, RQ2, RQ3 | The research questions: accuracy (questions correct of 6), reasoning depth (each justification scored 0–2, a point each for citing values and for comparing countries), and rated mental effort. |
| Paas | A single 9-point rating of the mental effort a participant invested, from "very, very low" to "very, very high", asked after each version. RQ3's measure. |
| a1–a9, b1–b4, c1–c3 | The survey after each half. a1–a9 (after each version) and b1–b4 (about the controls, after the interactive half) are 7-point agreement ratings. c1 and c2 (after the second half) ask which version helped more and which the participant preferred; c3 asks why, in writing. |
| About you, A1–E3 | The background questions at the end of the session. E1 asked whether the participant had heard details of the study beforehand. |
| Chips | The country buttons under each interactive chart, which hide or show a country. |
| main, pre | The two analyses in `paper/numbers.tex` and the data release. *main* keeps participant 19, whose interactive half was opened twice by accident (n = 24), and is what the paper reports. *pre* follows the pre-registered exclusion rules, which leave them out (n = 23). |
| Schema version | The version of the event log's format, raised at every change to what is logged. The study's data is v22 (the first participant) and v23 (everyone after, once form A's T6 was reworded, with the same answer). |
| HSRRC | Occidental College's Human Subjects Research Review Committee, which approved the study. |
| WUENIC | WHO/UNICEF Estimates of National Immunization Coverage, the data the charts draw. |
| DTP3, MCV1 | The two vaccines the questions ask about: the third dose of diphtheria-tetanus-pertussis vaccine, and the first dose of measles-containing vaccine. The data also holds Polio3 and HepB3. |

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
| `docs/` | The protocol, the visual specification, the grading rules, operations, and the design handoffs that came before them ([docs/README.md](docs/README.md)). |
| `paper/` | The paper, its LaTeX source, and its generated numbers, tables and figures. |

[docs/repository.md](docs/repository.md) lists every file. Appendix B of the paper explains how the
parts fit together.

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
preview at http://127.0.0.1:8050/preview: any question of either form, in either version, on the
participant's own task screen. It logs nothing. Only a local run has it — the deployed app does
not — so a change can be tried without committing. Set `DASH_DEBUG=1` to have the page reload as
you edit.

To go through a whole session in a given cell, start it with the participant ID that lands there.
Without a database the cell comes from the ID itself, so it is always the same: `1` starts static
on form A, `2` interactive on form A, `3` static on form B, and `4` interactive on form B. (The
deployed study assigned cells from the database sequence instead, never from the ID or the URL.)

## Checks

```bash
uv run pytest                               # full suite
uv run ruff check . && uv run ruff format --check .
uv run python scripts/check_contrast.py     # WCAG ratios and color-blind separation
uv run python scripts/check_bundle.py       # app runs on the deployment subset alone
uv run python scripts/derive_keys.py        # answer key, derived from the data, checked vs the docs
uv run python scripts/export_questionnaire.py  # every screen -> irb/questionnaire.pdf (IRB item 18)
```

GitHub Actions runs the first two on every push to `main`, from a fresh clone, on Linux with
Python 3.11 and 3.14 and on Windows with 3.14
([.github/workflows/tests.yml](.github/workflows/tests.yml)). A fresh clone has no database and
none of the private study data, so the tests that need them skip.

`derive_keys.py` also enforces the item acceptance rule in `docs/study-design.md` §4. An item is
refused if its answer turns on:
- a difference under 5 points on an axis, or under 10 on a color scale;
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
from the app's own screen code, and `--readme-image` draws the picture at the top of this page from
the same code.

The paper, `paper/main.tex`, builds with `latexmk -pdf main` from `paper/`, or on Overleaf, using
the template's `oxycomps.sty`, biblatex with Biber, and pgfplots for the figures. The built PDF is
committed as `paper/main.pdf`. `paper/sources/` holds the proposal and the ethics paper it builds
on.

Deploying the study again, scoring the private data, and how sessions were run are in
[docs/operations.md](docs/operations.md).

## The study app

A participant takes the whole session from one URL: a signed consent form (or a decline),
participant ID, instructions, practice, six questions, a survey, a break, then the second version
on the other form, a second survey, and a few questions about themselves. Any question may be
skipped, after a confirmation.

Built and tested (on 2026-12-10, 1,639 tests passing and one skipped with the private data, and
1,627 passing and 13 skipped in a fresh clone, as GitHub Actions runs them; before collection, full
sessions in all four counterbalancing cells driven through the UI in headless Chrome):
- the data layer, 1985–2024;
- the event logger (Postgres or JSONL), with retry and spooling through a database outage;
- five chart types (line, bar, scatter, heatmap, map) carrying twelve questions over two parallel
  forms, on a palette checked for contrast and for color-blind separation;
- the session flow state machine and the study screens;
- the interactive controls, with their interaction logging:
  - country chips and Reset view on every chart;
  - on line charts: a Years slider, Show all, focusing a line, and year-over-year change in the
    tooltip;
  - sorting the bar chart and the heatmap's rows;
  - on the scatter, heatmap and map, a click on a color in the key highlights its band;
  - hover on every chart;
  - on T1 only, four further controls it does not need, named to participants nowhere
    (`docs/study-design.md` §4, §7);
- the signed consent record, kept apart from the study data and archived encrypted, with a
  two-week withdrawal script;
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

## Data, license and citation

- **The code** is under the MIT license ([LICENSE](LICENSE)).
- **The study's data** in [data/release/](data/release/) is under the Creative Commons Attribution
  4.0 International license ([CC BY 4.0](https://creativecommons.org/licenses/by/4.0/)), as its
  README says.
- **The vaccination coverage data** the charts draw,
  [data/deploy/coverage.csv](data/deploy/coverage.csv), is not this repository's to license. It is
  WHO and UNICEF's Estimates of National Immunization Coverage (WUENIC, 2025 release), as
  [Our World in Data](https://ourworldindata.org/grapher/global-vaccination-coverage) published
  them on 2026-09-08. Credit WHO and UNICEF, and Our World in Data, and reuse it under their terms.
- **To cite this work**, use [CITATION.cff](CITATION.cff), or GitHub's "Cite this repository"
  button.
