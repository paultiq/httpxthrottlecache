"""A cache hit must pair a body with the metadata of that same version (issue #66)."""

import os
from pathlib import Path

import pytest

from httpxthrottlecache import httpx
from httpxthrottlecache.filecache.transport import CachingTransport

URL = "https://example.test/f.txt"
SIZE = 4096
STAMPS = {"A": "Mon, 01 Jan 2024 00:00:00 GMT", "B": "Tue, 02 Jan 2024 00:00:00 GMT"}


def _transport(cache_dir: Path, replies: str, rule=True) -> CachingTransport:
    """Serve one reply per request: a version letter, or "-" for a 304."""
    pending = list(replies)

    def handler(request):
        version = pending.pop(0)
        if version == "-":
            assert "if-modified-since" in request.headers
            return httpx.Response(304)
        assert version == "B" or "if-modified-since" not in request.headers
        headers = {"date": STAMPS[version], "last-modified": STAMPS[version], "content-length": str(SIZE)}
        return httpx.Response(200, headers=headers, stream=httpx.ByteStream(version.encode() * SIZE))

    return CachingTransport(cache_dir, {"example.test": {".*": rule}}, transport=httpx.MockTransport(handler))


def _seen(response, body: bytes) -> tuple[str, str, str]:
    """(x-cache, version in the headers, version in the body)"""
    assert len(body) == SIZE
    header = next(v for v, stamp in STAMPS.items() if stamp == response.headers["last-modified"])
    return response.headers["x-cache"], header, "".join(sorted(set(body.decode())))


def _get(transport) -> tuple[str, str, str]:
    r = httpx.Client(transport=transport).get(URL)
    return _seen(r, r.content)


def _body_path(cache_dir: Path) -> Path:
    return Path(str(next(cache_dir.rglob("*.meta"))).removesuffix(".meta"))


@pytest.fixture(params=[1, SIZE + 1], ids=["streamed", "in-memory"])
def cutoff(request, monkeypatch):
    monkeypatch.setattr(CachingTransport, "streaming_cutoff", request.param)


# Windows cannot replace a file that a reader has open, so the refresh is not stored there
AFTER_HELD_STREAM = "A" if os.name == "nt" else "B"


def test_held_stream_keeps_its_version(tmp_path, monkeypatch):
    monkeypatch.setattr(CachingTransport, "streaming_cutoff", 1)
    reader = _transport(tmp_path, "A")
    _get(reader)
    with httpx.Client(transport=reader).stream("GET", URL) as held:
        assert _get(_transport(tmp_path, "B", rule=1)) == ("MISS", "B", "B")
        assert _seen(held, held.read()) == ("HIT", "A", "A")
    assert _get(reader) == ("HIT", AFTER_HELD_STREAM, AFTER_HELD_STREAM)


async def test_held_stream_keeps_its_version_async(tmp_path, monkeypatch):
    monkeypatch.setattr(CachingTransport, "streaming_cutoff", 1)
    _get(_transport(tmp_path, "A"))
    async with httpx.AsyncClient(transport=_transport(tmp_path, "")) as reader:
        async with httpx.AsyncClient(transport=_transport(tmp_path, "B", rule=1)) as writer:
            async with reader.stream("GET", URL) as held:
                r = await writer.get(URL)
                assert _seen(r, r.content) == ("MISS", "B", "B")
                assert _seen(held, await held.aread()) == ("HIT", "A", "A")
        r = await reader.get(URL)
        assert _seen(r, r.content) == ("HIT", AFTER_HELD_STREAM, AFTER_HELD_STREAM)


@pytest.mark.usefixtures("cutoff")
def test_new_body_with_old_metadata_is_a_miss(tmp_path):
    """State between the two writes, or after a crash there."""
    _get(_transport(tmp_path, "A"))
    path = _body_path(tmp_path)
    path.with_name("new").write_bytes(b"B" * SIZE)
    os.replace(path.with_name("new"), path)

    assert _get(_transport(tmp_path, "A")) == ("MISS", "A", "A")
    assert _get(_transport(tmp_path, "")) == ("HIT", "A", "A")


@pytest.mark.parametrize("rule", [True, 1])
def test_size_mismatch_is_a_miss(tmp_path, rule):
    """Same mtime, different length."""
    _get(_transport(tmp_path, "A"))
    path = _body_path(tmp_path)
    stat = path.stat()
    path.write_bytes(b"A" * 6)
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))

    assert _get(_transport(tmp_path, "A", rule)) == ("MISS", "A", "A")


@pytest.mark.parametrize("meta", ["", '{"fetched": 1704067200, "origin_lm": 1704067200}'], ids=["torn", "pre-0.7.2"])
@pytest.mark.parametrize("rule", [True, 1])
def test_unusable_metadata_is_a_miss(tmp_path, meta, rule):
    _get(_transport(tmp_path, "A"))
    next(tmp_path.rglob("*.meta")).write_text(meta)

    assert _get(_transport(tmp_path, "A", rule)) == ("MISS", "A", "A")


def _break_entry_on_304(transport, cache_dir):
    """Another process replaces the body while the revalidation request is in flight."""
    send = transport.transport.handler

    def handler(request):
        response = send(request)
        if response.status_code == 304:
            _body_path(cache_dir).write_bytes(b"B" * (SIZE - 1))
        return response

    transport.transport = httpx.MockTransport(handler)
    return transport


def test_304_refetches_if_entry_changed(tmp_path):
    _get(_transport(tmp_path, "A"))
    assert _get(_break_entry_on_304(_transport(tmp_path, "-A", rule=1), tmp_path)) == ("MISS", "A", "A")


async def test_304_refetches_if_entry_changed_async(tmp_path):
    _get(_transport(tmp_path, "A"))
    transport = _break_entry_on_304(_transport(tmp_path, "-A", rule=1), tmp_path)
    async with httpx.AsyncClient(transport=transport) as client:
        r = await client.get(URL)
        assert _seen(r, r.content) == ("MISS", "A", "A")


async def test_blocked_replace_keeps_old_entry(tmp_path, monkeypatch):
    """Windows refuses to replace a file that a reader has open."""
    _get(_transport(tmp_path, "A"))

    def refuse(src, dst):
        raise PermissionError(5, "Access is denied")

    with monkeypatch.context() as m:
        m.setattr(os, "replace", refuse)
        assert _get(_transport(tmp_path, "B", rule=1)) == ("MISS", "B", "B")
        async with httpx.AsyncClient(transport=_transport(tmp_path, "B", rule=1)) as client:
            r = await client.get(URL)
            assert _seen(r, r.content) == ("MISS", "B", "B")

    assert _get(_transport(tmp_path, "")) == ("HIT", "A", "A")
    assert not list(tmp_path.rglob("*.tmp"))
