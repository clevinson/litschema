"""litschema CLI - single entry point for the pipeline.

Verbs: assemble / prepare-text / meta (show|set|sync) / validate / verify / grade /
mcp / status / doctor / skills install / agent / init.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
from datetime import UTC, datetime
from importlib import resources
from pathlib import Path

import typer

from .articles import (
    article_files,
    iter_markdown_paths,
    iter_metadata_paths,
)
from .config import ConfigNotFoundError, LitSchemaConfig
from .ingest import article_assembly, validate_extraction
from .project import Project
from .schema_resolution import extraction_schema_path
from .version import (
    PIN_KEY,
    PROJECT_SKILL_DIRS,
    VERSION_MISMATCH_EXIT_CODE,
    check_project,
    installed_version,
    project_pin,
    stamp_skill,
    version_line,
)

app = typer.Typer(
    name="litschema",
    help="Schema-driven, agentic extraction of structured data from scientific PDFs.",
    no_args_is_help=True,
    add_completion=False,
)


# ── Helpers ────────────────────────────────────────────────────────────────

CHECK = "\033[32m✓\033[0m"
WARN = "\033[33m⚠\033[0m"
CROSS = "\033[31m✗\033[0m"
DIM = "\033[2m"
RESET = "\033[0m"
EXPERIMENTAL_SKILLS = {"litschema-builder"}


def _disable_color_if_needed():
    if os.environ.get("NO_COLOR"):
        global CHECK, WARN, CROSS, DIM, RESET
        CHECK = "[OK]"
        WARN = "[WARN]"
        CROSS = "[FAIL]"
        DIM = ""
        RESET = ""


_disable_color_if_needed()


def _print_version(value: bool) -> None:
    if value:
        typer.echo(version_line())
        raise typer.Exit()


@app.callback()
def main(
    ctx: typer.Context,
    config: Path | None = typer.Option(
        None,
        "--config",
        "-c",
        envvar="LITSCHEMA_CONFIG",
        help="Path to litschema.yaml.",
    ),
    version: bool = typer.Option(
        False,
        "--version",
        callback=_print_version,
        is_eager=True,
        help="Print the litschema version and exit.",
    ),
) -> None:
    ctx.obj = config


def _unattributed_review_count(cfg: LitSchemaConfig) -> int:
    """Review decisions carrying no reviewer, across every article.

    Corrupt curated files are skipped: their own consumers report them.
    """
    from .curated import ReviewCorruptError, read_curated
    from .reviews import decision_entries

    total = 0
    for metadata_path in iter_metadata_paths(cfg):
        files = article_files(cfg, metadata_path.parent.name)
        try:
            entries = decision_entries(read_curated(files))
        except ReviewCorruptError:
            continue
        total += sum(1 for entry in entries if not entry.get("reviewer"))
    return total


def _in_git_repo(start: Path) -> bool:
    """True when ``start`` sits inside a Git working tree.

    Checked by walking for `.git` rather than shelling out, so a project
    without Git never pays for a subprocess — and needs no `git` on PATH.
    Honors `GIT_CEILING_DIRECTORIES` the way git does: the walk stops before
    entering a listed directory, so a test project under a temp dir inside
    some larger checkout is not mistaken for part of that checkout.
    """
    if (start / ".git").exists():
        return True
    ceilings = {
        Path(entry).resolve()
        for entry in os.environ.get("GIT_CEILING_DIRECTORIES", "").split(os.pathsep)
        if entry
    }
    for parent in start.parents:
        if parent.resolve() in ceilings:
            return False
        if (parent / ".git").exists():
            return True
    return False


def _count_files(path: Path, pattern: str = "*") -> int:
    return len(list(path.glob(pattern))) if path.is_dir() else 0


class _AssembleCliReporter:
    def __init__(self) -> None:
        self.label = "Inbox PDFs"
        self.total = 0
        self.current = 0
        self.show_progress = True

    def __call__(self, event: str, payload: dict[str, object]) -> None:
        if event == "start":
            typer.echo("Assembling article inputs")
            inbox_pdfs = int(payload.get("inbox_pdfs") or 0)
            self.total = inbox_pdfs
            self.current = 0
            self.show_progress = inbox_pdfs > 0
            if inbox_pdfs == 0:
                typer.echo("No inbox PDFs found.")
        elif event == "pdf_start":
            path = Path(str(payload["path"]))
            typer.echo(f"Processing PDF {payload['index']}/{payload['total']}: {path.name}")
        elif event == "pdf":
            self._advance()
            self._report_pdf(payload)
        elif event == "pdf_error":
            self._advance()
            path = Path(str(payload["path"]))
            error = payload.get("error")
            typer.echo(f"{CROSS} PDF failed: {path.name} ({error})")

    def _advance(self) -> None:
        self.current += 1
        if self.show_progress:
            typer.echo(f"{self.label} {self._bar()} {self.current}/{self.total}")

    def _bar(self) -> str:
        filled = 0 if self.total <= 0 else round((self.current / self.total) * 20)
        filled = max(0, min(20, filled))
        return f"[{'#' * filled}{'-' * (20 - filled)}]"

    def _report_pdf(self, payload: dict[str, object]) -> None:
        path = Path(str(payload["path"]))
        article_id = payload.get("article_id")
        result = str(payload.get("result"))
        if result == "assembled":
            typer.echo(f"{CHECK} PDF assembled: {path.name} → {article_id}")
        elif result == "already_assembled":
            typer.echo(f"{CHECK} PDF already assembled: {path.name} → {article_id}")
        else:
            typer.echo(f"{WARN} PDF {result}: {path.name}")


def _require_project(ctx: typer.Context | None = None, *, check_version: bool = True) -> Project:
    """Load litschema.yaml or emit a colored message and exit 2.

    Thin CLI wrapper around :meth:`litschema.project.Project.open` that
    translates the typer-free :class:`ConfigNotFoundError` into colored
    output and an exit code. The exception's ``str(exc)`` already carries
    either the generic auto-discovery hint or the specific missing-path
    message — render it verbatim instead of substituting our own.
    """
    config_path = ctx.obj if ctx is not None and isinstance(ctx.obj, Path) else None
    try:
        project = Project.open(config_path)
    except ConfigNotFoundError as exc:
        typer.secho(f"{CROSS} {exc}", fg=typer.colors.RED)
        raise typer.Exit(code=2) from exc
    if check_version:
        _enforce_version_pin(project.config)
    return project


def _enforce_version_pin(cfg: LitSchemaConfig) -> None:
    """Stop when the running litschema or the project's skills don't match its pin.

    Messages go to stderr so commands that print JSON keep a clean stdout.
    """
    check = check_project(cfg, [skill.name for skill in _skill_sources()])
    for message in check.warnings:
        typer.echo(f"{WARN} {message}", err=True)
    if check.errors:
        for message in check.errors:
            typer.secho(f"{CROSS} {message}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=VERSION_MISMATCH_EXIT_CODE)


def _valid_skill_dirs(skills_dir: Path) -> list[Path]:
    if not skills_dir.is_dir():
        return []
    return sorted(
        path for path in skills_dir.iterdir() if path.is_dir() and (path / "SKILL.md").exists()
    )


def _packaged_skills_dir() -> Path:
    packaged = resources.files("litschema") / "skills"
    if packaged.is_dir():
        return Path(str(packaged))
    return Path(__file__).resolve().parents[2] / "skills"


def _skill_sources(*, experimental: bool = False) -> list[Path]:
    """Return installable bundled skills from the litschema package."""
    skills = _valid_skill_dirs(_packaged_skills_dir())
    if experimental:
        return skills
    return [skill for skill in skills if skill.name not in EXPERIMENTAL_SKILLS]


def _agent_skill_destinations(agent: str) -> list[Path]:
    from .agents import AGENTS

    names = _choose_agents([agent] if agent != "auto" else None)
    return [AGENTS[name].global_skills_dir() for name in names]


def _write_agent_config(project: Path, agents: list[str]) -> None:
    from .agents import codex_network_note, write_agent_config

    for path in write_agent_config(project, agents):
        typer.echo(f"{CHECK} wrote {path.relative_to(project)} (network on for DOI lookups)")
    note = codex_network_note(project, agents)
    if note:
        typer.secho(f"{WARN} {note}", fg=typer.colors.YELLOW)


def _project_skill_destinations(project: Path, agents: list[str] | None = None) -> list[Path]:
    from .agents import AGENTS

    root = project.expanduser().resolve()
    if agents is None:
        return [root / relative for relative in PROJECT_SKILL_DIRS]
    return [root / AGENTS[name].skills_dir for name in agents]


def _choose_agents(explicit: list[str] | None) -> list[str]:
    from .agents import NoAgentFoundError, UnknownAgentError, agents_to_set_up

    try:
        return agents_to_set_up(explicit)
    except (UnknownAgentError, NoAgentFoundError) as exc:
        typer.secho(f"{CROSS} {exc}", fg=typer.colors.RED)
        raise typer.Exit(code=2) from None


def _install_skill_dirs(
    skill_sources: list[Path],
    dest: Path,
    *,
    copy: bool,
    force: bool,
    overwrite_hint: str = "use --force to overwrite",
) -> tuple[int, list[str]]:
    dest.mkdir(parents=True, exist_ok=True)
    installed = 0
    messages = []
    for skill_dir in skill_sources:
        target = dest / skill_dir.name
        if target.exists() or target.is_symlink():
            if not force:
                messages.append(f"{WARN} {target} already exists ({overwrite_hint})")
                continue
            if target.is_symlink() or target.is_file():
                target.unlink()
            else:
                shutil.rmtree(target)
        if copy:
            shutil.copytree(skill_dir, target)
            stamp_skill(target / "SKILL.md", installed_version())
            messages.append(f"{CHECK} copied {skill_dir.name} → {target}")
        else:
            target.symlink_to(skill_dir.resolve(), target_is_directory=True)
            messages.append(f"{CHECK} linked {skill_dir.name} → {target}")
        installed += 1
    return installed, messages


# ── Pipeline verbs ─────────────────────────────────────────────────────────


@app.command("prepare-text", help="Prepare article markdown text from PDFs.")
def prepare_text(
    ctx: typer.Context,
    article_id: str | None = typer.Argument(
        None,
        help="Article ID to prepare. Use --all to prepare every known article.",
    ),
    all_articles: bool = typer.Option(
        False,
        "--all",
        help="Prepare markdown for every known article.",
    ),
    inbox_dir: Path | None = typer.Option(
        None, "--inbox-dir", help="Directory containing source PDFs."
    ),
    output_dir: Path | None = typer.Option(
        None,
        "--output-dir",
        help="Write flat {article_id}.md files to DIR instead of per-article folders.",
    ),
    force: bool = typer.Option(False, "--force", help="Rebuild existing markdown files."),
):
    if article_id is None and not all_articles:
        typer.secho(f"{CROSS} Specify an article_id or use --all", fg=typer.colors.RED)
        raise typer.Exit(code=2)
    if article_id is not None and all_articles:
        typer.secho(f"{CROSS} Use either article_id or --all, not both", fg=typer.colors.RED)
        raise typer.Exit(code=2)

    project = _require_project(ctx)
    if article_id is not None:
        from .articles import InvalidArticleIdError
        from .articles import article_files as _af

        try:
            _af(project.config, article_id)
        except InvalidArticleIdError:
            typer.secho(f"{CROSS} invalid article id: {article_id}", fg=typer.colors.RED)
            raise typer.Exit(code=2) from None
    from .ingest import pdf_to_markdown

    stats = pdf_to_markdown.run(
        project.config,
        article_ids=None if all_articles else [article_id],
        inbox_dir=inbox_dir,
        output_dir=output_dir,
        force=force,
    )
    typer.echo(json.dumps(stats, indent=2))


@app.command(help="Assemble article inputs from the PDF inbox.")
def assemble(ctx: typer.Context):
    project = _require_project(ctx)
    cfg = project.config
    try:
        stats = article_assembly.assemble(cfg, reporter=_AssembleCliReporter())
    except article_assembly.AssemblyInterrupted as exc:
        path = exc.pdf_path
        suffix = f" while processing {path.name}" if path is not None else ""
        typer.echo(f"\n{WARN} Assembly interrupted{suffix}. Progress has been saved.")
        typer.echo("Rerun `litschema assemble` to continue.")
        raise typer.Exit(code=130) from exc
    typer.echo(f"\n{CHECK} assembled article inputs")
    typer.echo("Summary")
    for key, value in stats.items():
        typer.echo(f"{key}: {value}")


@app.command(
    context_settings={"allow_extra_args": True, "ignore_unknown_options": True},
    help="Extract structured article data. Currently run extraction via bundled agent skills.",
)
def extract(ctx: typer.Context):
    # Stub for future provider-native structured-output extraction.
    _ = ctx
    typer.secho("`litschema extract` is not yet supported.", fg=typer.colors.YELLOW)
    typer.echo(
        "\nFor now, install the bundled agent skills with "
        "`litschema skills install`, then run `/extract-article <article-id>` "
        "inside an agent CLI from your configured project directory."
    )
    raise typer.Exit(code=2)


@app.command(
    context_settings={"allow_extra_args": True, "ignore_unknown_options": True},
    help="Validate per-article extractions against the LinkML schema.",
)
def validate(ctx: typer.Context):
    project = _require_project(ctx)
    cfg = project.config

    typer.echo(f"{DIM}→ validating extractions against extraction schema{RESET}")
    code = validate_extraction.run(list(ctx.args), cfg)
    if not ctx.args:
        code = max(code, _validate_curated(cfg))
    raise typer.Exit(code=code)


def _validate_curated(cfg: LitSchemaConfig) -> int:
    """Check every article's curated file. Returns 1 when one is unsound."""
    from .curated import (
        ReviewCorruptError,
        curated_path,
        has_curated,
        read_curated,
        validation_problems,
    )
    from .reviews import unfit_entries
    from .schema_resolution import resolve_extraction_schema

    schema = None
    checked = unsound = unfit_total = 0
    for metadata_path in iter_metadata_paths(cfg):
        files = article_files(cfg, metadata_path.parent.name)
        if not has_curated(files):
            continue
        checked += 1
        problems = validation_problems(files)
        if problems:
            unsound += 1
            typer.echo(f"INVALID: {curated_path(files)}")
            for problem in problems:
                typer.echo(f"  {problem}")
            continue
        if schema is None:
            schema = resolve_extraction_schema(cfg)
        try:
            unfit = unfit_entries(read_curated(files), schema)
        except ReviewCorruptError:
            continue
        if unfit:
            unfit_total += len(unfit)
            typer.secho(
                f"{WARN} {curated_path(files)}: {len(unfit)} approved value(s) no longer "
                f"fit the schema",
                fg=typer.colors.YELLOW,
            )
            for key, reason in sorted(unfit.items()):
                typer.echo(f"  {key}: {reason}")
    if checked:
        typer.echo(f"{checked - unsound}/{checked} curated files sound")
    return 1 if unsound else 0


