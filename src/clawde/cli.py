"""
Move inline imports from inside function bodies to the top of a Python file.

The ``clawde`` command walks one or more directories, parses each ``.py``
file with the standard ``ast`` module, and flags imports that appear inside
function bodies. With ``--write``, it rewrites each file so those imports
live at the top, just below any ``from __future__`` imports.

Imports inside ``try/except`` blocks, inside ``if TYPE_CHECKING:`` blocks,
or marked with ``# noqa`` are deliberately left alone — those forms encode
intentional optional-dependency or type-only behaviour that would break if
hoisted.

The work is split in two: an AST visitor decides *what* to move and *why*,
while the rewriter operates on the original source *text*. Editing text
rather than re-emitting from the AST preserves the file's exact
formatting, comments, and whitespace — which matters when the goal is a
clean reviewable diff against an existing codebase.
"""

from __future__ import annotations

import argparse
import ast
import warnings
from collections import defaultdict
from pathlib import Path
from typing import NamedTuple

import tomllib
from rich.console import Console
from rich.progress import (
    BarColumn,
    Progress,
    SpinnerColumn,
    TaskProgressColumn,
    TextColumn,
)
from rich.table import Table

warnings.filterwarnings("ignore")

console = Console()

DEFAULT_EXCLUDE: frozenset[str] = frozenset(
    {
        "node_modules",
        "venv",
        "build",
        "dist",
        "__pycache__",
        "site-packages",
        "htmlcov",
    }
)


def load_excludes(start: Path | None = None) -> frozenset[str]:
    """
    Return the set of directory names that should be skipped during traversal.

    Walks up from ``start`` (or the current working directory) looking for the
    nearest ``pyproject.toml`` with a ``[tool.clawde]`` table. If that table
    sets ``exclude``, its value replaces the default list — the user is in
    full control, including the ability to opt out entirely with ``exclude = []``.
    Hidden directories (any segment beginning with ``.``) are skipped
    unconditionally, regardless of configuration.

    The first ``pyproject.toml`` found wins; configurations across nested
    projects are not merged. A malformed file or a non-list ``exclude`` value
    falls back silently to the defaults so that a single typo cannot mask an
    entire scan, but the wrong type is reported on the console so the user
    knows their setting was ignored.
    """
    cursor = (start or Path.cwd()).resolve()
    for directory in (cursor, *cursor.parents):
        candidate = directory / "pyproject.toml"
        if not candidate.is_file():
            continue
        try:
            with candidate.open("rb") as f:
                data = tomllib.load(f)
        except (OSError, tomllib.TOMLDecodeError):
            return DEFAULT_EXCLUDE
        section = data.get("tool", {}).get("clawde", {})
        if "exclude" in section:
            raw = section["exclude"]
            if not isinstance(raw, list) or not all(isinstance(x, str) for x in raw):
                console.print(
                    "[red]tool.clawde.exclude must be a list of strings; "
                    "falling back to defaults.[/red]"
                )
                return DEFAULT_EXCLUDE
            return frozenset(raw)
        return DEFAULT_EXCLUDE
    return DEFAULT_EXCLUDE


class ImportRecord(NamedTuple):
    """
    One classification result for an import statement encountered in a file.

    Each record captures where the statement lives, its textual content as it
    appears on disk, and the verdict — ``Move``, ``Skipped`` or ``Error`` —
    together with a short human-readable reason suitable for the analysis
    table. The original AST node is kept around so the rewriter can use
    ``ast.get_source_segment`` and the precise column offset when relocating
    the import.
    """

    filepath: str
    lineno: int
    content: str
    status: str
    reason: str
    node: ast.AST | None = None


