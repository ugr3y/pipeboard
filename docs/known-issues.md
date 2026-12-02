# PipeBoard known issues

This file tracks open bugs, security flaws, usability problems and doc
inaccuracies across PipeBoard: providers, poller, database, routes, UI and docs.
It replaces `docs/github-actions-review-findings.md`. That file's resolved
findings are kept under [Resolved history](#resolved-history).

## How to use this file

- **IDs are stable.** Never renumber them. New findings take the next free ID:
  `PB-###` for code issues, `DOC-##` for documentation.
- **Status values:**
  - `Open`
  - `In progress`
  - `Fixed (<commit>)`. While the fix is on an unmerged branch, use the batch
    name (e.g. `Fixed (Batch 1)`), then swap in the commit or PR once it lands
    on `main`, so squash merges and rebases don't leave stale hashes.
  - `Won't fix (<reason>)`
  - `Not reproduced`
- **Fixing an issue:** update its row in the table, add a one-line resolution
  note and the regression test name under its details, and move it to
  [Resolved history](#resolved-history) in the next review.
- **Priority:**
  - **P1:** fix before release. Causes data or deploy duplication, DoS, an auth
    bypass, or a stuck provider.
  - **P2:** real bug or security weakness with a narrower trigger.
  - **P3:** low impact, hardening, or edge case.
  - **Nit:** cosmetic or naming.

## Current status

| | |
|---|---|
| **Date** | 2026-12-02 |
| **Code** | `main` at `c95b636` (tagged `v1.1.1`: #23 and the #24 release commit), on top of `v1.1.0` (`2ed0d96`: #21 and #22) and `v1.0.0` (`43cf26f`: #16, #17, #18 and #19). |
| **Findings** | 76 total: 69 fixed (Batches 1–6 and 9, #13, #14, #16, #18, #19, #21 and #23), 4 won't fix (PB-035, PB-043, PB-049: mitigated by loopback port binding, PB-051: verbose-only Chrome hint), **3 open** (PB-060, PB-061, PB-064). |
| **Batches** | Batch 1: `b782f86` · Batch 2: `c5ab15b` · Batch 3: PR #2 · Batch 4: PR #3 · Batch 5: PR #4 · Batch 6: PR #5 · #16: PB-046, PB-047, PB-048, PB-050 · #18: PB-052, PB-053, DOC-12 · #19: PB-054 · #21: PB-055, PB-056 · #23: PB-057 · Batch 9 (unmerged): PB-058, PB-059, PB-062, PB-063 |
| **Tests** | `.venv/bin/pytest -q`: **604 passed** |
| **Lint** | `.venv/bin/ruff check app tests scripts`: 0 errors |
| **Docker** | `EXPECTED_VERSION=1.1.1 scripts/smoke-test.sh` passes against a locally built 1.1.1 image (env-configured, Setup Mode with setup and restart, remote setup token; arm64) |
| **Known limitation** | The logs drawer's read-only run cache is per process; see the PB-038 resolution note. |

The next full review should move these findings to
[Resolved history](#resolved-history) and record its own results below.

## Latest review

| | |
|---|---|
| **Date** | 2026-11-28 |
| **Code reviewed** | `feat/github-actions` at `b89bf19`, plus the uncommitted Phase 5 working tree (`tests/test_integration.py`, README, `.env.example`, `app/config.py`) |
| **Tests** | `.venv/bin/pytest -q`: **128 passed** |
| **Lint** | `.venv/bin/ruff check app tests`: 0 errors |
| **Docker** | `docker compose build` succeeds. The image starts GitHub-only with a dummy token, and `/health`, `/` and `/static/app.css` return 200. |
| **Method** | Three independent reviews: GitHub provider and parser; routes, security and UI; poller, database and config. Every finding was reproduced with a throwaway script or mock. The PB IDs marked ✔︎ were also confirmed by reading the code directly. |

## Status at a glance

### P1: fix before release

| ID | Finding | Area | Status |
|----|---------|------|--------|
| PB-001 ✔︎ | Non-idempotent POSTs are retried, so a dispatch or rerun can run twice | GitHub provider | Fixed (Batch 1, b782f86) |
| PB-002 ✔︎ | YAML alias bomb in a workflow file causes memory/CPU DoS | Workflow parser | Fixed (Batch 1, b782f86) |
| PB-003 ✔︎ | Rate-limit backoff capped at 120 s, and requests sleep up to ~6 min | GitHub / Bitbucket clients | Fixed (Batch 2, c5ab15b) |
| PB-004 ✔︎ | A failed discovery retries every 5 s and stops all run polling for that provider | Poller | Fixed (Batch 2, c5ab15b) |
| PB-005 ✔︎ | Rerun with an unknown `pipeline_uuid` triggers the default pipeline on the main branch | Routes / Bitbucket | Fixed (Batch 1, b782f86) |
| PB-006 | DNS rebinding bypasses the CSRF check on instances without `DASHBOARD_PASSWORD` | Security | Fixed (Batch 3, #2) |

### P2

| ID | Finding | Area | Status |
|----|---------|------|--------|
| PB-007 | GitHub secondary rate limits are not detected | GitHub provider | Fixed (Batch 2, c5ab15b) |
| PB-008 | `get_trigger_metadata` swallows rate limits and per-workflow errors | GitHub provider | Fixed (Batch 2, c5ab15b) |
| PB-009 | A webhook for an unknown repo runs a full rediscovery every time | Webhooks / Poller | Fixed (Batch 3, #2) |
| PB-010 | Every webhook forces a probe (≥2 API calls per event) | Webhooks | Fixed (Batch 3, #2) |
| PB-011 | Webhooks are unauthenticated when neither secret nor dashboard password is set | Webhooks / Security | Fixed (Batch 3, #2) |
| PB-012 | No clickjacking protection (`X-Frame-Options` / `frame-ancestors`) | Security | Fixed (Batch 3, #2) |
| PB-013 | A provider's poll loop dies if its error handler raises, and shutdown then hangs | Poller | Fixed (Batch 2, c5ab15b) |
| PB-014 | Latest-run tie-break uses the per-workflow `run_number`, which can hide a failure | GitHub provider / Database | Fixed (Batch 5, #4) |
| PB-015 | A `GITHUB_TOKEN` in the host environment silently enables GitHub on upgrade | Config / Security | Fixed (Batch 4, #3) |
| PB-016 ✔︎ | Non-ASCII Basic Auth credentials or signature headers return 500 | Security | Fixed (Batch 3, #2) |
| PB-017 ✔︎ | Empty values for a disabled provider's variables fail startup | Config | Fixed (Batch 4, #3) |
| PB-045 ✔︎ | `LOG_LEVEL` is not validated: `basic_format` crashes a live reload, and `" debug "` silently becomes `INFO` | Config / Runtime | Fixed (#13) |
| PB-049 ✔︎ | Token-free loopback Setup Mode trusts the `Host` header, so a LAN client can complete setup on a port published on all interfaces | Security / Deployment | Won't fix in code (Docker Desktop hides the client address); mitigated by loopback port binding (#16) |
| PB-052 ✔︎ | A settings save closes the old providers while running requests still use them, so those requests fail with 500 | Runtime | Fixed (#18) |
| PB-057 ✔︎ | Bitbucket step logs fail with HTTP 406 because the request accepts only `text/plain` | Bitbucket client | Fixed (#23) |
| PB-058 ✔︎ | Bitbucket step log redirects are followed to any host and scheme, up to 20 hops (GitHub's are restricted since PB-020) | Bitbucket client / Security | Fixed (Batch 9) |

### P3

| ID | Finding | Area | Status |
|----|---------|------|--------|
| PB-018 | `GITHUB_API_BASE` not validated (`http://` and scheme-less values accepted) | Config / Security | Fixed (Batch 4, #3) |
| PB-019 | Pagination `Link` check compares only netloc, case-sensitively | GitHub provider | Fixed (Batch 5, #4) |
| PB-020 | Log redirect handling: renamed repos give an empty log, relative `Location` fails, blob redirects are unrestricted | GitHub provider | Fixed (Batch 5, #4) |
| PB-021 | Job logs are fully buffered in memory, and the output exceeds `max_bytes` | GitHub provider | Fixed (Batch 5, #4) |
| PB-022 | Unvalidated JSON/base64 raise non-`ProviderAPIError` exceptions | GitHub provider | Fixed (Batch 5, #4) |
| PB-023 | YAML 1.1 coercion corrupts choice options and defaults (`yes` → `true`) | Workflow parser | Fixed (Batch 1, b782f86) |
| PB-024 | Malformed JSON trigger body returns 500 | Routes | Fixed (Batch 6, #5) |
| PB-025 | Bitbucket webhook: non-object payload returns 500, and the payload workspace is ignored | Webhooks | Fixed (Batch 3, #2) |
| PB-026 | Webhook request body size is unbounded | Webhooks / Security | Fixed (Batch 3, #2) |
| PB-027 ✔︎ | GitHub webhook accepts `sha1=` inside `X-Hub-Signature-256` | Webhooks / Security | Fixed (Batch 3, #2) |
| PB-028 | `/docs`, `/redoc` and `/openapi.json` bypass Basic Auth | Security | Fixed (Batch 3, #2) |
| PB-029 | A stale cached repo from a disabled provider causes a permanent 409 on bare slugs | Routes / Database | Fixed (Batch 4, #3) |
| PB-030 | CSRF check returns 403 behind reverse proxies that rewrite `Host` | Security / Deployment | Fixed (Batch 3, #2) |
| PB-031 | `%2F` in GitHub repo URLs returns 404 behind Apache's default config | Deployment | Fixed (Batch 6, #5) |
| PB-032 | `upsert_pipelines` does not roll back on failure | Database | Fixed (Batch 5, #4) |
| PB-033 | Migration check runs outside the write transaction (multi-worker race) | Database | Fixed (Batch 5, #4) |
| PB-034 | Uncached GitHub routes can read any public repo when `GITHUB_OWNER` is empty | Routes / Scope | Fixed (Batch 4, #3) |
| PB-035 | Empty optional inputs override workflow defaults on dispatch | GitHub provider | Won't fix (UI prefills workflow defaults) |
| PB-036 | Expected API errors during the initial sync are logged as unexpected tracebacks | Poller | Fixed (Batch 2, c5ab15b) |
| PB-043 | YAML 1.1 coercion corrupts Bitbucket variable defaults and allowed values | Bitbucket parser | Won't fix (matches Bitbucket's own YAML 1.1 parsing) |
| PB-044 | A manual sync still running during a settings reload can write a stale `last_sync_error` | Runtime / Poller | Fixed (#14) |
| PB-046 | `*_API_BASE` hostnames are not checked for invalid characters (`https://<b>x</b>` is accepted) | Config | Fixed (#16) |
| PB-053 ✔︎ | A provider token with a non-ASCII character makes Setup and Settings saves return 500 instead of a form error | Config / Routes | Fixed (#18) |
| PB-055 ✔︎ | A Bitbucket workspace entered as a URL (`bitbucket.org/<workspace>`) fails Test Connection but is accepted on save | Config / UI | Fixed (#21) |
| PB-056 ✔︎ | A bare Atlassian API token (without `email:`) is accepted with Basic auth and only fails as a 401 | Config / UI | Fixed (#21) |
| PB-059 ✔︎ | Bitbucket step logs are read fully into memory before being cut to `max_bytes` (GitHub streams since PB-021) | Bitbucket client | Fixed (Batch 9) |
| PB-060 | `get_pipelines_yaml` still accepts only `text/plain`, which may 406 like PB-057 | Bitbucket client | Open |
| PB-061 ✔︎ | A JSON error body that isn't `{"error": {...}}` crashes error handling with `AttributeError`, so the route returns 500 | Bitbucket client | Open |
| PB-062 ✔︎ | A 429 from Bitbucket's log storage pauses polling for the whole Bitbucket provider | Bitbucket client / Poller | Fixed (Batch 9) |
| PB-064 ✔︎ | httpx logs signed log storage URLs, signature included, at INFO level | Logging / Providers | Open |

### Nits

| ID | Finding | Area | Status |
|----|---------|------|--------|
| PB-037 | `ref_type` is always `branch`, even for tag-push runs | GitHub provider | Fixed (Batch 5, #4) |
| PB-038 | `GET .../logs-modal` changes state (refresh + DB write) | Routes | Fixed (Batch 6, #5) |
| PB-039 | Run/job/step IDs in paths are not validated (`..` is accepted) | Providers | Fixed (Batch 5, #4) |
| PB-040 | The dispatch toast shows the workflow ID instead of its name | Routes / UI | Fixed (Batch 6, #5) |
| PB-041 | The `PipelineRun` validator builds `github:<slug>` without the owner when `repo_key` is omitted | Models | Fixed (Batch 5, #4) |
| PB-042 | `list_branches` / `probe_has_pipelines` silently cap pagination (400 branches) | GitHub provider | Fixed (Batch 5, #4) |
| PB-047 | Idle `.htmx-indicator` spinner reserves extra left padding inside config Test Connection and Submit buttons | UI | Fixed (#16) |
| PB-048 | Form-level validation error in `#config-form-error` stays visible while editing fields or running Test Connection | UI | Fixed (#16) |
| PB-050 | No favicon is declared, so `GET /favicon.ico` returns 404 on first load | UI | Fixed (#16) |
| PB-051 | Chrome logs a verbose autofill hint because `#config-form` holds several password inputs | UI | Won't fix (verbose-only Chrome hint; splitting the form would break the single save) |
| PB-054 | The provider `User-Agent` is hardcoded as `PipeBoard/0.1.0` | Providers | Fixed (#19) |
| PB-063 | The PB-057 regression test checks `Accept` only at the mock log storage, not at the API host | Tests | Fixed (Batch 9) |

### Documentation

| ID | Inaccuracy | File | Status |
|----|-----------|------|--------|
| DOC-01 | "Verifies `X-Hub-Signature-256` on every delivery" is false without a secret | `README.md:181` | Fixed (Batch 3, #2) |
| DOC-02 | "All UI/API routes protected, only `/health` open" is false | `README.md:17`, `README.md:146` | Fixed (Batch 3, #2) |
| DOC-03 | The API budget paragraph understates the cost and says webhooks reduce polling | `README.md:125` | Fixed (Batch 6, #5) |
| DOC-04 | The poller is described as "three-tier" | `README.md:15` | Fixed (Batch 6, #5) |
| DOC-05 | The Repository Access Token 403 is stated as fact but was never verified | `README.md:84` | Fixed (Batch 6, #5) |
| DOC-06 | `BITBUCKET_API_BASE` is undocumented | `README.md`, `.env.example` | Fixed (Batch 4, #3) |
| DOC-07 | "Leave a provider's variables empty to disable it" breaks startup | `.env.example:7`, `README.md:34` | Fixed (Batch 4, #3) |
| DOC-08 | The upgrade note says no configuration changes are required | `README.md:44` | Fixed (Batch 4, #3) |
| DOC-09 | The plan says "SHA-1-only signatures → 401" | `docs/github-actions-plan.md` (Phase 5) | Fixed (Batch 3, #2) |
| DOC-10 | The plan says `docker compose build` was not run (now verified) | `docs/github-actions-plan.md` (Phase 5 follow-ups) | Fixed (Batch 6, #5) |
| DOC-11 | Phase 1/2 spec claims overstate the pagination, redirect and truncation behaviour | `docs/github-actions-plan.md` (Phases 1–2) | Fixed (Batch 5, #4) |
| DOC-12 | The upgrade notes don't say that an unknown `LOG_LEVEL` now stops startup | `README.md:169, :356` | Fixed (#18) |

---

## P1 details

### PB-001. Non-idempotent POSTs are retried, so a dispatch or rerun can run twice

- **Location:** `app/providers/github.py:377-428` (`_request`), reached from
  `trigger_pipeline` (`:842`) and `rerun_pipeline` (`:863`).
- **Problem:** `_request` retries every method after `httpx.HTTPError`
  (including `ReadTimeout`) and after 502/503/504.
- **Scenario:** GitHub accepts a `workflow_dispatch`, but the response times
  out or a proxy returns 502. PipeBoard resends the POST and two runs start,
  e.g. two production deploys. A probe counted 2 POSTs in both cases.
- **Fix direction:** Never retry POST, or retry it only on connect errors where
  the request was never sent. Add a test asserting a single POST on
  `ReadTimeout` and on 502.
- **Resolution (Batch 1):** Restricted retries in `GitHubProvider._request`
  and `BitbucketClient._request` to idempotent methods (`GET`, `HEAD`,
  `OPTIONS`). Regression tests: `test_github_post_is_never_retried_on_timeout_or_502`,
  `test_bitbucket_post_is_never_retried_on_timeout_or_502`.

### PB-002. YAML alias bomb in a workflow file causes memory/CPU DoS

- **Location:** `app/workflow_parser.py:86` (`str(spec.get("type") …)`) and
  `:107` (`str(raw_desc)`). Reached via `get_trigger_metadata`.
- **Problem:** `yaml.safe_load` keeps aliases as shared references, which is
  cheap. `str()` on a nested alias list then expands it exponentially. Parsing
  also runs synchronously on the event loop, with no size cap.
- **Scenario:** A ~390-byte `description: *a5` produced a 7.2M-character
  string, and each extra anchor level multiplies it by 10. Anyone who can push
  a branch triggers it as soon as someone opens the trigger modal for that
  branch.
- **Fix direction:**
  - Only stringify scalars; treat a dict or list in `type` or `description` as
    invalid.
  - Cap the workflow file size before parsing.
  - Run `parse_workflow` in a thread (`asyncio.to_thread`).
- **Resolution (Batch 1):** Added a 512 KB size cap, scalar-only
  stringification in `workflow_parser.py` and `yaml_parser.py`, and offloaded
  parsing via `asyncio.to_thread`. The scalar-only check is the actual fix:
  PyYAML composes aliases as shared references, so a bomb stays small until
  something stringifies it. The loaders also cap alias references at 10,000 as
  defense in depth. An initial cap of 100 rejected ordinary Bitbucket files
  that reuse steps through anchors, so it was raised. Regression tests:
  `test_parse_rejects_yaml_alias_bomb_and_oversized_file`,
  `test_parse_bitbucket_yaml_rejects_oversized_and_non_scalar_alias_bomb`,
  `test_parse_accepts_realistic_anchor_reuse`,
  `test_parse_bitbucket_yaml_accepts_realistic_step_anchor_reuse`,
  `test_parse_bitbucket_yaml_keeps_date_like_defaults`.

### PB-003. Rate-limit backoff capped at 120 s, and requests sleep up to ~6 min

- **Location:**
  - GitHub: `app/providers/github.py:330-349` (`_compute_rate_limit_delay`).
  - Bitbucket: `app/bitbucket_client.py:184-193`, `:232`.
- **Problem:**
  - Both `Retry-After` and `X-RateLimit-Reset` are clamped to 120 s. For a reset
    an hour away, the poller records a 2-minute window and hits the limit again
    about every 2 minutes for the whole hour.
  - `_request` also sleeps and retries up to 3 × 120 s inside HTTP handlers, so
    `/logs` and `/trigger` can hang about 6 minutes.
  - Bitbucket falls back to 1/2/4/8 s when a 429 has no `Retry-After`.
- **Fix direction:** Record the full reset window with the poller. In
  request/response paths, fail fast with `ProviderRateLimitError` instead of
  sleeping longer than a few seconds. Use at least a 60 s fallback when no
  headers are present.
- **Resolution (Batch 2):** Removed the 120 s clamp in `GitHubProvider` and
  `BitbucketClient` (using an 86,400 s sanity ceiling and a 60 s minimum
  fallback when no rate-limit headers are present), always notify
  `on_rate_limit` with the full window, and only sleep/retry inline when the
  delay is at most `MAX_INLINE_RETRY_SLEEP_SECONDS` (5 s); longer delays
  immediately raise `ProviderRateLimitError`. Regression tests:
  `test_rate_limit_preserves_full_window_and_fails_fast`,
  `test_rate_limit_429_preserves_full_retry_after_fails_fast_and_uses_60s_fallback`.

### PB-004. A failed discovery retries every 5 s and stops all run polling for that provider

- **Location:** `app/poller.py:717-743` (`_poll_provider_once`).
  `_last_discovery` is only set on success (`:329`).
- **Problem:** On `ProviderAPIError` the function returns before the per-repo
  polling section, and discovery is tried again on the next 5 s tick.
- **Scenario:** With a revoked token (401) or the repo listing returning 500,
  12 ticks made 12 discovery calls and 0 run refreshes. That is about 720
  calls an hour (×4 with retries), and the provider's rows freeze.
- **Fix direction:** Record a failed-discovery timestamp and retry with
  backoff, e.g. on the idle interval. On discovery failure, keep polling the
  cached repositories.
- **Resolution (Batch 2):** Tracked `_last_discovery_attempt` and
  `_provider_discovery_errors` per provider in `PipelinePoller`. Failed
  non-rate-limit discoveries now back off to `POLL_INTERVAL_IDLE`, preserve the
  discovery error across subsequent repo refreshes, and fall through to poll due
  cached repositories. Regression test:
  `test_discovery_failure_backs_off_to_idle_and_polls_cached_repos`.
- **Review follow-up (Batch 2):**
  - Any discovery failure, not only `ProviderAPIError` (for example a locked
    SQLite during upsert/prune), now records the attempt and falls through to
    cached repositories.
  - When a provider has no cached repositories, a failing discovery is retried
    from `POLL_INTERVAL_ACTIVE`, with each wait as long as the outage so far,
    capped at `POLL_INTERVAL_IDLE`. A startup network blip no longer leaves an
    empty dashboard for a full idle interval.
  - `last_full_sync` is not advanced while a provider's discovery is failing.
  - `record_rate_limit` keeps the later of the existing and new windows, so a
    short `Retry-After` from an interactive request cannot cut short a longer
    backoff. An explicit `Retry-After: 0` is honoured instead of becoming 60 s.
  - Regression tests:
    `test_discovery_failure_with_no_cached_repos_retries_quickly_with_backoff`,
    `test_non_api_discovery_failure_is_throttled_and_polls_cached_repos`,
    `test_last_full_sync_not_advanced_while_discovery_failing`,
    `test_shorter_rate_limit_does_not_truncate_active_window`,
    `test_retry_delay_honours_explicit_zero`.

### PB-005. Rerun with an unknown `pipeline_uuid` triggers the default pipeline on the main branch

- **Location:** `app/routes/api.py:302-315`, `app/providers/bitbucket.py:150-152`.
- **Problem:** When an explicit `pipeline_uuid` is not found, `target_run` is
  `None`. Bitbucket's `rerun_pipeline(repo, None)` then triggers the default
  pipeline on `mainbranch`.
- **Scenario:** A rerun of a `release/1.0` run that has aged out of the cache,
  or a UUID from another repo, returned 201 and sent
  `{"target":{"ref_name":"main"}}` upstream. GitHub returns a misleading 400.
- **Fix direction:** Return 404 when an explicit `pipeline_uuid` is given but
  not found. Keep the "latest run" fallback only when no ID is passed.
- **Resolution (Batch 1):** `POST /api/repos/{repo_key}/rerun` now returns
  HTTP 404 when an explicit `pipeline_uuid` is not found for the repository.
  Regression test: `test_rerun_with_unknown_pipeline_uuid_returns_404_without_triggering_default`.

### PB-006. DNS rebinding bypasses the CSRF check on instances without `DASHBOARD_PASSWORD`

- **Location:** `app/security.py:70-87`, `:118-133`. There is no Host allowlist
  in `app/main.py`.
- **Problem:** The expected origin is built from the request's own `Host` /
  `X-Forwarded-Host`, so a rebinding domain always matches itself.
- **Scenario:** With Host `rebind.attacker.example:8000`, a matching `Origin`
  and `Sec-Fetch-Site: same-origin`:
  - `POST /api/repos/api-service/trigger` returned 204 and triggered the
    pipeline.
  - The step-log GET returned 200 with the log text.
  An attacker page can drive a LAN-only, unauthenticated instance this way.
- **Fix direction:**
  - Add an `ALLOWED_HOSTS` setting enforced by `TrustedHostMiddleware`, and
    derive the expected origin from it.
  - Default it to `localhost`/`127.0.0.1`.
  - Document running without `DASHBOARD_PASSWORD` as LAN-unsafe.
- **Resolution (Batch 3):** Added `ALLOWED_HOSTS` (default `localhost,127.0.0.1`),
  enforced by Starlette's `TrustedHostMiddleware` with `www_redirect=False`.
  `localhost`, `127.0.0.1` and `[::1]` are always allowed (Docker
  `HEALTHCHECK`), as is the `PUBLIC_ORIGIN` host. Entries are validated in
  `Settings`, so a malformed wildcard fails cleanly instead of tripping
  Starlette's `assert`. The CSRF check now trusts `Host` only after this
  allowlist. README documents running without `DASHBOARD_PASSWORD` as
  LAN-unsafe. Regression tests: `test_trusted_host_blocks_dns_rebinding_host`,
  `test_loopback_hosts_always_allowed_for_healthcheck`,
  `test_allowed_hosts_rejects_malformed_entries_cleanly`.

## P2 details

### PB-007. GitHub secondary rate limits are not detected

- **Location:** `app/providers/github.py:320-328` (`_is_rate_limit_response`).
- **Problem:** A 403 "You have exceeded a secondary rate limit" response with
  `X-RateLimit-Remaining: 4321` and no `Retry-After` is raised as a plain
  `GitHubAPIError`, so no backoff is recorded. 429/403 responses without
  headers are retried at 1/2/4 s, but GitHub asks for at least 60 s.
- **Fix direction:** Also treat a 403 whose body mentions "secondary rate
  limit" as rate-limited, with a fallback of at least 60 s.
- **Resolution (Batch 2):** Updated `GitHubProvider._is_rate_limit_response` to
  match HTTP 403 responses whose JSON `message` or body snippet mentions
  `"secondary rate limit"` or `"abuse detection"`, and restricted
  `X-RateLimit-Reset` fallback to responses where primary
  `X-RateLimit-Remaining` is absent or `"0"` so secondary limits without
  `Retry-After` use the 60 s fallback. Regression test:
  `test_secondary_rate_limit_403_detected_with_min_60s_fallback`.

### PB-008. `get_trigger_metadata` swallows rate limits and per-workflow errors

- **Location:** `app/providers/github.py:773`, `:805`.
- **Problem:** `except ProviderAPIError` also catches `ProviderRateLimitError`.
  Every remaining workflow is still fetched, each potentially sleeping (see
  PB-003). The modal then shows "no manually triggerable workflows" instead of
  a rate-limit error. Per-workflow fetch and parse errors are hidden whenever
  at least one workflow parses.
- **Fix direction:** Re-raise `ProviderRateLimitError`, and show per-workflow
  errors in the modal.
- **Resolution (Batch 2):** `get_trigger_metadata` now re-raises
  `ProviderRateLimitError` immediately without fetching remaining workflows and
  collects all per-workflow fetch and parse errors even when other workflows
  succeed. `trigger_modal` and `trigger_vars_partial` catch `ProviderAPIError`
  to surface `yaml_error` cleanly and avoid showing the misleading "No manually
  triggerable workflows" message. Regression tests:
  `test_get_trigger_metadata_reraises_rate_limit_and_surfaces_per_workflow_errors`,
  `test_github_trigger_modal_and_vars_surface_rate_limit_and_partial_errors`.
- **Review follow-up (Batch 2):** "Unable to load workflows" is now shown only
  when the metadata fetch itself failed (`metadata_unavailable`), including
  non-rate-limit `_list_workflows` API errors. A parse error in one workflow
  keeps the `workflow_dispatch` hint. When branches are rate limited, the
  workflows banner shows a short "skipped" note instead of repeating the
  rate-limit message. Regression tests:
  `test_github_trigger_modal_branch_rate_limit_shown_once`,
  `test_github_trigger_vars_parse_error_without_dispatch_keeps_hint`,
  `test_github_trigger_vars_workflow_list_api_error_marks_metadata_unavailable`.
- **Review follow-up (Batch 3 PR):** if the workflow list loads but *every*
  workflow-file fetch fails, `get_trigger_metadata` raises `GitHubAPIError`,
  so the modal shows "Unable to load workflows" instead of "No manually
  triggerable workflows". Partial failures still return the usable workflows
  plus the per-workflow errors. Regression tests:
  `test_get_trigger_metadata_raises_when_every_workflow_fetch_fails`,
  `test_github_trigger_vars_all_workflow_fetches_failing_marks_metadata_unavailable`.

### PB-009. A webhook for an unknown repo runs a full rediscovery every time

- **Location:** `app/routes/api.py:613-615`, `app/poller.py:376-418`;
  `discover_repositories` (`:278-330`) has no recency check.
- **Problem:** Every webhook for a repo PipeBoard doesn't know re-lists the
  whole owner, at ceil(N/100) pages, while holding one of the provider's 5
  semaphore slots.
- **Scenario:** The README recommends both an org-level webhook and a
  fine-grained PAT limited to selected repos. With that setup, every
  push/`workflow_run`/`workflow_job` event from an unselected repo triggers a
  full org listing. 10 webhooks made 10 `/orgs/acme/repos` listings. This
  needs no authentication when PB-011 applies.
- **Fix direction:** Debounce discovery triggered by webhooks, e.g. at most
  once per `POLL_INTERVAL_IDLE`. Remember recently-missed repo keys and skip
  them.
- **Resolution (Batch 3):** Webhooks now go through
  `PipelinePoller.handle_webhook`. For an uncached repo, discovery runs at most
  once per `POLL_INTERVAL_IDLE` per provider (counting the poller's own
  discovery attempts), and repo keys discovery failed to find are skipped for
  the same window (bounded to 1,000 keys). A webhook arriving while a
  discovery is running waits for it instead of queueing a second listing.
  Regression tests: `test_unknown_repo_webhooks_debounce_discovery`,
  `test_recent_scheduled_discovery_suppresses_unknown_repo_webhook_discovery`,
  `test_unknown_repo_webhook_waits_for_in_progress_discovery`,
  `test_webhook_amplification_end_to_end_request_counts`.

### PB-010. Every webhook forces a probe (≥2 API calls per event)

- **Location:** `app/routes/api.py:488`, `:615` (`force_probe=True`).
- **Problem:** 30 sequential webhooks for a known repo made 60 requests. One
  push to a 5-job workflow emits about 19 events, so up to ~38 requests.
  Duplicates are only collapsed while a refresh is in flight.
- **Fix direction:** Only force a probe on `push` events that change
  `.github/workflows/` (or `bitbucket-pipelines.yml`). Coalesce refreshes per
  repo over a short window.
- **Resolution (Batch 3):** Probes are forced only by a GitHub `push` that
  touches `.github/workflows/` (or whose commit list is missing, malformed or
  possibly truncated at 20) and by Bitbucket `repo:push`. Workflow and
  commit-status events probe only repos not yet confirmed to have pipelines.
  Per-repo refreshes are coalesced: the first event refreshes immediately, and
  events within 5 s (or during an in-flight refresh) fold into one trailing
  refresh, which keeps the strongest `force_probe` and is cancelled by
  `poller.stop()`. Webhook refreshes claim the repo's in-flight slot
  synchronously (`refresh_repo(..., reserved=True)`), so a regular poll cannot
  take it mid-lookup and drop a pending probe. 30 workflow events now cost 2
  requests instead of 60.
  Regression tests: `test_webhook_burst_refreshes_once_then_once_trailing`,
  `test_event_during_in_flight_refresh_is_not_dropped`,
  `test_webhook_events_map_to_probe_and_pipeline_activity_flags`,
  `test_stop_cancels_trailing_refresh_that_is_mid_flight`,
  `test_webhook_refreshes_claim_in_flight_slot_before_refreshing`.

### PB-011. Webhooks are unauthenticated when neither secret nor dashboard password is set

- **Location:** `app/routes/api.py:447-462`, `:505-523`.
- **Problem:** An unsigned `POST /api/webhooks/github` for `random/nonexistent`
  returned 202 and started discovery. Combined with PB-009 and PB-010, this
  lets anyone burn the API budget.
- **Fix direction:** Reject webhook deliveries (e.g. 403) when no webhook
  secret and no dashboard password is configured, or require
  `WEBHOOK_SECRET` before the endpoints are enabled. Fix DOC-01 to match.
- **Resolution (Batch 3):** Both webhook routes return `403` when neither a
  webhook secret nor `DASHBOARD_PASSWORD` is configured. The check (and the
  Basic Auth fallback) runs before the body is read, and so does a check that
  the signature header is present with an allowed `<algo>=` prefix. Regression
  tests: `test_unauthenticated_webhooks_rejected_before_reading_body`,
  `test_unusable_signature_rejected_before_reading_body`.

### PB-012. No clickjacking protection

- **Location:** `app/main.py`. No `X-Frame-Options` or CSP `frame-ancestors`
  header is set anywhere.
- **Problem:** The dashboard can be framed by another site. Clicks inside the
  frame are same-origin htmx POSTs and pass `require_same_origin`, and the
  GitHub "Re-run" button is a single click.
- **Fix direction:** Add middleware setting `X-Frame-Options: DENY` and
  `Content-Security-Policy: frame-ancestors 'none'`.
- **Resolution (Batch 3):** `SecurityHeadersMiddleware` adds
  `X-Frame-Options: DENY`, `Content-Security-Policy: frame-ancestors 'none'`
  and `X-Content-Type-Options: nosniff` to every response, including `400`
  host errors and `401`s. Unhandled-exception `500`s (produced by Starlette's
  outermost `ServerErrorMiddleware`) get them from a dedicated exception
  handler. Regression tests:
  `test_security_headers_on_success_auth_and_host_errors`,
  `test_unhandled_error_500_still_has_security_headers`.

### PB-013. A provider's poll loop dies if its error handler raises, and shutdown then hangs

- **Location:** `app/poller.py:204-218` (`stop`, `_run_loop`), `:249-252`,
  `:270-276`; `app/main.py:87-91`.
- **Problem:**
  - If `_persist_sync_error()` raises inside an `except` block (e.g. "database
    is locked"), the exception escapes `_run_provider_loop`.
  - `asyncio.gather` does not use `return_exceptions`, so that provider's loop
    stops for good while the other keeps running unsupervised.
  - `stop()` re-raises the stored exception, which skips `provider.aclose()`
    and `db.close()`. aiosqlite's non-daemon thread then keeps the process from
    exiting.
- **Fix direction:**
  - Guard the error-handler bodies.
  - Use `return_exceptions=True` or supervise and restart each loop.
  - Make `stop()` log rather than raise, and always close resources (use
    `try/finally` in the lifespan).
- **Resolution (Batch 2):** Added `_safe_persist_sync_error` and
  `_safe_set_state` guards in `PipelinePoller`, switched `_run_loop`'s
  `asyncio.gather` to `return_exceptions=True`, hardened `PipelinePoller.stop()`
  to log non-`CancelledError` failures without re-raising, and isolated
  `poller.stop()`, each `provider.aclose()`, and `db.close()` in independent
  `try/except` blocks in `app/main.py` lifespan shutdown. Regression test:
  `test_raising_error_handler_does_not_kill_poll_loop_or_hang_shutdown`.
- **Review follow-up (Batch 2):** Errors collected from `asyncio.gather`
  results are logged with `exc_info=result` instead of `logger.exception`
  outside an `except` block, which logged "NoneType: None" instead of the
  traceback. Regression test:
  `test_unexpected_refresh_error_logged_with_traceback`.

### PB-014. Latest-run tie-break uses the per-workflow `run_number`, which can hide a failure

- **Location:** `app/providers/github.py:175` (`build_number=run_number`);
  `app/database.py:723`, `:787`, `:927` (`ORDER BY created_on DESC, build_number DESC`).
- **Problem:** `run_number` is a per-workflow counter, and GitHub timestamps
  have one-second resolution.
- **Scenario:** One push starts "CI" (#500, success) and "Deploy" (#12,
  failed) in the same second. The row shows CI as green and hides the failed
  deploy.
- **Related:** the poller's `is_active` check only looks at `runs[:3]`, so a
  push that starts more than 3 workflows can leave active runs unpolled at the
  fast interval.
- **Fix direction:** Tie-break on the GitHub run `id`, which increases
  repo-wide, or on a status-aware rule. Check all runs from the latest batch
  for activity.
- **Resolution (Batch 5):** `get_dashboard_items` and `get_distinct_branches`
  now break same-second ties by status priority (active > failed/error > other),
  then numeric GitHub run ID (`gh:<id>`), then `build_number`.
  `get_recent_pipelines` orders chronologically using numeric GitHub run ID
  instead of per-workflow `run_number`, and `PipelinePoller.refresh_repo` checks
  all runs in the fetched batch for fast-poll activity (always keeping
  `IN_PROGRESS` active, excluding `PAUSED` runs awaiting manual approval, and
  counting `PENDING` runs only within 1 hour of creation). Regression tests:
  `test_same_second_github_runs_tie_break_without_hiding_failure`,
  `test_refresh_repo_checks_all_runs_for_activity_beyond_first_three`,
  `test_refresh_repo_excludes_paused_and_stale_pending_from_fast_poll`.

### PB-015. A `GITHUB_TOKEN` in the host environment silently enables GitHub on upgrade

- **Location:** `app/config.py:48`, `:150-152`; `README.md:44`.
- **Problem:** `GITHUB_TOKEN` is commonly exported already (gh CLI users,
  Codespaces, Actions runners). A Bitbucket-only install run outside compose
  then discovers every repo the token can access via `/user/repos`, with
  trigger and re-run buttons unless `READ_ONLY_MODE` is set.
- **Fix direction:** Pick one:
  - Require an explicit opt-in (`GITHUB_ENABLED=true`, or a `PIPEBOARD_`
    prefix for the token).
  - At minimum, log a prominent startup warning when GitHub is enabled with an
    empty `GITHUB_OWNER`.

  Also fix DOC-08.
- **Resolution (Batch 4):** GitHub requires `GITHUB_ENABLED=true` (default
  `false`) as well as `GITHUB_TOKEN`. This also covers a subtler case:
  pydantic-settings gives the process environment priority over `.env`, so
  `GITHUB_TOKEN=` in `.env` could not blank out a token exported in the shell.
  `GITHUB_ENABLED=true` without a token fails validation. A GitHub-only config
  with a token but no opt-in fails with an error naming `GITHUB_ENABLED=true`.
  At startup, `create_app` logs an info line when a token is set but GitHub is
  disabled, and a warning when GitHub is enabled without `GITHUB_OWNER`.
  Regression tests: `test_github_token_alone_does_not_enable_github`,
  `test_host_github_token_overriding_blank_env_file_does_not_enable_github`,
  `test_github_enabled_requires_token`,
  `test_github_only_token_without_opt_in_names_github_enabled`,
  `test_startup_logs_explain_github_state`.

### PB-016 ✔︎ Non-ASCII Basic Auth credentials or signature headers return 500

- **Location:** `app/security.py:36-37` (Basic Auth) and `:167` (webhook
  HMAC). `secrets.compare_digest` / `hmac.compare_digest` raise `TypeError` on
  a non-ASCII `str`.
- **Scenario:**
  - With `DASHBOARD_PASSWORD="pässword"`, correct credentials get 500, so the
    dashboard is unusable.
  - Any non-ASCII username returns 500, including on the webhook Basic Auth
    fallback.
  - `X-Hub-Signature-256: sha256=éé` returns 500 on both webhook endpoints,
    without authentication.
- **Fix direction:** Compare `.encode("utf-8")` bytes, and treat decode errors
  as auth failure.
- **Resolution (Batch 3):** `verify_basic_credentials` and
  `verify_webhook_signature` compare UTF-8 bytes, so non-ASCII input returns
  `401` and non-ASCII dashboard passwords work. Regression tests:
  `test_non_ascii_basic_auth_returns_401_not_500`,
  `test_non_ascii_dashboard_password_can_log_in`,
  `test_non_ascii_signature_header_returns_401_not_500`.

### PB-017 ✔︎ Empty values for a disabled provider's variables fail startup

- **Location:** `app/config.py:37-42`, `:56-59`, `:117-123`. Docs:
  `.env.example:7`, `README.md:34`.
- **Problem:**
  - A Bitbucket-only `.env` with `GITHUB_OWNER_TYPE=` and `GITHUB_API_BASE=`
    fails validation with a literal error and "API base URL must not be
    empty".
  - `BITBUCKET_AUTH_TYPE=` breaks a GitHub-only setup the same way.
  - These checks run even when the provider is disabled.
- **Fix direction:** Treat empty strings as "use the default" for
  enum/base-URL fields (a `mode="before"` validator), or skip validation for
  disabled providers.
- **Resolution (Batch 4):** A `mode="before"` validator maps a blank value to
  the field default for every setting with a non-empty default: the enum, URL
  and boolean fields, plus the poll intervals, `ALLOWED_HOSTS`,
  `DASHBOARD_USERNAME`, `READ_ONLY_MODE`, `DATABASE_PATH` (blank would
  otherwise open a temporary SQLite database), `REPO_FILTER_REGEX` and
  `LOG_LEVEL`. Secrets are unaffected. Regression tests:
  `test_empty_disabled_provider_variables_start_cleanly`,
  `test_blank_github_enabled_is_false`.

### PB-045. `LOG_LEVEL` is not validated

- **Location:** `app/config.py` (`Settings.log_level`), used by
  `app/main.py` (`_configure_logging`) and `app/runtime.py` (reload).
- **Problem:** `Settings.log_level` accepted any string and was not trimmed.
  The level was looked up with `getattr(logging, value.upper())`, which also
  resolves attributes that are not levels:
  - `LOG_LEVEL=basic_format` resolves to `logging.BASIC_FORMAT` (a format
    string), and `setLevel()` raises `ValueError`. During a `/settings` reload
    this happened after `config.json` was saved and before the old providers
    were closed and the new poller started. Boot then failed with the same
    error.
  - `LOG_LEVEL=" debug "` silently fell back to `INFO`.
- **Found:** Review of PR #11 (plug-and-play Phase 2). `f84dc29` stopped the
  crash with `resolve_log_level()` (stdlib level names, `INFO` fallback), but
  invalid values were still accepted and saved.
- **Resolution (#13):** `Settings` now validates `LOG_LEVEL`
  case-insensitively, trims it and stores the canonical name (`DEBUG`, `INFO`,
  `WARNING`, `ERROR`, `CRITICAL`; `WARN` and `FATAL` are accepted as aliases).
  `NOTSET` is rejected because on the root logger it logs everything. An
  invalid value fails at startup like any other invalid setting, and a
  `/settings` save rejects it with a validation error before anything is
  saved. `resolve_log_level()` stays as a fallback. Regression tests:
  `test_log_level_is_normalized`, `test_log_level_rejects_unknown_names`,
  `test_log_level_is_normalized_and_invalid_names_rejected`,
  `test_invalid_stored_log_level_fails_fast_at_boot`,
  `test_resolve_log_level_falls_back_to_info`.

### PB-049. Token-free loopback Setup Mode trusts the `Host` header

- **Location:** `app/runtime.py` (`start`, setup token only when
  `not settings.is_loopback_only`), `app/main.py` (`TrustedHostMiddleware`),
  `docker-compose.yml` and the README's `docker run` examples.
- **Problem:** With the default `ALLOWED_HOSTS` and no `PUBLIC_ORIGIN`, Setup
  Mode needs no setup token. That relies on `TrustedHostMiddleware` keeping
  non-loopback clients out, but it only checks the `Host` header. Browsers
  can't forge it (which is what stops DNS rebinding), yet any script can:
  `curl -H 'Host: localhost' http://<lan-ip>:8000/api/setup ...`.
  `require_same_origin` deliberately lets header-less, non-browser clients
  through. So when the container port is published on all interfaces
  (`-p 8000:8000`, the old Compose default), anyone on the network can finish
  setup before the owner does. They can then lock the owner out with a
  password, or pre-set a provider's API base so that a token the owner later
  enters in Settings for that provider (with the base unchanged) goes to
  their server.
- **Found:** Plug-and-play Phase 5 review of the Docker defaults (#16).
  Reproduced on Docker Desktop: a request to the LAN IP returns `400`, but
  the same request with `Host: localhost` completes setup.
- **Why not fixed in code:** A fix would need the client's address, which
  Docker's port publishing doesn't reliably pass through:
  - **Docker Desktop:** every published-port request, from `localhost` or
    from the LAN, reaches the container from the VM host address (seen as
    `192.168.65.1`), so the two can't be told apart.
  - **Linux Docker:** LAN traffic normally keeps its real source IP (DNAT),
    while `localhost` traffic arrives through `docker-proxy` from the bridge
    gateway. A Linux-only partial fix is therefore possible: skip the token
    only when the peer is loopback or the container's gateway, and otherwise
    ask for the logged token. It is not implemented, because it would not
    help Docker Desktop and depends on how the Docker network is set up
    (userland proxy, rootless runtimes). Not verified on a Linux host.

  Always requiring a token would undo the token-free local setup (design
  decision 5 in `docs/plug-and-play-setup-plan.md`).
- **Mitigation (#16):**
  - `docker-compose.yml` publishes on `${PIPEBOARD_BIND:-127.0.0.1}:8000`.
  - The README's `docker run` examples use `-p 127.0.0.1:8000:8000`, with a
    callout explaining why. LAN or proxy access is documented together with
    `ALLOWED_HOSTS` / `PUBLIC_ORIGIN`, which turns the setup token on.
  - The Setup Mode log banner says the same when no token is required.

  Regression test: `test_loopback_setup_mode_needs_no_token` (banner).
  Residual risk: an operator who publishes on all interfaces while keeping
  the default `ALLOWED_HOSTS` is still exposed until setup is complete.

### PB-052. A settings save closes the old providers while running requests still use them

- **Location:** `app/runtime.py` (`PipeBoardRuntime._commit`), reached
  through `GitHubProvider._request` / `BitbucketClient` from any handler that
  makes more than one upstream call.
- **Problem:** `_commit` published the new providers and then immediately
  called `aclose()` on the old ones. A request that had already read
  `app.state.providers` kept the old provider and used its closed httpx
  client for later calls (pagination, retries with backoff, background
  tasks). httpx raises `RuntimeError("Cannot send a request, as the client
  has been closed.")`, which is not an `httpx.HTTPError`, so the provider did
  not turn it into a `ProviderAPIError` and the request ended in a bare 500.
- **Scenario:** Tab A opens the steps of a GitHub run with more than 100
  jobs. Tab B saves Settings (only `LOG_LEVEL`) while page 1 is in flight.
  Page 2 is never sent and tab A gets a 500. Suspected, not reproduced: a
  single-call trigger or rerun POST on a real transport could fail the same
  way after GitHub accepted it, leaving the user unsure whether it ran.
- **Found:** v1.0.0 pre-release review of the whole `feat/plug-and-play`
  branch. Reproduced with a mock upstream that holds page 1 until a save
  completes: the steps request returned 500 and only page 1 was requested.
- **Fix direction:** Close old providers only after the requests that may
  hold them finish (with an upper bound), or map a closed-client error to a
  retryable 503.
- **Resolution (#18):** The first option.
  - `RequestTrackingMiddleware` (innermost) wraps every HTTP request in
    `PipeBoardRuntime.track_request()`, which counts in-flight requests per
    provider generation. Background tasks run inside the request, so they
    are covered too.
  - A reload bumps the generation right after publishing and *retires* the
    old providers. They are closed as soon as no request from that
    generation or earlier is still running (the save request itself
    included), and at the latest `RETIRED_PROVIDER_GRACE_SECONDS` (300 s)
    after the reload, with a warning, so a stuck request cannot keep them
    open. Shutdown closes all retired providers.
  - Closing runs as a tracked task awaited under `asyncio.shield`, so a
    cancelled request cannot stop it half-way. This also removes the
    closed-client warning noted for `refresh_repo()` background tasks in the
    PB-044 resolution.

  Regression tests:
  `test_reload_keeps_old_providers_open_for_in_flight_requests`,
  `test_old_providers_wait_only_for_requests_started_before_the_reload`,
  `test_retired_providers_close_after_grace_period_or_at_shutdown`.

### PB-057. Bitbucket step logs fail with HTTP 406

- **Location:** `app/bitbucket_client.py` (`BitbucketClient.get_step_log`).
- **Problem:** The log request sent `Accept: text/plain`, unchanged since the
  first commit. Bitbucket serves step logs as `application/octet-stream`,
  usually through a redirect to log storage, and answers a request that
  accepts only `text/plain` with `406 Not Acceptable`. Every Bitbucket log
  in the logs drawer failed with "Failed to fetch log: Bitbucket API error
  406". The mock transports in the tests return a log whatever the request
  accepts, so no test caught it.
- **Scenario:** Open the logs drawer for any Bitbucket pipeline run and
  select a step.
- **Found:** v1.1.0 against a real workspace (2026-12-02).
- **Resolution (#23):** the request now sends
  `Accept: application/octet-stream, text/plain;q=0.9, */*;q=0.8`. The body
  is still decoded as UTF-8 (httpx's default when no charset is given) and
  stripped of ANSI codes as before. Regression test:
  `test_bitbucket_step_log_accepts_octet_stream_from_log_storage`, whose mock
  log storage answers 406 unless `application/octet-stream` is accepted;
  with the old header it fails with the reported error.

### PB-058. Bitbucket step log redirects are followed to any host and scheme

- **Location:** `app/bitbucket_client.py` (`get_step_log`, through the
  shared `_client` created with `follow_redirects=True`).
- **Problem:** The step log request follows redirects with httpx's
  defaults: any scheme, any host, up to 20 hops, with no check on where it
  ends up. Since PB-057, the redirect to log storage is the normal path.
  The PB-020 fix restricts GitHub's log redirects (`_download_blob_log`: a
  few https hops, a credential-free client), but it was never applied to
  Bitbucket. httpx does drop `Authorization` on a cross-origin redirect, so
  the token itself is not forwarded.
- **Scenario:** The API, or a proxy in front of it, answers 307 with an
  `http://` URL or an internal address such as `http://169.254.169.254/`.
  PipeBoard follows it and shows the response body in the logs drawer: a
  downgrade or SSRF that the GitHub path already refuses.
- **Found:** review of #23 (2026-12-02), confirmed by reading the code.
- **Fix direction:** Request the log with `follow_redirects=False`, resolve
  `Location` with `urljoin`, and fetch storage with a credential-free client
  that follows only a few `https` hops, as GitHub does. PB-059 and PB-062
  fit the same change.
- **Resolution (Batch 9):** `get_step_log` sends the API request through
  `_request` with `follow_redirects=False`, so retries, API rate limits and
  error messages are unchanged for it. A redirect is resolved with `urljoin`
  and fetched by `_download_step_log` through a separate `_log_client` with
  no `Authorization` header and `follow_redirects=False`. Each hop must be
  `https` (or `http` only when the API base itself is, for a local mock),
  with a host and no credentials, and at most 3 further redirects are
  followed. Checked against a real workspace: the API answers 307 to S3
  (`…bitbucketci-file-service--files.s3.amazonaws.com`), which is fetched
  without credentials. Regression tests:
  `test_bitbucket_step_log_refuses_unsafe_redirects` (4 cases),
  `test_bitbucket_step_log_storage_redirects_are_limited`, and
  `test_bitbucket_step_log_accepts_octet_stream_from_log_storage` (now also
  checks that storage gets no `Authorization` header).

## P3 details

### PB-018. `GITHUB_API_BASE` not validated

- **Location:** `app/config.py:117-123`. It only strips whitespace and
  trailing slashes.
- **Problem:**
  - `github.example.com/api/v3` (no scheme) only fails later, as a "network
    error".
  - `ftp://x` is accepted.
  - `http://` is accepted, which sends the PAT in cleartext.
- **Fix direction:** Require `https://`, with an explicit opt-in for `http://`
  in dev, and a host.
- **Resolution (Batch 4):** `GITHUB_API_BASE` and `BITBUCKET_API_BASE` must be
  absolute `https://` URLs with a host and a valid port, and without
  credentials, whitespace or control characters, `;params`, query or
  fragment (a bare trailing `?`, `#` or `;` included, since the clients append
  endpoint paths to the base). `http://` is allowed only with `ALLOW_INSECURE_API_BASE=true`. Any
  `@` in the value is rejected as credentials without echoing it (including
  scheme-less `user:token@host`), and malformed IPv6 hosts produce an error
  that names the setting. `Settings` also sets `hide_input_in_errors=True`:
  pydantic otherwise appends the raw input to every config error, which
  printed the start of `GITHUB_TOKEN` in startup logs (found in the Batch 4
  Docker smoke test). Regression tests:
  `test_api_base_rejects_invalid_urls`,
  `test_api_base_rejects_http_unless_insecure_opt_in`,
  `test_api_base_rejects_credentials_without_echoing_them`,
  `test_validation_errors_do_not_include_secret_input`.

### PB-019. Pagination `Link` check compares only netloc, case-sensitively

- **Location:** `app/providers/github.py:308-315`.
- **Problem:**
  - With base `https://ghe.example.com/api/v3`, a `Link` to
    `http://ghe.example.com/api/v3/...` is followed, which downgrades the
    Bearer token to cleartext. `https://ghe.example.com/other/...` is also
    followed.
  - Valid links are rejected when the case or an explicit `:443` differ, e.g.
    `GITHUB_API_BASE=https://API.github.com`, which makes discovery fail.
- **Fix direction:** Compare the normalized scheme, host and port, and require
  the base path prefix.
- **Resolution (Batch 5):** Added `normalized_url_origin` and
  `validate_same_api_url` in `app/providers/base.py` and wired both
  `GitHubProvider._build_url` and `BitbucketClient._build_url` through it.
  Pagination URLs are normalized by scheme, lowercased host and effective port
  (443/80), reject embedded credentials and backslashes, and must stay under the
  configured API base path prefix across both raw and percent-decoded paths
  (preventing sibling-prefix, `..`, and `%2e%2e`/`..%2f` traversal). Regression
  tests: `test_pagination_normalizes_origin_and_enforces_ghes_base_path_prefix`,
  `test_bitbucket_pagination_normalizes_origin_and_enforces_base_path`.

### PB-020. Log redirect handling

- **Location:** `app/providers/github.py:290-295`, `:938-961`.
- **Problems:**
  - **Renamed repos:** 301/308 responses go to the unauthenticated blob
    client. For a renamed repo, GitHub returns 301 to the same API host,
    which needs auth, so the result is 404 and an empty log with no error.
  - **Relative `Location`:** `Location: /blob/1` raises "Refusing to follow
    non-HTTP log redirect scheme".
  - **Unrestricted blob redirects:** the blob client follows up to 20 further
    redirects with no scheme or host restriction.
- **Fix direction:**
  - Resolve `Location` with `urljoin`.
  - Strip auth only for cross-origin targets.
  - Send only 302/307 to the blob client, and disable redirects on it (or
    restrict them to https).
- **Resolution (Batch 5):** `GitHubProvider.get_step_log` resolves `Location`
  with `urljoin`, follows `301`/`308` only on the same normalized API
  origin/path prefix with `_client` (retaining auth, max 3 hops), rejects
  unexpected 3xx statuses, and streams `302`/`307` via `_blob_client`
  configured with `follow_redirects=False` (manually following at most 3
  `https://` — or base-scheme — hops without credentials). Regression test:
  `test_get_step_log_301_same_origin_relative_location_and_restricted_blob_redirects`.

### PB-021. Job logs are fully buffered in memory, and the output exceeds `max_bytes`

- **Location:** `app/providers/github.py:967-974`, `app/providers/base.py:19`.
- **Problems:**
  - `blob_response.text`, then `strip_ansi`, then `.encode()` copies the whole
    log several times, so a 200 MB log costs about 800 MB or more to return
    500 KB.
  - The prepended header makes the output exceed `max_bytes` (1037 bytes for
    `max_bytes=1000`).
  - The header says "last 0 KB" when `max_bytes` < 1024.
  - The UTF-8 BOM is not stripped.
  - OSC sequences (`\x1b]8;;url\x07`) are only partly stripped.
- **Fix direction:** Stream with `client.stream()` into a tail buffer of
  `max_bytes`, account for the header, and strip the BOM and OSC sequences.
- **Resolution (Batch 5):** Expanded `ANSI_ESCAPE_RE` / `strip_ansi` to strip
  leading UTF-8 BOM (`\ufeff`) and OSC sequences (BEL and ST terminators),
  added shared `truncate_log_tail` (using byte units `< 1024` and reserving
  header bytes so output is always `<= max_bytes` UTF-8 bytes) and
  `StreamingLogTailBuffer` in `app/providers/base.py` (incrementally decoding
  UTF-8 and stripping ANSI/OSC escapes across chunk boundaries before tail
  truncation), streamed GitHub blob downloads through it, and switched
  `BitbucketClient.get_step_log` to `truncate_log_tail`. Regression tests:
  `test_get_step_log_streams_tail_strict_max_bytes_and_strips_bom_and_osc`,
  `test_streaming_ansi_stripping_preserves_visible_tail_and_split_sequences`,
  `test_streaming_log_tail_buffer_every_split_offset`,
  `test_bitbucket_step_log_strict_max_bytes_and_bom_osc_stripping`.

### PB-022. Unvalidated JSON/base64 raise non-`ProviderAPIError` exceptions

- **Location:** `app/providers/github.py:666-668`, `:690-693`, `:712`, `:733`,
  `:743`, `:885-887`.
- **Problem:**
  - A JSON list or HTML in a 200 response raises `AttributeError` /
    `JSONDecodeError`.
  - Bad base64 raises `binascii.Error`.
  These escape the `except ProviderAPIError` handlers. Contents with
  `encoding: "none"` (files over 1 MB) are parsed as an empty file.
- **Fix direction:** Validate shapes as `list_repositories` already does, and
  wrap decode errors in `GitHubAPIError`.
- **Resolution (Batch 5):** Added `_parse_json_object` and `_parse_json_list`
  helpers used across all GitHub JSON endpoints (and validated `workflows`,
  `workflow_runs`, and `jobs` list fields as well as per-run/per-job `id` and
  field types / `ValidationError` wrapping), normalized non-error upstream
  statuses (`< 400`) to HTTP `502` in `ProviderAPIError`, wrapped strict
  whitespace-stripped `base64.b64decode(..., validate=True)` errors as
  `GitHubAPIError`, and raised a clear `GitHubAPIError` for `encoding == "none"`
  files. Regression tests:
  `test_malformed_json_and_base64_and_encoding_none_raise_github_api_error`,
  `test_malformed_run_and_job_fields_and_non_error_statuses_normalize_to_502`,
  `test_malformed_upstream_200_jobs_payload_returns_502_not_200`.

### PB-023. YAML 1.1 coercion corrupts choice options and defaults

- **Location:** `app/workflow_parser.py:26-33`, `:89-98`, `:102`.
- **Problem:**
  - PyYAML coerces scalars before they are stringified:
    - `options: [yes, no]` becomes `["true","false"]`.
    - `default: 1.10` becomes `"1.1"`.
    - `010` becomes `"8"`.
  - Dispatching `"true"` where the workflow lists `yes` will likely get a 422
    from GitHub. This was not confirmed against live GitHub.
  - `required: "false"` (quoted) is treated as required.
  - `type: number` silently becomes `string`.
- **Fix direction:** Load with a YAML 1.2-style resolver, or a custom
  `SafeLoader` that keeps scalars as strings. Parse `required` strictly.
  Support `number`.
- **Resolution (Batch 1):** Custom `_WorkflowSafeLoader` resolves only null
  and the YAML 1.2 core booleans (`true`/`True`/`TRUE`, `false`/`False`/`FALSE`).
  Everything else stays an exact string (`yes`/`no`, `1.10`, `010`). Boolean
  input defaults are normalised to lowercase so they match the UI's
  `false`/`true` options. `required` is parsed strictly, and the `number` input
  type is supported (UI `<input type="number">`). Regression tests:
  `test_parse_preserves_yaml12_scalars_and_strict_required`,
  `test_parse_boolean_defaults_accept_yaml12_core_forms`. The Bitbucket parser
  deliberately keeps YAML 1.1 coercion, because Bitbucket itself parses that
  way: see PB-043.

### PB-024. Malformed JSON trigger body returns 500

- **Location:** `app/routes/api.py:42-44`.
- **Problem:** `not json`, `[]`, `{"branch": ""}` and `{"branch": 5}` all
  return 500, while the form path returns 422.
- **Fix direction:** Catch `JSONDecodeError` / `ValidationError` and return
  422.
- **Resolution (Batch 6):** `_parse_trigger_request` catches invalid JSON
  (`JSONDecodeError`/`ValueError`), rejects non-object JSON payloads and
  whitespace-only branches, and wraps `pydantic.ValidationError` into HTTP
  `422 Unprocessable Entity` (without echoing submitted input values). Valid
  JSON payloads are normalised like the form path: branch, workflow ID and
  variable keys are trimmed, and blank-key variables are dropped. Regression test:
  `test_trigger_malformed_json_bodies_return_422`.

### PB-025. Bitbucket webhook: non-object payload returns 500, and the payload workspace is ignored

- **Location:** `app/routes/api.py:472-486`. This predates the GitHub work.
- **Problem:**
  - With a valid signature, `[1,2]` or `{"repository":"x"}` returns 500.
  - `{"repository":{"slug":["a"]}}` is accepted with the slug `"['a']"`.
  - `repository.full_name = "evil-ws/api-service"` refreshes our
    `bitbucket:api-service`.
- **Fix direction:** Mirror the GitHub handler's type checks, and verify the
  workspace against `BITBUCKET_WORKSPACE`.
- **Resolution (Batch 3):** Non-object payloads return `400`; a non-object
  `repository` and non-string fields are ignored. The workspace from
  `repository.workspace.slug` (or `full_name`) must match
  `BITBUCKET_WORKSPACE`, case-insensitively, or the event is ignored. Regression
  test: `test_bitbucket_webhook_validates_payload_workspace_and_filter`.

### PB-026. Webhook request body size is unbounded

- **Location:** `app/routes/api.py:445`, `:502`. `await request.body()` runs
  before any auth check.
- **Fix direction:** Reject bodies over about 25 MB (GitHub's maximum payload)
  based on `Content-Length`, and cap streamed reads.
- **Resolution (Batch 3):** `_read_bounded_body` rejects a negative or
  non-numeric `Content-Length` (`400`) or one over 25 MB before reading, and
  stops streaming before a chunk would push the body past the limit (`413`). Regression tests: `test_oversized_streamed_webhook_body_returns_413`,
  `test_read_bounded_body_checks_content_length_before_reading`.

### PB-027 ✔︎ GitHub webhook accepts `sha1=` inside `X-Hub-Signature-256`

- **Location:** `app/security.py:150-167`.
- **Problem:** `verify_webhook_signature` accepts any algorithm prefix, so
  `X-Hub-Signature-256: sha1=<hmac-sha1>` passes (verified, 202). The
  integration test only sends the legacy `X-Hub-Signature` header, which the
  GitHub handler never reads.
- **Fix direction:** Pass the expected algorithm per header and require
  `sha256=` for `X-Hub-Signature-256`. Add a test that a `sha1=` value in
  that header is rejected. See DOC-09.
- **Resolution (Batch 3):** `verify_webhook_signature` takes
  `allowed_algorithms` (default `sha256` only). `X-Hub-Signature-256` accepts
  only `sha256=` on both routes; Bitbucket's legacy `X-Hub-Signature` also
  accepts `sha1=`. Regression tests:
  `test_sha1_rejected_in_signature_256_headers_but_allowed_in_bitbucket_legacy_header`,
  `test_verify_webhook_signature_enforces_allowed_algorithms`.

### PB-028. `/docs`, `/redoc` and `/openapi.json` bypass Basic Auth

- **Location:** `app/main.py:93`. FastAPI's defaults are left enabled.
- **Problem:** All three return 200 even with `DASHBOARD_PASSWORD` set.
- **Fix direction:** Disable them (`docs_url=None`, `redoc_url=None`,
  `openapi_url=None`) or put them behind the auth dependency. See DOC-02.
- **Resolution (Batch 3):** Disabled (`docs_url`, `redoc_url`, `openapi_url`
  set to `None`); `/health` is the only unauthenticated route. Regression test:
  `test_openapi_and_docs_endpoints_are_disabled`.

### PB-029. A stale cached repo from a disabled provider causes a permanent 409 on bare slugs

- **Location:** `app/routes/_helpers.py:69-75`, `app/database.py:550-562`.
- **Problem:** Ambiguity is checked across all cached repos, including those
  from disabled or out-of-scope providers. Pruning only runs for enabled
  providers, so the 409 never clears.
- **Scenario:** A Bitbucket-only instance with a leftover
  `github:octo-org/api-service` row returns 409 on bare-slug logs, steps and
  rerun routes.
- **Fix direction:** Only consider in-scope repos from enabled providers when
  resolving bare slugs, and/or prune disabled providers' repos on startup.
- **Resolution (Batch 4):** `Database.get_repository(..., settings=...)` (used
  by `resolve_repo_and_provider`) ignores rows from disabled providers when
  matching a bare `full_name`/slug, and prefers in-scope rows across both
  columns (with or without a `provider` filter). If no in-scope row matches
  either column, the first out-of-scope enabled-provider match is returned, so
  the route answers 403. Bitbucket keys contain only the slug, so dropping the
  row would let the bare slug reach an uncached repository with the stale
  row's key. An exact `repo_key` still matches the stale row (503/403).
  Regression tests:
  `test_bare_identifier_with_settings_ignores_disabled_and_out_of_scope_rows`,
  `test_out_of_scope_full_name_does_not_shadow_in_scope_slug`,
  `test_get_repository_applies_settings_with_provider_filter`,
  `test_stale_disabled_provider_repo_does_not_cause_409_on_bare_slug`.

### PB-030. CSRF check returns 403 behind reverse proxies that rewrite `Host`

- **Location:** `app/security.py:70-133`.
- **Problem:**
  - nginx's default `proxy_set_header Host $proxy_host` without
    `X-Forwarded-Host` gets 403 on every sync, trigger and rerun.
  - So does `X-Forwarded-Proto: http` behind a TLS-terminating CDN.
  - The README has no reverse-proxy guidance, and no test covers
    `X-Forwarded-*`.
- **Fix direction:** Fold this into PB-006's `ALLOWED_HOSTS` / public-origin
  setting. Add a README reverse-proxy section and tests.
- **Resolution (Batch 3):** Added `PUBLIC_ORIGIN`. The CSRF check accepts an
  `Origin`/`Referer` matching `PUBLIC_ORIGIN` exactly, or the request's own
  (allowlisted) `Host`, with the existing host-only allowance for
  `Sec-Fetch-Site: same-origin` behind TLS-terminating proxies.
  `X-Forwarded-Host`/`X-Forwarded-Proto` are ignored (no `TRUST_PROXY_HEADERS`
  setting). README has a reverse-proxy section with nginx, Caddy and Apache
  examples. Regression tests:
  `test_public_origin_accepts_proxy_that_rewrites_host`,
  `test_csrf_ignores_x_forwarded_host_and_proto`. PR review follow-ups: when
  `Host` is the `PUBLIC_ORIGIN` host the Host fallback is skipped, so an
  `http://` downgrade behind a Host-forwarding proxy is rejected
  (`test_public_origin_rejects_http_downgrade_when_proxy_forwards_host`,
  `test_public_origin_still_allows_direct_local_access`), and wildcard hosts
  are rejected in `PUBLIC_ORIGIN` and validated for scheme/path/port in
  `ALLOWED_HOSTS`.

### PB-031. `%2F` in GitHub repo URLs returns 404 behind Apache's default config

- **Location:** `app/templating.py:99` (`urlencode_path`).
- **Problem:** Every GitHub action URL contains `github%3Aowner%2Frepo`.
  Apache's default `AllowEncodedSlashes Off` returns 404 for these. The routes
  use `{repo_key:path}`, so a raw `/` would work.
- **Fix direction:** Leave `/` unencoded in `urlencode_path` for repo keys, or
  document `AllowEncodedSlashes NoDecode`.
- **Resolution (Batch 6):** Added the `urlencode_repo_key` Jinja filter
  (`quote(..., safe="/")`) and applied it to all `{repo_key:path}` template
  URLs (`pipeline_rows.html`, `trigger_modal.html`, `logs_modal.html`,
  `logs_steps.html`, `step_log.html`) so GitHub URLs render as
  `github%3Aowner/repo` without `%2F`, while keeping `urlencode_path`
  (`safe=""`) for query params and UUID segments. Removed
  `AllowEncodedSlashes NoDecode` and `nocanon` from the README's Apache
  example. Regression tests:
  `test_urlencode_repo_key_preserves_slash_and_encodes_colon`,
  `test_github_rendered_action_urls_preserve_slash_without_percent_2f`.

### PB-032. `upsert_pipelines` does not roll back on failure

- **Location:** `app/database.py:631-701`.
- **Problem:** If discovery prunes a repo while its refresh is in flight, the
  insert fails with `IntegrityError: FOREIGN KEY constraint failed` and leaves
  `in_transaction=True`. Other connections get "database is locked", and the
  partial rows are committed by the next unrelated `set_state()`.
- **Fix direction:** Wrap the upsert in `try/except: rollback`, as
  `upsert_repositories` does.
- **Resolution (Batch 5):** Wrapped `upsert_pipelines`'s `executemany` +
  `commit()` in `try / except BaseException: await self.conn.rollback(); raise`.
  Regression test: `test_upsert_pipelines_rolls_back_cleanly_on_fk_error`.

### PB-033. Migration check runs outside the write transaction (multi-worker race)

- **Location:** `app/database.py:154-165`.
- **Problem:** The legacy-schema check runs before a deferred `BEGIN`. A
  second process that decided "legacy" before the first one committed re-runs
  the migration on the migrated DB. In simulation, every row became
  `provider='bitbucket'` and the GitHub columns were set to NULL. This was not
  reproduced in five real two-process races. The Dockerfile runs a single
  worker.
- **Fix direction:** Use `BEGIN IMMEDIATE` and re-check the schema inside the
  transaction.
- **Resolution (Batch 5):** `_migrate_legacy_schema_if_needed` now starts
  `BEGIN IMMEDIATE` before checking `PRAGMA table_info(repositories)`, executes
  each DDL/DML migration statement individually (without `executescript`'s
  implicit commit), and cleanly commits or rolls back. Regression test:
  `test_legacy_migration_uses_begin_immediate_and_rolls_back_on_failure`.

### PB-034. Uncached GitHub routes can read any public repo when `GITHUB_OWNER` is empty

- **Location:** `app/routes/_helpers.py:102-133`.
- **Problem:** Steps, logs and trigger-vars work for any `github:<owner>/<repo>`
  the token can read, including third-party public repos that are not in
  `/user/repos`. They use the instance's token and API budget. The only scope
  check is `REPO_FILTER_REGEX`.
- **Fix direction:** When `GITHUB_OWNER` is empty, only allow repos already
  discovered, i.e. cached.
- **Resolution (Batch 4):** `resolve_repo_and_provider` only builds an uncached
  GitHub `Repository` when `GITHUB_OWNER` is set. Otherwise an uncached
  `github:owner/repo` or `owner/repo` returns 404 without any upstream call.
  Regression test:
  `test_uncached_github_repo_returns_404_when_github_owner_is_empty`.

### PB-035. Empty optional inputs override workflow defaults on dispatch

- **Location:** `app/providers/github.py:833-837`.
- **Problem:** Inputs with value `""` are still sent, and GitHub only applies a
  default when the input is omitted.
- **Fix direction:** Omit empty values for optional inputs, unless the UI
  always prefills defaults (check this).
- **Resolution (Batch 5): Won't fix.** `buildInputRow` in `pipeboard.js`
  already prefills every input's declared `default` (text/number/environment
  value or selected choice/boolean option), so `""` reaches GitHub only when an
  input has no default or the user deliberately cleared a prefilled field —
  which omitting would override. Regression tests:
  `test_github_trigger_form_prefills_input_defaults`,
  `test_pipeboard_js_prefills_input_defaults`,
  `test_trigger_pipeline_forwards_empty_input_values_as_is`.

### PB-036. Expected API errors during the initial sync are logged as unexpected tracebacks

- **Location:** `app/poller.py:249-252`. Marked `# pragma: no cover -
  defensive`, but it is the normal path for bad credentials.
- **Problem:** A 401 at startup logs a full traceback as "Initial PipeBoard
  sync failed". This was observed in the Docker smoke test.
- **Fix direction:** Add an `except ProviderAPIError` branch that logs a
  warning, as the discovery path does.
- **Resolution (Batch 2):** Added an `except ProviderAPIError` branch in
  `PipelinePoller._run_provider_loop` initial sync to log a clean `WARNING`
  without a traceback while persisting `last_sync_error`. Regression test:
  `test_initial_sync_401_logged_as_warning_without_traceback`.

### PB-043. YAML 1.1 coercion corrupts Bitbucket variable defaults and allowed values

- **Location:** `app/yaml_parser.py` (`parse_bitbucket_pipelines_yaml`, which
  loads with `_BoundedSafeLoader`, a plain `SafeLoader` resolver set).
- **Problem:** The same issue as PB-023, in the Bitbucket parser:
  - `default: 1.10` becomes `"1.1"`.
  - `allowed-values: [yes, no]` becomes `["true", "false"]`.
  - `010` becomes `"8"`.
  - Branch-pattern and custom-pipeline keys go through the same coercion.
- **Scenario:** A custom pipeline whose variable lists `yes`/`no` is triggered
  with `true`, which the pipeline's script doesn't expect. Found during the
  Batch 1 review.
- **Fix direction:** Reuse the PB-023 resolver set (null plus YAML 1.2 core
  booleans) for `bitbucket-pipelines.yml`. Check first that Bitbucket's own
  parser treats these values as strings.
- **Resolution: Won't fix (matches Bitbucket's own parsing).** Checked against
  live Bitbucket on 2026-11-29 with a probe pipeline (`allowed-values: [yes, no]`,
  `default: 1.10`, `default: 010`):
  - Bitbucket's Run pipeline dialog offered `true`, `1.1` and `8`.
  - The step environment received `true 1.1 8`.
  - Bitbucket's in-browser editor flags unquoted `1.10` and `010` with
    "Expected a string but found a scalar".

  PipeBoard already shows and sends the same values Bitbucket uses, so keeping
  the literal text would send values Bitbucket doesn't list. `_BoundedSafeLoader`
  now documents why it keeps YAML 1.1 resolution. Workflow authors who want the
  literal text must quote it, in Bitbucket as well as in PipeBoard. Regression
  test: `test_parse_bitbucket_yaml_matches_bitbucket_yaml11_scalars`.

### PB-044. A manual sync still running during a settings reload can write a stale `last_sync_error`

- **Location:** `app/runtime.py` (`PipeBoardRuntime._commit`,
  `_clear_stale_state`) and `app/routes/api.py` (`sync_now`).
- **Problem:** A reload stops the old poller's background task, clears
  `last_sync_error` (and stale rate-limit windows), then closes the old
  providers. A `POST /api/sync` that is already running calls `sync_all()` on
  the old poller from the request itself, so stopping the poller does not stop
  it. When its providers close underneath it, that request can fail and write
  a fresh `last_sync_error` after the reload cleared it. The request itself
  may also fail (noted as a known limit in PR #11).
- **Impact:** Low. The dashboard can briefly show an error from the previous
  configuration. The new poller rewrites sync-error state through
  `_safe_persist_sync_error()` after its initial sync and on every poll tick,
  which clears the error while the new providers are healthy, so it lasts at
  most one poll tick.
- **Found:** Review of PR #11 (plug-and-play Phase 2).
- **Rejected approach:** Making a reload wait for `PipelinePoller._sync_lock`
  would stall `/settings` saves behind a slow manual sync (many repositories,
  rate-limit backoff).
- **Fix direction:** Either tag sync state with a configuration generation
  and drop writes from an older generation, or cancel in-flight manual syncs
  of the old poller before closing its providers.
- **Resolution (#14):** The second option, without schema changes or waiting:
  - `sync_all()` runs manual syncs as tracked tasks. `PipelinePoller.stop()`
    cancels and awaits them, so their `is_syncing` reset lands before it
    returns. The interrupted request gets `SyncInterruptedError`, shown as an
    info toast (HTMX) or `503` with `Retry-After` (JSON), because the new
    poller starts its own sync straight away.
  - `stop()` retires the poller (`_stopped`, cleared by `start()`). A retired
    poller refuses new syncs and drops every sync-state write
    (`last_sync_error`, `rate_limit_until*`, `last_full_sync`) through one
    guarded `_write_state()`. That also covers untracked `refresh_repo()`
    background tasks, which can still log a closed-client warning (noise only).
  - `PipeBoardRuntime._commit` now stops the old poller, clears stale state
    (including `is_syncing`), then publishes, so the cleanup cannot wipe state
    the new poller wrote.

  Regression tests: `test_stop_cancels_in_flight_manual_sync_and_resets_is_syncing`,
  `test_stop_during_is_syncing_write_still_resets_it`,
  `test_cancelling_the_caller_still_cancels_the_manual_sync`,
  `test_stopped_poller_drops_sync_state_writes_and_refuses_syncs`,
  `test_reload_interrupts_manual_sync_without_stale_state`,
  `test_reload_clears_old_state_before_publishing`.

### PB-046. `*_API_BASE` hostnames are not checked for invalid characters

- **Location:** `app/config.py` (`_validate_api_base`).
- **Problem:** The validator checks the scheme, that a host is present, the
  port, credentials, whitespace and `?#;`, but not the characters in the
  hostname. `https://<script>alert(1)</script>` passes: `urlparse` reads
  `<script>alert(1)<` as the host. The value is harmless where it is used
  today (Jinja autoescapes it in `/settings`, and requests to it fail as a
  network error), but a typo such as `https://api.github.com\v3` is only
  reported by the first sync instead of by validation.
- **Found:** Writing the Phase 4 (`/setup` / `/settings`) escaping test.
- **Fix direction:** Require the hostname to be a valid DNS name (IDNA-encodable
  labels of `[A-Za-z0-9-]`) or an IP literal, and reject anything else with a
  message that names the setting.
- **Resolution (#16):** `_validate_api_base` now also requires
  `_is_valid_api_host()`. The host must be an IP literal or a DNS name whose
  IDNA form has 1–63-character `[a-z0-9-]` labels that don't start or end
  with `-`, at most 253 characters, with one optional trailing root dot.
  Anything else fails with `Invalid <NAME> '<value>': the host must be a DNS
  name or an IP address.`, at startup and as a `422` in Setup/Settings (the
  value is escaped). Underscores are rejected as well. Regression tests:
  `test_api_base_rejects_invalid_urls` (new markup, backslash, `%2e`,
  underscore, hyphen and empty-label cases),
  `test_api_base_accepts_ip_literals_and_dns_names`,
  `test_setup_validation_errors_are_escaped_and_change_nothing`.

### PB-053. A non-ASCII provider token makes Setup and Settings saves return 500

- **Location:** `app/runtime.py` (`_commit` → `_build_providers`) and
  `app/routes/config_routes.py` (`_save`, which catches only
  `TokenDestinationError`, `ValidationError`, `SetupAlreadyCompletedError`
  and `ConfigStoreError`).
- **Problem:** A token containing a zero-width space or a smart-pasted
  character survives `.strip()` and passed `Settings` validation. Building
  the provider then failed in httpx with `UnicodeEncodeError` while encoding
  the `Authorization` header, which reached `_unhandled_error` as a bare 500
  and a generic toast. Test Connection already reported "token contains
  invalid characters" for the same input, so the two paths disagreed. No
  partial state resulted: providers are built before `config.json` is
  written. An environment token with such a character failed at boot with a
  raw traceback instead of a validation message.
- **Scenario:** The user pastes `ghp_abc\u200b` into the GitHub token field
  in Setup or Settings and clicks Save.
- **Found:** v1.0.0 pre-release review. Reproduced: `POST /api/setup` and
  `POST /api/settings` both returned 500.
- **Fix direction:** Reject such tokens in a `Settings` validator, so they
  fail as a 422 in the UI and fail fast at boot.
- **Resolution (#18):** `Settings._validate_token_characters`
  requires printable ASCII for every token sent as is: `GITHUB_TOKEN` while
  GitHub is enabled, and `BITBUCKET_TOKEN` for Bearer auth or a pre-encoded
  Basic value (a `user:secret` token is base64-encoded first, so it is not
  limited). The message names the setting and never echoes the token
  (`hide_input_in_errors` stays on). Test Connection now returns the same
  `422` before probing; its `UnicodeEncodeError` handling stays as defence in
  depth. Regression tests:
  `test_tokens_sent_in_headers_must_be_printable_ascii`,
  `test_token_character_rules_only_cover_what_is_sent_as_is`,
  `test_unsendable_token_characters_are_a_form_error_not_a_500`, and
  `test_non_ascii_tokens_invalid_urls_and_unexpected_errors_return_results`
  (now builds its settings with `model_copy` to bypass validation).

### PB-055. A Bitbucket workspace entered as a URL is accepted on save

- **Location:** `app/config.py` (`Settings.bitbucket_workspace`: stripped,
  but its format is not validated) and `app/providers/connection_test.py`
  (`_is_valid_path_segment`, which only Test Connection applies).
- **Problem:** The Workspace field expects the slug, but pasting the
  workspace URL is an easy mistake (the hint reads "The slug in
  bitbucket.org/<workspace>."). Test Connection rejects `bitbucket.org/acme`
  with "Invalid Bitbucket workspace slug.", but Setup and Settings saves
  accept it and enable Bitbucket. PipeBoard then requests
  `/repositories/bitbucket.org%2Facme`, so the first sync fails with an
  upstream error instead of a form error that names the field.
- **Scenario:** A user pastes `bitbucket.org/acme` or
  `https://bitbucket.org/acme/` into Workspace, skips Test Connection and
  clicks Save.
- **Found:** v1.0.0 setup against a real workspace (2026-11-30). Reproduced:
  `validate_merged_settings()` accepts `bitbucket.org/acme` with Bitbucket
  enabled.
- **Fix direction:** Normalize a pasted workspace URL to its slug (strip the
  scheme, `bitbucket.org/` host and trailing slash) in a `Settings`
  validator. Reject anything that still isn't a single path segment with a
  `422` that names `BITBUCKET_WORKSPACE`, at startup and on save, so saving
  and Test Connection agree. Add the same normalization to the probe and a
  regression test for both paths.
- **Resolution (#21):** `Settings._validate_bitbucket_workspace` keeps
  the first path segment of any `bitbucket.org` web or HTTPS clone URL
  (`https://bitbucket.org/acme/repo/src/main` → `acme`) and otherwise
  requires a single path segment, so a save, Test Connection and startup
  all see the same slug, and anything else is a `422` naming
  `BITBUCKET_WORKSPACE`. An SSH remote is rejected, not parsed, and so is a
  URL whose first segment is a Bitbucket page rather than a workspace
  (`dashboard`, `account`, `workspaces` and similar). Invisible pasted and
  control characters are rejected too, since they would be percent-encoded
  into the API path. The form
  hint now reads "Only the slug: for bitbucket.org/acme, enter acme." The
  probe's `_is_valid_path_segment` check stays as defence in depth.
  Regression tests: `test_bitbucket_workspace_url_is_trimmed_to_slug`,
  `test_bitbucket_workspace_rejects_non_slugs` and
  `test_setup_saves_workspace_url_as_slug_and_separate_email`
  (`test_bitbucket_connection_malformed_200_and_preflight_validation` now
  builds its bad slug with `model_copy`).

### PB-056. A bare Atlassian API token is accepted with Basic auth and fails as a 401

- **Location:** `app/config.py` (`Settings.bitbucket_auth_header`) and the
  Bitbucket token field in `app/templates/partials/config_form.html`.
- **Problem:** Basic auth needs `email:api_token` in one field, which the
  hint mentioned but is easy to miss. A token without a colon is treated as
  an already base64-encoded credential and sent as is, so a bare API token
  passed validation and only failed as an HTTP 401 from Bitbucket.
- **Scenario:** A user pastes only the API token from id.atlassian.com
  into the token field, keeps Basic auth and saves.
- **Found:** v1.0.0 setup against a real workspace (2026-11-30).
- **Resolution (#21):** New optional `BITBUCKET_EMAIL` setting and an
  "Atlassian email" field, shown only for Basic auth; the header encodes
  `email:token`. `BITBUCKET_TOKEN=email:api_token` and a pre-encoded Base64
  pair still work. `Settings._validate_bitbucket_basic_credential` returns a
  `422` (or a startup error) that never echoes the token for:
  - a Basic token that is none of these, without an email;
  - an email given twice, including a saved pre-encoded pair plus the new
    field, which would otherwise be encoded twice;
  - an email with Bearer auth. Bearer is the code default, so an
    environment API token without `BITBUCKET_AUTH_TYPE=basic` would
    otherwise be sent as a Bearer token. The form ignores and clears the
    hidden email when Bearer is selected, for both saves and Test Connection.

  The email must be printable ASCII (PB-053) with exactly one `@` and text
  on both sides, and so must the API token joined to it: only a legacy
  `user:secret` token may still hold non-ASCII characters. Disabling
  Bitbucket clears the saved email with its credentials. The README marks
  `BITBUCKET_EMAIL` as new in 1.1.0 and lists the stricter startup checks in
  an "Upgrading from 1.0.0 to 1.1.0" note.
  Regression tests: `test_basic_auth_header_joins_email_and_api_token`,
  `test_basic_api_token_without_email_is_rejected`,
  `test_basic_token_with_email_and_bitbucket_email_is_rejected`,
  `test_bitbucket_email_with_bearer_auth_is_rejected`,
  `test_api_token_joined_to_bitbucket_email_must_be_printable_ascii`,
  `test_invalid_bitbucket_email_is_rejected`,
  `test_setup_saves_workspace_url_as_slug_and_separate_email`,
  `test_bearer_ignores_and_clears_the_hidden_bitbucket_email` and
  `test_bitbucket_email_field_follows_auth_type`.

### PB-059. Bitbucket step logs are read fully into memory before being capped

- **Location:** `app/bitbucket_client.py` (`get_step_log`).
- **Problem:** `response.text` decodes the whole log, `strip_ansi` copies
  it, and only then does `truncate_log_tail` keep the last `max_bytes`
  (512 KB). PB-021 added streaming into `StreamingLogTailBuffer` for GitHub
  only.
- **Scenario:** A 300 MB Bitbucket step log costs about 1 GB of memory
  (bytes, decoded text and the stripped copy) to return 512 KB. Opening a
  few large logs at once can run the container out of memory.
- **Found:** review of #23 (2026-12-02), confirmed by reading the code.
- **Fix direction:** Stream the response into `StreamingLogTailBuffer`, as
  `_download_blob_log` does for GitHub.
- **Resolution (Batch 9):** `_download_step_log` streams storage in 64 KB
  chunks into `StreamingLogTailBuffer`, which decodes UTF-8, strips ANSI and
  keeps only the last `max_bytes`. A log served directly by the API (not
  seen in practice) is already read by `_request` and goes through the same
  buffer. Regression test:
  `test_bitbucket_step_log_is_streamed_into_a_bounded_tail` (a ~5 MB body is
  fed in chunks of at most 64 KB and capped to 10 KB).

### PB-060. Pipeline YAML is still requested as `text/plain` only

- **Location:** `app/bitbucket_client.py` (`get_pipelines_yaml`).
- **Problem:** The same `Accept: text/plain` that broke step logs (PB-057).
  The `/src` endpoint serves files with their detected type, which may not
  be `text/plain` for `bitbucket-pipelines.yml`.
- **Scenario:** If Bitbucket serves the file as `application/x-yaml` or
  `application/octet-stream`, it answers 406, and the trigger modal can't
  list custom pipelines or their variables.
- **Found:** review of #23 (2026-12-02). Not yet checked against a real
  workspace: the trigger modal has not been reported failing.
- **Fix direction:** Confirm with a real workspace (the trigger modal, or a
  curl to `/src/<ref>/bitbucket-pipelines.yml` with `Accept: text/plain`).
  Either way, a permissive `Accept` such as
  `text/plain, application/octet-stream;q=0.9, */*;q=0.8` is harmless.

### PB-061. An unexpected JSON error body crashes Bitbucket error handling

- **Location:** `app/bitbucket_client.py` (`_request`, the `response.is_error`
  branch).
- **Problem:** `err_json.get("error", {}).get("message", detail)` assumes a
  dict with a dict under `"error"`. A JSON string, list, or
  `{"error": "..."}` raises `AttributeError`, which is not a
  `ProviderAPIError`, so the request ends in a bare 500 instead of a clear
  error. Since PB-057, more error bodies come from log storage rather than
  the Bitbucket API.
- **Scenario:** Log storage answers 403 with
  `{"error": "SignatureDoesNotMatch"}`. Viewing the log returns 500 instead
  of "Failed to fetch log".
- **Found:** review of #23 (2026-12-02). Reproduced: `get_step_log` raises
  `AttributeError` for 403 bodies `{"error": "SignatureDoesNotMatch"}`,
  `["x"]` and `"str"`.
- **Fix direction:** Use the message only when both levels are dicts, and
  fall back to the raw `detail` otherwise.

### PB-062. A 429 from Bitbucket's log storage pauses the whole provider

- **Location:** `app/bitbucket_client.py` (`_request`, the 429 branch).
- **Problem:** `_request` treats any final 429 as a Bitbucket API rate limit
  and calls `on_rate_limit`, which pauses all Bitbucket polling. After the
  redirect, the 429 may come from log storage, whose limits are separate
  from the API quota.
- **Scenario:** Storage throttles one log download with `Retry-After: 600`.
  All Bitbucket polling stops for 10 minutes though the API quota is
  untouched.
- **Found:** review of #23 (2026-12-02), confirmed by reading the code.
- **Fix direction:** Apply rate-limit handling only when the final response
  comes from the API host, or fetch storage separately (see PB-058).
- **Resolution (Batch 9):** storage is fetched outside `_request` (PB-058),
  so its 429 is a plain `BitbucketAPIError` for that download ("Bitbucket
  log storage is throttling downloads") and `on_rate_limit` is never
  called. Other storage errors report only their status, never the body (S3
  XML), and a 404 or 410 (expired log) shows an empty log. Regression test:
  `test_bitbucket_log_storage_errors_stay_local_to_the_download`.

### PB-064. Signed log storage URLs are logged at INFO level

- **Location:** the `httpx` logger, which nothing configures, so it inherits
  the root level from `LOG_LEVEL` (INFO by default); affects `_download_step_log` (Bitbucket)
  and `_download_blob_log` (GitHub).
- **Problem:** httpx logs every request URL at INFO. For log downloads that
  is a presigned storage URL, signature included, so anyone who can read
  the container logs can fetch that step log until the URL expires
  (minutes for S3).
- **Scenario:** `docker logs pipeboard` after opening a Bitbucket log shows
  `GET https://…s3.amazonaws.com/log/…?X-Amz-…&X-Amz-Signature=…`.
- **Found:** v1.1.1 container log while checking PB-058 (2026-12-02).
- **Fix direction:** Log storage URLs without their query string, for
  example with a logging filter on `httpx` that redacts the query of
  non-API hosts, or by raising the `httpx` logger to WARNING and logging
  API requests ourselves.

## Nit details

- **PB-037:** `app/providers/github.py:179`. For tag-push runs, `head_branch`
  holds the tag name, but `ref_type` is always `branch`.
  *Fixed (Batch 5): `parse_workflow_run_payload` sets `ref_type="tag"` for
  `release` events, `"ref"` for ambiguous ref events (`push`, `create`,
  `delete`, `workflow_dispatch`), and `"branch"` otherwise. Regression test:
  `test_parse_workflow_run_payload_sets_ref_type_by_event`.*
- **PB-038:** `app/routes/ui.py:295-297`. `GET .../logs-modal` calls
  `poller.refresh_repo` when no runs are cached, which makes upstream calls and
  writes to the DB.
  *Fixed (Batch 6): `logs_modal` skips upstream calls when
  `repo.has_pipelines is False`, treats a Bitbucket 404 (Pipelines disabled) as
  the empty state while surfacing a GitHub 404 (repo gone or token lost Actions
  access) as an error, and otherwise falls back to
  `poller.fetch_recent_pipelines_readonly(repo, limit=5)`. That fetch respects
  the provider's rate-limit backoff and concurrency semaphore, records a new
  backoff window when upstream rate-limits it, and makes no pipeline or repo
  poll-state writes. A 404 from that fetch is remembered in memory for
  `poll_interval_idle` seconds, so repeated drawer opens cost one upstream call
  per interval; the background poller's `refresh_repo` still records
  `has_pipelines` as before. Fetched runs are cached in memory with a TTL
  (active poll interval for unfinished runs, idle interval for finished ones) so
  selecting non-first runs in `logs_steps_partial` keeps their summary strip and
  run link. Stale entries are refreshed with one listing per repo shared by
  concurrent requests, and stay visible until that refresh finishes; run IDs
  this worker never showed render without a summary rather than costing an
  upstream listing. Other `ProviderAPIError`s surface as `runs_error`.
  **Known limitation:** the run cache and 404 memory are per process. With
  several workers (`uvicorn --workers N`) and no runs in SQLite yet, a run
  click served by a different worker than the drawer shows the steps without
  the summary strip or external run link until the poller has stored the runs.
  Regression tests:
  `test_logs_modal_is_read_only_without_db_writes_when_cache_empty`,
  `test_logs_modal_respects_rate_limit_backoff_and_disabled_pipelines`,
  `test_logs_modal_readonly_second_run_keeps_summary_and_run_link`,
  `test_logs_modal_github_404_is_surfaced_not_empty_state`,
  `test_readonly_fetch_records_backoff_on_upstream_rate_limit`,
  `test_readonly_fetch_remembers_404_for_idle_interval`,
  `test_get_readonly_run_ttl_refresh_and_unknown_ids`,
  `test_get_readonly_run_shares_one_refresh_and_keeps_entry_until_done`.*
- **PB-039:** `app/providers/github.py:141-147`, `app/bitbucket_client.py:447`,
  `:480`. `quote(..., safe='')` leaves `..` unchanged. For example,
  `step_uuid=..` builds `/repos/o/r/actions/logs`. This stays inside the same
  repo. Require GitHub run/job IDs to be numeric.
  *Fixed (Batch 5): GitHub run/job IDs require ASCII digits
  (`isascii() and isdigit()`), GitHub workflow IDs reject `.`/`..`/`/`/`\`, and
  Bitbucket `pipeline_uuid`/`step_uuid` reject `.`/`..`/`/`/`\`. Regression
  tests: `test_rejects_non_numeric_github_run_and_job_ids_and_traversal_workflow_ids`,
  `test_bitbucket_rejects_path_traversal_in_pipeline_and_step_uuids`.*
- **PB-040:** `app/routes/api.py:248`. The dispatch toast reads "…(101);
  refreshing shortly." Show the workflow name and branch instead.
  *Fixed (Batch 6): `GitHubProvider` caches workflow ID/path → canonical name
  entries whenever `_list_workflows` runs (merging on truncated probe pages so
  repos with >200 workflows keep earlier entries), and also caches the
  branch-specific name the trigger modal showed (the workflow file's `name:` on
  the selected ref). The HTMX dispatch toast resolves the name locally — the
  branch-specific name first, then the canonical name, then SQLite's `pipelines` table —
  without blocking the `204` response on upstream calls — formatting it as
  `Workflow dispatch queued on owner/repo (Workflow · branch); refreshing shortly.`
  (falling back to the workflow ID on a miss, never trusting client-supplied
  labels). Regression tests:
  `test_github_dispatch_toast_shows_workflow_name_and_branch`,
  `test_cached_workflow_name_prefers_branch_specific_modal_name`.*
- **PB-041:** `app/models.py:137-141`. The `PipelineRun` validator calls
  `make_repo_key(provider, repo_slug)` without `full_name`, so a GitHub run
  built without `repo_key` gets `github:web`. This is latent today because
  callers pass `repo_key`.
  *Fixed (Batch 5): `PipelineRun._populate_repo_key` and `make_repo_key` both
  require an owner-qualified key for `ProviderType.GITHUB`, raising
  `ValueError` if omitted. Regression test:
  `test_pipeline_run_and_make_repo_key_require_owner_qualified_github_key`.*
- **PB-042:** `list_branches` silently caps at 4 pages (400 branches) and
  `probe_has_pipelines` at 2 pages. Document the caps or report truncation.
  *Fixed (Batch 5): `_list_workflows`, `list_branches`, and `list_steps` log an
  `INFO` truncation notice when `max_pages` is hit with a remaining `next` link,
  and the caps are documented in `docs/github-actions-plan.md`. Regression test:
  `test_pagination_caps_log_truncation_notice`.*
- **PB-047:** `app/templates/partials/config_form.html:143-147`, `:338-342`,
  `app/templates/base.html:21-29`, and `app/static/input.css:27-36`. Because `.htmx-indicator` hides via
  `opacity: 0` rather than collapsing layout, the `h-4 w-4` spinner SVG plus
  `gap-2` reserve ~24 px of empty space on the left of the **Test Bitbucket
  connection**, **Test GitHub connection**, and **Save** buttons when idle.
  Found during Phase 4 browser verification. Fix direction: collapse the
  indicator when inactive (e.g. `hidden` / `display: none` until
  `.htmx-request`, or position it without shifting idle button padding).
  *Fixed (#16): `.htmx-indicator` is now `display: none` until
  `.htmx-request` makes it `inline-block`, in both `input.css` and the inline
  `base.html` copy. This also fixes the same gap in the trigger modal's Run
  button. Regression test: `test_idle_htmx_indicators_collapse_in_both_stylesheets`,
  which also fails if the two copies drift apart.*
- **PB-048:** `app/templates/partials/config_form.html:327-331` and
  `app/static/pipeboard.js`. A form-level validation error rendered into
  `#config-form-error` (for example after clicking Save with no provider enabled
  on `/setup`) remains visible while the user enables a provider, edits fields,
  or runs **Test Connection**, clearing only when Save is submitted again. Found
  during Phase 4 browser verification. Fix direction: clear `#config-form-error`
  when the user edits form inputs or toggles a provider section.
  *Fixed (#16): `pipeboard.js` clears the slot on `input` and `change`
  events (which cover provider toggles) and on `htmx:beforeRequest`
  (Test Connection) from inside `#config-form`. The form's own submit is left
  alone, because its response replaces the slot anyway. Regression test:
  `test_config_form_error_clears_when_the_user_acts`.*
- **PB-050:** `app/templates/base.html`. No icon is declared (there is no
  `<link rel="icon">` and no favicon under `app/static/`), so browsers fall
  back to `GET /favicon.ico`. That returns `404` on first load and shows as a
  console error. Found during the Phase 5 manual browser walkthrough (#16).
  Fix direction: add a small SVG icon under `app/static/` and link it from
  `base.html`, or link an empty `data:` icon. The current CSP only sets
  `frame-ancestors`, so neither option is blocked.
  *Fixed (#16): `app/static/favicon.svg` reuses the dashboard header's mark
  (sky-to-indigo tile with white bars), and `base.html` links it with
  `<link rel="icon" type="image/svg+xml">`, so browsers that honour the link
  no longer request `/favicon.ico`. `scripts/smoke-test.sh` also checks that
  the image serves it. Regression test: `test_pages_declare_a_served_favicon`.*
- **PB-051:** `app/templates/partials/config_form.html`. On `/setup` and
  `/settings`, Chrome logs a verbose-level autofill hint ("[DOM] Multiple forms
  should be contained in their own form elements") because `#config-form` holds
  several `type="password"` inputs: the provider tokens, the webhook secrets,
  the dashboard password and, in remote Setup Mode, the setup token. It is
  only shown with verbose console logging and has no functional impact; the
  secret fields already set `autocomplete="off"`, and the dashboard password
  sets `autocomplete="new-password"`. Found during the Phase 5 manual browser
  walkthrough (#16). Fix direction: splitting the form would break the single
  atomic save, so the likely outcome is `Won't fix (verbose-only Chrome hint)`.
  The alternative is to render the non-password secrets as text inputs masked
  with CSS (`-webkit-text-security`), which costs some browser support.
  *Won't fix (#16): the hint appears only with verbose console logging and
  changes nothing for users. Splitting `#config-form` would break the single
  atomic save, and CSS-masked text inputs would lose the browser's native
  handling of secret fields to silence a console message.*
- **PB-054:** `app/bitbucket_client.py:171`, `app/providers/github.py:353`
  and `:368` hardcode `User-Agent: PipeBoard/0.1.0`.
  `scripts/check-release-tag.py` checks only `pyproject.toml` and
  `app/__init__.py`, so a v1.0.0 image would still announce itself to
  Bitbucket and GitHub as 0.1.0. Found in the v1.0.0 pre-release review.
  Fix direction: build the header from `app.__version__` in the v1.0.0
  release commit.
  *Fixed (#19): `app.providers.base.USER_AGENT` is
  `f"PipeBoard/{__version__}"`, used by the Bitbucket client and both GitHub
  clients (API and log blobs), so it follows every version bump. Regression
  tests: `test_github_provider_protocol_and_headers` (API and blob clients),
  `test_requests_send_the_package_version_as_user_agent` (Bitbucket).*

- **PB-063:** `tests/test_bitbucket_client.py`
  (`test_bitbucket_step_log_accepts_octet_stream_from_log_storage`). The
  mock API redirects whatever `Accept` says, and only the mock log storage
  checks it, while the PB-057 comment and resolution say Bitbucket answers
  406. If the real 406 comes from the API host, a change that narrows
  `Accept` on the first request could pass the test and still fail in
  production. Found in the review of #23 (2026-12-02).
  Fix direction: make the mock API also answer 406 unless
  `application/octet-stream` or `*/*` is accepted.
  *Fixed (Batch 9): the API host was confirmed to be the one answering 406
  (a v1.0.0 container log shows `GET …/log "HTTP/1.1 406 Not Acceptable"`
  from `api.bitbucket.org`). The test's mock API and mock storage now both
  answer 406 unless `application/octet-stream` or `*/*` is accepted.*

## Documentation details

- **DOC-01** (`README.md:181`): Signatures are verified only when a secret is
  set. Without a secret or dashboard password, webhooks are open (PB-011).
  *Fixed (Batch 3): README describes the secret, Basic Auth and `403` cases.*
- **DOC-02** (`README.md:17`, `:146`): `/docs`, `/redoc` and `/openapi.json`
  are also open (PB-028). *Fixed (Batch 3): the endpoints are disabled, so
  "`/health` is the only unauthenticated endpoint" is now true.*
- **DOC-03** (`README.md:125`):
  - Refresh cost is ≥2 requests when probing.
  - Measured idle cost is about 1 + N requests per `POLL_INTERVAL_IDLE` for N
    repos, about 2,000/h for 100 idle repos at defaults. About 250 idle repos
    exceed 5,000/h, and each active repo adds about 240/h.
  - Webhooks add requests rather than reducing polling (PB-009, PB-010).
  - "Backs off automatically" is weakened by PB-003.
  *Fixed (Batch 6): rewrote the README API Budget paragraph with accurate
  measured request rates (`~1 + N` per idle interval, ~2,000/h for 100 idle
  repos, ~250 idle repos approaching 5,000/h, ~240/h per active repo), full
  reset-window backoff, and noted that webhooks deliver faster updates rather
  than eliminating polling.*
- **DOC-04** (`README.md:15`): The poller has two tiers plus an hourly
  re-probe, not three.
  *Fixed (Batch 6): updated README feature bullet to describe the two-tier
  (active/idle) poller with hourly re-probing and primary/secondary rate-limit
  backoff.*
- **DOC-05** (`README.md:84`): The plan's follow-ups mark the Repository Access
  Token discovery 403 as unverified. Verify it or soften the wording.
  *Fixed (Batch 6): softened the README Repository Access Token note to explain
  that workspace repository enumeration requires workspace/user-level access
  without stating an unverified `403 Forbidden` status code as tested fact.*
- **DOC-06:** `BITBUCKET_API_BASE` (`app/config.py:43`) is missing from the
  README configuration table and `.env.example`. It was also missing on
  `main`.
  *Fixed (Batch 4): documented in both, with `GITHUB_ENABLED` and
  `ALLOW_INSECURE_API_BASE`.*
- **DOC-07** (`.env.example:7`, `README.md:34`): The advice is only true when
  a variable is unset or commented out, not set to an empty value (PB-017).
  *Fixed (Batch 4): blank values now fall back to defaults (PB-017), and both
  files say so. They also say that environment variables override `.env`.*
- **DOC-08** (`README.md:44`): Warn that an existing `GITHUB_TOKEN` in the
  environment enables GitHub (PB-015).
  *Fixed (Batch 4): the upgrade note covers the `GITHUB_ENABLED` opt-in,
  `https://` API bases and the uncached-repository 404.*
- **DOC-09** (`docs/github-actions-plan.md`, Phase 5 webhooks bullet): The plan
  says "SHA-1-only signatures → 401". A `sha1=` value is accepted in
  `X-Hub-Signature-256` (PB-027).
  *Fixed (Batch 3): the plan notes that `sha1=` in `X-Hub-Signature-256` is
  rejected.*
- **DOC-10** (`docs/github-actions-plan.md`, "Not covered / follow-ups"):
  `docker compose build` now succeeds and the container starts (2026-11-28).
  *Fixed (Batch 6): marked `docker compose build` as verified in
  `docs/github-actions-plan.md`.*
- **DOC-11** (`docs/github-actions-plan.md`, Phases 1–2):
  - Pagination validates only netloc (PB-019).
  - Log redirects cover 301/303/308 too, and auth is stripped even on
    same-host redirects (PB-020).
  - Output can exceed `max_bytes` (PB-021).
  - `make_repo_key` is not always owner-qualified (PB-041).
  - The rate-limit spec omits secondary limits (PB-007).
  *Fixed (Batch 5): updated Phases 1–2 in `docs/github-actions-plan.md` to
  match the hardened origin/path pagination, redirect, streaming tail
  truncation, owner-qualified `make_repo_key`, secondary rate-limit, and
  pagination-cap behavior.*
- **DOC-12** (`README.md:169`, `:356`, "Upgrading from an earlier version (0.1.0 → 1.0.0)"):
  0.1.0 fell back to `INFO` for an unknown `LOG_LEVEL`. Since PB-045, values
  such as `trace`, `verbose` or `NOTSET` stop PipeBoard at startup, so an old
  `.env` with one of them crash-loops after the upgrade. The strictness is
  intended; the upgrade notes should list it with the accepted values
  (`DEBUG`, `INFO`, `WARNING`/`WARN`, `ERROR`, `CRITICAL`/`FATAL`). Found in
  the v1.0.0 pre-release review.
  *Fixed (#18, README overhaul): documented strict `LOG_LEVEL` startup validation
  and accepted values/aliases (`DEBUG`, `INFO`, `WARNING`/`WARN`, `ERROR`,
  `CRITICAL`/`FATAL`) in the README upgrade notes and Configuration Reference
  table.*

---

## Test gaps

All recorded test gaps from the 2026-11-28 review have been covered with
regression tests across Batches 1–6.

## Verified sound (2026-11-28)

These were checked and need no action. They are recorded so the next review
can skip them or re-verify them on purpose.

- **SQLite migration:**
  - Tested on a real legacy DB built from `main`'s schema.
  - All rows are preserved, and foreign keys with `ON DELETE CASCADE` work.
  - `foreign_key_check` is empty and `integrity_check` returns ok.
  - WAL mode is kept, and re-running is a no-op.
  - A forced mid-migration failure rolls back cleanly.
- **Escaping:** there is no `| safe` or `Markup`. The only HTML built in
  Python (`api.py:194-196`) is escaped, and `HX-Trigger` headers are
  JSON-encoded. `pipeboard.js` uses `textContent`/`createElement` for server
  data. `safe_url` blocks non-http(s) links.
- **CSRF (apart from PB-006/PB-030):** cross-site, `same-site`, `null` Origin
  and bad Referer are all rejected.
- **Credential and webhook checks:** Basic Auth uses constant-time comparison.
  Webhook HMAC is computed over the raw body.
- **Cross-repo rerun:** not possible, because the run lookup is scoped by
  `repo_key`.
- **URL encoding:** owner, repo, workflow, run and job segments use
  `quote(safe='')`. The `ref` query is escaped correctly (e.g.
  `feat/a+b#c?d%e`).
- **Token handling:** no token appears in logs or exception messages. The main
  client strips `Authorization` on cross-origin redirects.
- **GitHub status/conclusion mapping:** covers every documented value.
- **README token permissions:** both are correct.
  - Fine-grained PAT: Actions read/write, Contents read, Metadata read.
  - Classic PAT: `repo` without `workflow`.
- **Background tasks:** `refresh_repo(delay_seconds)` tasks are held by
  Starlette `BackgroundTasks`, and they exit early on stop.
- **Plan claims:**
  - Test counts are accurate: 128 total, 17 integration, 23 UI.
  - Adding `| safe` to either workflow option label fails the XSS tests.
  - Disabling signature verification fails 4 tests.

---

## Resolved history

Carried over from the retired `docs/github-actions-review-findings.md`.
"Fixed" means fixed for the reviewed cases and tests, not a guarantee that no
other edge cases exist.

### Phase 3 hardening (fixed in `f936d16`, `67633bf`, `860dbef`, `8d3e723`)

| Finding | Priority | Resolution |
|---------|----------|------------|
| State-changing routes lack CSRF protection | Security | Fixed: `Sec-Fetch-Site` + Origin/Referer guard (see PB-006 for the remaining gap) |
| Ambiguous bare slugs can select the wrong repository | P2 | Fixed: 409 on collision (see PB-029 for stale entries) |
| A slow provider blocks the other provider's polling | P2 | Fixed: independent per-provider loops |
| Repository refresh exceptions reported as success | P2 | Fixed: errors surfaced in `last_sync_error` |
| Persisted rate-limit windows not restored | P2 | Fixed |
| Concurrent discoveries can prune a newer snapshot | P2 | Fixed: per-provider discovery locks |
| `/user` 403 makes public-only discovery prune private repos | P1 | Fixed |
| Cached repositories bypass direct-route scope checks | Security | Fixed |
| A fully rate-limited sync reports success | P2 | Fixed: `skipped_providers` / HTTP 429 |
| Rate-limit and transient discovery errors can prune private repos | P1 | Fixed |
| Malformed discovery responses can delete cached data | P1 | Fixed (`860dbef`, `8d3e723`) |
| Discovery never recovers from a `/user` 403 | P2 | Fixed (`860dbef`, `8d3e723`) |
| Dashboard reads bypass repository scope checks | P2, security | Fixed (`860dbef`, `8d3e723`) |
| Incomplete discovery reports success | P2 | Fixed (`860dbef`, `8d3e723`) |
| Queued discovery can ignore a new rate-limit backoff | P2 | Fixed (`860dbef`) |

### Phase 4 UI review (fixed in `b89bf19`)

| Finding | Priority | Resolution |
|---------|----------|------------|
| Empty-log polling swallows `ProviderAPIError` and polls indefinitely | P2 | Fixed: `_job_log_wait_state()` surfaces `log_error`. Test: `test_github_empty_log_with_job_lookup_error_stops_polling` |
| HTMX 2 drops HTTP 400 trigger errors in the Run Workflow modal | P2 | Fixed: `htmx:beforeSwap` handler in `pipeboard.js`. Test: `test_htmx_trigger_error_targets_modal_error_slot_as_html` |
| Non-table OOB siblings after `<tr>` rows risk foster-parenting | P2 | Not reproduced. htmx 2.0.4 parses inside `<template>`, confirmed in jsdom and in the Phase 5 headless-Chromium check |
| 90 s log-publish grace period bypassed for just-finished jobs | P3 | Fixed: `poll_steps`. Tests: `test_recently_finished_github_job_opens_in_waiting_mode`, `test_long_finished_github_job_opens_without_polling` |
| External links lack http(s) scheme validation | P3, security | Fixed: `safe_url` filter. Tests: `test_non_http_upstream_urls_are_not_rendered_as_links`, `test_safe_url_filter` |
| Nits: `ref_name or ''`, initial `aria-current`, pluralization, duplicate plan block | Nit | Fixed |
