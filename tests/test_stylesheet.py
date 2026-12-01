"""The page chrome's stylesheet: the design handoff's, unchanged, plus the few overrides Dash needs.

docs/visual-spec.md section 10, docs/study-redesign.md section 7. Colour contrast of the chrome is
in `tests/test_palette.py`.
"""

from __future__ import annotations

import importlib.util
import re

from src import app, config, tasks
from src.flow import SessionState, Stage

ASSETS = config.PROJECT_ROOT / "src" / "assets"
HANDOFF = config.PROJECT_ROOT / "docs" / "design-handoff" / "assets" / "study.css"
STUDY = ASSETS / "study.css"
BRIDGE = ASSETS / "zz-bridge.css"
OVERRIDES = ASSETS / "zz-overrides.css"
BRIDGE_SCRIPT = config.PROJECT_ROOT / "scripts" / "bridge_stylesheet.py"

# The props through which a Dash component takes a class: its own, and a radio or checkbox list's
# labels and inputs.
CLASS_PROPS = ("className", "labelClassName", "inputClassName")

# The handoff's component sheet previews states with these; the real states come from :hover,
# :focus-visible and :checked (docs/study-redesign.md section 7).
PREVIEW_ONLY = {"is-hover", "is-focus", "is-selected"}


def _css(path) -> str:
    """A stylesheet without its comments, which quote hex codes and class names they do not use."""
    return re.sub(r"/\*.*?\*/", "", path.read_text(encoding="utf-8"), flags=re.S)


def _rules(css: str) -> dict[str, str]:
    """Selector -> its declarations, sorted, for every innermost rule in a block of CSS."""
    found: dict[str, str] = {}
    for selectors, body in re.findall(r"([^{}]+)\{([^{}]*)\}", css):
        declarations = ";".join(sorted(d.strip() for d in body.split(";") if d.strip()))
        for selector in selectors.split(","):
            found[" ".join(selector.split())] = declarations
    return found


def _defined_classes() -> set[str]:
    css = _css(STUDY) + _css(BRIDGE) + _css(OVERRIDES)
    return set(re.findall(r"\.(-?[_a-zA-Z][\w-]*)", css))


