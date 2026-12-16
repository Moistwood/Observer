"""内容抓取与解析。

解析规则沿用旧 fetcher：按 Content-Type 分流 HTML / JSON / XML / 二进制 / 文本。
相比旧版新增：
- 校验目标地址，默认拒绝内网/回环地址（防 SSRF），重定向逐跳校验；
- 非 2xx 直接抛错（旧版会把错误页当内容）；
- 支持 ETag / Last-Modified 条件请求，304 视为未变化；
- 流式读取响应体，超过 20MB 上限立即中断，不把超大响应当完整内容读进内存。
"""
from __future__ import annotations

import hashlib
import ipaddress
import json
import socket
import xml.etree.ElementTree as ET
from urllib.parse import urljoin, urlsplit

import requests
from bs4 import BeautifulSoup, UnicodeDammit

from ..config import get_settings

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    )
}
MAX_RESPONSE_BYTES = 20 * 1024 * 1024
MAX_REDIRECTS = 5


class FetchError(Exception):
    """抓取层面的可读错误（地址被拒、重定向过多、响应过大等）。"""


def split_keys(keys):
    """"title,bvid" -> {"title","bvid"}；没给返回 None，表示不过滤。"""
    if not keys:
        return None
    if isinstance(keys, (list, tuple, set)):
        items = keys
    else:
        items = keys.split(",")
    picked = {k.strip() for k in items if k and k.strip()}
    return picked or None


def validate_url(url: str, allow_private: bool | None = None) -> None:
    settings = get_settings()
    if allow_private is None:
        allow_private = settings.allow_private_urls
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise FetchError(f"不支持的网址: {url}")
    if allow_private:
        return
    host = parts.hostname
    port = parts.port or (443 if parts.scheme == "https" else 80)
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise FetchError(f"域名解析失败: {host}") from exc
    for info in infos:
        try:
            ip = ipaddress.ip_address(info[4][0])
        except ValueError:
            continue
        if not ip.is_global:
            raise FetchError(
                f"拒绝访问非公网地址: {host} -> {ip}（本地调试可设 ALLOW_PRIVATE_URLS=true）"
            )


def _too_large() -> FetchError:
    return FetchError(f"响应内容超过 {MAX_RESPONSE_BYTES // (1024 * 1024)}MB 上限")


def _get(url, headers, timeout, allow_private, max_redirects=MAX_REDIRECTS):
    current = url
    for _ in range(max_redirects + 1):
        validate_url(current, allow_private)
        with requests.get(
            current,
            timeout=timeout,
            headers=headers,
            allow_redirects=False,
            stream=True,
        ) as r:
            if r.is_redirect or r.status_code in (301, 302, 303, 307, 308):
                location = r.headers.get("Location")
                if not location:
                    r.raise_for_status()
                current = urljoin(current, location)
                continue
            declared = (r.headers.get("Content-Length") or "").strip()
            if declared.isdigit() and int(declared) > MAX_RESPONSE_BYTES:
                raise _too_large()
            # 分块读取并在累计超过上限时立即断开，避免恶意/超大响应占满内存
            chunks = bytearray()
            for chunk in r.iter_content(chunk_size=64 * 1024):
                if not chunk:
                    continue
                chunks.extend(chunk)
                if len(chunks) > MAX_RESPONSE_BYTES:
                    raise _too_large()
            return r, bytes(chunks)
    raise FetchError("重定向次数过多")


def _html(content: bytes, sel):
    # 传 bytes 给 BS4，它会看 BOM 和 meta charset，比自己猜准
    soup = BeautifulSoup(content, "html.parser")
    if sel:
        return "\n".join(el.get_text(strip=True) for el in soup.select(sel))
    for tag in soup(["script", "style"]):
        tag.decompose()
    return soup.get_text(separator="\n", strip=True)


