"""订阅健康仪表盘与用户个性化提醒设置。"""
from __future__ import annotations

import html
import math
import time
from collections import Counter
from dataclasses import dataclass
from typing import Any

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from convert import format_bytes_gb, remain_text


@dataclass(frozen=True)
class EffectiveAlertConfig:
    """合并用户自定义配置与服务端默认值后的生效提醒参数。"""

    enabled: bool
    expire_days: int
    traffic_gb: float
    cooldown_hours: int
    notify_failed: bool
    is_custom: bool
    expire_days_is_custom: bool
    traffic_gb_is_custom: bool
    cooldown_hours_is_custom: bool

    @property
    def cooldown_seconds(self) -> int:
        return self.cooldown_hours * 3600


def resolve_alert_config(
    saved: dict[str, Any] | None,
    *,
    default_expire_days: int,
    default_traffic_gb: float,
    default_cooldown_hours: int = 24,
) -> EffectiveAlertConfig:
    """将数据库记录解析为生效提醒配置；未配置的单项回退全局默认。"""
    base_exp = max(1, int(default_expire_days))
    raw_trf = float(default_traffic_gb)
    base_trf = max(0.0, round(raw_trf, 2)) if math.isfinite(raw_trf) else 5.0
    base_cd = max(1, int(default_cooldown_hours))
    if saved is None:
        return EffectiveAlertConfig(
            enabled=True,
            expire_days=base_exp,
            traffic_gb=base_trf,
            cooldown_hours=base_cd,
            notify_failed=False,
            is_custom=False,
            expire_days_is_custom=False,
            traffic_gb_is_custom=False,
            cooldown_hours_is_custom=False,
        )
    exp_custom = saved.get("expire_days") is not None
    trf_custom = saved.get("traffic_gb") is not None
    cd_custom = saved.get("cooldown_hours") is not None
    return EffectiveAlertConfig(
        enabled=bool(saved.get("enabled", True)),
        expire_days=int(saved["expire_days"]) if exp_custom else base_exp,
        traffic_gb=float(saved["traffic_gb"]) if trf_custom else base_trf,
        cooldown_hours=int(saved["cooldown_hours"]) if cd_custom else base_cd,
        notify_failed=bool(saved.get("notify_failed", False)),
        is_custom=True,
        expire_days_is_custom=exp_custom,
        traffic_gb_is_custom=trf_custom,
        cooldown_hours_is_custom=cd_custom,
    )


def _remain_gb(sub: dict[str, Any]) -> float | None:
    used = sub.get("traffic_used")
    total = sub.get("traffic_total")
    if used is None or total is None:
        return None
    try:
        u_val = float(used)
        t_val = float(total)
    except (TypeError, ValueError):
        return None
    if not (math.isfinite(u_val) and math.isfinite(t_val)):
        return None
    return max(t_val - u_val, 0.0)


def _progress_bar(used: float, total: float) -> str:
    if not (math.isfinite(used) and math.isfinite(total)) or total <= 0:
        return "未知"
    pct = max(0, min(100, int(used * 100 / total)))
    filled = pct // 10
    return f"[{'█' * filled}{'░' * (10 - filled)}] {pct}%"


def _short_name(name: Any, limit: int = 26) -> str:
    text = str(name or "未命名").replace("\n", " ").strip()
    return text if len(text) <= limit else text[: limit - 1] + "…"


