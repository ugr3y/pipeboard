# Plug-and-Play Containerized Deployment — Architecture & Phase-by-Phase Spec

> **Target Release:** `v1.0.0` (package version bump handled in a dedicated release commit before tagging)
> **Goal:** Make PipeBoard deployable from a single `docker run` (or `docker compose up`) command with zero pre-created `.env` files, opening a browser Setup Wizard on first boot and a Settings page afterward, while keeping environment-variable deployments first-class and headless.

---

## Confirmed Design Decisions

1. **Dual-mode config precedence:** **Process Env > `.env` > `/data/config.json` > Defaults**. Any non-empty setting provided via environment variables or `.env` is authoritative and locked as *"Managed by environment"* in the UI. Blank entries (`VAR=`) do not lock fields or override `config.json`.
2. **Persistence in `/data/config.json`:** Stored alongside `/data/pipeboard.db` inside the `/data` Docker volume, written atomically with `0600` permissions and a versioned schema (`{"version": 1, "settings": {...}}`). Keeping config separate from SQLite lets users wipe cached runs without losing credentials, or delete `config.json` to re-run setup. Tests using `DATABASE_PATH=:memory:` disable file persistence unless `CONFIG_PATH` is explicitly set.
3. **Fail-fast preserved for misconfigured env:** Booting into **Setup Mode** happens *only* when zero CI providers are configured (neither in env nor in `/data/config.json`). Partial or invalid configuration (e.g. `BITBUCKET_WORKSPACE` without `BITBUCKET_TOKEN`, `GITHUB_ENABLED=true` without `GITHUB_TOKEN`, `GITHUB_TOKEN` without `GITHUB_ENABLED=true`, invalid regex/URLs, or corrupt `config.json`) still fails fast at startup.
4. **First-run `/setup` + ongoing `/settings`:** Both views share one form partial, validation pipeline, and hot-reload controller. Once initial setup completes, `/setup` locks immediately (`GET /setup` redirects to `/`, `POST /api/setup*` returns `404`), and future edits move to `/settings`.
5. **Setup Mode anti-takeover protection:**
   - **Loopback-only (`ALLOWED_HOSTS` contains only loopback hosts, `PUBLIC_ORIGIN` is empty, and `SETUP_TOKEN` is unset):** Frictionless direct setup on `http://localhost:8000` (protected from external hosts by `TrustedHostMiddleware`). `TrustedHostMiddleware` only checks the `Host` header, which non-browser clients can forge, so the published port must also stay on loopback until setup is complete (`-p 127.0.0.1:8000:8000`, the Compose default since Phase 5; see `PB-049`).
   - **Non-loopback (`ALLOWED_HOSTS` includes any non-loopback host, `PUBLIC_ORIGIN` is set, or `SETUP_TOKEN` is set):** Requires a one-time bootstrap token printed once to container logs at startup (or supplied via `SETUP_TOKEN`), validated with `secrets.compare_digest` and rate-limited against brute force (`429`). Cleared from memory immediately when setup finishes.
6. **Live "Test Connection" checks:** Setup and Settings both offer per-provider read-only connection checks (Bitbucket workspace repo probe; GitHub `/user/repos` or owner repo probe) with actionable `401`/`403`/`404` guidance before saving.
7. **Password hashing & secret masking:** UI-set `DASHBOARD_PASSWORD` is persisted only as a salted stdlib `hashlib.scrypt` hash (`dashboard_password_hash`), never plaintext. Saved tokens and webhook secrets are never echoed back into HTML form inputs; leaving a secret field blank on Settings save preserves the existing stored secret unless explicitly cleared.
8. **Security boundaries:**
   - `READ_ONLY_MODE=true` keeps `/settings` viewable (non-secret values only) while blocking `POST /api/settings` and `POST /api/settings/test` with `403 Forbidden` via `require_writable`.
   - Infrastructure-only settings (`DATABASE_PATH`, `CONFIG_PATH`, `ALLOWED_HOSTS`, `PUBLIC_ORIGIN`, `ALLOW_INSECURE_API_BASE`, `SETUP_TOKEN`) are env-only and rendered read-only in `/settings`.
   - All mutating Setup/Settings endpoints enforce `require_same_origin` (stateless CSRF protection).

---

## Architecture & Phase Dependency Map

```mermaid
flowchart LR
    P1["Phase 1: Config Store,\nPrecedence & Password Hashing"]
    P2["Phase 2: Live Runtime,\nSetup Boot & Route Gating"]
    P3["Phase 3: Provider\nConnection Tests"]
    P4["Phase 4: Setup & Settings\nRoutes, Templates & JS"]
    P5["Phase 5: Docker, Smoke Tests,\nIntegration Tests & Docs"]

    P1 --> P2
    P1 --> P3
    P2 --> P4
    P3 --> P4
    P4 --> P5
```

