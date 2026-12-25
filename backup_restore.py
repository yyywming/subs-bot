"""个人数据备份导出与安全恢复（仅私聊使用，含一次性防重放确认面板）。"""
from __future__ import annotations

import html
import json
import math
import re
import secrets
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from urllib.parse import urlparse

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from db import _ascii_lower, _normalize_subscription_url, validate_group_name

BACKUP_FORMAT = "subs-bot-user-backup"
BACKUP_SCHEMA_VERSION = 1

# 防御恶意大文件/大数组耗尽内存或数据库
MAX_BACKUP_GROUPS = 200
MAX_BACKUP_SUBS = 500
MAX_BACKUP_NODES_PER_SUB = 5000
MAX_BACKUP_TOTAL_NODES = 20000
MAX_BACKUP_PATH_MAPS = 1000
MAX_BACKUP_TEMP_NODES = 1000

_PANEL_TTL = 15 * 60
_VALID_TEMP_SCHEMES = frozenset({
    "ss", "ssr", "vmess", "vless", "trojan", "hysteria", "hysteria2", "hy2",
    "tuic", "wireguard", "wg", "socks", "socks5", "http", "https", "anytls", "mieru",
})


class BackupValidationError(ValueError):
    """备份文件格式、大小或字段内容校验失败。"""


def _is_valid_remote_url(url: str) -> bool:
    if not url or len(url) > 2048:
        return False
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in url):
        return False
    if not re.fullmatch(r"https?://\S+", url, re.I):
        return False
    try:
        return bool(urlparse(url).hostname)
    except ValueError:
        return False


def _is_valid_temp_url(url: str) -> bool:
    if not url or len(url) > 4096:
        return False
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F or ch.isspace() for ch in url):
        return False
    scheme, sep, rest = url.partition("://")
    return bool(sep and rest and scheme.lower() in _VALID_TEMP_SCHEMES)


def _clean_single_line(raw: Any, max_len: int, *, field_name: str, allow_empty: bool = False) -> str:
    if not isinstance(raw, str):
        raise BackupValidationError(f"{field_name} 必须为字符串。")
    text = re.sub(r"[\r\n\t]+", " ", raw).strip()
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in text):
        raise BackupValidationError(f"{field_name} 包含非法控制字符。")
    if not text and not allow_empty:
        raise BackupValidationError(f"{field_name} 不能为空。")
    return text[:max_len]


def _parse_optional_int(raw: Any, *, field_name: str, minimum: int, maximum: int) -> int | None:
    if raw is None:
        return None
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise BackupValidationError(f"{field_name} 必须为整数。")
    if not minimum <= raw <= maximum:
        raise BackupValidationError(f"{field_name} 超出允许范围（{minimum}–{maximum}）。")
    return raw


def _parse_optional_float(raw: Any, *, field_name: str, minimum: float, maximum: float) -> float | None:
    if raw is None:
        return None
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise BackupValidationError(f"{field_name} 必须为数字。")
    val = float(raw)
    if not math.isfinite(val) or not minimum <= val <= maximum:
        raise BackupValidationError(f"{field_name} 超出允许范围（{minimum}–{maximum}）。")
    return val


def _format_ts(ts: int | None, fmt: str = "%Y-%m-%d %H:%M") -> str:
    if ts is None:
        return "未知"
    try:
        return datetime.fromtimestamp(int(ts)).strftime(fmt)
    except (OSError, OverflowError, ValueError):
        return "未知"