def get_insertion_index(source_lines: list[str]) -> int:
    """
    Return the line index at which hoisted imports should be inserted.

    Imports moved out of function bodies need to land at the top of the
    module but *below* the conventional preamble: shebang, encoding comment,
    module docstring, and any ``from __future__`` imports — placing an import
    above ``from __future__`` is a syntax error.

    The scan is textual rather than AST-driven. The AST nodes for the
    imports being inserted come from the *original* parse, while this
    function operates on the source we are about to mutate; matching them
    line-by-line keeps the two in sync without a re-parse.

    Multi-line docstrings are tracked by waiting for the closing triple-quote
    on a later line, which covers the canonical preamble form. Pathological
    cases such as escaped quotes inside the docstring are not handled — they
    would be unusual at the top of a real module.
    """
    insert_idx = 0
    in_docstring = False
    docstring_quote = ""

    for i, line in enumerate(source_lines):
        stripped = line.strip()

        if in_docstring:
            insert_idx = i + 1
            if docstring_quote in stripped:
                in_docstring = False
                docstring_quote = ""
            continue

        if not stripped:
            insert_idx = i + 1
            continue

        if stripped.startswith("#"):
            insert_idx = i + 1
            continue

        if stripped.startswith(('"""', "'''")):
            quote = '"""' if stripped.startswith('"""') else "'''"
            insert_idx = i + 1
            # Single-line docstring: opens and closes on the same line —
            # i.e. the triple-quote appears at least twice and the line
            # ends with it.
            if stripped.count(quote) >= 2 and stripped.endswith(quote):  # noqa: PLR2004
                continue
            in_docstring = True
            docstring_quote = quote
            continue

        if stripped.startswith("from __future__"):
            insert_idx = i + 1
            continue

        break

    return insert_idx


class ImportVisitor(ast.NodeVisitor):
    """
    Classify every import that appears inside a function body.

    The visitor walks a parsed module and produces one ``ImportRecord`` per
    import found inside a function. Records carry the verdict — ``Move`` if
    the import should be lifted, ``Skipped`` (with a reason) otherwise — and
    the rewriter consumes ``imports_to_move`` to perform the actual
    relocation.

    Three pieces of context determine the verdict: whether we are currently
    inside a function, inside a ``try`` block, or inside an
    ``if TYPE_CHECKING:`` branch. Each is tracked with a boolean flag that
    is pushed before recursing and restored on the way out — the usual
    ``ast.NodeVisitor`` save/restore pattern.
    """

    def __init__(self, source_lines: list[str], filepath: str) -> None:
        """Initialise visitor state and capture the original source lines."""
        self.source_lines = source_lines
        self.filepath = filepath
        self.records: list[ImportRecord] = []
        self.imports_to_move: list[ast.AST] = []

        self.in_function = False
        self.in_try = False
        self.in_type_checking = False

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        """Mark descendants as living inside a function body."""
        old_in_func = self.in_function
        self.in_function = True
        self.generic_visit(node)
        self.in_function = old_in_func

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        """Treat ``async def`` bodies the same as regular function bodies."""
        old_in_func = self.in_function
        self.in_function = True
        self.generic_visit(node)
        self.in_function = old_in_func

    def visit_Try(self, node: ast.Try) -> None:
        """Mark descendants as living inside a ``try`` block."""
        old_in_try = self.in_try
        self.in_try = True
        self.generic_visit(node)
        self.in_try = old_in_try

    def visit_If(self, node: ast.If) -> None:
        """
        Track ``if TYPE_CHECKING:`` while visiting an if-statement.

        Recognises both ``TYPE_CHECKING`` (the bare name, as imported from
        ``typing``) and ``something.TYPE_CHECKING`` (the attribute form used
        with ``typing_extensions`` and similar). The flag is set only while
        visiting the if-body — the ``else`` branch is ordinary runtime code,
        so an import there is a real inline import that should move, not a
        type-only guard.
        """
        is_tc = (
            isinstance(node.test, ast.Name) and node.test.id == "TYPE_CHECKING"
        ) or (
            isinstance(node.test, ast.Attribute) and node.test.attr == "TYPE_CHECKING"
        )

        if is_tc:
            # Only the true-branch counts as "inside TYPE_CHECKING"; the else
            # branch is regular runtime code.
            old_tc = self.in_type_checking
            self.in_type_checking = True
            for stmt in node.body:
                self.visit(stmt)
            self.in_type_checking = old_tc
            for stmt in node.orelse:
                self.visit(stmt)
        else:
            self.generic_visit(node)

    def visit_Import(self, node: ast.Import) -> None:
        """Classify a plain ``import X`` statement."""
        self._check_import(node)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        """Classify a ``from X import Y`` statement."""
        self._check_import(node)

    def _check_import(self, node: ast.AST) -> None:
        """
        Record the verdict for a single import statement.

        Inline detection deliberately fires only when we are inside a function
        body — class-level or module-level imports are out of scope. Once that
        is established, the decision tree is: ``try`` block → Skipped
        (optional-dependency idiom), ``TYPE_CHECKING`` → Skipped (type-only
        guard), trailing ``# noqa`` → Skipped (explicit opt-out), otherwise
        Move.

        The import text is reconstructed from the *original* source lines so
        the recorded ``content`` matches what a user would see in their
        editor, comments on the same line included.
        """
        if not self.in_function:
            return

        if node.lineno > len(self.source_lines):
            return
        node_lines = self.source_lines[node.lineno - 1 : node.end_lineno]
        node_text = "".join(node_lines).strip()

        if self.in_try:
            self.records.append(
                ImportRecord(
                    self.filepath,
                    node.lineno,
                    node_text,
                    "Skipped",
                    "Inside try/except block",
                    node,
                )
            )
            return

        if self.in_type_checking:
            self.records.append(
                ImportRecord(
                    self.filepath,
                    node.lineno,
                    node_text,
                    "Skipped",
                    "Inside TYPE_CHECKING block",
                    node,
                )
            )
            return

        if "# noqa" in node_text:
            self.records.append(
                ImportRecord(
                    self.filepath,
                    node.lineno,
                    node_text,
                    "Skipped",
                    "Marked with # noqa",
                    node,
                )
            )
            return

        self.records.append(
            ImportRecord(
                self.filepath,
                node.lineno,
                node_text,
                "Move",
                "Inline import candidate",
                node,
            )
        )
        self.imports_to_move.append(node)


