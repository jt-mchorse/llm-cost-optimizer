"""A device or a FIFO destination is written straight through (#382).

``atomic_write_text`` writes a temp file beside the target and renames it over
the target. For a target that is not a regular file that is wrong twice: a
write to ``/dev/null`` failed with ``EPERM`` on a temp file in ``/dev`` the
operator never named, and a named pipe was renamed over, so it became a regular
file and the process reading the pipe waited forever. ``Path.write_text``, the
call the helper replaced, opens such a target and writes into it. The symlink
fix (#279) and the read-only fix (#377) each restored ``write_text`` behaviour
for one kind of existing target; this is the kind neither covered.

``check_writable`` (#381) has to agree, or ``bench_savings`` and
``tune_threshold`` refuse an output that lands on ``/dev/null`` before they
run. It must not open the node: opening a FIFO with no reader blocks.

Two more targets belong to the same rule. A descriptor alias (``/dev/stdout``,
``/dev/fd/N``, or a link to one) names a descriptor, not a file: with stdout
redirected to a regular file it resolves to, or stats as, that regular file,
so it has to be recognised from the path as given and opened as given. And a
unix socket is a non-regular target the writer's ``open`` refuses, so the
pre-flight must refuse it too instead of answering from its write bit.

Every FIFO and socket arm runs its reader and its writer on daemon threads
joined with a timeout, and every child process has one, so a regression fails
the arm instead of hanging the suite.
"""

from __future__ import annotations

import errno
import io
import os
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import threading
from collections.abc import Callable, Iterator
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from cost_optimizer import io_utils  # noqa: E402
from cost_optimizer.io_utils import atomic_write_text, check_writable  # noqa: E402
from scripts import tune_threshold  # noqa: E402
from scripts._io import artifact_path  # noqa: E402
from scripts.bench_savings import main as bench_main  # noqa: E402

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX device nodes and FIFOs")

needs_mkfifo = pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="os.mkfifo is not available")
not_root = pytest.mark.skipif(
    hasattr(os, "geteuid") and os.geteuid() == 0,
    reason="root bypasses file permission bits",
)

TIMEOUT = 10.0


def _write(writer: str, path: Path, text: str) -> None:
    if writer == "atomic":
        atomic_write_text(path, text)
    else:
        path.write_text(text, encoding="utf-8")


def _call(call: str, path: Path) -> None:
    if call == "atomic":
        atomic_write_text(path, "new\n")
    else:
        check_writable(path)


def _is_char_device(path: str | Path) -> bool:
    return stat.S_ISCHR(os.stat(path).st_mode)


def _is_fifo(path: Path) -> bool:
    return stat.S_ISFIFO(os.lstat(path).st_mode)


def _names(directory: Path) -> list[str]:
    return sorted(p.name for p in directory.iterdir())


def _run_with_timeout(fn: Callable[[], None]) -> BaseException | None:
    """Run *fn* on a daemon thread; fail the test if it has not returned in time."""
    raised: list[BaseException] = []

    def body() -> None:
        try:
            fn()
        except BaseException as e:  # reported to the test thread
            raised.append(e)

    thread = threading.Thread(target=body, daemon=True)
    thread.start()
    thread.join(TIMEOUT)
    assert not thread.is_alive(), "the call did not return within the timeout"
    return raised[0] if raised else None


def _write_to_fifo(fifo: Path, write: Callable[[], None]) -> bytes:
    """Run *write* against *fifo* with a reader attached; return what the reader got.

    If the write never opens the FIFO (the pre-#382 rename), the reader stays
    blocked in its ``open``. It is a daemon thread and the join has a timeout,
    so that is an assertion failure here, not a hung suite.
    """
    received: list[bytes] = []

    def reader() -> None:
        with open(fifo, "rb") as f:
            received.append(f.read())

    reader_thread = threading.Thread(target=reader, daemon=True)
    reader_thread.start()
    error = _run_with_timeout(write)
    if error is not None:
        raise error
    # A short join when the path is no longer a FIFO: the reader can never be
    # woken then, and waiting the full timeout would only slow the failure.
    reader_thread.join(TIMEOUT if _is_fifo(fifo) else 0.5)
    assert not reader_thread.is_alive(), "the reader never saw a writer open the FIFO"
    return received[0]


