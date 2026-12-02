# Zero-Cost ($0) Live Hosting Guide

CodeKiln separates its **static showcase** (dashboard, sample packages, validation logs) from its **execution plane** (Docker + Harbor sandboxes). You can host both live without paid cloud credits.

## 1. Live Dashboard & Sample Showcase ($0 — GitHub Pages)

The [`.github/workflows/pages.yml`](../.github/workflows/pages.yml) workflow publishes `samples/factory_report.html` (as `index.html`), `samples/`, and `docs/` to GitHub Pages on every push to `main`:

1. In your GitHub repository, open **Settings -> Pages** and set **Source** to **GitHub Actions**.
2. Push to `main` (or trigger the `pages` workflow manually under **Actions**).
3. Judges can inspect the dashboard, 5x5 variation matrix, red-team logs, agent traces, and solve rates directly at `https://<owner>.github.io/<repo>/`.

## 2. Live Portal + Worker + Docker Sandboxes ($0 — Oracle Cloud Always Free + Cloudflare)

Free PaaS tiers (Render free, Vercel, Koyeb) do not permit Docker-in-Docker, which Harbor requires to run isolated task containers. To run the interactive `codekiln portal` and `codekiln worker` live for $0:

1. **Compute ($0 forever):** Provision an **Oracle Cloud Always Free** Ampere A1 ARM VM (up to 4 OCPUs, 24 GB RAM, 200 GB storage, Ubuntu 24.04) and install Docker, Python 3.12, `uv`, and `harbor==0.25.*`.
2. **Low-lag concurrency cap:** Keep `CODEKILN_SANDBOX_CONCURRENCY=1` in `.env` (already the default) so queued factory jobs execute one Harbor trial at a time without starving the portal HTTP server.
3. **Artifact storage ($0 up to 10 GB, zero egress):** Create a **Cloudflare R2** bucket and publish verified packages with:
   ```bash
   codekiln publish samples/click-* --to s3://<bucket>/packages --endpoint-url https://<account_id>.r2.cloudflarestorage.com
   ```
4. **HTTPS + Public URL ($0):** Expose `http://127.0.0.1:8765` through a free **Cloudflare Tunnel** (`cloudflared tunnel`) or Caddy reverse proxy with TLS, and protect access with `CODEKILN_PORTAL_TOKEN` or Google OIDC SSO (`docs/USAGE.md`).
5. **Free-tier LLM keys ($0):** Configure `CODEKILN_LLM_BASE_URL`, `CODEKILN_LLM_API_KEY`, and `CODEKILN_LLM_MODEL` in `.env` using a free tier (Groq, Google AI Studio Gemini OpenAI-compatible endpoint, GitHub Models, or OpenRouter `:free`).
