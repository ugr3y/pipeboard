# GitHub Actions Support — Architecture & Phase-by-Phase Spec

> **Branch:** `feat/github-actions`
> **Goal:** Support **Bitbucket Cloud Pipelines**, **GitHub Actions**, or **both side-by-side** in a single self-hosted PipeBoard instance, with zero breaking changes for existing Bitbucket-only `.env` configurations and SQLite databases.

---

## Confirmed Design Decisions

1. **Multi-provider coexistence:** A single PipeBoard instance can run Bitbucket-only, GitHub-only, or both simultaneously.
2. **Optional `GITHUB_OWNER`:** If `GITHUB_OWNER` is set, repository discovery is scoped to that org or user (`GITHUB_OWNER_TYPE=auto|org|user`). If omitted while `GITHUB_TOKEN` is configured, PipeBoard discovers all repositories accessible to the token via `GET /user/repos` (still filtered by `REPO_FILTER_REGEX`).
3. **Configurable `GITHUB_API_BASE`:** Defaults to `https://api.github.com` and can be overridden for GitHub Enterprise Server (GHES).
4. **Main table granularity (v1):** Keep **1 row per repository** showing its latest workflow run (with a workflow name badge and recent runs in the logs drawer), consistent with Bitbucket Cloud rows.
5. **Security / HTML, CSRF & Scope safety:** Never serialize upstream YAML/workflow metadata with raw `json.dumps()` + `| safe` in templates—use Jinja2's `| tojson` (HTML-safe JSON escaping) and escape any upstream API error strings before embedding in HTML responses. Protect state-changing browser routes (`POST /api/sync`, `/trigger`, `/rerun`) with stateless Fetch Metadata (`Sec-Fetch-Site`) + `Origin`/`Referer` CSRF validation, and enforce current provider/owner/workspace and `REPO_FILTER_REGEX` scope consistently across direct routes (cached & uncached), dashboard reads (rows, summaries, branches), poller refreshes, discovery, and webhooks.

   Cached Bitbucket repositories are scoped to `BITBUCKET_WORKSPACE`. Entries with an unknown workspace are hidden until rediscovered; if a newly discovered repository shares a slug with a different or unverifiable cached repository, the old cached runs and probe state are discarded rather than attributed to the new repository.

---

## GitHub Actions ↔ Bitbucket Pipelines Concept Map

| Concept | Bitbucket Cloud Pipelines | GitHub Actions |
| :--- | :--- | :--- |
| **Scope** | Workspace (`BITBUCKET_WORKSPACE`) | Org, User, or token-accessible repos (`GITHUB_OWNER`) |
| **Config files** | Single `bitbucket-pipelines.yml` at repo root | Multiple `.github/workflows/*.yml` (or `.yaml`) files |
| **Execution unit** | Pipeline Run (`uuid`, `build_number`) | Workflow Run (`id`, `run_number`, `workflow_id`, `name`) |
| **Sub-units** | Steps | Jobs (each job contains steps; mapped to `PipelineStep`) |
| **Manual triggers** | `pipelines.custom.<name>` with `variables` (`default`, `allowed-values`, `secured`) | `on: workflow_dispatch` with typed `inputs` (`string`, `choice`, `boolean`, `environment`) |
| **Trigger response** | Synchronous `201` returning created `PipelineRun` | Asynchronous `204 No Content` (no run ID; requires short delayed refresh) |
| **Re-run** | Re-trigger branch/custom pipeline | Native `POST /repos/{owner}/{repo}/actions/runs/{run_id}/rerun` |
| **Logs** | Plain-text per step, live-tailed while running | Plain-text per job via `302` redirect to signed blob URL (available once job finishes; must strip `Authorization` header on cross-host redirect) |
| **Auth** | Workspace Access Token (`bearer`) or App Password (`basic`) | Fine-grained or classic PAT (`Bearer <token>`) |
| **Webhooks** | `X-Event-Key` + `X-Hub-Signature-256` | `X-GitHub-Event` (`workflow_run`, `workflow_job`, `push`, `ping`) + `X-Hub-Signature-256` |

---

## Implementation Progress

| Phase | Scope | Status |
| :--- | :--- | :---: |
| **Phase 1** | Provider abstraction, multi-provider models & SQLite migration | **Done** |
| **Phase 2** | `GitHubProvider` REST client & `.github/workflows/*.yml` parser | **Done** |
| **Phase 3** | Multi-provider `Settings`, `PipelinePoller`, `/api/webhooks/github` & routes | **Done** |
| **Phase 4** | Unified dashboard UI, provider filter, GitHub trigger modal & log states | **Done** |
| **Phase 5** | End-to-end integration tests, `.env.example`, and `README.md` docs | Pending |

