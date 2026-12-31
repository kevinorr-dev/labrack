"""HTTP reads that end in the whole answer or a Failure naming the URL and the reason."""
import hashlib
import http.client
import json
import time
import urllib.error
import urllib.request
from urllib.parse import urlsplit

from . import Failure

ATTEMPTS = 3
LIMIT = 64 << 20


class NotFound(Failure):
    pass


class Web:
    """HTTP: one request, whose answer is read like a file and has `headers` and `length`."""

    def open(self, url, headers):
        request = urllib.request.Request(url, headers={"User-Agent": "labrack-rack", **headers})
        return urllib.request.urlopen(request, timeout=30)


def _open(web, url, headers):
    if urlsplit(url).scheme not in ("http", "https"):
        raise Failure(f"{url}: only http and https are allowed")
    for attempt in range(1, ATTEMPTS + 1):
        try:
            return web.open(url, headers)
        except urllib.error.HTTPError as error:
            if error.code == 401:
                raise
            detail = error.read(300).decode(errors="replace").strip().replace("\n", " ")
            if error.code == 404:
                raise NotFound(f"{url}: HTTP 404 Not Found") from None
            problem = f"HTTP {error.code} {error.reason} {detail}".strip()
            if error.code < 500:
                raise Failure(f"{url}: {problem}") from None
        except (OSError, ValueError, http.client.HTTPException) as error:
            problem = getattr(error, "reason", None) or error
        if attempt < ATTEMPTS:
            time.sleep(attempt * 0.5)
    raise Failure(f"{url}: unreachable after {ATTEMPTS} attempts: {problem}")


def _check_whole(url, answer, received):
    """After the last read. A read of a given size ends without an error when the server closes the connection early."""
    if answer.length:  # what is left of the advertised length, which a chunked answer has none of
        raise Failure(f"{url}: the answer was cut short: {received} of {received + answer.length} bytes came")


def get(web, url, headers=None):
    """The body and headers. A 401 is raised as HTTPError, for a caller that can sign in."""
    with _open(web, url, headers or {}) as answer:
        try:
            body = answer.read(LIMIT + 1)
        except (OSError, ValueError, http.client.HTTPException) as error:
            raise Failure(f"{url}: the answer was cut short: {error}") from None
        if len(body) > LIMIT:
            raise Failure(f"{url}: the answer is larger than {LIMIT} bytes")
        _check_whole(url, answer, len(body))
        return body, answer.headers


def parse(url, body):
    """The JSON in an answer. It would keep only the last value of a key that an object has twice."""
    def unique(pairs):
        found = {}
        for key, value in pairs:
            if key in found:
                raise Failure(f"{url}: conflicting metadata: {key!r} is given twice in one object")
            found[key] = value
        return found
    try:
        return json.loads(body, object_pairs_hook=unique)
    except ValueError as error:
        raise Failure(f"{url}: the answer is not JSON: {error}") from None


def download(web, url, path, sha256, size=None):
    """Write the URL to path, which must not exist, and check its digest, and its size when that is known."""
    digest = hashlib.sha256()
    try:
        with _open(web, url, {}) as answer, open(path, "xb") as out:
            while chunk := answer.read(1 << 20):
                digest.update(chunk)
                out.write(chunk)
            received = out.tell()
            _check_whole(url, answer, received)
    except urllib.error.HTTPError as error:
        raise Failure(f"{url}: HTTP {error.code} {error.reason}") from None
    except (OSError, http.client.HTTPException) as error:
        raise Failure(f"{url}: download failed: {error}") from None
    if digest.hexdigest() != sha256:
        raise Failure(f"{url}: SHA-256 is {digest.hexdigest()}, expected {sha256}")
    if size not in (None, received):
        raise Failure(f"{url}: conflicting metadata: the content has {received} bytes, its release says {size}")
