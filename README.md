# ⚡ STRM Sync Panel (v2.1)

基于 **FastAPI + SQLite + APScheduler + SSE 实时日志流** 打造的 **Google Drive / Rclone 全库 STRM 同步与可视化控制面板**。

它将远端网盘中的视频文件高效转换为本地 `.strm` 文件供 Emby / Jellyfin 播放，同时将字幕、海报、NFO、音轨等其他非视频文件精准差量同步到本地 STRM 目录；并通过 **同团队盘合并单次 `--fast-list`**、**神医助手 `*-mediainfo.json` 智能保护**、**防误删双阈值熔断** 与 **只读预览模式 (Dry-Run)**，让几十万级文件的大库定期查漏补缺安全、省流、极速。

本项目完全容器化，原生支持 **AMD64 / ARM64** 多架构运行。

> **Author**: hyq  
> **Version**: v2.1.1 (2026-12-17) · [版本更新日志](CHANGELOG.md) · 多架构镜像：`ghcr.io/blu-jeans/gd_strm_sync:latest`（GitHub Actions 自动构建 `amd64 + arm64`）

---

## 🌟 v2.0 重大更新亮点

### 1. 同盘合并加速引擎（4x~6x 提速，绝不扫 FUSE 挂载）
- **零 FUSE 递归遍历**：全程直连 `rclone lsjson -R --fast-list --files-only --no-mimetype`，彻底避免扫描 `/mnt/*` rclone FUSE 挂载造成的卡顿与限流。
- **同 Shared Drive 单次拉取自动分派**：如果同一团队盘（同一个 rclone remote）下配置了多个媒体库子目录（例如 `gdrive:/movies`、`gdrive:/series`、`gdrive:/anime` 等），全库一次跑时引擎会自动合并，**仅执行 1 次全盘 `--fast-list`**，随后在内存中按子路径前缀精准切分并分别写入各源缓存，大幅减少 API 次数与等待时间。
- **跨盘并行**：不同 rclone remote（特别是配置了独立 Service Account 池的多个团队盘）按 `SOURCE_CONCURRENCY` 并发拉取。

### 2. 「视频转 STRM，其他文件差量直下」双模式
- **全非视频模式 (`all_others`，v2.0 默认推荐)**：所有视频后缀（`.mkv/.mp4/.ts/.m2ts/.avi/.iso` 等）生成 `.strm`；其余全部非视频文件（外挂字幕 `.ass/.srt/.sup/.sub/.vtt`、海报 `.jpg/.png/.webp`、描述 `.nfo`、音轨 `.flac/.mp3`、歌词/文档等）直接同步到 STRM 同级目录。
- **后缀白名单模式 (`whitelist`)**：向下兼容 v1.x，仅同步自定义后缀列表中的文件。
- **零浪费定向下载**：先在内存中按 `(Size, ModTime)` 将云端非视频文件与本地 `os.scandir` 结果精准比对——**无变更则 0 次 `rclone copy`**；仅当存在新增或修改文件时，把精确相对路径写入清单并通过 `rclone copy --files-from-raw --no-traverse` 定向拉取（天然兼容 `#`、`[]`、空格等特殊字符，并自动修正属主为 `EMBY_UID:EMBY_GID`）。
- **超大非视频体积保护**：默认跳过超过 `500 MB` 的异常非视频文件（可在系统设置调整），防止云盘误存超大压缩包撑爆宿主机 SSD。

