# Operator guide

How to run CodeKiln day to day. Install steps are in the README (Get started).
For publishing a new version, see the [release guide](RELEASING.md).

## First run

```
codekiln doctor                                   # fix anything marked FAIL first
cp .env.example .env                              # then set CODEKILN_LLM_BASE_URL / _API_KEY / _MODEL
codekiln factory https://github.com/pallets/click \
  --commit cf19179e8e2fd54c601378cec9e0d21bb12b6fb1 --slots 8 --max-budget-usd 5
```

`factory` plans candidates, writes each one with the model, runs the Harbor gate and mutation probes, repairs
rejections from real failing tests (twice at most), then seals and packages what survives into `packages/`.
Docker must be running. Secrets stay in `.env` on the host and never enter a container.

## Watch a run

```
codekiln status               # latest run: candidates by state, rejection reasons, spend vs budget
codekiln status --json        # same, for scripts and health checks
codekiln report 1             # offline HTML dashboard (reports/factory_report.html)
```

## Stop and resume

A run is a SQLite state machine, so it is safe to stop (Ctrl+C, budget breaker, rate limit) and continue:

```
codekiln factory --run-id 1
```

Finished slots are skipped; failed ones retry; a candidate that keeps failing is dead-lettered with its reason.

## Check what you shipped

```
codekiln verify packages/<task>              # 3-state Harbor gate
harbor run -p packages/<task> -a nop    -k 1 -o runs/check -y    # must score 0.0
harbor run -p packages/<task> -a oracle -k 1 -o runs/check -y    # must score 1.0
codekiln matrix packages/*                    # tasks must differ from each other
```

## Hosted storage

Install with `pip install -e ".[s3]"`. Configure credentials on the host using the standard
Boto3 credential chain, such as an AWS profile or environment variables.

```sh
codekiln publish packages/my-task --to s3://my-bucket/packages
codekiln fetch my-task --from s3://my-bucket/packages --dest downloaded/my-task
```

