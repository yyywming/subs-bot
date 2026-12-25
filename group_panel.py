"""订阅分组和批量选择卡片。仅在当前用户、当前聊天的 interaction 中保留。"""
from __future__ import annotations

import html
import secrets
import time
from collections import Counter
from dataclasses import dataclass, field
from itertools import islice
from typing import Any

from telegram import InlineKeyboardButton, InlineKeyboardMarkup


_PAGE_SIZE = 8
_PANEL_TTL = 15 * 60


@dataclass
class GroupPanel:
    owner: int
    # None：全部；0：未分组；正数：用户创建的组。
    group_id: int | None = None
    page: int = 0
    selected: set[int] = field(default_factory=set)
    visible: tuple[int, ...] = ()
    expires_at: float = 0
    _actions: dict[str, tuple[str, int | None]] = field(default_factory=dict)
    _nonce: str = ""

    def active(self, user_id: int) -> bool:
        return user_id == self.owner and time.monotonic() < self.expires_at

    def button(self, label: str, action: str, value: int | None = None) -> InlineKeyboardButton:
        if not self._actions:
            self._nonce = secrets.token_urlsafe(8)
            self.expires_at = time.monotonic() + _PANEL_TTL
        key = f"manage:{self._nonce}:{len(self._actions)}"
        self._actions[key] = (action, value)
        return InlineKeyboardButton(label, callback_data=key)

    def take(self, user_id: int, key: str) -> tuple[str, int | None] | None:
        # concurrent_updates 开启：在下一次 await 之前一次性消费整张卡，旧确认不能重放。
        if not self.active(user_id) or key not in self._actions:
            return None
        action = self._actions[key]
        self._actions.clear()
        return action

    def members(self, subs: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if self.group_id is None:
            return subs
        return [sub for sub in subs if (sub["group_id"] or 0) == self.group_id]

    def _nav(self, page: int, pages: int, action: str) -> list[InlineKeyboardButton]:
        row = []
        if page > 0:
            row.append(self.button("上一页", action, page - 1))
        row.append(InlineKeyboardButton(f"{page + 1}/{pages}", callback_data="noop"))
        if page + 1 < pages:
            row.append(self.button("下一页", action, page + 1))
        return row

    def name_prompt(self, group_name: str | None, notice: str = "") -> tuple[str, InlineKeyboardMarkup]:
        target = f"为“{html.escape(group_name)}”输入新名称" if group_name else "输入新分组名称"
        text = f"{notice}请{target}（1–32 个字符）。群聊请回复此消息或提及机器人。"
        return text, InlineKeyboardMarkup([[self.button("取消", "groups")]])

    def picker(
        self, groups: dict[int, str], subs: list[dict[str, Any]], page: int = 0, *, moving: bool = False
    ) -> tuple[str, InlineKeyboardMarkup]:
        counts = Counter(sub["group_id"] for sub in subs)
        pages = max(1, (len(groups) + _PAGE_SIZE - 1) // _PAGE_SIZE)
        page = min(page, pages - 1)
        start = page * _PAGE_SIZE
        action = "move" if moving else "open"
        rows = []
        if moving:
            text = f"<b>移动 {len(self.selected)} 条订阅</b>\n请选择目标分组。"
        else:
            text = "<b>订阅分组</b>\n打开分组查看或批量操作。新订阅默认放入未分组。"
            rows.append([self.button(f"全部订阅 ({len(subs)})", "open")])
        rows.append([self.button(f"未分组 ({counts[None]})", action, 0)])
        for gid, name in islice(groups.items(), start, start + _PAGE_SIZE):
            rows.append([self.button(f"{name} ({counts[gid]})", action, gid)])
        if pages > 1:
            rows.append(self._nav(page, pages, "targets" if moving else "groups"))
        if moving:
            rows.append([self.button("取消移动", "back")])
        else:
            rows.append([self.button("新建分组", "new"), self.button("订阅列表", "exit")])
        return text, InlineKeyboardMarkup(rows)

    def selection(
        self, groups: dict[int, str], members: list[dict[str, Any]], numbers: dict[int, int]
    ) -> tuple[str, InlineKeyboardMarkup]:
        title = "全部订阅" if self.group_id is None else groups.get(self.group_id, "未分组")
        pages = max(1, (len(members) + _PAGE_SIZE - 1) // _PAGE_SIZE)
        self.page = min(self.page, pages - 1)
        start = self.page * _PAGE_SIZE
        chunk = members[start : start + _PAGE_SIZE]
        self.visible = tuple(sub["id"] for sub in chunk)
        text = (
            f"<b>批量操作 · {html.escape(title)}</b>\n共 {len(members)} 条 ｜ 已选 {len(self.selected)} 条"
            f" ｜ 第 {self.page + 1}/{pages} 页\n"
        )
        rows = []
        if chunk:
            text += "点击订阅切换选中状态，翻页保留选择。导出链接只发到私聊。"
            for sub in chunk:
                sid = sub["id"]
                mark = "[x]" if sid in self.selected else "[ ]"
                name = str(sub["name"]).replace("\n", " ")
                label = f"{mark} #{numbers[sid]} {name}"
                if self.group_id is None:
                    label += f" · {groups.get(sub['group_id'], '未分组')}"
                rows.append([self.button(label if len(label) <= 64 else label[:63] + "…", "toggle", sid)])
            if pages > 1:
                rows.append(self._nav(self.page, pages, "page"))
            rows.append([self.button("全选本页", "mark"), self.button("清空选择", "clear")])
        else:
            text += "暂无订阅。可从“全部订阅”勾选并移动到此组。" if self.group_id else "暂无订阅。"
        if self.selected:
            rows.append([self.button("刷新所选", "refresh"), self.button("导出所选", "export")])
            rows.append([self.button("移动分组", "targets"), self.button("移入回收站", "ask_delete")])
        if self.group_id:
            rows.append([self.button("重命名分组", "rename"), self.button("解散分组", "ask_dissolve")])
        rows.append([self.button("返回分组", "groups"), self.button("退出选择", "exit")])
        return text, InlineKeyboardMarkup(rows)

    def confirm(self, text: str, label: str, action: str) -> tuple[str, InlineKeyboardMarkup]:
        return text, InlineKeyboardMarkup([[self.button(label, action), self.button("取消", "back")]])
