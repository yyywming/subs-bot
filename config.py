from __future__ import annotations

import os
from ipaddress import ip_address
from pathlib import Path
from urllib.parse import urlsplit


def _load_dotenv(path: Path) -> None:
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.lower().startswith("export "):
            line = line[7:].strip()
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if " #" in value:
            value = value.split(" #", 1)[0].rstrip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
            value = value[1:-1]
        os.environ.setdefault(key, value)


def _env_int(name: str, default: int, minimum: int = 0, maximum: int | None = None) -> int:
    try:
        value = int(os.environ.get(name, str(default)).strip())
    except ValueError:
        return default
    if value < minimum:
        return default
    return min(value, maximum) if maximum is not None else value


TG_USER_ID_MAX = 2**63 - 1


def parse_tg_user_id(raw: str) -> int | None:
    """正整数 Telegram 用户 ID：1..2**63-1 的 ASCII 数字，无符号、无前导 0。

    超出 SQLite 有符号 int64 的值返回 None，避免写入时 OverflowError。
    """
    text = raw.strip()
    if not text or not text.isascii() or not text.isdigit() or text[0] == "0":
        return None
    value = int(text)
    if value > TG_USER_ID_MAX:
        return None
    return value


def parse_user_id_set(raw: str) -> set[int]:
    found: set[int] = set()
    for part in raw.split(","):
        parsed = parse_tg_user_id(part)
        if parsed is not None:
            found.add(parsed)
    return found


def _loopback_ip(host: str) -> str | None:
    # 不按 DNS 解析结果放行主机名；监听时直接使用校验过的 IP。
    if host.lower() == "localhost":
        return "127.0.0.1"
    try:
        address = ip_address(host)
    except ValueError:
        return None
    return str(address) if address.is_loopback else None


def _public_base_url(raw: str) -> str:
    base = raw.strip().rstrip("/")
    error = "PUBLIC_BASE_URL 须为有效的 HTTP(S) 基址，不含凭据、查询参数或片段"
    try:
        url = urlsplit(base)
        host = url.hostname
        port = url.port
    except ValueError:
        raise SystemExit(error) from None
    if (
        url.scheme not in {"http", "https"} or not host or port == 0
        or url.username is not None or any(c.isspace() or c in "\\?#" for c in base)
    ):
        raise SystemExit(error)
    if url.scheme == "http" and _loopback_ip(host) is None:
        raise SystemExit("非回环 PUBLIC_BASE_URL 必须使用 HTTPS，请通过反向代理提供服务")
    return url.geturl()


ROOT = Path(__file__).resolve().parent
_load_dotenv(ROOT / ".env")

BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
if not BOT_TOKEN:
    raise SystemExit("缺少 BOT_TOKEN：请在 .env 填写 BotFather 下发的 token")
BOT_USERNAME = os.environ.get("BOT_USERNAME", "your_bot_username").lstrip("@")
GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN", "")
# 可选外部短链服务：三项都配置且 API 为 HTTPS 时启用；未配置或调用失败时使用本地 /s/ 短链。
SHORTLINK_API_URL = os.environ.get("SHORTLINK_API_URL", "").strip()
SHORTLINK_TOKEN = os.environ.get("SHORTLINK_TOKEN", "").strip()
SHORTLINK_DOMAIN = os.environ.get("SHORTLINK_DOMAIN", "").strip().lower()
ALLOWED_USER_IDS = parse_user_id_set(os.environ.get("ALLOWED_USER_IDS", ""))
ADMIN_USER_IDS = parse_user_id_set(os.environ.get("ADMIN_USER_IDS", ""))
# 反代提供 HTTPS 不会给 aiohttp 的明文监听端口加密。
HTTP_HOST = _loopback_ip(os.environ.get("HTTP_HOST", "127.0.0.1").strip())
if HTTP_HOST is None:
    raise SystemExit("HTTP_HOST 只能监听回环地址（127.0.0.1、::1 或 localhost），对外访问请使用 HTTPS 反向代理")
PUBLIC_BASE_URL = _public_base_url(os.environ.get("PUBLIC_BASE_URL", "http://127.0.0.1:8787"))
HTTP_PORT = _env_int("HTTP_PORT", 8787, 1, 65535)
DATA_DIR = Path(os.environ.get("DATA_DIR") or str(ROOT / "data"))
DB_PATH = Path(os.environ.get("DB_PATH") or str(DATA_DIR / "subs.db"))
MAX_DOCUMENT_BYTES = _env_int("MAX_DOCUMENT_BYTES", 10 * 1024 * 1024, 1, 50 * 1024 * 1024)
MAX_IMPORTED_NODES = _env_int("MAX_IMPORTED_NODES", 500, 1, 5000)
MAX_IMPORTED_SUBSCRIPTIONS = _env_int("MAX_IMPORTED_SUBSCRIPTIONS", 20, 1, 100)
# 批量更新订阅的并发上限。太高会让机场把并发请求当刷探测，8 是实测稳妥值。
UPDATE_CONCURRENCY = _env_int("UPDATE_CONCURRENCY", 8, 1, 32)
# 定时自动巡检刷新间隔（小时），设为 0 关闭后台自动巡检。
AUTO_REFRESH_HOURS = _env_int("AUTO_REFRESH_HOURS", 6, 0, 168)
# 主动提醒阈值：剩余天数 <= ALERT_EXPIRE_DAYS 或剩余流量 <= ALERT_TRAFFIC_GB 时私聊推送提醒。
ALERT_EXPIRE_DAYS = _env_int("ALERT_EXPIRE_DAYS", 3, 1, 30)
ALERT_TRAFFIC_GB = _env_int("ALERT_TRAFFIC_GB", 5, 1, 100)
DATA_DIR.mkdir(parents=True, exist_ok=True)
try:
    DATA_DIR.chmod(0o700)
    if DB_PATH.exists():
        DB_PATH.chmod(0o600)
except OSError:
    # Windows and restricted filesystems may not expose POSIX permissions.
    pass
