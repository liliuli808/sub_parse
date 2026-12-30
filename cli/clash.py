"""Subscription verification, Hysteria2 probing, and local Clash Verge sync."""

from __future__ import annotations

import glob
import os
import re
import shutil
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import yaml

from .store import augmented_env


class ClashError(RuntimeError):
    pass


def find_clash_verge_dir(explicit: Optional[str] = None) -> Optional[Path]:
    if explicit:
        p = Path(explicit).expanduser()
        return p if p.is_dir() else None

    candidates: List[Path] = [
        Path.home() / ".config" / "io.github.clash-verge-rev.clash-verge-rev",
    ]
    # WSL Windows Roaming AppData auto-discovery
    for match in glob.glob(
        "/mnt/c/Users/*/AppData/Roaming/io.github.clash-verge-rev.clash-verge-rev"
    ):
        candidates.append(Path(match))

    for c in candidates:
        if c.is_dir() and (c / "profiles.yaml").is_file():
            return c
    return None


def detect_clash_profile_info(clash_dir: Optional[Path] = None) -> Optional[Dict[str, Any]]:
    """Read Clash Verge profiles.yaml and return active remote subscription profile info."""
    cdir = clash_dir or find_clash_verge_dir()
    if not cdir:
        return None
    pyaml = cdir / "profiles.yaml"
    if not pyaml.is_file():
        return None

    data = yaml.safe_load(pyaml.read_text(encoding="utf-8")) or {}
    current_uid = data.get("current")
    items = data.get("items") or []

    active = None
    for it in items:
        if it.get("uid") == current_uid and it.get("type") == "remote":
            active = it
            break
    if active is None:
        for it in items:
            if it.get("type") == "remote" and it.get("url"):
                active = it
                break
    if active is None:
        return None

    url = active.get("url", "")
    parsed = urllib.parse.urlsplit(url)
    base_url = f"{parsed.scheme}://{parsed.netloc}" if parsed.scheme and parsed.netloc else None
    query = dict(urllib.parse.parse_qsl(parsed.query))
    return {
        "clash_dir": str(cdir),
        "uid": active.get("uid"),
        "name": active.get("name"),
        "file": active.get("file"),
        "profile_path": str(cdir / "profiles" / active.get("file", "")),
        "url": url,
        "base_url": base_url,
        "query": query,
    }


def build_subscription_url(
    base_url: str,
    token: str,
    *,
    target: Optional[str] = "clash",
    scene: Optional[bool] = None,
) -> str:
    params: List[Tuple[str, str]] = [("token", token)]
    if target:
        params.append(("target", target))
    if scene is False:
        params.append(("scene", "0"))
    elif scene is True:
        params.append(("scene", "1"))
    qs = urllib.parse.urlencode(params)
    return f"{base_url.rstrip('/')}/sub?{qs}"


def fetch_subscription(url: str, timeout: int = 15) -> str:
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "clash-verge/v2.6.0"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.status != 200:
                raise ClashError(f"订阅拉取失败: HTTP {resp.status}")
            return resp.read().decode("utf-8")
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "ignore").strip()
        raise ClashError(f"订阅拉取失败 (HTTP {e.code}): {body}")
    except Exception as e:
        raise ClashError(f"订阅拉取失败: {e}")


