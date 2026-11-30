import json
from pathlib import Path

from typer.testing import CliRunner

from codekiln.cli import app
from codekiln.db import connect
from codekiln.status import latest_run_id, render, run_status, spend


def _db(tmp_path: Path) -> Path:
    path = tmp_path / "l.sqlite"
    con = connect(str(path))
    con.execute("INSERT INTO repositories (url, base_commit) VALUES ('https://github.com/pallets/click', 'cf19179e8e2fd54c601378cec9e0d21bb12b6fb1')")
    con.execute("INSERT INTO factory_runs (repo_id, mode, slots) VALUES (1, 'dual', 3)")
    for i, (status, why) in enumerate([("PACKAGED", None), ("REJECTED", "mutation: kill rate 60% below 80%"), ("SYNTHESIZED", None)]):
        con.execute("INSERT INTO task_candidates (run_id, idempotency_key, category, difficulty, status, rejection_reason)"
                    " VALUES (1, ?, 'core_logic', 'L2', ?, ?)", (f"k{i}", status, why))
    con.commit()
    con.close()
    return path


def _csv(tmp_path: Path) -> Path:
    p = tmp_path / "bill.csv"
    p.write_text(
        "ts,run_id,candidate_id,event,amount_usd,model,tokens_in,tokens_out,reference\n"
        ",1,0,BUDGET_ALLOCATION,5.00,,0,0,\n"
        ",1,1,LLM_HOLD,0.01,m,0,0,u\n"
        ",1,1,LLM_DEBIT,0.25,m,1000,200,u\n"
        ",1,2,LLM_DEBIT,0.75,m,3000,400,u\n"
        ",2,1,LLM_DEBIT,9.99,m,1,1,u\n", encoding="utf-8")
    return p


def test_status_counts_reasons_and_spend(tmp_path: Path) -> None:
    con = connect(str(_db(tmp_path)))
    assert latest_run_id(con) == 1
    s = run_status(con, 1, _csv(tmp_path))
    assert (s["candidates"], s["packaged"], s["rejected"], s["in_progress"]) == (3, 1, 1, 1)
    assert s["rejections"][0]["reason"].startswith("mutation")
    sp = s["spend"]
    assert (sp["spent_usd"], sp["calls"], sp["tokens_in"], sp["remaining_usd"]) == (1.0, 2, 4000, 4.0)  # run 2 ignored, hold not counted
    assert "1 packaged, 1 rejected, 1 in progress" in render(s)


def test_missing_billing_csv_is_zero_not_an_error(tmp_path: Path) -> None:
    assert spend(tmp_path / "nope.csv", 1)["spent_usd"] == 0.0


def test_cli_json_and_unknown_run(tmp_path: Path) -> None:
    db = _db(tmp_path)
    ok = CliRunner().invoke(app, ["status", "--db", str(db), "--ledger-csv", str(_csv(tmp_path)), "--json"])
    assert ok.exit_code == 0 and json.loads(ok.output)["packaged"] == 1
    bad = CliRunner().invoke(app, ["status", "--db", str(db), "--run-id", "9"])
    assert bad.exit_code == 2
    nodb = CliRunner().invoke(app, ["status", "--db", str(tmp_path / "missing.sqlite")])
    assert nodb.exit_code == 2
