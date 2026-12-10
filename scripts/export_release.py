"""The de-identified public release, `data/release/`, built from the private study data.

The consent form promises: "De-identified data will be shared in a public repository on GitHub.
No information that could identify you will be included in any public release." This script is how
the release keeps that promise. It is the only thing that writes `data/release/`; never edit the
folder by hand.

Three steps, each re-runnable:

    review  Scan every free-text answer the release could carry (T1's descriptions, the
            justifications, c3) for possible identifiers and write the review sheet,
            data/study_logs/release_review.csv. It holds the raw text, so it is gitignored. A
            re-run keeps every flag and decision already in it for an answer whose text has not
            changed, and never unflags one.
    build   Write data/release/ from the events, the scored frames, the coding sheets and the
            review sheet. A flagged answer is withheld until its `decision` says keep or redact.
            Refuses to write anything if the release would carry a date, a time, an email, a
            phone number, an About-you answer tied to a person, E2/E3 text, "Other" text, or an
            answer withheld by review.
    check   Compare data/release/ with the private data: re-score the released events and match
            the released frames; match those with the private ones in every cell but the text;
            match every file notebooks/significance.py reads. Read-only.

What is released, and how, is in the README this writes (`readme()`). In short:

- events.csv: every study event but `consent` (it carries the consent time) and `demographics`
  (About you, tied to an ID), and nothing from the unscored practice item. No absolute time:
  `server_ts`, the database row id and the event uid are dropped; `event_index` keeps each
  participant's order.
- derived/tasks.csv and conditions.csv, re-scored from that events.csv here, as
  scripts/score_study.py scores; derived/significance.txt, the confirmatory run, as written.
- coding/: the verdicts, codes and keys as they are; the draft and reviewed sheets with their text
  replaced by the released text and Claude's drafting notes dropped.
- about_you_counts.csv: About you as counts with no ID (docs/study-design.md section 6.2).

The events come from the database (`DATABASE_URL`, e.g. `uv run --env-file .env.local`), or from
a CSV written by scripts/export_logs.py with `--events`.

Usage:
    uv run python scripts/export_release.py review
    uv run --env-file .env.local python scripts/export_release.py build
    uv run --env-file .env.local python scripts/export_release.py check
"""

from __future__ import annotations

import argparse
import contextlib
import csv
import difflib
import io
import json
import re
import shutil
import statistics
import sys
import tempfile
from collections import Counter
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import pandas as pd  # noqa: E402

from analysis import coding, exclusions, reshape, sources  # noqa: E402
from analysis import keys as answer_keys  # noqa: E402
from src import config, db  # noqa: E402
from src import tasks as study_tasks  # noqa: E402

PRIVATE_DERIVED = config.STUDY_LOGS_DIR / "derived"
PRIVATE_CODING = config.STUDY_LOGS_DIR / "coding"
REVIEW_SHEET = config.STUDY_LOGS_DIR / "release_review.csv"
RELEASE = config.DATA_DIR / "release"
ABOUT_FILE = "about_you_counts.csv"


class ReleaseError(RuntimeError):
    """The release cannot be written as it stands. Nothing is written."""


# --- Markers -----------------------------------------------------------------------------------
# A withheld answer is a marker, never a blank, so a skip (blank) and a withholding stay apart, and
# the paper's "how many wrote something" counts come out the same from the release.
PENDING = "[withheld for review]"  # flagged, and not yet decided
WITHHELD = "[withheld after review]"  # decided: withhold
REDACTED = "[redacted]"  # inside a redacted answer, in place of each span taken out
MARKERS = (PENDING, WITHHELD)

# --- What the events lose ----------------------------------------------------------------------
# `consent` carries consented_at (a time) and the signature method; `demographics` is About you,
# tied to an ID, released only as counts.
DROPPED_EVENTS = ("consent", "demographics")
PRACTICE_ID = study_tasks.PRACTICE.task_id  # unscored, so not released
EVENT_COLUMNS = [
    "participant_id",
    "session_id",
    "condition",
    "condition_order",
    "form",
    "schema_version",
    "event_index",
    "task_id",
    "event",
    "client_elapsed_ms",
    "task_elapsed_ms",
    "server_elapsed_ms",
    "payload",
]
# Absent from every released file, as a column or a payload key.
TIME_COLUMNS = (
    "server_ts",
    "consented_at",
    "received_at",
    "created_at",
    "withdrawn_at",
    "signed_date",
)

# --- The free text the release can carry -------------------------------------------------------
WRITTEN_TASKS = frozenset(
    task.task_id
    for form in study_tasks.FORMS
    for task in study_tasks.for_form(form)
    if task.kind == coding.WRITTEN_KIND
)
SURVEY = "survey"  # the `task` of c3 in the review sheet
C3 = study_tasks.COMPARISON_TEXT_KEY
REVIEW_COLUMNS = [
    "participant_id",
    "condition",
    "task",
    "field",
    "text",
    "flagged",
    "reason",
    "proposed_action",
    "decision",
    "redacted_text",
    "pattern_hits",
    "session_id",
]
DECISIONS = ("keep", "redact", "withhold")


# --- Reading the private files -----------------------------------------------------------------
def read_frame(path: Path) -> pd.DataFrame:
    """A pipeline CSV as scripts/paper_descriptives.py reads it: IDs as strings, and only an
    empty cell missing, so typed text such as "N/A" stays text."""
    if not path.exists():
        raise ReleaseError(f"{path} is missing")
    columns = pd.read_csv(path, nrows=0).columns
    ids = ("participant_id", "session_id", "unit_id")
    return pd.read_csv(
        path,
        dtype={c: str for c in ids if c in columns},
        keep_default_na=False,
        na_values=[""],
    )


