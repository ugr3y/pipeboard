# PipeBoard

**PipeBoard** is a lightweight, self-hosted, open-source web dashboard for monitoring and triggering **Bitbucket Cloud Pipelines** and **GitHub Actions** workflows. Run it against Bitbucket only, GitHub only, or both side-by-side in one unified view.

It ships as a single Docker container with zero external database dependencies (local SQLite in WAL mode) and zero Node.js runtime requirements (FastAPI + Jinja2 + HTMX + Tailwind CSS).

## Features

- **Plug-and-Play Setup:** Start the container with no configuration and set it up in the browser: a setup wizard on first run (with read-only **Test connection** checks), then a Settings page for later changes, applied live without a restart. Environment variables and `.env` files remain fully supported for headless deployments and always take priority.
- **Single-Pane Multi-Provider Dashboard:** One row per repository showing latest run status, branch, custom pipeline or workflow name badge, short commit hash, author, duration, and relative timestamps. Covers every Bitbucket repository with `bitbucket-pipelines.yml` and every GitHub repository with active `.github/workflows/*.yml` workflows. When both providers are enabled, provider badges and an `All | Bitbucket | GitHub` filter appear.
- **Dynamic Trigger Modal:**
  - **Bitbucket:** Parses `bitbucket-pipelines.yml` on the selected branch to discover `custom` pipelines. It pre-populates YAML-defined variables, including defaults and `allowed-values`, and lets you add ad-hoc or secured variables.
  - **GitHub Actions:** Lists workflows with an `on: workflow_dispatch` trigger on the selected branch and renders their typed `inputs` (`string`, `choice`, `boolean`, `number`, `environment`) with defaults, required markers, and descriptions.
- **Re-runs:** Bitbucket re-triggers the branch or custom pipeline. GitHub uses the native workflow re-run API for the displayed run.
- **Run History & Logs Drawer:** Inspect recent runs per repository, browse steps or jobs, and view ANSI-cleaned terminal logs. Bitbucket step logs live-tail while running. GitHub job logs appear once each job finishes (GitHub only publishes them then), and the drawer waits for them automatically.
- **Smart Rate-Limit Protection:** A two-tier (active/idle) background poller per provider polls active runs frequently (`POLL_INTERVAL_ACTIVE`) and idle repositories gently (`POLL_INTERVAL_IDLE`), with bounded concurrency. It skips repositories without pipelines or workflows (re-probing hourly) and backs off on HTTP `429` or GitHub's primary and secondary rate-limited `403` responses. Each provider backs off independently, so one never stalls the other.
- **Optional Webhooks:** `POST /api/webhooks/bitbucket` and `POST /api/webhooks/github` trigger near-instant repository refreshes. Deliveries are verified with an HMAC secret (or Basic Auth), and bursts of events are coalesced so webhooks don't burn API budget.
- **Security Controls:** Optional HTTP Basic Auth (`DASHBOARD_PASSWORD`) across all UI/API routes, with `/health` as the only unauthenticated endpoint. Also includes `READ_ONLY_MODE=true` to disable triggers and re-runs, a Host allowlist (`ALLOWED_HOSTS`) against DNS rebinding, CSRF protection on state-changing routes, anti-framing headers, and consistent enforcement of the configured workspace, owner, and `REPO_FILTER_REGEX` scope.

---

## Quick Start

### Run the published image (one command, no config file)

