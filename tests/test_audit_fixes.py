"""深度走查修复项的回归测试。

覆盖：
1. convert：畸形端口/字段不再让导出崩溃；vless/trojan/vmess 传输参数解析；hy2 obfs；
   sing-box 导出跳过不支持协议并透传原生字段；Surge 不输出 VLESS；响应头毫秒时间戳/inf；
2. db：重置 Token 只吊销精确匹配的短链（LIKE 的 ``_`` 通配符误删）；
3. bot：UTF-16 截断、非 ASCII 数字、CopyTextButton 长度、短链目标换行、内联未授权按钮、
   群聊他人菜单按钮、消息 4096 字符预算、排序后编号稳定、后台巡检不覆盖手动名称、
   分享私聊领取、临期列表翻页、巡检提醒分片、ChosenInlineResult 归属校验、/s/ 非法目标。
"""
from __future__ import annotations

import base64
import json
import os
import runpy
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

from telegram import InlineKeyboardMarkup, ReplyKeyboardRemove

# 只设置 BOT_TOKEN：config 在进程内只加载一次，本文件按字母序最先被 discover 导入，
# 若在这里设置 ALLOWED_USER_IDS/ADMIN_USER_IDS 会改变其它测试文件依赖的授权配置。
# 本文件的流程测试统一 patch bot.allowed，不依赖环境白名单。
os.environ.setdefault("BOT_TOKEN", "0:TEST")
os.environ.setdefault("ALLOWED_USER_IDS", "1,2")
os.environ.setdefault("ADMIN_USER_IDS", "1")

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import bot as B  # noqa: E402
from convert import (  # noqa: E402
    deduplicate_nodes,
    format_expire,
    node_to_share_link,
    parse_share_link,
    parse_subscription_headers,
    to_clash,
    to_qx,
    to_singbox,
    to_surge,
)
from db import Store  # noqa: E402


def _long_vmess(i: int) -> str:
    payload = {
        "v": "2", "ps": f"超长节点名称-{i}-" + "x" * 60, "add": f"node{i}.example.com", "port": 443,
        "id": "11111111-2222-3333-4444-555555555555", "aid": 0, "net": "ws", "type": "none",
        "host": "cdn.example.com", "path": "/" + "p" * 120, "tls": "tls", "sni": "cdn.example.com",
    }
    return "vmess://" + base64.b64encode(json.dumps(payload).encode()).decode()