def serialize_backup(snapshot: dict[str, Any], *, exported_at: int | None = None) -> tuple[bytes, str]:
    """将数据库快照序列化为 UTF-8 JSON 字节串与建议文件名。"""
    ts = int(time.time()) if exported_at is None else int(exported_at)
    payload = {
        "format": BACKUP_FORMAT,
        "schema_version": BACKUP_SCHEMA_VERSION,
        "exported_at": ts,
        "groups": list(snapshot.get("groups") or []),
        "subscriptions": list(snapshot.get("subscriptions") or []),
        "path_maps": list(snapshot.get("path_maps") or []),
        "temp_nodes": list(snapshot.get("temp_nodes") or []),
        "alert_settings": snapshot.get("alert_settings"),
    }
    raw = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
    stamp = _format_ts(ts, "%Y%m%d-%H%M%S")
    if stamp == "未知":
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    return raw, f"subs-backup-{stamp}.json"


def is_backup_payload(raw_bytes: bytes) -> bool:
    """快速判断上传的 JSON 是否为 subs-bot 个人备份文件（与 sing-box JSON 精确区分）。"""
    if not raw_bytes or len(raw_bytes) > 50 * 1024 * 1024:
        return False
    try:
        text = raw_bytes.decode("utf-8-sig")
        data = json.loads(text)
    except Exception:
        return False
    if not isinstance(data, dict):
        return False
    if data.get("format") == BACKUP_FORMAT:
        return True
    # 排除含 outbounds 的 sing-box 配置，只识别明显带 backup 结构特征的文件
    if "outbounds" in data:
        return False
    return "schema_version" in data and isinstance(data.get("subscriptions"), list)


def _short_repr(val: Any, limit: int = 40) -> str:
    text = repr(val)
    return text if len(text) <= limit else text[: limit - 1] + "…"