def free_text(tasks: pd.DataFrame, conditions: pd.DataFrame) -> pd.DataFrame:
    """Every written answer the release could carry: T1's descriptions, the justifications and c3.
    E2, E3 and the "Other" boxes are not here: they are never released."""
    rows = []
    for row in tasks.itertuples(index=False):
        if row.task_id in WRITTEN_TASKS and isinstance(row.answer, str):
            rows.append((row, row.task_id, "answer", row.answer))
        if isinstance(row.justification, str):
            rows.append((row, row.task_id, "justification", row.justification))
    for row in conditions.itertuples(index=False):
        if isinstance(getattr(row, C3), str):
            rows.append((row, SURVEY, C3, getattr(row, C3)))
    return pd.DataFrame(
        [
            {
                "participant_id": str(r.participant_id),
                "condition": r.condition,
                "session_id": str(r.session_id),
                "task": task,
                "field": field,
                "text": text,
            }
            for r, task, field, text in rows
        ],
        columns=["participant_id", "condition", "session_id", "task", "field", "text"],
    )


# --- The scan --------------------------------------------------------------------------------
def _words(*words: str) -> str:
    return r"\b(?:" + "|".join(words) + r")\b"


# (reason, pattern). Case is ignored throughout: names written in lower case must not slip past.
PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (reason, re.compile(pattern, re.IGNORECASE))
    for reason, pattern in (
        ("email", r"[\w.+-]+@[\w-]+\.[\w.-]+"),
        ("phone", r"(?:\+\d{1,2}\s?)?\(?\b\d{3}\)?[\s.-]?\d{3}[\s.-]?\d{4}\b"),
        ("web address or handle", r"https?://|\bwww\.|(?<![\w.])@\w+"),
        ("the researcher or supervisor", _words("eduardo", "rebollar", "camarillo", "abad")),
        # Upper case only, as course codes are written: "to 100" is a coverage, not a course.
        ("course code", r"(?-i:\b[A-Z]{2,5}\s?\d{3}[A-Z]?\b)"),
        (
            "school, course or workplace",
            _words(
                "occidental",
                "oxy",
                "ucla",
                "usc",
                "caltech",
                "pomona",
                "college",
                "university",
                "uni",
                "school",
                "campus",
                "class",
                "classes",
                "course",
                "courses",
                "professor",
                "prof",
                "instructor",
                "teacher",
                "lecture",
                "homework",
                "midterm",
                "syllabus",
                "internship",
                "intern",
                "job",
                "coworker",
                "boss",
                "company",
                "office",
                "library",
                "swan",
                "fowler",
                "dorm",
            ),
        ),
        (
            "people present or known",
            _words(
                "researcher",
                "friend",
                "friends",
                "roommate",
                "classmate",
                "classmates",
                "mom",
                "dad",
                "mother",
                "father",
                "sister",
                "brother",
                "partner",
                "girlfriend",
                "boyfriend",
                "wife",
                "husband",
                "cousin",
                "aunt",
                "uncle",
                "grandma",
                "grandpa",
            ),
        ),
        (
            "describes the writer",
            # "major" and "minor" alone are chart words ("a major drop"), so only as a field.
            r"\b(?:i'?m an?|i am an?|i study|i studied|i work|i worked|my (?:major|minor"
            r"|degree|field|job|work|background|class|year|age|experience|research)"
            r"|major(?:ing)? in|minor(?:ing)? in)\b"
            + "|"
            + _words(
                "freshman",
                "sophomore",
                "junior",
                "senior",
                "first[- ]year",
                "undergrad",
                "grad student",
                "years old",
                "colou?r ?blind",
                "dyslexic",
                "dyslexia",
                "adhd",
                "glasses",
                "eyesight",
                "nurse",
                "nursing",
                "doctor",
                "pre-?med",
                "public health",
                "epidemiology",
                "kinesiology",
                "biology",
                "economics",
                "psychology",
            ),
        ),
        (
            "the writer's device",
            r"\bmy (?:mouse|trackpad|touchpad|laptop|computer|screen|monitor|mac|pc)\b"
            r"|\busing an? (?:mouse|trackpad|touchpad)\b",
        ),
        (
            "a date or time",
            r"\b\d{1,2}:\d{2}\b|\b\d{4}-\d{2}-\d{2}\b|\b\d{1,2}/\d{1,2}/\d{2,4}\b"
            r"|\b(?:jan|feb|mar|apr|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?\s+\d{1,2}\b"
            r"|\b(?:today|yesterday|tonight|this morning|monday|tuesday|wednesday|thursday"
            r"|friday|saturday|sunday)\b",
        ),
    )
)

