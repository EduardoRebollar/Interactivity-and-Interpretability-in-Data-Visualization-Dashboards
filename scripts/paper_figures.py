"""`paper/tables/` and `paper/figures/`: the paper's tables and figures, generated.

The list was approved on 2026-11-18 (paper/outline.md, Tables and figures). Each file is the body of
one float. Its caption and label live in paper/main.tex, where the author can edit them.

- **Tables** cite every number as `\\stat{key}`, so a table and the sentence beside it print the
  same digits from paper/numbers.tex. The script first checks that numbers.tex is what
  scripts/paper_numbers.py writes from these same files, and refuses if it is not. It also checks
  that every key a table cites is defined.
- **Figures 2 to 4** are pgfplots, drawn by LaTeX from coordinates written here. Their text is the
  paper's own text, and no plotting library is added. Their numbers come from where numbers.tex's
  come from: significance.txt as printed, and the descriptives of scripts/paper_descriptives.py.
  Colours are the app's own (src/config.py), with one grey for a difference of zero made from the
  gridline's hue, checked here against white (src/contrast.py: 3:1 for marks, 4.5:1 for text) and
  against each other under simulated colour-vision deficiency. In the dot plots each participant's
  dot takes the colour of the version their side of zero favours, and words at each end say which.
- **Figure 1** reads no study data. It draws item A-T6 in both versions with the app's own screen
  code, through scripts/export_questionnaire.py's renderer. Headless Chrome or Edge prints it to
  PDF, as that script prints the IRB questionnaire, so its text stays text. The paper crops each
  page to the chart's card. Chrome measures the card first, at the size it then prints.
- **The README's picture** (`docs/images/versions.png`, 2026-12-10) is Figure 1's two crops,
  stacked and labelled, screenshotted by the same browser at twice the CSS pixel size. It is drawn
  on its own (`--readme-image`), so Figure 1's PDF, whose bytes carry the time it was printed, is
  not printed again for it.

Every table and figure shows the main analysis alone (Eduardo, 2026-12-09): the paper does not
report the analysis as pre-registered, and its appendix tables (items-pre, survey-pre) went with
Appendix C. The time figure was dropped the same day; time per question is in the secondary table.

No table or figure carries a participant ID. The dot plots give a count for each value, so no two
files can be joined row by row. Like paper_numbers.py, it runs no test.

Usage:
    uv run python scripts/paper_figures.py                 # every table and figure
    uv run python scripts/paper_figures.py --no-browser    # all but Figure 1, which is kept
    uv run python scripts/paper_figures.py --versions-only # Figure 1 alone: no study data needed
    uv run python scripts/paper_figures.py --readme-image  # docs/images/versions.png alone
"""

from __future__ import annotations

import argparse
import html
import importlib.util
import json
import math
import re
import struct
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import pandas as pd  # noqa: E402

from analysis import coding  # noqa: E402
from analysis import report as study_report  # noqa: E402
from src import config, contrast  # noqa: E402
from src import layout as study_layout  # noqa: E402
from src import tasks as study_tasks  # noqa: E402

NUMBERS_SCRIPT = ROOT / "scripts" / "paper_numbers.py"
QUESTIONNAIRE = ROOT / "scripts" / "export_questionnaire.py"
OUT = ROOT / "paper"
CONDITIONS = ("static", "interactive")

# The colours (src/config.py): the palette's first two for the two versions, the chart's own ink,
# muted text, axis and gridline, and one grey made from the gridline's hue, darkened to a mark's
# floor, for a difference of zero: the neutral middle between the two versions' colours. Checked by
# check_palette() before anything is drawn.
WHITE = "#FFFFFF"
NEUTRAL_RATIO = 3.3  # a little over the 3:1 floor for marks
COLOURS = {
    "staticcolour": config.SERIES_COLORS[1],  # vermillion, 3.87:1
    "interactivecolour": config.SERIES_COLORS[0],  # blue, 5.19:1
    "neutralcolour": contrast.darken_to_ratio(config.GRIDLINE_COLOR, WHITE, NEUTRAL_RATIO),
    "inkcolour": config.TEXT_PRIMARY,
    "mutedcolour": config.TEXT_MUTED,
    "axiscolour": config.AXIS_COLOR,
    "gridcolour": config.GRIDLINE_COLOR,  # gridlines and Figure 1's frame; exempt as in the app
}

# Figure 1: one item, as participants saw it.
VERSIONS_FORM, VERSIONS_ITEM = "A", "T6"
VERSIONS = (("static", False), ("interactive", True))
# As wide as the screens the app was laid out for, and too tall for its compact mode (800 px).
PAGE_PX = (1440, 1100)
PX_TO_BP = 0.75  # a CSS pixel is 3/4 of a PDF point
MEDIA_BOX = re.compile(rb"/MediaBox\s*\[\s*0\s+0\s+([\d.]+)\s+([\d.]+)\s*\]")


class FiguresError(RuntimeError):
    """A table or figure cannot be written as it stands."""


def _load(name: str, path: Path) -> ModuleType:
    """A script as a module, once: the copy already loaded if it is this file."""
    loaded = sys.modules.get(name)
    if loaded is not None and Path(getattr(loaded, "__file__", "")).resolve() == path.resolve():
        return loaded
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module  # dataclasses look their module up here
    spec.loader.exec_module(module)
    return module


def header(what: str) -> str:
    return f"% GENERATED by scripts/paper_figures.py. Do not edit by hand.\n% {what}\n"


def latex_text(text: str) -> str:
    """Plain text, such as a survey statement, as LaTeX."""
    special = {
        "\\": r"\textbackslash{}",
        "&": r"\&",
        "%": r"\%",
        "$": r"\$",
        "#": r"\#",
        "_": r"\_",
        "{": r"\{",
        "}": r"\}",
        "~": r"\textasciitilde{}",
        "^": r"\textasciicircum{}",
    }
    escaped = "".join(special.get(char, char) for char in text)
    return re.sub(r'"([^"]*)"', r"``\1''", escaped)


def coordinate(x: float) -> str:
    """A number for pgfplots: no exponent, no trailing zeros."""
    if not math.isfinite(x):
        raise FiguresError(f"cannot draw {x}")
    text = f"{x:.4f}".rstrip("0").rstrip(".")
    return "0" if text in ("-0", "") else text