def _json(content: bytes, raw=None, keys=None):
    # 返回 (文本, 命中字段数)。没给 keys 就整份格式化，命中数为 None
    text = raw if raw is not None else content.decode("utf-8-sig")
    data = json.loads(text)
    if not keys:
        return json.dumps(data, indent=2, ensure_ascii=False, sort_keys=True), None

    # 走一遍整棵树，只留名单里的键
    hits = []

    def walk(node):
        if isinstance(node, dict):
            for k, v in node.items():
                if k in keys:
                    hits.append((k, v))
                walk(v)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(data)

    lines = []
    for k, v in hits:
        if isinstance(v, (dict, list)):
            val = json.dumps(v, ensure_ascii=False, sort_keys=True)
        elif v is None:
            val = "null"
        elif isinstance(v, bool):
            val = "true" if v else "false"
        else:
            val = str(v)
        lines.append(f"{k}: {val}")
    return "\n".join(lines), len(hits)


def _xml(content: bytes):
    root = ET.fromstring(content)
    ET.indent(root)
    return ET.tostring(root, encoding="unicode")


def _parse(r, content: bytes, sel=None, keys=None):
    # 看 Content-Type 决定怎么解。返回 (文本, 命中字段数)
    ct = r.headers.get("Content-Type", "").split(";")[0].strip().lower()

    if ct == "application/json" or ct.endswith("+json"):
        try:
            return _json(content, keys=keys)
        except (ValueError, UnicodeDecodeError):
            pass  # 说是 JSON 其实不是，往下当纯文本处理

    if ct in ("application/xml", "text/xml") or ct.endswith("+xml"):
        try:
            return _xml(content), None
        except ET.ParseError:
            pass

    if ct in ("text/html", "application/xhtml+xml"):
        return _html(content, sel), None

    # 服务器没给类型，看一眼开头像不像 HTML
    head = content[:512].lstrip().lower()
    if not ct and (
        head.startswith(b"<!doctype")
        or head.startswith(b"<html")
        or head.startswith(b"<head")
    ):
        return _html(content, sel), None

    if ct.startswith("image/") or ct in (
        "application/pdf",
        "application/octet-stream",
    ):
        # 二进制没法比文本，比哈希
        digest = hashlib.sha256(content).hexdigest()
        return f"[二进制] {len(content)} bytes sha256={digest}", None

    try:
        dammit = UnicodeDammit(content, is_html=False)
        text = dammit.unicode_markup or content.decode("utf-8", errors="replace")
    except Exception:  # noqa: BLE001 - 编码探测失败时退回 UTF-8
        text = content.decode("utf-8", errors="replace")
    # 有些接口给的是 text/plain，内容却是 JSON
    stripped = text.strip()
    if stripped[:1] in ("{", "["):
        try:
            return _json(content, raw=stripped, keys=keys)
        except ValueError:
            pass
    return text, None


def probe(
    url,
    sel=None,
    keys=None,
    *,
    etag: str | None = None,
    last_modified: str | None = None,
    timeout: int | None = None,
    allow_private: bool | None = None,
) -> dict:
    """抓一次并返回状态码、类型、文本。304 时 not_modified=True 且 text=None。"""
    settings = get_settings()
    headers = dict(HEADERS)
    if etag:
        headers["If-None-Match"] = etag
    if last_modified:
        headers["If-Modified-Since"] = last_modified

    r, content = _get(
        url,
        headers=headers,
        timeout=timeout or settings.fetch_timeout_seconds,
        allow_private=allow_private,
    )
    picked = split_keys(keys)
    ct = r.headers.get("Content-Type", "").split(";")[0].strip().lower()

    if r.status_code == 304:
        return {
            "status": 304,
            "content_type": ct,
            "chars": 0,
            "text": None,
            "keys": picked,
            "matched": None,
            "etag": r.headers.get("ETag") or etag,
            "last_modified": r.headers.get("Last-Modified") or last_modified,
            "not_modified": True,
        }

    r.raise_for_status()
    text, matched = _parse(r, content, sel, picked)
    return {
        "status": r.status_code,
        "content_type": ct,
        "chars": len(text),
        "text": text,
        "keys": picked,
        "matched": matched,
        "etag": r.headers.get("ETag"),
        "last_modified": r.headers.get("Last-Modified"),
        "not_modified": False,
    }


def fetch(url, sel=None, keys=None) -> str:
    """抓取并只返回纯文本。"""
    return probe(url, sel, keys)["text"]
