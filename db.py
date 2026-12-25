from __future__ import annotations

import asyncio
import json
import logging
import math
import secrets
import time
from collections.abc import Collection, Iterator
from contextlib import asynccontextmanager
from itertools import islice
from typing import Any, AsyncIterator

import aiosqlite

from config import DB_PATH, TG_USER_ID_MAX

log = logging.getLogger("subs-bot.db")

# meta 表里的一次性迁移标记位
_BACKFILL_FLAG = "node_count_backfilled_v1"

# 瘦查询列：subscriptions 的全部列减去 nodes_json。
# 显式写死而不是 SELECT * —— 巨型订阅的 nodes_json 单行可达数十 MB，
# 列表页/更新流程只需要元信息，把它读出来纯属浪费（实测 83.6MB / 293ms）。
# 节点数由维护型 node_count 列给出，不再靠解析 JSON。
_META_COLS = (
    "id, user_id, name, url, token, expire_at, traffic_used, "
    "traffic_total, node_count, last_error, created_at, updated_at, group_id"
)

# 回收站列表同理：只显示名字，没必要把已删订阅的节点也拖出来
_DELETED_META_COLS = (
    "id, user_id, name, url, token, expire_at, traffic_used, "
    "traffic_total, node_count, last_error, created_at, deleted_at, group_id"
)


def _normalize_subscription_url(url: str) -> str:
    """Normalize only the trailing slash for remote subscription identity."""
    value = str(url or "").strip()
    if value.startswith("uploaded://"):
        return value
    return value.rstrip("/")


SCHEMA = """
CREATE TABLE IF NOT EXISTS subscription_groups (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    name TEXT NOT NULL COLLATE NOCASE,
    UNIQUE(user_id, name)
);
CREATE TABLE IF NOT EXISTS subscriptions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    url TEXT NOT NULL,
    token TEXT NOT NULL UNIQUE,
    expire_at INTEGER,
    traffic_used REAL,
    traffic_total REAL,
    nodes_json TEXT NOT NULL DEFAULT '[]',
    node_count INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    group_id INTEGER REFERENCES subscription_groups(id) ON DELETE SET NULL
);
CREATE TABLE IF NOT EXISTS path_maps (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    node_name TEXT NOT NULL,
    remark TEXT NOT NULL DEFAULT '',
    UNIQUE(user_id, node_name)
);
CREATE TABLE IF NOT EXISTS temp_nodes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    url TEXT NOT NULL,
    name TEXT NOT NULL,
    created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS short_links (
    code TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL,
    target_url TEXT NOT NULL,
    created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS deleted_subs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    url TEXT NOT NULL,
    token TEXT NOT NULL,
    expire_at INTEGER,
    traffic_used REAL,
    traffic_total REAL,
    nodes_json TEXT NOT NULL DEFAULT '[]',
    node_count INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    created_at INTEGER NOT NULL,
    deleted_at INTEGER NOT NULL,
    group_id INTEGER REFERENCES subscription_groups(id) ON DELETE SET NULL
);
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS shares (
    code TEXT PRIMARY KEY,
    sender_id INTEGER NOT NULL,
    sender_name TEXT NOT NULL,
    content TEXT NOT NULL,
    max_views INTEGER NOT NULL DEFAULT 1,
    claimed_count INTEGER NOT NULL DEFAULT 0,
    target_user_id INTEGER,
    inline_message_id TEXT,
    expire_at INTEGER NOT NULL,
    created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS share_claims (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    share_code TEXT NOT NULL,
    user_id INTEGER NOT NULL,
    claimed_at INTEGER NOT NULL,
    UNIQUE(share_code, user_id)
);
-- 只记录覆盖项（1 允许 / 0 拒绝）。启动时不要把 ALLOWED_USER_IDS 灌进这张表，
-- 否则环境白名单里被撤销的非管理员会在重启后被重新加回。
CREATE TABLE IF NOT EXISTS auth_overrides (
    user_id INTEGER PRIMARY KEY,
    allowed INTEGER NOT NULL,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS user_alert_settings (
    user_id INTEGER PRIMARY KEY,
    enabled INTEGER NOT NULL DEFAULT 1,
    expire_days INTEGER,
    traffic_gb REAL,
    cooldown_hours INTEGER,
    notify_failed INTEGER NOT NULL DEFAULT 0,
    updated_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_subscriptions_user_id ON subscriptions(user_id, id);
CREATE INDEX IF NOT EXISTS idx_deleted_subs_user_deleted ON deleted_subs(user_id, deleted_at DESC);
CREATE INDEX IF NOT EXISTS idx_path_maps_user_id ON path_maps(user_id, id);
CREATE INDEX IF NOT EXISTS idx_temp_nodes_user_id ON temp_nodes(user_id, id);
CREATE INDEX IF NOT EXISTS idx_short_links_user_target ON short_links(user_id, target_url);
CREATE INDEX IF NOT EXISTS idx_shares_expire_at ON shares(expire_at);
CREATE INDEX IF NOT EXISTS idx_share_claims_code ON share_claims(share_code);
"""


def _count_nodes_json(raw: str | None) -> int:
    """数一段 nodes_json 里的节点数。坏数据算 0，不抛异常。"""
    try:
        data = json.loads(raw or "[]")
    except Exception:
        return 0
    return len(data) if isinstance(data, list) else 0


_UNSET: Any = object()


def _ascii_lower(text: str) -> str:
    """与 SQLite COLLATE NOCASE 完全等价：仅折叠 ASCII A-Z。"""
    return "".join(chr(ord(c) + 32) if "A" <= c <= "Z" else c for c in text)


def validate_group_name(name: str) -> str:
    """校验并标准化分组名：1–32 个可显示字符，不能使用保留筛选名。"""
    clean = str(name or "").strip()
    if not 1 <= len(clean) <= 32 or not clean.isprintable() or clean in ("未分组", "全部订阅"):
        raise ValueError("组名须为 1–32 个可显示字符，不能使用“未分组”或“全部订阅”。")
    return clean


def _validate_alert_fields(
    *,
    enabled: bool,
    expire_days: int | None,
    traffic_gb: float | None,
    cooldown_hours: int | None,
    notify_failed: bool,
) -> tuple[int, int | None, float | None, int | None, int]:
    if not isinstance(enabled, bool):
        raise ValueError("enabled 必须为布尔值")
    if not isinstance(notify_failed, bool):
        raise ValueError("notify_failed 必须为布尔值")
    if expire_days is not None:
        if isinstance(expire_days, bool) or not isinstance(expire_days, int) or not 1 <= expire_days <= 365:
            raise ValueError("临期提醒天数须为 1–365 的整数。")
    if traffic_gb is not None:
        if isinstance(traffic_gb, bool) or not isinstance(traffic_gb, (int, float)):
            raise ValueError("流量提醒阈值须为 0–500 的数字。")
        tval = float(traffic_gb)
        if not math.isfinite(tval) or not 0.0 <= tval <= 500.0:
            raise ValueError("流量提醒阈值须在 0–500 GB 之间（0 表示关闭）。")
        traffic_gb = round(tval, 2)
    if cooldown_hours is not None:
        if isinstance(cooldown_hours, bool) or not isinstance(cooldown_hours, int) or not 1 <= cooldown_hours <= 168:
            raise ValueError("提醒冷却间隔须为 1–168 小时。")
    return (
        1 if enabled else 0,
        expire_days,
        traffic_gb,
        cooldown_hours,
        1 if notify_failed else 0,
    )


def _require_tg_user_id(user_id: int) -> int:
    """拒绝无法放进 SQLite INTEGER（有符号 int64）的 id。"""
    if isinstance(user_id, bool) or not isinstance(user_id, int):
        raise ValueError("user_id must be an int")
    if user_id <= 0 or user_id > TG_USER_ID_MAX:
        raise ValueError("user_id out of Telegram int64 range")
    return user_id


