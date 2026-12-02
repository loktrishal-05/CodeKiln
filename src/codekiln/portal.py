"""Self-hosted web portal: sign in, queue runs, watch them.

A thin layer over what already exists: runs and spend come from `codekiln.status`, jobs from `codekiln.jobs`,
and the `codekiln worker` process does the work. The API accepts a bearer token or a
sign-in cookie. Bind it to localhost, or put TLS in front of it.
"""
import hmac
import sqlite3
from collections.abc import Iterator
from html import escape
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import urlsplit

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel

from codekiln import jobs
from codekiln.db import connect
from codekiln.oidc import ATTEMPT_SECONDS, OIDC, OIDCError
from codekiln.status import run_status
from codekiln.users import (
    SESSION_SECONDS,
    SHARED_NAME,
    User,
    authenticate,
    create_session,
    delete_session,
)

COOKIE = "codekiln_token"
MIN_TOKEN = 16
_SSO_HEADERS = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}


class JobIn(BaseModel):
    repo: str
    commit: str | None = None
    slots: int = 6
    max_budget_usd: float = 2.0


class LoginIn(BaseModel):
    token: str


def create_app(db: Path, token: str, ledger_csv: Path | None = None, budget_cap: float = 5.0) -> FastAPI:
    if len(token) < MIN_TOKEN:
        raise ValueError(f"CODEKILN_PORTAL_TOKEN must be at least {MIN_TOKEN} characters")
    app = FastAPI(title="CodeKiln portal", docs_url=None, redoc_url=None, openapi_url=None)
    oidc = OIDC.from_env()
    app.state.oidc_enabled = oidc is not None

    def with_con() -> Iterator[sqlite3.Connection]:
        # FastAPI can run the dependency and endpoint in different threads.
        con = connect(str(db), check_same_thread=False)
        try:
            yield con
        finally:
            con.close()

    def principal(con: sqlite3.Connection, supplied: str) -> User | None:
        if hmac.compare_digest(supplied.encode(errors="surrogatepass"), token.encode()):
            return User(SHARED_NAME, "admin")
        return authenticate(con, supplied) if supplied else None

    def authed(request: Request, con: sqlite3.Connection = Depends(with_con)) -> User:
        bearer = request.headers.get("authorization", "")
        supplied = bearer.removeprefix("Bearer ") if bearer.startswith("Bearer ") else request.cookies.get(COOKIE, "")
        user = principal(con, supplied)
        if user is None:
            raise HTTPException(status_code=401, detail="missing or wrong token")
        return user

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
        if request.scope.get("endpoint") is login:
            return JSONResponse(status_code=422, content={"detail": "expected a token string"})
        return await request_validation_exception_handler(request, exc)

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/login")
    def login(body: LoginIn, response: Response, con: sqlite3.Connection = Depends(with_con)) -> dict[str, str]:
        if principal(con, body.token) is None:
            raise HTTPException(status_code=401, detail="wrong token")
        response.set_cookie(COOKIE, body.token, httponly=True, samesite="strict", max_age=86400)
        return {"status": "signed in"}

    if oidc is not None:
        secure = urlsplit(oidc.redirect_uri).scheme == "https"
        state_cookie = "__Host-codekiln_oidc_state" if secure else "codekiln_oidc_state"

        @app.get("/sso/login")
        def sso_login(con: sqlite3.Connection = Depends(with_con)) -> Response:
            try:
                url, state = oidc.start(con)
            except (ImportError, OIDCError):
                return JSONResponse({"detail": "SSO is unavailable"}, 503, headers=_SSO_HEADERS)
            response = RedirectResponse(url, headers=_SSO_HEADERS)
            response.set_cookie(state_cookie, state, httponly=True, samesite="lax",
                                secure=secure, max_age=ATTEMPT_SECONDS)
            return response

        @app.get("/sso/callback")
        def sso_callback(request: Request, con: sqlite3.Connection = Depends(with_con)) -> Response:
            query = request.query_params
            state, code = query.get("state"), query.get("code")
            if (not state or state != request.cookies.get(state_cookie) or len(query.getlist("state")) != 1
                    or not code or len(query.getlist("code")) != 1 or "error" in query
                    or query.get("iss", oidc.issuer) != oidc.issuer):
                return JSONResponse({"detail": "Invalid SSO callback"}, 400, headers=_SSO_HEADERS)
            response: Response
            try:
                user = oidc.finish(con, state, code)
            except ImportError:
                response = JSONResponse({"detail": "SSO is unavailable"}, 503, headers=_SSO_HEADERS)
            except OIDCError:
                response = JSONResponse({"detail": "SSO sign-in failed"}, 401, headers=_SSO_HEADERS)
            else:
                response = RedirectResponse("/", status_code=303, headers=_SSO_HEADERS)
                response.set_cookie(COOKIE, create_session(con, user), httponly=True,
                                    samesite="lax", secure=secure, max_age=SESSION_SECONDS)
            response.delete_cookie(state_cookie, httponly=True, secure=secure, samesite="lax")
            return response

        @app.get("/sso/logout")
        def sso_logout(request: Request, con: sqlite3.Connection = Depends(with_con)) -> Response:
            if supplied := request.cookies.get(COOKIE):
                delete_session(con, supplied)
            response = RedirectResponse("/", status_code=303, headers=_SSO_HEADERS)
            response.delete_cookie(COOKIE, httponly=True, secure=secure, samesite="lax")
            return response

    @app.get("/api/runs", dependencies=[Depends(authed)])
    def runs(con: Any = Depends(with_con)) -> list[dict[str, Any]]:
        ids = [r[0] for r in con.execute("SELECT id FROM factory_runs ORDER BY id DESC LIMIT 50")]
        return [run_status(con, int(i), ledger_csv) for i in ids]

    @app.get("/api/runs/{run_id}", dependencies=[Depends(authed)])
    def one_run(run_id: int, con: Any = Depends(with_con)) -> dict[str, Any]:
        try:
            return run_status(con, run_id, ledger_csv)
        except ValueError as e:
            raise HTTPException(status_code=404, detail=str(e)) from e

    @app.post("/api/jobs", status_code=201)
    def enqueue(body: JobIn, user: Annotated[User, Depends(authed)],
                con: sqlite3.Connection = Depends(with_con)) -> dict[str, Any]:
        try:
            jid = jobs.enqueue(con, body.repo, body.commit, body.slots, body.max_budget_usd,
                               budget_cap, created_by=user.name)
        except jobs.JobError as e:
            raise HTTPException(status_code=422, detail=str(e)) from e
        return {"job_id": jid, "status": "QUEUED"}

    @app.get("/api/jobs")
    def all_jobs(user: Annotated[User, Depends(authed)],
                 con: sqlite3.Connection = Depends(with_con)) -> list[dict[str, Any]]:
        return jobs.list_jobs(con, created_by=None if user.role == "admin" else user.name)

    @app.get("/api/jobs/{job_id}")
    def one_job(job_id: int, user: Annotated[User, Depends(authed)],
                con: sqlite3.Connection = Depends(with_con)) -> dict[str, Any]:
        job = jobs.get_job(con, job_id)
        if job is None or (user.role != "admin" and job["created_by"] != user.name):
            raise HTTPException(status_code=404, detail=f"job {job_id} not found")
        return job

    @app.post("/api/jobs/{job_id}/cancel")
    def cancel_job(job_id: int, user: Annotated[User, Depends(authed)],
                   con: sqlite3.Connection = Depends(with_con)) -> dict[str, Any]:
        job = jobs.get_job(con, job_id)
        if job is None or (user.role != "admin" and job["created_by"] != user.name):
            raise HTTPException(status_code=404, detail=f"job {job_id} not found")
        if not jobs.cancel(con, job_id):
            raise HTTPException(status_code=409, detail=f"job {job_id} is {job['status']} and cannot be cancelled")
        return {"job_id": job_id, "status": "CANCELLED"}

    @app.get("/", response_class=HTMLResponse)
    def home(request: Request, con: sqlite3.Connection = Depends(with_con)) -> HTMLResponse:
        try:
            user = authed(request, con)
        except HTTPException:
            link = '<p><a href="/sso/login">Sign in with SSO</a></p>' if oidc is not None else ""
            return HTMLResponse(_LOGIN + link, status_code=401)
        run_rows = "".join(
            f"<tr><td>{r['run_id']}</td><td>{escape(str(r['repo']))}</td><td>{r['packaged']} / {r['candidates']}</td>"
            f"<td>{r['rejected']}</td><td>${r['spend']['spent_usd']:.2f}</td></tr>"
            for r in (run_status(con, int(i[0]), ledger_csv) for i in con.execute(
                "SELECT id FROM factory_runs ORDER BY id DESC LIMIT 20")))
        job_rows = ""
        for j in jobs.list_jobs(con, 20, created_by=None if user.role == "admin" else user.name):
            action = (
                f"<button onclick=\"fetch('/api/jobs/{j['id']}/cancel',{{method:'POST'}})"
                ".then(()=>location.reload())\">Cancel</button>"
                if j["status"] == "QUEUED" else ""
            )
            tail = escape(str(j.get("log_tail") or "")[-120:])
            detail = f"<code>{tail}</code>" if tail else ""
            job_rows += (
                f"<tr><td>{j['id']}</td><td>{escape(str(j['repo']))}</td><td>{j['slots']} / ${j['max_budget_usd']:.2f}</td>"
                f"<td>{escape(str(j['status']))}</td><td>{j['run_id'] if j['run_id'] is not None else ''}</td>"
                f"<td>{escape(str(j['created_at']))}</td><td>{detail} {action}</td></tr>"
            )
        body = (_PAGE.replace("__RUNS__", run_rows or "<tr><td colspan=5>no runs yet</td></tr>")
                .replace("__JOBS__", job_rows or "<tr><td colspan=7>no jobs yet</td></tr>")
                .replace("__CAP__", str(budget_cap))
                .replace("__LOGOUT__", '<p><a href="/sso/logout">Sign out</a></p>' if oidc is not None else "", 1))
        return HTMLResponse(body)

    return app


