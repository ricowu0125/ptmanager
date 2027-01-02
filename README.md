# PT 管理 (`ptmanager`)

跑在 NAS 上的 PT 自动化管理工具。用 Telegram 机器人操作，接入 DeepSeek 解析整段自然语言配置，支持 Git 热更新（无需重启 Docker）。

- 每天给 NexusPHP 站点自动签到（无独立签到页的站点自动首页保活）
- 支持 Telegram 卡片式搜片（`/search`）、点按按钮下载（`/dl`），以及**直接发送种子下载 URL / 详情页链接 / 磁力链或上传 `.torrent` 文件**立即推送给 qBittorrent 开始下载，并提供实时下载进度条查询（`/progress`）
- 自动将 qBittorrent 布局设为「创建子文件夹」，整理已有/历史遗留的各类裸视频文件（全面支持 `.mkv`/`.mp4`/`.avi`/`.mov`/`.m4v`/`.ts`/`.m2ts`/`.mts`/`.tp`/`.trp`/`.mpg`/`.mpeg`/`.vob`/`.rmvb`/`.rm`/`.wmv`/`.asf`/`.flv`/`.f4v`/`.webm`/`.3gp`/`.ogv`/`.ogm`/`.divx`/`.iso` 等 30 种常见视频后缀），并自动将单集连载剧合并进同一季文件夹
- qBittorrent 下完后，确认本地文件存在且大小一致（仅处理配置下载目录内的影音任务，已有同 inode 硬链接自动跳过），按 TMDB 中文标准片名硬链接到统一目录（支持蓝光 BDMV 与 DVD `VIDEO_TS` 原盘，复用已有 `Season N` 目录），并**自动检测内封/外挂中文字幕（原生解析 MKV/WebM/MP4/MOV/TS/M2TS/AVI/WMV/FLV 等容器）、为缺字幕影片下载 UTF-8 中文字幕**
- 硬链接之后自动跨站辅种（所有已配置站点默认参与），校验到 100% 才开始做种
- qB、下载目录或任务异常时，通过 Telegram 及时通知
- Git 公开仓库每天检查一次更新（或发 `/update` 立即检查），原地热替换容器内进程，**不需要重启 Docker**

下载目录里的原文件不会被删除，原任务继续做种。

## 部署（个人配置绝不入 Git）

`config/`、`config.yaml`、`.env`、`data/` 均已写入 `.gitignore` 和 `.dockerignore`，属于用户个人配置，不会被上传到 Git 仓库。

在 NAS 上用 Docker 运行：

```bash
cp .env.example .env
# 在 .env 中只填 DEEPSEEK_API_KEY、TELEGRAM_BOT_TOKEN（以及可选 TELEGRAM_ALLOWED_USER_IDS）
docker compose up -d --build
```

第一次启动如果没有 `config/config.yaml`，容器会自动把 `config.example.yaml` 复制到 `config/config.yaml`。

> 也可以不建 `.env`，直接把 DeepSeek Key 和 Telegram Token 填进本地 `config/config.yaml`（同样不会被 Git 跟踪）。

容器使用 `network_mode: host`，`qbittorrent.url` 默认 `http://127.0.0.1:8080` 即 NAS 本机的 qBittorrent。

下载目录和硬链接目录必须在同一块磁盘、同一个 Docker 挂载父目录下。`docker-compose.yml` 默认挂载 `/volume1:/volume1`；实际路径不同时改成你的父目录。qB 里显示的路径和容器里不一致时，把 qB 看到的路径前缀填到 `paths.qb_prefix`，容器内路径填到 `paths.local_prefix`。