class Cite:
    """`\\stat{key}` for a key numbers.tex defines; any other key stops the build here, not in
    LaTeX."""

    def __init__(self, defined: dict[str, str]) -> None:
        self.defined = defined
        self.used: set[str] = set()

    def __call__(self, key: str) -> str:
        if key not in self.defined:
            raise FiguresError(f"paper/numbers.tex defines no {key}")
        self.used.add(key)
        return rf"\stat{{{key}}}"

    def value(self, key: str) -> str:
        self(key)
        return self.defined[key]


def check_palette() -> None:
    """The colours drawn, held to the app's floors (CLAUDE.md, Accessibility baseline)."""
    floors = {
        "staticcolour": contrast.GRAPHIC_MIN,
        "interactivecolour": contrast.GRAPHIC_MIN,
        "neutralcolour": contrast.GRAPHIC_MIN,
        "inkcolour": contrast.TEXT_MIN,
        "mutedcolour": contrast.TEXT_MIN,
        "axiscolour": contrast.TEXT_MIN,
    }
    for name, floor in floors.items():
        ratio = contrast.contrast_ratio(COLOURS[name], WHITE)
        if ratio < floor:
            raise FiguresError(f"{name} {COLOURS[name]} is {ratio:.2f}:1 on white, under {floor}")
    marks = ("staticcolour", "interactivecolour", "neutralcolour")
    for k, first in enumerate(marks):
        for second in marks[k + 1 :]:
            apart = contrast.cvd_distance(COLOURS[first], COLOURS[second])
            if apart < config.MIN_CVD_DISTANCE:
                raise FiguresError(f"{first} and {second} are {apart:.1f} apart in CIEDE2000")


# --- Tables ---------------------------------------------------------------------------------------
def _row(*cells: str) -> str:
    return " & ".join(cells) + r" \\"


def _estimate(cite: Cite, base: str, ratio: bool = False) -> tuple[str, str]:
    """An estimate and its interval, as two cells: left-aligned, the estimates' decimal points line
    up (each has a sign, or a times, and one digit before the point)."""
    times = r"$\times$" if ratio else ""
    return f"{times}{cite(f'{base}/est')}", cite(f"{base}/ci")


# The column heads over _estimate's two cells.
ESTIMATE_HEADS = ("Estimate", r"95\% CI")


def _test_labels(cite: Cite) -> dict[str, tuple[str, str]]:
    """Each main test's research question and outcome, in their own columns."""
    return {
        "accuracy": ("RQ1", "Accuracy (proportion correct)"),
        "depth": ("RQ2", "Reasoning depth (codes per justification)"),
        "paas": (
            "RQ3",
            rf"Mental effort (Paas, {cite('design/paasmin')}--{cite('design/paaspoints')})",
        ),
    }


SECONDARY = (
    "log_time",
    "accuracy_answered",
    "accuracy_no_heard",
    "t1_parts",
    "depth_with_t1",
    "cites_values",
    "compares_series",
)


def _secondary_labels(cite: Cite) -> dict[str, str]:
    return {
        "log_time": "Time per question (ratio, interactive to static)",
        "accuracy_answered": "Accuracy (proportion correct), answered questions only",
        "accuracy_no_heard": "Accuracy (proportion correct), without those who had heard details",
        "t1_parts": f"{_label('T1')} parts score (of {cite('design/t1parts')})",
        "depth_with_t1": f"Reasoning depth, with {_label('T1')}",
        "cites_values": "Justifications citing values (share)",
        "compares_series": "Justifications comparing countries (share)",
    }


def _outcomes(run: dict[str, dict], sig: ModuleType) -> list[str]:
    """The outcomes both analyses printed, in the run's order, each one a table here names."""
    names = [list(block["outcomes"]) for block in run.values()]
    if any(order != names[0] for order in names):
        raise FiguresError("the two analyses in significance.txt print different outcomes")
    printed = [o for o in names[0] if all(b["outcomes"][o] is not None for b in run.values())]
    unlabelled = [o for o in printed if o not in (*sig.CONFIRMATORY, *SECONDARY)]
    if unlabelled:
        raise FiguresError(f"significance.txt prints outcomes no table names: {unlabelled}")
    missing = [o for o in sig.CONFIRMATORY if o not in printed]
    if missing:
        raise FiguresError(f"significance.txt does not print the main tests {missing}")
    return printed


def tests_table(cite: Cite, run: dict[str, dict], sig: ModuleType, prefix: dict) -> str:
    """Table: the three main tests, main analysis."""
    labels = _test_labels(cite)
    _outcomes(run, sig)
    p = prefix["main"]
    lines = [
        header("The three main tests (Holm family), main analysis."),
        r"\begin{tabular}{@{}llrllrrrrr@{}}",
        r"\toprule",
        _row(
            "",
            "Outcome",
            "$n$",
            *ESTIMATE_HEADS,
            "$t$ (df)",
            "$p$",
            "Holm $p$",
            "Wilcoxon $p$",
            "$d_z$",
        ),
        r"\midrule",
    ]
    for outcome in sig.CONFIRMATORY:
        base = f"{p}/{outcome}"
        lines.append(
            _row(
                *labels[outcome],
                cite(f"{base}/n"),
                *_estimate(cite, base),
                f"{cite(f'{base}/t')} ({cite(f'{base}/df')})",
                cite(f"{base}/p"),
                cite(f"{base}/holm"),
                cite(f"{base}/wilcoxon"),
                cite(f"{base}/dz"),
            )
        )
        if outcome == "accuracy":
            # The same estimate in questions: a reading of the row above, not a test of its own.
            lines.append(
                _row(
                    "",
                    rf"\quad\tablenote{{in questions, of {cite('design/items')}}}",
                    "",
                    *_estimate(cite, f"{p}/accuracy/items"),
                    *[""] * 5,
                )
            )
    lines += [r"\bottomrule", r"\end{tabular}"]
    return "\n".join(lines) + "\n"


def secondary_table(cite: Cite, run: dict[str, dict], sig: ModuleType, prefix: dict) -> str:
    """Table: the secondary outcomes, main analysis. No Holm column: none of them is a test of a
    hypothesis, whatever its p."""
    labels = _secondary_labels(cite)
    secondary = [o for o in _outcomes(run, sig) if o not in sig.CONFIRMATORY]
    lines = [
        header("The secondary outcomes, main analysis: estimates, not tests of the hypotheses."),
        r"\begin{tabular}{@{}lrllr@{}}",
        r"\toprule",
        _row("Outcome", "$n$", *ESTIMATE_HEADS, "$p$"),
        r"\midrule",
    ]
    for outcome in secondary:
        base = f"{prefix['main']}/{outcome}"
        lines.append(
            _row(
                labels[outcome],
                cite(f"{base}/n"),
                *_estimate(cite, base, ratio=outcome.startswith("log_time")),
                cite(f"{base}/p"),
            )
        )
    lines += [r"\bottomrule", r"\end{tabular}"]
    return "\n".join(lines) + "\n"


