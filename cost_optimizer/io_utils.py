"""Package-level atomic-write helper.

Promoted from ``scripts/_io.py`` for use by the runtime layer (the
``cache_wrapper``'s ``dump_aggregate_json`` writes through this) without
the runtime layer needing to import from ``scripts/`` — that package is
operator-facing tooling, not library-public API. Mirrors the layout
decision D-015 took in ``llm-eval-harness`` (atomic-write helpers live
at the package level, not file-private).

``scripts/_io.py`` re-exports from here so existing call sites in
``bench_savings.py`` / ``tune_threshold.py`` keep working unchanged.
"""

from __future__ import annotations

import contextlib
import errno
import io
import os
import re
import secrets
import stat
import sys
from collections.abc import Iterator
from pathlib import Path

# Cap the target basename's contribution to the temp filename. The temp name is
# ``.<base>.<random>.tmp``; the affixes add ~13-20 bytes, so prepending a full
# basename that is itself near NAME_MAX (255 on ext4/APFS) overflows the limit
# and the write fails with ``OSError: [Errno 63] File name too long`` — even
# though a plain ``Path.write_text`` of that same target succeeds (sibling of
# rag-production-kit#128 and mcp-server-cookbook#96). The base in the temp name
# is cosmetic (``ls``-ability); uniqueness comes from the random component
# (and ``O_EXCL`` in ``_open_temp``), so truncating it is safe. Budget is in BYTES (NAME_MAX is a
# byte limit) and we trim on a char boundary so multibyte names are never split
# mid-codepoint.
_MAX_TEMP_BASE_BYTES = 200


def _name_bytes(base: str) -> int:
    """Length of *base* in the bytes the filesystem actually sees.

    ``os.fsencode``, not ``base.encode("utf-8")`` (#205). Both halves of the
    comment above are true and the old implementation still counted the wrong
    bytes: NAME_MAX limits the bytes handed to the kernel, which is
    ``os.fsencode`` — ``sys.getfilesystemencoding()`` together with
    ``sys.getfilesystemencodeerrors()``, i.e. ``surrogateescape`` on POSIX.

    That handler is why the distinction bites rather than being pedantry. A
    path byte that is not valid UTF-8 arrives in Python as a lone surrogate in
    ``U+DC80..U+DCFF``, and strict ``str.encode("utf-8")`` refuses to encode
    it — so ``_cap_base_for_temp`` used to raise ``UnicodeEncodeError`` on a
    destination the OS can name, *before* reaching the length question.
    ``sys.argv`` is decoded with the same handler, so ``--out
    $'docs/savings\\xff'`` is enough to produce one.

    ``UnicodeEncodeError`` is a ``ValueError``, and no write seam in this repo
    catches one. ``bench_savings`` and ``tune_threshold`` both wrap their
    writes in ``except OSError`` specifically so an unusable ``--out`` cannot
    escape ``main`` "as a raw traceback at exit 1 — the 'success' range —
    *after* the bench already ran". A surrogate-bearing stem walked past that
    arm and reproduced exactly that failure. The library writers
    (``SemanticCache.dump_stats_json``, ``Router.dump_stats_json``,
    ``PromptCacheWrapper.dump_aggregate_json``) hand it to an embedding
    application written against the ``OSError`` a plain ``Path.write_text`` of
    the same target raises.

    ``os.fsencode`` never raises: ``surrogateescape`` on POSIX,
    ``surrogatepass`` on Windows, so every ``str`` a ``Path`` can hold
    round-trips. For a name that is valid UTF-8 it returns exactly the old
    number, so the budget is unchanged for every name that worked before.
    """
    return len(os.fsencode(base))


def _cap_base_for_temp(base: str) -> str:
    if _name_bytes(base) <= _MAX_TEMP_BASE_BYTES:
        return base
    out = base
    while out and _name_bytes(out) > _MAX_TEMP_BASE_BYTES:
        out = out[:-1]
    return out


