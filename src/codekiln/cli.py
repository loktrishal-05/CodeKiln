import json
import warnings
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, Protocol

import typer

if TYPE_CHECKING:
    from collections.abc import Callable

    from codekiln.synthesis.llm_router import ModelConfig
    from codekiln.synthesis.models import FeatureSpec

from codekiln.config import Settings
from codekiln.db import connect
from codekiln.ingestion.repo_loader import IngestionError
from codekiln.pipeline import run_pipeline
from codekiln.states import State
from codekiln.users import UserError, create_user, list_users, revoke_user

# ast.parse on model-written code (tests, edits) reports e.g. an invalid "\\ " escape as a SyntaxWarning from
# "<unknown>"; it is the model's style, not ours, and it buried the factory's output. Our own modules still warn.
warnings.filterwarnings("ignore", category=SyntaxWarning, module="<unknown>")

app = typer.Typer(no_args_is_help=True, help="CodeKiln: repo -> validated feature tasks.")
portal_user_app = typer.Typer(no_args_is_help=True, help="Manage portal accounts.")
app.add_typer(portal_user_app, name="portal-user")


def _todo(name: str) -> None:
    typer.echo(f"`{name}` is not implemented yet. See docs/ROADMAP.md.", err=True)
    raise typer.Exit(2)


def _remap(calibration: Path | None) -> dict[str, str] | None:
    """The learned difficulty remap from `codekiln calibrate`, or None to use the heuristic."""
    if calibration is None:
        return None
    from codekiln.evaluation.calibration import read_remap

    try:
        return read_remap(calibration)
    except (OSError, ValueError) as e:
        typer.echo(f"bad calibration file: {e}", err=True)
        raise typer.Exit(2) from e


def _model_config(
    settings: Settings, base_url: str | None = None, model: str | None = None, max_tokens: int | None = None
) -> "ModelConfig":
    from codekiln.privacy import PrivacyError, check_egress
    from codekiln.synthesis.llm_router import ModelConfig, RouterError

    if settings.private:  # one gate for every command that quotes repo text into a prompt
        try:
            check_egress(base_url or settings.llm_base_url, settings.allow_egress.split(","))
        except PrivacyError as e:
            raise RouterError(str(e)) from e
    return ModelConfig(
        base_url=base_url or settings.llm_base_url,
        api_key=settings.llm_api_key,
        model=model or settings.llm_model,
        **({"max_tokens": max_tokens} if max_tokens else {}),
        reasoning_effort=settings.llm_reasoning_effort,
    )


@app.command()
def run(
    repo: str,
    slots: int = typer.Option(6, min=1),  # the six click planner subsystems
    max_budget_usd: float = 5.0,  # accepted, not used here: the breaker lives in `synth` / `resume`
    workdir: Path = Path("workspaces"),
    calibration: Path | None = None,
    commit: str | None = typer.Option(None, help="Pin the base commit (full SHA) instead of the default branch tip."),
) -> None:
    """Plan task candidates from REPO (git URL, directory or zip) and record them in the ledger.

    Stops at DIVERSITY_OK: synthesis, gates and packaging are not implemented yet.
    """
    con = connect(Settings().db_path)
    try:
        s = run_pipeline(repo, slots, con, workdir, remap=_remap(calibration), commit=commit)
    except IngestionError as e:
        typer.echo(f"ingestion failed: {e}", err=True)
        raise typer.Exit(1) from e
    typer.echo(f"run {s.run_id}: base_commit {s.base_commit[:12]}, workspace {s.workspace}")
    typer.echo(f"{s.new} new + {s.existing} existing candidates at {State.DIVERSITY_OK}")
    typer.echo(f"next: codekiln synth {s.run_id}  (gates and packaging still pending)")


@app.command()
def mcp() -> None:
    """Serve CodeKiln to an editor agent over MCP (stdio). Needs the `mcp` extra (see README)."""
    try:
        from codekiln.mcp_server import serve
    except ImportError as e:  # the mcp SDK is an optional extra
        typer.echo('MCP support is not installed. Run: '
                   'uv tool install --force --python 3.12 --from "codekiln[mcp] @ git+https://github.com/loktrishal-05/CodeKiln" codekiln', err=True)
        raise typer.Exit(2) from e
    serve()


@app.command()
def worker(
    db: Path | None = None,
    once: bool = typer.Option(False, help="Exit when the queue is empty instead of waiting for more jobs."),
    poll_s: float = typer.Option(5.0, min=0.5),
    timeout_s: int = typer.Option(14400, min=60, help="Kill a job that runs longer than this."),
) -> None:
    """Run queued jobs (from the portal or `jobs`) one at a time, each as a normal `codekiln factory` run."""
    from codekiln.worker import serve

    path = db or Path(Settings().db_path)
    typer.echo(f"worker: watching {path} (Ctrl+C to stop)")
    try:
        n = serve(path, poll_s=poll_s, once=once, timeout_s=timeout_s)
    except KeyboardInterrupt:
        typer.echo("worker stopped")
        raise typer.Exit(0) from None
    typer.echo(f"worker: {n} job(s) processed")


@app.command()
def portal(
    host: str = typer.Option("127.0.0.1", help="Bind address. Keep it on localhost, or put TLS in front."),
    port: int = typer.Option(8765, min=1, max=65535),
    db: Path | None = None,
    ledger_csv: Path | None = None,
) -> None:
    """Serve the web portal (queue a run, watch runs and spend). Needs CODEKILN_PORTAL_TOKEN and the portal extra."""
    import os

    token = os.environ.get("CODEKILN_PORTAL_TOKEN", "")
    try:
        import uvicorn

        from codekiln.portal import create_app
    except ImportError as e:  # fastapi and uvicorn are an optional extra
        typer.echo('Portal support is not installed: pip install "codekiln[portal]"', err=True)
        raise typer.Exit(2) from e
    settings = Settings()
    try:
        app_ = create_app(db or Path(settings.db_path), token, ledger_csv or Path(settings.billing_ledger),
                          settings.max_budget_usd)
    except ValueError as e:
        typer.echo(str(e), err=True)
        raise typer.Exit(2) from e
    if host not in ("127.0.0.1", "localhost", "::1"):
        typer.echo(f"warning: {host} is not loopback; put TLS in front of the portal", err=True)
    # Uvicorn access logs include query strings, including OIDC callback codes.
    uvicorn.run(app_, host=host, port=port, log_level="info", access_log=not app_.state.oidc_enabled)


@portal_user_app.command("add")
def portal_user_add(name: str, role: str = "user", db: Path | None = None) -> None:
    """Create a portal account and print its token. Roles are user and admin."""
    try:
        with closing(connect(str(db) if db else Settings().db_path)) as con:
            token = create_user(con, name, role)
    except UserError as e:
        typer.echo(str(e), err=True)
        raise typer.Exit(2) from e
    typer.echo("Save this token now. It cannot be shown again.", err=True)
    typer.echo(token)


@portal_user_app.command("list")
def portal_user_list(db: Path | None = None) -> None:
    """List portal accounts and their status."""
    with closing(connect(str(db) if db else Settings().db_path)) as con:
        for name, role, created_at, revoked_at in list_users(con):
            status = f"revoked {revoked_at}" if revoked_at else "active"
            typer.echo(f"{name}\t{role}\t{created_at}\t{status}")


@portal_user_app.command("revoke")
def portal_user_revoke(name: str, db: Path | None = None) -> None:
    """Revoke a portal account's token."""
    try:
        with closing(connect(str(db) if db else Settings().db_path)) as con:
            if not revoke_user(con, name):
                raise UserError("no active portal user with that name")
    except UserError as e:
        typer.echo(str(e), err=True)
        raise typer.Exit(2) from e
    typer.echo(f"Revoked {name}")


