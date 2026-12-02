"""Unit tests for the async Bitbucket Cloud REST API v2.0 client."""

from __future__ import annotations

import json

import httpx
import pytest

from app import __version__
from app.bitbucket_client import (
    BitbucketAPIError,
    BitbucketClient,
    BitbucketRateLimitError,
    normalize_bitbucket_status,
)
from app.models import PipelineStatus, TriggerVariableInput
from tests.conftest import make_settings


@pytest.mark.asyncio
async def test_list_repositories_pagination_and_regex_filter():
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        assert request.headers["Authorization"] == "Bearer secret-token"
        if "page=2" in str(request.url):
            return httpx.Response(
                200,
                json={
                    "values": [
                        {
                            "slug": "svc-billing",
                            "uuid": "{r3}",
                            "name": "Billing Service",
                            "full_name": "acme-workspace/svc-billing",
                            "mainbranch": {"name": "master"},
                            "links": {
                                "html": {"href": "https://bitbucket.org/acme-workspace/svc-billing"}
                            },
                        }
                    ]
                },
            )
        return httpx.Response(
            200,
            json={
                "values": [
                    {
                        "slug": "svc-auth",
                        "uuid": "{r1}",
                        "name": "Auth Service",
                        "full_name": "acme-workspace/svc-auth",
                        "mainbranch": {"name": "main"},
                        "links": {"html": {"href": "https://bitbucket.org/acme-workspace/svc-auth"}},
                    },
                    {
                        "slug": "legacy-docs",
                        "uuid": "{r2}",
                        "name": "Legacy Docs",
                        "full_name": "acme-workspace/legacy-docs",
                    },
                ],
                "next": "https://api.bitbucket.org/2.0/repositories/acme-workspace?pagelen=100&page=2",
            },
        )

    settings = make_settings(repo_filter_regex=r"^svc-")
    async with BitbucketClient(settings, transport=httpx.MockTransport(handler)) as client:
        repos = await client.list_repositories()

    assert len(calls) == 2
    assert [r.slug for r in repos] == ["svc-auth", "svc-billing"]
    assert repos[1].mainbranch == "master"


@pytest.mark.asyncio
async def test_list_pipelines_and_status_normalization():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/repositories/acme-workspace/svc-auth/pipelines/")
        return httpx.Response(
            200,
            json={
                "values": [
                    {
                        "uuid": "{pipe-1}",
                        "build_number": 42,
                        "state": {"name": "COMPLETED", "result": {"name": "SUCCESSFUL"}},
                        "target": {
                            "ref_type": "branch",
                            "ref_name": "main",
                            "selector": {"type": "custom", "pattern": "deploy-staging"},
                            "commit": {
                                "hash": "abc1234567890",
                                "message": "Fix auth bug\nMore details",
                            },
                        },
                        "creator": {"display_name": "Jane Doe"},
                        "created_on": "2026-11-28T09:00:00Z",
                        "completed_on": "2026-11-28T09:02:15Z",
                        "duration_in_seconds": 135,
                    }
                ]
            },
        )

    async with BitbucketClient(make_settings(), transport=httpx.MockTransport(handler)) as client:
        runs = await client.list_pipelines("svc-auth")

    assert len(runs) == 1
    run = runs[0]
    assert run.uuid == "{pipe-1}"
    assert run.build_number == 42
    assert run.status == PipelineStatus.SUCCESSFUL
    assert run.is_custom is True
    assert run.selector_pattern == "deploy-staging"
    assert run.short_commit == "abc1234"
    assert run.commit_subject == "Fix auth bug"
    assert run.creator_name == "Jane Doe"
    assert run.duration_seconds == 135


@pytest.mark.asyncio
async def test_get_pipelines_yaml_handles_404():
    def handler(request: httpx.Request) -> httpx.Response:
        if "no-pipelines" in request.url.path:
            return httpx.Response(404, json={"error": {"message": "Not found"}})
        return httpx.Response(
            200,
            text="pipelines:\n  default:\n    - step:\n        script: [echo hi]",
        )

    async with BitbucketClient(make_settings(), transport=httpx.MockTransport(handler)) as client:
        assert await client.get_pipelines_yaml("no-pipelines", "main") is None
        content = await client.get_pipelines_yaml("has-pipelines", "main")
        assert content is not None and "pipelines:" in content