# A capitalised word inside a sentence may be a name. These are the words that are known not to be:
# the scope's countries and regions as they are named, the vaccines, and the app's own labels.
_KNOWN = {
    word.lower()
    for name in (
        *config.ENTITIES,
        *config.VACCINES,
        *getattr(config, "MAP_SHORT_NAMES", {}).values(),
        *getattr(config, "SCATTER_SHORT_NAMES", {}).values(),
    )
    for word in re.findall(r"[A-Za-z']+", str(name))
} | {
    "i",
    "i'm",
    "i'd",
    "i've",
    "i'll",
    "dr",
    "drc",
    "car",
    "uk",
    "us",
    "usa",
    "dtp",
    "mcv",
    "hepb",
    "polio",
    "who",
    "unicef",
    "show",
    "all",
    "reset",
    "view",
    "years",
    "coverage",
    "order",
    "regions",
    "highest",
    "lowest",
    "cell",
    "first",
    "a",
    "z",
    "ok",
    "okay",
    "rep",
    "russia",
    "russian",
    "ukrainian",
    "indian",
    "african",
    "asian",
    "european",
    "american",
    "soviet",
    "ussr",
    "covid",
}
# The study's places, for misspellings: words of five letters or more only, so that a short name
# is never taken for one.
_PLACES = {w for w in _KNOWN if len(w) >= 5}
_SENTENCE_START = re.compile(r"(?:^|[.!?:;)\-]\s*|\n\s*)([A-Z][A-Za-z']*)")
_CAPITALISED = re.compile(r"\b([A-Z][a-z][A-Za-z']*)\b")


def _known_word(word: str, lowercase: set[str]) -> bool:
    """A capitalised word that is no name: a place or label of the study's (possessive, plural,
    or misspelled by a letter or two), or a word the answers also write in lower case."""
    lower = word.lower()
    bare = re.sub(r"(?:'s|s'|s)$", "", lower)
    if lower in _KNOWN or bare in _KNOWN or lower in lowercase:
        return True
    return any(difflib.SequenceMatcher(None, bare, k).ratio() >= 0.85 for k in _PLACES)


def lowercase_words(texts: Iterable[str]) -> set[str]:
    """Every word the answers write in lower case somewhere: ordinary words, not names."""
    return {w for text in texts for w in re.findall(r"\b[a-z][a-z']+\b", text)}


def scan(text: str, lowercase: set[str] | None = None) -> list[str]:
    """Each possible identifier in `text`, as "reason: what matched". Matching flags an answer for
    a reader; it never decides what is released. A capitalised word counts unless the study names
    it or the answers (`lowercase`) also write it in lower case. A name written in lower case is
    for the read-through of every answer, which no pattern replaces."""
    hits = []
    for reason, pattern in PATTERNS:
        for found in pattern.finditer(text):
            hits.append(f"{reason}: {found.group(0).strip()}")
    starts = {m.start(1) for m in _SENTENCE_START.finditer(text)}
    for found in _CAPITALISED.finditer(text):
        word = found.group(1)
        if found.start(1) in starts or _known_word(word, lowercase or set()):
            continue
        hits.append(f"capitalised word: {word}")
    return list(dict.fromkeys(hits))


# --- The review sheet --------------------------------------------------------------------------
def _unit_key(row: Any) -> tuple[str, str, str]:
    return (str(row["session_id"]), str(row["task"]), str(row["field"]))


def read_review(path: Path) -> pd.DataFrame:
    if not path.exists():
        return pd.DataFrame(columns=REVIEW_COLUMNS)
    sheet = pd.read_csv(path, dtype=str, keep_default_na=False)
    missing = set(REVIEW_COLUMNS) - set(sheet.columns)
    if missing:
        raise ReleaseError(f"{path} is missing columns {sorted(missing)}")
    return sheet[REVIEW_COLUMNS]


def merge_review(units: pd.DataFrame, existing: pd.DataFrame) -> tuple[pd.DataFrame, dict]:
    """The review sheet for `units`. A row already in it for the same answer with the same text
    keeps its flag, reason, proposal and decision; a pattern hit it did not have before flags it
    again. A new answer, or one whose text changed, starts from the scan alone."""
    before = {_unit_key(row): row for _, row in existing.iterrows()}
    rows, counts = [], Counter()
    lowercase = lowercase_words(units["text"])
    for _, unit in units.iterrows():
        hits = scan(unit["text"], lowercase)
        old = before.get(_unit_key(unit))
        row = {column: "" for column in REVIEW_COLUMNS}
        row.update({k: unit[k] for k in ("participant_id", "condition", "session_id", "task")})
        row.update(field=unit["field"], text=unit["text"], pattern_hits="; ".join(hits))
        if old is not None and old["text"] == unit["text"]:
            for column in ("flagged", "reason", "proposed_action", "decision", "redacted_text"):
                row[column] = old[column]
            new = [h for h in hits if h not in old["pattern_hits"].split("; ")]
            if new:
                row["flagged"] = "yes"
                note = "pattern (new): " + "; ".join(new)
                row["reason"] = f"{row['reason']}; {note}" if row["reason"] else note
                counts["reflagged"] += 1
            counts["kept"] += 1
        else:
            row["flagged"] = "yes" if hits else "no"
            row["reason"] = ("pattern: " + "; ".join(hits)) if hits else ""
            row["proposed_action"] = "" if hits else "keep"
            counts["changed" if old is not None else "new"] += 1
        rows.append(row)
    counts["dropped"] = len(set(before) - {_unit_key(u) for _, u in units.iterrows()})
    sheet = pd.DataFrame(rows, columns=REVIEW_COLUMNS)
    order = {"answer": 0, "justification": 1, C3: 2}
    sheet = sheet.assign(
        _p=sheet["participant_id"].astype(int),
        _f=sheet["field"].map(order),
    ).sort_values(["_p", "condition", "_f", "task"], kind="stable")
    return sheet.drop(columns=["_p", "_f"]).reset_index(drop=True), dict(counts)


