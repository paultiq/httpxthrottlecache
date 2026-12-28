"""A body that was not read to the end must not be committed to the cache (issue #64)."""

import json
from pathlib import Path

import pytest

from httpxthrottlecache import httpx
from httpxthrottlecache.filecache.transport import CachingTransport

URL = "https://example.test/f.txt"
BODY = b"x" * 4096


def _headers(day: int = 1) -> dict[str, str]:
    stamp = f"Mon, 0{day} Jan 2024 00:00:00 GMT"
    return {"content-length": str(len(BODY)), "date": stamp, "last-modified": stamp}


class _CutShort(httpx.SyncByteStream):
    def __iter__(self):
        yield BODY[:1024]
        raise httpx.ReadError("connection reset by peer")


def _client(cache_dir: Path, handler, rule=True) -> httpx.Client:
    transport = CachingTransport(
        cache_dir=cache_dir,
        cache_rules={"example.test": {".*": rule}},
        transport=httpx.MockTransport(handler),
    )
    return httpx.Client(transport=transport)


def test_read_error_not_cached(tmp_path):
    responses = [_CutShort(), httpx.ByteStream(BODY)]

    def handler(request):
        return httpx.Response(200, headers=_headers(), stream=responses.pop(0))

    with _client(tmp_path, handler) as client:
        with pytest.raises(httpx.ReadError):
            client.get(URL)
        second = client.get(URL)

    assert second.headers["x-cache"] == "MISS"
    assert second.content == BODY


class _TwoChunks(httpx.SyncByteStream):
    def __iter__(self):
        yield BODY[:1024]
        yield BODY[1024:]


def test_early_close_not_cached(tmp_path):
    def handler(request):
        return httpx.Response(200, headers=_headers(), stream=_TwoChunks())

    with _client(tmp_path, handler) as client:
        with client.stream("GET", URL) as r:
            next(r.iter_raw())

    # Fresh transport on the same cache dir, as a new process would see it
    with _client(tmp_path, handler) as fresh:
        second = fresh.get(URL)

    assert second.headers["x-cache"] == "MISS"
    assert second.content == BODY
    assert second.headers["content-length"] == str(len(BODY))


def test_close_without_read_keeps_meta(tmp_path):
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(200, headers=_headers(day=len(calls)), stream=httpx.ByteStream(BODY))

    with _client(tmp_path, handler, rule=1) as client:
        client.get(URL)
        meta_path = next(tmp_path.rglob("*.meta"))
        before = json.loads(meta_path.read_text())

        with client.stream("GET", URL):
            pass

    assert len(calls) == 2
    assert json.loads(meta_path.read_text()) == before
