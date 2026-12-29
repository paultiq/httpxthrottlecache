"""An alternative cache using:
- Flat files

"""

import hashlib
import json
import logging
import os
import re
import time
from contextlib import nullcontext
from email.utils import formatdate, parsedate_to_datetime
from pathlib import Path
from typing import Any, BinaryIO, Callable, Iterator, Optional, Tuple, Union, cast
from urllib.parse import quote, unquote

import aiofiles
import aiofiles.threadpool
from filelock import AsyncFileLock, FileLock

from .._compat import httpx
from ..controller import get_rule_for_request

logger = logging.getLogger(__name__)

# Held for the cache rule's TTL, like a 200.
CACHED_REDIRECTS = frozenset({301, 302, 307, 308})

MAX_READABLE_NAME = 120


def _points_to_itself(request: httpx.Request, location: str) -> bool:
    """Redirect target shares the cache key."""
    # keys omit scheme: http->https collides
    target = request.url.join(location)
    return (target.host, target.path, target.query) == (request.url.host, request.url.path, request.url.query)


class AlreadyLockedError(Exception):
    pass


def _body_id(st: os.stat_result) -> list[int]:
    """Label one version of a body file. Renaming the file keeps both values."""
    return [st.st_mtime_ns, st.st_size]


def _commit(tmp: Path, path: Path, meta: dict[str, Any]) -> None:
    """Publish a closed body file, then the metadata that names that version."""
    meta["body_id"] = _body_id(tmp.stat())
    try:
        os.replace(tmp, path)
    except PermissionError:
        # Windows: a reader has the old body open. Keep the old entry.
        logger.warning("Could not replace %s, not caching this response", path)
        tmp.unlink(missing_ok=True)
        return
    path.with_suffix(path.suffix + ".meta").write_text(json.dumps(meta))


class DualFileStream(httpx.SyncByteStream, httpx.AsyncByteStream):
    def __init__(
        self,
        file: BinaryIO,
        chunk_size: int = 1024 * 1024,
        on_close: Optional[Callable[[], None]] = None,
        async_on_close: Optional[Callable[[], None]] = None,
    ):
        self.file, self.chunk_size = file, chunk_size
        self.on_close, self.async_on_close = on_close, async_on_close

    def __iter__(self):
        while b := self.file.read(self.chunk_size):
            yield b

    def close(self) -> None:
        self.file.close()
        if self.on_close:  # pragma: no cover
            self.on_close()

    async def __aiter__(self):
        f = aiofiles.threadpool.wrap(self.file)
        while b := await f.read(self.chunk_size):
            yield b

    async def aclose(self) -> None:
        self.file.close()
        if self.async_on_close:  # pragma: no cover
            await self.async_on_close()


