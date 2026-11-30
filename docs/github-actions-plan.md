# GitHub Actions Support — Architecture & Phase-by-Phase Spec

> **Branch:** `feat/github-actions`
> **Goal:** Support **Bitbucket Cloud Pipelines**, **GitHub Actions**, or **both side-by-side** in a single self-hosted PipeBoard instance, with zero breaking changes for existing Bitbucket-only `.env` configurations and SQLite databases.

---

## Confirmed Design Decisions

1. **Multi-provider coexistence:** A single PipeBoard instance can run Bitbucket-only, GitHub-only, or both simultaneously.
2. **Optional `GITHUB_OWNER`:** If `GITHUB_OWNER` is set, repository discovery is scoped to that org or user (`GITHUB_OWNER_TYPE=auto|org|user`). If omitted while GitHub is enabled (`GITHUB_ENABLED=true` + `GITHUB_TOKEN`; the opt-in was added in Batch 4 of the known-issues fixes), PipeBoard discovers all repositories accessible to the token via `GET /user/repos` (still filtered by `REPO_FILTER_REGEX`).
3. **Configurable `GITHUB_API_BASE`:** Defaults to `https://api.github.com` and can be overridden for GitHub Enterprise Server (GHES).
4. **Main table granularity (v1):** Keep **1 row per repository** showing its latest workflow run (with a workflow name badge and recent runs in the logs drawer), consistent with Bitbucket Cloud rows.
5. **Security / HTML, CSRF & Scope safety:** Never serialize upstream YAML/workflow metadata with raw `json.dumps()` + `| safe` in templates—use Jinja2's `| tojson` (HTML-safe JSON escaping), validate upstream `href` URLs to `http://`/`https://` via `safe_url`, and escape any upstream API error strings before embedding in HTML responses. Protect state-changing browser routes (`POST /api/sync`, `/trigger`, `/rerun`) with stateless Fetch Metadata (`Sec-Fetch-Site`) + `Origin`/`Referer` CSRF validation, and enforce current provider/owner/workspace and `REPO_FILTER_REGEX` scope consistently across direct routes (cached & uncached), dashboard reads (rows, summaries, branches), poller refreshes, discovery, and webhooks.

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
| **Auth** | Atlassian API Token (`basic`, all plans) or Workspace Access Token (`bearer`, Premium) | Fine-grained or classic PAT (`Bearer <token>`) |
| **Webhooks** | `X-Event-Key` + `X-Hub-Signature-256` | `X-GitHub-Event` (`workflow_run`, `workflow_job`, `push`, `ping`) + `X-Hub-Signature-256` |

---

## Implementation Progress

| Phase | Scope | Status |
| :--- | :--- | :---: |
| **Phase 1** | Provider abstraction, multi-provider models & SQLite migration | **Done** |
| **Phase 2** | `GitHubProvider` REST client & `.github/workflows/*.yml` parser | **Done** |
| **Phase 3** | Multi-provider `Settings`, `PipelinePoller`, `/api/webhooks/github` & routes | **Done** |
| **Phase 4** | Unified dashboard UI, provider filter, GitHub trigger modal & log states | **Done** |
| **Phase 5** | End-to-end integration tests, `.env.example`, and `README.md` docs | **Done** |

---

## Phase 1: Provider Abstraction & Data Model *(Done)*

Implemented and verified (`ruff check app tests` + 25 passing tests):

- **`app/providers/base.py` & `app/providers/__init__.py`:**
  - `CIProvider` runtime-checkable protocol covering discovery, probing, run listing, branches, trigger metadata, triggering, re-running, steps/jobs, and logs.
  - Shared exception hierarchy: `ProviderAPIError`, `ProviderRateLimitError`, `ProviderNotFoundError`.
  - Shared `strip_ansi()` (strips leading UTF-8 BOM, CSI, and OSC sequences), `truncate_log_tail()` (output strictly `<= max_bytes` including the truncation header), `StreamingLogTailBuffer` / `RollingTailBuffer`, and normalized API URL validation helpers (`normalized_url_origin`, `validate_same_api_url`).
