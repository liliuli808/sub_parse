"""Node URI parser, builder, mutator, and secret redactor.

Kept aligned with worker.js:
- Supports hysteria2 / hy2 (including host:start-end port hopping and ?mport=)
- Supports vless, trojan, and preserves arbitrary other URI schemes verbatim
- Properly strips/restores IPv6 brackets in hostnames
- Never prints raw passwords unless explicitly requested
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple
from urllib.parse import (
    parse_qsl,
    quote,
    unquote,
    urlencode,
    urlsplit,
    urlunsplit,
)

PORT_RANGE_RE = re.compile(
    r"^([a-zA-Z][a-zA-Z0-9+.-]*://[^/?#]+):(\d+)-(\d+)([/?#].*)?$"
)


def pw_hash(secret: str) -> str:
    """Short deterministic SHA-256 prefix for matching without leaking secrets."""
    if not secret:
        return ""
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()[:12]


def is_ipv6(host: str) -> bool:
    h = strip_brackets(host)
    return ":" in h


def strip_brackets(host: str) -> str:
    h = (host or "").strip()
    if h.startswith("[") and h.endswith("]"):
        return h[1:-1]
    return h


def format_host_for_uri(host: str) -> str:
    bare = strip_brackets(host)
    return f"[{bare}]" if ":" in bare else bare


def split_fragment(raw: str) -> Tuple[str, str]:
    idx = raw.find("#")
    if idx < 0:
        return raw, ""
    return raw[:idx], raw[idx + 1 :]


def decode_name(fragment: str) -> str:
    s = (fragment or "").lstrip("#")
    if not s:
        return ""
    try:
        return unquote(s)
    except Exception:
        return s


def redact_uri(raw: str) -> str:
    """Mask userinfo credentials in any proxy URI."""
    return re.sub(r"(://)[^/@\s]+(@)", r"\1***\2", raw or "")


@dataclass
class NodeEntry:
    raw: str
    body: str
    scheme: str
    userinfo: str
    host: str  # bare host (no IPv6 brackets)
    port: Optional[int]
    port_range: Optional[str]
    path: str
    query_pairs: List[Tuple[str, str]]
    name: str
    index: int = 0

    @property
    def protocol(self) -> str:
        s = self.scheme.lower()
        return "hysteria2" if s == "hy2" else s

    @property
    def password(self) -> str:
        if not self.userinfo:
            return ""
        # In hysteria2/trojan/vless, userinfo is password or uuid (or user:pass)
        if ":" in self.userinfo and self.protocol in ("hysteria2", "trojan"):
            # Could be user:pass or password containing colon
            return unquote(self.userinfo)
        return unquote(self.userinfo)

    @property
    def password_hash(self) -> str:
        return pw_hash(self.password)

    def get_param(self, key: str, default: Optional[str] = None) -> Optional[str]:
        kl = key.lower()
        for k, v in self.query_pairs:
            if k.lower() == kl:
                return v
        return default

    def to_uri(self) -> str:
        return self.raw

    def to_dict(self, show_secrets: bool = False) -> Dict[str, object]:
        d: Dict[str, object] = {
            "index": self.index,
            "name": self.name,
            "protocol": self.protocol,
            "host": self.host,
            "port": self.port,
            "ports": self.port_range or self.get_param("mport"),
            "sni": self.get_param("sni"),
            "insecure": (self.get_param("insecure") or self.get_param("allowInsecure") or "").lower()
            in ("1", "true"),
            "password_hash": self.password_hash,
            "uri": self.raw if show_secrets else redact_uri(self.raw),
        }
        return d


def parse_node(raw_line: str, index: int = 0) -> Optional[NodeEntry]:
    trimmed = (raw_line or "").strip()
    if not trimmed or "://" not in trimmed:
        return None

    body, frag = split_fragment(trimmed)
    name = decode_name(frag) or f"节点-{index + 1}"

    port_range = None
    normalized = body
    m = PORT_RANGE_RE.match(body)
    if m:
        port_range = f"{m.group(2)}-{m.group(3)}"
        normalized = f"{m.group(1)}:{m.group(2)}{m.group(4) or ''}"

    parsed = urlsplit(normalized)
    scheme = parsed.scheme.lower()
    if not scheme:
        return None

    # Extract raw userinfo / host / port cleanly (handles unencoded special chars)
    netloc = parsed.netloc
    if "@" in netloc:
        userinfo, hostport = netloc.rsplit("@", 1)
    else:
        userinfo, hostport = "", netloc

    host = ""
    port: Optional[int] = None
    if hostport.startswith("["):
        end = hostport.find("]")
        if end > 0:
            host = hostport[1:end]
            rest = hostport[end + 1 :]
            if rest.startswith(":") and rest[1:].isdigit():
                port = int(rest[1:])
        else:
            host = strip_brackets(hostport)
    elif ":" in hostport:
        h, p = hostport.rsplit(":", 1)
        host = h
        if p.isdigit():
            port = int(p)
        else:
            host = hostport
    else:
        host = hostport

    query_pairs = parse_qsl(parsed.query, keep_blank_values=True)
    return NodeEntry(
        raw=trimmed,
        body=body,
        scheme=scheme,
        userinfo=userinfo,
        host=strip_brackets(host),
        port=port,
        port_range=port_range,
        path=parsed.path or "",
        query_pairs=query_pairs,
        name=name,
        index=index,
    )


def parse_links(raw_text: str) -> List[NodeEntry]:
    entries: List[NodeEntry] = []
    for i, line in enumerate((raw_text or "").splitlines()):
        node = parse_node(line, index=len(entries))
        if node is not None:
            entries.append(node)
    return entries


def format_links(entries: List[NodeEntry]) -> str:
    return "\n".join(e.raw.strip() for e in entries if e.raw.strip())


def build_hysteria2_uri(
    host: str,
    port: int,
    password: str,
    name: str,
    *,
    sni: Optional[str] = "www.bing.com",
    insecure: bool = True,
    mport: Optional[str] = None,
    obfs: Optional[str] = None,
    obfs_password: Optional[str] = None,
    up: Optional[str] = None,
    down: Optional[str] = None,
) -> str:
    host_part = format_host_for_uri(host)
    auth = quote(password, safe="")
    params: List[Tuple[str, str]] = []
    if insecure:
        params.append(("insecure", "1"))
    if sni:
        params.append(("sni", sni))
    if mport:
        params.append(("mport", mport))
    if obfs and obfs_password:
        params.append(("obfs", obfs))
        params.append(("obfs-password", obfs_password))
    if up:
        params.append(("up", up))
    if down:
        params.append(("down", down))
    qs = urlencode(params)
    query_part = f"/?{qs}" if qs else "/"
    frag = quote(name, safe="")
    return f"hysteria2://{auth}@{host_part}:{port}{query_part}#{frag}"


def mutate_node(
    entry: NodeEntry,
    *,
    host: Optional[str] = None,
    port: Optional[int] = None,
    port_range: Optional[str] = None,
    password: Optional[str] = None,
    sni: Optional[str] = None,
    insecure: Optional[bool] = None,
    mport: Optional[str] = None,
    name: Optional[str] = None,
) -> NodeEntry:
    new_host = strip_brackets(host) if host is not None else entry.host
    new_port = port if port is not None else entry.port
    new_port_range = port_range if port_range is not None else entry.port_range
    new_userinfo = quote(password, safe="") if password is not None else entry.userinfo
    new_name = name if name is not None else entry.name

    pairs = list(entry.query_pairs)

    def set_q(key: str, val: Optional[str]) -> None:
        nonlocal pairs
        kl = key.lower()
        pairs = [(k, v) for (k, v) in pairs if k.lower() != kl]
        if val is not None and val != "":
            pairs.append((key, val))

    if sni is not None:
        set_q("sni", sni)
    if insecure is not None:
        pairs = [(k, v) for (k, v) in pairs if k.lower() not in ("insecure", "allowinsecure")]
        if insecure:
            pairs.append(("insecure", "1"))
    if mport is not None:
        set_q("mport", mport)

    host_str = format_host_for_uri(new_host)
    if new_port_range:
        port_str = f":{new_port_range}"
    elif new_port is not None:
        port_str = f":{new_port}"
    else:
        port_str = ""

    auth_str = f"{new_userinfo}@" if new_userinfo else ""
    path_str = entry.path if entry.path else ("/" if pairs else "")
    qs = urlencode(pairs)
    body = f"{entry.scheme}://{auth_str}{host_str}{port_str}{path_str}"
    if qs:
        body = f"{body}?{qs}"
    frag = quote(new_name, safe="")
    raw = f"{body}#{frag}" if new_name else body
    rebuilt = parse_node(raw, index=entry.index)
    assert rebuilt is not None
    return rebuilt
