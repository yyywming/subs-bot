# subs-bot

面向 Telegram 的订阅管理与格式转换工具，支持订阅维护、节点聚合、流量与到期信息查询、短链生成及私密分享，支持在私聊和群组中管理个人订阅。

## 仓库信息

- **GitHub**: `https://github.com/yyywming/subs-bot`
- **默认服务名**: `subs-bot.service`（systemd）
- **默认端口**: `8787`
- **配置密钥**: 统一存放在 `.env` 中，严禁上传代码仓库

## 功能

| 功能 | 说明 |
|------|------|
| 订阅管理 | 发送订阅链接或上传文件，支持 URI TXT / Base64 TXT / Clash YAML / sing-box JSON |
| 跨会话互通 | 按 TG 用户 ID 管理个人订阅，群聊与私聊使用同一份数据，不同用户独立 |
| 消息识别 | 精确匹配菜单与主动输入，忽略群内无关聊天 |
| 授权管理 | 管理员在私聊通过 `/auth` 查看、添加和撤销授权，变更持久化 |
| 流量/到期 | 从响应头 `subscription-userinfo` 提取，列表按钮直接显示；`/sub` 与 `/agg` 导出时自动向客户端透传 `subscription-userinfo` 与 `profile-title` |
| 自动命名 | 从 `Content-Disposition` / `profile-title` 取配置名 |
| 格式转换 | Clash Meta / Sing-box / Base64 / Surge / QX，支持 YAML/JSON 节点逆向生成分享链接与 Base64，点按钮生成复用短链 |
| 导出节点 | 全部订阅与临时节点聚合导出並自动去重，支持 5 种客户端格式 |
| 列表排序 | 支持按默认 / 剩余流量 / 到期时间 / 名称排序，列表页底部可一键切换 |
| 定时巡检 | 后台定时自动并发刷新订阅、清理过期数据，并在临期或低流量时私聊主动推送提醒（发送成功后 24 小时去重，失败自动重试） |
| 临期列表 | 14 天内到期的订阅 |
| 回收站 | 删除后 30 天可恢复 |
| 路径对应 | 关键词→配置名称映射，支持按钮新增/删除 |
| GitHub 搜索 | `/g <关键词或链接>` 搜索公开代码 |
| 内联查询 | `@bot 关键词` 返回当前用户的私有订阅结果 |
| 私密分享 | `@bot Share [x份数] [id用户ID] [s分钟] 内容` 生成私密提取卡片 |
| 短链服务 | `/s/{code}` 重定向；可选对接外部短域名服务，失败时回退本地短链 |
| 临时节点 | 发送 ss:// 等分享链接加入临时列表 |

## 使用说明

### 私聊与群组

- 订阅按 TG 用户 ID 归属。同一用户在私聊、群聊和不同群中使用同一份订阅、回收站、路径规则和临时节点。
- 不同用户各自管理；同群其他成员不能通过管理按钮读取或修改你的订阅。内联查询同样返回发起用户的个人订阅。
- 在群内发出的列表、导出链接和操作回执仍是群消息，群成员能够看到消息内容；私密内容请在私聊操作。
- 私密分享卡片的领取按钮只打开 Bot 私聊。群内发送 `/start claim_…` 或 `/menu claim_…` 不会展示内容或消耗份数。请勿在群里粘贴领取码。
- 重命名等交互等待只在发起操作的原聊天中继续，不会误消费其他聊天的输入。
- 从旧群共享模式升级时，历史群级数据不会自动分配给任何成员，也不会被删除；有历史数据的部署需由维护者确认归属后迁移。
- 群内普通聊天、正文夹带的链接、单独的数字和 `x=1` 等文本不会触发提示或自动修改配置。
- 群内使用 `/list` 等命令、完整菜单文本、独立的订阅/节点链接，或以 `@机器人用户名` 开头的输入。查看编号详情可点击列表按钮，或发送 `@机器人用户名 1` / 回复 Bot 消息后发送编号。
- 路径规则推荐使用 `/path 关键词 配置名称`，或点击路径页面的新增按钮。
- 要让 Bot 接收群内的普通链接和菜单文本，需要在 BotFather 的 `/setprivacy` 中关闭隐私模式，或赋予 Bot 群管理员身份。否则使用命令、提及或回复 Bot 消息。

### TXT 与 YAML 订阅

- 可发送返回 TXT/YAML 内容的订阅 URL，或上传 `.txt`、`.yaml`、`.yml` 文件；按正文识别，不依赖 URL 扩展名。
- TXT 支持逐行节点链接和 Base64 编码的节点列表；支持 UTF-8（含 BOM）、UTF-16 BOM 和 GB18030。
- YAML 支持 Clash `proxies` 配置、带引号的键、flow 写法和独立节点列表；节点需包含 `name`、`type`、`server`。配置中的节点密码与 TLS/传输字段保留。
- 上传的节点文件进入订阅列表，以文件名命名；同一用户再次上传同名文件会覆盖该导入订阅，保留其订阅链接。静态文件通过重新上传更新，不会在批量刷新中被误判为网络订阅失败。
- 同一用户并发导入相同订阅链接或同名节点文件时，数据库层原子去重：只保留或更新最早的一条订阅，既有订阅 Token 不变。历史版本已产生的重复记录不会自动删除，避免旧 Token 和短链失效。
- 仅包含 HTTP 订阅 URL 的 TXT 文件仍逐条导入远程订阅；直接发送节点链接仍加入临时列表。
- 远程订阅按流式响应读取到 EOF 后解析，避免分段传输截断 TXT/YAML；解压后的正文超过 10 MB 会明确拒绝，公网地址和重定向安全校验仍然生效。
- YAML 别名（anchor/alias）展开后若超过 16 MiB 或输入体积的 8 倍（最小 64 KiB 基线），会被明确拒绝，避免小文件放大内存。