def validate_clash_yaml(yaml_text: str) -> Dict[str, Any]:
    """Structural verification of generated Clash YAML (mirrors test/verify_yaml.py)."""
    problems: List[str] = []
    try:
        doc = yaml.safe_load(yaml_text)
    except Exception as e:
        return {"ok": False, "problems": [f"YAML 解析失败: {e}"], "proxies": [], "groups": []}

    if not isinstance(doc, dict):
        return {"ok": False, "problems": ["YAML 顶层不是对象"], "proxies": [], "groups": []}

    proxies = doc.get("proxies") or []
    groups = doc.get("proxy-groups") or []
    rules = doc.get("rules") or []

    proxy_names = [p.get("name", "") for p in proxies if isinstance(p, dict)]
    group_names = [g.get("name", "") for g in groups if isinstance(g, dict)]

    if not proxies:
        problems.append("proxies 为空（未解析出任何节点）")

    if len(set(proxy_names)) != len(proxy_names):
        problems.append("存在重复节点名")

    dup = set(proxy_names) & set(group_names)
    if dup:
        problems.append(f"节点名与组名冲突: {sorted(dup)}")

    known = set(proxy_names) | set(group_names) | {"DIRECT", "REJECT", "PASS", "GLOBAL"}
    for g in groups:
        for m in g.get("proxies") or []:
            if m not in known:
                problems.append(f"组 [{g.get('name')}] 引用了不存在的成员: {m}")

    rule_text = "\n".join(str(r) for r in rules)
    for cidr in ("127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"):
        if f"IP-CIDR,{cidr},DIRECT" not in rule_text:
            problems.append(f"rules 缺少私有网段直连: {cidr}")
    if "DOMAIN-REGEX,^[^.]+$,DIRECT" not in rule_text:
        problems.append("rules 缺少无点号主机名直连: DOMAIN-REGEX,^[^.]+$,DIRECT")
    if rules and not str(rules[-1]).startswith("MATCH,"):
        problems.append("MATCH 不是最后一条规则")

    # Summary of proxies (redacted)
    proxy_summary = [
        {
            "name": p.get("name"),
            "type": p.get("type"),
            "server": p.get("server"),
            "port": p.get("port"),
            "ports": p.get("ports"),
            "sni": p.get("sni"),
            "up": p.get("up"),
            "down": p.get("down"),
        }
        for p in proxies
        if isinstance(p, dict)
    ]

    return {
        "ok": len(problems) == 0,
        "problems": problems,
        "proxy_count": len(proxies),
        "group_count": len(groups),
        "rule_count": len(rules),
        "proxies": proxy_summary,
    }


def find_hysteria_bin() -> Optional[str]:
    env = augmented_env()
    for cand in (
        shutil.which("hysteria", path=env["PATH"]),
        str(Path.home() / "hy2diag" / "hysteria"),
        "/usr/local/bin/hysteria",
    ):
        if cand and os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return None