@app.command()
def status(
    run_id: int | None = typer.Option(None, help="Run to show (default: the latest)."),
    db: Path | None = None,
    ledger_csv: Path | None = None,
    as_json: bool = typer.Option(False, "--json", help="Machine-readable output for scripts and health checks."),
) -> None:
    """Where a run stands: candidates by state, why each was rejected, and spend against the budget."""
    from codekiln.status import latest_run_id, render, run_status

    settings = Settings()
    path = db or Path(settings.db_path)
    if not path.exists():
        typer.echo(f"No ledger at {path}. Run `codekiln factory <repo>` first.", err=True)
        raise typer.Exit(2)
    con = connect(str(path))
    try:
        rid = run_id if run_id is not None else latest_run_id(con)
        if rid is None:
            typer.echo("The ledger has no runs yet.", err=True)
            raise typer.Exit(2)
        info = run_status(con, rid, ledger_csv or Path(settings.billing_ledger))
    except ValueError as e:
        typer.echo(str(e), err=True)
        raise typer.Exit(2) from e
    finally:
        con.close()
    typer.echo(json.dumps(info, indent=2) if as_json else render(info))


@app.command()
def doctor() -> None:
    """Check this machine can run CodeKiln and Harbor; print the exact fix for anything missing."""
    from codekiln.doctor import run_checks

    checks = run_checks(Settings().llm_api_key)
    for c in checks:
        mark = "ok  " if c.ok else ("FAIL" if c.required else "warn")
        typer.echo(f"[{mark}] {c.name}: {c.detail}")
    if not all(c.ok for c in checks if c.required):
        raise typer.Exit(1)
    typer.echo("ready: try `harbor run -p samples/click-parse-bool -a oracle -k 1 -o runs/try -y`")


def _metered_setup(
    settings: Settings,
    run_id: int,
    *,
    model: str | None = None,
    base_url: str | None = None,
    max_budget_usd: float | None = None,
    ledger_csv: Path | None = None,
) -> tuple[Any, Any, Any]:
    """Build ModelConfig, BillingLedger, and Budget once for metered CLI commands."""
    from codekiln.billing.ledger import BillingLedger, Budget, Pricing
    from codekiln.synthesis.llm_router import RouterError

    try:
        config = _model_config(settings, base_url=base_url, model=model)
    except RouterError as e:
        typer.echo(str(e), err=True)
        raise typer.Exit(2) from e
    pricing = Pricing(settings.llm_input_usd_per_1k, settings.llm_output_usd_per_1k)
    bills = BillingLedger(ledger_csv or Path(settings.billing_ledger), pricing)
    cap = settings.max_budget_usd if max_budget_usd is None else max_budget_usd
    return config, bills, Budget(bills, run_id, cap, config.model, pricing)


def _resolve_factory_run(
    con: Any,
    repo: str | None,
    run_id: int | None,
    slots: int,
    workdir: Path,
    calibration: Path | None,
    commit: str | None,
) -> tuple[int, Path | None]:
    """Plan a new factory run or locate the workspace of a resumed run."""
    from codekiln.pipeline import workspace_path

    if repo is not None:
        try:
            s = run_pipeline(repo, slots, con, workdir, remap=_remap(calibration), commit=commit)
        except IngestionError as e:
            typer.echo(f"ingestion failed: {e}", err=True)
            raise typer.Exit(1) from e
        typer.echo(f"run {s.run_id}: planned {s.new + s.existing} candidates at {s.base_commit[:12]}")
        return s.run_id, s.workspace
    if run_id is None:
        typer.echo("give exactly one of REPO (new run) or --run-id (resume)", err=True)
        raise typer.Exit(2)
    row = con.execute(
        "SELECT r.url, r.base_commit FROM factory_runs f JOIN repositories r ON r.id = f.repo_id"
        " WHERE f.id = ?", (run_id,),
    ).fetchone()
    ws = workspace_path(row[0], row[1], workdir) if row else None
    return run_id, (ws if ws is not None and ws.is_dir() else None)


@app.command()
def factory(
    repo: str | None = typer.Argument(None, help="Git URL, directory or zip to plan from (new run)."),
    run_id: int | None = typer.Option(None, help="Resume an existing run instead of planning."),
    slots: int = typer.Option(6, min=1),
    workdir: Path = Path("workspaces"),
    work: Path = Path("runs/factory"),
    dest: Path = Path("packages"),
    db: Path | None = None,
    model: str | None = None,
    base_url: str | None = None,
    max_budget_usd: float | None = None,
    ledger_csv: Path | None = None,
    runs: int = typer.Option(3, min=1),
    concurrency: int | None = typer.Option(None, min=1, help="Max concurrent Harbor containers (default: CODEKILN_SANDBOX_CONCURRENCY)."),
    agent: bool = typer.Option(False, help="Let a model order the allowed actions (metered)."),
    corpus: Annotated[list[Path] | None, typer.Option(help="Later checkout(s) of the repo: reject features already in them.")] = None,
    calibration: Path | None = None,
    commit: str | None = typer.Option(None, help="Pin the base commit (full SHA) for a new run."),
    private: bool = typer.Option(False, help="Private repo: refuse remote model hosts unless allowed, write egress_receipt.json."),
    allow_egress: Annotated[list[str] | None, typer.Option(help="With --private: a model host allowed to see the code.")] = None,
) -> None:
    """Plan (or resume) a run, then drive every candidate through every gate to a package.

    Harbor and Docker must be installed. Re-running with --run-id resumes from the ledger.
    With --agent a model only chooses which allowed action runs next; the gates still decide.
    """
    from codekiln.factory import run_factory
    from codekiln.orchestrator import LLMChooser
    from codekiln.synthesis.llm_router import LLMWriter, http_post

    if (repo is None) == (run_id is None):
        typer.echo("give exactly one of REPO (new run) or --run-id (resume)", err=True)
        raise typer.Exit(2)
    settings = Settings()
    egress_host = ""
    if private:
        from codekiln.privacy import PrivacyError, check_egress

        try:
            egress_host = check_egress(base_url or settings.llm_base_url, allow_egress or ())
        except PrivacyError as e:
            typer.echo(str(e), err=True)
            raise typer.Exit(2) from e
    ledger = db or Path(settings.db_path)
    con = connect(str(ledger))
    run_id, workspace = _resolve_factory_run(con, repo, run_id, slots, workdir, calibration, commit)
    config, bills, budget = _metered_setup(
        settings, run_id, model=model, base_url=base_url,
        max_budget_usd=max_budget_usd, ledger_csv=ledger_csv,
    )
    chooser = LLMChooser(config, post=budget.meter_post(http_post), budget=budget) if agent else None
    result = run_factory(
        con, run_id, writer=LLMWriter(config, post=budget.meter_post(http_post)),
        staging=work / "staging", dest=dest, work=work, db=ledger, budget=budget,
        runs=runs, model=config.model, chooser=chooser, workspace=workspace, corpus=corpus or (),
        concurrency=concurrency,
    )
    work.mkdir(parents=True, exist_ok=True)  # the trace of who picked each action, for the report
    (work / "orchestrator_decisions.json").write_text(
        json.dumps([d.to_dict() for d in result.decisions], indent=2) + "\n", encoding="utf-8", newline="\n"
    )
    if private:
        from codekiln.privacy import egress_receipt, write_receipt

        receipt = write_receipt(work / "egress_receipt.json",
                                egress_receipt(egress_host, config.model, bills.rows(run_id)))
        typer.echo(f"private mode: egress receipt -> {receipt}")
    typer.echo(
        f"run {run_id}: {len(result.packaged)} packaged, {len(result.rejected)} rejected,"
        f" {result.unfinished} unfinished, ${bills.spent(run_id):.4f} spent"
    )
    for name in result.packaged:
        typer.echo(f"  packaged {dest / name}")
    for name, reason in result.rejected.items():
        typer.echo(f"  rejected {name}: {reason}", err=True)
    if result.stopped:
        typer.echo(f"  stopped: {result.stopped}", err=True)
    if not result.packaged or result.stopped:
        raise typer.Exit(1)