def parse_backup_bytes(raw_bytes: bytes, *, max_bytes: int) -> dict[str, Any]:
    """严格解析并校验个人备份 JSON，返回规范化后的快照字典。"""
    if len(raw_bytes) > max_bytes:
        raise BackupValidationError(f"备份文件过大，不能超过 {max_bytes // 1024 // 1024} MB。")
    try:
        data = json.loads(raw_bytes.decode("utf-8-sig"))
    except Exception as exc:
        raise BackupValidationError(f"备份文件不是有效的 UTF-8 JSON：{exc}") from None
    if not isinstance(data, dict):
        raise BackupValidationError("备份文件顶层必须是 JSON 对象。")
    if data.get("format") != BACKUP_FORMAT:
        raise BackupValidationError("未识别到 subs-bot 备份标识（format 不匹配）。")
    version = data.get("schema_version")
    if isinstance(version, bool) or version != BACKUP_SCHEMA_VERSION:
        raise BackupValidationError(
            f"不支持的备份格式版本：{_short_repr(version)}（当前仅支持 v{BACKUP_SCHEMA_VERSION}）。"
        )

    exported_at = _parse_optional_int(
        data.get("exported_at"), field_name="exported_at", minimum=0, maximum=2**53
    )

    # 1. groups
    raw_groups = data.get("groups", [])
    if not isinstance(raw_groups, list):
        raise BackupValidationError("groups 必须为列表。")
    if len(raw_groups) > MAX_BACKUP_GROUPS:
        raise BackupValidationError(f"分组数量超过上限（最多 {MAX_BACKUP_GROUPS} 个）。")
    groups: list[str] = []
    seen_groups: set[str] = set()
    for raw_g in raw_groups:
        if not isinstance(raw_g, str):
            raise BackupValidationError("分组名称必须为字符串。")
        try:
            gname = validate_group_name(raw_g)
        except ValueError as exc:
            raise BackupValidationError(f"分组名无效（{_short_repr(raw_g)}）：{exc}") from None
        key = _ascii_lower(gname)
        if key not in seen_groups:
            seen_groups.add(key)
            groups.append(gname)

    # 2. subscriptions
    raw_subs = data.get("subscriptions", [])
    if not isinstance(raw_subs, list):
        raise BackupValidationError("subscriptions 必须为列表。")
    if len(raw_subs) > MAX_BACKUP_SUBS:
        raise BackupValidationError(f"订阅数量超过上限（最多 {MAX_BACKUP_SUBS} 条）。")
    subs: list[dict[str, Any]] = []
    total_nodes = 0
    seen_remote: set[str] = set()
    seen_uploaded: set[str] = set()
    for idx, raw_sub in enumerate(raw_subs, 1):
        if not isinstance(raw_sub, dict):
            raise BackupValidationError(f"第 {idx} 条订阅不是 JSON 对象。")
        name = _clean_single_line(raw_sub.get("name"), 64, field_name=f"第 {idx} 条订阅名称")
        kind = raw_sub.get("kind")
        raw_url = raw_sub.get("url")
        if kind is None:
            kind = "remote" if isinstance(raw_url, str) and raw_url.strip() else "uploaded"
        if kind not in ("remote", "uploaded"):
            raise BackupValidationError(f"第 {idx} 条订阅类型无效：{_short_repr(kind)}。")
        if kind == "remote":
            if not isinstance(raw_url, str) or not _is_valid_remote_url(raw_url.strip()):
                raise BackupValidationError(f"第 {idx} 条远程订阅 URL 无效。")
            norm_url = _normalize_subscription_url(raw_url)
            if norm_url in seen_remote:
                continue
            seen_remote.add(norm_url)
            clean_url: str | None = norm_url
        else:
            if name in seen_uploaded:
                continue
            seen_uploaded.add(name)
            clean_url = None

        raw_group = raw_sub.get("group")
        group_name: str | None = None
        if raw_group is not None:
            if not isinstance(raw_group, str):
                raise BackupValidationError(f"第 {idx} 条订阅的 group 字段必须为字符串。")
            try:
                group_name = validate_group_name(raw_group)
            except ValueError as exc:
                raise BackupValidationError(f"第 {idx} 条订阅分组无效：{exc}") from None
            if _ascii_lower(group_name) not in seen_groups:
                if len(groups) >= MAX_BACKUP_GROUPS:
                    raise BackupValidationError(f"分组数量超过上限（最多 {MAX_BACKUP_GROUPS} 个）。")
                seen_groups.add(_ascii_lower(group_name))
                groups.append(group_name)

        expire_at = _parse_optional_int(
            raw_sub.get("expire_at"), field_name=f"第 {idx} 条 expire_at", minimum=0, maximum=2**53
        )
        traffic_used = _parse_optional_float(
            raw_sub.get("traffic_used"), field_name=f"第 {idx} 条 traffic_used", minimum=0.0, maximum=1e12
        )
        traffic_total = _parse_optional_float(
            raw_sub.get("traffic_total"), field_name=f"第 {idx} 条 traffic_total", minimum=0.0, maximum=1e12
        )

        raw_nodes = raw_sub.get("nodes", [])
        if not isinstance(raw_nodes, list):
            raise BackupValidationError(f"第 {idx} 条订阅的 nodes 必须为列表。")
        if len(raw_nodes) > MAX_BACKUP_NODES_PER_SUB:
            raise BackupValidationError(
                f"第 {idx} 条订阅节点数超过单条上限（最多 {MAX_BACKUP_NODES_PER_SUB} 个）。"
            )
        total_nodes += len(raw_nodes)
        if total_nodes > MAX_BACKUP_TOTAL_NODES:
            raise BackupValidationError(f"备份文件总节点数超过上限（最多 {MAX_BACKUP_TOTAL_NODES} 个）。")
        clean_nodes: list[dict[str, Any]] = []
        for n_idx, node in enumerate(raw_nodes, 1):
            if not isinstance(node, dict):
                raise BackupValidationError(f"第 {idx} 条订阅的第 {n_idx} 个节点不是对象。")
            clean_nodes.append(dict(node))

        subs.append({
            "name": name,
            "kind": kind,
            "url": clean_url,
            "group": group_name,
            "expire_at": expire_at,
            "traffic_used": traffic_used,
            "traffic_total": traffic_total,
            "nodes": clean_nodes,
        })

    # 3. path_maps
    raw_paths = data.get("path_maps", [])
    if not isinstance(raw_paths, list):
        raise BackupValidationError("path_maps 必须为列表。")
    if len(raw_paths) > MAX_BACKUP_PATH_MAPS:
        raise BackupValidationError(f"路径映射数量超过上限（最多 {MAX_BACKUP_PATH_MAPS} 条）。")
    path_maps: list[dict[str, str]] = []
    seen_pm: set[str] = set()
    for idx, pm in enumerate(raw_paths, 1):
        if not isinstance(pm, dict):
            raise BackupValidationError(f"第 {idx} 条路径映射不是对象。")
        node_name = _clean_single_line(pm.get("node_name"), 128, field_name=f"第 {idx} 条路径关键词")
        remark = _clean_single_line(pm.get("remark", ""), 128, field_name=f"第 {idx} 条路径备注", allow_empty=True)
        if not remark or node_name in seen_pm:
            continue
        seen_pm.add(node_name)
        path_maps.append({"node_name": node_name, "remark": remark})

    # 4. temp_nodes
    raw_temps = data.get("temp_nodes", [])
    if not isinstance(raw_temps, list):
        raise BackupValidationError("temp_nodes 必须为列表。")
    if len(raw_temps) > MAX_BACKUP_TEMP_NODES:
        raise BackupValidationError(f"临时节点数量超过上限（最多 {MAX_BACKUP_TEMP_NODES} 条）。")
    temp_nodes: list[dict[str, str]] = []
    seen_temp_urls: set[str] = set()
    for idx, tn in enumerate(raw_temps, 1):
        if not isinstance(tn, dict):
            raise BackupValidationError(f"第 {idx} 条临时节点不是对象。")
        t_url = str(tn.get("url") or "").strip()
        if not _is_valid_temp_url(t_url):
            raise BackupValidationError(f"第 {idx} 条临时节点链接无效。")
        if t_url in seen_temp_urls:
            continue
        seen_temp_urls.add(t_url)
        t_name = _clean_single_line(tn.get("name") or "临时节点", 128, field_name=f"第 {idx} 条临时节点名称")
        temp_nodes.append({"name": t_name, "url": t_url})

    # 5. alert_settings
    raw_alerts = data.get("alert_settings")
    alert_settings: dict[str, Any] | None = None
    if raw_alerts is not None:
        if not isinstance(raw_alerts, dict):
            raise BackupValidationError("alert_settings 必须为对象或 null。")
        enabled = raw_alerts.get("enabled", True)
        notify_failed = raw_alerts.get("notify_failed", False)
        if not isinstance(enabled, bool) or not isinstance(notify_failed, bool):
            raise BackupValidationError("alert_settings 开关字段必须为布尔值。")
        alert_settings = {
            "enabled": enabled,
            "expire_days": _parse_optional_int(
                raw_alerts.get("expire_days"), field_name="alert_settings.expire_days", minimum=1, maximum=365
            ),
            "traffic_gb": _parse_optional_float(
                raw_alerts.get("traffic_gb"), field_name="alert_settings.traffic_gb", minimum=0.0, maximum=500.0
            ),
            "cooldown_hours": _parse_optional_int(
                raw_alerts.get("cooldown_hours"), field_name="alert_settings.cooldown_hours", minimum=1, maximum=168
            ),
            "notify_failed": notify_failed,
        }

    return {
        "exported_at": exported_at,
        "groups": groups,
        "subscriptions": subs,
        "path_maps": path_maps,
        "temp_nodes": temp_nodes,
        "alert_settings": alert_settings,
        "total_nodes": total_nodes,
    }