EXCLUSION_SCOPE = {"accuracy": "Every outcome", "timing": "Time only", "report": "Time, re-run"}


def _exclusion_labels(cite: Cite) -> dict[str, str]:
    return {
        "incomplete_session": "Did not finish both halves",
        "too_fast": rf"Answered in under {cite('design/fastseconds')}~s",
        "invalid_timing": "No usable time from the browser",
        "top_one_percent": rf"Time above the {cite('design/trimpercentile')}th percentile",
        "degraded_session": "Logged through a database outage",
    }


def exclusions_table(cite: Cite, analyses: dict, prefix: dict) -> str:
    """Table: each exclusion rule, fixed before collection, in the order it runs, main analysis."""
    labels = _exclusion_labels(cite)
    rules = {name: [e.rule for e in analyses[name].exclusions] for name in prefix}
    order = rules["main"]
    if any(found != order for found in rules.values()):
        raise FiguresError("the two analyses ran different exclusion rules")
    unknown = [rule for rule in order if rule not in labels]
    if unknown:
        raise FiguresError(f"no label for the exclusion rules {unknown}")
    lines = [
        header("The exclusion rules, in the order they run, main analysis."),
        r"\begin{tabular}{@{}>{\raggedright\arraybackslash}p{0.5\linewidth}"
        r">{\raggedright\arraybackslash}p{0.24\linewidth}r@{}}",
        r"\toprule",
        _row("Rule", "Removes from", "Removed"),
        r"\midrule",
    ]
    for exclusion in analyses["main"].exclusions:
        if exclusion.kind not in EXCLUSION_SCOPE:
            raise FiguresError(f"{exclusion.rule} is of an unknown kind, {exclusion.kind}")
        cell = cite(f"{prefix['main']}/excl/{exclusion.rule}/rows")
        lines.append(_row(labels[exclusion.rule], EXCLUSION_SCOPE[exclusion.kind], cell))
    lines += [r"\bottomrule", r"\end{tabular}"]
    return "\n".join(lines) + "\n"


def _label(task_id: str) -> str:
    """An item as the paper names it: Q1-Q6 for the app's task ids T1-T6."""
    return "Q" + task_id.removeprefix("T")


def _items() -> list[tuple[str, str]]:
    """(task, chart) for T1-T6, which each form draws on the same chart type."""
    first, *others = (study_tasks.for_form(form) for form in sorted(study_tasks.FORMS))
    items = [(task.task_id, task.chart) for task in first]
    for other in others:
        if [(task.task_id, task.chart) for task in other] != items:
            raise FiguresError("the forms do not put each item on the same chart type")
    return items


def _same_n(cite: Cite, keys: list[str]) -> str:
    """One n when every key gives the same, else each, separated by a slash."""
    values = {cite.value(key) for key in keys}
    return cite(keys[0]) if len(values) == 1 else "/".join(cite(key) for key in keys)


def items_table(cite: Cite, p: str, what: str) -> str:
    """Table: accuracy and median time by question and version, one analysis."""
    versions = (r"\tablestatic", r"\tableinteractive")
    lines = [
        header(f"Accuracy and median time by question and version, {what}."),
        r"\begin{tabular}{@{}lrrrrr@{}}",
        r"\toprule",
        _row(
            "",
            "",
            r"\multicolumn{2}{c}{Correct (\%)}",
            r"\multicolumn{2}{c}{Median time (s)}",
        ),
        r"\cmidrule(lr){3-4} \cmidrule(l){5-6}",
        _row("Question", "$n$", *versions, *versions),
        r"\midrule",
    ]
    for task, chart in _items():
        base = f"{p}/item/{task}"
        lines.append(
            _row(
                # As Figure 3 names it: the chart type a quieter second word.
                rf"{_label(task)}~\tablenote{{{chart}}}",
                _same_n(cite, [f"{base}/{c}/n" for c in CONDITIONS]),
                *(cite(f"{base}/{c}/pct") for c in CONDITIONS),
                *(cite(f"{base}/{c}/seconds") for c in CONDITIONS),
            )
        )
    lines += [r"\bottomrule", r"\end{tabular}"]
    return "\n".join(lines) + "\n"


def survey_table(cite: Cite, p: str, what: str) -> str:
    """Table: the survey, a1-a9 after each version, b1-b4 after the interactive one, and the
    counts for c1 and c2. Statements as participants read them (src/tasks.py)."""
    scale = f"{cite('design/likertmin')}--{cite('design/likertpoints')}"
    lines = [
        header(f"The survey, {what}: mean (SD) of each statement, and c1 and c2's counts."),
        r"\begin{tabular}{@{}lp{0.52\textwidth}rll@{}}",
        r"\toprule",
        _row("", "Statement", "$n$", r"\tablestatic", r"\tableinteractive"),
        r"\midrule",
        rf"\multicolumn{{5}}{{@{{}}l}}{{\emph{{After each version: agreement, {scale}}}}} \\",
    ]

    def rated(item: str, statement: str, conditions: tuple[str, ...]) -> str:
        base = f"{p}/survey/{item}"
        cells = []
        for condition in CONDITIONS:
            if condition in conditions:
                key = f"{base}/{condition}"
                # The mean in ink, its SD muted beside it, so the column reads as its means.
                cells.append(rf"{cite(f'{key}/mean')} \tablenote{{({cite(f'{key}/sd')})}}")
            else:
                cells.append(r"\tablenote{--}")  # not asked after this version
        n = _same_n(cite, [f"{base}/{c}/n" for c in conditions])
        return _row(item, latex_text(statement), n, *cells)

    for item, statement in study_tasks.LIKERT_ITEMS.items():
        lines.append(rated(item, statement, CONDITIONS))
    lines += [
        r"\addlinespace",
        rf"\multicolumn{{5}}{{@{{}}l}}{{\emph{{After the interactive version only, {scale}}}}} \\",
    ]
    for item, statement in study_tasks.CONTROLS_ITEMS.items():
        lines.append(rated(item, statement, ("interactive",)))
    lines += [
        r"\addlinespace",
        r"\multicolumn{5}{@{}l}{\emph{After the second version: participants choosing each answer}}"
        r" \\",
    ]
    answers = ("controls", "nocontrols", "nodifference", "skipped")
    names = (*study_tasks.COMPARISON_OPTIONS, "Skipped")
    for item, question in study_tasks.COMPARISON_CHOICES.items():
        # Each answer a muted label and its count, a quad apart.
        counts = r" \quad ".join(
            rf"\tablenote{{{latex_text(name.removeprefix('The charts ')).capitalize()}}}~"
            + cite(f"{p}/{item}/{a}")
            for name, a in zip(names, answers, strict=True)
        )
        lines.append(rf"{item} & {latex_text(question)} & & \multicolumn{{2}}{{l}}{{}} \\")
        lines.append(rf" & \multicolumn{{4}}{{l}}{{\quad {counts}}} \\")
    lines += [r"\bottomrule", r"\end{tabular}"]
    return "\n".join(lines) + "\n"