def atomic_write_text(path: str | Path, text: str) -> None:
    """Write ``text`` to ``path`` atomically.

    ``Path.write_text`` is not atomic: SIGINT/SIGTERM/disk-full/OOM
    between the implicit ``open(..., "w")`` truncate and ``close()`` flush
    leaves the destination zero-length or partial. The runtime
    ``dump_aggregate_json`` writer hits this same hazard the dashboard
    consumers already dodge, so it routes through the same helper.

    Pattern: write to a sibling temp file in the destination's parent
    directory, fsync, then ``os.replace`` (atomic on POSIX within the
    same filesystem). Same-directory placement is load-bearing —
    guarantees same filesystem so the rename cannot fall back to a
    copy. On any exception between the temp write and the rename,
    the temp is unlinked.

    A symlinked destination is written THROUGH, as ``Path.write_text`` does:
    the link stays a link and the file it names gets the new contents (#279).

    A read-only existing destination is refused with ``PermissionError``, as
    ``Path.write_text`` refuses it, instead of being renamed over (#377). See
    ``_refuse_unwritable_target``.

    By kind of existing target, after the symlink resolve: a regular file is
    replaced by the rename; a read-only one is refused (#377); a directory is
    refused; anything else (``/dev/null``, a FIFO) is opened and written
    straight through with no temp file and no rename (#382), see
    ``_is_passthrough_target``. A unix socket is in that last group and the
    open itself refuses it, as it does for ``Path.write_text``.

    A descriptor alias (``/dev/stdout``, ``/dev/fd/N``, ``/proc/self/fd/N``, or
    a link to one) is decided first, on the path as given, and opened as given
    (#382), see ``_is_descriptor_alias``. What that open does to a file stdout
    was redirected to is the platform's answer, the same one
    ``Path.write_text`` gets: Linux truncates it unless the descriptor was
    opened for append, macOS writes at the descriptor's own offset.
    """
    given = Path(path)
    if _is_descriptor_alias(given):
        _write_through(given, text)
        return
    target = _resolve_symlinked_target(given)
    if _is_passthrough_target(target):
        _write_through(target, text)
        return
    _refuse_unwritable_target(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        fd, tmp_path = _open_temp(target)
        # `os.fdopen` closes `fd` itself if building the text wrapper fails
        # (e.g. an unknown encoding), so no separate close is needed here.
        with os.fdopen(fd, "w", encoding="utf-8") as tmp:
            tmp.write(text)
            tmp.flush()
            os.fsync(tmp.fileno())
        _copy_existing_mode(target, tmp_path)
        os.replace(tmp_path, target)
        tmp_path = None
    finally:
        if tmp_path is not None:
            with contextlib.suppress(FileNotFoundError):
                tmp_path.unlink()


def check_writable(path: str | Path) -> None:
    """Raise the ``OSError`` ``atomic_write_text(path, ...)`` would, without writing (#381).

    ``bench_savings``, ``tune_threshold`` and ``capture_demo`` each write more
    than one output from one run, one after another. When a later one was
    refused (a read-only ``<stem>.md`` since #377, or a directory at that
    path), the run exited 2 with the earlier ones already rewritten, so the
    committed set was left from two different runs. Calling this for every
    output before the first write makes the refusal happen while nothing has
    changed yet.

    It does what the writer does up to the rename: the same symlink resolution
    (#279), the same ``_refuse_unwritable_target`` (#377), the same parent
    ``mkdir`` and the same exclusively-created temp file beside the target,
    which it then removes. So a path passes exactly when the real write would
    get that far. An existing directory is refused too: the writer's final
    ``os.replace`` onto it fails with ``IsADirectoryError``. Port of
    vector-search-at-scale#301 / rag-production-kit#434.

    Like the writer's own check, this is a check at call time, not a lock: a
    ``chmod`` between this call and the write, or a full disk during it, can
    still refuse a later output.

    A device or a FIFO (#382) is written straight through by the writer, with
    no temp file, so the answer for it is the node's own write permission and
    not the parent directory's: ``/dev/null`` passes although ``/dev`` is not
    writable, and nothing is created beside it. The node is never opened, so
    a FIFO with no reader does not block here.

    A unix socket is refused whatever its mode, with the error the writer's
    ``open`` raises for it (``ENXIO`` on Linux, ``EOPNOTSUPP`` on macOS), see
    ``_socket_open_error``. Answering from the write bit alone let a socket
    pass here and then fail the write, after the outputs before it had been
    replaced. The answer comes from ``stat``; the socket is not opened or
    connected to.

    A descriptor alias (``/dev/stdout``, ``/dev/fd/N``, ``/proc/self/fd/N``, or
    a link to one) is checked as given, not resolved, because the writer opens
    it as given. A descriptor that is not open raises the ``stat`` error; one
    that is not writable, or is open on a directory, is refused. Its parent is
    not asked about.

    One case passes here and then fails the write: a terminal device such as
    ``/dev/tty`` in a process with no controlling terminal. ``stat`` and
    ``access`` see a writable character device and only the open reports
    ``ENXIO``; predicting that means opening the device, which this check does
    for no target.
    """
    given = Path(path)
    if _is_descriptor_alias(given):
        st_mode = os.stat(given).st_mode
        if not os.access(given, os.W_OK):
            raise PermissionError(errno.EACCES, os.strerror(errno.EACCES), str(given))
        if stat.S_ISDIR(st_mode):
            raise IsADirectoryError(errno.EISDIR, os.strerror(errno.EISDIR), str(given))
        if stat.S_ISSOCK(st_mode) and _DESCRIPTOR_PATH_REOPENS:
            raise _socket_open_error(given)
        return
    target = _resolve_symlinked_target(given)
    if _is_passthrough_target(target):
        if stat.S_ISSOCK(os.stat(target).st_mode):
            raise _socket_open_error(target)
        if not os.access(target, os.W_OK):
            raise PermissionError(errno.EACCES, os.strerror(errno.EACCES), str(target))
        return
    # Same order as the writer: its read-only refusal runs first, so a
    # directory without the write bit is EACCES from both.
    _refuse_unwritable_target(target)
    if target.is_dir():
        raise IsADirectoryError(errno.EISDIR, os.strerror(errno.EISDIR), str(target))
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_path = _open_temp(target)
    os.close(fd)
    tmp_path.unlink()


def _resolve_symlinked_target(target: Path) -> Path:
    """The file a write to *target* lands in: through a symlink (#279).

    ``os.replace`` renames onto the LINK, not the file it points at, so a
    symlinked destination used to become a regular file while the linked file
    kept its old contents -- where ``Path.write_text``, the call this helper
    replaced, writes through the link. ``_copy_existing_mode`` already followed
    the link (``os.stat``), so the helper copied the linked file's mode onto a
    file that then replaced the link instead. Sibling of
    python-async-llm-pipelines#157.

    Resolving here, before ``_open_temp``, puts the temp file beside the
    RESOLVED file, so the rename stays on one filesystem when the link points
    to another one, and the NAME_MAX cap above is applied to the name actually
    being replaced. A dangling link resolves to the path it names, which the
    write then creates, as ``Path.write_text`` would. A link loop is left as
    is by ``realpath`` and raises ``OSError`` (ELOOP) from the mode copy, again
    as ``Path.write_text`` does. A plain path is returned unchanged, so no
    existing caller sees a different path.
    """
    if not target.is_symlink():
        return target
    return Path(os.path.realpath(target))


_DESCRIPTOR_ALIAS = re.compile(
    r"/dev/fd/\d+"
    r"|/dev/std(?:in|out|err)"
    r"|/proc/(?:self|thread-self|\d+)(?:/task/\d+)?/fd/\d+"
)

# Longest symlink chain followed while looking for a descriptor alias. The
# kernel gives up at 40 on Linux and 32 on macOS, so a longer chain is a loop.
_MAX_LINK_HOPS = 40

# Linux opens ``/proc/self/fd/N`` as a NEW open of whatever the descriptor
# refers to, so a socket behind it is refused like a socket path. macOS and the
# BSDs duplicate descriptor N instead, and a write to a socket descriptor works.
_DESCRIPTOR_PATH_REOPENS = sys.platform.startswith("linux")


def _is_descriptor_alias(path: Path) -> bool:
    """True if *path*, or any link on the way to what it names, is a descriptor alias (#382).

    ``/dev/fd/N``, ``/proc/self/fd/N``, ``/proc/<pid>/fd/N``, ``/dev/stdin``,
    ``/dev/stdout``, ``/dev/stderr``, or a symlink chain that reaches one. The
    operator who names one means the descriptor, so the question is asked of
    the path AS GIVEN: resolving it erases the answer. With stdout redirected
    to a file, Linux resolves ``/dev/stdout`` to that file's real path and
    macOS reports ``/dev/fd/1`` as a regular file, so the writer took the
    temp-plus-rename path. On macOS the temp file went into ``/dev/fd`` and
    ``dump_stats_json("/dev/stdout")`` under ``> file`` failed with ``ENOENT``
    naming ``/dev/fd/.1.<hex>.tmp`` (measured); on Linux the rename replaces
    the redirect's file with a new inode the shell's descriptor is not open
    on. With stdout a pipe, Linux resolves it to a ``pipe:[N]`` name that is
    not a path at all. ``Path.write_text`` opens the name it was given in
    every one of those cases, and so does the writer once this is True.

    Each hop is compared with its directory resolved, so ``/dev/fd/1`` matches
    on Linux, where ``/dev/fd`` is itself a link to ``/proc/self/fd``, and so
    does a path reaching ``/dev/fd`` through a linked directory. Nothing is
    opened. A name that is not a link ends the walk; so does a chain longer
    than the kernel would follow, which is left to raise its own ``ELOOP``
    later. Same rule as rag-production-kit#444.
    """
    current = os.path.abspath(path)
    for _ in range(_MAX_LINK_HOPS):
        head, tail = os.path.split(current)
        resolved_head = os.path.realpath(head)
        if _DESCRIPTOR_ALIAS.fullmatch(current) or _DESCRIPTOR_ALIAS.fullmatch(
            os.path.join(resolved_head, tail)
        ):
            return True
        try:
            link = os.readlink(current)
        except OSError:
            return False
        current = os.path.normpath(os.path.join(resolved_head, link))
    return False


def _socket_open_error(target: Path) -> OSError:
    """The error ``open(target, "w")`` raises when *target* is a unix socket (#382).

    A socket cannot be opened as a file. Linux says ``ENXIO``; macOS and the
    BSDs say ``EOPNOTSUPP``. ``check_writable`` raises this from the ``stat``
    result, so it reports the writer's error without opening anything.
    """
    code = errno.ENXIO if sys.platform.startswith("linux") else errno.EOPNOTSUPP
    return OSError(code, os.strerror(code), str(target))


def _is_passthrough_target(target: Path) -> bool:
    """True if *target* exists and is neither a regular file nor a directory (#382).

    A character device (``/dev/null``), a FIFO, a socket (which the open then
    refuses, as it does for ``Path.write_text``). Temp-file-plus-rename
    is wrong for all of them: a write to ``/dev/null`` failed with ``EPERM`` on
    a temp file in ``/dev`` the operator never named, and a FIFO was renamed
    over, so it became a regular file and the process reading the pipe waited
    forever (measured on 36d1c33). ``Path.write_text``, the call this helper
    replaced, opens such a target and writes into it; atomicity has no meaning
    for a device or a pipe. The symlink fix (#279) and the read-only fix (#377)
    each restored ``write_text`` behaviour for one kind of existing target, and
    this is the kind neither covered.

    Called on the RESOLVED target, so a symlink to ``/dev/null`` counts. A
    missing target is the create case and a link loop raises its ``ELOOP``
    later, as before, so both are ``False`` here. Regular files and directories
    keep every existing refusal. Same rule in each sibling repo that carries
    this helper (llm-eval-harness#461, rag-production-kit#439).
    """
    try:
        st_mode = os.stat(target).st_mode
    except OSError:
        return False
    return not stat.S_ISREG(st_mode) and not stat.S_ISDIR(st_mode)


def _write_through(target: Path, text: str) -> None:
    """Write *text* into the existing device, FIFO or descriptor alias *target* (#382).

    Text mode with the same encoding (and default newline handling) the temp
    file is opened with. No temp file, rename, fsync, chmod or parent
    ``mkdir``; whatever ``OSError`` the open or the write raises propagates to
    the caller's write seam.
    """
    with open(target, "w", encoding="utf-8") as out:
        out.write(text)


def _refuse_unwritable_target(target: Path) -> None:
    """Raise ``PermissionError`` if *target* exists and cannot be written (#377).

    ``os.replace`` swaps the directory ENTRY, so only the directory's write
    bit is checked and the target's own is never consulted: a ``chmod 444``
    output was silently rewritten, contents replaced and mode still 0444.
    ``Path.write_text``, the call this helper replaced, opens the file for
    writing and fails with ``EACCES``. Raising the same error here, before the
    temp file exists, keeps that contract and leaves nothing behind. The
    ``except OSError`` write seams in ``bench_savings`` and ``tune_threshold``
    then turn it into a clean ``::error::`` line and exit 2, as their comments
    already say they do for an unwritable ``--out``, and the library writers
    (``dump_stats_json`` / ``dump_aggregate_json``) raise the ``OSError`` an
    embedding application gets from ``Path.write_text``. It also matches
    ``capture_demo``'s stable-artifact copy, where ``shutil.copy2`` already
    refuses an existing-but-unwritable target with exit 2 (#180). Sibling of
    prompt-regression-suite#316.

    ``os.access`` asks the kernel the same question the open would, so root
    (which ``Path.write_text`` lets through) still writes. The ``os.stat``
    first keeps a missing target -- the create case -- out of the check, and
    lets a link loop raise its own ``ELOOP`` rather than a misleading
    ``EACCES``. Like ``Path.write_text``, this is a check at open time, not a
    lock: a ``chmod`` racing the write is not covered.
    """
    try:
        os.stat(target)
    except FileNotFoundError:
        return
    if not os.access(target, os.W_OK):
        raise PermissionError(errno.EACCES, os.strerror(errno.EACCES), str(target))


# File mode (#243, portfolio-ops#81). This helper used to create its temp file
# with ``tempfile.NamedTemporaryFile``, which always creates 0600 -- it is built
# for private scratch files -- and ``os.replace`` carries the temp's mode onto
# the target. So every new artifact was owner-only regardless of the umask, and
# overwriting an existing 0644 file demoted it to 0600, where the
# ``Path.write_text`` this helper replaced did neither. The temp is now created
# with ``0o666`` so the KERNEL applies the umask (reading the umask in Python
# needs ``os.umask(0)``, which briefly changes it for every thread), and an
# existing target's mode is copied onto the temp before the rename.
_TEMP_ATTEMPTS = 100


def _open_temp(target: Path) -> tuple[int, Path]:
    """Create ``.<base>.<random>.tmp`` beside *target*; return ``(fd, path)``.

    ``O_EXCL`` makes the create fail rather than reuse a name that already
    exists, which is the guarantee ``NamedTemporaryFile`` gave; the random part
    is 8 characters, the same length it used, so the NAME_MAX budget above is
    unchanged.
    """
    prefix = f".{_cap_base_for_temp(target.name)}."
    for _ in range(_TEMP_ATTEMPTS):
        candidate = target.parent / f"{prefix}{secrets.token_hex(4)}.tmp"
        try:
            fd = os.open(candidate, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666)
        except FileExistsError:
            continue
        return fd, candidate
    raise FileExistsError(f"could not create a unique temp file beside {target}")


def _copy_existing_mode(target: Path, tmp_path: Path) -> None:
    """Give *tmp_path* the permission bits *target* has now, if it exists.

    ``Path.write_text`` truncates in place, so an existing file keeps its mode;
    the rename replaces the inode, so the mode has to be carried over. A
    missing target is the new-file case and keeps the umask-derived mode.
    """
    try:
        mode = stat.S_IMODE(os.stat(target).st_mode)
    except FileNotFoundError:
        return
    os.chmod(tmp_path, mode)


class _DiscardingStream(io.TextIOBase):
    """A text stream that accepts every write and keeps none of it."""

    def writable(self) -> bool:
        return True

    def write(self, s: str) -> int:
        return len(s)


@contextlib.contextmanager
def standing_in_for_a_missing_stderr() -> Iterator[None]:
    """Give the block a stderr to write to when the process has none (#398).

    Python sets ``sys.stderr`` to ``None`` when descriptor 2 is closed at
    start-up (``2>&-``, some cron wrappers and daemons). ``print(...,
    file=None)`` then writes to ``sys.stdout``, and ``argparse`` prints its
    usage errors the same way. Measured here: ``scripts/bench_savings.py --n 0
    2>&-`` put its ``::error::`` line on stdout, and a mistyped flag put the
    usage text there, in all three scripts. Handled around the whole of an
    entry point's ``main``, so a stderr write added later is covered without
    anyone remembering to guard it.

    Two things are put in place for the block, and both are undone when it
    ends, so a program that calls ``main([...])`` in process finds
    ``sys.stderr`` and descriptor 2 as it left them:

    - ``sys.stderr``, when it is ``None``, is a stream that discards what it
      is given. With no stderr there is nowhere to deliver a diagnostic;
      stdout, the files written and the exit code are what they are under
      ``2>/dev/null``.
    - Descriptor 2, when it is closed, is opened on the null device. The
      operating system hands out the lowest free number, so the next file
      opened was given descriptor 2: measured for the temp file
      ``atomic_write_text`` creates behind every artifact of both scripts, and
      for ``capture_demo``'s ``streamlit.log``. Anything writing to descriptor
      2 by number (C code, ``faulthandler``, a child process that inherits it)
      would have written into that file. If the null device cannot be opened
      the block runs without it.

    A stderr that exists is left alone, whatever it is. So is a descriptor 2
    that is open, even when ``sys.stderr`` is ``None``. The scripts use it as a
    ``with`` block inside ``main`` rather than as a decorator, so that ``main``
    stays a function defined in its own module.
    """
    occupied = _occupy_closed_descriptor_2()
    replaced = sys.stderr is None
    if replaced:
        sys.stderr = _DiscardingStream()
    try:
        yield
    finally:
        if replaced:
            sys.stderr = None
        if occupied is not None:
            _release_descriptor_2(occupied)


_STDERR_FD = 2


def _occupy_closed_descriptor_2() -> tuple[int, int] | None:
    """Open the null device on descriptor 2 if it is closed.

    Returns the ``(st_dev, st_ino)`` of what was opened, or ``None`` if
    descriptor 2 was already open or the null device could not be put there.
    """
    try:
        os.fstat(_STDERR_FD)
    except OSError as e:
        if e.errno != errno.EBADF:
            return None
    else:
        return None
    try:
        fd = os.open(os.devnull, os.O_WRONLY)
    except OSError:
        return None
    try:
        if fd != _STDERR_FD:
            # Descriptor 0 or 1 was closed as well and ``os.open`` returned that
            # one; ``dup2`` leaves the copy inheritable, as a stderr is.
            try:
                os.dup2(fd, _STDERR_FD)
            finally:
                os.close(fd)
        else:
            os.set_inheritable(_STDERR_FD, True)
        st = os.fstat(_STDERR_FD)
    except OSError:
        return None
    return (st.st_dev, st.st_ino)


def _release_descriptor_2(occupied: tuple[int, int]) -> None:
    """Close descriptor 2 again if it is still what ``_occupy_closed_descriptor_2`` opened.

    The block may have pointed descriptor 2 somewhere else in the meantime;
    that descriptor is not this function's to close.
    """
    try:
        st = os.fstat(_STDERR_FD)
    except OSError:
        return
    if (st.st_dev, st.st_ino) == occupied:
        with contextlib.suppress(OSError):
            os.close(_STDERR_FD)
