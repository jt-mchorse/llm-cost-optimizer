"""Smoke test for ``scripts/capture_demo.py``.

Same hermetic contract as ``tests/test_bench_savings.py`` — runs
end-to-end under the stub client; no API key, no live network,
no streamlit spawn. Asserts that STAGE 1 runs the bench under
``--dry`` and renders the per-strategy savings rows, that the
stable artifact copies land under ``--output-dir``, and that
STAGE 2's cheat-sheet prints (or is suppressed, under the flag).
"""

from __future__ import annotations

import importlib
import io
import sys
from contextlib import redirect_stdout
from pathlib import Path

import pytest

# Every test here runs the full capture pipeline, bench included; serve the
# canonical bench payload from the session cache (#233).
pytestmark = pytest.mark.usefixtures("memoized_bench")


def _load_capture_module():
    """Import ``scripts/capture_demo.py`` under its one name.

    Genuinely the same mechanism the script's own ``_import_bench_main()``
    uses (#201). The old loader claimed that and did something else: it put
    ``scripts/`` on ``sys.path`` and imported ``capture_demo`` bare, while
    ``_import_bench_main`` inserts only the **repo root** and imports
    ``scripts.bench_savings``. The stated reason was the wrong one, and the
    ``scripts/`` insert it justified was the mechanism that let a bare
    ``import tune_threshold`` resolve elsewhere in the suite — two module
    objects for one file.
    """
    repo_root = Path(__file__).resolve().parent.parent
    if str(repo_root) not in sys.path:
        sys.path.insert(0, str(repo_root))
    # An ordinary import, as `_import_bench_main` now does (#384). This used
    # to pop `scripts.capture_demo` from `sys.modules` first, which left the
    # files that hold `from scripts import capture_demo` with a different
    # module object from the one this returns.
    return importlib.import_module("scripts.capture_demo")


def test_capture_demo_runs_bench_and_writes_stable_artifacts(tmp_path: Path) -> None:
    capture_demo = _load_capture_module()

    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = capture_demo.main(
            [
                "--pause-seconds",
                "0",
                "--no-open",
                "--output-dir",
                str(tmp_path),
                "--skip-dashboard-cheatsheet",
            ]
        )
    out = buf.getvalue()

    assert rc == 0, f"capture_demo exited {rc}; stdout:\n{out}"

    # Stage 1 banner + bench output markers.
    assert "STAGE 1" in out, f"expected STAGE 1 banner; got:\n{out}"
    # The bench prints `bench wrote <path>.json` and `<path>.md` lines.
    assert "bench wrote" in out
    # Per-strategy summary lines include `$<amount>` and `saved $<amount>`.
    # We only need to confirm the row format actually printed.
    assert "saved $" in out, f"expected per-strategy `saved $...` rows; got:\n{out}"

    # Stable artifact copies materialized.
    stable_md = tmp_path / "savings_demo.md"
    stable_json = tmp_path / "savings_demo.json"
    assert stable_md.exists(), f"expected {stable_md} to be copied from the bench output"
    assert stable_json.exists(), f"expected {stable_json} to be copied"
    assert str(stable_md) in out, "stable .md path should appear in stdout"
    assert str(stable_json) in out, "stable .json path should appear in stdout"

    # Stage 2 banner present even when cheat-sheet is skipped (the banner
    # is what the recording cuts on; the cheat-sheet body is suppressed).
    assert "STAGE 2" in out


def test_capture_demo_prints_dashboard_cheatsheet_by_default(tmp_path: Path) -> None:
    capture_demo = _load_capture_module()

    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = capture_demo.main(
            [
                "--pause-seconds",
                "0",
                "--no-open",
                "--output-dir",
                str(tmp_path),
            ]
        )
    assert rc == 0
    out = buf.getvalue()

    assert "STAGE 2" in out
    assert "Streamlit dashboard tour" in out
    # The cheat-sheet must reference the exact streamlit command + URL +
    # the three checklist anchors so the operator's recording path is
    # frame-for-frame reproducible.
    assert "streamlit run dashboard/app.py -- --json" in out
    assert "http://localhost:8501" in out
    # The checklist anchors are the dashboard's own section titles since #241;
    # `test_capture_demo_cheatsheet.py` derives them from dashboard/app.py.
    assert '"Dollars saved vs. baseline"' in out
    assert '"Cumulative $ saved per row"' in out
    assert '"Per-strategy details"' in out


def test_capture_demo_skip_dashboard_suppresses_cheatsheet(tmp_path: Path) -> None:
    capture_demo = _load_capture_module()

    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = capture_demo.main(
            [
                "--pause-seconds",
                "0",
                "--no-open",
                "--output-dir",
                str(tmp_path),
                "--skip-dashboard-cheatsheet",
            ]
        )
    assert rc == 0
    out = buf.getvalue()

    # The banner stays (it's the recording's cue point) but the
    # checklist body is gone.
    assert "STAGE 2" in out
    assert "Strategy summary table" not in out
    assert "streamlit run dashboard/app.py" not in out


def test_capture_demo_exposes_main_callable() -> None:
    """Same uniform contract as the other scripts in this repo: a
    ``main(argv) -> int`` callable so the script is importable +
    driveable from tests."""
    capture_demo = _load_capture_module()
    assert hasattr(capture_demo, "main"), "scripts/capture_demo.py must expose main()"
    import inspect

    sig = inspect.signature(capture_demo.main)
    assert "argv" in sig.parameters, f"main() must accept argv; got: {sig}"


def test_capture_demo_opens_dashboard_url_by_default(tmp_path: Path, monkeypatch) -> None:
    # #100: the --no-open help documents "default is to open the URL once STAGE 2
    # begins", but the open was nested inside the --launch-streamlit branch, so on
    # the default path (no --launch-streamlit) it never fired and --no-open
    # controlled nothing. A default run must open DASHBOARD_URL.
    capture_demo = _load_capture_module()
    opened: list[str] = []
    monkeypatch.setattr(capture_demo.webbrowser, "open", lambda url: opened.append(url))

    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = capture_demo.main(
            ["--pause-seconds", "0", "--output-dir", str(tmp_path), "--skip-dashboard-cheatsheet"]
        )
    assert rc == 0, buf.getvalue()
    assert opened == [capture_demo.DASHBOARD_URL], (
        "a default capture run must open the dashboard URL (the documented --no-open default); "
        f"webbrowser.open calls: {opened}"
    )


def test_capture_demo_no_open_suppresses_browser(tmp_path: Path, monkeypatch) -> None:
    # The flip side: --no-open must actually suppress the open (and not double-open).
    capture_demo = _load_capture_module()
    opened: list[str] = []
    monkeypatch.setattr(capture_demo.webbrowser, "open", lambda url: opened.append(url))

    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = capture_demo.main(
            [
                "--pause-seconds",
                "0",
                "--no-open",
                "--output-dir",
                str(tmp_path),
                "--skip-dashboard-cheatsheet",
            ]
        )
    assert rc == 0, buf.getvalue()
    assert opened == [], f"--no-open must not open a browser; got: {opened}"
