# Changelog

所有值得关注的变更与版本更新记录均按时间倒序维护在此文件；每次推送 `v*` 标签时，GitHub Actions 会自动构建多架构 Docker 镜像（`amd64 + arm64`）并发布至 [GitHub Releases](https://github.com/blu-jeans/gd_strm_sync/releases)。

---

## [v2.1.1] - 2026-12-17

### 核心亮点：Emby 多剧删除库根去重保护 & GitHub Actions 多架构自动构建发布

### 重要修复 (Fixed)

- **修复同媒体库一次删除多部剧/片时 Emby 反复刷新库根 (`strm_fin.py`)**
  - `_dedupe_created_by_emby_locations()` 触发条件由仅 `cnt_created > 1` 放宽为 `(cnt_created + cnt_deleted) > 1`。
  - 对于已清空不存在的整剧/整片 `Deleted` 目录（Emby `LibraryMonitor` 会将其向上回溯到所属库根），同样按 Emby `VirtualFolders.Locations` 合并为 **每库最多 1 条** 代表性 `Deleted`；若该库本次已有 `Created` 覆盖则直接并入，彻底避免单次清理几十部影片时 Emby 重复排队刷新同一媒体库根目录。

### 工程自动化 (CI/CD)

- **全面切换至 GitHub Actions 多架构自动构建与发版 (`.github/workflows/docker-publish.yml`、`release.yml`)**
  - 推送 `main` 或 `v*` 标签自动交叉构建 `linux/amd64` 与 `linux/arm64` 双架构镜像并推送至 `ghcr.io/blu-jeans/gd_strm_sync:latest` 及对应版本标签；
  - 推送 `v*` 标签自动提取 `CHANGELOG.md` 发布 GitHub Release；
  - 优化 `Dockerfile` 中 `rclone` 下载参数（`curl -fsSLO`）与 `.dockerignore` 精简镜像体积。

---

## [v2.1.0] - 2026-12-10

### 核心亮点：媒体根目录智能折叠、Emby 库根去重、自适应分波次流控与近期变更补推

- 同一部剧下多季/多画质目录自动折叠为 1 条剧根目录通知；新增 `VirtualFolders` 库根去重、自适应分波次推送（保护 Emby SQLite WAL）以及「补推近期变更」零 API 补偿工具。

---

## [v2.0.0] - 2026-12-08

### 核心亮点：同盘 `--fast-list` 合并加速引擎与「视频转 STRM + 其他文件差量直下」双模式

- 零 FUSE 递归遍历、同团队盘单次 `--fast-list` 合并分派、神医助手 `*-mediainfo.json` 保护与清理、防误删双阈值熔断、只读预览 (Dry-Run) 与双 Cron 定时调度。
