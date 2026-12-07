"""scripts/export_release.py and the public release it writes, data/release/.

Three kinds of test:

- the script's rules, on made-up data (always run);
- the release as written, wherever data/release/ exists: no date or time, no email or phone
  number, no About you per person, no consent event, no practice item, no group under five;
- the release against the private data, wherever that exists too (locally, never in a clone):
  every ID is a study participant's, no E2, E3 or "Other" text, and no flagged answer the review
  has not approved.
"""

from __future__ import annotations

import csv
import importlib.util
import io
import json
import re
import sys
from collections import Counter
from pathlib import Path

import pandas as pd
import pytest

from analysis import reshape
from src import tasks as study_tasks

ROOT = Path(__file__).resolve().parent.parent
if "export_release" not in sys.modules:
    _spec = importlib.util.spec_from_file_location(
        "export_release", ROOT / "scripts" / "export_release.py"
    )
    _module = importlib.util.module_from_spec(_spec)
    sys.modules["export_release"] = _module
    _spec.loader.exec_module(_module)
release = sys.modules["export_release"]

RELEASE = release.RELEASE
PRIVATE = release.PRIVATE_DERIVED
SECRET = "SECRET-PARTICIPANT-TEXT"
QUESTION = {q.key: q for q in study_tasks.ABOUT_QUESTIONS}


# --- The scan -----------------------------------------------------------------------------------
def _reasons(text: str, lowercase: set[str] | None = None) -> set[str]:
    return {hit.split(":")[0] for hit in release.scan(text, lowercase)}


def test_scan_finds_contact_details_names_and_the_writer():
    assert {"email", "phone"} <= _reasons("write to jane.doe@example.com or 323-555-0182")
    assert "capitalised word" in _reasons("I asked Priya what she saw")
    assert "course code" in _reasons("we did this in COMP 390")
    assert "describes the writer" in _reasons("as my major is biology, this was easy")
    assert "describes the writer" in _reasons("since I'm majoring in economics")
    assert "the writer's device" in _reasons("I hovered my mouse over it")
    assert "school, course or workplace" in _reasons("like a chart from class")
    assert "the researcher or supervisor" in _reasons("eduardo said to pick one")


def test_scan_passes_the_charts_own_words():
    """Places of the study possessive, plural or misspelled, coverage figures, chart words, and a
    capitalised word the answers also write in lower case."""
    assert _reasons("India's rose; Ethipia's fell; Brazils too, and the CAR line") == set()
    assert _reasons("it rose to 100 percent by the year 200") == set()
    assert _reasons("a major drop and a minor rise") == set()
    assert "capitalised word" in _reasons("then the Change was big")
    assert _reasons("then the Change was big", {"change"}) == set()


def test_lowercase_words_are_the_answers_own():
    assert release.lowercase_words(["Ukraine fell", "the line rose"]) == {
        "fell",
        "the",
        "line",
        "rose",
    }


# --- The review sheet ---------------------------------------------------------------------------
def _units(*texts: str) -> pd.DataFrame:
    return pd.DataFrame(
        [
            {
                "participant_id": str(i + 2),
                "condition": "static",
                "session_id": f"s{i}",
                "task": "T2",
                "field": "justification",
                "text": text,
            }
            for i, text in enumerate(texts)
        ]
    )


def _empty() -> pd.DataFrame:
    return pd.DataFrame(columns=release.REVIEW_COLUMNS)


def test_a_new_answer_starts_from_the_scan():
    sheet, counts = release.merge_review(_units("I asked Priya", "the bar is third"), _empty())
    assert counts == {"new": 2, "dropped": 0}
    flagged, clean = sheet.iloc[0], sheet.iloc[1]
    assert (flagged["flagged"], flagged["proposed_action"]) == ("yes", "")
    assert "Priya" in flagged["pattern_hits"]
    assert (clean["flagged"], clean["proposed_action"], clean["reason"]) == ("no", "keep", "")