def released_value(row: Any) -> str:
    """What the release carries for one reviewed answer. A flagged answer is withheld until its
    decision says otherwise."""
    decision = str(row["decision"]).strip().lower().split(" ")[0] if row["decision"] else ""
    if decision not in ("", *DECISIONS):
        raise ReleaseError(
            f"review sheet: decision {row['decision']!r} for participant {row['participant_id']} "
            f"{row['task']} {row['field']} is not one of {DECISIONS}"
        )
    if decision == "withhold":
        return WITHHELD
    if decision == "redact":
        redacted = str(row["redacted_text"])
        if REDACTED not in redacted or redacted == row["text"]:
            raise ReleaseError(
                f"review sheet: participant {row['participant_id']} {row['task']} {row['field']} "
                f"is to be redacted, but its redacted_text has no {REDACTED}"
            )
        return redacted
    if decision == "keep":
        return str(row["text"])
    if str(row["flagged"]).strip().lower() == "yes":
        return PENDING
    if str(row["flagged"]).strip().lower() != "no":
        raise ReleaseError(f"review sheet: flagged must be yes or no, got {row['flagged']!r}")
    return str(row["text"])


def release_texts(units: pd.DataFrame, sheet: pd.DataFrame) -> dict[tuple[str, str, str], str]:
    """(session, task, field) -> the released text, for every free-text answer. Refuses a sheet
    that does not cover every answer as it stands: run `review` first."""
    by_key = {_unit_key(row): row for _, row in sheet.iterrows()}
    released = {}
    for _, unit in units.iterrows():
        row = by_key.get(_unit_key(unit))
        if row is None or row["text"] != unit["text"]:
            raise ReleaseError(
                "the review sheet does not cover every answer as it stands: run "
                "`scripts/export_release.py review` and read the new rows"
            )
        released[_unit_key(unit)] = released_value(row)
    return released


# --- About you, as counts ----------------------------------------------------------------------
MIN_GROUP = 5  # docs/study-design.md section 6.2
SEPARATOR = " | "
# The groups the paper reports (scripts/paper_numbers.py sample()): an ordered question is cut
# after these answers where five or more stay on each side, so each paper group is a sum of
# released groups.
_TOPIC = next(q for q in study_tasks.ABOUT_QUESTIONS if q.key == "topic_familiarity")
PAPER_CUTS = {
    "read_charts": {"About monthly"},  # paper: about weekly or more often
    "make_charts": {"A few times a year"},  # paper: about monthly or more often
    "topic_familiarity": {next(o for o in _TOPIC.options if o.startswith("2"))},  # paper: 1-2
}
# Released as counts of every answer, under five or not: the paper reports E1 "Yes" (section 7's
# word-of-mouth check), and section 6.2 records that E1 identifies no one.
EVERY_ANSWER = (study_tasks.HEARD_KEY,)


def _ordered_groups(levels: list[str], counts: Counter, cuts: set[str]) -> list[list[str]] | None:
    """Runs of adjacent levels, five or more people in each: as many runs as can be, preferring
    those that cut where the paper's groups do. None when no split into two runs exists."""
    best: tuple[tuple, list[list[str]]] | None = None
    for mask in range(1 << (len(levels) - 1)):
        runs, start = [], 0
        for i in range(len(levels) - 1):
            if mask >> i & 1:
                runs.append(levels[start : i + 1])
                start = i + 1
        runs.append(levels[start:])
        if any(sum(counts[level] for level in run) < MIN_GROUP for run in runs):
            continue
        made = {run[-1] for run in runs[:-1]}
        score = (cuts <= made, len(runs), -mask)
        if best is None or score > best[0]:
            best = (score, runs)
    return best[1] if best is not None and len(best[1]) > 1 else None


def _unordered_groups(options: list[str], counts: Counter) -> list[list[str]] | None:
    """Each answer of five or more alone; the rest together if they make five, else folded into
    "Other" when that stands alone, else into the smallest group. None when that leaves one,
    unless one answer holds everyone, which the paper too may print (`Numbers.group`)."""
    kept = [[o] for o in options if counts[o] >= MIN_GROUP]
    rest = [o for o in options if counts[o] < MIN_GROUP]
    rest_n = sum(counts[o] for o in rest)
    if rest_n == 0 and len(kept) == 1:
        return kept
    if rest_n >= MIN_GROUP:
        kept.append(rest)
    elif rest_n:
        if len(kept) < 2:
            return None
        into = next((g for g in kept if g == [study_tasks.OTHER]), None)
        into = into or min(kept, key=lambda g: sum(counts[o] for o in g))
        into.extend(rest)
        into.sort(key=options.index)
    return kept if len(kept) > 1 else None


def _not_stated(question: Any, counts: Counter) -> list[str]:
    """ "Prefer not to say" on an ordered question: its own group at five or more, else nowhere
    when nobody chose it. Between one and four has no neighbour to join, so it stops the build."""
    n = counts[study_tasks.PREFER_NOT]
    if n == 0:
        return []
    if n >= MIN_GROUP:
        return [study_tasks.PREFER_NOT]
    raise ReleaseError(f"About you: {question} has {n} 'Prefer not to say', under five")


