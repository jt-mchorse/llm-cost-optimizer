"""The `dashboard` extra's streamlit floor is one `dashboard/app.py` runs on (#400).

`pyproject.toml` declared `streamlit>=1.36` while the page passed
`width="content"` and `width="stretch"` to `st.dataframe`. Measured with
`streamlit.testing.v1.AppTest.from_file("dashboard/app.py")` in fresh Python
3.11 venvs::

    streamlit 1.36.0   TypeError: 'str' object cannot be interpreted as an integer
    streamlit 1.48.1   the same TypeError, at the first table
    streamlit 1.49.0   0 exceptions, 4 dataframes, all six subheaders

CI installs the newest streamlit, so nothing ran the declared floor. Someone
who already had 1.36 to 1.48 installed satisfied the range, was not upgraded,
and got the crash.

This file compares the declared floor with what the source asks for. It reads
`pyproject.toml` and parses `dashboard/app.py` with `ast`; it does not import
streamlit, so it runs in a `[dev]`-only venv and costs milliseconds.

What it covers: a string literal passed as `width=` to a call on the streamlit
module. `MEASURED_STRING_WIDTH` records, per element, the first release on
which that was measured to work; the floor must be at least that, and a string
`width=` on an element with no entry fails until someone measures it.

What it does not cover: a `width` that is not a literal (a variable, a
conditional), a call through a container (`col.dataframe(...)`), any other
keyword or function that a later streamlit added, and whether the page
actually renders at the floor. That last one needs an install of the floor
version, which is too slow for this suite.
"""

from __future__ import annotations

import ast
import re
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
APP = ROOT / "dashboard" / "app.py"

#: Element -> first streamlit release on which a string `width=` was measured to
#: render. Add an entry only with a measurement (see the module docstring).
MEASURED_STRING_WIDTH: dict[str, tuple[int, ...]] = {"dataframe": (1, 49)}


def _declared_floor(pyproject_text: str) -> tuple[int, ...]:
    """The `X.Y` of the `dashboard` extra's `streamlit>=X.Y`, as a tuple."""
    extra = tomllib.loads(pyproject_text)["project"]["optional-dependencies"]["dashboard"]
    reqs = [r for r in extra if re.match(r"\s*streamlit\b", r)]
    assert len(reqs) == 1, f"expected one streamlit requirement in the dashboard extra: {extra}"
    m = re.fullmatch(r"\s*streamlit\s*>=\s*(\d+(?:\.\d+)*)\s*", reqs[0])
    assert m, (
        f"{reqs[0]!r} is not a plain `streamlit>=X.Y` floor; this lock only reads that shape, "
        "so extend it before changing the shape"
    )
    return tuple(int(part) for part in m.group(1).split("."))


def _string_width_calls(source: str) -> list[tuple[str, int, str]]:
    """`(element, line, value)` for each `<streamlit>.<element>(..., width="...")`."""
    tree = ast.parse(source)
    aliases: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            aliases |= {a.asname or a.name for a in node.names if a.name == "streamlit"}
    found: list[tuple[str, int, str]] = []
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
            continue
        owner = node.func.value
        if not (isinstance(owner, ast.Name) and owner.id in aliases):
            continue
        for kw in node.keywords:
            if (
                kw.arg == "width"
                and isinstance(kw.value, ast.Constant)
                and isinstance(kw.value.value, str)
            ):
                found.append((node.func.attr, node.lineno, kw.value.value))
    return sorted(found, key=lambda call: call[1])


def _violations(floor: tuple[int, ...], calls: list[tuple[str, int, str]]) -> list[str]:
    problems: list[str] = []
    for element, line, value in calls:
        needed = MEASURED_STRING_WIDTH.get(element)
        if needed is None:
            problems.append(
                f"line {line}: st.{element}(width={value!r}) has no measured minimum streamlit; "
                "measure it and add it to MEASURED_STRING_WIDTH"
            )
        elif floor < needed:
            problems.append(
                f"line {line}: st.{element}(width={value!r}) needs streamlit>="
                f"{'.'.join(map(str, needed))}, the dashboard extra declares >="
                f"{'.'.join(map(str, floor))}"
            )
    return problems


def test_the_declared_floor_covers_every_string_width_in_the_dashboard() -> None:
    floor = _declared_floor((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    calls = _string_width_calls(APP.read_text(encoding="utf-8"))
    assert _violations(floor, calls) == []


def test_the_dashboard_still_has_the_calls_this_lock_is_about() -> None:
    """Otherwise the test above passes because the walk found nothing."""
    calls = _string_width_calls(APP.read_text(encoding="utf-8"))
    assert [(element, value) for element, _, value in calls] == [
        ("dataframe", "content"),
        ("dataframe", "stretch"),
        ("dataframe", "stretch"),
        ("dataframe", "stretch"),
    ]


# ----- the checker itself, on synthetic input (green on any tree) -----

_PYPROJECT = '[project.optional-dependencies]\ndashboard = ["{req}", "pandas>=2.2"]\n'


@pytest.mark.parametrize(
    ("req", "floor"),
    [
        ("streamlit>=1.36", (1, 36)),
        ("streamlit>=1.49", (1, 49)),
        ("streamlit >= 1.49.1", (1, 49, 1)),
        ("streamlit>=2.0", (2, 0)),
    ],
)
def test_floor_is_read_from_the_extra(req: str, floor: tuple[int, ...]) -> None:
    assert _declared_floor(_PYPROJECT.format(req=req)) == floor


@pytest.mark.parametrize(
    "req", ["streamlit", "streamlit==1.49.0", "streamlit>=1.49,<2", "streamlit~=1.49"]
)
def test_a_requirement_that_is_not_a_plain_floor_is_refused_not_guessed(req: str) -> None:
    with pytest.raises(AssertionError, match="plain"):
        _declared_floor(_PYPROJECT.format(req=req))


_PAGE = """
import pandas as pd
import streamlit as st

st.dataframe(pd.DataFrame(), width="stretch")
st.dataframe(pd.DataFrame(), width=400)
st.dataframe(pd.DataFrame(), use_container_width=True)
st.line_chart(pd.DataFrame(), width="content")
pd.DataFrame().plot(width="stretch")
"""


def test_the_walk_finds_string_widths_on_the_streamlit_module_only() -> None:
    assert _string_width_calls(_PAGE) == [
        ("dataframe", 5, "stretch"),
        ("line_chart", 8, "content"),
    ]


def test_the_walk_follows_the_import_alias() -> None:
    assert _string_width_calls('import streamlit\nstreamlit.dataframe(x, width="stretch")\n') == [
        ("dataframe", 2, "stretch")
    ]
    assert (
        _string_width_calls('import streamlit as st\nother.dataframe(x, width="stretch")\n') == []
    )


def test_the_floor_the_issue_found_is_reported_and_the_measured_one_is_not() -> None:
    calls = [("dataframe", 215, "content")]
    assert _violations((1, 49), calls) == []
    assert _violations((1, 49, 1), calls) == []
    assert _violations((2, 0), calls) == []
    for floor in [(1, 36), (1, 48), (1, 48, 1)]:
        (problem,) = _violations(floor, calls)
        assert "line 215" in problem
        assert "needs streamlit>=1.49" in problem


def test_a_string_width_on_an_unmeasured_element_fails_at_any_floor() -> None:
    (problem,) = _violations((99, 0), [("line_chart", 8, "content")])
    assert "no measured minimum" in problem
