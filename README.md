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

### 首次安装

使用带 systemd 的 Linux，准备 Git、Bash、curl、Python 3.11+ 和对应的 `venv` 模块（Debian 12 可安装 `git curl python3 python3-venv`）。下列命令在 root 的 Bash 中执行。**只在 `/opt/subs-bot` 不存在时安装**；已有实例请按下方步骤升级。脚本会以 shell 方式读取 `.env`，仅使用自己维护的可信配置。

```bash
set -e
git clone https://github.com/yyywming/subs-bot.git /opt/subs-bot
cd /opt/subs-bot
install -m 600 .env.example .env
vi .env
```

- 必填 `BOT_TOKEN`；把 `BOT_USERNAME` 改成实际用户名。`PUBLIC_BASE_URL` 默认仅供本机使用，对外提供订阅链接时改用 HTTPS 公网地址。
- `ALLOWED_USER_IDS` 可选，**留空即公开使用**（显式撤销仍有效）；仅供自己使用时填写自己的 Telegram 数字 ID。`ADMIN_USER_IDS` 独立可选，留空关闭 `/auth`，白名单用户不会自动成为管理员。
- `GITHUB_TOKEN` 仅用于提高 `/g` 搜索限额；外部短链配置见下文。

```bash
cd /opt/subs-bot && ./deploy.sh
```

脚本会执行 `git pull --ff-only`，创建或更新 `.venv`、安装 `requirements.txt`，配置服务用户及数据目录，将 `subs-bot.service` 按实际路径写入 `/etc/systemd/system/`，执行 `daemon-reload`、启用并重启服务，最后检查健康状态。自定义 unit 请用 `systemctl edit subs-bot` 管理覆盖项，不要直接改生成的文件。

### 验证安装或升级

```bash
systemctl is-active subs-bot
curl -fsS --max-time 3 http://127.0.0.1:8787/health
journalctl -u subs-bot -n 40 --no-pager
```

确认输出 `active`、健康请求成功、日志无反复重启。端口按 `.env` 的 `HTTP_PORT` 调整；脚本的自动检查固定访问 `127.0.0.1`，以下示例使用默认 IPv4 监听。

### 监听、存储与短链

- Bot 只监听回环地址，默认 `HTTP_HOST=127.0.0.1`、`HTTP_PORT=8787`；也可使用 `::1` 或 `localhost`（按 `127.0.0.1` 监听）。`0.0.0.0`、`::` 和局域网地址会被拒绝，即使公开链接使用 HTTPS。
- `DATA_DIR` 必须位于安装目录的专用 `data/` 子目录。独立设置 `DB_PATH` 时，部署只授权 SQLite 文件所在目录；目录必须已存在且已允许 `subs-bot` 写入。SQLite 数据库请勿放在 `/home`、`/root`、`/tmp`、`/var/tmp` 或 `/run`（服务沙箱屏蔽或目录不持久）。
- 对外服务时，保留回环监听，将 `PUBLIC_BASE_URL` 设为反向代理的 HTTPS 地址（如 `https://subs.example.com`），由同机代理转发至 `http://127.0.0.1:8787`。明文 `PUBLIC_BASE_URL` 仅限回环地址。订阅和聚合响应使用 `Cache-Control: no-store`。
- 外部短链：配置 `SHORTLINK_API_URL`（须为 HTTPS）、`SHORTLINK_TOKEN`、`SHORTLINK_DOMAIN` 后，生成短链时向该接口发送 `POST {"url": ..., "domain": ...}`（`Authorization: Bearer <token>`），使用返回 JSON 中的 `data.short_url`。Bot 先创建本地 `/s/` 短链，外部服务只收到这条本地短链；未配置、请求失败或返回其他域名时，直接使用本地短链。外部服务能经本地短链访问订阅内容，只应接入可信服务；Token 只写在服务器 `.env`。