def test_a_rerun_keeps_every_decision_and_never_unflags():
    sheet, _ = release.merge_review(_units("I asked Priya", "the bar is third"), _empty())
    sheet.loc[0, ["decision", "redacted_text"]] = ["redact", "I asked [redacted]"]
    sheet.loc[1, ["flagged", "reason"]] = ["yes", "read-through: a reader's call"]
    again, counts = release.merge_review(_units("I asked Priya", "the bar is third"), sheet)
    assert counts == {"kept": 2, "dropped": 0}
    assert again.loc[0, "decision"] == "redact"
    assert again.loc[0, "redacted_text"] == "I asked [redacted]"
    assert (again.loc[1, "flagged"], again.loc[1, "reason"]) == (
        "yes",
        "read-through: a reader's call",
    )


def test_a_new_pattern_hit_flags_an_answer_again():
    sheet, _ = release.merge_review(_units("I asked Priya"), _empty())
    sheet.loc[0, ["flagged", "reason", "pattern_hits"]] = ["no", "cleared", ""]
    again, counts = release.merge_review(_units("I asked Priya"), sheet)
    assert counts["reflagged"] == 1
    assert again.loc[0, "flagged"] == "yes"
    assert again.loc[0, "reason"].startswith("cleared; pattern (new): ")


def test_a_changed_answer_loses_its_decision_and_a_gone_one_is_counted():
    sheet, _ = release.merge_review(_units("I asked Priya", "third"), _empty())
    sheet.loc[0, "decision"] = "keep"
    again, counts = release.merge_review(_units("I asked Priya again"), sheet)
    assert counts == {"changed": 1, "dropped": 1}
    assert again.loc[0, "decision"] == ""


def _row(**values) -> dict:
    row = dict.fromkeys(release.REVIEW_COLUMNS, "")
    row.update(participant_id="2", task="T2", field="justification", text="I asked Priya")
    row.update(values)
    return row


def test_released_value_withholds_a_flagged_answer_until_it_is_decided():
    assert release.released_value(_row(flagged="yes")) == release.PENDING
    assert release.released_value(_row(flagged="no")) == "I asked Priya"
    assert release.released_value(_row(flagged="yes", decision="keep")) == "I asked Priya"
    assert release.released_value(_row(flagged="yes", decision="Withhold")) == release.WITHHELD
    redacted = _row(flagged="yes", decision="redact", redacted_text="I asked [redacted]")
    assert release.released_value(redacted) == "I asked [redacted]"


@pytest.mark.parametrize(
    "row",
    [
        _row(flagged="yes", decision="redact", redacted_text="I asked Priya"),
        _row(flagged="yes", decision="redact"),
        _row(flagged="yes", decision="publish"),
        _row(flagged="maybe"),
    ],
)
def test_released_value_refuses_a_decision_it_cannot_carry_out(row):
    with pytest.raises(release.ReleaseError):
        release.released_value(row)


def test_the_release_refuses_a_sheet_that_does_not_cover_every_answer():
    units = _units("I asked Priya", "third")
    sheet, _ = release.merge_review(units, _empty())
    with pytest.raises(release.ReleaseError, match="review"):
        release.release_texts(units, sheet.iloc[:1])
    with pytest.raises(release.ReleaseError, match="review"):
        release.release_texts(_units("I asked Priya", "third, I think"), sheet)
    assert release.release_texts(units, sheet) == {
        ("s0", "T2", "justification"): release.PENDING,
        ("s1", "T2", "justification"): "third",
    }


