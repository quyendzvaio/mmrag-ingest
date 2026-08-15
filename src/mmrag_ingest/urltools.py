from __future__ import annotations

import fnmatch
import posixpath
import re
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

from .config import SiteConfig

TRACKING_PARAMS = {"fbclid", "gclid", "mc_cid", "mc_eid"}


def canonicalize_url(url: str, base_url: str | None = None) -> str:
    absolute = urljoin(base_url or url, url)
    parts = urlsplit(absolute)
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower()
    port = parts.port
    netloc = host
    if port and not ((scheme == "http" and port == 80) or (scheme == "https" and port == 443)):
        netloc = f"{host}:{port}"
    path = re.sub(r"/{2,}", "/", parts.path or "/")
    path = posixpath.normpath(path)
    if not path.startswith("/"):
        path = "/" + path
    if path != "/":
        path = path.rstrip("/")
    query = [
        (key, value)
        for key, value in parse_qsl(parts.query, keep_blank_values=True)
        if not key.lower().startswith("utm_") and key.lower() not in TRACKING_PARAMS
    ]
    return urlunsplit((scheme, netloc, path, urlencode(sorted(query)), ""))


def is_allowed_url(url: str, config: SiteConfig) -> bool:
    try:
        parsed = urlsplit(url)
        host = (parsed.hostname or "").lower()
    except ValueError:
        return False
    if parsed.scheme not in {"http", "https"}:
        return False
    if host not in {domain.lower() for domain in config.allowed_domains}:
        return False
    return not any(fnmatch.fnmatch(url, pattern) for pattern in config.excluded_url_patterns)


def page_id_for_url(url: str) -> str:
    import hashlib

    digest = hashlib.sha256(url.encode("utf-8")).hexdigest()
    match = re.search(r"/(\d+)$", urlsplit(url).path.rstrip("/"))
    if match:
        return f"article-{match.group(1)}-{digest[:8]}"
    return "page-" + digest[:20]


def extension_for_url(url: str) -> str:
    return posixpath.splitext(urlsplit(url).path.lower())[1]