def compute_health_summary(
    subs: list[dict[str, Any]],
    groups: dict[int, str],
    *,
    now: int | None = None,
    soon_days: int = 14,
    low_traffic_gb: float = 5.0,
) -> dict[str, Any]:
    """汇总订阅健康状态、总流量、分组分布和风险 Top 列表。"""
    ts = int(time.time()) if now is None else int(now)
    soon_window = max(1, int(soon_days))
    low_trf = max(0.0, float(low_traffic_gb))

    ordered = sorted(subs, key=lambda s: int(s["id"]))
    numbers = {int(s["id"]): i for i, s in enumerate(ordered, 1)}

    counts = {
        "total": len(ordered),
        "total_nodes": 0,
        "healthy": 0,
        "soon": 0,
        "expired": 0,
        "drained": 0,
        "failed": 0,
        "uploaded": 0,
        "low_traffic": 0,
    }
    traffic_subs = 0
    traffic_used_sum = 0.0
    traffic_total_sum = 0.0
    traffic_remain_sum = 0.0

    group_totals: Counter[int | None] = Counter()
    group_issues: Counter[int | None] = Counter()
    group_nodes: Counter[int | None] = Counter()

    expiring_list: list[tuple[int, int, dict[str, Any]]] = []
    low_traffic_list: list[tuple[float, int, dict[str, Any]]] = []
    failed_list: list[tuple[int, dict[str, Any]]] = []

    for sub in ordered:
        sid = int(sub["id"])
        idx = numbers[sid]
        nodes = int(sub.get("node_count") or 0)
        counts["total_nodes"] += nodes

        gid = sub.get("group_id") if sub.get("group_id") in groups else None
        group_totals[gid] += 1
        group_nodes[gid] += nodes

        url = str(sub.get("url") or "")
        is_uploaded = url.startswith("uploaded://")
        is_failed = bool(sub.get("last_error"))
        exp = sub.get("expire_at")
        exp_int = int(exp) if exp is not None else None
        is_expired = exp_int is not None and 0 < exp_int < ts
        is_soon = exp_int is not None and ts <= exp_int <= ts + soon_window * 86400

        remain = _remain_gb(sub)
        total = sub.get("traffic_total")
        used = sub.get("traffic_used")
        t_val = float(total) if total is not None and isinstance(total, (int, float)) else None
        u_val = float(used) if used is not None and isinstance(used, (int, float)) else None
        has_quota = (
            t_val is not None
            and u_val is not None
            and math.isfinite(t_val)
            and math.isfinite(u_val)
            and t_val > 0
            and remain is not None
        )
        is_drained = has_quota and remain <= 0.001
        is_low_traffic = has_quota and not is_drained and low_trf > 0 and remain <= low_trf

        if has_quota:
            traffic_subs += 1
            traffic_used_sum += max(0.0, u_val)
            traffic_total_sum += t_val
            traffic_remain_sum += remain

        if is_uploaded:
            counts["uploaded"] += 1
        if is_failed:
            counts["failed"] += 1
            if not is_uploaded:
                failed_list.append((idx, sub))
        if is_expired:
            counts["expired"] += 1
        if is_drained:
            counts["drained"] += 1
        if is_soon:
            counts["soon"] += 1
            expiring_list.append((exp_int, idx, sub))
        if is_low_traffic:
            counts["low_traffic"] += 1

        if has_quota and not is_expired:
            low_traffic_list.append((remain, idx, sub))

        has_issue = is_failed or is_expired or is_drained
        if has_issue:
            group_issues[gid] += 1
        elif not is_soon:
            counts["healthy"] += 1

    expiring_list.sort(key=lambda item: (item[0], item[1]))
    low_traffic_list.sort(key=lambda item: (item[0], item[1]))

    group_rows: list[dict[str, Any]] = []
    for gid, cnt in sorted(
        group_totals.items(),
        key=lambda kv: (-kv[1], kv[0] is None, groups.get(kv[0], "未分组") if kv[0] is not None else "未分组"),
    ):
        group_rows.append({
            "group_id": gid,
            "name": groups[gid] if gid is not None else "未分组",
            "count": cnt,
            "issues": group_issues[gid],
            "nodes": group_nodes[gid],
        })

    return {
        "counts": counts,
        "soon_days": soon_window,
        "low_traffic_gb": low_trf,
        "traffic": {
            "tracked_subs": traffic_subs,
            "used_gb": traffic_used_sum,
            "total_gb": traffic_total_sum,
            "remain_gb": traffic_remain_sum,
        },
        "groups": group_rows,
        "top_expiring": expiring_list[:3],
        "top_low_traffic": low_traffic_list[:3],
        "failed_remote": failed_list,
    }