### 授权管理

管理员在与 Bot 的私聊中使用：

```text
/auth list
/auth add 123456789
/auth remove 123456789
```

也可以回复对方的消息后发送 `/auth add` 或 `/auth remove`。授权变更立即生效，并保存在 SQLite 中；重启后仍然有效。授权用户不能继续授权他人；管理员不能通过 Bot 指令撤销。

- `ALLOWED_USER_IDS`：初始使用白名单。留空表示公开使用，已显式撤销的用户仍会被拒绝。
- `ADMIN_USER_IDS`：仅显式列出的维护者可以管理授权。未设置或留空时关闭 `/auth`，不会从使用白名单继承管理员。
- 升级前如需保留授权管理，请在 `.env` 中单独填入维护者 ID，例如 `ADMIN_USER_IDS=123456789`，多个 ID 用英文逗号分隔。
- 授权名单只在管理员私聊中展示，不在群内公布。可使用 `/help` 查看 Bot 内帮助。

## 部署

```bash
# 1. clone
git clone https://github.com/yyywming/subs-bot.git /opt/subs-bot
cd /opt/subs-bot

# 2. 配置
cp .env.example .env
nano .env   # 必填 BOT_TOKEN, ALLOWED_USER_IDS, PUBLIC_BASE_URL
# 可选：ADMIN_USER_IDS（独立管理员名单）、GITHUB_TOKEN（提高 /g 搜索 API 限额）
# 可选：SHORTLINK_API_URL、SHORTLINK_TOKEN、SHORTLINK_DOMAIN（外部短链服务，见下方说明）

# 3. 一键部署（venv + systemd）
./deploy.sh

# 4. 验证
curl http://localhost:8787/health
journalctl -u subs-bot -f
```

- Bot 只监听回环地址，默认 `HTTP_HOST=127.0.0.1`、`HTTP_PORT=8787`；也可使用 `::1` 或 `localhost`（按 `127.0.0.1` 监听）。`0.0.0.0`、`::` 和局域网地址会被拒绝，即使公开链接使用 HTTPS。
- `DATA_DIR` 必须位于安装目录的专用 `data/` 子目录。独立设置 `DB_PATH` 时，部署只授权 SQLite 文件所在目录；目录必须已存在且已允许 `subs-bot` 写入。SQLite 数据库请勿放在 `/home`、`/root`、`/tmp`、`/var/tmp` 或 `/run`（服务沙箱屏蔽或目录不持久）。
- 对外服务时，保留回环监听，将 `PUBLIC_BASE_URL` 设为反向代理的 HTTPS 地址（如 `https://subs.example.com`），由同机代理转发至 `http://127.0.0.1:8787`。明文 `PUBLIC_BASE_URL` 仅限回环地址。订阅和聚合响应使用 `Cache-Control: no-store`。
- 外部短链：配置 `SHORTLINK_API_URL`（须为 HTTPS）、`SHORTLINK_TOKEN`、`SHORTLINK_DOMAIN` 后，生成短链时向该接口发送 `POST {"url": ..., "domain": ...}`（`Authorization: Bearer <token>`），使用返回 JSON 中的 `data.short_url`。Bot 先创建本地 `/s/` 短链，外部服务只收到这条本地短链；未配置、请求失败或返回其他域名时，直接使用本地短链。外部服务能经本地短链访问订阅内容，只应接入可信服务；Token 只写在服务器 `.env`。

- 外部短链接口响应体限制为 64 KiB；超限、解析失败或返回非配置域名时，Bot 回退到本地 `/s/` 短链。

## 迁移数据

订阅和动态授权均存放在 SQLite 中。先停止旧服务，再复制数据库，避免遗漏 WAL 中未合并的写入；迁移到新实例时保留 `.env` 中的管理员配置。

```bash
# 旧机器
systemctl stop subs-bot
scp /opt/subs-bot/data/subs.db 新机器:/opt/subs-bot/data/
systemctl start subs-bot
```

## 文件说明

```
bot.py          主程序（Telegram bot + HTTP server）
config.py       环境变量加载
convert.py      订阅解析 + 节点格式转换
db.py           SQLite 数据层
deploy.sh       一键部署脚本
requirements.txt Python 依赖
subs-bot.service systemd 服务模板
.env.example    配置模板（不含真实密钥）
```

## 常用运维

```bash
# 重启
systemctl restart subs-bot

# 看日志
journalctl -u subs-bot -f

# 更新代码
cd /opt/subs-bot && git pull && systemctl restart subs-bot
```