> **Parallelization note:** After **Phase 1** lands, **Phase 2** (runtime/lifecycle) and **Phase 3** (provider connection verification) touch disjoint files and can be worked on in parallel.

---

## Implementation Progress

| Phase | Scope | Primary Files | Depends On | Effort | Status |
| :--- | :--- | :--- | :--- | :---: | :---: |
| **Phase 1** | Config store (`/data/config.json`), env precedence & `scrypt` auth | `app/config.py`, `app/config_store.py`, `app/security.py`, `tests/test_config_store.py` | — | Medium | **Complete** |
| **Phase 2** | `PipeBoardRuntime` hot-reload, Setup Mode boot & route gating | `app/runtime.py`, `app/main.py`, `app/routes/ui.py`, `app/routes/api.py`, `tests/test_runtime.py` | Phase 1 | Medium | **Complete** |
| **Phase 3** | Read-only `Test Connection` probes for Bitbucket & GitHub | `app/providers/connection_test.py`, `tests/test_connection_test.py` | Phase 1 | Small–Medium | **Complete** |
| **Phase 4** | `/setup` & `/settings` routes, shared templates, HTMX & JS helpers | `app/routes/config_routes.py`, `app/templates/**`, `app/static/pipeboard.js`, `tests/test_setup_and_settings.py` | Phases 2, 3 | Medium–Large | **Complete** |
| **Phase 5** | Docker/Compose polish, Setup Mode smoke test, E2E tests & docs | `.env.example`, `docker-compose.yml`, `scripts/smoke-test.sh`, `README.md`, `tests/test_integration.py` | Phase 4 | Small–Medium | **Complete** |

---

## Phase 1: Config Store, Env Precedence & Password Hashing

**Goal:** Build the persistence, merging, validation, and password-hashing foundation with zero UI or route dependencies.

### Deliverables
- [x] **`app/config.py`**
  - Add optional fields: `config_path: str = ""`, `setup_token: str = ""`, `dashboard_password_hash: str = ""`.
  - Keep direct `Settings()` strict (all existing tests pass unchanged).
  - Support Pydantic validation context `{"allow_unconfigured": True}` in `_validate_providers`: permits zero providers configured (`is_configured == False`) while still rejecting partial Bitbucket config, `GITHUB_ENABLED=true` without `GITHUB_TOKEN`, and `GITHUB_TOKEN` without `GITHUB_ENABLED=true`.
  - Add properties: `is_configured`, `is_loopback_only`, and update `auth_enabled` to check `bool(self.dashboard_password or self.dashboard_password_hash)`.
- [x] **`app/config_store.py` *(new)***
  - Define field sets: `UI_CONFIG_FIELDS`, `SECRET_CONFIG_FIELDS`, `INFRA_ONLY_FIELDS`.
  - Implement `ConfigStore` with default path resolution (`CONFIG_PATH` or `Path(database_path).parent / "config.json"`, `None` for `:memory:` when `CONFIG_PATH` is unset).
  - Implement `load()` (schema version `1`, returns `{}` when missing, raises `ConfigStoreError` on corrupt JSON or unsupported schema version).
  - Implement atomic `save()` (strips infra/unknown/plaintext-password keys, writes sibling temp file via `os.open(..., 0o600)`, `fsync`, `os.replace`).
  - Implement `EnvConfigSnapshot`, `read_env_overrides()`, and `resolve_merged_settings()` enforcing **Process Env > `.env` > `config.json` > Defaults** and tracking `env_locked_fields`.
- [x] **`app/security.py`**
  - Implement `hash_dashboard_password()` and `verify_dashboard_password()` using stdlib `hashlib.scrypt` (`n=16384, r=8, p=1, dklen=32`, format `scrypt$16384$8$1$<b64salt>$<b64digest>`).
  - Add a bounded in-memory verified-credential cache keyed by `(stored_hash, hmac_sha256(ephemeral_key, password_bytes))` (max 16 entries, cleared on reload) so 10s HTMX polls don't re-run `scrypt` repeatedly while storing zero plaintext passwords.
  - Update `verify_basic_credentials()` to support env plaintext `dashboard_password` (priority) and `dashboard_password_hash`.
  - Add `require_configured(request: Request)` dependency (`503` when unconfigured) and `SetupTokenThrottle` (`429` after repeated failed setup-token attempts).
- [x] **Tests (`tests/test_config_store.py` *(new)* & `tests/test_security.py`)**
  - Atomic write & `0o600` permissions, corrupt file fail-fast, `:memory:` isolation.
  - Precedence matrix (Process Env > `.env` > `config.json` > Defaults), blank `VAR=` non-locking behavior, `env_locked_fields`.
  - `allow_unconfigured=True` edge cases (zero providers vs partial/invalid providers).
  - `scrypt` hashing/verification, env password overriding stored hash, `SetupTokenThrottle`.