Prebuilt `amd64` and `arm64` images are published to Docker Hub as [`ugr3y/pipeboard`](https://hub.docker.com/r/ugr3y/pipeboard). Pick a version from the [releases page](https://github.com/ugr3y/pipeboard/releases); the commands below use `1.0.0`.

```bash
docker run -d --name pipeboard --restart unless-stopped \
  -p 127.0.0.1:8000:8000 \
  -v pipeboard_data:/data \
  ugr3y/pipeboard:1.0.0
```

Open `http://localhost:8000`. With nothing configured, PipeBoard starts in **Setup Mode** and shows the setup wizard:

1. Enable **Bitbucket Cloud** and/or **GitHub Actions** and paste a token (see [Bitbucket Token Permissions](#bitbucket-token-permissions) and [GitHub Token Permissions](#github-token-permissions)). **Test connection** checks it with a read-only request before anything is saved.
2. Set a **dashboard password** unless PipeBoard will only ever be reachable from your own machine.
3. Click **Save & start PipeBoard**. The dashboard opens and the first sync starts straight away, without a restart.

Your settings are saved to `/data/config.json` in the `pipeboard_data` volume, next to the SQLite database, so they survive restarts and upgrades. Change them later on the [Settings page](#settings-page).

> **Keep `-p 127.0.0.1:8000:8000` until setup is complete.** With the default `ALLOWED_HOSTS`, setup needs no token because PipeBoard only answers to `localhost`. That check uses the `Host` header, which a script on another machine can fake, so the port must not be reachable from the network until setup is done. To set PipeBoard up from another machine, use [remote setup](#remote-setup-with-a-setup-token).

The newest patch of each `X.Y` line is also tagged `X.Y`, and the highest stable release is also tagged `latest` and, from `1.0.0`, `X`.

### Configure with environment variables (headless)

Every setting can also come from environment variables or a `.env` file. When a provider is configured that way, PipeBoard skips the wizard and starts straight into the dashboard, which suits automation and infrastructure-as-code.

1. Download that version's example config as `.env`:

   ```bash
   curl -fsSL -o .env https://raw.githubusercontent.com/ugr3y/pipeboard/v1.0.0/.env.example
   ```

2. Edit `.env` and configure **at least one** provider:
   - **Bitbucket Cloud:** `BITBUCKET_WORKSPACE` + `BITBUCKET_TOKEN`.
   - **GitHub Actions:** `GITHUB_ENABLED=true` + `GITHUB_TOKEN`, and optionally `GITHUB_OWNER`.
   - **Both:** set all of the above.

   Set `DASHBOARD_PASSWORD` too before exposing PipeBoard beyond your own machine.

3. Start the container:

   ```bash
   docker run -d --name pipeboard --restart unless-stopped -p 127.0.0.1:8000:8000 \
     --env-file .env \
     -v pipeboard_data:/data ugr3y/pipeboard:1.0.0
   ```

   To open PipeBoard from other machines, publish the port with `-p 8000:8000` and set `ALLOWED_HOSTS` (see [Network Access & Reverse Proxies](#network-access--reverse-proxies)).

Settings resolve in this order: **environment variables > `.env` > `/data/config.json` (browser settings) > defaults**. A value set in the environment or `.env` wins and is shown as **Managed by env** (read-only) on the Settings page. An empty value (`VAR=`) counts as unset, so it neither overrides the browser settings nor locks the field. The two styles mix: for example, set only `DASHBOARD_PASSWORD` in the environment and configure the providers in the browser.

To disable Bitbucket, leave both `BITBUCKET_WORKSPACE` and `BITBUCKET_TOKEN` empty or unset. To disable GitHub, leave `GITHUB_ENABLED` empty or unset (or set it to `false`). A `GITHUB_TOKEN` exported by the `gh` CLI, Codespaces or a CI runner is ignored unless `GITHUB_ENABLED=true`. A partial provider configuration, such as `BITBUCKET_WORKSPACE` without `BITBUCKET_TOKEN`, stops PipeBoard at startup with an error instead of falling back to Setup Mode.

### Build from source (Docker Compose)

Requires Docker Compose 2.24 or later.

```bash
git clone https://github.com/ugr3y/pipeboard.git
cd pipeboard
docker compose up -d --build
```

Open `http://localhost:8000` and finish setup in the browser. For a headless setup, run `cp .env.example .env` and edit `.env` first; Compose loads it when it exists.

Compose publishes PipeBoard on `127.0.0.1:8000` only. To open it from other machines, set `PIPEBOARD_BIND=0.0.0.0` in `.env` (or your shell) together with `ALLOWED_HOSTS` or `PUBLIC_ORIGIN`.

### Remote setup (with a setup token)

PipeBoard only answers to `localhost` and `127.0.0.1` by default. To open it by LAN IP, hostname or domain, set `ALLOWED_HOSTS` (or `PUBLIC_ORIGIN` behind a reverse proxy; see [Network Access & Reverse Proxies](#network-access--reverse-proxies)). In Setup Mode this makes the wizard ask for a **one-time setup token**, so nobody else on the network can configure your instance before you do:

```bash
docker run -d --name pipeboard --restart unless-stopped -p 8000:8000 \
  -e ALLOWED_HOSTS=pipeboard.lan,192.168.1.20 \
  -v pipeboard_data:/data ugr3y/pipeboard:1.0.0

docker logs pipeboard   # look for "one-time setup token: ..."
```

A new random token is printed once to the logs each time PipeBoard starts in Setup Mode. To choose the token yourself (for example where container logs are hard to reach), set `SETUP_TOKEN`; it is never logged. Repeated wrong tokens are rate-limited (`429`). Once setup completes, the token is discarded and `/setup` redirects to the dashboard.

> **Warning:** Without a dashboard password, anyone who can reach PipeBoard can trigger and re-run pipelines with your tokens, and change its settings. Set a password before exposing it beyond your own machine.

### Settings page

The **Settings** button in the dashboard header opens `/settings`, which uses the same form as the setup wizard. Saved changes apply immediately, without a restart.

- **Secrets stay hidden.** Saved tokens, webhook secrets and the password are never sent back to the browser; a **Saved** badge marks them instead. Leave a secret blank to keep it, or tick **Clear** to remove an optional one. Disabling a provider removes its token.
- **API base URLs:** changing `BITBUCKET_API_BASE` or `GITHUB_API_BASE` requires entering the provider's token again in the same save, so a saved token is never sent to a new server.
- **Password storage:** a password set in the browser is stored in `/data/config.json` only as a salted `scrypt` hash, never in plain text. After you change it, your browser asks for the new credentials. A `DASHBOARD_PASSWORD` in the environment overrides it.
- **Environment-managed fields** are read-only, and `DATABASE_PATH`, `CONFIG_PATH`, `ALLOWED_HOSTS`, `PUBLIC_ORIGIN`, `ALLOW_INSECURE_API_BASE` and `SETUP_TOKEN` can only be set in the environment.
- **Read-only mode:** with `READ_ONLY_MODE=true`, Settings can still be viewed (without secrets), but saving and Test Connection return `403`. If you turn read-only mode on from Settings, turn it off again with `READ_ONLY_MODE=false` in the environment (or by removing `read_only_mode` from `/data/config.json`) and restart.
- **Starting over:** delete `/data/config.json` and restart (`docker exec pipeboard rm /data/config.json && docker restart pipeboard`) to run the setup wizard again. Cached runs in `/data/pipeboard.db` are kept. A corrupt or invalid `config.json` stops PipeBoard at startup rather than silently resetting it.

> **Upgrading from an earlier version?** Existing `.env` files keep working, nothing is written to `/data/config.json` unless you save settings in the browser, and the SQLite database is migrated automatically on startup. Check these behaviour changes:
> - **Docker Compose binds to `127.0.0.1`:** if you open PipeBoard from other machines, set `PIPEBOARD_BIND=0.0.0.0` in `.env`. Compose 2.24 or later is required, because `.env` is now optional.
> - **`DATABASE_PATH` in old `.env` files:** earlier `.env.example` files set `DATABASE_PATH=./data/pipeboard.db`. With `docker run --env-file .env`, delete that line (or keep passing `-e DATABASE_PATH=/data/pipeboard.db`) so the database stays in the `/data` volume. Docker Compose sets the path for you.
> - **Host allowlist:** if you open PipeBoard by anything other than `localhost` / `127.0.0.1` (a LAN IP, hostname or domain), add it to `ALLOWED_HOSTS`, or set `PUBLIC_ORIGIN` behind a reverse proxy. Otherwise requests fail with `400 Invalid host header`.
> - **Webhooks:** deliveries are rejected with `403` unless a webhook secret or `DASHBOARD_PASSWORD` is configured.
> - **API docs:** `/docs`, `/redoc` and `/openapi.json` have been removed; they bypassed Basic Auth.
> - **GitHub Actions is opt-in:** set `GITHUB_ENABLED=true` together with `GITHUB_TOKEN`. A `GITHUB_TOKEN` on its own no longer enables GitHub, so a token already exported in your shell can't expose its repositories by accident. A GitHub-only setup without `GITHUB_ENABLED=true` fails to start with an error that says so.
> - **API base URLs:** `GITHUB_API_BASE` and `BITBUCKET_API_BASE` must be `https://` URLs whose host is a valid DNS name or IP address. Set `ALLOW_INSECURE_API_BASE=true` only for a local `http://` mock server.
> - **Uncached GitHub repositories:** with `GITHUB_OWNER` empty, only discovered repositories can be opened. URLs for other repositories return `404`.
>
> **Still using a Bitbucket App Password?** Atlassian has retired App Passwords (removal scheduled for July 28, 2026), so `username:app_password` credentials no longer authenticate. Create an [Atlassian API Token](#option-1-atlassian-api-token-all-plans--recommended-for-free--standard) and set `BITBUCKET_TOKEN=your_atlassian_email:api_token`, keeping `BITBUCKET_AUTH_TYPE=basic`. Note that the username part changes from your Bitbucket username to your Atlassian account email.

---

## Bitbucket Token Permissions

PipeBoard supports two Bitbucket Cloud authentication modes:

- **Atlassian API Token (`BITBUCKET_AUTH_TYPE=basic`)** — works on **all Bitbucket Cloud plans** (Free, Standard, and Premium) and replaces legacy App Passwords.
- **Workspace Access Token (`BITBUCKET_AUTH_TYPE=bearer`)** — requires a **Bitbucket Cloud Premium** plan.

### Option 1: Atlassian API Token (All Plans — Recommended for Free & Standard)
1. Go to your Atlassian account security settings (`https://id.atlassian.com/manage-profile/security/api-tokens`) and choose **Create API token with scopes** → **Bitbucket**.
2. Grant the minimum required scopes:
   - **`read:repository:bitbucket`**: required to list repositories, branches, and fetch `bitbucket-pipelines.yml`.
   - **`read:pipeline:bitbucket`**: required to list pipeline runs, steps, and fetch step logs.
   - **`write:pipeline:bitbucket`**: required to trigger and re-run pipelines *(omit if running with `READ_ONLY_MODE=true`)*.
3. Set in `.env`:
   ```env
   BITBUCKET_WORKSPACE=your-workspace-slug
   BITBUCKET_AUTH_TYPE=basic
   BITBUCKET_TOKEN=your_atlassian_email@example.com:your_atlassian_api_token
   ```
   *(PipeBoard accepts either `email:api_token` or a pre-encoded Base64 string.)*

### Option 2: Workspace Access Token (Bitbucket Cloud Premium Plan)
1. In Bitbucket Cloud, navigate to **Workspace settings → Access tokens → Create Workspace Access Token**.
2. Grant the minimum required scopes:
   - **`repository:read`**: required to list repositories, branches, and fetch `bitbucket-pipelines.yml`.
   - **`pipeline:read`**: required to list pipeline runs, steps, and fetch step logs.
   - **`pipeline:write`**: required to trigger and re-run pipelines *(omit if running with `READ_ONLY_MODE=true`)*.
3. Set in `.env`:
   ```env
   BITBUCKET_WORKSPACE=your-workspace-slug
   BITBUCKET_TOKEN=ATCTT3xFfGN0...
   BITBUCKET_AUTH_TYPE=bearer
   ```

*(Note: Single-repo **Repository Access Tokens** are not supported because repository discovery enumerates workspace repositories via `GET /2.0/repositories/{workspace}`, which requires workspace-level or user-level access rather than a single-repo token. Use an **Atlassian API Token** on Free and Standard plans.)*

---

## GitHub Token Permissions

### Fine-Grained Personal Access Token (Recommended)
1. In GitHub, go to **Settings → Developer settings → Personal access tokens → Fine-grained tokens → Generate new token**.
2. **Resource owner:** the organization or user whose repositories PipeBoard should show. Organizations may require an admin to approve the token.
3. **Repository access:** prefer **Only select repositories** and pick the repositories you want on the dashboard. This is especially important when `GITHUB_OWNER` is left empty, because PipeBoard then shows *every* repository the token can access.
4. **Repository permissions** (least privilege):

   | Permission | Access | Used for |
   | :--- | :--- | :--- |
   | **Actions** | Read and write | Listing workflows, runs, jobs, and logs (read); `workflow_dispatch` and re-runs (write). Use **Read-only** with `READ_ONLY_MODE=true`. |
   | **Contents** | Read-only | Listing branches and reading `.github/workflows/*.yml` to discover `workflow_dispatch` inputs. |
   | **Metadata** | Read-only | Repository discovery (selected automatically). |

5. Set in `.env`:
   ```env
   GITHUB_ENABLED=true
   GITHUB_TOKEN=github_pat_11AB...
   GITHUB_OWNER=your-org          # optional; omit to show all repos the token can access
   GITHUB_OWNER_TYPE=auto         # auto | org | user
   ```

### Classic Personal Access Token
Classic tokens work but cannot be limited to specific repositories. Grant the **`repo`** scope, which is required for private repositories and for triggering or re-running workflows. The `workflow` scope is **not** needed because PipeBoard never edits workflow files. Pair a classic token with `GITHUB_OWNER` and/or `REPO_FILTER_REGEX` to keep the dashboard focused.

### Repository Discovery
- **`GITHUB_OWNER` set:** PipeBoard lists that owner's repositories. With `GITHUB_OWNER_TYPE=auto` (default), it detects whether the owner is an organization or a user. If `GITHUB_OWNER` is your own login, PipeBoard includes your private repositories too. For another user's account, GitHub only exposes their public repositories.
- **`GITHUB_OWNER` empty:** PipeBoard lists every repository accessible to the token and logs a startup warning. Only discovered repositories can be opened, so the token can't be used to read arbitrary public repositories through PipeBoard. In both cases, repositories are then filtered by `REPO_FILTER_REGEX`, which is matched against the repository name and `owner/repo`.

Only repositories with at least one **active** workflow appear on the dashboard.

### GitHub Enterprise Server
Point `GITHUB_API_BASE` at your instance's REST API:
```env
GITHUB_API_BASE=https://github.example.com/api/v3
```
The URL must use `https://`, because the token is sent with every request.

### API Budget
Personal access tokens get 5,000 GitHub REST requests per hour. Each `POLL_INTERVAL_IDLE` cycle makes roughly `1 + N` requests for `N` repositories (repository discovery plus one run-list request per repository, plus an extra workflow-list request during hourly re-probing). At the default intervals (`POLL_INTERVAL_IDLE=180`, `POLL_INTERVAL_ACTIVE=15`), 100 idle repositories use about **2,000 requests/hour**, roughly 250 idle repositories approach the 5,000/hour limit, and each actively running repository adds about **240 requests/hour**. PipeBoard backs off for the full rate-limit reset window (including secondary rate limits) and shows a banner when limited. To stay comfortably within budget on larger accounts, raise `POLL_INTERVAL_IDLE` or narrow discovery with `GITHUB_OWNER`, `REPO_FILTER_REGEX`, or a fine-grained PAT scoped to selected repositories. Note that [webhooks](#optional-github-webhook-setup) deliver faster updates (with burst coalescing) rather than eliminating background polling.

---

## Configuration Reference

Settings resolve as **environment variables > `.env` > `/data/config.json` > defaults**. `/data/config.json` holds what you save in the setup wizard or on the [Settings page](#settings-page); every variable below except the network and storage ones (`ALLOWED_HOSTS`, `PUBLIC_ORIGIN`, `ALLOW_INSECURE_API_BASE`, `SETUP_TOKEN`, `DATABASE_PATH`, `CONFIG_PATH`) can be set there instead. A value from the environment or `.env` wins and is read-only in the browser. An empty value (`VAR=`) is treated as unset, so the next source (or the default) applies.

If no provider is configured anywhere, PipeBoard starts in Setup Mode. A partial or invalid configuration (for example `BITBUCKET_WORKSPACE` without `BITBUCKET_TOKEN`, an invalid URL or regex, or a corrupt `config.json`) stops it at startup with an error instead.

| Variable | Required | Default | Description |
| :--- | :---: | :--- | :--- |
| `BITBUCKET_WORKSPACE` | For Bitbucket | — | Bitbucket Cloud workspace slug. Set together with `BITBUCKET_TOKEN` to enable Bitbucket. |
| `BITBUCKET_TOKEN` | For Bitbucket | — | Atlassian API Token as `email:api_token` (`basic`, all plans) or Workspace Access Token (`bearer`, Premium). |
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
| `DASHBOARD_PASSWORD` | No | — | If set, protects all UI and API routes with HTTP Basic Auth. Strongly recommended for anything but local use. Overrides a password set in the browser (which is stored only as a salted `scrypt` hash). |
| `WEBHOOK_SECRET` | No | — | HMAC secret for `POST /api/webhooks/bitbucket` (and GitHub, if `GITHUB_WEBHOOK_SECRET` is empty). Webhooks are rejected unless a webhook secret or `DASHBOARD_PASSWORD` is set. |
| `ALLOWED_HOSTS` | No | `localhost,127.0.0.1` | Comma-separated hostnames PipeBoard answers to (e.g. `pipeboard.lan,192.168.1.20`). Supports `*.example.com` and `*` (any host; disables the protection). Names only, no ports. `localhost`, `127.0.0.1`, `[::1]` and the `PUBLIC_ORIGIN` host are always allowed. |
| `PUBLIC_ORIGIN` | No | — | The URL users open, e.g. `https://pipeboard.example.com` (scheme, host and optional port only; no wildcards). Set this behind a reverse proxy; its host is added to `ALLOWED_HOSTS` and used for CSRF checks. |
| `ALLOW_INSECURE_API_BASE` | No | `false` | Allow `http://` API base URLs. Only for local development against a mock server: tokens are sent in clear text. |
| `SETUP_TOKEN` | No | — | Fixed one-time token for [remote setup](#remote-setup-with-a-setup-token). Without it, a random token is printed to the logs when one is needed. Never logged; unused once setup is complete. |
| `READ_ONLY_MODE` | No | `false` | If `true`, hides trigger/re-run buttons and rejects trigger/re-run API calls and Settings changes with `403`. |
| `DATABASE_PATH` | No | `/data/pipeboard.db` | Local SQLite database file path. |
| `CONFIG_PATH` | No | `config.json` next to `DATABASE_PATH` | Where browser settings are saved (`/data/config.json` in Docker). Written atomically with `0600` permissions. |
| `REPO_FILTER_REGEX` | No | `.*` | Regex to include only matching repositories (e.g. `^(api\|web)-`). Matched against the slug, and for GitHub also `owner/repo`. |
| `LOG_LEVEL` | No | `INFO` | Python logging level (`DEBUG`, `INFO`, `WARNING`, `ERROR`, `CRITICAL`). |

---

## Network Access & Reverse Proxies

PipeBoard checks the `Host` header of every request against `ALLOWED_HOSTS`. This blocks DNS-rebinding attacks, where a malicious web page tricks your browser into sending requests to a PipeBoard instance on your network. `localhost`, `127.0.0.1` and `[::1]` are always allowed, so local access and the Docker health check keep working.

- **LAN or direct access:** list every name or IP users type into the browser, e.g. `ALLOWED_HOSTS=pipeboard.lan,192.168.1.20`.
- **Behind a reverse proxy:** set `PUBLIC_ORIGIN` to the URL users open, e.g. `PUBLIC_ORIGIN=https://pipeboard.example.com`. Its host is allowed automatically, and the CSRF check compares browser `Origin`/`Referer` headers against it. That covers TLS termination and proxies that rewrite `Host`.

PipeBoard's CSRF check doesn't read `X-Forwarded-Host` or `X-Forwarded-Proto` itself, because clients can forge them. (Uvicorn applies `X-Forwarded-Proto` only from trusted proxy addresses, loopback by default; see its `FORWARDED_ALLOW_IPS` setting.) When `PUBLIC_ORIGIN` is set, a browser origin on the public host must match it exactly, scheme included, so an `http://` downgrade is rejected even though the proxy talks to PipeBoard over plain http. If your proxy sends PipeBoard an internal hostname that isn't a loopback address (e.g. `Host: pipeboard:8000` from another Docker Compose service), either forward the original `Host` (as in the examples below) or also add that internal name to `ALLOWED_HOSTS`.

**nginx** (its default `proxy_set_header Host $proxy_host` sends the upstream name, so forward the original host):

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

**Caddy** (forwards the original `Host` by default):

```caddy
pipeboard.example.com {
    reverse_proxy 127.0.0.1:8000
}
```

**Apache** (`ProxyPreserveHost On` forwards the original `Host`):

```apache
<VirtualHost *:443>
    ServerName pipeboard.example.com
    ProxyPreserveHost On
    ProxyPass / http://127.0.0.1:8000/
    ProxyPassReverse / http://127.0.0.1:8000/
</VirtualHost>
```

With any of these, set `PUBLIC_ORIGIN=https://pipeboard.example.com` and a `DASHBOARD_PASSWORD`.

---

## Optional Bitbucket Webhook Setup

For near-instant updates when commits are pushed or pipelines start:

1. Generate a random secret and save it as the **Webhook secret** under **Settings → Security → Webhook secrets** (or set `WEBHOOK_SECRET` in `.env`).
2. In Bitbucket Cloud (**Workspace settings → Webhooks → Add webhook**):
   - **URL:** `https://your-pipeboard-host/api/webhooks/bitbucket`
   - **Secret:** Same value as `WEBHOOK_SECRET`
   - **Triggers:** `Repository: Push` (and optionally build/pipeline events).

When `WEBHOOK_SECRET` is configured, PipeBoard verifies the HMAC signature directly, so webhooks work even when `DASHBOARD_PASSWORD` is enabled. `X-Hub-Signature-256` must be a `sha256=` signature; the legacy `X-Hub-Signature` header also accepts `sha1=`. Without a secret, deliveries must carry Basic Auth credentials (when `DASHBOARD_PASSWORD` is set) or are rejected with `403`. Events for repositories outside `BITBUCKET_WORKSPACE` or `REPO_FILTER_REGEX` are acknowledged and ignored.

---

## Optional GitHub Webhook Setup

For near-instant updates when workflows start, finish, or code is pushed:

1. Generate a random secret (e.g. `openssl rand -hex 32`) and save it as the **GitHub webhook secret** under **Settings → Security → Webhook secrets** (or set `GITHUB_WEBHOOK_SECRET` in `.env`).
2. In GitHub, add a webhook at the **organization** level (**Settings → Webhooks → Add webhook**) to cover every repository, or on individual repositories:
   - **Payload URL:** `https://your-pipeboard-host/api/webhooks/github`
   - **Content type:** `application/json` *(required)*
   - **Secret:** Same value as `GITHUB_WEBHOOK_SECRET`
   - **Events:** *Let me select individual events* → **Workflow runs**, **Workflow jobs**, and **Pushes**.
3. GitHub sends a `ping` on creation. A green check under **Recent Deliveries** confirms PipeBoard accepted the signature.

PipeBoard verifies `X-Hub-Signature-256` (`sha256=` only) on every delivery, so webhooks work even when `DASHBOARD_PASSWORD` is enabled. Events for repositories outside `GITHUB_OWNER` or `REPO_FILTER_REGEX` are acknowledged and ignored. If no webhook secret is configured but `DASHBOARD_PASSWORD` is set, deliveries must instead carry Basic Auth credentials in the URL (`https://user:pass@host/...`). With neither configured, deliveries are rejected with `403`.

Webhooks speed up updates but don't replace polling. A burst of events for one repository (a push to a multi-job workflow sends many) triggers one refresh immediately and at most one more a few seconds later. Events for repositories PipeBoard hasn't discovered trigger at most one rediscovery per `POLL_INTERVAL_IDLE`.

---

## Local Development

Requires Python 3.12+.

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"

export DATABASE_PATH=./data/pipeboard.db
uvicorn app.main:create_app --factory --reload --port 8000
```

Then finish setup at `http://localhost:8000`, or configure a provider in `.env` first (`cp .env.example .env`, and uncomment its local `DATABASE_PATH` line instead of exporting it).

### Running Tests & Linting

```bash
ruff check app tests scripts
pytest
```

All upstream APIs are mocked with `httpx.MockTransport`, so the test suite needs no credentials or network access. `tests/test_integration.py` holds the end-to-end flows (GitHub-only, hybrid, `workflow_dispatch`, webhooks, XSS regressions, and the plug-and-play lifecycle: Setup Mode, browser setup, restart and Settings).

To smoke-test a locally built image the same way CI does (an environment-configured container, then Setup Mode through browser setup and a restart, then remote setup with a token):

```bash
docker build -t pipeboard:local .
scripts/smoke-test.sh pipeboard:local
```

### Releasing

Pushing a `vX.Y.Z` tag runs [`.github/workflows/release.yml`](.github/workflows/release.yml), which tests, smoke-tests both architectures and publishes a multi-arch (`amd64`/`arm64`) image to Docker Hub.

1. Bump the version in both `pyproject.toml` and `app/__init__.py` (and update the example version in [Quick Start](#quick-start) for stable releases on `main`), then merge that to `main` (or to a `release/X.Y` branch for a backport).
2. Tag the merge commit and push the tag:

   ```bash
   git checkout main && git pull
   git tag v1.2.3 && git push origin v1.2.3
   ```

The release fails if the tag isn't `vX.Y.Z` (or a `-alpha.N`, `-beta.N` or `-rc.N` pre-release), doesn't match both version strings, or points to a commit that isn't on `main` or a `release/*` branch. Protect `release/*` branches like `main`, since any commit on them can be released.

Images are always tagged with the exact version (`1.2.3`). `1.2`, `1` and `latest` move only when the release is the highest stable version in that line (`1` only from `1.0.0`), so a backport such as `v1.1.5` after `v1.2.0`, or re-running an older patch, never rolls them back. Pre-releases get only their exact version tag.

---

## Known Issues & Contributing

Open bugs, security hardening items, usability quirks, and documentation inaccuracies are tracked in [`docs/known-issues.md`](docs/known-issues.md) (each item has a stable `PB-###` or `DOC-##` ID, priority, and fix direction).

Contributions are welcome — feel free to pick up an open item from [`docs/known-issues.md`](docs/known-issues.md) or open a GitHub issue/PR referencing its ID, and include a regression test where applicable.

---

## License

MIT License — see [LICENSE](LICENSE).