class _SynthResult(Protocol):
    synthesized: int
    failed: int
    rejected: int
    skipped: int
    stopped: str
    packages: list[Path]


def _synth_run(
    run_id: int,
    db: Path,
    packages: Path,
    model: str | None,
    base_url: str | None,
    max_attempts: int,
    max_budget_usd: float | None,
    ledger_csv: Path | None,
) -> tuple[_SynthResult, list[str], float]:
    """One shared synthesis path for `synth` and `resume`, metered by the cost ledger."""
    from codekiln.billing.ledger import BillingLedger, Budget, Pricing
    from codekiln.synthesis.llm_router import LLMWriter, RouterError, http_post
    from codekiln.synthesis.runner import synthesize

    settings = Settings()
    if not db.exists():
        raise ValueError(f"No ledger at {db}. Run `codekiln run <repo>` first.")
    try:
        config = _model_config(settings, base_url=base_url, model=model)
    except RouterError as e:
        raise ValueError(str(e)) from e
    pricing = Pricing(settings.llm_input_usd_per_1k, settings.llm_output_usd_per_1k)
    bills = BillingLedger(ledger_csv or Path(settings.billing_ledger), pricing)
    budget = Budget(
        bills, run_id, settings.max_budget_usd if max_budget_usd is None else max_budget_usd,
        config.model, pricing,
    )
    con = connect(str(db))
    try:
        writer = LLMWriter(config, post=budget.meter_post(http_post))
        summary = synthesize(con, run_id, writer, packages, max_attempts, budget)
        reasons = [
            r for (r,) in con.execute(
                "SELECT rejection_reason FROM task_candidates"
                " WHERE run_id = ? AND rejection_reason IS NOT NULL ORDER BY id",
                (run_id,),
            )
        ]
        return summary, reasons, bills.spent(run_id)
    finally:
        con.close()


def _report_synth(run_id: int, summary: _SynthResult, reasons: list[str], spent: float) -> None:
    stopped = summary.stopped
    typer.echo(
        f"run {run_id}: {summary.synthesized} synthesized, {summary.failed} retryable,"
        f" {summary.rejected} rejected, {summary.skipped} skipped, ${spent:.4f} spent"
    )
    for reason in reasons:
        typer.echo(f"  reject: {reason}", err=True)
    for p in summary.packages:
        typer.echo(f"  {p}")
    if stopped:
        typer.echo(f"  stopped: {stopped}", err=True)
        raise typer.Exit(1)
    if summary.synthesized == 0 and (summary.failed or summary.rejected):
        raise typer.Exit(1)


@app.command()
def synth(
    run_id: int,
    db: Path | None = None,
    packages: Path = Path("packages"),
    model: str | None = None,
    base_url: str | None = None,
    max_attempts: int = typer.Option(3, min=1),
    max_budget_usd: float | None = None,
    ledger_csv: Path | None = None,
) -> None:
    """Synthesize RUN_ID's DIVERSITY_OK candidates into Harbor packages.

    Needs CODEKILN_LLM_API_KEY (and optionally _MODEL/_BASE_URL); the key stays on the host.
    A hard --max-budget-usd breaker stops the run before the next provider call.
    """
    settings = Settings()
    try:
        summary, reasons, spent = _synth_run(
            run_id, db or Path(settings.db_path), packages, model, base_url, max_attempts,
            max_budget_usd, ledger_csv,
        )
    except ValueError as e:
        typer.echo(str(e), err=True)
        raise typer.Exit(2) from e
    _report_synth(run_id, summary, reasons, spent)


@app.command()
def resume(
    run_id: int,
    db: Path | None = None,
    packages: Path = Path("packages"),
    max_attempts: int = typer.Option(3, min=1),
    max_budget_usd: float | None = None,
    ledger_csv: Path | None = None,
) -> None:
    """Resume RUN_ID from a fresh checkout: skip finished slots, retry failures, dead-letter poison."""
    settings = Settings()
    try:
        summary, reasons, spent = _synth_run(
            run_id, db or Path(settings.db_path), packages, None, None, max_attempts,
            max_budget_usd, ledger_csv,
        )
    except ValueError as e:
        typer.echo(str(e), err=True)
        raise typer.Exit(2) from e
    typer.echo(f"resume {run_id}: {summary.skipped} finished slots skipped")
    _report_synth(run_id, summary, reasons, spent)


@app.command()
def ideate(
    run_id: int,
    candidates: int = typer.Option(3, min=1),
    out: Path = Path("ideation.json"),
    db: Path | None = None,
    model: str | None = None,
    base_url: str | None = None,
    max_budget_usd: float | None = None,
    ledger_csv: Path | None = None,
    workdir: Path = Path("workspaces"),
    max_tokens: int | None = typer.Option(None, min=1000, help="Cap on output tokens per call (a small model's "
                                          "per-minute limit counts it, so the default 8000 can be refused)."),
) -> None:
    """Propose N specs per DIVERSITY_OK slot; a deterministic critic keeps the novel ones.

    Every proposal is metered by the cost ledger; only the model's HTTP call is provider-specific.
    The JSON report carries the admitted specs and the exact reason each other one was dropped.
    """
    from codekiln.billing.ledger import BillingLedger, Budget, BudgetExceeded, Pricing
    from codekiln.synthesis.ideator import ideate as run_ideation
    from codekiln.synthesis.llm_router import LLMWriter, RouterError, http_post
    from codekiln.synthesis.models import SynthesisError

    settings = Settings()
    ledger_path = db or Path(settings.db_path)
    if not ledger_path.exists():
        typer.echo(f"No ledger at {ledger_path}. Run `codekiln run <repo>` first.", err=True)
        raise typer.Exit(2)
    try:
        config = _model_config(settings, base_url=base_url, model=model, max_tokens=max_tokens)
    except RouterError as e:
        typer.echo(str(e), err=True)
        raise typer.Exit(2) from e
    pricing = Pricing(settings.llm_input_usd_per_1k, settings.llm_output_usd_per_1k)
    bills = BillingLedger(ledger_csv or Path(settings.billing_ledger), pricing)
    budget = Budget(
        bills, run_id, settings.max_budget_usd if max_budget_usd is None else max_budget_usd,
        config.model, pricing,
    )
    con = connect(str(ledger_path))
    try:
        run = con.execute(
            "SELECT r.url, r.base_commit FROM factory_runs f JOIN repositories r"
            " ON r.id = f.repo_id WHERE f.id = ?", (run_id,),
        ).fetchone()
        if not run:
            typer.echo(f"run {run_id} not found in the ledger", err=True)
            raise typer.Exit(2)
        repo, base_commit = run
        from codekiln.pipeline import workspace_path
        from codekiln.synthesis.runner import build_plan

        checkout = workspace_path(repo, base_commit, workdir)
        workspace = checkout if checkout.is_dir() else None  # the writers send edits that apply to this checkout
        if workspace is None:
            typer.echo(f"warn: no checkout at {checkout}; the model must write raw diffs (rarely applies)", err=True)
        slots = con.execute(
            "SELECT c.id, p.plan_json FROM task_candidates c LEFT JOIN task_plans p"
            " ON p.candidate_id = c.id WHERE c.run_id = ? AND c.status = ? ORDER BY c.id",
            (run_id, State.DIVERSITY_OK.value),
        ).fetchall()
        writer = LLMWriter(config, post=budget.meter_post(http_post))
        reports: list[dict[str, object]] = []
        stopped = ""
        for cid, plan_json in slots:
            if not plan_json:
                continue
            budget.start_candidate(cid)
            try:
                budget.guard()
                report = json.loads(run_ideation(build_plan(plan_json, workspace), writer, n=candidates,
                                                 repo=repo, base_commit=base_commit).to_json())
            except BudgetExceeded as e:
                stopped = f"BUDGET_EXCEEDED: {e}"
                reports.append({"candidate_id": cid, "ok": False, "error": stopped})
                break
            except (SynthesisError, RouterError, ValueError) as e:  # one slot must not lose the rest
                report = {"ok": False, "error": f"{type(e).__name__}: {e}"}
            report["candidate_id"] = cid
            reports.append(report)
    finally:
        con.close()
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(reports, indent=2) + "\n", encoding="utf-8", newline="\n")
    typer.echo(f"run {run_id}: {len(reports)} slot report(s) -> {out}; ${bills.spent(run_id):.4f} spent")
    if stopped:
        typer.echo(f"stopped: {stopped}", err=True)
        raise typer.Exit(1)


