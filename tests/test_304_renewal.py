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
    last = responses[-1]
    assert last.status_code == 200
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
