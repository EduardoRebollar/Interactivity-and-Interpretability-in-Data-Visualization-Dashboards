"""Tests for the session as a participant actually experiences it.

This file exists because the participant-facing layer shipped with no coverage at all and had never
been run. Everything it asserts is something that was, or could silently become, wrong in a way no
other test in the suite would notice:

- a `Stage` with no screen,
- a callback output bound to an id that is not on the screen that triggers it,
- a condition whose log session never gets a `session_end`,
- an event attributed to the wrong condition.

`src.app.step` is the whole session state machine and is driven here directly, with the logger
pointed at a tmp_path so a test run never touches `data/study_logs/`.
"""

from __future__ import annotations

import json
import re
import uuid
from collections import Counter
from pathlib import Path

import pytest
from dash import dcc, html, no_update
from dash.exceptions import PreventUpdate
from plotly.utils import PlotlyJSONEncoder

from src import app, config, consent, db, figures, flow, layout, runtime_data, tasks
from src.flow import SessionState, Stage
from src.logging import SCHEMA_VERSION

pytestmark = pytest.mark.skipif(
    not runtime_data.DEPLOY_CSV.exists(),
    reason="deploy CSV absent; it is committed: git checkout -- data/deploy/coverage.csv",
)

CONSENTED_AT = "2026-09-16T10:00:00.000Z"
# A 1366 x 768 laptop screen, less the browser's own toolbars.
WINDOW = {"width": 1366, "height": 657}
ANSWER_KWARGS = {"answer": "1", "justification": "because the line is higher"}
# A drawn signature: two strokes, comfortably over consent.MIN_POINTS.
SIGNATURE = [[[10 + 4 * i, 40 + (i % 3)] for i in range(12)], [[30, 60], [80, 64], [120, 58]]]
# The About-you fields as the screen hands them over: a question's key, the text beside "Other",
# the age box and its "Prefer not to say", and one entry per row of the tools matrix.
DEMOGRAPHICS = {
    "pointer": "Trackpad / touchpad",
    "pointer_other": "ignored: Other was not chosen",
    "age": 21,
    "role": "Undergraduate student",
    "field": tasks.OTHER,
    "field_other": "  Architecture  ",
    "read_charts": "About weekly",
    "tools/Tableau": "Used a few times",
    "tools/Power BI": "Never heard of it",
    "heard_details": "No",
    "confusing": "  The heatmap's key took me a moment.  ",
    "feedback": "   ",
}
# ...and what the `demographics` event records from them.
DEMOGRAPHICS_LOGGED = {
    "pointer": "Trackpad / touchpad",
    "pointer_other": None,
    "age": 21,
    "role": "Undergraduate student",
    "field": tasks.OTHER,
    "field_other": "Architecture",
    "read_charts": "About weekly",
    "make_charts": None,
    "stats_course": None,
    "tools": {
        "Tableau": "Used a few times",
        "Plotly or Plotly Dash": None,
        "Microsoft Excel or Google Sheets charts": None,
        "Power BI": "Never heard of it",
        "Our World in Data charts": None,
    },
    "topic_familiarity": None,
    "health_background": None,
    "heard_details": "No",
    # E2 and E3 are trimmed like c3, and a blank one is a skip.
    "confusing": "The heatmap's key took me a moment.",
    "feedback": None,
}
# Every survey field; `step` records only those the screen asks.
SURVEY_KWARGS = {
    "survey": {
        "paas": 5,
        **{key: 4 for key in tasks.LIKERT_ITEMS},
        **{key: 6 for key in tasks.CONTROLS_ITEMS},
        "c1": "The charts with controls",
        "c2": "No difference",
        "c3": "The hover gave exact values.",
    }
}


def _consent_kwargs(**overrides) -> dict:
    """What the consent callback hands `step`: the browser time and a complete signed record."""
    fields = {"name": "Test Participant", "date": "2026-09-16", "signature": SIGNATURE}
    fields.update(overrides)
    record = consent.build_record(
        CONSENTED_AT,
        fields["name"],
        fields["date"],
        fields["signature"],
        fields.get("paper", False),
    )
    return {"consented_at": CONSENTED_AT, "consent_record": record}


# --- Helpers --------------------------------------------------------------------------------------


def _nodes(component) -> list:
    """Every node of a rendered tree, components and text, in document order."""
    found = [component]
    children = getattr(component, "children", None)
    if isinstance(children, (list, tuple)):
        for child in children:
            found += _nodes(child)
    elif children is not None:
        found += _nodes(children)
    return found


def _ids(component) -> set[str]:
    """Every component id anywhere in a rendered tree."""
    return {node.id for node in _nodes(component) if isinstance(getattr(node, "id", None), str)}


def _state(stage: Stage, **kwargs) -> SessionState:
    """A session parked at `stage` with an assignment already made."""
    base = {
        "stage": stage.value,
        "participant_id": "P01",
        "first_condition": "static",
        "first_form": "A",
        "condition_index": 0,
        "task_index": 0,
    }
    return SessionState.from_dict({**base, **kwargs})


def _events(log_dir) -> list[dict]:
    """Every logged record, in file-then-line order."""
    records = []
    for path in sorted(log_dir.glob("*.jsonl")):
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                records.append(json.loads(line))
    return records


def _run_session(log_dir, participant_id: str = "P01") -> list[dict]:
    """Drive one complete session from consent to the final screen. Returns the logged events."""
    session, log = None, None

    def click(trigger, **kwargs):
        nonlocal session, log
        session, log, screen, error, _spool = app.step(
            trigger, session, log, log_dir=log_dir, **kwargs
        )
        assert error == "", f"{trigger} was refused: {error}"
        assert session is not no_update
        return screen

    click("consent-clock", **_consent_kwargs())
    click("participant-button", participant_id=participant_id)

    for condition in range(2):
        click("begin-button", window_size=WINDOW)
        if condition == 0:
            # The practice item, which uses the same screen as a scored task, then the screen that
            # says it is over.
            click("submit-clock", **ANSWER_KWARGS, duration_ms=1234.5)
            click("practice-done-button")
        for _ in range(len(tasks.for_form("A"))):
            click("submit-clock", **ANSWER_KWARGS, duration_ms=1000.0)
        click("survey-clock", **SURVEY_KWARGS)
        if condition == 0:
            click("resume-button")
    click("demographics-clock", demographics=DEMOGRAPHICS)

    assert SessionState.from_dict(session).stage is Stage.COMPLETE
    return _events(log_dir)


# --- Every stage renders --------------------------------------------------------------------------


@pytest.mark.parametrize("stage", list(Stage))
@pytest.mark.parametrize("condition", ["static", "interactive"])
@pytest.mark.parametrize("form", ["A", "B"])
def test_every_stage_has_a_screen(stage, condition, form):
    """`render` must be total over Stage. Adding a stage without a screen fails here, not live."""
    screen = app.render(_state(stage, first_condition=condition, first_form=form))
    assert screen is not None


def test_every_stage_carries_the_error_slot():
    """The callback writes `flow-error` on every screen, so every screen must have it."""
    for stage in Stage:
        assert "flow-error" in _ids(app.render(_state(stage))), f"{stage.value} has no error slot"


# --- The shell: header, stepper, background (docs/visual-spec.md section 10) ---------------------


def _step_props(screen) -> list[dict]:
    """The stepper's list items, as props, from a rendered screen's header."""
    header = screen.children[0]
    assert header.className == "appbar"
    title, right = header.children
    assert title.children == layout.TITLE
    steps = right.children
    assert steps.className == "steps"
    return [item.to_plotly_json()["props"] for item in steps.children]


@pytest.mark.parametrize("stage", list(Stage))
@pytest.mark.parametrize("index", [0, 1])
def test_every_screen_sits_in_the_shell_with_its_step_marked(stage, index):
    """Seven steps, the current one marked for assistive technology as well as by look, and every
    step before it ticked. Display only: nothing in the stepper is a link or a button."""
    state = _state(stage, condition_index=index)
    screen = app.render(state)
    assert screen.className.split()[0] == "app"
    current = flow.step_index(state)
    items = _step_props(screen)
    assert [item["children"] for item in items] == list(flow.STEPS)
    assert [item.get("aria-current") for item in items] == [
        "step" if i == current else None for i in range(len(flow.STEPS))
    ]
    assert [item.get("className") for item in items] == [
        "is-done" if i < current else None for i in range(len(flow.STEPS))
    ]
    assert "page" in screen.children[1].className.split()


def test_the_background_follows_the_handoffs_screens():
    """None behind a chart; a warmer one at the practice's end, the break and the finish."""
    assert set(app.SCREEN_BACKGROUND) == set(Stage)
    plain = {Stage.PRACTICE, Stage.TASK}
    celebrate = {Stage.PRACTICE_COMPLETE, Stage.BREAK, Stage.COMPLETE}
    for stage in Stage:
        expected = (
            "app"
            if stage in plain
            else "app app--celebrate"
            if stage in celebrate
            else "app app--deco"
        )
        assert app.render(_state(stage)).className == expected, stage.value


@pytest.mark.parametrize("stage", list(Stage))
@pytest.mark.parametrize("index", [0, 1])
def test_the_shell_is_identical_in_both_conditions(stage, index):
    """The header and the background come from the stage and the half, never the condition."""
    shells = []
    for condition in ("static", "interactive"):
        screen = app.render(_state(stage, first_condition=condition, condition_index=index))
        header = json.dumps(screen.children[0].to_plotly_json(), default=str)
        shells.append((screen.className, header))
    assert shells[0] == shells[1]


def test_the_shell_refuses_a_step_or_background_it_does_not_have():
    with pytest.raises(ValueError):
        layout.stepper(len(flow.STEPS))
    with pytest.raises(ValueError):
        layout.stepper(-1)
    with pytest.raises(ValueError):
        layout.shell(0, "sparkly", html.Main())


@pytest.mark.parametrize(
    ("stage", "trigger_id"),
    [
        (Stage.CONSENT, "consent-button"),
        (Stage.CONSENT, "decline-button"),
        (Stage.DECLINED, "reconsider-button"),
        (Stage.PARTICIPANT_ID, "participant-button"),
        (Stage.DEMOGRAPHICS, "demographics-button"),
        (Stage.INSTRUCTIONS, "begin-button"),
        (Stage.PRACTICE, "submit-button"),
        (Stage.PRACTICE_COMPLETE, "practice-done-button"),
        (Stage.TASK, "submit-button"),
        (Stage.LOAD, "load-button"),
        (Stage.BREAK, "resume-button"),
    ],
)
def test_each_screen_carries_the_control_that_advances_it(stage, trigger_id):
    """A screen with no way forward is a dead end; a trigger with no screen never fires."""
    assert trigger_id in _ids(app.render(_state(stage)))


def test_the_break_does_not_reuse_the_begin_button():
    """Sharing an id is what let the break skip the second condition's instructions."""
    assert "begin-button" not in _ids(app.render(_state(Stage.BREAK)))


def _every_screen():
    """Every distinct screen a participant can see: each stage, in each condition, in each half --
    and, at the task stage, every item of both forms. The bar chart and the map carry controls no
    other screen has, so a check that saw only the first task would never see their callbacks."""
    for stage in Stage:
        for condition in ("static", "interactive"):
            for index in (0, 1):
                forms = ("A", "B") if stage is Stage.TASK else ("A",)
                for form in forms:
                    positions = range(len(tasks.for_form(form))) if stage is Stage.TASK else (0,)
                    for position in positions:
                        state = _state(
                            stage,
                            first_condition=condition,
                            first_form=form,
                            condition_index=index,
                            task_index=position,
                        )
                        shown = "interactive" if flow.is_interactive(state) else "static"
                        yield f"{stage.value}/{shown}/{index}/{form}{position}", app.render(state)


def test_no_callback_is_dead_on_the_screens_that_trigger_it():
    """Dash's browser renderer will not run a callback whose Inputs are only partly on the page.

    It throws a ReferenceError to the console and sends nothing, so the button simply does nothing.
    One callback wired to every screen's button was dead on every screen -- "I agree" did nothing
    in a browser -- while every test calling `step` directly passed. This checks the rule itself:
    on any screen showing one of a callback's Inputs, all its Inputs and States must be present.
    """
    instance = app.create_app()
    base = _ids(instance.layout)
    problems = []
    for name, screen in _every_screen():
        present = base | _ids(screen)
        for key, callback in instance.callback_map.items():
            # A pattern-matching Input or State (`ALL`) collects whatever matches, none included,
            # so it can never kill a callback. Dash writes its id as JSON. The survey, About you
            # and the chart controls use them.
            inputs = {i["id"] for i in callback["inputs"] if not i["id"].startswith("{")}
            states = {s["id"] for s in callback["state"] if not s["id"].startswith("{")}
            if not (inputs - base) & present:
                continue  # nothing on this screen can trigger it
            missing = (inputs | states) - present
            if missing:
                problems.append(f"{name}: {key} is missing {sorted(missing)}")
    assert not problems, "\n".join(problems)


def test_button_callbacks_ignore_the_click_count_of_a_freshly_rendered_button():
    """Dash fires a callback when its Input is inserted with a new screen, whatever
    `prevent_initial_call` says. Unguarded, the instructions screen pressed its own Begin button."""
    triggers = {
        "participant-button",
        "begin-button",
        "resume-button",
        "decline-button",
        "reconsider-button",
        "practice-done-button",
        "demographics-clock",
        "survey-clock",
    }
    guarded = set()
    for callback in app.create_app().callback_map.values():
        inputs = [i["id"] for i in callback["inputs"]]
        if "callback" not in callback or not inputs or inputs[0] not in triggers:
            continue  # clientside callbacks have no Python function, and guard themselves in JS
        # A fresh screen: n_clicks 0, any other trigger (Enter's n_submit) and every State unset.
        # It must change nothing at all.
        args = [0] + [None] * (len(inputs) - 1 + len(callback["state"]))
        with pytest.raises(PreventUpdate):
            callback["callback"].__wrapped__(*args)
        guarded.add(inputs[0])
    assert guarded == triggers


def _participant_callback():
    for callback in app.create_app().callback_map.values():
        inputs = [i["id"] for i in callback["inputs"]]
        if "callback" in callback and inputs[:1] == ["participant-button"]:
            return callback
    raise AssertionError("no participant callback")


def test_enter_in_the_id_box_submits_it(monkeypatch):
    """Enter did nothing, and a participant got no response until they found the button."""
    monkeypatch.delenv("DATABASE_URL", raising=False)
    callback = _participant_callback()
    assert {"id": "participant-input", "property": "n_submit"} in callback["inputs"]
    at_id_screen = _state(Stage.PARTICIPANT_ID, participant_id=None).to_dict()
    # Enter pressed once, Continue never clicked.
    session, _log, _screen, error, _spool = callback["callback"].__wrapped__(
        0, 1, "P01", at_id_screen, None, None
    )
    assert error == ""
    assert SessionState.from_dict(session).stage is Stage.INSTRUCTIONS


def test_the_id_screen_does_not_promise_a_resume_that_does_not_exist():
    text = json.dumps(app.render(_state(Stage.PARTICIPANT_ID)).to_plotly_json(), default=str)
    assert "left off" not in text
    assert "one sitting" in text


def test_the_chart_holds_its_size_before_plotly_has_loaded():
    """dcc.Graph renders at zero height until Plotly arrives; the page jumped 520 px under a click.
    The container reserves the chart's size, `.ui-chart` in study.css, in both conditions alike."""
    task = tasks.for_form("A")[0]
    containers = []
    for interactive in (False, True):
        wrapper = layout.chart(task, interactive)
        assert wrapper.children.id == "chart"
        assert wrapper.children.responsive is False
        containers.append((wrapper.className, getattr(wrapper, "style", None)))
    assert containers[0] == containers[1] == ("ui-chart", None)
    css = (config.PROJECT_ROOT / "src" / "assets" / "study.css").read_text(encoding="utf-8")
    assert ".ui-chart { width: var(--chart-w); height: var(--chart-h);" in css
    assert "--chart-w: 1050px; --chart-h: 520px;" in css


def _items(component, kind: str) -> set[str]:
    """The `item` of every pattern-matching id of one `type` in a rendered tree."""
    found: set[str] = set()

    def walk(node) -> None:
        component_id = getattr(node, "id", None)
        if isinstance(component_id, dict) and component_id.get("type") == kind:
            found.add(component_id["item"])
        children = getattr(node, "children", None)
        if isinstance(children, (list, tuple)):
            for child in children:
                walk(child)
        elif children is not None:
            walk(children)

    walk(component)
    return found


@pytest.mark.parametrize("condition_index", [0, 1])
@pytest.mark.parametrize("first_condition", ["static", "interactive"])
def test_the_survey_asks_what_its_condition_and_half_call_for(first_condition, condition_index):
    """Paas and a1-a9 always; b1-b3 after the interactive condition; c1-c3 after the second."""
    state = _state(Stage.LOAD, first_condition=first_condition, condition_index=condition_index)
    expected = {"paas", *tasks.LIKERT_ITEMS}
    if flow.is_interactive(state):
        expected |= set(tasks.CONTROLS_ITEMS)
    if condition_index == 1:
        expected |= set(tasks.COMPARISON_KEYS)
    assert _items(app.render(state), "survey") == expected


def test_about_you_supplies_every_field_the_answers_are_read_from():
    fields = {"age_prefer_not"}
    for question in tasks.ABOUT_QUESTIONS:
        if question.kind == "matrix":
            fields |= {f"{question.key}/{row}" for row in question.rows}
        else:
            fields |= {question.key} | ({question.other_key} - {None})
    assert _items(app.render(_state(Stage.DEMOGRAPHICS)), "about") == fields


def test_inputs_the_callback_reads_exist_on_the_screens_that_supply_them():
    assert "participant-input" in _ids(app.render(_state(Stage.PARTICIPANT_ID)))
    consent_ids = _ids(app.render(_state(Stage.CONSENT)))
    assert {"consent-name", "consent-date", "consent-paper", "signature-pad"} <= consent_ids
    for stage in (Stage.PRACTICE, Stage.TASK):
        ids = _ids(app.render(_state(stage)))
        assert {"answer-input", "justification-input", "answer-format"} <= ids


@pytest.mark.parametrize("interactive", [False, True])
@pytest.mark.parametrize("form", ["A", "B"])
def test_every_task_screen_carries_what_the_submit_callbacks_read(form, interactive):
    """The submit callbacks name the answer, the justification and the answer format. A State
    naming a component missing from the page kills the callback, so T1, which asks for no
    justification, must still carry the box, hidden."""
    for index, task in enumerate(tasks.for_form(form)):
        ids = _ids(layout.task_screen(task, interactive, index=index + 1, total=6))
        assert {"answer-input", "justification-input", "answer-format"} <= ids, task.task_id


def _by_id(component, component_id):
    (found,) = [n for n in _nodes(component) if getattr(n, "id", None) == component_id]
    return found


def _parent_of(component, component_id):
    (found,) = [
        n
        for n in _nodes(component)
        if any(getattr(c, "id", None) == component_id for c in _children(n))
    ]
    return found


def _children(node) -> list:
    children = getattr(node, "children", None)
    if children is None or isinstance(children, str):
        return []
    return list(children) if isinstance(children, (list, tuple)) else [children]


@pytest.mark.parametrize("form", ["A", "B"])
def test_t1_is_one_text_box_with_no_options_and_no_justification(form):
    """study-design.md section 5 and visual-spec.md section 10 (2026-09-27)."""
    (t1,) = [t for t in tasks.for_form(form) if t.task_id == "T1"]
    # Static, so the View control's own radio buttons are not on the page.
    screen = layout.task_screen(t1, False, index=1, total=6)
    answer = _by_id(screen, "answer-input")
    assert type(answer).__name__ == "Textarea"
    assert answer.maxLength == tasks.MAX_TEXT
    assert answer.className == "ui-textarea"
    assert _parent_of(screen, "justification-input").hidden is True
    assert _by_id(screen, "answer-format").data == "written"
    text = " ".join(_texts(screen))
    assert tasks.CHOOSE_PROMPTS["describe"] in text
    assert tasks.JUSTIFICATION_PROMPT not in text
    assert not [n for n in _nodes(screen) if type(n).__name__ == "RadioItems"]


def test_the_other_items_keep_their_tiles_and_justification():
    task = tasks.for_form("A")[1]
    screen = layout.task_screen(task, False, index=2, total=6)
    assert type(_by_id(screen, "answer-input")).__name__ == "RadioItems"
    assert _by_id(screen, "answer-format").data == "choice"
    assert tasks.JUSTIFICATION_PROMPT in " ".join(_texts(screen))


@pytest.mark.parametrize("form", ["A", "B"])
def test_t1s_answer_panel_is_the_same_in_both_conditions(form):
    """Only the controls under the chart differ between conditions (visual-spec.md section 10)."""
    (t1,) = [t for t in tasks.for_form(form) if t.task_id == "T1"]
    panels = []
    for interactive in (False, True):
        screen = layout.task_screen(t1, interactive, index=1, total=6)
        (panel,) = [n for n in _nodes(screen) if getattr(n, "className", None) == "ui-panel"]
        panels.append(json.dumps(panel.to_plotly_json(), default=str, sort_keys=True))
    assert panels[0] == panels[1]