class FileCache:
    def __init__(self, cache_dir: Union[str, Path], locking: bool = True):
        self.cache_dir = Path(cache_dir)
        logger.info("cache_dir=%s", self.cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.locking = locking

    def _meta_path(self, p: Path) -> Path:
        return p.with_suffix(p.suffix + ".meta")

    def _load_meta(self, p: Path) -> dict[str, Any]:
        try:
            return json.loads(self._meta_path(p).read_text())
        except (OSError, ValueError):  # missing, being replaced (Windows), or partly written
            return {}

    def open_entry(self, p: Path) -> Optional[tuple[BinaryIO, dict[str, Any]]]:
        """Open a body with its metadata, or return None if they are not the same version."""
        try:
            f = open(p, "rb")
        except OSError:  # missing, or being replaced (Windows)
            return None
        meta = self._load_meta(p)
        if meta.get("body_id") == _body_id(os.fstat(f.fileno())):
            return f, meta
        f.close()
        logger.info("Body and metadata do not match, ignoring cached %s", p)
        return None

    def to_path(self, host: str, path: str, query: str) -> Path:
        """Map a request to a cache file path. Pure: does not touch the filesystem.

        Short hash is added in case readable names collide (e.g. /a/b, /a-b, and ?a=b)
        """
        site = host.lower().rstrip(".")
        name = unquote(path).strip("/").replace("/", "-") or "index"
        if query:
            name += "-" + unquote(query).replace("&", "-").replace("=", "-")
        digest = hashlib.blake2b(f"{path}?{query}".encode(), digest_size=4).hexdigest()
        # filesystem name limits; digest disambiguates
        readable = re.sub(r"%[0-9A-Fa-f]?$", "", quote(name, safe="._-~")[:MAX_READABLE_NAME])
        return self.cache_dir / site / (readable + "-" + digest)

    def get_if_fresh(
        self, host: str, path: str, query: str, cache_rules: dict[str, dict[str, Union[bool, int]]]
    ) -> tuple[bool, Optional[Path]]:
        cached = get_rule_for_request(request_host=host, target=path, cache_rules=cache_rules)

        if not cached:
            logger.info("No cache policy for %s://%s, not retrieving from cache", host, path)
            return False, None

        p = self.to_path(host=host, path=path, query=query)
        if not p.exists():
            logger.info("Cache file doesn't exist: %s for %s", path, p)
            return False, None

        meta = self._load_meta(p)
        fetched = meta.get("fetched")
        if not fetched:
            return False, p  # pragma: no cover

        if cached is True:
            logger.info("Cache policy allows unlimited cache, returning %s", p)
            return True, p

        age: int = round(time.time() - float(fetched))
        if age < 0:
            # Per RFC 9111: apparent_age = max(0, response_time - date_value);
            # Negative ages can occur due to a lagging local clock, log accordingly.
            logger.debug("Negative age (%s) detected: local clock may be behind origin (%s)", age, path)
            age = 0
        logger.info("file is %s seconds old, policy allows caching for up to %s", age, cached)
        return (age <= cached, p)

    def renew(self, p: Path, validated: str) -> None:
        """Restart the max age after a 304, if the entry still has the validated Last-Modified.

        Never waits for the lock: a writer holds it for a whole download, and waiting would block the event loop.
        If renewal is skipped, the next request revalidates again.
        """
        meta_path = self._meta_path(p)
        tmp = meta_path.with_name(meta_path.name + ".tmp")
        try:
            with FileLock(str(p) + ".lock", timeout=0) if self.locking else nullcontext():
                meta = json.loads(meta_path.read_text())
                if not meta.get("origin_lm") or formatdate(meta["origin_lm"], usegmt=True) != validated:
                    return
                meta["fetched"] = int(time.time())
                tmp.write_text(json.dumps(meta))
                os.replace(tmp, meta_path)
        except (OSError, ValueError) as e:  # includes filelock.Timeout
            logger.info("Not renewing %s: %s", p, e)

    def store_redirect(self, p: Path, status_code: int, location: str, date: Optional[str]) -> None:
        """Store a redirect as an empty body plus its location."""
        fetched = int(parsedate_to_datetime(date).timestamp()) if date else int(time.time())
        lock = FileLock(str(p) + ".lock") if self.locking else None
        if lock:
            lock.acquire()
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            tmp = p.with_name(p.name + ".tmp")
            tmp.write_bytes(b"")
            _commit(tmp, p, {"fetched": fetched, "origin_lm": None, "status": status_code, "location": location})
        finally:
            if lock:
                lock.release()


class _TeeCore:
    def __init__(self, resp: httpx.Response, path: Path, locking: bool, last_modified: str, access_date: str):
        assert path is not None

        self.resp = resp
        self.path = path
        self.tmp = path.with_name(path.name + ".tmp")
        self.lock = FileLock(str(path) + ".lock") if locking else None
        self.fh = None
        self.complete = False
        if last_modified:
            self.mtime = int(parsedate_to_datetime(last_modified).timestamp())
        else:
            self.mtime = None

        if access_date:
            self.atime = int(parsedate_to_datetime(access_date).timestamp())
        else:
            self.atime = None  # pragma: no cover

    def acquire(self):
        self.lock and self.lock.acquire()  # pyright: ignore[reportUnusedExpression]

    def open_tmp(self):
        self.tmp.parent.mkdir(parents=True, exist_ok=True)
        self.fh = open(self.tmp, "wb")

    def write(self, chunk: bytes):
        self.fh.write(chunk)  # pyright: ignore[reportOptionalMemberAccess]

    def finalize(self):
        try:
            if not self.fh or self.fh.closed:
                return
            if not self.complete:
                # Read error or early close: never commit a partial body
                self.fh.close()
                self.tmp.unlink(missing_ok=True)
                return
            self.fh.flush()
            os.fsync(self.fh.fileno())
            self.fh.close()
            headers = {
                "content-type": self.resp.headers.get("content-type"),
                "content-encoding": self.resp.headers.get("content-encoding"),
            }
            _commit(self.tmp, self.path, {"fetched": self.atime, "origin_lm": self.mtime, "headers": headers})
        finally:
            if self.lock and getattr(self.lock, "is_locked", False):
                self.lock.release()


class _TeeToDisk(httpx.SyncByteStream):
    def __init__(self, resp: httpx.Response, path: Path, locking: bool, last_modified: str, access_date: str) -> None:
        self.core = _TeeCore(resp, path, locking, last_modified, access_date)

    def __iter__(self) -> Iterator[bytes]:
        self.core.acquire()
        try:
            self.core.open_tmp()
            for chunk in self.core.resp.iter_raw():
                self.core.write(chunk)
                yield chunk
            self.core.complete = True
        finally:
            self.core.finalize()

    def close(self) -> None:
        try:
            self.core.resp.close()
        finally:
            self.core.finalize()


class _AsyncTeeToDisk(httpx.AsyncByteStream):
    def __init__(self, resp: httpx.Response, path: Path, locking: bool, last_modified: str, access_date: str):
        self.resp = resp
        self.path = path
        self.tmp = path.with_name(path.name + ".tmp")
        self.lock = AsyncFileLock(str(path) + ".lock") if locking else None
        if last_modified:
            self.mtime = int(parsedate_to_datetime(last_modified).timestamp())
        else:
            self.mtime = None

        if access_date:
            self.atime = int(parsedate_to_datetime(access_date).timestamp())
        else:
            self.atime = None  # pragma: no cover

    async def __aiter__(self):
        if self.lock:
            await self.lock.acquire()
        try:
            self.tmp.parent.mkdir(parents=True, exist_ok=True)
            async with aiofiles.open(self.tmp, "wb") as f:
                async for chunk in self.resp.aiter_raw():
                    await f.write(chunk)
                    yield chunk
            headers = {
                "content-type": self.resp.headers.get("content-type"),
                "content-encoding": self.resp.headers.get("content-encoding"),
            }
            _commit(self.tmp, self.path, {"fetched": self.atime, "origin_lm": self.mtime, "headers": headers})
        finally:
            if self.lock and getattr(self.lock, "is_locked", False):
                await self.lock.release()

    async def aclose(self):
        try:
            await self.resp.aclose()
        finally:
            if self.lock and getattr(self.lock, "is_locked", False):
                await self.lock.release()


class CachingTransport(httpx.BaseTransport, httpx.AsyncBaseTransport):
    cache_rules: dict[str, dict[str, Union[bool, int]]]
    streaming_cutoff: int = 8 * 1024 * 1024

    transport: httpx.HTTPTransport
    _cache: FileCache

    def __init__(
        self,
        cache_dir: Union[str, Path],
        cache_rules: dict[str, dict[str, Union[bool, int]]],
        transport: Optional[httpx.BaseTransport] = None,
    ):
        self._cache = FileCache(cache_dir=cache_dir, locking=True)
        self.transport = transport or httpx.HTTPTransport()
        self.cache_rules = cache_rules

    def _cache_hit_response(self, req: httpx.Request, f: BinaryIO, meta: dict[str, Any]):
        """
        TODO: More carefully consider async here. read_text, read_bytes both are blocking.

        Large files are streamed async, so the only blocking events here are for reading small(ish) files
        """
        date = formatdate(timeval=meta["fetched"], usegmt=True)
        if meta.get("status") in CACHED_REDIRECTS:
            f.close()
            headers = [("x-cache", "HIT"), ("location", meta["location"]), ("Date", date), ("content-length", "0")]
            return httpx.Response(status_code=meta["status"], headers=headers, content=b"", request=req)

        last_modified = formatdate(timeval=meta["origin_lm"], usegmt=True)

        ct = meta.get("headers", {}).get("content-type", "application/octet-stream")
        ce = meta.get("headers", {}).get("content-encoding")
        size = meta["body_id"][1]

        headers = [
            ("x-cache", "HIT"),
            ("content-length", str(size)),
            ("Date", date),
            ("Last-Modified", last_modified),
        ]
        if ce:
            headers.append(("content-encoding", ce))
        if ct:
            headers.append(("content-type", ct))

        if size < self.streaming_cutoff:
            # If the file is small, just read it and return it
            with f:
                content = f.read()
            return httpx.Response(
                status_code=200,
                headers=headers,
                content=content,
                request=req,
            )
        else:
            # If the file is large, stream it
            return httpx.Response(
                status_code=200,
                headers=headers,
                stream=DualFileStream(f),
                request=req,
            )

    def _cache_miss_response(
        self,
        req: httpx.Request,
        net: httpx.Response,
        path: Path,
        tee_factory: Callable[..., Union[httpx.SyncByteStream, httpx.AsyncByteStream]],
    ):
        location = net.headers.get("location")
        if net.status_code in CACHED_REDIRECTS and location and not _points_to_itself(req, location):
            self._cache.store_redirect(path, net.status_code, location, net.headers.get("Date"))
            return net

        if net.status_code != 200:
            return net

        miss_headers = [
            (k, v)
            for k, v in net.headers.items()
            if k.lower() not in ("transfer-encoding",)  # "content-encoding", "content-length", "transfer-encoding")
        ]
        miss_headers.append(("x-cache", "MISS"))
        return httpx.Response(
            status_code=net.status_code,
            headers=miss_headers,
            stream=tee_factory(
                net, path, self._cache.locking, net.headers.get("Last-Modified"), net.headers.get("Date")
            ),
            request=req,
            extensions={**net.extensions, "decode_content": False},
        )

    def return_if_fresh(self, request: httpx.Request) -> Tuple[Optional[httpx.Response], Optional[Path]]:
        host = request.url.host
        path = request.url.path
        query = request.url.query.decode() if request.url.query else ""

        fresh, path = self._cache.get_if_fresh(host, path, query, self.cache_rules)

        entry = self._cache.open_entry(path) if path else None
        if entry:
            f, meta = entry
            if fresh:
                if meta.get("status") in CACHED_REDIRECTS and _points_to_itself(request, meta.get("location", "")):
                    logger.info("Ignoring self-redirect cached for %s", request.url)
                    f.close()
                    return None, None
                return self._cache_hit_response(request, f, meta), path
            else:
                f.close()
                lm = meta.get("origin_lm")
                if lm:
                    request.headers["If-Modified-Since"] = formatdate(timeval=lm, usegmt=True)
                    return None, path
                else:
                    return None, None
        else:
            return None, None

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        if request.method != "GET":
            return self.transport.handle_request(request)

        response, path = self.return_if_fresh(request)
        if response:
            return response

        net = self.transport.handle_request(request)
        # With no cached entry, or with If-None-Match, a 304 is about the caller's copy: pass it through
        if net.status_code == 304 and path and "If-None-Match" not in request.headers:
            logger.info("304 for %s", request)
            # Drain the network response
            net.read()
            net.close()
            self._cache.renew(path, request.headers["If-Modified-Since"])
            entry = self._cache.open_entry(path)
            if entry:
                return self._cache_hit_response(request, *entry)
            # The entry changed during revalidation: fetch the full body
            del request.headers["If-Modified-Since"]
            net = self.transport.handle_request(request)

        host = request.url.host
        path = request.url.path
        query = request.url.query.decode() if request.url.query else ""

        path = self._cache.to_path(host, path, query)
        return self._cache_miss_response(request, net, path, _TeeToDisk)

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        # self.transport holds an async transport in the async path; the attribute is
        # typed sync (httpx.HTTPTransport) for the common case, so cast for async use.
        transport = cast(httpx.AsyncBaseTransport, self.transport)
        if request.method != "GET":
            return await transport.handle_async_request(request)

        response, path = self.return_if_fresh(request)
        if response:
            return response

        net: httpx.Response = await transport.handle_async_request(request)
        # With no cached entry, or with If-None-Match, a 304 is about the caller's copy: pass it through
        if net.status_code == 304 and path and "If-None-Match" not in request.headers:
            # Drain the network response
            await net.aread()
            await net.aclose()
            self._cache.renew(path, request.headers["If-Modified-Since"])
            logger.info("304 for %s", request)
            entry = self._cache.open_entry(path)
            if entry:
                return self._cache_hit_response(request, *entry)
            # The entry changed during revalidation: fetch the full body
            del request.headers["If-Modified-Since"]
            net = await transport.handle_async_request(request)

        path = self._cache.to_path(request.url.host, request.url.path, request.url.query.decode())
        return self._cache_miss_response(request, net, path, _AsyncTeeToDisk)