def about_counts(participants: pd.DataFrame) -> pd.DataFrame:
    """About you as counts, with no ID (docs/study-design.md section 6.2): age as n, median and
    range; every other question as groups of five or more people, each naming the answers it
    holds, out of those who answered; only the total where no such split exists. E2 and E3 as how
    many wrote something. The "Other" boxes are not here at all."""
    rows: list[dict[str, Any]] = []

    def add(code, question, statistic, value, answers="", note=""):
        # A count prints as a count ("24", not "24.0"); only a median can be a half.
        value = float(value)
        rows.append(
            {
                "code": code,
                "question": question,
                "statistic": statistic,
                "answers": answers,
                "value": str(int(value)) if value.is_integer() else str(value),
                "note": note,
            }
        )

    add("", "(About you)", "participants", len(participants), note="people who reached About you")
    for question in study_tasks.ABOUT_QUESTIONS:
        code = question.code
        if question.kind == "text":
            written = int(participants[question.key].notna().sum())
            add(code, question.key, "written", written, note="the text itself is never released")
            continue
        columns = (
            [f"{question.key}: {row}" for row in question.rows]
            if question.kind == "matrix"
            else [question.key]
        )
        for column in columns:
            given = participants[column].dropna().astype(str)
            if question.kind == "age":
                ages = pd.to_numeric(given, errors="coerce").dropna()
                add(code, column, "answered", len(ages), note="age in years: median and range")
                add(code, column, "median", float(statistics.median(ages)))
                add(code, column, "min", int(ages.min()))
                add(code, column, "max", int(ages.max()))
                continue
            counts = Counter(given)
            unknown = set(counts) - set(question.options)
            if unknown:
                raise ReleaseError(f"About you: {column} holds answers not offered: {unknown}")
            add(code, column, "answered", len(given))
            if question.key in EVERY_ANSWER:
                for option in question.options:
                    note = "every answer, under five or not (section 6.2: E1)"
                    add(code, column, "count", counts[option], option, note)
                continue
            if question.ordinal or question.kind == "matrix":
                levels = [o for o in question.options if o != study_tasks.PREFER_NOT]
                groups = _ordered_groups(levels, counts, PAPER_CUTS.get(question.key, set()))
                stated = _not_stated(column, counts)
                if groups is not None and stated:
                    groups.append(stated)
            else:
                groups = _unordered_groups(list(question.options), counts)
            if groups is None:
                rows[-1]["note"] = "only the total: no split leaves five or more in every group"
                continue
            for group in groups:
                add(code, column, "count", sum(counts[o] for o in group), SEPARATOR.join(group))
    return pd.DataFrame(rows, columns=["code", "question", "statistic", "answers", "value", "note"])


# --- The events --------------------------------------------------------------------------------
def _payload(raw: Any) -> dict[str, Any]:
    return dict(reshape._payload(raw))


def release_events(
    records: Iterable[dict[str, Any]], released: dict[tuple[str, str, str], str]
) -> list[dict[str, Any]]:
    """The events as released, oldest first, each participant's numbered from 1. Every free-text
    value is replaced by its released text, and each released text must land exactly once."""
    out, counter, placed = [], Counter(), set()
    for record in records:
        task = record.get("task_id")
        if record["event"] in DROPPED_EVENTS or task == PRACTICE_ID:
            continue
        payload = _payload(record.get("payload"))
        session = str(record["session_id"])
        fields = ()
        if record["event"] == "answer_submit":
            fields = ("answer", "justification") if task in WRITTEN_TASKS else ("justification",)
        elif record["event"] == "comparison":
            fields = (C3,)
        for field in fields:
            value = payload.get(field)
            key = (session, SURVEY if field == C3 else task, field)
            if isinstance(value, str) and value != "":
                if key not in released:
                    raise ReleaseError(f"a written {field} on {task} was never reviewed")
                payload[field] = released[key]
                placed.add(key)
        participant = str(record["participant_id"])
        counter[participant] += 1
        out.append(
            {
                "participant_id": participant,
                "session_id": session,
                "condition": record["condition"],
                "condition_order": record["condition_order"],
                "form": record.get("form"),
                "schema_version": record["schema_version"],
                "event_index": counter[participant],
                "task_id": task,
                "event": record["event"],
                "client_elapsed_ms": record.get("client_elapsed_ms"),
                "task_elapsed_ms": record.get("task_elapsed_ms"),
                "server_elapsed_ms": record.get("server_elapsed_ms"),
                "payload": json.dumps(payload, ensure_ascii=False),
            }
        )
    if placed != set(released):
        raise ReleaseError(f"{len(set(released) - placed)} reviewed answers are in no event")
    return out


def _csv_text(rows: list[dict[str, Any]], columns: list[str]) -> str:
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=columns, lineterminator="\n")
    writer.writeheader()
    for row in rows:
        writer.writerow({k: ("" if row.get(k) is None else row.get(k)) for k in columns})
    return buffer.getvalue()


def _frame_text(frame: pd.DataFrame) -> str:
    return frame.to_csv(index=False, lineterminator="\n")


def score_events(events_csv: str, verdicts: Path) -> tuple[str, str]:
    """tasks.csv and conditions.csv from a released events.csv, as scripts/score_study.py writes
    them. The release has no time, so `reshape` sorts by the file's own order, set here in memory
    as `server_ts`; each participant has one window_size event, so the order changes nothing."""
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "events.csv"
        path.write_text(events_csv, encoding="utf-8")
        records = reshape.read_export(path)
    for position, record in enumerate(records):
        record["server_ts"] = position
    events = reshape.events_frame(records)
    rubric, parts = coding.read_verdicts(verdicts), coding.read_parts(verdicts)
    tasks = reshape.tidy_tasks(events, rubric=rubric, parts=parts)
    conditions = reshape.tidy_conditions(events, tasks)
    scored, _ = exclusions.apply(tasks, conditions)
    return _frame_text(scored), _frame_text(conditions)


# --- The coding files --------------------------------------------------------------------------
def _suffixes() -> list[str]:
    return ["", *(f"_p{p}" for p in exclusions.REINSTATED)]


