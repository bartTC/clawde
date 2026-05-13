# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.1.1] - 2026-05-13

### Fixed

- Corrected repository URLs in project metadata to point to `bartTC/clawde`.

## [0.1.0] - 2026-05-13

### Added

- Initial release of `clawde`.
- Detects inline imports (imports inside function bodies) across `.py` files and reports them in a Rich-rendered table.
- Dry-run by default; `--write` applies the rewrite, lifting moveable imports to the top of the file (below any `__future__` imports).
- Skips imports inside `try/except` blocks, inside `if TYPE_CHECKING:` blocks, or marked with `# noqa`.
- Recognises `typing.TYPE_CHECKING` (bare name) and `typing_extensions.TYPE_CHECKING` (attribute access) forms.
- Default directory excludes: `node_modules`, `venv`, `build`, `dist`, `__pycache__`, `site-packages`, `htmlcov`. Hidden directories (any segment starting with `.`) are always skipped.
- `[tool.clawde]` configuration in `pyproject.toml` with an `exclude` key to replace the default exclude list. Discovery walks up from the current working directory.
- Console script `clawde` (entry point `clawde.cli:main`).

[0.1.1]: https://github.com/bartTC/clawde/releases/tag/v0.1.1
[0.1.0]: https://github.com/bartTC/clawde/releases/tag/v0.1.0