class ConvertFixTests(unittest.TestCase):
    def test_malformed_port_and_utls_do_not_crash_exports(self) -> None:
        hop = {"name": "hop", "type": "hysteria2", "server": "h.example.com", "port": "443-445", "password": "p"}
        self.assertEqual(node_to_share_link(hop), "")
        bad_utls = {
            "name": "v", "type": "vless", "server": "v.example.com", "server_port": 443,
            "uuid": "u-1", "tls": {"enabled": True, "utls": "chrome"},
        }
        self.assertTrue(node_to_share_link(bad_utls).startswith("vless://u-1@v.example.com:443"))
        # 去重与 sing-box 导出遇到坏端口也不能抛异常
        self.assertEqual(len(deduplicate_nodes([hop, dict(hop)])), 1)
        out = json.loads(to_singbox([hop, bad_utls]))
        tags = [o["tag"] for o in out["outbounds"]]
        self.assertNotIn("hop", tags)
        self.assertIn("v", tags)

    def test_vless_trojan_vmess_transport_and_hy2_obfs_are_parsed(self) -> None:
        vless = parse_share_link(
            "vless://u-1@a.example.com:443?security=tls&type=ws&path=%2Fws&host=cdn.example.com&sni=a.example.com#WS"
        )
        self.assertEqual(vless["ws-opts"], {"path": "/ws", "headers": {"Host": "cdn.example.com"}})
        trojan = parse_share_link("trojan://pw@t.example.com:443?type=grpc&serviceName=svc#G")
        self.assertEqual(trojan["network"], "grpc")
        self.assertEqual(trojan["grpc-opts"], {"grpc-service-name": "svc"})
        vmess_payload = {"v": "2", "ps": "g", "add": "m.example.com", "port": 443, "id": "u", "net": "grpc", "path": "gsvc"}
        vmess = parse_share_link("vmess://" + base64.b64encode(json.dumps(vmess_payload).encode()).decode())
        self.assertEqual(vmess["grpc-opts"], {"grpc-service-name": "gsvc"})
        self.assertNotIn("ws-opts", vmess)
        hy2 = parse_share_link("hysteria2://pw@h.example.com:443?obfs=salamander&obfs-password=ob#H")
        self.assertEqual((hy2["obfs"], hy2["obfs-password"]), ("salamander", "ob"))
        # Clash 导出带上 ws-opts，sing-box 导出带上 transport / obfs
        self.assertIn("ws-opts", to_clash([vless]))
        sb = {o["tag"]: o for o in json.loads(to_singbox([vless, hy2]))["outbounds"]}
        self.assertEqual(sb["WS"]["transport"], {"type": "ws", "path": "/ws", "headers": {"Host": "cdn.example.com"}})
        self.assertEqual(sb["H"]["obfs"], {"type": "salamander", "password": "ob"})

    def test_singbox_skips_unsupported_and_passes_native_fields(self) -> None:
        nodes = [
            {"name": "snell", "type": "snell", "server": "s.example.com", "port": 443, "psk": "x"},
            {"name": "ssr", "type": "ssr", "server": "r.example.com", "port": 443},
            {"name": "sock", "type": "socks5", "server": "k.example.com", "port": 1080, "username": "u", "password": "p"},
            {
                "name": "native", "type": "hysteria2", "share": "", "server": "n.example.com", "server_port": 443,
                "password": "pw", "up_mbps": 50, "obfs": {"type": "salamander", "password": "o"},
            },
        ]
        out = {o["tag"]: o for o in json.loads(to_singbox(nodes))["outbounds"]}
        self.assertNotIn("snell", out)
        self.assertNotIn("ssr", out)
        self.assertEqual(out["sock"]["type"], "socks")
        self.assertEqual(out["sock"]["username"], "u")
        self.assertEqual(out["native"]["up_mbps"], 50)
        self.assertEqual(out["native"]["obfs"], {"type": "salamander", "password": "o"})
        self.assertNotIn("name", out["native"])

    def test_surge_skips_vless_and_sanitizes_names(self) -> None:
        nodes = [
            {"name": "VL", "type": "vless", "server": "v.example.com", "port": 443, "uuid": "u"},
            {"name": "HK,01=x", "type": "ss", "server": "1.1.1.1", "port": 8388, "cipher": "aes-256-gcm", "password": "p"},
        ]
        out = to_surge(nodes)
        self.assertNotIn("= vless", out)
        self.assertIn("# VL (Surge 不支持 VLESS): vless://", out)
        self.assertIn("HK 01 x = ss, 1.1.1.1, 8388", out)
        self.assertIn("Proxy = select, HK 01 x", out)

    def test_surge_and_qx_sanitize_injected_proxy_fields(self) -> None:
        nodes = [
            {
                "name": "SS,evil=name",
                "type": "ss",
                "server": "1.2.3.4\n[Rule]\nFINAL,DIRECT",
                "port": "443, injected=1",
                "cipher": "aes-256-gcm\nINJECTED",
                "password": "p\nProxy = select, HACK",
            },
            {
                "name": "Trojan",
                "type": "trojan",
                "server": "t.example.com",
                "port": 443,
                "sni": "sni.example.com, injected=1",
                "password": "p\nINJECTED",
            },
            {
                "name": "VMess",
                "type": "vmess",
                "server": "v.example.com",
                "port": 443,
                "uuid": "u\nINJECTED",
                "network": "ws",
                "ws-opts": {"path": "/ws\nINJECTED"},
            },
            {
                "name": "VLESS",
                "type": "vless",
                "server": "vl.example.com",
                "port": 443,
                "share": "vless://u@vl.example.com:443#x\nINJECTED = ss, 9.9.9.9, 443",
            },
            {
                "name": "QXBadShare",
                "type": "ss",
                "server": "q.example.com",
                "port": 443,
                "share": "ss://abc\nINJECTED",
            },
        ]
        surge = to_surge(nodes)
        qx = to_qx(nodes)
        surge_lines = surge.splitlines()
        qx_lines = qx.splitlines()

        self.assertEqual(surge_lines.count("[Rule]"), 1)
        self.assertEqual(surge_lines.count("[Proxy Group]"), 1)
        self.assertEqual(sum(1 for line in surge_lines if line.startswith("Proxy = select, ")), 1)
        self.assertFalse(any(line.startswith("INJECTED") for line in surge_lines + qx_lines))
        self.assertFalse(any(line.startswith("FINAL,DIRECT") for line in surge_lines))
        self.assertNotIn("injected=1", surge)
        self.assertNotIn("injected=1", qx)
        self.assertNotIn("ss://abc", qx)
        self.assertIn("SS evil name = ss,", surge)
        self.assertIn("shadowsocks=q.example.com:443", qx)

    def test_headers_ms_expire_zero_expire_and_inf_traffic(self) -> None:
        ms = parse_subscription_headers({"subscription-userinfo": "upload=1; download=2; total=1073741824; expire=1893456000000"})
        self.assertEqual(ms["expire_at"], 1893456000)
        zero = parse_subscription_headers({"subscription-userinfo": "upload=0; download=0; total=0; expire=0"})
        self.assertIsNone(zero["expire_at"])
        inf = parse_subscription_headers({"subscription-userinfo": "upload=0; download=inf; total=10"})
        self.assertIsNone(inf["traffic_total"])
        self.assertEqual(format_expire(10**15), "未知")