# --- About you, as counts -----------------------------------------------------------------------
def _people(answers: dict[str, list]) -> pd.DataFrame:
    """24 made-up About-you records: each column's answers as given, Other and E2/E3 written."""
    frame = pd.DataFrame({"participant_id": [str(i) for i in range(2, 26)]})
    for column in reshape.DEMOGRAPHIC_COLUMNS:
        frame[column] = study_tasks.PREFER_NOT
    for column, values in answers.items():
        frame[column] = values
    frame["pointer_other"] = [
        f"{SECRET} pointer" if p == study_tasks.OTHER else None for p in frame["pointer"]
    ]
    frame["field_other"] = [
        f"{SECRET} field" if f == study_tasks.OTHER else None for f in frame["field"]
    ]
    frame["confusing"] = [f"{SECRET} E2"] * 20 + [None] * 4
    frame["feedback"] = [f"{SECRET} E3"] * 3 + [None] * 21
    return frame


def _options(key: str) -> list[str]:
    return list(QUESTION[key].options)


def _sample() -> pd.DataFrame:
    pointer, role, field = _options("pointer"), _options("role"), _options("field")
    read = _options("read_charts")
    heard = _options(study_tasks.HEARD_KEY)
    return _people(
        {
            "pointer": [pointer[1]] * 23 + [study_tasks.OTHER],
            "age": [18, 19] + [20] * 6 + [21] * 12 + [22, 22, 24, 27],
            "role": [role[0]] * 22 + [role[1], role[2]],
            "field": [field[0]] * 7
            + [field[1]] * 5
            + [field[2]] * 5
            + [field[3]] * 2
            + [study_tasks.OTHER] * 5,
            "read_charts": [read[0]] * 2
            + [read[1]] * 2
            + [read[2]] * 5
            + [read[3]] * 8
            + [read[4]] * 7,
            study_tasks.HEARD_KEY: [heard[0]] + [heard[1]] * 23,
        }
    )


def _groups(counts: pd.DataFrame, question: str) -> dict[str, int]:
    rows = counts[(counts["question"] == question) & (counts["statistic"] == "count")]
    return dict(zip(rows["answers"], rows["value"].astype(int), strict=True))


def test_about_you_counts_keep_every_group_at_five_or_more_but_e1():
    counts = release.about_counts(_sample())
    rows = counts[counts["statistic"] == "count"]
    small = rows[rows["value"].astype(int) < release.MIN_GROUP]
    assert set(small["question"]) == {study_tasks.HEARD_KEY}
    assert _groups(counts, study_tasks.HEARD_KEY) == {"Yes": 1, "No": 23, "Not sure": 0}
    assert _groups(counts, "pointer") == {} and _groups(counts, "role") == {}
    field = _options("field")
    rest = " | ".join([field[3], field[4], study_tasks.OTHER, study_tasks.PREFER_NOT])
    assert _groups(counts, "field") == {field[0]: 7, field[1]: 5, field[2]: 5, rest: 7}
    age = counts[counts["question"] == "age"].set_index("statistic")["value"]
    assert age.to_dict() == {"answered": "24", "median": "21", "min": "18", "max": "27"}


def test_about_you_counts_partition_each_question_and_print_counts_as_counts():
    counts = release.about_counts(_sample())
    assert all(re.fullmatch(r"\d+(\.5)?", v) for v in counts["value"]), "no '24.0'"
    for question, rows in counts.groupby("question"):
        groups = rows[rows["statistic"] == "count"]
        if groups.empty:
            continue
        answered = int(rows.loc[rows["statistic"] == "answered", "value"].iloc[0])
        assert groups["value"].astype(int).sum() == answered, question
        named = [a for answers in groups["answers"] for a in answers.split(release.SEPARATOR)]
        assert len(named) == len(set(named)), f"{question}: an answer in two groups"


def test_about_you_counts_carry_no_text_and_no_id():
    counts = release.about_counts(_sample())
    text = counts.to_csv(index=False)
    assert SECRET not in text
    assert "participant_id" not in counts and not set(counts["question"]) & {
        "pointer_other",
        "field_other",
    }
    written = counts[counts["statistic"] == "written"].set_index("question")["value"]
    assert written.to_dict() == {"confusing": "20", "feedback": "3"}