@pytest.mark.asyncio
async def test_trigger_custom_pipeline_with_variables():
    captured_body: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal captured_body
        assert request.method == "POST"
        captured_body = json.loads(request.content.decode("utf-8"))
        return httpx.Response(
            201,
            json={
                "uuid": "{new-pipe}",
                "build_number": 99,
                "state": {"name": "PENDING"},
                "target": captured_body["target"],
            },
        )

    async with BitbucketClient(make_settings(), transport=httpx.MockTransport(handler)) as client:
        run = await client.trigger_pipeline(
            "svc-auth",
            branch="main",
            custom_pipeline="deploy-staging",
            variables=[TriggerVariableInput(key="DEPLOY_ENV", value="staging", secured=False)],
        )

    assert captured_body == {
        "target": {
            "ref_type": "branch",
            "type": "pipeline_ref_target",
            "ref_name": "main",
            "selector": {"type": "custom", "pattern": "deploy-staging"},
        },
        "variables": [{"key": "DEPLOY_ENV", "value": "staging", "secured": False}],
    }
    assert run.build_number == 99
    assert run.status == PipelineStatus.PENDING


@pytest.mark.asyncio
async def test_rate_limit_429_retries_then_succeeds():
    attempts = 0
    rate_limit_delays: list[float] = []

    async def on_rl(delay: float) -> None:
        rate_limit_delays.append(delay)

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(429, headers={"Retry-After": "0"})
        return httpx.Response(200, json={"values": [{"name": "main"}, {"name": "develop"}]})

    async with BitbucketClient(
        make_settings(),
        transport=httpx.MockTransport(handler),
        max_retries=2,
        base_backoff=0.01,
        on_rate_limit=on_rl,
    ) as client:
        branches = await client.list_branches("svc-auth")

    assert attempts == 2
    assert branches == ["main", "develop"]
    assert len(rate_limit_delays) == 1


@pytest.mark.asyncio
async def test_rate_limit_429_exhausted_raises():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, headers={"Retry-After": "0"})

    async with BitbucketClient(
        make_settings(),
        transport=httpx.MockTransport(handler),
        max_retries=1,
        base_backoff=0.01,
    ) as client:
        with pytest.raises(BitbucketRateLimitError):
            await client.list_branches("svc-auth")


@pytest.mark.asyncio
async def test_steps_and_ansi_stripped_logs():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/steps/"):
            return httpx.Response(
                200,
                json={
                    "values": [
                        {
                            "uuid": "{step-1}",
                            "name": "Build & Test",
                            "state": {"name": "COMPLETED", "result": {"name": "SUCCESSFUL"}},
                            "duration_in_seconds": 45,
                        }
                    ]
                },
            )
        return httpx.Response(200, text="\x1b[32mPASSED\x1b[0m all tests\n")

    async with BitbucketClient(make_settings(), transport=httpx.MockTransport(handler)) as client:
        steps = await client.list_pipeline_steps("svc-auth", "{pipe-1}")
        assert len(steps) == 1
        assert steps[0].name == "Build & Test"
        assert steps[0].status == PipelineStatus.SUCCESSFUL

        log_text = await client.get_step_log("svc-auth", "{pipe-1}", "{step-1}")
        assert log_text == "PASSED all tests\n"


def test_normalize_bitbucket_status_variants():
    running = normalize_bitbucket_status({"name": "IN_PROGRESS", "stage": {"name": "RUNNING"}})
    paused = normalize_bitbucket_status({"name": "IN_PROGRESS", "stage": {"name": "PAUSED"}})
    failed = normalize_bitbucket_status({"name": "COMPLETED", "result": {"name": "FAILED"}})
    stopped = normalize_bitbucket_status({"name": "COMPLETED", "result": {"name": "STOPPED"}})

    assert running[0] == PipelineStatus.IN_PROGRESS
    assert paused[0] == PipelineStatus.PAUSED
    assert failed[0] == PipelineStatus.FAILED
    assert stopped[0] == PipelineStatus.STOPPED


@pytest.mark.asyncio
async def test_bitbucket_provider_implements_ci_provider_protocol():
    from app.models import ProviderType, Repository
    from app.providers import CIProvider
    from app.providers.bitbucket import BitbucketProvider

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/bitbucket-pipelines.yml"):
            return httpx.Response(
                200,
                text="pipelines:\n  default:\n    - step:\n        script: [echo ok]",
            )
        return httpx.Response(404)

    async with BitbucketProvider(make_settings(), transport=httpx.MockTransport(handler)) as prov:
        assert isinstance(prov, CIProvider)
        assert prov.provider_type == ProviderType.BITBUCKET
        repo = Repository(
            provider=ProviderType.BITBUCKET,
            slug="svc-auth",
            name="Auth Service",
            mainbranch="main",
        )
        assert await prov.probe_has_pipelines(repo) is True
        parsed, err = await prov.get_trigger_metadata(repo, "main")
        assert err is None
        assert parsed.has_default is True


