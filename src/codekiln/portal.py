"""Self-hosted web portal: sign in, queue runs, watch them.

A thin layer over what already exists: runs and spend come from `codekiln.status`, jobs from `codekiln.jobs`,
and the `codekiln worker` process does the work. Enforces strict CSP (no inline script/style), same-origin
protection on mutating routes, request body limits, rate limiting, and WCAG 2.2 AA accessible HTML.
"""
import hmac
import logging
import sqlite3
import time
from collections import defaultdict, deque
from collections.abc import Awaitable, Callable, Iterator
from html import escape
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import urlsplit

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse
from pydantic import BaseModel

from codekiln import jobs
from codekiln.config import (
    HTTP_BAD_REQUEST,
    HTTP_CONFLICT,
    HTTP_FORBIDDEN,
    HTTP_NOT_FOUND,
    HTTP_PAYLOAD_TOO_LARGE,
    HTTP_SERVICE_UNAVAILABLE,
    HTTP_TOO_MANY_REQUESTS,
    HTTP_UNAUTHORIZED,
    HTTP_UNPROCESSABLE,
    PORTAL_FETCH_TIMEOUT_MS,
    PORTAL_LOGIN_RATE_LIMIT,
    PORTAL_MAX_BODY_BYTES,
    PORTAL_RATE_LIMIT_MAX_REQUESTS,
    PORTAL_RATE_LIMIT_WINDOW_S,
)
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

log = logging.getLogger(__name__)
COOKIE = "codekiln_token"
MIN_TOKEN = 16
_SSO_HEADERS = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}
_CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
    "object-src 'none'; base-uri 'self'; form-action 'self'; frame-ancestors 'none'"
)
_MUTATING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


class JobIn(BaseModel):
    repo: str
    commit: str | None = None
    slots: int = 6
    max_budget_usd: float = 2.0


class LoginIn(BaseModel):
    token: str


class _RateLimiter:
    """Sliding-window per-client IP rate limiter."""

    def __init__(self, window_s: int = PORTAL_RATE_LIMIT_WINDOW_S) -> None:
        self._window = window_s
        self._hits: dict[str, deque[float]] = defaultdict(deque)

    def allow(self, key: str, limit: int) -> tuple[bool, int]:
        now = time.monotonic()
        bucket = self._hits[key]
        cutoff = now - self._window
        while bucket and bucket[0] <= cutoff:
            bucket.popleft()
        if len(bucket) >= limit:
            retry = max(1, int(bucket[0] + self._window - now) + 1)
            return False, retry
        bucket.append(now)
        return True, 0


def _client_ip(request: Request) -> str:
    xff = request.headers.get("x-forwarded-for", "")
    if xff:
        return xff.split(",")[-1].strip() or "unknown"
    return request.client.host if request.client else "unknown"


def _same_origin_ok(request: Request) -> bool:
    origin = request.headers.get("origin")
    if origin is None:
        return True
    try:
        parsed = urlsplit(origin)
    except ValueError as exc:
        log.debug("malformed Origin header %r: %s", origin, exc)
        return False
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return False
    host = (request.headers.get("host") or request.url.netloc).lower()
    return parsed.netloc.lower() == host


def _is_https(request: Request) -> bool:
    proto = request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
    return request.url.scheme == "https" or proto == "https"


def _apply_security_headers(response: Response, https: bool) -> None:
    response.headers.setdefault("Content-Security-Policy", _CSP)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
    if https:
        response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")


