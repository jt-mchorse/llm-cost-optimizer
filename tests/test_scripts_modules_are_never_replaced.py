"""A `scripts.*` module is imported once and never replaced (#384).

`capture_demo._import_bench_main()` used to delete `scripts.bench_savings`
from `sys.modules` and import it again on every call. After the first call
there were two module objects for one file: a test file that had run
`from scripts.bench_savings import main` at collection held the old one, and
`import scripts.bench_savings` handed out the new one. A `monkeypatch.setattr`
on the module then patched a copy that the `main` under test never read.

That is how `test_a_non_utf8_out_stem_is_shown_escaped_in_the_report` failed
whenever a `capture_demo` test ran before it: its patches of
`atomic_write_text` and `check_writable` landed on the fresh copy, the old
`main` ran the real pre-flight, and APFS refused the file name (exit 2). In
the default alphabetical order that file runs before any `capture_demo` test,
which is the only reason the suite was green.

`tests/test_scripts_single_module_identity.py` (#201) pins that a script is
imported under one *name*. This file pins the other half: under that one name
there is one *object* for the whole session.
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

# Held from collection time on purpose: these are the references a later
# re-import used to strand.
import scripts.bench_savings as bench_at_collection  # noqa: E402
from scripts import capture_demo as capture_demo_at_collection  # noqa: E402
from scripts.bench_savings import main as bench_main_at_collection  # noqa: E402
from tests.test_capture_demo_smoke import _load_capture_module  # noqa: E402


def test_capture_demo_runs_the_bench_module_everyone_else_imported() -> None:
    """The mechanism itself, with no dependence on which test ran first: this
    test performs the capture_demo import and then compares objects."""
    returned = capture_demo_at_collection._import_bench_main()

    import scripts.bench_savings as bench_now

    assert bench_now is bench_at_collection
    assert sys.modules["scripts.bench_savings"] is bench_at_collection
    assert returned is bench_main_at_collection
    # What a patch on the module relies on: `main` reads its globals from the
    # module that `import scripts.bench_savings` returns.
    assert bench_main_at_collection.__globals__ is vars(bench_now)


def test_a_patch_on_the_bench_module_reaches_the_capture_pipeline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reverse direction: patch first, then let capture_demo fetch the
    bench. A fresh copy would run the real `main` and return 0."""
    seen: list[list[str]] = []

    def fake_main(argv: list[str]) -> int:
        seen.append(argv)
        return 7

    monkeypatch.setattr(bench_at_collection, "main", fake_main)
    stem = tmp_path / "savings"
    rc, _stdout = capture_demo_at_collection._run_bench_into(stem)
    assert rc == 7
    assert seen == [["--dry", "--out", str(stem)]]


def test_the_shared_test_loader_returns_the_module_already_imported() -> None:
    """`_load_capture_module` used to pop `scripts.capture_demo` first, so the
    files using it and the files holding `from scripts import capture_demo`
    worked on different objects."""
    assert _load_capture_module() is capture_demo_at_collection
    assert sys.modules["scripts.capture_demo"] is capture_demo_at_collection


# --- no file removes or reloads a module -------------------------------------


def _is_sys_modules(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Attribute)
        and node.attr == "modules"
        and isinstance(node.value, ast.Name)
        and node.value.id == "sys"
    )


def _module_replacements(source: str) -> list[tuple[int, str]]:
    """`(line, shape)` for every statement that drops or re-executes a module.

    Shapes: `del sys.modules[...]`; `sys.modules.pop/popitem/clear(...)`;
    `<anything>.delitem(sys.modules, ...)` (pytest's monkeypatch);
    `importlib.reload(...)` or a bare `reload(...)`.

    Putting a module *in* (`monkeypatch.setitem(sys.modules, "matplotlib",
    fake)`) is not flagged: it adds a name for one test and is undone, and no
    earlier importer is left holding a different object for that name.
    """
    found: list[tuple[int, str]] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Delete):
            for target in node.targets:
                if isinstance(target, ast.Subscript) and _is_sys_modules(target.value):
                    found.append((node.lineno, "del sys.modules[...]"))
        elif isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Attribute):
                if func.attr in {"pop", "popitem", "clear"} and _is_sys_modules(func.value):
                    found.append((node.lineno, f"sys.modules.{func.attr}(...)"))
                elif func.attr == "delitem" and node.args and _is_sys_modules(node.args[0]):
                    found.append((node.lineno, "delitem(sys.modules, ...)"))
                elif func.attr == "reload":
                    found.append((node.lineno, "reload(...)"))
            elif isinstance(func, ast.Name) and func.id == "reload":
                found.append((node.lineno, "reload(...)"))
    return found


@pytest.mark.parametrize(
    ("source", "shape"),
    [
        ('import sys\ndel sys.modules["scripts.bench_savings"]\n', "del sys.modules[...]"),
        ('import sys\nsys.modules.pop("scripts.capture_demo", None)\n', "sys.modules.pop(...)"),
        ("import sys\nsys.modules.clear()\n", "sys.modules.clear(...)"),
        ('def f(mp):\n    mp.delitem(sys.modules, "scripts._io")\n', "delitem(sys.modules, ...)"),
        ("import importlib\nimportlib.reload(mod)\n", "reload(...)"),
        ("from importlib import reload\nreload(mod)\n", "reload(...)"),
    ],
)
def test_the_scanner_sees_each_way_of_replacing_a_module(source: str, shape: str) -> None:
    assert [found for _line, found in _module_replacements(source)] == [shape]


@pytest.mark.parametrize(
    "source",
    [
        'def f(mp, fake):\n    mp.setitem(sys.modules, "matplotlib", fake)\n',
        'import sys\nloaded = "scripts.bench_savings" in sys.modules\n',
        "cache = {}\ncache.pop('k', None)\ndel cache['j']\n",
    ],
)
def test_the_scanner_leaves_reads_and_additions_alone(source: str) -> None:
    assert _module_replacements(source) == []


def test_nothing_in_scripts_or_tests_removes_or_reloads_a_module() -> None:
    files = sorted((_REPO_ROOT / "scripts").glob("*.py")) + sorted(
        (_REPO_ROOT / "tests").rglob("*.py")
    )
    # Anti-vacuity: the files that used to do it, or worked around it, are in the walk.
    names = {p.name for p in files}
    assert {"capture_demo.py", "test_capture_demo_smoke.py", "conftest.py"} <= names
    offenders = [
        f"{path.relative_to(_REPO_ROOT)}:{line}: {shape}"
        for path in files
        for line, shape in _module_replacements(path.read_text(encoding="utf-8"))
    ]
    assert offenders == []
