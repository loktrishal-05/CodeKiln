import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from codekiln.cli import app
from codekiln.privacy import PrivacyError, check_egress, egress_receipt, write_receipt


def test_remote_host_refused_unless_named() -> None:
    with pytest.raises(PrivacyError, match="--allow-egress api.openai.com"):
        check_egress("https://api.openai.com/v1")
    assert check_egress("https://api.openai.com/v1", ["API.openai.com"]) == "api.openai.com"


def test_local_models_always_allowed() -> None:
    assert check_egress("http://localhost:11434/v1") == "localhost"
    assert check_egress("http://127.0.0.1:8000/v1") == "127.0.0.1"


def test_lookalike_host_is_not_allowed() -> None:
    with pytest.raises(PrivacyError):
        check_egress("https://localhost.evil.example/v1")
    with pytest.raises(PrivacyError):
        check_egress("https://api.openai.com.evil.example/v1", ["api.openai.com"])
    with pytest.raises(PrivacyError, match="cannot read a host"):
        check_egress("not a url")


def test_receipt_counts_only_paid_calls(tmp_path: Path) -> None:
    rows = [
        {"event": "BUDGET_ALLOCATION", "tokens_in": "0", "tokens_out": "0"},
        {"event": "LLM_HOLD", "tokens_in": "0", "tokens_out": "0"},
        {"event": "LLM_DEBIT", "tokens_in": "1200", "tokens_out": "300"},
        {"event": "LLM_DEBIT", "tokens_in": "800", "tokens_out": "100"},
    ]
    r = egress_receipt("localhost", "m", rows)
    assert (r["calls"], r["tokens_sent"], r["tokens_received"]) == (2, 2000, 400)
    out = write_receipt(tmp_path / "x" / "egress_receipt.json", r)
    assert json.loads(out.read_text(encoding="utf-8"))["model_host"] == "localhost"


def test_factory_private_stops_before_anything_runs(tmp_path: Path) -> None:
    res = CliRunner().invoke(app, [
        "factory", str(tmp_path), "--private", "--base-url", "https://api.openai.com/v1",
        "--db", str(tmp_path / "l.sqlite"),
    ])
    assert res.exit_code == 2
    assert not (tmp_path / "l.sqlite").exists()  # refused before planning or the ledger