---

## Phase 1: Provider Abstraction & Data Model *(Done)*

Implemented and verified (`ruff check app tests` + 25 passing tests):

- **`app/providers/base.py` & `app/providers/__init__.py`:**
  - `CIProvider` runtime-checkable protocol covering discovery, probing, run listing, branches, trigger metadata, triggering, re-running, steps/jobs, and logs.
  - Shared exception hierarchy: `ProviderAPIError`, `ProviderRateLimitError`, `ProviderNotFoundError`.
  - Shared `strip_ansi()` helper.
- **`app/models.py`:**
  - `ProviderType` (`bitbucket` / `github`), `ProviderCapabilities`, and `make_repo_key()` (`bitbucket:<slug>` vs `github:<owner>/<repo>`).
  - `Repository`: added `provider`, `repo_key`, `owner`, `pipelines_url`, and `commit_url(commit_hash)`.
  - `PipelineRun`: added `provider`, `repo_key`, `workflow_id`, `workflow_name`, `run_url`.
  - `PipelineVariableDef`: added `input_type` (`string` | `choice` | `boolean` | `environment`), `required`, `description`.
  - `CustomPipelineDef`: added `id` (defaults to `name`) and `path` (for GitHub workflow file paths).
  - `DashboardSummary`: added `rate_limits: dict[str, str]`.
- **`app/providers/bitbucket.py` & `app/bitbucket_client.py`:**
  - `BitbucketProvider` implements `CIProvider` wrapping `BitbucketClient` with full backward compatibility.
  - `BitbucketAPIError` / `BitbucketRateLimitError` / `BitbucketNotFoundError` subclass the shared `Provider*Error` classes.
- **`app/database.py`:**
  - Upgraded `repositories` (PK `repo_key`) and `pipelines` (FK `repo_key`, plus `provider`, `workflow_id`, `workflow_name`, `run_url`).
  - Automatic in-place `_migrate_legacy_schema_if_needed()` on `Database.connect()` for existing Bitbucket-only SQLite databases.
  - Added `provider` filtering to `get_dashboard_items()` / `get_distinct_branches()` and provider-scoped `prune_missing_repositories(..., provider=...)`.
  - Maintained backward-compatible lookup fallback by bare `slug` where unambiguous.

---

## Phase 2: GitHub Actions Provider & Workflow YAML Parser *(Done)*

### 2.1 Workflow YAML Parser (`app/workflow_parser.py`)
- Parse `.github/workflows/*.yml` / `.yaml` content via `yaml.safe_load`.
- **YAML 1.1 `on:` gotcha:** PyYAML parses unquoted `on:` as boolean `True`; check both `"on"` and `True` keys on the root mapping.
- Support all valid `workflow_dispatch` shapes:
  - `on: workflow_dispatch` (string)
  - `on: [push, workflow_dispatch]` (list)
  - `on: { workflow_dispatch: null }` or `on: { workflow_dispatch: { inputs: { ... } } }` (mapping)
- Extract:
  - Workflow `name` (falling back to filename stem if omitted).
  - Whether `workflow_dispatch` is enabled.
  - Typed `inputs` mapped to `list[PipelineVariableDef]`:
    - `type`: `string` (default), `choice`, `boolean`, `environment`
    - `default`: stringified scalar (`bool` → `"true"`/`"false"`)
    - `options`: mapped to `allowed_values` (for `boolean`, populate `["false", "true"]` so UI renders clean options)
    - `required`: `bool(spec.get("required", False))`
    - `description`: optional string

### 2.2 GitHub REST API Client & Provider (`app/providers/github.py`)
- Implement `GitHubProvider` conforming to `CIProvider`:
  - `provider_type = ProviderType.GITHUB`, `display_name = "GitHub Actions"`
  - `capabilities = ProviderCapabilities(supports_live_logs=False, supports_secured_vars=False, supports_adhoc_vars=False, supports_native_rerun=True, supports_default_pipeline=False)`
- **HTTP Client Details:**
  - Base URL from `settings.github_api_base` (default `https://api.github.com`).
  - Headers: `Authorization: Bearer <token>`, `Accept: application/vnd.github+json`, `X-GitHub-Api-Version: 2022-11-28`, `User-Agent: PipeBoard/0.1.0`.
  - Pagination: parse RFC 5988 `Link` header for `rel="next"`, validating host matches `github_api_base`.
  - Rate limits: inspect HTTP `429` and HTTP `403` when `X-RateLimit-Remaining == "0"` or `Retry-After` is present; compute delay from `Retry-After` or `X-RateLimit-Reset - now` (clamped), invoke `on_rate_limit(delay)`, and raise `ProviderRateLimitError` when retries are exhausted.
