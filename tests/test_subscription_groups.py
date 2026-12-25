"""Offline subscription group migration, selection and delivery regressions."""
from __future__ import annotations

import asyncio
import os
import re
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

from telegram.error import Forbidden

os.environ.setdefault("BOT_TOKEN", "0:TEST")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import bot as B
from db import Store, nodes_of


class GroupStoreTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = str(Path(tmp.name) / "groups.db")
        self.store = Store(self.path)
        self.addAsyncCleanup(self.store.close)

    async def test_upgrade_live_and_recycled_subscriptions_then_reopen(self):
        db = sqlite3.connect(self.path)
        try:
            for table, stamp in (("subscriptions", "updated_at"), ("deleted_subs", "deleted_at")):
                db.execute(f"""CREATE TABLE {table} (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, name TEXT NOT NULL,
                    url TEXT NOT NULL, token TEXT NOT NULL, expire_at INTEGER, traffic_used REAL,
                    traffic_total REAL, nodes_json TEXT NOT NULL, last_error TEXT,
                    created_at INTEGER NOT NULL, {stamp} INTEGER NOT NULL)""")
                db.execute(f"INSERT INTO {table} VALUES(1,1,?,?,?,NULL,NULL,NULL,?,NULL,10,?)",
                           (table, f"https://{table}.example", table, '[{"name":"old"}]', int(time.time())))
            db.commit()
        finally:
            db.close()
        store = self.store
        await store.init()
        self.assertIsNone((await store.list_subs_meta(1))[0]["group_id"])
        self.assertIsNone((await store.list_deleted(1))[0]["group_id"])
        restored = await store.restore_deleted(1, 1)
        self.assertEqual(restored["token"], "deleted_subs")
        gid = await store.save_group(1, "工作")
        await store.move_subs(1, [1, restored["id"]], gid, source_group=0)
        await store.close()
        await store.init()
        rows = await store.list_subs(1)
        self.assertEqual([row["token"] for row in rows], ["subscriptions", "deleted_subs"])
        for row in rows:
            self.assertEqual((row["group_id"], row["node_count"]), (gid, 1))
            self.assertEqual(nodes_of(row), [{"name": "old"}])
        self.assertEqual(await store.list_groups(1), {gid: "工作"})

    async def test_membership_survives_reimport_and_restore_but_not_dissolution(self):
        s = self.store
        gid = await s.save_group(1, " Videos ")
        other = await s.save_group(2, "Videos")
        for name in ("videos", " ", "a" * 33, "未分组", "全部订阅", "a\nb"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                await s.save_group(1, name)
        with self.assertRaises(ValueError):
            await s.save_group(2, "changed", gid)
        first = await s.add_imported_sub(1, "file", [{"name": "before"}])
        second = await s.add_sub(1, "remote", "https://remote.example")
        foreign = await s.add_sub(2, "foreign", "https://other.example")
        ids = [first["id"], second["id"], foreign["id"]]
        with self.assertRaises(ValueError):
            await s.move_subs(1, ids, other)
        self.assertEqual(await s.move_subs(1, ids, gid), 2)
        self.assertIsNone((await s.get_sub_meta(2, foreign["id"]))["group_id"])
        new = await s.add_imported_sub(1, "file", [{"name": "after"}])
        self.assertEqual((new["token"], new["group_id"]), (first["token"], gid))
        self.assertEqual(await s.delete_subs(1, ids, source_group=0), 0)
        self.assertEqual(await s.delete_subs(1, ids), 2)
        self.assertEqual(await s.count_subs(2), 1)
        recycled = {r["name"]: r for r in await s.list_deleted(1)}
        self.assertIsNone(await s.restore_deleted(2, recycled["file"]["id"]))
        restored = await s.restore_deleted(1, recycled["file"]["id"])
        self.assertEqual(restored["group_id"], gid)
        self.assertFalse(await s.dissolve_group(2, gid))
        self.assertTrue(await s.dissolve_group(1, gid))
        await s.save_group(1, "Videos")
        self.assertEqual(await s.restore_all_deleted(1), 1)
        self.assertEqual([r["group_id"] for r in await s.list_subs_meta(1)], [None, None])
        self.assertEqual(nodes_of(await s.get_sub_by_token(first["token"])), [{"name": "after"}])
        self.assertEqual(await s.list_groups(2), {other: "Videos"})

    async def test_late_delete_failure_rolls_back_previous_chunks(self):
        store = self.store
        async with store.connection() as db:
            await db.executescript("""
                WITH RECURSIVE ids(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM ids WHERE i<501)
                INSERT INTO subscriptions(user_id,name,url,token,created_at,updated_at)
                SELECT 1,'item', 'https://test.invalid/'||i, 'item-'||i, 1, 1 FROM ids;
                CREATE TRIGGER hold_last BEFORE DELETE ON subscriptions WHEN OLD.id=501
                BEGIN SELECT RAISE(ABORT, 'last row locked'); END;
            """)
        with self.assertRaisesRegex(sqlite3.IntegrityError, "last row locked"):
            await store.delete_subs(1, range(1, 502))
        self.assertEqual(await store.count_subs(1), 501)
        self.assertEqual(await store.list_deleted(1), [])
        gid = await store.save_group(1, "all")
        self.assertEqual(await store.move_subs(1, range(1, 502), gid), 501)
        self.assertEqual((await store.get_sub_meta(1, 501))["group_id"], gid)


class GroupActionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Store(str(Path(tmp.name) / "panel.db"))
        self.addAsyncCleanup(self.store.close)
        self.enterContext(patch.object(B, "store", self.store))
        self.enterContext(patch.object(B.config, "ADMIN_USER_IDS", set()))
        self.enterContext(patch.object(B.config, "ALLOWED_USER_IDS", {1, 2}))
        self.ctx = NS(user_data={}, args=[], bot=NS(id=99, username="testbot", send_message=AsyncMock()))
        self.chat = NS(id=1, type="private")

    def update(self, text="", *, data=None, uid=1, chat=None):
        msg = NS(text=text, reply_text=AsyncMock(), reply_html=AsyncMock(), reply_to_message=None)
        cb = NS(data=data, message=msg, answer=AsyncMock(), edit_message_text=AsyncMock()) if data else None
        return NS(effective_user=NS(id=uid), effective_chat=chat or self.chat,
                  effective_message=msg, callback_query=cb)

    async def start(self, command=B.cmd_batch):
        update = self.update()
        await command(update, self.ctx)
        return update.effective_message.reply_html.await_args.kwargs["reply_markup"]

    def data(self, kb, label):
        buttons = [b for row in kb.inline_keyboard for b in row if label in b.text]
        self.assertEqual(len(buttons), 1, label)
        self.assertLessEqual(len(buttons[0].callback_data.encode()), 64)
        return buttons[0].callback_data

    async def click(self, kb, label):
        update = self.update(data=self.data(kb, label))
        await B.on_callback(update, self.ctx)
        edit = update.callback_query.edit_message_text.await_args
        return edit.args[0], edit.kwargs["reply_markup"]

    async def test_group_prompt_is_chat_scoped_and_dissolve_requires_confirmation(self):
        self.chat = NS(id=-101, type="supergroup")
        kb = await self.start(B.cmd_groups)
        _, cancel = await self.click(kb, "新建分组")
        await B.handle_text(self.update("今天吃什么"), self.ctx)
        await B.handle_text(self.update("private", chat=NS(id=1, type="private")), self.ctx)
        self.assertEqual(await self.store.list_groups(1), {})
        invalid = self.update("@testbot 未分组")
        await B.handle_text(invalid, self.ctx)
        self.assertIn("不能使用", invalid.effective_message.reply_html.await_args.args[0])
        reply = self.update("@testbot 视频<&>")
        await B.handle_text(reply, self.ctx)
        response = reply.effective_message.reply_html.await_args
        self.assertIn("视频&lt;&amp;&gt;", response.args[0])
        old = self.update(data=self.data(cancel, "取消"))
        await B.on_callback(old, self.ctx)
        old.callback_query.edit_message_text.assert_not_awaited()
        _, kb = await self.click(response.kwargs["reply_markup"], "视频<&>")
        await self.click(kb, "重命名分组")
        reply = self.update("影视")
        reply.effective_message.reply_to_message = NS(from_user=NS(id=99))
        await B.handle_text(reply, self.ctx)
        kb = reply.effective_message.reply_html.await_args.kwargs["reply_markup"]
        _, kb = await self.click(kb, "影视")
        _, kb = await self.click(kb, "解散分组")
        self.assertEqual(list((await self.store.list_groups(1)).values()), ["影视"])
        await self.click(kb, "确认解散")
        self.assertEqual(await self.store.list_groups(1), {})

    async def test_timed_out_group_prompt_no_longer_blocks_normal_group_imports(self):
        self.chat = NS(id=-101, type="supergroup")
        kb = await self.start(B.cmd_groups)
        await self.click(kb, "新建分组")
        with patch("group_panel.time", NS(monotonic=lambda: time.monotonic() + 901)):
            await B.handle_text(self.update("vless://id@example.invalid:443#sample"), self.ctx)
        self.assertEqual([n["name"] for n in await self.store.list_temp(1)], ["sample"])
        self.assertEqual(await self.store.list_groups(1), {})

    async def test_multiselect_sorted_pages_move_clear_and_ungroup(self):
        for i in range(10):
            await self.store.add_imported_sub(1, f"item-{9-i}", [])
        for i in range(10):
            dest = await self.store.save_group(1, f"g{i}")
        self.ctx.user_data["sort_mode"] = "名称"
        _, listing = await B.render_list(1, 1, "名称")
        text, kb = await self.click(listing, "批量操作")
        self.assertIn("第 2/2 页", text)
        _, kb = await self.click(kb, "#1 item-9")
        _, kb = await self.click(kb, "上一页")
        text, kb = await self.click(kb, "全选本页")
        self.assertIn("已选 9 条", text)
        text, kb = await self.click(kb, "清空选择")
        self.assertIn("已选 0 条", text)
        _, kb = await self.click(kb, "#10 item-0")
        _, kb = await self.click(kb, "下一页")
        _, kb = await self.click(kb, "#1 item-9")
        _, kb = await self.click(kb, "移动分组")
        _, kb = await self.click(kb, "下一页")
        _, kb = await self.click(kb, "g9")
        rows = await self.store.list_subs_meta(1)
        self.assertEqual([r["name"] for r in rows if r["group_id"] == dest], ["item-9", "item-0"])
        _, kb = await self.click(kb, "返回分组")
        _, kb = await self.click(kb, "下一页")
        text, kb = await self.click(kb, "g9 (2)")
        self.assertIn("共 2 条", text)
        _, kb = await self.click(kb, "全选本页")
        _, kb = await self.click(kb, "移动分组")
        _, kb = await self.click(kb, "未分组")
        self.assertFalse(any(s["group_id"] for s in await self.store.list_subs_meta(1)))

    async def test_current_page_is_snapshot_and_delete_cannot_be_replayed(self):
        for i in range(9):
            await self.store.add_imported_sub(1, f"entry-{i}", [])
        kb = await self.start()
        await self.store.delete_sub(1, 1)
        _, kb = await self.click(kb, "全选本页")
        text, confirm = await self.click(kb, "移入回收站")
        self.assertIn("<b>7</b>", text)
        self.assertNotIn("entry-8", text)
        self.assertEqual(await self.store.count_subs(1), 8)
        old = self.data(confirm, "确认删除")
        _, kb = await self.click(confirm, "取消")
        _, kb = await self.click(kb, "entry-1")
        _, confirm = await self.click(kb, "移入回收站")
        stale = self.update(data=old)
        await B.on_callback(stale, self.ctx)
        self.assertTrue(stale.callback_query.answer.await_args.kwargs["show_alert"])
        self.assertEqual(await self.store.count_subs(1), 8)
        key = self.data(confirm, "确认删除")
        clicks = [self.update(data=key) for _ in range(2)]
        await asyncio.gather(*(B.on_callback(u, self.ctx) for u in clicks))
        self.assertEqual(sum(u.callback_query.edit_message_text.await_count for u in clicks), 1)
        self.assertEqual([r["name"] for r in await self.store.list_subs_meta(1)], ["entry-1", "entry-8"])
        self.assertEqual(len(await self.store.list_deleted(1)), 7)

    async def test_stale_selection_and_wrong_chat_user_or_revoked_access(self):
        sub = await self.store.add_imported_sub(1, "item", [])
        gid = await self.store.save_group(1, "A")
        await self.store.move_subs(1, [sub["id"]], gid)
        kb = await self.start(B.cmd_groups)
        _, kb = await self.click(kb, "A (1)")
        _, kb = await self.click(kb, "全选本页")
        _, confirm = await self.click(kb, "移入回收站")
        key = self.data(confirm, "确认删除")
        for u in (self.update(data=key, uid=2), self.update(data=key, chat=NS(id=-15, type="group"))):
            await B.on_callback(u, self.ctx)
            self.assertTrue(u.callback_query.answer.await_args.kwargs["show_alert"])
            u.callback_query.edit_message_text.assert_not_awaited()
        await self.store.set_auth_override(1, False)
        await B.on_callback(self.update(data=key), self.ctx)
        self.assertEqual(await self.store.count_subs(1), 1)
        await self.store.set_auth_override(1, True)
        await self.store.move_subs(1, [sub["id"]], None)
        text, _ = await self.click(confirm, "确认删除")
        self.assertIn("本次未执行", text)
        kb = await self.start()
        _, kb = await self.click(kb, "全选本页")
        _, confirm = await self.click(kb, "移入回收站")
        expired = self.update(data=self.data(confirm, "确认删除"))
        with patch("group_panel.time", NS(monotonic=lambda: time.monotonic() + 901)):
            await B.on_callback(expired, self.ctx)
        expired.callback_query.edit_message_text.assert_not_awaited()
        self.assertEqual(await self.store.count_subs(1), 1)
        self.assertEqual(await self.store.list_deleted(1), [])

    async def test_refresh_isolated_failures_keep_only_failed_items_selected(self):
        for name in ("good", "broken", "timeout", "unselected"):
            await self.store.add_sub(1, name, f"https://{name}.example")
        await self.store.add_imported_sub(1, "local", [{"name": "cached"}])
        calls = []

        async def fetch(url):
            calls.append(url)
            if "broken" in url:
                return [], {}, "unavailable"
            if "timeout" in url:
                raise TimeoutError()
            return [{"name": "fresh", "type": "ss"}], {}, None

        kb = await self.start()
        _, kb = await self.click(kb, "全选本页")
        _, kb = await self.click(kb, "unselected")
        with patch.object(B, "fetch_subscription", side_effect=fetch):
            text, kb = await self.click(kb, "刷新所选")
            self.assertCountEqual(calls, ["https://good.example", "https://broken.example", "https://timeout.example"])
            self.assertIn("成功 1 条，失败 2 条，跳过本地文件 1 条", text)
            calls.clear()
            await self.click(kb, "刷新所选")
            self.assertCountEqual(calls, ["https://broken.example", "https://timeout.example"])
        self.assertEqual([s["node_count"] for s in await self.store.list_subs_meta(1)], [1, 0, 0, 0, 1])

    async def test_batch_export_private_only_and_fixed_selected_ids(self):
        self.chat = NS(id=-101, type="group")
        for uid, name in ((1, "chosen"), (1, "omitted"), (2, "foreign")):
            await self.store.add_imported_sub(uid, name, [{"name": name, "type": "ss", "port": 443,
                "server": f"{name}.example", "password": "test", "cipher": "aes-256-gcm"}])
        await self.store.add_temp(1, "trojan://pw@temp.example:443", "temp")
        kb = await self.start()
        _, kb = await self.click(kb, "chosen")
        send = self.ctx.bot.send_message
        send.side_effect = Forbidden("cannot initiate conversation")
        notice, kb = await self.click(kb, "导出所选")
        self.assertIn("/start", notice)
        self.assertNotIn("/agg/", notice)
        send.side_effect = None
        notice, _ = await self.click(kb, "导出所选")
        self.assertNotIn("/agg/", notice)
        self.assertEqual(send.await_args.kwargs["chat_id"], 1)
        text = send.await_args.kwargs["text"]
        code = re.search(r"/agg/([^/]+)/clash", text)[1]
        for fmt in ("clash", "singbox", "base64", "surge", "qx"):
            self.assertIn(f"/agg/{code}/{fmt}", text)
        gid = await self.store.save_group(1, "moved")
        await self.store.move_subs(1, [1, 2], gid)
        resp = await B.http_agg(NS(match_info={"code": code, "kind": "clash"}, query={}))
        self.assertEqual([node["server"] for node in B.parse_nodes_from_text(resp.text)], ["chosen.example"])