def compute_restore_preview(
    snapshot: dict[str, Any],
    *,
    existing_groups: dict[int, str],
    existing_subs: list[dict[str, Any]],
    existing_paths: list[dict[str, Any]],
    existing_temps: list[dict[str, Any]],
    has_existing_alerts: bool,
) -> dict[str, int | bool]:
    """将待恢复快照与用户当前数据比对，生成预览统计。"""
    cur_groups = {_ascii_lower(name) for name in existing_groups.values()}
    cur_remote_urls = {
        _normalize_subscription_url(str(s["url"]))
        for s in existing_subs
        if not str(s.get("url") or "").startswith("uploaded://")
    }
    cur_uploaded_names = {
        str(s["name"])
        for s in existing_subs
        if str(s.get("url") or "").startswith("uploaded://")
    }
    cur_path_keys = {str(p["node_name"]) for p in existing_paths}
    cur_temp_urls = {str(t["url"]) for t in existing_temps}

    new_groups = sum(1 for g in snapshot["groups"] if _ascii_lower(g) not in cur_groups)
    subs = snapshot["subscriptions"]
    remote_count = sum(1 for s in subs if s["kind"] == "remote")
    uploaded_count = len(subs) - remote_count
    conflict_subs = 0
    for s in subs:
        if s["kind"] == "uploaded":
            if s["name"] in cur_uploaded_names:
                conflict_subs += 1
        elif s["url"] in cur_remote_urls:
            conflict_subs += 1
    new_subs = len(subs) - conflict_subs
    new_paths = sum(1 for p in snapshot["path_maps"] if p["node_name"] not in cur_path_keys)
    new_temps = sum(1 for t in snapshot["temp_nodes"] if t["url"] not in cur_temp_urls)

    return {
        "total_groups": len(snapshot["groups"]),
        "new_groups": new_groups,
        "total_subs": len(subs),
        "remote_subs": remote_count,
        "uploaded_subs": uploaded_count,
        "new_subs": new_subs,
        "conflict_subs": conflict_subs,
        "total_nodes": int(snapshot.get("total_nodes") or sum(len(s.get("nodes") or []) for s in subs)),
        "total_paths": len(snapshot["path_maps"]),
        "new_paths": new_paths,
        "total_temps": len(snapshot["temp_nodes"]),
        "new_temps": new_temps,
        "has_backup_alerts": snapshot.get("alert_settings") is not None,
        "has_existing_alerts": has_existing_alerts,
    }