# --- Practice and the second condition's instructions ---------------------------------------------


def _content_text(state: SessionState) -> str:
    """A screen's own text, without the shell: the stepper names "Practice" on every screen."""
    return json.dumps(app._screen(state).to_plotly_json(), default=str)


def test_practice_renders_the_practice_item():
    screen = app.render(_state(Stage.PRACTICE))
    assert "chart" in _ids(screen)
    assert "Practice" in _content_text(_state(Stage.PRACTICE))


def test_practice_is_offered_before_the_first_condition_only():
    first = _content_text(_state(Stage.INSTRUCTIONS, condition_index=0))
    second = _content_text(_state(Stage.INSTRUCTIONS, condition_index=1))
    assert "practice" in first.lower()
    assert "practice" not in second.lower()


def test_the_second_conditions_instructions_describe_the_condition_about_to_start():
    """Whoever gets interactive second must be told the controls exist."""
    text = _content_text(_state(Stage.INSTRUCTIONS, first_condition="static", condition_index=1))
    assert layout.SECOND_HALF_POINTING in text, "hover must be described"
    static = _content_text(
        _state(Stage.INSTRUCTIONS, first_condition="interactive", condition_index=1)
    )
    assert layout.SECOND_HALF_POINTING not in static
    assert "have no controls" in static


def test_both_halves_interactive_instructions_list_the_same_controls():
    """Whoever gets interactive first meets every chart's controls too, not only the line chart's
    hover (docs/study-design.md section 8)."""
    first = _content_text(_state(Stage.INSTRUCTIONS, first_condition="interactive"))
    second = _content_text(_state(Stage.INSTRUCTIONS, first_condition="static", condition_index=1))
    for bullet in layout.INTERACTIVE_BULLETS[1:]:
        assert bullet in first and bullet in second, bullet


def test_a_short_screens_emoji_is_hidden_from_screen_readers():
    for stage in (Stage.PARTICIPANT_ID, Stage.INSTRUCTIONS, Stage.BREAK, Stage.COMPLETE):
        (heading,) = [n for n in _nodes(app._screen(_state(stage))) if type(n).__name__ == "H1"]
        text, emoji = heading.children
        assert text.endswith(" ") and emoji.to_plotly_json()["props"]["aria-hidden"] == "true"


# --- A whole session ------------------------------------------------------------------------------


def test_a_full_session_runs_end_to_end(tmp_path):
    events = _run_session(tmp_path)
    assert events, "a complete session logged nothing"
    assert {e["schema_version"] for e in events} == {SCHEMA_VERSION}


def test_both_conditions_are_logged_and_both_are_closed(tmp_path):
    """Closing only at COMPLETE left one session per participant with no session_end."""
    events = _run_session(tmp_path)
    sessions = {e["session_id"] for e in events}
    assert len(sessions) == 2, "one log session per condition"

    for session_id in sessions:
        names = [e["event"] for e in events if e["session_id"] == session_id]
        assert names[0] == "session_start"
        # About you is the one record written after a session_end, into the second session
        # (study-design.md section 6.2), so stopping there still leaves both sessions complete.
        if names[-1] == "demographics":
            names = names[:-1]
        assert names[-1] == "session_end", "every condition must close its session"
        assert names.count("condition_start") == 1
        assert names.count("condition_end") == 1
        assert names.count("load_rating") == 1


def test_a_session_covers_both_conditions_and_both_forms(tmp_path):
    events = _run_session(tmp_path)
    assert {e["condition"] for e in events} == {"static", "interactive"}
    assert {e["form"] for e in events} == {"A", "B"}
    assert {e["condition_order"] for e in events} == {1, 2}


def test_the_load_rating_is_attributed_to_the_condition_it_rates(tmp_path):
    """The rating is about the half just finished. Misattributing it inverts the RQ3 result."""
    events = _run_session(tmp_path)
    ratings = [e for e in events if e["event"] == "load_rating"]
    assert len(ratings) == 2

    for rating in ratings:
        same_session = [
            e
            for e in events
            if e["session_id"] == rating["session_id"] and e["event"] == "answer_submit"
        ]
        assert same_session, "a rating with no answers before it is attributed to the wrong session"
        assert {e["condition"] for e in same_session} == {rating["condition"]}
        assert {e["condition_order"] for e in same_session} == {rating["condition_order"]}


def test_every_scored_task_is_answered_once_per_condition(tmp_path):
    events = _run_session(tmp_path)
    answers = [e for e in events if e["event"] == "answer_submit"]
    # Six scored items per condition, plus the single unscored practice item.
    assert len(answers) == 2 * len(tasks.for_form("A")) + 1

    scored = Counter(e["task_id"] for e in answers if e["task_id"] != tasks.PRACTICE.task_id)
    assert set(scored) == {t.task_id for t in tasks.for_form("A")}
    assert set(scored.values()) == {2}, "each item answered once per condition"


def test_the_practice_answer_is_recorded_and_marked_unscored(tmp_path):
    """Kept for its timing, but it must be identifiable so analysis can drop it."""
    events = _run_session(tmp_path)
    practice = [e for e in events if e["task_id"] == tasks.PRACTICE.task_id]
    assert [e["event"] for e in practice] == ["task_start", "answer_submit", "task_end"]
    assert {e["condition_order"] for e in practice} == {1}, "practice is first condition only"


def test_every_task_is_bracketed_by_a_start_and_an_end(tmp_path):
    """The span is what places an interaction event on the task it happened during."""
    events = _run_session(tmp_path)
    spans = [e for e in events if e["event"] in ("task_start", "task_end")]
    assert spans, "task_start and task_end are declared events and must actually be emitted"

    open_task = None
    for event in spans:
        if event["event"] == "task_start":
            assert open_task is None, f"{event['task_id']} started while {open_task} was open"
            open_task = event["task_id"]
        else:
            assert open_task == event["task_id"], "a task ended that was not the one open"
            open_task = None
    assert open_task is None, "a session ended with a task still open"


def test_task_end_carries_the_browser_measured_duration(tmp_path):
    events = _run_session(tmp_path)
    ends = [e for e in events if e["event"] == "task_end"]
    assert ends
    for event in ends:
        assert event["payload"]["duration_ms"] is not None
        assert event["task_elapsed_ms"] == event["payload"]["duration_ms"]


def test_answers_carry_their_justification_and_browser_timing(tmp_path):
    events = _run_session(tmp_path)
    for event in (e for e in events if e["event"] == "answer_submit"):
        # T1 asks for no justification: its hidden box is never read, whatever it holds.
        expected = None if event["task_id"] == "T1" else ANSWER_KWARGS["justification"]
        assert event["payload"]["justification"] == expected
        assert event["payload"]["duration_ms"] is not None
        assert event["client_elapsed_ms"] is None or event["client_elapsed_ms"] >= 0


def test_no_interaction_events_are_logged_before_the_controls_exist(tmp_path):
    """Guards the claim in the other direction: unbuilt affordances must log nothing."""
    events = _run_session(tmp_path)
    interaction = {"filter_change", "sort_change", "line_isolate", "view_reset", "view_change"}
    assert not (interaction & {e["event"] for e in events})


# --- The interactive controls ---------------------------------------------------------------------


def _task_state():
    """A participant partway through the interactive condition, on the first scored task."""
    return _state(Stage.TASK, first_condition="interactive").to_dict()


def _practice_state():
    """The interactive condition's practice item: Myanmar and World, the one chart that draws World
    since T1 dropped it (2026-09-25)."""
    return _state(Stage.PRACTICE, first_condition="interactive").to_dict()


def _interact(triggered, tmp_path, control_state=None, state=None, **kwargs):
    """Run one control interaction and return (its `ControlResult`, the events logged by it).

    The spool is `no_update` whenever the database is healthy; the tests that care about it call
    `control_step` directly.
    """
    log_state = {"session_id": str(uuid.uuid4())}
    result = app.control_step(
        triggered, state or _task_state(), log_state, control_state, log_dir=tmp_path, **kwargs
    )
    assert result.spool is no_update, "a healthy write must not touch the spool store"
    return result, [e for e in _events(tmp_path) if e["event"] != "session_start"]


def _first_task():
    return tasks.for_form("A")[0]


def _countries(task=None) -> list[str]:
    return layout.filterable(list((task or _first_task()).entities))


def _view(**kwargs):
    """A control state belonging to the task `_task_state` is on: first half, first scored task."""
    return {"screen": f"0/{_first_task().task_id}", **kwargs}


def _drawn(figure) -> set[str]:
    """The lines or dots on the chart. A hidden one is `legendonly`, which is truthy."""
    return {trace.name for trace in figure.data if trace.visible in (True, None)}


def _ticked(result) -> list[str]:
    return [name for row in result.chips for name in row["value"]]


def _chip_order(result) -> list[str]:
    return [option["value"] for row in result.chips for option in row["options"]]


def test_a_chip_hides_a_line_and_logs_it(tmp_path):
    keep = [e for e in _countries() if e != "Gabon"]
    result, events = _interact("chips", tmp_path, chips=keep)

    assert [e["event"] for e in events] == ["filter_change"]
    payload = events[0]["payload"]
    # The keys are declared in src/logging.py; analysis reads them by name.
    assert set(payload) == {"control", "action", "value", "previous"}
    assert payload["control"] == "chips"
    assert payload["action"] == "hide"
    assert "Gabon" not in payload["value"] and "Gabon" in payload["previous"]

    assert result.control["selected"] == keep
    assert _drawn(result.figure) == set(keep)
    assert _ticked(result) == keep
    assert _chip_order(result) == _countries()
    assert result.sort is no_update and result.keys is no_update


def test_the_chips_split_into_even_rows_of_at_most_six(tmp_path):
    result, _events = _interact("chips", tmp_path, chips=_countries()[:3])
    assert [o["value"] for row in result.chips for o in row["options"]] == _countries()
    assert [len(row["options"]) for row in result.chips] == [4, 4]


@pytest.mark.parametrize(
    ("count", "sizes"),
    [
        (1, [1]),
        (6, [6]),
        (7, [7]),
        (8, [4, 4]),
        (10, [5, 5]),
        (12, [6, 6]),
        (13, [7, 6]),
        (16, [6, 5, 5]),
        (18, [6, 6, 6]),
        (21, [7, 7, 7]),
        (22, [6, 6, 5, 5]),
    ],
)
def test_chip_rows_hold_at_most_seven_and_the_first_rows_take_the_extra(count, sizes):
    """The scatter's sixteen ran in four ragged rows when there were always two (pilot session 1,
    visual-spec.md section 7.3); its twenty-one run three rows of seven since 2026-10-13."""
    names = [f"Country {index:02d}" for index in range(count)]
    rows = layout.chip_rows(names, names[:2], "scatter")
    assert [len(row["options"]) for row in rows] == sizes
    assert [o["value"] for row in rows for o in row["options"]] == names
    assert [name for row in rows for name in row["value"]] == names[:2]


def test_every_chart_lays_its_chips_out_in_full_rows():
    """No item's chips leave an empty row, which `chip_group` would drop and the view callback's
    chip outputs would then miscount."""
    for form in ("A", "B"):
        for task in tasks.for_form(form):
            order = layout.filterable(list(task.entities))
            rows = layout.chip_rows(order, order, task.chart)
            assert all(row["options"] for row in rows), task.task_id
            assert max(len(row["options"]) for row in rows) <= layout.CHIPS_PER_ROW


def test_each_charts_chips_run_in_the_rows_the_spec_gives():
    """visual-spec.md section 7.3. Seven to a row (2026-10-13) is for the scatter's twenty-one;
    every other chart keeps the rows it had under six."""
    expected = {
        "T1": [4, 4],
        "T2": [5, 5],
        "T3": [7, 7, 7],
        "T4": [6, 6],
        "T5": [6, 6, 6],
        "T6": [4, 4],
    }
    for form in ("A", "B"):
        for task in tasks.for_form(form):
            order = layout.filterable(list(task.entities))
            rows = layout.chip_rows(order, order, task.chart)
            assert [len(row["options"]) for row in rows] == expected[task.task_id], (form, task)


def test_the_heatmaps_twelve_chips_run_six_to_a_row_on_smaller_chips():
    """At full size six of T4's twelve did not fit one line beside Sort rows, so the heatmap's chips
    are drawn smaller (2026-10-13, visual-spec.md section 7.3); no other chart's are."""
    for form in ("A", "B"):
        for task in tasks.for_form(form):
            order = layout.filterable(list(task.entities))
            group = layout.chip_group(task, order, order)
            lists = [node for node in group if isinstance(node, dcc.Checklist)]
            tight = {"ui-chips--tight" in node.className.split() for node in lists}
            assert tight == {task.chart == "heatmap"}, (form, task.task_id)
            if task.chart == "heatmap":
                assert [len(node.options) for node in lists] == [6, 6], form


def test_every_charts_chips_spread_across_their_row():
    """The handoff spread only the line charts' chips; every chart's since 2026-10-13
    (visual-spec.md section 7.3)."""
    for form in ("A", "B"):
        for task in tasks.for_form(form):
            order = layout.filterable(list(task.entities))
            group = layout.chip_group(task, order, order)
            lists = [n for n in group if isinstance(n, dcc.Checklist)]
            assert lists, (form, task.task_id)
            assert {n.style["justifyContent"] for n in lists} == {"space-between"}, task.task_id


@pytest.mark.parametrize(
    ("chart", "expected"),
    [
        ("map", {"Central African Republic": "CAR", "Democratic Republic of Congo": "DR Congo"}),
        (
            "line",
            {
                "Central African Republic": "Central African Rep.",
                "Democratic Republic of Congo": "DR Congo",
            },
        ),
    ],
)
def test_a_chip_names_its_country_as_the_chart_does_and_logs_the_full_name(chart, expected):
    names = [*expected, "Chad"]
    (row,) = layout.chip_rows(names, names, chart)
    labels = {o["value"]: o["label"][-1].children for o in row["options"]}
    assert labels == {**expected, "Chad": "Chad"}
    assert [o["value"] for o in row["options"]] == names


def test_the_maps_chips_run_six_to_a_row_now_the_highlight_box_is_gone(tmp_path):
    """Five to a row while the Highlight box shared the strip; six since it went (2026-10-12)."""
    names = _countries(_task_at("map"))
    result, _events = _interact_on("map", "chips", tmp_path, chips=names[1:])
    assert [len(row["options"]) for row in result.chips] == [6, 6, 6]


def test_unticking_the_last_chip_is_refused_and_the_chip_put_back(tmp_path):
    """The chart cannot be emptied. The browser has already unticked the box, so the refusal ticks
    it again rather than leaving the chips saying something the chart does not."""
    result, events = _interact("chips", tmp_path, control_state=_view(selected=["China"]), chips=[])
    assert _ticked(result) == ["China"]
    assert _drawn(result.figure) == {"China"}
    assert result.control["selected"] == ["China"]
    assert events == [], "a refusal is not a participant action to log"


def test_the_world_reference_is_never_filterable():
    """Several items ask about the dashed line; it must not be possible to switch it off."""
    for form in ("A", "B"):
        for task in tasks.for_form(form):
            assert "World" not in layout.filterable(list(task.entities))


def test_the_world_reference_stays_on_the_chart_when_a_line_is_isolated(tmp_path):
    result, _events = _interact(
        "chart.clickData",
        tmp_path,
        state=_practice_state(),
        click_data={"points": [{"curveNumber": 0}]},
    )
    assert _drawn(result.figure) == {"Myanmar", "World"}
    assert _faded(result.figure) == set(), "World stays at full strength"


def test_the_practice_offers_no_chip_for_world_and_keeps_its_one_country(tmp_path):
    """World cannot be hidden, and the filter never removes the last country."""
    assert layout.filterable(list(tasks.PRACTICE.entities)) == ["Myanmar"]
    result, events = _interact("chips", tmp_path, state=_practice_state(), chips=[])
    assert _ticked(result) == ["Myanmar"]
    assert events == []


def _faded(figure) -> set[str]:
    """The lines a focus has faded."""
    return {trace.name for trace in figure.data if trace.opacity == config.FADED_OPACITY}


def test_the_line_chart_has_no_sort_any_more(tmp_path):
    """Its View went on 2026-10-12 (visual-spec.md section 7.2); the Years slider took its place."""
    assert "line" not in layout.SORTS
    result, events = _interact("sort", tmp_path, sort_key="coverage")
    assert result == app.UNCHANGED and events == []


def test_the_years_slider_zooms_the_line_chart_and_logs_it(tmp_path):
    result, events = _interact("years", tmp_path, years=[2005, 2015])

    assert [e["event"] for e in events] == ["view_change"]
    assert events[0]["payload"] == {
        "control": "years",
        "value": [2005, 2015],
        "previous": [1985, 2024],
    }
    assert result.control["xrange"] == [2004.6, 2015.4]
    assert list(result.figure.layout.xaxis.range) == [2004.6, 2015.4]
    assert result.years is no_update, "the participant has already moved the slider"
    assert _drawn(result.figure) == set(_countries())


def test_the_years_slider_back_at_1985_2024_is_the_chart_as_first_drawn(tmp_path):
    zoomed = _view(xrange=[2004.6, 2015.4])
    result, events = _interact("years", tmp_path, control_state=zoomed, years=[1985, 2024])
    assert events[0]["payload"]["previous"] == [2005, 2015]
    assert result.control["xrange"] is None
    assert list(result.figure.layout.xaxis.range) == list(
        figures.task_figure(_first_task()).layout.xaxis.range
    )


def test_the_years_slider_as_it_stands_logs_nothing(tmp_path):
    """Dash fires the slider's callback when the screen is built, with the value it was built
    with, and after a zoom it followed. Neither is a participant action."""
    result, events = _interact("years", tmp_path, years=[1985, 2024])
    assert result == app.UNCHANGED and events == []
    zoomed = _view(xrange=[2005.2, 2015.8])
    result, events = _interact("years", tmp_path, control_state=zoomed, years=[2006, 2015])
    assert result == app.UNCHANGED and events == []


@pytest.mark.parametrize(
    "years",
    [[2015, 2005], [2005, 2005], [1984, 2010], [2005, 2025], [2005.5, 2010], [True, 2010], "2005"],
)
def test_a_malformed_years_value_is_put_back_and_not_logged(tmp_path, years):
    result, events = _interact("years", tmp_path, years=years)
    assert events == []
    assert result.years == [1985, 2024]
    assert result.control["xrange"] is None


@pytest.mark.parametrize("chart", ["bar", "scatter", "heatmap", "map"])
def test_years_on_a_chart_without_the_slider_changes_nothing(tmp_path, chart):
    result, events = _interact_on(chart, "years", tmp_path, years=[2005, 2010])
    assert result == app.UNCHANGED and events == []


def test_clicking_a_line_focuses_it_and_fades_the_others(tmp_path):
    """visual-spec.md section 7.3 (2026-10-12): the others fade, nothing is hidden, and the chips
    stay as they are. A faded line takes no hover or click."""
    task = _first_task()
    result, events = _interact(
        "chart.clickData", tmp_path, click_data={"points": [{"curveNumber": 0}]}
    )

    assert [e["event"] for e in events] == ["line_isolate"]
    assert set(events[0]["payload"]) == {"entity", "isolated"}
    assert events[0]["payload"] == {"entity": task.entities[0], "isolated": True}
    assert result.control["isolated"] == task.entities[0]
    assert _drawn(result.figure) == set(_countries())
    assert _faded(result.figure) == set(_countries()) - {task.entities[0]}
    assert all(
        trace.hoverinfo == "skip" for trace in result.figure.data if trace.name != task.entities[0]
    )
    assert _ticked(result) == _countries()


def test_clicking_a_focused_line_again_releases_it(tmp_path):
    task = _first_task()
    focused = _view(selected=_countries(), isolated=task.entities[0])
    result, events = _interact(
        "chart.clickData",
        tmp_path,
        control_state=focused,
        click_data={"points": [{"curveNumber": 0}]},
    )
    assert events[0]["payload"] == {"entity": task.entities[0], "isolated": False}
    assert result.control["isolated"] is None
    assert _drawn(result.figure) == set(_countries())
    assert _faded(result.figure) == set()


def test_a_chip_changed_during_a_focus_ends_it(tmp_path):
    task = _first_task()
    focused = _view(selected=_countries(), isolated=task.entities[0])
    result, events = _interact(
        "chips", tmp_path, control_state=focused, chips=[task.entities[0], task.entities[1]]
    )
    assert events[0]["payload"]["action"] == "hide"
    assert result.control["isolated"] is None
    assert _drawn(result.figure) == {task.entities[0], task.entities[1]}
    assert _faded(result.figure) == set()


def test_a_stored_focus_on_a_hidden_line_is_dropped(tmp_path):
    """A focused line is always one the chips show; otherwise every line left would be faded."""
    hidden = _view(selected=["China", "India"], isolated="Gabon")
    result, _events = _interact("chips", tmp_path, control_state=hidden, chips=["China"])
    assert result.control["isolated"] is None
    assert _faded(result.figure) == set()