- **Endpoints & Mapping:**
  - **Status normalization:**
    - `status in {"queued", "requested", "pending"}` → `PipelineStatus.PENDING`
    - `status == "waiting"` → `PipelineStatus.PAUSED`
    - `status == "in_progress"` → `PipelineStatus.IN_PROGRESS`
    - `status == "completed"` → map `conclusion`:
      - `success` → `SUCCESSFUL`
      - `failure` / `startup_failure` → `FAILED`
      - `timed_out` → `EXPIRED`
      - `cancelled` / `skipped` / `stale` → `STOPPED`
      - `action_required` → `PAUSED`
      - `neutral` → `SUCCESSFUL` (or `UNKNOWN`; document choice clearly)
  - **`list_repositories()`:**
    - `GITHUB_OWNER` empty → `GET /user/repos?per_page=100&sort=updated`
    - `GITHUB_OWNER_TYPE == "org"` → `GET /orgs/{owner}/repos?per_page=100`
    - `GITHUB_OWNER_TYPE == "user"` → `GET /users/{owner}/repos?per_page=100` (if `GITHUB_OWNER` matches authenticated `/user` login, prefer `/user/repos?affiliation=owner` filtered by owner so private repos are included)
    - `GITHUB_OWNER_TYPE == "auto"` → resolve owner type once via `GET /users/{owner}` (`type == "Organization"` vs `"User"`).
    - Filter by `settings.compiled_repo_filter` (match against `slug` or `full_name`).
  - **`probe_has_pipelines(repo)`:** `GET /repos/{owner}/{slug}/actions/workflows?per_page=100` → `True` if any workflow has `state == "active"`.
  - **`list_pipelines(repo, limit=10)`:** `GET /repos/{owner}/{slug}/actions/runs?per_page={limit}` → map each run to `PipelineRun` with `uuid=f"gh:{run['id']}"`, `build_number=run["run_number"]`, `workflow_id=str(run["workflow_id"])`, `workflow_name=run["name"]`, `ref_name=run["head_branch"]`, `commit_hash=run["head_sha"]`, `commit_message=(run.get("head_commit") or {}).get("message")`, `creator_name=(run.get("actor") or {}).get("login")`, `run_url=run["html_url"]`, `duration_seconds` derived from `run_started_at` / `created_at` → `updated_at` when completed.
  - **`list_branches(repo)`:** `GET /repos/{owner}/{slug}/branches?per_page=100`.
  - **`get_trigger_metadata(repo, branch)`:**
    - List active workflows via `GET /repos/{owner}/{slug}/actions/workflows`.
    - Fetch each workflow YAML at `ref=branch` via `GET /repos/{owner}/{slug}/contents/{path}?ref={branch}` (base64-decode `content`).
    - Parse with `app/workflow_parser.py` and return all `workflow_dispatch`-enabled workflows as `ParsedPipelinesYaml(has_default=False, custom=[...])`.
  - **`trigger_pipeline(repo, request)`:**
    - Require `request.custom_pipeline` (workflow ID or filename).
    - `POST /repos/{owner}/{slug}/actions/workflows/{workflow_id}/dispatches` with `{"ref": request.branch, "inputs": {v.key: v.value for v in request.variables}}`.
    - Expect `204 No Content` and return `None`.
  - **`rerun_pipeline(repo, target_run)`:**
    - Extract numeric `run_id` from `target_run.uuid` (`gh:<id>`).
    - `POST /repos/{owner}/{slug}/actions/runs/{run_id}/rerun` → returns `201` (empty body) → return `None`.
  - **`list_steps(repo, pipeline_uuid)`:**
    - `GET /repos/{owner}/{slug}/actions/runs/{run_id}/jobs?per_page=100` → map jobs to `list[PipelineStep]` (`uuid=str(job["id"])`, `name=job["name"]`, normalized status, duration from `started_at` → `completed_at`).
  - **`get_step_log(repo, pipeline_uuid, step_uuid, max_bytes=512_000)`:**
    - Request `GET /repos/{owner}/{slug}/actions/jobs/{job_id}/logs` with `follow_redirects=False`.
    - On `302`/`307`, fetch `Location` URL using a clean request **without** the GitHub `Authorization` header (signed blob storage rejects cross-origin Bearer auth).
    - On `404`/`410` (e.g., job still running or expired logs), return `""`.
    - Strip ANSI codes and truncate tail to `max_bytes`.