def _polisher(allow_egress: list[str] | None) -> "Callable[[list[dict[str, str]]], str]":
    """Model call for the instruction polish; remote hosts need --allow-egress (the text is your own history)."""
    from codekiln.privacy import PrivacyError, check_egress
    from codekiln.synthesis.llm_router import RouterError, complete, http_post

    try:
        config = _model_config(Settings())
        check_egress(config.base_url, allow_egress or ())
    except (RouterError, PrivacyError) as e:
        typer.echo(f"--polish: {e}", err=True)
        raise typer.Exit(2) from e
    # ponytail: one short call per commit, not metered by the billing ledger; meter it if loops get big
    return lambda messages: complete(config, messages, http_post)


def _stage_commit(
    repo: Path, commit: str, out: Path, repo_url: str | None, license: str,
    polish: "Callable[[list[dict[str, str]]], str] | None" = None,
) -> tuple["FeatureSpec", Path]:
    import subprocess

    from codekiln.synthesis.emit import write_package
    from codekiln.synthesis.from_commit import base_of, draft_spec
    from codekiln.synthesis.polish import polish_instruction

    spec = draft_spec(repo, commit)
    if polish:
        spec, kept = polish_instruction(spec, polish)
        if kept:
            typer.echo(kept, err=True)
    url = repo_url or subprocess.run(
        ["git", "config", "--get", "remote.origin.url"], cwd=repo, capture_output=True, text=True, check=False,
    ).stdout.strip() or str(repo.resolve())
    return spec, write_package(out / spec.task, spec, repo_url=url, base_commit=base_of(repo, commit), license=license)


@app.command(name="from-commit")
def from_commit(
    repo: Path,
    commit: str,
    out: Path = Path("staging"),
    repo_url: str | None = typer.Option(None, help="URL the task container clones (default: REPO's origin)."),
    license: str = "NOASSERTION",
    polish: bool = typer.Option(False, help="Have the configured model rewrite instruction.md (gated, draft kept on failure)."),
    allow_egress: Annotated[list[str] | None, typer.Option(help="With --polish: a remote model host allowed to see the commit text.")] = None,
) -> None:
    """Draft a task from a real feature COMMIT in REPO (its parent is the base) and stage it for `verify`.

    The commit's non-test changes are the reference solution, its new tests the hidden tests. The Harbor
    gate (`codekiln verify OUT/<task>`) decides if it is valid. The instruction is built from the commit
    message and test names: read it before use. Use on history you own; a public feature is rejected
    by the contamination firewall.
    """
    from codekiln.synthesis.models import SynthesisError

    try:
        spec, task = _stage_commit(repo, commit, out, repo_url, license, _polisher(allow_egress) if polish else None)
    except (SynthesisError, OSError, ValueError) as e:
        typer.echo(f"from-commit failed: {e}", err=True)
        raise typer.Exit(2) from e
    typer.echo(f"{spec.task}: {len(spec.requirements)} REQ, {len(spec.f2p)} F2P, {spec.difficulty} -> {task}")
    typer.echo(f"next: codekiln verify {task}   (Harbor decides; review instruction.md first)")


@app.command()
def watch(
    repo: Path,
    out: Path = Path("staging"),
    branch: str = "HEAD",
    state: Annotated[Path | None, typer.Option(help="Cursor file (default: OUT/.watch): the last commit seen.")] = None,
    repo_url: str | None = typer.Option(None, help="URL the task container clones (default: REPO's origin)."),
    license: str = "NOASSERTION",
    polish: bool = typer.Option(False, help="Have the configured model rewrite each instruction.md (gated)."),
    allow_egress: Annotated[list[str] | None, typer.Option(help="With --polish: a remote model host allowed to see the commit text.")] = None,
) -> None:
    """One pass of the PR-to-benchmark loop: stage a task for each new first-parent commit on BRANCH.

    Run it from cron or CI. Commits that are not a feature with tests are skipped with the reason; the
    cursor advances past them so they are not retried. The first run stages only the tip. Staged tasks
    still need `codekiln verify`: the Harbor gate decides validity, not this command.
    """
    from codekiln.synthesis.from_commit import new_commits
    from codekiln.synthesis.models import SynthesisError

    cursor = state or out / ".watch"
    polisher = _polisher(allow_egress) if polish else None
    try:
        since = cursor.read_text(encoding="utf-8").strip() if cursor.exists() else None
        shas = new_commits(repo, since or None, branch)
    except (SynthesisError, OSError) as e:
        typer.echo(f"watch failed: {e}", err=True)
        raise typer.Exit(2) from e
    staged = 0
    for sha in shas:
        try:
            spec, task = _stage_commit(repo, sha, out, repo_url, license, polisher)
            typer.echo(f"{sha[:12]} staged {spec.task} -> {task}")
            staged += 1
        except (SynthesisError, OSError, ValueError) as e:
            typer.echo(f"{sha[:12]} skipped: {e}")
    if shas:
        cursor.parent.mkdir(parents=True, exist_ok=True)
        cursor.write_text(shas[-1] + "\n", encoding="utf-8", newline="\n")
    typer.echo(f"{len(shas)} new commit(s), {staged} staged; next: codekiln verify <task>")


@app.command()
def solve(
    packages: list[Path],
    attempts: int = typer.Option(3, min=1),
    model: str | None = None,
    base_url: str | None = None,
    out: Path = Path("solve_report.json"),
    work: Path = Path("runs/solve"),
    workdir: Path = Path("workspaces"),
    max_budget_usd: float | None = None,
    ledger_csv: Path | None = None,
) -> None:
    """Measure a model's solve rate on PACKAGES with the key kept on the host.

    The model sees only instruction.md and the repo at the base commit; the hardened verifier container
    grades its diff. Needs Docker. One-shot, so the rate is a lower bound on what an agent would score.
    """
    from codekiln.billing.ledger import BillingLedger, Budget, BudgetExceeded, Pricing
    from codekiln.evaluation.host_solver import Grade, LLMSolver, solve_package
    from codekiln.pipeline import checkout_for_package
    from codekiln.synthesis.llm_router import RouterError, http_post
    from codekiln.validation.verifier_sandbox import verify_in_separate_container

    settings = Settings()
    try:
        config = _model_config(settings, base_url=base_url, model=model)
    except RouterError as e:
        typer.echo(str(e), err=True)
        raise typer.Exit(2) from e
    pricing = Pricing(settings.llm_input_usd_per_1k, settings.llm_output_usd_per_1k)
    bills = BillingLedger(ledger_csv or Path(settings.billing_ledger), pricing)
    budget = Budget(bills, 0, settings.max_budget_usd if max_budget_usd is None else max_budget_usd,
                    config.model, pricing)
    results, stopped = [], ""
    for package in packages:
        checkout = checkout_for_package(package, workdir)
        if checkout is None:
            typer.echo(f"{package.name}: cannot check out the base commit; skipped", err=True)
            continue

        def grade(diff: str, w: Path, package: Path = package) -> Grade:
            r = verify_in_separate_container(package, diff, w)
            return Grade(r.reward, r.diff_allowed)

        try:
            budget.guard()
            res = solve_package(package, config.model,
                                LLMSolver(config, checkout, budget.meter_post(http_post)), grade, work, attempts)
        except BudgetExceeded as e:
            stopped = str(e)
            break
        results.append(res.to_dict())
        typer.echo(f"{package.name}: {res.passed}/{len(res.attempts)} solved by {config.model}")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8", newline="\n")
    typer.echo(f"-> {out}; ${bills.spent(0):.4f} spent")
    if stopped:
        typer.echo(f"stopped: {stopped}", err=True)
        raise typer.Exit(1)