### 3. 精准查漏清残 & 神医助手 (`Strm Assistant`) 友好设计
- **不变绝不碰 `mtime`**：比对本地 `.strm` 内容时自动忽略末尾换行符差异，内容一致绝不覆写，避免触发 Emby 对几十万文件的无谓重扫。
- **同名前缀换封装自动修正**：若云盘某影片从 `Movie.mp4` 洗版为 `Movie.mkv`（同名 `.strm` 指向路径变化），引擎会自动原子覆写 `.strm` 并清除旧的 `Movie-mediainfo.json`，让神医助手自动提取新视频的媒体信息。
- **精准保护与清理 `*-mediainfo.json`**：有效 `.strm` 配套的 `*-mediainfo.json` 绝对保留不被误删；当视频已在云盘被删除（如洗版脚本删旧版）时，同步精准清除本地失效 `.strm`、孤儿 `*-mediainfo.json`、多余非视频文件与空目录。
- **受保护子目录 (`protected_subdirs`)**：每个同步源均可配置受保护的相对子目录列表，自底向上清理空目录时绝不删除 Emby 正在监控的根分类目录。

### 4. 防误删熔断器 + 只读预览 (Dry-Run)
- **只读预览模式 (`🔍 只读预览`)**：完整拉取云盘并与本地逐文件比对，在控制台输出精确增删与待下载数量，**不修改磁盘上任何文件**；支持全库、分组、多选和单源预览。
- **远端空列表硬中止**：若云盘因接口波动返回 0 文件而本地已有 `.strm`，直接硬中止本源清理，杜绝误清空。
- **单库删除量熔断**：当单库拟删除文件数同时超过 **比例阈值（默认 `20%`）** 且超过 **绝对件数阈值（默认 `200`）** 时，自动拦截删除（保留新增）并将任务标记为橙色 `熔断/警告`；确认属于有意大洗版后，勾选 **`🔓 突破熔断`** 重跑即可放行。

### 5. 多维分类管理与全场景同步入口
- **同步源分类标签页**：左侧栏划分为 **📂 全部源**、**📅 日常高频 (`daily`)**、**🎬 电影库 (`movies`)**、**📺 剧集库 (`series`)**、**🎵 其他 (`others`)**，切到任意分类均可点击 **`⚡ 同步当前分类`** 一键同步。
- **全场景触发方式**：
  - **🌐 全库一次跑**：一键同步全部启用的同步源（自动触发同盘合并加速）。
  - **📅 日常高频库**：仅同步 `daily` 分类的高频更新库（几秒完成）。
  - **📦 常规大库**：一键同步除 `daily` 外的全部非日常大库。
  - **✅ 多选批量跑**：在同步源卡片上勾选任意多个库，一键预览或强刷。
  - **🎯 单库独立跑**：每张卡片均提供 **`🔍 预览`** / **`⚡ 强刷`** / **`🚀 缓存`**、置顶、启用/停用、拖拽排序、编辑与删除。
- **JSON 批量导出 / 导入**：支持在「同步源管理」一键 **`📤 导出`** 全部源配置为 JSON 备份，或 **`📥 导入`** 快速迁移；也支持通过环境变量 `PRESETS_FILE` 挂载 JSON 在首次启动时自动导入。

### 6. 双 Cron 独立定时 & 智能折叠分波次 Emby 增量通知 (v2.1 升级)
- **双定时引擎**：在「系统设置」可独立配置 **📅 日常高频库 Cron**（如每天 23:30 仅跑日常库）与 **🌐 主定时 Cron**（如每周日 04:00 全库查漏，作用范围可选全库 / 常规大库 / 日常库），留空即为关闭；状态看板实时显示下一次触发时间。
- **媒体根目录智能折叠 (`{tmdb-xxx}` / `Season`) + 同库新剧去重**：
  - 一次性批量汇总几十上百部多季多画质新剧时，引擎自动将同一部剧下的 `S01/1080p`、`S01/2160p.hdr`、`S02/1080p` 折叠合并为 **1 条剧集根目录**通知；已有剧追更单叶目录仍精准推送该叶目录 `Modified` 实现最小扫库；整剧删除折叠为 1 条 `Deleted`。
  - 推送前自动查询 Emby `/emby/Library/VirtualFolders`，将落在**同一已注册库根路径**下的多条全新剧 `Created` 合并为 **1 次** 触发，避免 Emby 内部向上回溯重复排队刷新同一目录，同时保留既有剧 `Modified` / `Deleted` 的单剧/单季定点精度。