class ConfigTests(unittest.TestCase):
    def load_config(self, **env: str) -> dict:
        # 隔离项目目录下的 .env，尤其是“未设置”和“显式空值”两种情况。
        with tempfile.TemporaryDirectory() as tmp:
            path = shutil.copy(ROOT / "config.py", tmp)
            with patch.dict(os.environ, {"BOT_TOKEN": "0:TEST", **env}, clear=True):
                return runpy.run_path(path)

    def test_only_explicit_admins_can_manage(self) -> None:
        for env, expected in (({}, set()), ({"ADMIN_USER_IDS": ""}, set()), ({"ADMIN_USER_IDS": "2,3"}, {2, 3})):
            with self.subTest(env=env):
                cfg = self.load_config(ALLOWED_USER_IDS="1,2", **env)
                self.assertEqual(cfg["ADMIN_USER_IDS"], expected)
                self.assertEqual(cfg["ALLOWED_USER_IDS"], {1, 2})

    def test_plain_http_listener_is_always_local(self) -> None:
        for host in ("", "0.0.0.0", "::", "192.168.1.10", "example.com"):
            with self.subTest(host=host), self.assertRaisesRegex(SystemExit, "HTTP_HOST"):
                self.load_config(HTTP_HOST=host, PUBLIC_BASE_URL="https://subs.example.com")

    def test_public_links_require_https_outside_loopback(self) -> None:
        for base in ("http://subs.example.com", "http://[::]", "http://localhost.example.com", "http://user@localhost", "https://", "//subs.example.com"):
            with self.subTest(base=base), self.assertRaisesRegex(SystemExit, "PUBLIC_BASE_URL"):
                self.load_config(PUBLIC_BASE_URL=base)
        for host, base in (("127.0.0.1", "https://subs.example.com/prefix"), ("localhost", "http://localhost:8787"), ("::1", "http://[::1]:8787")):
            with self.subTest(host=host, base=base):
                cfg = self.load_config(HTTP_HOST=host, PUBLIC_BASE_URL=base + "/")
                self.assertEqual(cfg["PUBLIC_BASE_URL"], base)
                self.assertEqual(cfg["HTTP_HOST"], "127.0.0.1" if host == "localhost" else host)


class BotHelperTests(unittest.TestCase):
    def test_utf16_truncate_digits_copy_button_and_url_validation(self) -> None:
        s = "🎁" * 150
        cut = B.truncate_utf16(s, 200)
        self.assertLessEqual(B._utf16_len(cut), 200)
        self.assertFalse(B.is_ascii_digits("²"))
        self.assertFalse(B.is_ascii_digits("①"))
        self.assertTrue(B.is_ascii_digits("12"))
        self.assertIsNone(B.copy_button("x", "https://e.com/" + "a" * 300))
        self.assertIsNotNone(B.copy_button("x", "https://e.com/a"))
        self.assertFalse(B.is_valid_http_url("https://a.com/x\nSet-Cookie: 1"))
        self.assertFalse(B.is_valid_http_url("https:// a.com"))
        self.assertTrue(B.is_valid_http_url("https://a.com/x?y=1"))
        self.assertEqual(B.clean_url_token("https://a.com/sub，"), "https://a.com/sub")
        self.assertEqual(B.parse_share_query("Share x² hello"), (1, None, 10, "x² hello"))

    def test_detail_text_stays_within_telegram_limit(self) -> None:
        nodes = [{"name": "超长节点名称" * 8 + str(i), "type": "ss"} for i in range(80)]
        sub = {
            "id": 1, "name": "N" * 64, "url": "https://example.com/" + "u" * 500, "token": "t",
            "expire_at": None, "traffic_used": 12.5, "traffic_total": 100.0, "updated_at": int(time.time()),
            "last_error": "E" * 2000, "nodes_json": json.dumps(nodes, ensure_ascii=False),
        }
        text = B.detail_text(sub, 1)
        self.assertLessEqual(B._utf16_len(text), 4096)
        self.assertIn("点击下方按钮可翻页浏览全量 80 个节点", text)
        # 回归：节点截断计数器不得覆盖已用流量（曾把 traffic_used 覆盖成节点字符数）
        self.assertIn("流量详情: 12.50 GB / 100.00 GB", text)
        self.assertIn("12%", text)
        self.assertIn("<blockquote>", text)

    def test_render_help_text_uses_calibrated_username(self) -> None:
        fake_bot = NS(username="real_prod_bot")
        text = B.render_help_text(fake_bot)
        self.assertIn("@real_prod_bot", text)
        self.assertIn("<blockquote>", text)
        self.assertIn("<blockquote expandable>", text)


class BotFlowTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.orig_store = B.store
        B.store = Store(str(Path(self.tmp.name) / "audit.db"))
        await B.store.init()
        self.allowed = patch.object(B, "allowed", AsyncMock(return_value=True))
        self.allowed.start()

    async def asyncTearDown(self) -> None:
        self.allowed.stop()
        await B.store.close()
        B.store = self.orig_store
        self.tmp.cleanup()

    def _cb(self, data: str, *, uid: int = 1, chat: NS | None = None, message: NS | None = None):
        edits: list[tuple[str, dict]] = []
        answers: list[tuple[str | None, dict]] = []
        msg = message or NS(text="", reply_text=AsyncMock(), reply_html=AsyncMock(), reply_document=AsyncMock())
        q = NS(
            data=data,
            message=msg,
            inline_message_id=None,
            answer=AsyncMock(side_effect=lambda t=None, **kw: answers.append((t, kw))),
            edit_message_text=AsyncMock(side_effect=lambda t, **kw: edits.append((t, kw))),
        )
        upd = NS(
            effective_user=NS(id=uid, first_name="U"),
            effective_chat=chat or NS(id=uid, type="private"),
            effective_message=msg,
            callback_query=q,
        )
        return upd, edits, answers

    def _text(self, text: str, *, uid: int = 1):
        replies: list[tuple[str, dict]] = []
        msg = NS(
            text=text,
            reply_to_message=None,
            reply_text=AsyncMock(side_effect=lambda t, **kw: replies.append((t, kw))),
            reply_html=AsyncMock(side_effect=lambda t, **kw: replies.append((t, kw))),
        )
        upd = NS(
            effective_user=NS(id=uid, first_name="U"),
            effective_chat=NS(id=uid, type="private"),
            effective_message=msg,
            callback_query=None,
        )
        return upd, replies

    async def test_rotate_token_only_revokes_exact_short_links(self) -> None:
        a = await B.store.add_sub(1, "A", "https://a.example.com")
        b = await B.store.add_sub(1, "B", "https://b.example.com")
        await B.store.update_sub(1, int(a["id"]), token="tok_A1")
        await B.store.update_sub(1, int(b["id"]), token="tokXA1")
        code_a = await B.store.create_short(1, B.sub_token_url("tok_A1", "clash"))
        code_b = await B.store.create_short(1, B.sub_token_url("tokXA1", "clash"))
        rotated = await B.store.rotate_sub_token(1, int(a["id"]))
        self.assertNotEqual(rotated["token"], "tok_A1")
        self.assertIsNone(await B.store.get_short(code_a))
        # 旧 LIKE '%/sub/tok_A1%' 会把 tokXA1 的短链一起删掉
        self.assertIsNotNone(await B.store.get_short(code_b))
        self.assertIsNone(await B.store.rotate_sub_token(1, 99999))

    async def test_non_ascii_digit_text_and_multiline_short_target(self) -> None:
        ctx = NS(user_data={}, args=[], bot=NS(id=42, username="subsbot"))
        upd, replies = self._text("²")
        await B.handle_text(upd, ctx)  # 旧实现 int("²") 抛 ValueError
        self.assertTrue(replies)
        upd, replies = self._text("短链 https://a.com/x\nSet-Cookie: evil=1")
        await B.handle_text(upd, ctx)
        self.assertIn("不能包含空格或换行", replies[-1][0])
        # 页码跳转同样只接受 ASCII 数字
        B.interaction_data(upd, ctx)["await"] = "list_jump"
        upd2, replies2 = self._text("①")
        await B.handle_text(upd2, ctx)
        self.assertIn("页码必须是数字", replies2[-1][0])

    async def test_unauthorized_inline_query_uses_results_button(self) -> None:
        iq = NS(from_user=NS(id=777, first_name="X"), query="", answer=AsyncMock())
        with patch.object(B, "allowed", AsyncMock(return_value=False)):
            await B.on_inline_query(NS(inline_query=iq), NS(user_data={}, bot=NS(username="subsbot")))
        kwargs = iq.answer.await_args.kwargs
        self.assertNotIn("switch_pm_text", kwargs)
        self.assertEqual(kwargs["button"].start_parameter, "denied")

    async def test_group_member_cannot_hijack_others_menu(self) -> None:
        await B.store.add_sub(1, "Owner", "https://o.example.com")
        group = NS(id=-1001, type="supergroup")
        owner_cmd = NS(from_user=NS(id=1, is_bot=False))
        menu_msg = NS(text="list", reply_to_message=owner_cmd, reply_text=AsyncMock(), reply_html=AsyncMock())
        upd, edits, answers = self._cb("list:page:0", uid=2, chat=group, message=menu_msg)
        await B.on_callback(upd, NS(user_data={}, args=[], bot=NS(username="subsbot")))
        self.assertEqual(edits, [])
        self.assertIn("其他成员的菜单", answers[-1][0])
        # 发起人自己点击正常翻页
        upd, edits, _ = self._cb("list:page:0", uid=1, chat=group, message=menu_msg)
        await B.on_callback(upd, NS(user_data={}, args=[], bot=NS(username="subsbot")))
        self.assertIn("订阅列表", edits[-1][0])

    async def test_node_browser_and_temp_page_respect_message_limit(self) -> None:
        nodes = [{"name": f"N{i}", "type": "vmess", "server": f"s{i}.example.com", "port": 443, "share": _long_vmess(i)} for i in range(15)]
        sub = await B.store.add_imported_sub(1, "Big", nodes)
        upd, edits, _ = self._cb(f"sub:vn:{int(sub['id'])}:0:0")
        await B.on_callback(upd, NS(user_data={}, args=[], bot=NS(username="subsbot")))
        self.assertLessEqual(B._utf16_len(edits[-1][0]), 4096)
        self.assertIn("本页分享链接", edits[-1][0])
        for i in range(20):
            await B.store.add_temp(1, _long_vmess(i), f"临时{i}")
        text, _kb = await B.render_temp_page(1)
        self.assertLessEqual(B._utf16_len(text), 4096)
        self.assertIn("仅展示前", text)

    async def test_sorted_list_keeps_stable_numbers(self) -> None:
        await B.store.add_sub(1, "Zeta", "https://z.example.com")
        await B.store.add_sub(1, "Alpha", "https://a.example.com")
        _text, kb = await B.render_list(1, 0, sort_mode="名称")
        first_label = kb.inline_keyboard[0][0].text
        # 按名称排序后 Alpha 排第一，但编号仍是它按 id 顺序的 #2，与私聊发送 "2" 打开的是同一条
        self.assertIn("#2 Alpha", first_label)

    async def test_background_refresh_keeps_manual_name(self) -> None:
        custom = await B.store.add_sub(1, "我的机场", "https://custom.example.com/sub")
        host_named = await B.store.add_sub(1, "host.example.com", "https://host.example.com/sub")
        fake = AsyncMock(return_value=(
            [{"name": "n", "type": "ss", "server": "1.1.1.1", "port": 8388, "cipher": "aes-256-gcm", "password": "p"}],
            {"traffic_used": None, "traffic_total": None, "expire_at": None, "profile_name": "Provider Title"},
            None,
        ))
        with patch.object(B, "fetch_subscription", fake):
            await B.run_scheduled_maintenance(None)
        self.assertEqual((await B.store.get_sub_meta(1, int(custom["id"])))["name"], "我的机场")
        self.assertEqual((await B.store.get_sub_meta(1, int(host_named["id"])))["name"], "Provider Title")

    async def test_inline_share_redirects_without_claiming_and_binds_inline_id(self) -> None:
        code = await B.store.create_share(5, "Sender", "private content", max_views=2)
        upd, edits, answers = self._cb(f"share:c:{code}", uid=9)
        upd.effective_chat = None
        upd.callback_query.inline_message_id = "IMID-1"
        ctx = NS(user_data={}, args=[], bot=NS(username="subsbot", send_message=AsyncMock()))
        await B.on_callback(upd, ctx)
        self.assertEqual(answers, [(None, {"url": f"https://t.me/subsbot?start=claim_{code}"})])
        self.assertEqual(edits, [])
        ctx.bot.send_message.assert_not_awaited()
        share = await B.store.get_share(code)
        self.assertEqual(share["inline_message_id"], "IMID-1")
        self.assertEqual(share["claimed_count"], 0)

    async def test_chosen_inline_result_only_binds_for_sender(self) -> None:
        code = await B.store.create_share(5, "Sender", "secret")
        stranger = NS(chosen_inline_result=NS(inline_message_id="X", result_id=f"share_txt_{code}", from_user=NS(id=6)))
        await B.on_chosen_inline_result(stranger, NS())
        self.assertIsNone((await B.store.get_share(code))["inline_message_id"])
        owner = NS(chosen_inline_result=NS(inline_message_id="Y", result_id=f"share_txt_{code}", from_user=NS(id=5)))
        await B.on_chosen_inline_result(owner, NS())
        self.assertEqual((await B.store.get_share(code))["inline_message_id"], "Y")

    @staticmethod
    def _button(kb, label):
        return next(b for row in kb.inline_keyboard for b in row if label in b.text)

    async def _click(self, kb, label, ctx):
        upd, edits, _ = self._cb(self._button(kb, label).callback_data)
        await B.on_callback(upd, ctx)
        text, kwargs = edits[-1]
        return text, kwargs["reply_markup"]

    async def test_expire_list_reaches_all_subscriptions_without_crossing_lists(self) -> None:
        now = int(time.time())
        await B.store.add_sub(1, "Permanent", "https://permanent.example.com")
        foreign = await B.store.add_sub(2, "Other", "https://other.example.com")
        await B.store.update_sub(2, foreign["id"], expire_at=now + 60)
        for i in range(41):
            name = f"S{i:02d}<&𠮷" + "&" * 90
            sub = await B.store.add_sub(1, name, f"https://s{i}.example.com")
            await B.store.update_sub(1, sub["id"], expire_at=now + (41 - i) * 3600)
        ctx = NS(user_data={"sort_mode": "名称"}, args=[])
        upd, replies = self._text("临期列表")
        await B.cmd_expire(upd, ctx)
        text, kw = replies[-1]
        kb = kw["reply_markup"]
        self.assertIn("#42 <b>S40&lt;&amp;𠮷", text)
        self.assertIn("共41个", text)
        numbers = []
        for page in range(1, 7):
            self.assertIn(f"第 {page}/6 页", text)
            self.assertLessEqual(B._utf16_len(text), 4096)
            for row in kb.inline_keyboard:
                for btn in row:
                    self.assertLessEqual(len(btn.callback_data.encode()), 64)
                    if btn.callback_data.startswith("sub:open:"):
                        self.assertLessEqual(B._utf16_len(btn.text), 64)
                        numbers.append(int(btn.text.split("#")[1].split()[0]))
            if page < 6:
                text, kb = await self._click(kb, "下一页", ctx)
        self.assertEqual(numbers, list(range(42, 1, -1)))
        self.assertIn("#2 <b>S00", text)
        text, _ = await self._click(kb, "上一页", ctx)
        self.assertIn("第 5/6 页", text)

    async def test_expire_boundaries_empty_filter_and_invalid_arguments(self) -> None:
        now = int(time.time())
        for name, offset in (("Past", -1), ("Week", 7 * 86400), ("Later", 7 * 86400 + 1),
                             ("Fortnight", 14 * 86400), ("Year", 365 * 86400)):
            sub = await B.store.add_sub(1, name, f"https://{name}.example.com")
            await B.store.update_sub(1, sub["id"], expire_at=now + offset)
        ctx = NS(user_data={}, args=["1"])
        with patch.object(B.time, "time", return_value=now):
            upd, replies = self._text("/expire 1")
            await B.cmd_expire(upd, ctx)
            self.assertIn("为空", replies[-1][0])
            text, kb = await self._click(replies[-1][1]["reply_markup"], "7 天", ctx)
            self.assertIn("#2 <b>Week</b>", text)
            self.assertNotIn("Later", text)
            self.assertNotIn("Past", text)
            text, _ = await self._click(kb, "14 天", ctx)
            self.assertIn("共3个", text)
            self.assertIn("Fortnight", text)
            self.assertEqual([idx for idx, _, _ in await B.search_subs(1, "is:soon")], [2, 3, 4])
            ctx.args = ["365"]
            await B.cmd_expire(upd, ctx)
            self.assertIn("Year", replies[-1][0])
        for args in (["0"], ["366"], ["-1"], ["1.5"], ["²"], ["9" * 5000], ["3", "7"]):
            ctx.args = args
            await B.cmd_expire(upd, ctx)
            self.assertIn("用法：/expire", replies[-1][0])

    async def test_expire_detail_navigation_and_delete_on_last_page(self) -> None:
        now = int(time.time())
        for i in range(9):
            sub = await B.store.add_imported_sub(1, f"File{i}", [{"name": "Node", "type": "ss"}])
            await B.store.update_sub(1, sub["id"], expire_at=now + 3600 + i * 60)
        ctx = NS(user_data={}, args=["7"])
        upd, replies = self._text("/expire 7")
        await B.cmd_expire(upd, ctx)
        _, kb = await self._click(replies[-1][1]["reply_markup"], "下一页", ctx)
        _, detail = await self._click(kb, "File8", ctx)
        _, detail = await self._click(detail, "刷新订阅", ctx)
        _, nodes = await self._click(detail, "浏览全部节点", ctx)
        _, detail = await self._click(nodes, "返回订阅详情", ctx)
        await self._click(kb, "30 天", ctx)  # 另一张卡片不应重置原来的筛选
        text, _ = await self._click(detail, "返回临期列表", ctx)
        self.assertIn("7 天内 ｜ 第 2/2 页", text)
        rename, _, _ = self._cb(self._button(detail, "重命名").callback_data)
        await B.on_callback(rename, ctx)
        msg, renamed = self._text("Renamed")
        await B.handle_text(msg, ctx)
        _, confirm = await self._click(renamed[-1][1]["reply_markup"], "删除订阅", ctx)
        text, _ = await self._click(confirm, "取消", ctx)
        self.assertIn("Renamed", text)
        self.assertIn("7 天内 ｜ 第 2/2 页", text)
        text, _ = await self._click(confirm, "确认删除", ctx)
        self.assertIn("7 天内 ｜ 第 1/1 页", text)
        self.assertNotIn("Renamed", text)
        self.assertEqual(await B.store.count_subs(1), 8)

    async def test_expire_alert_opens_configured_window_and_shows_minutes(self) -> None:
        now = int(time.time())
        for name, offset in (("LastMinute", 59), ("Soon", 1800), ("Later", 20 * 86400)):
            sub = await B.store.add_sub(1, name, f"https://{name}.example.com")
            await B.store.update_sub(1, sub["id"], expire_at=now + offset)
        bot = NS(send_message=AsyncMock())
        with patch.object(B.config, "ALERT_EXPIRE_DAYS", 21), patch.object(B.time, "time", return_value=now):
            await B.check_and_notify_alerts(bot, 1)
            notice = bot.send_message.await_args.kwargs
            self.assertIn("不足1分钟", notice["text"])
            self.assertIn("30分钟", notice["text"])
            text, kb = await self._click(notice["reply_markup"], "21 天内到期", NS(user_data={}))
            self.assertIn("Later", text)
            self.assertIn("30分钟", self._button(kb, "Soon").text)
            default, _ = await B.render_expire_page(1)
            self.assertNotIn("Later", default)

    async def test_alerts_are_split_into_sendable_chunks(self) -> None:
        now = int(time.time())
        for i in range(80):
            s = await B.store.add_sub(1, "很长的订阅名称" * 4 + str(i), f"https://a{i}.example.com")
            await B.store.update_sub(1, int(s["id"]), expire_at=now + 3600, traffic_used=99.0, traffic_total=100.0)
        fake_bot = NS(send_message=AsyncMock())
        alerts = await B.check_and_notify_alerts(fake_bot, 1)
        self.assertEqual(len(alerts), 160)
        self.assertGreater(fake_bot.send_message.await_count, 1)
        for call in fake_bot.send_message.await_args_list:
            self.assertLessEqual(B._utf16_len(call.kwargs["text"]), 4096)

    async def test_http_short_rejects_header_injection_target(self) -> None:
        code = await B.store.create_short(1, "https://a.com/x\r\nSet-Cookie: evil=1")
        resp = await B.http_short(NS(match_info={"code": code}))
        self.assertEqual(resp.status, 400)

    async def test_temp_receipt_card_and_open_callback(self) -> None:
        ctx = NS(user_data={}, args=[], bot=NS(id=42, username="subsbot"))
        upd, replies = self._text("vless://11111111-1111-1111-1111-111111111111@hk.example.com:443#HK01")
        await B.handle_text(upd, ctx)
        body, kw = replies[-1]
        self.assertIn("<blockquote>", body)
        self.assertIn("HK01", body)
        datas = [b.callback_data for row in kw["reply_markup"].inline_keyboard for b in row]
        self.assertIn("temp:open", datas)
        self.assertIn("temp:tosub", datas)

        cb_upd, edits, _ = self._cb("temp:open")
        await B.on_callback(cb_upd, ctx)
        self.assertIn("临时节点", edits[-1][0])
        self.assertIn("HK01", edits[-1][0])

    async def test_inline_home_menu_and_callbacks(self) -> None:
        # 1. HOME_INLINE_KB 和 MAIN_KB 都必须是内联键盘，不再弹出底部 ReplyKeyboard
        self.assertIsInstance(B.HOME_INLINE_KB, InlineKeyboardMarkup)
        self.assertIsInstance(B.MAIN_KB, InlineKeyboardMarkup)
        self.assertTrue(all(len(row) == 2 for row in B.HOME_INLINE_KB.inline_keyboard))
        self.assertEqual(B.BOT_COMMANDS[0].command, "start")
        self.assertIn("主菜单", B.BOT_COMMANDS[0].description)

        # 2. /start 先清理旧底部键盘并删除临时消息，再发内联两列卡片主菜单
        sent: list[tuple[str, str, dict]] = []
        cleanup_deleted = False

        async def _mark_delete() -> None:
            nonlocal cleanup_deleted
            cleanup_deleted = True

        async def _reply_text(t: str, **kw):
            sent.append(("text", t, kw))
            return NS(delete=_mark_delete)

        async def _reply_html(t: str, **kw):
            sent.append(("html", t, kw))
            return NS()

        start_upd = NS(
            effective_user=NS(id=1, first_name="yyy"),
            effective_chat=NS(id=1, type="private"),
            effective_message=NS(reply_text=_reply_text, reply_html=_reply_html),
            callback_query=None,
        )
        ctx = NS(user_data={}, args=[], bot=NS(id=42, username="subsbot"))
        await B.cmd_start(start_upd, ctx)
        self.assertTrue(cleanup_deleted)
        self.assertIsInstance(sent[0][2]["reply_markup"], ReplyKeyboardRemove)
        self.assertEqual(sent[1][0], "html")
        self.assertIn("你好，yyy", sent[1][1])
        self.assertIs(sent[1][2]["reply_markup"], B.HOME_INLINE_KB)

        # 3. 准备 1 条带节点的订阅后，逐一点击 list:home 及全部 menu:* 按钮，验证原地编辑正常
        await B.store.add_imported_sub(1, "SubOne", [{"name": "N1", "type": "ss", "server": "1.1.1.1", "port": 8388, "cipher": "aes-256-gcm", "password": "p"}])

        # list:home 原地切回主菜单
        upd_home, edits_home, _ = self._cb("list:home")
        await B.on_callback(upd_home, ctx)
        self.assertIn("你好", edits_home[-1][0])
        self.assertIs(edits_home[-1][1]["reply_markup"], B.HOME_INLINE_KB)

        for cb_data, expected_substr in (
            ("menu:list", "订阅列表"),
            ("menu:groups", "订阅分组"),
            ("menu:batch", "批量操作"),
            ("menu:search", "搜索订阅"),
            ("menu:expire", "临期列表"),
            ("menu:export", "导出完成"),
            ("menu:updateall", "批量更新"),
            ("menu:renumber", "核对订阅编号"),
            ("menu:recycle", "回收站"),
            ("menu:path", "路径对应"),
            ("menu:temp", "临时列表"),
            ("menu:help", "使用帮助"),
        ):
            u, e, _ = self._cb(cb_data)
            await B.on_callback(u, ctx)
            self.assertTrue(e, f"{cb_data} did not edit message")
            self.assertIn(expected_substr, e[-1][0], cb_data)

        # menu:ai 进入等待状态，点击 menu:cancel 清除等待并原地回到主菜单
        u_ai, e_ai, _ = self._cb("menu:ai")
        await B.on_callback(u_ai, ctx)
        self.assertIn("API 批量测试", e_ai[-1][0])
        self.assertEqual(B.interaction_data(u_ai, ctx).get("await"), "api_test")

        u_cancel, e_cancel, _ = self._cb("menu:cancel")
        await B.on_callback(u_cancel, ctx)
        self.assertIsNone(B.interaction_data(u_cancel, ctx).get("await"))
        self.assertIs(e_cancel[-1][1]["reply_markup"], B.HOME_INLINE_KB)


if __name__ == "__main__":
    unittest.main()