def render_backup_home(
    *,
    sub_count: int,
    group_count: int,
    path_count: int,
    temp_count: int,
    has_custom_alerts: bool,
    notice: str = "",
) -> tuple[str, InlineKeyboardMarkup]:
    """渲染私聊备份与恢复主面板。"""
    alert_label = "已自定义" if has_custom_alerts else "跟随系统默认"
    body = (
        "💾 <b>数据备份与恢复</b>\n"
        "<blockquote>"
        f"• 订阅：<b>{sub_count}</b> 条 ｜ 分组：<b>{group_count}</b> 个\n"
        f"• 路径规则：<b>{path_count}</b> 条 ｜ 临时节点：<b>{temp_count}</b> 条\n"
        f"• 个性化提醒：<b>{alert_label}</b>"
        "</blockquote>\n"
        "<i>仅导出当前账号的个人数据（不含授权名单、短链码和他人记录）；"
        "恢复时保留既有订阅 Token，不影响客户端已有链接。</i>"
    )
    if notice:
        body = f"{notice}\n\n{body}"
    kb = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("📤 导出个人备份", callback_data="backup:export"),
            InlineKeyboardButton("📥 导入备份恢复", callback_data="backup:import"),
        ],
        [
            InlineKeyboardButton("📦 订阅列表", callback_data="menu:list"),
            InlineKeyboardButton("🏠 主菜单", callback_data="list:home"),
        ],
    ])
    return body, kb