def render_health_dashboard(
    subs: list[dict[str, Any]],
    groups: dict[int, str],
    alert_cfg: EffectiveAlertConfig,
    *,
    now: int | None = None,
    banner: str = "",
) -> tuple[str, InlineKeyboardMarkup]:
    """渲染订阅健康仪表盘 HTML 文本与快捷操作键盘。"""
    ts = int(time.time()) if now is None else int(now)
    summary = compute_health_summary(
        subs,
        groups,
        now=ts,
        soon_days=alert_cfg.expire_days,
        low_traffic_gb=alert_cfg.traffic_gb,
    )
    c = summary["counts"]
    trf = summary["traffic"]

    lines: list[str] = []
    if banner:
        lines.append(banner)
        lines.append("")

    if c["total"] == 0:
        lines.append("🩺 <b>订阅健康仪表盘</b>")
        lines.append("当前暂无订阅。直接发送订阅链接或上传配置文件即可开始监测。")
        kb = InlineKeyboardMarkup([
            [
                InlineKeyboardButton("🔔 提醒设置", callback_data="alerts:open"),
                InlineKeyboardButton("💾 备份恢复", callback_data="menu:backup"),
            ],
            [InlineKeyboardButton("🏠 主菜单", callback_data="list:home")],
        ])
        return "\n".join(lines), kb

    lines.append(f"🩺 <b>订阅健康仪表盘</b>（共 <b>{c['total']}</b> 条 ｜ <b>{c['total_nodes']}</b> 节点）")
    status_block = [
        f"🟢 正常可用：<b>{c['healthy']}</b> ｜ 🟠 临期(≤{summary['soon_days']}天)：<b>{c['soon']}</b>",
        f"🔴 已过期：<b>{c['expired']}</b> ｜ 🔴 流量耗尽：<b>{c['drained']}</b> ｜ ⚠️ 刷新异常：<b>{c['failed']}</b>",
    ]
    extra_parts: list[str] = []
    if summary["low_traffic_gb"] > 0:
        extra_parts.append(f"📉 低流量(≤{summary['low_traffic_gb']:g}GB)：<b>{c['low_traffic']}</b>")
    if c["uploaded"] > 0:
        extra_parts.append(f"📄 本地导入：<b>{c['uploaded']}</b>")
    if extra_parts:
        status_block.append(" ｜ ".join(extra_parts))
    lines.append("<blockquote>" + "\n".join(status_block) + "</blockquote>")

    if trf["tracked_subs"] > 0:
        bar = _progress_bar(trf["used_gb"], trf["total_gb"])
        lines.append(
            "📊 <b>流量总览</b>"
            f"<i>（统计 {trf['tracked_subs']}/{c['total']} 条含配额订阅）</i>\n"
            f"<blockquote>"
            f"已用 {html.escape(format_bytes_gb(trf['used_gb']))} / "
            f"总额 {html.escape(format_bytes_gb(trf['total_gb']))}\n"
            f"剩余 <b>{html.escape(format_bytes_gb(trf['remain_gb']))}</b> ｜ {html.escape(bar)}"
            "</blockquote>"
        )
    else:
        lines.append("📊 <b>流量总览</b>：当前订阅均未返回流量配额信息。")

    if summary["groups"]:
        g_lines = []
        for g in summary["groups"][:8]:
            issue_txt = f"，⚠️{g['issues']}异常" if g["issues"] else ""
            g_lines.append(
                f"• <b>{html.escape(_short_name(g['name'], 20))}</b>：{g['count']} 条 / {g['nodes']} 节点{issue_txt}"
            )
        if len(summary["groups"]) > 8:
            g_lines.append(f"<i>…其余 {len(summary['groups']) - 8} 个分组已省略</i>")
        lines.append("📂 <b>分组分布</b>\n<blockquote>" + "\n".join(g_lines) + "</blockquote>")

    focus_lines: list[str] = []
    if summary["top_expiring"]:
        focus_lines.append("<b>⏳ 最近到期：</b>")
        for _exp, idx, sub in summary["top_expiring"]:
            focus_lines.append(
                f"• #{idx} {html.escape(_short_name(sub['name']))} · {html.escape(remain_text(sub.get('expire_at'), now=ts))}"
            )
    if summary["top_low_traffic"]:
        focus_lines.append("<b>📉 剩余流量最低：</b>")
        for remain_val, idx, sub in summary["top_low_traffic"]:
            focus_lines.append(
                f"• #{idx} {html.escape(_short_name(sub['name']))} · 剩 {html.escape(format_bytes_gb(remain_val))}"
            )
    if summary["failed_remote"]:
        focus_lines.append("<b>⚠️ 刷新异常：</b>")
        for idx, sub in summary["failed_remote"][:3]:
            err = _short_name(sub.get("last_error") or "未知错误", 36)
            focus_lines.append(f"• #{idx} {html.escape(_short_name(sub['name']))} · {html.escape(err)}")
    if focus_lines:
        lines.append("<blockquote expandable>" + "\n".join(focus_lines) + "</blockquote>")

    alert_state = "已开启" if alert_cfg.enabled else "已静音"
    trf_rule = f"≤{alert_cfg.traffic_gb:g}GB" if alert_cfg.traffic_gb > 0 else "已关闭"
    lines.append(
        f"<i>🔔 提醒策略：{alert_state} ｜ 临期 ≤{alert_cfg.expire_days}天 ｜ 低流量 {trf_rule} ｜ 冷却 {alert_cfg.cooldown_hours}h</i>"
    )

    kb_rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                f"🟠 临期({summary['soon_days']}天)",
                callback_data=f"sub:back:0:expire:{summary['soon_days']}",
            ),
            InlineKeyboardButton("🔴 筛选异常/失效", callback_data="search:preset:broken"),
        ],
    ]
    failed_count = len(summary["failed_remote"])
    if failed_count > 0:
        kb_rows.append([
            InlineKeyboardButton(f"🔄 重试刷新异常订阅 ({failed_count})", callback_data="health:retry_failed"),
        ])
    kb_rows.extend([
        [
            InlineKeyboardButton("🔔 提醒设置", callback_data="alerts:open"),
            InlineKeyboardButton("🔄 刷新看板", callback_data="health:refresh"),
        ],
        [
            InlineKeyboardButton("📦 订阅列表", callback_data="menu:list"),
            InlineKeyboardButton("🏠 主菜单", callback_data="list:home"),
        ],
    ])
    return "\n".join(lines), InlineKeyboardMarkup(kb_rows)