_STYLE = ("body{font:16px/1.5 system-ui,sans-serif;max-width:60rem;margin:2rem auto;padding:0 1rem;color:#14213d}"
          "table{border-collapse:collapse;width:100%}th,td{border-bottom:1px solid #dfe5f0;padding:.4rem .6rem;text-align:left}"
          "input,button{font:inherit;padding:.4rem .6rem;margin:.2rem 0}")
_LOGIN = (f"<!doctype html><meta charset=utf-8><title>CodeKiln</title><style>{_STYLE}</style>"
          "<h1>CodeKiln</h1><p>Enter the portal token.</p><input id=t type=password placeholder=token>"
          "<button onclick=\"fetch('/login',{method:'POST',headers:{'content-type':'application/json'},"
          "body:JSON.stringify({token:t.value})}).then(r=>r.ok?location.reload():alert('wrong token'))\">Sign in</button>")
_PAGE = ("<!doctype html><meta charset=utf-8><title>CodeKiln portal</title><style>" + _STYLE + "</style>"
         "<h1>CodeKiln</h1>__LOGOUT__<h2>Queue a run</h2>"
         "<input id=r size=48 placeholder='https://github.com/org/repo'> <input id=s type=number value=6 min=1 max=12 style='width:5rem'> slots "
         "<input id=b type=number value=2 min=0.1 max=__CAP__ step=0.1 style='width:5rem'> USD cap "
         "<button onclick=\"fetch('/api/jobs',{method:'POST',headers:{'content-type':'application/json'},"
         "body:JSON.stringify({repo:r.value,slots:+s.value,max_budget_usd:+b.value})}).then(x=>x.json()).then(j=>{alert(j.detail||('queued job '+j.job_id));location.reload()})\">Queue</button>"
         "<h2>Jobs</h2><table><tr><th>#<th>Repo<th>Quota<th>Status<th>Run<th>Created<th>Notes</tr>__JOBS__</table>"
         "<h2>Runs</h2><table><tr><th>#<th>Repo<th>Packaged<th>Rejected<th>Spend</tr>__RUNS__</table>")
