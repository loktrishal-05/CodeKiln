"""Run status for operators and scripts: where each candidate is, why rejections happened, and what was spent.

Everything is read from the run ledger (SQLite) and the billing ledger (CSV); nothing here changes either one.
"""
import csv
import sqlite3
from pathlib import Path
from typing import Any


def latest_run_id(con: sqlite3.Connection) -> int | None:
    row = con.execute("SELECT MAX(id) FROM factory_runs").fetchone()
    return None if row is None or row[0] is None else int(row[0])


def spend(ledger_csv: Path | None, run_id: int) -> dict[str, Any]:
    """Allocation, paid calls, tokens and USD debited for RUN_ID, from the billing CSV (zeros when absent)."""
    out = {"allocated_usd": 0.0, "spent_usd": 0.0, "calls": 0, "tokens_in": 0, "tokens_out": 0}
    if ledger_csv is None or not ledger_csv.is_file():
        return out
    with ledger_csv.open(newline="", encoding="utf-8") as f:
        for r in csv.DictReader(f):
            if r.get("run_id") != str(run_id):
                continue
            if r.get("event") == "BUDGET_ALLOCATION":
                out["allocated_usd"] += float(r.get("amount_usd") or 0)
            elif r.get("event") == "LLM_DEBIT":
                out["spent_usd"] += float(r.get("amount_usd") or 0)
                out["calls"] += 1
                out["tokens_in"] += int(r.get("tokens_in") or 0)
                out["tokens_out"] += int(r.get("tokens_out") or 0)
    out["remaining_usd"] = round(max(out["allocated_usd"] - out["spent_usd"], 0.0), 6)
    return out


def run_status(con: sqlite3.Connection, run_id: int, ledger_csv: Path | None = None) -> dict[str, Any]:
    run = con.execute(
        "SELECT f.id, f.slots, r.url, r.base_commit FROM factory_runs f JOIN repositories r"
        " ON r.id = f.repo_id WHERE f.id = ?", (run_id,),
    ).fetchone()
    if run is None:
        raise ValueError(f"run {run_id} not found in the ledger")
    by_status = {str(s): int(n) for s, n in con.execute(
        "SELECT status, COUNT(*) FROM task_candidates WHERE run_id = ? GROUP BY status", (run_id,))}
    rejected = [{"candidate_id": int(i), "category": c, "difficulty": d, "reason": why} for i, c, d, why in con.execute(
        "SELECT id, category, difficulty, rejection_reason FROM task_candidates"
        " WHERE run_id = ? AND rejection_reason IS NOT NULL ORDER BY id", (run_id,))]
    total = sum(by_status.values())
    packaged = by_status.get("PACKAGED", 0)
    return {
        "run_id": int(run[0]), "repo": run[2], "base_commit": run[3], "slots": int(run[1] or 0),
        "candidates": total, "packaged": packaged, "rejected": len(rejected),
        "in_progress": total - packaged - len(rejected),
        "by_status": by_status, "rejections": rejected, "spend": spend(ledger_csv, run_id),
    }


def render(s: dict[str, Any]) -> str:
    sp = s["spend"]
    lines = [
        f"run {s['run_id']}: {s['repo']} @ {str(s['base_commit'])[:12]}",
        (f"  candidates {s['candidates']}: {s['packaged']} packaged, {s['rejected']} rejected, "
         f"{s['in_progress']} in progress"),
    ]
    lines += [f"    {n:>3}  {st}" for st, n in sorted(s["by_status"].items(), key=lambda kv: -kv[1])]
    for r in s["rejections"]:
        lines.append(f"  rejected #{r['candidate_id']} {r['category']} {r['difficulty']}: {r['reason']}")
    lines.append(f"  spend ${sp['spent_usd']:.4f} of ${sp['allocated_usd']:.2f} "
                 f"({sp['calls']} calls, {sp['tokens_in']} in / {sp['tokens_out']} out tokens)")
    return "\n".join(lines)
