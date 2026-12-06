"""Download a file from a user-supplied link for import as a Material.

Security model (this fetches attacker-controlled URLs from a server):
- http/https only, no embedded credentials, max 5 redirects, and every
  hop (including redirect targets) is re-validated.
- The host must resolve *only* to globally routable addresses: loopback,
  private, link-local (incl. cloud metadata 169.254.169.254), reserved
  and unspecified addresses are rejected before any request is made.
  (Residual risk: a hostile DNS server could rebind between this check
  and the connect; the check still stops the common SSRF cases.)
- Streaming download with a hard byte cap and short timeouts, so a slow
  or endless response cannot exhaust time/memory.
- The extension must be allowlisted and the bytes must match the claimed
  type (magic-byte sniffing), so an HTML error page or executable
  renamed to .pdf cannot be imported.
"""

import ipaddress
import os
import re
import socket
from urllib.parse import unquote, urljoin, urlparse

import requests

from .models import EXTENSION_MAP

REDIRECT_STATUSES = {301, 302, 303, 307, 308}
MAX_REDIRECTS = 5
CONNECT_TIMEOUT = 5
READ_TIMEOUT = 15
CHUNK_SIZE = 64 * 1024

CONTENT_TYPE_EXTENSIONS = {
    "application/pdf": ".pdf",
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/gif": ".gif",
    "image/webp": ".webp",
    "image/bmp": ".bmp",
    "image/svg+xml": ".svg",
    "application/msword": ".doc",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": ".pptx",
    "application/vnd.ms-powerpoint": ".ppt",
    "text/plain": ".txt",
    "application/rtf": ".rtf",
    "application/vnd.oasis.opendocument.text": ".odt",
    "application/vnd.oasis.opendocument.presentation": ".odp",
}

ZIP_BASED_EXTENSIONS = {".docx", ".pptx", ".odt", ".odp"}
OLE_EXTENSIONS = {".doc", ".ppt"}  # legacy Office binary format


class UrlImportError(Exception):
    """User-facing import failure; str(exc) is safe to show."""


def _max_label(max_bytes):
    max_mb = max_bytes / 1_000_000
    return f"{max_mb:g}" if max_mb == int(max_mb) else f"{max_mb:.1f}"


def _ip_is_blocked(ip_str):
    try:
        ip = ipaddress.ip_address(ip_str)
    except ValueError:
        return True
    # is_global is False for private/loopback/link-local/reserved/shared
    # space — exactly the addresses a server must never be tricked into
    # fetching (incl. 127.0.0.1, 10/8, 172.16/12, 192.168/16, ::1).
    return not ip.is_global


def _resolved_ips(host, scheme):
    port = 443 if scheme == "https" else 80
    try:
        infos = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
    except (socket.gaierror, UnicodeError, OSError) as exc:
        raise UrlImportError(f"Could not find the site “{host}”. Check the link and try again.") from exc
    return sorted({info[4][0] for info in infos})


def _validate_host(host, scheme):
    ips = _resolved_ips(host, scheme)
    if not ips or any(_ip_is_blocked(ip) for ip in ips):
        raise UrlImportError(
            "That link points to a private or internal address, which can't be imported."
        )


def _validate_url(url):
    try:
        parsed = urlparse(url)
    except ValueError as exc:
        raise UrlImportError("That link doesn't look valid.") from exc
    if parsed.scheme not in ("http", "https"):
        raise UrlImportError("Only http(s) links can be imported.")
    if not parsed.hostname:
        raise UrlImportError("That link doesn't look valid — it has no site address.")
    if parsed.username or parsed.password:
        raise UrlImportError("Links with embedded usernames/passwords can't be imported.")
    return parsed


_FILENAME_STAR_RE = re.compile(r"filename\*\s*=\s*([^;]+)", re.I)
_FILENAME_RE = re.compile(r'filename\s*=\s*"?([^";]+)"?', re.I)


def _filename_from_headers(headers, url):
    disposition = headers.get("Content-Disposition", "") if headers else ""
    match = _FILENAME_STAR_RE.search(disposition)
    if match:
        # RFC 5987: charset'lang'percent-encoded — keep the encoded part.
        raw = match.group(1).strip().strip('"')
        raw = raw.split("'", 2)[-1] if raw.count("'") == 2 else raw
        name = unquote(raw)
    else:
        match = _FILENAME_RE.search(disposition)
        name = unquote(match.group(1).strip()) if match else ""
    if not name:
        name = unquote(urlparse(url).path or "")
    name = os.path.basename(name.replace("\\", "/")).strip()
    return name