def test_clicking_the_world_reference_does_nothing(tmp_path):
    world_index = list(tasks.PRACTICE.entities).index("World")
    result, events = _interact(
        "chart.clickData",
        tmp_path,
        state=_practice_state(),
        click_data={"points": [{"curveNumber": world_index}]},
    )
    assert result == app.UNCHANGED
    assert events == []


def test_show_all_brings_every_line_back_and_logs_it(tmp_path):
    narrowed = _view(selected=["China", "Gabon"], isolated="Gabon")
    result, events = _interact("show-all", tmp_path, control_state=narrowed)

    assert [e["event"] for e in events] == ["filter_change"]
    assert events[0]["payload"] == {
        "control": "show-all",
        "action": "show",
        "value": _countries(),
        "previous": ["China", "Gabon"],
    }
    assert result.control["isolated"] is None
    assert result.control["selected"] == _countries()
    assert _drawn(result.figure) == set(_countries())
    assert _faded(result.figure) == set()


def test_show_all_with_every_line_showing_releases_a_focus(tmp_path):
    """Nothing to show, but a focus to release: logged with `value` equal to `previous`."""
    focused = _view(selected=_countries(), isolated="Gabon")
    result, events = _interact("show-all", tmp_path, control_state=focused)
    payload = events[0]["payload"]
    assert payload["control"] == "show-all" and payload["value"] == payload["previous"]
    assert result.control["isolated"] is None
    assert _faded(result.figure) == set()


def test_show_all_with_every_line_showing_logs_nothing(tmp_path):
    result, events = _interact("show-all", tmp_path)
    assert result == app.UNCHANGED
    assert events == []


def test_reset_view_undoes_filtering_focusing_and_zooming_and_logs_what_it_undid(tmp_path):
    changed = _view(selected=["China", "India"], isolated="India", xrange=[2004.75, 2015.25])
    result, events = _interact("reset", tmp_path, control_state=changed)

    assert [e["event"] for e in events] == ["view_reset"]
    assert events[0]["payload"] == {
        "previous": {
            "selected": ["China", "India"],
            "sort": None,
            "isolated": "India",
            "bands": [],
            "xrange": [2004.75, 2015.25],
            # T1's extra controls (visual-spec.md section 7.7), as they stood.
            "order": "alpha",
            "yrange": None,
            "display": ["points", "tags"],
        }
    }
    assert result.control["selected"] == _countries()
    assert result.control["isolated"] is None and result.control["xrange"] is None
    assert result.sort is no_update, "the line chart has no sort to set back"
    assert result.years == [1985, 2024], "the Years slider is set back too"
    assert _ticked(result) == _countries()
    assert _drawn(result.figure) == set(_countries()) and _faded(result.figure) == set()
    assert list(result.figure.layout.xaxis.range) == list(
        figures.task_figure(_first_task()).layout.xaxis.range
    )


@pytest.mark.parametrize(
    "changed", [{"isolated": "India"}, {"xrange": [2004.75, 2015.25]}], ids=["focus", "zoom"]
)
def test_reset_view_undoes_a_focus_or_a_zoom_alone(tmp_path, changed):
    result, events = _interact("reset", tmp_path, control_state=_view(**changed))
    assert [e["event"] for e in events] == ["view_reset"]
    assert result.control["isolated"] is None and result.control["xrange"] is None


def test_reset_view_on_an_untouched_chart_logs_nothing(tmp_path):
    result, events = _interact("reset", tmp_path)
    assert result == app.UNCHANGED
    assert events == []


# --- T1's extra controls, the overload (visual-spec.md section 7.7) -------------------------------


def _t6_state():
    """Form A's T6: the other line chart, which carries no extra controls."""
    return _state(Stage.TASK, first_condition="interactive", task_index=5).to_dict()


def _tag_ys(figure) -> dict[str, float]:
    return {
        a.name: a.y for a in figure.layout.annotations if (a.name or "").startswith(figures.TAG)
    }


def test_coverage_zooms_t1s_y_axis_and_places_the_tags_again(tmp_path):
    result, events = _interact("coverage", tmp_path, coverage=[40, 100])
    assert [e["event"] for e in events] == ["view_change"]
    assert events[0]["payload"] == {
        "control": "coverage",
        "value": [40, 100],
        "previous": [0, 100],
    }
    assert result.control["yrange"] == [40, 100]
    assert list(result.figure.layout.yaxis.range) == [40, 100]
    assert _tag_ys(result.figure) != _tag_ys(figures.task_figure(_first_task())), "tags re-placed"
    back, events = _interact("coverage", tmp_path, control_state=result.control, coverage=[0, 100])
    assert back.control["yrange"] is None
    drawn = figures.task_figure(_first_task())
    assert list(back.figure.layout.yaxis.range) == [0, 100]
    assert back.figure.layout.to_plotly_json() == drawn.layout.to_plotly_json()


@pytest.mark.parametrize("coverage", [[100, 0], [50, 50], [-5, 50], [0, 105], [12.5, 50], "0"])
def test_a_malformed_coverage_value_is_put_back(tmp_path, coverage):
    result, events = _interact("coverage", tmp_path, coverage=coverage)
    assert events == [] and result.coverage == [0, 100]


def test_the_chip_order_reorders_t1s_chips_and_never_the_lines(tmp_path):
    result, events = _interact("chip-order", tmp_path, chip_order="end")
    assert events[0]["payload"] == {"key": "end", "direction": "desc"}
    assert _chip_order(result) == layout.chip_order(_first_task(), "end")
    assert _chip_order(result) != _countries()
    drawn = figures.task_figure(_first_task())
    assert [t.y for t in result.figure.data] == [t.y for t in drawn.data]
    assert result.figure.layout.to_plotly_json() == drawn.layout.to_plotly_json()


@pytest.mark.parametrize(("key", "year"), [("start", 2000), ("end", 2024)])
def test_the_chip_orders_run_highest_first_in_their_year(key, year):
    task = _first_task()
    rows = runtime_data.load_rows()
    value = {}
    for entity in _countries():
        series = runtime_data.series(entity, task.vaccine, rows)
        value[entity] = next(r.coverage_pct for r in series if r.year == year)
    ordered = layout.chip_order(task, key)
    assert [value[e] for e in ordered] == sorted(value.values(), reverse=True)


def test_unticking_a_region_hides_its_countries_and_the_chips_follow(tmp_path):
    asia = layout.regions_on_chart(_first_task())["Asia"]
    others = [r for r in layout.REGIONS if r != "Asia"]
    result, events = _interact("regions", tmp_path, regions=others)
    payload = events[0]["payload"]
    assert payload["control"] == "region" and payload["action"] == "hide"
    assert payload["value"] == [e for e in _countries() if e not in asia]
    assert _ticked(result) == payload["value"]
    assert result.regions == others
    again = tmp_path / "again"
    again.mkdir()
    shown, events = _interact(
        "regions", again, control_state=result.control, regions=list(layout.REGIONS)
    )
    assert [e["payload"]["action"] for e in events] == ["show"]
    assert _ticked(shown) == _countries()


def test_a_chip_unticks_its_region(tmp_path):
    result, _events = _interact("chips", tmp_path, chips=[e for e in _countries() if e != "India"])
    assert "Asia" not in result.regions and "Africa" in result.regions


def test_a_region_untick_that_would_empty_the_chart_is_refused(tmp_path):
    only_europe = _view(selected=["Ukraine"])
    result, events = _interact("regions", tmp_path, control_state=only_europe, regions=[])
    assert events == []
    assert result.control["selected"] == ["Ukraine"]
    assert result.regions == ["Europe"], "the box is ticked again"


def test_b_t1_has_no_european_country_so_its_europe_box_is_disabled():
    (b_t1,) = [t for t in tasks.for_form("B") if t.task_id == "T1"]
    assert layout.regions_on_chart(b_t1)["Europe"] == []

    def walk(node):
        yield node
        children = getattr(node, "children", None)
        for child in children if isinstance(children, (list, tuple)) else [children]:
            if child is not None and not isinstance(child, str):
                yield from walk(child)

    screen = layout.task_screen(b_t1, True, 1, 6)
    (regions,) = [
        node for node in walk(screen) if getattr(node, "id", None) == layout.control_id("regions")
    ]
    disabled = {o["value"]: o["disabled"] for o in regions.options}
    assert disabled == {"Africa": False, "Asia": False, "Americas": False, "Europe": True}


def test_show_turns_t1s_points_and_name_tags_off(tmp_path):
    result, events = _interact("display", tmp_path, display=["points"])
    assert events[0]["payload"] == {
        "control": "display",
        "value": ["points"],
        "previous": ["points", "tags"],
    }
    tags = [a for a in result.figure.layout.annotations if (a.name or "").startswith(figures.TAG)]
    assert tags and all(a.visible is False for a in tags)
    bare, _events = _interact("display", tmp_path, control_state=result.control, display=[])
    assert all(trace.mode == "lines" for trace in bare.figure.data)


def test_reset_view_undoes_t1s_extra_controls(tmp_path):
    changed = _view(order="end", yrange=[40, 100], display=["tags"])
    result, events = _interact("reset", tmp_path, control_state=changed)
    previous = events[0]["payload"]["previous"]
    assert (previous["order"], previous["yrange"], previous["display"]) == (
        "end",
        [40, 100],
        ["tags"],
    )
    assert result.coverage == [0, 100] and result.order == "alpha"
    assert result.display == ["points", "tags"]
    assert result.group is not no_update, "the chips go back to A-Z"
    drawn = figures.task_figure(_first_task())
    assert result.figure.layout.to_plotly_json() == drawn.layout.to_plotly_json()
    assert all(trace.mode == "lines+markers" for trace in result.figure.data)


@pytest.mark.parametrize(
    ("triggered", "kwargs"),
    [
        ("coverage", {"coverage": [0, 100]}),
        ("chip-order", {"chip_order": "alpha"}),
        ("regions", {"regions": list(layout.REGIONS)}),
        ("display", {"display": ["points", "tags"]}),
    ],
)
def test_t1s_extra_controls_as_they_stand_log_nothing(tmp_path, triggered, kwargs):
    """Dash fires each control's callback when the screen is built, with its starting value."""
    result, events = _interact(triggered, tmp_path, **kwargs)
    assert result == app.UNCHANGED and events == []


@pytest.mark.parametrize(
    ("triggered", "kwargs"),
    [
        ("coverage", {"coverage": [40, 100]}),
        ("chip-order", {"chip_order": "end"}),
        ("regions", {"regions": ["Africa"]}),
        ("display", {"display": []}),
        ("regions", {"regions": "Asia"}),
        ("chip-order", {"chip_order": ["end"]}),
    ],
)
def test_t6_and_malformed_values_take_no_extra_control(tmp_path, triggered, kwargs):
    """T6, the other line chart, has none of T1's extra controls; and a value of the wrong type
    (a string for a list, a list for a key) is no press on T1 either."""
    result, events = _interact(triggered, tmp_path, state=_t6_state(), **kwargs)
    assert result == app.UNCHANGED and events == []
    if isinstance(kwargs.get("regions"), str) or isinstance(kwargs.get("chip_order"), list):
        result, events = _interact(triggered, tmp_path, **kwargs)
        assert result == app.UNCHANGED and events == []


@pytest.mark.parametrize(
    "stored",
    [{"order": "bogus"}, {"yrange": [100, 0]}, {"yrange": "40"}, {"display": "points"}],
)
def test_a_malformed_stored_extra_control_falls_back(tmp_path, stored):
    result, _events = _interact("chips", tmp_path, control_state=_view(**stored), chips=["China"])
    assert result.control["order"] == "alpha"
    assert result.control["yrange"] is None
    assert result.control["display"] == ["points", "tags"]


def test_a_zoom_is_kept_in_the_view_and_every_redraw_keeps_it(tmp_path):
    """The range is kept in the view, because a redraw would otherwise put the axis back. Reset
    view undoes it (since 2026-10-12), and so does the modebar's own reset."""
    zoom = {"xaxis.range[0]": 2005.0, "xaxis.range[1]": 2015.0}
    zoomed, _events = _interact("chart.relayoutData", tmp_path, relayout=zoom)
    assert zoomed.figure is no_update, "Plotly has drawn the zoom already"
    assert zoomed.control["xrange"] == [2005.0, 2015.0]
    assert zoomed.years == [2005, 2015], "the Years slider follows the zoom"

    chip, _events = _interact("chips", tmp_path, control_state=zoomed.control, chips=["China"])
    assert list(chip.figure.layout.xaxis.range) == [2005.0, 2015.0]
    reset, _events = _interact("reset", tmp_path, control_state=chip.control)
    assert reset.control["xrange"] is None
    assert reset.years == [1985, 2024]

    undone, _events = _interact(
        "chart.relayoutData",
        tmp_path,
        control_state=zoomed.control,
        relayout={"xaxis.autorange": True},
    )
    assert undone.control["xrange"] is None, "the modebar's reset undoes the zoom"
    assert undone.years == [1985, 2024]
    chip, _events = _interact("chips", tmp_path, control_state=undone.control, chips=["India"])
    assert list(chip.figure.layout.xaxis.range) == list(
        figures.task_figure(_first_task()).layout.xaxis.range
    )


@pytest.mark.parametrize(
    "stored", [[2005], [2015, 2005], ["a", "b"], [True, 2010], [float("nan"), 2010], "2005"]
)
def test_a_malformed_stored_range_is_ignored(tmp_path, stored):
    result, _events = _interact(
        "chips", tmp_path, control_state=_view(xrange=stored), chips=["China"]
    )
    assert result.control["xrange"] is None


def test_zoom_and_pan_are_logged_as_a_view_change_and_nothing_is_sent_back(tmp_path):
    """Plotly has already drawn the zoom. A figure sent in reply put the axis back where it was,
    so every zoom was undone as soon as it reached the server (headless Chrome, 2026-09-26)."""
    result, events = _interact(
        "chart.relayoutData",
        tmp_path,
        relayout={"xaxis.range[0]": 2005.2, "xaxis.range[1]": 2015.8},
    )
    assert [e["event"] for e in events] == ["view_change"]
    assert set(events[0]["payload"]) == {"control", "value", "previous"}
    assert events[0]["payload"]["control"] == "chart"
    assert result._replace(control=no_update, years=no_update) == app.UNCHANGED
    assert result.years == [2006, 2015], "the slider shows the whole years in view"


def test_zooming_after_a_click_is_not_read_as_a_second_click(tmp_path):
    """Regression: `clickData` stays set on the component after a click.

    A zoom therefore arrives with the previous click still in `click_data`. Dispatching on the
    component id alone read that as the participant clicking the same line again, which both logged
    a phantom `line_isolate` and silently un-isolated their chart. The prop id separates them.
    """
    task = _first_task()
    already_isolated = _view(selected=_countries(), isolated=task.entities[0])
    result, events = _interact(
        "chart.relayoutData",
        tmp_path,
        control_state=already_isolated,
        # Exactly what Dash sends: the stale click alongside the new zoom.
        click_data={"points": [{"curveNumber": 0}]},
        relayout={"xaxis.range[0]": 2005.0, "xaxis.range[1]": 2015.0},
    )

    assert [e["event"] for e in events] == ["view_change"]
    assert result.control["isolated"] == task.entities[0], "a zoom must not release the focus"
    assert result.figure is no_update


def test_a_render_time_relayout_is_not_logged_as_an_interaction(tmp_path):
    """Plotly sends relayout on resize and on first paint. Neither is a participant action."""
    result, events = _interact("chart.relayoutData", tmp_path, relayout={"autosize": True})
    assert result == app.UNCHANGED
    assert events == []


def test_re_rendering_a_task_does_not_log_a_phantom_change(tmp_path):
    """Dash fires every control's callback when a task screen is built, with the values it was
    built with. None of them is a participant action."""
    for triggered, kwargs in (
        ("chips", {"chips": _countries()}),
        ("sort", {"sort_key": "listed"}),
        ("years", {"years": [1985, 2024]}),
        ("show-all", {}),
        ("reset", {}),
        ("chart.restyleData", {"restyle": None}),
        ("chart.clickData", {"click_data": None}),
    ):
        result, events = _interact(triggered, tmp_path, **kwargs)
        assert result == app.UNCHANGED, triggered
        assert events == [], triggered


def test_every_interaction_event_is_attributed_to_the_task_it_happened_on(tmp_path):
    _result, events = _interact("chips", tmp_path, chips=["China"])
    assert events[0]["task_id"] == _first_task().task_id
    assert events[0]["condition"] == "interactive"


def test_the_controls_do_nothing_off_a_task_screen(tmp_path):
    """No chart is showing at consent or the break, so nothing can be interacted with."""
    for stage in (Stage.CONSENT, Stage.INSTRUCTIONS, Stage.LOAD, Stage.BREAK, Stage.COMPLETE):
        result = app.control_step(
            "chips",
            _state(stage, first_condition="interactive").to_dict(),
            {},
            None,
            chips=["China"],
            log_dir=tmp_path,
        )
        assert result == app.UNCHANGED, f"{stage.value} has no chart to control"


def test_a_stale_control_state_from_the_previous_task_is_discarded(tmp_path):
    """Entities from the previous task must not leak into this one's filter or chart."""
    stale = {"selected": ["Ukraine", "Pakistan"], "isolated": "Ukraine"}
    result, _events = _interact("chips", tmp_path, control_state=stale, chips=["China", "India"])
    assert result.control["isolated"] is None, "an isolation on an absent series must not survive"
    assert result.control["selected"] == ["China", "India"]
    assert _drawn(result.figure) == {"China", "India"}


def test_a_view_from_another_task_is_discarded_even_when_its_entities_fit(tmp_path):
    """The store outlives the screen. Only its key tells one task's view from the next one's.

    The previous task's isolation names an entity this task also has, so filtering by entity alone
    would carry it over -- and the participant's first click here would appear to do nothing.
    """
    task = _first_task()
    for screen in ("0/P0", f"1/{task.task_id}", None):
        leftover = {"screen": screen, "selected": ["China"], "isolated": task.entities[0]}
        result, events = _interact(
            "chart.clickData",
            tmp_path,
            control_state=leftover,
            click_data={"points": [{"curveNumber": 0}]},
        )
        # Fresh view, so the click isolates rather than releases.
        assert events[-1]["payload"] == {"entity": task.entities[0], "isolated": True}, screen
        assert result.control["selected"] == _countries(), screen
        assert result.control["screen"] == f"0/{task.task_id}"


@pytest.mark.parametrize(
    "stored",
    [
        {"sort": "desc"},
        {"sort": 7},
        {"bands": [0, 40]},
        {"bands": "0"},
        {"isolated": "Ukraine"},
        {"selected": "China"},
    ],
)
def test_a_malformed_stored_view_falls_back_to_the_fresh_one(tmp_path, stored):
    """The store is written by this app, but it lives in the browser. Whatever it says is checked
    against the task: a line chart has no bar sort and no key."""
    result, _events = _interact("chips", tmp_path, control_state=_view(**stored), chips=["China"])
    assert result.control["sort"] is None, "a line chart has no sort"
    assert result.control["bands"] == []
    assert result.control["isolated"] is None


def test_the_view_callback_reads_the_controls_by_pattern_and_the_chart_by_name():
    """Each chart type has its own controls and the static condition has none. Only a pattern
    (`ALL`) can read a set that differs by screen; a named id absent from the page stops a callback
    in the browser. The chart itself is on every task screen, in both conditions."""
    instance = app.create_app()
    base = _ids(instance.layout)
    static = _ids(app.render(_state(Stage.TASK, first_condition="static")))
    (view,) = [
        callback
        for callback in instance.callback_map.values()
        if "chart" in {i["id"] for i in callback["inputs"]}
    ]
    named = {i["id"] for i in view["inputs"] if not i["id"].startswith("{")}
    named |= {s["id"] for s in view["state"]}
    assert named <= base | static, "everything named is on a static task screen too"
    patterns = {json.loads(i["id"])["control"] for i in view["inputs"] if i["id"].startswith("{")}
    assert patterns == set(app.CONTROLS)


def test_the_chart_changes_nothing_on_a_static_render(tmp_path):
    """Plotly's render-time relayout reaches the server in the static condition too. It must be
    ignored there, as in the interactive condition: no event, no change to the chart."""
    static = _state(Stage.TASK, first_condition="static").to_dict()
    for relayout in ({"autosize": True}, {}, None):
        result = app.control_step(
            "chart.relayoutData",
            static,
            {"session_id": "s"},
            None,
            relayout=relayout,
            log_dir=tmp_path,
        )
        assert result == app.UNCHANGED
    assert _events(tmp_path) == []


# --- The legend (line charts) ---------------------------------------------------------------------


def _legend(indices, values):
    """What Plotly sends as `restyleData` for a legend click."""
    return [{"visible": values}, indices]