@asynccontextmanager
async def _write_transaction(db: aiosqlite.Connection) -> AsyncIterator[None]:
    await db.execute("BEGIN IMMEDIATE")
    try:
        yield
        await db.commit()
    except BaseException:
        await db.rollback()
        raise


def _selection_filters(
    user_id: int, sub_ids: Collection[int], source_group: int | None
) -> Iterator[tuple[str, tuple]]:
    """None 表示全部，0 表示未分组。分块避免旧 SQLite 的 999 参数限制。"""
    where = "user_id=?"
    params = (user_id,)
    if source_group is not None:
        where += " AND group_id IS ?"
        params += (source_group or None,)
    pending = iter(sub_ids)
    while chunk := tuple(islice(pending, 500)):
        marks = ",".join("?" for _ in chunk)
        yield f"{where} AND id IN ({marks})", params + chunk


class Store:
    """单连接 + 一次性建表的 SQLite 存储层。

    旧实现每次查询都新开连接并重放整份 SCHEMA（外加一条必然抛异常的
    ALTER TABLE），实测比复用连接慢 12.3 倍。现在建表/迁移只在首次访问时
    执行一次，之后所有查询共享同一条连接。

    并发安全：aiosqlite 每条连接背后是单线程，但 read-modify-write 型操作
    （如 claim_share）跨多条语句，必须整块串行化，否则两个协程的事务会互相
    穿插。因此 connection() 全程持有 _lock。跨 Store 并发导入由 SQLite
    BEGIN IMMEDIATE 串行化。单次操作耗时 <1ms，锁竞争可忽略。
    调用方签名不变，22 个使用点零改动。
    """

    _PROTOCOL_ALIASES: dict[str, tuple[str, ...]] = {
        "ss": ("ss", "shadowsocks"),
        "shadowsocks": ("ss", "shadowsocks"),
        "ssr": ("ssr", "shadowsocksr"),
        "shadowsocksr": ("ssr", "shadowsocksr"),
        "hy2": ("hy2", "hysteria2"),
        "hysteria2": ("hy2", "hysteria2"),
        "wg": ("wg", "wireguard"),
        "wireguard": ("wg", "wireguard"),
    }

    def __init__(self, path: str | None = None) -> None:
        self.path = str(path or DB_PATH)
        self._conn: aiosqlite.Connection | None = None
        self._lock: asyncio.Lock | None = None
        self._ready = False

    async def init(self) -> None:
        """建连接、建表、跑迁移。幂等，可在启动时显式调用一次。"""
        if self._ready:
            return
        db = await aiosqlite.connect(self.path)
        db.row_factory = aiosqlite.Row
        await db.execute("PRAGMA foreign_keys=ON")
        await db.executescript(SCHEMA)
        # 查询索引只加速身份查找；保留历史重复行，避免使其现有 Token/短链失效。
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_subscriptions_remote_identity "
            "ON subscriptions(user_id, rtrim(url, '/')) WHERE url NOT LIKE 'uploaded://%'"
        )
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_subscriptions_uploaded_name "
            "ON subscriptions(user_id, name) WHERE url LIKE 'uploaded://%'"
        )
        # 先检查列再迁移；加列不改历史订阅、Token 和节点数据。
        async with _write_transaction(db):
            for table in ("shares", "subscriptions", "deleted_subs"):
                cur = await db.execute(f"PRAGMA table_info({table})")
                columns = {row["name"] for row in await cur.fetchall()}
                if table == "shares":
                    if "inline_message_id" not in columns:
                        await db.execute("ALTER TABLE shares ADD COLUMN inline_message_id TEXT")
                    continue
                if "node_count" not in columns:
                    await db.execute(f"ALTER TABLE {table} ADD COLUMN node_count INTEGER NOT NULL DEFAULT 0")
                if "group_id" not in columns:
                    await db.execute(
                        f"ALTER TABLE {table} ADD COLUMN group_id INTEGER "
                        "REFERENCES subscription_groups(id) ON DELETE SET NULL"
                    )
                await db.execute(f"CREATE INDEX IF NOT EXISTS idx_{table}_group ON {table}(group_id,user_id)")
        # WAL 让读写不再互相阻塞；NORMAL 省掉每次提交的 fsync 往返
        await db.execute("PRAGMA journal_mode=WAL")
        await db.execute("PRAGMA synchronous=NORMAL")
        await db.commit()
        await self._backfill_node_count(db)
        await self._cleanup_expired(db)
        self._conn = db
        self._ready = True


    async def _cleanup_expired(self, db: aiosqlite.Connection) -> dict[str, int]:
        """删除已不可用的历史记录；不改变仍在有效期内的功能数据。"""
        now = int(time.time())
        c1 = await db.execute("DELETE FROM shares WHERE expire_at < ?", (now,))
        c2 = await db.execute(
            "DELETE FROM share_claims WHERE share_code NOT IN (SELECT code FROM shares)"
        )
        c3 = await db.execute(
            "DELETE FROM deleted_subs WHERE deleted_at < ?", (now - 30 * 86400,)
        )
        await db.commit()
        return {
            "shares": max(0, int(c1.rowcount or 0)),
            "share_claims": max(0, int(c2.rowcount or 0)),
            "deleted_subs": max(0, int(c3.rowcount or 0)),
        }

    async def cleanup_expired(self) -> dict[str, int]:
        """公开的过期数据清理入口，供后台定时巡检调用。"""
        async with self.connection() as db:
            return await self._cleanup_expired(db)

    async def get_meta(self, key: str) -> str | None:
        async with self.connection() as db:
            cur = await db.execute("SELECT value FROM meta WHERE key=?", (key,))
            row = await cur.fetchone()
            return str(row["value"]) if row else None

    async def set_meta(self, key: str, value: str) -> None:
        async with self.connection() as db:
            await db.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES(?, ?)",
                (str(key), str(value)),
            )
            await db.commit()

    async def list_active_user_ids(self) -> list[int]:
        """返回所有拥有个人订阅的正数用户 ID（不含历史负群 ID）。"""
        async with self.connection() as db:
            cur = await db.execute(
                "SELECT DISTINCT user_id FROM subscriptions WHERE user_id > 0 ORDER BY user_id ASC"
            )
            return [int(row["user_id"]) for row in await cur.fetchall()]

    async def _backfill_node_count(self, db: aiosqlite.Connection) -> None:
        """给历史数据回填 node_count。只跑一次，靠 meta 表记标记位。

        注意：必须直接收 db 参数，不能走 self.connection() —— 本方法由 init()
        在锁内调用，再去拿锁会死锁。

        为什么要标记位：node_count 默认 0，单看值无法区分"真的 0 个节点"和
        "老数据还没回填"。用 meta 记一笔，之后每次启动只是一次主键查询。
        """
        cur = await db.execute("SELECT value FROM meta WHERE key=?", (_BACKFILL_FLAG,))
        if await cur.fetchone():
            return

        for table in ("subscriptions", "deleted_subs"):
            try:
                # 走 SQL 一条语句搞定；json_valid 挡住脏数据，避免整批迁移崩掉
                await db.execute(
                    f"""UPDATE {table} SET node_count = CASE
                        WHEN json_valid(nodes_json) THEN json_array_length(nodes_json)
                        ELSE 0 END"""
                )
            except Exception as exc:
                # 这个 SQLite 没编 json1，退回 Python 逐行数（慢但一次性）
                log.warning("json1 unavailable on %s (%s), falling back to Python", table, exc)
                cur = await db.execute(f"SELECT id, nodes_json FROM {table}")
                for row in await cur.fetchall():
                    try:
                        data = json.loads(row["nodes_json"] or "[]")
                        n = len(data) if isinstance(data, list) else 0
                    except Exception:
                        n = 0
                    await db.execute(
                        f"UPDATE {table} SET node_count=? WHERE id=?", (n, row["id"])
                    )

        await db.execute(
            "INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)", (_BACKFILL_FLAG, "1")
        )
        await db.commit()
        log.info("node_count backfill completed")

    async def close(self) -> None:
        """关闭共享连接，供进程退出时收尾。"""
        conn, self._conn = self._conn, None
        self._ready = False
        if conn is not None:
            await conn.close()

    @asynccontextmanager
    async def connection(self) -> AsyncIterator[aiosqlite.Connection]:
        # 懒创建锁：Store() 在事件循环启动前就于模块级实例化，
        # 此处两行之间没有 await，单线程事件循环下是原子的。
        if self._lock is None:
            self._lock = asyncio.Lock()
        async with self._lock:
            if not self._ready:
                await self.init()
            assert self._conn is not None
            yield self._conn

    async def list_subs(self, user_id: int) -> list[dict[str, Any]]:
        """完整行，含 nodes_json。只在真要用节点数据时调（导出/聚合/详情）。"""
        async with self.connection() as db:
            cur = await db.execute(
                "SELECT * FROM subscriptions WHERE user_id=? ORDER BY id ASC", (user_id,)
            )
            rows = await cur.fetchall()
            return [dict(r) for r in rows]

    async def list_subs_meta(self, user_id: int) -> list[dict[str, Any]]:
        """瘦查询：不含 nodes_json，节点数走 node_count 列。

        列表页、到期统计、批量更新这些场景都不需要节点明细。巨型订阅下
        SELECT * 要搬几十 MB，这里是常数级。返回的字典没有 nodes_json 键，
        误传给 nodes_of() 会直接抛 KeyError（故意的，见 nodes_of 注释）。
        """
        async with self.connection() as db:
            cur = await db.execute(
                f"SELECT {_META_COLS} FROM subscriptions WHERE user_id=? ORDER BY id ASC",
                (user_id,),
            )
            return [dict(r) for r in await cur.fetchall()]

    async def get_sub_meta(self, user_id: int, sub_id: int) -> dict[str, Any] | None:
        """单条瘦查询，语义同 list_subs_meta。"""
        async with self.connection() as db:
            cur = await db.execute(
                f"SELECT {_META_COLS} FROM subscriptions WHERE user_id=? AND id=?",
                (user_id, sub_id),
            )
            row = await cur.fetchone()
            return dict(row) if row else None

    async def count_subs(self, user_id: int) -> int:
        """只数行数，不读任何 payload。"""
        async with self.connection() as db:
            cur = await db.execute(
                "SELECT COUNT(*) AS n FROM subscriptions WHERE user_id=?", (user_id,)
            )
            row = await cur.fetchone()
            return int(row["n"]) if row else 0

    async def get_sub(self, user_id: int, sub_id: int) -> dict[str, Any] | None:
        async with self.connection() as db:
            cur = await db.execute(
                "SELECT * FROM subscriptions WHERE user_id=? AND id=?", (user_id, sub_id)
            )
            row = await cur.fetchone()
            return dict(row) if row else None

    async def get_sub_by_token(self, token: str) -> dict[str, Any] | None:
        async with self.connection() as db:
            cur = await db.execute("SELECT * FROM subscriptions WHERE token=?", (token,))
            row = await cur.fetchone()
            return dict(row) if row else None

    async def search_sub_node_matches(
        self, user_id: int, terms: list[str]
    ) -> dict[str, set[int]]:
        """在 SQLite 内部按节点名称、服务器与协议匹配订阅，仅返回命中 id 集合。"""
        clean_terms: list[str] = []
        seen: set[str] = set()
        for raw in terms:
            term = str(raw or "").strip().lower()
            if not term or term in seen:
                continue
            seen.add(term)
            clean_terms.append(term)
        if not clean_terms:
            return {}

        results: dict[str, set[int]] = {}
        async with self.connection() as db:
            use_json = True
            for term in clean_terms:
                if use_json:
                    aliases = self._PROTOCOL_ALIASES.get(term)
                    if aliases:
                        placeholders = ", ".join("?" for _ in aliases)
                        type_clause = f"lower(coalesce(json_extract(j.value, '$.type'), '')) IN ({placeholders})"
                        type_params: tuple[Any, ...] = aliases
                    elif len(term) >= 3:
                        type_clause = "instr(lower(coalesce(json_extract(j.value, '$.type'), '')), ?) > 0"
                        type_params = (term,)
                    else:
                        # 短协议词（如仅 1-2 字符且非别名）走精确相等，防止误伤长协议名
                        type_clause = "lower(coalesce(json_extract(j.value, '$.type'), '')) = ?"
                        type_params = (term,)

                    sql = f"""SELECT id FROM subscriptions
                              WHERE user_id = ?
                                AND nodes_json IS NOT NULL AND nodes_json != '' AND nodes_json != '[]'
                                AND json_valid(nodes_json)
                                AND json_type(nodes_json) = 'array'
                                AND EXISTS (
                                  SELECT 1 FROM json_each(nodes_json) AS j
                                  WHERE instr(lower(coalesce(json_extract(j.value, '$.name'), '')), ?) > 0
                                     OR instr(lower(coalesce(json_extract(j.value, '$.server'), '')), ?) > 0
                                     OR {type_clause}
                                )"""
                    params: tuple[Any, ...] = (user_id, term, term, *type_params)
                    try:
                        cur = await db.execute(sql, params)
                        rows = await cur.fetchall()
                        results[term] = {int(r["id"]) for r in rows}
                        continue
                    except Exception as exc:
                        log.warning("json1 node search unavailable (%s), falling back to instr", exc)
                        use_json = False

                cur = await db.execute(
                    """SELECT id FROM subscriptions
                       WHERE user_id = ?
                         AND nodes_json IS NOT NULL AND nodes_json != '' AND nodes_json != '[]'
                         AND instr(lower(nodes_json), ?) > 0""",
                    (user_id, term),
                )
                rows = await cur.fetchall()
                results[term] = {int(r["id"]) for r in rows}
        return results

    async def add_or_get_sub(
        self, user_id: int, name: str, url: str
    ) -> tuple[dict[str, Any], bool]:
        """Atomically return an existing remote subscription or insert one."""
        normalized_url = _normalize_subscription_url(url)
        now = int(time.time())
        token = secrets.token_urlsafe(12)
        async with self.connection() as db:
            await db.execute("BEGIN IMMEDIATE")
            try:
                cur = await db.execute(
                    f"""SELECT {_META_COLS} FROM subscriptions
                       WHERE user_id=? AND url NOT LIKE 'uploaded://%'
                         AND rtrim(url, '/')=?
                       ORDER BY id ASC LIMIT 1""",
                    (user_id, normalized_url),
                )
                row = await cur.fetchone()
                if row is not None:
                    sub_id = int(row["id"])
                    if str(row["url"]) != normalized_url:
                        await db.execute(
                            "UPDATE subscriptions SET url=?, updated_at=? WHERE user_id=? AND id=?",
                            (normalized_url, now, user_id, sub_id),
                        )
                    await db.commit()
                    cur = await db.execute(
                        f"SELECT {_META_COLS} FROM subscriptions WHERE user_id=? AND id=?",
                        (user_id, sub_id),
                    )
                    row = await cur.fetchone()
                    assert row is not None
                    return dict(row), False

                cur = await db.execute(
                    """INSERT INTO subscriptions
                    (user_id,name,url,token,expire_at,traffic_used,traffic_total,nodes_json,created_at,updated_at)
                    VALUES (?,?,?,?,NULL,NULL,NULL,'[]',?,?)""",
                    (user_id, name, normalized_url, token, now, now),
                )
                await db.commit()
                cur = await db.execute(
                    f"SELECT {_META_COLS} FROM subscriptions WHERE user_id=? AND id=?",
                    (user_id, int(cur.lastrowid)),
                )
                row = await cur.fetchone()
                assert row is not None
                return dict(row), True
            except BaseException:
                await db.rollback()
                raise

    async def add_sub(self, user_id: int, name: str, url: str) -> dict[str, Any]:
        sub, _created = await self.add_or_get_sub(user_id, name, url)
        return await self.get_sub(user_id, int(sub["id"])) or sub

    async def update_sub(
        self,
        user_id: int,
        sub_id: int,
        *,
        return_meta: bool = False,
        expected_url: str | None = None,
        **fields: Any,
    ) -> dict[str, Any] | None:
        """更新订阅字段。

        写 nodes_json 时自动同步 node_count —— 放在这里而不是让调用方各自维护，
        是因为漏一处就会让节点数长期显示错值，且很难发现。

        return_meta=True 时回瘦行（不含 nodes_json）。巨型订阅下默认行为等于
        "写完几十 MB 再读回几十 MB"，只想拿回节点数的调用方应该开这个开关。
        expected_url 用于刷新写回的乐观校验：如果用户在网络请求期间更换了订阅 URL，
        本次旧响应不再匹配 WHERE 条件，也就不会覆盖新 URL 的缓存。
        """
        if not fields:
            return await (self.get_sub_meta if return_meta else self.get_sub)(user_id, sub_id)
        allowed = {
            "name", "url", "token", "expire_at", "traffic_used",
            "traffic_total", "nodes_json", "node_count", "last_error", "created_at",
        }
        unknown = set(fields) - allowed
        if unknown:
            raise ValueError(f"unsupported subscription fields: {sorted(unknown)}")
        if "nodes_json" in fields and "node_count" not in fields:
            # 普通小调用方不传 node_count 时仍自动维护；巨型刷新路径会直接
            # 传入已知的 len(nodes)，避免把刚序列化的几十 MB JSON 再解析一遍。
            fields["node_count"] = _count_nodes_json(fields["nodes_json"])
        if "node_count" in fields:
            fields["node_count"] = max(0, int(fields["node_count"]))
        fields["updated_at"] = int(time.time())
        cols = ", ".join(f"{k}=?" for k in fields)
        where = "WHERE user_id=? AND id=?"
        vals = list(fields.values()) + [user_id, sub_id]
        if expected_url is not None:
            where += " AND url=?"
            vals.append(expected_url)
        async with self.connection() as db:
            cur = await db.execute(f"UPDATE subscriptions SET {cols} {where}", vals)
            await db.commit()
            if expected_url is not None and cur.rowcount <= 0:
                return None
        return await (self.get_sub_meta if return_meta else self.get_sub)(user_id, sub_id)

    async def rotate_sub_token(self, user_id: int, sub_id: int) -> dict[str, Any] | None:
        """重置单条订阅的专属 token，并同时吊销指向旧 token 的本地短链。

        读旧 token、写新 token、删短链在同一把锁、同一个事务里完成：避免两次并发
        重置时第二次读到已过期的旧 token，从而漏删第一次生成的短链。
        短链匹配用 instr 精确比对 ``/sub/<token>/`` 或以 ``/sub/<token>`` 结尾，
        不用 LIKE —— token_urlsafe 含 ``_``，在 LIKE 里是单字符通配符，会误删别的短链。
        """
        new_token = secrets.token_urlsafe(12)
        now = int(time.time())
        async with self.connection() as db:
            cur = await db.execute(
                "SELECT token FROM subscriptions WHERE user_id=? AND id=?", (user_id, sub_id)
            )
            row = await cur.fetchone()
            if row is None:
                return None
            old_token = str(row["token"] or "")
            await db.execute(
                "UPDATE subscriptions SET token=?, updated_at=? WHERE user_id=? AND id=?",
                (new_token, now, user_id, sub_id),
            )
            if old_token:
                needle = f"/sub/{old_token}"
                await db.execute(
                    """DELETE FROM short_links
                       WHERE user_id=?
                         AND (instr(target_url, ?) > 0
                              OR substr(target_url, -length(?)) = ?
                              OR instr(target_url, ?) > 0)""",
                    (user_id, needle + "/", needle, needle, needle + "?"),
                )
            await db.commit()
        return await self.get_sub(user_id, sub_id)

    async def list_groups(self, user_id: int) -> dict[int, str]:
        async with self.connection() as db:
            cur = await db.execute(
                "SELECT id,name FROM subscription_groups WHERE user_id=? ORDER BY id", (user_id,)
            )
            return {row["id"]: row["name"] for row in await cur.fetchall()}

    async def save_group(self, user_id: int, name: str, group_id: int | None = None) -> int:
        """新建或重命名个人分组，保留系统筛选名称。"""
        _require_tg_user_id(user_id)
        name = validate_group_name(name)
        async with self.connection() as db, _write_transaction(db):
            if group_id is None:
                cur = await db.execute(
                    "INSERT INTO subscription_groups(user_id,name) VALUES(?,?) "
                    "ON CONFLICT(user_id,name) DO NOTHING", (user_id, name)
                )
                if not cur.rowcount:
                    raise ValueError("已存在同名分组。")
                return int(cur.lastrowid)
            cur = await db.execute(
                "UPDATE OR IGNORE subscription_groups SET name=? WHERE user_id=? AND id=?",
                (name, user_id, group_id),
            )
            if not cur.rowcount:
                raise ValueError("分组不存在或已存在同名分组。")
            return group_id

    async def dissolve_group(self, user_id: int, group_id: int) -> bool:
        # ON DELETE SET NULL 同时处理活跃订阅和回收站，不删除任何订阅。
        async with self.connection() as db, _write_transaction(db):
            cur = await db.execute(
                "DELETE FROM subscription_groups WHERE user_id=? AND id=?", (user_id, group_id)
            )
            return cur.rowcount > 0

    async def move_subs(
        self, user_id: int, sub_ids: Collection[int], group_id: int | None, *, source_group: int | None = None
    ) -> int:
        """仅移动仍属于原筛选范围的行；目标为 None 表示移回未分组。"""
        moved = 0
        async with self.connection() as db, _write_transaction(db):
            if group_id is not None:
                cur = await db.execute(
                    "SELECT 1 FROM subscription_groups WHERE user_id=? AND id=?", (user_id, group_id)
                )
                if not await cur.fetchone():
                    raise ValueError("目标分组不存在，请重新选择。")
            for where, params in _selection_filters(user_id, sub_ids, source_group):
                cur = await db.execute(
                    f"UPDATE subscriptions SET group_id=? WHERE {where} AND group_id IS NOT ?",
                    (group_id, *params, group_id),
                )
                moved += cur.rowcount
        return moved

    async def delete_sub(self, user_id: int, sub_id: int) -> bool:
        return bool(await self.delete_subs(user_id, (sub_id,)))

    async def delete_subs(
        self, user_id: int, sub_ids: Collection[int], *, source_group: int | None = None
    ) -> int:
        """整批软删除。节点留在 SQLite 内，任一批次出错时回滚全部。"""
        now = int(time.time())
        deleted = 0
        async with self.connection() as db, _write_transaction(db):
            for where, params in _selection_filters(user_id, sub_ids, source_group):
                await db.execute(
                    f"""INSERT INTO deleted_subs
                    (user_id,name,url,token,expire_at,traffic_used,traffic_total,
                     nodes_json,node_count,last_error,created_at,group_id,deleted_at)
                    SELECT user_id,name,url,token,expire_at,traffic_used,traffic_total,
                           nodes_json,node_count,last_error,created_at,group_id,?
                    FROM subscriptions WHERE {where}""",
                    (now, *params),
                )
                cur = await db.execute(f"DELETE FROM subscriptions WHERE {where}", params)
                deleted += cur.rowcount
        return deleted

    async def list_deleted(self, user_id: int, days: int = 30) -> list[dict[str, Any]]:
        """回收站列表，瘦查询（不含 nodes_json）。

        唯一调用方 cmd_recycle 只显示名字。恢复走 restore_deleted 的纯 SQL
        行拷贝，节点数据全程留在 SQLite 里，不需要经过这里。
        """
        cutoff = int(time.time()) - days * 86400
        async with self.connection() as db:
            cur = await db.execute(
                f"""SELECT {_DELETED_META_COLS} FROM deleted_subs
                    WHERE user_id=? AND deleted_at>=? ORDER BY deleted_at DESC""",
                (user_id, cutoff),
            )
            return [dict(r) for r in await cur.fetchall()]

    async def restore_deleted(self, user_id: int, deleted_id: int) -> dict[str, Any] | None:
        """从回收站恢复。同 delete_sub，用 INSERT..SELECT 避免搬运 payload。

        返回瘦行（不含 nodes_json）：调用方只用来显示名字。
        """
        now = int(time.time())
        fallback_token = secrets.token_urlsafe(12)
        async with self.connection() as db, _write_transaction(db):
            cur = await db.execute(
                """INSERT INTO subscriptions
                (user_id,name,url,token,expire_at,traffic_used,traffic_total,
                 nodes_json,node_count,last_error,created_at,group_id,updated_at)
                SELECT user_id,name,url,
                       CASE
                           WHEN token IS NULL OR token = ''
                                OR EXISTS(SELECT 1 FROM subscriptions s WHERE s.token = deleted_subs.token)
                           THEN ?
                           ELSE token
                       END,
                       expire_at,traffic_used,traffic_total,
                       nodes_json,node_count,last_error,created_at,group_id,?
                FROM deleted_subs WHERE user_id=? AND id=?""",
                (fallback_token, now, user_id, deleted_id),
            )
            if cur.rowcount <= 0:
                return None
            # 用 lastrowid 精确定位刚插入的行；旧实现取 list_subs()[-1]，
            # 依赖"最后一条就是刚恢复的"这个并不成立的假设。
            new_id = int(cur.lastrowid)
            await db.execute("DELETE FROM deleted_subs WHERE id=?", (deleted_id,))
        return await self.get_sub_meta(user_id, new_id)

    async def restore_all_deleted(self, user_id: int, days: int = 30) -> int:
        """批量恢复回收站中有效期内（默认 30 天）的全部订阅。"""
        rows = await self.list_deleted(user_id, days=days)
        restored_count = 0
        for row in rows:
            res = await self.restore_deleted(user_id, int(row["id"]))
            if res is not None:
                restored_count += 1
        return restored_count

    async def clear_deleted(self, user_id: int) -> int:
        """清空当前用户的回收站。"""
        async with self.connection() as db:
            cur = await db.execute("DELETE FROM deleted_subs WHERE user_id=?", (user_id,))
            await db.commit()
            return max(0, int(cur.rowcount or 0))

    async def renumber(self, user_id: int) -> int:
        # Display numbers are derived from ORDER BY id; never rewrite rows here.
        # Re-inserting would invalidate callback IDs and unnecessarily risk data loss.
        return await self.count_subs(user_id)

    async def upsert_imported_sub(
        self, user_id: int, name: str, nodes: list[dict[str, Any]]
    ) -> tuple[dict[str, Any], bool]:
        """Atomically replace a user's uploaded file subscription by filename."""
        clean_name = name[:64] or "导入配置"
        nodes_json = json.dumps(nodes, ensure_ascii=False)
        now = int(time.time())
        async with self.connection() as db:
            await db.execute("BEGIN IMMEDIATE")
            try:
                cur = await db.execute(
                    """SELECT id FROM subscriptions
                       WHERE user_id=? AND name=? AND url LIKE 'uploaded://%'
                       ORDER BY id ASC LIMIT 1""",
                    (user_id, clean_name),
                )
                existing = await cur.fetchone()
                created = existing is None
                if existing is None:
                    token = secrets.token_urlsafe(12)
                    local_url = f"uploaded://{secrets.token_urlsafe(8)}"
                    cur = await db.execute(
                        """INSERT INTO subscriptions
                        (user_id,name,url,token,expire_at,traffic_used,traffic_total,
                         nodes_json,node_count,created_at,updated_at)
                        VALUES (?,?,?,?,NULL,NULL,NULL,?,?,?,?)""",
                        (user_id, clean_name, local_url, token, nodes_json, len(nodes), now, now),
                    )
                    sub_id = int(cur.lastrowid)
                else:
                    sub_id = int(existing["id"])
                    await db.execute(
                        """UPDATE subscriptions
                           SET nodes_json=?, node_count=?, last_error=NULL, updated_at=?
                           WHERE user_id=? AND id=?""",
                        (nodes_json, len(nodes), now, user_id, sub_id),
                    )
                await db.commit()
                cur = await db.execute(
                    "SELECT * FROM subscriptions WHERE user_id=? AND id=?",
                    (user_id, sub_id),
                )
                row = await cur.fetchone()
                assert row is not None
                return dict(row), created
            except BaseException:
                await db.rollback()
                raise


    async def add_imported_sub(
        self, user_id: int, name: str, nodes: list[dict[str, Any]]
    ) -> dict[str, Any]:
        sub, _created = await self.upsert_imported_sub(user_id, name, nodes)
        return sub

    async def list_path_maps(self, user_id: int) -> list[dict[str, Any]]:
        async with self.connection() as db:
            cur = await db.execute(
                "SELECT * FROM path_maps WHERE user_id=? ORDER BY id ASC", (user_id,)
            )
            return [dict(r) for r in await cur.fetchall()]

    async def upsert_path_map(self, user_id: int, node_name: str, remark: str) -> None:
        async with self.connection() as db:
            if remark == "":
                await db.execute(
                    "DELETE FROM path_maps WHERE user_id=? AND node_name=?", (user_id, node_name)
                )
            else:
                await db.execute(
                    """INSERT INTO path_maps(user_id,node_name,remark) VALUES(?,?,?)
                    ON CONFLICT(user_id,node_name) DO UPDATE SET remark=excluded.remark""",
                    (user_id, node_name, remark),
                )
            await db.commit()

    async def clear_path_maps(self, user_id: int) -> int:
        async with self.connection() as db:
            cur = await db.execute("DELETE FROM path_maps WHERE user_id=?", (user_id,))
            await db.commit()
            return cur.rowcount

    async def delete_path_map(self, user_id: int, map_id: int) -> bool:
        async with self.connection() as db:
            cur = await db.execute(
                "DELETE FROM path_maps WHERE user_id=? AND id=?", (user_id, map_id)
            )
            await db.commit()
            return cur.rowcount > 0

    async def list_temp(self, user_id: int) -> list[dict[str, Any]]:
        async with self.connection() as db:
            cur = await db.execute(
                "SELECT * FROM temp_nodes WHERE user_id=? ORDER BY id ASC", (user_id,)
            )
            return [dict(r) for r in await cur.fetchall()]

    async def add_temp(self, user_id: int, url: str, name: str) -> None:
        async with self.connection() as db:
            await db.execute(
                "INSERT INTO temp_nodes(user_id,url,name,created_at) VALUES(?,?,?,?)",
                (user_id, url, name, int(time.time())),
            )
            await db.commit()

    async def delete_temp(self, user_id: int, temp_id: int) -> bool:
        async with self.connection() as db:
            cur = await db.execute(
                "DELETE FROM temp_nodes WHERE user_id=? AND id=?", (user_id, temp_id)
            )
            await db.commit()
            return cur.rowcount > 0

    async def clear_temp(self, user_id: int) -> int:
        async with self.connection() as db:
            cur = await db.execute("DELETE FROM temp_nodes WHERE user_id=?", (user_id,))
            await db.commit()
            return cur.rowcount

    async def create_short(self, user_id: int, target_url: str) -> str:
        """创建或复用同一用户同一目标 URL 的短链码，避免重复点击无限膨胀 short_links 表。"""
        async with self.connection() as db:
            cur = await db.execute(
                "SELECT code FROM short_links WHERE user_id=? AND target_url=? ORDER BY created_at DESC LIMIT 1",
                (user_id, target_url),
            )
            row = await cur.fetchone()
            if row and row["code"]:
                return str(row["code"])
            code = secrets.token_urlsafe(9)
            await db.execute(
                "INSERT INTO short_links(code,user_id,target_url,created_at) VALUES(?,?,?,?)",
                (code, user_id, target_url, int(time.time())),
            )
            await db.commit()
        return code

    async def get_short(self, code: str) -> dict[str, Any] | None:
        async with self.connection() as db:
            cur = await db.execute("SELECT * FROM short_links WHERE code=?", (code,))
            row = await cur.fetchone()
            return dict(row) if row else None

    async def purge_unsent_share_drafts(self, sender_id: int, within_seconds: int = 3) -> int:
        """清理同一发送者在极短时间内（如内联输入逐字敲击时）产生但尚未发出的草稿分享。"""
        _require_tg_user_id(sender_id)
        cutoff = int(time.time()) - max(1, within_seconds)
        async with self.connection() as db:
            cur = await db.execute(
                """DELETE FROM shares
                   WHERE sender_id=? AND claimed_count=0
                     AND inline_message_id IS NULL AND created_at>=?""",
                (sender_id, cutoff),
            )
            await db.commit()
            return max(0, int(cur.rowcount or 0))

    async def create_share(
        self,
        sender_id: int,
        sender_name: str,
        content: str,
        max_views: int = 1,
        target_user_id: int | None = None,
        duration_minutes: int = 10,
    ) -> str:
        _require_tg_user_id(sender_id)
        if target_user_id is not None:
            _require_tg_user_id(target_user_id)
        now = int(time.time())
        expire_at = now + max(1, duration_minutes) * 60
        async with self.connection() as db:
            cur = await db.execute(
                """SELECT code FROM shares
                   WHERE sender_id=? AND content=? AND max_views=?
                     AND COALESCE(target_user_id, 0)=COALESCE(?, 0)
                     AND claimed_count=0 AND inline_message_id IS NULL
                     AND expire_at>?
                   ORDER BY created_at DESC LIMIT 1""",
                (sender_id, content, max_views, target_user_id, now),
            )
            existing = await cur.fetchone()
            if existing and existing["code"]:
                code = str(existing["code"])
                await db.execute(
                    "UPDATE shares SET sender_name=?, expire_at=? WHERE code=?",
                    (sender_name, expire_at, code),
                )
                await db.commit()
                return code
            code = secrets.token_urlsafe(8)
            await db.execute(
                """INSERT INTO shares
                (code, sender_id, sender_name, content, max_views, claimed_count, target_user_id, expire_at, created_at)
                VALUES (?, ?, ?, ?, ?, 0, ?, ?, ?)""",
                (code, sender_id, sender_name, content, max_views, target_user_id, expire_at, now),
            )
            await db.commit()
        return code

    async def get_share(self, code: str) -> dict[str, Any] | None:
        async with self.connection() as db:
            cur = await db.execute("SELECT * FROM shares WHERE code=?", (code,))
            row = await cur.fetchone()
            return dict(row) if row else None

    async def bind_inline_message_id(self, code: str, inline_message_id: str) -> bool:
        async with self.connection() as db:
            cur = await db.execute(
                "UPDATE shares SET inline_message_id=? WHERE code=?", (inline_message_id, code)
            )
            await db.commit()
            return cur.rowcount > 0

    async def claim_share(self, code: str, user_id: int) -> tuple[bool, str, dict[str, Any] | None]:
        """Claim a share item.

        Returns (success, message, share_dict).
        """
        now = int(time.time())
        async with self.connection() as db:
            cur = await db.execute("SELECT * FROM shares WHERE code=?", (code,))
            row = await cur.fetchone()
            if not row:
                return False, "分享不存在或已被删除", None
            share = dict(row)

            if share["expire_at"] < now:
                return False, "⚠️ 该分享已过期！", share

            if share["target_user_id"] and share["target_user_id"] != user_id:
                return False, f"🚫 仅指定用户 (ID: {share['target_user_id']}) 可查看！", share

            # 检查是否该用户已经领取过
            cur = await db.execute(
                "SELECT 1 FROM share_claims WHERE share_code=? AND user_id=?", (code, user_id)
            )
            if await cur.fetchone():
                # 已领过的人可重复查看内容，但不扣减份数
                return True, "已再次查看", share

            if share["claimed_count"] >= share["max_views"]:
                return False, "⚠️ 份数已领完！", share

            # 记录领取
            await db.execute(
                "INSERT INTO share_claims(share_code, user_id, claimed_at) VALUES(?, ?, ?)",
                (code, user_id, now),
            )
            await db.execute(
                "UPDATE shares SET claimed_count = claimed_count + 1 WHERE code=?", (code,)
            )
            await db.commit()

            # 重新拉取最新数据
            cur = await db.execute("SELECT * FROM shares WHERE code=?", (code,))
            share = dict(await cur.fetchone())
            return True, "领取成功", share

    async def get_auth_override(self, user_id: int) -> bool | None:
        """显式允许为 True，显式拒绝为 False，没有覆盖项为 None。"""
        user_id = _require_tg_user_id(user_id)
        async with self.connection() as db:
            cur = await db.execute(
                "SELECT allowed FROM auth_overrides WHERE user_id=?",
                (user_id,),
            )
            row = await cur.fetchone()
            if row is None:
                return None
            return int(row["allowed"]) != 0

    async def set_auth_override(self, user_id: int, allowed: bool) -> None:
        """写入或覆盖一条授权。不解释管理员策略，调用方自行拒绝撤销管理员。"""
        user_id = _require_tg_user_id(user_id)
        if not isinstance(allowed, bool):
            raise ValueError("allowed must be a bool")
        now = int(time.time())
        flag = 1 if allowed else 0
        async with self.connection() as db:
            await db.execute(
                """INSERT INTO auth_overrides(user_id, allowed, created_at, updated_at)
                   VALUES(?, ?, ?, ?)
                   ON CONFLICT(user_id) DO UPDATE SET
                     allowed=excluded.allowed,
                     updated_at=excluded.updated_at""",
                (user_id, flag, now, now),
            )
            await db.commit()

    async def list_auth_overrides(self) -> list[tuple[int, bool]]:
        async with self.connection() as db:
            cur = await db.execute(
                "SELECT user_id, allowed FROM auth_overrides ORDER BY user_id ASC"
            )
            return [
                (int(row["user_id"]), int(row["allowed"]) != 0)
                for row in await cur.fetchall()
            ]

    async def get_alert_settings(self, user_id: int) -> dict[str, Any] | None:
        """读取用户的个性化提醒配置；未配置时返回 None（沿用服务端全局默认值）。"""
        _require_tg_user_id(user_id)
        async with self.connection() as db:
            cur = await db.execute(
                """SELECT enabled, expire_days, traffic_gb, cooldown_hours, notify_failed, updated_at
                   FROM user_alert_settings WHERE user_id=?""",
                (user_id,),
            )
            row = await cur.fetchone()
            if row is None:
                return None
            return {
                "enabled": int(row["enabled"]) != 0,
                "expire_days": int(row["expire_days"]) if row["expire_days"] is not None else None,
                "traffic_gb": float(row["traffic_gb"]) if row["traffic_gb"] is not None else None,
                "cooldown_hours": int(row["cooldown_hours"]) if row["cooldown_hours"] is not None else None,
                "notify_failed": int(row["notify_failed"]) != 0,
                "updated_at": int(row["updated_at"]),
            }

    async def save_alert_settings(
        self,
        user_id: int,
        *,
        enabled: bool | None = None,
        expire_days: Any = _UNSET,
        traffic_gb: Any = _UNSET,
        cooldown_hours: Any = _UNSET,
        notify_failed: bool | None = None,
    ) -> dict[str, Any]:
        """更新或创建用户个性化提醒配置。传 None 可把对应阈值恢复为跟随默认。"""
        _require_tg_user_id(user_id)
        now = int(time.time())
        async with self.connection() as db, _write_transaction(db):
            cur = await db.execute(
                """SELECT enabled, expire_days, traffic_gb, cooldown_hours, notify_failed
                   FROM user_alert_settings WHERE user_id=?""",
                (user_id,),
            )
            row = await cur.fetchone()
            cur_enabled = (int(row["enabled"]) != 0) if row else True
            cur_exp = (int(row["expire_days"]) if row["expire_days"] is not None else None) if row else None
            cur_trf = (float(row["traffic_gb"]) if row["traffic_gb"] is not None else None) if row else None
            cur_cd = (int(row["cooldown_hours"]) if row["cooldown_hours"] is not None else None) if row else None
            cur_fail = (int(row["notify_failed"]) != 0) if row else False

            new_enabled = cur_enabled if enabled is None else enabled
            new_exp = cur_exp if expire_days is _UNSET else expire_days
            new_trf = cur_trf if traffic_gb is _UNSET else traffic_gb
            new_cd = cur_cd if cooldown_hours is _UNSET else cooldown_hours
            new_fail = cur_fail if notify_failed is None else notify_failed

            e_int, exp_v, trf_v, cd_v, f_int = _validate_alert_fields(
                enabled=new_enabled,
                expire_days=new_exp,
                traffic_gb=new_trf,
                cooldown_hours=new_cd,
                notify_failed=new_fail,
            )
            await db.execute(
                """INSERT INTO user_alert_settings
                   (user_id, enabled, expire_days, traffic_gb, cooldown_hours, notify_failed, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(user_id) DO UPDATE SET
                     enabled=excluded.enabled,
                     expire_days=excluded.expire_days,
                     traffic_gb=excluded.traffic_gb,
                     cooldown_hours=excluded.cooldown_hours,
                     notify_failed=excluded.notify_failed,
                     updated_at=excluded.updated_at""",
                (user_id, e_int, exp_v, trf_v, cd_v, f_int, now),
            )
            return {
                "enabled": e_int != 0,
                "expire_days": exp_v,
                "traffic_gb": trf_v,
                "cooldown_hours": cd_v,
                "notify_failed": f_int != 0,
                "updated_at": now,
            }

    async def reset_alert_settings(self, user_id: int) -> bool:
        """清除用户自定义提醒配置，使其完全回退服务端默认设置。"""
        _require_tg_user_id(user_id)
        async with self.connection() as db, _write_transaction(db):
            cur = await db.execute(
                "DELETE FROM user_alert_settings WHERE user_id=?",
                (user_id,),
            )
            return cur.rowcount > 0

    async def export_user_snapshot(self, user_id: int) -> dict[str, Any]:
        """在同一锁内导出单个用户的完整个人数据快照（脱敏：不含 token、短链、授权表）。"""
        _require_tg_user_id(user_id)
        async with self.connection() as db:
            cur = await db.execute(
                "SELECT id, name FROM subscription_groups WHERE user_id=? ORDER BY id ASC",
                (user_id,),
            )
            group_rows = await cur.fetchall()
            group_names = {int(r["id"]): str(r["name"]) for r in group_rows}

            cur = await db.execute(
                """SELECT name, url, expire_at, traffic_used, traffic_total, nodes_json, group_id
                   FROM subscriptions WHERE user_id=? ORDER BY id ASC""",
                (user_id,),
            )
            sub_rows = await cur.fetchall()

            cur = await db.execute(
                "SELECT node_name, remark FROM path_maps WHERE user_id=? ORDER BY id ASC",
                (user_id,),
            )
            path_rows = await cur.fetchall()

            cur = await db.execute(
                "SELECT name, url FROM temp_nodes WHERE user_id=? ORDER BY id ASC",
                (user_id,),
            )
            temp_rows = await cur.fetchall()

            cur = await db.execute(
                """SELECT enabled, expire_days, traffic_gb, cooldown_hours, notify_failed
                   FROM user_alert_settings WHERE user_id=?""",
                (user_id,),
            )
            alert_row = await cur.fetchone()

        subs_out: list[dict[str, Any]] = []
        for r in sub_rows:
            row_dict = dict(r)
            url = str(row_dict.get("url") or "")
            is_uploaded = url.startswith("uploaded://")
            item: dict[str, Any] = {
                "name": str(row_dict.get("name") or "未命名"),
                "kind": "uploaded" if is_uploaded else "remote",
                "url": None if is_uploaded else url,
                "group": group_names.get(row_dict["group_id"]) if row_dict.get("group_id") is not None else None,
                "expire_at": row_dict.get("expire_at"),
                "traffic_used": row_dict.get("traffic_used"),
                "traffic_total": row_dict.get("traffic_total"),
                "nodes": nodes_of(row_dict),
            }
            subs_out.append(item)

        alert_out: dict[str, Any] | None = None
        if alert_row is not None:
            alert_out = {
                "enabled": int(alert_row["enabled"]) != 0,
                "expire_days": int(alert_row["expire_days"]) if alert_row["expire_days"] is not None else None,
                "traffic_gb": float(alert_row["traffic_gb"]) if alert_row["traffic_gb"] is not None else None,
                "cooldown_hours": int(alert_row["cooldown_hours"]) if alert_row["cooldown_hours"] is not None else None,
                "notify_failed": int(alert_row["notify_failed"]) != 0,
            }

        return {
            "groups": [str(r["name"]) for r in group_rows],
            "subscriptions": subs_out,
            "path_maps": [
                {"node_name": str(r["node_name"]), "remark": str(r["remark"])}
                for r in path_rows
            ],
            "temp_nodes": [
                {"name": str(r["name"]), "url": str(r["url"])}
                for r in temp_rows
            ],
            "alert_settings": alert_out,
        }

    async def restore_user_snapshot(
        self,
        user_id: int,
        snapshot: dict[str, Any],
        *,
        mode: str = "merge",
    ) -> dict[str, int]:
        """原子恢复个人数据快照。mode='merge' 跳过已存在项；'overwrite' 覆盖更新但保留原 Token。"""
        _require_tg_user_id(user_id)
        if mode not in ("merge", "overwrite"):
            raise ValueError(f"不支持的恢复模式：{mode}")

        now = int(time.time())
        stats: dict[str, int] = {
            "groups_added": 0,
            "subs_added": 0,
            "subs_updated": 0,
            "subs_skipped": 0,
            "path_maps_added": 0,
            "path_maps_updated": 0,
            "path_maps_skipped": 0,
            "temp_nodes_added": 0,
            "temp_nodes_updated": 0,
            "temp_nodes_skipped": 0,
            "alerts_restored": 0,
        }

        async with self.connection() as db, _write_transaction(db):
            # 1. 分组：先确保所有用到的分组名都存在
            group_ids: dict[str, int] = {}

            async def _ensure_group(raw_name: str | None) -> int | None:
                if raw_name is None:
                    return None
                clean = validate_group_name(raw_name)
                key = _ascii_lower(clean)
                if key in group_ids:
                    return group_ids[key]
                cur = await db.execute(
                    "INSERT INTO subscription_groups(user_id, name) VALUES(?, ?) "
                    "ON CONFLICT(user_id, name) DO NOTHING",
                    (user_id, clean),
                )
                if cur.rowcount > 0:
                    stats["groups_added"] += 1
                    gid = int(cur.lastrowid)
                else:
                    cur = await db.execute(
                        "SELECT id FROM subscription_groups WHERE user_id=? AND name=? COLLATE NOCASE",
                        (user_id, clean),
                    )
                    row = await cur.fetchone()
                    if row is None:
                        raise ValueError(f"无法解析分组：{clean}")
                    gid = int(row["id"])
                group_ids[key] = gid
                return gid

            for gname in snapshot.get("groups") or ():
                await _ensure_group(gname)

            # 2. 订阅：按标准化远程 URL 或 uploaded 文件名去重；overwrite 保留既有 Token
            for item in snapshot.get("subscriptions") or ():
                kind = str(item.get("kind") or "remote")
                name = str(item.get("name") or "未命名").strip()[:64] or "未命名"
                nodes = item.get("nodes") or []
                nodes_json = json.dumps(nodes, ensure_ascii=False)
                node_count = len(nodes)
                gid = await _ensure_group(item.get("group"))
                exp = item.get("expire_at")
                t_used = item.get("traffic_used")
                t_total = item.get("traffic_total")

                if kind == "uploaded":
                    cur = await db.execute(
                        """SELECT id FROM subscriptions
                           WHERE user_id=? AND name=? AND url LIKE 'uploaded://%'
                           ORDER BY id ASC LIMIT 1""",
                        (user_id, name),
                    )
                    existing = await cur.fetchone()
                    if existing is not None:
                        if mode == "merge":
                            stats["subs_skipped"] += 1
                        else:
                            await db.execute(
                                """UPDATE subscriptions
                                   SET expire_at=?, traffic_used=?, traffic_total=?,
                                       nodes_json=?, node_count=?, last_error=NULL,
                                       group_id=?, updated_at=?
                                   WHERE user_id=? AND id=?""",
                                (exp, t_used, t_total, nodes_json, node_count, gid, now, user_id, int(existing["id"])),
                            )
                            stats["subs_updated"] += 1
                    else:
                        token = secrets.token_urlsafe(12)
                        local_url = f"uploaded://{secrets.token_urlsafe(8)}"
                        await db.execute(
                            """INSERT INTO subscriptions
                               (user_id, name, url, token, expire_at, traffic_used, traffic_total,
                                nodes_json, node_count, last_error, created_at, updated_at, group_id)
                               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?)""",
                            (user_id, name, local_url, token, exp, t_used, t_total, nodes_json, node_count, now, now, gid),
                        )
                        stats["subs_added"] += 1
                else:
                    norm_url = _normalize_subscription_url(str(item.get("url") or ""))
                    cur = await db.execute(
                        """SELECT id FROM subscriptions
                           WHERE user_id=? AND url NOT LIKE 'uploaded://%' AND rtrim(url, '/')=?
                           ORDER BY id ASC LIMIT 1""",
                        (user_id, norm_url),
                    )
                    existing = await cur.fetchone()
                    if existing is not None:
                        if mode == "merge":
                            stats["subs_skipped"] += 1
                        else:
                            await db.execute(
                                """UPDATE subscriptions
                                   SET name=?, url=?, expire_at=?, traffic_used=?, traffic_total=?,
                                       nodes_json=?, node_count=?, last_error=NULL,
                                       group_id=?, updated_at=?
                                   WHERE user_id=? AND id=?""",
                                (name, norm_url, exp, t_used, t_total, nodes_json, node_count, gid, now, user_id, int(existing["id"])),
                            )
                            stats["subs_updated"] += 1
                    else:
                        token = secrets.token_urlsafe(12)
                        await db.execute(
                            """INSERT INTO subscriptions
                               (user_id, name, url, token, expire_at, traffic_used, traffic_total,
                                nodes_json, node_count, last_error, created_at, updated_at, group_id)
                               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?)""",
                            (user_id, name, norm_url, token, exp, t_used, t_total, nodes_json, node_count, now, now, gid),
                        )
                        stats["subs_added"] += 1

            # 3. 路径映射
            cur = await db.execute(
                "SELECT node_name, remark FROM path_maps WHERE user_id=?",
                (user_id,),
            )
            existing_paths = {str(r["node_name"]): str(r["remark"]) for r in await cur.fetchall()}
            for pm in snapshot.get("path_maps") or ():
                node_name = str(pm["node_name"])
                remark = str(pm["remark"])
                if node_name not in existing_paths:
                    await db.execute(
                        "INSERT INTO path_maps(user_id, node_name, remark) VALUES(?, ?, ?)",
                        (user_id, node_name, remark),
                    )
                    existing_paths[node_name] = remark
                    stats["path_maps_added"] += 1
                elif mode == "overwrite" and existing_paths[node_name] != remark:
                    await db.execute(
                        "UPDATE path_maps SET remark=? WHERE user_id=? AND node_name=?",
                        (remark, user_id, node_name),
                    )
                    existing_paths[node_name] = remark
                    stats["path_maps_updated"] += 1
                else:
                    stats["path_maps_skipped"] += 1

            # 4. 临时节点（按 URL 去重）
            cur = await db.execute(
                "SELECT id, url, name FROM temp_nodes WHERE user_id=? ORDER BY id ASC",
                (user_id,),
            )
            existing_temps: dict[str, tuple[int, str]] = {}
            for r in await cur.fetchall():
                existing_temps.setdefault(str(r["url"]), (int(r["id"]), str(r["name"])))
            for tn in snapshot.get("temp_nodes") or ():
                t_url = str(tn["url"])
                t_name = str(tn["name"])
                if t_url not in existing_temps:
                    cur = await db.execute(
                        "INSERT INTO temp_nodes(user_id, url, name, created_at) VALUES(?, ?, ?, ?)",
                        (user_id, t_url, t_name, now),
                    )
                    existing_temps[t_url] = (int(cur.lastrowid), t_name)
                    stats["temp_nodes_added"] += 1
                elif mode == "overwrite" and existing_temps[t_url][1] != t_name:
                    tid = existing_temps[t_url][0]
                    await db.execute(
                        "UPDATE temp_nodes SET name=? WHERE user_id=? AND id=?",
                        (t_name, user_id, tid),
                    )
                    existing_temps[t_url] = (tid, t_name)
                    stats["temp_nodes_updated"] += 1
                else:
                    stats["temp_nodes_skipped"] += 1

            # 5. 个性化提醒配置
            alert_cfg = snapshot.get("alert_settings")
            if isinstance(alert_cfg, dict):
                cur = await db.execute(
                    "SELECT 1 FROM user_alert_settings WHERE user_id=?",
                    (user_id,),
                )
                has_alerts = await cur.fetchone() is not None
                if not has_alerts or mode == "overwrite":
                    e_int, exp_v, trf_v, cd_v, f_int = _validate_alert_fields(
                        enabled=bool(alert_cfg.get("enabled", True)),
                        expire_days=alert_cfg.get("expire_days"),
                        traffic_gb=alert_cfg.get("traffic_gb"),
                        cooldown_hours=alert_cfg.get("cooldown_hours"),
                        notify_failed=bool(alert_cfg.get("notify_failed", False)),
                    )
                    await db.execute(
                        """INSERT INTO user_alert_settings
                           (user_id, enabled, expire_days, traffic_gb, cooldown_hours, notify_failed, updated_at)
                           VALUES (?, ?, ?, ?, ?, ?, ?)
                           ON CONFLICT(user_id) DO UPDATE SET
                             enabled=excluded.enabled,
                             expire_days=excluded.expire_days,
                             traffic_gb=excluded.traffic_gb,
                             cooldown_hours=excluded.cooldown_hours,
                             notify_failed=excluded.notify_failed,
                             updated_at=excluded.updated_at""",
                        (user_id, e_int, exp_v, trf_v, cd_v, f_int, now),
                    )
                    stats["alerts_restored"] = 1

        return stats


def nodes_of(sub: dict[str, Any]) -> list[dict[str, Any]]:
    """解析节点明细。

    故意在缺 nodes_json 键时抛 KeyError：那意味着调用方拿的是 list_subs_meta /
    get_sub_meta 的瘦行，而瘦行是没有节点数据的。旧实现用 .get() 兜底会静默
    返回 []，把"我传错了行类型"这个编程错误伪装成"这条订阅 0 个节点"——
    界面上看到的就是节点数莫名变 0，比直接崩难查得多。

    JSON 本身坏掉是另一回事（数据问题，不是调用错误），仍然容错返回 []。
    只想要节点数量时别用 len(nodes_of(sub))，直接读 sub["node_count"]。
    """
    if "nodes_json" not in sub:
        raise KeyError(
            "nodes_of() 收到不含 nodes_json 的瘦行（来自 list_subs_meta/get_sub_meta）。"
            "需要节点明细请改用 list_subs()/get_sub()；只要数量请读 sub['node_count']。"
        )
    try:
        data = json.loads(sub["nodes_json"] or "[]")
        return data if isinstance(data, list) else []
    except Exception:
        return []