# --- /dev/null ---------------------------------------------------------------


@pytest.mark.parametrize("writer", ["atomic", "write_text"])
def test_dev_null_is_written_through(writer: str) -> None:
    _write(writer, Path(os.devnull), "x\n")
    assert _is_char_device(os.devnull)


@pytest.mark.parametrize("writer", ["atomic", "write_text"])
def test_symlink_to_dev_null_is_written_through(tmp_path: Path, writer: str) -> None:
    # The kind is decided on the RESOLVED target (#279), and the link survives.
    link = tmp_path / "out.json"
    link.symlink_to(os.devnull)
    _write(writer, link, "x\n")
    assert link.is_symlink()
    assert os.readlink(link) == os.devnull
    assert _is_char_device(os.devnull)
    assert _names(tmp_path) == ["out.json"]


def test_dev_null_makes_no_temp_file_and_no_rename() -> None:
    def refuse(*args: object, **kwargs: object) -> None:
        raise AssertionError("a device target must not take the temp-file path")

    with (
        patch.object(io_utils, "_open_temp", refuse),
        patch.object(io_utils.os, "replace", refuse),
        patch.object(io_utils.os, "fsync", refuse),
        patch.object(io_utils.os, "chmod", refuse),
    ):
        atomic_write_text(os.devnull, "x\n")
        check_writable(os.devnull)


def test_check_writable_accepts_dev_null_and_a_symlink_to_it(tmp_path: Path) -> None:
    check_writable(os.devnull)
    link = tmp_path / "out.json"
    link.symlink_to(os.devnull)
    check_writable(link)
    assert _names(tmp_path) == ["out.json"]


# --- FIFO --------------------------------------------------------------------


@needs_mkfifo
@pytest.mark.parametrize("writer", ["atomic", "write_text"])
def test_fifo_reader_receives_the_bytes_and_the_fifo_survives(tmp_path: Path, writer: str) -> None:
    fifo = tmp_path / "pipe"
    os.mkfifo(fifo)
    text = "héllo\nsecond line\n"
    received = _write_to_fifo(fifo, lambda: _write(writer, fifo, text))
    assert received == text.encode("utf-8")
    assert _is_fifo(fifo)
    assert _names(tmp_path) == ["pipe"]


@needs_mkfifo
def test_fifo_behind_a_symlink_is_written_through(tmp_path: Path) -> None:
    fifo = tmp_path / "pipe"
    os.mkfifo(fifo)
    link = tmp_path / "out.json"
    link.symlink_to(fifo)
    received = _write_to_fifo(fifo, lambda: atomic_write_text(link, "data\n"))
    assert received == b"data\n"
    assert _is_fifo(fifo)
    assert link.is_symlink()
    assert _names(tmp_path) == ["out.json", "pipe"]


@needs_mkfifo
@pytest.mark.parametrize("via_symlink", [False, True])
def test_check_writable_on_a_fifo_with_no_reader_returns_without_opening_it(
    tmp_path: Path, via_symlink: bool
) -> None:
    fifo = tmp_path / "pipe"
    os.mkfifo(fifo)
    target = fifo
    expected = ["pipe"]
    if via_symlink:
        target = tmp_path / "out.json"
        target.symlink_to(fifo)
        expected = ["out.json", "pipe"]

    def refuse(*args: object, **kwargs: object) -> None:
        raise AssertionError("check_writable must not open a device or FIFO target")

    with patch("builtins.open", refuse), patch.object(io_utils.os, "open", refuse):
        assert _run_with_timeout(lambda: check_writable(target)) is None
    assert _is_fifo(fifo)
    assert _names(tmp_path) == expected