For a custom S3-compatible service, set `AWS_ENDPOINT_URL_S3` for both commands.
`publish` also accepts `--endpoint-url`. [AWS endpoint settings](https://docs.aws.amazon.com/sdkref/latest/guide/feature-ss-endpoints.html)

Publish verifies the local SHA-256 manifest, skips `.env`, `*.key`, and `*.pem` files,
and writes the hosted manifest last. The hosted manifest covers every uploaded file.
Fetch requires a new or empty destination and verifies the downloaded files. Use a fresh
prefix for a revision that removes files, since old objects remain in the bucket. Hosted
storage has been tested against fakes only.

## Team portal and job queue

For a team, run the portal and one worker (each in its own terminal, same `.env`):

```
pip install "codekiln[portal]"            # or: uv tool install --from "codekiln[portal] @ git+https://github.com/loktrishal-05/CodeKiln" codekiln
export CODEKILN_PORTAL_TOKEN="<a long random string, 16+ characters>"
codekiln portal                           # http://127.0.0.1:8765, sign in with the token
codekiln worker                           # runs queued jobs one at a time
```

Queue a run from the page, or over HTTP (`Authorization: Bearer <token>`):

```
curl -X POST http://127.0.0.1:8765/api/jobs -H "Authorization: Bearer $CODEKILN_PORTAL_TOKEN"      -H "content-type: application/json" -d '{"repo": "https://github.com/pallets/click", "slots": 6, "max_budget_usd": 2}'
```

Limits are enforced on the server: https repo URLs only, a full commit SHA if you pin one, at most 12 slots, and a
budget capped at `CODEKILN_MAX_BUDGET_USD`. Each job is a normal `codekiln factory` run in a child process, so gates,
budget breaker and resume behave exactly as on the command line; the portal token is removed from its environment.
Jobs live in the same SQLite ledger, so a worker restart re-queues anything it was running. The portal binds to
localhost; to share it, put TLS in front (a reverse proxy) rather than binding it to the open internet.

### Users

Create a separate token for each teammate using the same ledger as the portal. Pass `--db PATH` to each
command if the portal uses a custom ledger.

```
codekiln portal-user add alice
codekiln portal-user add operator --role admin
codekiln portal-user list
codekiln portal-user revoke alice
```

`add` shows the token once. Use it on the sign-in page or as an HTTP bearer token. Everyone can read runs and
queue jobs. Users see their own jobs, and admins see all jobs. Revocation takes effect on the next request,
including for existing sign-in cookies. `CODEKILN_PORTAL_TOKEN` still grants admin access as `shared`, a reserved name.

### Single sign-on

Install `codekiln[portal,sso]`. Register a confidential web client with your OpenID Connect provider.
Enable authorization code flow with S256 PKCE and make sure the ID token includes `email` and
`email_verified` for the `openid email` scopes. The portal accepts RS256 and ES256 signatures.
Register the exact callback URL, for example `https://kiln.example.com/sso/callback`.

Set these environment variables on the portal host before starting `codekiln portal`.

| Variable | Value |
|---|---|
| `CODEKILN_OIDC_ISSUER` | HTTPS issuer URL from your provider |
| `CODEKILN_OIDC_CLIENT_ID` | Registered client ID |
| `CODEKILN_OIDC_CLIENT_SECRET` | Registered client secret, kept on the portal host |
| `CODEKILN_OIDC_REDIRECT_URI` | The registered callback URL ending in `/sso/callback` |
| `CODEKILN_OIDC_ALLOWED_DOMAINS` | Required comma-separated list of exact email domains, with no wildcards |
| `CODEKILN_OIDC_ADMINS` | Optional comma-separated list of admin email addresses |

Keep `CODEKILN_PORTAL_TOKEN` set for shared-token sign-in. On the login page, select **Sign in with SSO**.
Verified addresses on the allow-list receive the user role unless their address is listed in
`CODEKILN_OIDC_ADMINS`. Email domains are case-insensitive and the part before `@` is matched exactly.
Sessions expire after 12 hours. **Sign out** ends the portal session.

The CLI disables Uvicorn access logging when SSO is enabled. Configure reverse proxies and other
ASGI servers to omit callback query strings from logs. SSO has been tested against a fake provider only.

## Private code

```
codekiln factory ./my-repo --private                       # refuses any remote model host
codekiln factory ./my-repo --private --allow-egress api.openai.com
```

Writes `egress_receipt.json` (host, calls, tokens) next to the run. A local model on `localhost` is always allowed.

### Why, in one minute

A model that reads your code is a second reader. A **cloud** model (OpenAI, Gemini, Groq) receives your code
over the internet. A **local** model (Ollama) runs on your computer and receives nothing outside it. Private
mode makes CodeKiln refuse to send code to any host you did not approve, and a local model needs no approval.
CodeKiln does not include any model; you point it at one.

`factory --private` covers `factory` only. To apply the same rule to every command that sends repo text to a
model (`synth`, `ideate`, `solve`, `probe --adversarial`, `red-team`, `test-critic`, `blind-read`,
`blind-panel`), turn it on once in `.env`:

```
CODEKILN_PRIVATE=1
CODEKILN_ALLOW_EGRESS=            # empty: no remote host allowed. Or: api.openai.com,generativelanguage.googleapis.com
```

A `--base-url` flag is checked too. If a command is refused, the message says which host and how to allow it.

### Run fully local with Ollama (nothing leaves your machine)

1. Install Ollama from https://ollama.com and start it (`ollama --version` should print a version).
2. Download a coding model once (4-5 GB): `ollama pull qwen2.5-coder:7b`
3. Put this in `.env`:
   ```
   CODEKILN_PRIVATE=1
   CODEKILN_LLM_BASE_URL=http://localhost:11434/v1
   CODEKILN_LLM_API_KEY=ollama        # any non-empty text; Ollama ignores it
   CODEKILN_LLM_MODEL=qwen2.5-coder:7b
   CODEKILN_LLM_INPUT_USD_PER_1K=0
   CODEKILN_LLM_OUTPUT_USD_PER_1K=0
   ```
4. Run as usual: `codekiln factory ./my-repo --private`. Docker must be running for the Harbor gates.
5. Check `egress_receipt.json` next to the run: the host should be `localhost`.

Small local models write weaker specs, so expect more candidates rejected by the gates. That is the gates
working, not a bug. Use a larger model if the yield is too low.

## From your editor

`codekiln mcp` serves doctor, list_packages, check_integrity, plan_tasks and verify_package to Claude Code,
Cursor and VS Code (README: Get started, step 4).

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| `doctor`: Docker running FAIL | Start Docker Desktop (or the daemon), then rerun. |
| `doctor`: Harbor FAIL | `uv tool install "harbor==0.25.*"`; other versions change the task schema. |
| HTTP 413 or 429 from the model | A free tier counts the output budget per minute. Use a model with a higher limit, or just rerun with `--run-id`: finished work is kept. |
| `budget exceeded` | The hard cap stopped the run on purpose. Raise `--max-budget-usd` and resume. |
| Windows: old behaviour after `git pull` | Re-run `pip install -e ".[dev]"`. |
| `demo_run.sh` on macOS | Needs bash; works on the default 3.2 shell. |