def coding_files(
    private: Path, units: pd.DataFrame, released: dict[tuple[str, str, str], str]
) -> dict[str, str]:
    """coding/: verdicts, depth and keys as they are; each draft and reviewed sheet with its text
    replaced by the released text (checked against the answer first), and no drafting notes."""
    files = {}
    verbatim = ["rubric_verdicts.csv", "depth.csv"]
    for suffix in _suffixes():
        verbatim += [f"key{suffix}.csv", f"rubric_key{suffix}.csv"]
    for name in verbatim:
        files[f"coding/{name}"] = (private / name).read_text(encoding="utf-8")
    texts = {_unit_key(u): u["text"] for _, u in units.iterrows()}
    for suffix in _suffixes():
        for key_name, sheets, text_column in (
            (f"key{suffix}.csv", (f"coder1{suffix}.csv", f"coder1{suffix}_draft.csv"), None),
            (
                f"rubric_key{suffix}.csv",
                (f"rubric_coder1{suffix}.csv", f"rubric_coder1{suffix}_draft.csv"),
                "description",
            ),
        ):
            key = read_frame(private / key_name).set_index("unit_id")
            for name in sheets:
                with (private / name).open(newline="", encoding="utf-8") as handle:
                    reader = csv.DictReader(handle)
                    columns = [c for c in reader.fieldnames or () if c != "draft_note"]
                    rows = []
                    for row in reader:
                        unit = key.loc[row["unit_id"]]
                        task = unit["task_id"]
                        field = "answer" if task in WRITTEN_TASKS else "justification"
                        column = text_column or "justification"
                        unit_key = (str(unit["session_id"]), task, field)
                        if texts.get(unit_key) != row[column]:
                            raise ReleaseError(
                                f"{name}: unit {row['unit_id']}'s text is not the answer's"
                            )
                        row[column] = released[unit_key]
                        rows.append({c: row[c] for c in columns})
                files[f"coding/{name}"] = _csv_text(rows, columns)
    return files


# --- The safety scan ---------------------------------------------------------------------------
UUID = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I)
UNIT_ID = re.compile(r"\b[0-9a-f]{16}\b", re.I)
FORBIDDEN_PATTERNS = {
    "an ISO date": re.compile(r"\b\d{4}-\d{2}-\d{2}\b"),
    "a clock time": re.compile(r"\b\d{1,2}:\d{2}(?::\d{2})?\b"),
    "a written date": re.compile(
        r"\b(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?\s+\d{1,2}(?:st|nd|rd|th)?"
        r"(?:,?\s+\d{4})?\b|\b\d{1,2}/\d{1,2}/\d{2,4}\b",
        re.I,
    ),
    "an epoch-sized number": re.compile(r"(?<![\d.])\d{10,}(?![\d])"),
    "an email address": re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+"),
    "a phone number": re.compile(r"(?:\+\d{1,2}\s?)?\(?\b\d{3}\)?[\s.-]\d{3}[\s.-]\d{4}\b"),
}


def strings(name: str, text: str) -> Iterator[str]:
    """Every string a released file holds: each CSV cell, each value inside events.csv's payloads,
    or the whole text of any other file."""
    if not name.endswith(".csv"):
        yield text
        return
    for row in csv.reader(io.StringIO(text)):
        for cell in row:
            yield cell
            if cell.startswith("{"):
                with contextlib.suppress(json.JSONDecodeError):
                    yield from _leaves(json.loads(cell))


def _leaves(value: Any) -> Iterator[str]:
    if isinstance(value, dict):
        for key, inner in value.items():
            yield str(key)
            yield from _leaves(inner)
    elif isinstance(value, list):
        for inner in value:
            yield from _leaves(inner)
    elif value is not None:
        yield str(value)


def guard(files: dict[str, str], forbidden_texts: Iterable[str]) -> None:
    """Refuse a release that carries a date, a time, an epoch-sized number, an email, a phone
    number, a time column or payload key, or any text that must never be released."""
    problems = []
    forbidden = [t.strip() for t in forbidden_texts if t and t.strip()]
    for name, text in files.items():
        for value in strings(name, text):
            bare = UNIT_ID.sub("", UUID.sub("", value))
            for what, pattern in FORBIDDEN_PATTERNS.items():
                if pattern.search(bare):
                    problems.append(f"{name} carries {what}")
            if value in TIME_COLUMNS:
                problems.append(f"{name} carries the time field {value}")
            for secret in forbidden:
                # From twelve characters anywhere inside a string; from eight, as a whole string.
                # Shorter ("No", "n/a") identifies no one and would match ordinary cells.
                inside = len(secret) >= 12 and secret in value
                if inside or (len(secret) >= 8 and secret == value.strip()):
                    problems.append(f"{name} carries text that must not be released")
    if problems:
        raise ReleaseError("; ".join(sorted(set(problems))))


# --- The README --------------------------------------------------------------------------------
def readme(summary: dict[str, Any]) -> str:
    return README.format(**summary)


