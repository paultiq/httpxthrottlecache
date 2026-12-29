"""A 304 restarts the max age of a cached entry, as a 200 does."""

import json
import time
from email.utils import formatdate

import pytest
from filelock import FileLock

from httpxthrottlecache import httpx
from httpxthrottlecache.filecache.transport import CachingTransport

URL = "https://example.test/f.txt"
MAX_AGE = 3600
OLD = formatdate(time.time() - 2 * MAX_AGE, usegmt=True)


@pytest.fixture(name="calls")
def calls_fixture():
    return []


@pytest.fixture(name="transport")
def transport_fixture(tmp_path, calls):
    """The first response is already older than MAX_AGE. Every revalidation gets a 304."""

    def handler(request):
        if "if-modified-since" in request.headers:
            calls.append(304)
            return httpx.Response(304, headers={"date": formatdate(time.time(), usegmt=True)})
        calls.append(200)
        headers = {"date": OLD, "last-modified": OLD, "content-type": "text/plain"}
        return httpx.Response(200, headers=headers, stream=httpx.ByteStream(b"body"))

    return CachingTransport(tmp_path, {"example.test": {".*": MAX_AGE}}, transport=httpx.MockTransport(handler))


def _check(responses, calls):
    assert calls == [200, 304]
    assert [r.content for r in responses] == [b"body"] * 4
    assert [r.headers["x-cache"] for r in responses] == ["MISS", "HIT", "HIT", "HIT"]
    assert [r.status_code for r in responses] == [200] * 4
    last = responses[-1]
    assert last.headers["last-modified"] == OLD
    assert last.headers["content-type"] == "text/plain"


def test_304_restarts_max_age(transport, calls):
    with httpx.Client(transport=transport) as client:
        _check([client.get(URL) for _ in range(4)], calls)


async def test_304_restarts_max_age_async(transport, calls):
    async with httpx.AsyncClient(transport=transport) as client:
        _check([await client.get(URL) for _ in range(4)], calls)


def test_renewal_expires_again(transport, calls, tmp_path):
    with httpx.Client(transport=transport) as client:
        client.get(URL)
        client.get(URL)
        meta_path = next(tmp_path.rglob("*.meta"))
        meta = json.loads(meta_path.read_text())
        meta["fetched"] -= 2 * MAX_AGE
        meta_path.write_text(json.dumps(meta))
        client.get(URL)
    assert calls == [200, 304, 304]


@pytest.mark.parametrize("date", [2 * MAX_AGE, -2 * MAX_AGE, None], ids=["ahead", "behind", "missing"])
def test_renewal_uses_local_clock(transport, tmp_path, date):
    headers = {} if date is None else {"date": formatdate(time.time() + date, usegmt=True)}
    with httpx.Client(transport=transport) as client:
        client.get(URL)
        transport.transport = httpx.MockTransport(lambda request: httpx.Response(304, headers=headers))
        client.get(URL)
    fetched = json.loads(next(tmp_path.rglob("*.meta")).read_text())["fetched"]
    assert abs(fetched - time.time()) < 60


def _origin_v2(request):
    """The origin has moved on to v2. If-None-Match takes precedence over If-Modified-Since."""
    if request.headers.get("if-none-match") == '"v2"':
        return httpx.Response(304, headers={"etag": '"v2"'})
    now = formatdate(time.time(), usegmt=True)
    return httpx.Response(200, headers={"date": now, "last-modified": now}, stream=httpx.ByteStream(b"v2"))


def _check_callers_etag(conditional, plain):
    assert (conditional.status_code, conditional.content) == (304, b"")
    assert (plain.status_code, plain.headers["x-cache"], plain.content) == (200, "MISS", b"v2")


def test_304_for_callers_etag_is_passed_through(transport):
    """That 304 is about the caller's copy, not the cached one."""
    with httpx.Client(transport=transport) as client:
        client.get(URL)
        transport.transport = httpx.MockTransport(_origin_v2)
        _check_callers_etag(client.get(URL, headers={"If-None-Match": '"v2"'}), client.get(URL))


async def test_304_for_callers_etag_is_passed_through_async(transport):
    async with httpx.AsyncClient(transport=transport) as client:
        await client.get(URL)
        transport.transport = httpx.MockTransport(_origin_v2)
        _check_callers_etag(await client.get(URL, headers={"If-None-Match": '"v2"'}), await client.get(URL))


def test_304_without_cached_entry_is_passed_through(transport, calls):
    """The caller sent its own If-Modified-Since, and nothing is cached."""
    with httpx.Client(transport=transport) as client:
        r = client.get(URL, headers={"If-Modified-Since": OLD})
        assert (r.status_code, r.content) == (304, b"")
        assert client.get(URL).content == b"body"
    assert calls == [304, 200]


async def test_304_without_cached_entry_is_passed_through_async(transport, calls):
    async with httpx.AsyncClient(transport=transport) as client:
        r = await client.get(URL, headers={"If-Modified-Since": OLD})
        assert (r.status_code, r.content) == (304, b"")
        assert (await client.get(URL)).content == b"body"
    assert calls == [304, 200]


@pytest.mark.parametrize("target", ["pathlib.Path.read_text", "builtins.open"], ids=["meta", "body"])
def test_unreadable_entry_is_a_miss(transport, calls, monkeypatch, target):
    """Windows can refuse to open a file while it is being replaced."""
    with httpx.Client(transport=transport) as client:
        client.get(URL)
        client.get(URL)

        def refuse(*args, **kwargs):
            if target == "builtins.open":
                monkeypatch.undo()  # only the first open, which is the cached body
            raise PermissionError(13, "Permission denied")

        monkeypatch.setattr(target, refuse)
        r = client.get(URL)
    assert (r.status_code, r.headers["x-cache"], r.content) == (200, "MISS", b"body")
    assert calls == [200, 304, 200]


def test_304_does_not_renew_a_newer_entry(transport, calls, tmp_path):
    """Another process stores a new version while the revalidation request is in flight."""
    with httpx.Client(transport=transport) as client:
        client.get(URL)
        meta_path = next(tmp_path.rglob("*.meta"))
        newer = json.loads(meta_path.read_text())
        newer["origin_lm"] += 60
        send = transport.transport.handler

        def handler(request):
            meta_path.write_text(json.dumps(newer))
            return send(request)

        transport.transport = httpx.MockTransport(handler)
        client.get(URL)
    assert calls == [200, 304]
    assert json.loads(meta_path.read_text()) == newer


async def test_304_does_not_wait_for_a_writer(transport, calls, tmp_path):
    """A writer holds the lock for its whole download. Waiting would block the event loop."""
    async with httpx.AsyncClient(transport=transport) as client:
        await client.get(URL)
        meta_path = next(tmp_path.rglob("*.meta"))
        before = meta_path.read_text()
        with FileLock(str(meta_path).removesuffix(".meta") + ".lock"):
            r = await client.get(URL)
        assert r.content == b"body"
        assert meta_path.read_text() == before
    assert calls == [200, 304]
