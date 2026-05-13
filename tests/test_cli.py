import ast
import subprocess
import sys
from pathlib import Path

import pytest

from clawde.cli import (
    DEFAULT_EXCLUDE,
    get_insertion_index,
    load_excludes,
    process_file,
    transform_source,
)

# ---------- get_insertion_index ----------


def test_get_insertion_index_skips_shebang_docstring_and_future() -> None:
    source = [
        "#!/usr/bin/env python3\n",
        '"""Docstring"""\n',
        "from __future__ import annotations\n",
        "\n",
        "import os\n",
    ]
    assert get_insertion_index(source) == 4


def test_get_insertion_index_empty_file() -> None:
    assert get_insertion_index([]) == 0


def test_get_insertion_index_only_comments() -> None:
    source = ["# a comment\n", "# another\n"]
    assert get_insertion_index(source) == 2


def test_get_insertion_index_multiline_docstring() -> None:
    source = [
        '"""\n',
        "A multiline\n",
        "docstring.\n",
        '"""\n',
        "import os\n",
    ]
    assert get_insertion_index(source) == 4


def test_get_insertion_index_docstring_opens_with_text() -> None:
    """Opening line has text after the quotes; close is on a later line."""
    source = [
        '"""Some text\n',
        "spanning lines.\n",
        '"""\n',
        "import os\n",
    ]
    assert get_insertion_index(source) == 3


# ---------- transform_source: moves ----------


def test_moves_inline_imports_in_function() -> None:
    source = """#!/usr/bin/env python3
\"\"\"Test module\"\"\"

def my_function():
    import os
    from pathlib import Path
    return os.path.exists('/')
"""
    new_source, records = transform_source(source, "test.py")

    assert len(records) == 2
    assert all(r.status == "Move" for r in records)

    before, after = new_source.split("def my_function()")
    assert "import os" in before
    assert "from pathlib import Path" in before
    assert "pass" in after


def test_moves_inline_imports_in_async_function() -> None:
    source = """async def fetch():
    import json
    return json
"""
    new_source, records = transform_source(source, "test.py")

    assert len(records) == 1
    assert records[0].status == "Move"

    before, after = new_source.split("async def fetch()")
    assert "import json" in before
    assert "pass" in after


def test_moves_inline_import_in_nested_function() -> None:
    source = """def outer():
    def inner():
        import os
        return os
    return inner
"""
    _, records = transform_source(source, "test.py")

    assert len(records) == 1
    assert records[0].status == "Move"


def test_moves_multiline_import() -> None:
    source = """def f():
    from pathlib import (
        Path,
        PurePath,
    )
    return Path
"""
    new_source, records = transform_source(source, "test.py")

    assert len(records) == 1
    assert records[0].status == "Move"

    before, after = new_source.split("def f()")
    assert "from pathlib import" in before
    assert "Path" in before
    assert "PurePath" in before
    assert "import" not in after.split("return Path")[0] or "pass" in after


def test_imports_inserted_below_future_imports() -> None:
    source = """from __future__ import annotations

def f():
    import os
    return os
"""
    new_source, _ = transform_source(source, "test.py")

    future_idx = new_source.index("from __future__ import annotations")
    moved_idx = new_source.index("import os")
    func_idx = new_source.index("def f()")
    assert future_idx < moved_idx < func_idx


# ---------- transform_source: skips ----------


def test_skips_imports_in_try_except() -> None:
    source = """def my_function():
    try:
        import optional_lib
    except ImportError:
        optional_lib = None
"""
    new_source, records = transform_source(source, "test.py")

    assert len(records) == 1
    assert records[0].status == "Skipped"
    assert records[0].reason == "Inside try/except block"
    assert new_source == source


