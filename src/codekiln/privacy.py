"""Private (bring-your-own-repo) mode: repo text only goes to a model host you named, and you get a receipt.

A private repo's source is quoted into prompts, so the real risk is where the model call goes. In private
mode a remote host is refused unless it is allowed by name; a loopback host (a local model) always is. The
receipt lists what actually left the machine, from the billing ledger rather than from anyone's say-so.
"""
import json
from collections.abc import Iterable, Mapping
from pathlib import Path
from urllib.parse import urlsplit

LOOPBACK = {"localhost", "127.0.0.1", "::1"}


class PrivacyError(ValueError):
    pass


def llm_host(base_url: str) -> str:
    host = (urlsplit(base_url).hostname or "").lower()
    if not host:
        raise PrivacyError(f"cannot read a host from LLM base URL {base_url!r}")
    return host


def check_egress(base_url: str, allow: Iterable[str] = ()) -> str:
    """The model host if private mode permits sending repo text there; PrivacyError otherwise."""
    host = llm_host(base_url)
    if host in LOOPBACK or host in {a.strip().lower() for a in allow}:
        return host
    raise PrivacyError(
        f"private mode: refusing to send repository text to {host}, so your code stays on this machine.\n"
        f"  To keep it private: use a local model (see docs/USAGE.md, 'Private code').\n"
        f"  To allow {host} to see this code: pass --allow-egress {host}, or set CODEKILN_ALLOW_EGRESS={host} in .env."
    )


def egress_receipt(host: str, model: str, rows: Iterable[Mapping[str, str]]) -> dict[str, object]:
    """What left the machine: one entry per model call that was paid for (LLM_DEBIT rows of the ledger)."""
    calls = [r for r in rows if r.get("event") == "LLM_DEBIT"]
    return {
        "mode": "private",
        "model_host": host,
        "model": model,
        "calls": len(calls),
        "tokens_sent": sum(int(r.get("tokens_in") or 0) for r in calls),
        "tokens_received": sum(int(r.get("tokens_out") or 0) for r in calls),
        "containers_get_secrets": False,
        "note": "Prompts quote repository source. Counts come from the billing ledger; nothing else is sent.",
    }


def write_receipt(path: Path, receipt: Mapping[str, object]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8", newline="\n")
    return path
