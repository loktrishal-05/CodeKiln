"""Accessibility and WCAG 2.2 AA structural checks for Portal and Static Report HTML."""
import re
from pathlib import Path

from fastapi.testclient import TestClient

from codekiln.db import connect
from codekiln.evaluation.report_builder import build_report
from codekiln.portal import create_app

TOKEN = "t" * 24


def _assert_wcag_shell(html: str) -> None:
    assert '<html lang="en">' in html
    assert 'name="viewport"' in html
    assert 'href="#main-content"' in html
    assert '<main id="main-content"' in html
    assert "<header" in html and "<footer" in html
    assert html.count("<h1") == 1


def test_portal_login_and_home_meet_wcag_structure(tmp_path: Path) -> None:
    db = tmp_path / "l.sqlite"
    connect(str(db)).close()
    client = TestClient(create_app(db, TOKEN))

    login_html = client.get("/").text
    _assert_wcag_shell(login_html)
    assert '<label for="t">' in login_html
    assert 'role="alert"' in login_html and 'aria-live="polite"' in login_html
    assert "onclick=" not in login_html and "alert(" not in login_html and "<style>" not in login_html

    assert client.post("/login", json={"token": TOKEN}).status_code == 200
    home_html = client.get("/").text
    _assert_wcag_shell(home_html)
    for fid in ("r", "s", "b"):
        assert f'<label for="{fid}">' in home_html
        assert f'id="{fid}"' in home_html
    assert 'role="status"' in home_html and 'aria-live="polite"' in home_html
    assert 'tabindex="0" role="region"' in home_html
    assert "<caption>" in home_html and '<th scope="col">' in home_html
    assert "onclick=" not in home_html and "alert(" not in home_html and "<style>" not in home_html

    css = client.get("/app.css").text
    assert ":focus-visible" in css
    assert "prefers-reduced-motion" in css
    assert "44px" in css
    assert "overflow-x:clip" in css


def test_report_template_and_shipped_dashboard_have_a11y_landmarks(tmp_path: Path) -> None:
    db = tmp_path / "l.sqlite"
    con = connect(str(db))
    con.execute("INSERT INTO repositories (url, base_commit) VALUES (?, ?)", ("https://github.com/p/r", "a" * 40))
    con.execute("INSERT INTO factory_runs (repo_id, mode, slots) VALUES (1, 'dual', 1)")
    con.commit()
    html = build_report(con, 1, solves=Path("samples/solve"))
    con.close()
    _assert_wcag_shell(html)
    assert "prefers-reduced-motion" in html
    assert ":focus-visible" in html
    assert re.search(r'tabindex="0"\s+role="region"', html)

    shipped = Path("samples/factory_report.html").read_text(encoding="utf-8")
    _assert_wcag_shell(shipped)
    assert "openai/gpt-oss-120b" in shipped
    assert "qwen/qwen3.8-27b" in shipped