@pytest.mark.asyncio
async def test_bitbucket_post_is_never_retried_on_timeout_or_502():
    from app.bitbucket_client import BitbucketAPIError

    timeout_calls = 0

    def timeout_handler(request: httpx.Request) -> httpx.Response:
        nonlocal timeout_calls
        timeout_calls += 1
        raise httpx.ReadTimeout("timed out", request=request)

    async with BitbucketClient(
        make_settings(),
        transport=httpx.MockTransport(timeout_handler),
        max_retries=3,
        base_backoff=0.01,
    ) as client:
        with pytest.raises(BitbucketAPIError, match="Network error"):
            await client.trigger_pipeline("svc-auth", branch="main")

    assert timeout_calls == 1

    bad_gateway_calls = 0

    def bad_gateway_handler(request: httpx.Request) -> httpx.Response:
        nonlocal bad_gateway_calls
        bad_gateway_calls += 1
        return httpx.Response(502, text="Bad Gateway")

    async with BitbucketClient(
        make_settings(),
        transport=httpx.MockTransport(bad_gateway_handler),
        max_retries=3,
        base_backoff=0.01,
    ) as client:
        with pytest.raises(BitbucketAPIError) as exc_info:
            await client.trigger_pipeline("svc-auth", branch="main")
        assert exc_info.value.status_code == 502

    assert bad_gateway_calls == 1


@pytest.mark.asyncio
async def test_rate_limit_429_preserves_full_retry_after_fails_fast_and_uses_60s_fallback():
    recorded_delays: list[float] = []
    attempts = 0

    async def on_rl(delay: float) -> None:
        recorded_delays.append(delay)

    def long_retry_after_handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(429, headers={"Retry-After": "600"})

    async with BitbucketClient(
        make_settings(),
        transport=httpx.MockTransport(long_retry_after_handler),
        max_retries=3,
        base_backoff=0.01,
        on_rate_limit=on_rl,
    ) as client:
        with pytest.raises(BitbucketRateLimitError) as exc_info:
            await client.list_branches("svc-auth")
        assert exc_info.value.retry_after == 600.0

    assert attempts == 1
    assert recorded_delays == [600.0]

    fallback_delays: list[float] = []
    fallback_attempts = 0

    async def on_fb_rl(delay: float) -> None:
        fallback_delays.append(delay)

    def no_header_handler(request: httpx.Request) -> httpx.Response:
        nonlocal fallback_attempts
        fallback_attempts += 1
        return httpx.Response(429, json={"error": {"message": "Rate limit exceeded"}})

    async with BitbucketClient(
        make_settings(),
        transport=httpx.MockTransport(no_header_handler),
        max_retries=3,
        base_backoff=0.01,
        on_rate_limit=on_fb_rl,
    ) as client:
        with pytest.raises(BitbucketRateLimitError) as exc_info:
            await client.list_branches("svc-auth")
        assert exc_info.value.retry_after == 60.0

    assert fallback_attempts == 1
    assert fallback_delays == [60.0]


@pytest.mark.asyncio
async def test_bitbucket_pagination_normalizes_origin_and_enforces_base_path():
    """PB-019: Bitbucket pagination normalizes host case/default port and enforces /2.0 prefix."""
    from app.bitbucket_client import BitbucketAPIError

    calls: list[str] = []

    def valid_handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        if "page=2" in str(request.url):
            return httpx.Response(200, json={"values": [{"slug": "svc-b"}]})
        return httpx.Response(
            200,
            json={
                "values": [{"slug": "svc-a"}],
                "next": "https://api.bitbucket.org:443/2.0/repositories/acme-workspace?page=2",
            },
        )

    settings = make_settings(bitbucket_api_base="https://API.Bitbucket.Org/2.0")
    async with BitbucketClient(settings, transport=httpx.MockTransport(valid_handler)) as client:
        repos = await client.list_repositories()
    assert [r.slug for r in repos] == ["svc-a", "svc-b"]
    assert len(calls) == 2

    for bad_next in (
        "http://api.bitbucket.org/2.0/repositories/acme-workspace?page=2",
        "https://api.bitbucket.org/1.0/repositories/acme-workspace?page=2",
        "https://api.bitbucket.org/2.00/repositories/acme-workspace?page=2",
        "https://api.bitbucket.org/2.0/../1.0/repositories/acme-workspace?page=2",
        "https://api.bitbucket.org/2.0/%2e%2e/1.0/repositories/acme-workspace?page=2",
        "https://api.bitbucket.org/2.0/..%2f1.0/repositories/acme-workspace?page=2",
    ):
        def bad_handler(request: httpx.Request, next_url: str = bad_next) -> httpx.Response:
            return httpx.Response(200, json={"values": [], "next": next_url})

        async with BitbucketClient(
            make_settings(), transport=httpx.MockTransport(bad_handler)
        ) as client:
            with pytest.raises(BitbucketAPIError, match="Refusing to follow"):
                await client.list_repositories()