def render_alert_settings_panel(
    cfg: EffectiveAlertConfig,
    *,
    default_expire_days: int,
    default_traffic_gb: float,
    notice: str = "",
) -> tuple[str, InlineKeyboardMarkup]:
    """渲染用户个性化提醒设置面板。"""
    status_str = "🔔 已开启" if cfg.enabled else "🔕 已静音（暂停主动推送）"
    exp_tag = "自定义" if cfg.expire_days_is_custom else f"默认 {default_expire_days}天"
    trf_val = "已关闭" if cfg.traffic_gb <= 0 else f"≤ {cfg.traffic_gb:g} GB"
    raw_def_trf = float(default_traffic_gb)
    def_trf_label = (
        "默认关闭"
        if not math.isfinite(raw_def_trf) or raw_def_trf <= 0
        else f"默认 {raw_def_trf:g}GB"
    )
    trf_tag = "自定义" if cfg.traffic_gb_is_custom else def_trf_label
    cd_tag = "自定义" if cfg.cooldown_hours_is_custom else "默认 24h"
    fail_str = "开启" if cfg.notify_failed else "关闭"

    lines = []
    if notice:
        lines.append(notice)
        lines.append("")
    lines.extend([
        "🔔 <b>个性化提醒设置</b>",
        "<blockquote>",
        f"• 推送状态：<b>{status_str}</b>",
        f"• 临期提醒：<b>≤ {cfg.expire_days} 天</b>（{exp_tag}）",
        f"• 低流量提醒：<b>{trf_val}</b>（{trf_tag}）",
        f"• 冷却去重：<b>{cfg.cooldown_hours} 小时</b>（{cd_tag}）",
        f"• 刷新失败提醒：<b>{fail_str}</b>",
        "</blockquote>",
        "<i>设置仅对当前账号生效，巡检时私聊推送提醒。点下方快捷按钮即时生效。</i>",
    ])

    exp_row = [
        InlineKeyboardButton(
            f"[{d}天]" if cfg.expire_days == d else f"{d}天",
            callback_data=f"alerts:exp:{d}",
        )
        for d in (1, 3, 7, 14, 30)
    ]
    trf_presets = ((0, "关"), (1, "1G"), (5, "5G"), (10, "10G"), (20, "20G"), (50, "50G"))
    trf_row = [
        InlineKeyboardButton(
            f"[{label}]" if math.isclose(cfg.traffic_gb, float(val), abs_tol=1e-6) else label,
            callback_data=f"alerts:trf:{val}",
        )
        for val, label in trf_presets
    ]
    cd_row = [
        InlineKeyboardButton(
            f"[{h}h]" if cfg.cooldown_hours == h else f"{h}h",
            callback_data=f"alerts:cd:{h}",
        )
        for h in (6, 12, 24, 72)
    ]

    kb = InlineKeyboardMarkup([
        [
            InlineKeyboardButton(
                "🔕 静音提醒" if cfg.enabled else "🔔 开启提醒",
                callback_data="alerts:toggle_enabled",
            ),
            InlineKeyboardButton(
                f"⚠️ 失败提醒:{'开' if cfg.notify_failed else '关'}",
                callback_data="alerts:toggle_failed",
            ),
        ],
        exp_row,
        trf_row,
        cd_row,
        [
            InlineKeyboardButton("✏️ 自定义天数", callback_data="alerts:ask_exp"),
            InlineKeyboardButton("✏️ 自定义流量", callback_data="alerts:ask_trf"),
        ],
        [
            InlineKeyboardButton("🔍 立即检查一次", callback_data="alerts:preview"),
            InlineKeyboardButton("↩️ 恢复默认", callback_data="alerts:reset"),
        ],
        [
            InlineKeyboardButton("🩺 健康仪表盘", callback_data="menu:health"),
            InlineKeyboardButton("🏠 主菜单", callback_data="list:home"),
        ],
    ])
    return "\n".join(lines), kb


def parse_custom_expire_days(raw: str) -> int | None:
    text = raw.strip()
    if not text or not text.isascii() or not text.isdigit() or len(text) > 3:
        return None
    val = int(text)
    return val if 1 <= val <= 365 else None


def parse_custom_traffic_gb(raw: str) -> float | None:
    text = raw.strip().lower()
    if text in ("0", "关", "关闭", "off", "none"):
        return 0.0
    if text.endswith("gb"):
        text = text[:-2].strip()
    elif text.endswith("g"):
        text = text[:-1].strip()
    if not text or not text.isascii():
        return None
    try:
        val = float(text)
    except ValueError:
        return None
    if not math.isfinite(val) or not 0.0 <= val <= 500.0:
        return None
    return round(val, 2)