def _bridge_script():
    spec = importlib.util.spec_from_file_location("bridge_stylesheet", BRIDGE_SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _screens():
    """Every screen a participant can see: each stage, in each condition and half, and at the task
    stage every item of both forms, since each chart type brings its own controls."""
    for stage in Stage:
        for condition in ("static", "interactive"):
            for index in (0, 1):
                forms = ("A", "B") if stage is Stage.TASK else ("A",)
                for form in forms:
                    positions = range(len(tasks.for_form(form))) if stage is Stage.TASK else (0,)
                    for position in positions:
                        state = SessionState.from_dict(
                            {
                                "stage": stage.value,
                                "participant_id": "P01",
                                "first_condition": condition,
                                "first_form": form,
                                "condition_index": index,
                                "task_index": position,
                            }
                        )
                        yield (
                            f"{stage.value}/{condition}/{index}/{form}{position}",
                            app.render(state),
                        )
    # And the researcher's /preview, whose header carries its choices.
    for form in ("A", "B"):
        for interactive in (False, True):
            preview = {"form": form, "item": "T5", "interactive": interactive}
            yield f"preview/{form}/{interactive}", app.render_preview(preview)


def _walk(node):
    yield node
    children = getattr(node, "children", None)
    if isinstance(children, (list, tuple)):
        for child in children:
            yield from _walk(child)
    elif children is not None:
        yield from _walk(children)


def _classes(node) -> set[str]:
    found: set[str] = set()
    for prop in CLASS_PROPS:
        value = getattr(node, prop, None)
        if isinstance(value, str):
            found.update(value.split())
    return found


def test_the_stylesheet_is_the_handoffs_unchanged():
    """study.css is copied, never edited; a rule Dash needs goes in zz-overrides.css instead."""
    assert STUDY.read_bytes() == HANDOFF.read_bytes()


def test_the_overrides_load_after_the_stylesheet():
    """Dash serves assets/ in alphabetical order, and of two equal selectors the later one wins."""
    names = sorted(path.name for path in ASSETS.glob("*.css"))
    assert names == ["study.css", "zz-bridge.css", "zz-overrides.css"]


def test_the_bridge_is_what_the_script_writes_from_the_stylesheet():
    """zz-bridge.css is generated from study.css. Edited by hand, or left behind by a change to
    study.css, it would style Dash's option lists differently from what the stylesheet says."""
    script = _bridge_script()
    assert BRIDGE.read_text(encoding="utf-8") == script.build(STUDY.read_text(encoding="utf-8"))


def test_the_bridge_re_aims_whole_classes_only():
    """`.chip` is a label class; `.chips` and `.chip-name` are not, and must be left alone."""
    translate = _bridge_script().translate
    chip = ".dash-options-list-option:is(.chips > *)"
    assert translate(".chip:has(input:checked)") == f"{chip}:has(input:checked)"
    assert translate(".ui-chips .chip input") == f".ui-chips {chip} input"
    assert translate(".chips") is None
    assert translate(".chip-name") is None
    assert translate(".ui-tile-label") is None
    assert translate(".ui-tile.is-hover") is None, "preview-only states are left out"
    assert translate(".tb-num:focus-visible") == ".tb-num:has(:focus-visible)"


def test_the_bridge_reads_an_input_boxs_states_through_the_box():
    """dcc.Input puts `.field` on a box around the <input>: the input's own states, its invalid
    mark (S2) and its placeholder are read through that box."""
    translate = _bridge_script().translate
    assert translate(".field:focus-visible") == ".field:has(:focus-visible)"
    assert translate('.field[aria-invalid="true"]') == '.field:has(> input[aria-invalid="true"])'
    # The input itself, not Dash's stepper buttons beside a number, which are disabled at a limit.
    assert translate(".field:disabled") == ".field:has(> input:disabled)"
    assert translate(".field::placeholder") == ".field > .dash-input-element::placeholder"
    assert translate(".field:hover") is None, "the box itself is hovered"
    assert translate(".field-error") is None
    assert translate("textarea.field") is None


def test_the_bridge_copies_declarations_untouched():
    """Every bridged rule says exactly what the study.css rule it came from says."""
    script = _bridge_script()
    study = _rules(_css(STUDY))
    bridged = _rules(_css(BRIDGE))
    assert bridged
    for selector, declarations in bridged.items():
        sources = [s for s in study if script.translate(s) == selector]
        assert sources, selector
        assert all(study[s] == declarations for s in sources), selector


def test_compact_mode_declares_exactly_what_the_stylesheet_declares():
    """The media query stands in for study.css's `.app.is-compact` rules, which only a script could
    switch on. It must say the same thing, so a change to study.css cannot leave it behind."""
    wanted = {
        selector.replace(".app.is-compact ", ".app "): declarations
        for selector, declarations in _rules(_css(STUDY)).items()
        if selector.startswith(".app.is-compact ")
    }
    media = re.search(
        r"@media \(max-height: 800px\)\s*\{((?:[^{}]*\{[^{}]*\})*)\s*\}", _css(OVERRIDES)
    )
    assert media is not None, "no compact media query in zz-overrides.css"
    assert _rules(media.group(1)) == wanted
    assert {".app .appbar", ".app .page", ".app .ui-head", ".app .ui-main"} <= set(wanted)


def test_every_class_a_screen_uses_is_defined():
    """A class the stylesheet does not define styles nothing: a typo would pass every other test."""
    defined = _defined_classes()
    problems = []
    for name, screen in _screens():
        for node in _walk(screen):
            missing = _classes(node) - defined
            if missing:
                problems.append(f"{name}: {sorted(missing)}")
    assert not problems, "\n".join(sorted(set(problems)))


def test_the_rebuilt_screens_carry_no_inline_style():
    """Their look is the stylesheet's classes (visual-spec.md section 10): the handoff's own inline
    sizes, centring, consent sheet and questionnaire layout are classes in zz-overrides.css, so
    none is set from layout.py."""
    short = {"declined", "participant_id", "instructions", "practice_complete", "break", "complete"}
    short |= {"consent", "load", "demographics"}
    problems = [
        f"{name}: {type(node).__name__}"
        for name, screen in _screens()
        if name.split("/")[0] in short
        for node in _walk(screen)
        if getattr(node, "style", None)
    ]
    assert not problems, "\n".join(sorted(set(problems)))


def test_no_screen_ships_a_preview_only_state():
    """Real states come from the browser (:hover, :focus-visible, :checked), not from classes or
    data attributes that would pin a control in one look."""
    problems = []
    for name, screen in _screens():
        for node in _walk(screen):
            if _classes(node) & PREVIEW_ONLY:
                problems.append(f"{name}: {sorted(_classes(node) & PREVIEW_ONLY)}")
            props = node.to_plotly_json()["props"] if hasattr(node, "to_plotly_json") else {}
            if {"data-checked", "data-value"} & set(props):
                problems.append(f"{name}: a data-checked or data-value attribute")
    assert not problems, "\n".join(sorted(set(problems)))


def test_the_chart_colours_never_appear_in_the_chrome():
    """Two palettes that never mix (visual-spec.md section 10): no series colour and no step of the
    sequential scale is used anywhere in the page's stylesheets."""
    used = {c.upper() for c in re.findall(r"#[0-9A-Fa-f]{6}\b", _css(STUDY) + _css(OVERRIDES))}
    chart = {c.upper() for c in config.SERIES_COLORS}
    chart |= {c.upper() for _stop, c in config.SEQUENTIAL_SCALE}
    assert not used & chart


def test_no_control_takes_a_click_while_the_chart_is_redrawn():
    """Every control goes through one callback, which works each change out from the view the
    browser last had, so a click before the chart was redrawn would be worked out from the view
    before the last one (visual-spec.md section 7). While Dash marks the chart loading, nothing
    that redraws it takes a pointer: the controls,
    the key's buttons (which set their own `pointer-events`), Reset view and the chart, whose drag
    layers Plotly styles inline. On the researcher's /preview, its choice of item too: a new
    item's chart takes the same id, so a reply still out would be drawn on it."""
    # Read whole: `_rules` splits a selector list at its commas, and this one is an `:is()` list.
    guard = re.findall(
        r'([^{}]*#chart\[data-dash-is-loading="true"\][^{}]*)\{([^{}]*)\}', _css(OVERRIDES)
    )
    assert len(guard) == 1
    selector, body = guard[0]
    targets = (".ui-controls", ".ui-key", ".ui-hint-row button", ".preview-choices", "#chart *")
    for target in targets:
        assert target in selector, target
    assert body.strip().rstrip(";") == "pointer-events: none !important"


def test_the_keyboard_is_held_over_the_elements_the_pointer_is():
    """redraw_guard.js holds keys over the same elements as the pointer guard (visual-spec.md
    section 7, 2026-10-13), so neither can be widened or narrowed alone. `#chart *` is the
    pointer's only extra: the script asks whether a key's target is inside `#chart`, which
    covers its descendants already."""
    (selector,) = re.findall(r'\[data-dash-is-loading="true"\]\)\s*:is\(([^)]*)\)', _css(OVERRIDES))
    pointer = {s.strip() for s in selector.split(",")} - {"#chart *"}
    script = (ASSETS / "redraw_guard.js").read_text(encoding="utf-8")
    (held,) = re.findall(r'var HELD = "([^"]*)";', script)
    assert {s.strip() for s in held.split(",")} == pointer


def test_the_chart_is_redrawn_by_the_view_callback_alone():
    """The guard reads the chart's loading mark as the view callback's: no other callback may
    redraw the chart, or the controls would be held for it too."""
    redraws = [key for key in app.create_app().callback_map if "chart.figure" in key]
    assert len(redraws) == 1
    assert "control-state.data" in redraws[0]