def test_ordered_groups_cut_where_the_paper_does_when_they_can():
    levels = ["a", "b", "c", "d", "e"]
    counts = Counter(a=2, b=5, c=8, d=7, e=2)
    assert release._ordered_groups(levels, counts, {"b"}) == [["a", "b"], ["c"], ["d", "e"]]
    assert release._ordered_groups(levels, Counter(c=24), set()) is None
    assert release._ordered_groups(levels, Counter(a=3, e=3), set()) is None


def test_unordered_groups_fold_the_few_into_other_or_the_smallest():
    options = ["x", "y", "z", study_tasks.OTHER]
    assert release._unordered_groups(
        options, Counter(x=10, y=6, z=2, **{study_tasks.OTHER: 6})
    ) == [
        ["x"],
        ["y"],
        ["z", study_tasks.OTHER],
    ]
    assert release._unordered_groups(options, Counter(x=10, y=6, z=2)) == [
        ["x"],
        ["y", "z", study_tasks.OTHER],
    ]
    assert release._unordered_groups(options, Counter(x=23, z=1)) is None
    assert release._unordered_groups(options, Counter(x=24)) == [["x"]], (
        "everyone: the paper's rule"
    )


def test_prefer_not_to_say_under_five_on_an_ordered_question_stops_the_build():
    read = _options("read_charts")
    frame = _people({"read_charts": [read[0]] * 10 + [read[3]] * 12 + [study_tasks.PREFER_NOT] * 2})
    with pytest.raises(release.ReleaseError, match="Prefer not to say"):
        release.about_counts(frame)


# --- The events ---------------------------------------------------------------------------------
def _record(event: str, task: str | None = None, **payload) -> dict:
    return {
        "participant_id": "2",
        "session_id": "s1",
        "condition": "static",
        "condition_order": 1,
        "form": "A",
        "schema_version": 23,
        "task_id": task,
        "event": event,
        "client_elapsed_ms": None,
        "task_elapsed_ms": 10.0,
        "server_elapsed_ms": 99.0,
        "server_ts": "2026-10-13T14:05:00+00:00",
        "event_uid": "0b6d1e8e-8d3c-4f43-9f61-1a2b3c4d5e6f",
        "payload": payload,
    }


def _records() -> list[dict]:
    return [
        _record("session_start"),
        _record("consent", consented_at="2026-10-13T14:00:00+00:00", signature_method="drawn"),
        _record("task_start", study_tasks.PRACTICE.task_id),
        _record(
            "answer_submit", study_tasks.PRACTICE.task_id, answer="2020", justification="practice"
        ),
        _record("answer_submit", "T1", answer="India rose", justification=None),
        _record("answer_submit", "T2", answer="India", justification="I asked Priya"),
        _record("comparison", c1="x", c2="y", c3="it was fine"),
        _record("demographics", age=21, confusing=f"{SECRET} E2"),
    ]


RELEASED = {
    ("s1", "T1", "answer"): "India rose",
    ("s1", "T2", "justification"): release.PENDING,
    ("s1", "survey", "c3"): "it was fine",
}


def test_release_events_drop_consent_about_you_the_practice_and_absolute_time():
    events = release.release_events(_records(), RELEASED)
    assert [e["event"] for e in events] == [
        "session_start",
        "answer_submit",
        "answer_submit",
        "comparison",
    ]
    assert [e["event_index"] for e in events] == [1, 2, 3, 4]
    assert all(set(e) == set(release.EVENT_COLUMNS) for e in events)
    payloads = [json.loads(e["payload"]) for e in events]
    assert payloads[2]["justification"] == release.PENDING
    assert payloads[3]["c3"] == "it was fine"
    text = release._csv_text(events, release.EVENT_COLUMNS)
    assert "2026" not in text and "Priya" not in text and SECRET not in text
    release.guard({"events.csv": text}, ["I asked Priya"])