### Implementation Notes
- **Validation context:** `BaseSettings.__init__` re-reads the environment/`.env` and re-validates *without* a context, so `Settings.model_validate(..., context=...)` cannot honor `allow_unconfigured`. `app/config.py` therefore exposes `validate_merged_settings(values, *, allow_unconfigured)`, which validates through a private `Settings` subclass that restores `BaseModel.__init__`: exactly the merged values are validated (no env/`.env` re-read) and the context reaches `_validate_providers`. Direct `Settings()` is unchanged and strict.
- **Blank values fall through every layer:** a blank process variable (`VAR=`) no longer hides a non-blank `.env` value (previously pydantic-settings let the blank process value win). Each field resolves to the first non-blank of process env → `.env` → `config.json` → default.
- **Password fields lock together:** setting either `DASHBOARD_PASSWORD` or `DASHBOARD_PASSWORD_HASH` in the environment locks both, and an env plaintext password drops the stored hash from the merged settings. They also resolve as one unit across layers: if the process env sets either, `.env` password values are ignored.
- **`DASHBOARD_PASSWORD_HASH`** is format- and bounds-checked at startup (`parse_password_hash`: `scrypt` only, ASCII-digit power-of-two `n`, OpenSSL memory `128·r·(n+p+2)` and work `128·n·r·p` each ≤ 64 MiB, 8–64-byte salt and digest), so a corrupt or tampered hash fails fast instead of failing every login or exhausting memory. `verify_dashboard_password()` also treats any OpenSSL `ValueError` as a failed login, never a `500`.
- **Hash verification off the event loop:** `require_dashboard_auth` runs hash-based checks in the threadpool; successful checks are cached (16 entries, HMAC-keyed), failures are not. At most 4 scrypt derivations (~16 MiB each) run concurrently.
- **`SetupTokenThrottle`** is a per-client sliding window (default 5 failures / 5 min, `Retry-After` on `429`), bounded to `max_failures` timestamps per client and 1024 tracked clients. Behind a reverse proxy all clients share the proxy's address. `setup_token_matches()` provides the constant-time comparison.
- **`python-dotenv`** is now a direct dependency (already pulled in by `pydantic-settings`), used by `read_env_overrides()` to read `.env`.

### Exit Criteria
- [x] `ruff check app tests scripts` passes.
- [x] `pytest` passes (all existing tests + new Phase 1 unit tests).

---

## Phase 2: Live Runtime Manager, Setup Mode Boot & Route Gating

**Goal:** Refactor app lifecycle into a hot-reloadable runtime controller so PipeBoard boots cleanly into Setup Mode when unconfigured and transitions live to Running Mode without restarting.

### Deliverables
- [x] **`app/runtime.py` *(new)***
  - Implement `PipeBoardRuntime` owning `db`, `config_store`, `env_snapshot`, `settings`, `providers`, `bitbucket_client`, `poller`, `setup_token`, `setup_throttle`, `_reload_lock`, and optional test transports.
  - `start()`: connects DB; starts providers + poller if `settings.is_configured`; otherwise enters Setup Mode (`providers={}`, `poller=None`), generates `setup_token` if `not settings.is_loopback_only or settings.setup_token`, and logs a clear startup banner.
  - `apply_ui_config(updates, *, from_setup)`: serialized by `_reload_lock`; rejects concurrent second setup with `SetupAlreadyCompletedError` (`409`); strips `env_locked_fields` and `INFRA_ONLY_FIELDS`; preserves existing secrets unless cleared; hashes new `dashboard_password`; validates strict `Settings`; writes `config.json` atomically before mutating live state; tears down old poller/providers; clears stale `last_sync_error` / `rate_limit_*` DB state; clears `setup_token` and auth cache; swaps `app.state.*` and starts new poller.
  - `shutdown()`: cleanly stops poller, closes providers, closes DB.
- [x] **`app/main.py`**
  - When `settings is None`, boot via `read_env_overrides` + `ConfigStore` + `resolve_merged_settings(..., allow_unconfigured=True)`.
  - Wire `lifespan` through `PipeBoardRuntime` and expose `app.state.runtime`.
  - Update `GET /health` to read `request.app.state.settings` dynamically and include `"mode": "running" if settings.is_configured else "setup"`.
- [x] **`app/routes/ui.py` & `app/routes/api.py`**
  - `GET /`: redirect `303 -> /setup` when `not settings.is_configured`.
  - Attach `Depends(require_configured)` to `/partials/*`, `/api/sync`, `/api/repos/*`, and `/api/webhooks/*` so Setup Mode never dereferences `poller is None`.