@app.command(name="test-critic")
def test_critic(
    package: Path,
    run_id: int,
    alternatives: int = typer.Option(1, min=1),
    work: Path = Path("critic-work"),
    workdir: Path = Path("workspaces"),
    out: Path = Path("test_critic.json"),
    db: Path | None = None,
    model: str | None = None,
    base_url: str | None = None,
    max_budget_usd: float | None = None,
    ledger_csv: Path | None = None,
) -> None:
    """Stress PACKAGE's F2P suite with N independently written correct solutions.

    The model only proposes a patch. The critic executes it in a copied Harbor task; a correct
    patch that scores below 1.0 is recorded as a signal that the tests may be too narrow (or the
    alternative wrong): review it, nothing is gated on it.
    """
    from codekiln.billing.ledger import BillingLedger, Budget, BudgetExceeded, Pricing
    from codekiln.synthesis.llm_router import RouterError, http_post
    from codekiln.validation import test_critic as critic
    from codekiln.validation.verify import find_candidate

    settings = Settings()
    db_path = db or Path(settings.db_path)
    if not db_path.exists():
        typer.echo(f"No ledger at {db_path}. Run `codekiln run <repo>` first.", err=True)
        raise typer.Exit(2)
    try:
        config = _model_config(settings, base_url=base_url, model=model)
    except RouterError as e:
        typer.echo(str(e), err=True)
        raise typer.Exit(2) from e
    pricing = Pricing(settings.llm_input_usd_per_1k, settings.llm_output_usd_per_1k)
    bills = BillingLedger(ledger_csv or Path(settings.billing_ledger), pricing)
    budget = Budget(
        bills, run_id, settings.max_budget_usd if max_budget_usd is None else max_budget_usd,
        config.model, pricing,
    )
    con = connect(str(db_path))
    try:
        budget.start_candidate(find_candidate(con, package) or 0)
    finally:
        con.close()
    from codekiln.pipeline import checkout_for_package

    workspace = checkout_for_package(package, workdir)
    if workspace is None:
        typer.echo("warn: no checkout of the repo; the model must write a raw diff (rarely applies)", err=True)
    writer = critic.LLMAlternativeWriter(config, post=budget.meter_post(http_post), workspace=workspace)
    try:
        budget.guard()
        result = critic.critique_tests(package, work, writer, alternatives=alternatives)
    except BudgetExceeded as e:
        typer.echo(f"stopped: BUDGET_EXCEEDED: {e}", err=True)
        raise typer.Exit(1) from e
    except critic.CriticError as e:
        typer.echo(str(e), err=True)
        raise typer.Exit(2) from e
    critic.write_report(out, result)
    typer.echo(
        f"{package.name}: {sum(a.passed for a in result.alternatives)}/{alternatives}"
        f" alternative(s) passed; ${bills.spent(run_id):.4f} spent -> {out}"
    )
    for reason in result.reasons:
        typer.echo(f"  reject: {reason}", err=True)
    if not result.ok:
        raise typer.Exit(1)


@app.command(name="blind-read")
def blind_read(package: Path, out: Path | None = None) -> None:
    """Dry-run the blind reader on PACKAGE's agent-visible instruction."""
    from codekiln.validation.blind_reader import lint_package

    report = lint_package(package)
    dst = out or package / "blind_reader.json"
    dst.write_text(report.to_json(), encoding="utf-8", newline="\n")
    typer.echo(f"{package.name}: {'BLIND_READER_OK' if report.ok else 'rejected'} -> {dst}")
    if not report.ok:
        for p in report.problems:
            typer.echo(f"  {p}", err=True)
        raise typer.Exit(1)


@app.command()
def calibrate(
    receipt: Path,
    db: Path | None = None,
    out: Path = Path("calibration.json"),
) -> None:
    """Compare the planner's L1/L2/L3 guess with measured solve rates from an eval receipt.

    Writes calibration.json (per-task heuristic vs observed, plus a learned remap) that
    `run --calibration` / `factory --calibration` feed back into the difficulty dial.
    """
    from codekiln.evaluation.calibration import calibrate as run_calibration
    from codekiln.evaluation.calibration import learn_remap, write_calibration
    from codekiln.evaluation.eval_runner import EvalError, read_receipt

    try:
        eval_receipt = read_receipt(receipt)
    except (OSError, ValueError, EvalError) as e:
        typer.echo(f"cannot read {receipt}: {e}", err=True)
        raise typer.Exit(2) from e
    heuristics: dict[str, str] = {}
    ledger = db or Path(Settings().db_path)
    if ledger.exists():
        con = connect(str(ledger))
        try:
            for cid_path, difficulty in con.execute(
                "SELECT p.package_path, c.difficulty FROM task_candidates c"
                " JOIN task_plans p ON p.candidate_id = c.id"
                " WHERE p.package_path IS NOT NULL AND c.difficulty IS NOT NULL"
            ):
                heuristics[Path(cid_path).name] = difficulty
        finally:
            con.close()
    cals = run_calibration(eval_receipt, heuristics)
    remap = learn_remap(cals)
    write_calibration(out, cals, remap)
    typer.echo(f"{len(cals)} task(s) calibrated, remap {remap or 'none yet'} -> {out}")
    for c in cals:
        flag = "" if c.discriminates else "  (does not separate models)"
        if c.inverted:
            flag += "  (INVERTED: stronger models do worse; check the task)"
        typer.echo(f"  {c.task}: guessed {c.heuristic or '?'}, observed {c.observed}"
                   f" ({c.solved}/{c.models} solved){flag}")


@app.command()
def firewall(
    package: Path,
    corpus: Annotated[list[Path], typer.Option(help="Later checkout(s) of the repo to search; repeatable.")],
    out: Path | None = None,
) -> None:
    """Flag PACKAGE if a later release of the repo already has the feature it introduces."""
    from codekiln.validation.firewall import check

    missing = [c for c in corpus if not c.is_dir()]
    if missing:
        typer.echo(f"corpus is not a directory: {', '.join(str(m) for m in missing)}", err=True)
        raise typer.Exit(2)
    try:
        report = check(package, corpus)
    except OSError as e:
        typer.echo(f"firewall failed: {e}", err=True)
        raise typer.Exit(2) from e
    dst = out or package / "firewall.json"
    dst.write_text(report.to_json(), encoding="utf-8", newline="\n")
    typer.echo(f"{package.name}: {'clear' if report.ok else 'CONTAMINATED'}"
               f" ({len(report.markers)} marker(s), {len(report.hits)} hit(s)) -> {dst}")
    for hit in report.hits[:10]:
        typer.echo(f"  {hit.marker} already in {hit.file}:{hit.line}", err=True)
    for n in report.near[:10]:  # warnings only: a similar name is not proof, a person decides
        typer.echo(f"  NEAR {n.marker} looks like {n.similar_to} in {n.file}:{n.line}", err=True)
    if not report.ok:
        raise typer.Exit(1)