- **`app/models.py`:**
  - `ProviderType` (`bitbucket` / `github`), `ProviderCapabilities`, and `make_repo_key()` (`bitbucket:<slug>` vs owner-qualified `github:<owner>/<repo>`, raising `ValueError` if a GitHub key lacks an owner).
  - `Repository`: added `provider`, `repo_key`, `owner`, `pipelines_url`, and `commit_url(commit_hash)`.
  - `PipelineRun`: added `provider`, `repo_key` (required when `provider == ProviderType.GITHUB`), `workflow_id`, `workflow_name`, `run_url`.
  - `PipelineVariableDef`: added `input_type` (`string` | `choice` | `boolean` | `environment` | `number`), `required`, `description`.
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
  - Headers: `Authorization: Bearer <token>`, `Accept: application/vnd.github+json`, `X-GitHub-Api-Version: 2022-11-28`, `User-Agent: PipeBoard/<version>`.
  - Pagination: parse RFC 5988 `Link` header for `rel="next"`, validating normalized `(scheme, hostname, effective_port)` and the configured API base path prefix (e.g. `/api/v3/` on GHES).
  - Rate limits: inspect HTTP `429`, HTTP `403` when `X-RateLimit-Remaining == "0"` or `Retry-After` is present, and secondary/abuse HTTP `403` bodies mentioning `"secondary rate limit"` or `"abuse detection"`; compute the full delay from `Retry-After` or `X-RateLimit-Reset - now` (capped at 86,400 s, 60 s fallback), invoke `on_rate_limit(delay)`, and fail fast with `ProviderRateLimitError` rather than sleeping inline beyond 5 s.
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
      - `neutral` → `SUCCESSFUL` (retaining `raw_result="NEUTRAL"`)
  - **`list_repositories()`:**
    - `GITHUB_OWNER` empty → `GET /user/repos?per_page=100&sort=updated`
    - `GITHUB_OWNER_TYPE == "org"` → `GET /orgs/{owner}/repos?per_page=100`
    - `GITHUB_OWNER_TYPE == "user"` → `GET /users/{owner}/repos?per_page=100` (if `GITHUB_OWNER` matches authenticated `/user` login, prefer `/user/repos?affiliation=owner` filtered by owner so private repos are included)
    - `GITHUB_OWNER_TYPE == "auto"` → resolve owner type once via `GET /users/{owner}` (`type == "Organization"` vs `"User"`).
    - Filter by `settings.compiled_repo_filter` (match against `slug` or `full_name`).
  - **`probe_has_pipelines(repo)`:** `GET /repos/{owner}/{slug}/actions/workflows?per_page=100` (capped at 2 pages / 200 workflows, logging an info notice if truncated) → `True` if any workflow has `state == "active"`.
  - **`list_pipelines(repo, limit=10)`:** `GET /repos/{owner}/{slug}/actions/runs?per_page={limit}` → map each run to `PipelineRun` with `uuid=f"gh:{run['id']}"`, `build_number=run["run_number"]`, `workflow_id=str(run["workflow_id"])`, `workflow_name=run["name"]`, `ref_name=run["head_branch"]` (`ref_type="tag"` for `release`, `"ref"` for ambiguous ref events, `"branch"` otherwise), `commit_hash=run["head_sha"]`, `commit_message=(run.get("head_commit") or {}).get("message")`, `creator_name=(run.get("actor") or {}).get("login")`, `run_url=run["html_url"]`, `duration_seconds` derived from `run_started_at` / `created_at` → `updated_at` when completed.
  - **`list_branches(repo)`:** `GET /repos/{owner}/{slug}/branches?per_page=100` (capped at 4 pages / 400 branches, logging an info notice if truncated).
  - **`get_trigger_metadata(repo, branch)`:**
    - List active workflows via `GET /repos/{owner}/{slug}/actions/workflows`.
    - Fetch each workflow YAML at `ref=branch` via `GET /repos/{owner}/{slug}/contents/{path}?ref={branch}` (base64-decode `content`, wrapping malformed JSON/base64 and `encoding: "none"` >1 MB files as `GitHubAPIError`).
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
    - Validate numeric `job_id`, then request `GET /repos/{owner}/{slug}/actions/jobs/{job_id}/logs` with `follow_redirects=False`.
    - Resolve `Location` with `urljoin`: follow `301`/`308` permanent redirects only on the same normalized API origin/path prefix with auth retained (up to 3 hops, supporting renamed repos).
    - On `302`/`307`, stream the `Location` URL via `_blob_client` (**without** `Authorization`, `follow_redirects=False`, manually following at most 3 `https://` — or base-scheme — hops) into a `StreamingLogTailBuffer` that strips UTF-8 BOM and CSI/OSC ANSI escapes incrementally before tail-capping.
    - On `404`/`410` (e.g., job still running or expired logs), return `""`.
    - Strip UTF-8 BOM and CSI/OSC ANSI codes, and return output strictly `<= max_bytes` UTF-8 bytes including the truncation header.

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
    - Verify `X-Hub-Signature-256` (`sha256=` only) with `effective_github_webhook_secret` (or Basic Auth fallback). Since Batch 3 (PB-011), deliveries are rejected with `403` when neither a webhook secret nor `DASHBOARD_PASSWORD` is configured.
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

