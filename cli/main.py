"""SubLink Pro (sub_parse) CLI — AI-friendly one-click GCP + Clash subscription tool."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import __version__
from .clash import (
    ClashError,
    build_subscription_url,
    detect_clash_profile_info,
    fetch_subscription,
    find_clash_verge_dir,
    probe_hysteria2_yaml,
    sync_clash_verge_profile,
    validate_clash_yaml,
)
from .gcp import (
    GCPError,
    GCPInstance,
    check_port_allowed,
    detect_project,
    ensure_firewall_rule,
    inspect_instance_ssh,
    install_hysteria2_on_vm,
    list_firewall_rules,
    list_instances,
    match_instances_to_nodes,
    pin_instance_ip,
    rotate_instance_ip,
    set_default_project,
)
from .store import (
    HttpAdminStore,
    StoreError,
    WranglerKVStore,
    find_repo_root,
    load_local_config,
    save_local_config,
)
from .uri import (
    NodeEntry,
    build_hysteria2_uri,
    format_links,
    mutate_node,
    parse_links,
    parse_node,
    redact_uri,
)


def _mask_token(token: Optional[str], show_secrets: bool = False) -> str:
    if not token:
        return "(unset)"
    if show_secrets:
        return token
    if len(token) <= 8:
        return "***"
    return f"{token[:4]}...{token[-4:]}"


def _resolve_base_url(args: argparse.Namespace) -> Optional[str]:
    if getattr(args, "base_url", None):
        return args.base_url.rstrip("/")
    env_url = os.environ.get("SUBPARSE_BASE_URL") or os.environ.get("SUBPARSE_URL")
    if env_url:
        return env_url.rstrip("/")
    cfg = load_local_config()
    if cfg.get("base_url"):
        return str(cfg["base_url"]).rstrip("/")
    info = detect_clash_profile_info(
        find_clash_verge_dir(getattr(args, "clash_dir", None))
    )
    if info and info.get("base_url"):
        return str(info["base_url"]).rstrip("/")
    return None


def _resolve_project(args: argparse.Namespace) -> str:
    explicit = (
        getattr(args, "project", None)
        or os.environ.get("SUBPARSE_GCP_PROJECT")
        or load_local_config().get("gcp_project")
    )
    return detect_project(str(explicit) if explicit else None)


def _build_store(args: argparse.Namespace):
    backend = getattr(args, "backend", None) or os.environ.get("SUBPARSE_BACKEND") or "wrangler"
    if backend == "http":
        base_url = _resolve_base_url(args)
        password = getattr(args, "admin_password", None) or os.environ.get("SUBPARSE_ADMIN_PASSWORD")
        if not base_url or not password:
            raise StoreError("HTTP 模式需要提供 --base-url 和 --admin-password（或设置环境变量）。")
        return HttpAdminStore(base_url, password)
    repo_dir = find_repo_root(getattr(args, "repo_dir", None))
    remote = not getattr(args, "local_kv", False)
    return WranglerKVStore(repo_dir=repo_dir, binding="sub", remote=remote)


def _parse_map_args(map_list: Optional[List[str]]) -> Dict[str, str]:
    mapping: Dict[str, str] = {}
    for item in map_list or []:
        if "=" not in item:
            raise ValueError(f"--map 参数格式应为 instance=node_name，收到: {item}")
        k, v = item.split("=", 1)
        mapping[k.strip()] = v.strip()
    return mapping


def _find_instance(instances: List[GCPInstance], name: str, zone: Optional[str] = None) -> GCPInstance:
    matched = [i for i in instances if i.name == name and (not zone or i.zone == zone)]
    if not matched:
        avail = ", ".join(f"{i.name}({i.zone})" for i in instances) or "(无)"
        raise GCPError(f"未找到 GCP 实例 '{name}'。当前可用实例: {avail}")
    if len(matched) > 1:
        zones = ", ".join(i.zone for i in matched)
        raise GCPError(f"找到多个同名实例 '{name}'，请用 --zone 指定 ({zones})。")
    return matched[0]


def _find_node_index(nodes: List[NodeEntry], target: str) -> int:
    # 1. Exact name
    for i, n in enumerate(nodes):
        if n.name == target:
            return i
    # 2. Exact host IP
    host_matches = [i for i, n in enumerate(nodes) if n.host == target]
    if len(host_matches) == 1:
        return host_matches[0]
    if len(host_matches) > 1:
        names = ", ".join(nodes[i].name for i in host_matches)
        raise ValueError(f"有多个节点匹配主机 {target} ({names})，请改用精确节点名称。")
    # 3. 1-based numeric index
    if target.isdigit():
        idx = int(target) - 1
        if 0 <= idx < len(nodes):
            return idx
    raise ValueError(f"未找到节点 '{target}'。")


def _output(args: argparse.Namespace, payload: Dict[str, Any], human_lines: List[str]) -> None:
    if getattr(args, "json", False):
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        for line in human_lines:
            print(line)


# ---------------------------------------------------------------------------
# Command Handlers
# ---------------------------------------------------------------------------


def cmd_list(args: argparse.Namespace) -> int:
    store = _build_store(args)
    nodes = parse_links(store.get_links())
    show_secrets = getattr(args, "show_secrets", False)
    payload = {
        "ok": True,
        "backend": store.backend_name,
        "count": len(nodes),
        "nodes": [n.to_dict(show_secrets=show_secrets) for n in nodes],
    }
    lines = [f"SubLink Pro 节点列表 ({len(nodes)} 个) [{store.backend_name}]"]
    for n in nodes:
        extra = []
        if n.port_range or n.get_param("mport"):
            extra.append(f"ports={n.port_range or n.get_param('mport')}")
        if n.get_param("sni"):
            extra.append(f"sni={n.get_param('sni')}")
        extra_str = ("  " + " ".join(extra)) if extra else ""
        lines.append(
            f"  [{n.index + 1}] {n.name:<16} {n.protocol:<10} {n.host}:{n.port or '-'}{extra_str}"
        )
        if getattr(args, "raw", False):
            lines.append(f"      {n.raw if show_secrets else redact_uri(n.raw)}")
    _output(args, payload, lines)
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    store = _build_store(args)
    show_secrets = getattr(args, "show_secrets", False)
    nodes = parse_links(store.get_links())
    token = store.get_sub_token()
    base_url = _resolve_base_url(args)
    clash_info = detect_clash_profile_info(find_clash_verge_dir(getattr(args, "clash_dir", None)))

    gcp_data: Dict[str, Any] = {"enabled": not args.no_gcp}
    drift: List[Dict[str, Any]] = []

    if not args.no_gcp:
        try:
            project = _resolve_project(args)
            instances = list_instances(project)
            if not args.no_ssh:
                for inst in instances:
                    if inst.status == "RUNNING":
                        inst.proxy = inspect_instance_ssh(project, inst)
            matches = match_instances_to_nodes(instances, nodes)
            gcp_data["project"] = project
            gcp_data["instances"] = [i.to_dict(show_secrets=show_secrets) for i in instances]
            for m in matches:
                if m.needs_update and m.node:
                    drift.append(
                        {
                            "node_name": m.node.name,
                            "instance": m.instance.name,
                            "zone": m.instance.zone,
                            "match_by": m.match_by,
                            "old_ip": m.old_host,
                            "new_ip": m.new_host,
                        }
                    )
        except Exception as e:
            gcp_data["error"] = str(e)

    payload = {
        "ok": True,
        "backend": store.backend_name,
        "base_url": base_url,
        "token": _mask_token(token, show_secrets=show_secrets),
        "node_count": len(nodes),
        "nodes": [n.to_dict(show_secrets=show_secrets) for n in nodes],
        "clash_verge": {
            "detected": clash_info is not None,
            "profile_path": clash_info.get("profile_path") if clash_info else None,
            "profile_name": clash_info.get("name") if clash_info else None,
        },
        "gcp": gcp_data,
        "drift": drift,
    }

    lines = [
        f"Backend : {store.backend_name}",
        f"Base URL: {base_url or '(未配置，可通过 --base-url 或 Clash Verge 自动识别)'}",
        f"Token   : {_mask_token(token, show_secrets=show_secrets)}",
        f"Clash   : {clash_info['profile_path'] if clash_info else '(未检测到本机 Clash Verge)'}",
        "",
        f"订阅节点 ({len(nodes)} 个):",
    ]
    for n in nodes:
        lines.append(f"  [{n.index + 1}] {n.name:<16} {n.protocol:<10} {n.host}:{n.port or '-'}  pw#{n.password_hash}")

    if not args.no_gcp:
        lines.append("")
        if "error" in gcp_data:
            lines.append(f"GCP 检查跳过/失败: {gcp_data['error']}")
        else:
            lines.append(f"GCP 实例 (project={gcp_data['project']}):")
            for inst in gcp_data["instances"]:
                p = inst.get("proxy")
                p_str = (
                    f"{p['protocol']}:{p['port']} pw#{p['password_hash']} active={p['service_active']}"
                    if p and p.get("protocol") not in (None, "none", "unknown")
                    else (p.get("error") if p and p.get("error") else "无代理或未 SSH 检查")
                )
                lines.append(
                    f"  - {inst['name']} ({inst['zone']}) [{inst['status']}] "
                    f"{inst['external_ip'] or '-'} ({inst['ip_type']}) | {p_str}"
                )
            lines.append("")
            if drift:
                lines.append(f"发现 {len(drift)} 处 IP 漂移（运行 `subparse apply` 一键修复）:")
                for d in drift:
                    lines.append(
                        f"  ! {d['node_name']}: {d['old_ip']} -> {d['new_ip']} "
                        f"(匹配方式: {d['match_by']}, 实例: {d['instance']})"
                    )
            else:
                lines.append("GCP 节点状态: 全部同步，无漂移 ✔")

    _output(args, payload, lines)
    if getattr(args, "check", False) and drift:
        return 2
    return 0


def cmd_add(args: argparse.Namespace) -> int:
    store = _build_store(args)
    nodes = parse_links(store.get_links())

    if args.uri:
        new_node = parse_node(args.uri, index=len(nodes))
        if not new_node:
            raise ValueError("无法解析提供的节点 URI。")
        if args.name:
            new_node = mutate_node(new_node, name=args.name)
    else:
        if not (args.host and args.port and args.password and args.name):
            raise ValueError("未提供 URI 时，必须同时指定 --name --host --port --password。")
        uri = build_hysteria2_uri(
            host=args.host,
            port=args.port,
            password=args.password,
            name=args.name,
            sni=args.sni,
            insecure=args.insecure,
            mport=args.mport,
        )
        new_node = parse_node(uri, index=len(nodes))
        assert new_node is not None

    action = "added"
    existing_idx = next((i for i, n in enumerate(nodes) if n.name == new_node.name), None)
    if existing_idx is not None:
        if not args.upsert:
            raise ValueError(f"节点 '{new_node.name}' 已存在（加 --upsert 可覆盖更新）。")
        nodes[existing_idx] = new_node
        action = "updated"
    else:
        nodes.append(new_node)

    if not args.dry_run:
        store.put_links(format_links(nodes), backup=not args.no_backup)

    payload = {
        "ok": True,
        "dry_run": args.dry_run,
        "action": f"dry-run-{action}" if args.dry_run else action,
        "node": new_node.to_dict(show_secrets=args.show_secrets),
        "total_nodes": len(nodes),
    }
    _output(
        args,
        payload,
        [
            f"{'[DRY-RUN] ' if args.dry_run else ''}{action}: {new_node.name} -> {new_node.host}:{new_node.port}"
        ],
    )
    return 0


def cmd_update(args: argparse.Namespace) -> int:
    store = _build_store(args)
    nodes = parse_links(store.get_links())
    idx = _find_node_index(nodes, args.target)
    old = nodes[idx]

    insecure_val: Optional[bool] = None
    if args.insecure:
        insecure_val = True
    elif args.no_insecure:
        insecure_val = False

    updated = mutate_node(
        old,
        host=args.host,
        port=args.port,
        port_range=args.port_range,
        password=args.password,
        sni=args.sni,
        insecure=insecure_val,
        mport=args.mport,
        name=args.rename,
    )
    nodes[idx] = updated

    if not args.dry_run:
        store.put_links(format_links(nodes), backup=not args.no_backup)

    payload = {
        "ok": True,
        "dry_run": args.dry_run,
        "before": old.to_dict(show_secrets=args.show_secrets),
        "after": updated.to_dict(show_secrets=args.show_secrets),
    }
    _output(
        args,
        payload,
        [
            f"{'[DRY-RUN] ' if args.dry_run else ''}已更新 {old.name}: "
            f"{old.host}:{old.port} -> {updated.name} ({updated.host}:{updated.port})"
        ],
    )
    return 0


def cmd_remove(args: argparse.Namespace) -> int:
    store = _build_store(args)
    nodes = parse_links(store.get_links())
    idx = _find_node_index(nodes, args.target)
    removed = nodes.pop(idx)

    if not args.dry_run:
        store.put_links(format_links(nodes), backup=not args.no_backup)

    payload = {
        "ok": True,
        "dry_run": args.dry_run,
        "removed": removed.to_dict(show_secrets=args.show_secrets),
        "remaining": len(nodes),
    }
    _output(
        args,
        payload,
        [
            f"{'[DRY-RUN] ' if args.dry_run else ''}已删除节点: {removed.name} ({removed.host}:{removed.port})，剩余 {len(nodes)} 个"
        ],
    )
    return 0


def cmd_rollback(args: argparse.Namespace) -> int:
    store = _build_store(args)
    backup = store.get_backup_links()
    if backup is None:
        raise StoreError("KV 中未找到 vpn_links_backup 备份。")
    nodes = parse_links(backup)
    if not args.dry_run:
        store.put_links(backup, backup=False)
    payload = {
        "ok": True,
        "dry_run": args.dry_run,
        "restored_count": len(nodes),
        "nodes": [n.to_dict(show_secrets=args.show_secrets) for n in nodes],
    }
    _output(
        args,
        payload,
        [f"{'[DRY-RUN] ' if args.dry_run else ''}已从 vpn_links_backup 恢复 {len(nodes)} 个节点。"],
    )
    return 0


def cmd_sub_url(args: argparse.Namespace) -> int:
    store = _build_store(args)
    base_url = _resolve_base_url(args)
    if not base_url:
        raise ClashError("未识别到订阅域名，请传 --base-url https://你的域名")
    token = store.get_sub_token()
    if not token:
        raise StoreError("KV 中未配置 sub_token，请先访问 /admin 生成。")

    show = args.show_secrets
    tok_display = token if show else _mask_token(token, show_secrets=False)
    clash_url = build_subscription_url(
        base_url, tok_display, target="clash", scene=False if args.no_scene else None
    )
    plain_url = build_subscription_url(
        base_url, tok_display, target=None, scene=False if args.no_scene else None
    )
    payload = {
        "ok": True,
        "base_url": base_url,
        "masked": not show,
        "clash_url": clash_url,
        "base64_url": plain_url,
    }
    lines = [
        f"Clash 订阅 : {clash_url}",
        f"Base64 订阅: {plain_url}",
    ]
    if not show:
        lines.append("（已脱敏；加 --show-secrets 可显示完整 token）")
    _output(args, payload, lines)
    return 0


def _fetch_and_verify(
    store,
    base_url: str,
    *,
    scene: Optional[bool] = None,
    test_hy2: bool = False,
) -> Dict[str, Any]:
    token = store.get_sub_token()
    if not token:
        raise StoreError("KV 中未配置 sub_token，无法拉取线上订阅。")
    url = build_subscription_url(base_url, token, target="clash", scene=scene)
    yaml_text = fetch_subscription(url)
    val = validate_clash_yaml(yaml_text)
    probes = probe_hysteria2_yaml(yaml_text) if test_hy2 else []
    return {
        "yaml_text": yaml_text,
        "validation": val,
        "hy2_probes": probes,
    }


def cmd_verify(args: argparse.Namespace) -> int:
    store = _build_store(args)
    base_url = _resolve_base_url(args)
    if not base_url:
        raise ClashError("未识别到订阅域名，请传 --base-url https://你的域名")

    scene = False if args.no_scene else None
    res = _fetch_and_verify(store, base_url, scene=scene, test_hy2=args.test_hy2)
    val = res["validation"]
    probes = res["hy2_probes"]

    all_ok = val["ok"] and all(p["connected"] for p in probes)
    payload = {
        "ok": all_ok,
        "base_url": base_url,
        "validation": val,
        "hy2_probes": probes,
    }
    lines = [
        f"线上订阅校验 ({base_url}): {'通过 ✔' if val['ok'] else '失败 ✘'}",
        f"  节点数={val.get('proxy_count', 0)}  组数={val.get('group_count', 0)}  规则数={val.get('rule_count', 0)}",
    ]
    for prob in val.get("problems") or []:
        lines.append(f"  ✘ {prob}")
    if probes:
        lines.append("")
        lines.append("Hysteria2 实测握手:")
        for p in probes:
            mark = "✔" if p["connected"] else "✘"
            err = "" if p["connected"] else f" ({p['error']})"
            lines.append(f"  {mark} {p['name']:<20} {p['server']}:{p['port']}{err}")
    _output(args, payload, lines)
    return 0 if all_ok else 1


def cmd_clash_sync(args: argparse.Namespace) -> int:
    store = _build_store(args)
    cdir = find_clash_verge_dir(getattr(args, "clash_dir", None))
    info = detect_clash_profile_info(cdir)
    base_url = _resolve_base_url(args)
    if not base_url:
        raise ClashError("未识别到订阅域名，请传 --base-url https://你的域名")

    # Preserve existing profile's scene query unless overridden
    scene: Optional[bool] = None
    if getattr(args, "no_scene", False):
        scene = False
    elif getattr(args, "scene", False):
        scene = True
    elif info and info.get("query", {}).get("scene") in ("0", "off", "false", "no"):
        scene = False

    res = _fetch_and_verify(store, base_url, scene=scene, test_hy2=False)
    sync_res = sync_clash_verge_profile(res["yaml_text"], clash_dir=cdir, dry_run=args.dry_run)
    payload = {"ok": True, "sync": sync_res, "validation": res["validation"]}
    lines = [
        f"{'[DRY-RUN] ' if args.dry_run else ''}Clash Verge 同步完成: {sync_res['profile_path']} ({sync_res['proxy_count']} 节点)",
    ]
    if sync_res.get("reload_note"):
        lines.append(f"  提示: {sync_res['reload_note']}")
    _output(args, payload, lines)
    return 0


def cmd_gcp_init_project(args: argparse.Namespace) -> int:
    project = args.project_id or detect_project()
    set_default_project(project)
    cfg = load_local_config()
    cfg["gcp_project"] = project
    base_url = _resolve_base_url(args)
    if base_url:
        cfg["base_url"] = base_url
    cfg_path = save_local_config(cfg)
    payload = {"ok": True, "gcp_project": project, "base_url": cfg.get("base_url"), "config_path": str(cfg_path)}
    _output(
        args,
        payload,
        [f"已设置默认 GCP 项目: {project}（同时保存至 {cfg_path}）"],
    )
    return 0


def cmd_gcp_discover(args: argparse.Namespace) -> int:
    project = _resolve_project(args)
    instances = list_instances(project)
    rules = list_firewall_rules(project)

    if not args.no_ssh:
        for inst in instances:
            if inst.status == "RUNNING":
                inst.proxy = inspect_instance_ssh(project, inst)

    out_insts = []
    for inst in instances:
        d = inst.to_dict(show_secrets=args.show_secrets)
        if inst.proxy and inst.proxy.port:
            d["firewall_rule"] = check_port_allowed(
                rules,
                port=inst.proxy.port,
                protocol="udp",
                network=inst.network,
                instance_tags=inst.tags,
            )
        out_insts.append(d)

    payload = {"ok": True, "project": project, "instances": out_insts}
    lines = [f"GCP Compute 实例 (project={project}, 共 {len(out_insts)} 台):"]
    for d in out_insts:
        p = d.get("proxy")
        p_info = (
            f"{p['protocol']}:{p['port']} sni={p.get('sni') or '-'} pw#{p['password_hash']} "
            f"active={p['service_active']} outbound={p.get('outbound_ok')} fw={d.get('firewall_rule') or 'MISSING'}"
            if p and p.get("protocol") not in (None, "none", "unknown")
            else (p.get("error") if p and p.get("error") else "未检测到代理")
        )
        lines.append(
            f"  - {d['name']} ({d['zone']}) [{d['status']}] {d['external_ip'] or '-'} ({d['ip_type']})"
        )
        lines.append(f"      {p_info}")
    _output(args, payload, lines)
    return 0


def _do_gcp_sync(
    store,
    project: str,
    *,
    use_ssh: bool = True,
    add_missing: bool = False,
    pin_ip: bool = False,
    explicit_map: Optional[Dict[str, str]] = None,
    dry_run: bool = False,
    backup: bool = True,
) -> Dict[str, Any]:
    nodes = parse_links(store.get_links())
    instances = list_instances(project)
    if use_ssh:
        for inst in instances:
            if inst.status == "RUNNING":
                inst.proxy = inspect_instance_ssh(project, inst)

    matches = match_instances_to_nodes(instances, nodes, explicit_map=explicit_map)
    changes: List[Dict[str, Any]] = []
    pinned: List[Dict[str, Any]] = []
    firewalls: List[Dict[str, Any]] = []
    changed = False

    for m in matches:
        inst = m.instance
        if pin_ip and inst.external_ip:
            pinned.append(pin_instance_ip(project, inst, dry_run=dry_run))

        if inst.proxy and inst.proxy.port:
            firewalls.append(
                ensure_firewall_rule(
                    project,
                    port=inst.proxy.port,
                    protocol="udp",
                    network=inst.network,
                    target_tags=inst.tags or None,
                    dry_run=dry_run,
                )
            )

        if m.node is not None:
            if m.needs_update and inst.external_ip:
                updated = mutate_node(m.node, host=inst.external_ip)
                nodes[m.node.index] = updated
                changed = True
                changes.append(
                    {
                        "action": "dry-run-update" if dry_run else "updated",
                        "node_name": m.node.name,
                        "instance": inst.name,
                        "zone": inst.zone,
                        "match_by": m.match_by,
                        "old_ip": m.old_host,
                        "new_ip": inst.external_ip,
                    }
                )
            else:
                changes.append(
                    {
                        "action": "unchanged",
                        "node_name": m.node.name,
                        "instance": inst.name,
                        "zone": inst.zone,
                        "match_by": m.match_by,
                        "ip": inst.external_ip,
                    }
                )
        elif add_missing and inst.proxy and inst.proxy.password and inst.proxy.port and inst.external_ip:
            node_name = f"GCP-{inst.region}"
            # Ensure unique name
            existing_names = {n.name for n in nodes}
            if node_name in existing_names:
                node_name = f"GCP-{inst.name}"
            uri = build_hysteria2_uri(
                host=inst.external_ip,
                port=inst.proxy.port,
                password=inst.proxy.password,
                name=node_name,
                sni=inst.proxy.sni or "www.bing.com",
                insecure=True,
                obfs=inst.proxy.obfs,
                obfs_password=inst.proxy.obfs_password,
            )
            added = parse_node(uri, index=len(nodes))
            assert added is not None
            nodes.append(added)
            changed = True
            changes.append(
                {
                    "action": "dry-run-add" if dry_run else "added",
                    "node_name": node_name,
                    "instance": inst.name,
                    "zone": inst.zone,
                    "new_ip": inst.external_ip,
                    "port": inst.proxy.port,
                }
            )
        else:
            changes.append(
                {
                    "action": "unmatched",
                    "instance": inst.name,
                    "zone": inst.zone,
                    "ip": inst.external_ip,
                    "hint": "传入 --add-missing 可自动加入订阅，或用 --map instance=node_name 绑定",
                }
            )

    if changed and not dry_run:
        store.put_links(format_links(nodes), backup=backup)

    return {
        "project": project,
        "changed": changed,
        "dry_run": dry_run,
        "changes": changes,
        "pinned": pinned,
        "firewalls": firewalls,
        "total_nodes": len(nodes),
    }


def cmd_gcp_sync(args: argparse.Namespace) -> int:
    store = _build_store(args)
    project = _resolve_project(args)
    explicit_map = _parse_map_args(args.map)

    res = _do_gcp_sync(
        store,
        project,
        use_ssh=not args.no_ssh,
        add_missing=args.add_missing,
        pin_ip=args.pin_ip,
        explicit_map=explicit_map,
        dry_run=args.dry_run,
        backup=not args.no_backup,
    )
    payload = {"ok": True, **res}
    lines = [f"{'[DRY-RUN] ' if args.dry_run else ''}GCP -> SubLink Pro 同步 (project={project}):"]
    for c in res["changes"]:
        act = c["action"]
        if "update" in act:
            lines.append(
                f"  ↻ {c['node_name']}: {c['old_ip']} -> {c['new_ip']} ({c['instance']}, by {c['match_by']})"
            )
        elif "add" in act:
            lines.append(f"  + {c['node_name']}: {c['new_ip']}:{c['port']} ({c['instance']})")
        elif act == "unchanged":
            lines.append(f"  ✔ {c['node_name']}: {c['ip']} 已同步 ({c['instance']})")
        else:
            lines.append(f"  ? 未匹配实例 {c['instance']} ({c['ip']}): {c.get('hint', '')}")
    for p in res["pinned"]:
        lines.append(f"  📌 静态 IP ({p['instance']}): {p['action']} -> {p['ip']} ({p.get('address_name')})")
    _output(args, payload, lines)
    return 0


def cmd_gcp_pin_ip(args: argparse.Namespace) -> int:
    project = _resolve_project(args)
    instances = list_instances(project)
    inst = _find_instance(instances, args.instance, zone=args.zone)
    res = pin_instance_ip(project, inst, address_name=args.address_name, dry_run=args.dry_run)
    payload = {"ok": True, "project": project, **res}
    _output(
        args,
        payload,
        [
            f"{'[DRY-RUN] ' if args.dry_run else ''}静态 IP ({inst.name}): {res['action']} "
            f"{res['ip']} ({res.get('address_name')})"
        ],
    )
    return 0


def cmd_gcp_rotate_ip(args: argparse.Namespace) -> int:
    store = _build_store(args)
    project = _resolve_project(args)
    instances = list_instances(project)
    inst = _find_instance(instances, args.instance, zone=args.zone)

    # Inspect before rotating so we know its password_hash/port for matching
    inst.proxy = inspect_instance_ssh(project, inst)
    old_ip = inst.external_ip

    rot = rotate_instance_ip(
        project,
        inst,
        release_old_static=not args.keep_old_static,
        pin_new=args.pin_ip,
        dry_run=args.dry_run,
    )

    # Update matching node in sub_parse KV
    nodes = parse_links(store.get_links())
    node_update = None
    if not args.dry_run and rot.get("new_ip"):
        # Match using pre-rotation old_ip or password_hash
        target_idx = None
        if inst.proxy and inst.proxy.password_hash:
            target_idx = next(
                (i for i, n in enumerate(nodes) if n.password_hash == inst.proxy.password_hash),
                None,
            )
        if target_idx is None and old_ip:
            target_idx = next((i for i, n in enumerate(nodes) if n.host == old_ip), None)
        if target_idx is not None:
            old_n = nodes[target_idx]
            nodes[target_idx] = mutate_node(old_n, host=rot["new_ip"])
            store.put_links(format_links(nodes), backup=not args.no_backup)
            node_update = {"node_name": old_n.name, "old_ip": old_n.host, "new_ip": rot["new_ip"]}

    clash_res = None
    if args.sync_clash and not args.dry_run:
        base_url = _resolve_base_url(args)
        if base_url:
            cdir = find_clash_verge_dir(getattr(args, "clash_dir", None))
            info = detect_clash_profile_info(cdir)
            scene = False if (info and info.get("query", {}).get("scene") in ("0", "off", "false", "no")) else None
            ver = _fetch_and_verify(store, base_url, scene=scene)
            clash_res = sync_clash_verge_profile(ver["yaml_text"], clash_dir=cdir)

    payload = {
        "ok": True,
        "project": project,
        "rotate": rot,
        "node_update": node_update,
        "clash_sync": clash_res,
    }
    lines = [
        f"{'[DRY-RUN] ' if args.dry_run else ''}IP 轮换 ({inst.name}): {rot.get('old_ip')} -> {rot.get('new_ip', '<new>')}"
    ]
    if node_update:
        lines.append(f"  ↻ 订阅节点 {node_update['node_name']} 已更新至 {node_update['new_ip']}")
    if clash_res:
        lines.append(f"  ✔ Clash Verge 已同步: {clash_res['profile_path']}")
    _output(args, payload, lines)
    return 0


def cmd_gcp_onboard(args: argparse.Namespace) -> int:
    """One-click onboard a GCP VM: firewall + optional static IP + install/inspect Hy2 + KV upsert + verify + Clash sync."""
    store = _build_store(args)
    project = _resolve_project(args)
    instances = list_instances(project)
    inst = _find_instance(instances, args.instance, zone=args.zone)
    if inst.status != "RUNNING" or not inst.external_ip:
        raise GCPError(f"实例 {inst.name} 状态为 {inst.status} 或无公网 IP，请先启动实例。")

    # 1. Inspect existing Hysteria2 or install if requested
    proxy_info = inspect_instance_ssh(project, inst)
    install_res = None
    if proxy_info and proxy_info.protocol == "hysteria2" and proxy_info.password and proxy_info.port:
        port = proxy_info.port
        password = proxy_info.password
        sni = args.sni or proxy_info.sni or "www.bing.com"
        obfs = proxy_info.obfs
        obfs_password = proxy_info.obfs_password
    elif args.install:
        port = args.port
        sni = args.sni or "www.bing.com"
        install_res = install_hysteria2_on_vm(
            project,
            inst,
            port=port,
            sni=sni,
            password=args.password,
            dry_run=args.dry_run,
        )
        password = install_res.get("password", "DRY_RUN_PASSWORD")
        obfs = None
        obfs_password = None
    else:
        raise GCPError(
            f"实例 {inst.name} 上未检测到运行中的 Hysteria2 服务。如要一键安装并配置，请加上 `--install`。"
        )

    # 2. Ensure GCP UDP firewall
    fw_res = None
    if not args.no_firewall:
        fw_res = ensure_firewall_rule(
            project,
            port=port,
            protocol="udp",
            network=inst.network,
            target_tags=inst.tags or None,
            dry_run=args.dry_run,
        )

    # 3. Optional static IP pin
    pin_res = None
    if args.pin_ip:
        pin_res = pin_instance_ip(project, inst, dry_run=args.dry_run)

    # 4. Upsert into sub_parse KV
    node_name = args.name or f"GCP-{inst.region}"
    uri = build_hysteria2_uri(
        host=inst.external_ip,
        port=port,
        password=password,
        name=node_name,
        sni=sni,
        insecure=True,
        obfs=obfs,
        obfs_password=obfs_password,
    )
    new_node = parse_node(uri)
    assert new_node is not None

    nodes = parse_links(store.get_links())
    existing_idx = next(
        (
            i
            for i, n in enumerate(nodes)
            if n.name == node_name or (n.password_hash and n.password_hash == new_node.password_hash)
        ),
        None,
    )
    kv_action = "updated" if existing_idx is not None else "added"
    if existing_idx is not None:
        nodes[existing_idx] = new_node
    else:
        nodes.append(new_node)

    if not args.dry_run:
        store.put_links(format_links(nodes), backup=not args.no_backup)

    # 5. Optional verify & Clash sync
    verify_res = None
    clash_res = None
    base_url = _resolve_base_url(args)
    if base_url and not args.dry_run:
        cdir = find_clash_verge_dir(getattr(args, "clash_dir", None))
        info = detect_clash_profile_info(cdir)
        scene = False if (info and info.get("query", {}).get("scene") in ("0", "off", "false", "no")) else None
        verify_res = _fetch_and_verify(store, base_url, scene=scene, test_hy2=args.test_hy2)
        if args.sync_clash and cdir:
            clash_res = sync_clash_verge_profile(verify_res["yaml_text"], clash_dir=cdir)

    payload = {
        "ok": True,
        "dry_run": args.dry_run,
        "project": project,
        "instance": inst.to_dict(show_secrets=args.show_secrets),
        "install": {k: v for k, v in install_res.items() if k != "password" or args.show_secrets}
        if install_res
        else None,
        "firewall": fw_res,
        "pin_ip": pin_res,
        "kv_action": f"dry-run-{kv_action}" if args.dry_run else kv_action,
        "node": new_node.to_dict(show_secrets=args.show_secrets),
        "validation": verify_res["validation"] if verify_res else None,
        "hy2_probes": verify_res["hy2_probes"] if verify_res else [],
        "clash_sync": clash_res,
    }
    lines = [
        f"{'[DRY-RUN] ' if args.dry_run else ''}GCP 一键接入完成: {inst.name} ({inst.zone}) -> 节点 `{node_name}` ({inst.external_ip}:{port})"
    ]
    if fw_res:
        lines.append(f"  防火墙: {fw_res['action']} ({fw_res['rule']} udp:{port})")
    if pin_res:
        lines.append(f"  静态 IP: {pin_res['action']} ({pin_res['ip']})")
    if install_res:
        lines.append(f"  Hysteria2 安装: {install_res['action']}")
    lines.append(f"  SubLink KV: {kv_action}")
    if verify_res:
        lines.append(f"  线上订阅校验: {'通过 ✔' if verify_res['validation']['ok'] else '失败 ✘'}")
    if clash_res:
        lines.append(f"  Clash Verge 同步: {clash_res['profile_path']}")
    _output(args, payload, lines)
    return 0


def cmd_apply(args: argparse.Namespace) -> int:
    """One-click AI orchestration: GCP sync -> live subscription verify -> local Clash Verge sync."""
    store = _build_store(args)
    project = _resolve_project(args)
    explicit_map = _parse_map_args(args.map)

    sync_res = _do_gcp_sync(
        store,
        project,
        use_ssh=not args.no_ssh,
        add_missing=args.add_missing,
        pin_ip=args.pin_ip,
        explicit_map=explicit_map,
        dry_run=args.dry_run,
        backup=not args.no_backup,
    )

    base_url = _resolve_base_url(args)
    cdir = find_clash_verge_dir(getattr(args, "clash_dir", None))
    info = detect_clash_profile_info(cdir)
    scene: Optional[bool] = None
    if getattr(args, "no_scene", False):
        scene = False
    elif getattr(args, "scene", False):
        scene = True
    elif info and info.get("query", {}).get("scene") in ("0", "off", "false", "no"):
        scene = False

    verify_res = None
    clash_res = None
    if base_url and not args.dry_run:
        verify_res = _fetch_and_verify(store, base_url, scene=scene, test_hy2=args.test_hy2)
        if not args.no_clash and cdir:
            clash_res = sync_clash_verge_profile(
                verify_res["yaml_text"], clash_dir=cdir, dry_run=args.dry_run
            )

    all_ok = True
    if verify_res:
        if not verify_res["validation"]["ok"]:
            all_ok = False
        if args.test_hy2 and any(not p["connected"] for p in verify_res["hy2_probes"]):
            all_ok = False

    payload = {
        "ok": all_ok,
        "dry_run": args.dry_run,
        "gcp_sync": sync_res,
        "base_url": base_url,
        "validation": verify_res["validation"] if verify_res else None,
        "hy2_probes": verify_res["hy2_probes"] if verify_res else [],
        "clash_sync": clash_res,
    }

    lines = [f"{'[DRY-RUN] ' if args.dry_run else ''}=== SubLink Pro 一键同步 (project={project}) ==="]
    for c in sync_res["changes"]:
        act = c["action"]
        if "update" in act:
            lines.append(
                f"  [KV] ↻ {c['node_name']}: {c['old_ip']} -> {c['new_ip']} ({c['instance']}, {c['match_by']})"
            )
        elif "add" in act:
            lines.append(f"  [KV] + {c['node_name']}: {c['new_ip']}:{c['port']} ({c['instance']})")
        elif act == "unchanged":
            lines.append(f"  [KV] ✔ {c['node_name']}: {c['ip']} 无需变更 ({c['instance']})")
        else:
            lines.append(f"  [KV] ? 未匹配实例 {c['instance']} ({c['ip']})")
    for p in sync_res["pinned"]:
        lines.append(f"  [IP] 📌 {p['instance']}: {p['action']} ({p['ip']})")

    if verify_res:
        val = verify_res["validation"]
        lines.append(
            f"  [SUB] {'✔' if val['ok'] else '✘'} 线上 Clash YAML 校验 "
            f"(节点={val['proxy_count']}, 组={val['group_count']})"
        )
        for prob in val.get("problems") or []:
            lines.append(f"        ✘ {prob}")
        for pr in verify_res["hy2_probes"]:
            mark = "✔" if pr["connected"] else "✘"
            err = "" if pr["connected"] else f" ({pr['error']})"
            lines.append(f"  [HY2] {mark} {pr['name']:<18} {pr['server']}:{pr['port']}{err}")

    if clash_res:
        lines.append(f"  [CLASH] ✔ 已同步本地配置: {clash_res['profile_path']}")
        if clash_res.get("reload_note"):
            lines.append(f"          {clash_res['reload_note']}")
    elif args.dry_run:
        lines.append("  （DRY-RUN 模式未修改 KV 与本地 Clash 文件；去掉 --dry-run 执行生效）")

    _output(args, payload, lines)
    return 0 if all_ok else 1


def cmd_deploy(args: argparse.Namespace) -> int:
    store = _build_store(args)
    if not isinstance(store, WranglerKVStore):
        raise StoreError("deploy 仅支持 wrangler 后端。")
    out = store.deploy_worker()
    payload = {"ok": True, "output": out}
    _output(args, payload, [out])
    return 0


# ---------------------------------------------------------------------------
# Parser Construction
# ---------------------------------------------------------------------------


def _common_parent() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(add_help=False)
    p.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="输出结构化 JSON（推荐 AI 使用）")
    p.add_argument("--repo-dir", default=argparse.SUPPRESS, help="sub_parse 仓库路径（默认自动识别）")
    p.add_argument("--backend", choices=["wrangler", "http"], default=argparse.SUPPRESS, help="存储后端（默认 wrangler）")
    p.add_argument("--base-url", default=argparse.SUPPRESS, help="订阅服务域名（如 https://sub.susie.one）")
    p.add_argument("--admin-password", default=argparse.SUPPRESS, help="HTTP 后端管理员密码")
    p.add_argument("--project", default=argparse.SUPPRESS, help="GCP 项目 ID（默认自动识别）")
    p.add_argument("--clash-dir", default=argparse.SUPPRESS, help="Clash Verge 配置目录（默认自动识别）")
    p.add_argument("--local-kv", action="store_true", default=argparse.SUPPRESS, help="使用 wrangler 本地 KV（测试用）")
    p.add_argument("--show-secrets", action="store_true", default=argparse.SUPPRESS, help="显示明文密码/token（默认脱敏）")
    return p


def build_parser() -> argparse.ArgumentParser:
    common = _common_parent()
    parser = argparse.ArgumentParser(
        prog="subparse",
        description="SubLink Pro (sub_parse) CLI — 配合 gcloud CLI 一键配置、同步与校验 Clash 订阅",
        parents=[common],
    )
    parser.set_defaults(
        json=False,
        repo_dir=None,
        backend="wrangler",
        base_url=None,
        admin_password=None,
        project=None,
        clash_dir=None,
        local_kv=False,
        show_secrets=False,
    )
    parser.add_argument("--version", action="version", version=f"subparse {__version__}")

    sub = parser.add_subparsers(dest="command", required=True)

    # status
    p_status = sub.add_parser("status", parents=[common], help="总览订阅节点、GCP 实例与 IP 漂移诊断")
    p_status.add_argument("--no-gcp", action="store_true", help="跳过 GCP 检查")
    p_status.add_argument("--no-ssh", action="store_true", help="跳过 SSH 读取远端代理配置")
    p_status.add_argument("--check", action="store_true", help="若发现 IP 漂移返回退出码 2")
    p_status.set_defaults(func=cmd_status)

    # list
    p_list = sub.add_parser("list", parents=[common], help="列出 KV 中的全部订阅节点")
    p_list.add_argument("--raw", action="store_true", help="同时显示脱敏后的原始 URI")
    p_list.set_defaults(func=cmd_list)

    # add
    p_add = sub.add_parser("add", parents=[common], help="添加或覆盖节点到订阅 KV")
    p_add.add_argument("uri", nargs="?", help="完整节点 URI（支持 hysteria2/vless/trojan）")
    p_add.add_argument("--name", help="节点名称")
    p_add.add_argument("--host", help="服务器 IP 或域名")
    p_add.add_argument("--port", type=int, help="端口")
    p_add.add_argument("--password", help="密码")
    p_add.add_argument("--sni", default="www.bing.com", help="SNI（默认 www.bing.com）")
    p_add.add_argument("--mport", help="端口跳跃范围（如 20000-30000）")
    p_add.add_argument("--insecure", action="store_true", default=True, help="跳过证书校验（默认开启）")
    p_add.add_argument("--upsert", action="store_true", help="若同名节点已存在则覆盖更新")
    p_add.add_argument("--dry-run", action="store_true", help="仅预览变更，不写入 KV")
    p_add.add_argument("--no-backup", action="store_true", help="跳过写入 vpn_links_backup")
    p_add.set_defaults(func=cmd_add)

    # update
    p_upd = sub.add_parser("update", parents=[common], help="修改指定节点的 IP/端口/SNI/密码/名称")
    p_upd.add_argument("target", help="节点名称、当前 IP 或 1-based 序号")
    p_upd.add_argument("--host", help="新 IP 或域名")
    p_upd.add_argument("--port", type=int, help="新端口")
    p_upd.add_argument("--port-range", help="端口跳跃写法 host:start-end")
    p_upd.add_argument("--sni", help="新 SNI")
    p_upd.add_argument("--password", help="新密码")
    p_upd.add_argument("--mport", help="mport 参数")
    p_upd.add_argument("--insecure", action="store_true", help="开启 insecure=1")
    p_upd.add_argument("--no-insecure", action="store_true", help="移除 insecure 参数")
    p_upd.add_argument("--rename", help="重命名节点")
    p_upd.add_argument("--dry-run", action="store_true", help="仅预览变更")
    p_upd.add_argument("--no-backup", action="store_true", help="跳过备份")
    p_upd.set_defaults(func=cmd_update)

    # remove
    p_rm = sub.add_parser("remove", parents=[common], help="删除指定节点")
    p_rm.add_argument("target", help="节点名称、当前 IP 或 1-based 序号")
    p_rm.add_argument("--dry-run", action="store_true", help="仅预览变更")
    p_rm.add_argument("--no-backup", action="store_true", help="跳过备份")
    p_rm.set_defaults(func=cmd_remove)

    # rollback
    p_rb = sub.add_parser("rollback", parents=[common], help="从 vpn_links_backup 回滚上一次变更")
    p_rb.add_argument("--dry-run", action="store_true", help="仅预览回滚内容")
    p_rb.set_defaults(func=cmd_rollback)

    # sub-url
    p_url = sub.add_parser("sub-url", parents=[common], help="输出 Clash 与 Base64 订阅地址")
    p_url.add_argument("--no-scene", action="store_true", help="附带 scene=0 参数")
    p_url.set_defaults(func=cmd_sub_url)

    # verify
    p_ver = sub.add_parser("verify", parents=[common], help="拉取线上 Clash 订阅并校验结构与连通性")
    p_ver.add_argument("--no-scene", action="store_true", help="按 scene=0 拉取")
    p_ver.add_argument("--test-hy2", action="store_true", help="对每个 Hysteria2 节点做真实握手测试")
    p_ver.set_defaults(func=cmd_verify)

    # clash
    p_clash = sub.add_parser("clash", parents=[common], help="本机 Clash Verge 订阅同步")
    clash_sub = p_clash.add_subparsers(dest="clash_cmd", required=True)
    p_csync = clash_sub.add_parser("sync", parents=[common], help="拉取最新线上订阅并更新本机 Clash Verge 配置")
    p_csync.add_argument("--scene", action="store_true", help="强制开启分场景副本")
    p_csync.add_argument("--no-scene", action="store_true", help="强制关闭分场景副本 (scene=0)")
    p_csync.add_argument("--dry-run", action="store_true", help="仅校验，不写本地文件")
    p_csync.set_defaults(func=cmd_clash_sync)

    # gcp
    p_gcp = sub.add_parser("gcp", parents=[common], help="GCP 实例发现、同步、固定 IP、轮换 IP 与一键接入")
    gcp_sub = p_gcp.add_subparsers(dest="gcp_cmd", required=True)

    p_ginit = gcp_sub.add_parser("init-project", parents=[common], help="设置 gcloud 与 subparse 默认 GCP 项目")
    p_ginit.add_argument("project_id", nargs="?", help="项目 ID（省略则自动探测）")
    p_ginit.set_defaults(func=cmd_gcp_init_project)

    p_gdisc = gcp_sub.add_parser("discover", parents=[common], help="发现 GCP 实例、IP 类型、防火墙与远端 Hysteria2 配置")
    p_gdisc.add_argument("--no-ssh", action="store_true", help="不通过 SSH 读取远端代理配置")
    p_gdisc.set_defaults(func=cmd_gcp_discover)

    p_gsync = gcp_sub.add_parser("sync", parents=[common], help="把 GCP 实例最新 IP 同步到 sub_parse KV")
    p_gsync.add_argument("--no-ssh", action="store_true", help="不通过 SSH 匹配密码哈希")
    p_gsync.add_argument("--add-missing", action="store_true", help="自动把未入库的 GCP Hysteria2 实例加入订阅")
    p_gsync.add_argument("--pin-ip", action="store_true", help="同步时把临时外网 IP 提升为静态 IP")
    p_gsync.add_argument("--map", action="append", help="显式映射 instance=node_name（可重复）")
    p_gsync.add_argument("--dry-run", action="store_true", help="仅预览变更")
    p_gsync.add_argument("--no-backup", action="store_true", help="跳过 KV 备份")
    p_gsync.set_defaults(func=cmd_gcp_sync)

    p_gonb = gcp_sub.add_parser("onboard", parents=[common], help="一键把单台 GCP 实例接入 Clash 订阅（防火墙+装Hy2+入库+校验）")
    p_gonb.add_argument("instance", help="GCP 实例名")
    p_gonb.add_argument("--zone", help="实例所在 Zone（同名时必填）")
    p_gonb.add_argument("--name", help="Clash 节点名（默认 GCP-<region>）")
    p_gonb.add_argument("--port", type=int, default=8443, help="Hysteria2 UDP 端口（默认 8443）")
    p_gonb.add_argument("--sni", help="伪装/SNI 域名（默认 www.bing.com）")
    p_gonb.add_argument("--password", help="自定义密码（--install 时默认随机强密码）")
    p_gonb.add_argument("--install", action="store_true", help="若 VM 未装 Hysteria2，则自动安装并启动")
    p_gonb.add_argument("--pin-ip", action="store_true", help="把当前外网 IP 固定为静态 IP")
    p_gonb.add_argument("--no-firewall", action="store_true", help="跳过自动创建 GCP 防火墙放行规则")
    p_gonb.add_argument("--sync-clash", action="store_true", help="同时同步本机 Clash Verge 配置")
    p_gonb.add_argument("--test-hy2", action="store_true", help="完成后实测 Hysteria2 握手")
    p_gonb.add_argument("--dry-run", action="store_true", help="仅预览操作")
    p_gonb.add_argument("--no-backup", action="store_true", help="跳过 KV 备份")
    p_gonb.set_defaults(func=cmd_gcp_onboard)

    p_grot = gcp_sub.add_parser("rotate-ip", parents=[common], help="更换被封 GCP 实例的公网 IP 并自动更新订阅")
    p_grot.add_argument("instance", help="GCP 实例名")
    p_grot.add_argument("--zone", help="实例所在 Zone")
    p_grot.add_argument("--pin-ip", action="store_true", help="换完新 IP 后立即固定为静态 IP")
    p_grot.add_argument("--keep-old-static", action="store_true", help="保留旧静态 IP（默认自动释放避免闲置计费）")
    p_grot.add_argument("--sync-clash", action="store_true", help="同时同步本机 Clash Verge 配置")
    p_grot.add_argument("--dry-run", action="store_true", help="仅预览操作")
    p_grot.add_argument("--no-backup", action="store_true", help="跳过 KV 备份")
    p_grot.set_defaults(func=cmd_gcp_rotate_ip)

    p_gpin = gcp_sub.add_parser("pin-ip", parents=[common], help="将 GCP 实例当前临时公网 IP 提升为静态 IP")
    p_gpin.add_argument("instance", help="GCP 实例名")
    p_gpin.add_argument("--zone", help="实例所在 Zone")
    p_gpin.add_argument("--address-name", help="静态 IP 资源名")
    p_gpin.add_argument("--dry-run", action="store_true", help="仅预览操作")
    p_gpin.set_defaults(func=cmd_gcp_pin_ip)

    # apply (one-click orchestration)
    p_apply = sub.add_parser("apply", parents=[common], help="AI 一键全链路：GCP 同步 -> KV 更新 -> 线上订阅校验 -> Clash Verge 同步")
    p_apply.add_argument("--no-ssh", action="store_true", help="跳过 SSH 读取远端配置")
    p_apply.add_argument("--add-missing", action="store_true", help="自动添加未入库的 GCP 节点")
    p_apply.add_argument("--pin-ip", action="store_true", help="顺带把临时外网 IP 固定为静态 IP")
    p_apply.add_argument("--test-hy2", action="store_true", help="同步后实测所有 Hysteria2 节点握手")
    p_apply.add_argument("--no-clash", action="store_true", help="仅更新云端 KV，不同步本机 Clash Verge")
    p_apply.add_argument("--scene", action="store_true", help="同步 Clash 时强制开启分场景副本")
    p_apply.add_argument("--no-scene", action="store_true", help="同步 Clash 时强制关闭分场景副本")
    p_apply.add_argument("--map", action="append", help="显式映射 instance=node_name")
    p_apply.add_argument("--dry-run", action="store_true", help="仅预览，不写入")
    p_apply.add_argument("--no-backup", action="store_true", help="跳过 KV 备份")
    p_apply.set_defaults(func=cmd_apply)

    # deploy
    p_dep = sub.add_parser("deploy", parents=[common], help="执行 wrangler deploy 发布 Worker")
    p_dep.set_defaults(func=cmd_deploy)

    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except (StoreError, GCPError, ClashError, ValueError) as e:
        if getattr(args, "json", False):
            print(json.dumps({"ok": False, "error": str(e)}, ensure_ascii=False, indent=2))
        else:
            print(f"错误: {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