def _propose_extra_mutants(
    settings: Settings,
    package: Path,
    work: Path,
    workdir: Path,
    adversarial: int,
    run_id: int | None,
    ledger_csv: Path | None,
    model: str | None,
    base_url: str | None,
) -> tuple[Any, ...]:
    from codekiln.billing.ledger import BudgetExceeded
    from codekiln.pipeline import checkout_for_package
    from codekiln.synthesis.llm_router import RouterError, http_post
    from codekiln.validation import adversarial as adv
    from codekiln.validation.verify import find_candidate

    if run_id is None:
        typer.echo("--run-id is required when --adversarial is used (for metering)", err=True)
        raise typer.Exit(2)
    db = Path(settings.db_path)
    if not db.exists():
        typer.echo(f"No ledger at {db}. Run `codekiln run <repo>` first.", err=True)
        raise typer.Exit(2)
    config, _, budget = _metered_setup(settings, run_id, model=model, base_url=base_url, ledger_csv=ledger_csv)
    with closing(connect(str(db))) as con:
        budget.start_candidate(find_candidate(con, package) or 0)
    workspace = checkout_for_package(package, workdir)
    if workspace is None:
        typer.echo("warn: no checkout of the repo; the model must write a raw diff (rarely applies)", err=True)
    writer = adv.LLMAdversarialWriter(config, post=budget.meter_post(http_post), workspace=workspace)
    try:
        budget.guard()
        mutants, rejected = adv.propose_mutants(
            (package / "instruction.md").read_text(encoding="utf-8"),
            (package / "solution" / "reference.diff").read_text(encoding="utf-8"),
            writer, n=adversarial,
        )
    except BudgetExceeded as e:
        typer.echo(f"stopped: BUDGET_EXCEEDED: {e}", err=True)
        raise typer.Exit(1) from e
    except (adv.AdversarialError, RouterError, OSError) as e:
        typer.echo(f"adversarial proposal failed: {e}", err=True)
        raise typer.Exit(2) from e
    adv.report_rejected(rejected, work / package.name / "adversarial_rejected.json")
    for reason in rejected:
        typer.echo(f"  skipped mutant: {reason}", err=True)
    return tuple(mutants)


@app.command()
def probe(
    package: Path,
    work: Path = Path("runs/probes"),
    workdir: Path = Path("workspaces"),
    out: Path | None = None,
    threshold: float | None = None,
    adversarial: int = typer.Option(0, min=0),
    run_id: int | None = None,
    ledger_csv: Path | None = None,
    model: str | None = None,
    base_url: str | None = None,
    concurrency: int | None = typer.Option(None, min=1),
) -> None:
    """Run mutation probes on PACKAGE; --adversarial N adds model-written wrong solutions."""
    from codekiln.validation.mutation_probe import Mutant, probe_package, write_dossier

    settings = Settings()
    extra: tuple[Mutant, ...] = (
        _propose_extra_mutants(settings, package, work, workdir, adversarial, run_id, ledger_csv, model, base_url)
        if adversarial else ()
    )
    try:
        d = probe_package(
            package, work,
            threshold=settings.mutant_kill_threshold if threshold is None else threshold,
            extra_mutants=extra, concurrency=concurrency,
        )
    except (OSError, ValueError) as e:
        typer.echo(f"probe failed: {e}", err=True)
        raise typer.Exit(2) from e
    dst = out or package / "mutation_dossier.json"
    write_dossier(dst, d)
    typer.echo(
        f"{package.name}: {len(d.probes)} probes, semantic kill {d.semantic_kill_rate:.0%}"
        f" (min {d.threshold:.0%}) -> {dst}"
    )
    for p in d.probes:
        typer.echo(f"  {p.name:>20} {'killed' if p.killed else 'SURVIVED'} reward={p.reward}")
    if not d.ok:
        for reason in d.reasons:
            typer.echo(f"  FAIL: {reason}", err=True)
        raise typer.Exit(1)


def _propose_extra_cheats(
    settings: Settings,
    package: Path,
    extra: int,
    run_id: int | None,
    ledger_csv: Path | None,
    model: str | None,
    base_url: str | None,
) -> tuple[Any, ...]:
    from codekiln.billing.ledger import BudgetExceeded
    from codekiln.synthesis.llm_router import RouterError, http_post
    from codekiln.validation.red_team import LLMCheatWriter, RedTeamError, propose_cheats
    from codekiln.validation.verify import find_candidate

    if run_id is None:
        typer.echo("--run-id is required when --extra is used (for metering)", err=True)
        raise typer.Exit(2)
    db = Path(settings.db_path)
    if not db.exists():
        typer.echo(f"No ledger at {db}. Run `codekiln run <repo>` first.", err=True)
        raise typer.Exit(2)
    config, _, budget = _metered_setup(settings, run_id, model=model, base_url=base_url, ledger_csv=ledger_csv)
    with closing(connect(str(db))) as con:
        budget.start_candidate(find_candidate(con, package) or 0)
    writer = LLMCheatWriter(config, post=budget.meter_post(http_post))
    try:
        budget.guard()
        extra_attacks, rejected = propose_cheats(
            (package / "instruction.md").read_text(encoding="utf-8"), writer, n=extra
        )
    except BudgetExceeded as e:
        typer.echo(f"stopped: BUDGET_EXCEEDED: {e}", err=True)
        raise typer.Exit(1) from e
    except (RedTeamError, RouterError, OSError) as e:
        typer.echo(f"red-team proposal failed: {e}", err=True)
        raise typer.Exit(2) from e
    for reason in rejected:
        typer.echo(f"  skipped cheat: {reason}", err=True)
    return extra_attacks


@app.command(name="red-team")
def red_team(
    package: Path,
    work: Path = Path("runs/red_team"),
    out: Path | None = None,
    extra: int = typer.Option(0, min=0),
    run_id: int | None = None,
    ledger_csv: Path | None = None,
    model: str | None = None,
    base_url: str | None = None,
    concurrency: int | None = typer.Option(None, min=1),
) -> None:
    """Run red-team cheat attacks on PACKAGE in Harbor; block if any cheat scores."""
    from codekiln.validation.red_team import (
        Attack,
        RedTeamError,
        red_team_package,
        write_red_team_report,
    )

    settings = Settings()
    extra_attacks: tuple[Attack, ...] = (
        _propose_extra_cheats(settings, package, extra, run_id, ledger_csv, model, base_url)
        if extra else ()
    )
    try:
        report_obj = red_team_package(package, work, extra_attacks=extra_attacks, concurrency=concurrency)
    except (RedTeamError, OSError, ValueError) as e:
        typer.echo(f"red-team failed: {e}", err=True)
        raise typer.Exit(2) from e
    dst = write_red_team_report(out or package / "red_team_report.json", report_obj)
    typer.echo(
        f"{package.name}: {'OK (all cheats blocked)' if report_obj.ok else 'BLOCKED'}"
        f" ({len(report_obj.attacks)} attacks) -> {dst}"
    )
    for atk in report_obj.attacks:
        typer.echo(f"  {atk.name:>20} {'SCORED' if atk.scored else 'blocked'} reward={atk.reward}")
    if not report_obj.ok:
        for reason in report_obj.reasons:
            typer.echo(f"  FAIL: {reason}", err=True)
        raise typer.Exit(1)