def test_a_legend_click_hides_a_line_the_chips_follow_and_it_is_logged(tmp_path):
    task = _first_task()
    index = list(task.entities).index("Gabon")
    result, events = _interact(
        "chart.restyleData", tmp_path, restyle=_legend([index], ["legendonly"])
    )
    assert [e["event"] for e in events] == ["filter_change"]
    assert events[0]["payload"]["control"] == "legend"
    assert events[0]["payload"]["action"] == "hide"
    assert "Gabon" not in _ticked(result)
    assert _drawn(result.figure) == set(_countries()) - {"Gabon"}


def test_a_legend_click_on_a_hidden_line_shows_it(tmp_path):
    task = _first_task()
    index = list(task.entities).index("Gabon")
    hidden = _view(selected=[e for e in _countries() if e != "Gabon"])
    result, events = _interact(
        "chart.restyleData", tmp_path, control_state=hidden, restyle=_legend([index], [True])
    )
    assert events[0]["payload"]["action"] == "show"
    assert _drawn(result.figure) == set(_countries())


def test_a_legend_double_click_shows_one_line_alone_and_a_second_brings_all_back(tmp_path):
    task = _first_task()
    indices = list(range(len(task.entities)))
    only_first = [True] + ["legendonly"] * (len(indices) - 1)
    result, events = _interact("chart.restyleData", tmp_path, restyle=_legend(indices, only_first))
    assert events[0]["payload"]["action"] == "only"
    assert events[0]["payload"]["value"] == [task.entities[0]]
    assert _drawn(result.figure) == {task.entities[0]}

    result, events = _interact(
        "chart.restyleData",
        tmp_path,
        control_state=result.control,
        restyle=_legend(indices, [True]),
    )
    # Each call logs to its own session file, read back in file-name order: compare as a set.
    assert sorted(e["payload"]["action"] for e in events) == ["only", "show"]
    assert _drawn(result.figure) == set(_countries())


def test_a_legend_click_that_would_empty_the_chart_is_undone(tmp_path):
    """Plotly has hidden the line by the time the click arrives. The figure sent back shows it
    again, and the chip stays ticked."""
    result, events = _interact(
        "chart.restyleData",
        tmp_path,
        control_state=_view(selected=["China"]),
        restyle=_legend([list(_first_task().entities).index("China")], ["legendonly"]),
    )
    assert events == []
    assert _drawn(result.figure) == {"China"} and _ticked(result) == ["China"]
    assert result.figure.layout.uirevision is None, "the figure is applied exactly as sent"


def test_a_legend_double_click_that_hid_world_is_undone(tmp_path):
    """World has no legend entry, but a double click elsewhere can hide it in the browser. It
    changes no country, so nothing is logged and the chart is put back."""
    world = list(tasks.PRACTICE.entities).index("World")
    result, events = _interact(
        "chart.restyleData",
        tmp_path,
        state=_practice_state(),
        restyle=_legend([world], ["legendonly"]),
    )
    assert events == []
    assert _drawn(result.figure) == {"Myanmar", "World"}


@pytest.mark.parametrize(
    "restyle",
    [
        None,
        [],
        [{"line.width": [3]}, [0]],
        [{"visible": [True, True]}, [0]],
        [{"visible": [True]}, [99]],
        [{"visible": [True]}, "0"],
        "legend",
    ],
)
def test_a_restyle_that_is_not_a_legend_click_is_ignored(tmp_path, restyle):
    result, events = _interact("chart.restyleData", tmp_path, restyle=restyle)
    assert result == app.UNCHANGED
    assert events == []


# --- The bar, heatmap, scatter and map controls --------------------------------------------------


def _position(chart: str) -> int:
    return next(i for i, task in enumerate(tasks.for_form("A")) if task.chart == chart)


def _task_at(chart: str):
    return tasks.for_form("A")[_position(chart)]


def _view_at(chart: str, **kwargs):
    """A control state belonging to form A's `chart` item, first half."""
    return {"screen": f"0/{_task_at(chart).task_id}", **kwargs}


def _interact_on(chart, triggered, tmp_path, control_state=None, **kwargs):
    """Run one control interaction on form A's `chart` item. Returns (the result, events)."""
    state = _state(Stage.TASK, first_condition="interactive", task_index=_position(chart))
    return _interact(
        triggered, tmp_path, control_state=control_state, state=state.to_dict(), **kwargs
    )


@pytest.mark.parametrize(("key", "direction", "sign"), [("desc", "desc", -1), ("asc", "asc", 1)])
def test_sorting_the_bars_reorders_them_and_logs_it(tmp_path, key, direction, sign):
    result, events = _interact_on("bar", "sort", tmp_path, sort_key=key)
    assert [e["event"] for e in events] == ["sort_change"]
    assert events[0]["payload"] == {"key": key, "direction": direction}
    assert events[0]["task_id"] == _task_at("bar").task_id
    values = dict(zip(result.figure.data[0].x, result.figure.data[0].y, strict=True))
    order = list(result.figure.layout.xaxis.categoryarray)
    assert order == sorted(order, key=lambda name: sign * values[name])
    assert result.control["sort"] == key
    assert _chip_order(result) == _countries(_task_at("bar")), "the chips stay in the listed order"


def test_sorting_the_bars_back_to_a_z_restores_the_listed_order(tmp_path):
    result, events = _interact_on(
        "bar", "sort", tmp_path, control_state=_view_at("bar", sort="desc"), sort_key="alpha"
    )
    assert list(result.figure.layout.xaxis.categoryarray) == list(_task_at("bar").entities)
    assert events[0]["payload"] == {"key": "alpha", "direction": "none"}


def test_a_freshly_rendered_sort_logs_nothing(tmp_path):
    """Dash fires the radio's callback when each screen is built. That is not a sort."""
    for chart, key in (("bar", "alpha"), ("heatmap", "default")):
        result, events = _interact_on(chart, "sort", tmp_path, sort_key=key)
        assert result == app.UNCHANGED
        assert events == []


def test_a_chip_fades_a_bar_in_place(tmp_path):
    names = _countries(_task_at("bar"))
    result, events = _interact_on("bar", "chips", tmp_path, chips=names[1:])
    assert events[0]["payload"]["control"] == "chips"
    assert list(result.figure.data[0].marker.opacity) == [config.FADED_OPACITY] + [1.0] * (
        len(names) - 1
    )
    assert list(result.figure.data[0].x) == names


@pytest.mark.parametrize(("key", "direction"), [("min", "asc"), ("max", "desc")])
def test_sorting_the_heatmap_rows_reorders_them_and_logs_it(tmp_path, key, direction):
    result, events = _interact_on("heatmap", "sort", tmp_path, sort_key=key)
    assert events[0]["payload"] == {"key": key, "direction": direction}
    cells = result.figure.data[0]
    reported = {
        name: [v for v in row if v is not None] for name, row in zip(cells.y, cells.z, strict=True)
    }
    statistic = min if key == "min" else (lambda values: -max(values))
    order = list(result.figure.layout.yaxis.categoryarray)
    assert order == sorted(order, key=lambda name: statistic(reported[name]))


def test_the_heatmap_has_no_average_sort_any_more(tmp_path):
    """`mean` went after the first pilot session; a stored or sent one is not a sort."""
    result, events = _interact_on("heatmap", "sort", tmp_path, sort_key="mean")
    assert result == app.UNCHANGED and events == []


def test_a_chip_fades_a_heatmap_row_where_it_is_drawn(tmp_path):
    names = _countries(_task_at("heatmap"))
    sorted_view = _view_at("heatmap", sort="min")
    result, _events = _interact_on(
        "heatmap", "chips", tmp_path, control_state=sorted_view, chips=names[1:]
    )
    shapes = [s for s in result.figure.layout.shapes if (s.name or "").startswith("cell:")]
    faded = {s.name for s in shapes if s.opacity != 1}
    assert faded == {f"cell:{names[0]}"}
    position = list(result.figure.layout.yaxis.categoryarray).index(names[0])
    margin = result.figure.layout.margin
    row_px = (config.CHART_HEIGHT - margin.t - margin.b) / len(names)
    top = round(position - 0.5 + 2 / row_px, 6)
    assert all(f",{top} " in s.path for s in shapes if s.name == f"cell:{names[0]}")


def test_a_chip_hides_a_scatter_dot_and_its_legend_entry_stays(tmp_path):
    names = _countries(_task_at("scatter"))
    result, events = _interact_on("scatter", "chips", tmp_path, chips=names[1:])
    assert events[0]["payload"]["action"] == "hide"
    visible = {trace.name: trace.visible for trace in result.figure.data}
    assert visible[names[0]] == "legendonly"
    assert _drawn(result.figure) == set(names[1:])


def _key_index(chart: str, lower: int) -> int:
    """The key button for the band starting at `lower`."""
    (block,) = [b for b in figures.key_blocks(chart) if b.lower == lower]
    return block.index


def _pressed(result) -> list[int]:
    return [i for i, cls in enumerate(result.keys) if "is-on" in cls]


def test_a_key_colour_highlights_its_band_on_the_map_and_logs_it(tmp_path):
    """visual-spec.md section 7.4: a click on the 0-40 block leaves only those countries at full
    strength. A-T5's three countries below 50% are all in it."""
    index = _key_index("map", 0)
    result, events = _interact_on("map", "key-band", tmp_path, key_band=index)
    assert [e["event"] for e in events] == ["filter_change"]
    assert events[0]["payload"] == {
        "control": "key",
        "action": "add",
        "value": [0],
        "previous": [],
    }
    assert result.control["bands"] == [0]
    assert figures.full_strength(result.figure) == [z < 40 for z in result.figure.data[0].z]
    assert _pressed(result) == [index]


def test_a_second_click_on_the_colour_releases_it(tmp_path):
    index = _key_index("map", 0)
    result, events = _interact_on(
        "map", "key-band", tmp_path, control_state=_view_at("map", bands=[0]), key_band=index
    )
    assert events[0]["payload"] == {
        "control": "key",
        "action": "remove",
        "value": [],
        "previous": [0],
    }
    assert all(figures.full_strength(result.figure))
    assert _pressed(result) == []


def test_two_colours_highlight_together(tmp_path):
    """The two darkest bands are the countries below 50%: the key names no threshold, and the reader
    works out which bands to choose (study-design.md section 4, T5)."""
    result, events = _interact_on(
        "map",
        "key-band",
        tmp_path,
        control_state=_view_at("map", bands=[0]),
        key_band=_key_index("map", 40),
    )
    assert events[0]["payload"]["value"] == [0, 40]
    assert figures.full_strength(result.figure) == [z < 50 for z in result.figure.data[0].z]
    assert sum(figures.full_strength(result.figure)) == 3, "A-T5's key"


def test_a_key_colour_fades_the_scatter_dots_of_other_colours(tmp_path):
    """A-T3: more than +40 holds the key, Niger, and two others; the key always shares its colour
    (the acceptance rule), so the key narrows the choice and never names the answer."""
    result, events = _interact_on(
        "scatter", "key-band", tmp_path, key_band=_key_index("scatter", 40)
    )
    assert events[0]["payload"]["value"] == [40]
    strong = {t.name for t in result.figure.data if t.opacity != config.FADED_OPACITY}
    assert strong == {"Burkina Faso", "Ethiopia", "Niger"}
    faded_names = {
        a.name for a in result.figure.layout.annotations if a.opacity == config.FADED_OPACITY
    }
    assert faded_names == {f"dot:{t.name}" for t in result.figure.data} - {
        f"dot:{name}" for name in strong
    }


def test_a_key_colour_fades_heatmap_cells_not_rows(tmp_path):
    """A-T4: 20-30 holds only Chad's 2000 and 2005 cells; Chad's other cells fade with the rest."""
    result, _events = _interact_on(
        "heatmap", "key-band", tmp_path, key_band=_key_index("heatmap", 20)
    )
    cells = [s for s in result.figure.layout.shapes if (s.name or "").startswith("cell:")]
    strong = [s for s in cells if s.opacity != config.FADED_OPACITY]
    assert [s.name for s in strong] == ["cell:Chad", "cell:Chad"]


def test_a_chip_and_a_key_colour_combine(tmp_path):
    """A country its chip faded stays faded when its band is highlighted."""
    task = _task_at("map")
    names = _countries(task)
    lowest = min(range(len(names)), key=lambda i: figures.task_figure(task).data[0].z[i])
    keep = [name for i, name in enumerate(names) if i != lowest]
    result, _events = _interact_on("map", "chips", tmp_path, chips=keep)
    result, _events = _interact_on(
        "map", "key-band", tmp_path, control_state=result.control, key_band=_key_index("map", 0)
    )
    assert figures.full_strength(result.figure)[lowest] is False


@pytest.mark.parametrize("pressed", [None, -1, 7, 99, True, "0"])
def test_a_press_that_names_no_key_button_changes_nothing(tmp_path, pressed):
    """`view` passes None for the render-time call, when the buttons are inserted with n_clicks
    0."""
    result, events = _interact_on("map", "key-band", tmp_path, key_band=pressed)
    assert result == app.UNCHANGED and events == []


@pytest.mark.parametrize("chart", ["line", "bar"])
def test_a_chart_without_a_key_takes_no_key_press(tmp_path, chart):
    result, events = _interact_on(chart, "key-band", tmp_path, key_band=0)
    assert result == app.UNCHANGED and events == []


def test_a_malformed_stored_band_is_dropped(tmp_path):
    stored = _view_at("map", bands=[0, "x", 13, True, 40.0, {"a": 1}, 0])
    result, _events = _interact_on(
        "map", "key-band", tmp_path, control_state=stored, key_band=_key_index("map", 90)
    )
    assert result.control["bands"] == [0, 90]


def test_reset_view_on_the_map_releases_every_colour(tmp_path):
    names = _countries(_task_at("map"))
    changed = _view_at("map", bands=[0, 40], selected=names[:3])
    result, events = _interact_on("map", "reset", tmp_path, control_state=changed)
    assert events[0]["event"] == "view_reset"
    assert events[0]["payload"]["previous"]["bands"] == [0, 40]
    assert result.control["bands"] == []
    assert _pressed(result) == []
    assert result.sort is no_update, "the map has no sort control to set back"
    assert all(figures.full_strength(result.figure))


@pytest.mark.parametrize(
    ("prop_id", "value", "expected"),
    [
        ('{"control":"key-band","index":3}.n_clicks', 1, 3),
        ('{"control":"key-band","index":3}.n_clicks', 0, None),
        ('{"control":"key-band","index":3}.n_clicks', None, None),
        ('{"control":"reset","index":0}.n_clicks', 1, None),
        ("chart.clickData", {"points": []}, None),
    ],
)
def test_only_a_clicked_key_button_is_a_key_press(prop_id, value, expected):
    assert app._key_press({"prop_id": prop_id, "value": value}) == expected


@pytest.mark.parametrize("chart", ["bar", "scatter", "heatmap", "map"])
def test_a_click_on_anything_but_a_line_isolates_nothing(tmp_path, chart):
    result, events = _interact_on(
        chart, "chart.clickData", tmp_path, click_data={"points": [{"curveNumber": 0}]}
    )
    assert result == app.UNCHANGED
    assert events == []


@pytest.mark.parametrize("chart", ["line", "bar", "scatter", "heatmap", "map"])
def test_a_control_for_another_chart_type_changes_nothing(tmp_path, chart):
    """A control arriving on a screen whose chart has no such control is not an action."""
    foreign = {
        "sort": {"sort_key": "coverage" if chart != "line" else "desc"},
        "key-band": {"key_band": 0},
        "show-all": {},
        "years": {"years": [2005, 2010]},
        "chart.restyleData": {"restyle": [{"visible": ["legendonly"]}, [0]]},
    }
    own = {
        "line": {"show-all", "years", "chart.restyleData"},
        "bar": {"sort"},
        "heatmap": {"sort", "key-band"},
        "scatter": {"key-band"},
        "map": {"key-band"},
    }[chart]
    for triggered, kwargs in foreign.items():
        if triggered in own and triggered != "sort":
            continue
        state = _state(Stage.TASK, first_condition="interactive", task_index=_position(chart))
        if chart == "line":
            state = _state(Stage.TASK, first_condition="interactive")
        result, events = _interact(triggered, tmp_path, state=state.to_dict(), **kwargs)
        assert result == app.UNCHANGED, triggered
        assert events == [], triggered


def test_only_t1s_order_moves_the_chips_and_then_the_group_is_rebuilt(tmp_path):
    """Dash 4 loses a chip's flag-and-name label when it moves between row checklists, so a
    reorder rebuilds the Countries group (layout.chip_group). Only T1's Order reorders them."""
    for triggered, kwargs in (
        ("chips", {"chips": _countries()[:2]}),
        ("years", {"years": [2005, 2015]}),
        ("chart.clickData", {"click_data": {"points": [{"curveNumber": 0}]}}),
    ):
        result, _events = _interact(triggered, tmp_path, **kwargs)
        assert _chip_order(result) == _countries(), triggered
        assert result.group is no_update, triggered
    reordered, _events = _interact("chip-order", tmp_path, chip_order="end")
    rebuilt = [node for node in reordered.group if getattr(node, "id", None)]
    assert [node.id for node in rebuilt] == [layout.control_id("chips", i) for i in (0, 1)]
    assert [o["value"] for node in rebuilt for o in node.options] == _chip_order(reordered)
    outputs = app.view_outputs(reordered, [1, 2, 0, 1, 0, 0, 1, 1, 1, 1])
    assert outputs[1] == [reordered.group] and outputs[2] == [no_update, no_update]


def test_the_practice_has_one_row_of_chips():
    """Its second row would be empty; an empty checklist is left out."""
    group = layout.chip_group(tasks.PRACTICE, ["Myanmar"], ["Myanmar"])
    assert [getattr(node, "id", None) for node in group][1:] == [layout.control_id("chips", 0)]


def test_every_pattern_output_is_a_list_one_entry_per_component(tmp_path):
    """Dash 4 refuses a bare `no_update` for an `ALL` output with a server error. Every such
    output is a list as long as the components it matched, whatever the result."""
    changed, _events = _interact("chips", tmp_path, chips=_countries()[:2])
    reset, _events = _interact(
        "reset", tmp_path, control_state=_view(xrange=[2004.75, 2015.25], order="end")
    )
    keyed, _events = _interact_on("map", "key-band", tmp_path, key_band=_key_index("map", 0))
    for result in (changed, changed._replace(chips=no_update), reset, keyed):
        for counts in (
            [1, 2, 0, 1, 0, 0, 1, 1, 1, 1],
            [1, 1, 1, 0, 0, 0, 0, 0, 0, 0],
            [1, 2, 0, 0, 7, 7, 0, 0, 0, 0],
            [0] * 10,
        ):
            outputs = app.view_outputs(result, counts)
            assert len(outputs) == 13
            for output, count in zip(outputs[1:11], counts, strict=True):
                assert isinstance(output, list) and len(output) == count
    t1 = app.view_outputs(reset, [1, 2, 0, 1, 0, 0, 1, 1, 1, 1])
    assert t1[4] == [[1985, 2024]], "Years set back"
    assert t1[7] == [[0, 100]] and t1[8] == ["alpha"] and t1[10] == [["points", "tags"]]
    assert t1[9] == [list(layout.REGIONS)], "every region ticked again"
    pressed = app.view_outputs(keyed, [1, 3, 0, 0, 7, 7, 0, 0, 0, 0])
    index = _key_index("map", 0)
    assert pressed[5][index] == "ui-key is-on" and pressed[6][index] == "true"
    assert pressed[6].count("true") == 1


def test_every_sort_key_has_a_direction():
    keys = {value for _legend, options in layout.SORTS.values() for value, _label in options}
    keys |= {value for value, _label in layout.CHIP_ORDERS}
    assert keys == set(app._SORT_DIRECTION)


# --- Validation refuses rather than advancing -----------------------------------------------------


@pytest.mark.parametrize(
    ("stage", "trigger", "kwargs", "expected"),
    [
        (Stage.PARTICIPANT_ID, "participant-button", {"participant_id": "  "}, "participant ID"),
        (Stage.CONSENT, "consent-clock", _consent_kwargs(name=" "), "your full name"),
        (Stage.CONSENT, "consent-clock", _consent_kwargs(date=""), "today's date"),
        (Stage.CONSENT, "consent-clock", _consent_kwargs(signature=None), "sign in the box"),
        (Stage.CONSENT, "consent-clock", _consent_kwargs(signature=[[[1, 1]]]), "sign in the box"),
        (
            Stage.CONSENT,
            "consent-clock",
            _consent_kwargs(signature=[[["x", 1]] * 20]),
            "could not be read",
        ),
        (Stage.CONSENT, "consent-clock", {"consented_at": CONSENTED_AT}, "sign"),
        (Stage.LOAD, "survey-clock", {"survey": {"paas": "lots"}}, "could not be read"),
        (Stage.LOAD, "survey-clock", {"survey": {"a1": 8}}, "could not be read"),
        (Stage.LOAD, "survey-clock", {"survey": {"paas": 10}}, "could not be read"),
        (Stage.DEMOGRAPHICS, "demographics-clock", {"demographics": {"age": 17}}, "18 to 99"),
        (Stage.DEMOGRAPHICS, "demographics-clock", {"demographics": {"age": 21.5}}, "18 to 99"),
        (Stage.DEMOGRAPHICS, "demographics-clock", {"demographics": {"age": "x"}}, "18 to 99"),
    ],
)
def test_incomplete_input_is_refused_without_advancing(stage, trigger, kwargs, expected, tmp_path):
    session, log, screen, error, _spool = app.step(
        trigger, _state(stage).to_dict(), {}, log_dir=tmp_path, **kwargs
    )
    assert expected in error
    assert session is no_update, "a refused step must not advance the session"
    assert screen is no_update
    assert not list(tmp_path.glob("*.jsonl")), "a refused step must not log an answer"


