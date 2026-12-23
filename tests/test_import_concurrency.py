"""Atomic de-duplication for concurrent remote and uploaded subscription imports."""
from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("BOT_TOKEN", "0:TEST")
os.environ.setdefault("ALLOWED_USER_IDS", "1,2")
os.environ.setdefault("ADMIN_USER_IDS", "")

import bot as B  # noqa: E402
from db import Store  # noqa: E402


class ImportConcurrencyTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="subs-import-race-")
        self.path = str(Path(self.tmp.name) / "imports.db")
        self.first = Store(self.path)
        self.second = Store(self.path)
        await self.first.init()
        await self.second.init()
        self.old_store = B.store
        self.old_allowed = B.allowed
        B.store = self.first

        async def allowed(_user_id: int) -> bool:
            return True

        B.allowed = allowed

    async def asyncTearDown(self) -> None:
        await self.first.close()
        await self.second.close()
        B.store = self.old_store
        B.allowed = self.old_allowed
        self.tmp.cleanup()

    async def test_remote_url_imports_are_atomic_across_store_connections(self) -> None:
        url = "https://provider.example/sub"
        inputs = [self.first, self.second] * 20
        results = await asyncio.gather(*(
            store.add_or_get_sub(1, "Provider", url + ("/" if i % 2 else ""))
            for i, store in enumerate(inputs)
        ))
        rows = await self.first.list_subs_meta(1)
        self.assertEqual(len(rows), 1)
        self.assertEqual({int(row["id"]) for row, _ in results}, {int(rows[0]["id"])})
        self.assertEqual(sum(created for _, created in results), 1)
        self.assertEqual(rows[0]["url"], url)

        other_user, created = await self.second.add_or_get_sub(2, "Provider", url)
        self.assertTrue(created)
        self.assertNotEqual(other_user["id"], rows[0]["id"])
        self.assertEqual(await self.first.count_subs(1), 1)
        self.assertEqual(await self.first.count_subs(2), 1)

    async def test_uploaded_file_reimports_update_one_row_and_keep_token(self) -> None:
        store_cycle = [self.first, self.second] * 12
        nodes = [
            [{"name": f"version-{i}", "type": "ss", "server": f"n{i}.example", "port": 443}]
            for i in range(len(store_cycle))
        ]
        imported = await asyncio.gather(*(
            store.upsert_imported_sub(1, "config", value)
            for store, value in zip(store_cycle, nodes)
        ))
        rows = [row for row in await self.first.list_subs_meta(1) if row["url"].startswith("uploaded://")]
        self.assertEqual(len(rows), 1)
        self.assertEqual({int(row["id"]) for row, _ in imported}, {int(rows[0]["id"])})
        self.assertEqual(sum(created for _, created in imported), 1)

        token_before = rows[0]["token"]
        updated, created = await self.second.upsert_imported_sub(
            1, "config", [{"name": "final", "type": "ss", "server": "final.example", "port": 443}]
        )
        self.assertFalse(created)
        self.assertEqual(updated["token"], token_before)
        self.assertEqual(updated["node_count"], 1)
        self.assertEqual(json.loads(updated["nodes_json"])[0]["name"], "final")
        independent, independent_created = await self.second.upsert_imported_sub(2, "config", [])
        self.assertTrue(independent_created)
        self.assertNotEqual(independent["id"], updated["id"])

    async def test_legacy_duplicate_rows_are_preserved_and_import_reuses_oldest_token(self) -> None:
        now = int(time.time())
        async with self.first.connection() as db:
            await db.execute(
                """INSERT INTO subscriptions
                   (user_id,name,url,token,nodes_json,node_count,created_at,updated_at)
                   VALUES(1,'legacy-a','https://legacy.example/sub/','legacy-token-a','[]',0,?,?)""",
                (now, now),
            )
            await db.execute(
                """INSERT INTO subscriptions
                   (user_id,name,url,token,nodes_json,node_count,created_at,updated_at)
                   VALUES(1,'legacy-b','https://legacy.example/sub','legacy-token-b','[]',0,?,?)""",
                (now + 1, now + 1),
            )
            await db.commit()

        await self.second.close()
        self.second = Store(self.path)
        await self.second.init()
        row, created = await self.second.add_or_get_sub(
            1, "new-name", "https://legacy.example/sub/"
        )
        self.assertFalse(created)
        self.assertEqual(row["token"], "legacy-token-a")
        legacy_rows = [
            item for item in await self.first.list_subs_meta(1)
            if item["url"].rstrip("/") == "https://legacy.example/sub"
        ]
        self.assertEqual(len(legacy_rows), 2)
        self.assertEqual({item["token"] for item in legacy_rows}, {"legacy-token-a", "legacy-token-b"})

    async def test_concurrent_text_import_creates_one_subscription(self) -> None:
        class Message:
            text = "https://concurrent.example/sub"
            reply_to_message = None

            def __init__(self) -> None:
                self.replies: list[str] = []

            async def reply_html(self, text: str, **_kwargs) -> None:
                self.replies.append(text)

        async def fake_fetch(_url: str):
            await asyncio.sleep(0.01)
            return [{"name": "one", "type": "ss", "server": "n.example", "port": 443}], {}, None

        updates = [
            SimpleNamespace(
                effective_user=SimpleNamespace(id=1),
                effective_chat=SimpleNamespace(id=100 + i, type="private"),
                effective_message=Message(),
                callback_query=None,
            )
            for i in range(2)
        ]
        context = SimpleNamespace(user_data={}, args=[], bot=SimpleNamespace(id=999, username="smoke_bot"))
        with patch.object(B, "fetch_subscription", side_effect=fake_fetch):
            await asyncio.gather(*(B.handle_text(update, context) for update in updates))
        rows = await self.first.list_subs_meta(1)
        self.assertEqual(len(rows), 1)
        self.assertTrue(all(update.effective_message.replies for update in updates))


    async def test_concurrent_document_import_updates_one_uploaded_row(self) -> None:
        class Status:
            def __init__(self, message: "Message") -> None:
                self.message = message

            async def edit_text(self, text: str, **_kwargs) -> None:
                self.message.replies.append(text)

        class Message:
            def __init__(self, node_name: str) -> None:
                uri = f"vless://11111111-1111-1111-1111-111111111111@example.invalid:443#{node_name}"
                self.document = SimpleNamespace(
                    file_name="config.txt", file_size=len(uri), file_id=node_name
                )
                self.replies: list[str] = []

            async def reply_text(self, text: str, **_kwargs) -> Status:
                self.replies.append(text)
                return Status(self)

            async def reply_html(self, text: str, **_kwargs) -> None:
                self.replies.append(text)

            async def edit_text(self, text: str, **_kwargs) -> None:
                self.replies.append(text)

        async def get_file(file_id: str):
            raw = (
                f"vless://11111111-1111-1111-1111-111111111111@example.invalid:443#{file_id}"
            ).encode()
            return SimpleNamespace(
                download_as_bytearray=AsyncMock(return_value=bytearray(raw))
            )

        updates = [
            SimpleNamespace(
                effective_user=SimpleNamespace(id=1),
                effective_chat=SimpleNamespace(id=100 + i, type="private"),
                effective_message=Message(f"node-{i}"),
                callback_query=None,
            )
            for i in range(2)
        ]
        context = SimpleNamespace(
            bot=SimpleNamespace(get_file=AsyncMock(side_effect=get_file)),
            user_data={},
            args=[],
        )
        await asyncio.gather(*(B.handle_document(update, context) for update in updates))

        rows = [
            row for row in await self.first.list_subs_meta(1)
            if row["url"].startswith("uploaded://")
        ]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["name"], "config")
        self.assertEqual(rows[0]["node_count"], 1)
        self.assertTrue(all(update.effective_message.replies for update in updates))

    async def test_explicit_name_is_not_overwritten_on_first_refresh(self) -> None:
        class Message:
            text = "我的机场|https://named.example/sub"
            reply_to_message = None

            def __init__(self) -> None:
                self.replies: list[str] = []

            async def reply_html(self, text: str, **_kwargs) -> None:
                self.replies.append(text)

        update = SimpleNamespace(
            effective_user=SimpleNamespace(id=1),
            effective_chat=SimpleNamespace(id=100, type="private"),
            effective_message=Message(),
            callback_query=None,
        )
        context = SimpleNamespace(user_data={}, args=[], bot=SimpleNamespace(id=999, username="smoke_bot"))
        fetched = (
            [{"name": "n", "type": "ss", "server": "n.example", "port": 443}],
            {"traffic_used": None, "traffic_total": None, "expire_at": None, "profile_name": "Provider Title"},
            None,
        )
        with patch.object(B, "fetch_subscription", AsyncMock(return_value=fetched)):
            await B.handle_text(update, context)

        rows = await self.first.list_subs_meta(1)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["name"], "我的机场")
        self.assertTrue(update.effective_message.replies)


if __name__ == "__main__":
    unittest.main()
