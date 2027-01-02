"""``glowfin drift``: find documentation that no longer matches the code.

Reports go to stdout (or files) in Markdown, JSON, SARIF or GitHub annotation format;
progress and messages go to stderr so a report can be piped or redirected.
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any

import typer
from rich.markup import escape
from rich.text import Text

from glowfin.cli import _common
from glowfin.cli._app import DOCS, app, console, err
from glowfin.cli._common import REPO_HELP, complete_repo, print_usage


@app.command("check-pr", rich_help_panel=DOCS)
def check_pr_command(
    base: str = typer.Argument(..., help="Base branch, tag or commit to compare with HEAD."),
    description_file: typer.FileText = typer.Option(
        ...,
        "--description-file",
        help="UTF-8 PR description, or - for standard input.",
        encoding="utf-8",
    ),
    path: Path = typer.Option(Path("."), "--path", help="Repository directory."),
    fail_on_warning: bool = typer.Option(False, "--fail-on-warning", help="Exit 1 for warnings."),
) -> None:
    """Check a pull request description against its committed changes."""
    from glowfin.drift.changes import ChangeError
    from glowfin.drift.check_pr import check_pr

    try:
        report = check_pr(path, base, description_file.read())
    except (ChangeError, OSError, UnicodeError) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(2) from exc
    reasons = {
        "missing": "Name missing at HEAD",
        "untouched": "Name untouched by the diff",
        "no_tests": "No test file changed",
        "no_docs": "No documentation file changed",
    }
    for warning in report.warnings:
        typer.echo(f"{reasons[warning.kind]} ({warning.subject}): {warning.statement}")
    if not report.warnings:
        typer.echo("No PR description warnings.")
    for file in report.unmentioned_files:
        typer.echo(f"Unmentioned file: {file}")
    if fail_on_warning and report.warnings:
        raise typer.Exit(1)


@app.command(rich_help_panel=DOCS)
def drift(
    path: str = typer.Argument(".", help="Repository folder to check (indexed first if needed)."),
    repo: str = typer.Option(
        None,
        "--repo",
        "-r",
        help=f"Check an indexed repository instead of a folder. {REPO_HELP.split('. ')[0]}.",
        autocompletion=complete_repo,
    ),
    ci: bool = typer.Option(
        False,
        "--ci",
        help="Exit with code 1 if any documentation is stale or contradicted "
        "(at the --fail-on confidence or above).",
    ),
    min_confidence: str = typer.Option(
        None,
        "--min-confidence",
        help="List findings at least this certain: high, medium (default) or low. "
        "Less certain ones are only counted.",
    ),
    fail_on: str = typer.Option(
        None,
        "--fail-on",
        help="With --ci, the least certain findings that fail: high (default: hard evidence "
        "only), medium or low.",
    ),
    no_llm: bool = typer.Option(
        False,
        "--no-llm",
        help="Only the checks that need no LLM, models or index (names, commands, flags, "
        "environment variables, files and documented values).",
    ),
    fmt: str = typer.Option(
        "markdown", "--format", "-f", help="markdown, json, sarif or github (annotations)."
    ),
    out: list[Path] = typer.Option(
        None,
        "--out",
        "-o",
        help="Write the report to this file (repeat for several). The format comes from the "
        "extension (.md, .json, .sarif), else from --format.",
    ),
    baseline: Path = typer.Option(
        None, "--baseline", help="A previous JSON report: findings already in it are not reported."
    ),
    changed_since: str = typer.Option(
        None,
        "--changed-since",
        help="Only report drift in docs changed, or caused by code changed, since this git ref "
        "(previous-release: the newest tag before HEAD).",
    ),
    fix: bool = typer.Option(
        False,
        "--fix",
        help="Edit the docs where the fix is certain: a name the code renamed, a file it "
        "moved, a default it changed. Review the result with git diff.",
    ),
    fix_confidence: str = typer.Option(
        "high",
        "--fix-confidence",
        help="With --fix, the least certain findings to fix: high (default) or medium.",
    ),
    dismiss: list[str] = typer.Option(
        None,
        "--dismiss",
        help="Dismiss the finding with this ID (repeat for several). To keep it dismissed, "
        "add it to [drift.dismissed] in .glowfin.toml with the reason.",
    ),
) -> None:
    """Find documentation that no longer matches the code."""
    if fmt not in {"markdown", "json", "sarif", "github"}:
        err.print("[red]--format must be markdown, json, sarif or github.[/red]")
        raise typer.Exit(2)
    for name, value in (("--min-confidence", min_confidence), ("--fail-on", fail_on)):
        if value is not None and value not in _LEVELS:
            err.print(f"[red]{name} must be high, medium or low.[/red]")
            raise typer.Exit(2)
    if fix_confidence not in ("high", "medium"):
        err.print("[red]--fix-confidence must be high or medium.[/red]")
        raise typer.Exit(2)
    accepted = _baseline_fingerprints(baseline) if baseline is not None else None
    outs = _common.prepare_outputs(*(out or []))
    settings = _drift_settings()
    min_confidence = min_confidence or settings.min_confidence
    fail_on = fail_on or settings.fail_on
    reporter, root = asyncio.run(_drift_report(path, repo, no_llm, baseline=baseline))
    reporter.min_confidence = min_confidence
    if dismiss:
        already = {f.fingerprint for f in reporter.findings if f.suppressed}
        reporter.suppress(already | {d.strip() for d in dismiss if d.strip()})
    if reporter.notice:
        err.print(f"[yellow]{escape(reporter.notice)}[/yellow]")
    if changed_since:
        from glowfin.drift.changes import ChangeError, changes_since

        try:
            change = changes_since(root, changed_since)
        except ChangeError as exc:
            err.print(f"[red]{escape(str(exc))}[/red]")
            raise typer.Exit(1) from None
        known = {f.fingerprint for f in reporter.findings if not change.caused(f)}
        reporter = reporter.without(known)
    if accepted is not None:
        reporter = reporter.without(accepted)
    _write_drift(reporter, fmt, outs)
    if fix:
        _fix_docs(root, reporter, fix_confidence)
    if ci or settings.ci_mode:
        failing = reporter.failing(fail_on)
        if failing:
            level = "high-confidence" if fail_on == "high" else f"{fail_on}- or high-confidence"
            noun = "finding" if len(failing) == 1 else "findings"
            err.print(f"[red]Documentation drift: {len(failing)} {level} {noun}.[/red]")
            raise typer.Exit(1)
        from glowfin.drift.history import History

        untrusted = History(root).untrusted
        if untrusted:  # nothing was found because git wouldn't let us look
            err.print(f"[red]{escape(untrusted)}[/red]", soft_wrap=True)
            raise typer.Exit(1)


_LEVELS = ("high", "medium", "low")


def _baseline_fingerprints(baseline: Path) -> set[str]:
    """The fingerprints of the findings in a previous JSON report; exits if it isn't one."""
    try:
        data = json.loads(baseline.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        err.print(f"[red]Can't read the baseline {escape(str(baseline))}: {escape(str(exc))}[/red]")
        raise typer.Exit(1) from None
    findings = data.get("findings") if isinstance(data, dict) else None
    if not isinstance(findings, list) or not all(
        isinstance(f, dict) and isinstance(f.get("fingerprint"), str) for f in findings
    ):
        err.print(
            f"[red]The baseline {escape(str(baseline))} is not a Glowfin JSON report.[/red] "
            "Make one with: glowfin drift --format json --out baseline.json",
            soft_wrap=True,
        )
        raise typer.Exit(1)
    return {f["fingerprint"] for f in findings}


def _fix_docs(root: Path, reporter: Any, level: str) -> None:
    from glowfin.drift.fixes import apply_fixes

    done = apply_fixes(root, reporter.findings, level)
    lines = sum(len(edits) for edits in done.values())
    if not lines:
        err.print("Nothing to fix automatically.")
        return
    noun = "line" if lines == 1 else "lines"
    files = ", ".join(escape(doc) for doc in done)
    err.print(f"[green]Fixed {lines} {noun}[/green] in {files}. Review them with git diff.")


def _drift_settings() -> Any:
    from glowfin.config import get_config

    return get_config().drift


async def _drift_report(
    path: str, repo: str | None, no_llm: bool, *, baseline: Path | None = None
) -> tuple[Any, Path]:
    from glowfin.drift.reporter import DriftReporter

    exclude = (baseline.resolve(),) if baseline is not None else ()
    if no_llm and repo is None:
        from glowfin.config import get_config
        from glowfin.drift.docset import DriftConfigError
        from glowfin.drift.runner import OfflineState, detect_drift
        from glowfin.storage.metadata import RepoRecord

        root = Path(path).expanduser().resolve()
        if not root.is_dir():
            err.print(f"[red]Not a directory: {escape(str(root))}[/red]")
            raise typer.Exit(1)
        record = RepoRecord(id="offline", name=root.name, source=str(root))
        with err.status("Checking the docs ..."):
            try:
                run = await detect_drift(
                    OfflineState(get_config(), root), record, llm=None, exclude=exclude
                )
            except DriftConfigError as exc:
                err.print(f"[red]{escape(str(exc))}[/red]")
                raise typer.Exit(1) from None
        from glowfin.drift.docset import repo_dismissals

        reporter = DriftReporter(
            run.findings,
            repo_name=root.name,
            skipped_docs=run.skipped_docs,
            notes=run.notes,
            statements=run.statements,
        ).suppress(set(), repo_dismissals(root))
        return reporter, root

    _common.ensure_models()
    _common.preload_models()
    from glowfin.api.engine import (
        _DRIFT_STAGES,
        IndexOutdatedError,
        LLMUnavailableError,
        build_state,
        run_drift,
    )
    from glowfin.drift.docset import DriftConfigError

    state = build_state()
    if repo is not None:
        record = _common.resolve_repo(repo, state.metadata)
    else:
        with err.status(f"Indexing {escape(path)} ..."):
            indexed = state.pipeline.index(path)
        found = state.metadata.get_repo(indexed.repo_id)
        assert found is not None
        record = found
    with err.status("Checking the docs ...") as spinner:

        def progress(stage: str, current: int, total: int) -> None:
            spinner.update(f"{_DRIFT_STAGES.get(stage, stage)} ...")

        try:
            reporter = await run_drift(
                state, record, use_llm=not no_llm, progress=progress, exclude=exclude
            )
        except (DriftConfigError, IndexOutdatedError, LLMUnavailableError) as exc:
            err.print(f"[red]{escape(str(exc))}[/red]")
            raise typer.Exit(1) from None
    if reporter.usage and reporter.usage.get("calls"):
        print_usage(reporter.usage, err)
    return reporter, Path(record.source)


_REPORT_SUFFIXES = {".json": "json", ".sarif": "sarif", ".md": "markdown", ".markdown": "markdown"}


def _render_drift(reporter: Any, fmt: str) -> str:
    from glowfin import __version__

    if fmt == "json":
        return json.dumps(reporter.to_json(), indent=2) + "\n"
    if fmt == "sarif":
        return json.dumps(reporter.to_sarif(__version__), indent=2) + "\n"
    if fmt == "github":
        return str(reporter.to_github())
    return str(reporter.to_markdown())


def _write_drift(reporter: Any, fmt: str, outs: list[Path]) -> None:
    """Write the report to each file (format from its extension), and to stdout when no file
    was given; GitHub annotations always go to stdout, where the runner reads them."""
    for path in outs:
        path.write_text(
            _render_drift(reporter, _REPORT_SUFFIXES.get(path.suffix.lower(), fmt)),
            encoding="utf-8",
        )
        err.print(f"Wrote {escape(str(path))} ({len(reporter.problems)} problem(s))")
    if outs and fmt != "github":
        return
    text = _render_drift(reporter, fmt)
    if fmt == "markdown" and sys.stdout.isatty():
        console.print(Text(text), soft_wrap=True)  # the terminal wraps; no hard line breaks
    else:
        sys.stdout.write(text)  # piped or redirected: the report exactly as written