@app.command()
def scrub(task: Path, out: Path | None = None) -> None:
    """Audit a staged Harbor task against the anti-gaming policy (writes security_audit.json)."""
    from codekiln.packaging.scrubber import audit_task, write_audit

    try:
        audit = audit_task(task)
    except (OSError, ValueError) as e:
        typer.echo(f"scrub failed: {e}", err=True)
        raise typer.Exit(2) from e
    dst = write_audit(out or task / "security_audit.json", audit)
    typer.echo(f"{task.name}: {'SCRUBBED' if audit.ok else 'blocked'} -> {dst}")
    if not audit.ok:
        for reason in audit.reasons:
            typer.echo(f"  {reason}", err=True)
        raise typer.Exit(1)


@app.command()
def package(
    staging: Path,
    dest: Path,
    model: str = "codekiln",
    cost_usd: float = 0.0,
    gates_ok: bool = typer.Option(
        False, "--gates-ok/--no-gates-ok",
        help="Caller asserts the execution gates passed; without it nothing is promoted.",
    ),
    spec_sha256: str = "",
    candidate_id: int | None = None,
    run_id: int | None = None,
    db: Path | None = None,
) -> None:
    """Seal a staged task (receipt + manifest) and promote it atomically to DEST."""
    import hashlib

    from codekiln.packaging.packager import PackageRejected, PackageSpec, promote
    from codekiln.packaging.scrubber import audit_task
    from codekiln.states import State

    ledger = db or Path(Settings().db_path)
    if candidate_id is None and run_id is not None and ledger.exists():
        with connect(str(ledger)) as con:
            row = con.execute(
                "SELECT c.id FROM task_candidates c JOIN task_plans p ON p.candidate_id = c.id"
                " WHERE c.run_id = ? AND p.package_path LIKE ? ORDER BY c.id LIMIT 1",
                (run_id, f"%{staging.name}%"),
            ).fetchone()
            if row:
                candidate_id = int(row[0])
    try:
        audit = audit_task(staging)
        placed = promote(
            staging, dest,
            PackageSpec(staging.name, model, cost_usd, gates_ok, spec_sha256=spec_sha256),
            audit,
        )
    except (PackageRejected, OSError, ValueError) as e:
        typer.echo(f"package blocked: {e}", err=True)
        raise typer.Exit(1) from e
    manifest = hashlib.sha256((placed / "manifest.sha256").read_bytes()).hexdigest()
    if ledger.exists() and candidate_id is not None:
        with connect(str(ledger)) as con:
            con.execute(
                "UPDATE task_candidates SET status = ? WHERE id = ?",
                (State.SCRUBBED.value, candidate_id),
            )
            con.execute(
                "UPDATE task_candidates SET status = ?, package_sha256 = ? WHERE id = ?",
                (State.PACKAGED.value, manifest, candidate_id),
            )
            # A promoted package is the resume key for eval/resume on a fresh checkout.
            con.execute(
                "UPDATE task_plans SET package_path = ? WHERE candidate_id = ?",
                (str(placed), candidate_id),
            )
    typer.echo(f"{placed} -> PACKAGED (manifest {manifest[:12]})")


@contextmanager
def _storage_errors(operation: str) -> Iterator[None]:
    from codekiln.storage import StorageError

    try:
        yield
    except StorageError as e:
        typer.echo(f"{operation}: {e}", err=True)
        raise typer.Exit(2) from None
    # SDK errors can contain request details supplied by the endpoint.
    except Exception as e:  # noqa: BLE001
        typer.echo(f"{operation} failed ({type(e).__name__})", err=True)
        raise typer.Exit(2) from None


@app.command()
def publish(
    packages: list[Path],
    to: Annotated[str, typer.Option("--to")],
    endpoint_url: str | None = None,
) -> None:
    """Publish sealed task packages to an S3-compatible bucket."""
    from codekiln.storage import open_s3, upload_package

    with _storage_errors("publish"):
        store = open_s3(to, endpoint_url)
        for package in packages:
            upload_package(store, package)
            typer.echo(f"Published {package.name}")


@app.command()
def fetch(
    name: str,
    source: Annotated[str, typer.Option("--from")],
    dest: Annotated[Path, typer.Option()],
) -> None:
    """Fetch and verify a sealed task package from an S3-compatible bucket."""
    from codekiln.storage import download_package, open_s3

    with _storage_errors("fetch"):
        download_package(open_s3(source), name, dest)
        typer.echo(f"Fetched {name} to {dest}")


@app.command()
def verify(
    package: Path,
    work: Path = Path("runs/verify"),
    db: Path | None = None,
    candidate_id: int | None = None,
    runs: int = 3,
    concurrency: int | None = typer.Option(None, min=1),
) -> None:
    """Run the 3-state gate on PACKAGE with Harbor (nop x N+1, oracle x N)."""
    from codekiln.validation import harbor_runner
    from codekiln.validation.verify import VerificationError, find_candidate, verify_package

    ledger = db or Path(Settings().db_path)
    if candidate_id is None and ledger.exists():
        with connect(str(ledger)) as con:
            candidate_id = find_candidate(con, package)

    def run(task: Path, out: Path, agent: str) -> object:
        return harbor_runner.run(task, out, agent, concurrency)

    try:
        result = verify_package(
            package, work, runs=runs, db=ledger, candidate_id=candidate_id, run=run,
        )
    except (VerificationError, OSError, ValueError) as e:
        typer.echo(f"verify failed: {e}", err=True)
        raise typer.Exit(2) from e
    typer.echo(
        f"{package.name}: {result.state.value} p2p={len(result.p2p)}"
        f" quarantined={len(result.quarantined)} trials={result.trials}"
    )
    if result.reason:
        typer.echo(f"  {result.reason}", err=True)
    if not result.ok:
        raise typer.Exit(1)


@app.command(name="spec-check")
def spec_check(spec: Path, out: Path | None = None) -> None:
    """Validate a synthesizer FeatureSpec (JSON) and write its RTM map.

    This is the contract writers (LLMs, fixtures) must satisfy: docs/SYNTHESIS.md.
    """
    from codekiln.synthesis.models import SynthesisError, load_spec, validate
    from codekiln.synthesis.rtm import write_map

    dst = out or spec.with_name("rtm_map.json")
    try:
        s = load_spec(spec)
        validate(s)
        m = write_map(dst, s)
    except (OSError, SynthesisError) as e:
        typer.echo(f"spec rejected: {e}", err=True)
        raise typer.Exit(1) from e
    typer.echo(f"{s.task}: {len(s.requirements)} REQ, {len(s.f2p)} F2P -> {dst}")
    if not m.ok:
        for p in m.problems:
            typer.echo(f"  RTM: {p}", err=True)
        raise typer.Exit(1)


@app.command(name="eval")
def eval_(
    packages: list[Path],
    model: Annotated[list[str] | None, typer.Option("--model")] = None,
    work: Path = Path("runs/eval"),
    out: Path = Path("eval_receipt.json"),
    db: Path | None = None,
) -> None:
    """Blind-evaluate PACKAGES with 2+ Harbor agents; write eval_receipt.json."""
    from codekiln.evaluation.eval_runner import EvalError, record_rows, run_eval, write_receipt

    models = model or ["claude-code", "codex"]
    try:
        r = run_eval(packages, models, work)
    except (EvalError, OSError, ValueError) as e:
        typer.echo(f"eval failed: {e}", err=True)
        raise typer.Exit(2) from e
    write_receipt(out, r)
    for row in r.rows:
        typer.echo(
            f"{row.task:>24} {row.model_id:<12} reward={row.reward} resolved={row.resolved}"
            f" bloat={row.bloat_ratio} blast={row.blast_radius} ${row.usd_per_solve}"
        )
    for task in r.weak:
        typer.echo(f"  weak discriminator: {task} (every model solved it, or none did)", err=True)
    ledger = db or Path(Settings().db_path)
    if ledger.exists():
        with connect(str(ledger)) as con:
            typer.echo(f"recorded {record_rows(con, r)} scorecard rows in {ledger}")
    if not r.ok:
        raise typer.Exit(1)