@app.command(help="Launch the verification webapp.")
def verify(
    ctx: typer.Context,
    port: int = typer.Option(8000, "--port", "-p", help="Port for the local web server."),
    open_browser: bool = typer.Option(
        True,
        "--browser/--no-browser",
        help="Open a browser window on start. --no-browser for scripted or headless use.",
    ),
):
    project = _require_project(ctx)
    from .webapp import app as webapp_app

    webapp_app.run_app(project.config, port=port, open_browser=open_browser)


@app.command(
    help="Grade extraction runs against their cited evidence with a second model, run "
    "through Claude Code or Codex. Pin the harness and model with `models.grade` in "
    "litschema.yaml."
)
def grade(
    ctx: typer.Context,
    article_id: str | None = typer.Argument(None, help="Article to grade"),
    all_articles: bool = typer.Option(False, "--all", help="Grade every article's active run."),
    run_id: str | None = typer.Option(None, "--run", help="Grade this run instead of the active one."),
    harness: str | None = typer.Option(
        None, "--harness", help="claude-code or codex (default: models.grade.harness, else claude-code)."
    ),
    model: str | None = typer.Option(
        None, "--model", help="Grader model (default: models.grade.model, else claude-sonnet-5)."
    ),
    force: bool = typer.Option(False, "--force", help="With --all, regrade runs that already have a grade."),
    concurrency: int = typer.Option(2, "--concurrency", min=1, help="Runs graded at once."),
):
    from concurrent.futures import ThreadPoolExecutor

    from . import grading
    from .runs import BrokenActiveRunError, active_run, is_error_run, run_files

    if (article_id is None) == (not all_articles):
        typer.secho(f"{CROSS} give an article id or --all, not both", fg=typer.colors.RED)
        raise typer.Exit(code=2)
    if run_id is not None and all_articles:
        typer.secho(f"{CROSS} --run needs a single article, not --all", fg=typer.colors.RED)
        raise typer.Exit(code=2)
    project = _require_project(ctx)
    cfg = project.config
    try:
        grader = grading.grader_settings(cfg, harness=harness, model=model)
    except grading.GraderConfigError as exc:
        typer.secho(f"{CROSS} {exc}", fg=typer.colors.RED)
        raise typer.Exit(code=2) from None
    model = grader.model

    failures: list[str] = []
    runs = []
    if article_id is not None:
        files = _require_article(cfg, article_id)
        try:
            run = run_files(files, run_id) if run_id is not None else active_run(files)
        except BrokenActiveRunError as exc:
            typer.secho(f"{CROSS} {exc}", fg=typer.colors.RED)
            raise typer.Exit(code=1) from None
        if run is None:
            typer.secho(f"{CROSS} {article_id} has no active run", fg=typer.colors.RED)
            raise typer.Exit(code=1)
        if not run.run_json.is_file() or not run.extraction.is_file():
            typer.secho(f"{CROSS} {run.run_id} is not a published run of {article_id}", fg=typer.colors.RED)
            raise typer.Exit(code=1)
        if is_error_run(run):
            typer.secho(f"{CROSS} {run.run_id} is an error-marker run", fg=typer.colors.RED)
            raise typer.Exit(code=1)
        runs.append(run)
    else:
        for metadata_path in iter_metadata_paths(cfg):
            files = article_files(cfg, metadata_path.parent.name)
            try:
                run = active_run(files)
            except BrokenActiveRunError as exc:
                failures.append(files.article_id)
                typer.secho(f"{CROSS} {files.article_id}: {exc}", fg=typer.colors.RED)
                continue
            if run is None or is_error_run(run):
                continue
            if not force and grading.has_current_grade(run, model):
                typer.echo(f"{DIM}  {files.article_id}: already graded by {model}{RESET}")
                continue
            runs.append(run)

    if not runs:
        typer.echo("nothing to grade")
        raise typer.Exit(code=1 if failures else 0)
    try:
        executable = grading.harness_executable(grader.harness)
    except grading.HarnessNotFoundError as exc:
        typer.secho(f"{CROSS} {exc}", fg=typer.colors.RED)
        raise typer.Exit(code=1) from None
    harness_version = grading.harness_version(executable)
    notice = grading.api_billing_notice() if grader.harness == "claude-code" else None
    if notice:
        typer.echo(f"{DIM}note: {notice}{RESET}")
    descriptions = grading.slot_descriptions(cfg)

    def one(run):
        try:
            return grading.grade_run(
                cfg,
                run,
                grader=grader,
                executable=executable,
                harness_version=harness_version,
                descriptions=descriptions,
            )
        except grading.GradeError as exc:
            return exc

    total_cost = 0.0
    graded = 0
    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        for run, outcome in zip(runs, pool.map(one, runs), strict=True):
            label = f"{run.article.article_id} {run.run_id}"
            if isinstance(outcome, Exception):
                failures.append(run.article.article_id)
                typer.secho(f"{CROSS} {label}: {outcome}", fg=typer.colors.RED)
                continue
            counts = outcome.counts
            cost = outcome.record["usage"]["cost_estimate_usd"]
            total_cost += cost or 0.0
            summary = (
                f"{len(outcome.record['fields'])} fields: "
                f"{counts['low']} low, {counts['medium']} medium, "
                f"{counts['cannot_verify']} can't verify"
            )
            tail = f"{outcome.record['grader']['model'] or model}"
            if cost is not None:
                tail += f", ${cost:.3f}"
            tail += f", {outcome.seconds:.0f}s"
            ungraded = outcome.record["ungraded"]
            if ungraded:
                failures.append(run.article.article_id)
                typer.secho(
                    f"{WARN} {label}: {summary}; {len(ungraded)} fields left ungraded ({tail})",
                    fg=typer.colors.YELLOW,
                )
            else:
                graded += 1
                typer.echo(f"{CHECK} {label}: {summary} ({tail})")

    if len(runs) > 1:
        typer.echo(f"graded {graded} of {len(runs)} runs, ${total_cost:.3f}")
    if failures:
        typer.secho(f"{CROSS} not fully graded: {', '.join(sorted(set(failures)))}", fg=typer.colors.RED)
        raise typer.Exit(code=1)