def _determine_filename_and_ext(headers, url):
    """Pick a safe filename + allowlisted extension for the download."""
    content_type = (headers.get("Content-Type", "") if headers else "").split(";")[0].strip().lower()
    name = _filename_from_headers(headers, url)
    stem, ext = os.path.splitext(name)
    ext = ext.lower()
    if ext not in EXTENSION_MAP:
        fallback = CONTENT_TYPE_EXTENSIONS.get(content_type, "")
        if not fallback:
            shown = ext or "unknown type"
            raise UrlImportError(
                f"Unsupported file type “{shown}”. "
                f"Allowed: {', '.join(sorted({e.lstrip('.') for e in EXTENSION_MAP}))}."
            )
        ext = fallback
        name = f"{stem or 'download'}{ext}"
    if not stem:
        stem = "download"
        name = f"{stem}{ext}"
    # Keep the stored name comfortably below storage/DB limits.
    if len(name) > 180:
        name = stem[: 180 - len(ext)] + ext
    return name, ext


def _validate_magic(ext, data):
    """Cheap content sniffing so renamed/non-file bytes are rejected."""
    head = data[:4096]
    ok = True
    if ext == ".pdf":
        ok = data.startswith(b"%PDF-")
    elif ext in ZIP_BASED_EXTENSIONS:
        ok = data.startswith(b"PK\x03\x04")
    elif ext in OLE_EXTENSIONS:
        ok = data[:4] == b"\xd0\xcf\x11\xe0" or data.startswith(b"PK\x03\x04")
    elif ext == ".png":
        ok = data.startswith(b"\x89PNG\r\n\x1a\n")
    elif ext in (".jpg", ".jpeg"):
        ok = data.startswith(b"\xff\xd8\xff")
    elif ext == ".gif":
        ok = data.startswith((b"GIF87a", b"GIF89a"))
    elif ext == ".webp":
        ok = len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP"
    elif ext == ".bmp":
        ok = data.startswith(b"BM")
    elif ext == ".svg":
        ok = b"<svg" in head.lower()
    elif ext in (".txt", ".rtf"):
        ok = b"\x00" not in head
    if not ok:
        raise UrlImportError(
            "The downloaded file doesn't match its type (the link may not point to a real file, "
            "or the site returned an error page). Download the file yourself and upload it instead."
        )


def fetch_remote_file(url, max_bytes):
    """Download `url` (safely) returning (filename, bytes, content_type).

    Raises UrlImportError with a user-facing message on any failure.
    """
    url = (url or "").strip()
    if not url:
        raise UrlImportError("Paste a link first.")
    if len(url) > 2000:
        raise UrlImportError("That link is too long.")
    parsed = _validate_url(url)
    current = url
    headers = {
        "User-Agent": "StudyHub-URL-Import/1.0",
        "Accept": "*/*",
        "Connection": "close",
    }

    for _hop in range(MAX_REDIRECTS + 1):
        parsed = _validate_url(current)
        _validate_host(parsed.hostname, parsed.scheme)
        try:
            response = requests.get(
                current,
                stream=True,
                timeout=(CONNECT_TIMEOUT, READ_TIMEOUT),
                allow_redirects=False,
                headers=headers,
            )
        except requests.RequestException as exc:
            raise UrlImportError(
                "Could not download from that link (the site may be unreachable or too slow). "
                "Download the file yourself and upload it instead."
            ) from exc

        try:
            if response.status_code in REDIRECT_STATUSES:
                location = response.headers.get("Location")
                if not location:
                    raise UrlImportError("That link redirected without giving a new address.")
                current = urljoin(current, location)
                continue
            if response.status_code != 200:
                raise UrlImportError(
                    f"The site returned HTTP {response.status_code} — it may block downloads. "
                    "Download the file yourself and upload it instead."
                )

            length = response.headers.get("Content-Length", "")
            if length and length.isdigit() and int(length) > max_bytes:
                raise UrlImportError(
                    f"This file is too large to import from a link (max {_max_label(max_bytes)} MB). "
                    "Download it and compress/split it, or upload a smaller file."
                )

            filename, ext = _determine_filename_and_ext(response.headers, current)
            chunks = []
            total = 0
            for chunk in response.iter_content(CHUNK_SIZE):
                if not chunk:
                    continue
                total += len(chunk)
                if total > max_bytes:
                    raise UrlImportError(
                        f"This file is too large to import from a link (max {_max_label(max_bytes)} MB). "
                        "Download it and compress/split it, or upload a smaller file."
                    )
                chunks.append(chunk)
            data = b"".join(chunks)
            if not data:
                raise UrlImportError("The link returned an empty file.")
            _validate_magic(ext, data)
            content_type = (response.headers.get("Content-Type", "") or "").split(";")[0].strip()
            return filename, data, content_type
        finally:
            try:
                response.close()
            except Exception:
                pass

    raise UrlImportError("That link redirected too many times. Download the file yourself and upload it instead.")
