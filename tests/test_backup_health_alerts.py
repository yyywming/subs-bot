"""Offline regressions for personal backup/restore, health dashboard, and custom alerts."""
from __future__ import annotations

import asyncio
import json
import math
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

os.environ.setdefault("BOT_TOKEN", "0:TEST")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import bot as B
from backup_restore import (
    BACKUP_FORMAT,
    BACKUP_SCHEMA_VERSION,
    BackupValidationError,
    is_backup_payload,
    parse_backup_bytes,
    serialize_backup,
)
from db import Store, nodes_of


class BackupAndAlertStoreTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = str(Path(tmp.name) / "feature.db")
        self.store = Store(self.path)
        self.addAsyncCleanup(self.store.close)

    async def test_legacy_db_upgrades_with_alert_settings_and_snapshot_roundtrip(self):
        db = sqlite3.connect(self.path)
        try:
            db.execute("""CREATE TABLE subscriptions (
                id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, name TEXT NOT NULL,
                url TEXT NOT NULL, token TEXT NOT NULL, expire_at INTEGER, traffic_used REAL,
                traffic_total REAL, nodes_json TEXT NOT NULL, last_error TEXT,
                created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL)""")
            db.execute(
                "INSERT INTO subscriptions VALUES(1, 10, 'old-sub', 'https://old.example/sub', 'tok-old', NULL, 2.0, 10.0, ?, NULL, 100, 200)",
                ('[{"name":"HK-1","type":"ss","server":"1.1.1.1","port":443}]',),
            )
            db.commit()
        finally:
            db.close()

        await self.store.init()
        self.assertIsNone(await self.store.get_alert_settings(10))
        saved = await self.store.save_alert_settings(
            10, enabled=True, expire_days=10, traffic_gb=12.5, cooldown_hours=6, notify_failed=True
        )
        self.assertEqual(
            (saved["enabled"], saved["expire_days"], saved["traffic_gb"], saved["cooldown_hours"], saved["notify_failed"]),
            (True, 10, 12.5, 6, True),
        )
        snap = await self.store.export_user_snapshot(10)
        self.assertEqual(len(snap["subscriptions"]), 1)
        self.assertEqual(snap["subscriptions"][0]["name"], "old-sub")
        self.assertNotIn("token", snap["subscriptions"][0])
        self.assertEqual(snap["alert_settings"]["expire_days"], 10)

        self.assertTrue(await self.store.reset_alert_settings(10))
        self.assertIsNone(await self.store.get_alert_settings(10))

    async def test_alert_settings_validation_rejects_invalid_values(self):
        await self.store.init()
        for kwargs in (
            {"expire_days": 0},
            {"expire_days": 366},
            {"expire_days": True},
            {"traffic_gb": -0.1},
            {"traffic_gb": 500.1},
            {"traffic_gb": math.nan},
            {"traffic_gb": math.inf},
            {"traffic_gb": False},
            {"cooldown_hours": 0},
            {"cooldown_hours": 169},
            {"cooldown_hours": True},
            {"enabled": "yes"},
            {"notify_failed": 1},
        ):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                await self.store.save_alert_settings(1, **kwargs)

    async def test_snapshot_export_is_user_scoped_and_sanitized_and_restore_preserves_tokens(self):
        s = self.store
        g_work = await s.save_group(1, "工作")
        g_empty = await s.save_group(1, "备用")
        await s.save_group(2, "他人分组")

        sub_remote = await s.add_sub(1, "机场A", "https://a.example/sub/")
        await s.update_sub(
            1,
            sub_remote["id"],
            nodes_json=json.dumps([{"name": "JP-1", "type": "vless", "server": "jp.example", "port": 443}]),
            expire_at=1900000000,
            traffic_used=15.0,
            traffic_total=100.0,
        )
        sub_local = await s.add_imported_sub(1, "本地包", [{"name": "Local-1", "type": "ss", "server": "2.2.2.2", "port": 80}])
        await s.move_subs(1, [sub_remote["id"], sub_local["id"]], g_work)
        await s.upsert_path_map(1, "jp", "日本")
        await s.add_temp(1, "vless://uuid@temp.example:443#T1", "T1")
        await s.save_alert_settings(1, enabled=True, expire_days=7, traffic_gb=8.0, cooldown_hours=12, notify_failed=True)
        await s.set_auth_override(999, True)
        await s.create_short(1, "https://a.example/sub")
        sub_deleted = await s.add_sub(1, "回收站订阅", "https://del.example/sub")
        await s.delete_sub(1, sub_deleted["id"])

        # 用户 2 的私有数据不能混入用户 1 的导出
        await s.add_sub(2, "他人机场", "https://secret-user2.example/sub")
        await s.upsert_path_map(2, "secret", "机密")

        snap = await s.export_user_snapshot(1)
        raw, filename = serialize_backup(snap)
        self.assertTrue(filename.startswith("subs-backup-") and filename.endswith(".json"))
        decoded = raw.decode("utf-8")
        self.assertNotIn("secret-user2", decoded)
        self.assertNotIn("他人分组", decoded)
        self.assertNotIn("回收站订阅", decoded)
        self.assertNotIn(sub_remote["token"], decoded)
        self.assertNotIn(sub_local["token"], decoded)
        self.assertNotIn("999", decoded)

        parsed = parse_backup_bytes(raw, max_bytes=10 * 1024 * 1024)
        self.assertEqual(parsed["groups"], ["工作", "备用"])
        self.assertEqual(len(parsed["subscriptions"]), 2)

        # 1) 恢复到全新用户 3：全部新建，生成独立 Token
        st3 = await s.restore_user_snapshot(3, parsed, mode="merge")
        self.assertEqual(st3["groups_added"], 2)
        self.assertEqual(st3["subs_added"], 2)
        self.assertEqual(st3["path_maps_added"], 1)
        self.assertEqual(st3["temp_nodes_added"], 1)
        self.assertEqual(st3["alerts_restored"], 1)
        u3_subs = await s.list_subs(3)
        self.assertEqual(len(u3_subs), 2)
        u3_tokens = {r["token"] for r in u3_subs}
        self.assertNotIn(sub_remote["token"], u3_tokens)
        self.assertNotIn(sub_local["token"], u3_tokens)
        u3_groups = await s.list_groups(3)
        self.assertEqual(set(u3_groups.values()), {"工作", "备用"})
        self.assertTrue(all(u3_groups.get(r["group_id"]) == "工作" for r in u3_subs))
        self.assertEqual((await s.get_alert_settings(3))["expire_days"], 7)

        # 2) 在用户 3 本地改名/改设置后测试 merge（跳过已有）与 overwrite（覆盖但保留原 Token）
        u3_remote = next(r for r in u3_subs if not r["url"].startswith("uploaded://"))
        u3_local = next(r for r in u3_subs if r["url"].startswith("uploaded://"))
        orig_remote_token = u3_remote["token"]
        orig_local_token = u3_local["token"]
        orig_local_url = u3_local["url"]
        await s.update_sub(3, u3_remote["id"], name="本地改名A", traffic_used=99.0)
        await s.upsert_path_map(3, "jp", "本地日本")
        await s.save_alert_settings(3, expire_days=25)

        st_merge = await s.restore_user_snapshot(3, parsed, mode="merge")
        self.assertEqual((st_merge["subs_added"], st_merge["subs_updated"], st_merge["subs_skipped"]), (0, 0, 2))
        self.assertEqual(st_merge["alerts_restored"], 0)
        self.assertEqual((await s.get_sub_meta(3, u3_remote["id"]))["name"], "本地改名A")
        self.assertEqual((await s.get_alert_settings(3))["expire_days"], 25)

        st_over = await s.restore_user_snapshot(3, parsed, mode="overwrite")
        self.assertEqual((st_over["subs_added"], st_over["subs_updated"], st_over["subs_skipped"]), (0, 2, 0))
        self.assertEqual(st_over["path_maps_updated"], 1)
        self.assertEqual(st_over["alerts_restored"], 1)
        after_remote = await s.get_sub(3, u3_remote["id"])
        after_local = await s.get_sub(3, u3_local["id"])
        self.assertEqual(after_remote["name"], "机场A")
        self.assertEqual(after_remote["token"], orig_remote_token)
        self.assertEqual(after_remote["traffic_used"], 15.0)
        self.assertEqual(after_local["token"], orig_local_token)
        self.assertEqual(after_local["url"], orig_local_url)
        self.assertEqual((await s.get_alert_settings(3))["expire_days"], 7)

    async def test_restore_failure_rolls_back_entire_transaction(self):
        s = self.store
        await s.init()
        async with s.connection() as db:
            await db.execute(
                """CREATE TRIGGER fail_temp_insert BEFORE INSERT ON temp_nodes
                   BEGIN SELECT RAISE(ABORT, 'simulated disk error'); END;"""
            )
            await db.commit()

        raw, _ = serialize_backup({
            "groups": ["测试组"],
            "subscriptions": [{
                "name": "测试订阅",
                "kind": "remote",
                "url": "https://rollback.example/sub",
                "group": "测试组",
                "expire_at": None,
                "traffic_used": None,
                "traffic_total": None,
                "nodes": [{"name": "n1", "type": "ss"}],
            }],
            "path_maps": [{"node_name": "hk", "remark": "香港"}],
            "temp_nodes": [{"name": "T", "url": "vless://id@host.example:443#T"}],
            "alert_settings": {"enabled": False, "expire_days": 5, "traffic_gb": 2.0, "cooldown_hours": 6, "notify_failed": True},
        })
        parsed = parse_backup_bytes(raw, max_bytes=10 * 1024 * 1024)
        with self.assertRaisesRegex(sqlite3.IntegrityError, "simulated disk error"):
            await s.restore_user_snapshot(5, parsed, mode="merge")

        self.assertEqual(await s.list_groups(5), {})
        self.assertEqual(await s.count_subs(5), 0)
        self.assertEqual(await s.list_path_maps(5), [])
        self.assertEqual(await s.list_temp(5), [])
        self.assertIsNone(await s.get_alert_settings(5))