def transform_source(source: str, filepath: str) -> tuple[str, list[ImportRecord]]:  # noqa: C901, PLR0912
    """
    Parse ``source`` and return it with inline imports lifted to the top.

    The implementation is two-phase. The AST visitor identifies what to
    move; the rewriter then edits the original source *text* in reverse
    line order, so an edit on line N never shifts the line number of an
    edit on line N+M. Working on text rather than re-emitting from the AST
    keeps the file's formatting, blank lines, and comments untouched, which
    makes the resulting diff easy to review.

    Each moved import is replaced in-place with a ``pass`` statement so the
    surrounding function body remains syntactically valid even when the
    import was its only statement. The collected statements are then
    inserted as a block at the position returned by ``get_insertion_index``
    — below shebang, module docstring, and ``__future__`` imports.

    If parsing the input fails, a single ``Error`` record is returned
    alongside the unmodified source so callers can surface the failure
    without losing data. If a candidate import does not actually appear at
    the start of its line — for instance an unusual one-line ``if x:
    import y`` construct — the move is silently abandoned for that node
    rather than risking broken output.
    """
    try:
        tree = ast.parse(source)
    except SyntaxError as e:
        return source, [
            ImportRecord(filepath, e.lineno or 0, str(e), "Error", "Syntax Error", None)
        ]

    source_lines = source.splitlines(keepends=True)
    visitor = ImportVisitor(source_lines, filepath)
    visitor.visit(tree)

    if not visitor.imports_to_move:
        return source, visitor.records

    nodes = sorted(
        visitor.imports_to_move, key=lambda n: (n.lineno, n.col_offset), reverse=True
    )

    new_source_lines = list(source_lines)
    moved_imports_text = []

    for node in nodes:
        segment = ast.get_source_segment(source, node)
        if not segment:
            continue

        moved_imports_text.append(segment)

        start_line_idx = node.lineno - 1
        end_line_idx = node.end_lineno - 1

        line = new_source_lines[start_line_idx]
        indentation = line[: node.col_offset]

        replacement = indentation + "pass" + "\n"

        if start_line_idx == end_line_idx:
            if line.lstrip().startswith(("import ", "from ")):
                new_source_lines[start_line_idx] = replacement
            else:
                moved_imports_text.pop()
                continue
        elif line.lstrip().startswith(("import ", "from ")):
            new_source_lines[start_line_idx] = replacement
            for i in range(start_line_idx + 1, end_line_idx + 1):
                new_source_lines[i] = "\n"
        else:
            moved_imports_text.pop()
            continue

    if not moved_imports_text:
        return source, visitor.records

    moved_imports_text.reverse()

    insert_idx = get_insertion_index(new_source_lines)

    imports_block = "\n".join(moved_imports_text) + "\n"

    if insert_idx >= len(new_source_lines):
        new_source_lines.append(imports_block)
    else:
        new_source_lines.insert(insert_idx, imports_block)

    return "".join(new_source_lines), visitor.records


