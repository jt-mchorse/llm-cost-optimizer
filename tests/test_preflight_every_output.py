"""Every output is checked before the first one is written (#381).

``bench_savings`` writes ``<stem>.json``, ``<stem>.md`` and
``<stem>_workload.json`` one after another; ``tune_threshold`` writes the
``.json`` and then the ``.png``; ``capture_demo`` copies ``savings_demo.md`` and
then ``savings_demo.json``. When a later output was refused (read-only since
#377, or a directory at that path) the run exited 2 with the earlier outputs
already rewritten, so the set on disk came from two different runs. These
tests pin that a refusal leaves EVERY output byte-identical.

``check_writable`` is the pre-flight for the ``atomic_write_text`` outputs, so
its cases run it beside the writer on the same layout: it must refuse what the
writer refuses and pass what the writer writes.

Root bypasses permission bits, so the read-only cases skip as root. GitHub's
ubuntu runners run as the non-root ``runner`` user, so CI exercises them.
"""

from __future__ import annotations

import errno
import io
import os
import sys
from contextlib import redirect_stdout
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from cost_optimizer.io_utils import atomic_write_text, check_writable  # noqa: E402
from scripts import tune_threshold  # noqa: E402
from scripts._io import artifact_path  # noqa: E402
from scripts.bench_savings import main as bench_main  # noqa: E402
from tests.test_capture_demo_smoke import _load_capture_module  # noqa: E402

pytestmark = [
    pytest.mark.skipif(os.name != "posix", reason="POSIX permission bits"),
    pytest.mark.skipif(
        hasattr(os, "geteuid") and os.geteuid() == 0,
        reason="root bypasses file permission bits, so a 0444 file stays writable",
    ),
]


def _snapshot(directory: Path) -> dict[str, bytes | None]:
    """Every entry under *directory*: file bytes, or ``None`` for a directory."""
    return {
        str(p.relative_to(directory)): (None if p.is_dir() else p.read_bytes())
        for p in sorted(directory.rglob("*"))
    }


def _block(path: Path, kind: str) -> None:
    """Make *path* refuse a write: ``readonly`` (0444) or ``directory``."""
    if kind == "readonly":
        path.chmod(0o444)
    else:
        path.unlink()
        path.mkdir()


def _unblock(directory: Path) -> None:
    for p in directory.rglob("*"):
        if p.is_file():
            p.chmod(0o644)


# ----------------------------------------------------------------------
# check_writable refuses what atomic_write_text refuses
# ----------------------------------------------------------------------


def _write(writer: str, path: Path) -> None:
    if writer == "atomic":
        atomic_write_text(path, "new\n")
    else:
        check_writable(path)


@pytest.mark.parametrize("writer", ["atomic", "check_writable"])
def test_readonly_target_is_refused(tmp_path: Path, writer: str) -> None:
    target = tmp_path / "r.json"
    target.write_text("old\n", encoding="utf-8")
    target.chmod(0o444)
    try:
        with pytest.raises(PermissionError) as excinfo:
            _write(writer, target)
        assert excinfo.value.errno == errno.EACCES
        assert target.read_text(encoding="utf-8") == "old\n"
        assert sorted(p.name for p in tmp_path.iterdir()) == ["r.json"]
    finally:
        target.chmod(0o644)


@pytest.mark.parametrize("writer", ["atomic", "check_writable"])
def test_directory_target_is_refused(tmp_path: Path, writer: str) -> None:
    target = tmp_path / "r.md"
    target.mkdir()
    (target / "keep").write_text("x", encoding="utf-8")
    with pytest.raises(IsADirectoryError):
        _write(writer, target)
    assert _snapshot(tmp_path) == {"r.md": None, "r.md/keep": b"x"}


@pytest.mark.parametrize("writer", ["atomic", "check_writable"])
def test_readonly_directory_target_is_refused_as_the_writer_refuses_it(
    tmp_path: Path, writer: str
) -> None:
    # The writer's read-only refusal runs before it ever reaches the rename,
    # so a directory without the write bit is EACCES, not EISDIR, from both.
    target = tmp_path / "r.md"
    target.mkdir()
    target.chmod(0o555)
    try:
        with pytest.raises(PermissionError) as excinfo:
            _write(writer, target)
        assert excinfo.value.errno == errno.EACCES
        assert _snapshot(tmp_path) == {"r.md": None}
    finally:
        target.chmod(0o755)


@pytest.mark.parametrize("writer", ["atomic", "check_writable"])
def test_readonly_target_behind_a_symlink_is_refused(tmp_path: Path, writer: str) -> None:
    real = tmp_path / "real.md"
    real.write_text("old\n", encoding="utf-8")
    real.chmod(0o444)
    link = tmp_path / "link.md"
    link.symlink_to(real)
    try:
        with pytest.raises(PermissionError):
            _write(writer, link)
        assert real.read_text(encoding="utf-8") == "old\n"
        assert link.is_symlink()
    finally:
        real.chmod(0o644)


@pytest.mark.parametrize("writer", ["atomic", "check_writable"])
def test_unwritable_parent_is_refused(tmp_path: Path, writer: str) -> None:
    parent = tmp_path / "ro"
    parent.mkdir()
    parent.chmod(0o500)
    try:
        with pytest.raises(PermissionError):
            _write(writer, parent / "r.json")
        assert list(parent.iterdir()) == []
    finally:
        parent.chmod(0o700)


