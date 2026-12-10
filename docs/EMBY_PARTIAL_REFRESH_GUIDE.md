# Emby 高效局部增量刷新机制与最小扫库实践指南

> 本文档总结了大库（数十万级 `.strm`）场景下 Emby 局部增量刷新的底层行为规律与 `STRM Sync Panel` v2.1 的四层防重扫实现，帮助避免反复触发全库扫描（`Scan media library`）与 SQLite WAL 写锁卡死。

---

## 一、核心痛点：为什么不能全库扫，也不能盲目逐文件通知

1. **全库扫描 (`Scan media library`) 的代价**
   - 在几十万级 `.strm` 媒体库上触发全库扫描，Emby 需要遍历整棵目录树并持续写入 `library.db`，极易造成 `library.db-wal` 膨胀到数 GB、SQLite 写锁饥饿，最终导致前端首页、搜索与播放卡死。
2. **盲目逐文件 / 逐目录推送的陷阱**
   - 一次性批量汇总几十上百部新剧（往往横跨上千集、上百个季/画质叶子目录）时，如果对每个 `.strm` 或每个叶子目录都直接调用一次 `/emby/Library/Media/Updated`，短时间涌入上百上千个刷新事件同样会塞爆 `LibraryMonitor` 与元数据插件写库队列。

---

## 二、Emby 内部 `LibraryMonitor` 工作原理

Emby 局部刷新的官方核心接口为：

```http
POST /emby/Library/Media/Updated
X-Emby-Token: <EMBY_API_KEY>
Content-Type: application/json

{
  "Updates": [
    { "Path": "/mnt/strm/...", "UpdateType": "Created" }
  ]
}
```

生产日志实证的三条关键内部行为：

1. **约 60 秒内置防抖（Debounce）**
   - 收到 `/emby/Library/Media/Updated` 请求返回 `204 No Content` 后，Emby 不会立刻扫盘，而是缓冲合并约 **60 秒**再由 `LibraryMonitor` 触发实际刷新。
2. **关键分水岭：已有目录（`Modified` / `Deleted`）vs 全新未入库目录（`Created`）**
   - **已有作品更新（`Modified` / `Deleted`）**：Emby 数据库中已存在该路径节点，刷新范围**严格收敛在单部电影、单部剧集或单季目录**，几乎零额外 IO。
   - **全新未入库作品（`Created`）**：由于数据库中尚无该新作品文件夹记录，Emby 会**沿路径向上回溯**，直到命中最近一层已注册的媒体库根路径（`VirtualFolders.Locations`，例如 `/mnt/strm/series/now` 或 `/mnt/strm/series/archive/ENG_PART3`），再向下扫描发现新作品。
3. **同库多部新剧的重复排队陷阱**
   - 若同一个 `VirtualFolders.Location` 下一次新增 30 部新剧，且分多波次发送了 30 条 `Created`，Emby 会在每波回溯时把同一个父目录重复排队刷新多次。因此**必须按 Emby 已注册 `Locations` 对同库 `Created` 去重合并**。

---

## 三、四层最小扫库刷新策略（本项目 v2.1 落地架构）

实现源码位于 [`strm_fin.py`](../strm_fin.py)（核心函数：`resolve_media_root`、`collapse_emby_updates`、`_fetch_emby_library_locations`、`_dedupe_created_by_emby_locations`、`notify_emby`、`scan_recent_for_emby`）。

### 第 1 层：媒体根目录智能折叠（`collapse_emby_updates`）
先按目录名识别媒体根目录（命中 `{tmdb-xxx}` / `{imdb-xxx}` / `{tvdb-xxx}`，或自动向上剥离 `S01` / `Season 1` / `Specials` / `1080p` / `2160p.hdr` / `2160p.dv`）：

| 变动场景 | 折叠策略 | `UpdateType` | 实际效果 |
| :--- | :--- | :--- | :--- |
| **全新剧集 / 电影**（含多季多画质） | 合并为 **1 条**媒体根目录通知 | `Created` | 10 季 × 2 画质 = 20 个叶子目录 → 折叠为 1 条 |
| **已有剧集单叶追更**（仅 1 个既有叶子更新，无新季） | 保留**叶子目录**不向上折叠 | `Modified` | 外科手术级精度，仅刷该季该画质 |
| **已有剧集多叶变动或新增整季** | 合并为 **1 条**剧集根目录通知 | `Modified` | 避免同剧反复触发多次刷新 |
| **整部剧 / 电影删除** | 合并为 **1 条**媒体根目录通知 | `Deleted` | 快速清库，不残留失效条目 |

