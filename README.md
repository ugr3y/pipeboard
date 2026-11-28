# PipeBoard

**PipeBoard** is a lightweight, self-hosted, open-source web dashboard for monitoring and triggering **Bitbucket Cloud Pipelines** across an entire workspace.

It ships as a single Docker container with zero external database dependencies (local SQLite in WAL mode) and zero Node.js runtime requirements (FastAPI + Jinja2 + HTMX + Tailwind CSS).

## Features

- **Single-Pane Workspace Dashboard:** View latest build status, branch, custom pipeline badge, short commit hash, author, duration, and relative timestamps for every repository with Bitbucket Pipelines enabled.
- **Dynamic Pipeline Trigger Modal:** Fetches available branches and parses `bitbucket-pipelines.yml` on the fly to discover `custom` pipelines, pre-populate YAML-defined variables (including defaults and `allowed-values`), and add ad-hoc or secured variables.
- **Build History & Step Logs Drawer:** Inspect the last 5 pipeline runs per repository, browse step statuses, and view ANSI-cleaned monospace terminal logs with automatic live tailing for running steps.
- **Smart Rate-Limit Protection:** Three-tier background poller polls active runs frequently (`POLL_INTERVAL_ACTIVE`), idle repos gently (`POLL_INTERVAL_IDLE`) behind an `asyncio.Semaphore(5)`, skips repos without `bitbucket-pipelines.yml` (re-probing hourly), and backs off automatically on HTTP `429`.
- **Optional Webhooks:** Expose `POST /api/webhooks/bitbucket` for instant repository refreshes on Bitbucket push/pipeline events, with optional HMAC signature validation (`WEBHOOK_SECRET`).
- **Security Controls:** Optional HTTP Basic Auth (`DASHBOARD_PASSWORD`) across all UI/API routes (while keeping `/health` open for probes) and `READ_ONLY_MODE=true` to disable all pipeline triggers.

---

## Quick Start (Docker Compose)

1. Clone the repository and create your environment file:

```bash
git clone https://github.com/ugr3y/pipeboard.git
cd pipeboard
cp .env.example .env
```

2. Edit `.env` with your Bitbucket Cloud workspace slug and access token (see [Bitbucket Token Permissions](#bitbucket-token-permissions) below).

3. Start PipeBoard:

```bash
docker compose up -d --build
```

4. Open `http://localhost:8000` in your browser.

---

## Bitbucket Token Permissions

PipeBoard works best with a **Bitbucket Cloud Workspace Access Token** (recommended, `BITBUCKET_AUTH_TYPE=bearer`), or an App Password / API token (`BITBUCKET_AUTH_TYPE=basic`).

### Creating a Workspace Access Token (Recommended)
1. In Bitbucket Cloud, navigate to **Workspace settings → Access tokens → Create Workspace Access Token**.
2. Grant the minimum required scopes:
   - **`repository:read`** — required to list repositories, branches, and fetch `bitbucket-pipelines.yml`.
   - **`pipeline:read`** — required to list pipeline runs, steps, and fetch step logs.
   - **`pipeline:write`** — required to trigger and re-run pipelines *(omit if running with `READ_ONLY_MODE=true`)*.
3. Set in `.env`:
   ```env
   BITBUCKET_WORKSPACE=your-workspace-slug
   BITBUCKET_TOKEN=ATCTT3xFfGN0...
   BITBUCKET_AUTH_TYPE=bearer
   ```

### Using Basic Auth (App Password)
If you use an App Password instead of a Workspace Access Token:
```env
BITBUCKET_AUTH_TYPE=basic
BITBUCKET_TOKEN=your_username:your_app_password
```
*(PipeBoard accepts either `username:app_password` or a pre-encoded Base64 string.)*

---

## Configuration Reference

All configuration is loaded from environment variables (or `.env`):

| Variable | Required | Default | Description |
| :--- | :---: | :--- | :--- |
| `BITBUCKET_WORKSPACE` | **Yes** | — | Bitbucket Cloud workspace slug. |
| `BITBUCKET_TOKEN` | **Yes** | — | Workspace/Repo Access Token (`bearer`) or `user:app_password` (`basic`). |
| `BITBUCKET_AUTH_TYPE` | No | `bearer` | `bearer` or `basic`. |
| `POLL_INTERVAL_ACTIVE` | No | `15` | Poll interval (seconds) for repos with `IN_PROGRESS` or `PENDING` runs. |
| `POLL_INTERVAL_IDLE` | No | `180` | Poll interval (seconds) for idle repos and workspace discovery. |
| `DASHBOARD_USERNAME` | No | `admin` | HTTP Basic Auth username (used when `DASHBOARD_PASSWORD` is set). |
| `DASHBOARD_PASSWORD` | No | — | If set, protects all UI and API routes with HTTP Basic Auth. |
| `WEBHOOK_SECRET` | No | — | Optional HMAC secret for verifying Bitbucket webhook deliveries (`X-Hub-Signature`). |
| `READ_ONLY_MODE` | No | `false` | If `true`, hides trigger/re-run buttons and rejects `POST` trigger API calls with `403`. |
| `DATABASE_PATH` | No | `/data/pipeboard.db` | Local SQLite database file path. |
| `REPO_FILTER_REGEX` | No | `.*` | Regex to include only matching repository slugs (e.g. `^(api\|web)-`). |
| `LOG_LEVEL` | No | `INFO` | Python logging level (`DEBUG`, `INFO`, `WARNING`, `ERROR`). |

---

## Optional Bitbucket Webhook Setup

For near-instant updates when commits are pushed or pipelines start:

1. Generate a random secret and set `WEBHOOK_SECRET` in `.env`.
2. In Bitbucket Cloud (**Workspace settings → Webhooks → Add webhook**):
   - **URL:** `https://your-pipeboard-host/api/webhooks/bitbucket`
   - **Secret:** Same value as `WEBHOOK_SECRET`
   - **Triggers:** `Repository: Push` (and optionally build/pipeline events).

When `WEBHOOK_SECRET` is configured, PipeBoard verifies the `X-Hub-Signature-256` / `X-Hub-Signature` HMAC header directly so webhooks work cleanly even when `DASHBOARD_PASSWORD` is enabled.

---

## Local Development

Requires Python 3.12+.

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"

cp .env.example .env
# Edit .env with your credentials

uvicorn app.main:create_app --factory --reload --port 8000
```

### Running Tests & Linting

```bash
ruff check app tests
pytest
```

---

## Roadmap / Upcoming Features

- **GitHub Actions Support (In Progress):** Monitor and trigger GitHub Actions workflows alongside Bitbucket Cloud Pipelines in the same unified dashboard (Bitbucket-only, GitHub-only, or both side-by-side), including `workflow_dispatch` inputs, job logs, native re-runs, and GitHub webhook support.

---

## License

MIT License — see [LICENSE](LICENSE).