README = """# De-identified study data

The data of the user study in this repository's paper: {participants} participants, each of whom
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

### `events.csv`: every logged study event ({events} rows)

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

### `derived/tasks.csv`: one row per question answered ({task_rows} rows)

Scored from `events.csv` exactly as `scripts/score_study.py` scores: the answer, whether it is
correct (T1 by its rubric verdict), the skips, the time on task, every interaction count, the
window size, and the pre-registered exclusion flags `use_accuracy` and `use_timing`.

### `derived/conditions.csv`: one row per participant and condition ({condition_rows} rows)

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
  - `{pending}`: flagged, not yet decided ({n_pending} answers);
  - `{withheld}`: withheld whole after review ({n_withheld});
  - `{redacted}`: a span taken out after review ({n_redacted}).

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
uv run python scripts/paper_numbers.py --derived data/release/derived \\
    --coding data/release/coding --about data/release/about_you_counts.csv --out numbers.tex
uv run python scripts/paper_figures.py --derived data/release/derived \\
    --coding data/release/coding --about data/release/about_you_counts.csv \\
    --numbers numbers.tex --out paper-out --no-browser
```

Every number the paper prints comes out as it is in `paper/numbers.tex`, and every table and figure
as in `paper/`, but Figure 1, which shows the app and reads no study data: leave out `--no-browser`
to draw it with Chrome or Edge.

Two kinds of key, none of which the paper prints, cannot be computed from these files, because they
need to know who answered E1 "Yes" or which About-you answers are participant 19's: the
descriptives of the accuracy without E1 "Yes" ({no_heard} keys), and the pre-registered analysis's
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
"""


# --- Build -------------------------------------------------------------------------------------
def build_files(
    records: list[dict[str, Any]],
    derived: Path,
    coding_dir: Path,
    review: Path,
) -> tuple[dict[str, str], dict[str, Any]]:
    """Every released file, in memory, after every check has passed."""
    tasks, conditions = read_frame(derived / "tasks.csv"), read_frame(derived / "conditions.csv")
    participants = read_frame(derived / "participants.csv")
    units = free_text(tasks, conditions)
    sheet = read_review(review)
    released = release_texts(units, sheet)

    events = release_events(records, released)
    events_csv = _csv_text(events, EVENT_COLUMNS)
    tasks_csv, conditions_csv = score_events(events_csv, coding_dir / "rubric_verdicts.csv")
    compare_frames("tasks.csv", tasks_csv, derived / "tasks.csv", units, released)
    compare_frames("conditions.csv", conditions_csv, derived / "conditions.csv", units, released)

    files = {
        "events.csv": events_csv,
        "derived/tasks.csv": tasks_csv,
        "derived/conditions.csv": conditions_csv,
        "derived/significance.txt": (derived / "significance.txt").read_text(encoding="utf-8"),
        **coding_files(coding_dir, units, released),
        ABOUT_FILE: _frame_text(about_counts(participants)),
    }
    values = Counter(released.values())
    no_heard = 17 * 2  # paper_numbers: n, mean, sd, median, pct, items x 2 conditions; diff x 5
    summary = {
        "participants": tasks["participant_id"].nunique(),
        "events": len(events),
        "task_rows": len(tasks),
        "condition_rows": len(conditions),
        "pending": PENDING,
        "withheld": WITHHELD,
        "redacted": REDACTED,
        "n_pending": values[PENDING],
        "n_withheld": values[WITHHELD],
        "n_redacted": sum(REDACTED in v for v in released.values()),
        "no_heard": no_heard,
        "free_text": len(released),
    }
    files["README.md"] = readme(summary)
    guard(files, never_released(participants, units, released))
    return files, summary


def never_released(
    participants: pd.DataFrame, units: pd.DataFrame, released: dict[tuple[str, str, str], str]
) -> list[str]:
    """Text that must appear nowhere: E2, E3, the "Other" boxes, and every answer withheld or
    redacted by review."""
    closing = [q.key for q in study_tasks.ABOUT_QUESTIONS if q.kind == "text"] + [
        q.other_key for q in study_tasks.ABOUT_QUESTIONS if q.other_key
    ]
    texts = [str(v) for c in closing for v in participants[c].dropna()]
    for _, unit in units.iterrows():
        if released[_unit_key(unit)] != unit["text"]:
            texts.append(unit["text"])
    return texts


def compare_frames(
    name: str,
    ours: str,
    private: Path,
    units: pd.DataFrame,
    released: dict[tuple[str, str, str], str],
) -> None:
    """The released frame against the private one, cell by cell as written: identical but where
    an answer's text was released as something else, and there exactly the released text."""
    mine = pd.read_csv(io.StringIO(ours), dtype=str, keep_default_na=False)
    theirs = pd.read_csv(private, dtype=str, keep_default_na=False)
    if list(mine.columns) != list(theirs.columns) or mine.shape != theirs.shape:
        raise ReleaseError(f"{name}: the released frame's shape is not the private one's")
    texts = {_unit_key(u): u["text"] for _, u in units.iterrows()}
    for index in range(len(theirs)):
        a, b = mine.iloc[index], theirs.iloc[index]
        for column in theirs.columns:
            if a[column] == b[column]:
                continue
            task = SURVEY if column == C3 else b.get("task_id", "")
            key = (b["session_id"], task, column)
            if key in released and texts[key] == b[column] and released[key] == a[column]:
                continue
            raise ReleaseError(f"{name}: row {index + 2}, {column} differs from the private frame")


def write(files: dict[str, str], out: Path) -> None:
    """The release, replacing the folder's own files: written beside it, then moved in."""
    staging = out.with_name(out.name + ".staging")
    if staging.exists():
        shutil.rmtree(staging)
    for name, text in files.items():
        path = staging / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")
    if out.exists():
        shutil.rmtree(out)
    staging.rename(out)


# --- Check -------------------------------------------------------------------------------------
def _text(path: Path) -> str:
    """A file's text with its line ends made LF, as Python reads text."""
    return path.read_text(encoding="utf-8")


