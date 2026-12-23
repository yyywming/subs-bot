"""M2/M3 refresh consistency and cache-preservation regression tests."""
from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("BOT_TOKEN", "0:TEST")
os.environ.setdefault("ALLOWED_USER_IDS", "1")
os.environ.setdefault("ADMIN_USER_IDS", "")

import bot as B  # noqa: E402
from db import Store, nodes_of  # noqa: E402


class RefreshConsistencyTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="subs-refresh-")
        self.original_store = B.store
        B.store = Store(str(Path(self.temp.name) / "refresh.db"))

    async def asyncTearDown(self) -> None:
        await B.store.close()
        B.store = self.original_store
        self.temp.cleanup()

    async def _seed(self, url: str = "https://old.example/sub") -> dict:
        sub = await B.store.add_sub(1, "airport", url)
        await B.store.update_sub(
            1,
            int(sub["id"]),
            nodes_json=json.dumps([
                {"name": "cached", "type": "ss", "server": "cached.example", "port": 443}
            ]),
            node_count=1,
            traffic_used=12.5,
            traffic_total=100.0,
            expire_at=int(time.time()) + 86400,
            last_error=None,
        )
        return await B.store.get_sub(1, int(sub["id"]))

    async def test_failure_and_zero_nodes_keep_all_valid_cache(self) -> None:
        sub = await self._seed()
        cached = nodes_of(sub)
        cached_traffic = (sub["traffic_used"], sub["traffic_total"], sub["expire_at"])

        async def failed(_url):
            return [], {
                "traffic_used": None,
                "traffic_total": None,
                "expire_at": None,
                "profile_name": None,
            }, "timeout"

        async def empty(_url):
            return [], {
                "traffic_used": None,
                "traffic_total": None,
                "expire_at": None,
                "profile_name": None,
            }, None

        with patch.object(B, "fetch_subscription", side_effect=failed):
            first = await B.refresh_sub(1, sub)
        row = await B.store.get_sub(1, int(sub["id"]))
        self.assertEqual(nodes_of(row), cached)
        self.assertEqual((row["traffic_used"], row["traffic_total"], row["expire_at"]), cached_traffic)
        self.assertEqual(row["last_error"], "timeout")
        self.assertEqual(first["last_error"], "timeout")

        with patch.object(B, "fetch_subscription", side_effect=empty):
            second = await B.refresh_sub(1, row)
        row = await B.store.get_sub(1, int(sub["id"]))
        self.assertEqual(nodes_of(row), cached)
        self.assertEqual((row["traffic_used"], row["traffic_total"], row["expire_at"]), cached_traffic)
        self.assertEqual(row["last_error"], "订阅中未解析出任何节点")
        self.assertEqual(second["last_error"], "订阅中未解析出任何节点")

    async def test_same_subscription_refreshes_are_serial_and_last_call_wins(self) -> None:
        snapshot = await self._seed()
        entered = asyncio.Event()
        release = asyncio.Event()
        calls: list[str] = []
        active = 0
        peak = 0

        async def fetched(url):
            nonlocal active, peak
            calls.append(url)
            active += 1
            peak = max(peak, active)
            entered.set()
            await release.wait()
            active -= 1
            name = "first-response" if len(calls) == 1 else "second-response"
            return [{"name": name, "type": "ss", "server": name, "port": 443}], {
                "traffic_used": float(len(calls)),
                "traffic_total": 100.0,
                "expire_at": int(time.time()) + 3600,
                "profile_name": None,
            }, None

        with patch.object(B, "fetch_subscription", side_effect=fetched):
            first = asyncio.create_task(B.refresh_sub(1, snapshot, meta_only=True))
            await entered.wait()
            second = asyncio.create_task(B.refresh_sub(1, snapshot, meta_only=True))
            await asyncio.sleep(0)
            self.assertEqual(len(calls), 1)
            release.set()
            await asyncio.gather(first, second)

        row = await B.store.get_sub(1, int(snapshot["id"]))
        self.assertEqual(peak, 1)
        self.assertEqual(calls, [snapshot["url"], snapshot["url"]])
        self.assertEqual(nodes_of(row)[0]["name"], "second-response")
        self.assertEqual(row["traffic_used"], 2.0)
        self.assertIsNone(row["last_error"])

    async def test_url_change_during_fetch_discards_old_response(self) -> None:
        snapshot = await self._seed()
        entered = asyncio.Event()
        release = asyncio.Event()

        async def old_fetch(url):
            self.assertEqual(url, snapshot["url"])
            entered.set()
            await release.wait()
            return [{"name": "old-response", "type": "ss", "server": "old.example", "port": 443}], {
                "traffic_used": 1.0,
                "traffic_total": 2.0,
                "expire_at": int(time.time()) + 10,
                "profile_name": None,
            }, None

        with patch.object(B, "fetch_subscription", side_effect=old_fetch):
            task = asyncio.create_task(B.refresh_sub(1, snapshot))
            await entered.wait()
            await B.store.update_sub(
                1, int(snapshot["id"]), url="https://new.example/sub", last_error=None
            )
            release.set()
            returned = await task

        row = await B.store.get_sub(1, int(snapshot["id"]))
        self.assertEqual(row["url"], "https://new.example/sub")
        self.assertEqual(nodes_of(row), nodes_of(snapshot))
        self.assertEqual(row["traffic_used"], snapshot["traffic_used"])
        self.assertEqual(row["traffic_total"], snapshot["traffic_total"])
        self.assertEqual(row["expire_at"], snapshot["expire_at"])
        self.assertEqual(returned["url"], "https://new.example/sub")
        self.assertNotEqual(nodes_of(row)[0]["name"], "old-response")


if __name__ == "__main__":
    unittest.main()