- 外部短链接口响应体限制为 64 KiB；超限、解析失败或返回非配置域名时，Bot 回退到本地 `/s/` 短链。

### 升级与回滚

以下适用于默认路径、独立 Git 克隆、跟踪 `origin/main` 的 `main` 分支，数据库位于 `data/`，目录内没有额外挂载点。先确认 `git status` 干净、磁盘能容纳完整副本。**外部 `DB_PATH` 需在停服后另行备份数据库及其 `-wal`、`-shm` 等伴随文件**；回滚也要成套恢复，不能混用新旧文件。备份含密钥和用户数据，不要上传到仓库。

```bash
set -e
cd /opt/subs-bot
test "$(git branch --show-current)" = main
test "$(git rev-parse --abbrev-ref '@{upstream}')" = origin/main
test -z "$(git status --porcelain)"
test -f .env && test -d data || exit 1
backup=$(mktemp -d /opt/subs-backup.XXXXXXXX)
echo "记下回滚目录：$backup"
systemctl stop subs-bot
cp -a /opt/subs-bot "$backup/app"
cp -a /etc/systemd/system/subs-bot.service "$backup/unit"
git pull --ff-only
git diff --no-index --stat "$backup/app/.env.example" .env.example || test "$?" = 1
```

对照新的 `.env.example` 手动补齐 `.env`，**不要用模板覆盖原配置**。如需 `/auth`，单独设置 `ADMIN_USER_IDS`。然后运行升级后的脚本同步依赖和服务模板（会再次快进拉取，适用于跟随 main 的部署），按上方步骤验证；不要仅 `git pull` 后重启。任一步失败先停止操作，确认备份完整再回滚。

```bash
cd /opt/subs-bot && ./deploy.sh
```

回滚会恢复备份时的代码、虚拟环境、配置、数据和服务模板。新版本运行后产生的写入保留在 `failed` 副本，不会自动合并。使用上方记录的 `backup` 变量（切换终端后先重新赋值），**不要再运行会拉取新代码的 `deploy.sh`**。

```bash
set -e
cd /opt
test -f "${backup:?}/app/.env"
test -f "$backup/unit"
test ! -e "$backup/failed"
systemctl stop subs-bot
mv -T /opt/subs-bot "$backup/failed"
cp -a "$backup/app" /opt/subs-bot
install -m 644 "$backup/unit" /etc/systemd/system/subs-bot.service
systemctl daemon-reload
systemctl start subs-bot
```

再次执行健康检查。跨机迁移时，先停止两端服务，将完整 `data/` 和 `.env` 安全传到新机的独立暂存目录，确认目标无旧数据并核对服务账号权限后再放入安装目录。不要同时运行两个使用相同 Bot Token 的实例。

## 离线回归与发布

在没有 `.env` 和生产数据的干净 Linux 检出中，使用 Python 3.11。首次安装依赖需要访问包源或本地缓存；测试使用测试配置，不需要 Telegram、真实凭据或运行中的 systemd 服务。

```bash
python3.11 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
bash -n deploy.sh
python -m unittest discover -s tests -p 'test_*.py' -v
```

[GitHub Actions](.github/workflows/ci.yml) 在分支推送和 PR 上运行上述检查，发现零项测试也会失败。维护者先确认目标提交通过 CI，再在该提交上手动创建并推送稳定版标签。以首次发布 `v1.0.0` 为例：

```bash
git tag -a v1.0.0 -m 'Release v1.0.0'
git push origin refs/tags/v1.0.0
```

只有新建并推送 `v主版本.次版本.补丁版本` 格式的标签（三段均为数字，如 `v1.0.0`、`v1.0.1`），且该次回归通过后，才会创建带自动说明的 GitHub Release。分支、PR、预发布标签（如 `v1.0.1-rc.1`）以及更新或删除标签都不会发布。只有发布任务拥有仓库内容写权限，不会部署服务器。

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
```