def test_skips_imports_in_type_checking_block() -> None:
    source = """from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from mymodule import MyType

def my_function():
    if TYPE_CHECKING:
        import another_type
"""
    new_source, records = transform_source(source, "test.py")

    assert len(records) == 1
    assert records[0].status == "Skipped"
    assert records[0].reason == "Inside TYPE_CHECKING block"
    assert "import another_type" in new_source.split("def my_function()")[1]


def test_skips_imports_with_noqa() -> None:
    source = """def my_function():
    import os  # noqa
    return os.getcwd()
"""
    new_source, records = transform_source(source, "test.py")

    assert len(records) == 1
    assert records[0].status == "Skipped"
    assert records[0].reason == "Marked with # noqa"
    assert "import os  # noqa" in new_source


def test_skips_imports_with_noqa_rulecode() -> None:
    """# noqa: PLC0415 should be respected too."""
    source = """def my_function():
    import os  # noqa: PLC0415
    return os
"""
    _, records = transform_source(source, "test.py")

    assert len(records) == 1
    assert records[0].status == "Skipped"
    assert records[0].reason == "Marked with # noqa"


def test_skips_imports_in_typing_extensions_type_checking() -> None:
    """typing_extensions.TYPE_CHECKING (attribute access) should also be detected."""
    source = """import typing_extensions

def my_function():
    if typing_extensions.TYPE_CHECKING:
        import another_type
"""
    _, records = transform_source(source, "test.py")

    assert len(records) == 1
    assert records[0].status == "Skipped"
    assert records[0].reason == "Inside TYPE_CHECKING block"


# ---------- transform_source: no-ops & errors ----------


def test_top_level_imports_are_not_reported() -> None:
    source = """import os
from pathlib import Path

def my_function():
    return os.getcwd()
"""
    new_source, records = transform_source(source, "test.py")
    assert records == []
    assert new_source == source


def test_empty_source_is_a_noop() -> None:
    new_source, records = transform_source("", "test.py")
    assert records == []
    assert new_source == ""


def test_syntax_error_is_reported() -> None:
    source = "def broken(:\n    pass\n"
    new_source, records = transform_source(source, "broken.py")

    assert len(records) == 1
    assert records[0].status == "Error"
    assert records[0].reason == "Syntax Error"
    assert new_source == source


# ---------- process_file ----------


def _write(path: Path, content: str) -> Path:
    path.write_text(content, encoding="utf-8")
    return path


def test_process_file_dry_run_does_not_modify(tmp_path: Path) -> None:
    source = "def f():\n    import os\n    return os.getcwd()\n"
    target = _write(tmp_path / "sample.py", source)

    records = process_file(target, dry_run=True)

    assert len(records) == 1
    assert records[0].status == "Move"
    assert target.read_text(encoding="utf-8") == source


def test_process_file_write_modifies(tmp_path: Path) -> None:
    source = "def f():\n    import os\n    return os.getcwd()\n"
    target = _write(tmp_path / "sample.py", source)

    process_file(target, dry_run=False)

    new_content = target.read_text(encoding="utf-8")
    assert new_content != source
    assert "import os" in new_content.split("def f()")[0]


def test_process_file_no_inline_imports_is_a_noop(tmp_path: Path) -> None:
    source = "import os\n\ndef f():\n    return os.getcwd()\n"
    target = _write(tmp_path / "sample.py", source)

    records = process_file(target, dry_run=False)

    assert records == []
    assert target.read_text(encoding="utf-8") == source


def test_process_file_handles_non_utf8(tmp_path: Path) -> None:
    target = tmp_path / "bad.py"
    target.write_bytes(b"\xff\xfe\x00not valid utf-8")

    assert process_file(target, dry_run=True) == []


@pytest.mark.parametrize(
    "source",
    [
        "def f(): pass\n",
        "x = 1\n",
        "class C:\n    x = 1\n",
    ],
)
def test_process_file_idempotent_when_nothing_to_move(
    tmp_path: Path, source: str
) -> None:
    target = _write(tmp_path / "sample.py", source)
    process_file(target, dry_run=False)
    assert target.read_text(encoding="utf-8") == source