def test_check_writable_passes_writable_and_missing_targets_and_writes_nothing(
    tmp_path: Path,
) -> None:
    # Controls: the refusal is scoped to what the writer refuses, and the
    # check itself leaves no file and no temp behind (only the parent mkdir,
    # which the writer does too).
    existing = tmp_path / "owner.md"
    existing.write_text("old\n", encoding="utf-8")
    existing.chmod(0o600)
    check_writable(existing)
    check_writable(tmp_path / "sub" / "new.md")
    assert _snapshot(tmp_path) == {"owner.md": b"old\n", "sub": None}


# ----------------------------------------------------------------------
# bench_savings: json, md, workload sidecar
# ----------------------------------------------------------------------

_BENCH_SUFFIXES = (".json", ".md", "_workload.json")


@pytest.mark.parametrize("kind", ["readonly", "directory"])
@pytest.mark.parametrize("suffix", _BENCH_SUFFIXES)
def test_bench_savings_refused_output_leaves_every_output_unchanged(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], suffix: str, kind: str
) -> None:
    stem = tmp_path / "s"
    assert bench_main(["--dry", "--n", "50", "--out", str(stem)]) == 0
    _block(artifact_path(stem, suffix), kind)
    before = _snapshot(tmp_path)
    capsys.readouterr()
    try:
        rc = bench_main(["--dry", "--n", "20", "--out", str(stem)])
        err = capsys.readouterr().err
        assert rc == 2
        assert "::error::could not write bench artifacts" in err
        assert "Traceback" not in err
        assert _snapshot(tmp_path) == before
    finally:
        _unblock(tmp_path)


def test_bench_savings_writable_outputs_are_all_rewritten(tmp_path: Path) -> None:
    # Control: with nothing blocked, the second run replaces all three.
    stem = tmp_path / "s"
    assert bench_main(["--dry", "--n", "50", "--out", str(stem)]) == 0
    before = _snapshot(tmp_path)
    with redirect_stdout(io.StringIO()):
        assert bench_main(["--dry", "--n", "20", "--out", str(stem)]) == 0
    after = _snapshot(tmp_path)
    assert sorted(after) == sorted(before)
    assert all(after[name] != before[name] for name in before)


# ----------------------------------------------------------------------
# tune_threshold: json, then png
# ----------------------------------------------------------------------


def _fake_plot(rows: object, out_png: Path) -> bool:
    """What `savefig` does to the path: open it for writing in place."""
    with open(out_png, "wb") as f:
        f.write(b"png-new")
    return True


@pytest.mark.parametrize("kind", ["readonly", "directory"])
def test_tune_threshold_refused_png_leaves_json_unchanged(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
) -> None:
    # matplotlib is not in the CI install, so the plot is faked with the
    # same in-place open `savefig` does, and reported as available.
    monkeypatch.setattr(tune_threshold, "_plot_available", lambda: True, raising=False)
    monkeypatch.setattr(tune_threshold, "_try_save_plot", _fake_plot)
    stem = tmp_path / "d"
    assert tune_threshold.main(["--dry", "--out", str(stem), "--thresholds", "0.2,0.5"]) == 0
    _block(artifact_path(stem, ".png"), kind)
    before = _snapshot(tmp_path)
    capsys.readouterr()
    try:
        rc = tune_threshold.main(["--dry", "--out", str(stem), "--thresholds", "0.3"])
        err = capsys.readouterr().err
        assert rc == 2
        assert "::error::could not write sweep plot" in err
        assert "Traceback" not in err
        assert _snapshot(tmp_path) == before
    finally:
        _unblock(tmp_path)


def test_tune_threshold_png_is_not_checked_when_the_plot_is_skipped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Control: with matplotlib absent the `.png` is never written, so a
    # read-only one is left alone and the run still succeeds, as before.
    monkeypatch.setattr(tune_threshold, "_plot_available", lambda: False, raising=False)
    monkeypatch.setattr(tune_threshold, "_try_save_plot", lambda rows, out_png: False)
    stem = tmp_path / "d"
    png = artifact_path(stem, ".png")
    png.write_bytes(b"png-old")
    png.chmod(0o444)
    try:
        with redirect_stdout(io.StringIO()):
            rc = tune_threshold.main(["--dry", "--out", str(stem), "--thresholds", "0.3"])
        assert rc == 0
        assert artifact_path(stem, ".json").exists()
        assert png.read_bytes() == b"png-old"
    finally:
        png.chmod(0o644)


# ----------------------------------------------------------------------
# capture_demo: savings_demo.md, then savings_demo.json
# ----------------------------------------------------------------------


def _capture(output_dir: Path) -> tuple[int, str]:
    capture_demo = _load_capture_module()
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = capture_demo.main(
            [
                "--pause-seconds=0",
                "--no-open",
                "--skip-dashboard-cheatsheet",
                "--output-dir",
                str(output_dir),
            ]
        )
    return rc, buf.getvalue()


@pytest.mark.usefixtures("memoized_bench")
@pytest.mark.parametrize("kind", ["readonly", "directory"])
@pytest.mark.parametrize("name", ["savings_demo.md", "savings_demo.json"])
def test_capture_demo_refused_stable_copy_leaves_both_unchanged(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], name: str, kind: str
) -> None:
    (tmp_path / "savings_demo.md").write_text("old md\n", encoding="utf-8")
    (tmp_path / "savings_demo.json").write_text("{}\n", encoding="utf-8")
    _block(tmp_path / name, kind)
    before = _snapshot(tmp_path)
    try:
        rc, out = _capture(tmp_path)
        err = capsys.readouterr().err
        assert rc == 2
        assert "::error::failed to copy bench artifacts" in err
        assert "Traceback" not in err
        # Refused before the bench ran: no STAGE 1, no `savings_run.*`.
        assert "STAGE 1" not in out
        assert _snapshot(tmp_path) == before
    finally:
        _unblock(tmp_path)