@dataclass
class BackupPanel:
    """一次性确认恢复面板：防止并发连击重复写入或过期按钮重放。"""

    owner: int
    snapshot: dict[str, Any]
    filename: str
    expires_at: float = 0.0
    _nonce: str = ""
    _actions: dict[str, str] = field(default_factory=dict)

    def active(self, user_id: int) -> bool:
        return user_id == self.owner and time.monotonic() < self.expires_at

    def _button(self, label: str, action: str) -> InlineKeyboardButton:
        if not self._actions:
            self._nonce = secrets.token_urlsafe(8)
            self.expires_at = time.monotonic() + _PANEL_TTL
        key = f"backup:confirm:{self._nonce}:{len(self._actions)}"
        self._actions[key] = action
        return InlineKeyboardButton(label, callback_data=key)

    def take(self, user_id: int, key: str) -> str | None:
        if not self.active(user_id) or key not in self._actions:
            return None
        action = self._actions[key]
        self._actions.clear()
        return action

    def render_preview(self, preview: dict[str, int | bool]) -> tuple[str, InlineKeyboardMarkup]:
        exported_str = _format_ts(self.snapshot.get("exported_at"))
        safe_filename = self.filename if len(self.filename) <= 64 else self.filename[:63] + "…"
        alert_line = (
            "含个性化提醒设置（合并模式保留现有自定义，覆盖模式应用备份设置）"
            if preview["has_backup_alerts"]
            else "不含个性化提醒设置"
        )
        text = (
            f"📥 <b>备份恢复预览</b>（<code>{html.escape(safe_filename)}</code>）\n"
            f"<i>备份时间：{exported_str}</i>\n"
            "<blockquote>"
            f"• 分组：<b>{preview['total_groups']}</b> 个（预计新增 {preview['new_groups']}）\n"
            f"• 订阅：<b>{preview['total_subs']}</b> 条"
            f"（远程 {preview['remote_subs']} / 本地 {preview['uploaded_subs']}，共 {preview['total_nodes']} 节点）\n"
            f"  └ 新增 <b>{preview['new_subs']}</b> 条 ｜ 已有重复 <b>{preview['conflict_subs']}</b> 条\n"
            f"• 路径映射：<b>{preview['total_paths']}</b> 条（新增 {preview['new_paths']}）\n"
            f"• 临时节点：<b>{preview['total_temps']}</b> 条（新增 {preview['new_temps']}）\n"
            f"• 提醒配置：{alert_line}"
            "</blockquote>\n"
            "请选择恢复方式（15 分钟内有效）：\n"
            "• <b>安全合并</b>：跳过已存在订阅与规则，仅补充缺失项。\n"
            "• <b>覆盖更新</b>：用备份更新同名/同链订阅内容，仍保留原订阅 Token。"
        )
        kb = InlineKeyboardMarkup([
            [self._button("✅ 安全合并（推荐）", "merge")],
            [self._button("♻️ 覆盖更新已有项", "overwrite")],
            [self._button("❌ 取消恢复", "cancel")],
        ])
        return text, kb


def format_restore_result(stats: dict[str, int], *, mode: str) -> str:
    mode_label = "安全合并" if mode == "merge" else "覆盖更新"
    lines = [
        f"✅ <b>备份恢复完成（{mode_label}）</b>",
        "<blockquote>",
        f"• 分组：新增 <b>{stats['groups_added']}</b> 个",
        f"• 订阅：新增 <b>{stats['subs_added']}</b> ｜ 更新 <b>{stats['subs_updated']}</b> ｜ 跳过 <b>{stats['subs_skipped']}</b>",
        f"• 路径映射：新增 <b>{stats['path_maps_added']}</b> ｜ 更新 <b>{stats['path_maps_updated']}</b> ｜ 跳过 <b>{stats['path_maps_skipped']}</b>",
        f"• 临时节点：新增 <b>{stats['temp_nodes_added']}</b> ｜ 更新 <b>{stats['temp_nodes_updated']}</b> ｜ 跳过 <b>{stats['temp_nodes_skipped']}</b>",
        f"• 提醒配置：{'已恢复' if stats['alerts_restored'] else '未变更'}",
        "</blockquote>",
    ]
    return "\n".join(lines)