- **自适应分波次流控**：
  - 小批量（≤30 部，如日常追更）采用快速模式（间隔 1.5s 秒级入库）；
  - 大批量（31~500 部，如月度批量汇总上百部新剧）自动切换为慢速分波次流控（默认 **每批 12 部、间隔 10 秒**，最大上限默认 **500 部**，均可在「系统设置」自定义），既无需全库扫描，又给 Emby / 神医助手留足消化时间保护 SQLite WAL。
  - 容器内读取 `127.0.0.1` / `localhost` 时自动转换为 `host.docker.internal` 访问宿主机 Emby。
  - **事后补推近期变更 (`🔔 补推近期变更`)**：若同步时忘记勾选通知 Emby，可直接在看板按时间窗口（`1h / 2h / 6h / 24h / 72h`）与库分类零云盘 API 秒扫本地近期新增 STRM，走同一套智能折叠与分波次流控补推给 Emby。
  - 完整机制原理与大库目录挂载最佳实践详见：[📖 Emby 高效局部增量刷新机制与最小扫库实践指南](docs/EMBY_PARTIAL_REFRESH_GUIDE.md)。
- **历史记录与在线回看**：历史任务表新增 **目标范围**、**预览/熔断徽章**、**孤儿 MI/空目录清理统计**，支持直接点击 **`👁️ 查看`** 在运行控制台回看任意历史任务的完整日志，或点击 **`📥 下载`** 导出日志文件。

---

## 🚀 快速部署指南

### 1. 准备工作目录
在宿主机上创建工作目录（例如 `/root/strm-sync`），并在目录内新建 `docker-compose.yml`。

### 2. 编写 `docker-compose.yml`
```yaml
version: '3.8'

services:
  strm-sync-panel:
    image: ghcr.io/blu-jeans/gd_strm_sync:latest
    container_name: strm-sync-panel
    restart: always
    ports:
      - "9000:8000"
    extra_hosts:
      # 允许容器内通过 host.docker.internal 访问宿主机 Emby（用于增量刷新通知）
      - "host.docker.internal:host-gateway"
    environment:
      # 宿主机上 emby 用户的 UID 和 GID，请执行 `id emby` 按实际结果替换
      - EMBY_UID=998
      - EMBY_GID=997
      # 容器内允许浏览与映射的安全根路径（需与下方 volumes 保持一致）
      - GD_ROOT=/mnt
      - STRM_ROOT=/mnt/strm
      - TZ=Asia/Shanghai
      # 可选：自定义 JWT 密钥（公网暴露强烈建议修改）
      # - JWT_SECRET=your_random_secret_string
      # 可选：首次启动自动从挂载的 JSON 文件导入同步源
      # - PRESETS_FILE=/app/cache/presets.json
      # 可选：挂载外部 Emby 凭据文件（包含 EMBY_BASE= 与 EMBY_API_KEY=）
      # - EMBY_ENV_FILE=/app/emby.env
    volumes:
      # 持久化 SQLite 数据库、云盘索引缓存与按天滚动日志
      - ./cache:/app/cache
      - ./logs:/app/logs
      # 挂载宿主机 rclone 配置文件目录 (只读)
      - /root/.config/rclone:/root/.config/rclone:ro
      # 挂载宿主机 rclone Service Account 证书目录 (只读，未使用 SA 可删去此行)
      - /root/accounts:/root/accounts:ro
      # 挂载宿主机媒体根目录与 STRM 输出目录 (按实际路径修改)
      - /mnt:/mnt
      # 可选：挂载 Emby 凭据文件供增量通知自动读取
      # - /path/to/emby.env:/app/emby.env:ro
```

### 3. 启动或平滑升级
```bash
# 首次启动
docker compose up -d

# 从 v1.x 平滑升级至 v2.0（数据库表自动无损迁移，原有账号、源配置与历史记录全部保留）
docker compose pull && docker compose up -d
```