def test_release_events_refuse_text_the_review_never_saw_or_could_not_place():
    with pytest.raises(release.ReleaseError, match="never reviewed"):
        release.release_events(_records(), {k: v for k, v in RELEASED.items() if k[2] != "c3"})
    extra = {**RELEASED, ("s9", "T3", "justification"): "elsewhere"}
    with pytest.raises(release.ReleaseError, match="in no event"):
        release.release_events(_records(), extra)


# --- The guard ----------------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("cell", "what"),
    [
        ("2026-10-13", "an ISO date"),
        ("at 14:05", "a clock time"),
        ("on Oct 13, 2026", "a written date"),
        ("10/13/2026", "a written date"),
        ("1760000000000", "an epoch-sized number"),
        ("jane.doe@example.com", "an email address"),
        ("(323) 555-0182", "a phone number"),
        ("server_ts", "the time field server_ts"),
    ],
)
def test_the_guard_refuses_time_and_contact_details(cell, what):
    with pytest.raises(release.ReleaseError, match=re.escape(what)):
        release.guard({"x.csv": f"a,b\n1,{cell!r}\n".replace("'", '"')}, [])


def test_the_guard_refuses_text_that_must_never_be_released():
    secret = "my roommate showed me"
    with pytest.raises(release.ReleaseError, match="must not be released"):
        release.guard({"x.csv": f'a\n"before {secret} after"\n'}, [secret])
    payload = json.dumps({"c3": "N/A thanks!"})
    with pytest.raises(release.ReleaseError, match="must not be released"):
        release.guard({"events.csv": "payload\n" + _quoted(payload)}, ["N/A thanks!"])


def test_the_guard_lets_ids_and_years_through():
    cells = "0b6d1e8e-8d3c-4f43-9f61-1a2b3c4d5e6f,d48d80e032f2ed22,2004-2008,2007,19.5,No"
    release.guard({"x.csv": "a,b,c,d,e,f\n" + cells + "\n", "README.md": "1985 to 2024"}, ["No"])


def _quoted(text: str) -> str:
    buffer = io.StringIO()
    csv.writer(buffer).writerow([text])
    return buffer.getvalue()


# --- The release as written ---------------------------------------------------------------------
needs_release = pytest.mark.skipif(
    not (RELEASE / "events.csv").exists(), reason="no data/release/ (run export_release.py build)"
)
FILES = {
    "README.md",
    "about_you_counts.csv",
    "events.csv",
    "derived/tasks.csv",
    "derived/conditions.csv",
    "derived/significance.txt",
}


def _released_files() -> dict[str, str]:
    return {
        path.relative_to(RELEASE).as_posix(): path.read_text(encoding="utf-8")
        for path in sorted(RELEASE.rglob("*"))
        if path.is_file()
    }


@needs_release
def test_the_release_holds_its_files_and_nothing_per_person_about_you():
    names = set(_released_files())
    assert names >= FILES
    assert names - FILES <= {f"coding/{p.name}" for p in (RELEASE / "coding").iterdir()}
    assert not any(Path(n).name == "participants.csv" for n in names)
    for name, text in _released_files().items():
        if name.endswith(".csv"):
            header = next(csv.reader(io.StringIO(text)))
            assert not set(header) & set(release.TIME_COLUMNS), name
            assert not set(header) & set(reshape.DEMOGRAPHIC_COLUMNS) - {"participant_id"}, name


@needs_release
def test_the_release_carries_no_date_time_email_or_phone_number():
    """The guard build ran, run again on the files as they are on disk."""
    release.guard(_released_files(), [])


@needs_release
def test_the_release_has_no_email_or_phone_number_anywhere():
    """As the guard, but over each file's whole text, IDs included."""
    email = release.FORBIDDEN_PATTERNS["an email address"]
    phone = release.FORBIDDEN_PATTERNS["a phone number"]
    for name, text in _released_files().items():
        assert not email.search(text), name
        bare = release.UNIT_ID.sub("", release.UUID.sub("", text))
        assert not phone.search(bare), name