# --- Figures 2 to 4 -------------------------------------------------------------------------------
@dataclass(frozen=True)
class Estimate:
    """One row under a dot plot: an estimate and its 95% CI."""

    label: str
    est: float
    ci95: tuple[float, float]


def style_tex() -> str:
    colours = "\n".join(
        rf"\definecolor{{{name}}}{{HTML}}{{{value.lstrip('#').upper()}}}"
        for name, value in COLOURS.items()
    )
    return (
        header(
            "The figures' and tables' colours (src/config.py), the figures' shared pgfplots style,"
            " and the tables' rules, muted text and version keys."
        )
        + colours
        + r"""
\pgfplotsset{
  % The axis itself is the column's width: a figure with labels left of its axis narrows it.
  % Axes and gridlines thin and quiet, so the marks carry the figure; ticks point out, off the data.
  paper/.style={
    scale only axis,
    width=\linewidth,
    tick label style={font=\footnotesize, color=inkcolour},
    label style={font=\footnotesize, color=inkcolour},
    legend style={font=\footnotesize, text=inkcolour, draw=none, fill=none},
    axis line style={axiscolour, line width=0.4pt},
    tick style={axiscolour, line width=0.4pt},
    tick align=outside,
    major tick length=2pt,
    grid style={gridcolour, line width=0.3pt},
    axis x line*=bottom,
    axis y line*=left,
    y axis line style={draw=none},
    ytick style={draw=none},
    clip=false,
  },
  % A dot plot: no y axis; each estimate row beneath the dots carries its own label.
  paper dots/.style={
    paper,
    ytick=\empty,
  },
  % An estimate: a white dot on its interval.
  paper estimate/.style={
    only marks, mark=*, mark size=2.4pt, inkcolour,
    mark options={fill=white, line width=0.8pt},
  },
}
\tikzset{
  % The words at each end of a difference axis, saying which version that side favours.
  paper side/.style={font=\scriptsize, text=mutedcolour, inner sep=0pt},
  % The words beside an estimate row, and the estimate's 95% interval.
  paper estimate label/.style={font=\scriptsize, text=mutedcolour, inner sep=0pt},
  paper interval/.style={inkcolour, line width=0.8pt},
}
% The tables. Their bodies type no number, so every size is here. Rules a little lighter than
% booktabs' own, as the figures' axes are; what qualifies a cell (a chart type, an SD, a label
% before a count, a cell that does not apply) in the muted ink; and each version's key as Figure 3
% draws it, a circle for static and a square for interactive, of about the same area.
\setlength{\heavyrulewidth}{0.6pt}
\setlength{\lightrulewidth}{0.4pt}
\setlength{\cmidrulewidth}{0.4pt}
\newcommand{\tablenote}[1]{\textcolor{mutedcolour}{#1}}
\newcommand{\statickey}{\tikz[baseline=-0.6ex]\fill[staticcolour] (0,0) circle (1.9pt);}
\newcommand{\interactivekey}{%
  \tikz[baseline=-0.6ex]\fill[interactivecolour] (-1.7pt,-1.7pt) rectangle (1.7pt,1.7pt);}
\newcommand{\tablestatic}{\statickey~Static}
\newcommand{\tableinteractive}{\interactivekey~Interactive}
"""
    )


# Estimate rows, in points: their spacing and the whiskers' half-height. Each row's label sits on
# its own line at the axis's left edge, short enough to end before any interval this study has.
ROW_GAP_PT = 12.0
WHISKER_PT = 2.0
ROW_LABEL = "Estimate"
DOT_PT = 1.75  # a participant's dot's radius: a stack's dots, 4.5 pt apart, stay a hair apart
# The words at each end sit inside the plot's top corners, in a band this tall, above the stacks on
# their side of zero (the plot grows when a stack would reach them). Each is shorter than half the
# axis, so the stack at zero is never under one.
SIDE_BAND_PT = 10.0


@dataclass(frozen=True)
class Sides:
    """What each side of zero means on an interactive-minus-static axis, (below zero, above zero):
    the words at that end and the colour of its dots, the colour of the version that side favours,
    so the words and the dots name the same version. A dot at zero is neutral."""

    words: tuple[str, str]
    colours: tuple[str, str]


ACCURACY_SIDES = Sides(
    ("Better with static", "Better with interactive"), ("staticcolour", "interactivecolour")
)
# More effort with interactive is less with static: above zero favours static.
EFFORT_SIDES = Sides(
    ("Less effort with interactive", "Less effort with static"),
    ("interactivecolour", "staticcolour"),
)
SIDE_CLASSES = ("below", "zero", "above")


def _side(value: int) -> str:
    return SIDE_CLASSES[(value > 0) - (value < 0) + 1]


def _signed(tick: int) -> str:
    """A tick on a difference axis, its sign shown: +1, 0, -1."""
    return f"${'+' if tick > 0 else ''}{tick}$"


def _rows(count: int, unit_pt: float) -> list[float]:
    """Each estimate row's y, in axis units: a gap apart, below the dots (which start at 1)."""
    return [-(k + 1) * ROW_GAP_PT / unit_pt for k in range(count)]


def _bottom(rows: list[float], unit_pt: float) -> float:
    return rows[-1] - (WHISKER_PT + 3) / unit_pt if rows else 0.2


def stacked(values: pd.Series, what: str) -> dict[int, int]:
    """Whole-number values (a difference in items or in scale points) counted per value."""
    rounded = values.round()
    if ((values - rounded).abs() > 1e-6).any():
        raise FiguresError(f"{what}: a difference that is not a whole number")
    return {int(v): int(n) for v, n in rounded.value_counts().sort_index().items()}


def _ci(row: dict) -> tuple[float, float]:
    return float(row["low"]), float(row["high"])


