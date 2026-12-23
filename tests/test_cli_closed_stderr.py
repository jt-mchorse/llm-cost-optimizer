"""With no stderr, diagnostics are dropped and nothing else changes (#398).

Python sets `sys.stderr` to `None` when descriptor 2 is closed at start-up
(`2>&-`). `print(..., file=None)` then writes to stdout, and so does argparse's
usage text: `scripts/bench_savings.py --n 0 2>&-` put its `::error::` line on
stdout, where a wrapper captures the artifact and a GitHub runner reads
workflow commands.

Each child-process row runs one command twice, once with descriptor 2 on the
null device and once with descriptor 2 really closed, and compares the two
stdouts byte for byte, the files written and the two exit codes. `subprocess`
has no way to say "closed" for a standard stream, so the child closes
descriptor 2 itself between `fork` and `exec`.

The entry points are `scripts/bench_savings.py`, `scripts/tune_threshold.py`
and `scripts/capture_demo.py`. `dashboard/app.py` writes nothing to stderr and
is not changed; `pyproject.toml` declares no console script.
"""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import textwrap
from collections.abc import Callable
from pathlib import Path

import pytest

from cost_optimizer import io_utils

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from scripts import bench_savings, capture_demo, tune_threshold  # noqa: E402

_TIMEOUT_S = 300.0
_BENCH = [sys.executable, str(_REPO_ROOT / "scripts" / "bench_savings.py")]
_TUNE = [sys.executable, str(_REPO_ROOT / "scripts" / "tune_threshold.py")]
_CAPTURE = [sys.executable, str(_REPO_ROOT / "scripts" / "capture_demo.py")]
_CAPTURE_QUIET = [*_CAPTURE, "--no-open", "--pause-seconds", "0", "--skip-dashboard-cheatsheet"]

child_process = pytest.mark.skipif(sys.platform == "win32", reason="POSIX descriptors")


def _close_descriptors(*fds: int) -> None:
    for fd in fds:
        os.close(fd)