启动后访问 `http://<服务器IP>:9000` 即可使用（升级后建议 `Ctrl+F5` 强制刷新浏览器缓存）。

---

## 🔑 默认登录凭据与密码重置

- **默认用户名**：`admin`
- **默认密码**：`admin123`

> ⚠️ 首次登录后请立即在 **系统设置 → 安全修改管理员密码** 中修改默认密码。

忘记密码时可在宿主机终端执行：
```bash
docker exec -it strm-sync-panel python reset_password.py
```

---

## ⚙️ 环境变量说明

| 环境变量 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `EMBY_UID` | `998` | 宿主机 Emby 用户 UID（执行 `id emby` 获取），用于自动修正新建 `.strm`、目录与下载的非视频文件属主。 |
| `EMBY_GID` | `997` | 宿主机 Emby 用户 GID。 |
| `GD_ROOT` | `/mnt` | 面板目录选择器允许浏览的云盘挂载根路径白名单。 |
| `STRM_ROOT` | `/mnt/strm` | 本地 STRM 输出根路径白名单。 |
| `TZ` | `Asia/Shanghai` | 容器时区，确保定时 Cron 触发时间与日志时间戳准确。 |
| `JWT_SECRET` | 内置默认值 | 登录鉴权 JWT 密钥，建议在生产环境自定义为随机长字符串。 |
| `PRESETS_FILE` | *(空)* | 可选外部 JSON 预设文件路径（如 `/app/cache/presets.json`），容器启动时自动无损增量导入其中的同步源。 |
| `EMBY_ENV_FILE` | *(空)* | 可选外部 Emby 凭据文件路径（含 `EMBY_BASE` 与 `EMBY_API_KEY`），当面板未手动填写时自动继承。 |

---

## 📋 同步源 JSON 导入格式示例

可在「同步源管理」点击 **`📥 导入`** 上传如下结构的 JSON 文件（或导出当前配置作为模板）：

```json
[
  {
    "name": "movies_main",
    "library_label": "电影库",
    "sync_group": "movies",
    "gd_path": "/mnt/gd/movies",
    "strm_path": "/mnt/strm/movies",
    "remote_path": "gdrive:/movies",
    "sync_metadata": 1,
    "drive_type": "GoogleDrive",
    "is_pinned": 0,
    "enabled": 1,
    "protected_subdirs": ["2020s", "1990s"]
  },
  {
    "name": "hot_series_daily",
    "library_label": "日常热播剧",
    "sync_group": "daily",
    "gd_path": "/mnt/gd_daily/hot_series",
    "strm_path": "/mnt/strm/hot_series",
    "remote_path": "gdrive_daily:/hot_series",
    "sync_metadata": 1,
    "drive_type": "GoogleDrive",
    "is_pinned": 1,
    "enabled": 1,
    "protected_subdirs": []
  }
]
```

> `sync_group` 可选值：`daily`（日常高频）、`movies`（电影库）、`series`（剧集库）、`others`（其他）。

---

## 🛠️ 自行构建与多架构推送

仓库已内置构建脚本 `build_and_push.ps1`（Windows PowerShell）与 `build_and_push.sh`（Linux/macOS），支持单架构快速本地构建或 Docker Buildx 跨平台编译（`linux/amd64` + `linux/arm64`）并推送至 Docker Hub：

```bash
# 多架构构建并推送示例
docker buildx build --platform linux/amd64,linux/arm64 -t fckipk/strm-sync-panel:latest --push .
```

---

## 📁 数据持久化与日志防撑爆

- **SQLite 数据库与索引缓存**：持久化在 `./cache/strm_sync.db` 与 `./cache/<source_name>.json`，容器重建或镜像升级均不会丢失数据；v2.0 已修复配置初始化覆盖问题，所有系统设置重启后持久保留。
- **按天滚动日志**：写入 `./logs/sync_YYYY-MM-DD.log`，每次任务结束自动执行清理（默认保留 14 天且总容量上限 80 MB），防止日志长期堆积占满磁盘。
