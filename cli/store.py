"""SubLink Pro storage backends (Cloudflare Wrangler KV & HTTP Admin API).

Default backend uses local `wrangler` authenticated against the KV binding
defined in wrangler.toml (zero extra credentials needed). Also supports
HTTP Admin API mode for machines without wrangler.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple


DEFAULT_EXTRA_PATHS = [
    str(Path.home() / ".local" / "bin"),
    str(Path.home() / "google-cloud-sdk" / "bin"),
    "/usr/local/bin",
]


def augmented_env(extra_env: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    env = os.environ.copy()
    parts = [p for p in env.get("PATH", "").split(os.pathsep) if p]
    for p in reversed(DEFAULT_EXTRA_PATHS):
        if os.path.isdir(p) and p not in parts:
            parts.insert(0, p)
    env["PATH"] = os.pathsep.join(parts)
    if extra_env:
        env.update(extra_env)
    return env


def find_repo_root(explicit: Optional[str] = None) -> Path:
    if explicit:
        return Path(explicit).expanduser().resolve()
    env_dir = os.environ.get("SUBPARSE_DIR")
    if env_dir:
        return Path(env_dir).expanduser().resolve()
    # Resolve relative to cli/store.py -> repo root
    here = Path(__file__).resolve().parent.parent
    if (here / "wrangler.toml").exists():
        return here
    cwd = Path.cwd()
    if (cwd / "wrangler.toml").exists():
        return cwd
    return here


def load_local_config() -> Dict[str, object]:
    cfg_path = Path.home() / ".config" / "subparse" / "config.json"
    if not cfg_path.exists():
        return {}
    try:
        return json.loads(cfg_path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_local_config(data: Dict[str, object]) -> Path:
    cfg_dir = Path.home() / ".config" / "subparse"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    cfg_path = cfg_dir / "config.json"
    cfg_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    try:
        os.chmod(cfg_path, 0o600)
    except OSError:
        pass
    return cfg_path


def resolve_wrangler_cmd(env: Dict[str, str]) -> List[str]:
    wrangler_bin = shutil.which("wrangler", path=env["PATH"])
    if wrangler_bin:
        return [wrangler_bin]
    npx_bin = shutil.which("npx", path=env["PATH"])
    if npx_bin:
        # Prefer --no-install to avoid slow network hits when cached
        probe = subprocess.run(
            [npx_bin, "--no-install", "wrangler", "--version"],
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
        )
        if probe.returncode == 0:
            return [npx_bin, "--no-install", "wrangler"]
        return [npx_bin, "wrangler"]
    raise RuntimeError(
        "未找到 wrangler 或 npx。请安装 Node.js / wrangler，或改用 --backend http。"
    )


class StoreError(RuntimeError):
    pass


class WranglerKVStore:
    """Direct Cloudflare Workers KV backend via wrangler CLI."""

    def __init__(
        self,
        repo_dir: Path,
        binding: str = "sub",
        remote: bool = True,
    ) -> None:
        self.repo_dir = repo_dir
        self.binding = binding
        self.remote = remote
        self.env = augmented_env()
        self._wrangler_cmd: Optional[List[str]] = None

    @property
    def backend_name(self) -> str:
        return f"wrangler-kv:{'remote' if self.remote else 'local'}:{self.binding}"

    def _cmd(self) -> List[str]:
        if self._wrangler_cmd is None:
            self._wrangler_cmd = resolve_wrangler_cmd(self.env)
        return list(self._wrangler_cmd)

    def _mode_flag(self) -> str:
        return "--remote" if self.remote else "--local"

    def _run(self, args: List[str], timeout: int = 30) -> subprocess.CompletedProcess:
        cmd = self._cmd() + args
        proc = subprocess.run(
            cmd,
            cwd=str(self.repo_dir),
            env=self.env,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        return proc

    def get_key(self, key: str) -> Optional[str]:
        proc = self._run(
            ["kv", "key", "get", key, f"--binding={self.binding}", self._mode_flag()]
        )
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or "").strip()
            if "404" in err or "not found" in err.lower() or "Value not found" in err:
                return None
            raise StoreError(f"wrangler kv key get {key} 失败: {err}")
        return proc.stdout

    def put_key(self, key: str, value: str) -> None:
        # Write via temporary 0600 file so credentials never leak into argv / ps
        fd, tmp_path = tempfile.mkstemp(prefix="subparse_kv_", suffix=".txt")
        try:
            os.chmod(tmp_path, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(value)
            proc = self._run(
                [
                    "kv",
                    "key",
                    "put",
                    key,
                    f"--binding={self.binding}",
                    self._mode_flag(),
                    "--path",
                    tmp_path,
                ]
            )
            if proc.returncode != 0:
                err = (proc.stderr or proc.stdout or "").strip()
                raise StoreError(f"wrangler kv key put {key} 失败: {err}")
        finally:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass

    def list_keys(self) -> List[str]:
        proc = self._run(
            ["kv", "key", "list", f"--binding={self.binding}", self._mode_flag()]
        )
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or "").strip()
            raise StoreError(f"wrangler kv key list 失败: {err}")
        data = json.loads(proc.stdout or "[]")
        return [item["name"] for item in data if isinstance(item, dict) and "name" in item]

    def get_links(self) -> str:
        return self.get_key("vpn_links") or ""

    def put_links(self, content: str, backup: bool = True) -> None:
        if backup:
            prev = self.get_key("vpn_links")
            if prev is not None:
                self.put_key("vpn_links_backup", prev)
        self.put_key("vpn_links", content)

    def get_backup_links(self) -> Optional[str]:
        return self.get_key("vpn_links_backup")

    def get_sub_token(self) -> Optional[str]:
        val = self.get_key("sub_token")
        return val.strip() if val else None

    def deploy_worker(self) -> str:
        proc = self._run(["deploy"], timeout=120)
        if proc.returncode != 0:
            raise StoreError((proc.stderr or proc.stdout or "").strip())
        return (proc.stdout or "").strip()


class HttpAdminStore:
    """HTTP Admin API backend (works without wrangler when admin password is provided)."""

    def __init__(self, base_url: str, admin_password: str, sub_token: Optional[str] = None) -> None:
        self.base_url = base_url.rstrip("/")
        self.admin_password = admin_password
        self._sub_token = sub_token
        self._cookie: Optional[str] = None

    @property
    def backend_name(self) -> str:
        return f"http-admin:{self.base_url}"

    def _login(self) -> str:
        if self._cookie:
            return self._cookie
        boundary = "----SubParseBoundary7MA4YWxkTrZu0gW"
        body = (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="password"\r\n\r\n'
            f"{self.admin_password}\r\n"
            f"--{boundary}--\r\n"
        ).encode("utf-8")

        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, req, fp, code, msg, headers, newurl):
                return None

        opener = urllib.request.build_opener(NoRedirect())
        req = urllib.request.Request(
            f"{self.base_url}/admin/login",
            data=body,
            method="POST",
            headers={
                "Content-Type": f"multipart/form-data; boundary={boundary}",
                "User-Agent": "subparse-cli/1.0",
            },
        )
        try:
            resp = opener.open(req, timeout=15)
            headers = resp.headers
        except urllib.error.HTTPError as e:
            if e.code in (301, 302, 303, 307, 308):
                headers = e.headers
            else:
                raise StoreError(f"HTTP 登录失败 ({e.code}): {e.read().decode('utf-8', 'ignore')}")

        set_cookies = headers.get_all("Set-Cookie") or []
        for sc in set_cookies:
            if "__Host-sublink_session=" in sc:
                self._cookie = sc.split(";", 1)[0].strip()
                return self._cookie
        raise StoreError("HTTP 登录成功但未返回 __Host-sublink_session Cookie")

    def _fetch_admin_html(self) -> str:
        cookie = self._login()
        req = urllib.request.Request(
            f"{self.base_url}/admin",
            headers={"Cookie": cookie, "User-Agent": "subparse-cli/1.0"},
        )
        with urllib.request.urlopen(req, timeout=15) as r:
            return r.read().decode("utf-8", "replace")

    def get_links(self) -> str:
        html = self._fetch_admin_html()
        m = re.search(r"const rawLinks = `([\s\S]*?)`;", html)
        if not m:
            raise StoreError("无法从 /admin 页面解析 rawLinks")
        raw = m.group(1)
        # Unescape JS template literal escapes written by worker.js
        raw = raw.replace("\\`", "`").replace("\\$", "$").replace("\\\\", "\\")
        return raw

    def put_links(self, content: str, backup: bool = True) -> None:
        cookie = self._login()
        payload = json.dumps({"links": content}).encode("utf-8")
        req = urllib.request.Request(
            f"{self.base_url}/update-links",
            data=payload,
            method="POST",
            headers={
                "Cookie": cookie,
                "Content-Type": "application/json",
                "User-Agent": "subparse-cli/1.0",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                if r.status != 200:
                    raise StoreError(f"更新失败: HTTP {r.status}")
        except urllib.error.HTTPError as e:
            raise StoreError(f"更新失败 ({e.code}): {e.read().decode('utf-8', 'ignore')}")

    def get_backup_links(self) -> Optional[str]:
        return None

    def get_sub_token(self) -> Optional[str]:
        if self._sub_token:
            return self._sub_token
        html = self._fetch_admin_html()
        m = re.search(r'id="tokenBox"\s+value="([^"]+)"', html)
        if m:
            self._sub_token = m.group(1)
            return self._sub_token
        return None