def _run(
    argv: list[str],
    *,
    cwd: Path,
    closed: tuple[int, ...] = (),
    stderr: int = subprocess.DEVNULL,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[bytes]:
    """Run *argv*; the descriptors in *closed* are closed in the child before it starts.

    The child imports this checkout whatever is installed: `PYTHONPATH` is absolute.
    """
    child_env = dict(os.environ)
    child_env["PYTHONPATH"] = os.pathsep.join([str(_REPO_ROOT), child_env.get("PYTHONPATH", "")])
    child_env.update(env or {})
    return subprocess.run(
        argv,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=stderr,
        timeout=_TIMEOUT_S,
        cwd=str(cwd),
        env=child_env,
        check=False,
        preexec_fn=(lambda: _close_descriptors(*closed)) if closed else None,
    )


def _nothing(cwd: Path) -> None:
    return None


def _a_directory_where_the_bench_writes_its_md(cwd: Path) -> None:
    """Makes the bench inside `capture_demo` refuse to run: exit 2 and its own `::error::` line."""
    (cwd / "d" / "savings_run.md").mkdir(parents=True)


# Every row runs in its own scratch directory and names its outputs relative
# to it, so the two runs of a row print the same paths.
#
# name -> (argv, what to put in the directory first, exit code, writes to stdout)
CASES: dict[str, tuple[list[str], Callable[[Path], None], int, bool]] = {
    # The five rows of the issue's table.
    "bench-n-0": ([*_BENCH, "--n", "0"], _nothing, 2, False),
    "bench-no-dry": ([*_BENCH, "--no-dry"], _nothing, 2, False),
    "bench-unknown-flag": ([*_BENCH, "--bogus"], _nothing, 2, False),
    "tune-bad-thresholds": ([*_TUNE, "--thresholds", "x"], _nothing, 2, False),
    "tune-out-dev-stdout": ([*_TUNE, "--out", "/dev/stdout"], _nothing, 2, False),
    # The third script the issue names, and the `python -m` spelling.
    "capture-pause-inf": ([*_CAPTURE, "--pause-seconds", "inf"], _nothing, 2, False),
    "capture-unknown-flag": ([*_CAPTURE, "--bogus"], _nothing, 2, False),
    "capture-bench-refuses": (
        [*_CAPTURE_QUIET, "--output-dir", "d"],
        _a_directory_where_the_bench_writes_its_md,
        2,
        True,  # the STAGE 1 banner
    ),
    "bench-n-0-as-a-module": (
        [sys.executable, "-m", "scripts.bench_savings", "--n", "0"],
        _nothing,
        2,
        False,
    ),
    # Controls.
    "bench-run": ([*_BENCH, "--n", "20", "--out", "out/s"], _nothing, 0, True),
    "tune-run": ([*_TUNE, "--out", "out/t"], _nothing, 0, True),
    "bench-help": ([*_BENCH, "--help"], _nothing, 0, True),
}

# Rows that were already the same before the fix: they write nothing to stderr.
# They pin that the fix leaves an ordinary run alone. A whole `capture_demo`
# run is not a row: it runs the 500-row bench, twice per row, and the suite
# is close to its CI time limit. One such run, with descriptor 2 closed, is
# `test_the_streamlit_log_is_not_opened_on_descriptor_2_...` below.
CONTROLS = {"bench-run", "tune-run", "bench-help"}


def _files(directory: Path) -> dict[str, bytes]:
    """Every file under *directory*; a plot's name is compared, not its bytes."""
    return {
        str(p.relative_to(directory)): b"" if p.suffix == ".png" else p.read_bytes()
        for p in sorted(directory.rglob("*"))
        if p.is_file()
    }


@child_process
def test_the_child_really_starts_without_a_stderr(tmp_path: Path) -> None:
    """The helper is what every row rests on: check it does what it says."""
    program = "import os, sys\nprint(sys.stderr is None)\nos.fstat(2)\n"
    with_stderr = _run([sys.executable, "-c", program], cwd=tmp_path)
    without = _run([sys.executable, "-c", program], cwd=tmp_path, closed=(2,))
    assert (with_stderr.stdout, with_stderr.returncode) == (b"False\n", 0)
    assert without.stdout == b"True\n"
    assert without.returncode == 1  # `os.fstat(2)` raised: the descriptor is closed


def test_the_controls_are_rows_of_the_table() -> None:
    assert set(CASES) > CONTROLS


@child_process
@pytest.mark.parametrize("name", sorted(CASES))
def test_stdout_files_and_exit_code_are_the_same_with_no_stderr(name: str, tmp_path: Path) -> None:
    argv, prepare, code, writes_stdout = CASES[name]
    cwd_with, cwd_without = tmp_path / "with", tmp_path / "without"
    for directory in (cwd_with, cwd_without):
        directory.mkdir()
        prepare(directory)
    with_stderr = _run(argv, cwd=cwd_with)
    without = _run(argv, cwd=cwd_without, closed=(2,))
    assert with_stderr.returncode == code
    assert bool(with_stderr.stdout) is writes_stdout
    assert without.returncode == code
    assert without.stdout == with_stderr.stdout
    assert _files(cwd_without) == _files(cwd_with)
    # Whatever the command printed, it is not a diagnostic.
    assert b"::error::" not in without.stdout
    assert b"[capture] scripts/bench_savings.py exited" not in without.stdout


@child_process
def test_the_diagnostics_still_reach_a_stderr_that_exists(tmp_path: Path) -> None:
    """Control: the lines are dropped only when there is nowhere to send them."""
    bad_n = _run([*_BENCH, "--n", "0"], cwd=tmp_path, stderr=subprocess.PIPE)
    assert bad_n.stderr == b"::error::--n must be a positive integer; got 0\n"
    usage = _run([*_TUNE, "--bogus"], cwd=tmp_path, stderr=subprocess.PIPE)
    assert usage.stderr.startswith(b"usage: ")
    assert b"--bogus" in usage.stderr
    pause = _run([*_CAPTURE, "--pause-seconds", "inf"], cwd=tmp_path, stderr=subprocess.PIPE)
    assert pause.stderr == b"::error::--pause-seconds must be finite; got inf\n"
    assert (bad_n.stdout, usage.stdout, pause.stdout) == (b"", b"", b"")


# --- descriptor 2 is not handed to a file the command opens ---

DESCRIPTOR_PROGRAM = """
import json, os, sys, tempfile
from cost_optimizer import io_utils

seen = {}


def is_null_device(fd):
    try:
        return os.path.samestat(os.fstat(fd), os.stat(os.devnull))
    except OSError:
        return None  # closed


@io_utils.standing_in_for_a_missing_stderr()
def body():
    with tempfile.TemporaryFile() as opened:
        seen["opened_on"] = opened.fileno()
    seen["during"] = is_null_device(2)
    seen["inheritable_during"] = os.get_inheritable(2)
    seen["stderr_during"] = type(sys.stderr).__name__
    sys.stderr.write("dropped")
    sys.stderr.flush()
    return 7


seen["code"] = body()
seen["after"] = is_null_device(2)
seen["stderr_after"] = type(sys.stderr).__name__
seen["stdin_after"] = is_null_device(0)
print(json.dumps(seen))
"""


@child_process
def test_a_closed_descriptor_2_is_on_the_null_device_while_the_block_runs(tmp_path: Path) -> None:
    done = _run([sys.executable, "-c", DESCRIPTOR_PROGRAM], cwd=tmp_path, closed=(2,))
    seen = json.loads(done.stdout)
    assert seen["opened_on"] != 2
    assert seen["during"] is True
    assert seen["inheritable_during"] is True  # a child process gets a stderr too
    assert seen["stderr_during"] == "_DiscardingStream"
    assert seen["code"] == 7
    # ...and both are put back, for a program that calls `main` in process.
    assert seen["after"] is None
    assert seen["stderr_after"] == "NoneType"


@child_process
def test_closed_descriptors_0_and_2_leave_0_closed_afterwards(tmp_path: Path) -> None:
    """`os.open` returns 0 here, so the null device is moved to 2 and 0 is closed again."""
    done = _run([sys.executable, "-c", DESCRIPTOR_PROGRAM], cwd=tmp_path, closed=(0, 2))
    seen = json.loads(done.stdout)
    assert seen["during"] is True
    assert seen["opened_on"] == 0  # still the lowest free number, and not 2
    assert (seen["after"], seen["stdin_after"]) == (None, None)


@child_process
def test_an_open_descriptor_2_is_left_alone(tmp_path: Path) -> None:
    """Control: a stderr that exists is not replaced by anything."""
    done = _run([sys.executable, "-c", DESCRIPTOR_PROGRAM], cwd=tmp_path)
    seen = json.loads(done.stdout)
    assert seen["stderr_during"] == seen["stderr_after"] == "TextIOWrapper"
    assert (seen["during"], seen["after"]) == (True, True)  # `_run` put it on the null device


REPOINTED_PROGRAM = """
import os, sys
from cost_optimizer import io_utils


@io_utils.standing_in_for_a_missing_stderr()
def body():
    fd = os.open(sys.argv[1], os.O_WRONLY | os.O_CREAT, 0o600)
    os.dup2(fd, 2)
    os.close(fd)
    return 0


body()
print(os.path.samestat(os.fstat(2), os.stat(sys.argv[1])))
"""


@child_process
def test_a_descriptor_2_the_block_pointed_elsewhere_is_not_closed(tmp_path: Path) -> None:
    target = tmp_path / "elsewhere.log"
    done = _run([sys.executable, "-c", REPOINTED_PROGRAM, str(target)], cwd=tmp_path, closed=(2,))
    assert done.stdout == b"True\n"


# Runs a script's `main` in a child and reports every path that was opened on
# descriptor 2. `atomic_write_text` creates its temp file with `os.open`;
# `shutil.copy2` and `Path.open` go through `open`.
RECORDING_PROGRAM = """
import builtins, importlib, io, json, os, sys

on_descriptor_2 = []
real_os_open, real_open = os.open, io.open


def recording_os_open(path, *args, **kwargs):
    fd = real_os_open(path, *args, **kwargs)
    if fd == 2:
        on_descriptor_2.append(os.fspath(path))
    return fd


def recording_open(file, *args, **kwargs):
    handle = real_open(file, *args, **kwargs)
    if not isinstance(file, int) and handle.fileno() == 2:
        on_descriptor_2.append(os.fspath(file))
    return handle


os.open = recording_os_open
builtins.open = io.open = recording_open
main = importlib.import_module("scripts." + sys.argv[1]).main
code = main(sys.argv[2:])
print(json.dumps({"code": code, "on_descriptor_2": on_descriptor_2, "devnull": os.devnull}))
"""


def _recorded(script: str, *args: str, cwd: Path, env: dict[str, str] | None = None) -> dict:
    argv = [sys.executable, "-c", RECORDING_PROGRAM, script, *args]
    done = _run(argv, cwd=cwd, closed=(2,), env=env)
    return json.loads(done.stdout.splitlines()[-1])


@child_process
def test_no_bench_artifact_is_opened_on_descriptor_2(tmp_path: Path) -> None:
    """Measured before the fix: the temp file behind each of the three artifacts was."""
    seen = _recorded("bench_savings", "--n", "20", "--out", "out/s", cwd=tmp_path)
    assert seen["code"] == 0
    assert seen["on_descriptor_2"] == [seen["devnull"]]
    assert sorted(p.name for p in (tmp_path / "out").iterdir()) == [
        "s.json",
        "s.md",
        "s_workload.json",
    ]


@child_process
def test_no_sweep_artifact_is_opened_on_descriptor_2(tmp_path: Path) -> None:
    """Measured before the fix: the temp file behind the sweep's `.json` was."""
    seen = _recorded("tune_threshold", "--out", "out/t", cwd=tmp_path)
    assert seen["code"] == 0
    assert seen["on_descriptor_2"] == [seen["devnull"]]
    assert json.loads((tmp_path / "out" / "t.json").read_text(encoding="utf-8"))["rows"]


# Stands in for `streamlit`: reports what it was started with on descriptors 1
# and 2, writes to descriptor 2 by number, prints the banner line and exits.
FAKE_STREAMLIT = """
import json, os, sys

log = os.stat(os.environ["FAKE_STREAMLIT_LOG"])
report = {str(fd): os.path.samestat(os.fstat(fd), log) for fd in (1, 2)}
with open(os.environ["FAKE_STREAMLIT_REPORT"], "w") as f:
    json.dump(report, f)
os.write(2, b"written to descriptor 2\\n")
print("  Local URL: http://localhost:8599", flush=True)
"""


@child_process
def test_the_streamlit_log_is_not_opened_on_descriptor_2_and_the_child_writes_to_it(
    tmp_path: Path,
) -> None:
    """Measured before the fix: `streamlit.log`, and the two files copied, were descriptor 2.

    The child is started with `stdout=log, stderr=subprocess.STDOUT`, so it has
    the log on both descriptors whether or not this process has a descriptor 2;
    that half was true before the fix too.
    """
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    exe = bin_dir / "streamlit"
    exe.write_text(f"#!{sys.executable}\n" + textwrap.dedent(FAKE_STREAMLIT), encoding="utf-8")
    exe.chmod(0o755)
    log, report = tmp_path / "d" / "streamlit.log", tmp_path / "report.json"
    seen = _recorded(
        "capture_demo",
        *_CAPTURE_QUIET[2:],
        "--output-dir",
        "d",
        "--launch-streamlit",
        cwd=tmp_path,
        env={
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "FAKE_STREAMLIT_LOG": str(log),
            "FAKE_STREAMLIT_REPORT": str(report),
        },
    )
    assert seen["code"] == 0
    assert seen["on_descriptor_2"] == [seen["devnull"]]
    assert json.loads(report.read_text(encoding="utf-8")) == {"1": True, "2": True}
    assert log.read_bytes() == b"written to descriptor 2\n  Local URL: http://localhost:8599\n"
    assert {"savings_demo.md", "savings_demo.json"} <= {p.name for p in log.parent.iterdir()}


# --- in process: a caller of `main` whose `sys.stderr` is `None` ---


@pytest.mark.parametrize(
    ("main", "argv"),
    [
        (bench_savings.main, ["--n", "0"]),
        (bench_savings.main, ["--no-dry"]),
        (tune_threshold.main, ["--thresholds", "x"]),
        (capture_demo.main, ["--pause-seconds", "inf"]),
    ],
    ids=["bench-n-0", "bench-no-dry", "tune-bad-thresholds", "capture-pause-inf"],
)
def test_main_in_process_keeps_its_error_line_off_stdout(
    main: Callable[[list[str]], int],
    argv: list[str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(sys, "stderr", None)
    code = main(argv)
    assert sys.stderr is None  # the caller's own setting is put back
    monkeypatch.undo()
    assert code == 2
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize(
    "main",
    [bench_savings.main, tune_threshold.main, capture_demo.main],
    ids=["bench", "tune", "capture"],
)
def test_main_in_process_keeps_argparse_usage_off_stdout(
    main: Callable[[list[str]], int],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(sys, "stderr", None)
    with pytest.raises(SystemExit) as raised:
        main(["--bogus"])
    assert sys.stderr is None  # put back on the way out of an exception too
    monkeypatch.undo()
    assert raised.value.code == 2
    assert capsys.readouterr().out == ""


def test_capture_main_in_process_does_not_print_the_error_line_of_the_bench_it_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The bench runs under `redirect_stdout`, and its error line was captured and printed."""
    _a_directory_where_the_bench_writes_its_md(tmp_path)
    monkeypatch.setattr(sys, "stderr", None)
    code = capture_demo.main([*_CAPTURE_QUIET[2:], "--output-dir", str(tmp_path / "d")])
    assert sys.stderr is None
    monkeypatch.undo()
    out = capsys.readouterr().out
    assert code == 2
    assert "STAGE 1" in out
    assert "::error::" not in out
    assert "[capture]" not in out


def test_an_existing_stderr_is_left_in_place(monkeypatch: pytest.MonkeyPatch) -> None:
    """Control: `main` writes to the stream the caller has, and leaves it there."""
    mine = io.StringIO()
    monkeypatch.setattr(sys, "stderr", mine)
    assert bench_savings.main(["--n", "0"]) == 2
    assert sys.stderr is mine
    assert mine.getvalue() == "::error::--n must be a positive integer; got 0\n"


def test_a_block_inside_a_block_restores_once_at_the_outer_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "stderr", None)
    with io_utils.standing_in_for_a_missing_stderr():
        with io_utils.standing_in_for_a_missing_stderr():
            pass
        assert sys.stderr is not None  # the inner block did not take it away
    assert sys.stderr is None


@pytest.mark.parametrize(
    "module",
    [bench_savings, tune_threshold, capture_demo],
    ids=["bench", "tune", "capture"],
)
def test_main_is_still_a_function_of_its_own_module(module: object) -> None:
    """Control: a decorator would make `main` contextlib's wrapper, and a patch
    on the module would no longer be what `main` reads (#384)."""
    assert module.main.__globals__ is vars(module)  # type: ignore[attr-defined]