def _not_acceptable(request: httpx.Request) -> httpx.Response | None:
    """406 unless the request accepts application/octet-stream, as Bitbucket does."""
    accept = request.headers.get("accept", "")
    if "application/octet-stream" in accept or "*/*" in accept:
        return None
    return httpx.Response(406, json={"code": 406, "message": "HTTP 406 Not Acceptable"})


_S3_LOG_URL = "https://logs.example.com/log/step-1?X-Amz-Signature=abc"


@pytest.mark.asyncio
async def test_bitbucket_step_log_accepts_octet_stream_from_log_storage():
    """PB-057: the API redirects the log to storage that serves application/octet-stream.
    PB-063: both the API and storage answer 406 to a request that accepts only text/plain
    (the real API's 406 was seen in a v1.0.0 container log)."""
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if (rejected := _not_acceptable(request)) is not None:
            return rejected
        if request.url.host == "api.bitbucket.org":
            return httpx.Response(307, headers={"Location": _S3_LOG_URL})
        return httpx.Response(
            200,
            content="\x1b[32mBuild\x1b[0m done ✓\n".encode(),
            headers={"Content-Type": "application/octet-stream"},
        )

    async with BitbucketClient(make_settings(), transport=httpx.MockTransport(handler)) as client:
        log_text = await client.get_step_log("svc-auth", "{pipe-1}", "{step-1}")

    assert log_text == "Build done ✓\n"  # UTF-8, though the response names no charset
    assert [r.url.host for r in seen] == ["api.bitbucket.org", "logs.example.com"]
    assert all("application/octet-stream" in r.headers["accept"] for r in seen)
    # PB-058: the signed storage URL gets no credentials.
    assert "authorization" in seen[0].headers
    assert "authorization" not in seen[1].headers


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("location", "message"),
    [
        ("http://169.254.169.254/latest/meta-data/", "scheme 'http'"),
        ("http://logs.example.com/log/step-1", "scheme 'http'"),
        ("ftp://logs.example.com/log/step-1", "scheme 'ftp'"),
        ("https://user:pass@logs.example.com/log/step-1", "containing credentials"),
    ],
)
async def test_bitbucket_step_log_refuses_unsafe_redirects(location: str, message: str):
    """PB-058: a downgrade, SSRF or credential-bearing redirect is refused, not followed."""
    storage_calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.bitbucket.org":
            return httpx.Response(307, headers={"Location": location})
        storage_calls.append(str(request.url))
        return httpx.Response(200, content=b"should not be fetched")

    async with BitbucketClient(make_settings(), transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(BitbucketAPIError, match=message):
            await client.get_step_log("svc-auth", "{pipe-1}", "{step-1}")
    assert storage_calls == []


@pytest.mark.asyncio
async def test_bitbucket_step_log_storage_redirects_are_limited():
    """PB-058: storage may redirect a few times over https, but not endlessly."""
    hops: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.bitbucket.org":
            return httpx.Response(307, headers={"Location": "https://logs.example.com/0"})
        hop = int(request.url.path.strip("/"))
        hops.append(hop)
        return httpx.Response(302, headers={"Location": f"/{hop + 1}"})  # relative

    async with BitbucketClient(make_settings(), transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(BitbucketAPIError, match="Too many redirects"):
            await client.get_step_log("svc-auth", "{pipe-1}", "{step-1}")
    assert hops == [0, 1, 2, 3]  # the first storage URL plus 3 redirects


@pytest.mark.asyncio
async def test_bitbucket_step_log_is_streamed_into_a_bounded_tail(
    monkeypatch: pytest.MonkeyPatch,
):
    """PB-059: a large log is streamed in chunks and only its tail is kept."""
    from app import bitbucket_client

    fed: list[int] = []
    real_feed = bitbucket_client.StreamingLogTailBuffer.feed

    def counting_feed(self, chunk: bytes) -> None:
        fed.append(len(chunk))
        real_feed(self, chunk)

    monkeypatch.setattr(bitbucket_client.StreamingLogTailBuffer, "feed", counting_feed)

    class Body(httpx.AsyncByteStream):
        async def __aiter__(self):
            for i in range(80):
                yield (f"line {i} " + "x" * 65_000 + "\n").encode()
            yield b"\x1b[31mTAIL-END\x1b[0m\n"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.bitbucket.org":
            return httpx.Response(307, headers={"Location": _S3_LOG_URL})
        return httpx.Response(200, stream=Body())

    async with BitbucketClient(make_settings(), transport=httpx.MockTransport(handler)) as client:
        log_text = await client.get_step_log("svc-auth", "{pipe-1}", "{step-1}", max_bytes=10_000)

    assert len(fed) > 1 and max(fed) <= 65_536  # chunks, never the whole ~5 MB body
    assert len(log_text.encode()) <= 10_000
    assert log_text.endswith("TAIL-END\n")


@pytest.mark.asyncio
async def test_bitbucket_log_storage_errors_stay_local_to_the_download():
    """PB-062: a storage 429 fails this download only and never pauses the provider.
    Storage error bodies (S3 XML) are not echoed."""
    paused: list[float] = []

    async def on_rate_limit(delay: float) -> None:
        paused.append(delay)

    status = 429

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.bitbucket.org":
            return httpx.Response(307, headers={"Location": _S3_LOG_URL})
        return httpx.Response(
            status,
            headers={"Retry-After": "600"},
            content=b"<Error><Code>SlowDown</Code><Key>secret-path</Key></Error>",
        )

    async with BitbucketClient(
        make_settings(), transport=httpx.MockTransport(handler), on_rate_limit=on_rate_limit
    ) as client:
        with pytest.raises(BitbucketAPIError) as throttled:
            await client.get_step_log("svc-auth", "{pipe-1}", "{step-1}")
        status = 403
        with pytest.raises(BitbucketAPIError) as denied:
            await client.get_step_log("svc-auth", "{pipe-1}", "{step-1}")
        status = 404
        assert await client.get_step_log("svc-auth", "{pipe-1}", "{step-1}") == ""

    assert not isinstance(throttled.value, BitbucketRateLimitError)
    assert throttled.value.status_code == 429 and "throttling" in str(throttled.value)
    assert denied.value.status_code == 403
    assert "secret-path" not in str(denied.value) and "X-Amz" not in str(denied.value)
    assert paused == []


@pytest.mark.asyncio
async def test_bitbucket_step_log_strict_max_bytes_and_bom_osc_stripping():
    """PB-021: Bitbucket step logs strip BOM/OSC and stay strictly <= max_bytes."""
    raw = (
        "\ufeff\x1b]8;;https://example.com\x07link\x1b]8;;\x07 "
        "\x1b[32mok\x1b[0m\n"
    )
    big = "x" * 2000 + "TAIL-END\n"

    def handler(request: httpx.Request) -> httpx.Response:
        if "small" in request.url.path:
            return httpx.Response(200, text=raw)
        return httpx.Response(200, text=big)

    async with BitbucketClient(make_settings(), transport=httpx.MockTransport(handler)) as client:
        small = await client.get_step_log("svc-auth", "{p-1}", "{small}")
        assert small == "link ok\n"

        capped = await client.get_step_log("svc-auth", "{p-1}", "{big}", max_bytes=1000)
        assert len(capped.encode("utf-8")) <= 1000
        assert "1000 B" in capped
        assert capped.endswith("TAIL-END\n")


@pytest.mark.asyncio
async def test_bitbucket_rejects_path_traversal_in_pipeline_and_step_uuids():
    """PB-039: reject '.', '..', '/', and '\\' in Bitbucket pipeline/step identifiers."""
    from app.bitbucket_client import BitbucketAPIError

    def fail_handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"Unexpected upstream request: {request.url}")

    async with BitbucketClient(
        make_settings(), transport=httpx.MockTransport(fail_handler)
    ) as client:
        for bad in ("", ".", "..", "a/b", "a\\b"):
            with pytest.raises(BitbucketAPIError, match="Invalid Bitbucket"):
                await client.list_pipeline_steps("svc-auth", bad)
            with pytest.raises(BitbucketAPIError, match="Invalid Bitbucket"):
                await client.get_step_log("svc-auth", bad, "{step-1}")
            with pytest.raises(BitbucketAPIError, match="Invalid Bitbucket"):
                await client.get_step_log("svc-auth", "{pipe-1}", bad)


@pytest.mark.asyncio
async def test_requests_send_the_package_version_as_user_agent() -> None:
    # PB-054: the User-Agent was hardcoded as PipeBoard/0.1.0.
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers["User-Agent"])
        return httpx.Response(200, json={"values": []})

    async with BitbucketClient(make_settings(), transport=httpx.MockTransport(handler)) as client:
        await client.list_repositories()

    assert seen and set(seen) == {f"PipeBoard/{__version__}"}