@app.command(
    help="Start the explore MCP server (DuckDB-backed SQL query tools).",
)
def mcp(
    ctx: typer.Context,
    rebuild: bool = typer.Option(
        False, "--rebuild", help="Force DuckDB rebuild even if sources haven't changed"
    ),
    db_path: Path | None = typer.Option(
        None, "--db-path", help="Override DuckDB location (default: .litschema/explore.duckdb)"
    ),
    transport: str = typer.Option("stdio", "--transport", help="MCP transport: stdio | http"),
    port: int = typer.Option(8765, "--port", help="HTTP port (ignored when --transport stdio)"),
    max_rows: int = typer.Option(
        200, "--max-rows", help="Cap on rows returned by run_sql per query"
    ),
):
    project = _require_project(ctx)
    cfg = project.config
    from .curated import ReviewCorruptError
    from .explore.loader import build_store
    from .explore.server import build_server
    from .runs import BrokenActiveRunError

    resolved_db = (db_path or (cfg.project_root / ".litschema" / "explore.duckdb")).resolve()

    # On stdio transport: log to stderr to keep stdout clean for MCP framing.
    err = transport == "stdio"
    typer.echo(f"{DIM}→ building explore store at {resolved_db}{RESET}", err=err)

    try:
        summary = build_store(cfg, db_path=resolved_db, force_rebuild=rebuild)
    except (ReviewCorruptError, BrokenActiveRunError) as exc:
        typer.secho(f"{CROSS} {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1) from exc

    msg = (
        f"{CHECK} {summary.extractions_loaded} extractions loaded"
        f" · {summary.reviews_applied} review-override set(s) applied"
        f" ({summary.overrides_applied} field overrides)"
        f" · articles table: {len(summary.article_columns)} columns"
    )
    typer.echo(msg, err=err)

    server = build_server(cfg, resolved_db, max_rows=max_rows)
    if transport == "stdio":
        typer.echo(
            f"{DIM}→ MCP listening on stdio "
            f"(connect via `claude mcp add litschema -- uv run litschema mcp`){RESET}",
            err=True,
        )
        server.run()
    elif transport == "http":
        typer.echo(f"{DIM}→ MCP listening on http://127.0.0.1:{port}{RESET}")
        server.settings.port = port
        server.run(transport="streamable-http")
    else:
        typer.secho(
            f"{CROSS} unknown transport: {transport!r} (expected 'stdio' or 'http')",
            fg=typer.colors.RED,
        )
        raise typer.Exit(code=2)


@app.command(
    help="Export every extracted value, with review corrections applied and error "
    "markers skipped, as JSONL (default) or CSV, to stdout or --output. Unreviewed "
    "values are included; --audit-output writes each article's run, model, DOI, "
    "review status, and grade flags as JSONL."
)
def export(
    ctx: typer.Context,
    fmt: str = typer.Option("jsonl", "--format", "-f", help="jsonl | csv"),
    output: Path | None = typer.Option(
        None, "--output", "-o", help="Write to a file instead of stdout"
    ),
    audit_output: Path | None = typer.Option(
        None,
        "--audit-output",
        help="Also write one provenance and review record per article (JSONL)",
    ),
    allow_stale: bool = typer.Option(
        False,
        "--allow-stale",
        help="Export runs extracted against an older schema instead of refusing",
    ),
    values_output: Path | None = typer.Option(
        None,
        "--values-output",
        help="Also write one row per value: its run, cited lines, basis, grade, "
        "and review state, in the chosen format",
    ),
    all_runs: bool = typer.Option(
        False,
        "--all-runs",
        help="With --values-output, cover every published run, not only the one reviewed or active",
    ),
):
    import io

    from .curated import ReviewCorruptError
    from .export import FORMATS, StaleRunsError, export_records
    from .grading import GradeCorruptError
    from .runs import BrokenActiveRunError

    if fmt not in FORMATS:
        typer.secho(
            f"{CROSS} unknown format: {fmt!r} (expected {' | '.join(FORMATS)})",
            fg=typer.colors.RED,
        )
        raise typer.Exit(code=2)
    if all_runs and values_output is None:
        typer.secho(f"{CROSS} --all-runs needs --values-output", fg=typer.colors.RED)
        raise typer.Exit(code=2)
    cfg = _require_project(ctx).config
    buffers = [
        (path, io.StringIO(newline=""))
        for path in (output, audit_output, values_output)
    ]
    (_, out), (_, audit), (_, values) = buffers
    try:
        summary = export_records(
            cfg,
            fmt,
            out,
            audit if audit_output is not None else None,
            allow_stale=allow_stale,
            values_out=values if values_output is not None else None,
            all_runs=all_runs,
        )
        for path, buffer in buffers:
            if path is not None:
                with path.open("w", newline="") as handle:
                    handle.write(buffer.getvalue())
    except StaleRunsError as exc:
        typer.secho(f"{CROSS} {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=2) from exc
    except (ReviewCorruptError, BrokenActiveRunError) as exc:
        typer.secho(f"{CROSS} {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1) from exc
    except (FileNotFoundError, ValueError, GradeCorruptError) as exc:
        typer.secho(f"{CROSS} {exc}", fg=typer.colors.RED)
        raise typer.Exit(code=2) from exc
    if output is None:
        sys.stdout.write(out.getvalue())
    typer.echo(
        f"{CHECK} exported {summary.records} record(s)"
        + (f" → {output}" if output is not None else ""),
        err=True,
    )
    typer.echo(
        f"  review: {summary.complete} complete, {summary.partial} partial, "
        f"{summary.unreviewed} unreviewed; {summary.with_overrides} with corrections",
        err=True,
    )
    if summary.stale_articles:
        typer.secho(
            f"{WARN} stale: {len(summary.stale_articles)} article(s) on an older schema "
            f"exported anyway; values with no column in today's CSV are dropped",
            fg=typer.colors.YELLOW,
            err=True,
        )
    if summary.unfit_entries:
        typer.secho(
            f"{WARN} unfit: {summary.unfit_entries} approved value(s) no longer fit the "
            f"schema and were left out; `litschema validate` lists them",
            fg=typer.colors.YELLOW,
            err=True,
        )
    if summary.source_drift:
        typer.secho(
            f"{WARN} changed: {summary.source_drift} article(s) whose article.md changed "
            f"since extraction; their line citations may be off",
            fg=typer.colors.YELLOW,
            err=True,
        )
    if values_output is not None:
        typer.echo(f"  values → {values_output} ({summary.value_rows} rows)", err=True)
    if audit_output is not None:
        typer.echo(f"  audit → {audit_output}", err=True)
    elif summary.partial or summary.unreviewed:
        typer.echo(
            f"{DIM}  unreviewed values are included; --audit-output writes each "
            f"article's review status{RESET}",
            err=True,
        )


# Docs serving is intentionally *not* a `litschema` CLI command — it's a
# repo-contributor concern, not a pipeline step. Run `make docs` for that.


# ── Skills subcommands ─────────────────────────────────────────────────────

skills_app = typer.Typer(help="Agentic skill management.", no_args_is_help=True)
app.add_typer(skills_app, name="skills")

agent_app = typer.Typer(
    help="Agent-facing helper commands used by bundled skills.", no_args_is_help=True
)
app.add_typer(agent_app, name="agent")

meta_app = typer.Typer(
    help="Read and write an article's source metadata (what the document IS).",
    no_args_is_help=True,
)
app.add_typer(meta_app, name="meta")

runs_app = typer.Typer(
    help="Inspect an article's extraction runs and choose the active one.",
    no_args_is_help=True,
)
app.add_typer(runs_app, name="runs")


def _require_article(cfg: LitSchemaConfig, article_id: str):
    from .articles import InvalidArticleIdError

    try:
        files = article_files(cfg, article_id)
    except InvalidArticleIdError:
        typer.secho(f"{CROSS} invalid article id: {article_id}", fg=typer.colors.RED)
        raise typer.Exit(code=2) from None
    if not files.metadata.exists():
        typer.secho(f"{CROSS} unknown article: {article_id}", fg=typer.colors.RED)
        raise typer.Exit(code=2)
    return files


def _review_error(files) -> str | None:
    """Why the article's review can't be read, or None."""
    from .curated import ReviewCorruptError, base_run
    from .reviews import read_reviews

    try:
        base = base_run(files)
        if base is not None:
            read_reviews(base)
    except ReviewCorruptError as exc:
        return str(exc)
    return None


@runs_app.command("list", help="List an article's extraction runs, or every article's.")
def runs_list(
    ctx: typer.Context,
    article_id: str | None = typer.Argument(None, help="Article to list; omit for all"),
):
    project = _require_project(ctx)
    cfg = project.config
    from .articles import iter_metadata_paths
    from .runs import BrokenActiveRunError, active_run, iter_run_ids, run_files, run_summary

    if article_id is not None:
        article_ids = [_require_article(cfg, article_id).article_id]
    else:
        article_ids = [path.parent.name for path in iter_metadata_paths(cfg)]

    total = 0
    broken = 0
    for current_id in article_ids:
        files = article_files(cfg, current_id)
        run_ids = iter_run_ids(files)
        review_error = _review_error(files)
        if review_error is not None:
            broken += 1
            typer.secho(f"{CROSS} {current_id}: {review_error}", fg=typer.colors.RED)
        if not run_ids:
            # Check the pointer before concluding there is nothing here: an
            # article whose only run was deleted has a pointer naming it, and
            # reporting "no published runs" hides exactly the damage this
            # command exists to surface.
            try:
                active_run(files)
            except BrokenActiveRunError as exc:
                broken += 1
                typer.secho(f"{CROSS} {current_id}: {exc}", fg=typer.colors.RED)
            else:
                if article_id is not None:
                    typer.echo(f"{current_id}: no published runs")
            continue
        # Resolve through active_run(), not active_run_id(): the latter only
        # parses the pointer, so one naming a deleted run listed no active
        # marker and exited 0 — indistinguishable from an article nobody has
        # activated yet, which is the opposite of what this command is for.
        try:
            selected = active_run(files)
            selected = selected.run_id if selected is not None else None
        except BrokenActiveRunError as exc:
            selected = None
            broken += 1
            typer.secho(f"{CROSS} {current_id}: {exc}", fg=typer.colors.RED)
        typer.echo(current_id)
        for run_id in run_ids:
            total += 1
            info = run_summary(run_files(files, run_id), active_run_id=selected)
            marks = []
            if info["active"]:
                marks.append("active")
            if info["error"]:
                marks.append("error")
            if info["reviewed"]:
                marks.append("reviewed")
            flags = f"  [{', '.join(marks)}]" if marks else ""
            created = info["created_at"] or "?"
            model = info["model"] or "unknown model"
            schema = (info["schema_hash"] or "sha256:?")[:14]
            typer.echo(f"  {run_id}  {created}  {model}  {schema}…{flags}")
    if article_id is None and total == 0:
        typer.echo("no published runs")
    # Finish the listing first — the point is to show which run is damaged —
    # then fail, so automation can tell an integrity problem from a clean run.
    if broken:
        raise typer.Exit(code=1)


@runs_app.command("activate", help="Select a published run as the article's active run.")
def runs_activate(
    ctx: typer.Context,
    article_id: str = typer.Argument(..., help="Article whose active run to change"),
    run_id: str = typer.Argument(..., help="Run to activate"),
):
    project = _require_project(ctx)
    files = _require_article(project.config, article_id)
    from .runs import RunActivationError, activate_run

    try:
        activate_run(files, run_id)
    except RunActivationError as exc:
        typer.secho(f"{CROSS} {exc}", fg=typer.colors.RED)
        raise typer.Exit(code=1) from None
    typer.echo(f"{CHECK} {article_id} now active: {run_id}")


@meta_app.command("show", help="Print the article's bib-metadata block as JSON.")
def meta_show(ctx: typer.Context, article_id: str):
    from .bib_metadata import read_bib_metadata

    cfg = _require_project(ctx).config
    files = _require_article(cfg, article_id)
    typer.echo(
        json.dumps(read_bib_metadata(files.read_metadata()), indent=2, ensure_ascii=False)
    )


@meta_app.command(
    "set",
    help="Merge fields into the bib-metadata block. Provenance is caller-asserted: "
    "--source auto for machine-inferred values (agents, scripts), --source manual for "
    "human-authored values. An explicit empty-string value clears a field. The doi "
    "state is earned via `meta sync` (or `meta set --doi ... --sync`), never asserted.",
)
def meta_set(
    ctx: typer.Context,
    article_id: str,
    source: str = typer.Option(
        ..., "--source", help="Who authored the VALUES: auto (machine) or manual (human)"
    ),
    title: str | None = typer.Option(None, "--title"),
    authors: str | None = typer.Option(
        None, "--authors", help='Comma-separated display names: "Jane Smith, Mo Doe"'
    ),
    corporate_author: str | None = typer.Option(None, "--corporate-author"),
    year: int | None = typer.Option(None, "--year"),
    journal: str | None = typer.Option(None, "--journal"),
    doi: str | None = typer.Option(None, "--doi"),
    publisher: str | None = typer.Option(None, "--publisher"),
    url: str | None = typer.Option(None, "--url"),
    abstract: str | None = typer.Option(None, "--abstract"),
    clear: list[str] = typer.Option(
        [], "--clear", help="Remove a field from the block (repeatable)"
    ),
    sync: bool = typer.Option(
        False,
        "--sync",
        help="After recording the DOI, fetch registry metadata and lock the block. "
        "Takes ONLY --doi: registry values replace the whole block, so fallback "
        "values belong in a separate `meta set`.",
    ),
    force: bool = typer.Option(
        False, "--force", help="Let an auto write overwrite manual/doi metadata"
    ),
):
    from .bib_metadata import (
        BIB_FIELDS,
        can_overwrite,
        read_bib_metadata,
        update_bib_metadata,
    )

    if source not in ("auto", "manual"):
        typer.secho(
            f"{CROSS} --source must be auto or manual "
            "(doi is earned via `meta sync` or `meta set --doi ... --sync`)",
            fg=typer.colors.RED,
        )
        raise typer.Exit(code=2)
    if sync:
        others = (title, authors, corporate_author, year, journal, publisher, url, abstract)
        if not doi or any(v is not None for v in others) or clear:
            typer.secho(
                f"{CROSS} --sync requires --doi with a value and takes no other field "
                "options: registry values replace the whole block, so fallback values "
                "belong in a separate `meta set`",
                fg=typer.colors.RED,
            )
            raise typer.Exit(code=2)
    cfg = _require_project(ctx).config
    files = _require_article(cfg, article_id)

    values = (title, authors, corporate_author, year, journal, doi, publisher, url, abstract)
    fields: dict = {}
    for key, value in zip(BIB_FIELDS, values, strict=True):
        if value is None:
            continue
        # An explicit empty string clears the field (the webapp's convention).
        fields[key] = None if value == "" else value
    if isinstance(fields.get("authors"), str):
        fields["authors"] = [
            n.strip() for n in fields["authors"].split(",") if n.strip()
        ] or None
    if fields.get("doi") is not None:
        from .article_registry import is_valid_doi, normalize_doi

        normalized_doi = normalize_doi(str(fields["doi"]))
        if not is_valid_doi(normalized_doi):
            typer.secho(f"{CROSS} not a valid DOI: {fields['doi']}", fg=typer.colors.RED)
            raise typer.Exit(code=2)
        fields["doi"] = normalized_doi
    for field in clear:
        if field not in BIB_FIELDS:
            typer.secho(f"{CROSS} unknown field: {field}", fg=typer.colors.RED)
            raise typer.Exit(code=2)
        if fields.get(field) is not None:
            typer.secho(
                f"{CROSS} --clear {field} conflicts with the value passed for it",
                fg=typer.colors.RED,
            )
            raise typer.Exit(code=2)
        fields[field] = None
    if not fields:
        typer.secho(f"{CROSS} nothing to change (pass field options or --clear)", fg=typer.colors.RED)
        raise typer.Exit(code=2)

    existing = read_bib_metadata(files.read_metadata()).get("bib_source")
    if not force and not can_overwrite(existing, source):
        typer.secho(
            f"{CROSS} refusing: metadata is {existing!r} and auto writes never overwrite "
            "human or registry data. Pass --force to override",
            fg=typer.colors.RED,
        )
        raise typer.Exit(code=1)

    block = update_bib_metadata(files, fields, source=source)
    if not sync:
        typer.echo(json.dumps(block, indent=2, ensure_ascii=False))
        return

    # --sync: attempt the registry upgrade the write just made possible. The
    # guard above already ruled on consent — a refused write never gets here.
    from .ingest import openalex_harvest

    # The batch sweep never touches manual blocks, so only promise it for auto.
    retry_via = f"`meta sync {article_id}`" + (" or the --all sweep" if source == "auto" else "")
    retry_hint = f"the DOI is recorded ({source}) and stays retryable via {retry_via}"
    try:
        synced = openalex_harvest.sync_article(cfg, article_id)
    except LookupError as exc:
        # Unreachable unless the manifest changed under us mid-command.
        typer.secho(f"{CROSS} {exc}", fg=typer.colors.RED)
        raise typer.Exit(code=1) from exc
    except openalex_harvest.RegistryUnavailableError:
        typer.echo(json.dumps(block, indent=2, ensure_ascii=False))
        typer.secho(
            f"{WARN} NOT locked: DOI registry unavailable; {retry_hint}",
            fg=typer.colors.YELLOW,
        )
        return
    if synced is None:
        typer.echo(json.dumps(block, indent=2, ensure_ascii=False))
        typer.secho(
            f"{WARN} NOT locked: the registry has no usable record for this DOI; "
            f"{retry_hint}",
            fg=typer.colors.YELLOW,
        )
        return
    typer.echo(json.dumps(synced, indent=2, ensure_ascii=False))
    typer.echo(f"{CHECK} synced from registry; metadata locked (was {source})")


@meta_app.command(
    "sync",
    help="Fetch metadata from the DOI registry and lock the block (overwrites any state; "
    "running it is the consent). Use --all for the batch sweep, which enriches "
    "machine-seeded records and never touches manual ones.",
)
def meta_sync(
    ctx: typer.Context,
    article_id: str | None = typer.Argument(None),
    doi: str | None = typer.Option(
        None, "--doi", help="Record this DOI on the article first, then sync from it"
    ),
    all_articles: bool = typer.Option(
        False, "--all", help="Enrich every assembled article that has a DOI"
    ),
    refresh: bool = typer.Option(
        False, "--refresh", help="With --all: re-fetch even when a cached response exists"
    ),
    email: str | None = typer.Option(None, "--email", help="Email for the OpenAlex polite pool"),
):
    from .article_registry import is_valid_doi, normalize_doi
    from .ingest import openalex_harvest

    cfg = _require_project(ctx).config
    if all_articles:
        if article_id or doi:
            typer.secho(f"{CROSS} --all takes no article id or --doi", fg=typer.colors.RED)
            raise typer.Exit(code=2)
        stats = openalex_harvest.harvest(cfg, email=email, skip_existing=not refresh)
        typer.echo(json.dumps(stats, indent=2))
        return
    if refresh:
        typer.secho(f"{CROSS} --refresh requires --all", fg=typer.colors.RED)
        raise typer.Exit(code=2)
    if not article_id:
        typer.secho(f"{CROSS} provide an article id, or --all", fg=typer.colors.RED)
        raise typer.Exit(code=2)
    _require_article(cfg, article_id)
    normalized = None
    if doi:
        normalized = normalize_doi(doi)
        if not is_valid_doi(normalized):
            typer.secho(f"{CROSS} not a valid DOI: {doi}", fg=typer.colors.RED)
            raise typer.Exit(code=2)
    try:
        block = openalex_harvest.sync_article(cfg, article_id, doi=normalized, email=email)
    except LookupError as exc:
        typer.secho(f"{CROSS} {exc}", fg=typer.colors.RED)
        raise typer.Exit(code=1) from exc
    except openalex_harvest.RegistryUnavailableError:
        typer.secho(
            f"{CROSS} DOI registry unavailable; try again later; nothing was recorded",
            fg=typer.colors.RED,
        )
        raise typer.Exit(code=1) from None
    if block is None:
        typer.secho(
            f"{CROSS} the registry has no usable record for this DOI; nothing was recorded"
            + (
                f" (use `litschema meta set {article_id} --source manual --doi {normalized}`"
                " to keep the DOI anyway)"
                if normalized
                else ""
            ),
            fg=typer.colors.RED,
        )
        raise typer.Exit(code=1)
    typer.echo(json.dumps(block, indent=2, ensure_ascii=False))


@agent_app.command("prepare-schema-context", help="Write runtime schema context files.")
def agent_prepare_schema_context(ctx: typer.Context):
    project = _require_project(ctx)
    cfg = project.config
    from .agent.prepare_schema_context import prepare_schema_context

    context = prepare_schema_context(cfg)
    typer.echo(f"extraction_schema={context.extraction_schema_path}")
    typer.echo(f"reasoning_schema={context.reasoning_schema_path}")


@agent_app.command(
    "validate-reasoning",
    context_settings={"allow_extra_args": True, "ignore_unknown_options": True},
    help="Validate an agent reasoning file against the bundled reasoning schema.",
)
def agent_validate_reasoning(ctx: typer.Context):
    from .agent import validate_reasoning
    from .config import find_config, load_config
    from .schema_resolution import resolve_extraction_schema

    # Field paths can only be checked against a project's extraction schema.
    # Outside a project the file still gets shape and citation checks.
    args = list(ctx.args)
    extraction = None
    if args:
        explicit = ctx.obj if isinstance(ctx.obj, Path) else None
        env = os.environ.get("LITSCHEMA_CONFIG")
        config_path = explicit or (Path(env) if env else find_config(Path(args[0]).parent))
        if config_path is not None:
            cfg = load_config(config_path)
            _enforce_version_pin(cfg)
            extraction = resolve_extraction_schema(cfg)
    raise typer.Exit(code=validate_reasoning.run(args, extraction))


@agent_app.command(
    "record-extraction",
    help="Publish the staged extraction as an immutable run, and activate it unless the "
    "paper has been reviewed.",
)
def agent_record_extraction(
    ctx: typer.Context,
    article_id: str = typer.Argument(..., help="Article identifier that was extracted"),
    provider: str | None = typer.Option(None, "--provider", help="Extraction provider, if known"),
    model: str | None = typer.Option(None, "--model", help="Extraction model, if known"),
    skill_file: Path | None = typer.Option(
        None, "--skill-file", help="Override the conducting skill file to hash"
    ),
):
    project = _require_project(ctx)
    cfg = project.config
    from .articles import InvalidArticleIdError
    from .curated import ReviewCorruptError, read_curated
    from .ingest import validate_extraction as _validate_extraction
    from .runs import RunPublishError, is_error_run, publish_run
    from .schema_resolution import resolve_extraction_schema as _resolve_schema

    try:
        files = article_files(cfg, article_id)
    except InvalidArticleIdError:
        typer.secho(f"{CROSS} invalid article id: {article_id}", fg=typer.colors.RED)
        raise typer.Exit(code=2) from None
    if not files.article_dir.is_dir():
        typer.secho(f"{CROSS} unknown article: {article_id}", fg=typer.colors.RED)
        raise typer.Exit(code=2)
    if not files.staged_extraction.is_file():
        typer.secho(
            f"{CROSS} no staged extraction at {files.staged_extraction}", fg=typer.colors.RED
        )
        raise typer.Exit(code=1)

    # The deterministic publication gate: both artifacts must validate before
    # anything is written to the run layout (error markers are legal artifacts
    # but skip schema validation and never activate).
    resolved = _resolve_schema(cfg)
    valid, errors = _validate_extraction.validate_file(
        files.staged_extraction, resolved.path, resolved.root_class
    )
    if not valid:
        typer.secho(f"{CROSS} staged extraction is invalid:", fg=typer.colors.RED)
        for err in errors[:10]:
            typer.echo(f"  {err}")
        raise typer.Exit(code=1)
    if files.staged_reasoning.is_file():
        from .agent import validate_reasoning as _validate_reasoning

        if _validate_reasoning.run([str(files.staged_reasoning)], resolved) != 0:
            typer.secho(f"{CROSS} staged reasoning is invalid", fg=typer.colors.RED)
            raise typer.Exit(code=1)

    try:
        run, activated = publish_run(
            cfg,
            files,
            provider=provider,
            model=model,
            skill_file=skill_file,
            created_at=datetime.now(UTC).isoformat(timespec="seconds"),
        )
    except RunPublishError as exc:
        typer.secho(f"{CROSS} {exc}", fg=typer.colors.RED)
        raise typer.Exit(code=1) from None
    if activated:
        state = "activated"
    elif is_error_run(run):
        state = "published inactive (error marker)"
    else:
        try:
            reason = f"this paper's review is based on {read_curated(files).run}"
        except ReviewCorruptError:
            reason = "this paper's curated file can't be read"
        state = f"published, not activated: {reason}"
    typer.echo(f"{CHECK} published run {run.run_id} for {article_id}: {state}")


@skills_app.command(
    "install",
    help="Install bundled agentic skills globally or into a project-local skills directory.",
)
def skills_install(
    agent: str = typer.Option(
        "auto", "--agent", help="Agent: auto (detected), claude-code, codex, or all"
    ),
    project_scope: bool = typer.Option(
        False,
        "--project",
        "--local",
        help="Install into the current project for each agent whose config directory "
        "exists (.claude/skills for Claude Code, .agents/skills for Codex). "
        "--local is the old name.",
    ),
    experimental: bool = typer.Option(
        False, "--experimental", help="Also install experimental skills"
    ),
    copy: bool = typer.Option(True, "--copy/--symlink", help="Copy instead of symlink"),
    force: bool = typer.Option(False, "--force", help="Overwrite existing"),
):
    skill_sources = _skill_sources(experimental=experimental)
    if not skill_sources:
        typer.secho("no bundled skills found", fg=typer.colors.RED)
        raise typer.Exit(code=2)

    if project_scope:
        root = Path.cwd()
        agents = _choose_agents([agent] if agent != "auto" else None)
        _ensure_gitignore_entries(root, _skill_gitignore_entries())
        destinations = _project_skill_destinations(root, agents)
        _write_agent_config(root, agents)
    else:
        destinations = _agent_skill_destinations(agent)

    installed = 0
    for destination in destinations:
        count, messages = _install_skill_dirs(skill_sources, destination, copy=copy, force=force)
        installed += count
        for message in messages:
            typer.echo(message)

    if installed == 0:
        typer.echo("No skills installed.")
    else:
        typer.echo("\nRun them by name (Claude Code: /name, Codex: $name):")
        for skill_dir in skill_sources:
            typer.echo(f"  {skill_dir.name}")


# ── Status + doctor (new) ──────────────────────────────────────────────────


@app.command(help="Show pipeline state: what's done, what's pending.")
def status(ctx: typer.Context):
    project = _require_project(ctx)
    cfg = project.config

    from .curated import ReviewCorruptError, base_run
    from .reviews import read_reviews
    from .runs import BrokenActiveRunError, active_run, iter_run_ids, source_drift
    from .schema_resolution import schema_hash as _schema_hash

    metadata = len(list(iter_metadata_paths(cfg)))
    converted = len(list(iter_markdown_paths(cfg)))

    live_runs = 0
    active_runs = 0
    current_schema_active = 0
    changed_text = 0
    broken_pointers = 0
    reviewed_articles = 0
    review_entries = 0
    corrupt_reviews: list[str] = []
    try:
        current_hash = _schema_hash(cfg)
    except OSError:
        current_hash = None
    for metadata_path in iter_metadata_paths(cfg):
        files = article_files(cfg, metadata_path.parent.name)
        live_runs += len(iter_run_ids(files))
        # Decisions live on the base run, whichever run is active.
        try:
            base = base_run(files)
            fields = read_reviews(base) if base is not None else {}
        except ReviewCorruptError as exc:
            corrupt_reviews.append(f"{files.article_id}: {exc}")
            fields = {}
        if fields:
            reviewed_articles += 1
            review_entries += len(fields)
        try:
            run = active_run(files)
        except BrokenActiveRunError:
            broken_pointers += 1
            continue
        if run is None:
            continue
        active_runs += 1
        try:
            if current_hash and run.read_run_json().get("schema_hash") == current_hash:
                current_schema_active += 1
        except (OSError, ValueError):
            pass
        if source_drift(files, run):
            changed_text += 1

    schema_yaml = extraction_schema_path(cfg)
    papers = _count_files(cfg.paper_inbox_dir, "*.pdf")

    def _rel(path: Path) -> str:
        """Show as project-relative where possible; absolute otherwise."""
        try:
            return str(path.relative_to(cfg.project_root))
        except ValueError:
            return str(path)

    typer.echo(f"domain dir:  {cfg.project_root}")
    typer.echo(
        f"schema:      {_rel(schema_yaml)}"
        if schema_yaml.exists()
        else f"schema:      {CROSS} not found"
    )
    typer.echo(f"inbox:       {papers} PDFs in {cfg.paper_inbox_dir.name}/")
    typer.echo(f"articles:    {metadata} metadata files")
    typer.echo(f"converted:   {converted} markdown files")
    typer.echo(f"runs:        {live_runs} published")
    typer.echo(f"active:      {active_runs} articles with an active run")
    typer.echo(f"current:     {current_schema_active} active runs on the current schema")
    if changed_text:
        typer.echo(
            f"{WARN} changed:     {changed_text} active runs whose article.md changed "
            f"since extraction; their line citations may be off"
        )
    if broken_pointers:
        typer.echo(f"{CROSS} broken:      {broken_pointers} broken active-run pointers")
    typer.echo(
        f"reviewed:    {reviewed_articles} articles with reviews "
        f"({review_entries} decisions)"
    )
    if corrupt_reviews:
        typer.echo(
            f"{CROSS} unreadable:  {len(corrupt_reviews)} review files could not be read "
            f"and are not counted above"
        )
        for problem in corrupt_reviews:
            typer.echo(f"  {problem}")


@app.command(help="Diagnose configuration and dependency issues.")
def doctor(ctx: typer.Context):
    project = _require_project(ctx, check_version=False)
    cfg = project.config
    issues: list[str] = []

    py_version = sys.version_info
    if py_version >= (3, 13):
        typer.echo(f"{CHECK} Python {py_version.major}.{py_version.minor}.{py_version.micro}")
    else:
        typer.echo(
            f"{WARN} Python {py_version.major}.{py_version.minor}.{py_version.micro} "
            f"(litschema targets 3.13+)"
        )

    if shutil.which("uv"):
        typer.echo(f"{CHECK} uv on PATH")
    else:
        typer.echo(f"{CROSS} uv not on PATH")
        issues.append("uv not installed; see https://docs.astral.sh/uv/")

    # Agent skills run the bare `litschema` from PATH, so that is the one to
    # report, not necessarily the process running doctor.
    on_path = shutil.which("litschema")
    if on_path:
        typer.echo(f"{CHECK} {version_line()} on PATH ({on_path})")
    else:
        typer.echo(f"{WARN} litschema is not on PATH, so agent skills can't run it")
        issues.append("install it: `uv tool install litschema`")

    check = check_project(cfg, [skill.name for skill in _skill_sources()])
    for message in check.warnings:
        typer.echo(f"{WARN} {message}")
    for message in check.errors:
        first, *rest = message.split("\n")
        typer.echo(f"{CROSS} {first}")
        for line in rest:
            typer.echo(line)
    if check.errors:
        issues.append("resolve the version mismatch above")
    elif project_pin(cfg):
        typer.echo(f"{CHECK} pinned to litschema {project_pin(cfg)}")

    typer.echo(f"{CHECK} litschema.yaml at {cfg.config_path}")

    if cfg.schema_dir.is_dir():
        typer.echo(f"{CHECK} schema dir: {cfg.schema_dir}")
    else:
        typer.echo(f"{CROSS} schema dir missing: {cfg.schema_dir}")
        issues.append(f"create {cfg.schema_dir}")

    # The schema is the one thing every other verb depends on, so a failure to
    # resolve it is the headline diagnosis, not something to skip past. Staying
    # quiet here let `doctor` report a clean bill of health for an unparseable
    # schema and pushed the confusing failure downstream into `extract`.
    from .schema_resolution import identifier_reference_slots, resolve_extraction_schema

    try:
        resolved = resolve_extraction_schema(cfg)
        typer.echo(f"{CHECK} extraction schema: {resolved.path} (root class {resolved.root_class})")
    except Exception as exc:
        resolved = None
        typer.echo(f"{CROSS} cannot resolve the extraction schema: {exc}")
        issues.append(
            f"fix the extraction schema at {cfg.schema_dir}. Every other command "
            "reads it; it must parse and declare exactly one `tree_root: true` class"
        )

    # A multivalued class-range slot whose range has an identifier serializes
    # as bare ID strings, so every other attribute on that class silently has
    # nowhere to land. The extraction still validates, so nothing else catches
    # it — the loss only shows up as missing data once documents are extracted.
    if resolved is not None:
        for finding in identifier_reference_slots(resolved.view, resolved.root_class):
            lost = ", ".join(finding["lost"])
            typer.echo(
                f"{WARN} `{finding['owner']}.{finding['slot']}` stores only "
                f"{finding['range']} identifiers, so {lost} cannot be recorded"
            )
            issues.append(
                f"add `inlined_as_list: true` to the `{finding['slot']}` slot so "
                f"{finding['range']} objects are stored inline, not as "
                f"`{finding['identifier']}` references"
            )

    # Skills check — project-local skill dirs are the init default;
    # global installs are the alternative. Only litschema's bundled skills
    # count: unrelated skills living in the same directories are not a green
    # light for this project.
    bundled = {skill.name for skill in _skill_sources()}

    def _bundled_in(directory: Path) -> list[str]:
        if not directory.is_dir():
            return []
        return [
            p.name
            for p in directory.iterdir()
            if p.is_dir() and p.name in bundled and (p / "SKILL.md").exists()
        ]

    installed = [
        name for relative in PROJECT_SKILL_DIRS for name in _bundled_in(cfg.project_root / relative)
    ]
    where = "project-local"
    if not installed:
        where = "global"
        from .agents import AGENTS

        for known in AGENTS.values():
            installed.extend(_bundled_in(known.global_skills_dir()))
    if installed:
        typer.echo(
            f"{CHECK} litschema agent skills installed ({where}): "
            f"{', '.join(sorted(set(installed)))}"
        )
    else:
        typer.echo(
            f"{WARN} litschema agent skills not installed "
            "(looked in ./.claude/skills, ./.agents/skills, and the global skill dirs)"
        )
        issues.append(
            "run `litschema skills install --project` from the project "
            "(or `litschema skills install` for a global install)"
        )

    agent_cli = shutil.which("claude") or shutil.which("codex")
    if agent_cli:
        typer.echo(f"{CHECK} agent CLI on PATH ({Path(agent_cli).name})")
    else:
        typer.echo(f"{WARN} no agent CLI on PATH; bundled skills need one to run")
        issues.append(
            "install an agentic CLI that reads installed skills (e.g. Claude Code or Codex)"
        )

    # Attribution only matters where the work might be shared, and a Git
    # repository is the available signal for that. Outside one, a project is
    # presumed local and anonymous reviews are simply how it works — nagging
    # a lone reviewer to identify themselves to themselves helps nobody.
    if _in_git_repo(cfg.project_root):
        unattributed = _unattributed_review_count(cfg)
        if unattributed:
            typer.echo(
                f"{WARN} {unattributed} review entries have no reviewer, and this project "
                "is in Git, so it may be shared"
            )
            typer.echo(
                f"{DIM}     connect an ORCID in `litschema verify` to attribute new "
                f"reviews; existing ones are unchanged{RESET}"
            )

    if issues:
        typer.echo("\nNext steps:")
        for issue in issues:
            typer.echo(f"  • {issue}")
        raise typer.Exit(code=1)
    typer.echo("\nEverything looks good.")


def _write_draft_schema(project: Path) -> None:
    domain_context = project.joinpath("domain_context.md")
    if not domain_context.exists():
        domain_context.write_text(
            "# Domain Context\n\n"
            "Describe the review question, inclusion boundaries, key concepts, "
            "and extraction guidance for agents.\n"
        )
    schema_path = project.joinpath("schema", "extraction.yaml")
    if not schema_path.exists():
        schema_path.write_text(
            "id: https://example.org/litschema/project\n"
            "name: draft_extraction\n"
            "description: Draft extraction schema. Revise for your review before extraction.\n"
            "prefixes:\n"
            "  draft: https://example.org/litschema/project/\n"
            "  linkml: https://w3id.org/linkml/\n"
            "default_prefix: draft\n"
            "default_range: string\n"
            "imports:\n"
            "  - linkml:types\n"
            "classes:\n"
            "  DraftExtraction:\n"
            "    tree_root: true\n"
            "    description: Draft structured extraction for one article.\n"
            "    attributes:\n"
            "      article_id:\n"
            "        identifier: true\n"
            "        required: true\n"
            "        description: Stable article identifier.\n"
        )


def _skill_gitignore_entries() -> list[str]:
    entries = [
        "# litschema's agent skills: `litschema skills install --project` installs",
        "# them for the pinned version.",
    ]
    for relative in PROJECT_SKILL_DIRS:
        entries += [f"{relative.as_posix()}/{skill.name}/" for skill in _skill_sources()]
    return entries


def _ensure_gitignore_entries(project: Path, entries: list[str] | None = None) -> None:
    gitignore_path = project / ".gitignore"
    entries = entries or [
        ".venv/",
        ".litschema/",
        "papers-inbox/*.pdf",
        "papers-inbox/.processed/*.pdf",
        "# Source documents and anything derived from their text stay local;",
        "# `litschema prepare-text` regenerates article.md and figures from the PDF.",
        "data/papers/*/*.pdf",
        "data/papers/*/article.md",
        "data/papers/*/figures/",
        ".DS_Store",
        *_skill_gitignore_entries(),
    ]
    if not gitignore_path.exists():
        gitignore_path.write_text("\n".join(entries) + "\n")
        return

    existing = gitignore_path.read_text()
    existing_lines = set(existing.splitlines())
    missing = [entry for entry in entries if entry not in existing_lines]
    if missing:
        separator = "" if existing.endswith("\n") else "\n"
        gitignore_path.write_text(existing + separator + "\n".join(missing) + "\n")


# ── Init ───────────────────────────────────────────────────────────────────


@app.command(help="Scaffold a new litschema project.")
def init(
    domain: Path = typer.Argument(..., help="Project directory to create"),
    agent: list[str] | None = typer.Option(
        None,
        "--agent",
        help="Coding agent to set up: claude-code, codex, or all (repeatable). "
        "Default: every agent whose config directory exists (~/.claude; ~/.codex or ~/.agents).",
    ),
    no_skills: bool = typer.Option(
        False, "--no-skills", help="Skip installing agent skills into the project"
    ),
    force: bool = typer.Option(
        False,
        "--force",
        help="Initialize into a non-empty directory (refused if it is already a litschema project)",
    ),
):
    project = domain.expanduser().resolve()
    if project.exists() and not project.is_dir():
        typer.secho(f"{CROSS} {project} exists and is not a directory", fg=typer.colors.RED)
        raise typer.Exit(code=2)
    config_path = project.joinpath("litschema.yaml")
    # is_symlink() catches dangling symlinks, which exists() follows and misses.
    if config_path.exists() or config_path.is_symlink():
        typer.secho(
            f"{CROSS} {project} is already a litschema project (litschema.yaml exists). "
            "Edit litschema.yaml directly, or run "
            "'litschema skills install --project --force' from inside the project "
            "to refresh skills",
            fg=typer.colors.RED,
        )
        raise typer.Exit(code=2)
    if project.exists() and any(project.iterdir()) and not force:
        typer.secho(
            f"{CROSS} {project} already exists and is not empty "
            "(pass --force to initialize here anyway; existing files are never overwritten)",
            fg=typer.colors.RED,
        )
        raise typer.Exit(code=2)
    # Scaffolding must never write through a symlink to somewhere outside the
    # project (a symlinked .gitignore in a dotfiles setup, a dangling link).
    for entry in (
        "domain_context.md",
        ".gitignore",
        "schema",
        "schema/extraction.yaml",
        "data",
        "data/papers",
        "papers-inbox",
        ".codex",
        ".codex/config.toml",
    ):
        if project.joinpath(entry).is_symlink():
            typer.secho(
                f"{CROSS} {project / entry} is a symlink; init only writes real files "
                "and directories inside the project",
                fg=typer.colors.RED,
            )
            raise typer.Exit(code=2)

    from .agents import AGENTS

    agents = _choose_agents(agent)

    project.mkdir(parents=True, exist_ok=True)
    project.joinpath("schema").mkdir(exist_ok=True)
    project.joinpath("data", "papers").mkdir(parents=True, exist_ok=True)
    project.joinpath("papers-inbox").mkdir(exist_ok=True)

    # The config cannot exist here — init refuses existing projects above.
    config_path.write_text(
        'project_root: "."\n'
        'schema_dir: "schema"\n'
        'extraction_schema_file: "extraction.yaml"\n'
        'data_dir: "data"\n'
        'article_store_dir: "data/papers"\n'
        'paper_inbox_dir: "papers-inbox"\n'
        f'{PIN_KEY}: "{installed_version()}"\n'
        "\n"
        "# Which agent CLI and model each step uses.\n"
        "# harness: claude-code (Claude Code CLI) or codex (Codex CLI).\n"
        "models:\n"
        "  grade:\n"
        "    harness: claude-code\n"
        "    model: claude-sonnet-5\n"
    )
    _write_draft_schema(project)
    _ensure_gitignore_entries(project)
    _write_agent_config(project, agents)

    if not no_skills:
        count = 0
        for destination in _project_skill_destinations(project, agents):
            installed, messages = _install_skill_dirs(
                _skill_sources(),
                destination,
                copy=True,
                force=False,
                overwrite_hint="run 'litschema skills install --project --force' "
                "from inside the project to replace",
            )
            count = max(count, installed)
            for message in messages:
                typer.echo(message)
        if count:
            where = " and ".join(f"{AGENTS[name].skills_dir}/" for name in agents)
            typer.echo(f"{CHECK} installed {count} agent skill(s) into {where}")

    onboard_available = any(
        destination.joinpath("litschema", "SKILL.md").exists()
        for destination in _project_skill_destinations(project)
    )
    typer.echo(f"{CHECK} initialized litschema project at {project}")
    typer.echo("\nNext steps:")
    typer.echo(f"  1. cd {project}")
    typer.echo("  2. Drop PDFs into papers-inbox/")
    typer.echo(
        "     (documents with DOIs get bibliographic metadata synced automatically"
        " during extraction)"
    )
    if onboard_available:
        labels = " or ".join(AGENTS[name].label for name in agents)
        typer.echo(f"  3. Open this folder in {labels} (terminal or desktop app)")
        typer.echo(
            "     and run the litschema skill (/litschema in Claude Code, $litschema in Codex):"
        )
        typer.echo("     it designs your schema with you, then prepares and extracts your papers")
    else:
        typer.echo(
            "  3. Install agent skills (`litschema skills install --project` from the project),"
        )
        typer.echo("     then open the folder in Claude Code or Codex and run the litschema skill")
    typer.echo("  4. `litschema verify` any time to review what's been extracted")


if __name__ == "__main__":
    app()