def check(release: Path, derived: Path, coding_dir: Path, review: Path) -> list[str]:
    """What `build` promises, re-checked from the files on disk. Returns what was checked."""
    done = []
    tasks_csv = (release / "derived/tasks.csv").read_text(encoding="utf-8")
    conditions_csv = (release / "derived/conditions.csv").read_text(encoding="utf-8")
    events_csv = (release / "events.csv").read_text(encoding="utf-8")
    rescored = score_events(events_csv, release / "coding/rubric_verdicts.csv")
    if rescored != (tasks_csv, conditions_csv):
        raise ReleaseError("the released frames are not what the released events score to")
    done.append("events.csv scores to derived/tasks.csv and conditions.csv, line for line")

    tasks, conditions = read_frame(derived / "tasks.csv"), read_frame(derived / "conditions.csv")
    units = free_text(tasks, conditions)
    released = release_texts(units, read_review(review))
    compare_frames("tasks.csv", tasks_csv, derived / "tasks.csv", units, released)
    compare_frames("conditions.csv", conditions_csv, derived / "conditions.csv", units, released)
    done.append("tasks.csv and conditions.csv equal the private frames in every cell but text")

    for name in ("tasks.csv", "conditions.csv"):
        ids = {"participant_id": str, "session_id": str}
        ours = pd.read_csv(release / "derived" / name, dtype=ids)
        theirs = pd.read_csv(derived / name, dtype=ids)
        text = [c for c in ("answer", "justification", C3) if c in ours]
        try:
            pd.testing.assert_frame_equal(ours.drop(columns=text), theirs.drop(columns=text))
        except AssertionError as exc:
            raise ReleaseError(f"{name} differs from the private frame: {exc}") from exc
    # Text, not bytes: the private files were written on Windows with CRLF line ends, and the
    # release is written with LF. Every reader here (pandas, the notebook) reads both alike.
    for name in ("depth.csv", "rubric_verdicts.csv"):
        if _text(release / "coding" / name) != _text(coding_dir / name):
            raise ReleaseError(f"coding/{name} differs from the private file")
    if _text(release / "derived/significance.txt") != _text(derived / "significance.txt"):
        raise ReleaseError("derived/significance.txt differs from the confirmatory run's")
    done.append(
        "coding/depth.csv, coding/rubric_verdicts.csv and derived/significance.txt are the "
        "private files, line for line"
    )
    on_disk = {
        path.relative_to(release).as_posix(): path.read_text(encoding="utf-8")
        for path in sorted(release.rglob("*"))
        if path.is_file()
    }
    guard(on_disk, never_released(read_frame(derived / "participants.csv"), units, released))
    done.append("no file carries a date, a time, an email, a phone number or withheld text")
    done.append(
        "every file notebooks/significance.py reads is the private one, as it reads them "
        "(tasks.csv, conditions.csv, depth.csv), but participants.csv, which is not released"
    )
    return done


# --- Command line ------------------------------------------------------------------------------
def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="The de-identified public release.")
    parser.add_argument("step", choices=("review", "build", "check", "score"))
    parser.add_argument("--events", type=Path, help="a CSV from scripts/export_logs.py")
    parser.add_argument("--derived", type=Path, default=PRIVATE_DERIVED)
    parser.add_argument("--coding", type=Path, default=PRIVATE_CODING)
    parser.add_argument("--review", type=Path, default=REVIEW_SHEET)
    parser.add_argument("--out", type=Path, default=RELEASE)
    parser.add_argument("--to", type=Path, help="score: where to write tasks.csv, conditions.csv")
    args = parser.parse_args(argv)

    try:
        if args.step == "review":
            tasks = read_frame(args.derived / "tasks.csv")
            conditions = read_frame(args.derived / "conditions.csv")
            sheet, counts = merge_review(free_text(tasks, conditions), read_review(args.review))
            args.review.parent.mkdir(parents=True, exist_ok=True)
            sheet.to_csv(args.review, index=False, lineterminator="\n")
            flagged = sheet["flagged"].str.lower() == "yes"
            undecided = flagged & (sheet["decision"].str.strip() == "")
            print(f"Wrote {args.review}: {len(sheet)} answers, {int(flagged.sum())} flagged")
            print(f"  {int(undecided.sum())} flagged with no decision: withheld until decided")
            print(f"  {counts}")
            return 0

        if args.step == "score":
            if args.to is None:
                raise ReleaseError("score: name a folder with --to")
            events = (args.out / "events.csv").read_text(encoding="utf-8")
            tasks_csv, conditions_csv = score_events(
                events, args.out / "coding" / "rubric_verdicts.csv"
            )
            args.to.mkdir(parents=True, exist_ok=True)
            (args.to / "tasks.csv").write_text(tasks_csv, encoding="utf-8", newline="\n")
            (args.to / "conditions.csv").write_text(conditions_csv, encoding="utf-8", newline="\n")
            print(f"Scored {args.out / 'events.csv'} into {args.to}")
            return 0

        problems = answer_keys.check()
        if problems:
            raise ReleaseError("the answer key does not check out: " + "; ".join(problems))
        if args.step == "build":
            records, source = sources.load_records(args.events)
            files, summary = build_files(records, args.derived, args.coding, args.review)
            write(files, args.out)
            print(f"Read {len(records)} events from {source}")
            print(
                f"Wrote {len(files)} files to {args.out}: {summary['events']} events, "
                f"{summary['free_text']} written answers, {summary['n_pending']} withheld pending "
                f"review, {summary['n_withheld']} withheld after review, "
                f"{summary['n_redacted']} redacted"
            )
            return 0

        for line in check(args.out, args.derived, args.coding, args.review):
            print(f"  ok: {line}")
        return 0
    except (ReleaseError, reshape.ReshapeError, coding.CodingError, db.DatabaseError) as exc:
        print(f"Refusing: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