def dot_plot(
    counts: dict[int, int],
    estimates: list[Estimate],
    xlabel: str,
    sides: Sides,
    unit_pt: float = 4.5,
    reach: float = 0,
    words: bool = True,
) -> str:
    """Stacked dots, one per participant, each coloured by the version its side of zero favours,
    and under them each estimate's 95% interval, the estimate a white dot. `reach`: draw at least
    this far either side of zero (to line up plots drawn together). `words`: say in the plot's top
    corners what each side means (once, for plots drawn together)."""
    reach = max([abs(v) for v in counts] + [abs(x) for e in estimates for x in e.ci95] + [1, reach])
    xmax = math.ceil(reach) + 0.5
    top = max(counts.values()) + 0.8
    if words:
        beside = max([n for v, n in counts.items() if v != 0] + [0])
        top = max(top, beside + 0.8 + SIDE_BAND_PT / unit_pt)
    rows = _rows(len(estimates), unit_pt)
    bottom = _bottom(rows, unit_pt)
    ticks = range(-math.floor(xmax), math.floor(xmax) + 1)
    lines = [
        r"\begin{tikzpicture}",
        r"\begin{axis}[",
        r"  paper dots,",
        f"  y={coordinate(unit_pt)}pt,",
        f"  xmin={coordinate(-xmax)}, xmax={coordinate(xmax)},",
        f"  ymin={coordinate(bottom)}, ymax={coordinate(top)},",
        f"  xtick={{{','.join(str(t) for t in ticks)}}},",
        f"  xticklabels={{{','.join(_signed(t) for t in ticks)}}},",
        f"  xlabel={{{xlabel}}},",
        "]",
    ]
    # No difference: a dashed rule from the top of the stacks through the estimate rows, under both.
    lines.append(
        r"\draw[axiscolour, line width=0.4pt, dash pattern=on 1.5pt off 1.5pt]"
        rf" (axis cs:0,{coordinate(bottom)}) -- (axis cs:0,{coordinate(top)});"
    )
    below, above = sides.colours
    classes = dict(zip(SIDE_CLASSES, (below, "neutralcolour", above), strict=True))
    styles = ", ".join(f"{name}={{{colour}}}" for name, colour in classes.items())
    dots = " ".join(
        f"({value},{k}) [{_side(value)}]" for value, n in counts.items() for k in range(1, n + 1)
    )
    lines.append(
        rf"\addplot[scatter, only marks, mark=*, mark size={coordinate(DOT_PT)}pt,"
        rf" scatter src=explicit symbolic, scatter/classes={{{styles}}}]"
        " coordinates {" + dots + "};"
    )
    if words:
        left, right = sides.words
        lines.append(
            rf"\node[paper side, anchor=north west] at (rel axis cs:0,1) {{$\leftarrow$ {left}}};"
        )
        lines.append(
            rf"\node[paper side, anchor=north east] at (rel axis cs:1,1) {{{right} $\rightarrow$}};"
        )
    lines += _estimate_rows(estimates, rows, unit_pt, -xmax)
    lines += [r"\end{axis}", r"\end{tikzpicture}"]
    return "\n".join(lines) + "\n"


def _estimate_rows(
    estimates: list[Estimate], rows: list[float], unit_pt: float, left: float
) -> list[str]:
    """Each estimate's row, its label on the same line at the axis's left edge."""
    lines = []
    whisker = WHISKER_PT / unit_pt
    for e, y in zip(estimates, rows, strict=True):
        low, high = (coordinate(x) for x in e.ci95)
        at = coordinate(y)
        lines.append(
            r"\node[paper estimate label, anchor=west]"
            rf" at (axis cs:{coordinate(left)},{at}) {{{e.label}}};"
        )
        lines.append(rf"\draw[paper interval] (axis cs:{low},{at}) -- (axis cs:{high},{at});")
        for x in (low, high):
            lines.append(
                rf"\draw[paper interval] (axis cs:{x},{coordinate(y - whisker)})"
                rf" -- (axis cs:{x},{coordinate(y + whisker)});"
            )
        lines.append(r"\addplot[paper estimate] coordinates {(" + coordinate(e.est) + f",{at})}};")
    return lines


def _row_label(n: str) -> str:
    return f"{ROW_LABEL} ($n={n}$)"


def accuracy_figure(outputs: dict, run: dict[str, dict], sig: ModuleType) -> str:
    """Figure: each participant's accuracy difference in items, with the estimate and its 95% CI
    (main analysis)."""
    items = sig.ITEMS_PER_CONDITION
    diffs = outputs["differences_by_participant.csv"]
    mine = diffs[(diffs["analysis"] == "main") & (diffs["outcome"] == "accuracy")]
    counts = stacked(mine["d"].astype(float) * items, "accuracy")
    block = run["main"]
    estimates = [
        Estimate(
            _row_label(block["outcomes"]["accuracy"]["n"]),
            float(block["lines"]["items"]["est"]),
            _ci(block["lines"]["items"]),
        )
    ]
    return header(
        "Each participant's accuracy difference in questions (main analysis), as a count per value;"
        " the estimate with its 95% CI."
    ) + dot_plot(
        counts,
        estimates,
        f"Questions correct, interactive minus static (of {items})",
        ACCURACY_SIDES,
    )


def effort_figure(outputs: dict, run: dict[str, dict]) -> str:
    """Figure: each participant's change in Paas and in a7 (main analysis), Paas with the estimate
    and its 95% CI. a7 is descriptive, so it has no interval."""
    pairs = outputs["paas_a7_pairs.csv"]
    mine = pairs[pairs["analysis"] == "main"]
    wide = mine.pivot(index="participant_id", columns="condition", values=["paas", "a7"])
    changes = {
        measure: (wide[measure]["interactive"] - wide[measure]["static"]).dropna()
        for measure in ("paas", "a7")
    }
    reach = max(float(change.abs().max()) for change in changes.values())
    paas = run["main"]["outcomes"]["paas"]
    plots = []
    for measure, title in (("paas", "Paas mental effort"), ("a7", "a7 agreement")):
        counts = stacked(changes[measure], measure)
        estimates = (
            [Estimate(_row_label(paas["n"]), float(paas["effect"]), _ci(paas))]
            if measure == "paas"
            else []
        )
        plots.append(
            dot_plot(
                counts,
                estimates,
                f"{title}: interactive minus static (points)",
                EFFORT_SIDES,
                reach=reach,
                words=measure == "paas",  # said once, above the first; the second means the same
            )
        )
    return (
        header(
            "Each participant's change in Paas and in a7 (main analysis), as a count per value;"
            " Paas with the estimate and its 95% CI. a7 is descriptive: no interval."
        )
        + plots[0]
        + "\n\\medskip\n\n"
        + plots[1]
    )