@needs_release
def test_the_released_events_have_no_consent_about_you_or_practice():
    events = pd.read_csv(RELEASE / "events.csv", dtype=str, keep_default_na=False)
    assert not set(events["event"]) & {"consent", "demographics"}
    assert set(events["task_id"]) <= {"", "T1", "T2", "T3", "T4", "T5", "T6"}
    assert (events["client_elapsed_ms"] == "").all()
    keys = {k for payload in events["payload"] for k in json.loads(payload or "{}")}
    assert not keys & set(release.TIME_COLUMNS) and "consented_at" not in keys
    order = events.groupby("participant_id")["event_index"].apply(
        lambda s: list(s.astype(int)) == list(range(1, len(s) + 1))
    )
    assert order.all(), "each participant's events numbered from 1, in order"


@needs_release
def test_the_released_counts_keep_every_group_at_five_or_more_but_e1():
    counts = pd.read_csv(RELEASE / release.ABOUT_FILE, dtype=str, keep_default_na=False)
    groups = counts[counts["statistic"] == "count"]
    small = groups[groups["value"].astype(int) < release.MIN_GROUP]
    assert set(small["question"]) <= {study_tasks.HEARD_KEY}
    assert set(counts["statistic"]) <= {
        "participants",
        "answered",
        "count",
        "median",
        "min",
        "max",
        "written",
    }


@needs_release
def test_the_readme_quotes_the_promise_and_names_what_is_never_released():
    text = (RELEASE / "README.md").read_text(encoding="utf-8")
    assert "No\ninformation that could identify you will be included in any public release." in text
    for withheld in ("recordings", "transcripts", "consent records", "E2", "E3", '"Other"'):
        assert withheld in text, withheld


# --- The release against the private data -------------------------------------------------------
needs_private = pytest.mark.skipif(
    not (RELEASE / "events.csv").exists()
    or not (PRIVATE / "participants.csv").exists()
    or not release.REVIEW_SHEET.exists(),
    reason="needs data/release/, the private frames and the review sheet",
)


def _private() -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    return (
        release.read_frame(PRIVATE / "tasks.csv"),
        release.read_frame(PRIVATE / "conditions.csv"),
        release.read_frame(PRIVATE / "participants.csv"),
    )


@needs_private
def test_every_released_id_is_a_study_participants():
    tasks, conditions, participants = _private()
    known = set(tasks["participant_id"]) | set(participants["participant_id"])
    for name in ("events.csv", "derived/tasks.csv", "derived/conditions.csv", "coding/depth.csv"):
        ids = set(pd.read_csv(RELEASE / name, dtype={"participant_id": str})["participant_id"])
        assert ids and ids <= known, name


@needs_private
def test_no_closing_question_or_other_text_is_released():
    *_, participants = _private()
    columns = [q.key for q in study_tasks.ABOUT_QUESTIONS if q.kind == "text"]
    columns += [q.other_key for q in study_tasks.ABOUT_QUESTIONS if q.other_key]
    texts = [str(v) for column in columns for v in participants[column].dropna()]
    assert texts, "the private data has E2, E3 and Other text to look for"
    release.guard(_released_files(), texts)


@needs_private
def test_no_flagged_answer_is_released_without_approval():
    tasks, conditions, _ = _private()
    units = release.free_text(tasks, conditions)
    sheet = release.read_review(release.REVIEW_SHEET)
    held = [
        row["text"]
        for _, row in sheet.iterrows()
        if row["flagged"].strip().lower() == "yes"
        and row["decision"].strip().lower().split(" ")[0] not in ("keep",)
    ]
    release.guard(_released_files(), held)
    # And the release is the sheet's as it stands: rebuilt after every decision.
    released = release.release_texts(units, sheet)
    ours = release.read_frame(RELEASE / "derived/tasks.csv")
    for row in ours.itertuples(index=False):
        for field in ("answer", "justification"):
            key = (row.session_id, row.task_id, field)
            if key in released:
                assert getattr(row, field) == released[key], "rebuild after a decision"