- **Dashboard (`index.html`, `pipeline_rows.html`, new `partials/_macros.html`, `header_stats.html`, `status_banner.html`, `branch_datalist.html`):**
  - Source pills for the Bitbucket workspace and GitHub owner (`GitHub · all accessible` when `GITHUB_OWNER` is empty); title, subtitle, footer, and empty state adapt to the enabled providers.
  - `All | Bitbucket | GitHub` provider filter (only when both providers are enabled) via a hidden `provider` input in `#filter-form`; unknown `provider` values fall back to `all` server-side.
  - Branch filter suggestions (`#known-branches`) are re-sent out-of-band on each table refresh, so they follow the selected provider.
  - Per-provider rate-limit banners (`summary.rate_limits`), shown alongside the (escaped) per-provider sync warning. Header stats and banner are shared partials used for both the initial render and OOB refreshes.
  - Rows: provider badge (multi-provider only), `repo.pipelines_url`, `repo.commit_url()`, linked run number (`run_url`), workflow-name badge, `repo_key | urlencode_repo_key` (preserving `/` for reverse-proxy compatibility) in all HTMX URLs; GitHub Re-run posts a native rerun of the displayed run (`?pipeline_uuid=`), and the trigger button reads "Run workflow…".
- **Trigger modal (`trigger_modal.html`, `trigger_vars.html`, `pipeboard.js`):**
  - Driven by `ProviderCapabilities`: GitHub requires a workflow (no default option; the only dispatchable workflow is preselected; notice when none exist), hides "+ Add Variable" and the Secret toggle, and renders typed input rows (choice/boolean selects, required markers, description help text). Bitbucket UX is unchanged.
  - Variable defs still travel as `{{ custom_vars_json | tojson }}`; options are keyed by `CustomPipelineDef.id`.
- **Logs drawer (`logs_modal.html`, `logs_steps.html`, `step_log.html`):**
  - `Open in Bitbucket/GitHub ↗` links to `selected_run.run_url or repo.pipelines_url` and is OOB-updated when switching runs; the selected run is highlighted client-side (with matching initial `aria-current`).
  - GitHub job tabs open in auto-refresh mode (5s) while a job is running (*"waiting for job to finish"*) or within the 90s log-publish grace period after completion (*"finished, waiting for log"*); polling stops once the log arrives, after the grace period elapses (expired/skipped jobs no longer poll forever), or on any `ProviderAPIError` (surfaced as `log_error`).
