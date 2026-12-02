"""How-to guides shown inside the hub: the linked document is fetched once and PDFs are rendered to page
images, so the kiosk never navigates away (it has no back button) and sites that refuse framing still work."""
import hashlib
import io
import ipaddress
import socket
import tempfile
import threading
from pathlib import Path
from urllib.parse import urljoin, urlsplit, urlunsplit

import requests

MAX_BYTES = 30 * 1024 * 1024
TIMEOUT = 20
MAX_REDIRECTS = 3
WIDTH = 1400  # rendered page width in pixels
CACHE_DIR = Path(tempfile.gettempdir()) / "bdh-howto"

_lock = threading.Lock()  # pdfium isn't thread-safe, and one fetch per document is enough


class HowtoError(Exception):
    pass


def split(url):
    """``(document url, first page)`` from a link like ``https://x/manual.pdf#page=23``."""
    parts = urlsplit(url or "")
    page = 1
    for item in parts.fragment.split("&"):
        key, _, value = item.partition("=")
        if key == "page" and value.isdigit():
            page = max(1, int(value))
    return urlunsplit(parts._replace(fragment="")), page


def _check_host(url):
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.hostname:
        raise HowtoError("only https links")
    try:
        infos = socket.getaddrinfo(parts.hostname, parts.port or 443, proto=socket.IPPROTO_TCP)
    except OSError as exc:
        raise HowtoError(f"can't resolve {parts.hostname}") from exc
    for info in infos:
        if not ipaddress.ip_address(info[4][0]).is_global:
            raise HowtoError("the link points inside the network")


def _path(doc_url, suffix):
    return CACHE_DIR / (hashlib.sha256(doc_url.encode()).hexdigest()[:32] + suffix)


def _download(doc_url):
    url = doc_url
    for _ in range(MAX_REDIRECTS + 1):
        _check_host(url)
        r = requests.get(url, timeout=TIMEOUT, stream=True, allow_redirects=False,
                         headers={"User-Agent": "BlackDiamondHub/1 (how-to viewer)"})
        if r.is_redirect:
            url = urljoin(url, r.headers.get("Location", ""))
            r.close()
            continue
        if r.status_code != 200:
            raise HowtoError(f"the guide answered HTTP {r.status_code}")
        body = bytearray()
        for chunk in r.iter_content(64 * 1024):
            body += chunk
            if len(body) > MAX_BYTES:
                raise HowtoError("the guide is too big")
        return bytes(body)
    raise HowtoError("too many redirects")


def _document(doc_url):
    """The cached PDF's path, downloading it the first time."""
    path = _path(doc_url, ".pdf")
    if path.exists():
        return path
    body = _download(doc_url)
    if not body.startswith(b"%PDF"):
        raise HowtoError("the guide isn't a PDF")
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".part")
    tmp.write_bytes(body)
    tmp.replace(path)
    return path


def info(url):
    """``{"pages": n, "start": page}`` for a how-to link."""
    import pypdfium2 as pdfium

    doc_url, start = split(url)
    with _lock:
        try:
            pdf = pdfium.PdfDocument(str(_document(doc_url)))
        except pdfium.PdfiumError as exc:
            raise HowtoError("the guide can't be read") from exc
        try:
            pages = len(pdf)
        finally:
            pdf.close()
    return {"pages": pages, "start": min(start, pages)}


def page_png(url, number):
    """One page of the guide as PNG bytes (cached)."""
    import pypdfium2 as pdfium

    doc_url, _start = split(url)
    out = _path(doc_url, f".{number}.png")
    with _lock:
        if out.exists():
            return out.read_bytes()
        pdf = pdfium.PdfDocument(str(_document(doc_url)))
        try:
            if not 1 <= number <= len(pdf):
                raise HowtoError("no such page")
            page = pdf[number - 1]
            width, _height = page.get_size()
            image = page.render(scale=WIDTH / width).to_pil()
            page.close()
        finally:
            pdf.close()
        buf = io.BytesIO()
        image.save(buf, "PNG", optimize=True)
        data = buf.getvalue()
        tmp = out.with_suffix(".part")
        tmp.write_bytes(data)
        tmp.replace(out)
        return data