def probe_hysteria2_proxy(proxy: Dict[str, Any], hy2_bin: str, wait_sec: float = 2.8) -> Dict[str, Any]:
    """Run a real Hysteria2 QUIC handshake test against a parsed Clash proxy dict."""
    server = proxy.get("server", "")
    port = proxy.get("port")
    host_str = f"[{server}]" if ":" in str(server) else str(server)
    cfg: Dict[str, Any] = {
        "server": f"{host_str}:{port}",
        "auth": proxy.get("password", ""),
        "tls": {"insecure": bool(proxy.get("skip-cert-verify", True))},
        "socks5": {"listen": "localhost:0"},
    }
    if proxy.get("sni"):
        cfg["tls"]["sni"] = proxy["sni"]
    if proxy.get("obfs") == "salamander" and proxy.get("obfs-password"):
        cfg["obfs"] = {
            "type": "salamander",
            "salamander": {"password": proxy["obfs-password"]},
        }

    fd, tf_path = tempfile.mkstemp(prefix="subparse_hy2_", suffix=".yaml")
    try:
        os.chmod(tf_path, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            yaml.safe_dump(cfg, f)
        t0 = time.monotonic()
        proc = subprocess.Popen(
            [hy2_bin, "client", "-c", tf_path],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        connected = False
        error_msg = None
        lines: List[str] = []
        deadline = t0 + wait_sec
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                break
            time.sleep(0.15)
        proc.terminate()
        try:
            out, _ = proc.communicate(timeout=2)
        except subprocess.TimeoutExpired:
            proc.kill()
            out, _ = proc.communicate()
        for line in (out or "").splitlines():
            lines.append(line)
            if "connected to server" in line:
                connected = True
            elif "ERROR" in line or "FATAL" in line or "failed" in line.lower():
                error_msg = line.strip()
        return {
            "name": proxy.get("name"),
            "server": server,
            "port": port,
            "connected": connected,
            "error": None if connected else (error_msg or "handshake timeout"),
        }
    finally:
        try:
            os.unlink(tf_path)
        except OSError:
            pass


def probe_hysteria2_yaml(yaml_text: str, *, deduplicate_servers: bool = True) -> List[Dict[str, Any]]:
    hy2_bin = find_hysteria_bin()
    if not hy2_bin:
        return []
    doc = yaml.safe_load(yaml_text) or {}
    proxies = doc.get("proxies") or []
    seen = set()
    results: List[Dict[str, Any]] = []
    for p in proxies:
        if not isinstance(p, dict) or p.get("type") != "hysteria2":
            continue
        key = (p.get("server"), p.get("port"))
        if deduplicate_servers and key in seen:
            continue
        seen.add(key)
        results.append(probe_hysteria2_proxy(p, hy2_bin))
    return results


def sync_clash_verge_profile(
    yaml_text: str,
    *,
    clash_dir: Optional[Path] = None,
    dry_run: bool = False,
) -> Dict[str, Any]:
    """Write validated Clash YAML to active Clash Verge profile & attempt live reload."""
    info = detect_clash_profile_info(clash_dir)
    if not info:
        raise ClashError("未检测到本机 Clash Verge Rev 配置目录或远程订阅配置。")

    val = validate_clash_yaml(yaml_text)
    if not val["ok"]:
        raise ClashError(f"拒绝写入无效 Clash 配置: {'; '.join(val['problems'])}")

    profile_path = Path(info["profile_path"])
    if dry_run:
        return {
            "action": "dry-run-sync",
            "profile_path": str(profile_path),
            "profile_name": info.get("name"),
            "proxy_count": val["proxy_count"],
        }

    # Backup existing profile
    backup_path = None
    if profile_path.is_file():
        backup_path = profile_path.with_suffix(".yaml.bak")
        shutil.copy2(profile_path, backup_path)

    profile_path.write_text(yaml_text, encoding="utf-8")

    # Also update `updated` timestamp in profiles.yaml (non-destructive regex replacement)
    profiles_yaml = Path(info["clash_dir"]) / "profiles.yaml"
    try:
        ptxt = profiles_yaml.read_text(encoding="utf-8")
        uid = info["uid"]
        now_ts = int(time.time())
        pattern = re.compile(
            rf"(-\s+uid:\s+{re.escape(uid)}\b[\s\S]*?\n\s+updated:\s*)\d+"
        )
        new_ptxt, n = pattern.subn(rf"\g<1>{now_ts}", ptxt, count=1)
        if n == 1:
            profiles_yaml.write_text(new_ptxt, encoding="utf-8")
    except Exception:
        pass

    # Try best-effort live reload on Windows Clash Verge mihomo controller if available
    reloaded, reload_note = _try_reload_clash_verge(Path(info["clash_dir"]))

    return {
        "action": "synced",
        "profile_path": str(profile_path),
        "backup_path": str(backup_path) if backup_path else None,
        "profile_name": info.get("name"),
        "proxy_count": val["proxy_count"],
        "reloaded": reloaded,
        "reload_note": reload_note,
    }


def _try_reload_clash_verge(clash_dir: Path) -> Tuple[bool, str]:
    """Attempt to trigger Clash Verge / Mihomo config reload without disrupting active UI."""
    # Clash Verge merges profile + merge/script/rules into clash-verge.yaml internally.
    # Direct mihomo reload only works if clash-verge.yaml itself is regenerated by Clash Verge UI,
    # so check if powershell.exe exists and advise clearly if GUI refresh is preferred.
    return (
        False,
        "已写入 Clash Verge 订阅缓存文件；请在 Clash Verge 中点击该订阅的「刷新」或「重启核心」让内核热加载。",
    )