# Figure 3's rows: two results closer than this (percentage points) would overlap, so they are
# drawn a little above and below their row, unjoined, instead of side by side on it.
OVERLAP_POINTS = 3.0
DODGE_ROWS = 0.17


def dodges(static: float, interactive: float) -> dict[str, float]:
    """Each version's offset from its row: none, unless the two marks would overlap."""
    if abs(static - interactive) >= OVERLAP_POINTS:
        return {"static": 0.0, "interactive": 0.0}
    return {"static": DODGE_ROWS, "interactive": -DODGE_ROWS}


def items_figure(analysis) -> str:
    """Figure: accuracy by item and version (main analysis), T1 at the top. Each row's two results
    are joined by a bar, so the change reads as its length; two results too close to tell apart
    side by side are drawn a little apart, above and below the row."""
    by_item = study_report.by_item(analysis.tasks)
    correct = {
        (task, condition): float(row["correct"]) * 100
        for (task, _chart, _kind, condition), row in by_item.iterrows()
    }
    items = _items()
    styles = {
        "static": "mark=*, mark size=2.4pt, staticcolour",
        "interactive": "mark=square*, mark size=2.1pt, interactivecolour",
    }
    # T1 at the top: item k sits at y = len - k + 1. The chart type is a quieter second word.
    labels = ",".join(
        rf"{{{_label(task)}~\textcolor{{mutedcolour}}{{{chart}}}}}"
        for task, chart in reversed(items)
    )
    lines = [
        header("Accuracy by question and version (main analysis)."),
        r"\begin{tikzpicture}",
        r"\begin{axis}[",
        r"  paper,",
        r"  width=\linewidth-60pt,",
        r"  y=13pt,",
        r"  xmin=0, xmax=100, xtick={0,20,...,100},",
        f"  ymin=0.4, ymax={len(items) + 0.6},",
        f"  ytick={{1,...,{len(items)}}},",
        f"  yticklabels={{{labels}}},",
        r"  xmajorgrids,",
        r"  xlabel={Correct (\%)},",
        r"  legend style={at={(0.5,1.02)}, anchor=south,"
        r" /tikz/every even column/.append style={column sep=10pt}}, legend columns=2,",
        "]",
    ]
    rows = []
    for k, (task, _chart) in enumerate(items, start=1):
        y = len(items) - k + 1
        values = {condition: correct[(task, condition)] for condition in CONDITIONS}
        rows.append((y, values, dodges(values["static"], values["interactive"])))
    # The bars first, under the marks.
    for y, values, offset in rows:
        if any(offset.values()):
            continue
        ends = " -- ".join(f"(axis cs:{coordinate(values[c])},{y})" for c in CONDITIONS)
        lines.append(rf"\draw[gridcolour, line width=1.6pt] {ends};")
    for condition in CONDITIONS:
        points = " ".join(
            f"({coordinate(values[condition])},{coordinate(y + offset[condition])})"
            for y, values, offset in rows
        )
        lines.append(
            rf"\addplot[only marks, {styles[condition]},"
            rf" mark options={{draw=white, line width=0.4pt}}] coordinates {{{points}}};"
        )
        lines.append(rf"\addlegendentry{{{condition.capitalize()}}}")
    lines += [r"\end{axis}", r"\end{tikzpicture}"]
    return "\n".join(lines) + "\n"


# --- Figure 1: one item in both versions ---------------------------------------------------------
def versions_html(questionnaire: ModuleType) -> str:
    """A-T6's task screen in each version, one per page, drawn by the questionnaire's renderer from
    the app's own screen code. When Plotly has drawn both charts, a script writes where each card
    and its chart column sit on the body's `data-crops`."""
    from plotly.offline import get_plotlyjs

    items = study_tasks.for_form(VERSIONS_FORM)
    index, task = next((i, t) for i, t in enumerate(items, 1) if t.task_id == VERSIONS_ITEM)
    renderer = questionnaire.Renderer()
    sections = "".join(
        f'<section data-version="{version}"><div class="screen">'
        + renderer.render(
            study_layout.task_screen(task, interactive, index=index, total=len(items))
        )
        + "</div></section>"
        for version, interactive in VERSIONS
    )
    app_css = "\n".join(sheet.read_text(encoding="utf-8") for sheet in questionnaire.STYLESHEETS)
    width, height = PAGE_PX
    page = (
        f"@page {{ size: {width}px {height}px; margin: 0; }}\n"
        f".screen {{ zoom: 1; width: {width}px; border: none; border-radius: 0; }}\n"
        "section:first-of-type { break-before: auto; }\n"
    )
    payload = json.dumps(renderer.figures).replace("</", "<\\/")
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<title>Figure 1</title>
<style>{app_css}</style>
<style>{questionnaire.STYLE}</style>
<style>{page}</style>
</head><body>
{sections}
<script>{get_plotlyjs()}</script>
<script type="application/json" id="figures">{payload}</script>
<script>
var figures = JSON.parse(document.getElementById("figures").textContent);
var drawn = [];
document.querySelectorAll(".chart").forEach(function (div) {{
  var figure = JSON.parse(figures[Number(div.dataset.figure)]);
  drawn.push(Plotly.newPlot(div, figure.data, figure.layout, {{staticPlot: true}}));
}});
Promise.all(drawn).then(function () {{
  var crops = [];
  document.querySelectorAll("section").forEach(function (section) {{
    var base = section.getBoundingClientRect();
    var card = section.querySelector(".ui-card--task").getBoundingClientRect();
    var column = section.querySelector(".ui-main").getBoundingClientRect();
    crops.push({{version: section.dataset.version, x: card.left - base.left,
                 y: card.top - base.top, w: column.right - card.left,
                 h: card.bottom - card.top, section: base.height}});
  }});
  document.body.setAttribute("data-crops", JSON.stringify(crops));
}});
</script>
</body></html>
"""


def _browse(browser: str, arguments: list[str]) -> bytes:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as profile:
        done = subprocess.run(
            [
                browser,
                "--headless=new",
                "--disable-gpu",
                f"--user-data-dir={profile}",
                "--virtual-time-budget=30000",
                *arguments,
            ],
            check=True,
            capture_output=True,
            timeout=180,
        )
    return done.stdout


def read_crops(dom: str) -> list[dict]:
    """The crops the page's script wrote, from Chrome's dump of the drawn page."""
    found = re.search(r'data-crops="([^"]*)"', dom)
    if found is None:
        raise FiguresError("the page did not measure its cards: did Plotly draw?")
    crops = json.loads(html.unescape(found[1]))
    if [c["version"] for c in crops] != [version for version, _ in VERSIONS]:
        raise FiguresError(f"measured {len(crops)} screens, not one per version")
    for crop in crops:
        if crop["section"] > PAGE_PX[1] or min(crop["w"], crop["h"]) <= 0:
            raise FiguresError(f"the {crop['version']} screen does not fit one page")
    return crops


def page_boxes(pdf: bytes) -> list[tuple[float, float]]:
    return [(float(w), float(h)) for w, h in MEDIA_BOX.findall(pdf)]


def trims(crop: dict, page: tuple[float, float]) -> tuple[float, float, float, float]:
    """graphicx's trim (left, bottom, right, top) in PDF points, keeping only `crop` (CSS px)."""
    width, height = page
    left, top = crop["x"] * PX_TO_BP, crop["y"] * PX_TO_BP
    right = width - (crop["x"] + crop["w"]) * PX_TO_BP
    bottom = height - (crop["y"] + crop["h"]) * PX_TO_BP
    if min(left, top, right, bottom) < 0:
        raise FiguresError(f"the {crop['version']} card runs off its page")
    return tuple(round(x, 2) for x in (left, bottom, right, top))