@needs_mkfifo
@not_root
@pytest.mark.parametrize("call", ["atomic", "check_writable"])
def test_unwritable_fifo_is_refused_with_eacces_naming_it(tmp_path: Path, call: str) -> None:
    # The writer and the pre-flight give the same answer: EACCES on the FIFO
    # itself, from the writer's own open and from the pre-flight's os.access.
    fifo = tmp_path / "pipe"
    os.mkfifo(fifo)
    fifo.chmod(0o400)
    error = _run_with_timeout(lambda: _call(call, fifo))
    assert isinstance(error, PermissionError)
    assert error.errno == errno.EACCES
    assert os.fspath(error.filename) == str(fifo)
    assert _is_fifo(fifo)
    assert _names(tmp_path) == ["pipe"]


@needs_mkfifo
@not_root
def test_fifo_in_a_readonly_parent_passes_the_preflight_and_is_written(tmp_path: Path) -> None:
    # The writer makes no temp file for a FIFO, so a parent that cannot hold
    # one is no reason to refuse: the same answer as for /dev/null in /dev.
    parent = tmp_path / "ro"
    parent.mkdir()
    fifo = parent / "pipe"
    os.mkfifo(fifo)
    parent.chmod(0o555)
    try:
        assert _run_with_timeout(lambda: check_writable(fifo)) is None
        received = _write_to_fifo(fifo, lambda: atomic_write_text(fifo, "data\n"))
        assert received == b"data\n"
        assert _names(parent) == ["pipe"]
    finally:
        parent.chmod(0o755)


# --- descriptor aliases --------------------------------------------------------
#
# The child processes compare the helper with ``Path.write_text`` on the same
# redirect instead of hard-coding one platform's answer: with ``>>``, Linux
# reopens the file and truncates it, macOS writes at the descriptor's offset.

_CHILD = """
import sys
from pathlib import Path
from cost_optimizer.io_utils import atomic_write_text, check_writable
writer, target = sys.argv[1], sys.argv[2]
if writer == "atomic":
    check_writable(target)
    atomic_write_text(target, "data\\n")
else:
    Path(target).write_text("data\\n", encoding="utf-8")
"""


def _child_stdout_to_file(writer: str, target: str, out: Path, mode: str) -> None:
    with open(out, mode) as stdout:
        done = subprocess.run(
            [sys.executable, "-c", _CHILD, writer, target],
            stdout=stdout,
            stderr=subprocess.PIPE,
            cwd=_REPO_ROOT,
            timeout=60,
            check=False,
        )
    assert done.returncode == 0, done.stderr.decode(errors="replace")


@pytest.mark.parametrize("via_symlink", [False, True])
def test_dev_stdout_redirected_to_a_file_writes_that_file(
    tmp_path: Path, via_symlink: bool
) -> None:
    work = tmp_path / "work"
    work.mkdir()
    target = "/dev/stdout"
    if via_symlink:
        link = tmp_path / "out.json"
        link.symlink_to("/dev/stdout")
        target = str(link)
    out = work / "captured.txt"
    out.write_bytes(b"")
    inode = out.stat().st_ino
    _child_stdout_to_file("atomic", target, out, "wb")
    assert out.read_bytes() == b"data\n"
    # The redirect's own file was written, not replaced by a rename, and no
    # temp file was left beside it.
    assert out.stat().st_ino == inode
    assert _names(work) == ["captured.txt"]
    if via_symlink:
        assert os.readlink(tmp_path / "out.json") == "/dev/stdout"


def test_dev_stdout_appended_to_a_file_does_what_write_text_does(tmp_path: Path) -> None:
    results: dict[str, bytes] = {}
    for writer in ("write_text", "atomic"):
        work = tmp_path / writer
        work.mkdir()
        out = work / "log.txt"
        out.write_bytes(b"first\n")
        _child_stdout_to_file(writer, "/dev/stdout", out, "ab")
        results[writer] = out.read_bytes()
        assert _names(work) == ["log.txt"]
    assert results["atomic"] == results["write_text"]
    assert results["atomic"].endswith(b"data\n")