本地开发（可选）：

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
python -m ptmanager init
python -m ptmanager serve
```

## Telegram 机器人 + DeepSeek 整段配置拆分

在 Telegram 里给机器人发 `/help`。若 `allowed_user_ids` 为空，它会回复你的数字 ID，把 ID 填进 `.env` 的 `TELEGRAM_ALLOWED_USER_IDS` 或 `config/config.yaml` 的 `telegram.allowed_user_ids` 后即可操作。

**推荐用法**：配好 DeepSeek 密钥（`DEEPSEEK_API_KEY`）后，直接把一整段混合配置发给机器人（内容太长也可以直接发 `.txt` / `.yaml` 文件），例如：

```text
qB 地址 http://127.0.0.1:8080，账号 admin，密码 xxx
下载位置 /volume1/downloads，qB 前缀 /downloads
硬链接位置 /volume1/media，TMDB Key 是 yyy
站点1：馒头 https://kp.m-team.cc Cookie: c_secure_uid=1; c_secure_pass=... 打开搜索
站点2：天空 https://hdsky.me Cookie: c_secure_uid=2; c_secure_pass=...
```

DeepSeek 会自动把整段文本拆分成各站点 Cookie、qB 地址/账密、下载路径、硬链接路径、TMDB Key、代理等结构化补丁；程序逐项校验通过后才原子写入 `config.yaml`（任何一项不合法整次不落盘），并立即重新加载定时任务。已保存的 Cookie、密码和 Key 绝不会发给模型，回复里也全程脱敏。

常用命令：

```text
/status            查看运行仪表盘（含快捷操作按钮）
/search 关键词     搜索 PT 种子并返回卡片与下载按钮（/search go 一键下最优）
/dl 编号或链接     下载搜索结果或种子下载 URL / 磁力链并推送给 qB（也可直接发送链接或上传 .torrent 文件）
/progress          查看 qB 正在下载的任务进度条与实时速率（简写 /p）
/checkin [站点]    立即签到
/link              预览硬链接
/link go           整理裸视频 + 执行硬链接（自动补中文字幕）并接着辅种
/sub [片名]        扫描媒体库缺少中文字幕的影片（/sub go 自动补齐）
/tidy              预览下载目录裸视频整理
/tidy go           立即执行 qB Subfolder 设置、已有裸视频任务套文件夹与历史裸视频整理
/reseed            预览辅种（后台异步执行不卡机器人）
/reseed go         执行辅种
/config            查看当前配置（密钥脱敏）
/sites             查看站点和 Cookie 状态
/ua 浏览器UA       查看或设置所有站点共用的浏览器 User-Agent
/logs [行数]       查看最近运行和调试日志（可折叠，自动脱敏）
/update            立即从 Git 拉取新版本并热部署（无需重启 Docker）
/reload            重新读取配置文件
```

## Git 自动热更新（无需重启 Docker）

- 默认指向公开仓库 `https://github.com/ricowu0125/ptmanager.git`（`main` 分支），每天自动检查一次，也可随时发送 `/update` 立即触发。
- 代码克隆在独立 Docker 卷 `/opt/pt` 中，拉到新提交后通过 `os.execve` 原地替换容器内 Python 进程（PID 1 不退出，Docker 不会重启），配置 `/config`、SQLite 数据库和 Telegram 消息偏移量保持连续。
- 仅代码改动时直接热切换；若 `pyproject.toml` 依赖变化，会先重新安装依赖再切换（安装失败自动回滚）。

## 防裸视频散落与历史文件整理

为避免下载目录根路径直接散落裸视频文件（没有包裹一层文件夹，覆盖 `.mkv`/`.mp4`/`.avi`/`.mov`/`.ts`/`.m2ts`/`.rmvb`/`.wmv`/`.flv`/`.mpg`/`.vob`/`.webm`/`.iso` 等 30 种常见后缀），程序提供三层防护：

1. **新下载源头防呆**（`qbittorrent.enforce_subfolder: true`）：自动将 qBittorrent 全局布局 `torrent_content_layout` 设为 `Subfolder`，以后每个单文件下载任务自动创建子文件夹。
2. **qB 已有裸视频任务修复**：扫描 qB 中顶层直接是裸视频文件的任务：单任务用 `renameFile` 套入子文件夹；多任务辅种共享同一裸文件时，先同盘预建硬链接到子文件夹再统一 `setLocation`，待全部迁移完成后自动清理旧裸链接，**不中断做种、不破坏已有硬链接**。
3. **历史遗留裸视频清理**（`qbittorrent.tidy_orphans: true`）：在完整核对 qB 全部任务清单后，对下载目录顶层未被 qB 追踪、且非最近 60 秒写入的历史裸视频文件（及同前缀裸字幕），自动原子移入 `<片名>/<文件名>`（同盘移动保留 inode，不覆盖已有同名文件）。

可随时在 Telegram 里用 `/tidy` 预览、`/tidy go` 执行，或在容器内运行 `docker compose exec ptmanager ptmanager tidy --dry-run`。

## 硬链接与辅种

qB 把任务标成完成后：

1. 核对本机文件存在且大小一致，异常则打上 `hardlink-error`。
2. 用 TMDB 查标准名（中文优先），电影和剧集都直接放在 `hardlink.root` 下：
   - `盗梦空间 (2010)/盗梦空间 (2010).mkv`
   - `标题 (2010)/第 1 季/标题 S01E01.mkv`
3. 成功后打上 `hardlinked`，原下载目录文件不动，接着用原始文件做辅种（即使本地单文件已套入子文件夹、远端种子是裸单文件，也能自动对齐目录直接辅种，校验到 100% 才开始做种）。

## 测试

```bash
pytest
```