def test_an_invalid_transition_becomes_a_message_not_a_crash(tmp_path):
    """A participant who double-clicks, or resumes a stale tab, must see a message."""
    session, _log, _screen, error, _spool = app.step(
        "consent-clock",
        _state(Stage.TASK).to_dict(),
        {},
        **_consent_kwargs(),
        log_dir=tmp_path,
    )
    assert "Expected stage consent" in error
    assert not (tmp_path / "consent").exists(), "a refused consent must not be stored"
    assert session is no_update


def test_a_log_that_cannot_be_written_is_a_message_not_a_dead_button(tmp_path, monkeypatch):
    """Found in a browser: on a read-only filesystem, Begin raised OSError and returned HTTP 500.

    The renderer shows nothing for a 500, so the participant pressed a button that did nothing.
    """
    monkeypatch.delenv("DATABASE_URL", raising=False)

    def read_only(*_args, **_kwargs):
        raise OSError(30, "Read-only file system")

    monkeypatch.setattr("src.logging.JsonlSink.__init__", read_only)
    session, _log, screen, error, _spool = app.step(
        "begin-button", _state(Stage.INSTRUCTIONS).to_dict(), {}, log_dir=tmp_path
    )
    assert error == ""
    assert session is no_update, "the session must not advance past a log that was never written"
    _assert_blocked(screen)


def _assert_blocked(screen, position=None):
    """S4: the screen's content is the blocking message alone, announced (the handoff's S4)."""
    main = screen.children[1]
    (block,) = [
        n for n in _nodes(main) if "msg-block--system" in (getattr(n, "className", "") or "")
    ]
    assert block.to_plotly_json()["props"]["role"] == "alert"
    text = " ".join(t for t in _nodes(block) if isinstance(t, str))
    assert all(sentence in text for sentence in layout.BLOCKED)
    assert " ".join(layout.BLOCKED) == app.UNSAVEABLE
    labels = [n.children for n in _nodes(main) if getattr(n, "className", None) == "position"]
    assert labels == ([position] if position else [])
    assert screen.className == "app", "on the plain ground"
    assert "flow-error" in _ids(screen)


def test_a_deployment_without_a_database_refuses_instead_of_losing_the_data(monkeypatch):
    """On Vercel a JSONL file is unwritable or lost with the instance, so it is never the sink."""
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("VERCEL", "1")
    session, _log, screen, error, _spool = app.step(
        "begin-button", _state(Stage.INSTRUCTIONS).to_dict(), {}
    )
    assert error == ""
    assert session is no_update
    _assert_blocked(screen)


# --- Timing ---------------------------------------------------------------------------------------


def test_elapsed_subtracts_two_browser_timestamps():
    assert app._elapsed(1000.0, 2500.5) == (1500.5, None)


def test_elapsed_subtracts_stamps_from_the_same_page_load():
    origin = 1_758_000_000_000.25
    started = {"t": 1000.0, "origin": origin}
    submitted = {"t": 2500.5, "origin": origin}
    assert app._elapsed(started, submitted) == (1500.5, None)


@pytest.mark.parametrize(("started", "submitted"), [(None, 1.0), (1.0, None), (None, None)])
def test_elapsed_is_none_when_a_timestamp_is_missing(started, submitted):
    """Absent must stay visibly absent; recording it as zero would corrupt a dependent variable."""
    assert app._elapsed(started, submitted) == (None, "missing")


def test_elapsed_rejects_a_clock_that_ran_backwards():
    """performance.now() is monotonic, so a negative span means the stores are out of step."""
    assert app._elapsed(2000.0, 1000.0) == (None, "negative")


def test_elapsed_rejects_a_clock_origin_change():
    """A reload restarts performance.now() at zero. The span is plausible, positive and wrong.

    Here the task appeared 40 s into the first page load and Submit came 3 s after a reload: plain
    subtraction would record a 37-second task as a fast, believable number rather than as absent.
    """
    started = {"t": 40_000.0, "origin": 1_758_000_000_000.0}
    submitted = {"t": 3_000.0, "origin": 1_758_000_050_000.0}
    assert app._elapsed(started, submitted) == (None, "clock_reset")
    # Positive-looking case too: the undercount that plain subtraction could not have caught.
    started = {"t": 500.0, "origin": 1_758_000_000_000.0}
    submitted = {"t": 3_000.0, "origin": 1_758_000_050_000.0}
    assert app._elapsed(started, submitted) == (None, "clock_reset")


# --- Assignment without a database ----------------------------------------------------------------


def test_assignment_is_deterministic_without_a_database():
    """Local walkthroughs must be reproducible for a given participant ID."""
    assert app._assign("P07") == app._assign("P07")


def test_assignment_uses_every_cell():
    cells = {app._assign(f"P{n:02d}") for n in range(40)}
    assert cells == set(db.ASSIGNMENTS.values())


# --- Layout helpers used by the task screen -------------------------------------------------------


def test_gap_note_names_the_series_with_unreported_years():
    """Static participants have no tooltip, so this caption is the only channel for a break."""
    note = layout.gap_note(["United Kingdom", "World"], "HepB3")
    assert note is not None
    text = note.children
    assert "United Kingdom" in text
    # 1985-2018 are unreported, but a line chart's caption names only years from 2000 on, the years
    # every line item asks about (2026-10-12).
    assert "2000-2018" in text and "1985" not in text
    assert "not the same as zero coverage" in text


def test_gap_note_is_absent_when_nothing_is_missing():
    assert layout.gap_note(["Brazil", "World"], "DTP3") is None


def test_the_practice_item_shows_no_gap_note():
    """The practice teaches the interface on complete lines; a gap caption would need explaining
    first."""
    assert layout.gap_note(list(tasks.PRACTICE.entities), tasks.PRACTICE.vaccine) is None


def test_no_chart_in_the_bank_carries_a_gap_note():
    """Drawn from 1985 (2026-10-12), Ukraine's line on A-T1 starts in 1992. A line chart's caption
    names only years from 2000 on, so A-T1 is not captioned, and nor is any other chart (Eduardo,
    visual-spec.md section 3)."""
    for form in ("A", "B"):
        for task in tasks.for_form(form):
            note = layout.gap_note(list(task.entities), task.vaccine, task.years, task.chart)
            assert note is None, (form, task.task_id, note.children)
    reported = [r for r in runtime_data.series("Ukraine", "DTP3") if r.coverage_pct is not None]
    assert reported[0].year == 1992, "the gap the caption leaves unnamed"


def test_a_line_charts_gap_from_2000_on_is_still_captioned():
    """Africa's DTP3 is unreported in 2024 (CLAUDE.md, known gaps): a year a question could ask
    about, so it is still named."""
    note = layout.gap_note(["Africa", "World"], "DTP3")
    assert note is not None and "Africa (2024)" in note.children and "World" not in note.children


@pytest.mark.parametrize(
    ("years", "expected"),
    [
        ([2000], "2000"),
        ([2000, 2001, 2002], "2000-2002"),
        ([2000, 2001, 2002, 2005], "2000-2002, 2005"),
        ([2005, 2000, 2001], "2000-2001, 2005"),
        ([], ""),
    ],
)
def test_year_ranges_compress_runs(years, expected):
    assert layout._year_ranges(years) == expected


# --- The app itself -------------------------------------------------------------------------------


def test_the_app_builds_and_registers_its_callbacks():
    instance = app.create_app()
    assert instance.layout is not None
    assert instance.callback_map, "no callbacks registered"


def test_the_stores_the_callback_reads_are_in_the_base_layout():
    """`step` reads these every click; a missing store is a silent None, not an error."""
    assert {
        "session-state",
        "log-state",
        "task-clock",
        "submit-clock",
        "window-size",
        "page",
    } <= _ids(app.create_app().layout)


def test_the_deployment_entrypoint_is_a_flask_instance():
    """Vercel resolves `src.app:server` and expects Flask, not the dash.Dash named `app`."""
    from flask import Flask

    assert isinstance(app.server, Flask)


# --- Consent --------------------------------------------------------------------------------------


def test_consent_is_logged_once_per_participant_with_the_browser_timestamp(tmp_path):
    events = _run_session(tmp_path)
    consents = [e for e in events if e["event"] == "consent"]
    assert len(consents) == 1, "once per participant, not once per condition"
    consent = consents[0]
    assert consent["payload"]["consented_at"] == CONSENTED_AT, "the browser time, not server_ts"
    assert consent["payload"]["consent_version"] == app.CONSENT_VERSION
    assert consent["condition_order"] == 1


def test_consent_precedes_the_first_condition(tmp_path):
    events = _run_session(tmp_path)
    consent = next(e for e in events if e["event"] == "consent")
    names = [e["event"] for e in events if e["session_id"] == consent["session_id"]]
    assert names.index("consent") < names.index("condition_start")


def test_the_window_size_is_logged_once_beside_consent(tmp_path):
    """Once per participant (schema v10): the first Begin logs it, the second does not."""
    events = _run_session(tmp_path)
    sizes = [e for e in events if e["event"] == "window_size"]
    assert len(sizes) == 1, "once per participant, not once per condition"
    assert sizes[0]["payload"] == WINDOW
    assert sizes[0]["condition_order"] == 1
    names = [e["event"] for e in events if e["session_id"] == sizes[0]["session_id"]]
    assert names.index("consent") < names.index("window_size") < names.index("condition_start")


@pytest.mark.parametrize("window_size", [None, {}, {"width": "wide", "height": -1}])
def test_a_window_size_the_browser_did_not_send_is_null_and_stops_nothing(tmp_path, window_size):
    session, _log, _screen, error, _spool = app.step(
        "begin-button",
        _state(Stage.INSTRUCTIONS).to_dict(),
        {},
        window_size=window_size,
        log_dir=tmp_path,
    )
    assert error == ""
    assert SessionState.from_dict(session).stage is Stage.PRACTICE
    (size,) = [e for e in _events(tmp_path) if e["event"] == "window_size"]
    assert size["payload"] == {"width": None, "height": None}


def test_the_window_size_is_read_whenever_a_screen_appears():
    """Read on every screen and every resize, so the first Begin finds the window as it is."""
    first, second = _run_js(
        [
            [app.WINDOW_SIZE_JS, None, False],
            [app.WINDOW_SIZE_JS, None, False, [], True, [], ["resize", [1280, 600]]],
        ]
    )
    assert first["result"] == WINDOW
    assert first["calls"] == [["listen", "resize"]]
    # The second screen installs no second listener; a resize then updates the store at once.
    assert second["result"] == WINDOW
    assert second["calls"][1:] == [["window-size", {"data": {"width": 1280, "height": 600}}]]
    wiring = app.create_app().callback_map["window-size.data"]
    assert [i["id"] for i in wiring["inputs"]] == ["page"]


def test_consent_without_a_browser_timestamp_is_refused(tmp_path):
    session, _log, screen, error, _spool = app.step(
        "consent-clock", _state(Stage.CONSENT).to_dict(), {}, consented_at=None, log_dir=tmp_path
    )
    assert error
    assert session is no_update


def test_the_consent_version_is_a_hash_of_the_displayed_text():
    import hashlib

    expected = hashlib.sha256(app.CONSENT_TEXT.encode()).hexdigest()[:16]
    assert expected == app.CONSENT_VERSION


# --- Duplicate submission -------------------------------------------------------------------------


def _through_practice(log_dir):
    """Consent, ID, instructions and the practice item. Returns (session, log) on task T1."""
    session = log = None
    for trigger, kwargs in [
        ("consent-clock", _consent_kwargs()),
        ("participant-button", {"participant_id": "P01"}),
        ("begin-button", {}),
        ("submit-clock", {**ANSWER_KWARGS, "duration_ms": 1000.0}),
        ("practice-done-button", {}),
    ]:
        session, log, _screen, error, _spool = app.step(
            trigger, session, log, log_dir=log_dir, **kwargs
        )
        assert error == ""
    return session, log


def test_an_answer_already_recorded_is_not_recorded_again(tmp_path):
    session, log = _through_practice(tmp_path)
    before = session
    session, log, _screen, error, _spool = app.step(
        "submit-clock", before, log, log_dir=tmp_path, **ANSWER_KWARGS, duration_ms=900.0
    )
    assert error == ""

    # The same Submit arriving again with the stale session state it was sent with.
    repeat = app.step(
        "submit-clock", before, log, log_dir=tmp_path, **ANSWER_KWARGS, duration_ms=950.0
    )
    answers = [e for e in _events(tmp_path) if e["event"] == "answer_submit"]
    assert [a["task_id"] for a in answers] == ["P0", "T1"], "T1 must be recorded exactly once"
    assert repeat == (no_update, no_update, no_update, "", no_update)


def test_a_duplicate_submit_does_not_re_render_the_page(tmp_path):
    """Re-rendering would restamp task-clock and silently reset the timing of the task now on
    screen, so the refusal must leave the page untouched."""
    session, log = _through_practice(tmp_path)
    before = session
    _session, log, _screen, _error, _spool = app.step(
        "submit-clock", before, log, log_dir=tmp_path, **ANSWER_KWARGS, duration_ms=900.0
    )
    _s, _l, screen, _e, _sp = app.step(
        "submit-clock", before, log, log_dir=tmp_path, **ANSWER_KWARGS, duration_ms=950.0
    )
    assert screen is no_update


def test_submit_with_no_task_on_screen_is_a_message_not_a_crash(tmp_path):
    _session, _log, _screen, error, _spool = app.step(
        "submit-clock", _state(Stage.BREAK).to_dict(), {}, log_dir=tmp_path, **ANSWER_KWARGS
    )
    assert "No task to answer" in error


def test_an_invalid_duration_is_recorded_absent_and_flagged(tmp_path):
    session, log = _through_practice(tmp_path)
    app.step(
        "submit-clock",
        session,
        log,
        log_dir=tmp_path,
        **ANSWER_KWARGS,
        duration_ms=None,
        duration_invalid="clock_reset",
    )
    events = _events(tmp_path)
    answer = next(e for e in events if e["event"] == "answer_submit" and e["task_id"] == "T1")
    end = next(e for e in events if e["event"] == "task_end" and e["task_id"] == "T1")
    for record in (answer, end):
        assert record["payload"]["duration_ms"] is None
        assert record["payload"]["duration_invalid"] == "clock_reset"


# --- Database outage ------------------------------------------------------------------------------


@pytest.fixture
def database(monkeypatch, tmp_path):
    """A configured database whose writes can be switched between failing and succeeding."""
    from src import logging as study_logging

    monkeypatch.setenv("DATABASE_URL", "postgresql://user:pw@host/db")
    monkeypatch.setenv("STUDY_SPOOL_DIR", str(tmp_path / "spool"))
    monkeypatch.setattr(study_logging, "BREAKER", study_logging.CircuitBreaker())
    # No real waiting: the retry loop's sleeps are recorded instead.
    sleeps: list[float] = []
    monkeypatch.setattr(study_logging.time, "sleep", sleeps.append)
    monkeypatch.setattr(db, "register_participant", lambda pid: (1, "static", "A"))

    class Database:
        up = False
        written: list[dict] = []
        slept = sleeps
        breaker_module = study_logging

        @staticmethod
        def insert(record, **kwargs):
            if not Database.up:
                raise db.TransientDatabaseError("Neon compute is suspended")
            Database.written.append(record)

    Database.written = []
    Database.consents = []
    monkeypatch.setattr(db, "insert_event", Database.insert)
    # The consent record is written at the consent click, before an outage in these tests begins.
    monkeypatch.setattr(db, "insert_consent", Database.consents.append)
    return Database


def _drive_with_spool(steps):
    """Run `step` through a sequence, threading every store the way the browser would."""
    session = log = spool = None
    errors = []
    for trigger, kwargs in steps:
        new_session, new_log, _screen, error, new_spool = app.step(
            trigger, session, log, spool=spool, **kwargs
        )
        errors.append(error)
        if new_session is not no_update:
            session = new_session
        if new_log is not no_update:
            log = new_log
        if new_spool is not no_update:
            spool = new_spool
    return session, log, spool, errors


def _full_session_steps():
    steps = [
        ("consent-clock", _consent_kwargs()),
        ("participant-button", {"participant_id": "P01"}),
    ]
    for condition in range(2):
        steps.append(("begin-button", {}))
        if condition == 0:
            steps.append(("submit-clock", {**ANSWER_KWARGS, "duration_ms": 1234.5}))
            steps.append(("practice-done-button", {}))
        steps += [("submit-clock", {**ANSWER_KWARGS, "duration_ms": 1000.0})] * len(
            tasks.for_form("A")
        )
        steps.append(("survey-clock", SURVEY_KWARGS))
        if condition == 0:
            steps.append(("resume-button", {}))
    steps.append(("demographics-clock", {"demographics": DEMOGRAPHICS}))
    return steps


def _to_first_task_offline():
    """Consent to the first scored task with the database down: everything spooled."""
    session, log, spool, errors = _drive_with_spool(_full_session_steps()[:5])
    assert errors == [""] * 5 and spool["pending"] and spool["dropped"] == 0
    state = SessionState.from_dict(session)
    assert state.stage is Stage.TASK and state.task_index == 0
    return session, log, spool


def test_a_full_spool_stops_the_session_at_the_screen_it_was_on(database, monkeypatch):
    """S4 also when the browser spool overflows: an answer that pushes the oldest spooled records
    out is losing data, not holding it (docs/study-design.md section 8). The stores keep what was
    written; the screen is S4, with the position of the task that was answered."""
    session, log, spool = _to_first_task_offline()
    monkeypatch.setattr("src.logging.MAX_PENDING", len(spool["pending"]))
    new_session, _log, screen, error, new_spool = app.step(
        "submit-clock", session, log, spool=spool, **ANSWER_KWARGS, duration_ms=1000.0
    )
    assert error == ""
    assert new_spool["dropped"] > 0
    assert SessionState.from_dict(new_session).task_index == 1, "the answer was written"
    _assert_blocked(screen, "Question 1 of 6")


def test_a_spool_with_room_carries_on(database):
    session, log, spool = _to_first_task_offline()
    _session, _log, screen, error, new_spool = app.step(
        "submit-clock", session, log, spool=spool, **ANSWER_KWARGS, duration_ms=1000.0
    )
    assert error == "" and new_spool["dropped"] == 0
    assert not [n for n in _nodes(screen) if "msg-block" in (getattr(n, "className", "") or "")]
    assert "chart" in _ids(screen), "the next task"


def test_a_session_completes_through_a_database_outage(database, tmp_path):
    """The failure this whole layer exists for: Neon unreachable for an entire session.

    Before, the first write raised out of the callback, Dash returned a 500, and the participant was
    left pressing a Submit button that did nothing while their answer was lost.
    """
    session, _log, spool, errors = _drive_with_spool(_full_session_steps())

    assert errors == [""] * len(errors), "no step may be refused because the database is down"
    assert SessionState.from_dict(session).stage is Stage.COMPLETE
    assert database.written == []

    pending = spool["pending"]
    names = [record["event"] for record in pending]
    assert names.count("answer_submit") == 2 * len(tasks.for_form("A")) + 1
    assert names.count("consent") == 1
    assert names.count("load_rating") == 2
    assert len({record["event_uid"] for record in pending}) == len(pending)

    envelopes = database.breaker_module.read_spool(tmp_path / "spool")
    # Same events, and the same order within each session. Across the two sessions a shared clock
    # tick can interleave them (see `read_spool`), which no analysis depends on.
    for session_id in {r["session_id"] for r in pending}:
        spooled = [
            e["record"]["event_uid"] for e in envelopes if e["record"]["session_id"] == session_id
        ]
        held = [r["event_uid"] for r in pending if r["session_id"] == session_id]
        assert spooled == held, "the file copy must hold the same events, in the same order"
    assert len(envelopes) == len(pending)


def test_an_outage_costs_retry_time_once_not_on_every_event(database):
    """The circuit breaker: after the first exhausted retry, events go straight to the spool."""
    _drive_with_spool(_full_session_steps())
    assert 0 < sum(database.slept) <= database.breaker_module.FULL.budget_s