def _install_middlewares(app: FastAPI, limiter: _RateLimiter) -> None:
    app.add_middleware(GZipMiddleware, minimum_size=500)

    @app.middleware("http")
    async def security_guard(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        if request.method in _MUTATING_METHODS:
            if not _same_origin_ok(request):
                return JSONResponse({"detail": "cross-site request rejected"}, status_code=HTTP_FORBIDDEN)
            cl = request.headers.get("content-length")
            if cl and (not cl.isdigit() or int(cl) > PORTAL_MAX_BODY_BYTES):
                return JSONResponse({"detail": "request body too large"}, status_code=HTTP_PAYLOAD_TOO_LARGE)
            body = await request.body()
            if len(body) > PORTAL_MAX_BODY_BYTES:
                return JSONResponse({"detail": "request body too large"}, status_code=HTTP_PAYLOAD_TOO_LARGE)
        if request.url.path == "/login" and request.method == "POST":
            ok, retry = limiter.allow(f"login:{_client_ip(request)}", PORTAL_LOGIN_RATE_LIMIT)
            if not ok:
                return JSONResponse(
                    {"detail": "too many login attempts"}, status_code=HTTP_TOO_MANY_REQUESTS,
                    headers={"Retry-After": str(retry)},
                )
        elif request.url.path.startswith("/api/"):
            ok, retry = limiter.allow(f"api:{_client_ip(request)}", PORTAL_RATE_LIMIT_MAX_REQUESTS)
            if not ok:
                return JSONResponse(
                    {"detail": "rate limit exceeded"}, status_code=HTTP_TOO_MANY_REQUESTS,
                    headers={"Retry-After": str(retry)},
                )
        response = await call_next(request)
        _apply_security_headers(response, _is_https(request))
        return response


def _render_login(sso_enabled: bool) -> str:
    sso_html = '<p><a class="btn-link" href="/sso/login">Sign in with SSO</a></p>' if sso_enabled else ""
    return _LOGIN.replace("__SSO__", sso_html, 1)


def _render_home(
    con: sqlite3.Connection, user: User, ledger_csv: Path | None, budget_cap: float, sso_enabled: bool
) -> str:
    run_rows = "".join(
        f"<tr><td>{r['run_id']}</td><td>{escape(str(r['repo']))}</td><td>{r['packaged']} / {r['candidates']}</td>"
        f"<td>{r['rejected']}</td><td>${r['spend']['spent_usd']:.2f}</td></tr>"
        for r in (
            run_status(con, int(i[0]), ledger_csv)
            for i in con.execute("SELECT id FROM factory_runs ORDER BY id DESC LIMIT 20")
        )
    )
    job_rows = "".join(_render_job_row(j) for j in jobs.list_jobs(
        con, 20, created_by=None if user.role == "admin" else user.name
    ))
    logout = '<a class="btn-link" href="/sso/logout">Sign out</a>' if sso_enabled else ""
    return (
        _PAGE.replace("__RUNS__", run_rows or "<tr><td colspan=5>No runs recorded yet.</td></tr>")
        .replace("__JOBS__", job_rows or "<tr><td colspan=7>No jobs queued yet.</td></tr>")
        .replace("__CAP__", str(budget_cap))
        .replace("__LOGOUT__", logout, 1)
    )


def _render_job_row(j: dict[str, Any]) -> str:
    action = (
        f'<button type="button" class="btn-secondary" data-cancel-job="{j["id"]}">Cancel</button>'
        if j["status"] == "QUEUED" else ""
    )
    tail = escape(str(j.get("log_tail") or "")[-120:])
    detail = f"<code>{tail}</code>" if tail else ""
    run_cell = str(j["run_id"]) if j["run_id"] is not None else "-"
    return (
        f"<tr><td>{j['id']}</td><td>{escape(str(j['repo']))}</td><td>{j['slots']} / ${j['max_budget_usd']:.2f}</td>"
        f"<td><span class='badge'>{escape(str(j['status']))}</span></td><td>{run_cell}</td>"
        f"<td>{escape(str(j['created_at']))}</td><td>{detail} {action}</td></tr>"
    )


def _register_oidc_routes(app: FastAPI, oidc: OIDC, with_con: Callable[[], Iterator[sqlite3.Connection]]) -> None:
    secure = urlsplit(oidc.redirect_uri).scheme == "https"
    state_cookie = "__Host-codekiln_oidc_state" if secure else "codekiln_oidc_state"

    @app.get("/sso/login")
    def sso_login(con: sqlite3.Connection = Depends(with_con)) -> Response:
        try:
            url, state = oidc.start(con)
        except (ImportError, OIDCError):
            return JSONResponse({"detail": "SSO is unavailable"}, HTTP_SERVICE_UNAVAILABLE, headers=_SSO_HEADERS)
        response = RedirectResponse(url, headers=_SSO_HEADERS)
        response.set_cookie(state_cookie, state, httponly=True, samesite="lax",
                            secure=secure, max_age=ATTEMPT_SECONDS)
        return response

    @app.get("/sso/callback")
    def sso_callback(request: Request, con: sqlite3.Connection = Depends(with_con)) -> Response:
        query = request.query_params
        state, code = query.get("state"), query.get("code")
        valid = (
            bool(state) and state == request.cookies.get(state_cookie) and len(query.getlist("state")) == 1
            and bool(code) and len(query.getlist("code")) == 1 and "error" not in query
            and query.get("iss", oidc.issuer) == oidc.issuer
        )
        if not valid or state is None or code is None:
            return JSONResponse({"detail": "Invalid SSO callback"}, HTTP_BAD_REQUEST, headers=_SSO_HEADERS)
        response: Response
        try:
            user = oidc.finish(con, state, code)
        except ImportError:
            response = JSONResponse({"detail": "SSO is unavailable"}, HTTP_SERVICE_UNAVAILABLE, headers=_SSO_HEADERS)
        except OIDCError:
            response = JSONResponse({"detail": "SSO sign-in failed"}, HTTP_UNAUTHORIZED, headers=_SSO_HEADERS)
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


def _job_for_user(con: sqlite3.Connection, job_id: int, user: User) -> dict[str, Any]:
    job = jobs.get_job(con, job_id)
    if job is None or (user.role != "admin" and job["created_by"] != user.name):
        raise HTTPException(status_code=HTTP_NOT_FOUND, detail=f"job {job_id} not found")
    return job


def _register_run_routes(
    app: FastAPI,
    authed: Callable[..., User],
    with_con: Callable[[], Iterator[sqlite3.Connection]],
    ledger_csv: Path | None,
) -> None:
    @app.get("/api/runs", dependencies=[Depends(authed)])
    def runs(con: Any = Depends(with_con)) -> list[dict[str, Any]]:
        ids = [r[0] for r in con.execute("SELECT id FROM factory_runs ORDER BY id DESC LIMIT 50")]
        return [run_status(con, int(i), ledger_csv) for i in ids]

    @app.get("/api/runs/{run_id}", dependencies=[Depends(authed)])
    def one_run(run_id: int, con: Any = Depends(with_con)) -> dict[str, Any]:
        try:
            return run_status(con, run_id, ledger_csv)
        except ValueError as e:
            raise HTTPException(status_code=HTTP_NOT_FOUND, detail=str(e)) from e


def _register_job_routes(
    app: FastAPI,
    authed: Callable[..., User],
    with_con: Callable[[], Iterator[sqlite3.Connection]],
    budget_cap: float,
) -> None:
    @app.post("/api/jobs", status_code=201)
    def enqueue(body: JobIn, user: Annotated[User, Depends(authed)],
                con: sqlite3.Connection = Depends(with_con)) -> dict[str, Any]:
        try:
            jid = jobs.enqueue(con, body.repo, body.commit, body.slots, body.max_budget_usd,
                               budget_cap, created_by=user.name)
        except jobs.JobError as e:
            raise HTTPException(status_code=HTTP_UNPROCESSABLE, detail=str(e)) from e
        return {"job_id": jid, "status": "QUEUED"}

    @app.get("/api/jobs")
    def all_jobs(user: Annotated[User, Depends(authed)],
                 con: sqlite3.Connection = Depends(with_con)) -> list[dict[str, Any]]:
        return jobs.list_jobs(con, created_by=None if user.role == "admin" else user.name)

    @app.get("/api/jobs/{job_id}")
    def one_job(job_id: int, user: Annotated[User, Depends(authed)],
                con: sqlite3.Connection = Depends(with_con)) -> dict[str, Any]:
        return _job_for_user(con, job_id, user)

    @app.post("/api/jobs/{job_id}/cancel")
    def cancel_job(job_id: int, user: Annotated[User, Depends(authed)],
                   con: sqlite3.Connection = Depends(with_con)) -> dict[str, Any]:
        job = _job_for_user(con, job_id, user)
        if not jobs.cancel(con, job_id):
            raise HTTPException(
                status_code=HTTP_CONFLICT,
                detail=f"job {job_id} is {job['status']} and cannot be cancelled",
            )
        return {"job_id": job_id, "status": "CANCELLED"}


def _register_static_routes(app: FastAPI) -> None:
    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/app.css")
    def stylesheet() -> PlainTextResponse:
        return PlainTextResponse(_STYLE, media_type="text/css", headers={"Cache-Control": "public, max-age=3600"})

    @app.get("/app.js")
    def client_script() -> PlainTextResponse:
        return PlainTextResponse(
            _SCRIPT, media_type="application/javascript", headers={"Cache-Control": "public, max-age=3600"}
        )


def _make_auth(
    db: Path, token: str
) -> tuple[Callable[[], Iterator[sqlite3.Connection]], Callable[[sqlite3.Connection, str], User | None], Callable[..., User]]:
    def with_con() -> Iterator[sqlite3.Connection]:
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
            raise HTTPException(status_code=HTTP_UNAUTHORIZED, detail="missing or wrong token")
        return user

    return with_con, principal, authed


def create_app(db: Path, token: str, ledger_csv: Path | None = None, budget_cap: float = 5.0) -> FastAPI:
    """Create the hardened, accessible CodeKiln FastAPI portal application."""
    if len(token) < MIN_TOKEN:
        raise ValueError(f"CODEKILN_PORTAL_TOKEN must be at least {MIN_TOKEN} characters")
    app = FastAPI(title="CodeKiln portal", docs_url=None, redoc_url=None, openapi_url=None)
    oidc = OIDC.from_env()
    app.state.oidc_enabled = oidc is not None
    _install_middlewares(app, _RateLimiter())
    with_con, principal, authed = _make_auth(db, token)
    _register_static_routes(app)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
        if request.scope.get("endpoint") is login:
            return JSONResponse(status_code=HTTP_UNPROCESSABLE, content={"detail": "expected a token string"})
        return await request_validation_exception_handler(request, exc)

    @app.post("/login")
    def login(
        body: LoginIn, request: Request, response: Response, con: sqlite3.Connection = Depends(with_con)
    ) -> dict[str, str]:
        user = principal(con, body.token)
        if user is None:
            raise HTTPException(status_code=HTTP_UNAUTHORIZED, detail="wrong token")
        # The cookie carries a random, expiring session id (stored hashed), never the token itself.
        response.set_cookie(
            COOKIE, create_session(con, user), httponly=True, samesite="strict", secure=_is_https(request),
            max_age=SESSION_SECONDS,
        )
        return {"status": "signed in"}

    if oidc is not None:
        _register_oidc_routes(app, oidc, with_con)
    _register_run_routes(app, authed, with_con, ledger_csv)
    _register_job_routes(app, authed, with_con, budget_cap)

    @app.get("/", response_class=HTMLResponse)
    def home(request: Request, con: sqlite3.Connection = Depends(with_con)) -> HTMLResponse:
        try:
            user = authed(request, con)
        except HTTPException:
            return HTMLResponse(_render_login(oidc is not None), status_code=HTTP_UNAUTHORIZED)
        return HTMLResponse(_render_home(con, user, ledger_csv, budget_cap, oidc is not None))

    return app


_STYLE = (
    "*{box-sizing:border-box}"
    "body{margin:0;background:#edeff1;color:#1b2330;font:1.05rem/1.5 system-ui,sans-serif;overflow-x:clip}"
    "main,header,footer{max-width:64rem;margin:0 auto;padding:1.25rem 1rem}"
    "header{border-bottom:3px solid #2b2f38}"
    ".skip-link{position:absolute;left:-9999px;top:0;background:#1b2330;color:#fff;padding:.75rem 1rem;"
    "z-index:100}.skip-link:focus{left:1rem;top:1rem}"
    "h1{margin:0 0 .25rem;font-size:2rem;line-height:1.15}"
    ".row{display:flex;flex-wrap:wrap;gap:.75rem;align-items:flex-end;margin:1rem 0}"
    "header.row{margin:0 auto;justify-content:space-between}"  # .row's margin must not un-centre the header
    ".field{display:flex;flex-direction:column;gap:.25rem;min-width:0;flex:1 1 12rem}"
    ".field-sm{flex:0 1 7rem}"
    "label{font-weight:600;font-size:.95rem}"
    ".hint{font-size:.85rem;color:#4a5565}"
    "input,button,.btn-link{font:inherit;min-height:44px;min-width:44px;padding:.55rem .85rem;"
    "border:1px solid #8a94a6;border-radius:4px}"
    "button,.btn-link{background:#1b2330;color:#fff;cursor:pointer;text-decoration:none;display:inline-flex;"
    "align-items:center;justify-content:center;font-weight:600}"
    ".btn-secondary{background:#fff;color:#1b2330;border:1px solid #1b2330}"
    ":focus-visible{outline:3px solid #0b57d0;outline-offset:2px}"
    ".status{min-height:1.5rem;margin:.75rem 0;padding:.6rem .85rem;border-left:4px solid #2b2f38;"
    "background:#fff;display:none}.status.show{display:block}.status.err{border-color:#a8321f;color:#7a1c10}"
    ".scroll{overflow-x:auto;background:#fff;border:1px solid #c8ced5}"
    "table{border-collapse:collapse;width:100%}caption{text-align:left;padding:.5rem .75rem;color:#4a5565}"
    "th,td{border-bottom:1px solid #dfe5f0;padding:.55rem .75rem;text-align:left;vertical-align:top}"
    ".badge{display:inline-block;padding:.1rem .45rem;border:1px solid #8a94a6;border-radius:3px;font-size:.85em}"
    "footer{color:#4a5565;font-size:.9rem;border-top:1px solid #c8ced5;margin-top:2rem}"
    "@media (max-width:40rem){.row{flex-direction:column;align-items:stretch}.field,.field-sm{flex:1 1 auto}}"
    "@media (prefers-reduced-motion:reduce){*{scroll-behavior:auto!important;transition:none!important}}"
)

_SCRIPT = (
    "(function(){"
    f"const TIMEOUT={PORTAL_FETCH_TIMEOUT_MS};"
    "const sig=()=>typeof AbortSignal!=='undefined'&&AbortSignal.timeout?AbortSignal.timeout(TIMEOUT):undefined;"
    "const show=(el,msg,isErr)=>{if(!el)return;el.textContent=msg;"
    "el.className='status show'+(isErr?' err':'');if(isErr)el.focus();};"
    "const lf=document.getElementById('login-form');"
    "if(lf){lf.addEventListener('submit',async(e)=>{e.preventDefault();"
    "const t=document.getElementById('t'),st=document.getElementById('portal-status');"
    "if(!t.value.trim()){t.setAttribute('aria-invalid','true');show(st,'Enter a portal token.',true);t.focus();return;}"
    "t.removeAttribute('aria-invalid');"
    "try{const r=await fetch('/login',{method:'POST',credentials:'same-origin',signal:sig(),"
    "headers:{'content-type':'application/json'},body:JSON.stringify({token:t.value})});"
    "if(r.ok){location.reload();return;}"
    "const d=await r.json().catch(()=>({}));show(st,d.detail||'Sign in failed.',true);}"
    "catch(err){console.error('login failed',err);show(st,'Network request failed or timed out.',true);}});}"
    "const jf=document.getElementById('job-form');"
    "if(jf){jf.addEventListener('submit',async(e)=>{e.preventDefault();"
    "const rEl=document.getElementById('r'),sEl=document.getElementById('s'),bEl=document.getElementById('b'),"
    "st=document.getElementById('portal-status');"
    "if(!/^https:\\/\\//.test(rEl.value.trim())){rEl.setAttribute('aria-invalid','true');"
    "show(st,'Repository URL must start with https://.',true);rEl.focus();return;}"
    "rEl.removeAttribute('aria-invalid');"
    "try{const res=await fetch('/api/jobs',{method:'POST',credentials:'same-origin',signal:sig(),"
    "headers:{'content-type':'application/json'},body:JSON.stringify({repo:rEl.value.trim(),"
    "slots:+sEl.value,max_budget_usd:+bEl.value})});"
    "const d=await res.json().catch(()=>({}));"
    "if(res.ok){show(st,'Queued job '+d.job_id,false);location.reload();return;}"
    "show(st,d.detail||'Could not queue job.',true);}"
    "catch(err){console.error('enqueue failed',err);show(st,'Network request failed or timed out.',true);}});}"
    "document.addEventListener('click',async(e)=>{"
    "const btn=e.target.closest('[data-cancel-job]');if(!btn)return;"
    "const st=document.getElementById('portal-status'),id=btn.getAttribute('data-cancel-job');"
    "try{const r=await fetch('/api/jobs/'+id+'/cancel',{method:'POST',credentials:'same-origin',signal:sig()});"
    "if(r.ok){location.reload();return;}"
    "const d=await r.json().catch(()=>({}));show(st,d.detail||'Cancel failed.',true);}"
    "catch(err){console.error('cancel failed',err);show(st,'Network request failed or timed out.',true);}});"
    "})();"
)

_LOGIN = (
    '<!doctype html><html lang="en"><head><meta charset="utf-8">'
    '<meta name="viewport" content="width=device-width,initial-scale=1"><title>Sign in — CodeKiln</title>'
    '<link rel="stylesheet" href="/app.css"></head><body>'
    '<a class="skip-link" href="#main-content">Skip to main content</a>'
    '<header><h1>CodeKiln</h1><p class="hint">Sign in to queue and inspect factory runs.</p></header>'
    '<main id="main-content" tabindex="-1">'
    '<div id="portal-status" class="status" role="alert" aria-live="polite" tabindex="-1"></div>'
    '<form id="login-form" novalidate>'
    '<div class="row"><div class="field"><label for="t">Portal token</label>'
    '<input id="t" name="token" type="password" autocomplete="current-password" aria-describedby="t-hint" required>'
    '<span id="t-hint" class="hint">Provided by your administrator or CODEKILN_PORTAL_TOKEN.</span></div>'
    '<button type="submit">Sign in</button></div></form>'
    '__SSO__</main>'
    '<footer>CodeKiln host control plane &middot; secrets stay off worker containers.</footer>'
    '<script src="/app.js" defer></script></body></html>'
)

_PAGE = (
    '<!doctype html><html lang="en"><head><meta charset="utf-8">'
    '<meta name="viewport" content="width=device-width,initial-scale=1"><title>CodeKiln portal</title>'
    '<link rel="stylesheet" href="/app.css"></head><body>'
    '<a class="skip-link" href="#main-content">Skip to main content</a>'
    '<header class="row"><div><h1>CodeKiln portal</h1>'
    '<p class="hint">Queue isolated Harbor factory runs and inspect status.</p></div>__LOGOUT__</header>'
    '<main id="main-content" tabindex="-1">'
    '<div id="portal-status" class="status" role="status" aria-live="polite" tabindex="-1"></div>'
    '<section aria-labelledby="h-queue"><h2 id="h-queue">Queue a run</h2>'
    '<form id="job-form" novalidate><div class="row">'
    '<div class="field"><label for="r">Repository HTTPS URL</label>'
    '<input id="r" type="url" placeholder="https://github.com/org/repo" aria-describedby="r-hint" required>'
    '<span id="r-hint" class="hint">Must be an https:// git repository URL.</span></div>'
    '<div class="field field-sm"><label for="s">Slots</label>'
    '<input id="s" type="number" value="6" min="1" max="12"></div>'
    '<div class="field field-sm"><label for="b">Budget (USD)</label>'
    '<input id="b" type="number" value="2" min="0.1" max="__CAP__" step="0.1"></div>'
    '<button type="submit">Queue</button></div></form></section>'
    '<section aria-labelledby="h-jobs"><h2 id="h-jobs">Jobs</h2>'
    '<div class="scroll" tabindex="0" role="region" aria-label="Queued and completed jobs">'
    '<table><caption>Recent queued and executed jobs.</caption>'
    '<thead><tr><th scope="col">#</th><th scope="col">Repo</th><th scope="col">Quota</th>'
    '<th scope="col">Status</th><th scope="col">Run</th><th scope="col">Created</th>'
    '<th scope="col">Notes</th></tr></thead><tbody>__JOBS__</tbody></table></div></section>'
    '<section aria-labelledby="h-runs"><h2 id="h-runs">Runs</h2>'
    '<div class="scroll" tabindex="0" role="region" aria-label="Factory runs">'
    '<table><caption>Completed and in-progress factory runs.</caption>'
    '<thead><tr><th scope="col">#</th><th scope="col">Repo</th><th scope="col">Packaged</th>'
    '<th scope="col">Rejected</th><th scope="col">Spend</th></tr></thead>'
    '<tbody>__RUNS__</tbody></table></div></section></main>'
    '<footer>CodeKiln host control plane &middot; Harbor 0.25 sandboxes execute with no network.</footer>'
    '<script src="/app.js" defer></script></body></html>'
)