def process_file(filepath: Path, dry_run: bool) -> list[ImportRecord]:
    """
    Run ``transform_source`` on a single file, writing back unless dry-running.

    Files that cannot be decoded as UTF-8 (binary blobs that happen to carry
    a ``.py`` suffix) and accidental directory paths silently produce an
    empty record list rather than aborting the whole scan — the tool is
    deliberately permissive about what it is pointed at.

    A file is only opened for writing when the visitor classifies at least
    one import as ``Move`` and ``dry_run`` is false. Files that already
    have no inline imports are never touched, so mtimes and editor watchers
    stay quiet on clean codebases.
    """
    try:
        with filepath.open(encoding="utf-8") as f:
            source = f.read()
    except (UnicodeDecodeError, IsADirectoryError):
        return []

    new_source, records = transform_source(source, str(filepath))

    moved_count = sum(1 for r in records if r.status == "Move")

    if moved_count > 0 and not dry_run:
        with filepath.open("w", encoding="utf-8") as f:
            f.write(new_source)

    return records


def main() -> None:  # noqa: C901, PLR0912, PLR0915
    """
    Entry point for the ``clawde`` command-line interface.

    Parses arguments, expands the requested paths into a list of ``.py``
    files (recursing into directories while skipping anything in the
    configured exclude list or any hidden directory), processes each file,
    then renders a Rich-formatted table summarising what was — or would
    be — changed.

    The command defaults to dry-run; the user must pass ``--write`` for
    files on disk to be modified. This default keeps the tool safe to run
    against unfamiliar codebases where the operator might want to inspect
    the proposed changes before committing them.
    """
    parser = argparse.ArgumentParser(
        description=(
            "Move inline imports to top of file. By default runs in dry-run "
            "mode and only displays proposed changes. Use --write to apply."
        )
    )
    parser.add_argument(
        "--write",
        action="store_true",
        help="Apply changes to files. By default, runs in dry-run mode.",
    )
    parser.add_argument(
        "paths", nargs="*", default=["."], help="Paths to search for python files."
    )

    args = parser.parse_args()

    root_paths = [Path(p) for p in args.paths]
    excludes = load_excludes()

    files_to_process: list[Path] = []
    for root in root_paths:
        if root.is_file():
            files_to_process.append(root)
        else:
            for path in root.rglob("*.py"):
                parts = path.parts
                if any(
                    (p.startswith(".") and p not in {".", ".."}) or p in excludes
                    for p in parts
                ):
                    continue
                files_to_process.append(path)

    all_records: list[ImportRecord] = []
    with Progress(
        SpinnerColumn(),
        TextColumn("[progress.description]{task.description}"),
        BarColumn(),
        TaskProgressColumn(),
        console=console,
    ) as progress:
        task = progress.add_task(
            "[cyan]Scanning Python files...", total=len(files_to_process)
        )
        for file_path in files_to_process:
            all_records.extend(process_file(file_path, not args.write))
            progress.update(task, advance=1)

    grouped: dict[str, list[ImportRecord]] = defaultdict(list)
    for r in all_records:
        grouped[r.status].append(r)

    if all_records:
        console.print("\n[bold]Inline Import Analysis[/bold]\n")

        table = Table(show_header=True, header_style="bold", box=None)
        table.add_column("Status", style="cyan", width=10)
        table.add_column("File:Line", style="dim", no_wrap=True)
        table.add_column("Import", overflow="fold")
        table.add_column("Reason", style="italic", width=25)

        for r in all_records:
            status_emoji = {"Move": "🟡", "Skipped": "🟢", "Error": "🔴"}.get(
                r.status, ""
            )
            status_color = {"Move": "yellow", "Skipped": "green", "Error": "red"}.get(
                r.status, "white"
            )

            file_path = Path(r.filepath)
            try:
                rel_path = file_path.relative_to(Path.cwd())
            except ValueError:
                rel_path = file_path
            location = f"{rel_path}:{r.lineno}"

            content = r.content.replace("\n", " ")

            table.add_row(
                f"[{status_color}]{status_emoji} {r.status}[/{status_color}]",
                location,
                content,
                r.reason if r.status != "Move" else "",
            )

        console.print(table)

        console.print(f"\n[bold]Total:[/bold] {len(all_records)} imports analyzed")
        if "Move" in grouped:
            console.print(f"[bold yellow]To Move:[/bold yellow] {len(grouped['Move'])}")
        if "Skipped" in grouped:
            console.print(
                f"[bold green]Skipped:[/bold green] {len(grouped['Skipped'])}"
            )
        if "Error" in grouped:
            console.print(f"[bold red]Errors:[/bold red] {len(grouped['Error'])}")

        if not args.write:
            console.print(
                "\n[bold yellow]Note:[/bold yellow] This was a dry-run. No files were modified."
            )
            console.print("Use [bold white]--write[/bold white] to apply changes.")
    else:
        console.print("[yellow]No inline imports found.[/yellow]")


if __name__ == "__main__":
    main()