def test_dev_stdout_on_a_pipe_reaches_the_reader() -> None:
    done = subprocess.run(
        [sys.executable, "-c", _CHILD, "atomic", "/dev/stdout"],
        capture_output=True,
        cwd=_REPO_ROOT,
        timeout=60,
        check=False,
    )
    assert done.returncode == 0, done.stderr.decode(errors="replace")
    assert done.stdout == b"data\n"


def test_dev_fd_n_open_on_a_regular_file_writes_through_the_descriptor(tmp_path: Path) -> None:
    out = tmp_path / "captured.txt"
    fd = os.open(out, os.O_WRONLY | os.O_CREAT, 0o644)
    try:
        inode = os.fstat(fd).st_ino
        alias = f"/dev/fd/{fd}"

        def refuse(*args: object, **kwargs: object) -> None:
            raise AssertionError("a descriptor alias must not take the temp-file path")

        with (
            patch.object(io_utils, "_open_temp", refuse),
            patch.object(io_utils.os, "replace", refuse),
        ):
            check_writable(alias)
            atomic_write_text(alias, "data\n")
    finally:
        os.close(fd)
    assert out.read_bytes() == b"data\n"
    assert out.stat().st_ino == inode
    assert _names(tmp_path) == ["captured.txt"]


def test_dev_fd_n_open_on_a_pipe_reaches_the_read_end() -> None:
    read_fd, write_fd = os.pipe()
    try:
        alias = f"/dev/fd/{write_fd}"
        assert _run_with_timeout(lambda: check_writable(alias)) is None
        assert _run_with_timeout(lambda: atomic_write_text(alias, "data\n")) is None
        assert os.read(read_fd, 64) == b"data\n"
    finally:
        os.close(read_fd)
        os.close(write_fd)


@pytest.mark.parametrize("call", ["atomic", "check_writable"])
def test_dev_fd_n_that_is_not_open_is_an_oserror_from_both(call: str) -> None:
    fd = os.open(os.devnull, os.O_WRONLY)
    os.close(fd)
    # EBADF on macOS, ENOENT on Linux: either way it names the alias itself,
    # not a temp file beside it.
    with pytest.raises(OSError, match=rf"'/dev/fd/{fd}'$"):
        _call(call, Path(f"/dev/fd/{fd}"))


@pytest.mark.parametrize(
    "path",
    ["/dev/stdout", "/dev/stderr", "/dev/stdin", "/dev/fd/7", "/proc/self/fd/1", "/proc/123/fd/4"],
)
def test_descriptor_alias_is_recognised_from_the_path_as_given(path: str) -> None:
    assert io_utils._is_descriptor_alias(Path(path))


def test_descriptor_alias_is_recognised_through_a_chain_of_links(tmp_path: Path) -> None:
    first = tmp_path / "first"
    first.symlink_to("/dev/stdout")
    second = tmp_path / "second"
    second.symlink_to("first")
    assert io_utils._is_descriptor_alias(first)
    assert io_utils._is_descriptor_alias(second)


def test_control_other_paths_are_not_descriptor_aliases(tmp_path: Path) -> None:
    regular = tmp_path / "out.json"
    regular.write_text("old\n", encoding="utf-8")
    to_regular = tmp_path / "link"
    to_regular.symlink_to(regular)
    dangling = tmp_path / "dangling"
    dangling.symlink_to(tmp_path / "missing")
    loop = tmp_path / "loop"
    loop.symlink_to(loop)
    for path in (
        Path(os.devnull),
        Path("/dev/fd"),
        Path("/dev/stdout.json"),
        Path("/dev/fd/1/x"),
        regular,
        to_regular,
        dangling,
        loop,
        tmp_path / "missing",
    ):
        assert not io_utils._is_descriptor_alias(path), path


# --- unix socket -------------------------------------------------------------


@pytest.fixture
def bound_socket() -> Iterator[Path]:
    # Not under tmp_path: a socket path is limited to about 104 bytes and
    # pytest's per-test directories can be longer than that.
    directory = Path(tempfile.mkdtemp(prefix="s382", dir="/tmp"))
    path = directory / "sock"
    server = socket.socket(socket.AF_UNIX)
    try:
        server.bind(str(path))
        yield path
    finally:
        server.close()
        shutil.rmtree(directory, ignore_errors=True)