- **Safety & feedback:** upstream URLs pass through a `safe_url` filter (http/https only) before reaching `href`; HTMX trigger errors (HTTP 400 HTML fragments) swap into the modal, and JSON errors from user-initiated requests surface as toasts (htmx 2 drops 4xx swaps by default).
- **Build:** `app/static/input.css` now scans `pipeboard.js` so Tailwind classes used only in JS-built rows are compiled.

---

## Phase 5: Integration Tests & Documentation *(Done)*

Implemented and verified (`ruff check app tests` + 128 passing tests, 17 new in `tests/test_integration.py`):

- **`tests/test_integration.py` (new):** end-to-end flows that go through the real provider clients (`httpx.MockTransport`) → poller → SQLite → routes/templates, instead of seeding SQLite directly. Kept separate from the already-large `tests/test_routes.py`; existing Phase 3/4 coverage there and in `tests/test_ui.py` is unchanged.
  - **Hybrid user journey:** `POST /api/sync` → `/` → `/partials/pipelines?provider=github` → Bitbucket trigger modal + synchronous trigger (toast `Triggered #55 …`, variables forwarded) → GitHub trigger modal + async `workflow_dispatch` → per-provider signed webhooks refresh only their own repo (provider secrets are not interchangeable) → dashboard shows the new Bitbucket build next to the GitHub run → both logs drawers and step/job logs. No cross-provider upstream calls.
  - **GitHub-only startup:** settings loaded from environment only (no `BITBUCKET_*`); cold-start empty state with GitHub wording and no upstream calls; sync → fully rendered row (status, workflow badge, run/commit links, first commit line, actor, duration, native rerun URL).
  - **Hybrid sync & isolation:** both providers discovered; badges, row filtering (header stats remain instance-wide by design), per-provider drawers. A GitHub `401` after a good sync keeps Bitbucket polling, keeps cached GitHub rows, records `last_sync_error`, and returns an HTMX warning toast.
  - **GitHub `workflow_dispatch`:** branch switch re-reads workflow YAML at `ref=<branch>`; HTMX form dispatch with typed inputs (`{"environment": "production", "dry_run": "true"}`); single-repo background refresh (no rediscovery); native rerun; job log via signed blob with no `Authorization` leak and ANSI stripped. GitHub `422` errors render escaped in the modal (HTMX `400` HTML) and pass through as `422` JSON.
  - **GitHub webhooks:** `workflow_run` / `workflow_job` / `push` each populate the dashboard for a not-yet-discovered repo; missing, wrong, tampered, and SHA-1-only signatures → `401` (including `sha1=` inside `X-Hub-Signature-256`, rejected since Batch 3 / PB-027); `WEBHOOK_SECRET` fallback; Basic Auth fallback when no secret is set; invalid JSON / non-object → `400`; missing repository ignored; `owner.login` + `name` resolve the repo key; a Bitbucket-only instance answers `ping` but ignores events.
  - **XSS regressions:** hostile GitHub workflow name, file path, input key, description, default, and choice options, and hostile Bitbucket custom pipeline name, variable name, quote-breaking default, and `allowed-values`, are entity-escaped in `<option>` values/text and inert in the `| tojson` island while round-tripping exactly. Hostile run name, commit message, actor, and branch (`feat/"><svg/onload=…>`) are escaped in rows, the branch datalist (initial and OOB), and the logs drawer; `javascript:` run URLs are never linked. Escaped upstream error strings are covered for GitHub here and for Bitbucket in `test_routes.py`. Mutation-checked: disabling webhook signature verification or adding `| safe` to the workflow option label fails these tests.
