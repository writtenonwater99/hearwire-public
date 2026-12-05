"""Stream and verify release assets before publishing them in the destination directory."""
import hashlib
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, build_opener

from install_paths import inspect, staged_file


def _https(url):
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.hostname:
        raise ValueError("Asset downloads require HTTPS")


class _HTTPSRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _https(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def urlopen(url, timeout):
    _https(url)
    return build_opener(_HTTPSRedirect()).open(url, timeout=timeout)


def publish(stream, path, *, sha256, max_bytes, size=None):
    """Copy an already-open stream into a unique sibling, verifying the bytes written."""
    if max_bytes < 0 or (size is not None and not 0 <= size <= max_bytes):
        raise ValueError("Invalid asset size limit")
    limit = max_bytes if size is None else size
    total = 0
    digest = hashlib.sha256()
    with staged_file(path, preserve_mode=False) as output:
        while chunk := stream.read(min(1024 * 1024, limit - total + 1)):
            total += len(chunk)
            if total > limit:
                raise ValueError(f"Download exceeds size limit for {Path(path).name}")
            digest.update(chunk)
            output.write(chunk)
        if (size is not None and total != size) or digest.hexdigest() != sha256:
            raise ValueError(f"Download failed SHA-256 or size check for {Path(path).name}")


def download(url, path, *, sha256, max_bytes, size=None, timeout=120):
    inspect(path)
    with urlopen(url, timeout=timeout) as response:
        publish(response, path, sha256=sha256, size=size, max_bytes=max_bytes)
