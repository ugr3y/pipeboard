<p align="center">
  <img src="https://raw.githubusercontent.com/ugr3y/pipeboard/main/app/static/favicon.svg" alt="PipeBoard logo" width="64" height="64" />
</p>

<h1 align="center">PipeBoard</h1>

<p align="center">
  <strong>One fast, self-hosted dashboard to monitor, inspect, and trigger Bitbucket Cloud Pipelines and GitHub Actions.</strong>
</p>

<p align="center">
  <a href="https://github.com/ugr3y/pipeboard/actions/workflows/ci.yml"><img src="https://github.com/ugr3y/pipeboard/actions/workflows/ci.yml/badge.svg" alt="CI" /></a>
  <a href="https://github.com/ugr3y/pipeboard/releases"><img src="https://img.shields.io/github/v/release/ugr3y/pipeboard?display_name=tag&sort=semver" alt="Latest Release" /></a>
  <a href="https://hub.docker.com/r/ugr3y/pipeboard"><img src="https://img.shields.io/docker/pulls/ugr3y/pipeboard?logo=docker&logoColor=white" alt="Docker Pulls" /></a>
  <a href="https://hub.docker.com/r/ugr3y/pipeboard/tags"><img src="https://img.shields.io/badge/arch-amd64%20%7C%20arm64-blue" alt="Architectures: amd64 | arm64" /></a>
  <a href="https://github.com/ugr3y/pipeboard/blob/main/LICENSE"><img src="https://img.shields.io/github/license/ugr3y/pipeboard" alt="MIT License" /></a>
</p>

<p align="center">
  <a href="#quick-start">Quick Start</a> ·
  <a href="#screenshots">Screenshots</a> ·
  <a href="#features">Features</a> ·
  <a href="#provider-token-permissions">Tokens</a> ·
  <a href="#configuration">Configuration</a> ·
  <a href="#security--networking">Security &amp; Proxies</a>
</p>

<br />

<p align="center">
  <img src="https://raw.githubusercontent.com/ugr3y/pipeboard/main/docs/images/dashboard.png" alt="PipeBoard unified dashboard showing Bitbucket Cloud Pipelines and GitHub Actions runs side by side" width="100%" />
</p>

---

**PipeBoard** brings your **Bitbucket Cloud Pipelines** and **GitHub Actions** workflows into a single live status board. Run it against Bitbucket only, GitHub only, or both side-by-side — with zero external databases, zero Node.js runtime, and plug-and-play setup straight from the browser.

| | |
| :--- | :--- |
| **Deployment** | Single multi-arch Docker container (`amd64` / `arm64`) — start with one command, no config file required |
| **Storage** | Embedded SQLite in WAL mode (zero external DB dependencies) |
| **Stack** | FastAPI + Jinja2 + HTMX + Tailwind CSS (compiled into the image; zero Node.js at runtime) |
| **Providers** | Bitbucket Cloud Pipelines, GitHub Actions (including GitHub Enterprise Server), or both unified |

---

## Quick Start