- **`.env.example`:** both provider sections are blank by default, so an unedited copy fails fast with the "configure at least one provider" error rather than enabling Bitbucket with placeholder credentials; commented Bitbucket auth notes for Atlassian API Tokens (`basic`, all plans) vs Workspace Access Tokens (`bearer`, Premium), with the example's `BITBUCKET_AUTH_TYPE=basic` matching the recommended API Token (the code default remains `bearer` for backward compatibility); commented GitHub section (`GITHUB_ENABLED`, `GITHUB_TOKEN`, `GITHUB_OWNER`, `GITHUB_OWNER_TYPE`, `GITHUB_API_BASE`, `GITHUB_WEBHOOK_SECRET`). Verified to load as unconfigured (error), GitHub-only, and hybrid.
- **`README.md`:** multi-provider description and features; upgrade note for Bitbucket-only installs, including App Password retirement (scheduled removal July 28, 2026) and migration to `email:api_token` with `basic`; updated Bitbucket auth docs leading with Atlassian API Tokens (`basic`, all plans) and marking Workspace Access Tokens (`bearer`) as Bitbucket Cloud Premium; fine-grained PAT permissions table (`Actions` read/write, `Contents` read, `Metadata` read) with least-privilege repository selection; classic PAT (`repo`, no `workflow` scope); discovery rules; GHES; API budget guidance; GitHub webhook setup (`application/json` required, Workflow runs / Workflow jobs / Pushes, `WEBHOOK_SECRET` fallback); configuration table with conditional provider variables and all `GITHUB_*` variables. Roadmap "In Progress" entry removed.
- **`pyproject.toml`:** package description mentions GitHub Actions.
- **`app/config.py`:** `BITBUCKET_TOKEN` / `BITBUCKET_AUTH_TYPE` field descriptions refer to Atlassian API Tokens instead of App Passwords.
- **Tailwind build:** the pinned Tailwind `v4.0.9` standalone CLI (same as the Dockerfile) compiles `input.css` cleanly, and all 27 utility classes used only in `pipeboard.js` are present in `app.css`. Tailwind v4 auto-detection already finds `pipeboard.js` when building from the repo root; with auto-detection disabled those classes disappear, so the explicit `@source "./pipeboard.js"` keeps the build correct regardless of working directory.
- **Live-browser check (headless Chromium, vendored htmx 2.0.4 + compiled `app.css`, mocked upstreams):** 22/22 functional checks passed. `#header-stats`, `#last-synced`, `#status-banner`, and `#known-branches` stay unique and outside `<table>`, and `#pipeline-tbody` holds only `<tr>` after initial render, GitHub/Bitbucket/All filter toggles, and three forced refreshes (closes Phase 4 review finding 3). The filter persists across refreshes; the branch datalist follows the filter; the GitHub modal preselects the workflow and renders choice/boolean selects with descriptions; an upstream `422` swaps into `#trigger-form-error` as text with the modal kept open; a successful dispatch closes the modal and toasts; the logs drawer loads the job log and the "Open in GitHub" link. The only console entry was Chrome's network log for the intentionally provoked `400`; there were no JS errors.

### Not covered / follow-ups
- ~~**`docker compose build`** was not run (Docker daemon not running at verification time).~~ **Verified:** `docker compose build` succeeds and the container starts cleanly, serving `/health`, `/`, and `/static/app.css` with security headers and `/docs`/`/openapi.json` returning `404`.
- ~~**Pre-existing (Bitbucket webhook):** `/api/webhooks/bitbucket` does not type-check the payload, so a JSON array body or a non-object `repository` raises `AttributeError` → `500`.~~ Fixed in Batch 3 (PB-025): non-object payloads return `400`, non-object `repository` and non-string fields are ignored, and events from another workspace are ignored.
- **Auth-type mismatch hint (Bitbucket):** an Atlassian API Token (`email:api_token`) sent with `BITBUCKET_AUTH_TYPE=bearer` fails with a generic `401`. Consider logging a startup warning when `bearer` is configured but the token looks like `email:token`, rather than changing the backward-compatible default.
- **Unverified:** the exact HTTP status code returned if a single-repository Access Token (`bearer`) queries `GET /repositories/{workspace}` for discovery; the README note was softened in Batch 6 (`DOC-05`) so it does not state an unverified status code as tested fact.