# ---------- additional gap coverage ----------


def test_class_body_imports_are_not_touched() -> None:
    """Imports inside a class body (but not inside a method) are left alone."""
    source = """class C:
    import os
    x = os.getcwd()
"""
    new_source, records = transform_source(source, "test.py")
    assert records == []
    assert new_source == source


def test_else_branch_of_type_checking_is_not_skipped() -> None:
    """Imports in the else of ``if TYPE_CHECKING:`` are runtime code and should move."""
    source = """from typing import TYPE_CHECKING

def f():
    if TYPE_CHECKING:
        import only_for_types
    else:
        import real_runtime
    return real_runtime
"""
    _, records = transform_source(source, "test.py")

    type_only = next(r for r in records if "only_for_types" in r.content)
    runtime = next(r for r in records if "real_runtime" in r.content)

    assert type_only.status == "Skipped"
    assert type_only.reason == "Inside TYPE_CHECKING block"
    assert runtime.status == "Move"


def test_multiple_imports_on_one_line() -> None:
    """``import os, sys`` is a single statement and should move as one."""
    source = """def f():
    import os, sys
    return os, sys
"""
    new_source, records = transform_source(source, "test.py")

    assert len(records) == 1
    assert records[0].status == "Move"

    before, after = new_source.split("def f()")
    assert "import os, sys" in before
    assert "pass" in after


def test_conditional_non_type_checking_imports_are_moved() -> None:
    """``if sys.platform == 'win32': import winreg`` is runtime — should move."""
    source = """import sys

def f():
    if sys.platform == "win32":
        import winreg
    return None
"""
    _, records = transform_source(source, "test.py")
    assert len(records) == 1
    assert records[0].status == "Move"


def test_rewritten_source_is_valid_python() -> None:
    """Round-trip: anything we produce must still parse."""
    source = """def f():
    import os
    from pathlib import Path
    if True:
        from json import dumps
    return os, Path, dumps
"""
    new_source, _ = transform_source(source, "test.py")
    # Will raise SyntaxError if we broke the file.
    ast.parse(new_source)


# ---------- CLI smoke test ----------


def test_cli_dry_run_does_not_modify(tmp_path: Path) -> None:
    source = "def f():\n    import os\n    return os.getcwd()\n"
    target = _write(tmp_path / "sample.py", source)

    result = subprocess.run(
        [sys.executable, "-m", "clawde.cli", str(target)],
        capture_output=True,
        text=True,
        check=True,
    )

    assert "dry-run" in result.stdout.lower() or "To Move" in result.stdout
    assert target.read_text(encoding="utf-8") == source


def test_cli_write_modifies(tmp_path: Path) -> None:
    source = "def f():\n    import os\n    return os.getcwd()\n"
    target = _write(tmp_path / "sample.py", source)

    subprocess.run(
        [sys.executable, "-m", "clawde.cli", "--write", str(target)],
        capture_output=True,
        text=True,
        check=True,
    )

    new_content = target.read_text(encoding="utf-8")
    assert new_content != source
    assert "import os" in new_content.split("def f()")[0]


# ---------- load_excludes / pyproject.toml ----------


def test_load_excludes_no_pyproject_returns_default(tmp_path: Path) -> None:
    assert load_excludes(tmp_path) == DEFAULT_EXCLUDE


def test_load_excludes_pyproject_without_section_returns_default(
    tmp_path: Path,
) -> None:
    (tmp_path / "pyproject.toml").write_text(
        "[tool.other]\nkey = 1\n", encoding="utf-8"
    )
    assert load_excludes(tmp_path) == DEFAULT_EXCLUDE