Prebuilt `amd64` and `arm64` images are published to Docker Hub as [`ugr3y/pipeboard`](https://hub.docker.com/r/ugr3y/pipeboard). Pick a version from the [releases page](https://github.com/ugr3y/pipeboard/releases); the examples below use `1.0.0`.

### Start in one command (no config file)

```bash
docker run -d --name pipeboard --restart unless-stopped \
  -p 127.0.0.1:8000:8000 \
  -v pipeboard_data:/data \
  ugr3y/pipeboard:1.0.0
```

Open `http://localhost:8000`. With nothing configured, PipeBoard starts in **Setup Mode** and walks you through three steps:

1. **Connect a provider** — enable Bitbucket Cloud and/or GitHub Actions, paste a token (see [Provider Token Permissions](#provider-token-permissions)), and click **Test connection** to verify access with a read-only probe.
2. **Secure the dashboard** — set a dashboard password if PipeBoard will be reachable beyond your own machine.
3. **Save & start PipeBoard** — settings are persisted to `/data/config.json` (next to the SQLite database) and syncing starts immediately without a container restart.

> **Keep `-p 127.0.0.1:8000:8000` until setup is complete.** With the default `ALLOWED_HOSTS`, local setup requires no setup token because PipeBoard only answers to `localhost`. That check reads the `Host` header, which a non-browser script on another machine can forge, so do not publish the port on all interfaces before setup completes. To configure PipeBoard over a LAN or reverse proxy, use **Remote setup (with a setup token)** below.

The newest patch of each `X.Y` line is also tagged `X.Y`, and the highest stable release is tagged `latest` and, from `1.0.0`, `X`.

<details>
<summary><strong>Headless deployment (environment variables / <code>.env</code>)</strong></summary>

Every setting can also be supplied via environment variables or a `.env` file. When a provider is configured through the environment, PipeBoard skips the setup wizard and boots directly into the dashboard — ideal for automation and infrastructure-as-code.

1. Download that version's example config as `.env`:

   ```bash
   curl -fsSL -o .env https://raw.githubusercontent.com/ugr3y/pipeboard/v1.0.0/.env.example
   ```

2. Edit `.env` and configure **at least one** provider:
   - **Bitbucket Cloud:** `BITBUCKET_WORKSPACE` + `BITBUCKET_TOKEN`. An Atlassian API token goes in as `email:api_token` (from 1.1.0, the email can go in `BITBUCKET_EMAIL` instead).
   - **GitHub Actions:** `GITHUB_ENABLED=true` + `GITHUB_TOKEN`, and optionally `GITHUB_OWNER`.
   - **Both:** set all of the above.

   Set `DASHBOARD_PASSWORD` before exposing PipeBoard beyond your own machine.

3. Start the container:

   ```bash
   docker run -d --name pipeboard --restart unless-stopped \
     -p 127.0.0.1:8000:8000 \
     --env-file .env \
     -v pipeboard_data:/data \
     ugr3y/pipeboard:1.0.0
   ```

   To open PipeBoard from other machines, publish `-p 8000:8000` and set `ALLOWED_HOSTS` or `PUBLIC_ORIGIN` (see [Security & Networking](#security--networking)).

Settings resolve as **environment variables > `.env` > `/data/config.json` (browser settings) > defaults**. Values set in the environment or `.env` win and appear as **Managed by env** (read-only) on the Settings page. An empty value (`VAR=`) counts as unset, so it neither overrides browser settings nor locks the field. You can mix both styles — for example, set `DASHBOARD_PASSWORD` in the environment and configure providers in the browser.

To disable Bitbucket, leave both `BITBUCKET_WORKSPACE` and `BITBUCKET_TOKEN` empty or unset. To disable GitHub, leave `GITHUB_ENABLED` empty or unset (or `false`); a `GITHUB_TOKEN` exported by `gh`, Codespaces, or a CI runner is ignored unless `GITHUB_ENABLED=true`. A partial provider configuration (such as `BITBUCKET_WORKSPACE` without `BITBUCKET_TOKEN`) stops PipeBoard at startup with an error instead of falling back to Setup Mode.

</details>

<details>
<summary><strong>Build from source (Docker Compose)</strong></summary>

Requires Docker Compose 2.24 or later.

```bash
git clone https://github.com/ugr3y/pipeboard.git
cd pipeboard
docker compose up -d --build
```

Open `http://localhost:8000` and complete setup in the browser. For a headless setup, run `cp .env.example .env` and edit `.env` first; Compose loads it automatically when present.

Compose binds to `127.0.0.1:8000` by default. To expose PipeBoard on your LAN, set `PIPEBOARD_BIND=0.0.0.0` in `.env` (or your shell) alongside `ALLOWED_HOSTS` or `PUBLIC_ORIGIN`.

</details>

<details>
<summary><strong>Remote setup (with a one-time setup token)</strong></summary>

PipeBoard only answers to `localhost` and `127.0.0.1` by default. To reach it by LAN IP, hostname, or domain, set `ALLOWED_HOSTS` (or `PUBLIC_ORIGIN` behind a reverse proxy). In Setup Mode, this automatically requires a **one-time setup token** so nobody else on the network can claim your instance first:

```bash
docker run -d --name pipeboard --restart unless-stopped \
  -p 8000:8000 \
  -e ALLOWED_HOSTS=pipeboard.lan,192.168.1.20 \
  -v pipeboard_data:/data \
  ugr3y/pipeboard:1.0.0

docker logs pipeboard   # look for "one-time setup token: ..."
```

A fresh random token is printed once to the logs each time PipeBoard starts in Setup Mode. Where container logs are inconvenient to read, supply your own token via `SETUP_TOKEN` (never logged). Repeated wrong tokens are rate-limited (`429`). Once setup completes, the token is discarded and `/setup` redirects to the dashboard.

> **Warning:** Without a dashboard password, anyone who can reach PipeBoard can trigger or re-run pipelines with your tokens and change its settings. Always set a password before exposing PipeBoard beyond localhost.

</details>

<details>
<summary><strong>Settings page, live reloads &amp; resetting configuration</strong></summary>

Click **Settings** in the dashboard header to open `/settings`. Changes apply live without restarting the container:

- **Secrets stay hidden:** Saved tokens, webhook secrets, and the dashboard password are never sent back to the browser; a green **Saved** badge marks them instead. Leave a secret blank to keep it, or check **Clear** to remove an optional one. Disabling a provider deletes its stored token.
- **API base URL protection:** Changing `BITBUCKET_API_BASE` or `GITHUB_API_BASE` requires re-entering the provider's token in the same save so a stored token is never sent to a different server.
- **Password hashing:** A password saved in the browser is stored in `/data/config.json` only as a salted `scrypt` hash, never in plain text. After changing it, your browser prompts for the new credentials. A `DASHBOARD_PASSWORD` in the environment always overrides it.
- **Environment-only fields:** `DATABASE_PATH`, `CONFIG_PATH`, `ALLOWED_HOSTS`, `PUBLIC_ORIGIN`, `ALLOW_INSECURE_API_BASE`, and `SETUP_TOKEN` can only be set in the environment; any field set via env or `.env` is shown read-only.
- **Read-only mode:** When `READ_ONLY_MODE=true`, Settings remain viewable (without secrets), while saves and Test Connection return `403`. If you enable read-only mode from Settings, turn it back off with `READ_ONLY_MODE=false` in the environment (or remove `read_only_mode` from `/data/config.json`) and restart.
- **Starting over:** Remove `/data/config.json` and restart (`docker exec pipeboard rm /data/config.json && docker restart pipeboard`) to re-enter Setup Mode. Cached runs in `/data/pipeboard.db` are preserved. A corrupt or invalid `config.json` stops PipeBoard at startup rather than silently resetting it.

</details>

<details>
<summary><strong>Upgrading from 1.0.0 to 1.1.0</strong></summary>

Existing `.env` files and saved settings keep working unless they hit one of the stricter Bitbucket checks below. Each one stops PipeBoard at startup (GitHub included) with a message that names the setting, where 1.0.0 started and then failed every Bitbucket request:

- **New `BITBUCKET_EMAIL` (optional):** with `BITBUCKET_AUTH_TYPE=basic`, put your Atlassian account email here and only the API token in `BITBUCKET_TOKEN`. `BITBUCKET_TOKEN=email:api_token` and its pre-encoded Base64 form still work; set the email in one place, not both. The browser form has a matching "Atlassian email" field.
- **Basic tokens need an email:** with `BITBUCKET_AUTH_TYPE=basic`, a `BITBUCKET_TOKEN` that is neither `email:api_token` nor its Base64 encoding now stops startup unless `BITBUCKET_EMAIL` is set. In 1.0.0 it was sent as if pre-encoded and Bitbucket answered `401`.
- **`BITBUCKET_EMAIL` requires Basic auth:** the code default is still `bearer`, so set `BITBUCKET_AUTH_TYPE=basic` alongside it; an email with Bearer auth stops startup.
- **`BITBUCKET_WORKSPACE` must be a slug:** a pasted `bitbucket.org/<workspace>/...` URL is trimmed to the slug. Any other value with `/`, `:`, `@` or spaces (such as an SSH remote or `workspace/repo`) stops startup.

</details>

<details>
<summary><strong>Upgrading from an earlier version (0.1.0 → 1.0.0)</strong></summary>

Existing `.env` files continue to work, nothing is written to `/data/config.json` unless you save settings in the browser, and SQLite schema migrations run automatically on startup. Review these behavior changes before upgrading:

- **Docker Compose binds to `127.0.0.1`:** If you access PipeBoard from other machines, set `PIPEBOARD_BIND=0.0.0.0` in `.env`. Docker Compose 2.24 or later is required because `.env` is now optional.
- **`DATABASE_PATH` in old `.env` files:** Earlier `.env.example` files set `DATABASE_PATH=./data/pipeboard.db`. With `docker run --env-file .env`, remove that line (or keep passing `-e DATABASE_PATH=/data/pipeboard.db`) so SQLite stays inside the `/data` volume. Docker Compose sets this automatically.
- **Host allowlist (`ALLOWED_HOSTS`):** Opening PipeBoard by anything other than `localhost` / `127.0.0.1` (a LAN IP, hostname, or domain) requires listing it in `ALLOWED_HOSTS`, or setting `PUBLIC_ORIGIN` behind a reverse proxy. Otherwise requests fail with `400 Invalid host header`.
- **Webhooks require authentication:** Deliveries are rejected with `403` unless a webhook secret or `DASHBOARD_PASSWORD` is configured.
- **OpenAPI docs removed:** `/docs`, `/redoc`, and `/openapi.json` were removed because they bypassed Basic Auth.
- **GitHub Actions is opt-in:** Set `GITHUB_ENABLED=true` alongside `GITHUB_TOKEN`. A `GITHUB_TOKEN` on its own no longer enables GitHub, preventing shell-exported tokens from exposing repositories unexpectedly. A GitHub-only config without `GITHUB_ENABLED=true` exits at startup with an explicit message.
- **Strict `LOG_LEVEL` validation:** Earlier releases fell back to `INFO` on unknown values. Starting in `1.0.0`, unknown values (such as `trace`, `verbose`, or `NOTSET`) stop PipeBoard at startup. Use one of `DEBUG`, `INFO`, `WARNING` (`WARN`), `ERROR`, or `CRITICAL` (`FATAL`) — case-insensitive.
- **API base URL validation:** `GITHUB_API_BASE` and `BITBUCKET_API_BASE` must be `https://` URLs with a valid DNS hostname or IP address. Set `ALLOW_INSECURE_API_BASE=true` only for a local `http://` mock server.
- **Uncached GitHub repositories:** When `GITHUB_OWNER` is empty, only discovered repositories can be opened; URLs for other repositories return `404`.
- **Bitbucket App Passwords retired:** Atlassian has retired legacy App Passwords (removal scheduled for July 28, 2026), so `username:app_password` credentials no longer authenticate. Create an Atlassian API Token (see [Provider Token Permissions](#provider-token-permissions)) and set `BITBUCKET_TOKEN=your_atlassian_email:api_token` with `BITBUCKET_AUTH_TYPE=basic` (note the switch from Bitbucket username to Atlassian account email).

</details>

---

## Screenshots

### Dynamic Trigger Modal
Parses `bitbucket-pipelines.yml` (`custom` pipelines & variables) and GitHub `.github/workflows/*.yml` (`workflow_dispatch` typed inputs — `choice`, `string`, `boolean`, `number`, `environment`) directly from the selected branch, pre-filling defaults, required markers, and descriptions.

<p align="center">
  <img src="https://raw.githubusercontent.com/ugr3y/pipeboard/main/docs/images/trigger-modal.png" alt="PipeBoard dynamic trigger modal displaying GitHub Actions workflow_dispatch typed inputs" width="100%" />
</p>

### Run History & Logs Drawer
Browse recent runs per repository, switch across steps or jobs, and inspect ANSI-cleaned terminal output without leaving the dashboard. Bitbucket step logs live-tail while running; GitHub job logs load automatically as soon as each job completes.

<p align="center">
  <img src="https://raw.githubusercontent.com/ugr3y/pipeboard/main/docs/images/logs-drawer.png" alt="PipeBoard run history and step logs drawer displaying recent runs, step statuses, and ANSI-cleaned pytest logs" width="100%" />
</p>

### Plug-and-Play Setup Wizard
Start an empty container and connect Bitbucket Cloud, GitHub Actions, or both right in the browser — complete with read-only **Test connection** checks and live apply without restarting.

<p align="center">
  <img src="https://raw.githubusercontent.com/ugr3y/pipeboard/main/docs/images/setup-wizard.png" alt="PipeBoard plug-and-play setup wizard with Bitbucket Cloud and GitHub Actions verified connections" width="100%" />
</p>

---

## Features

- **Unified Multi-Provider View** — One compact row per repository showing latest status, build number, branch, custom pipeline or workflow badge, short commit SHA & subject, author, duration, and relative timestamps. Filter live by search query, status (`Running`, `Failed`, `Successful`), branch, and provider (`All | Bitbucket | GitHub`).
- **Plug-and-Play Browser Setup & Live Settings** — Zero-config onboarding via `/setup` and runtime changes via `/settings` without restarting. Environment variables and `.env` remain first-class for headless deployments and always take priority.
- **Dynamic Pipeline & Workflow Triggers** — Inspects `bitbucket-pipelines.yml` and `.github/workflows/*.yml` on the chosen branch to render custom variables (with defaults, `allowed-values`, and secured/ad-hoc entries) and typed `workflow_dispatch` inputs automatically.
- **One-Click Re-runs** — Re-triggers branch or custom pipelines on Bitbucket and uses GitHub's native workflow re-run API for the displayed run.
- **Run History & ANSI-Cleaned Logs** — Slide-over drawer with recent runs, per-step/job tabs, one-click log copy, external links back to Bitbucket/GitHub, live-tailing for active Bitbucket steps, and automatic waiting for GitHub job logs.
- **Rate-Limit-Aware Two-Tier Polling** — Polls active runs quickly (`POLL_INTERVAL_ACTIVE`) and idle repos gently (`POLL_INTERVAL_IDLE`) with bounded concurrency. Skips repos without pipelines/workflows (re-probing hourly) and backs off independently per provider on HTTP `429` and GitHub primary/secondary `403` rate limits.
- **Optional Verified Webhooks** — `POST /api/webhooks/bitbucket` and `POST /api/webhooks/github` trigger near-instant refreshes with HMAC signature verification and burst coalescing so multi-job workflows never exhaust API budgets.
- **Hardened by Default** — Optional HTTP Basic Auth (`DASHBOARD_PASSWORD`) protecting every UI and API route (only `/health` is unauthenticated), `READ_ONLY_MODE=true`, Host allowlist (`ALLOWED_HOSTS`) against DNS rebinding, CSRF origin checks, clickjacking headers (`X-Frame-Options: DENY`, CSP `frame-ancestors 'none'`), and strict workspace/owner/`REPO_FILTER_REGEX` scoping.

---

## Provider Token Permissions

Use least-privilege tokens for each provider you enable. Expand the guides below for exact scopes, GitHub Enterprise Server settings, and API budget estimates.

<details>
<summary><strong>Bitbucket Cloud Token Permissions (Atlassian API Token &amp; Workspace Access Token)</strong></summary>

PipeBoard supports two Bitbucket Cloud authentication modes:

- **Atlassian API Token (`BITBUCKET_AUTH_TYPE=basic`)** — works on **all Bitbucket Cloud plans** (Free, Standard, and Premium) and replaces retired App Passwords.
- **Workspace Access Token (`BITBUCKET_AUTH_TYPE=bearer`)** — requires a **Bitbucket Cloud Premium** plan.

#### Option 1: Atlassian API Token (All Plans — Recommended for Free &amp; Standard)

1. Open Atlassian account security settings (`https://id.atlassian.com/manage-profile/security/api-tokens`) and select **Create API token with scopes** → **Bitbucket**.
2. Grant the minimum required scopes:
   - **`read:repository:bitbucket`** — list repositories, branches, and read `bitbucket-pipelines.yml`.
   - **`read:pipeline:bitbucket`** — list pipeline runs, steps, and fetch step logs.
   - **`write:pipeline:bitbucket`** — trigger and re-run pipelines *(omit when running with `READ_ONLY_MODE=true`)*.
3. Configure in the browser or `.env`:
   ```env
   BITBUCKET_WORKSPACE=your-workspace-slug
   BITBUCKET_AUTH_TYPE=basic
   BITBUCKET_TOKEN=your_atlassian_email@example.com:your_atlassian_api_token
   ```
   *(`BITBUCKET_WORKSPACE` is the slug from `bitbucket.org/<workspace>`. The email is the one of the Atlassian account that created the token. `BITBUCKET_TOKEN` also accepts `email:api_token` pre-encoded as Base64. From 1.1.0, you can instead set `BITBUCKET_EMAIL=your_atlassian_email@example.com` and only the token in `BITBUCKET_TOKEN`, and a pasted workspace URL is trimmed to its slug. The browser form has separate email and token fields.)*

#### Option 2: Workspace Access Token (Bitbucket Cloud Premium)

1. In Bitbucket Cloud, go to **Workspace settings → Access tokens → Create Workspace Access Token**.
2. Grant the minimum required scopes:
   - **`repository:read`** — list repositories, branches, and read `bitbucket-pipelines.yml`.
   - **`pipeline:read`** — list pipeline runs, steps, and fetch step logs.
   - **`pipeline:write`** — trigger and re-run pipelines *(omit when running with `READ_ONLY_MODE=true`)*.
3. Configure in the browser or `.env`:
   ```env
   BITBUCKET_WORKSPACE=your-workspace-slug
   BITBUCKET_TOKEN=ATCTT3xFfGN0...
   BITBUCKET_AUTH_TYPE=bearer
   ```

*(Single-repo **Repository Access Tokens** are not supported because repository discovery enumerates workspace repositories via `GET /2.0/repositories/{workspace}`, which requires workspace-level or user-level access. Use an **Atlassian API Token** on Free and Standard plans.)*

</details>

<details>
<summary><strong>GitHub Actions Token Permissions, Discovery, GHES &amp; API Budget</strong></summary>

#### Fine-Grained Personal Access Token (Recommended)

1. In GitHub, go to **Settings → Developer settings → Personal access tokens → Fine-grained tokens → Generate new token**.
2. **Resource owner:** the organization or user whose repositories PipeBoard should monitor (organizations may require admin approval).
3. **Repository access:** prefer **Only select repositories** and choose the repos you want on the dashboard — especially when leaving `GITHUB_OWNER` blank, since PipeBoard otherwise shows *every* repository accessible to the token.
4. **Repository permissions** (least privilege):

   | Permission | Access | Used for |
   | :--- | :--- | :--- |
   | **Actions** | Read and write | Listing workflows, runs, jobs, and logs (read); `workflow_dispatch` and re-runs (write). Use **Read-only** with `READ_ONLY_MODE=true`. |
   | **Contents** | Read-only | Listing branches and reading `.github/workflows/*.yml` to discover `workflow_dispatch` inputs. |
   | **Metadata** | Read-only | Repository discovery (selected automatically). |

5. Configure in the browser or `.env`:
   ```env
   GITHUB_ENABLED=true
   GITHUB_TOKEN=github_pat_11AB...
   GITHUB_OWNER=your-org          # optional; omit to show all repos the token can access
   GITHUB_OWNER_TYPE=auto         # auto | org | user
   ```

#### Classic Personal Access Token

Classic tokens work but cannot be scoped to individual repositories. Grant the **`repo`** scope (required for private repos and triggering/re-running workflows). The `workflow` scope is **not** needed because PipeBoard never modifies workflow files. Pair a classic token with `GITHUB_OWNER` and/or `REPO_FILTER_REGEX`.

#### Repository Discovery

- **`GITHUB_OWNER` set:** lists that owner's repositories. `GITHUB_OWNER_TYPE=auto` detects org vs. user automatically. If `GITHUB_OWNER` is your own login, your private repositories are included; for another user's account, GitHub only exposes public repositories.
- **`GITHUB_OWNER` empty:** lists every repository accessible to the token and logs a startup warning. Only discovered repositories can be opened, so the token cannot be used to read arbitrary public repositories through PipeBoard.

In both cases, repositories are filtered by `REPO_FILTER_REGEX` (matched against the repo name and `owner/repo`). Only repositories with at least one **active** workflow appear on the dashboard.

#### GitHub Enterprise Server

Point `GITHUB_API_BASE` at your instance's REST API (`https://` required because the token is sent with every request):

```env
GITHUB_API_BASE=https://github.example.com/api/v3
```

#### API Budget

Personal access tokens receive 5,000 GitHub REST requests per hour. Each `POLL_INTERVAL_IDLE` cycle uses roughly `1 + N` requests for `N` repositories (discovery + one run-list call per repo, plus an extra workflow-list call during hourly re-probing). At the defaults (`POLL_INTERVAL_IDLE=180`, `POLL_INTERVAL_ACTIVE=15`):

- **100 idle repos** ≈ **2,000 requests/hour**
- **~250 idle repos** approaches the **5,000/hour** limit
- **Each actively running repo** adds ≈ **240 requests/hour**

PipeBoard backs off for the full rate-limit reset window (including secondary rate limits) and displays a status banner when throttled. On larger accounts, raise `POLL_INTERVAL_IDLE` or narrow discovery with `GITHUB_OWNER`, `REPO_FILTER_REGEX`, or a repository-scoped fine-grained PAT. Webhooks speed up updates (with burst coalescing) rather than replacing background polling.

</details>

---

## Configuration

Settings resolve in strict precedence order:

```text
environment variables  >  .env  >  /data/config.json (browser settings)  >  defaults
```

Every setting below — except the network and storage variables (`ALLOWED_HOSTS`, `PUBLIC_ORIGIN`, `ALLOW_INSECURE_API_BASE`, `SETUP_TOKEN`, `DATABASE_PATH`, `CONFIG_PATH`) — can be configured either in the browser (`/setup` / `/settings`) or via environment variables. Empty values (`VAR=`) count as unset and fall through to the next source or default.

<details>
<summary><strong>Full Configuration Reference (24 environment variables)</strong></summary>

| Variable | Required | Default | Description |
| :--- | :---: | :--- | :--- |
| `BITBUCKET_WORKSPACE` | For Bitbucket | — | Bitbucket Cloud workspace slug (`acme` for `bitbucket.org/acme`; from 1.1.0, a pasted URL is trimmed to the slug). Set together with `BITBUCKET_TOKEN` to enable Bitbucket. |
| `BITBUCKET_EMAIL` | No | — | *1.1.0+.* Email of the Atlassian account that created the API token, for `basic` auth with only the token in `BITBUCKET_TOKEN`. Leave empty when `BITBUCKET_TOKEN` is already `email:api_token`, and for `bearer`. |
| `BITBUCKET_TOKEN` | For Bitbucket | — | Atlassian API Token as `email:api_token`, or only the token with `BITBUCKET_EMAIL` (`basic`, all plans), or Workspace Access Token (`bearer`, Premium). |
| `BITBUCKET_AUTH_TYPE` | No | `bearer` | `basic` (Atlassian API Token, all plans) or `bearer` (Workspace Access Token, Premium). |
| `BITBUCKET_API_BASE` | No | `https://api.bitbucket.org/2.0` | Bitbucket Cloud REST API base URL. Must be `https://` (see `ALLOW_INSECURE_API_BASE`). |
| `GITHUB_ENABLED` | For GitHub | `false` | Set to `true` to enable GitHub Actions. Requires `GITHUB_TOKEN`. |
| `GITHUB_TOKEN` | For GitHub | — | Fine-grained or classic PAT. Ignored unless `GITHUB_ENABLED=true`. |
| `GITHUB_OWNER` | No | — | Org or user login to scope discovery. Empty = all repositories accessible to the token. |
| `GITHUB_OWNER_TYPE` | No | `auto` | `auto`, `org`, or `user`. |
| `GITHUB_API_BASE` | No | `https://api.github.com` | GitHub REST API base URL (override for GitHub Enterprise Server). Must be `https://`. |
| `GITHUB_WEBHOOK_SECRET` | No | — | HMAC secret for `POST /api/webhooks/github`. Falls back to `WEBHOOK_SECRET` if empty. |
| `POLL_INTERVAL_ACTIVE` | No | `15` | Poll interval (seconds) for repos with running or pending runs (min `5`). |
| `POLL_INTERVAL_IDLE` | No | `180` | Poll interval (seconds) for idle repos and repository discovery (min `15`). |
| `DASHBOARD_USERNAME` | No | `admin` | HTTP Basic Auth username (used when `DASHBOARD_PASSWORD` is set). |
| `DASHBOARD_PASSWORD` | No | — | Protects all UI and API routes with HTTP Basic Auth (only `/health` is unauthenticated). Strongly recommended beyond localhost. Overrides a browser-set password (stored as a salted `scrypt` hash). |
| `WEBHOOK_SECRET` | No | — | HMAC secret for `POST /api/webhooks/bitbucket` (and GitHub when `GITHUB_WEBHOOK_SECRET` is empty). Webhooks are rejected unless a webhook secret or `DASHBOARD_PASSWORD` is configured. |
| `ALLOWED_HOSTS` | No | `localhost,127.0.0.1` | Comma-separated hostnames PipeBoard answers to (e.g. `pipeboard.lan,192.168.1.20`). Supports `*.example.com` and `*` (disables protection). Names only, no ports. `localhost`, `127.0.0.1`, `[::1]`, and the `PUBLIC_ORIGIN` host are always allowed. |
| `PUBLIC_ORIGIN` | No | — | Public URL users open, e.g. `https://pipeboard.example.com` (scheme, host, and optional port; no wildcards). Set behind a reverse proxy; its host is added to `ALLOWED_HOSTS` and used for CSRF verification. |
| `ALLOW_INSECURE_API_BASE` | No | `false` | Allow `http://` API base URLs. For local mock development only — tokens are sent in clear text. |
| `SETUP_TOKEN` | No | — | Fixed one-time token for remote setup. When unset, a random token is logged once in non-loopback Setup Mode. Never logged; unused after setup completes. |
| `READ_ONLY_MODE` | No | `false` | Hides trigger/re-run buttons and rejects trigger, re-run, Settings save, and Test Connection requests with `403`. |
| `DATABASE_PATH` | No | `/data/pipeboard.db` | Local SQLite database file path. |
| `CONFIG_PATH` | No | `config.json` next to `DATABASE_PATH` | Path where browser-configured settings are saved (`/data/config.json` in Docker). Written atomically with `0600` permissions. |
| `REPO_FILTER_REGEX` | No | `.*` | Regex to include only matching repositories (e.g. `^(api\|web)-`). Matched against the slug, and for GitHub also `owner/repo`. |
| `LOG_LEVEL` | No | `INFO` | Python logging level (`DEBUG`, `INFO`, `WARNING`/`WARN`, `ERROR`, `CRITICAL`/`FATAL`, case-insensitive). Unknown values (including `NOTSET`) fail startup. |

</details>

---

## Security & Networking

PipeBoard ships with DNS-rebinding protection (`ALLOWED_HOSTS`), same-origin CSRF checks (`PUBLIC_ORIGIN`), anti-framing headers (`X-Frame-Options: DENY` and CSP `frame-ancestors 'none'`), optional Basic Auth (`DASHBOARD_PASSWORD`), read-only enforcement (`READ_ONLY_MODE`), and authenticated webhooks.

<details>
<summary><strong>Network Access &amp; Reverse Proxies (nginx, Caddy, Apache)</strong></summary>

PipeBoard validates the `Host` header of every request against `ALLOWED_HOSTS` to block DNS-rebinding attacks. `localhost`, `127.0.0.1`, and `[::1]` are always allowed so local access and the Docker health check keep working.

- **LAN / direct access:** list every hostname or IP users open in the browser, e.g. `ALLOWED_HOSTS=pipeboard.lan,192.168.1.20`.
- **Behind a reverse proxy:** set `PUBLIC_ORIGIN` to the exact URL users visit, e.g. `PUBLIC_ORIGIN=https://pipeboard.example.com`. Its host is added to `ALLOWED_HOSTS` automatically, and CSRF checks compare browser `Origin`/`Referer` headers against it (covering TLS termination and proxies that rewrite `Host`).

PipeBoard's CSRF check intentionally ignores `X-Forwarded-Host` and `X-Forwarded-Proto` because clients can forge them. (Uvicorn honors `X-Forwarded-Proto` only from trusted proxy IPs, loopback by default; see its `FORWARDED_ALLOW_IPS` flag.) When `PUBLIC_ORIGIN` is set, browser origins on the public host must match its scheme exactly, rejecting `http://` downgrades. If your proxy forwards an internal non-loopback `Host` (e.g. `Host: pipeboard:8000` in Docker Compose), either forward the original `Host` (as below) or add that internal name to `ALLOWED_HOSTS`.

**nginx** *(override default `proxy_set_header Host $proxy_host`)*:

```nginx
server {
    listen 443 ssl;
    server_name pipeboard.example.com;

    location / {
        proxy_pass http://127.0.0.1:8000;
        proxy_set_header Host $host;
    }
}
```

**Caddy** *(forwards the original `Host` by default)*:

```caddy
pipeboard.example.com {
    reverse_proxy 127.0.0.1:8000
}
```

**Apache** *(`ProxyPreserveHost On` forwards the original `Host`)*:

```apache
<VirtualHost *:443>
    ServerName pipeboard.example.com
    ProxyPreserveHost On
    ProxyPass / http://127.0.0.1:8000/
    ProxyPassReverse / http://127.0.0.1:8000/
</VirtualHost>
```

With any reverse proxy, set `PUBLIC_ORIGIN=https://pipeboard.example.com` and configure a `DASHBOARD_PASSWORD`.

</details>

<details>
<summary><strong>Optional Bitbucket Webhook Setup</strong></summary>

For near-instant updates when commits are pushed or pipelines start:

1. Generate a random secret (e.g. `openssl rand -hex 32`) and save it under **Settings → Security → Webhook secrets** (or set `WEBHOOK_SECRET` in `.env`).
2. In Bitbucket Cloud (**Workspace settings → Webhooks → Add webhook**):
   - **URL:** `https://your-pipeboard-host/api/webhooks/bitbucket`
   - **Secret:** Same value as `WEBHOOK_SECRET`
   - **Triggers:** `Repository: Push` (and optionally build/pipeline events).

When `WEBHOOK_SECRET` is set, PipeBoard verifies the HMAC signature directly so webhooks work even when `DASHBOARD_PASSWORD` is enabled. `X-Hub-Signature-256` requires a `sha256=` signature; the legacy `X-Hub-Signature` header also accepts `sha1=`. Without a secret, deliveries must send Basic Auth credentials (when `DASHBOARD_PASSWORD` is set) or are rejected with `403`. Events for repositories outside `BITBUCKET_WORKSPACE` or `REPO_FILTER_REGEX` are acknowledged and ignored.

</details>

<details>
<summary><strong>Optional GitHub Webhook Setup</strong></summary>

For near-instant updates when workflows start, finish, or commits are pushed:

1. Generate a random secret (e.g. `openssl rand -hex 32`) and save it as the **GitHub webhook secret** under **Settings → Security → Webhook secrets** (or set `GITHUB_WEBHOOK_SECRET` in `.env`).
2. In GitHub, add a webhook at the **organization** level (**Settings → Webhooks → Add webhook**) to cover all repos, or on individual repositories:
   - **Payload URL:** `https://your-pipeboard-host/api/webhooks/github`
   - **Content type:** `application/json` *(required)*
   - **Secret:** Same value as `GITHUB_WEBHOOK_SECRET`
   - **Events:** *Let me select individual events* → **Workflow runs**, **Workflow jobs**, and **Pushes**.
3. GitHub sends a `ping` on creation — a green check under **Recent Deliveries** confirms PipeBoard accepted the signature.

PipeBoard verifies `X-Hub-Signature-256` (`sha256=` only) on every delivery, so webhooks work alongside `DASHBOARD_PASSWORD`. Events for repositories outside `GITHUB_OWNER` or `REPO_FILTER_REGEX` are acknowledged and ignored. If no webhook secret is set but `DASHBOARD_PASSWORD` is configured, deliveries must include Basic Auth credentials in the URL (`https://user:pass@host/...`). With neither configured, deliveries return `403`.

Webhooks accelerate updates without replacing polling. A burst of events for a single repository triggers one refresh immediately and at most one trailing refresh a few seconds later; events for undiscovered repositories trigger at most one rediscovery per `POLL_INTERVAL_IDLE`.

</details>

---

## Development & Releasing

<details>
<summary><strong>Local Development, Tests &amp; Docker Smoke Test</strong></summary>

Requires Python 3.12+.

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"

export DATABASE_PATH=./data/pipeboard.db
uvicorn app.main:create_app --factory --reload --port 8000
```

Finish setup at `http://localhost:8000`, or configure a provider in `.env` first (`cp .env.example .env`, and uncomment its local `DATABASE_PATH` line instead of exporting it).

#### Running Linting & Tests

```bash
ruff check app tests scripts
pytest
```

All upstream APIs are mocked with `httpx.MockTransport`, so the test suite needs no credentials or network access. `tests/test_integration.py` covers end-to-end flows (GitHub-only, hybrid, `workflow_dispatch`, webhooks, XSS regressions, and the full plug-and-play lifecycle).

#### Local Docker Smoke Test

Run the same container smoke suite CI executes (env-configured startup, Setup Mode through browser setup and restart, and remote setup with a token):

```bash
docker build -t pipeboard:local .
scripts/smoke-test.sh pipeboard:local
```

</details>

<details>
<summary><strong>Releasing a New Version</strong></summary>

Pushing a `vX.Y.Z` tag triggers [`.github/workflows/release.yml`](https://github.com/ugr3y/pipeboard/blob/main/.github/workflows/release.yml), which runs the test suite, smoke-tests both architectures, and publishes a multi-arch (`amd64`/`arm64`) image to Docker Hub.

1. Bump the version in both `pyproject.toml` and `app/__init__.py` (and update the example version in [Quick Start](#quick-start) for stable releases on `main`), then merge to `main` (or `release/X.Y` for a backport).
2. Tag the merge commit and push the tag:

   ```bash
   git checkout main && git pull
   git tag v1.2.3 && git push origin v1.2.3
   ```

The release workflow fails if the tag is not `vX.Y.Z` (or a `-alpha.N`, `-beta.N`, or `-rc.N` pre-release), does not match both version strings, or points to a commit outside `main` and `release/*` branches. Protect `release/*` branches like `main`.

Images always receive their exact version tag (`1.2.3`). Floating tags (`1.2`, `1`, and `latest`) move only when the release is the highest stable version in that line (`1` only from `1.0.0`), so backports never roll them back. Pre-releases receive only their exact version tag.

</details>

---

## Contributing & License

Open bugs, hardening tasks, and documentation items are tracked in [`docs/known-issues.md`](https://github.com/ugr3y/pipeboard/blob/main/docs/known-issues.md) with stable `PB-###` / `DOC-##` IDs. Contributions are welcome — pick up an open item or open an issue/PR referencing its ID, with a regression test where applicable.

Released under the **MIT License** — see [LICENSE](https://github.com/ugr3y/pipeboard/blob/main/LICENSE).