- [x] **Tests (`tests/test_runtime.py` *(new)*)**
  - Boot in Setup Mode with zero env vars → `/health` returns `200` (`mode: "setup"`, `providers: []`), `/` redirects `303 -> /setup`, `/partials/pipelines`, `/api/sync`, `/api/webhooks/*` return `503`.
  - Loopback-only Setup Mode generates no setup token; non-loopback `ALLOWED_HOSTS`, `PUBLIC_ORIGIN`, or explicit `SETUP_TOKEN` sets `setup_token`.
  - `apply_ui_config()` transitions Setup → Running live, updates `/health` (`mode: "running"`), clears `setup_token`, persists `config.json`, rejects second `from_setup=True` with `SetupAlreadyCompletedError`.
  - Subsequent `apply_ui_config(from_setup=False)` swaps providers/poller cleanly, respects `env_locked_fields`, preserves blank secrets, and restarts cleanly on a fresh `create_app()` instance.

### Implementation Notes
- **`clear` parameter & update rules (PR #11):** `apply_ui_config(updates, *, from_setup, clear=())` accepts `clear: Collection[str]` for removing saved fields from `config.json`. Absent/`None` keeps the saved value; blank non-secrets fall back to defaults; blank secrets keep saved values; a non-blank value in `updates` wins over `clear`; clearing `dashboard_password` removes `dashboard_password_hash`.
- **Phase 4 introspection helpers:** `PipeBoardRuntime` exposes read-only `is_configured`, `requires_setup_token`, `env_locked_fields`, and `stored_config`. An env-supplied `SETUP_TOKEN` is never logged; a generated bootstrap token is logged once.
- **Explicit `create_app(settings=...)`:** Treated as the environment layer (`snapshot_from_settings`) with persistence disabled (`ConfigStore(None)`), so existing test suites run unchanged without touching `config.json`.
- **Per-provider backoff & reload commit safety (PR #11, #13, #14):** `apply_ui_config` runs the post-validation save + swap in a shielded `_commit()` task (`stop old poller → clear stale state → publish → close old providers → start new poller`). `rate_limit_until:<provider>` is cleared only when that provider was added, removed, or changed identity fields. In-flight `POST /api/sync` calls are cancelled cleanly by `stop()` with `SyncInterruptedError` (HTMX `info` toast / JSON `503` + `Retry-After: 5`), and retired pollers drop late sync-state writes (PB-044).
- **`LOG_LEVEL` validation (PR #13 / PB-045):** `app/config.py` exports `LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")`, trims and normalizes `LOG_LEVEL` (accepting `WARN`/`FATAL` aliases), and rejects `NOTSET` and non-level names so `/settings` surfaces a `422` instead of falling back silently.
- **`GET /` auth ordering:** Router-level `require_dashboard_auth` runs before the Setup Mode redirect, so when an env `DASHBOARD_PASSWORD` is set in Setup Mode, `GET /` returns `401` before redirecting `303 -> /setup`.

### Exit Criteria
- [x] `ruff check app tests scripts` passes.
- [x] `pytest` passes (all existing tests + Phase 2 runtime tests).

---

## Phase 3: Provider Connection Verification (`Test Connection`)

**Goal:** Provide lightweight, read-only upstream connectivity checks for Bitbucket Cloud and GitHub Actions with actionable error messages and zero secret leakage.

*(Can be implemented in parallel with Phase 2 once Phase 1 is merged.)*

### Deliverables
- [x] **`app/providers/connection_test.py` *(new)***
  - Define `ConnectionTestResult(ok: bool, provider: ProviderType, message: str, details: str | None = None)`.
  - Implement `test_bitbucket_connection(settings: Settings, *, transport=None) -> ConnectionTestResult`:
    - Temporary `BitbucketClient(..., max_retries=0, transport=transport)` with 10s timeout, always closed in `finally`.
    - Probes `GET /repositories/{workspace}?pagelen=1`.
    - Actionable messages for `200` (with/without repos), `401` (Basic `email:token` vs Bearer Premium hint), `403` (missing `read:repository:bitbucket` / `read:pipeline:bitbucket`), `404` (workspace slug), `429` (rate limited), and network/TLS errors.
  - Implement `test_github_connection(settings: Settings, *, transport=None) -> ConnectionTestResult`:
    - Temporary `GitHubProvider(..., max_retries=0, transport=transport)` with 10s timeout, always closed in `finally`.
    - Probes owner repos (`/orgs/{owner}/repos?per_page=1` or `/users/{owner}/repos?per_page=1`, honoring `github_owner_type` auto/org/user) when `github_owner` is set, or `GET /user/repos?per_page=1&affiliation=owner,collaborator,organization_member` when empty.
    - Actionable messages for `200`, `401` (invalid/expired PAT), `403` (SSO approval / missing Metadata permission / rate limit), `404` (unknown owner or wrong `GITHUB_OWNER_TYPE`), and network/TLS errors.
  - Never echo tokens or raw upstream response bodies in returned messages.
- [x] **Tests (`tests/test_connection_test.py` *(new)*)**
  - `httpx.MockTransport` coverage for Bitbucket (`200` with repos, `200` empty, `401`, `403`, `404`, `429`, connect/timeout error).
  - `httpx.MockTransport` coverage for GitHub (unscoped `/user/repos`, org owner, user owner, `auto` owner resolution, `401`, `403`, `404`, rate limit, connect/timeout error).
  - Assert token strings never appear in `ConnectionTestResult.message` or `details`.

### Implementation Notes
- **Non-raising contract & timeout enforcement (PR #12):** `ConnectionTestResult` is a frozen dataclass. Both probes construct their temporary client inside `try:` with `httpx.Timeout(10.0)` plus an outer `asyncio.timeout(10.0)` (bounding two-step `github_owner_type="auto"` lookups as well), always close clients in `finally:`, and convert `UnicodeEncodeError` (e.g. pasted zero-width spaces), `httpx.InvalidURL`, and any unexpected `Exception` into safe static failure results without echoing secrets, headers, response bodies, or exception text.
- **Explicit rate-limit headers & scope clarity:** A lightweight `httpx` response hook ensures numeric retry hints are shown only when upstream actually returned `Retry-After` or `X-RateLimit-Reset` (never the client's 60s fallback). Success `details` explicitly state that Bitbucket pipeline (`read:pipeline:bitbucket`) and GitHub Actions read permissions (plus org SAML SSO access for private repos) aren't checked by the lightweight probe and will be reported by the first sync if missing.
- **Pytest collection guard:** `test_bitbucket_connection.__test__ = False` and `test_github_connection.__test__ = False` are set so Phase 4/5 test modules can import them directly without pytest collecting them as tests.

### Exit Criteria
- [x] `ruff check app tests scripts` passes.
- [x] `pytest` passes (all existing tests + Phase 3 connection test suite).

---

## Phase 4: Setup Wizard (`/setup`), Settings Page (`/settings`) & Form UI

**Goal:** Deliver the complete browser Setup Wizard, post-setup Settings page, HTMX Test Connection flow, secret masking, and access controls.

### Deliverables
- [x] **`app/routes/config_routes.py` *(new)* & register in `app/main.py`**
  - **Setup routes** (active only while unconfigured; `GET /setup` → `303 /`, `POST /api/setup*` → `404` once configured):
    - `GET /setup`
    - `POST /api/setup/test` (`require_same_origin`, setup-token check + throttle when required)
    - `POST /api/setup` (`require_same_origin`, setup-token check + throttle when required; `HX-Redirect: /` on success, `422` HTML error partial on validation failure, `409` if already configured)
  - **Settings routes** (active only while configured; `GET /settings` → `303 /setup`, `POST /api/settings*` → `503` while unconfigured):
    - `GET /settings` (`require_dashboard_auth`)
    - `POST /api/settings/test` (`require_dashboard_auth`, `require_same_origin`, `require_writable`; merges blank secret inputs with saved secrets)
    - `POST /api/settings` (`require_dashboard_auth`, `require_same_origin`, `require_writable`; preserves blank secrets unless cleared, applies live reload)
- [x] **Templates**
  - `app/templates/setup.html` *(new)* — centered first-run onboarding page with PipeBoard branding and 3-step guidance.
  - `app/templates/settings.html` *(new)* — post-setup Settings page with Back-to-Dashboard header, Read-Only banner (when active), and read-only **Runtime Environment** card (`DATABASE_PATH`, `CONFIG_PATH`, `ALLOWED_HOSTS`, `PUBLIC_ORIGIN`).
  - `app/templates/partials/config_form.html` *(new)* — shared accessible form (`<fieldset>`/`<legend>`, `<label for>`, `aria-describedby`, `aria-live="polite"`):
    - Conditional Setup Token section when required.
    - Toggleable Bitbucket Cloud & GitHub Actions cards with defaults (`basic` for Bitbucket in UI), masked `"Saved"` indicators + Clear checkboxes, collapsible advanced API base URLs, and inline **Test Connection** HTMX buttons.
    - Security card (`DASHBOARD_USERNAME`, `DASHBOARD_PASSWORD` with Basic Auth reload note & non-loopback warning, `READ_ONLY_MODE` with lock warning, collapsible webhook secrets).
    - Polling & Filtering card (`POLL_INTERVAL_ACTIVE`, `POLL_INTERVAL_IDLE`, `REPO_FILTER_REGEX`, `LOG_LEVEL`).
    - `"Managed by env"` badges + `disabled` inputs for `env_locked_fields`.
  - `app/templates/partials/config_test_result.html` *(new)* — emerald/rose connection-test status partial.
  - `app/templates/partials/config_form_error.html` *(new)* — escaped validation/auth error list partial.
  - `app/templates/index.html` — add **Settings** link button (`/settings`) next to **Sync Now** in the dashboard header.
- [x] **`app/static/pipeboard.js`**
  - Allow `4xx` HTML error fragments to swap into `config-form-error`, `bitbucket-test-result`, and `github-test-result` in `htmx:beforeSwap`.
  - Add `PipeBoard.toggleProviderSection()` and `PipeBoard.toggleSecretVisibility()` helpers.
- [x] **Tests (`tests/test_setup_and_settings.py` *(new)*)**
  - Full Setup flow (loopback without token, remote with token, wrong/missing token `401`/`403`, brute-force `429`, CSRF `403`, Test Connection pass/fail, Save & Start → `/setup` locked).
  - Full Settings flow (Basic Auth enforced when password set, CSRF enforced, `READ_ONLY_MODE=true` returns `403` on POST while GET stays readable, secrets never echoed in HTML, blank secrets preserved on update, optional secrets clearable, `env_locked_fields` tampering ignored, live provider add/switch updates dashboard).
  - Concurrent `POST /api/setup` race test (`409` for loser).

### Implementation Notes
- **Response shapes:** HTMX requests get HTML fragments: `partials/config_form_error.html` with the error status (`401`/`403`/`409`/`422`/`429`/`500`), and `partials/config_test_result.html` with `200` for every completed probe (pass or fail). Plain form posts and API clients get `303` redirects on success (`/` after setup, `/settings` after a save) and JSON `{"detail": ...}` errors; `POST /api/*/test` returns JSON `{ok, provider, message, details}`. A successful HTMX Settings save re-renders the whole form (`HX-Retarget: #config-form`, `HX-Reswap: outerHTML`) so saved indicators, toggles and read-only state stay current, plus a success toast.
- **Setup routes honor an env dashboard password:** all six routes depend on `require_dashboard_auth` (a no-op when no password is configured), so `DASHBOARD_PASSWORD` set in the environment also protects `/setup`. `READ_ONLY_MODE` never blocks setup, otherwise it could not be completed.
- **Setup token:** checked after the throttle (`429` with `Retry-After`, even for the right token), missing → `401` (no `WWW-Authenticate`, so no browser prompt), wrong → `403` and a recorded failure. Test Connection needs the token too, since it makes outbound requests.
- **Setup Mode is re-checked after the body is read (PR #15 review):** `_require_setup_mode` runs before a possibly slow body arrives. If setup completed meanwhile (clearing the setup token), `POST /api/setup/test` returns `404` and `POST /api/setup` returns `409` instead of skipping the token check. Setup-mode connection tests also never merge saved config.json values (`preview_ui_config(..., use_saved=False)`).
- **Provider toggles:** `bitbucket_enabled` is a UI-only checkbox. Unchecking a provider drops its submitted fields and clears its credentials (`bitbucket_workspace` + `bitbucket_token`, or `github_token`), so a disabled provider keeps no token in config.json. An env value for either Bitbucket credential forces the toggle on; an env `GITHUB_ENABLED` decides GitHub. Clear checkboxes exist for the optional secrets (`dashboard_password`, `webhook_secret`, `github_webhook_secret`); provider tokens are removed by disabling the provider.
- **Saved tokens stay with their API base (added in Phase 4):** if `*_API_BASE` changes, the provider token must be typed in the same submission (or, when the token comes from the environment, the base must change there too); otherwise both Test Connection and Save return `422` before any request is made. Without this, anyone able to reach Settings could point the API base at their own server and have PipeBoard send it the saved token. The check lives in `PipeBoardRuntime.check_token_destinations()` and `apply_ui_config()` runs it under the reload lock (raising `TokenDestinationError`), so two concurrent saves (e.g. a stale tab) cannot get a token past it (PR #15 review).
- **Test Connection requires the provider's credentials** (Bitbucket workspace + token, or the GitHub token) and returns `422` when any is blank, including both Bitbucket fields at once.
- **Bitbucket auth type defaults to `basic`** whenever Bitbucket is being added (in Setup or later in Settings) and no auth type was saved or set in the environment.
- **Read-only banner** sits inside `#config-form`, so it appears as soon as a Settings save turns `READ_ONLY_MODE` on. Provider toggles use `autocomplete="off"` and are re-synced with their sections on `pageshow` (browser form restoration). Show/Hide buttons keep `aria-label` in step with their visible text.
- **Test Connection validates only the tested provider's fields** (plus `ALLOW_INSECURE_API_BASE`), merged through `PipeBoardRuntime.preview_ui_config()` (blank secrets resolve to the saved value; the password is never hashed). It runs through `PipeBoardRuntime.test_connection()`, which uses the runtime's injected test transports.
- **`require_writable`**'s `403` message now covers settings as well as pipeline triggers.
- **Follow-up:** `PB-046` (`*_API_BASE` hostnames not checked for invalid characters; predates this phase) and Phase 4 browser-check UI nits `PB-047` / `PB-048` are tracked in `docs/known-issues.md` and scheduled for Phase 5 below.

### Exit Criteria
- [x] `ruff check app tests scripts` passes.
- [x] `pytest` passes (all existing tests + Phase 4 UI/route/security tests).

---

## Phase 5: Docker/Compose Polish, Dual-Mode Smoke Tests & Documentation

**Goal:** Polish container UX, verify real Docker builds in both env-configured and zero-env Setup Mode, add end-to-end restart tests, and update docs for `v1.0.0`.

### Deliverables
- [x] **`.env.example`**
  - Comment out `# DATABASE_PATH=./data/pipeboard.db` with a clear local-dev note so `docker run --env-file .env` never overrides the container's `/data/pipeboard.db` path.
  - Document optional `CONFIG_PATH` and `SETUP_TOKEN`.
- [x] **`docker-compose.yml`**
  - Make `.env` optional (`env_file: [{ path: .env, required: false }]`) so `docker compose up -d --build` boots straight into Setup Mode on a fresh clone while continuing to load `.env` when present.
  - *(Added in Phase 5, `PB-049`)* Publish on `${PIPEBOARD_BIND:-127.0.0.1}:8000:8000`.
- [x] **`scripts/smoke-test.sh`**
  - Keep the existing env-configured container smoke check intact.
  - Add a zero-env **Setup Mode** smoke check: wait for `/health` (`status == "ok"`, `mode == "setup"`, `providers == []`), verify `GET /` redirects `303 -> /setup`, and verify `GET /setup` + `/static/app.css` + `/static/vendor/htmx.min.js` all return `200`.
- [x] **`tests/test_integration.py`**
  - Add an end-to-end plug-and-play lifecycle test: boot unconfigured app → complete `/setup` with `MockTransport` + password → verify initial sync populates dashboard behind Basic Auth → shut down and boot a second app against the same `/data` directory → verify immediate Running Mode + Basic Auth + `/settings` update.
- [x] **Open follow-ups (`docs/known-issues.md`: `PB-046`, `PB-047`, `PB-048`)**
  - `PB-046` (`app/config.py`): validate `*_API_BASE` hostnames as DNS names (IDNA-encodable `[A-Za-z0-9-]` labels) or IP literals, rejecting invalid characters with a message naming the setting.
  - `PB-047` (`app/templates/partials/config_form.html`, `app/templates/base.html`, `app/static/input.css`): collapse idle `.htmx-indicator` spinners inside config Test Connection and Submit buttons so they don't reserve extra left padding (keep `base.html` and `input.css` in sync for dev and Docker builds).
  - `PB-048` (`app/templates/partials/config_form.html`, `app/static/pipeboard.js`): clear stale `#config-form-error` alerts when the user edits form inputs or toggles a provider section.
  - Refresh the `Current status` table in `docs/known-issues.md` (commit/branch, test count, and closed status for `PB-046`–`PB-048`) as `feat/plug-and-play` lands on `main`.
- [x] **`README.md`**
  - Lead **Quick Start** with the 1-command plug-and-play `docker run` flow (`-v pipeboard_data:/data`, open `http://localhost:8000`, configure in browser).
  - Keep the headless `.env` / environment-variable workflow documented immediately below, explaining precedence (**Env > `.env` > `/data/config.json`**).
  - Document `/data/config.json`, remote Setup Mode bootstrap token (`docker logs` / `SETUP_TOKEN`), `scrypt` password storage, and `/settings` (including `READ_ONLY_MODE` behavior).

### Implementation Notes
- **`.env.example` pins almost nothing:** every non-empty `.env` value is "Managed by env" and read-only in `/settings`, so a copied example used to lock ~14 fields (including `GITHUB_ENABLED=false`, which kept GitHub from being enabled in the UI, and `READ_ONLY_MODE=false`). Defaults are now listed commented out. Only `BITBUCKET_AUTH_TYPE=basic` stays set, because the code default (`bearer`) would break the recommended Atlassian API token. `GITHUB_ENABLED=` is blank. `test_env_example_loads_cleanly_for_unconfigured_github_only_and_hybrid` asserts that an unedited copy locks only `bitbucket_auth_type`, boots unconfigured, and keeps `/data/pipeboard.db`.
- **Loopback port binding (`PB-049`):** token-free Setup Mode trusts the `Host` header, so a LAN client could finish setup on a port published on all interfaces. This can't be fixed in code, because Docker's port publishing hides the client address. Instead, Compose binds `127.0.0.1` by default (`PIPEBOARD_BIND` overrides it), every README `docker run` example uses `-p 127.0.0.1:8000:8000` with an explanation, and the Setup Mode log banner says the same.
- **Smoke test covers more than the plan asked:** besides the env-configured and zero-env Setup Mode checks, `scripts/smoke-test.sh` completes setup through `POST /api/setup` (GitHub at an unreachable `https://127.0.0.1:1`, plus a password). It then checks `/data/config.json` (`0600`, `scrypt$` hash, no plaintext password), restarts the container (Running Mode, `401` without and `200` with Basic Auth, `/setup` → `/`, `/settings` shows the token as **Saved** without echoing it), and boots a remote (`ALLOWED_HOSTS`) Setup Mode container. There it reads the token from `docker logs` and expects `401` without it, `403` with a wrong one and `200` with the right one.
- **Lifecycle test uses the real poller:** `test_plug_and_play_lifecycle_setup_restart_and_settings` boots with `start_poller=True` and waits for the dashboard rows, so it proves that setup and a Settings save start syncing by themselves without `/api/sync`.
- **`PB-046`:** a hostname must be an IP literal or an IDNA-encodable DNS name (`[a-z0-9-]` labels, no leading or trailing hyphen, ≤ 253 characters, optional root dot). Underscores are rejected.
- **`PB-047`:** `.htmx-indicator` is `display: none` until `.htmx-request`. This is a global change, so the trigger modal's Run button loses the same idle gap.
- **`PB-048`:** `pipeboard.js` clears `#config-form-error` on `input`, `change` and `htmx:beforeRequest` from inside `#config-form`, but not on the form's own submit.
- **README version:** the Quick Start examples use `1.0.0` (the plug-and-play release), so they're only valid once `v1.0.0` is tagged.

### Decisions (PR #16, resolved 2026-11-30)
All five were accepted as implemented. Decision 3 carries a release condition.

1. **Compose binds `127.0.0.1` by default (`PB-049`): accepted.** `PB-049` was reproduced: on a port published on all interfaces, a LAN client completed setup with a forged `Host: localhost`. Existing Compose users who open PipeBoard from other machines must set `PIPEBOARD_BIND=0.0.0.0` in `.env`, where LAN access already needed `ALLOWED_HOSTS`. The README upgrade notes and `.env.example` document it. Keeping `0.0.0.0` would leave every fresh `docker compose up` exposed until setup is done. Optional `env_file` also needs Docker Compose 2.24 or later.
2. **`.env.example` lists defaults commented out: accepted.** Every non-empty `.env` value locks its field in `/settings`, and the old example locked about 14, including `GITHUB_ENABLED=false`. Only `BITBUCKET_AUTH_TYPE=basic` stays set, because the code default (`bearer`) breaks the recommended Atlassian API token. A test pins that an unedited copy locks only that field.
3. **README examples use `1.0.0`: accepted, on condition.** The release must follow soon after `feat/plug-and-play` lands on `main`: bump `pyproject.toml` and `app/__init__.py` to `1.0.0` and tag `v1.0.0`. Until then, the Quick Start `docker run` and the `.env.example` download fail, and `/health` reports `0.1.0`. If the release may be delayed, keep `0.1.0` on `main` and switch to `1.0.0` in the release commit.
4. **`PB-049` stays "Won't fix in code (mitigated)": accepted.** Docker Desktop shows local and LAN clients from the same address (`192.168.65.1`), so no code check can tell them apart there. Always requiring a token would undo design decision 5. A Linux-only partial fix is recorded as an option in `docs/known-issues.md`; reopen `PB-049` if it is taken up.
5. **`PB-046` rejects underscores in API base hostnames: accepted.** Underscores aren't valid in DNS hostnames. The only cost is development-only `http://` mock servers with Compose service names like `mock_server`, which can use `mock-server` or an IP address.

### Exit Criteria
- [x] `ruff check app tests scripts` passes.
- [x] `pytest` passes (547 tests).
- [x] `docker build -t pipeboard:dev . && scripts/smoke-test.sh pipeboard:dev` passes the env-configured, Setup Mode (with setup, restart and persistence) and remote setup-token checks (verified on arm64; CI runs amd64 and QEMU arm64).
- [x] Manual walkthrough verified on a live Docker container (completed 2026-11-30). On Compose with no `.env`:
  - [x] Boots into Setup Mode published on `127.0.0.1:8000` only.
  - [x] Compiled Tailwind v4 `app.css` renders on `/setup` (headless Chrome screenshot).
  - [x] `PB-047`: the idle spinner computes to `display: none`, and the buttons have no left gap.
  - [x] `PB-048`: in headless Chrome over CDP, a form error clears on a provider toggle, on typing, and on Test Connection.
  - [x] Setup, Test Connection, restart persistence and the remote setup token are covered by the smoke test, through the API.

  Checked by hand in a browser, all passing:
  - [x] `/settings` rendering and a save on the live container.
  - [x] Provider toggle reload and Back-navigation `pageshow` sync.
  - [x] The browser's Basic Auth password prompt.
  - [x] Walking through the setup wizard UI itself.

  Non-blocking observations from the walkthrough are logged in `docs/known-issues.md` as `PB-050` (missing favicon, `404` on first load; fixed in #16 with `app/static/favicon.svg`) and `PB-051` (Chrome's verbose autofill hint about several password inputs in one form; won't fix).
