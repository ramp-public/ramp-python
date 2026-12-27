"""Concurrent callers should share authentication, never the resource request."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event, Lock

import httpx
import pytest

from ramp import APIStatusError, AsyncRamp, AuthenticationError, Ramp

TOKEN_PATH = "/developer/v1/token"
CLIENT = {"client_id": "test", "client_secret": "test"}


def token(value: str) -> httpx.Response:
    return httpx.Response(200, json={"access_token": value, "expires_in": 60})


def test_threads_share_refresh_and_can_send_resources_concurrently() -> None:
    workers = 8
    start = Barrier(workers, timeout=5)
    resources = Barrier(workers, timeout=5)
    duplicate = Event()
    lock = Lock()
    posts = 0

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal posts
        if request.url.path == TOKEN_PATH:
            with lock:
                posts += 1
                if posts > 1:
                    duplicate.set()
            # Keep the first response in flight while the other threads enter.
            duplicate.wait(timeout=0.1)
            return token("shared")
        assert request.headers["Authorization"] == "Bearer shared"
        resources.wait()
        return httpx.Response(200, json={"funds": []})

    with httpx.Client(transport=httpx.MockTransport(respond)) as http:
        with Ramp(**CLIENT, http_client=http) as client:

            def call() -> object:
                start.wait()
                return client.agent_tools.agent_cards.list_funds(rationale="test")

            with ThreadPoolExecutor(workers) as pool:
                pending = [pool.submit(call) for _ in range(workers)]
                assert [f.result() for f in pending] == [{"funds": []}] * workers
    assert posts == 1


def test_async_refresh_at_expiry_boundary(monkeypatch: pytest.MonkeyPatch) -> None:
    now = 0
    monkeypatch.setattr("ramp._http.monotonic", lambda: now)
    posts = 0

    async def respond(request: httpx.Request) -> httpx.Response:
        nonlocal posts
        if request.url.path == TOKEN_PATH:
            posts += 1
            await asyncio.sleep(0)
            return token(str(posts))
        return httpx.Response(200, json={"auth": request.headers["Authorization"]})

    async def run() -> None:
        nonlocal now
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
            async with AsyncRamp(**CLIENT, http_client=http) as client:
                call = client.agent_tools.agent_cards.list_funds
                for now, expected in [(0, 1), (29, 1), (30, 2)]:
                    results = await asyncio.gather(
                        *(call(rationale="test") for _ in range(8))
                    )
                    assert posts == expected
                    assert results == [{"auth": f"Bearer {expected}"}] * 8

    asyncio.run(run())


@pytest.mark.parametrize(
    "status,kind", [(401, AuthenticationError), (503, APIStatusError)]
)
def test_concurrent_failure_does_not_poison_next_call(
    status: int, kind: type[Exception]
) -> None:
    posts = 0

    async def respond(request: httpx.Request) -> httpx.Response:
        nonlocal posts
        if request.url.path == TOKEN_PATH:
            posts += 1
            await asyncio.sleep(0)
            if posts == 1:
                return httpx.Response(status, json={"message": "unavailable"})
            return token("recovered")
        assert request.headers["Authorization"] == "Bearer recovered"
        return httpx.Response(200, json={"funds": []})

    async def run() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
            async with AsyncRamp(**CLIENT, http_client=http) as client:
                call = client.agent_tools.agent_cards.list_funds
                errors = await asyncio.gather(
                    *(call(rationale="test") for _ in range(8)), return_exceptions=True
                )
                assert posts == 1
                for error in errors:
                    assert type(error) is kind
                    assert isinstance(error, APIStatusError)
                    assert error.status_code == status
                    assert str(error) == "unavailable"
                assert await call(rationale="again") == {"funds": []}
                assert posts == 2

    asyncio.run(run())


@pytest.mark.parametrize("cancel_owner", [True, False])
def test_cancelling_one_task_leaves_other_callers_running(cancel_owner: bool) -> None:
    async def run() -> None:
        started = asyncio.Event()
        release = asyncio.Event()
        posts = 0

        async def respond(request: httpx.Request) -> httpx.Response:
            nonlocal posts
            if request.url.path == TOKEN_PATH:
                posts += 1
                started.set()
                await release.wait()
                return token("shared")
            return httpx.Response(200, json={"funds": []})

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
            async with AsyncRamp(**CLIENT, http_client=http) as client:
                call = client.agent_tools.agent_cards.list_funds
                owner = asyncio.create_task(call(rationale="first"))
                await started.wait()
                tasks = [
                    owner,
                    asyncio.create_task(call(rationale="second")),
                    asyncio.create_task(call(rationale="third")),
                ]
                await asyncio.sleep(0)
                cancelled = tasks.pop(0 if cancel_owner else 1)
                cancelled.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await cancelled
                release.set()
                assert await asyncio.gather(*tasks) == [{"funds": []}] * 2
                assert posts == (2 if cancel_owner else 1)

    asyncio.run(asyncio.wait_for(run(), timeout=5))


def test_timeout_preserves_request_and_allows_recovery() -> None:
    posts = 0

    async def respond(request: httpx.Request) -> httpx.Response:
        nonlocal posts
        if request.url.path == TOKEN_PATH:
            posts += 1
            await asyncio.sleep(0)
            if posts == 1:
                raise httpx.ReadTimeout("timeout", request=request)
            return token("recovered")
        return httpx.Response(200, json={"funds": []})

    async def run() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
            async with AsyncRamp(**CLIENT, http_client=http) as client:
                call = client.agent_tools.agent_cards.list_funds
                errors = await asyncio.gather(
                    *(call(rationale="test") for _ in range(8)), return_exceptions=True
                )
                assert posts == 1
                assert len({id(error) for error in errors}) == 8
                for error in errors:
                    assert isinstance(error, httpx.ReadTimeout)
                    assert error.request.url.path == TOKEN_PATH
                assert await call(rationale="again") == {"funds": []}
                assert posts == 2

    asyncio.run(run())