def test_spooled_events_are_replayed_in_order_when_the_database_returns(database):
    steps = _full_session_steps()
    # Through the practice and its complete screen, leaving the session on T1.
    session, log, spool, _errors = _drive_with_spool(steps[:5])
    backlog = [record["event_uid"] for record in spool["pending"]]
    assert backlog

    database.up = True
    database.breaker_module.BREAKER.reset()
    _new_session, _new_log, _screen, error, new_spool = app.step(
        "submit-clock", session, log, spool=spool, **ANSWER_KWARGS, duration_ms=900.0
    )

    assert error == ""
    assert [r["event_uid"] for r in database.written][: len(backlog)] == backlog
    marker = next(r for r in database.written if r["event"] == "sink_recovered")
    assert marker["payload"]["spooled"] == len(backlog)
    assert marker["participant_id"] == "P01"
    assert new_spool == {"pending": [], "dropped": 0}


def test_a_healthy_database_never_touches_the_spool_store(database):
    database.up = True
    session = log = None
    for trigger, kwargs in _full_session_steps():
        session, log, _screen, error, spool = app.step(trigger, session, log, **kwargs)
        assert error == ""
        assert spool is no_update, f"{trigger} wrote the spool store with nothing to spool"


def test_assignment_failure_is_a_retryable_message(database, monkeypatch):
    """Assignment cannot be spooled or invented without breaking the counterbalancing."""

    def unavailable(pid):
        raise db.TransientDatabaseError("Neon compute is suspended")

    monkeypatch.setattr(db, "register_participant", unavailable)
    session, _log, screen, error, _spool = app.step(
        "participant-button",
        _state(Stage.PARTICIPANT_ID).to_dict(),
        {},
        participant_id="P01",
    )
    assert "could not start your session" in error
    assert session is no_update
    assert screen is no_update
    assert database.slept, "assignment is outside any task window, so it retries"


def test_a_control_still_updates_the_chart_when_logging_fails(database, monkeypatch):
    """Logging used to run before the figure was built, so a failed write swallowed the click."""

    def no_sleeping(_seconds):
        raise AssertionError("interaction events must never retry: it would inflate task time")

    monkeypatch.setattr(database.breaker_module.time, "sleep", no_sleeping)
    result = app.control_step(
        "chips",
        _task_state(),
        {"session_id": str(uuid.uuid4())},
        None,
        chips=["China"],
    )
    assert result.figure is not no_update
    assert [name for row in result.chips for name in row["value"]] == ["China"]
    assert [r["event"] for r in result.spool["pending"]] == ["filter_change"]


# --- Clientside JavaScript ------------------------------------------------------------------------
#
# Nothing in this suite runs a browser, and these functions are the whole of the study's timing
# instrumentation. Node executes them against a stub `window`, which is enough to catch a syntax
# error, a wrong return shape, or a guard that would leave a participant with a dead button.

_NODE_HARNESS = r"""
const calls = [];
const timers = [];
const window = {
  performance: { now: () => 1234.5, timeOrigin: 1758000000000.25 },
  innerWidth: 1366,
  innerHeight: 657,
  // A listener is recorded as ["listen", type]; a case's `triggered` of ["resize", [w, h]] resizes
  // the window and fires it after the function has run.
  listeners: {},
  addEventListener: (type, fn) => { calls.push(["listen", type]); window.listeners[type] = fn; },
  dash_clientside: {
    no_update: "NO_UPDATE",
    PreventUpdate: "PREVENT_UPDATE",
    set_props: (id, props) => calls.push([id, props]),
  },
  setTimeout: (fn, ms) => timers.push([fn, ms]),
  confirm: (message) => { calls.push(["confirm", message]); return window.confirmAnswer; },
  alert: (message) => calls.push(["alert", message]),
  // The signed copy's PDF (assets/consent_pdf.js), recorded as ["pdf", markup]. It is saved at
  // once, unless the markup is "fail".
  studyConsentPdf: (markup) => {
    calls.push(["pdf", markup]);
    return { then: (saved, failed) => (markup === "fail" ? failed(new Error("no PDF")) : saved()) };
  },
};
// Every id is on the page unless a case lists it as gone, as when the screen has moved on. An
// attribute set or removed on an element is recorded as ["attr", id, name, value or null], and a
// focus as ["focus", id].
const element = (id) => ({
  id,
  setAttribute: (name, value) => calls.push(["attr", id, name, value]),
  removeAttribute: (name) => calls.push(["attr", id, name, null]),
  focus: () => calls.push(["focus", id]),
});
const document = { getElementById: (id) => (window.gone.includes(id) ? null : element(id)) };
const cases = JSON.parse(process.argv[1]);
// A case may name what triggered it, as Dash's callback_context does: [prop_id, value]. A function
// that throws (PreventUpdate) has what it threw as its result.
const out = cases.map(([source, arg, fireTimers, extra, confirmAnswer, gone, triggered]) => {
  window.confirmAnswer = confirmAnswer !== false;
  window.gone = gone || [];
  window.dash_clientside.callback_context = {
    triggered: triggered ? [{ prop_id: triggered[0], value: triggered[1] }] : [],
  };
  const fn = eval("(" + source + ")");
  let result;
  try { result = fn(arg, ...(extra || [])); } catch (thrown) { result = thrown; }
  if (fireTimers) { timers.forEach(([f]) => f()); }
  if (triggered && triggered[0] === "resize") {
    [window.innerWidth, window.innerHeight] = triggered[1];
    window.listeners.resize();
  }
  return { result, timers: timers.map(([, ms]) => ms), calls: calls.slice() };
});
console.log(JSON.stringify(out));
"""


