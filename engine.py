#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Clash Speed Selector 核心引擎。

职责：
1. 自动发现 Clash Verge Rev / Mihomo 的本地控制接口（Unix 套接字或 HTTP）。
2. 读取 Clash Verge 的 Profile 列表，识别当前机场及对应的主选择分组。
3. 通过延迟测试筛掉离线节点。
4. 启动一个临时 Mihomo 内核，为每个在线节点建立独立的本地测速端口，
   串行下载测试数据计算带宽，全程不切换用户当前正在使用的节点。
5. 选出售价最快的节点，通过 Clash 控制接口切换主分组，并带有防抖门槛。

本模块不依赖 rumps，可单独在命令行运行：

    python engine.py --once
    python engine.py --once --no-switch
    python engine.py --list-profiles
"""

from __future__ import annotations

import argparse
import concurrent.futures
import dataclasses
import datetime as _dt
import glob
import http.client
import ipaddress
import json
import logging
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

import yaml

APP_NAME = "ClashSpeedSelector"
APP_VERSION = "1.2.0"

DEFAULT_VERGE_DIR = (
    Path.home()
    / "Library"
    / "Application Support"
    / "io.github.clash-verge-rev.clash-verge-rev"
)

DEFAULT_TEST_URL = "http://speed.cloudflare.com/__down?bytes={bytes}"
DEFAULT_LATENCY_URL = "http://www.gstatic.com/generate_204"
DEFAULT_DNS_SERVERS = ["223.5.5.5", "119.29.29.29", "114.114.114.114"]

PAYLOAD_OPTIONS = [
    ("省流量 · 512KB", 512 * 1024),
    ("推荐 · 1MB", 1024 * 1024),
    ("更准 · 2MB", 2 * 1024 * 1024),
]

MARGIN_OPTIONS = [
    ("灵敏 · 快 3% 就切换", 3.0),
    ("均衡 · 快 12% 才切换（推荐）", 12.0),
    ("稳定 · 快 20% 才切换", 20.0),
]

INTERVAL_OPTIONS = [
    ("1 分钟（推荐）", 60),
    ("2 分钟", 120),
    ("3 分钟", 180),
    ("5 分钟", 300),
]

# 测速模式：full = 每轮测全部在线节点；smart = 智能抽样（省时省流，默认）
SCAN_MODE_SMART = "smart"
SCAN_MODE_FULL = "full"

SMART_BUDGET_OPTIONS = [
    ("每轮 4 个", 4),
    ("每轮 8 个（推荐）", 8),
    ("每轮 12 个", 12),
    ("每轮 16 个", 16),
]

BUILTIN_PROXY_NAMES = {
    "DIRECT",
    "REJECT",
    "REJECT-DROP",
    "PASS",
    "COMPATIBLE",
    "GLOBAL",
}

GROUP_TYPES = {
    "Selector",
    "URLTest",
    "Fallback",
    "LoadBalance",
    "Relay",
    "Smart",
}

# 机场订阅里常见的“假节点”（广告、流量提示、到期提示、域名等）。
# 只匹配明确的提示性名称，避免误伤“20倍流量”这类真实节点。
INFO_NODE_PATTERN = re.compile(
    r"剩余流量|套餐到期|到期时间|过期时间|距离下次重置|流量重置|"
    r"订阅链接|订阅地址|订阅调整|邀请新用户|节点更新|"
    r"官网|发布页|防失联|客服|交流群|TG群|通知|公告|"
    r"^自.*起$|^[^\s]+\.[A-Za-z]{2,10}$",
    re.IGNORECASE,
)


class EngineError(Exception):
    """可展示给用户的引擎错误。"""


class ClashAPIError(EngineError):
    """Clash 控制接口连接或请求失败。"""


class CancelledError(EngineError):
    """用户退出或停止程序时中断当前测速。"""


# ---------------------------------------------------------------------------
# 路径与设置
# ---------------------------------------------------------------------------


def app_home() -> Path:
    override = os.environ.get("CLASH_SPEED_SELECTOR_HOME")
    if override:
        return Path(override).expanduser()
    return Path.home() / "Library" / "Application Support" / APP_NAME


def verge_dir() -> Path:
    override = os.environ.get("CLASH_VERGE_DIR")
    if override:
        return Path(override).expanduser()
    return DEFAULT_VERGE_DIR


def settings_path() -> Path:
    return app_home() / "settings.json"


def log_path() -> Path:
    return app_home() / "logs" / "app.log"


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


@dataclass
class Settings:
    interval_seconds: int = 60
    payload_bytes: int = 1024 * 1024
    timeout_seconds: float = 6.0
    switch_margin_percent: float = 12.0
    latency_timeout_ms: int = 3000
    latency_url: str = DEFAULT_LATENCY_URL
    test_url_template: str = DEFAULT_TEST_URL
    manual_profile: Optional[str] = None
    last_active_uid: Optional[str] = None
    extra_exclude_keywords: list[str] = field(default_factory=list)
    scan_mode: str = SCAN_MODE_SMART
    smart_budget: int = 8

    @classmethod
    def load(cls, path: Path) -> "Settings":
        data: dict[str, Any] = {}
        try:
            if path.exists():
                loaded = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    data = loaded
        except Exception:
            data = {}

        s = cls()
        try:
            s.interval_seconds = int(_clamp(float(data.get("interval_seconds", s.interval_seconds)), 15, 3600))
        except Exception:
            pass
        try:
            s.payload_bytes = int(_clamp(float(data.get("payload_bytes", s.payload_bytes)), 64 * 1024, 32 * 1024 * 1024))
        except Exception:
            pass
        try:
            s.timeout_seconds = float(_clamp(float(data.get("timeout_seconds", s.timeout_seconds)), 2.0, 30.0))
        except Exception:
            pass
        try:
            s.switch_margin_percent = float(_clamp(float(data.get("switch_margin_percent", s.switch_margin_percent)), 0.0, 100.0))
        except Exception:
            pass
        try:
            s.latency_timeout_ms = int(_clamp(float(data.get("latency_timeout_ms", s.latency_timeout_ms)), 800, 10000))
        except Exception:
            pass

        latency_url = data.get("latency_url")
        if isinstance(latency_url, str) and latency_url.strip():
            s.latency_url = latency_url.strip()
        test_url = data.get("test_url_template")
        if isinstance(test_url, str) and test_url.strip():
            s.test_url_template = test_url.strip()

        manual = data.get("manual_profile")
        s.manual_profile = manual.strip() if isinstance(manual, str) and manual.strip() else None
        last_uid = data.get("last_active_uid")
        s.last_active_uid = last_uid.strip() if isinstance(last_uid, str) and last_uid.strip() else None

        keywords = data.get("extra_exclude_keywords")
        if isinstance(keywords, list):
            s.extra_exclude_keywords = [str(k) for k in keywords if str(k).strip()]

        mode = data.get("scan_mode")
        if isinstance(mode, str) and mode in (SCAN_MODE_SMART, SCAN_MODE_FULL):
            s.scan_mode = mode
        try:
            s.smart_budget = int(_clamp(float(data.get("smart_budget", s.smart_budget)), 3, 64))
        except Exception:
            pass
        return s

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = dataclasses.asdict(self)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, path)


def configure_logging(log_file: Optional[Path] = None, console: bool = False) -> None:
    """配置日志；重复调用会重建 handler。"""
    target = log_file or log_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    for handler in list(root.handlers):
        root.removeHandler(handler)
        try:
            handler.close()
        except Exception:
            pass

    formatter = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", "%Y-%m-%d %H:%M:%S")
    try:
        from logging.handlers import RotatingFileHandler

        fh = RotatingFileHandler(target, maxBytes=1_000_000, backupCount=3, encoding="utf-8")
        fh.setFormatter(formatter)
        root.addHandler(fh)
    except Exception:
        pass
    if console and sys.stderr is not None:
        sh = logging.StreamHandler(sys.stderr)
        sh.setFormatter(formatter)
        root.addHandler(sh)


# ---------------------------------------------------------------------------
# Clash 控制 API（支持 Unix 套接字与 HTTP）
# ---------------------------------------------------------------------------


class _UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, socket_path: str, timeout: float = 5.0):
        super().__init__("localhost", timeout=timeout)
        self._socket_path = socket_path

    def connect(self) -> None:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        sock.connect(self._socket_path)
        self.sock = sock


class ClashAPI:
    def __init__(self, kind: str, target: str, secret: str = "", timeout: float = 4.0):
        self.kind = kind  # "unix" 或 "http"
        self.target = target
        self.secret = secret or ""
        self.timeout = timeout

    def describe(self) -> str:
        if self.kind == "unix":
            return f"Unix 套接字 {self.target}"
        return f"HTTP {self.target}"

    def _connection(self, timeout: float):
        if self.kind == "unix":
            return _UnixHTTPConnection(self.target, timeout=timeout)
        host, port = self.target.rsplit(":", 1)
        return http.client.HTTPConnection(host.strip("[]"), int(port), timeout=timeout)

    def _request_once(
        self,
        method: str,
        path: str,
        body: Optional[bytes],
        timeout: float,
        use_auth: bool,
    ) -> tuple[int, bytes]:
        headers = {"Accept": "application/json"}
        if body is not None:
            headers["Content-Type"] = "application/json"
        if use_auth and self.secret:
            headers["Authorization"] = f"Bearer {self.secret}"

        conn = self._connection(timeout)
        try:
            conn.request(method, path, body=body, headers=headers)
            resp = conn.getresponse()
            data = resp.read()
            return resp.status, data
        finally:
            try:
                conn.close()
            except Exception:
                pass

    def raw(
        self,
        method: str,
        path: str,
        payload: Optional[dict[str, Any]] = None,
        timeout: Optional[float] = None,
    ) -> tuple[int, bytes]:
        """发送请求并返回 (status, body)。连接错误抛出 ClashAPIError。"""
        timeout = timeout or self.timeout
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
        try:
            if self.kind == "unix":
                # 服务模式下的 Unix 套接字通常不校验 secret；若返回 401 再补上。
                status, data = self._request_once(method, path, body, timeout, use_auth=False)
                if status == 401 and self.secret:
                    status, data = self._request_once(method, path, body, timeout, use_auth=True)
                return status, data
            return self._request_once(method, path, body, timeout, use_auth=bool(self.secret))
        except (OSError, http.client.HTTPException, TimeoutError) as exc:
            raise ClashAPIError(f"无法访问 Clash 控制接口（{self.describe()}）：{exc}") from exc

    def get_json(self, path: str, timeout: Optional[float] = None) -> Any:
        status, data = self.raw("GET", path, timeout=timeout)
        if status != 200:
            snippet = data[:200].decode("utf-8", errors="replace")
            raise ClashAPIError(f"Clash API GET {path} 返回 {status}：{snippet}")
        try:
            return json.loads(data.decode("utf-8", errors="replace"))
        except Exception as exc:
            raise ClashAPIError(f"Clash API 返回了无法解析的数据：{exc}") from exc

    def put_json(self, path: str, payload: dict[str, Any], timeout: Optional[float] = None) -> None:
        status, data = self.raw("PUT", path, payload=payload, timeout=timeout)
        if status not in (200, 204):
            snippet = data[:300].decode("utf-8", errors="replace")
            raise ClashAPIError(f"Clash API PUT {path} 返回 {status}：{snippet}")

    def delay_test(self, name: str, url: str, timeout_ms: int) -> tuple[Optional[int], str]:
        """测试单个节点延迟；成功返回 (毫秒, "")，失败返回 (None, 原因)。"""
        quoted_name = urllib.parse.quote(name, safe="")
        quoted_url = urllib.parse.quote(url, safe="")
        path = f"/proxies/{quoted_name}/delay?timeout={int(timeout_ms)}&url={quoted_url}"
        status, data = self.raw("GET", path, timeout=timeout_ms / 1000.0 + 2.5)
        message = ""
        try:
            payload = json.loads(data.decode("utf-8", errors="replace"))
        except Exception:
            payload = {}
        if isinstance(payload, dict):
            delay = payload.get("delay")
            if status == 200 and isinstance(delay, (int, float)) and delay > 0:
                return int(delay), ""
            message = str(payload.get("message") or payload.get("error") or "").strip()
        if not message:
            message = f"HTTP {status}" if status != 200 else "无延迟数据"
        return None, message

    def select_proxy(self, group: str, node: str) -> None:
        path = f"/proxies/{urllib.parse.quote(group, safe='')}"
        self.put_json(path, {"name": node})


def _clash_verge_config(verge: Path) -> dict[str, Any]:
    cfg_path = verge / "config.yaml"
    try:
        loaded = yaml.safe_load(cfg_path.read_text(encoding="utf-8", errors="replace"))
        return loaded if isinstance(loaded, dict) else {}
    except Exception:
        return {}


def discover_clash_api(verge: Optional[Path] = None, timeout: float = 2.5) -> ClashAPI:
    """按优先级发现可用的 Clash 控制接口。"""
    verge = verge or verge_dir()
    cfg = _clash_verge_config(verge)
    secret = str(cfg.get("secret") or "")

    unix_candidates: list[str] = []
    service_sock = f"/var/run/clash-verge-service/users/{os.getuid()}/verge-mihomo.sock"
    unix_candidates.append(service_sock)
    for path in sorted(glob.glob("/var/run/clash-verge-service/users/*/verge-mihomo.sock"), reverse=True):
        unix_candidates.append(path)
    cfg_unix = cfg.get("external-controller-unix")
    if isinstance(cfg_unix, str) and cfg_unix.strip():
        unix_candidates.append(cfg_unix.strip())
    unix_candidates.extend(
        [
            str(verge / "verge-mihomo.sock"),
            "/tmp/verge-mihomo.sock",
        ]
    )

    http_candidates: list[str] = []
    controller = cfg.get("external-controller")
    if isinstance(controller, str) and ":" in controller:
        host, port = controller.rsplit(":", 1)
        host = host.strip().strip("[]")
        if host in ("", "0.0.0.0", "::", "127.0.0.1", "localhost"):
            http_candidates.append(f"127.0.0.1:{port.strip()}")
    http_candidates.extend(["127.0.0.1:9097", "127.0.0.1:9090"])

    tried: list[str] = []
    seen: set[tuple[str, str]] = set()

    for sock_path in unix_candidates:
        key = ("unix", sock_path)
        if key in seen:
            continue
        seen.add(key)
        if not os.path.exists(sock_path):
            continue
        tried.append(f"unix:{sock_path}")
        api = ClashAPI("unix", sock_path, secret=secret, timeout=timeout)
        try:
            status, data = api.raw("GET", "/version", timeout=timeout)
            if status == 200 and b"version" in data:
                return api
        except ClashAPIError:
            continue

    for address in http_candidates:
        key = ("http", address)
        if key in seen:
            continue
        seen.add(key)
        tried.append(f"http:{address}")
        api = ClashAPI("http", address, secret=secret, timeout=timeout)
        try:
            status, data = api.raw("GET", "/version", timeout=timeout)
            if status == 200 and b"version" in data:
                return api
        except ClashAPIError:
            continue

    detail = "、".join(tried) if tried else "没有发现任何控制接口"
    raise ClashAPIError(
        "无法连接 Clash 控制接口。请确认 Clash Verge 正在运行并已开启内核。"
        f"（已尝试：{detail}）"
    )


# ---------------------------------------------------------------------------
# Clash Verge Profile 读取
# ---------------------------------------------------------------------------


@dataclass
class ProfileRecord:
    uid: str
    name: str
    file: str
    type: str
    path: Path


@dataclass
class ProfilesState:
    profiles: list[ProfileRecord] = field(default_factory=list)
    by_name: dict[str, ProfileRecord] = field(default_factory=dict)
    by_uid: dict[str, ProfileRecord] = field(default_factory=dict)
    current_uid: Optional[str] = None
    current_name: Optional[str] = None
    current_record: Optional[ProfileRecord] = None


def load_profiles(verge: Optional[Path] = None) -> ProfilesState:
    verge = verge or verge_dir()
    state = ProfilesState()
    profiles_yaml = verge / "profiles.yaml"
    if not profiles_yaml.exists():
        return state
    try:
        doc = yaml.safe_load(profiles_yaml.read_text(encoding="utf-8", errors="replace"))
    except Exception as exc:
        raise EngineError(f"读取 profiles.yaml 失败：{exc}") from exc
    if not isinstance(doc, dict):
        return state

    current_uid = doc.get("current")
    state.current_uid = str(current_uid) if current_uid else None

    items = doc.get("items") or []
    if not isinstance(items, list):
        items = []
    for item in items:
        if not isinstance(item, dict):
            continue
        ptype = str(item.get("type") or "")
        uid = str(item.get("uid") or "")
        name = item.get("name")
        file_name = item.get("file")
        if ptype not in ("remote", "local"):
            continue
        if not uid or not isinstance(name, str) or not name.strip() or not isinstance(file_name, str):
            continue
        rec = ProfileRecord(
            uid=uid,
            name=name.strip(),
            file=file_name,
            type=ptype,
            path=verge / "profiles" / file_name,
        )
        state.profiles.append(rec)
        state.by_uid[uid] = rec
        # 同名时优先保留当前激活的那一个
        if rec.name not in state.by_name or uid == state.current_uid:
            state.by_name[rec.name] = rec

    if state.current_uid:
        rec = state.by_uid.get(state.current_uid)
        if rec:
            state.current_record = rec
            state.current_name = rec.name
    return state


# ---------------------------------------------------------------------------
# 运行中 Clash 的分析：主分组、候选节点
# ---------------------------------------------------------------------------


def is_group(info: Any) -> bool:
    return isinstance(info, dict) and isinstance(info.get("all"), list)


def is_leaf_proxy(name: str, proxies: dict[str, Any]) -> bool:
    if not name or name.upper() in BUILTIN_PROXY_NAMES:
        return False
    info = proxies.get(name)
    return isinstance(info, dict) and not is_group(info)


def _info_pattern(extra_keywords: Optional[list[str]] = None) -> re.Pattern[str]:
    pattern = INFO_NODE_PATTERN.pattern
    extras = [k for k in (extra_keywords or []) if k]
    if extras:
        pattern = pattern + "|" + "|".join(re.escape(k) for k in extras)
    return re.compile(pattern, re.IGNORECASE)


def is_info_node(name: str, pattern: Optional[re.Pattern[str]] = None) -> bool:
    return bool((pattern or INFO_NODE_PATTERN).search(name or ""))


@dataclass
class ActiveContext:
    proxies: dict[str, Any]
    rules: list[dict[str, Any]]
    group_name: str
    group_type: str
    basis: str
    current_raw: Optional[str]
    current_direct: Optional[str]
    raw_leaf_members: list[str]
    candidates: list[str]
    excluded_info: list[str]
    warning: Optional[str]
    matched_preferred: bool


def _direct_leaf_members(group_info: dict[str, Any], proxies: dict[str, Any]) -> list[str]:
    members = group_info.get("all") or []
    result: list[str] = []
    seen: set[str] = set()
    for member in members:
        if not isinstance(member, str) or member in seen:
            continue
        if is_leaf_proxy(member, proxies):
            seen.add(member)
            result.append(member)
    return result


def analyze_active(
    api: ClashAPI,
    preferred_profile_name: Optional[str],
    manual: bool,
    extra_exclude_keywords: Optional[list[str]] = None,
) -> ActiveContext:
    proxies_doc = api.get_json("/proxies")
    proxies = proxies_doc.get("proxies") if isinstance(proxies_doc, dict) else None
    if not isinstance(proxies, dict):
        raise ClashAPIError("Clash API 返回的 /proxies 数据格式异常")

    try:
        rules_doc = api.get_json("/rules")
        rules = rules_doc.get("rules") if isinstance(rules_doc, dict) else []
        if not isinstance(rules, list):
            rules = []
    except ClashAPIError:
        rules = []

    selector_groups: dict[str, dict[str, Any]] = {}
    for name, info in proxies.items():
        if not isinstance(info, dict) or name == "GLOBAL" or not is_group(info):
            continue
        if info.get("type") == "Selector" and _direct_leaf_members(info, proxies):
            selector_groups[name] = info

    if not selector_groups:
        raise EngineError("Clash 中没有找到可手动选择节点的主分组（Selector）。")

    rule_counts: dict[str, int] = {}
    for rule in rules:
        if not isinstance(rule, dict):
            continue
        target = rule.get("proxy") or rule.get("target")
        if isinstance(target, str) and target:
            rule_counts[target] = rule_counts.get(target, 0) + 1

    chosen_group: Optional[str] = None
    basis = ""
    matched_preferred = False

    # 1) Profile 名称与主分组同名：最可靠
    if preferred_profile_name and preferred_profile_name in selector_groups:
        chosen_group = preferred_profile_name
        basis = "profile"
        matched_preferred = True

    # 2) 规则引用次数最多的 Selector 分组
    if chosen_group is None and rule_counts:
        ranked = sorted(
            (
                (rule_counts.get(name, 0), len(_direct_leaf_members(info, proxies)), name)
                for name, info in selector_groups.items()
                if rule_counts.get(name, 0) > 0
            ),
            reverse=True,
        )
        if ranked:
            chosen_group = ranked[0][2]
            basis = "rule"

    # 3) 兜底：包含最多真实节点的 Selector 分组
    if chosen_group is None:
        ranked = sorted(
            (
                (len(_direct_leaf_members(info, proxies)), name)
                for name, info in selector_groups.items()
            ),
            reverse=True,
        )
        if ranked:
            chosen_group = ranked[0][1]
            basis = "largest"

    if chosen_group is None:
        raise EngineError("无法确定要切换的 Clash 分组。")

    group_info = selector_groups[chosen_group]
    raw_leaves = _direct_leaf_members(group_info, proxies)

    pattern = _info_pattern(extra_exclude_keywords)
    excluded_info = [name for name in raw_leaves if is_info_node(name, pattern)]
    candidates = [name for name in raw_leaves if name not in excluded_info]
    if not candidates:
        # 过滤过头时保底使用全部叶子节点，避免没有节点可测
        candidates = list(raw_leaves)
        excluded_info = []

    current_raw = group_info.get("now")
    if not isinstance(current_raw, str):
        current_raw = None
    current_direct = current_raw if current_raw in raw_leaves else None

    warning: Optional[str] = None
    if preferred_profile_name and not matched_preferred:
        if manual:
            warning = (
                f"手动指定的 Profile「{preferred_profile_name}」未在当前 Clash 中生效，"
                f"已自动使用生效分组「{chosen_group}」"
            )
        else:
            warning = f"Profile 名称与分组名不同，已自动识别生效分组「{chosen_group}」"

    return ActiveContext(
        proxies=proxies,
        rules=rules,
        group_name=chosen_group,
        group_type=str(group_info.get("type") or "Selector"),
        basis=basis,
        current_raw=current_raw,
        current_direct=current_direct,
        raw_leaf_members=raw_leaves,
        candidates=candidates,
        excluded_info=excluded_info,
        warning=warning,
        matched_preferred=matched_preferred,
    )


# ---------------------------------------------------------------------------
# 临时测速内核
# ---------------------------------------------------------------------------


def find_mihomo_core() -> str:
    candidates: list[Optional[str]] = [
        os.environ.get("CLASH_MIHOMO_BIN"),
        "/Applications/Clash Verge.app/Contents/MacOS/verge-mihomo",
        "/Applications/Clash Verge.app/Contents/MacOS/verge-mihomo-alpha",
        str(Path.home() / "Applications/Clash Verge.app/Contents/MacOS/verge-mihomo"),
        "/Library/Application Support/clash-verge-service/cores/verge-mihomo",
        shutil.which("verge-mihomo"),
        shutil.which("mihomo"),
        shutil.which("clash-meta"),
        shutil.which("clash"),
    ]
    for candidate in candidates:
        if not candidate:
            continue
        path = Path(candidate)
        try:
            if path.is_file() and os.access(path, os.X_OK):
                return str(path)
        except OSError:
            continue
    raise EngineError("找不到 Mihomo 内核。请确认已安装 Clash Verge，且应用位于“应用程序”文件夹。")


def find_curl() -> str:
    for candidate in ("/usr/bin/curl", shutil.which("curl")):
        if candidate and os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    raise EngineError("找不到系统自带的 curl 命令。")


def allocate_free_ports(count: int) -> list[int]:
    sockets: list[socket.socket] = []
    ports: list[int] = []
    try:
        for _ in range(count):
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(("127.0.0.1", 0))
            ports.append(int(sock.getsockname()[1]))
            sockets.append(sock)
    finally:
        for sock in sockets:
            try:
                sock.close()
            except Exception:
                pass
    return ports


def _valid_ipv4_list(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    result: list[str] = []
    for item in value:
        if not isinstance(item, str):
            continue
        text = item.strip()
        try:
            ip = ipaddress.ip_address(text)
            if ip.version == 4:
                result.append(str(ip))
        except ValueError:
            continue
    return result


def build_test_dns(profile_doc: dict[str, Any]) -> dict[str, Any]:
    """构造精简 DNS 配置，避免 geosite/geoip 初始化拖慢临时内核。"""
    profile_dns = profile_doc.get("dns") if isinstance(profile_doc.get("dns"), dict) else {}
    defaults = _valid_ipv4_list(profile_dns.get("default-nameserver")) or DEFAULT_DNS_SERVERS[:2]
    proxy_ns = _valid_ipv4_list(profile_dns.get("proxy-server-nameserver")) or DEFAULT_DNS_SERVERS
    nameservers = _valid_ipv4_list(profile_dns.get("nameserver")) or DEFAULT_DNS_SERVERS[:2]
    return {
        "enable": True,
        "ipv6": True,
        "default-nameserver": defaults,
        "enhanced-mode": "fake-ip",
        "fake-ip-range": "198.18.0.1/16",
        "nameserver": nameservers,
        "proxy-server-nameserver": proxy_ns,
    }


def detect_physical_interface() -> Optional[str]:
    """识别当前默认出口的物理网卡。

    当 Clash 开启 TUN 模式时，临时测速内核必须绑定物理网卡，
    否则其出站流量会被 TUN 再次捕获并经由当前节点二次代理，
    导致测速结果受当前节点影响。
    """
    candidates: list[str] = []
    try:
        result = subprocess.run(
            ["/sbin/route", "-n", "get", "default"],
            capture_output=True,
            text=True,
            timeout=2.0,
        )
        match = re.search(r"interface:\s*(\S+)", result.stdout or "")
        if match:
            candidates.append(match.group(1))
    except Exception:
        pass
    try:
        result = subprocess.run(
            ["/sbin/ifconfig", "-l"],
            capture_output=True,
            text=True,
            timeout=2.0,
        )
        for name in (result.stdout or "").split():
            if name.startswith(("en", "eth")):
                candidates.append(name)
    except Exception:
        pass

    virtual_prefixes = ("utun", "tun", "ppp", "lo", "awdl", "llw", "bridge", "ap", "gif", "stf", "anpi")
    seen: set[str] = set()
    for name in candidates:
        if not name or name in seen:
            continue
        seen.add(name)
        if name.startswith(virtual_prefixes):
            continue
        try:
            socket.if_nametoindex(name)
            return name
        except OSError:
            continue
    return None


def build_test_config(
    proxies: list[dict[str, Any]],
    listeners: list[dict[str, Any]],
    profile_doc: dict[str, Any],
    interface_name: Optional[str] = None,
) -> dict[str, Any]:
    config: dict[str, Any] = {
        "mode": "rule",
        "log-level": "warning",
        "ipv6": True,
        "tcp-concurrent": True,
        "unified-delay": True,
        "dns": build_test_dns(profile_doc),
        "proxies": proxies,
        "listeners": listeners,
        "rules": ["MATCH,DIRECT"],
    }
    if interface_name:
        config["interface-name"] = interface_name
    return config


def _terminate_process(proc: Optional[subprocess.Popen[Any]], wait_seconds: float = 3.0) -> None:
    if proc is None:
        return
    try:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=wait_seconds)
            except subprocess.TimeoutExpired:
                proc.kill()
                try:
                    proc.wait(timeout=2.0)
                except Exception:
                    pass
    except Exception:
        pass


# ---------------------------------------------------------------------------
# 结果与报告
# ---------------------------------------------------------------------------


@dataclass
class NodeResult:
    name: str
    latency_ms: Optional[int] = None
    speed_mbps: float = 0.0
    bytes_downloaded: int = 0
    total_seconds: float = 0.0
    ttfb_seconds: float = 0.0
    status: str = "pending"  # ok / offline / speed_failed / skipped / missing
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


@dataclass
class CycleReport:
    started_at: str
    profile: str
    group: str
    basis: str
    current_before: Optional[str]
    current_after: Optional[str]
    best: str
    best_speed_mbps: float
    best_latency_ms: Optional[int]
    chosen: str
    chosen_speed_mbps: float
    switched: bool
    reason: str
    candidates_total: int
    live_count: int
    tested_count: int
    skipped_count: int
    data_bytes: int
    elapsed_seconds: float
    results: list[NodeResult]
    warning: Optional[str] = None
    api: str = ""
    scan_mode: str = SCAN_MODE_FULL

    def to_dict(self) -> dict[str, Any]:
        d = dataclasses.asdict(self)
        d["results"] = [r.to_dict() for r in self.results]
        return d

    def summary(self) -> str:
        mode_text = "智能抽样" if self.scan_mode == SCAN_MODE_SMART else "全量测速"
        lines = [
            f"Profile: {self.profile}  |  分组: {self.group}  |  接口: {self.api}",
            f"候选 {self.candidates_total}，在线 {self.live_count}，完成测速 {self.tested_count}，未测 {self.skipped_count}（{mode_text}）",
            f"本轮最快: {self.best}  {self.best_speed_mbps:.1f} Mbps（延迟 {self.best_latency_ms} ms）",
            f"最终节点: {self.chosen}  {self.chosen_speed_mbps:.1f} Mbps",
            f"是否切换: {'是' if self.switched else '否'}  |  {self.reason}",
            f"流量: {self.data_bytes / 1_000_000:.1f} MB  |  用时: {self.elapsed_seconds:.1f} s",
        ]
        if self.warning:
            lines.append(f"注意: {self.warning}")
        lines.append("--- 节点结果（按速度降序）---")
        for r in sorted(self.results, key=lambda x: (-x.speed_mbps, x.latency_ms if x.latency_ms is not None else 10**9)):
            if r.status == "ok":
                lines.append(f"  {r.speed_mbps:6.1f} Mbps  {r.latency_ms:>4} ms  {r.name}")
            elif r.status == "offline":
                lines.append(f"  离线（延迟测试失败）          {r.name}")
            elif r.status == "skipped":
                lines.append(f"  {r.note or '跳过（本轮时间预算用尽）'}      {r.name}")
            else:
                note = f"（{r.note}）" if r.note else ""
                lines.append(f"  测速失败{note}                {r.name}")
        return "\n".join(lines)


def select_smart_batch(
    live: list[str],
    latency_map: dict[str, Optional[int]],
    candidates: list[str],
    current_direct: Optional[str],
    last_best: Optional[str],
    last_tested_round: dict[str, int],
    budget: int,
) -> list[str]:
    """智能抽样：为大订阅挑选本轮实际做带宽测速的节点。

    规则：
    1. 当前正在使用的节点（在线时）必定测速——用于判断是否切换；
    2. 上一轮选出的最快节点必定测速——用于验证它是否仍然最快；
    3. 其余名额按「最久未测优先 → 延迟低优先 → 订阅原顺序」轮转补齐。
    这样每轮只测少量节点，但多轮下来整个订阅的节点都会被均匀测到。
    """
    live_set = set(live)
    order_index = {name: i for i, name in enumerate(candidates)}
    selected: list[str] = []

    def add(name: Optional[str]) -> None:
        if name and name in live_set and name not in selected:
            selected.append(name)

    add(current_direct)
    add(last_best)

    remaining = [n for n in live if n not in selected]
    remaining.sort(
        key=lambda n: (
            last_tested_round.get(n, -1),
            latency_map.get(n) or 10**9,
            order_index.get(n, 10**9),
        )
    )
    for name in remaining:
        if len(selected) >= budget:
            break
        selected.append(name)
    return selected


# ---------------------------------------------------------------------------
# 引擎
# ---------------------------------------------------------------------------


class SpeedSelectorEngine:
    def __init__(self, home: Optional[Path] = None, console_log: bool = False):
        self.home = home or app_home()
        self.home.mkdir(parents=True, exist_ok=True)
        (self.home / "logs").mkdir(parents=True, exist_ok=True)
        configure_logging(self.home / "logs" / "app.log", console=console_log)
        self.log = logging.getLogger("engine")

        self._lock = threading.RLock()
        self._proc_lock = threading.Lock()
        self._settings = Settings.load(self.home / "settings.json")

        self._manual_profile: Optional[str] = self._settings.manual_profile
        self._selected_profile: Optional[str] = None
        self._last_active_uid: Optional[str] = self._settings.last_active_uid
        self._profile_initialized = False

        self._paused = False
        self._force_next = False
        self._single_run = False
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._worker: Optional[threading.Thread] = None

        self._core_proc: Optional[subprocess.Popen[Any]] = None
        self._curl_proc: Optional[subprocess.Popen[Any]] = None
        self._active_tmpdir: Optional[Path] = None
        self._priority_nodes: set[str] = set()  # 上一轮因时间预算被跳过的节点，下一轮优先测
        self._force_full_round = False  # “立即全量测速”仅对下一轮生效
        self._round_index = 0
        self._node_last_round: dict[str, int] = {}  # 节点名 → 最近一次测速的轮次号（智能抽样轮转用）
        self._last_best_name: Optional[str] = None  # 上一轮最快节点（智能抽样必测）
        self._rotation_signature: Optional[tuple[str, ...]] = None  # 候选节点集合签名，变化时重置轮转

        self._snapshot: dict[str, Any] = {
            "version": 0,
            "phase": "idle",
            "paused": False,
            "profile": None,
            "effective_profile": None,
            "active_profile": None,
            "manual": False,
            "profiles": [],
            "group": None,
            "warning": None,
            "last_error": None,
            "api": None,
            "current_before": None,
            "current_after": None,
            "chosen": None,
            "chosen_speed": 0.0,
            "best": None,
            "best_speed": 0.0,
            "best_latency": None,
            "last_cycle_time": None,
            "elapsed": 0.0,
            "data_bytes": 0,
            "candidates_total": 0,
            "live_count": 0,
            "tested_count": 0,
            "skipped_count": 0,
            "results": [],
            "progress_done": 0,
            "progress_total": 0,
            "progress_node": None,
            "profile_record": None,
            "switched": False,
            "reason": "",
            "scan_mode": None,
        }

        # 启动时同步一次 Profile（只读本地文件，很快）
        try:
            self._sync_profile(initial=True)
        except Exception as exc:
            self.log.warning("初始化 Profile 状态失败：%s", exc)

    # ----- 生命周期 ---------------------------------------------------------

    def start(self) -> None:
        with self._lock:
            if self._worker and self._worker.is_alive():
                return
            self._stop.clear()
            self._worker = threading.Thread(target=self._worker_loop, name="speed-selector-worker", daemon=True)
            self._worker.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        with self._proc_lock:
            procs = [self._curl_proc, self._core_proc]
        for proc in procs:
            _terminate_process(proc, wait_seconds=2.0)
        worker = self._worker
        if worker and worker.is_alive() and worker is not threading.current_thread():
            worker.join(timeout=5.0)
        tmp = self._active_tmpdir
        if tmp:
            shutil.rmtree(tmp, ignore_errors=True)

    # ----- 快照 -------------------------------------------------------------

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            snap = dict(self._snapshot)
            snap["results"] = [dict(r) for r in snap.get("results", [])]
            snap["profiles"] = list(snap.get("profiles", []))
            snap["settings"] = dataclasses.asdict(self._settings)
            return snap

    def _snap_update(self, **kwargs: Any) -> None:
        with self._lock:
            self._snapshot.update(kwargs)
            self._snapshot["paused"] = self._paused
            self._snapshot["version"] += 1

    def _set_error(self, message: str) -> None:
        self.log.error("测速失败：%s", message)
        self._snap_update(
            phase="error",
            last_error=message,
            progress_done=0,
            progress_total=0,
            progress_node=None,
        )

    # ----- Profile 同步与手动指定 -------------------------------------------

    def _sync_profile(self, initial: bool = False) -> bool:
        """同步 Clash Verge 的 Profile 状态。返回 Profile/分组状态是否有变化。"""
        try:
            state = load_profiles()
        except Exception as exc:
            self.log.warning("读取 Clash Verge Profile 列表失败：%s", exc)
            return False

        names = [rec.name for rec in state.profiles]
        current_uid = state.current_uid
        current_name = state.current_name
        log = self.log
        changed = False

        with self._lock:
            old_active = self._last_active_uid
            old_selected = self._selected_profile
            old_manual = self._manual_profile
            old_snapshot_active = self._snapshot.get("active_profile")

            active_changed = bool(current_uid and old_active and current_uid != old_active)
            if active_changed:
                old_name = self._snapshot.get("active_profile") or old_active
                if initial:
                    log.info("检测到 Clash Profile 自上次运行后已切换：%s → %s", old_name, current_name)
                else:
                    log.info("检测到 Clash Profile 已切换：%s → %s", old_name, current_name)
                self._manual_profile = None
                self._selected_profile = current_name
                self._last_active_uid = current_uid
                changed = True
            elif not self._profile_initialized:
                # 首次启动：优先沿用仍然有效的手动指定
                if self._manual_profile:
                    rec = state.by_name.get(self._manual_profile)
                    if rec:
                        self._manual_profile = rec.name
                        self._selected_profile = rec.name
                    else:
                        self._manual_profile = None
                        self._selected_profile = current_name
                else:
                    self._selected_profile = current_name
                self._last_active_uid = current_uid
                changed = True
            else:
                if self._manual_profile:
                    rec = state.by_name.get(self._manual_profile)
                    if rec:
                        self._selected_profile = rec.name
                    else:
                        # 手动指定的 Profile 已不存在，回退到自动跟随
                        log.info("手动指定的 Profile「%s」已不存在，回退为自动跟随", self._manual_profile)
                        self._manual_profile = None
                        self._selected_profile = current_name
                        changed = True
                else:
                    self._selected_profile = current_name
                self._last_active_uid = current_uid

            self._profile_initialized = True
            self._settings.manual_profile = self._manual_profile
            self._settings.last_active_uid = current_uid

            # 只在状态变化时写盘，避免定时轮询造成无意义 IO
            if changed or initial or old_active != current_uid:
                try:
                    self._settings.save(self.home / "settings.json")
                except Exception as exc:
                    log.warning("保存设置失败：%s", exc)

            snapshot_changed = (
                changed
                or old_selected != self._selected_profile
                or old_manual != self._manual_profile
                or old_snapshot_active != current_name
                or self._snapshot.get("profiles") != names
            )
            if snapshot_changed:
                self._snap_update(
                    profiles=names,
                    profile=self._selected_profile,
                    active_profile=current_name,
                    manual=bool(self._manual_profile),
                )
        return changed

    def poll_profile_change(self) -> bool:
        """供 UI 定时调用：发现 Clash 切换了 Profile 时立即同步并触发测速。"""
        try:
            state = load_profiles()
        except Exception:
            return False
        with self._lock:
            needs_sync = False
            if state.current_uid and self._last_active_uid and state.current_uid != self._last_active_uid:
                needs_sync = True
            if self._manual_profile and self._manual_profile not in state.by_name:
                needs_sync = True
            if (
                not needs_sync
                and not self._manual_profile
                and state.current_name
                and state.current_name != self._selected_profile
            ):
                needs_sync = True
            if not needs_sync:
                return False
        changed = self._sync_profile(initial=False)
        if changed:
            with self._lock:
                self._force_next = True
            self._wake.set()
        return changed

    def set_manual_profile(self, name: str) -> str:
        """用户手动输入当前使用的 Profile 名称。"""
        raw = (name or "").strip()
        if not raw:
            raise ValueError("Profile 名称不能为空。")
        state = load_profiles()
        rec = state.by_name.get(raw)
        if rec is None:
            folded = raw.casefold()
            for candidate in state.profiles:
                if candidate.name.casefold() == folded:
                    rec = candidate
                    break
        if rec is None:
            available = "、".join(p.name for p in state.profiles) or "（未读取到 Profile 列表）"
            raise ValueError(f"未找到名为「{raw}」的 Profile。\n\nClash Verge 中现有的 Profile：{available}")

        with self._lock:
            self._manual_profile = rec.name
            self._selected_profile = rec.name
            self._settings.manual_profile = rec.name
            try:
                self._settings.save(self.home / "settings.json")
            except Exception as exc:
                self.log.warning("保存设置失败：%s", exc)
            self._snap_update(
                profile=rec.name,
                manual=True,
                profiles=[p.name for p in state.profiles],
                active_profile=state.current_name,
            )
            self._force_next = True
        self.log.info("用户手动指定当前 Profile：%s", rec.name)
        self._wake.set()
        return rec.name

    def set_auto_profile(self) -> None:
        """清除手动指定，改为自动跟随 Clash Verge 当前 Profile。"""
        state = load_profiles()
        with self._lock:
            self._manual_profile = None
            self._selected_profile = state.current_name
            self._settings.manual_profile = None
            try:
                self._settings.save(self.home / "settings.json")
            except Exception as exc:
                self.log.warning("保存设置失败：%s", exc)
            self._snap_update(
                profile=self._selected_profile,
                manual=False,
                profiles=[p.name for p in state.profiles],
                active_profile=state.current_name,
            )
            self._force_next = True
        self.log.info("已切换为自动跟随 Clash 当前 Profile：%s", state.current_name)
        self._wake.set()

    # ----- 运行控制 ---------------------------------------------------------

    def trigger_now(self) -> None:
        with self._lock:
            self._force_next = True
            if self._paused:
                self._single_run = True
        self._wake.set()

    def trigger_full_scan(self) -> None:
        """立即执行一轮全量测速（本轮测试全部在线节点，完成后恢复所设置的测速模式）。"""
        with self._lock:
            self._force_full_round = True
            self._force_next = True
            if self._paused:
                self._single_run = True
        self.log.info("用户触发「立即全量测速」")
        self._wake.set()

    def set_paused(self, paused: bool) -> None:
        with self._lock:
            self._paused = bool(paused)
            if paused:
                self._force_next = False
                self._single_run = False
            else:
                self._force_next = True
            self._snapshot["paused"] = self._paused
            self._snapshot["version"] += 1
        self.log.info("自动优选已%s", "暂停" if paused else "继续")
        self._wake.set()

    def update_settings(self, **kwargs: Any) -> Settings:
        with self._lock:
            for key, value in kwargs.items():
                if not hasattr(self._settings, key):
                    continue
                if key == "interval_seconds":
                    value = int(_clamp(float(value), 15, 3600))
                elif key == "payload_bytes":
                    value = int(_clamp(float(value), 64 * 1024, 32 * 1024 * 1024))
                elif key == "timeout_seconds":
                    value = float(_clamp(float(value), 2.0, 30.0))
                elif key == "switch_margin_percent":
                    value = float(_clamp(float(value), 0.0, 100.0))
                elif key == "scan_mode":
                    value = str(value)
                    if value not in (SCAN_MODE_SMART, SCAN_MODE_FULL):
                        continue
                elif key == "smart_budget":
                    value = int(_clamp(float(value), 3, 64))
                setattr(self._settings, key, value)
            try:
                self._settings.save(self.home / "settings.json")
            except Exception as exc:
                self.log.warning("保存设置失败：%s", exc)
            result = dataclasses.replace(self._settings)
            self._snapshot["version"] += 1
        self.log.info("设置已更新：%s", kwargs)
        # 唤醒等待循环以应用新的间隔（不强制立即测速）
        self._wake.set()
        return result

    def _settings_copy(self) -> Settings:
        with self._lock:
            return dataclasses.replace(self._settings)

    # ----- 工作线程 ---------------------------------------------------------

    def _worker_loop(self) -> None:
        self.log.info("工作线程启动，版本 %s", APP_VERSION)
        while not self._stop.is_set():
            with self._lock:
                paused = self._paused
                single = self._single_run
                self._force_next = False
            if paused and not single:
                self._wake.wait(timeout=0.5)
                self._wake.clear()
                continue
            if single:
                with self._lock:
                    self._single_run = False

            cycle_start = time.monotonic()
            had_error = False
            try:
                self.run_cycle()
            except CancelledError:
                self.log.info("测速已取消")
                break
            except Exception as exc:
                if self._stop.is_set():
                    break
                had_error = True
                self._set_error(str(exc))

            # 等待下一轮；期间可被“立即测速 / 暂停 / 修改间隔 / 修改 Profile”唤醒
            while not self._stop.is_set():
                with self._lock:
                    if self._force_next:
                        self._force_next = False
                        self._wake.clear()
                        break
                    paused = self._paused
                    single = self._single_run
                    interval = float(self._settings.interval_seconds)
                if paused and not single:
                    break
                effective_interval = min(interval, 5.0) if had_error else interval
                remaining = (cycle_start + effective_interval) - time.monotonic()
                if remaining <= 0:
                    break
                woke = self._wake.wait(timeout=min(remaining, 0.5))
                if woke:
                    self._wake.clear()
        self.log.info("工作线程退出")

    # ----- 进程管理 ---------------------------------------------------------

    def _register_proc(self, kind: str, proc: Optional[subprocess.Popen[Any]]) -> None:
        with self._proc_lock:
            if kind == "core":
                self._core_proc = proc
            else:
                self._curl_proc = proc
        if proc is not None and self._stop.is_set():
            _terminate_process(proc, wait_seconds=1.0)

    def _check_cancelled(self) -> None:
        if self._stop.is_set():
            raise CancelledError("已停止")

    # ----- 单轮测速 ---------------------------------------------------------

    def run_cycle(self, switch: bool = True, force_full: bool = False) -> CycleReport:
        """执行一轮完整测速。switch=False 时只测速不实际切换（用于试运行）；force_full=True 时本轮全量测速。"""
        cycle_start = time.monotonic()
        started_at = _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        self._check_cancelled()

        # 1) 同步 Profile
        self._sync_profile(initial=False)
        settings = self._settings_copy()
        with self._lock:
            selected = self._selected_profile
            manual = bool(self._manual_profile)

        self._snap_update(
            phase="connecting",
            last_error=None,
            progress_done=0,
            progress_total=0,
            progress_node=None,
            group=None,
            warning=None,
        )

        # 2) 连接 Clash 并分析主分组
        api = discover_clash_api()
        self._snap_update(api=api.describe())
        self.log.info(
            "开始测速：Profile=%s（%s），分组候选分析中，接口=%s",
            selected or "未识别",
            "手动" if manual else "自动",
            api.describe(),
        )

        context = analyze_active(api, selected, manual, settings.extra_exclude_keywords)
        self._check_cancelled()

        # 3) 找到当前生效分组对应的 Profile 文件
        state = load_profiles()
        record: Optional[ProfileRecord] = state.by_name.get(context.group_name)
        if record is None and selected:
            record = state.by_name.get(selected)
        if record is None:
            record = state.current_record
        if record is None:
            raise EngineError(
                f"找不到与当前生效分组「{context.group_name}」对应的 Profile 文件，无法读取节点定义。"
            )
        if not record.path.exists():
            raise EngineError(f"Profile 文件不存在：{record.path}")

        try:
            profile_doc = yaml.safe_load(record.path.read_text(encoding="utf-8", errors="replace"))
        except Exception as exc:
            raise EngineError(f"读取 Profile「{record.name}」失败：{exc}") from exc
        if not isinstance(profile_doc, dict):
            raise EngineError(f"Profile「{record.name}」内容格式异常。")

        yaml_proxies = profile_doc.get("proxies")
        if not isinstance(yaml_proxies, list) or not yaml_proxies:
            raise EngineError(
                f"Profile「{record.name}」没有可直接读取的 proxies（可能使用了 proxy-providers），暂不支持测速。"
            )
        proxies = [p for p in yaml_proxies if isinstance(p, dict) and isinstance(p.get("name"), str)]
        yaml_names = {str(p["name"]) for p in proxies}

        candidates = [name for name in context.candidates if name in yaml_names]
        missing = [name for name in context.candidates if name not in yaml_names]
        if missing:
            self.log.warning("以下节点在 Profile 文件中没有定义，已跳过：%s", "、".join(missing))
        if not candidates:
            raise EngineError(
                f"Profile「{record.name}」中的节点定义与 Clash 当前运行的节点不匹配，无法测速。"
            )

        self._snap_update(
            profile=selected or record.name,
            effective_profile=record.name,
            group=context.group_name,
            warning=context.warning,
            candidates_total=len(context.candidates),
            chosen=None,
            chosen_speed=0.0,
            best=None,
            best_speed=0.0,
            best_latency=None,
            data_bytes=0,
            live_count=0,
            tested_count=0,
            skipped_count=0,
            current_before=context.current_direct or context.current_raw,
            current_after=None,
            switched=False,
            reason="",
        )

        self.log.info(
            "生效 Profile=%s，分组=%s（依据=%s），候选 %d 个（排除信息节点 %d 个：%s）",
            record.name,
            context.group_name,
            context.basis,
            len(candidates),
            len(context.excluded_info),
            "、".join(context.excluded_info) or "无",
        )
        if context.warning:
            self.log.warning(context.warning)

        # 4) 延迟预筛（并发，经当前 Clash 内核直接测节点，不切换节点）
        self._snap_update(phase="latency", progress_done=0, progress_total=len(candidates), progress_node=None)
        latency_map: dict[str, Optional[int]] = {}
        latency_note: dict[str, str] = {}

        def _lat(name: str) -> tuple[str, Optional[int], str]:
            if self._stop.is_set():
                return name, None, "已停止"
            try:
                delay, note = api.delay_test(name, settings.latency_url, settings.latency_timeout_ms)
                return name, delay, note
            except ClashAPIError as exc:
                return name, None, str(exc)

        workers = min(8, max(1, len(candidates)))
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers, thread_name_prefix="latency") as pool:
            futures = [pool.submit(_lat, name) for name in candidates]
            for future in concurrent.futures.as_completed(futures):
                name, delay, note = future.result()
                latency_map[name] = delay
                latency_note[name] = note
        self._check_cancelled()

        live = [name for name in candidates if (latency_map.get(name) or 0) > 0]
        offline = [name for name in candidates if name not in live]
        self.log.info(
            "延迟预筛完成：在线 %d 个，离线 %d 个%s",
            len(live),
            len(offline),
            f"（离线：{'、'.join(offline)}）" if offline else "",
        )
        if not live:
            raise EngineError("所有候选节点延迟测试均失败，可能 Clash 未联网或节点全部失效；已保持当前节点不变。")

        # 5) 决定本轮测速名单：全量 or 智能抽样（省时省流）
        with self._lock:
            priority = set(self._priority_nodes)
            force_full = force_full or self._force_full_round
            self._force_full_round = False
            last_best_name = self._last_best_name
            round_index = self._round_index
            last_tested = dict(self._node_last_round)

        signature = tuple(sorted(candidates))
        if signature != self._rotation_signature:
            if self._rotation_signature is not None:
                self.log.info(
                    "候选节点列表已变化（%d → %d 个），重置智能抽样轮转记录",
                    len(self._rotation_signature),
                    len(signature),
                )
                round_index = 0
                last_tested = {}
                last_best_name = None
            self._rotation_signature = signature
            with self._lock:
                self._round_index = round_index
                self._node_last_round = last_tested
                self._last_best_name = last_best_name

        order_index = {name: i for i, name in enumerate(candidates)}
        smart_active = (
            not force_full
            and settings.scan_mode == SCAN_MODE_SMART
            and len(live) > settings.smart_budget
        )
        if smart_active:
            test_order = select_smart_batch(
                live=live,
                latency_map=latency_map,
                candidates=candidates,
                current_direct=context.current_direct,
                last_best=last_best_name,
                last_tested_round=last_tested,
                budget=settings.smart_budget,
            )
            self.log.info(
                "智能抽样：本轮测速 %d/%d 个在线节点（每轮名额 %d；当前节点与上轮最快必测，其余按最久未测轮转）",
                len(test_order),
                len(live),
                settings.smart_budget,
            )
        else:
            test_order = sorted(
                live,
                key=lambda n: (
                    0 if n in priority else 1,
                    latency_map.get(n) or 10**9,
                    order_index.get(n, 10**9),
                ),
            )
            if force_full and settings.scan_mode == SCAN_MODE_SMART:
                self.log.info("本轮执行全量测速：%d 个在线节点", len(test_order))

        mode_label = SCAN_MODE_SMART if smart_active else SCAN_MODE_FULL
        test_order_set = set(test_order)
        self._snap_update(phase="speed", live_count=len(live), progress_done=0, progress_total=len(test_order))
        result_map: dict[str, NodeResult] = {}
        for name in offline:
            result_map[name] = NodeResult(
                name=name,
                latency_ms=None,
                status="offline",
                note=latency_note.get(name) or "延迟测试失败",
            )
        for name in missing:
            result_map[name] = NodeResult(name=name, latency_ms=None, status="missing", note="Profile 中无定义")

        for name in candidates:
            if name in result_map:
                continue
            result_map[name] = NodeResult(
                name=name,
                latency_ms=latency_map.get(name),
                status="pending",
            )

        # 智能抽样：本轮没有抽中的在线节点标记为 skipped（不消耗测速流量）
        for name in live:
            if name not in test_order_set:
                result_map[name] = NodeResult(
                    name=name,
                    latency_ms=latency_map.get(name),
                    status="skipped",
                    note="智能抽样：本轮未抽中",
                )

        core = find_mihomo_core()
        curl = find_curl()
        core_proc: Optional[subprocess.Popen[Any]] = None
        log_handle = None
        tmpdir: Optional[Path] = None
        try:
            tmpdir = Path(tempfile.mkdtemp(prefix="clash-speed-selector-"))
            self._active_tmpdir = tmpdir
            ports = allocate_free_ports(len(test_order))
            port_map = dict(zip(test_order, ports))
            listeners = [
                {
                    "name": f"bench{i}",
                    "type": "mixed",
                    "port": port_map[name],
                    "listen": "127.0.0.1",
                    "proxy": name,
                }
                for i, name in enumerate(test_order)
            ]
            interface_name = detect_physical_interface()
            if interface_name:
                self.log.info("临时测速内核绑定物理网卡 %s（绕过 TUN，避免二次代理）", interface_name)
            else:
                self.log.warning("未能识别物理网卡，临时测速流量可能经过 TUN，测速结果可能受当前节点影响")
            config = build_test_config(proxies, listeners, profile_doc, interface_name=interface_name)
            config_file = tmpdir / "config.yaml"
            config_file.write_text(
                yaml.safe_dump(config, allow_unicode=True, sort_keys=False), encoding="utf-8"
            )
            core_log = tmpdir / "core.log"
            log_handle = open(core_log, "w", encoding="utf-8")
            core_proc = subprocess.Popen(
                [core, "-d", str(tmpdir), "-f", str(config_file)],
                stdin=subprocess.DEVNULL,
                stdout=log_handle,
                stderr=subprocess.STDOUT,
                close_fds=True,
            )
            self._register_proc("core", core_proc)
            self._wait_for_core(core_proc, core_log, ports, timeout=10.0)
            self._check_cancelled()

            deadline = cycle_start + max(12.0, settings.interval_seconds - settings.timeout_seconds - 0.5)
            done = 0
            for name in test_order:
                self._check_cancelled()
                if time.monotonic() > deadline:
                    remaining = len(test_order) - done
                    self.log.warning("本轮测速时间预算用尽，跳过剩余 %d 个节点", remaining)
                    break
                self._snap_update(progress_done=done, progress_total=len(test_order), progress_node=name)
                res = self._benchmark_node(
                    curl=curl,
                    port=port_map[name],
                    name=name,
                    latency_ms=latency_map.get(name),
                    settings=settings,
                )
                result_map[name] = res
                done += 1
                if res.status == "ok":
                    self.log.info(
                        "测速 %d/%d：%6.1f Mbps | 延迟 %s ms | 用时 %.2fs | %s",
                        done,
                        len(test_order),
                        res.speed_mbps,
                        res.latency_ms,
                        res.total_seconds,
                        name,
                    )
                else:
                    self.log.info(
                        "测速 %d/%d：失败（%s） | 延迟 %s ms | 用时 %.2fs | %s",
                        done,
                        len(test_order),
                        res.note or res.status,
                        res.latency_ms,
                        res.total_seconds,
                        name,
                    )
                self._snap_update(
                    progress_done=done,
                    progress_total=len(test_order),
                    progress_node=None,
                    tested_count=done,
                    data_bytes=sum(r.bytes_downloaded for r in result_map.values()),
                )
        finally:
            self._register_proc("curl", None)
            _terminate_process(core_proc, wait_seconds=3.0)
            self._register_proc("core", None)
            if log_handle is not None:
                try:
                    log_handle.close()
                except Exception:
                    pass
            self._active_tmpdir = None
            if tmpdir is not None:
                shutil.rmtree(tmpdir, ignore_errors=True)

        self._check_cancelled()

        # 未测到的在线节点标记为跳过
        for name in test_order:
            res = result_map.get(name)
            if res is not None and res.status == "pending":
                result_map[name] = NodeResult(
                    name=name,
                    latency_ms=latency_map.get(name),
                    status="skipped",
                    note="本轮时间预算用尽",
                )

        results = list(result_map.values())
        eligible = [r for r in results if r.status == "ok" and r.speed_mbps > 0]
        tested_count = sum(1 for r in results if r.status == "ok")
        skipped_count = sum(1 for r in results if r.status == "skipped")
        data_bytes = sum(r.bytes_downloaded for r in results)
        with self._lock:
            self._priority_nodes = {
                r.name for r in results if r.status == "skipped" and r.note == "本轮时间预算用尽"
            }
            # 记录本轮实际测过的节点与轮次号，供下一轮智能抽样轮转排序
            for r in results:
                if r.status in ("ok", "speed_failed"):
                    self._node_last_round[r.name] = round_index
            self._round_index = round_index + 1

        # 先把本轮结果写入快照，即使后面没有可用节点也能在菜单里看到
        self._snap_update(
            results=[r.to_dict() for r in results],
            live_count=len(live),
            tested_count=tested_count,
            skipped_count=skipped_count,
            data_bytes=data_bytes,
        )
        if not eligible:
            raise EngineError("在线节点均未能完成带宽测速，已保持当前节点不变。")

        best = max(
            eligible,
            key=lambda r: (r.speed_mbps, -(r.latency_ms if r.latency_ms is not None else 10**9)),
        )
        with self._lock:
            self._last_best_name = best.name
        current_direct = context.current_direct
        current_before = current_direct or context.current_raw
        current_res = result_map.get(current_direct) if current_direct else None
        margin = float(settings.switch_margin_percent)

        chosen = best
        reason = ""
        if not switch:
            if current_res is not None and current_res.status == "ok" and current_res.speed_mbps > 0:
                chosen = current_res
            else:
                chosen = best
            reason = "试运行：只测速，未实际切换节点"
        elif current_direct is None:
            chosen = best
            reason = f"当前分组指向「{context.current_raw or '未知'}」，直接选择本轮最快节点"
        elif current_direct == best.name:
            chosen = best
            reason = "当前节点就是本轮最快节点"
        elif current_res is None or current_res.status != "ok" or current_res.speed_mbps <= 0:
            chosen = best
            detail = current_res.note if current_res is not None and current_res.note else (
                current_res.status if current_res is not None else "未参与测速"
            )
            reason = f"当前节点不可用（{detail}），切换到本轮最快节点"
        else:
            required = current_res.speed_mbps * (1.0 + margin / 100.0)
            if best.speed_mbps >= required and best.speed_mbps > current_res.speed_mbps:
                chosen = best
                gain = (best.speed_mbps / current_res.speed_mbps - 1.0) * 100.0
                reason = f"新节点快 {gain:.1f}%，达到 {margin:g}% 切换门槛"
            else:
                chosen = current_res
                reason = (
                    f"保持当前节点：本轮最快 {best.speed_mbps:.1f} Mbps，"
                    f"当前 {current_res.speed_mbps:.1f} Mbps，未达到 {margin:g}% 切换门槛"
                )

        # 6) 切换节点
        switched = False
        current_after = current_direct
        if switch and chosen.name != current_direct:
            self._snap_update(phase="switching", progress_node=chosen.name)
            self.log.info("正在切换分组「%s」：%s → %s", context.group_name, current_before or "未知", chosen.name)
            try:
                api.select_proxy(context.group_name, chosen.name)
            except ClashAPIError as exc:
                raise EngineError(f"切换节点失败：{exc}") from exc
            verify_doc = api.get_json("/proxies")
            verify_proxies = verify_doc.get("proxies") if isinstance(verify_doc, dict) else {}
            verify_group = verify_proxies.get(context.group_name) if isinstance(verify_proxies, dict) else None
            now = verify_group.get("now") if isinstance(verify_group, dict) else None
            if now != chosen.name:
                raise EngineError(f"切换后校验失败：分组当前节点为「{now}」，期望「{chosen.name}」。")
            switched = True
            current_after = chosen.name
        else:
            current_after = chosen.name

        elapsed = time.monotonic() - cycle_start
        self._snap_update(
            phase="done",
            profile=selected or record.name,
            effective_profile=record.name,
            group=context.group_name,
            warning=context.warning,
            last_error=None,
            current_before=current_before,
            current_after=current_after,
            chosen=chosen.name,
            chosen_speed=chosen.speed_mbps,
            best=best.name,
            best_speed=best.speed_mbps,
            best_latency=best.latency_ms,
            last_cycle_time=time.time(),
            elapsed=elapsed,
            data_bytes=data_bytes,
            candidates_total=len(context.candidates),
            live_count=len(live),
            tested_count=tested_count,
            skipped_count=skipped_count,
            results=[r.to_dict() for r in results],
            progress_done=0,
            progress_total=0,
            progress_node=None,
            switched=switched,
            reason=reason,
            scan_mode=mode_label,
        )

        report = CycleReport(
            started_at=started_at,
            profile=record.name,
            group=context.group_name,
            basis=context.basis,
            current_before=current_before,
            current_after=current_after,
            best=best.name,
            best_speed_mbps=best.speed_mbps,
            best_latency_ms=best.latency_ms,
            chosen=chosen.name,
            chosen_speed_mbps=chosen.speed_mbps,
            switched=switched,
            reason=reason,
            candidates_total=len(context.candidates),
            live_count=len(live),
            tested_count=tested_count,
            skipped_count=skipped_count,
            data_bytes=data_bytes,
            elapsed_seconds=elapsed,
            results=results,
            warning=context.warning,
            api=api.describe(),
            scan_mode=mode_label,
        )
        self.log.info(
            "本轮完成：最快=%s %.1f Mbps，最终=%s，%s；流量 %.1f MB，用时 %.1f s",
            best.name,
            best.speed_mbps,
            chosen.name,
            "已切换" if switched else "未切换",
            data_bytes / 1_000_000.0,
            elapsed,
        )
        return report

    def _wait_for_core(
        self,
        proc: subprocess.Popen[Any],
        core_log: Path,
        ports: list[int],
        timeout: float = 10.0,
    ) -> None:
        deadline = time.monotonic() + timeout
        initialized = False
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                break
            try:
                text = core_log.read_text(encoding="utf-8", errors="replace")
            except Exception:
                text = ""
            if "Initial configuration complete" in text:
                initialized = True
                break
            time.sleep(0.04)
        if not initialized:
            try:
                tail = core_log.read_text(encoding="utf-8", errors="replace")[-800:]
            except Exception:
                tail = ""
            raise EngineError(f"临时测速内核启动失败。{('内核日志：' + tail.strip()) if tail.strip() else ''}")

        pending = set(ports)
        while pending and time.monotonic() < deadline:
            if proc.poll() is not None:
                raise EngineError("临时测速内核提前退出。")
            for port in list(pending):
                try:
                    with socket.create_connection(("127.0.0.1", port), timeout=0.1):
                        pending.discard(port)
                except OSError:
                    pass
            if pending:
                time.sleep(0.03)
        if pending:
            raise EngineError("临时测速端口未能在限定时间内就绪。")
        time.sleep(0.05)

    def _benchmark_node(
        self,
        curl: str,
        port: int,
        name: str,
        latency_ms: Optional[int],
        settings: Settings,
    ) -> NodeResult:
        self._check_cancelled()
        url = settings.test_url_template.replace("{bytes}", str(int(settings.payload_bytes)))
        timeout = float(settings.timeout_seconds)
        fmt = "%{http_code}|%{size_download}|%{time_total}|%{time_starttransfer}"
        cmd = [
            curl,
            "-sS",
            "--max-time",
            f"{timeout:.1f}",
            "-x",
            f"http://127.0.0.1:{port}",
            "-o",
            "/dev/null",
            "-w",
            fmt,
            url,
        ]
        proc: Optional[subprocess.Popen[Any]] = None
        try:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            self._register_proc("curl", proc)
            stdout, stderr = proc.communicate(timeout=timeout + 3.0)
            returncode = proc.returncode
        except subprocess.TimeoutExpired:
            if proc is not None:
                _terminate_process(proc, wait_seconds=1.0)
            return NodeResult(name=name, latency_ms=latency_ms, status="speed_failed", note="curl 执行超时")
        except OSError as exc:
            return NodeResult(name=name, latency_ms=latency_ms, status="speed_failed", note=f"无法执行 curl：{exc}")
        finally:
            self._register_proc("curl", None)

        self._check_cancelled()
        if returncode != 0 and returncode != 28:
            note = (stderr or "").strip().splitlines()
            return NodeResult(
                name=name,
                latency_ms=latency_ms,
                status="speed_failed",
                note=note[-1][:80] if note else f"curl 退出码 {returncode}",
            )

        parts = (stdout or "").strip().split("|")
        if len(parts) != 4:
            return NodeResult(
                name=name,
                latency_ms=latency_ms,
                status="speed_failed",
                note="测速输出无法解析",
            )
        try:
            code = parts[0].strip()
            size = int(float(parts[1]))
            total = float(parts[2])
            ttfb = float(parts[3])
        except ValueError:
            return NodeResult(name=name, latency_ms=latency_ms, status="speed_failed", note="测速输出解析失败")

        if code != "200" or size <= 0:
            if code == "502":
                note = "节点返回 502（无法连接目标测速服务器）"
            elif code == "000":
                note = "下载超时" if returncode == 28 else "连接测速地址失败"
            else:
                note = f"HTTP {code}"
            return NodeResult(
                name=name,
                latency_ms=latency_ms,
                bytes_downloaded=max(size, 0),
                total_seconds=total,
                ttfb_seconds=ttfb,
                status="speed_failed",
                note=note,
            )

        if returncode == 28:
            partial = 0.0
            if ttfb > 0 and total > ttfb:
                partial = size * 8.0 / max(total - ttfb, 0.005) / 1e6
            return NodeResult(
                name=name,
                latency_ms=latency_ms,
                bytes_downloaded=size,
                total_seconds=total,
                ttfb_seconds=ttfb,
                status="speed_failed",
                note=f"下载超时（已下载 {size / 1024:.0f} KB，约 {partial:.1f} Mbps）",
            )

        transfer_time = max(total - ttfb, 0.005)
        speed = size * 8.0 / transfer_time / 1e6
        speed = min(speed, 100000.0)
        return NodeResult(
            name=name,
            latency_ms=latency_ms,
            speed_mbps=speed,
            bytes_downloaded=size,
            total_seconds=total,
            ttfb_seconds=ttfb,
            status="ok",
            note="",
        )


# ---------------------------------------------------------------------------
# 命令行入口（调试 / 单次运行）
# ---------------------------------------------------------------------------


def _cmd_list_profiles() -> int:
    try:
        state = load_profiles()
    except Exception as exc:
        print(f"读取 Profile 列表失败：{exc}", file=sys.stderr)
        return 1
    print(f"Clash Verge 目录：{verge_dir()}")
    print(f"当前激活：{state.current_name or '未识别'}")
    if not state.profiles:
        print("未找到可用 Profile。")
        return 0
    for rec in state.profiles:
        mark = "*" if rec.uid == state.current_uid else " "
        print(f" {mark} {rec.name}  (uid={rec.uid}, file={rec.file})")
    return 0


def _cmd_discover() -> int:
    try:
        api = discover_clash_api()
    except Exception as exc:
        print(f"未连接：{exc}", file=sys.stderr)
        return 1
    print(f"已连接 Clash API：{api.describe()}")
    try:
        version = api.get_json("/version")
        print(f"版本：{version}")
    except Exception as exc:
        print(f"读取版本失败：{exc}", file=sys.stderr)
    return 0


def _cmd_once(no_switch: bool, as_json: bool, full: bool = False) -> int:
    engine = SpeedSelectorEngine(console_log=False)
    try:
        report = engine.run_cycle(switch=not no_switch, force_full=full)
    except Exception as exc:
        print(f"测速失败：{exc}", file=sys.stderr)
        return 1
    if as_json:
        print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
    else:
        print(report.summary())
    return 0


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Clash Speed Selector 核心引擎")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--once", action="store_true", help="执行一轮测速并切换最快节点")
    group.add_argument("--list-profiles", action="store_true", help="列出 Clash Verge 中的 Profile")
    group.add_argument("--discover", action="store_true", help="检查 Clash 控制接口连接")
    parser.add_argument("--no-switch", action="store_true", help="只测速，不实际切换节点")
    parser.add_argument("--full", action="store_true", help="本轮强制全量测速（忽略智能抽样）")
    parser.add_argument("--json", action="store_true", help="以 JSON 输出测速报告")
    args = parser.parse_args(argv)

    if args.list_profiles:
        return _cmd_list_profiles()
    if args.discover:
        return _cmd_discover()
    if args.once:
        return _cmd_once(no_switch=args.no_switch, as_json=args.json, full=args.full)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
