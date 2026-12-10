"""Tests for the scoring pipeline: events to tidy frames, exclusions, the RQ2 harness, the report.

The most important tests here run real sessions through `src.app.step` -- the same function the
deployed callbacks call -- and score what the app actually logged. A pipeline tested only on
hand-built frames would pass while disagreeing with the data the instrument produces.
"""

from __future__ import annotations

import importlib.util
import math
from pathlib import Path

import pandas as pd
import pytest

from analysis import coding, exclusions, keys, reshape
from analysis import report as study_report
from src import app, consent, db, flow, runtime_data, tasks
from src import logging as study_logging
from src.flow import SessionState, Stage

ROOT = Path(__file__).resolve().parent.parent

pytestmark = pytest.mark.skipif(
    not runtime_data.DEPLOY_CSV.exists(),
    reason="deploy CSV absent; it is committed: git checkout -- data/deploy/coverage.csv",
)


def _script(name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(autouse=True)
def no_database(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)


# --- Real sessions ------------------------------------------------------------------------------


def _participant_for(first_condition: str, first_form: str) -> str:
    """A participant id the local (no-database) assignment puts in the requested cell."""
    for n in range(1000):
        candidate = f"P{n:03d}"
        if db.assignment_for(sum(candidate.encode()) % 4) == (first_condition, first_form):
            return candidate
    raise AssertionError("no id found")


SURVEY = {
    **dict.fromkeys(tasks.LIKERT_ITEMS, 5),
    **dict.fromkeys(tasks.CONTROLS_ITEMS, 6),
    "c1": "The charts with controls",
    "c2": "No difference",
    "c3": "The hover gave exact values.",
}


WINDOW = {"width": 1280, "height": 720}


ABOUT = {"age": 25, "role": "Graduate student"}


def run_session(
    log_dir, participant_id, answer_for, duration_ms=5000.0, load=5, window=WINDOW, about=ABOUT
):
    """Drive a complete session through app.step. `answer_for(form, task_id)` picks each answer;
    `about` is what the About-you screen hands over."""
    session = log = None

    def click(trigger, **kwargs):
        nonlocal session, log
        session, log, _screen, error, _spool = app.step(
            trigger, session, log, log_dir=log_dir, **kwargs
        )
        assert error == "", error

    record = consent.build_record(
        "2026-09-16T10:00:00.000Z", "Test Participant", "2026-09-16", [[[1, 1]] * 12]
    )
    click("consent-clock", consented_at=record["consented_at"], consent_record=record)
    click("participant-button", participant_id=participant_id)
    for condition in range(2):
        click("begin-button", window_size=window)
        if condition == 0:
            click("submit-clock", answer="It fell", justification="Practice.", duration_ms=4000.0)
            click("practice-done-button")
        for _ in range(len(tasks.for_form("A"))):
            state = SessionState.from_dict(session)
            form = flow.current_form(state)
            task = flow.current_task(state, tasks.for_form(form))
            click(
                "submit-clock",
                answer=answer_for(form, task.task_id),
                justification=f"Because of the {task.task_id} lines.",
                duration_ms=duration_ms(form, task.task_id)
                if callable(duration_ms)
                else duration_ms,
            )
        # Every survey item; `step` records only those the screen asks (b after the interactive
        # condition, c after the second).
        click("survey-clock", survey={**SURVEY, "paas": load})
        if condition == 0:
            click("resume-button")
    click("demographics-clock", demographics=about)
    assert SessionState.from_dict(session).stage is Stage.COMPLETE


# T1 is written (2026-09-27). These stand for a description the rubric accepts and one it does
# not; `coders` plays the two coders by recognising them.
GOOD_T1 = {
    "A": "India rose steadily; Ukraine collapsed around 2014 and recovered; India overtook it.",
    "B": "Uganda climbed the whole time; Brazil fell after 2015 and came back; they ended level.",
}
BAD_T1 = "Both countries stayed about the same the whole time."


def correct_answer(form, task_id):
    if task_id == "T1":
        return GOOD_T1[form]
    return keys.EXPECTED[(form, task_id)]


def wrong_answer(form, task_id):
    if task_id == "T1":
        return BAD_T1
    task = next(t for t in tasks.for_form(form) if t.task_id == task_id)
    return next(option for option in task.options if option != keys.EXPECTED[(form, task_id)])


def coders(events: pd.DataFrame) -> dict[tuple[str, str], bool]:
    """The settled rubric verdicts two coders would reach on these test descriptions."""
    written = events[(events["event"] == "answer_submit") & (events["task_id"] == "T1")]
    return {
        (str(session), "T1"): payload.get("answer") in GOOD_T1.values()
        for session, payload in zip(written["session_id"], written["payload"], strict=True)
        if payload.get("answer")
    }


def _score(log_dir, coded=True):
    events = reshape.events_frame(study_logging.read_all(log_dir))
    tasks_frame = reshape.tidy_tasks(events, rubric=coders(events) if coded else None)
    conditions = reshape.tidy_conditions(events, tasks_frame)
    return events, tasks_frame, conditions


def test_a_real_session_scores_all_correct(tmp_path):
    run_session(tmp_path, _participant_for("static", "A"), correct_answer)
    _events, tasks_frame, conditions = _score(tmp_path)

    assert len(tasks_frame) == 12, "six scored answers per condition, practice dropped"
    assert tasks_frame["correct"].all()
    assert set(tasks_frame["task_id"]) == {"T1", "T2", "T3", "T4", "T5", "T6"}
    assert len(conditions) == 2
    assert set(conditions["prop_correct"]) == {1.0}
    assert set(conditions["paas"]) == {5}
    charts = {(t.form, t.task_id): t.chart for f in tasks.FORMS for t in tasks.for_form(f)}
    assert all(
        charts[(form, task_id)] == chart
        for form, task_id, chart in tasks_frame[["form", "task_id", "chart"]].itertuples(
            index=False
        )
    ), "each answer carries the chart type it was given on"
    assert conditions["ended"].all()


def test_the_window_size_reaches_every_task_row_in_both_conditions(tmp_path):
    """Logged once, at the start; the T3 and T5 scrolling check needs it on each answer."""
    run_session(tmp_path, _participant_for("interactive", "B"), correct_answer)
    _events, tasks_frame, _conditions = _score(tmp_path)
    assert set(tasks_frame["condition"]) == {"static", "interactive"}
    assert (tasks_frame["window_width"] == 1280).all()
    assert (tasks_frame["window_height"] == 720).all()


def test_a_window_size_the_browser_did_not_send_stays_missing(tmp_path):
    run_session(tmp_path, _participant_for("static", "A"), correct_answer, window=None)
    _events, tasks_frame, _conditions = _score(tmp_path)
    assert tasks_frame["window_width"].isna().all()
    assert tasks_frame["window_height"].isna().all()


def test_an_uncoded_t1_leaves_the_proportion_missing_not_out_of_five(tmp_path):
    """Section 7: no participant's T1-T6 proportion is computed while their T1 is uncoded."""
    run_session(tmp_path, _participant_for("static", "A"), correct_answer)
    _events, tasks_frame, conditions = _score(tmp_path, coded=False)
    t1 = tasks_frame[tasks_frame["task_id"] == "T1"]
    assert t1["correct"].isna().all()
    assert tasks_frame.loc[tasks_frame["task_id"] != "T1", "correct"].all()
    assert conditions["prop_correct"].isna().all()
    assert conditions["prop_correct_answered"].isna().all()
    assert set(conditions["n_uncoded"]) == {1}
    scored, excluded = exclusions.apply(tasks_frame, conditions)
    assert study_report.accuracy(scored).empty, "nobody is scored until T1 is coded"
    assert study_report.uncoded(scored)["uncoded"].to_dict() == {"interactive": 1, "static": 1}
    assert "awaiting the rubric coders" in study_report.render(scored, conditions, excluded)


def test_t1_is_the_description_and_asks_no_justification(tmp_path):
    run_session(tmp_path, _participant_for("interactive", "A"), correct_answer)
    _events, tasks_frame, _conditions = _score(tmp_path)
    t1 = tasks_frame[tasks_frame["task_id"] == "T1"]
    assert set(t1["kind"]) == {"describe"}
    assert set(t1["answer"]) == set(GOOD_T1.values())
    assert t1["justification"].isna().all()
    assert not t1["skipped_justification"].any(), "nothing asked is nothing skipped"


def test_a_real_session_scores_all_wrong(tmp_path):
    run_session(tmp_path, _participant_for("interactive", "B"), wrong_answer)
    _events, tasks_frame, conditions = _score(tmp_path)
    assert not tasks_frame["correct"].any()
    assert set(conditions["prop_correct"]) == {0.0}


def test_correctness_is_attributed_to_the_right_condition_and_form(tmp_path):
    """Right in static/A, wrong in interactive/B. A swapped attribution would invert RQ1."""
    participant = _participant_for("static", "A")

    def answers(form, task_id):
        return correct_answer(form, task_id) if form == "A" else wrong_answer(form, task_id)

    run_session(tmp_path, participant, answers)
    _events, tasks_frame, _conditions = _score(tmp_path)
    by_cell = tasks_frame.groupby(["condition", "form"])["correct"].mean().to_dict()
    assert by_cell == {("static", "A"): 1.0, ("interactive", "B"): 0.0}


def test_the_practice_answer_is_never_scored(tmp_path):
    run_session(tmp_path, _participant_for("static", "B"), correct_answer)
    _events, tasks_frame, _conditions = _score(tmp_path)
    assert tasks.PRACTICE.task_id not in set(tasks_frame["task_id"])


def test_the_csv_export_route_matches_the_record_route(tmp_path, monkeypatch):
    """export_logs.py writes the payload as a JSON string; the database returns a dict. The two
    routes must score identically, or a CSV-based and a database-based analysis could disagree."""
    logs = tmp_path / "logs"
    run_session(logs, _participant_for("interactive", "A"), wrong_answer)
    records = study_logging.read_all(logs)

    export_logs = _script("export_logs")
    monkeypatch.setattr(export_logs.study_logging, "read_all", lambda: records)
    csv_path = tmp_path / "events.csv"
    monkeypatch.setattr("sys.argv", ["export_logs", "--out", str(csv_path)])
    assert export_logs.main() == 0

    from_records = reshape.tidy_tasks(reshape.events_frame(records))
    from_csv = reshape.tidy_tasks(reshape.events_frame(reshape.read_export(csv_path)))
    pd.testing.assert_frame_equal(from_records, from_csv)


def test_mixed_schema_versions_are_refused(tmp_path):
    run_session(tmp_path, _participant_for("static", "A"), correct_answer)
    records = study_logging.read_all(tmp_path)
    records[0] = {**records[0], "schema_version": 3}
    with pytest.raises(reshape.ReshapeError, match="schema versions"):
        reshape.events_frame(records)


def test_versions_declared_poolable_are_scored_together(tmp_path):
    """v22 and v23 (A-T6 reworded, 2026-10-14; study-design.md section 10): participant 2
    answered A-T6 under v22, and is kept. Their session scores as it would under v23. Nothing
    else is declared, so v21 beside v23 is still refused."""
    assert study_logging.SCHEMA_VERSION == 23
    assert set(reshape.POOLED_VERSIONS) == {frozenset({22, 23})}
    run_session(tmp_path / "v22", _participant_for("interactive", "A"), correct_answer)
    run_session(tmp_path / "v23", _participant_for("static", "A"), correct_answer)
    v22 = [{**r, "schema_version": 22} for r in study_logging.read_all(tmp_path / "v22")]
    v23 = study_logging.read_all(tmp_path / "v23")

    pooled = reshape.tidy_tasks(reshape.events_frame(v22 + v23))
    alone = reshape.tidy_tasks(reshape.events_frame(study_logging.read_all(tmp_path / "v22")))
    v22_rows = pooled[pooled["participant_id"].isin(set(alone["participant_id"]))]
    pd.testing.assert_frame_equal(v22_rows.reset_index(drop=True), alone.reset_index(drop=True))
    a_t6 = v22_rows[(v22_rows["form"] == "A") & (v22_rows["task_id"] == "T6")]
    assert list(a_t6["correct"]) == [True]

    v21 = [{**r, "schema_version": 21} for r in study_logging.read_all(tmp_path / "v22")]
    with pytest.raises(reshape.ReshapeError, match="schema versions"):
        reshape.events_frame(v21 + v23)


def test_an_interactive_event_in_the_static_condition_fails_the_manipulation_check(tmp_path):
    run_session(tmp_path, _participant_for("static", "A"), correct_answer)
    records = study_logging.read_all(tmp_path)
    answer = next(
        r
        for r in records
        if r["event"] == "answer_submit" and r["condition"] == "static" and r["task_id"] == "T1"
    )
    records.append({**answer, "event": "line_isolate", "payload": {"entity": "Brazil"}})
    with pytest.raises(reshape.ReshapeError, match="manipulation check"):
        reshape.tidy_tasks(reshape.events_frame(records))


def test_view_change_in_the_static_condition_is_allowed(tmp_path):
    """The schema documents view_change as possible in both conditions."""
    run_session(tmp_path, _participant_for("static", "A"), correct_answer)
    records = study_logging.read_all(tmp_path)
    answer = next(
        r
        for r in records
        if r["event"] == "answer_submit" and r["condition"] == "static" and r["task_id"] == "T1"
    )
    records.append({**answer, "event": "view_change", "payload": {"control": "chart"}})
    tasks_frame = reshape.tidy_tasks(reshape.events_frame(records))
    assert tasks_frame["n_view_change"].sum() == 1


def test_interaction_counts_attach_to_the_task_they_happened_on(tmp_path):
    run_session(tmp_path, _participant_for("interactive", "A"), correct_answer)
    records = study_logging.read_all(tmp_path)
    t3 = next(
        r
        for r in records
        if r["event"] == "answer_submit"
        and r["task_id"] == "T3"
        and r["condition"] == "interactive"
    )
    for _ in range(2):
        records.append({**t3, "event": "filter_change", "payload": {}})
    tasks_frame = reshape.tidy_tasks(reshape.events_frame(records))
    counts = tasks_frame.set_index(["session_id", "task_id"])["n_filter_change"]
    assert counts[(str(t3["session_id"]), "T3")] == 2
    assert counts.sum() == 2


def _with_t1_extras(records: list[dict]) -> tuple[list[dict], dict]:
    """The session's records with T1's extra controls used in the interactive half: Coverage
    twice, Order, Regions, Show; and controls that are NOT extras, on T1 and on T2."""
    t1, t2 = (
        next(
            r
            for r in records
            if r["event"] == "answer_submit"
            and r["task_id"] == task_id
            and r["condition"] == "interactive"
        )
        for task_id in ("T1", "T2")
    )
    added = [
        {**t1, "event": "view_change", "payload": {"control": "coverage"}},
        {**t1, "event": "view_change", "payload": {"control": "coverage"}},
        {**t1, "event": "sort_change", "payload": {"key": "end", "direction": "desc"}},
        {**t1, "event": "filter_change", "payload": {"control": "region"}},
        {**t1, "event": "view_change", "payload": {"control": "display"}},
        # Not extras: a chip, a zoom, the Years slider on T1, and the bar sort on T2.
        {**t1, "event": "filter_change", "payload": {"control": "chips"}},
        {**t1, "event": "view_change", "payload": {"control": "chart"}},
        {**t1, "event": "view_change", "payload": {"control": "years"}},
        {**t2, "event": "sort_change", "payload": {"key": "desc", "direction": "desc"}},
    ]
    return records + added, t1


def test_t1s_extra_controls_are_counted_on_t1_alone(tmp_path):
    """T1's pre-registered table needs each extra control's use (study-design.md section 7)."""
    run_session(tmp_path, _participant_for("interactive", "A"), correct_answer)
    records, t1 = _with_t1_extras(study_logging.read_all(tmp_path))
    tasks_frame = reshape.tidy_tasks(reshape.events_frame(records))
    row = tasks_frame.set_index(["session_id", "task_id"]).loc[(str(t1["session_id"]), "T1")]
    assert {c: int(row[c]) for c in reshape.EXTRA_COLUMNS} == {
        "n_extra_coverage": 2,
        "n_extra_order": 1,
        "n_extra_regions": 1,
        "n_extra_display": 1,
    }
    others = tasks_frame[tasks_frame["task_id"] != "T1"]
    assert (others[reshape.EXTRA_COLUMNS] == 0).all().all(), "the bar sort on T2 is no extra"


def test_the_overload_table_reports_t1_per_condition(tmp_path):
    run_session(tmp_path, _participant_for("interactive", "A"), correct_answer)
    records, _t1 = _with_t1_extras(study_logging.read_all(tmp_path))
    events = reshape.events_frame(records)
    tasks_frame = reshape.tidy_tasks(events, rubric=coders(events))
    conditions = reshape.tidy_conditions(events, tasks_frame)
    scored, _excluded = exclusions.apply(tasks_frame, conditions)
    table = study_report.overload(scored)
    assert set(table.index) == {"static", "interactive"}
    assert table.loc["interactive", "used_any"] == 1
    assert table.loc["static", "used_any"] == 0
    assert table.loc["interactive", "n_extra_coverage_total"] == 2
    assert table.loc["interactive", "n_extra_order_users"] == 1
    assert (table["n"] == 1).all(), "one T1 per condition"
    assert "T1, the overloaded item" in study_report.render(scored, conditions, _excluded)


def _interactive_answer(records: list[dict], task_id: str) -> dict:
    return next(
        r
        for r in records
        if r["event"] == "answer_submit"
        and r["task_id"] == task_id
        and r["condition"] == "interactive"
    )


def _with_line_controls(records: list[dict]) -> tuple[list[dict], dict, dict, dict]:
    """The session with controls used in the interactive half, as the app logs them: on T1 a chip,
    the Years slider to 1990 and a zoom from 2003; on T6 the Years slider to 2000, Show all
    and a focus; on T5 two key colours and a chip; on T2 the bar sort."""
    t1, t2, t5, t6 = (_interactive_answer(records, t) for t in ("T1", "T2", "T5", "T6"))
    added = [
        {**t1, "event": "filter_change", "payload": {"control": "chips", "action": "hide"}},
        {**t1, "event": "view_change", "payload": {"control": "years", "value": [1990, 2024]}},
        {
            **t1,
            "event": "view_change",
            "payload": {
                "control": "chart",
                "value": {"xaxis.range[0]": 2003.2, "xaxis.range[1]": 2011},
            },
        },
        {**t6, "event": "view_change", "payload": {"control": "years", "value": [2000, 2024]}},
        {**t6, "event": "filter_change", "payload": {"control": "show-all", "action": "show"}},
        {**t6, "event": "line_isolate", "payload": {"entity": "Ethiopia", "isolated": True}},
        {**t5, "event": "filter_change", "payload": {"control": "key", "action": "add"}},
        {**t5, "event": "filter_change", "payload": {"control": "key", "action": "add"}},
        {**t5, "event": "filter_change", "payload": {"control": "chips", "action": "hide"}},
        {**t2, "event": "sort_change", "payload": {"key": "desc", "direction": "desc"}},
    ]
    return records + added, t1, t5, t6


def test_each_control_is_counted_apart_and_the_from_2000_flags_follow_the_axis(tmp_path):
    """Section 10 asks which controls were found per item, and who set the line charts to start in
    2000 or later; chips, the key and Show all share `filter_change`, zoom and Years
    `view_change`."""
    run_session(tmp_path, _participant_for("interactive", "A"), correct_answer)
    records, t1, t5, t6 = _with_line_controls(study_logging.read_all(tmp_path))
    frame = reshape.tidy_tasks(reshape.events_frame(records)).set_index(["session_id", "task_id"])
    row = {t: frame.loc[(str(r["session_id"]), t)] for t, r in (("T1", t1), ("T5", t5), ("T6", t6))}
    assert (row["T1"]["n_chips"], row["T1"]["n_years"], row["T1"]["n_zoom"]) == (1, 1, 1)
    assert (row["T5"]["n_key"], row["T5"]["n_chips"], row["T5"]["n_show_all"]) == (2, 1, 0)
    assert (row["T6"]["n_show_all"], row["T6"]["n_years"]) == (1, 1)
    # T1: the slider to 1990 does not count; the zoom from 2003 does. T6: the slider to 2000 does.
    assert not row["T1"]["years_from_2000"] and row["T1"]["zoom_from_2000"]
    assert row["T6"]["years_from_2000"] and not row["T6"]["zoom_from_2000"]
    static = frame[frame["condition"] == "static"]
    assert (static[list(reshape.CONTROL_COLUMNS)] == 0).all().all()
    assert not static[reshape.FROM_2000_COLUMNS].any().any()


def test_a_zoom_into_the_padding_before_2000_counts_and_one_from_1998_does_not(tmp_path):
    run_session(tmp_path, _participant_for("interactive", "A"), correct_answer)
    records = study_logging.read_all(tmp_path)
    t1, t6 = (_interactive_answer(records, t) for t in ("T1", "T6"))
    for answer, first in ((t1, 1999.6), (t6, 1998.0)):
        payload = {"control": "chart", "value": {"xaxis.range[0]": first, "xaxis.range[1]": 2024}}
        records.append({**answer, "event": "view_change", "payload": payload})
    frame = reshape.tidy_tasks(reshape.events_frame(records)).set_index(["session_id", "task_id"])
    assert frame.loc[(str(t1["session_id"]), "T1"), "zoom_from_2000"]
    assert not frame.loc[(str(t6["session_id"]), "T6"), "zoom_from_2000"]


def _scored_with_controls(tmp_path):
    run_session(tmp_path, _participant_for("interactive", "A"), correct_answer)
    records, *_ = _with_line_controls(study_logging.read_all(tmp_path))
    events = reshape.events_frame(records)
    tasks_frame = reshape.tidy_tasks(events, rubric=coders(events))
    conditions = reshape.tidy_conditions(events, tasks_frame)
    scored, excluded = exclusions.apply(tasks_frame, conditions)
    return scored, conditions, excluded


def test_the_controls_table_counts_users_and_marks_controls_a_chart_lacks(tmp_path):
    scored, conditions, excluded = _scored_with_controls(tmp_path)
    table = study_report.controls_used(scored)
    assert list(table.index) == [(f"T{i}", "A") for i in range(1, 7)], "interactive half: form A"
    assert (table.loc[("T5", "A"), ["key", "chips", "any"]] == [1, 1, 1]).all()
    assert table.loc[("T5", "A"), "years"] == "-" and table.loc[("T2", "A"), "key"] == "-"
    assert table.loc[("T2", "A"), "sort"] == 1
    assert table.loc[("T6", "A"), "focus"] == 1 and table.loc[("T1", "A"), "sort"] == "-"
    assert table.loc[("T3", "A"), "any"] == 0 and table.loc[("T3", "A"), "chips"] == 0
    assert (table["n"] == 1).all()
    assert "Controls found, interactive condition" in study_report.render(
        scored, conditions, excluded
    )


def test_the_from_2000_table_splits_accuracy_by_who_set_the_axis(tmp_path):
    scored, _conditions, _excluded = _scored_with_controls(tmp_path)
    table = study_report.from_2000(scored)
    assert list(table.index) == ["T1", "T6"]
    assert table.loc["T1", ["by_years", "by_zoom", "either"]].tolist() == [0, 1, 1]
    assert table.loc["T6", ["by_years", "by_zoom", "either"]].tolist() == [1, 0, 1]
    assert table.loc["T6", "correct_either"] == 1.0
    assert math.isnan(table.loc["T6", "correct_neither"])


def test_t6s_first_band_is_counted_by_condition_and_form(tmp_path):
    def early(form, task_id):
        return tasks.CROSSING_BANDS[0] if task_id == "T6" else correct_answer(form, task_id)

    run_session(tmp_path, _participant_for("static", "A"), early)
    _events, tasks_frame, conditions = _score(tmp_path)
    scored, _excluded = exclusions.apply(tasks_frame, conditions)
    table = study_report.crossing_early_band(scored)
    assert table.loc[("static", "A"), "early"] == 1
    assert table.loc[("interactive", "B"), "early"] == 1
    assert (table["n"] == 1).all()


@pytest.mark.parametrize(
    ("task_id", "width", "height", "split"),
    [
        ("T1", 1440, 900, 944),
        ("T1", 1440, 790, 908),
        ("T3", 1512, 865, 874),
        ("T5", 1440, 790, 783),
        ("T5", 1422, 753, 812),
        ("T5", None, 700, 812),
        ("T5", 1920, 801, 819),
    ],
)
def test_the_scroll_split_follows_the_measured_submit_positions(task_id, width, height, split):
    assert study_report.scroll_split(task_id, width, height) == split


def test_windows_and_scrolling_place_each_answer_by_its_window(tmp_path):
    """A 1280 x 720 window is compact and below every split; a 1920 x 1080 one fits them all."""
    for window, cell in (
        ({"width": 1280, "height": 720}, ("static", "A")),
        ({"width": 1920, "height": 1080}, ("interactive", "A")),
    ):
        run_session(tmp_path, _participant_for(*cell), correct_answer, window=window)
    _events, tasks_frame, conditions = _score(tmp_path)
    scored, _excluded = exclusions.apply(tasks_frame, conditions)
    summary = study_report.windows(scored).iloc[0]
    assert (summary["participants"], summary["compact"]) == (2, 1)
    assert (summary["height_min"], summary["height_max"]) == (720, 1080)
    table = study_report.scrolling(scored)
    assert set(table.index.get_level_values("task_id")) == {"T1", "T3", "T5"}
    assert table["n"].sum() == 12, "two participants, three items, two conditions"
    assert set(table.index.get_level_values("window")) == {"below split", "fits"}
    assert (table.xs("below split", level="window")["n"] == 1).all()


def test_by_item_form_splits_each_item_by_form(tmp_path):
    run_session(tmp_path, _participant_for("static", "A"), correct_answer)
    _events, tasks_frame, conditions = _score(tmp_path)
    scored, _excluded = exclusions.apply(tasks_frame, conditions)
    table = study_report.by_item_form(scored)
    assert len(table) == 12 and (table["n"] == 1).all()
    assert table.loc[("T2", "A", "static"), "correct"] == 1.0


def test_an_invalid_duration_reaches_the_tidy_frame_as_absent(tmp_path):
    participant = _participant_for("static", "A")
    run_session(tmp_path, participant, correct_answer, duration_ms=lambda f, t: 5000.0)
    records = study_logging.read_all(tmp_path)
    for record in records:
        if record["event"] == "answer_submit" and record["task_id"] == "T2":
            record["payload"] = {
                **record["payload"],
                "duration_ms": None,
                "duration_invalid": "clock_reset",
            }
    tasks_frame = reshape.tidy_tasks(reshape.events_frame(records))
    t2 = tasks_frame[tasks_frame["task_id"] == "T2"]
    assert t2["duration_ms"].isna().all()
    assert set(t2["duration_invalid"]) == {"clock_reset"}


# --- Exclusions ---------------------------------------------------------------------------------


def _frames(rows: list[dict], sessions: list[dict]) -> tuple[pd.DataFrame, pd.DataFrame]:
    base = {
        "form": "A",
        "kind": "rank",
        "chart": "bar",
        "answer": "x",
        "justification": "y",
        "duration_invalid": None,
        "correct": True,
    }
    tasks_frame = pd.DataFrame([{**base, **row} for row in rows])
    tasks_frame["duration_ms"] = pd.to_numeric(tasks_frame["duration_ms"])
    conditions = pd.DataFrame(
        [{"ended": True, "degraded": False, "paas": 5, **session} for session in sessions]
    )
    return tasks_frame, conditions


def _complete(participant: str, durations=None, condition_pair=("static", "interactive")):
    rows, sessions = [], []
    for index, condition in enumerate(condition_pair):
        session = f"{participant}-s{index}"
        sessions.append(
            {"participant_id": participant, "session_id": session, "condition": condition}
        )
        for n in range(exclusions.SCORED_TASKS):
            duration = durations[index][n] if durations else 5000.0
            rows.append(
                {
                    "participant_id": participant,
                    "session_id": session,
                    "condition": condition,
                    "task_id": f"T{n + 1}",
                    "duration_ms": duration,
                }
            )
    return rows, sessions


def _by_rule(report):
    return {e.rule: e for e in report}


def test_a_complete_participant_is_not_excluded():
    tasks_frame, conditions = _frames(*_complete("P1"))
    scored, report = exclusions.apply(tasks_frame, conditions)
    assert scored["use_accuracy"].all() and scored["use_timing"].all()
    assert all(e.n_rows == 0 for e in report if e.kind != "report")


def test_a_participant_with_one_session_is_excluded_entirely():
    rows, sessions = _complete("P1")
    tasks_frame, conditions = _frames(rows[: exclusions.SCORED_TASKS], sessions[:1])
    scored, report = exclusions.apply(tasks_frame, conditions)
    assert not scored["use_accuracy"].any()
    assert _by_rule(report)["incomplete_session"].ids == ("P1",)


def test_a_participant_who_restarted_is_excluded_for_inspection():
    """Three sessions under one ID is the signature of a closed tab and a restart."""
    rows, sessions = _complete("P1")
    extra_rows, extra_sessions = _complete("P1", condition_pair=("static",))
    extra_sessions[0]["session_id"] = "P1-restart"
    for row in extra_rows:
        row["session_id"] = "P1-restart"
    tasks_frame, conditions = _frames(rows + extra_rows, sessions + extra_sessions)
    scored, _report = exclusions.apply(tasks_frame, conditions)
    assert not scored["use_accuracy"].any()


def test_a_session_that_never_ended_is_incomplete():
    rows, sessions = _complete("P1")
    sessions[1]["ended"] = False
    tasks_frame, conditions = _frames(rows, sessions)
    scored, _report = exclusions.apply(tasks_frame, conditions)
    assert not scored["use_accuracy"].any()


def test_too_fast_is_a_strict_threshold():
    durations = [[2999.0, 3000.0] + [5000.0] * 4, [5000.0] * 6]
    tasks_frame, conditions = _frames(*_complete("P1", durations))
    scored, report = exclusions.apply(tasks_frame, conditions)
    assert list(scored.loc[scored["duration_ms"] == 2999.0, "use_accuracy"]) == [False]
    assert list(scored.loc[scored["duration_ms"] == 3000.0, "use_accuracy"]) == [True]
    assert _by_rule(report)["too_fast"].n_rows == 1


def test_a_missing_duration_is_not_counted_as_too_fast():
    """Unknown is not fast. Sweeping nulls into too_fast would throw away answers that are fine."""
    durations = [[None] + [5000.0] * 5, [5000.0] * 6]
    tasks_frame, conditions = _frames(*_complete("P1", durations))
    scored, report = exclusions.apply(tasks_frame, conditions)
    missing = scored[scored["duration_ms"].isna()]
    assert missing["use_accuracy"].all(), "its answer still counts"
    assert not missing["use_timing"].any(), "its duration does not"
    assert _by_rule(report)["too_fast"].n_rows == 0
    assert _by_rule(report)["invalid_timing"].n_rows == 1


def test_a_flagged_duration_keeps_its_accuracy_but_not_its_timing():
    rows, sessions = _complete("P1")
    rows[0]["duration_invalid"] = "clock_reset"
    tasks_frame, conditions = _frames(rows, sessions)
    scored, _report = exclusions.apply(tasks_frame, conditions)
    flagged = scored[scored["duration_invalid"].notna()]
    assert flagged["use_accuracy"].all()
    assert not flagged["use_timing"].any()


def test_the_duration_trim_is_pooled_across_conditions():
    """A per-condition trim removes a different number of rows from each condition and can create a
    difference by itself. Here every long duration is in the interactive condition."""
    participants = [f"P{n}" for n in range(10)]
    rows, sessions = [], []
    for index, participant in enumerate(participants):
        static = [4000.0 + index * 10 + n for n in range(exclusions.SCORED_TASKS)]
        interactive = [9000.0 + index * 100 + n for n in range(exclusions.SCORED_TASKS)]
        more_rows, more_sessions = _complete(participant, [static, interactive])
        rows += more_rows
        sessions += more_sessions
    tasks_frame, conditions = _frames(rows, sessions)
    scored, _report = exclusions.apply(tasks_frame, conditions)

    cutoff = tasks_frame["duration_ms"].quantile(exclusions.TOP_TRIM_QUANTILE)
    trimmed = scored[~scored["use_timing"]]
    assert (trimmed["duration_ms"] > cutoff).all()
    assert set(trimmed["condition"]) == {"interactive"}
    static_cutoff = tasks_frame.loc[tasks_frame["condition"] == "static", "duration_ms"].quantile(
        0.99
    )
    static_above_own = scored[
        (scored["condition"] == "static") & (scored["duration_ms"] > static_cutoff)
    ]
    assert static_above_own["use_timing"].all(), "a per-condition trim would have removed these"


def test_each_row_is_counted_by_one_rule_only():
    durations = [[1000.0] + [5000.0] * 5, [None] + [5000.0] * 5]
    tasks_frame, conditions = _frames(*_complete("P1", durations))
    _scored, report = exclusions.apply(tasks_frame, conditions)
    rows_named = [row for e in report if e.kind != "report" for row in e.ids if ":" in row]
    assert len(rows_named) == len(set(rows_named))


def test_a_degraded_session_is_reported_not_excluded():
    rows, sessions = _complete("P1")
    sessions[0]["degraded"] = True
    tasks_frame, conditions = _frames(rows, sessions)
    scored, report = exclusions.apply(tasks_frame, conditions)
    assert scored["use_accuracy"].all() and scored["use_timing"].all()
    assert _by_rule(report)["degraded_session"].ids == ("P1-s0",)


def test_the_rules_run_in_the_pre_registered_order():
    assert [e.rule for e in exclusions.apply(*_frames(*_complete("P1")))[1]] == [
        "incomplete_session",
        "too_fast",
        "invalid_timing",
        "top_one_percent",
        "degraded_session",
    ]


# --- RQ2 coding harness -------------------------------------------------------------------------


def _units(n_per_condition=10):
    rows = []
    for condition in ("static", "interactive"):
        for n in range(n_per_condition):
            rows.append(
                {
                    "participant_id": f"P{n}",
                    "session_id": f"{condition}-{n}",
                    "condition": condition,
                    "form": "A",
                    "task_id": "T1",
                    "justification": f"reason {condition} {n}",
                }
            )
    return coding.build_units(rows)


def test_the_coding_sheet_leaks_nothing_that_identifies_the_condition(tmp_path):
    units = _units()
    path = tmp_path / "sheet.csv"
    coding.write_sheet(units, path)
    sheet = pd.read_csv(path, dtype=str)
    assert list(sheet.columns) == list(coding.SHEET_COLUMNS)
    raw = path.read_text(encoding="utf-8")
    for unit in units:
        assert unit.session_id not in raw.replace(unit.justification, "")
        assert unit.participant_id not in raw.replace(unit.justification, "")


def test_unit_ids_are_stable_and_opaque():
    assert coding.unit_id("session-1", "T1") == coding.unit_id("session-1", "T1")
    assert coding.unit_id("session-1", "T1") != coding.unit_id("session-1", "T2")
    uid = coding.unit_id("11111111-2222", "T1")
    assert len(uid) == 16 and "1111" not in uid


def test_the_shuffle_is_seeded_and_independent_of_input_order():
    units = _units()
    first = [u.unit_id for u in coding.shuffled(units)]
    assert first == [u.unit_id for u in coding.shuffled(list(reversed(units)))]
    assert first != [u.unit_id for u in coding.shuffled(units, seed=1)]


def test_the_shuffle_breaks_the_condition_blocks():
    """Units arrive condition-blocked. A sheet in that order lets a coder infer condition."""
    conditions = [u.condition for u in coding.shuffled(_units(20))]
    switches = sum(a != b for a, b in zip(conditions, conditions[1:], strict=False))
    assert switches > 5


def test_the_double_coded_sample_is_stratified_by_condition():
    units = _units(n_per_condition=12)
    sample = coding.double_coded_sample(units)
    by_condition = {
        c: sum(u.unit_id in sample for u in units if u.condition == c)
        for c in ("static", "interactive")
    }
    assert by_condition == {"static": math.ceil(12 * 0.2), "interactive": math.ceil(12 * 0.2)}
    assert sample == coding.double_coded_sample(list(reversed(units))), "seeded"


def test_a_task_answered_twice_is_refused():
    rows = [
        {
            "participant_id": "P1",
            "session_id": "s",
            "condition": "static",
            "form": "A",
            "task_id": "T1",
            "justification": text,
        }
        for text in ("one", "two")
    ]
    with pytest.raises(coding.CodingError, match="answered twice"):
        coding.build_units(rows)


def _completed(path: Path, rows: list[tuple]):
    path.write_text(
        "unit_id,justification,cites_values,compares_series,notes_uncertainty\n"
        + "".join(",".join(str(v) for v in row) + "\n" for row in rows),
        encoding="utf-8",
    )


@pytest.mark.parametrize(
    ("rows", "match"),
    [
        ([("u1", "t", 2, 0, 0)], "must be 0 or 1"),
        ([("u1", "t", "", 0, 0)], "must be 0 or 1"),
        ([("u1", "t", 1, 0, 0), ("u1", "t", 1, 0, 0)], "coded twice"),
        ([("u9", "t", 1, 0, 0)], "not in this study"),
        ([], "uncoded"),
    ],
)
def test_an_unusable_coding_sheet_is_refused(tmp_path, rows, match):
    path = tmp_path / "coded.csv"
    _completed(path, rows)
    with pytest.raises(coding.CodingError, match=match):
        coding.read_sheet(path, expected_ids={"u1"})


def test_depth_is_the_sum_of_the_two_codes():
    """notes_uncertainty was dropped (docs/grading-rules.md, section 1 item 5): 0-2, not 0-3."""
    assert coding.CODES == ("cites_values", "compares_series")
    assert coding.depth({"cites_values": 1, "compares_series": 1}) == 2
    assert coding.depth({"cites_values": 1, "compares_series": 1, "notes_uncertainty": 1}) == 2


def test_a_sheet_that_still_carries_the_dropped_code_loads_and_it_is_ignored(tmp_path):
    """The study's RQ2 sheets were written with a notes_uncertainty column and keep it, unreviewed.
    Whatever it holds, even a blank or a stray value, is never read."""
    path = tmp_path / "coded.csv"
    _completed(path, [("u1", "t", 1, 0, ""), ("u2", "t", 0, 1, "x")])
    codes = coding.read_sheet(path, expected_ids={"u1", "u2"})
    assert codes == {
        "u1": {"cites_values": 1, "compares_series": 0},
        "u2": {"cites_values": 0, "compares_series": 1},
    }


def test_kappa_for_perfect_agreement_is_one():
    assert coding.cohens_kappa([1, 0, 1, 0], [1, 0, 1, 0]) == 1.0


def test_kappa_at_chance_is_zero():
    assert coding.cohens_kappa([1, 1, 0, 0], [1, 0, 1, 0]) == 0.0


def test_kappa_matches_a_hand_computed_value():
    # observed 0.7; p1 = 0.6, p2 = 0.5, so expected = 0.6*0.5 + 0.4*0.5 = 0.5; (0.7-0.5)/0.5 = 0.4
    first = [1, 1, 1, 0, 0, 0, 1, 0, 1, 1]
    second = [1, 1, 0, 0, 0, 1, 1, 0, 1, 0]
    assert coding.cohens_kappa(first, second) == pytest.approx(0.4)


def test_kappa_is_undefined_when_neither_rater_varies():
    """Realistic for a rare code on ~60 units. It must read as undefined, not as a number."""
    value = coding.cohens_kappa([0, 0, 0, 0], [0, 0, 0, 0])
    assert math.isnan(value)
    assert coding.format_kappa(value) == "undefined (no variance)"


def test_kappa_is_reported_per_code_with_prevalence():
    primary = {
        "a": {"cites_values": 1, "compares_series": 0},
        "b": {"cites_values": 0, "compares_series": 0},
    }
    report = coding.kappa_report(primary, primary)
    assert set(report) == {"cites_values", "compares_series"}
    assert report["cites_values"]["kappa"] == 1.0
    assert report["cites_values"]["prevalence"] == 0.5
    assert math.isnan(report["compares_series"]["kappa"]), "no variance: undefined, not a number"


# --- The scripts, end to end --------------------------------------------------------------------


def test_scoring_and_coding_run_end_to_end_from_an_export(tmp_path, monkeypatch, capsys):
    """export -> score_study -> code_justifications sheets -> (coders) -> kappa -> depth.

    The pre-registered two-coder procedure. The study runs with one grader (`SINGLE_GRADER`,
    2026-11-11); this keeps the two-coder path working for anyone who restores it.
    """
    monkeypatch.setattr(coding, "SINGLE_GRADER", None)
    logs = tmp_path / "logs"
    run_session(logs, _participant_for("static", "A"), correct_answer)
    run_session(logs, _participant_for("interactive", "B"), wrong_answer)
    records = study_logging.read_all(logs)

    export_logs = _script("export_logs")
    monkeypatch.setattr(export_logs.study_logging, "read_all", lambda: records)
    events_csv = tmp_path / "events.csv"
    monkeypatch.setattr("sys.argv", ["export_logs", "--out", str(events_csv)])
    assert export_logs.main() == 0

    derived = tmp_path / "derived"
    score_study = _script("score_study")
    assert score_study.main(["--events", str(events_csv), "--out", str(derived)]) == 0
    printed = capsys.readouterr().out
    assert "Exclusions" in printed and "Accuracy, RQ1" in printed and "Paas" in printed
    assert "About you: the sample" in printed
    about = pd.read_csv(derived / "participants.csv", dtype={"participant_id": str})
    assert sorted(about["participant_id"]) == sorted(
        [_participant_for("static", "A"), _participant_for("interactive", "B")]
    )

    assert "4 T1 answers are not coded yet" in printed
    scored = pd.read_csv(derived / "tasks.csv", dtype={"participant_id": str})
    assert len(scored) == 24
    assert scored.loc[scored["task_id"] == "T1", "correct"].isna().all()
    conditions = pd.read_csv(derived / "conditions.csv")
    assert conditions["prop_correct"].isna().all(), "no RQ1 proportion before T1 is coded"

    coding_dir = tmp_path / "coding"
    code = _script("code_justifications")
    tasks_arg = ["--tasks", str(derived / "tasks.csv"), "--out", str(coding_dir)]

    # T1's rubric: both coders code every description, blind.
    assert code.main(["rubric-sheets", *tasks_arg]) == 0
    first = pd.read_csv(coding_dir / "rubric_coder1.csv", dtype=str)
    second = pd.read_csv(coding_dir / "rubric_coder2.csv", dtype=str)
    assert list(first.columns) == list(coding.RUBRIC_SHEET_COLUMNS)
    assert len(first) == len(second) == 4
    assert set(first["unit_id"]) == set(second["unit_id"])
    for sheet in (first, second):
        good = sheet["description"].isin(GOOD_T1.values())
        for field in ("a", "b", "c"):
            sheet[field] = good.map({True: "1", False: "0"})
        sheet["contradicts"] = "0"
    # One disagreement, for the settling step.
    disputed = first.loc[first["description"].isin(GOOD_T1.values()), "unit_id"].iloc[0]
    second.loc[second["unit_id"] == disputed, "c"] = "0"
    first.to_csv(coding_dir / "rubric_coder1.csv", index=False)
    second.to_csv(coding_dir / "rubric_coder2.csv", index=False)

    assert code.main(["rubric", *tasks_arg]) == 1, "an unsettled disagreement stops scoring"
    out = capsys.readouterr()
    assert "Rubric agreement over 4" in out.out and "1 disagreements" in out.out
    assert "not settled yet" in out.err
    disagreements = pd.read_csv(coding_dir / "rubric_disagreements.csv", dtype=str)
    assert list(disagreements["unit_id"]) == [disputed]
    settled = disagreements[["unit_id"]].assign(a="1", b="1", c="1", contradicts="0")
    settled.to_csv(coding_dir / "rubric_settled.csv", index=False)
    assert code.main(["rubric", *tasks_arg]) == 0
    assert "2 of 4 correct" in capsys.readouterr().out
    written = pd.read_csv(coding_dir / "rubric_verdicts.csv", dtype=str)
    assert list(written.columns) == list(coding.VERDICT_COLUMNS)
    assert sorted(written["parts"]) == ["0", "0", "3", "3"]

    verdicts = str(coding_dir / "rubric_verdicts.csv")
    args = ["--events", str(events_csv), "--out", str(derived), "--rubric", verdicts]
    assert score_study.main(args) == 0
    assert "not coded yet" not in capsys.readouterr().out
    scored = pd.read_csv(derived / "tasks.csv", dtype={"participant_id": str})
    by_participant = scored.groupby("participant_id")["correct"].mean().to_dict()
    assert by_participant == {
        _participant_for("static", "A"): 1.0,
        _participant_for("interactive", "B"): 0.0,
    }

    assert code.main(["sheets", *tasks_arg]) == 0
    # T1's description is its RQ2 unit, in place of a justification.
    rq2 = pd.read_csv(coding_dir / "coder1.csv", dtype=str)
    assert set(GOOD_T1.values()) | {BAD_T1} <= set(rq2["justification"])

    # Stand in for the coders: fill both sheets identically.
    for name in ("coder1.csv", "coder2.csv"):
        sheet = pd.read_csv(coding_dir / name, dtype=str)
        sheet["cites_values"] = "1"
        sheet["compares_series"] = ["0", "1"] * (len(sheet) // 2) + ["0"] * (len(sheet) % 2)
        sheet.to_csv(coding_dir / name, index=False)

    assert code.main(["kappa", *tasks_arg]) == 0
    assert "undefined (no variance)" in capsys.readouterr().out
    assert code.main(["depth", *tasks_arg]) == 0
    depth = pd.read_csv(coding_dir / "depth.csv")
    assert len(depth) == 24
    assert set(depth["depth"]) <= {1, 2}


def _fill_rubric(sheet: pd.DataFrame) -> pd.DataFrame:
    """One grader, by docs/grading-rules.md: GOOD_T1 states all three parts. BAD_T1 ("stayed
    about the same the whole time") contradicts (a) and (b), and "about the same" earns (c),
    ended close."""
    good = sheet["description"].isin(GOOD_T1.values())
    return sheet.assign(
        a=good.map({True: "1", False: "0"}),
        b=good.map({True: "1", False: "0"}),
        c="1",
        contradicts=good.map({True: "0", False: "1"}),
    )


def test_one_grader_runs_end_to_end_with_no_second_sheet_and_no_kappa(
    tmp_path, monkeypatch, capsys
):
    """The study's procedure since 2026-11-11: one sheet each, verdicts straight from the one
    rubric sheet, the parts score through to tasks.csv and the report, kappa refused, and depth
    reported per code with and without T1."""
    assert coding.SINGLE_GRADER, "the study declares one grader"
    logs = tmp_path / "logs"
    run_session(logs, _participant_for("static", "A"), correct_answer)
    run_session(logs, _participant_for("interactive", "B"), wrong_answer)
    records = study_logging.read_all(logs)

    export_logs = _script("export_logs")
    monkeypatch.setattr(export_logs.study_logging, "read_all", lambda: records)
    events_csv = tmp_path / "events.csv"
    monkeypatch.setattr("sys.argv", ["export_logs", "--out", str(events_csv)])
    assert export_logs.main() == 0
    derived = tmp_path / "derived"
    score_study = _script("score_study")
    assert score_study.main(["--events", str(events_csv), "--out", str(derived)]) == 0
    capsys.readouterr()

    coding_dir = tmp_path / "coding"
    code = _script("code_justifications")
    tasks_arg = ["--tasks", str(derived / "tasks.csv"), "--out", str(coding_dir)]

    assert code.main(["rubric-sheets", *tasks_arg]) == 0
    assert "One grader" in capsys.readouterr().out
    assert (coding_dir / "rubric_coder1.csv").exists()
    assert not (coding_dir / "rubric_coder2.csv").exists(), "no second coder's sheet"
    sheet = pd.read_csv(coding_dir / "rubric_coder1.csv", dtype=str)
    _fill_rubric(sheet).to_csv(coding_dir / "rubric_coder1.csv", index=False)

    assert code.main(["rubric", *tasks_arg]) == 0
    out = capsys.readouterr().out
    assert "nothing to settle" in out and "kappa" not in out
    assert "2 of 4 correct" in out
    assert "0 parts: 0, 1 parts: 2, 2 parts: 0, 3 parts: 2" in out
    assert not (coding_dir / "rubric_disagreements.csv").exists()

    verdicts = str(coding_dir / "rubric_verdicts.csv")
    args = ["--events", str(events_csv), "--out", str(derived), "--rubric", verdicts]
    assert score_study.main(args) == 0
    printed = capsys.readouterr().out
    assert "not coded yet" not in printed
    assert study_report.T1_PARTS_TITLE in printed
    scored = pd.read_csv(derived / "tasks.csv", dtype={"participant_id": str})
    t1 = scored[scored["task_id"] == "T1"]
    parts_by_participant = t1.groupby("participant_id")["t1_parts"].agg(set).to_dict()
    assert parts_by_participant == {
        _participant_for("static", "A"): {3},
        _participant_for("interactive", "B"): {1},
    }
    assert scored.loc[scored["task_id"] != "T1", "t1_parts"].isna().all()

    assert code.main(["sheets", *tasks_arg]) == 0
    assert "No second coder's sheet" in capsys.readouterr().out
    assert not (coding_dir / "coder2.csv").exists()
    sheet = pd.read_csv(coding_dir / "coder1.csv", dtype=str)
    sheet = sheet.assign(
        cites_values="1",
        compares_series=sheet["justification"]
        .isin([*GOOD_T1.values(), BAD_T1])
        .map({True: "1", False: "0"}),
    )
    sheet.to_csv(coding_dir / "coder1.csv", index=False)

    assert code.main(["kappa", *tasks_arg]) == 1
    assert "Cannot compute kappa: one grader" in capsys.readouterr().err

    assert code.main(["depth", *tasks_arg]) == 0
    printed = capsys.readouterr().out
    assert "without T1" in printed and "compares_series" in printed
    assert "notes_uncertainty" not in printed, "dropped (docs/grading-rules.md, section 1 item 5)"
    coded = pd.read_csv(coding_dir / "depth.csv")
    table = code.depth_by_code(coded)
    # compares_series was given to the T1 descriptions alone, so it vanishes without them.
    assert (table.loc["all units", "compares_series"] > 0).all()
    assert (table.loc["without T1", "compares_series"] == 0).all()
    assert (table.loc["without T1", "n"] == 10).all(), "five justifications per condition"


# --- Reinstated participants (the participant 19 deviation) ----------------------------------


def _tasks_with_a_reinstated_participant(path: Path) -> Path:
    """A scored tasks.csv: P1 kept by the exclusions, and 19 taken out by them (as the empty
    duplicate session does), each with a T1 description and a T2 justification per condition."""
    rows = []
    for participant, usable in (("P1", True), (exclusions.REINSTATED[0], False)):
        for condition, form in (("static", "A"), ("interactive", "B")):
            session = f"{participant}-{condition}"
            rows += [
                {
                    "participant_id": participant,
                    "session_id": session,
                    "condition": condition,
                    "form": form,
                    "task_id": "T1",
                    "kind": "describe",
                    "answer": f"description by {participant}, {condition}",
                    "justification": None,
                    "use_accuracy": usable,
                },
                {
                    "participant_id": participant,
                    "session_id": session,
                    "condition": condition,
                    "form": form,
                    "task_id": "T2",
                    "kind": "rank",
                    "answer": "India",
                    "justification": f"because, by {participant}, {condition}",
                    "use_accuracy": usable,
                },
            ]
    pd.DataFrame(rows).to_csv(path, index=False)
    return path


def _grade(path: Path, fields: dict[str, str]) -> None:
    sheet = pd.read_csv(path, dtype=str)
    sheet.assign(**fields).to_csv(path, index=False)


def test_a_reinstated_participant_is_graded_on_sheets_of_their_own(tmp_path, capsys):
    code = _script("code_justifications")
    tasks_csv = _tasks_with_a_reinstated_participant(tmp_path / "tasks.csv")
    out = tmp_path / "coding"
    args = ["--tasks", str(tasks_csv), "--out", str(out)]
    reinstated = exclusions.REINSTATED[0]

    assert code.main(["sheets", *args]) == 0
    assert code.main(["rubric-sheets", *args]) == 0
    main_text = (out / "coder1.csv").read_text(encoding="utf-8")
    assert f"by {reinstated}," not in main_text, "the main sheet holds only kept answers"

    assert code.main(["reinstated-sheets", *args]) == 0
    own = pd.read_csv(out / f"coder1_p{reinstated}.csv", dtype=str)
    own_rubric = pd.read_csv(out / f"rubric_coder1_p{reinstated}.csv", dtype=str)
    assert len(own) == 4 and own["justification"].str.contains(f"by {reinstated},").all()
    assert len(own_rubric) == 2
    assert list(own_rubric.columns) == list(coding.RUBRIC_SHEET_COLUMNS)
    key = pd.read_csv(out / f"key_p{reinstated}.csv", dtype=str)
    assert set(key["participant_id"]) == {reinstated}
    capsys.readouterr()

    assert code.main(["reinstated-sheets", *args]) == 1
    assert "never overwritten" in capsys.readouterr().err

    rubric_ones = {"a": "1", "b": "1", "c": "1", "contradicts": "0"}
    _grade(out / "rubric_coder1.csv", rubric_ones)
    _grade(out / f"rubric_coder1_p{reinstated}.csv", {**rubric_ones, "c": "0"})
    assert code.main(["rubric", *args]) == 0
    printed = capsys.readouterr().out
    assert f"participant {reinstated} deviation" in printed and "2 of 4 correct" in printed
    verdicts = coding.read_verdicts(out / "rubric_verdicts.csv")
    assert verdicts[(f"{reinstated}-static", "T1")] is False
    assert verdicts[("P1-static", "T1")] is True

    codes = {"cites_values": "1", "compares_series": "0"}
    _grade(out / "coder1.csv", codes)
    _grade(out / f"coder1_p{reinstated}.csv", codes)
    assert code.main(["depth", *args]) == 0
    coded = pd.read_csv(out / "depth.csv", dtype={"participant_id": str})
    assert coded.groupby("participant_id").size().to_dict() == {"P1": 4, reinstated: 4}
    assert set(coded.columns) == {*coding.KEY_COLUMNS, *coding.CODES, "depth"}


def test_rubric_and_depth_refuse_without_the_reinstated_sheets(tmp_path, capsys):
    """Never quietly scored without them; and a refusal leaves the verdicts as they were."""
    code = _script("code_justifications")
    tasks_csv = _tasks_with_a_reinstated_participant(tmp_path / "tasks.csv")
    out = tmp_path / "coding"
    args = ["--tasks", str(tasks_csv), "--out", str(out)]
    for step in ("sheets", "rubric-sheets"):
        assert code.main([step, *args]) == 0
    _grade(out / "rubric_coder1.csv", {"a": "1", "b": "1", "c": "1", "contradicts": "0"})
    _grade(out / "coder1.csv", {"cites_values": "1", "compares_series": "1"})
    (out / "rubric_verdicts.csv").write_text("earlier verdicts\n", encoding="utf-8")
    capsys.readouterr()

    assert code.main(["rubric", *args]) == 1
    assert "reinstated-sheets" in capsys.readouterr().err
    assert (out / "rubric_verdicts.csv").read_text(encoding="utf-8") == "earlier verdicts\n"
    assert code.main(["depth", *args]) == 1
    assert "reinstated-sheets" in capsys.readouterr().err


def test_no_reinstated_sheets_when_the_rules_keep_the_participant(tmp_path, capsys):
    code = _script("code_justifications")
    tasks_csv = _tasks_with_a_reinstated_participant(tmp_path / "tasks.csv")
    frame = pd.read_csv(tasks_csv)
    frame.assign(use_accuracy=True).to_csv(tasks_csv, index=False)
    out = tmp_path / "coding"
    assert code.main(["reinstated-sheets", "--tasks", str(tasks_csv), "--out", str(out)]) == 0
    assert "No reinstated participant" in capsys.readouterr().out
    assert not out.exists() or not list(out.glob("*_p*.csv"))


# --- T1's rubric ---------------------------------------------------------------------------------


def _rubric_units():
    rows = [
        {
            "participant_id": f"P{n}",
            "session_id": f"s{n}",
            "condition": ("static", "interactive")[n % 2],
            "form": "AB"[n % 2],
            "task_id": "T1",
            "kind": "describe",
            "answer": f"description {n}",
            "justification": None,
        }
        for n in range(4)
    ]
    # A multiple-choice row is not a rubric unit, and a skipped description is not coded.
    rows.append({**rows[0], "session_id": "s9", "task_id": "T2", "kind": "rank", "answer": "x"})
    rows.append({**rows[0], "session_id": "s8", "answer": None})
    return coding.build_rubric_units(rows)


def _fields(a=1, b=1, c=1, contradicts=0):
    return {"a": a, "b": b, "c": c, "contradicts": contradicts}


def test_rubric_units_are_the_written_descriptions_only():
    units = _rubric_units()
    assert sorted(u.session_id for u in units) == ["s0", "s1", "s2", "s3"]
    assert {u.justification for u in units} == {f"description {n}" for n in range(4)}


def test_the_rubric_sheet_is_blind_and_prints_each_forms_parts(tmp_path):
    units = _rubric_units()
    path = tmp_path / "rubric.csv"
    coding.write_rubric_sheet(units, path)
    sheet = pd.read_csv(path, dtype=str, keep_default_na=False)
    assert list(sheet.columns) == list(coding.RUBRIC_SHEET_COLUMNS)
    text = path.read_text(encoding="utf-8")
    for unit in units:
        for leaked in (unit.participant_id, unit.session_id, unit.condition):
            assert leaked not in text
    by_text = sheet.set_index("description")
    assert by_text.loc["description 0", "part_a"] == keys.rubric_parts("A")["a"]
    assert by_text.loc["description 1", "part_b"] == keys.rubric_parts("B")["b"]
    assert (sheet[list(coding.RUBRIC_FIELDS)] == "").all().all()


def test_a_description_is_correct_only_with_all_three_parts_and_no_contradiction():
    assert coding.rubric_correct(_fields()) is True
    for missing in ("a", "b", "c"):
        assert coding.rubric_correct(_fields(**{missing: 0})) is False, missing
    assert coding.rubric_correct(_fields(contradicts=1)) is False


def test_settling_uses_agreement_where_there_is_one_and_refuses_what_is_open():
    first = {"u1": _fields(), "u2": _fields(), "u3": _fields(c=0)}
    second = {"u1": _fields(), "u2": _fields(b=0), "u3": _fields(c=0)}
    assert coding.disagreements(first, second) == ["u2"]
    with pytest.raises(coding.CodingError, match="1 rubric disagreements are not settled"):
        coding.settle(first, second, {})
    verdicts = coding.settle(first, second, {"u2": _fields(contradicts=1)})
    assert verdicts == {"u1": True, "u2": False, "u3": False}
    with pytest.raises(coding.CodingError, match="agreed on"):
        coding.settle(first, second, {"u2": _fields(), "u1": _fields(a=0)})
    with pytest.raises(coding.CodingError, match="same units"):
        coding.disagreements(first, {"u1": _fields()})


def test_rubric_kappa_is_reported_per_field():
    first = {"u1": _fields(), "u2": _fields(a=0), "u3": _fields()}
    report = coding.kappa_report(first, first, coding.RUBRIC_FIELDS)
    assert set(report) == set(coding.RUBRIC_FIELDS)
    assert report["a"]["kappa"] == 1.0
    assert math.isnan(report["contradicts"]["kappa"])


def test_verdicts_round_trip_and_an_absent_file_means_nothing_coded(tmp_path):
    units = _rubric_units()
    coded = {
        "s0": _fields(),
        "s1": _fields(c=0),
        "s2": _fields(),
        "s3": _fields(a=0, b=0, contradicts=1),
    }
    fields = {u.unit_id: coded[u.session_id] for u in units}
    path = tmp_path / "verdicts.csv"
    coding.write_verdicts(units, fields, path)
    assert coding.read_verdicts(path) == {
        ("s0", "T1"): True,
        ("s1", "T1"): False,
        ("s2", "T1"): True,
        ("s3", "T1"): False,
    }
    assert coding.read_parts(path) == {
        ("s0", "T1"): 3,
        ("s1", "T1"): 2,
        ("s2", "T1"): 3,
        ("s3", "T1"): 1,
    }
    assert coding.read_verdicts(tmp_path / "missing.csv") == {}
    assert coding.read_parts(tmp_path / "missing.csv") == {}


def test_a_verdicts_file_without_parts_is_refused_not_read_as_zeros(tmp_path):
    path = tmp_path / "verdicts.csv"
    path.write_text("session_id,task_id,correct\ns0,T1,1\n", encoding="utf-8")
    assert coding.read_verdicts(path) == {("s0", "T1"): True}
    with pytest.raises(coding.CodingError, match="no parts column"):
        coding.read_parts(path)


def test_the_parts_score_counts_the_parts_credited():
    assert coding.parts_score(_fields()) == 3
    assert coding.parts_score(_fields(b=0)) == 2
    assert coding.parts_score(_fields(a=0, b=0, c=0)) == 0
    assert coding.parts_score(_fields(a=0, contradicts=1)) == 2, "G4 already zeroes the part"


def test_a_contradiction_with_every_part_credited_is_a_grading_slip(tmp_path):
    """docs/grading-rules.md G4: a contradicted part scores 0, so contradicts with a, b and c all
    1 cannot be right, on a coder's sheet or a settled one."""
    units = _rubric_units()
    ids = {u.unit_id for u in units}
    path = tmp_path / "rubric.csv"
    coding.write_rubric_sheet(units, path)
    sheet = pd.read_csv(path, dtype=str).assign(a="1", b="1", c="1", contradicts="0")
    sheet.to_csv(path, index=False)
    assert len(coding.read_rubric_sheet(path, ids)) == 4
    sheet.loc[0, "contradicts"] = "1"
    sheet.to_csv(path, index=False)
    with pytest.raises(coding.CodingError, match="G4"):
        coding.read_rubric_sheet(path, ids)
    settled = tmp_path / "settled.csv"
    settled.write_text(f"unit_id,a,b,c,contradicts\n{sheet.loc[0, 'unit_id']},1,1,1,1\n")
    with pytest.raises(coding.CodingError, match="G4"):
        coding.read_settled(settled, ids)


def test_t1_parts_reach_the_task_rows_and_a_skipped_description_scores_zero(tmp_path):
    def skip_t1_in_b(form, task_id):
        return None if (form, task_id) == ("B", "T1") else correct_answer(form, task_id)

    run_session(tmp_path, _participant_for("static", "A"), skip_t1_in_b)
    events = reshape.events_frame(study_logging.read_all(tmp_path))
    coded = {key: 2 for key in coders(events)}
    tasks_frame = reshape.tidy_tasks(events, rubric=coders(events), parts=coded)
    t1 = tasks_frame[tasks_frame["task_id"] == "T1"].set_index("form")
    assert t1.loc["A", "t1_parts"] == 2, "the coded value"
    assert t1.loc["B", "t1_parts"] == 0, "a skipped description scores 0, as in the primary"
    assert tasks_frame.loc[tasks_frame["task_id"] != "T1", "t1_parts"].isna().all()

    uncoded = reshape.tidy_tasks(events)
    t1 = uncoded[uncoded["task_id"] == "T1"].set_index("form")
    assert pd.isna(t1.loc["A", "t1_parts"]), "uncoded is missing, never 0"
    assert t1.loc["B", "t1_parts"] == 0


def test_the_t1_parts_table_counts_each_score_by_condition(tmp_path):
    run_session(tmp_path, _participant_for("static", "A"), correct_answer)
    events = reshape.events_frame(study_logging.read_all(tmp_path))
    rubric = coders(events)
    parts = dict(zip(sorted(rubric), (3, 1), strict=True))
    tasks_frame = reshape.tidy_tasks(events, rubric=rubric, parts=parts)
    conditions = reshape.tidy_conditions(events, tasks_frame)
    scored, _excluded = exclusions.apply(tasks_frame, conditions)
    table = study_report.t1_parts(scored)
    assert set(table.index) == {"static", "interactive"}
    assert table["count"].tolist() == [1, 1]
    assert sorted(table["mean"].tolist()) == [1.0, 3.0]
    assert table[["n_0", "n_1", "n_2", "n_3"]].sum().tolist() == [0, 1, 0, 1]


def test_score_study_refuses_a_key_that_does_not_check_out(tmp_path, monkeypatch, capsys):
    score_study = _script("score_study")
    monkeypatch.setattr(score_study.keys, "EXPECTED", {**keys.EXPECTED, ("A", "T1"): "2"})
    assert score_study.main(["--out", str(tmp_path)]) == 1
    assert "answer key does not check out" in capsys.readouterr().err
    assert not list(tmp_path.iterdir()), "nothing may be written against a wrong key"


def test_the_report_renders_every_section(tmp_path):
    run_session(tmp_path, _participant_for("static", "A"), correct_answer)
    _events, tasks_frame, conditions = _score(tmp_path)
    scored, excluded = exclusions.apply(tasks_frame, conditions)
    text = study_report.render(scored, conditions, excluded)
    for title in (
        "Exclusions",
        "Accuracy, RQ1",
        "by item and chart type",
        study_report.T1_PARTS_TITLE,
        "Mental effort",
        "Time on task",
    ):
        assert title in text


# --- Skips and the survey (study-design.md sections 6.1 and 7, 2026-09-21) -----------------------


def test_a_skip_is_incorrect_in_the_primary_and_excluded_from_the_secondary(tmp_path):
    """Primary scores a skip as incorrect (out of six, T1-T6); the secondary drops it."""

    def skip_t1(form, task_id):
        return None if task_id == "T1" else correct_answer(form, task_id)

    run_session(tmp_path, _participant_for("static", "A"), skip_t1)
    # Uncoded: a skipped description needs no coder to score incorrect.
    _events, tasks_frame, conditions = _score(tmp_path, coded=False)

    skipped = tasks_frame[tasks_frame["task_id"] == "T1"]
    assert skipped["skipped_answer"].all()
    assert (skipped["correct"] == False).all(), "a skip is incorrect under the primary rule"  # noqa: E712
    assert len(tasks_frame) == 12, "a skip is still an answer record"
    assert set(conditions["prop_correct"]) == {5 / 6}
    assert set(conditions["prop_correct_answered"]) == {1.0}
    assert set(conditions["n_skipped"]) == {1}


def test_every_item_counts_towards_the_rq1_score(tmp_path):
    """Section 7: every item is an RQ1 item. The old bank's gap item was reported on its own; the
    crossing item, T6, has a secondary score too, but a wrong T6 lowers accuracy like any other."""

    def wrong_t6(form, task_id):
        return wrong_answer(form, task_id) if task_id == "T6" else correct_answer(form, task_id)

    run_session(tmp_path, _participant_for("static", "A"), wrong_t6)
    _events, tasks_frame, conditions = _score(tmp_path)

    assert set(conditions["prop_correct"]) == {5 / 6}
    scored, _excluded = exclusions.apply(tasks_frame, conditions)
    assert set(study_report.accuracy(scored)["mean"]) == {5 / 6}


def test_the_crossing_item_carries_its_adjacent_band_secondary(tmp_path):
    """Section 7: T6 is also scored with adjacent-band credit, beside the strict score and never in
    the RQ1 proportion. B-T6's key year, 2020, closes its band, so 2021-2024 earns the credit."""

    def late_crossing(form, task_id):
        if (form, task_id) == ("B", "T6"):
            return "2021-2024"
        return correct_answer(form, task_id)

    run_session(tmp_path, _participant_for("static", "B"), late_crossing)
    _events, tasks_frame, conditions = _score(tmp_path)

    crossing = tasks_frame[tasks_frame["kind"] == "crossing"].set_index("form")
    assert not crossing.loc["B", "correct"] and crossing.loc["B", "correct_adjacent"]
    assert crossing.loc["A", "correct"] and crossing.loc["A", "correct_adjacent"]
    others = tasks_frame[tasks_frame["kind"] != "crossing"]
    assert others["correct_adjacent"].isna().all(), "the secondary is for the crossing item only"
    by_form = conditions.set_index("form")["prop_correct"].to_dict()
    assert by_form == {"A": 1.0, "B": 5 / 6}, "the strict score is the one in the RQ1 proportion"

    scored, _excluded = exclusions.apply(tasks_frame, conditions)
    table = study_report.crossing_adjacent(scored)
    assert table.loc[("static", "T6"), ("correct", "mean")] == 0.0
    assert table.loc[("static", "T6"), ("correct_adjacent", "mean")] == 1.0
    assert table.loc[("interactive", "T6"), ("correct", "mean")] == 1.0
    assert "Crossing item, secondary" in study_report.render(scored, conditions, _excluded)


def test_the_item_table_reports_each_item_on_its_chart(tmp_path):
    """Descriptive only (section 7): one row per item, chart type and condition."""
    run_session(tmp_path, _participant_for("interactive", "B"), correct_answer)
    _events, tasks_frame, conditions = _score(tmp_path)
    scored, _excluded = exclusions.apply(tasks_frame, conditions)
    table = study_report.by_item(scored)
    items = {(task_id, chart) for task_id, chart, _kind, _condition in table.index}
    assert items == {(t.task_id, t.chart) for t in tasks.for_form("A")}
    assert (table["correct"] == 1.0).all()
    assert (table["n"] == 1).all()


def test_a_skipped_session_is_not_an_incomplete_one(tmp_path):
    """A skip is a response, not an abandoned session: incomplete_session must not catch it."""
    run_session(tmp_path, _participant_for("static", "A"), lambda form, task_id: None)
    events, tasks_frame, conditions = _score(tmp_path)
    marked, found = exclusions.apply(tasks_frame, conditions)
    rule = next(e for e in found if e.rule == "incomplete_session")
    assert not rule.ids


def test_the_likert_survey_reaches_the_condition_frame(tmp_path):
    run_session(tmp_path, _participant_for("interactive", "A"), correct_answer)
    _events, _tasks, conditions = _score(tmp_path)
    for key in reshape.LIKERT_KEYS:
        assert set(conditions[key]) == {5}


def test_the_report_shows_the_secondary_accuracy_skips_and_survey(tmp_path):
    run_session(tmp_path, _participant_for("static", "B"), correct_answer)
    _events, tasks_frame, conditions = _score(tmp_path)
    marked, found = exclusions.apply(tasks_frame, conditions)
    text = study_report.render(marked, conditions, found)
    assert "skips excluded" in text
    assert "Skipped answers" in text
    assert "Survey a1-a9" in text


def test_the_controls_and_comparison_reach_the_condition_frame_where_they_were_asked(tmp_path):
    """b1-b3 after the interactive condition only, c1-c3 after the second only (section 6.1)."""
    run_session(tmp_path, _participant_for("static", "A"), correct_answer)
    _events, _tasks, conditions = _score(tmp_path)
    rows = conditions.set_index("condition")
    for key in reshape.CONTROLS_KEYS:
        assert rows.loc["interactive", key] == 6 and pd.isna(rows.loc["static", key])
    second = rows.loc["interactive"]  # static first, so interactive second
    assert second["c1"] == "The charts with controls" and second["c3"].startswith("The hover")
    assert all(pd.isna(rows.loc["static", key]) for key in reshape.COMPARISON_KEYS)


def test_reset_view_is_an_interactive_only_event(tmp_path):
    """Reset view sits under the chart in the interactive condition only: counted with the other
    controls, and a manipulation failure if the static condition ever records one."""
    run_session(tmp_path, _participant_for("interactive", "A"), correct_answer)
    records = study_logging.read_all(tmp_path)
    t1 = {
        condition: next(
            r
            for r in records
            if r["event"] == "answer_submit"
            and r["task_id"] == "T1"
            and r["condition"] == condition
        )
        for condition in ("interactive", "static")
    }
    counted = [*records, {**t1["interactive"], "event": "view_reset", "payload": {"previous": {}}}]
    tasks_frame = reshape.tidy_tasks(reshape.events_frame(counted))
    assert tasks_frame["n_view_reset"].sum() == 1
    leaked = [*records, {**t1["static"], "event": "view_reset", "payload": {"previous": {}}}]
    with pytest.raises(reshape.ReshapeError, match="manipulation check"):
        reshape.tidy_tasks(reshape.events_frame(leaked))


def test_about_you_is_one_row_per_participant_with_a_column_per_tool(tmp_path):
    participant = _participant_for("interactive", "B")
    run_session(tmp_path, participant, correct_answer)
    events, _tasks, _conditions = _score(tmp_path)
    frame = reshape.tidy_participants(events)
    assert list(frame.columns) == ["participant_id", *reshape.DEMOGRAPHIC_COLUMNS]
    (row,) = frame.to_dict("records")
    assert row["participant_id"] == participant
    assert row["age"] == 25 and row["role"] == "Graduate student"
    assert "tools: Tableau" in frame.columns and pd.isna(row["tools: Tableau"])


def test_the_report_puts_a7_beside_paas_and_describes_the_sample(tmp_path):
    run_session(tmp_path, _participant_for("static", "B"), correct_answer)
    events, tasks_frame, conditions = _score(tmp_path)
    marked, found = exclusions.apply(tasks_frame, conditions)
    participants = reshape.tidy_participants(events)
    effort = study_report.mental_effort(conditions, {_participant_for("static", "B")})
    assert list(effort.columns.get_level_values(0).unique()) == ["paas", "a7"]
    text = study_report.render(marked, conditions, found, participants)
    for title in ("Chart controls b1-b4", "Comparing the two versions", "About you: the sample"):
        assert title in text
    assert study_report.WORD_OF_MOUTH_TITLE in text
    counts = study_report.comparison(conditions, {_participant_for("static", "B")})
    assert counts.loc[("c1", "The charts with controls"), "n"] == 1
    assert counts.loc[("c2", "No difference"), "n"] == 1
    sample = study_report.about_you(participants, {_participant_for("static", "B")})
    assert sample.loc[("age", "median 25 (range 25-25)"), "n"] == 1
    assert sample.loc[("role", "Graduate student"), "n"] == 1


def test_the_word_of_mouth_sensitivity_leaves_out_e1_yes_only(tmp_path):
    """Section 7 (2026-10-13): the RQ1 primary again without those who answered E1 "Yes". "Not
    sure" and no answer stay in, and the primary itself is untouched."""

    def wrong_t6(form, task_id):
        return wrong_answer(form, task_id) if task_id == "T6" else correct_answer(form, task_id)

    heard = _participant_for("static", "A")
    run_session(tmp_path, heard, correct_answer, about={"heard_details": "Yes"})
    run_session(tmp_path, _participant_for("static", "B"), wrong_t6, about={"heard_details": "No"})
    unsure = {"heard_details": "Not sure"}
    run_session(tmp_path, _participant_for("interactive", "A"), wrong_t6, about=unsure)
    run_session(tmp_path, _participant_for("interactive", "B"), wrong_t6, about={})
    events, tasks_frame, conditions = _score(tmp_path)
    scored, _excluded = exclusions.apply(tasks_frame, conditions)
    participants = reshape.tidy_participants(events)

    table = study_report.word_of_mouth(scored, participants)
    for condition in ("static", "interactive"):
        primary = table.loc[("primary", condition)]
        without = table.loc[("without E1 Yes", condition)]
        assert primary["count"] == 4 and primary["mean"] == pytest.approx((1 + 3 * 5 / 6) / 4)
        assert without["count"] == 3 and without["mean"] == pytest.approx(5 / 6)
    assert study_report.accuracy(scored)["count"].tolist() == [4, 4], "the primary keeps everyone"
    # No About-you records at all: the rule has no one to remove.
    unchanged = study_report.word_of_mouth(scored, None)
    assert unchanged.loc["primary"].equals(unchanged.loc["without E1 Yes"])
    assert heard in set(participants.loc[participants["heard_details"] == "Yes", "participant_id"])


def test_free_text_at_the_end_is_counted_never_printed(tmp_path):
    """E2 and E3 are paraphrased, never quoted (section 6.2): the report counts who wrote one and
    leaves the text to participants.csv."""
    participant = _participant_for("interactive", "B")
    typed = {"confusing": "The key on chart four puzzled me.", "feedback": None}
    run_session(tmp_path, participant, correct_answer, about={**ABOUT, **typed})
    events, tasks_frame, conditions = _score(tmp_path)
    marked, found = exclusions.apply(tasks_frame, conditions)
    participants = reshape.tidy_participants(events)
    assert participants.loc[0, "confusing"] == typed["confusing"]
    sample = study_report.about_you(participants, {participant})
    written = "(written; read the text in participants.csv)"
    assert sample.loc[("confusing", written), "n"] == 1
    assert sample.loc[("feedback", written), "n"] == 0
    assert sample.loc[("feedback", "(skipped)"), "n"] == 1
    assert typed["confusing"] not in study_report.render(marked, conditions, found, participants)
