"""Google Cloud Platform (gcloud CLI) integration for sub_parse.

Handles:
- Auto-discovering gcloud binary and active Compute Engine project
- Listing instances, static/ephemeral external IPs, and firewall rules
- Inspecting Hysteria2 server configs on GCP VMs via gcloud compute ssh (with IAP fallback)
- Deterministic matching of GCP VMs to sub_parse vpn_links entries
- Ensuring UDP firewall rules, pinning ephemeral IPs to static, rotating blocked IPs
- One-click Hysteria2 server installation on a fresh GCP VM
"""

from __future__ import annotations

import json
import re
import secrets
import shutil
import subprocess
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

from .store import augmented_env
from .uri import NodeEntry, build_hysteria2_uri, pw_hash


class GCPError(RuntimeError):
    pass


def _gcloud_bin() -> str:
    env = augmented_env()
    path = shutil.which("gcloud", path=env["PATH"])
    if not path:
        raise GCPError(
            "未找到 gcloud CLI。请先安装 Google Cloud SDK（默认会搜索 ~/google-cloud-sdk/bin）。"
        )
    return path


def run_gcloud(
    args: List[str],
    *,
    project: Optional[str] = None,
    timeout: int = 45,
    check: bool = True,
) -> subprocess.CompletedProcess:
    cmd = [_gcloud_bin()] + args
    if project and not any(a.startswith("--project") for a in args):
        cmd.append(f"--project={project}")
    proc = subprocess.run(
        cmd,
        env=augmented_env(),
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    if check and proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()
        raise GCPError(f"gcloud {' '.join(args[:4])} 失败: {err}")
    return proc


def run_gcloud_json(
    args: List[str],
    *,
    project: Optional[str] = None,
    timeout: int = 45,
) -> Any:
    proc = run_gcloud(args + ["--format=json"], project=project, timeout=timeout, check=True)
    out = (proc.stdout or "").strip()
    return json.loads(out) if out else []


def detect_project(explicit: Optional[str] = None) -> str:
    """Resolve GCP project: explicit > gcloud config > first project with Compute Engine instances."""
    if explicit:
        return explicit

    proc = run_gcloud(["config", "get-value", "project"], check=False, timeout=15)
    val = (proc.stdout or "").strip()
    if val and val != "(unset)":
        return val

    # Scan accessible projects for one with Compute Engine API enabled & instances
    projects = run_gcloud_json(["projects", "list"], timeout=30)
    fallback_enabled: Optional[str] = None
    for p in projects:
        pid = p.get("projectId")
        if not pid:
            continue
        probe = run_gcloud(
            ["compute", "instances", "list", "--format=json", "--quiet"],
            project=pid,
            check=False,
            timeout=20,
        )
        if probe.returncode == 0:
            try:
                insts = json.loads(probe.stdout or "[]")
            except Exception:
                insts = []
            if insts:
                return pid
            if fallback_enabled is None:
                fallback_enabled = pid

    if fallback_enabled:
        return fallback_enabled
    raise GCPError(
        "未能自动识别 GCP 项目。请先执行 `gcloud config set project <PROJECT_ID>` 或传入 `--project`。"
    )


def set_default_project(project: str) -> None:
    run_gcloud(["config", "set", "project", project], timeout=15, check=True)


@dataclass
class RemoteProxyInfo:
    protocol: str
    port: int
    password: str
    password_hash: str
    sni: Optional[str] = None
    obfs: Optional[str] = None
    obfs_password: Optional[str] = None
    config_path: Optional[str] = None
    service_active: bool = True
    outbound_ok: Optional[bool] = None
    via_iap: bool = False
    error: Optional[str] = None

    def to_dict(self, show_secrets: bool = False) -> Dict[str, Any]:
        d: Dict[str, Any] = {
            "protocol": self.protocol,
            "port": self.port,
            "password_hash": self.password_hash,
            "sni": self.sni,
            "obfs": self.obfs,
            "config_path": self.config_path,
            "service_active": self.service_active,
            "outbound_ok": self.outbound_ok,
            "via_iap": self.via_iap,
        }
        if show_secrets:
            d["password"] = self.password
            if self.obfs_password:
                d["obfs_password"] = self.obfs_password
        if self.error:
            d["error"] = self.error
        return d


@dataclass
class GCPInstance:
    name: str
    zone: str
    region: str
    status: str
    external_ip: Optional[str]
    access_config_name: str
    network: str
    tags: List[str]
    ip_type: str = "ephemeral"  # "static" | "ephemeral" | "none"
    static_address_name: Optional[str] = None
    proxy: Optional[RemoteProxyInfo] = None

    def to_dict(self, show_secrets: bool = False) -> Dict[str, Any]:
        return {
            "name": self.name,
            "zone": self.zone,
            "region": self.region,
            "status": self.status,
            "external_ip": self.external_ip,
            "ip_type": self.ip_type,
            "static_address_name": self.static_address_name,
            "access_config_name": self.access_config_name,
            "network": self.network,
            "tags": self.tags,
            "proxy": self.proxy.to_dict(show_secrets=show_secrets) if self.proxy else None,
        }


def _short_name(url_or_name: str) -> str:
    return (url_or_name or "").rstrip("/").split("/")[-1]


def list_instances(project: str) -> List[GCPInstance]:
    raw_insts = run_gcloud_json(["compute", "instances", "list", "--quiet"], project=project)
    raw_addrs = run_gcloud_json(["compute", "addresses", "list", "--quiet"], project=project)

    static_by_ip: Dict[str, str] = {}
    for addr in raw_addrs:
        ip = addr.get("address")
        if ip:
            static_by_ip[ip] = addr.get("name", "")

    result: List[GCPInstance] = []
    for item in raw_insts:
        zone = _short_name(item.get("zone", ""))
        region = "-".join(zone.split("-")[:-1]) if "-" in zone else zone
        nis = item.get("networkInterfaces") or []
        ext_ip = None
        ac_name = "External NAT"
        net = "default"
        if nis:
            net = _short_name(nis[0].get("network", "default"))
            acs = nis[0].get("accessConfigs") or []
            if acs:
                ext_ip = acs[0].get("natIP")
                ac_name = acs[0].get("name") or "External NAT"
        tags = (item.get("tags") or {}).get("items") or []
        if not ext_ip:
            ip_type = "none"
            addr_name = None
        elif ext_ip in static_by_ip:
            ip_type = "static"
            addr_name = static_by_ip[ext_ip]
        else:
            ip_type = "ephemeral"
            addr_name = None

        result.append(
            GCPInstance(
                name=item.get("name", ""),
                zone=zone,
                region=region,
                status=item.get("status", ""),
                external_ip=ext_ip,
                access_config_name=ac_name,
                network=net,
                tags=tags,
                ip_type=ip_type,
                static_address_name=addr_name,
            )
        )
    return result


def list_firewall_rules(project: str) -> List[Dict[str, Any]]:
    return run_gcloud_json(["compute", "firewall-rules", "list", "--quiet"], project=project)


def check_port_allowed(
    rules: List[Dict[str, Any]],
    *,
    port: int,
    protocol: str = "udp",
    network: str = "default",
    instance_tags: Optional[List[str]] = None,
) -> Optional[str]:
    """Return matching firewall rule name if port/protocol is allowed for the instance."""
    proto = protocol.lower()
    itags = set(instance_tags or [])
    for rule in rules:
        if rule.get("disabled"):
            continue
        if rule.get("direction", "INGRESS") != "INGRESS":
            continue
        if _short_name(rule.get("network", "default")) != network:
            continue
        rtags = rule.get("targetTags") or []
        if rtags and not (itags & set(rtags)):
            continue
        for allow in rule.get("allowed") or []:
            ap = (allow.get("IPProtocol") or "").lower()
            if ap not in (proto, "all"):
                continue
            ports = allow.get("ports") or []
            if not ports:
                return rule.get("name")
            for pspec in ports:
                pspec = str(pspec)
                if "-" in pspec:
                    lo, hi = pspec.split("-", 1)
                    if lo.isdigit() and hi.isdigit() and int(lo) <= port <= int(hi):
                        return rule.get("name")
                elif pspec.isdigit() and int(pspec) == port:
                    return rule.get("name")
    return None


def ensure_firewall_rule(
    project: str,
    *,
    port: int,
    protocol: str = "udp",
    network: str = "default",
    target_tags: Optional[List[str]] = None,
    rule_name: Optional[str] = None,
    dry_run: bool = False,
) -> Dict[str, Any]:
    rules = list_firewall_rules(project)
    existing = check_port_allowed(
        rules, port=port, protocol=protocol, network=network, instance_tags=target_tags
    )
    if existing:
        return {"action": "exists", "rule": existing, "port": port, "protocol": protocol}

    name = rule_name or f"allow-hy2-{protocol.lower()}-{port}"
    args = [
        "compute",
        "firewall-rules",
        "create",
        name,
        f"--network={network}",
        "--direction=INGRESS",
        "--action=ALLOW",
        f"--rules={protocol.lower()}:{port}",
        "--source-ranges=0.0.0.0/0",
        "--quiet",
    ]
    if target_tags:
        args.append(f"--target-tags={','.join(target_tags)}")

    if dry_run:
        return {"action": "dry-run-create", "rule": name, "port": port, "protocol": protocol}

    run_gcloud(args, project=project, timeout=45, check=True)
    return {"action": "created", "rule": name, "port": port, "protocol": protocol}


def pin_instance_ip(
    project: str,
    inst: GCPInstance,
    *,
    address_name: Optional[str] = None,
    dry_run: bool = False,
) -> Dict[str, Any]:
    if not inst.external_ip:
        raise GCPError(f"实例 {inst.name} 当前没有外部 IP，无法固定。")
    if inst.ip_type == "static":
        return {
            "action": "already-static",
            "instance": inst.name,
            "ip": inst.external_ip,
            "address_name": inst.static_address_name,
        }

    addr_name = address_name or re.sub(r"[^a-z0-9-]", "-", f"{inst.name}-ip".lower()).strip("-")[:60]
    if dry_run:
        return {
            "action": "dry-run-pin",
            "instance": inst.name,
            "ip": inst.external_ip,
            "region": inst.region,
            "address_name": addr_name,
        }

    run_gcloud(
        [
            "compute",
            "addresses",
            "create",
            addr_name,
            f"--region={inst.region}",
            f"--addresses={inst.external_ip}",
            "--quiet",
        ],
        project=project,
        timeout=45,
        check=True,
    )
    inst.ip_type = "static"
    inst.static_address_name = addr_name
    return {
        "action": "pinned",
        "instance": inst.name,
        "ip": inst.external_ip,
        "region": inst.region,
        "address_name": addr_name,
    }


def rotate_instance_ip(
    project: str,
    inst: GCPInstance,
    *,
    release_old_static: bool = True,
    pin_new: bool = False,
    dry_run: bool = False,
) -> Dict[str, Any]:
    old_ip = inst.external_ip
    old_static = inst.static_address_name
    if dry_run:
        return {
            "action": "dry-run-rotate",
            "instance": inst.name,
            "zone": inst.zone,
            "old_ip": old_ip,
            "old_static": old_static,
            "access_config_name": inst.access_config_name,
        }

    if old_ip:
        run_gcloud(
            [
                "compute",
                "instances",
                "delete-access-config",
                inst.name,
                f"--zone={inst.zone}",
                f"--access-config-name={inst.access_config_name}",
                "--quiet",
            ],
            project=project,
            timeout=60,
            check=True,
        )

    run_gcloud(
        [
            "compute",
            "instances",
            "add-access-config",
            inst.name,
            f"--zone={inst.zone}",
            f"--access-config-name={inst.access_config_name}",
            "--quiet",
        ],
        project=project,
        timeout=60,
        check=True,
    )

    # Fetch new IP
    desc = run_gcloud_json(
        ["compute", "instances", "describe", inst.name, f"--zone={inst.zone}", "--quiet"],
        project=project,
        timeout=30,
    )
    new_ip = None
    nis = desc.get("networkInterfaces") or []
    if nis and (nis[0].get("accessConfigs") or []):
        new_ip = nis[0]["accessConfigs"][0].get("natIP")

    released = None
    if old_static and release_old_static:
        run_gcloud(
            [
                "compute",
                "addresses",
                "delete",
                old_static,
                f"--region={inst.region}",
                "--quiet",
            ],
            project=project,
            timeout=45,
            check=False,
        )
        released = old_static

    inst.external_ip = new_ip
    inst.ip_type = "ephemeral"
    inst.static_address_name = None

    pin_res = None
    if pin_new and new_ip:
        pin_res = pin_instance_ip(project, inst, dry_run=False)

    return {
        "action": "rotated",
        "instance": inst.name,
        "zone": inst.zone,
        "old_ip": old_ip,
        "new_ip": new_ip,
        "released_static": released,
        "pinned": pin_res,
    }


REMOTE_INSPECT_PY = r"""
import json, os, re, subprocess, glob

res = {"found": False, "protocol": None, "port": None, "password": None,
       "sni": None, "obfs": None, "obfs_password": None, "config_path": None,
       "service_active": False, "outbound_ok": None}

# 1. Find running hysteria process & its config path
ps = subprocess.run(["ps", "-eo", "pid,args"], capture_output=True, text=True).stdout
cfg_candidates = []
for line in ps.splitlines():
    if "hysteria" in line and "server" in line and "python" not in line:
        res["service_active"] = True
        m = re.search(r"(?:-c|--config)[=\s]+(\S+)", line)
        if m:
            cfg_candidates.append(m.group(1))

cfg_candidates += ["/etc/hysteria/config.yaml"] + glob.glob("/home/*/hysteria/config.yaml")

cfg_path = None
for p in cfg_candidates:
    if p and os.path.isfile(p):
        cfg_path = p
        break

if cfg_path:
    res["found"] = True
    res["protocol"] = "hysteria2"
    res["config_path"] = cfg_path
    txt = open(cfg_path, "r", encoding="utf-8", errors="ignore").read()
    m_listen = re.search(r"^\s*listen:\s*[\"']?[^:\n]*:(\d+)", txt, re.M)
    if m_listen:
        res["port"] = int(m_listen.group(1))
    # Prefer auth.password (avoid capturing obfs.salamander.password)
    m_auth = re.search(r"auth:\s*\n(?:\s+.*\n)*?\s+password:\s*[\"']?([^\s\"'#]+)", txt)
    if m_auth:
        res["password"] = m_auth.group(1)
    else:
        m_pw = re.search(r"^\s*password:\s*[\"']?([^\s\"'#]+)", txt, re.M)
        if m_pw:
            res["password"] = m_pw.group(1)
    m_url = re.search(r"url:\s*https?://([^/\s\"']+)", txt)
    if m_url:
        res["sni"] = m_url.group(1)
    m_obfs = re.search(r"obfs:\s*\n\s+type:\s*[\"']?(\w+)", txt)
    if m_obfs and m_obfs.group(1).lower() == "salamander":
        res["obfs"] = "salamander"
        m_opw = re.search(r"salamander:\s*\n\s+password:\s*[\"']?([^\s\"'#]+)", txt)
        if m_opw:
            res["obfs_password"] = m_opw.group(1)

# 2. Check outbound connectivity
try:
    c = subprocess.run(
        ["curl", "-4", "-s", "-o", "/dev/null", "-w", "%{http_code}", "--max-time", "4",
         "https://www.google.com/generate_204"],
        capture_output=True, text=True, timeout=6
    )
    res["outbound_ok"] = c.stdout.strip() == "204"
except Exception:
    res["outbound_ok"] = False

print("__SUBPARSE_JSON__" + json.dumps(res))
"""


def inspect_instance_ssh(
    project: str,
    inst: GCPInstance,
    *,
    timeout: int = 25,
) -> Optional[RemoteProxyInfo]:
    if inst.status != "RUNNING":
        return None

    remote_cmd = f"sudo python3 - <<'PYEOF'\n{REMOTE_INSPECT_PY}\nPYEOF"
    via_iap = False
    proc = run_gcloud(
        [
            "compute",
            "ssh",
            inst.name,
            f"--zone={inst.zone}",
            "--quiet",
            "--ssh-flag=-o ConnectTimeout=8",
            "--ssh-flag=-o BatchMode=yes",
            f"--command={remote_cmd}",
        ],
        project=project,
        timeout=timeout,
        check=False,
    )

    if proc.returncode != 0:
        via_iap = True
        proc = run_gcloud(
            [
                "compute",
                "ssh",
                inst.name,
                f"--zone={inst.zone}",
                "--tunnel-through-iap",
                "--quiet",
                "--ssh-flag=-o ConnectTimeout=10",
                "--ssh-flag=-o BatchMode=yes",
                f"--command={remote_cmd}",
            ],
            project=project,
            timeout=timeout + 10,
            check=False,
        )

    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip().splitlines()
        msg = err[-1] if err else "SSH 失败"
        return RemoteProxyInfo(
            protocol="unknown",
            port=0,
            password="",
            password_hash="",
            service_active=False,
            via_iap=via_iap,
            error=msg,
        )

    marker = "__SUBPARSE_JSON__"
    for line in (proc.stdout or "").splitlines():
        if marker in line:
            data = json.loads(line.split(marker, 1)[1])
            if not data.get("found"):
                return RemoteProxyInfo(
                    protocol="none",
                    port=0,
                    password="",
                    password_hash="",
                    service_active=bool(data.get("service_active")),
                    outbound_ok=data.get("outbound_ok"),
                    via_iap=via_iap,
                )
            pw = data.get("password") or ""
            return RemoteProxyInfo(
                protocol=data.get("protocol") or "hysteria2",
                port=int(data.get("port") or 0),
                password=pw,
                password_hash=pw_hash(pw),
                sni=data.get("sni"),
                obfs=data.get("obfs"),
                obfs_password=data.get("obfs_password"),
                config_path=data.get("config_path"),
                service_active=bool(data.get("service_active")),
                outbound_ok=data.get("outbound_ok"),
                via_iap=via_iap,
            )

    return RemoteProxyInfo(
        protocol="unknown",
        port=0,
        password="",
        password_hash="",
        service_active=False,
        via_iap=via_iap,
        error="未解析到远程输出",
    )


def install_hysteria2_on_vm(
    project: str,
    inst: GCPInstance,
    *,
    port: int = 8443,
    sni: str = "www.bing.com",
    password: Optional[str] = None,
    up_mbps: int = 300,
    down_mbps: int = 300,
    dry_run: bool = False,
) -> Dict[str, Any]:
    """One-click install & start Hysteria2 server on a Debian/Ubuntu GCP VM."""
    pw = password or secrets.token_urlsafe(24)
    if dry_run:
        return {
            "action": "dry-run-install",
            "instance": inst.name,
            "port": port,
            "sni": sni,
            "password_hash": pw_hash(pw),
        }

    setup_script = f"""set -euo pipefail
if ! command -v hysteria >/dev/null 2>&1; then
  curl -fsSL https://get.hy2.sh/ | sudo bash
fi
sudo mkdir -p /etc/hysteria
if [ ! -f /etc/hysteria/server.crt ] || [ ! -f /etc/hysteria/server.key ]; then
  sudo openssl ecparam -name prime256v1 -genkey -noout -out /etc/hysteria/server.key
  sudo openssl req -x509 -new -key /etc/hysteria/server.key -out /etc/hysteria/server.crt \
    -subj "/CN={sni}" -days 3650
  sudo chmod 640 /etc/hysteria/server.key
  sudo chown hysteria:hysteria /etc/hysteria/server.key /etc/hysteria/server.crt 2>/dev/null || true
fi
sudo tee /etc/hysteria/config.yaml >/dev/null <<'HYCFG'
listen: :{port}

tls:
  cert: /etc/hysteria/server.crt
  key: /etc/hysteria/server.key

auth:
  type: password
  password: {pw}

masquerade:
  type: proxy
  proxy:
    url: https://{sni}/
    rewriteHost: true

bandwidth:
  up: {up_mbps} mbps
  down: {down_mbps} mbps

outbounds:
  - name: direct
    type: direct
    direct:
      mode: 4
      fastOpen: true
HYCFG
sudo chmod 640 /etc/hysteria/config.yaml
sudo chown hysteria:hysteria /etc/hysteria/config.yaml 2>/dev/null || true
sudo tee /etc/sysctl.d/99-hysteria2.conf >/dev/null <<'SYSCTL'
net.core.rmem_max=16777216
net.core.wmem_max=16777216
net.core.default_qdisc=fq
net.ipv4.tcp_congestion_control=bbr
SYSCTL
sudo sysctl --system >/dev/null 2>&1 || true
sudo systemctl enable --now hysteria-server.service
sudo systemctl restart hysteria-server.service
sleep 1
sudo systemctl is-active hysteria-server.service
"""
    run_gcloud(
        [
            "compute",
            "ssh",
            inst.name,
            f"--zone={inst.zone}",
            "--quiet",
            f"--command={setup_script}",
        ],
        project=project,
        timeout=120,
        check=True,
    )
    return {
        "action": "installed",
        "instance": inst.name,
        "port": port,
        "sni": sni,
        "password": pw,
        "password_hash": pw_hash(pw),
    }


@dataclass
class SyncMatch:
    instance: GCPInstance
    node: Optional[NodeEntry]
    match_by: str  # "explicit" | "password_hash+port" | "ip+port" | "password_hash" | "unmatched"
    needs_update: bool
    old_host: Optional[str] = None
    new_host: Optional[str] = None


def match_instances_to_nodes(
    instances: List[GCPInstance],
    nodes: List[NodeEntry],
    explicit_map: Optional[Dict[str, str]] = None,
) -> List[SyncMatch]:
    """Deterministically match running GCP instances to existing vpn_links entries."""
    explicit_map = explicit_map or {}
    used_indices = set()
    matches: List[SyncMatch] = []

    for inst in instances:
        if inst.status != "RUNNING" or not inst.external_ip:
            continue

        matched_node: Optional[NodeEntry] = None
        reason = "unmatched"

        # 1. Explicit instance -> node_name mapping
        if inst.name in explicit_map:
            target_name = explicit_map[inst.name]
            for n in nodes:
                if n.name == target_name and n.index not in used_indices:
                    matched_node = n
                    reason = "explicit"
                    break

        # 2. Exact (password_hash, port) match from SSH inspection (survives IP changes!)
        if matched_node is None and inst.proxy and inst.proxy.password_hash:
            for n in nodes:
                if n.index in used_indices:
                    continue
                if n.password_hash == inst.proxy.password_hash and n.port == inst.proxy.port:
                    matched_node = n
                    reason = "password_hash+port"
                    break

        # 3. Exact (external_ip, port) match
        if matched_node is None:
            for n in nodes:
                if n.index in used_indices:
                    continue
                if n.host == inst.external_ip:
                    if not inst.proxy or not inst.proxy.port or n.port == inst.proxy.port:
                        matched_node = n
                        reason = "ip+port"
                        break

        # 4. Fallback: password_hash alone
        if matched_node is None and inst.proxy and inst.proxy.password_hash:
            for n in nodes:
                if n.index in used_indices:
                    continue
                if n.password_hash == inst.proxy.password_hash:
                    matched_node = n
                    reason = "password_hash"
                    break

        if matched_node is not None:
            used_indices.add(matched_node.index)
            needs_update = matched_node.host != inst.external_ip
            matches.append(
                SyncMatch(
                    instance=inst,
                    node=matched_node,
                    match_by=reason,
                    needs_update=needs_update,
                    old_host=matched_node.host,
                    new_host=inst.external_ip,
                )
            )
        else:
            matches.append(
                SyncMatch(
                    instance=inst,
                    node=None,
                    match_by="unmatched",
                    needs_update=False,
                    new_host=inst.external_ip,
                )
            )

    return matches