### 2.3 Phase 2 Tests
- `tests/test_workflow_parser.py`: all `on:` forms (including YAML 1.1 `True`), input types, defaults, options, required flags, malformed YAML.
- `tests/test_github_provider.py`: mock all GitHub endpoints via `httpx.MockTransport`, verifying `Link` pagination, org/user/all discovery, status/conclusion normalization, `302` blob redirect with **no** `Authorization` header leak, `403`/`429` rate limits, `204` dispatch, and native rerun.

---

## Phase 3: Configuration, Multi-Provider Poller & Webhooks *(Done)*

- **`app/config.py`:**
  - Make `bitbucket_workspace` and `bitbucket_token` default to `""`.
  - Add `github_token: str = ""`, `github_owner: str = ""`, `github_owner_type: Literal["auto", "org", "user"] = "auto"`, `github_api_base: str = "https://api.github.com"`, `github_webhook_secret: str = ""`.
  - Add helper properties: `bitbucket_enabled`, `github_enabled`, `enabled_providers`, `effective_github_webhook_secret`.
  - Validate via `@model_validator`: at least one provider must be configured; Bitbucket requires both `bitbucket_workspace` and `bitbucket_token` if either is set.
- **`app/poller.py`:**
  - Accept `providers: dict[ProviderType, CIProvider]` (keep backward compatibility if a single provider/client is passed in tests, or update cleanly).
  - Track per-provider `_rate_limit_until: dict[ProviderType, datetime]` and persist `rate_limit_until:{provider}` in `app_state`.
  - Scope `discover_repositories()` and `prune_missing_repositories()` per provider so an error or rate limit on one provider never impacts the other.
  - Support `refresh_repo(repo_key, force_probe=False, delay_seconds=0.0)` for asynchronous GitHub `workflow_dispatch` / `rerun` refreshes.
- **`app/main.py`:**
  - Instantiate configured providers into `app.state.providers: dict[ProviderType, CIProvider]` (plus `bitbucket_transport` and `github_transport` injection hooks for tests).
  - Update `/health` to include `providers`, `workspace` (if Bitbucket enabled), and `github_owner` (if GitHub enabled).
- **`app/routes/api.py` & `app/routes/ui.py`:**
  - Route all provider calls through `app.state.providers[repo.provider]` using `ProviderAPIError`.
  - Support `repo_key` (percent-encoded in URLs) with backward-compatible resolution of bare `repo_slug` where unambiguous (returning `409 Conflict` when a bare slug collides across providers or GitHub owners).
  - Enforce `BITBUCKET_WORKSPACE`, `GITHUB_OWNER`, and `REPO_FILTER_REGEX` on cached and uncached repository lookups (`403 Forbidden` when out of scope), dashboard reads (rows, summaries, branches), and poller refreshes; protect `POST /api/sync`, `/trigger`, and `/rerun` with stateless `Sec-Fetch-Site` + `Origin`/`Referer` CSRF checks.
  - Handle `None` return from `trigger_pipeline` / `rerun_pipeline` gracefully (`202 Accepted` JSON / HTMX toast *"Workflow dispatch queued..."* + delayed background refresh).
  - Add `POST /api/webhooks/github`:
    - Verify `X-Hub-Signature-256` with `effective_github_webhook_secret` (or Basic Auth fallback).
    - Return `200` on `X-GitHub-Event: ping`.
    - Accept `workflow_run`, `workflow_job`, and `push` events, resolve `github:{repository.full_name}`, check `GITHUB_OWNER` and `REPO_FILTER_REGEX`, and queue `poller.refresh_repo(...)`.
- **Post-Phase-3 Hardening *(Done — 88 passing tests)*:**
  - Validate discovery JSON shapes, per-item repository fields, and GitHub owner `type` so malformed `200` responses abort rather than pruning cached data.
  - Propagate transient `/user` lookup errors during GitHub user-repo discovery; on non-rate-limit `/user` `403` or truncated pagination, skip pruning, retry `/user` on subsequent discoveries for automatic recovery, preserve warnings across ordinary refresh ticks, and surface `incomplete_providers` / `warnings` to API and HTMX clients.
  - Run per-provider polling loops, `poll_once()`, concurrency semaphores, and discovery locks independently; recheck provider backoff after acquiring the discovery lock (recording new backoff before lock release) and surface `skipped_providers` or HTTP `429` on fully rate-limited syncs.
  - Surface and persist unexpected and API repository refresh errors in `last_sync_error` without sacrificing per-repo/per-provider isolation.
  - Restore valid persisted `rate_limit_until:*` windows on startup, skip rate-limited providers cleanly, and prune/ignore expired windows.
  - Discard stale cached Bitbucket runs/probe state atomically when a newly discovered repository under a different workspace or UUID reuses a slug.

