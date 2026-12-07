# Music TG Bot

基于 `python-telegram-bot` 与 `yt-dlp` 的多源 Telegram 音乐点歌机器人，支持免 `ffmpeg` 原声音频（M4A）拉取、24 小时缓存复用、本机直连与代理自动回退、管理员交互式代理配置及连通性检测。

## 功能特性

- **多平台音乐源与自动回退**：
  - **YouTube（主源）** + **Bilibili（华语/ACG 备用源）** + **SoundCloud（英文/电音备用源）**
  - 主源不可用或无结果时自动切换备用源；支持在搜索结果底部一键切换平台重搜，或用前缀显式指定（如 `/music bili:稻香`、`/search sc:faded`）
- **双路由与自动回退**：
  - 同时保留**本机直连**与**代理**两种拉取方式，支持 4 种策略：`proxy_first`（代理优先→自动回退直连）、`direct_first`（直连优先→自动回退代理）、`proxy_only`、`direct_only`
  - 内置短期失败熔断与自动恢复机制
- **管理员交互式控制面板（`/admin`）**：
  - 🩺 一键并发检测本机直连与当前代理对 YouTube / Bilibili / SoundCloud / Telegram 的延迟
  - ✏️ 在聊天中交互式修改代理（自动删除管理员原消息以防凭据泄露，校验并持久化生效）
  - 🔀 切换路由策略、🎯 调整平台主备顺序、👥 持久化白名单授权
- **缓存与上传保护**：
  - 24 小时本地缓存自动复用 + 每小时定时清理，避免重复消耗流量
  - 校验 Telegram Bot API 50 MB 单文件上传限制，超限时引导使用 `/download` 存至服务器

## 常用命令与快捷交互

- **私聊直接发歌名**：无需输入斜杠命令，直接发送 `稻香` 或 `bili:稻香` 即可触发
- **群聊直接 `@Bot 歌名`**：例如 `@你的机器人 稻香` 或 `稻香 @你的机器人`（Telegram 默认隐私模式下同样可用，未 `@` Bot 的群消息不会触发）
- 默认触发行为可在 `/admin` 面板点击 **💬 触发模式** 一键切换「搜索列表」或「一键直达」（默认搜索列表）
- `/start`：查看使用说明与当前源优先级
- `/music 歌曲名`：一键搜索并发送最匹配曲目（支持 `yt:` / `bili:` / `sc:` 前缀）
- `/search 歌曲名`：搜索曲目列表，支持编号选择或一键切换平台重搜
- `/download 歌曲名`：持久化下载音频到服务器目录（需授权）
- `/admin`：打开管理员交互面板（支持 `/admin add <ID>`、`/admin del <ID>`、`/admin proxy set <URL>`、`/admin proxy clear`、`/admin proxy check`）

## 快速部署

### 1. 准备配置文件

```bash
cp .env.example .env
```

编辑 `.env`，至少填入：

```dotenv
BOT_TOKEN=你的_Telegram_Bot_Token
ADMIN_USER_ID=你的数字_Telegram_User_ID
# 可选：拉取音频用代理（留空则本机直连；容器内访问宿主机代理请使用 host.docker.internal）
YTDLP_PROXY=
```

### 2. 方式一：Docker Compose 运行（推荐）

```bash
docker compose up -d --build
docker compose logs -f
```

> **提示**：若在容器内使用宿主机本地 SOCKS5 代理，请将代理地址设为 `socks5://host.docker.internal:<端口>`（不要填 `127.0.0.1`），并确保代理监听允许来自 Docker 网段的连接。运行时也可随时在 Telegram 的 `/admin` 面板里热更新。

持久化目录映射：
- `./data`：运行时热配置（`runtime_config.json`）与授权白名单（`allowed_users.json`）
- `./cache`：24 小时临时音频缓存
- `./storage`：`/download` 持久化保存的音乐文件

### 3. 方式二：本地 Python 虚拟环境运行

```bash
python3 -m venv .venv
./.venv/bin/pip install -r requirements.txt
./run.sh
```