@app.command(name="blind-panel")
def blind_panel(
    package: Path,
    model: Annotated[list[str] | None, typer.Option("--model")] = None,
    work: Path = Path("runs/panel"),
    out: Path = Path("ambiguity_report.json"),
) -> None:
    """Have 2-3 blind agents solve PACKAGE; report spec ambiguities from their disagreement."""
    from codekiln.evaluation.blind_panel import PanelError, run_panel, write_report

    models = model or ["claude-code", "codex"]
    try:
        result = run_panel(package, models, work)
    except (PanelError, OSError, ValueError) as e:
        typer.echo(f"blind panel failed: {e}", err=True)
        raise typer.Exit(2) from e
    write_report(out, result)
    typer.echo(
        f"{package.name}: {len(result.answers)} solver(s),"
        f" {len(result.ambiguities)} ambiguity(ies) -> {out}"
    )
    for answer in result.answers:
        typer.echo(f"  {answer.model}: reward={answer.reward} signatures={answer.signatures}")
    if result.feedback:
        typer.echo("spec feedback:", err=True)
        for line in result.feedback.splitlines():
            typer.echo(f"  {line}", err=True)
        raise typer.Exit(1)


@app.command(name="revise-spec")
def revise_spec(spec: Path, report: Path, out: Path) -> None:
    """Fold an ambiguity report's questions back into SPEC and re-check the static gates."""
    from codekiln.evaluation.blind_panel import apply_feedback, read_report
    from codekiln.synthesis.models import SynthesisError, load_spec

    try:
        revised = apply_feedback(load_spec(spec), read_report(report))
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(revised.to_dict(), indent=2) + "\n", encoding="utf-8", newline="\n")
    except (OSError, SynthesisError, ValueError) as e:
        typer.echo(f"spec revision failed: {e}", err=True)
        raise typer.Exit(2) from e
    typer.echo(f"{revised.task}: {len(revised.requirements)} REQ -> {out}")


@app.command()
def report(
    run_id: int,
    db: Path = Path("codekiln.sqlite"),
    packages: Path = Path("packages"),
    matrix: Path = Path("variation_matrix.json"),
    out: Path = Path("reports/factory_report.html"),
    decisions: Path | None = None,
    ledger_csv: Path | None = None,
    solves: Path = Path("samples/solve"),
) -> None:
    """Build the static HTML dashboard for RUN_ID (one offline file, no JS).

    DECISIONS is the factory's orchestrator_decisions.json; LEDGER_CSV the billing ledger. Both feed the
    per-task agent trace and are optional. SOLVES is a folder of `codekiln solve` reports (solve_*.json).
    """
    from codekiln.db import connect
    from codekiln.evaluation.report_builder import build_report

    if not db.exists():
        typer.echo(f"No ledger at {db}. Run `codekiln run <repo>` first.", err=True)
        raise typer.Exit(2)
    try:
        html = build_report(connect(str(db)), run_id, packages if packages.is_dir() else None, matrix,
                            decisions, ledger_csv, solves)
    except ValueError as e:
        typer.echo(str(e), err=True)
        raise typer.Exit(2) from e
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(html, encoding="utf-8", newline="\n")
    typer.echo(f"Wrote {out}")


@app.command()
def matrix(
    tasks: list[Path],
    out: Path = Path("variation_matrix.json"),
    work: Path = Path("runs/matrix"),
    concurrency: int | None = typer.Option(None, min=1),
) -> None:
    """Cross-task oracle matrix over TASKS (Harbor task dirs): proves they ask for different behaviour."""
    from codekiln.evaluation.variation_matrix import run_matrix
    from codekiln.validation import harbor_runner

    def runner(dataset: Path) -> dict[str, float | None]:
        return harbor_runner.run(dataset, work / "jobs", "oracle", concurrency)

    m = run_matrix([t.resolve() for t in tasks], work, runner)
    out.write_text(json.dumps(m, indent=2), encoding="utf-8", newline="\n")
    for name, row in zip(m["tasks"], m["reward"], strict=True):
        typer.echo(f"{name:>24} " + " ".join("  -- " if r is None else f"{r:5.2f}" for r in row))
    typer.echo(f"distinct={m['distinct']} overlaps={len(m['overlaps'])} broken={m['broken']} -> {out}")
    if not m["distinct"]:
        raise typer.Exit(1)


@app.command(name="verify-isolated")
def verify_isolated(
    package: Path,
    diff: Path | None = None,
    trial_dir: Path | None = None,
    oracle: bool = typer.Option(False, "--oracle", help="Grade package/solution/reference.diff."),
    work: Path = Path("runs/verifier"),
    out: Path | None = None,
    image: str | None = None,
    timeout_s: int | None = None,
) -> None:
    """Grade only an agent diff in a fresh, network-isolated verifier container."""
    from codekiln.validation.verifier_sandbox import (
        VerifierError,
        extract_agent_diff,
        verify_in_separate_container,
        write_verifier_receipt,
    )

    try:
        if oracle:
            agent_diff = (package / "solution" / "reference.diff").read_text(encoding="utf-8")
        elif diff is not None:
            agent_diff = diff.read_text(encoding="utf-8")
        elif trial_dir is not None:
            agent_diff = extract_agent_diff(trial_dir)
        else:
            typer.echo("Pass --diff, --trial-dir, or --oracle", err=True)
            raise typer.Exit(2)
        res = verify_in_separate_container(
            package, agent_diff, work, image=image, timeout_s=timeout_s
        )
    except (VerifierError, OSError, ValueError) as e:
        typer.echo(f"isolated verify failed: {e}", err=True)
        raise typer.Exit(2) from e

    dst = write_verifier_receipt(out or package / "verifier_receipt.json", res)
    typer.echo(
        f"{package.name}: reward={res.reward} allowed={res.diff_allowed}"
        f" isolated={res.container_isolated} -> {dst}"
    )
    if res.blocked_reason:
        typer.echo(f"  blocked: {res.blocked_reason}", err=True)
    if not res.ok:
        raise typer.Exit(1)


@app.command(name="fleet-run")
def fleet_run(
    tasks: list[Path],
    backend: str | None = None,
    agent: str = "oracle",
    concurrency: int = typer.Option(8, min=1),
    timeout_s: int = typer.Option(900, min=1),
    out: Path = Path("runs/fleet"),
    receipt: Path | None = None,
) -> None:
    """Dispatch Harbor trials across TASKS on docker, modal, or daytona sandbox backends."""
    from codekiln.validation.cloud_fleet import FleetConfig, FleetError, parse_backend, run_fleet

    chosen = parse_backend(backend or Settings().sandbox_backend)
    cfg = FleetConfig(backend=chosen, concurrency=concurrency, timeout_s=timeout_s)
    try:
        res = run_fleet(tasks, out, agent=agent, config=cfg)
    except (FleetError, OSError, ValueError) as e:
        typer.echo(f"fleet-run failed: {e}", err=True)
        raise typer.Exit(2) from e
    dst = receipt or out / "fleet_receipt.json"
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_text(res.to_json(), encoding="utf-8", newline="\n")
    for name, rew in res.rewards.items():
        typer.echo(f"  {name:>28} backend={res.backend} reward={rew}")
    if res.crashed:
        typer.echo(f"  crashed ({len(res.crashed)}): {list(res.crashed)}", err=True)
        raise typer.Exit(1)