---

## Phase 4: Unified Dashboard UI *(Done)*

Implemented and verified (`ruff check app tests` + 111 passing tests, including 23 UI tests in `tests/test_ui.py`):

- **Dashboard (`index.html`, `pipeline_rows.html`, new `partials/_macros.html`, `header_stats.html`, `status_banner.html`):**
  - Source pills for the Bitbucket workspace and GitHub owner (`GitHub · all accessible` when `GITHUB_OWNER` is empty); title, subtitle, footer, and empty state adapt to the enabled providers.
  - `All | Bitbucket | GitHub` provider filter (only when both providers are enabled) via a hidden `provider` input in `#filter-form`; unknown `provider` values fall back to `all` server-side.
  - Branch filter suggestions (`#known-branches`) are re-sent out-of-band on each table refresh, so they follow the selected provider.
  - Per-provider rate-limit banners (`summary.rate_limits`), shown alongside the (escaped) per-provider sync warning. Header stats and banner are shared partials used for both the initial render and OOB refreshes.
  - Rows: provider badge (multi-provider only), `repo.pipelines_url`, `repo.commit_url()`, linked run number (`run_url`), workflow-name badge, `repo_key | urlencode_path` in all HTMX URLs; GitHub Re-run posts a native rerun of the displayed run (`?pipeline_uuid=`), and the trigger button reads "Run workflow…".
- **Trigger modal (`trigger_modal.html`, `trigger_vars.html`, `pipeboard.js`):**
  - Driven by `ProviderCapabilities`: GitHub requires a workflow (no default option; the only dispatchable workflow is preselected; notice when none exist), hides "+ Add Variable" and the Secret toggle, and renders typed input rows (choice/boolean selects, required markers, description help text). Bitbucket UX is unchanged.
  - Variable defs still travel as `{{ custom_vars_json | tojson }}`; options are keyed by `CustomPipelineDef.id`.
- **Logs drawer (`logs_modal.html`, `logs_steps.html`, `step_log.html`):**
  - `Open in Bitbucket/GitHub ↗` links to `selected_run.run_url or repo.pipelines_url` and is OOB-updated when switching runs; the selected run is highlighted client-side.
  - Job tabs open in auto-refresh mode while a job runs **or** within the 90s log-publish grace period after it finishes; provider errors while checking job status stop polling and are shown instead of a "still running" notice.
  - GitHub jobs that are still running show a "waiting for job to finish" notice and poll every 5s; polling stops once the log arrives, or when the job has finished for longer than a 90s publish grace period with no log (expired/skipped jobs no longer poll forever).
- **Safety & feedback:** upstream URLs pass through a `safe_url` filter (http/https only) before reaching `href`; HTMX trigger errors (HTTP 400 HTML fragments) swap into the modal, and JSON errors from user-initiated requests surface as toasts (htmx 2 drops 4xx swaps by default).
- **Build:** `app/static/input.css` now scans `pipeboard.js` so Tailwind classes used only in JS-built rows are compiled.

---

## Phase 5: Integration Tests & Documentation

- End-to-end tests in `tests/test_routes.py` covering:
  - GitHub-only startup & dashboard rendering.
  - Hybrid Bitbucket + GitHub dashboard with provider filtering.
  - GitHub `workflow_dispatch` trigger modal, `204` async trigger, native rerun, job logs, and `POST /api/webhooks/github` (`ping`, `workflow_run`, invalid HMAC rejection).
  - XSS safety regression tests for script-breaking characters in YAML/workflow inputs.
- Update `.env.example` with commented GitHub Actions section and multi-provider guidance.
- Update `README.md` with:
  - Updated features & multi-provider description.
  - GitHub Fine-Grained PAT setup (`Actions: Read/Write`, `Contents: Read`, `Metadata: Read`), recommending least-privilege repository scoping (especially when `GITHUB_OWNER` is left empty), and Classic PAT notes.
  - GitHub webhook setup (`POST /api/webhooks/github`, `workflow_run` / `workflow_job` / `push`).
  - Updated configuration reference table.
- Final verification:
  - `.venv/bin/ruff check app tests`
  - `.venv/bin/pytest -v`
