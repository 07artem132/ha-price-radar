import asyncio
from datetime import timedelta

import pytest

from price_radar.app.http import (
    USER_AGENT, BrowserUnavailable, ChallengeNotPassed, HostBlocked, HostPaused, HttpClient, HttpResponse,
    MemoryPauseStore, ReplayTransport,
)

FIRST = "https://one.example/first"
SECOND = "https://one.example/second"
OTHER = "https://two.example/"
OK = HttpResponse(200, b"[]", {})
CHALLENGE = HttpResponse(403, b"<html><head><title>Just a moment...</title>", {"CF-Mitigated": "challenge"})


async def drive(clock, awaitable):
    """Просуває керований годинник, поки запит чекає ліміту в 1 с між запитами до хоста."""
    task = asyncio.ensure_future(awaitable)
    while not task.done():
        await asyncio.sleep(0)
        clock.advance(timedelta(milliseconds=250))
    return await task


async def test_challenge_switches_host_to_browser_for_24_hours(clock):
    plain = ReplayTransport({("GET", FIRST): CHALLENGE, ("GET", OTHER): OK})
    browser = ReplayTransport({("GET", FIRST): OK})
    client = HttpClient(plain, clock, MemoryPauseStore(), browser=browser)

    assert await drive(clock, client.request("GET", FIRST)) == OK
    assert (plain.requests, browser.requests) == ([("GET", FIRST)], [("GET", FIRST)])
    assert browser.request_headers[0]["User-Agent"] == USER_AGENT

    clock.advance(timedelta(hours=23))
    assert await drive(clock, client.request("GET", FIRST)) == OK
    assert await drive(clock, client.request("GET", OTHER)) == OK
    assert len(plain.requests) == 2 and len(browser.requests) == 2

    clock.advance(timedelta(hours=1))
    assert await drive(clock, client.request("GET", FIRST)) == OK
    assert plain.requests.count(("GET", FIRST)) == 2
    assert len(browser.requests) == 3


async def test_challenge_without_browser_pauses_host(clock):
    client = HttpClient(ReplayTransport({("GET", FIRST): CHALLENGE}), clock, MemoryPauseStore())
    with pytest.raises(HostPaused) as paused:
        await drive(clock, client.request("GET", FIRST))
    assert paused.value.until - clock.now() > timedelta(minutes=59)


async def test_challenge_not_passed_in_browser_blocks_and_pauses_host(clock):
    plain = ReplayTransport({("GET", FIRST): CHALLENGE})
    browser = ReplayTransport({("GET", FIRST): ChallengeNotPassed(FIRST)})
    client = HttpClient(plain, clock, MemoryPauseStore(), browser=browser)
    with pytest.raises(HostBlocked) as blocked:
        await drive(clock, client.request("GET", FIRST))
    assert timedelta(minutes=59) < blocked.value.until - clock.now() <= timedelta(hours=1)
    with pytest.raises(HostPaused):
        await drive(clock, client.request("GET", FIRST))
    assert len(browser.requests) == 1


async def test_unavailable_engine_blocks_without_pause(clock):
    plain = ReplayTransport({("GET", FIRST): CHALLENGE})
    browser = ReplayTransport({("GET", FIRST): BrowserUnavailable("sha256_mismatch")})
    client = HttpClient(plain, clock, MemoryPauseStore(), browser=browser)
    for _ in range(2):
        with pytest.raises(HostBlocked) as blocked:
            await drive(clock, client.request("GET", FIRST))
        assert (blocked.value.until, blocked.value.reason) == (None, "sha256_mismatch")
    assert len(browser.requests) == 2


async def test_host_serializes_requests_without_blocking_other_hosts(clock, socket_enabled):
    held = asyncio.get_running_loop().create_future()
    transport = ReplayTransport({("GET", FIRST): held, ("GET", SECOND): OK, ("GET", OTHER): OK})
    client = HttpClient(transport, clock, MemoryPauseStore())
    first = asyncio.create_task(client.request("GET", FIRST))
    second = asyncio.create_task(client.request("GET", SECOND))
    try:
        assert await client.request("GET", OTHER) == OK
        await asyncio.sleep(0)
        clock.advance(timedelta(seconds=2))
        await asyncio.sleep(0)
        assert ("GET", FIRST) in transport.requests
        assert ("GET", SECOND) not in transport.requests
        assert all(headers["User-Agent"] == USER_AGENT for headers in transport.request_headers)
        held.set_result(OK)
        async with asyncio.timeout(1):
            assert await second == OK
            assert await first == OK
    finally:
        first.cancel()
        second.cancel()
        await asyncio.gather(first, second, return_exceptions=True)


@pytest.mark.parametrize("failure", [TimeoutError(), HttpResponse(503, b"", {})])
async def test_retry_capped_and_rate_limited(clock, failure):
    key = ("GET", FIRST)
    transport = ReplayTransport({key: failure})
    client = HttpClient(transport, clock, MemoryPauseStore())
    request = asyncio.create_task(client.request("GET", FIRST))
    try:
        await asyncio.sleep(0)
        assert transport.requests == [key]
        clock.advance(timedelta(milliseconds=999))
        await asyncio.sleep(0)
        assert transport.requests == [key]
        clock.advance(timedelta(milliseconds=1))
        await asyncio.sleep(0)
        assert transport.requests == [key] * 2
        clock.advance(timedelta(seconds=1))
        if isinstance(failure, Exception):
            with pytest.raises(TimeoutError):
                await request
        else:
            assert await request == failure
        assert transport.requests == [key] * 3
    finally:
        request.cancel()
        await asyncio.gather(request, return_exceptions=True)