def versions_tex(crops: list[dict], pages: list[tuple[float, float]]) -> str:
    lines = [
        header(
            f"Figure 1: item {VERSIONS_FORM}-{VERSIONS_ITEM} in both versions, cropped to the"
            " chart's card (figures/versions.pdf, printed by headless Chrome from the app's"
            " screen code)."
        ),
        r"\setlength{\fboxsep}{0pt}%",
    ]
    for number, (crop, page) in enumerate(zip(crops, pages, strict=True), start=1):
        trim = " ".join(f"{x:g}bp" for x in trims(crop, page))
        lines += [
            rf"{{\footnotesize\textbf{{{crop['version'].capitalize()}}}}}\\[2pt]",
            rf"\fcolorbox{{gridcolour}}{{white}}{{\includegraphics[page={number}, trim={trim},"
            r" clip, width=\dimexpr\linewidth-2\fboxrule\relax]{figures/versions.pdf}}"
            + (r"\\[6pt]" if number < len(crops) else ""),
        ]
    return "\n".join(lines) + "\n"


def draw_versions(browser: str, out: Path, questionnaire: ModuleType) -> dict[str, str]:
    """Figure 1: prints figures/versions.pdf and returns figures/versions.tex's text."""
    figures_dir = out / "figures"
    figures_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as work:
        page = Path(work) / "versions.html"
        page.write_text(versions_html(questionnaire), encoding="utf-8")
        width, height = PAGE_PX
        dom = _browse(browser, [f"--window-size={width},{height}", "--dump-dom", page.as_uri()])
        crops = read_crops(dom.decode("utf-8", errors="replace"))
        pdf = figures_dir / "versions.pdf"
        questionnaire.print_pdf(browser, page, pdf)
    pages = page_boxes(pdf.read_bytes())
    if len(pages) != len(VERSIONS):
        raise FiguresError(f"{pdf} has {len(pages)} pages, not one per version")
    for found in pages:
        if abs(found[0] - width * PX_TO_BP) > 1:
            raise FiguresError(f"{pdf} printed {found[0]} points wide, not {width * PX_TO_BP}")
    return {"figures/versions.tex": versions_tex(crops, pages)}


# --- The README's picture: Figure 1's two crops, stacked ------------------------------------------
README_IMAGE = ROOT / "docs" / "images" / "versions.png"
README_SCALE = 2  # device pixels per CSS pixel, so the text stays sharp on high-density screens
README_MARGIN, README_LABEL, README_GAP = 16, 30, 24  # CSS px: the edge, a label's line, between
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


def readme_layout(crops: list[dict]) -> tuple[list[tuple[int, int]], tuple[int, int]]:
    """Where each crop's top-left corner lands on the picture, and the picture's size (CSS px).
    The crops stack in Figure 1's order, each under its version's label."""
    corners, top = [], README_MARGIN
    for crop in crops:
        corners.append((README_MARGIN, top + README_LABEL))
        top += README_LABEL + math.ceil(crop["h"]) + README_GAP
    width = max(math.ceil(crop["w"]) for crop in crops) + 2 * README_MARGIN
    return corners, (width, top - README_GAP + README_MARGIN)


def readme_html(page: str, crops: list[dict]) -> tuple[str, tuple[int, int]]:
    """Figure 1's page with each version clipped to the crop the paper shows, framed as the paper
    frames it, and moved under its label. Returns the page and the window it fills exactly."""
    corners, size = readme_layout(crops)
    rules = [
        "html, body { margin: 0; background: #FFFFFF; overflow: hidden; }",
        f"section {{ position: absolute; width: {PAGE_PX[0]}px; }}",
        ".readme-label { position: absolute; font: 700 18px " + config.FONT_FAMILY + ";"
        f" color: {config.TEXT_PRIMARY}; }}",
        f".readme-frame {{ position: absolute; box-sizing: border-box;"
        f" border: 1px solid {config.GRIDLINE_COLOR}; z-index: 1; }}",
    ]
    labels = []
    for crop, (left, top) in zip(crops, corners, strict=True):
        x, y, w, h = crop["x"], crop["y"], math.ceil(crop["w"]), math.ceil(crop["h"])
        right, bottom = PAGE_PX[0] - x - w, crop["section"] - y - h
        rules.append(
            f'section[data-version="{crop["version"]}"] {{ left: {left - x}px; top: {top - y}px;'
            f" clip-path: inset({y}px {right}px {bottom}px {x}px); }}"
        )
        labels += [
            f'<div class="readme-label" style="left: {left}px; top: {top - README_LABEL}px;">'
            f"{crop['version'].capitalize()}</div>",
            f'<div class="readme-frame" style="left: {left}px; top: {top}px;'
            f' width: {w}px; height: {h}px;"></div>',
        ]
    head = "<style>\n" + "\n".join(rules) + "\n</style>\n</head><body>\n" + "\n".join(labels)
    if page.count("</head><body>") < 1:
        raise FiguresError("Figure 1's page has no </head><body> to add the README's crops to")
    return page.replace("</head><body>", head, 1), size


def png_size(data: bytes) -> tuple[int, int]:
    """A PNG's width and height in pixels, from its header."""
    if data[:8] != PNG_SIGNATURE or data[12:16] != b"IHDR":
        raise FiguresError("the browser's screenshot is not a PNG")
    return struct.unpack(">II", data[16:24])