def test_load_excludes_section_without_exclude_returns_default(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text("[tool.clawde]\n", encoding="utf-8")
    assert load_excludes(tmp_path) == DEFAULT_EXCLUDE


def test_load_excludes_replaces_default(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[tool.clawde]\nexclude = ["build", "dist", ".tox"]\n',
        encoding="utf-8",
    )
    assert load_excludes(tmp_path) == frozenset({"build", "dist", ".tox"})


def test_load_excludes_empty_list_disables_named_skips(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(
        "[tool.clawde]\nexclude = []\n", encoding="utf-8"
    )
    assert load_excludes(tmp_path) == frozenset()


def test_load_excludes_walks_up_to_find_pyproject(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[tool.clawde]\nexclude = ["build"]\n', encoding="utf-8"
    )
    nested = tmp_path / "a" / "b" / "c"
    nested.mkdir(parents=True)
    assert load_excludes(nested) == frozenset({"build"})


def test_load_excludes_invalid_type_falls_back_to_default(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[tool.clawde]\nexclude = "build"\n', encoding="utf-8"
    )
    assert load_excludes(tmp_path) == DEFAULT_EXCLUDE


def test_load_excludes_malformed_toml_falls_back_to_default(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text("not valid = = =\n", encoding="utf-8")
    assert load_excludes(tmp_path) == DEFAULT_EXCLUDE


def test_cli_honours_pyproject_exclude_override(tmp_path: Path) -> None:
    """A pyproject.toml exclude list should fully replace the default."""
    (tmp_path / "pyproject.toml").write_text(
        '[tool.clawde]\nexclude = ["build"]\n', encoding="utf-8"
    )

    source = "def f():\n    import os\n    return os\n"
    # ``venv`` is in the default but NOT in our custom list, so it should be scanned.
    venv_dir = tmp_path / "venv"
    venv_dir.mkdir()
    venv_file = _write(venv_dir / "in_venv.py", source)

    # ``build`` IS in our custom list, so it should be skipped.
    build_dir = tmp_path / "build"
    build_dir.mkdir()
    build_file = _write(build_dir / "in_build.py", source)

    subprocess.run(
        [sys.executable, "-m", "clawde.cli", "--write", "."],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=True,
    )

    assert "import os" in venv_file.read_text(encoding="utf-8").split("def f()")[0]
    assert build_file.read_text(encoding="utf-8") == source


def test_cli_hidden_dirs_still_skipped_even_with_empty_exclude(tmp_path: Path) -> None:
    """The dot-prefix rule is unconditional; ``exclude = []`` does not re-enable it."""
    (tmp_path / "pyproject.toml").write_text(
        "[tool.clawde]\nexclude = []\n", encoding="utf-8"
    )

    source = "def f():\n    import os\n    return os\n"
    hidden_dir = tmp_path / ".secret"
    hidden_dir.mkdir()
    hidden_file = _write(hidden_dir / "in_hidden.py", source)

    subprocess.run(
        [sys.executable, "-m", "clawde.cli", "--write", "."],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=True,
    )

    assert hidden_file.read_text(encoding="utf-8") == source


def test_cli_skips_hidden_and_excluded_dirs(tmp_path: Path) -> None:
    """``.git``, ``venv``, ``node_modules`` and other dotted dirs are not scanned."""
    hidden_source = "def f():\n    import os\n    return os\n"
    for sub in [".git", "venv", "node_modules", ".hidden"]:
        d = tmp_path / sub
        d.mkdir()
        (d / "skipme.py").write_text(hidden_source, encoding="utf-8")

    visible = _write(tmp_path / "visible.py", hidden_source)

    subprocess.run(
        [sys.executable, "-m", "clawde.cli", "--write", str(tmp_path)],
        capture_output=True,
        text=True,
        check=True,
    )

    # Visible file rewritten, excluded files untouched.
    assert "import os" in visible.read_text(encoding="utf-8").split("def f()")[0]
    for sub in [".git", "venv", "node_modules", ".hidden"]:
        assert (tmp_path / sub / "skipme.py").read_text(
            encoding="utf-8"
        ) == hidden_source