### 第 2 层：`VirtualFolders` 同库新剧去重（`_dedupe_created_by_emby_locations`）
推送前自动调用 `GET /emby/Library/VirtualFolders` 读取 Emby 全部已注册 `Locations`（按路径长度降序做最长前缀匹配）：
- **所有 `Created` 事件**：若多条新作品落在**同一个已注册 `Location`** 下，自动去重合并为 **1 条**触发——Emby 向上回溯一次即可将该 `Location` 下的全部新作品一次性扫描入库，彻底消除重复排队。
- **所有 `Modified` / `Deleted` 事件**：**绝不做父目录合并**，始终保持单剧/单季/单叶级定点精度。

### 第 3 层：自适应分波次流控（保护 SQLite WAL & 插件写库）
对折叠去重后的列表按总量分级限速（均可在面板「系统设置」自定义）：
- **小批量（`≤ 30` 条，如日常追更）**：快速温和模式，逐批间隔 `1.5s`，秒级入库。
- **大批量（`31 ~ 500` 条，如月度跨多分区汇总）**：慢速分波次模式，默认 **每波 12 条、波次间隔 10 秒**，给 Emby 与媒体信息提取插件留足消化时间，防止 WAL 膨胀。
- **超大规模保护（`> 500` 条）**：自动熔断跳过局部推送，防止瞬时压垮数据库。

### 第 4 层：零云盘 API 事后补推（`--notify-recent-hours`）
若同步时忘记勾选通知 Emby，或外部工具手动写入了 `.strm`：
- 无需重新请求云盘 API，直接通过本地 `os.scandir` 按 `mtime` 扫描近 `1h / 2h / 6h / 24h / 72h` 内新写入的 `.strm`；
- 按同目录全部 `.strm` 的最早 `mtime` 推断属于全新（`Created`）还是追更（`Modified`）；
- 复用完全一致的第 1~3 层逻辑精准补推给 Emby。

---

## 四、目录挂载与 Emby 侧配套最佳实践

1. **大库按子目录分卷挂入 Emby `Locations`（缩小 `Created` 回溯半径）**
   - Emby 支持为同一个媒体库添加多个子目录路径（例如将归档剧集拆分为 `Archive_PART1`、`Archive_PART2`、`Archive_PART3`，每卷几百部）。
   - 新增 1 部新剧时，Emby `Created` 向上回溯**只停在该分卷路径**，不会波及其他分卷。
2. **关闭 Emby 实时监控（`EnableRealtimeMonitor = false`）**
   - 几十万级 STRM 目录开启 inotify 既占句柄又易在批量同步时引发扫描风暴；应统一关闭，改由本面板在写完 `.strm` 与字幕/NFO 后通过 API 精准驱动。
3. **严守“不变绝不碰 `mtime`”**
   - 仅当 `.strm` 目标路径新增或发生变化（如洗版换封装 `.mp4 → .mkv`）时才覆写并清理对应旧的 `*-mediainfo.json`，内容一致绝不触发写入。
4. **控制数据库与插件并发**
   - 推荐 Emby `system.xml` 保持合理的 `DatabaseCacheSizeMB`（如 `1024`）与 `MaxLibraryDatabaseConnections`（如 `8`），并限制神医助手（`Strm Assistant`）等插件的并发写库线程数。
5. **Docker 容器访问宿主机 Emby**
   - 在 `docker-compose.yml` 配置 `extra_hosts: ["host.docker.internal:host-gateway"]`，本引擎在检测到容器环境（`/.dockerenv`）时会自动将 `127.0.0.1` / `localhost` 转换为 `host.docker.internal`。

---

## 五、实测参考基线

在 36 万+ `.strm` 的生产剧集库中，一次性新增 **974 集**（分布在 `105` 个叶子目录、`59` 部剧集）：
- **零云盘 API 补推扫描耗时**：`~89s`
- **入库完整度**：**59/59 部剧集、974/974 集** 100% 自动刮削入库（0 缺封面、0 缺 ProviderIds）
- **全库扫描状态**：`Scan media library` 全程保持 `Idle`（从未触发）
- **SQLite WAL 表现**：`library.db-wal` 全程稳定在 **`5 ~ 7 MB`**，无任何锁库卡顿

---

## 六、API 调用速查片段

### 1. 查询 Emby 已注册媒体库根路径（用于 `Created` 去重）
```bash
curl -sS -H "X-Emby-Token: $EMBY_API_KEY" \
  "$EMBY_BASE/emby/Library/VirtualFolders" | jq -r '.[].Locations[]'
```

### 2. 触发单次定点局部刷新
```bash
curl -sS -X POST "$EMBY_BASE/emby/Library/Media/Updated" \
  -H "X-Emby-Token: $EMBY_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "Updates": [
      { "Path": "/mnt/strm/series/now/Show Name (2026) {tmdb-12345}", "UpdateType": "Modified" }
    ]
  }'
```