class BackupParserTests(unittest.TestCase):
    def test_distinguishes_backup_from_singbox_json(self):
        singbox = json.dumps({"outbounds": [{"tag": "HK", "type": "shadowsocks"}]}).encode("utf-8")
        self.assertFalse(is_backup_payload(singbox))
        valid_backup, _ = serialize_backup({"groups": [], "subscriptions": [], "path_maps": [], "temp_nodes": []})
        self.assertTrue(is_backup_payload(valid_backup))

    def test_extreme_exported_at_does_not_crash_preview_rendering(self):
        from backup_restore import BackupPanel, compute_restore_preview

        payload = json.dumps({
            "format": BACKUP_FORMAT,
            "schema_version": BACKUP_SCHEMA_VERSION,
            "exported_at": 2**53,
            "groups": [],
            "subscriptions": [],
            "path_maps": [],
            "temp_nodes": [],
        }).encode("utf-8")
        snap = parse_backup_bytes(payload, max_bytes=1024 * 1024)
        preview = compute_restore_preview(
            snap, existing_groups={}, existing_subs=[], existing_paths=[], existing_temps=[], has_existing_alerts=False
        )
        panel = BackupPanel(owner=1, snapshot=snap, filename="a" * 120 + ".json")
        text, _kb = panel.render_preview(preview)
        self.assertIn("备份时间：未知", text)
        self.assertLessEqual(len(text), 4096)

    def test_rejects_malformed_or_malicious_payloads(self):
        bad_cases = [
            b"not-json",
            b"[]",
            json.dumps({"format": "wrong", "schema_version": 1}).encode(),
            json.dumps({"format": BACKUP_FORMAT, "schema_version": 999}).encode(),
            json.dumps({"format": BACKUP_FORMAT, "schema_version": BACKUP_SCHEMA_VERSION, "groups": ["未分组"]}).encode(),
            json.dumps({
                "format": BACKUP_FORMAT,
                "schema_version": BACKUP_SCHEMA_VERSION,
                "subscriptions": [{"name": "bad", "kind": "remote", "url": "javascript:alert(1)"}],
            }).encode(),
            json.dumps({
                "format": BACKUP_FORMAT,
                "schema_version": BACKUP_SCHEMA_VERSION,
                "subscriptions": [{"name": "crlf", "kind": "remote", "url": "https://a.example/\r\nX:1"}],
            }).encode(),
            json.dumps({
                "format": BACKUP_FORMAT,
                "schema_version": BACKUP_SCHEMA_VERSION,
                "temp_nodes": [{"name": "bad", "url": "file:///etc/passwd"}],
            }).encode(),
            json.dumps({
                "format": BACKUP_FORMAT,
                "schema_version": BACKUP_SCHEMA_VERSION,
                "alert_settings": {"enabled": True, "expire_days": 999},
            }).encode(),
        ]
        for payload in bad_cases:
            with self.subTest(payload=payload[:60]), self.assertRaises(BackupValidationError):
                parse_backup_bytes(payload, max_bytes=1024 * 1024)

        valid_backup, _ = serialize_backup({"groups": ["A"], "subscriptions": [], "path_maps": [], "temp_nodes": []})
        with self.assertRaises(BackupValidationError):
            parse_backup_bytes(valid_backup, max_bytes=10)


class BackupHealthAlertsFlowTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Store(str(Path(tmp.name) / "flow.db"))
        self.addAsyncCleanup(self.store.close)
        self.enterContext(patch.object(B, "store", self.store))
        self.enterContext(patch.object(B.config, "ADMIN_USER_IDS", set()))
        self.enterContext(patch.object(B.config, "ALLOWED_USER_IDS", {1, 2, 3}))
        self.bot_mock = NS(
            id=99,
            username="testbot",
            send_message=AsyncMock(),
            get_file=AsyncMock(),
        )
        self.ctx = NS(user_data={}, args=[], bot=self.bot_mock)
        self.chat = NS(id=1, type="private")

    def update(self, text="", *, data=None, uid=1, chat=None, doc=None):
        status_msg = NS(edit_text=AsyncMock())
        msg = NS(
            text=text,
            document=doc,
            reply_text=AsyncMock(return_value=status_msg),
            reply_html=AsyncMock(),
            reply_document=AsyncMock(),
            reply_to_message=None,
        )
        cb = NS(data=data, message=msg, answer=AsyncMock(), edit_message_text=AsyncMock()) if data else None
        return NS(
            effective_user=NS(id=uid, first_name=f"U{uid}"),
            effective_chat=chat or self.chat,
            effective_message=msg,
            callback_query=cb,
        ), status_msg

    def find_cb(self, kb, needle: str) -> str:
        hits = [b.callback_data for row in kb.inline_keyboard for b in row if needle in b.text]
        self.assertEqual(len(hits), 1, f"expected 1 button matching {needle!r}, got {hits}")
        self.assertLessEqual(len(hits[0].encode("utf-8")), 64)
        return hits[0]

    async def test_backup_blocked_in_group_and_private_export_import_with_replay_protection(self):
        # 群聊全面禁止备份与恢复
        group_chat = NS(id=-200, type="supergroup")
        u_grp, _ = self.update(chat=group_chat)
        await B.cmd_backup(u_grp, self.ctx)
        self.assertIn("仅限", u_grp.effective_message.reply_text.await_args.args[0])

        for cb_data in ("menu:backup", "backup:export", "backup:import"):
            u_cb, _ = self.update(data=cb_data, chat=group_chat)
            await B.on_callback(u_cb, self.ctx)
            self.assertTrue(u_cb.callback_query.answer.await_args.kwargs["show_alert"])

        # 准备用户 1 的数据并在私聊导出
        gid = await self.store.save_group(1, "主力")
        s1 = await self.store.add_sub(1, "高速机场", "https://fast.example/sub")
        await self.store.update_sub(1, s1["id"], nodes_json='[{"name":"SG-1","type":"ss"}]')
        await self.store.move_subs(1, [s1["id"]], gid)
        await self.store.upsert_path_map(1, "sg", "新加坡")
        await self.store.save_alert_settings(1, expire_days=14, traffic_gb=15.0)

        u_exp, _ = self.update(data="backup:export")
        await B.on_callback(u_exp, self.ctx)
        sent_doc = u_exp.effective_message.reply_document.await_args.kwargs["document"]
        exported_bytes = sent_doc.input_file_content
        self.assertTrue(is_backup_payload(exported_bytes))

        # 群聊中误上传备份文件会被直接拦截，不写入任何数据
        self.bot_mock.get_file = AsyncMock(
            return_value=NS(download_as_bytearray=AsyncMock(return_value=bytearray(exported_bytes)))
        )
        u_grp_doc, st_grp = self.update(
            uid=2,
            chat=group_chat,
            doc=NS(file_id="f1", file_name="subs-backup-test.json", file_size=len(exported_bytes)),
        )
        await B.handle_document(u_grp_doc, self.ctx)
        self.assertIn("私聊", st_grp.edit_text.await_args.args[0])
        self.assertEqual(await self.store.count_subs(2), 0)

        # 用户 2 在私聊上传备份 -> 预览 -> 并发连击确认，仅执行一次恢复
        ctx2 = NS(user_data={}, args=[], bot=self.bot_mock)
        chat2 = NS(id=2, type="private")
        u_doc, st_doc = self.update(
            uid=2,
            chat=chat2,
            doc=NS(file_id="f2", file_name="subs-backup-test.json", file_size=len(exported_bytes)),
        )
        await B.handle_document(u_doc, ctx2)
        preview_text = st_doc.edit_text.await_args.args[0]
        preview_kb = st_doc.edit_text.await_args.kwargs["reply_markup"]
        self.assertIn("备份恢复预览", preview_text)
        self.assertIn("新增 <b>1</b> 条", preview_text)

        merge_cb = self.find_cb(preview_kb, "安全合并")
        # 他人无法点击该确认按钮
        u_other, _ = self.update(uid=1, chat=chat2, data=merge_cb)
        await B.on_callback(u_other, ctx2)
        self.assertTrue(u_other.callback_query.answer.await_args.kwargs["show_alert"])
        self.assertEqual(await self.store.count_subs(2), 0)

        # 并发双击只生效一次
        u_c1, _ = self.update(uid=2, chat=chat2, data=merge_cb)
        u_c2, _ = self.update(uid=2, chat=chat2, data=merge_cb)
        await asyncio.gather(B.on_callback(u_c1, ctx2), B.on_callback(u_c2, ctx2))
        edited = sum(u.callback_query.edit_message_text.await_count for u in (u_c1, u_c2))
        self.assertEqual(edited, 1)
        self.assertEqual(await self.store.count_subs(2), 1)
        self.assertEqual(list((await self.store.list_groups(2)).values()), ["主力"])
        self.assertEqual((await self.store.get_alert_settings(2))["expire_days"], 14)

        # 旧按钮不能重放
        u_replay, _ = self.update(uid=2, chat=chat2, data=merge_cb)
        await B.on_callback(u_replay, ctx2)
        self.assertTrue(u_replay.callback_query.answer.await_args.kwargs["show_alert"])

    async def test_singbox_json_still_imports_normally_and_backup_wait_rejects_txt(self):
        singbox_bytes = json.dumps({
            "outbounds": [{
                "tag": "HK-Sing",
                "type": "shadowsocks",
                "server": "hk.example",
                "server_port": 443,
                "method": "aes-256-gcm",
                "password": "pw",
            }]
        }).encode("utf-8")
        self.bot_mock.get_file = AsyncMock(
            return_value=NS(download_as_bytearray=AsyncMock(return_value=bytearray(singbox_bytes)))
        )
        u_sb, st_sb = self.update(
            doc=NS(file_id="sb1", file_name="singbox.json", file_size=len(singbox_bytes))
        )
        await B.handle_document(u_sb, self.ctx)
        self.assertIn("已处理文件", st_sb.edit_text.await_args.args[0])
        subs = await self.store.list_subs(1)
        self.assertEqual(len(subs), 1)
        self.assertEqual(nodes_of(subs[0])[0]["name"], "HK-Sing")

        # 进入 backup_upload 等待态后上传 .txt 应被提示拒绝而非当普通节点导入
        u_imp, _ = self.update(data="backup:import")
        await B.on_callback(u_imp, self.ctx)
        u_txt, _ = self.update(doc=NS(file_id="t1", file_name="notes.txt", file_size=12))
        await B.handle_document(u_txt, self.ctx)
        self.assertIn(".json", u_txt.effective_message.reply_text.await_args.args[0])
        self.assertEqual(await self.store.count_subs(1), 1)

        # 切换到其他菜单/命令后应清除 backup_upload 等待态，恢复正常上传与文本操作
        u_switch, _ = self.update(data="menu:health")
        await B.on_callback(u_switch, self.ctx)
        self.assertIsNone(B.interaction_data(u_switch, self.ctx).get("await"))

        # 超长非法 schema_version 错误提示必须被截断在 Telegram 4096 上限内
        huge_bad = json.dumps({"format": BACKUP_FORMAT, "schema_version": "X" * 6000}).encode("utf-8")
        self.bot_mock.get_file = AsyncMock(
            return_value=NS(download_as_bytearray=AsyncMock(return_value=bytearray(huge_bad)))
        )
        u_bad_doc, st_bad = self.update(
            doc=NS(file_id="bad1", file_name="bad-backup.json", file_size=len(huge_bad))
        )
        await B.handle_document(u_bad_doc, self.ctx)
        err_reply = st_bad.edit_text.await_args.args[0]
        self.assertIn("备份文件校验失败", err_reply)
        self.assertLessEqual(len(err_reply), 4096)

    async def test_health_zero_quota_and_nan_do_not_misclassify_or_crash(self):
        from health_alerts import compute_health_summary, resolve_alert_config

        subs = [
            {"id": 1, "name": "无限流量", "url": "https://unlim.example/sub", "node_count": 5,
             "traffic_used": 0.0, "traffic_total": 0.0, "expire_at": None, "last_error": None, "group_id": None},
            {"id": 2, "name": "脏数据", "url": "https://nan.example/sub", "node_count": 3,
             "traffic_used": math.nan, "traffic_total": 100.0, "expire_at": None, "last_error": None, "group_id": None},
        ]
        summary = compute_health_summary(subs, {})
        self.assertEqual(summary["counts"]["drained"], 0)
        self.assertEqual(summary["counts"]["healthy"], 2)
        self.assertEqual(summary["traffic"]["tracked_subs"], 0)
        cfg = resolve_alert_config(None, default_expire_days=3, default_traffic_gb=2.5)
        self.assertEqual(cfg.traffic_gb, 2.5)
        cfg_zero = resolve_alert_config(None, default_expire_days=3, default_traffic_gb=0.0)
        self.assertEqual(cfg_zero.traffic_gb, 0.0)

    async def test_health_dashboard_metrics_and_retry_failed_remote_only(self):
        now = int(time.time())
        g1 = await self.store.save_group(1, "办公")
        ok_sub = await self.store.add_sub(1, "正常线路", "https://ok.example/sub")
        await self.store.update_sub(
            1, ok_sub["id"],
            nodes_json='[{"name":"a","type":"ss"},{"name":"b","type":"ss"}]',
            expire_at=now + 60 * 86400, traffic_used=20.0, traffic_total=100.0,
        )
        await self.store.move_subs(1, [ok_sub["id"]], g1)

        soon_sub = await self.store.add_sub(1, "快到期", "https://soon.example/sub")
        await self.store.update_sub(
            1, soon_sub["id"],
            nodes_json='[{"name":"c","type":"ss"}]',
            expire_at=now + 2 * 86400, traffic_used=97.0, traffic_total=100.0,
        )
        exp_sub = await self.store.add_sub(1, "已过期线路", "https://exp.example/sub")
        await self.store.update_sub(1, exp_sub["id"], expire_at=now - 3600, traffic_used=10.0, traffic_total=10.0)

        fail_sub = await self.store.add_sub(1, "故障机场", "https://fail.example/sub")
        await self.store.update_sub(1, fail_sub["id"], last_error="HTTP 502")
        await self.store.add_imported_sub(1, "静态节点", [{"name": "loc", "type": "ss"}])

        u_h, _ = self.update()
        await B.cmd_health(u_h, self.ctx)
        html_out = u_h.effective_message.reply_html.await_args.args[0]
        kb = u_h.effective_message.reply_html.await_args.kwargs["reply_markup"]
        self.assertIn("订阅健康仪表盘", html_out)
        self.assertIn("办公", html_out)
        self.assertIn("快到期", html_out)
        self.assertIn("故障机场", html_out)

        retry_cb = self.find_cb(kb, "重试刷新异常订阅 (1)")
        called_urls: list[str] = []

        async def fake_fetch(url: str):
            called_urls.append(url)
            return [{"name": "recovered", "type": "ss"}], {"traffic_used": 1.0, "traffic_total": 50.0}, None

        u_retry, _ = self.update(data=retry_cb)
        with patch.object(B, "fetch_subscription", side_effect=fake_fetch):
            await B.on_callback(u_retry, self.ctx)
        self.assertEqual(called_urls, ["https://fail.example/sub"])
        retry_html = u_retry.callback_query.edit_message_text.await_args.args[0]
        self.assertIn("恢复 <b>1</b> 条", retry_html)
        self.assertIsNone((await self.store.get_sub_meta(1, fail_sub["id"]))["last_error"])

    async def test_custom_alerts_ui_group_isolation_preview_and_patrol_enforcement(self):
        now = int(time.time())
        # 用户 1：自定义 10 天 / 20GB / 6h 冷却 + 开启刷新失败提醒
        s1_exp = await self.store.add_sub(1, "十天内到期", "https://u1-exp.example/sub")
        await self.store.update_sub(1, s1_exp["id"], expire_at=now + 8 * 86400, traffic_used=85.0, traffic_total=100.0)
        s1_err = await self.store.add_sub(1, "刷新报错", "https://u1-err.example/sub")
        await self.store.update_sub(1, s1_err["id"], last_error="timeout")
        await self.store.add_imported_sub(1, "本地导入无报错", [{"name": "n", "type": "ss"}])

        # 通过 UI 配置用户 1
        u_cmd, _ = self.update()
        await B.cmd_alerts(u_cmd, self.ctx)
        for cb in ("alerts:exp:14", "alerts:trf:20", "alerts:cd:6", "alerts:toggle_failed"):
            u_cb, _ = self.update(data=cb)
            await B.on_callback(u_cb, self.ctx)

        # 自定义天数（包含群聊未 @bot 静默忽略、非法值重试、合法值生效）
        group_chat = NS(id=-301, type="supergroup")
        u_ask, _ = self.update(data="alerts:ask_exp", chat=group_chat)
        await B.on_callback(u_ask, self.ctx)
        u_noise, _ = self.update("普通群聊消息", chat=group_chat)
        await B.handle_text(u_noise, self.ctx)
        u_noise.effective_message.reply_text.assert_not_awaited()
        u_bad, _ = self.update("@testbot 999", chat=group_chat)
        await B.handle_text(u_bad, self.ctx)
        self.assertIn("1–365", u_bad.effective_message.reply_text.await_args.args[0])
        u_good, _ = self.update("@testbot 10", chat=group_chat)
        await B.handle_text(u_good, self.ctx)
        self.assertEqual((await self.store.get_alert_settings(1))["expire_days"], 10)

        # 立即检查一次（只读，不写 meta 冷却）
        u_prev, _ = self.update(data="alerts:preview")
        await B.on_callback(u_prev, self.ctx)
        prev_text = u_prev.callback_query.edit_message_text.await_args.args[0]
        self.assertIn("十天内到期", prev_text)
        self.assertIn("刷新报错", prev_text)
        self.assertIn("[待推送]", prev_text)
        self.assertIsNone(await self.store.get_meta(f"alert_exp:1:{s1_exp['id']}"))

        # 用户 2：静音，即使临期+低流量也不推送
        s2 = await self.store.add_sub(2, "静音订阅", "https://u2.example/sub")
        await self.store.update_sub(2, s2["id"], expire_at=now + 3600, traffic_used=99.0, traffic_total=100.0)
        await self.store.save_alert_settings(2, enabled=False)

        # 用户 3：未自定义，沿用默认 3 天 / 5GB（8 天到期 + 15GB 剩余不应触发）
        s3 = await self.store.add_sub(3, "默认用户订阅", "https://u3.example/sub")
        await self.store.update_sub(3, s3["id"], expire_at=now + 8 * 86400, traffic_used=85.0, traffic_total=100.0, last_error="err")

        send_bot = NS(send_message=AsyncMock())
        with patch.object(B.config, "ALERT_EXPIRE_DAYS", 3), patch.object(B.config, "ALERT_TRAFFIC_GB", 5), patch.object(
            B.time, "time", return_value=now
        ):
            a1 = await B.check_and_notify_alerts(send_bot, 1)
            a2 = await B.check_and_notify_alerts(send_bot, 2)
            a3 = await B.check_and_notify_alerts(send_bot, 3)

        self.assertEqual(len(a1), 3)  # 临期 + 低流量 + 刷新失败
        self.assertEqual(a2, [])
        self.assertEqual(a3, [])
        self.assertEqual(send_bot.send_message.await_count, 1)
        sent_kb = send_bot.send_message.await_args.kwargs["reply_markup"]
        self.assertIn("sub:back:0:expire:10", [b.callback_data for row in sent_kb.inline_keyboard for b in row])

        # 5 小时后仍在 6h 冷却期内；7 小时后可再次推送
        with patch.object(B.time, "time", return_value=now + 5 * 3600):
            self.assertEqual(await B.check_and_notify_alerts(send_bot, 1), [])
        with patch.object(B.time, "time", return_value=now + 7 * 3600):
            again = await B.check_and_notify_alerts(send_bot, 1)
            self.assertEqual(len(again), 3)

        # 将低流量阈值设为 0（关闭）后，仅保留临期与失败告警
        await self.store.save_alert_settings(1, traffic_gb=0.0)
        with patch.object(B.time, "time", return_value=now + 15 * 3600):
            no_trf = await B.check_and_notify_alerts(send_bot, 1)
            self.assertEqual(len(no_trf), 2)
            self.assertFalse(any("剩余流量不足" in item for item in no_trf))

        # 恢复默认后回到 None
        u_rst, _ = self.update(data="alerts:reset")
        await B.on_callback(u_rst, self.ctx)
        self.assertIsNone(await self.store.get_alert_settings(1))

    async def test_home_menu_symmetry_and_new_commands_registered(self):
        self.assertTrue(all(len(row) == 2 for row in B.HOME_INLINE_KB.inline_keyboard))
        cmds = [c.command for c in B.BOT_COMMANDS]
        self.assertEqual(cmds[0], "start")
        for expected in ("health", "alerts", "backup"):
            self.assertIn(expected, cmds)
        for cb_data, needle in (
            ("menu:health", "订阅健康仪表盘"),
            ("menu:alerts", "个性化提醒设置"),
            ("menu:backup", "数据备份与恢复"),
        ):
            u, _ = self.update(data=cb_data)
            await B.on_callback(u, self.ctx)
            self.assertIn(needle, u.callback_query.edit_message_text.await_args.args[0])


if __name__ == "__main__":
    unittest.main()