def _errno_of(fn: Callable[[], None]) -> int | None:
    error = _run_with_timeout(fn)
    assert isinstance(error, OSError), error
    return error.errno


def test_socket_is_refused_by_the_preflight_with_the_writers_error(bound_socket: Path) -> None:
    from_write_text = _errno_of(lambda: _write("write_text", bound_socket, "x\n"))
    from_writer = _errno_of(lambda: atomic_write_text(bound_socket, "x\n"))
    from_preflight = _errno_of(lambda: check_writable(bound_socket))
    assert from_write_text in (errno.ENXIO, errno.EOPNOTSUPP)
    assert from_writer == from_write_text
    assert from_preflight == from_writer
    assert stat.S_ISSOCK(os.lstat(bound_socket).st_mode)
    assert _names(bound_socket.parent) == ["sock"]


def test_socket_behind_a_symlink_is_refused_by_the_preflight(
    tmp_path: Path, bound_socket: Path
) -> None:
    link = tmp_path / "out.json"
    link.symlink_to(bound_socket)
    assert _errno_of(lambda: check_writable(link)) == _errno_of(
        lambda: atomic_write_text(link, "x\n")
    )
    assert link.is_symlink()
    assert _names(tmp_path) == ["out.json"]


def test_bench_savings_with_the_last_output_on_a_socket_writes_nothing(
    tmp_path: Path, bound_socket: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # The workload record is written last. Before the pre-flight refused a
    # socket, the `.json` and the `.md` were replaced and then the run failed.
    stem = tmp_path / "s"
    artifact_path(stem, "_workload.json").symlink_to(bound_socket)
    rc = bench_main(["--dry", "--n", "20", "--out", str(stem)])
    err = capsys.readouterr().err
    assert rc == 2
    assert "::error::" in err
    assert _names(tmp_path) == ["s_workload.json"]


# --- script write seams ------------------------------------------------------
#
# Both scripts take an ``--out`` STEM and append their own suffixes, so an
# output reaches ``/dev/null`` through a symlink at the derived name: the usual
# way to keep one artifact of a run and discard the rest.

_BENCH_SUFFIXES = (".json", ".md", "_workload.json")


def test_bench_savings_with_every_output_linked_to_dev_null_exits_0(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    stem = tmp_path / "s"
    for suffix in _BENCH_SUFFIXES:
        artifact_path(stem, suffix).symlink_to(os.devnull)
    rc = bench_main(["--dry", "--n", "20", "--out", str(stem)])
    err = capsys.readouterr().err
    assert rc == 0
    assert "::error::" not in err
    for suffix in _BENCH_SUFFIXES:
        assert os.readlink(artifact_path(stem, suffix)) == os.devnull
    assert _names(tmp_path) == sorted(f"s{suffix}" for suffix in _BENCH_SUFFIXES)
    assert _is_char_device(os.devnull)


def test_bench_savings_keeps_the_json_and_discards_the_rest(tmp_path: Path) -> None:
    stem = tmp_path / "s"
    for suffix in (".md", "_workload.json"):
        artifact_path(stem, suffix).symlink_to(os.devnull)
    with redirect_stdout(io.StringIO()):
        assert bench_main(["--dry", "--n", "20", "--out", str(stem)]) == 0
    out_json = artifact_path(stem, ".json")
    assert stat.S_ISREG(os.lstat(out_json).st_mode)
    assert out_json.stat().st_size > 0
    assert _names(tmp_path) == sorted(f"s{suffix}" for suffix in _BENCH_SUFFIXES)


def test_tune_threshold_with_the_json_linked_to_dev_null_exits_0(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    # matplotlib is not in the CI install; the plot is switched off so the
    # `.json` is the run's only output on every machine.
    monkeypatch.setattr(tune_threshold, "_plot_available", lambda: False, raising=False)
    monkeypatch.setattr(tune_threshold, "_try_save_plot", lambda rows, out_png: False)
    stem = tmp_path / "d"
    artifact_path(stem, ".json").symlink_to(os.devnull)
    rc = tune_threshold.main(["--dry", "--out", str(stem), "--thresholds", "0.3"])
    err = capsys.readouterr().err
    assert rc == 0
    assert "::error::" not in err
    assert os.readlink(artifact_path(stem, ".json")) == os.devnull
    assert _names(tmp_path) == ["d.json"]


@needs_mkfifo
def test_tune_threshold_json_on_a_fifo_reaches_the_reader(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tune_threshold, "_plot_available", lambda: False, raising=False)
    monkeypatch.setattr(tune_threshold, "_try_save_plot", lambda rows, out_png: False)
    stem = tmp_path / "d"
    fifo = artifact_path(stem, ".json")
    os.mkfifo(fifo)
    codes: list[int] = []

    def run() -> None:
        with redirect_stdout(io.StringIO()):
            codes.append(tune_threshold.main(["--dry", "--out", str(stem), "--thresholds", "0.3"]))

    received = _write_to_fifo(fifo, run)
    assert codes == [0]
    assert received.startswith(b"{")
    assert _is_fifo(fifo)
    assert _names(tmp_path) == ["d.json"]


# --- controls: every other kind of target behaves as before -------------------


@pytest.mark.parametrize("writer", ["atomic", "write_text"])
def test_control_regular_file_is_still_replaced(tmp_path: Path, writer: str) -> None:
    target = tmp_path / "out.json"
    target.write_text("old\n", encoding="utf-8")
    check_writable(target)
    _write(writer, target, "new\n")
    assert target.read_text(encoding="utf-8") == "new\n"
    assert stat.S_ISREG(os.lstat(target).st_mode)
    assert _names(tmp_path) == ["out.json"]


def test_control_regular_file_still_goes_through_the_rename(tmp_path: Path) -> None:
    target = tmp_path / "out.json"
    target.write_text("old\n", encoding="utf-8")
    with patch.object(io_utils.os, "replace", wraps=os.replace) as replace:
        atomic_write_text(target, "new\n")
    assert replace.call_count == 1
    assert Path(replace.call_args.args[1]) == target
    assert target.read_text(encoding="utf-8") == "new\n"


def test_control_missing_target_in_a_missing_parent_is_still_created(tmp_path: Path) -> None:
    target = tmp_path / "a" / "b" / "out.json"
    check_writable(target)
    atomic_write_text(target, "new\n")
    assert target.read_text(encoding="utf-8") == "new\n"


@not_root
@pytest.mark.parametrize("call", ["atomic", "check_writable"])
def test_control_readonly_file_is_still_refused(tmp_path: Path, call: str) -> None:
    target = tmp_path / "out.json"
    target.write_text("old\n", encoding="utf-8")
    target.chmod(0o444)
    try:
        with pytest.raises(PermissionError) as excinfo:
            _call(call, target)
        assert excinfo.value.errno == errno.EACCES
        assert target.read_text(encoding="utf-8") == "old\n"
        assert _names(tmp_path) == ["out.json"]
    finally:
        target.chmod(0o644)


@pytest.mark.parametrize("call", ["atomic", "check_writable"])
def test_control_directory_is_still_refused(tmp_path: Path, call: str) -> None:
    target = tmp_path / "adir"
    target.mkdir()
    with pytest.raises(IsADirectoryError):
        _call(call, target)
    assert target.is_dir()
    assert _names(tmp_path) == ["adir"]


@not_root
@pytest.mark.parametrize("call", ["atomic", "check_writable"])
def test_control_unwritable_parent_is_still_refused(tmp_path: Path, call: str) -> None:
    parent = tmp_path / "ro"
    parent.mkdir()
    parent.chmod(0o555)
    try:
        with pytest.raises(PermissionError):
            _call(call, parent / "out.json")
        assert _names(parent) == []
    finally:
        parent.chmod(0o755)