def _run_js(cases):
    import shutil
    import subprocess

    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    completed = subprocess.run(
        [node, "-e", _NODE_HARNESS, json.dumps(cases)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
        timeout=30,
    )
    return json.loads(completed.stdout)


def test_the_clock_stamps_carry_their_origin():
    task, submit, no_click = _run_js(
        [
            [app.CLOCK_JS, None, False],
            [app.SUBMIT_JS, 1, False, ["1", "why"]],
            [app.SUBMIT_JS, 0, False, ["1", "why"]],
        ]
    )
    assert {k: task["result"][k] for k in ("t", "origin")} == {
        "t": 1234.5,
        "origin": 1758000000000.25,
    }
    assert submit["result"] == [{"t": 1234.5, "origin": 1758000000000.25}, True, "true"]
    assert no_click["result"] == ["NO_UPDATE", "NO_UPDATE", "NO_UPDATE"]
    # The browser's stamps are exactly what the server subtracts.
    assert app._elapsed(task["result"], submit["result"][0]) == (0.0, None)


_SESSION = {"participant_id": "P01", "condition_index": 0, "stage": "task", "task_index": 2}


def test_the_task_clock_stamps_each_screen_once():
    """A reload re-renders the screen already showing. Restamping it measured from the reload."""
    first, same, next_task, other_participant = _run_js(
        [
            [app.CLOCK_JS, None, False, [_SESSION, None]],
            # The stamp taken before a reload: same screen, a different page load's origin.
            [
                app.CLOCK_JS,
                None,
                False,
                [_SESSION, {"t": 9.0, "origin": 1.0, "screen": "P01/0/task/2"}],
            ],
            [
                app.CLOCK_JS,
                None,
                False,
                [
                    {**_SESSION, "task_index": 3},
                    {"t": 9.0, "origin": 1.0, "screen": "P01/0/task/2"},
                ],
            ],
            [
                app.CLOCK_JS,
                None,
                False,
                [
                    {**_SESSION, "participant_id": "P02"},
                    {"t": 9.0, "origin": 1.0, "screen": "P01/0/task/2"},
                ],
            ],
        ]
    )
    assert first["result"]["screen"] == "P01/0/task/2"
    assert same["result"] == "NO_UPDATE"
    assert next_task["result"]["screen"] == "P01/0/task/3"
    assert other_participant["result"]["screen"] == "P02/0/task/2"


def test_a_reload_mid_task_is_recorded_as_a_clock_reset():
    """End to end across the JS and the server: the kept stamp and a post-reload Submit disagree
    on their origin, so the duration is absent and flagged rather than a quiet undercount."""
    kept = {"t": 800.0, "origin": 1758000000000.0, "screen": "P01/0/task/2"}
    after_reload, submitted = _run_js(
        [[app.CLOCK_JS, None, False, [_SESSION, kept]], [app.SUBMIT_JS, 1, False, ["1", "x"]]]
    )
    assert after_reload["result"] == "NO_UPDATE"
    assert app._elapsed(kept, submitted["result"][0]) == (None, "clock_reset")


def test_submit_is_disabled_on_click_and_the_watchdog_re_enables_it():
    (clicked,) = _run_js([[app.SUBMIT_JS, 1, True, ["1", "why"]]])
    assert clicked["result"][1:] == [True, "true"], "disabled, and marked busy while it saves"
    assert clicked["timers"] == [15000]
    assert clicked["calls"] == [["submit-button", {"disabled": False, "aria-busy": "false"}]], (
        "no popup when complete"
    )


def test_a_watchdog_whose_button_has_gone_leaves_the_page_alone():
    """After the last task the survey is on screen and Submit is gone. Re-enabling a missing id
    made the Dash renderer throw (headless Chrome, 2026-09-23), in every participant's session."""
    # One harness run each: the harness fires every timer armed so far, so cases would mix.
    cases = [
        [app.SUBMIT_JS, 1, True, ["1", "why"], True, ["submit-button"]],
        [app.confirm_js("load-button"), 1, True, [[5], [{"item": "paas"}]], True, ["load-button"]],
        [app.PARTICIPANT_DISABLE_JS, 1, True, [None], True, ["participant-button"]],
    ]
    for case in cases:
        (fired,) = _run_js([case])
        assert fired["timers"], "the watchdog is still armed"
        assert not [call for call in fired["calls"] if call[0] != "confirm"]


def test_an_unclicked_submit_is_not_disabled():
    (initial,) = _run_js([[app.SUBMIT_JS, 0, True, [None, None]]])
    assert initial["result"] == ["NO_UPDATE", "NO_UPDATE", "NO_UPDATE"]
    assert initial["timers"] == []


def test_a_skip_asks_for_confirmation_naming_what_is_missing():
    (skipped,) = _run_js([[app.SUBMIT_JS, 1, False, [None, "  "], True]])
    ((kind, message),) = [call for call in skipped["calls"] if call[0] == "confirm"]
    assert "multiple-choice question" in message
    assert "how you decided" in message
    assert skipped["result"][0]["t"] == 1234.5, "a confirmed skip still submits"
    assert skipped["result"][1] is True


def test_a_written_item_asks_only_about_its_description():
    """T1: a blank or whitespace description asks; a written one never asks about the hidden,
    empty justification box."""
    # One harness run each: its record of calls is shared by every case in a run.
    (blank,) = _run_js([[app.SUBMIT_JS, 1, False, [None, None, "written"], True]])
    (spaces,) = _run_js([[app.SUBMIT_JS, 1, False, ["   ", None, "written"], True]])
    (written,) = _run_js([[app.SUBMIT_JS, 1, False, ["India rose.", None, "written"]]])
    for skipped in (blank, spaces):
        ((_kind, message),) = [call for call in skipped["calls"] if call[0] == "confirm"]
        assert message == "You have not written a description. Continue without answering?"
        assert skipped["result"][1] is True, "a confirmed skip still submits"
    assert not [call for call in written["calls"] if call[0] == "confirm"]
    assert written["result"][1] is True


def test_cancelling_the_skip_popup_leaves_the_participant_on_the_task():
    """No stamp, no disabled button: the task simply carries on."""
    (cancelled,) = _run_js([[app.SUBMIT_JS, 1, True, ["1", ""], False]])
    assert cancelled["result"] == ["NO_UPDATE", "NO_UPDATE", "NO_UPDATE"]
    assert cancelled["timers"] == []


def _survey_ids(*items):
    return [{"type": "survey", "item": item} for item in items]


def test_the_questionnaire_screens_confirm_skips_and_count_them():
    source = app.confirm_js("load-button")
    ids = _survey_ids("paas", "a1", "a2", "c3")
    complete, partial, cancelled = _run_js(
        [
            [source, 1, False, [[5, 6, 7, "x"], ids]],
            [source, 1, False, [[5, None, "", "x"], ids], True],
            [source, 2, False, [[None, 6, 7, "x"], ids], False],
        ]
    )
    assert complete["result"][0]["skipped"] == 0
    assert complete["result"][1] is True
    assert partial["result"][0]["skipped"] == 2
    assert ["confirm", "You have left 2 questions unanswered. Continue without answering?"] in (
        partial["calls"]
    )
    assert cancelled["result"] == ["NO_UPDATE", "NO_UPDATE"]


def test_about_you_counts_questions_not_their_extra_boxes():
    """The text beside "Other" is not a question of its own, and ticking "Prefer not to say"
    answers the age question even with the number box empty."""
    source = app.confirm_js("demographics-button")
    about = [{"type": "about", "item": item} for item in ("pointer", "pointer_other", "age")]
    declined = about + [{"type": "about", "item": "age_prefer_not"}]
    (answered,) = _run_js(
        [[source, 1, False, [["Mouse", None, None, ["Prefer not to say"]], declined]]]
    )
    assert answered["result"][0]["skipped"] == 0
    (blank_age,) = _run_js([[source, 1, False, [["Mouse", "", None], about], True]])
    assert blank_age["result"][0]["skipped"] == 1


# --- The survey and About you, one question per page (layout.pager_screen) ---------------------


def _pager_screen(stage=Stage.LOAD, **kwargs):
    return app._screen(_state(stage, **kwargs))


def _pager_start(stage=Stage.LOAD, **kwargs) -> dict:
    """The pager's state as the screen starts it."""
    (store,) = [
        n for n in _nodes(_pager_screen(stage, **kwargs)) if getattr(n, "id", None) == "pager-state"
    ]
    return store.data


def _pager(state, trigger, value=1, survey=None, about=None, confirm=True):
    """PAGER_JS, run once: `trigger` is "back", "next" or a section's index; `survey` and `about`
    map each field's item to its value. Returns the harness's record of the run."""
    if isinstance(trigger, str):
        prop = f"pager-{trigger}.n_clicks"
    else:
        prop = json.dumps({"index": trigger, "pager": "section"}, separators=(",", ":"))
        prop += ".n_clicks"
    fields = []
    for kind, answers in (("survey", survey or {}), ("about", about or {})):
        fields += [list(answers.values()), [{"type": kind, "item": k} for k in answers]]
    case = [app.PAGER_JS, None, True, [None, None, state, *fields], confirm, [], [prop, value]]
    (run,) = _run_js([case])
    return run


_AGE_FIELD = json.dumps({"item": "age", "type": "about"}, separators=(",", ":"))


def test_the_pager_draws_the_first_page_as_the_screen_starts_it():
    """The screen is built in Python and redrawn by the script: back on the first page, the two
    must agree, or the rail would change under the participant at the first click."""
    screen = _pager_screen(first_condition="interactive")
    nodes = {json.dumps(n.id, sort_keys=True): n for n in _nodes(screen) if getattr(n, "id", None)}

    def parts(part):
        found = [(k, n) for k, n in nodes.items() if k.startswith('{"index"') and f'"{part}"' in k]
        return [n for _k, n in sorted(found, key=lambda kn: json.loads(kn[0])["index"])]

    state = {**_pager_start(first_condition="interactive"), "page": 1, "max": 1}
    result = _pager(state, "back", survey={"paas": 5})["result"]
    (
        new_state,
        hidden,
        classes,
        locked,
        marks,
        subs,
        bars,
        bars_hidden,
        position,
        back_disabled,
        next_hidden,
        finish_hidden,
        errors,
    ) = result
    assert new_state["page"] == 0
    assert hidden == [page.hidden for page in parts("page")]
    assert classes == [b.className for b in parts("section")]
    assert locked == [b.disabled for b in parts("section")]
    assert marks == [m.children for m in parts("mark")]
    assert subs == [s.children for s in parts("sub")]
    assert bars == [b.value for b in parts("bar")]
    assert bars_hidden == [b.hidden for b in parts("bar")]
    assert position == nodes['"pager-position"'].children
    assert (back_disabled, next_hidden, finish_hidden) == (True, False, True)
    assert errors == []


def test_next_moves_on_and_confirms_a_blank_page_first():
    state = _pager_start(first_condition="interactive")
    answered = _pager(state, "next", survey={"paas": 5})
    assert answered["result"][0]["page"] == 1
    # Paas, a1-a9 and b1-b4 after an interactive first half.
    assert answered["result"][8] == "Question 2 of 14"
    assert not [c for c in answered["calls"] if c[0] == "confirm"]
    blank = _pager(state, "next", survey={"paas": None})
    assert blank["result"][0]["page"] == 1
    assert ["confirm", "You have left 1 question unanswered. Continue without answering?"] in (
        blank["calls"]
    )
    assert _pager(state, "next", survey={"paas": None}, confirm=False)["result"] == "PREVENT_UPDATE"


def test_the_pager_ignores_a_button_that_has_only_appeared():
    """Dash fires the callback when a questionnaire screen's buttons first appear, at n_clicks 0.
    Taken as a click, the survey would open on its second page."""
    assert _pager(_pager_start(), "next", value=0)["result"] == "PREVENT_UPDATE"


def test_an_age_the_study_cannot_take_is_refused_on_its_page():
    """Refused by Next, on the age's own page, and marked on the field. The server refuses it too,
    but only at Continue, pages later."""
    state = {**_pager_start(Stage.DEMOGRAPHICS), "page": 1, "max": 1}
    for age in (7, 25.5, 150):
        refused = _pager(state, "next", about={"age": age, "age_prefer_not": []})
        assert refused["result"][0]["page"] == 1, age
        assert refused["result"][12] == [app.AGE_MESSAGE]
        assert ["attr", _AGE_FIELD, "aria-invalid", "true"] in refused["calls"]
    accepted = _pager(state, "next", about={"age": 25, "age_prefer_not": []})
    assert accepted["result"][0]["page"] == 2
    assert accepted["result"][12] == [""]
    assert ["attr", _AGE_FIELD, "aria-invalid", None] in accepted["calls"]
    declined = _pager(state, "next", about={"age": None, "age_prefer_not": [tasks.PREFER_NOT]})
    assert declined["result"][0]["page"] == 2
    assert not [c for c in declined["calls"] if c[0] == "confirm"]


def test_the_rail_reopens_a_finished_section_and_keeps_the_later_one_reachable():
    state = {**_pager_start(first_condition="interactive"), "page": 11, "max": 11}
    at_controls = _pager(state, "next", survey={"b2": 4})["result"]
    assert at_controls[4][0] == "\u2713" and "pager-go--done" in at_controls[2][0]
    reopened = _pager(state, 0)["result"]
    assert reopened[0]["page"] == 0 and reopened[0]["max"] == 11
    assert reopened[2] == ["pager-go pager-go--current", "pager-go pager-go--reached"]
    assert reopened[3] == [False, False]
    assert reopened[5] == ["Question 1 of 10", "4 questions"]


def test_the_last_page_puts_continue_in_place_of_next_and_hands_it_the_focus():
    state = {**_pager_start(first_condition="interactive"), "page": 12, "max": 12}
    run = _pager(state, "next", survey={"b3": 4})
    assert run["result"][0]["page"] == 13
    assert run["result"][9:12] == [False, True, False]
    assert ["focus", "load-button"] in run["calls"]


def test_continue_asks_only_about_the_last_page():
    """Every earlier page's skip was confirmed as it was left, so Continue does not ask again."""
    source = app.confirm_js("load-button")
    ids = _survey_ids("paas", "a1", "a2")
    pager = {"page": 2, "pages": [["paas"], ["a1"], ["a2"]]}
    answered, blank = _run_js(
        [
            [source, 1, False, [[None, None, 6], ids, pager]],
            [source, 1, False, [[None, None, None], ids, pager]],
        ]
    )
    assert answered["result"][0]["skipped"] == 0
    assert not [c for c in answered["calls"] if c[0] == "confirm"]
    assert blank["result"][0]["skipped"] == 1


def test_typing_beside_other_chooses_other():
    typed, blank, chosen = _run_js(
        [
            [app.OTHER_CHOSEN_JS, "Stylus", False, [None]],
            [app.OTHER_CHOSEN_JS, "  ", False, [None]],
            [app.OTHER_CHOSEN_JS, "Stylus", False, [tasks.OTHER]],
        ]
    )
    assert typed["result"] == tasks.OTHER
    assert blank["result"] == chosen["result"] == "NO_UPDATE"
    wired = [
        (question.other_key, question.key)
        for question in tasks.ABOUT_QUESTIONS
        if question.other_key is not None
    ]
    assert wired == [("pointer_other", "pointer"), ("field_other", "field")]
    for other_key, key in wired:
        assert _wired(
            json.dumps(layout.about_id(key), sort_keys=True, separators=(",", ":")) + ".value",
            json.dumps(layout.about_id(other_key), sort_keys=True, separators=(",", ":"))
            + ".value",
        )


@pytest.mark.parametrize(
    ("stage", "first_condition", "condition_index"),
    [
        (Stage.LOAD, "static", 0),
        (Stage.LOAD, "interactive", 0),
        (Stage.LOAD, "interactive", 1),
        (Stage.LOAD, "static", 1),
        (Stage.DEMOGRAPHICS, "static", 1),
    ],
)
def test_every_questionnaire_field_is_on_the_page_the_pager_says(
    stage, first_condition, condition_index
):
    """The pager confirms a skip by the fields its state lists for the page. A field on another
    page, or on none, would be confirmed on the wrong page or never."""
    screen = _pager_screen(stage, first_condition=first_condition, condition_index=condition_index)
    kind = "survey" if stage is Stage.LOAD else "about"
    pages = [
        n
        for n in _nodes(screen)
        if isinstance(getattr(n, "id", None), dict) and n.id.get("pager") == "page"
    ]
    listed = _pager_start(stage, first_condition=first_condition, condition_index=condition_index)
    assert [sorted(_items(page, kind)) for page in pages] == [sorted(p) for p in listed["pages"]]
    assert [page.hidden for page in pages] == [False] + [True] * (len(pages) - 1)


def test_the_age_field_leaves_the_range_to_the_study():
    """dcc.Input reports a number outside its min or max, or off its step, as null: an age of 7
    would reach the study as a skip rather than be refused."""
    (field,) = [
        n
        for n in _nodes(_pager_screen(Stage.DEMOGRAPHICS))
        if getattr(n, "id", None) == layout.about_id("age")
    ]
    props = field.to_plotly_json()["props"]
    assert props["type"] == "number"
    assert not {"min", "max", "step"} & set(props)


def test_the_signed_copy_is_saved_as_a_pdf_in_the_browser():
    saved, failed, empty = _run_js(
        [
            [app.COPY_DOWNLOAD_JS, 1, False, ["<article>copy</article>"]],
            [app.COPY_DOWNLOAD_JS, 1, False, ["fail"]],
            [app.COPY_DOWNLOAD_JS, 1, False, [None]],
        ]
    )
    # Busy while the PDF is made, and free again once it is saved.
    assert saved["result"] is True
    assert saved["calls"] == [
        ["pdf", "<article>copy</article>"],
        ["consent-copy-button", {"disabled": False}],
    ]
    # A PDF that cannot be made says so, and frees the button to try again.
    assert failed["result"] is True
    assert failed["calls"][2:] == [
        ["pdf", "fail"],
        ["alert", app.PDF_FAILED],
        ["consent-copy-button", {"disabled": False}],
    ]
    assert empty["result"] == "NO_UPDATE"
    assert _wired("consent-copy-button.disabled", "consent-copy-button.n_clicks")


def test_the_pdf_libraries_load_only_when_a_copy_is_saved():
    """Served from the app's own assets, but not with the page: every participant would otherwise
    load 600 KB they may never use."""
    from scripts import vendor_pdf_libs

    page = app.create_app().server.test_client().get("/").get_data(as_text=True)
    assert "consent_pdf.js" in page
    for name in vendor_pdf_libs.LIBRARIES:
        assert name not in page
        served = app.create_app().server.test_client().get(f"/assets/vendor/{name}")
        assert served.status_code == 200


def test_a_refusal_re_enables_submit():
    """A refusal does not re-render the screen. Without this the button stays disabled for good."""
    refused, succeeded = _run_js(
        [
            [app.SUBMIT_ENABLE_JS, "Please choose an answer.", False],
            [app.SUBMIT_ENABLE_JS, "", False],
        ]
    )
    assert refused["result"] is False
    assert succeeded["result"] == "NO_UPDATE"


def test_a_refusal_re_enables_submit_and_clears_its_busy_mark():
    """Submit is disabled and marked busy while it saves (the handoff's S1). A refusal lifts both,
    or the saving fill would stay on a button that is not saving anything."""
    refused, succeeded = _run_js(
        [
            [app.SUBMIT_REFUSED_JS, "Please choose an answer.", False],
            [app.SUBMIT_REFUSED_JS, "", False],
        ]
    )
    assert refused["result"] == [False, "false"]
    assert succeeded["result"] == ["NO_UPDATE", "NO_UPDATE"]
    assert _wired("submit-button.aria-busy", "flow-error.children")


def test_continue_is_disabled_on_click_or_enter_and_the_watchdog_re_enables_it():
    clicked, entered, fresh = _run_js(
        [
            [app.PARTICIPANT_DISABLE_JS, 1, True, [None]],
            [app.PARTICIPANT_DISABLE_JS, None, False, [1]],
            [app.PARTICIPANT_DISABLE_JS, 0, False, [None]],
        ]
    )
    assert clicked["result"] is True
    assert clicked["calls"] == [["participant-button", {"disabled": False}]]
    assert entered["result"] is True
    assert fresh["result"] == "NO_UPDATE"
    # Longer than the slowest assignment against an unreachable database.
    assert clicked["timers"] == [25000]


def test_a_refused_id_re_enables_continue():
    refused, cleared = _run_js(
        [
            [app.PARTICIPANT_ENABLE_JS, app.ID_MISSING, False],
            [app.PARTICIPANT_ENABLE_JS, "", False],
        ]
    )
    assert refused["result"] is False
    assert cleared["result"] == "NO_UPDATE"


def test_a_missing_id_marks_the_field_and_points_it_at_the_message():
    """S2: aria-invalid on the field, described by the message under it. A database refusal is
    not the field's fault, so it leaves the field unmarked."""
    (missing,) = _run_js([[app.PARTICIPANT_ENABLE_JS, app.ID_MISSING, False]])
    assert missing["calls"] == [
        ["attr", "participant-input", "aria-describedby", "flow-error"],
        ["attr", "participant-input", "aria-invalid", "true"],
    ]
    (database,) = _run_js([[app.PARTICIPANT_ENABLE_JS, "Something went wrong saving that.", False]])
    assert ["attr", "participant-input", "aria-invalid", None] in database["calls"]
    (gone,) = _run_js([[app.PARTICIPANT_ENABLE_JS, "", False, None, True, ["participant-input"]]])
    assert gone["calls"] == [], "the screen has moved on; nothing to mark"
    assert app.ID_MISSING in json.dumps(app.step("participant-button", None, None)[3])


def test_the_id_error_sits_under_the_field_as_an_alert():
    """The handoff's S2: the message is a field error between the field and the buttons, announced
    when it appears."""
    screen = app._screen(_state(Stage.PARTICIPANT_ID))
    ids = [node.id for node in _nodes(screen) if getattr(node, "id", None)]
    field, error, button = (
        ids.index(i) for i in ("participant-input", "flow-error", "participant-button")
    )
    assert field < error < button
    (slot,) = [node for node in _nodes(screen) if getattr(node, "id", None) == "flow-error"]
    assert slot.className == "field-error"
    assert slot.to_plotly_json()["props"]["role"] == "alert"


def test_the_consent_clock_is_an_iso_timestamp():
    from datetime import datetime

    clicked, initial = _run_js([[app.CONSENT_CLOCK_JS, 1, False], [app.CONSENT_CLOCK_JS, 0, False]])
    assert datetime.fromisoformat(clicked["result"].replace("Z", "+00:00"))
    assert initial["result"] == "NO_UPDATE"


def _wired(output: str, input_: str) -> bool:
    """True when some callback writes `output` and is triggered by `input_`.

    Dash keys `callback_map` by its outputs, as "id.prop", or "..a.prop...b.prop.." for several,
    with an "@hash" suffix on an allow_duplicate output.
    """
    for key, callback in app.create_app().callback_map.items():
        outputs = {part.split("@")[0] for part in key.strip(".").split("...")}
        inputs = {f"{i['id']}.{i['property']}" for i in callback["inputs"]}
        if output in outputs and input_ in inputs:
            return True
    return False


def test_the_disable_and_re_enable_callbacks_are_registered():
    assert _wired("submit-button.disabled", "submit-button.n_clicks")
    assert _wired("submit-button.disabled", "flow-error.children")


def test_advance_is_triggered_by_the_consent_clock_not_the_button():
    """Chaining off the clock is what guarantees the timestamp exists when the step runs."""
    assert _wired("consent-clock.data", "consent-button.n_clicks")
    assert _wired("session-state.data", "consent-clock.data")
    assert not _wired("session-state.data", "consent-button.n_clicks")


def test_both_callbacks_that_log_can_write_the_spool():
    assert _wired("spool-state.data", "submit-clock.data")
    assert _wired("spool-state.data", "chart.clickData")


def test_the_new_stores_are_in_the_base_layout():
    assert {"consent-clock", "spool-state"} <= _ids(app.create_app().layout)


def test_the_click_clocks_do_not_survive_a_reload():
    """A session store restores itself on mount, and Dash counts the restore as a change -- so a
    persisted click clock would re-fire its callback on every page load, with a stale stamp."""
    clocks = {"consent-clock", "submit-clock", "demographics-clock", "survey-clock"}
    stores = {
        child.id: getattr(child, "storage_type", "memory")
        for child in app.create_app().layout.children
        if getattr(child, "id", None) in clocks
    }
    assert stores == dict.fromkeys(clocks, "memory")


def test_the_signature_and_the_signed_copy_never_reach_session_storage():
    """Identifying: they live only as long as the page, never in sessionStorage."""
    layout_children = app.create_app().layout.children
    stores = {
        child.id: getattr(child, "storage_type", "memory")
        for child in layout_children
        if getattr(child, "id", None) in {"signature-strokes", "consent-copy"}
    }
    assert stores == {"signature-strokes": "memory", "consent-copy": "memory"}


# --- IRB alignment: consent, decline, skipping, surveys, withdrawal (2026-09-21) -----------------


def test_a_skipped_task_advances_and_is_recorded_as_a_skip(tmp_path):
    """IRB form item 10: any question may be skipped. The popup confirms; the server records it.
    T1 asks for no justification, so only its description can be skipped; T2 names both parts."""
    session, log = _through_practice(tmp_path)
    for task_id, skipped in (("T1", ["answer"]), ("T2", ["answer", "justification"])):
        session, log, _screen, error, _spool = app.step(
            "submit-clock", session, log, log_dir=tmp_path, answer=None, justification="  "
        )
        assert error == ""
        answer = next(
            e
            for e in _events(tmp_path)
            if e["event"] == "answer_submit" and e["task_id"] == task_id
        )
        assert answer["payload"]["answer"] is None
        assert answer["payload"]["justification"] is None
        assert answer["payload"]["skipped"] == skipped, task_id
    assert SessionState.from_dict(session).task_index == 2, "a skip moves on to the next task"


def test_a_written_answer_is_trimmed_capped_and_logged_without_a_justification(tmp_path):
    """T1's text is capped like the survey's free text; its hidden justification box is never
    read, even if something filled it."""
    session, log = _through_practice(tmp_path)
    long_text = "  " + "India rose while Ukraine fell and recovered. " * 100
    app.step(
        "submit-clock",
        session,
        log,
        log_dir=tmp_path,
        answer=long_text,
        justification="should never be logged",
    )
    answer = next(
        e for e in _events(tmp_path) if e["event"] == "answer_submit" and e["task_id"] == "T1"
    )
    assert answer["payload"]["answer"] == long_text.strip()[: tasks.MAX_TEXT]
    assert answer["payload"]["justification"] is None
    assert answer["payload"]["skipped"] == []


def test_a_skipped_survey_is_recorded_as_null_not_refused(tmp_path):
    state = _state(Stage.LOAD)
    session, _log, _screen, error, _spool = app.step(
        "survey-clock",
        state.to_dict(),
        {"session_id": str(uuid.uuid4())},
        log_dir=tmp_path,
        survey={"a1": 3},
    )
    assert error == ""
    assert SessionState.from_dict(session).stage is Stage.BREAK
    events = {e["event"]: e["payload"] for e in _events(tmp_path)}
    assert events["load_rating"]["value"] is None
    assert events["survey_rating"] == {
        "scale": "likert7",
        **dict.fromkeys(tasks.LIKERT_ITEMS),
        "a1": 3,
    }


def test_the_survey_is_logged_once_per_condition(tmp_path):
    events = _run_session(tmp_path)
    names = [e["event"] for e in events]
    assert names.count("survey_rating") == 2
    assert names.count("load_rating") == 2
    (controls,) = [e for e in events if e["event"] == "controls_rating"]
    assert controls["condition"] == "interactive", "the controls are rated where they existed"
    (comparison,) = [e for e in events if e["event"] == "comparison"]
    assert comparison["condition_order"] == 2, "the versions are compared once both are seen"
    assert comparison["payload"]["c3"] == "The hover gave exact values."


def test_a_skipped_comparison_is_recorded_as_null(tmp_path):
    state = _state(Stage.LOAD, condition_index=1)
    session, _log, _screen, error, _spool = app.step(
        "survey-clock",
        state.to_dict(),
        {"session_id": str(uuid.uuid4())},
        log_dir=tmp_path,
        survey={"c3": "   "},
    )
    assert error == ""
    assert SessionState.from_dict(session).stage is Stage.DEMOGRAPHICS
    events = {e["event"]: e["payload"] for e in _events(tmp_path)}
    assert events["comparison"] == {"c1": None, "c2": None, "c3": None}


def test_about_you_is_logged_once_after_the_second_survey(tmp_path):
    """About you moved to the end (2026-09-25). It goes into the second condition's session, after
    that session's end, so a participant who stops at About you still has two complete sessions."""
    events = _run_session(tmp_path)
    demographics = [e for e in events if e["event"] == "demographics"]
    assert len(demographics) == 1
    assert demographics[0]["payload"] == DEMOGRAPHICS_LOGGED
    assert demographics[0]["condition_order"] == 2
    session = [e["event"] for e in events if e["session_id"] == demographics[0]["session_id"]]
    assert session[-1] == "demographics"
    assert session.index("survey_rating") < session.index("session_end") < len(session) - 1
    assert len({e["session_id"] for e in events}) == 2, "no third session for About you"


def test_an_unrecognised_demographic_answer_is_refused(tmp_path):
    _session, _log, _screen, error, _spool = app.step(
        "demographics-clock",
        _state(Stage.DEMOGRAPHICS).to_dict(),
        {},
        log_dir=tmp_path,
        demographics={"role": "Astronaut"},
    )
    assert "Unrecognised answer" in error
    _session, _log, _screen, error, _spool = app.step(
        "demographics-clock",
        _state(Stage.DEMOGRAPHICS).to_dict(),
        {},
        log_dir=tmp_path,
        demographics={"tools/Tableau": "Daily"},
    )
    assert "Unrecognised answer for Tableau" in error
    assert not list(tmp_path.glob("*.jsonl"))


def test_prefer_not_to_say_answers_the_age_question(tmp_path):
    """The box beside the age wins over any number typed, and records the choice itself."""
    answers = app._demographic_answers({"age": 40, "age_prefer_not": [tasks.PREFER_NOT]})
    assert answers["age"] == tasks.PREFER_NOT
    assert app._demographic_answers({"age": ""})["age"] is None
    assert app._demographic_answers({"age": 99.0})["age"] == 99


def test_before_you_finish_takes_its_answers_as_given(tmp_path):
    """E1 is one of its options; E2 and E3 are free text, trimmed and capped like c3, and a
    non-text value, which no text box sends, is refused before anything is written (2026-10-13)."""
    answers = app._demographic_answers(
        {"heard_details": "Not sure", "confusing": "x" * (tasks.MAX_TEXT + 50), "feedback": " ok "}
    )
    assert answers["heard_details"] == "Not sure"
    assert answers["confusing"] == "x" * tasks.MAX_TEXT
    assert answers["feedback"] == "ok"
    for raw in ({"heard_details": "Maybe"}, {"feedback": 3}):
        _session, _log, _screen, error, _spool = app.step(
            "demographics-clock",
            _state(Stage.DEMOGRAPHICS).to_dict(),
            {},
            log_dir=tmp_path,
            demographics=raw,
        )
        assert error, raw
    assert not list(tmp_path.glob("*.jsonl"))


def test_a_blank_free_text_question_is_a_skip_to_confirm():
    """E2 and E3 are questions, not boxes beside one, so leaving one blank is confirmed."""
    source = app.confirm_js("demographics-button")
    about = [{"type": "about", "item": item} for item in ("confusing", "feedback")]
    (run,) = _run_js([[source, 1, False, [["Nothing", ""], about]]])
    assert run["result"][0]["skipped"] == 1


def test_the_finished_screen_asks_participants_not_to_discuss_the_questions():
    screen = json.dumps(app.render(_state(Stage.COMPLETE)).to_plotly_json(), default=str)
    assert layout.DONT_DISCUSS in screen
    assert "withdraw your responses within two weeks" in screen


def test_declining_writes_nothing_anywhere(tmp_path):
    """IRB form item 12B: the declined screen says no data was collected, so none may be."""
    session, _log, screen, error, _spool = app.step("decline-button", None, None, log_dir=tmp_path)
    assert error == ""
    assert SessionState.from_dict(session).stage is Stage.DECLINED
    assert "No data has been collected" in json.dumps(screen.to_plotly_json(), default=str)
    assert list(tmp_path.rglob("*")) == []
    session, _log, _screen, _error, _spool = app.step(
        "reconsider-button", session, None, log_dir=tmp_path
    )
    assert SessionState.from_dict(session).stage is Stage.CONSENT


def test_the_signed_record_is_stored_apart_from_the_study_log(tmp_path):
    """IRB form items 15 and 17: the name and signature never enter the study data."""
    events = _run_session(tmp_path)
    log_text = json.dumps(events)
    assert "Test Participant" not in log_text
    assert "signature" not in json.dumps([e["payload"] for e in events if e["event"] != "consent"])
    consent_event = next(e for e in events if e["event"] == "consent")
    assert consent_event["payload"]["signature_method"] == "drawn"

    (record,) = consent.read_local(tmp_path / "consent")
    assert record["printed_name"] == "Test Participant"
    assert record["signature"] == SIGNATURE
    assert "participant_id" not in record, "the consent record must not be joinable to answers"


def test_a_paper_signature_is_accepted_without_a_drawing(tmp_path):
    session, _log, _screen, error, _spool = app.step(
        "consent-clock",
        None,
        None,
        log_dir=tmp_path,
        **_consent_kwargs(signature=None, paper=True),
    )
    assert error == ""
    assert SessionState.from_dict(session).consent_method == "paper"
    (record,) = consent.read_local(tmp_path / "consent")
    assert record["signature"] is None


def test_the_paper_box_alone_moves_on_to_the_next_screen(tmp_path):
    session, _log, _screen, error, _spool = app.step(
        "consent-clock",
        None,
        None,
        log_dir=tmp_path,
        **_consent_kwargs(name="", date="", signature=None, paper=True),
    )
    assert error == ""
    assert SessionState.from_dict(session).stage is Stage.PARTICIPANT_ID


def test_consent_is_refused_while_the_record_cannot_be_stored(database, monkeypatch):
    """Nothing continues on a consent that was not recorded -- unlike an event, it never spools."""

    def down(_record):
        raise db.TransientDatabaseError("Neon compute is suspended")

    monkeypatch.setattr(db, "insert_consent", down)
    session, _log, _screen, error, _spool = app.step(
        "consent-clock", None, None, **_consent_kwargs()
    )
    assert error == app.CONSENT_UNSAVED
    assert session is no_update


def test_the_participant_gets_their_signed_copy_only_once_it_is_stored(tmp_path):
    kwargs = _consent_kwargs()
    record = kwargs["consent_record"]
    outputs = app.consent_step(
        CONSENTED_AT,
        record["printed_name"],
        record["signed_date"],
        [],
        SIGNATURE,
        None,
        None,
        None,
        consent_dir=tmp_path,
    )
    copy = outputs[-1]
    assert "Test Participant" in copy and "<svg" in copy
    refused = app.consent_step(
        CONSENTED_AT, "", "2026-09-16", [], SIGNATURE, None, None, None, consent_dir=tmp_path
    )
    assert refused[-1] is no_update


def test_a_withdrawn_id_is_turned_away_with_a_message(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://user:pw@host/db")

    def withdrawn(_pid):
        raise db.WithdrawnParticipantError("withdrawn")

    monkeypatch.setattr(db, "register_participant", withdrawn)
    _session, _log, _screen, error, _spool = app.step(
        "participant-button",
        _state(Stage.PARTICIPANT_ID, participant_id=None).to_dict(),
        {},
        participant_id="P01",
    )
    assert "can no longer be used" in error


def test_the_final_screen_explains_withdrawal_with_the_participant_id():
    """IRB form item 13 promises this reminder at the end of every session."""
    text = json.dumps(app.render(_state(Stage.COMPLETE)).to_plotly_json(), default=str)
    assert "two weeks" in text
    assert "rebollar@oxy.edu" in text
    assert "P01" in text


def test_the_consent_screen_warns_until_the_form_is_approved():
    text = json.dumps(app.render(_state(Stage.CONSENT)).to_plotly_json(), default=str)
    assert ("PENDING HSRRC APPROVAL" in text) is (not consent.APPROVED)


def _texts(component) -> list[str]:
    return [node for node in _nodes(component) if isinstance(node, str)]


_SIGNATURE = "data:image/png;base64,iVBORw0KGgo="


def test_the_countersignature_is_the_blank_rule_without_the_image(monkeypatch):
    monkeypatch.delenv(consent.SIGNATURE_ENV, raising=False)
    screen = app._screen(_state(Stage.CONSENT))
    texts = _texts(screen)
    assert layout.COUNTERSIGN_RULE in texts and layout.COUNTERSIGN_LABEL in texts
    assert "countersign-date" not in _ids(screen)
    assert not [n for n in _nodes(screen) if type(n).__name__ == "Img"]


def test_the_countersignature_prints_the_image_the_date_and_the_name(monkeypatch):
    monkeypatch.setenv(consent.SIGNATURE_ENV, _SIGNATURE)
    screen = app._screen(_state(Stage.CONSENT))
    texts = _texts(screen)
    assert layout.COUNTERSIGN_RULE not in texts and layout.COUNTERSIGN_LABEL in texts
    (image,) = [n for n in _nodes(screen) if type(n).__name__ == "Img"]
    assert image.src == _SIGNATURE
    assert "countersign-date" in _ids(screen)
    assert consent.INVESTIGATOR in texts
    assert _wired("countersign-date.children", "countersign-date.id")


def test_the_countersign_date_is_today_in_the_browser():
    (case,) = _run_js([[app.COUNTERSIGN_DATE_JS, "countersign-date", False]])
    assert re.fullmatch(r"\d{2}/\d{2}/\d{4}", case["result"])


def test_the_sheet_shows_the_hashed_consent_text_in_order():
    """The sheet is built from consent.SECTIONS, the text CONSENT_VERSION hashes: every heading
    and paragraph, word for word and in the form's order, so the two cannot drift apart."""
    (sheet,) = [
        n for n in _nodes(app._screen(_state(Stage.CONSENT))) if type(n).__name__ == "Article"
    ]
    texts = _texts(sheet)
    expected = list(consent.FORM_HEADING)
    for heading, body in consent.SECTIONS:
        expected += (
            [heading, f" {body}" if consent.runs_in(heading) else body] if heading else [body]
        )
    positions = [texts.index(text) for text in expected]
    assert positions == sorted(positions)


def test_the_signing_fields_keep_the_keyboard_alternative():
    """The pad cannot be drawn with a keyboard; the paper-copy box is the way round it, a native
    checkbox on the same sheet (CLAUDE.md, accessibility baseline)."""
    screen = app._screen(_state(Stage.CONSENT))
    nodes = {getattr(n, "id", None): n for n in _nodes(screen)}
    pad = nodes["signature-pad"]
    assert (pad.width, pad.height) == (consent.PAD_WIDTH, consent.PAD_HEIGHT)
    assert nodes["signature-clear"].hidden is True, "shown by signature.js after the first stroke"
    paper = nodes["consent-paper"]
    assert type(paper).__name__ == "Checklist"
    assert paper.options == [{"label": layout.PAPER_COPY, "value": "paper"}]


def test_a_consent_that_could_not_be_stored_shows_under_the_buttons():
    """S3: the refusal is announced, under "I agree" and "I do not agree"."""
    ids = [n.id for n in _nodes(app._screen(_state(Stage.CONSENT))) if getattr(n, "id", None)]
    assert ids.index("consent-button") < ids.index("decline-button") < ids.index("flow-error")
    (slot,) = [
        n
        for n in _nodes(app._screen(_state(Stage.CONSENT)))
        if getattr(n, "id", None) == "flow-error"
    ]
    assert slot.className == "msg msg-error"
    assert slot.to_plotly_json()["props"]["role"] == "alert"


# --- Sideways scrolling on a zoomed line chart (assets/chart_pan.js) ------------------------------
#
# The asset is loaded under Node with a stub document, a stub plot and a stub Plotly, and its wheel
# listener is fed events. Each case: the plot's range and whether scroll zoom is on, then the event.

_PAN_HARNESS = r"""
const fs = require("fs");
const [source, cases] = [fs.readFileSync(process.argv[1], "utf8"), JSON.parse(process.argv[2])];
const out = cases.map(({ range, scrollZoom, event, inPlot }) => {
  const calls = [];
  const timers = [];
  const plot = {
    _context: { _scrollZoom: scrollZoom ? { cartesian: true } : {} },
    _fullLayout: { xaxis: { range, _rangeInitial0: 1999.5, _rangeInitial1: 2024.5, _length: 600 } },
  };
  const target = {
    closest: (selector) => (selector === ".draglayer" ? (inPlot === false ? null : {}) : plot),
  };
  let listener;
  const document = { addEventListener: (type, fn, options) => { listener = [type, fn, options]; } };
  const window = {
    Plotly: {
      update: (gd, data, layout) => {
        gd._fullLayout.xaxis.range = layout["xaxis.range"];
        calls.push(["update", layout["xaxis.range"]]);
      },
      relayout: (gd, layout) => { calls.push(["relayout", layout["xaxis.range"]]); },
    },
  };
  const setTimeout = (fn, ms) => { timers.push(fn); return timers.length; };
  const clearTimeout = () => {};
  class Element {}
  Object.setPrototypeOf(target, Element.prototype);
  new Function("document", "window", "setTimeout", "clearTimeout", "Element", "WeakMap", source)(
    document, window, setTimeout, clearTimeout, Element, WeakMap
  );
  let prevented = false;
  listener[1]({
    deltaX: 0, deltaY: 0, deltaMode: 0, ctrlKey: false, shiftKey: false, ...event, target,
    preventDefault: () => { prevented = true; },
    stopPropagation: () => {},
  });
  timers.forEach((fn) => fn());
  return { calls, prevented, options: listener[2] };
});
console.log(JSON.stringify(out));
"""

_PAN_ASSET = Path(app.__file__).parent / "assets" / "chart_pan.js"


def _pan(cases):
    import shutil
    import subprocess

    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    completed = subprocess.run(
        [node, "-e", _PAN_HARNESS, str(_PAN_ASSET), json.dumps(cases)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
        timeout=30,
    )
    return json.loads(completed.stdout)


ZOOMED = [2005.0, 2015.0]


def test_a_sideways_swipe_moves_a_zoomed_axis_and_reports_it_once():
    (case,) = _pan([{"range": ZOOMED, "scrollZoom": True, "event": {"deltaX": 60, "deltaY": 2}}])
    # 60 px of a 600 px plot showing 10 years is one year, in the direction the browser scrolls.
    assert case["calls"] == [["update", [2006.0, 2016.0]], ["relayout", [2006.0, 2016.0]]]
    assert case["prevented"] is True
    assert case["options"] == {"capture": True, "passive": False}


def test_the_axis_stops_at_the_chart_s_own_view():
    right, left = _pan(
        [
            {"range": [2010.0, 2024.0], "scrollZoom": True, "event": {"deltaX": 600}},
            {"range": [2000.0, 2010.0], "scrollZoom": True, "event": {"deltaX": -600}},
        ]
    )
    assert right["calls"][0] == ["update", [2010.5, 2024.5]]
    assert left["calls"][0] == ["update", [1999.5, 2009.5]]


def test_not_zoomed_a_swipe_moves_nothing_and_does_not_leave_the_page():
    (case,) = _pan([{"range": [1999.5, 2024.5], "scrollZoom": True, "event": {"deltaX": 60}}])
    assert case["calls"] == []
    assert case["prevented"] is True, "no swipe-to-go-back out of the study"


@pytest.mark.parametrize(
    "event, scroll_zoom, in_plot",
    [
        ({"deltaX": 2, "deltaY": 60}, True, True),  # mostly vertical: Plotly's zoom
        ({"deltaX": 60, "ctrlKey": True}, True, True),  # a pinch: Plotly's zoom
        ({"deltaX": 60}, False, True),  # a chart without scroll zoom
        ({"deltaX": 60}, True, False),  # outside the plotting area
    ],
    ids=["vertical", "pinch", "fixed chart", "outside"],
)
def test_other_wheel_events_are_left_alone(event, scroll_zoom, in_plot):
    (case,) = _pan(
        [{"range": ZOOMED, "scrollZoom": scroll_zoom, "event": event, "inPlot": in_plot}]
    )
    assert case["calls"] == [] and case["prevented"] is False


def test_shift_with_a_plain_wheel_scrolls_sideways():
    (case,) = _pan(
        [{"range": ZOOMED, "scrollZoom": True, "event": {"deltaY": -60, "shiftKey": True}}]
    )
    assert case["calls"][0] == ["update", [2004.0, 2014.0]]


# --- The keyboard held while the chart is redrawn (assets/redraw_guard.js) ---------------------
#
# The asset is loaded under Node with a stub document, whose chart is loading, drawn, or absent,
# and its listeners are fed key events. Each case: the chart's state, the key, the event type, and
# whether the key's target sits inside a held element (a control, a key's button, Reset view).

_GUARD_HARNESS = r"""
const fs = require("fs");
const [source, cases] = [fs.readFileSync(process.argv[1], "utf8"), JSON.parse(process.argv[2])];
const out = cases.map(({ chart, key, type, inside }) => {
  const listeners = {};
  let asked = null;
  const node = {
    getAttribute: (name) =>
      name === "data-dash-is-loading" && chart === "loading" ? "true" : null,
  };
  const document = {
    addEventListener: (t, fn, capture) => { listeners[t] = [fn, capture]; },
    getElementById: (id) => (id === "chart" && chart !== "absent" ? node : null),
  };
  class Element {}
  const target = Object.assign(Object.create(Element.prototype), {
    closest: (selector) => { asked = selector; return inside ? {} : null; },
  });
  new Function("document", "Element", source)(document, Element);
  let prevented = false;
  let stopped = false;
  listeners[type][0]({
    key, target,
    preventDefault: () => { prevented = true; },
    stopImmediatePropagation: () => { stopped = true; },
  });
  const capture = {};
  for (const [t, [, c]] of Object.entries(listeners)) capture[t] = c;
  return { prevented, stopped, asked, capture };
});
console.log(JSON.stringify(out));
"""

_GUARD_ASSET = Path(app.__file__).parent / "assets" / "redraw_guard.js"


def _guard(cases):
    import shutil
    import subprocess

    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    completed = subprocess.run(
        [node, "-e", _GUARD_HARNESS, str(_GUARD_ASSET), json.dumps(cases)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
        timeout=30,
    )
    return json.loads(completed.stdout)


# Every key that changes a control: a slider step, a radio move, a checkbox or button press.
_CONTROL_KEYS = [
    "ArrowRight",
    "ArrowLeft",
    "ArrowUp",
    "ArrowDown",
    "Home",
    "End",
    "PageUp",
    "PageDown",
    " ",
    "Enter",
]


@pytest.mark.parametrize("event_type", ["keydown", "keyup"])
def test_a_key_on_a_control_does_nothing_while_the_chart_redraws(event_type):
    """Dash draws the view callback's replies as they arrive, an older one after a newer one, so
    a key let through now could leave the chart at one view and the control at another
    (visual-spec.md section 7, 2026-10-13). keyup too: a checkbox or button takes Space then."""
    cases = [
        {"chart": "loading", "key": key, "type": event_type, "inside": True}
        for key in _CONTROL_KEYS
    ]
    for key, case in zip(_CONTROL_KEYS, _guard(cases), strict=True):
        assert case["prevented"] and case["stopped"], key


def test_the_same_key_works_once_the_chart_is_drawn():
    drawn, absent = _guard(
        [
            {"chart": "drawn", "key": "ArrowRight", "type": "keydown", "inside": True},
            {"chart": "absent", "key": "ArrowRight", "type": "keydown", "inside": True},
        ]
    )
    assert not drawn["prevented"] and not drawn["stopped"]
    assert not absent["prevented"] and not absent["stopped"], "a screen with no chart"


@pytest.mark.parametrize("key", ["Tab", "Shift", "Control", "Alt", "Meta"])
def test_focus_still_moves_while_the_chart_redraws(key):
    (case,) = _guard([{"chart": "loading", "key": key, "type": "keydown", "inside": True}])
    assert not case["prevented"] and not case["stopped"]


def test_keys_elsewhere_on_the_page_are_untouched():
    """The answer, the justification and Submit are not held: only what redraws the chart."""
    (case,) = _guard([{"chart": "loading", "key": " ", "type": "keydown", "inside": False}])
    assert not case["prevented"] and not case["stopped"]
    assert case["asked"] == ".ui-controls, .ui-key, .ui-hint-row button, .preview-choices, #chart"


def test_the_guard_listens_before_the_controls_do():
    """In the capture phase, on the document: before React's own listeners on its root, so a
    held key never reaches the slider, radio or checkbox."""
    (case,) = _guard([{"chart": "drawn", "key": "Tab", "type": "keydown", "inside": False}])
    assert case["capture"] == {"keydown": True, "keyup": True}


# --- The preview --------------------------------------------------------------------------------


def _previews():
    """Every page /preview can show: the practice and each item of both forms, in each condition."""
    for form in flow.FORMS:
        for item in [tasks.PRACTICE.task_id] + [t.task_id for t in tasks.for_form(form)]:
            for interactive in (False, True):
                yield {"form": form, "item": item, "interactive": interactive}


def _json(component) -> str:
    """A rendered tree as the browser receives it."""
    return json.dumps(component, cls=PlotlyJSONEncoder, sort_keys=True)


def _callback(input_id: str, preview: bool = True):
    """The function a callback triggered by `input_id` runs, unwrapped from Dash, on the app a
    local run builds (`preview`) or the deployed one."""
    for callback in app.create_app(preview=preview).callback_map.values():
        if any(i["id"] == input_id for i in callback["inputs"]):
            return callback["callback"].__wrapped__
    raise AssertionError(f"no callback is triggered by {input_id}")


@pytest.mark.parametrize("path", ["/preview", "/preview/"])
def test_the_preview_path_shows_the_preview_and_nothing_else_does(path):
    show_page = _callback("url")
    page, preview = show_page(path, None)
    assert preview == app.PREVIEW_START
    assert {"preview-form", "preview-item", "preview-condition", "chart"} <= _ids(page)

    page, preview = show_page("/", _state(Stage.TASK).to_dict())
    assert preview is None
    assert "preview-task" not in _ids(page)
    assert not app.is_preview("/previews") and not app.is_preview(None)


@pytest.mark.parametrize("path", ["/preview", "/preview/"])
def test_the_deployed_app_has_no_preview(path):
    """Vercel serves the module-level app, built without it: /preview there is the study."""
    assert app.app.callback_map.keys() == app.create_app().callback_map.keys()
    page, preview = _callback("url", preview=False)(path, _state(Stage.TASK).to_dict())
    assert preview is None
    assert "preview-task" not in _ids(page) and "chart" in _ids(page)
    wired = {i["id"] for c in app.app.callback_map.values() for i in c["inputs"]}
    assert not {"preview-form", "preview-item", "preview-condition"} & wired


def test_the_preview_shows_the_participants_own_task_screen():
    """What the preview shows is what a participant sees: the same screen, the same chart."""
    for preview in _previews():
        task, interactive = app.preview_task(preview)
        assert task.task_id == preview["item"]
        body = app._preview_body(preview)
        if task is tasks.PRACTICE:
            state = _state(
                Stage.PRACTICE, first_condition="interactive" if interactive else "static"
            )
        else:
            index = [t.task_id for t in tasks.for_form(preview["form"])].index(task.task_id)
            state = _state(
                Stage.TASK,
                first_condition="interactive" if interactive else "static",
                first_form=preview["form"],
                task_index=index,
            )
        assert _json(body) == _json(app._screen(state))


@pytest.mark.parametrize(
    "preview",
    [
        None,
        "T2",
        {"form": "C", "item": "T2", "interactive": True},
        {"form": "A", "item": "T9", "interactive": True},
        {"form": "A", "item": "T2", "interactive": "yes"},
    ],
)
def test_a_malformed_preview_names_no_task(preview):
    assert app.preview_task(preview) is None


def test_no_callback_is_dead_on_the_preview():
    """The rule `test_no_callback_is_dead_on_the_screens_that_trigger_it` checks, on every page
    the preview can show."""
    instance = app.create_app(preview=True)
    base = _ids(instance.layout)
    problems = []
    for preview in _previews():
        present = base | _ids(app.render_preview(preview))
        for key, callback in instance.callback_map.items():
            inputs = {i["id"] for i in callback["inputs"] if not i["id"].startswith("{")}
            states = {s["id"] for s in callback["state"] if not s["id"].startswith("{")}
            if not (inputs - base) & present:
                continue
            missing = (inputs | states) - present
            if missing:
                problems.append(f"{preview}: {key} is missing {sorted(missing)}")
    assert not problems, "\n".join(problems)


def _walk(node):
    yield node
    children = getattr(node, "children", None)
    for child in children if isinstance(children, (list, tuple)) else [children]:
        if child is not None and not isinstance(child, str):
            yield from _walk(child)


def test_the_preview_is_framed_for_showing_the_charts():
    """The choices sit in the header where a participant's stepper is, and the page carries
    `.app--preview`, which hides the position and the answer panel (zz-overrides.css)."""
    for preview in _previews():
        page = app.render_preview(preview)
        assert "app--preview" in page.className.split()
        header = next(n for n in _walk(page) if isinstance(n, html.Header))
        assert {"preview-form", "preview-item", "preview-condition"} <= _ids(header)
        assert not any(isinstance(n, html.Ol) for n in _walk(page)), "a stepper on the preview"
        # Hidden, not removed: the submit callbacks name these, and a State naming a missing
        # component kills a callback (test_no_callback_is_dead_on_the_preview checks the rest).
        assert {"submit-button", "answer-input", "justification-input"} <= _ids(page)


def test_the_preview_hides_its_panel_and_position_by_its_own_class_only():
    css = (config.PROJECT_ROOT / "src" / "assets" / "zz-overrides.css").read_text(encoding="utf-8")
    css = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
    hiding = {
        " ".join(selector.split())
        for selectors in re.findall(r"([^{}]*)\{\s*display:\s*none;\s*\}", css)
        for selector in selectors.split(",")
        if re.search(r"\.(position|ui-panel)\b", selector)
    }
    assert hiding == {".app--preview .position", ".app--preview .ui-panel"}
    # And no participant screen carries the class that switches them off.
    state = _state(Stage.TASK)
    assert not any(
        "app--preview" in (getattr(n, "className", None) or "").split()
        for n in _walk(app.render(state))
    )


def test_choosing_on_the_preview_bar_shows_that_item():
    body, preview = app.preview_step("B", "T5", "static", app.PREVIEW_START)
    assert preview == {"form": "B", "item": "T5", "interactive": False}
    assert '"key-band"' not in _json(body)  # no key buttons on the static map
    assert json.dumps(tasks.for_form("B")[4].prompt)[1:-1] in _json(body)


@pytest.mark.parametrize(
    "choice", [("A", "T1", "interactive"), ("A", "T9", "static"), ("A", "T1", None)]
)
def test_a_choice_that_changes_nothing_or_names_nothing_is_ignored(choice):
    """Dash fires the bar's callback when the bar is first drawn, with what is already shown."""
    with pytest.raises(PreventUpdate):
        app.preview_step(*choice, app.PREVIEW_START)


@pytest.mark.parametrize("item", [t.task_id for t in tasks.for_form("A")])
def test_the_preview_controls_work_and_log_nothing(tmp_path, item):
    task = next(t for t in tasks.for_form("A") if t.task_id == item)
    preview = {"form": "A", "item": item, "interactive": True}
    keep = _countries(task)[1:]
    # A session parked on another task: the preview must act on its own chart, not the session's.
    result = app.control_step(
        "chips",
        _task_state(),
        {"session_id": str(uuid.uuid4())},
        None,
        chips=keep,
        preview=preview,
        log_dir=tmp_path,
    )
    assert result.figure is not no_update
    assert result.control["selected"] == keep
    assert result.control["screen"] == f"preview/A/{item}/True"
    assert result.spool is no_update
    assert _events(tmp_path) == []


def test_a_zoom_on_the_preview_logs_nothing(tmp_path):
    preview = {"form": "A", "item": "T1", "interactive": True}
    result = app.control_step(
        "chart.relayoutData",
        None,
        None,
        None,
        relayout={"xaxis.range[0]": 2005, "xaxis.range[1]": 2015},
        preview=preview,
        log_dir=tmp_path,
    )
    assert result.control["xrange"] == [2005.0, 2015.0]
    assert _events(tmp_path) == []


def test_submit_on_the_preview_saves_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "STUDY_LOGS_DIR", tmp_path)
    submit = _callback("submit-clock")
    stamp = {"t": 1000.0, "origin": 1.0}
    result = submit(
        stamp,
        "Nigeria",
        "why",
        stamp,
        _task_state(),
        {"session_id": "s"},
        None,
        app.PREVIEW_START,
    )
    assert result == (no_update, no_update, no_update, app.PREVIEW_SUBMIT, no_update)
    assert list(tmp_path.iterdir()) == []


def test_the_preview_state_is_memory_only():
    """It must never outlive the preview page: on the study's own page it is always None."""
    stores = {
        child.id: getattr(child, "storage_type", "memory")
        for child in app.create_app().layout.children
        if getattr(child, "id", None) == "preview-state"
    }
    assert stores == {"preview-state": "memory"}