def draw_readme_image(browser: str, target: Path, questionnaire: ModuleType) -> None:
    """The README's picture: Figure 1's two crops, stacked and labelled, as a PNG. Measures the
    cards as draw_versions does, then screenshots a page that shows only them. Figure 1's PDF is
    not printed again, so its bytes, and the paper's, stay as they are."""
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as work:
        base = versions_html(questionnaire)
        page = Path(work) / "versions.html"
        page.write_text(base, encoding="utf-8")
        width, height = PAGE_PX
        dom = _browse(browser, [f"--window-size={width},{height}", "--dump-dom", page.as_uri()])
        crops = read_crops(dom.decode("utf-8", errors="replace"))
        markup, (w, h) = readme_html(base, crops)
        stacked_page = Path(work) / "readme.html"
        stacked_page.write_text(markup, encoding="utf-8")
        shot = Path(work) / "versions.png"
        _browse(
            browser,
            [
                f"--window-size={w},{h}",
                f"--force-device-scale-factor={README_SCALE}",
                "--hide-scrollbars",
                f"--screenshot={shot}",
                stacked_page.as_uri(),
            ],
        )
        if not shot.exists():
            raise FiguresError(f"{browser} did not write the screenshot")
        data = shot.read_bytes()
    if png_size(data) != (w * README_SCALE, h * README_SCALE):
        raise FiguresError(f"the screenshot is {png_size(data)}, not {w}x{h} at {README_SCALE}x")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)


# --- Assembling and writing -----------------------------------------------------------------------
def build(inputs, sig: ModuleType, pdesc: ModuleType, pnum: ModuleType, numbers_tex: str) -> dict:
    """Every table and Figures 2 to 4, as {path under paper/: text}, once every check passes."""
    check_palette()
    analyses = pdesc.build_analyses(inputs, sig)
    outputs = pdesc.build(inputs, sig)
    numbers = pnum.build_numbers(inputs, sig, pdesc, outputs=outputs, analyses=analyses)
    if pnum.render(numbers) != numbers_tex:
        raise FiguresError(
            "paper/numbers.tex is not what scripts/paper_numbers.py writes from these files: "
            "run it first"
        )
    cite, run, prefix = Cite(numbers.values), inputs.significance, pnum.PREFIX
    main = prefix["main"]
    return {
        "tables/tests.tex": tests_table(cite, run, sig, prefix),
        "tables/secondary.tex": secondary_table(cite, run, sig, prefix),
        "tables/exclusions.tex": exclusions_table(cite, analyses, prefix),
        "tables/items.tex": items_table(cite, main, "main analysis"),
        "tables/survey.tex": survey_table(cite, main, "main analysis"),
        "figures/style.tex": style_tex(),
        "figures/accuracy.tex": accuracy_figure(outputs, run, sig),
        "figures/effort.tex": effort_figure(outputs, run),
        "figures/items.tex": items_figure(analyses["main"]),
    }


def write(files: dict[str, str], out: Path) -> None:
    for relative, text in files.items():
        path = out / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")
        print(f"Wrote {path}")


def main(argv: list[str] | None = None) -> int:
    pnum = _load("paper_numbers", NUMBERS_SCRIPT)
    pdesc = pnum.load_descriptives()
    parser = argparse.ArgumentParser(description="Write paper/tables/ and paper/figures/.")
    parser.add_argument("--derived", type=Path, default=pdesc.DERIVED)
    parser.add_argument("--coding", type=Path, default=pdesc.CODING)
    parser.add_argument("--significance", type=Path, help="default: DERIVED/significance.txt")
    parser.add_argument("--rules", type=Path, default=pdesc.GRADING_RULES)
    parser.add_argument("--numbers", type=Path, default=OUT / "numbers.tex")
    parser.add_argument("--out", type=Path, default=OUT, help="the paper's folder")
    parser.add_argument("--browser", help="path to Chrome, Chromium or Edge, for Figure 1")
    parser.add_argument("--no-browser", action="store_true", help="keep Figure 1 as it is")
    parser.add_argument("--versions-only", action="store_true", help="Figure 1 alone; no data")
    parser.add_argument(
        "--about", type=Path, help="the release's About-you counts, used without participants.csv"
    )
    parser.add_argument(
        "--readme-image",
        nargs="?",
        const=README_IMAGE,
        type=Path,
        help=f"the README's picture alone (default {README_IMAGE.relative_to(ROOT).as_posix()});"
        " no data, and Figure 1 untouched",
    )
    args = parser.parse_args(argv)

    if args.readme_image is not None:
        if args.no_browser:
            parser.error("--readme-image needs the browser")
        questionnaire = _load("export_questionnaire", QUESTIONNAIRE)
        browser = questionnaire.find_browser(args.browser)
        if browser is None:
            print("No Chrome or Edge for the README's picture: pass --browser.", file=sys.stderr)
            return 1
        try:
            draw_readme_image(browser, args.readme_image, questionnaire)
        except (subprocess.SubprocessError, OSError, RuntimeError) as exc:
            print(f"The README's picture failed: {exc}", file=sys.stderr)
            return 1
        print(f"Wrote {args.readme_image}")
        return 0

    if not args.versions_only:
        sig = pdesc.load_notebook()
        try:
            if not args.numbers.exists():
                raise FiguresError(f"{args.numbers} is missing: run scripts/paper_numbers.py")
            inputs = pdesc.load_inputs(
                args.derived,
                args.coding,
                args.significance or args.derived / "significance.txt",
                args.rules,
                sig.LABELS,
                args.about,
            )
            files = build(inputs, sig, pdesc, pnum, args.numbers.read_text(encoding="utf-8"))
        except (
            pdesc.PaperError,
            sig.PlanError,
            coding.CodingError,
            pnum.NumbersError,
            FiguresError,
        ) as exc:
            print(f"Refusing to write: {exc}", file=sys.stderr)
            return 1
        write(files, args.out)
    if args.no_browser:
        return 0

    questionnaire = _load("export_questionnaire", QUESTIONNAIRE)
    browser = questionnaire.find_browser(args.browser)
    if browser is None:
        print("No Chrome or Edge for Figure 1: pass --browser, or --no-browser.", file=sys.stderr)
        return 1
    try:
        write(draw_versions(browser, args.out, questionnaire), args.out)
    except (subprocess.SubprocessError, OSError, RuntimeError) as exc:
        print(f"Figure 1 failed: {exc}", file=sys.stderr)
        return 1
    print(f"Wrote {args.out / 'figures' / 'versions.pdf'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
