#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
GD Emby 高效率通用 STRM 同步引擎 (strm_fin.py v2.0)

核心升级：
1. 同 Shared Drive 自动合并单次 `rclone lsjson -R --fast-list --files-only --no-mimetype`，
   不同 Shared Drive 独立 SA 池并行拉取，大幅缩短多库全量同步耗时。
2. 绝对不遍历 rclone FUSE 挂载；完整兼容本地 cache/<source>.json 缓存极速复用。
3. 通用规则：视频转 .strm，其他非视频文件（默认全部非视频，或可选后缀白名单）按内存
   (Size, ModTime) 差量比对，仅通过 `rclone copy --files-from-raw --no-traverse` 定向下载变更项
   （无变动则 0 次 rclone copy，带单文件体积上限防撑爆磁盘）。
4. 精准比对现有 .strm（忽略末尾换行差异，内容不变绝不改写 mtime）；同 stem 换容器自动更新
   .strm 并清除旧 -mediainfo.json 触发神医重新提取。
5. 保护有效 .strm 配套的 *-mediainfo.json，精准清理已删 .strm、孤儿 *-mediainfo.json、
   多余非视频文件及空目录（严格保护根目录与 protected_subdirs）。
6. 内置远端空列表硬中止与防误删熔断器（删除量 >20% 且 >200 拦截，支持 --force-delete 放行）。
7. 支持 --dry-run 只读预览、--notify-emby 温和分批通知 Emby、以及 JSON/INI 双配置输入。
"""
from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.request
from collections import defaultdict
from configparser import ConfigParser
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Set, Tuple

try:
    import pwd
except ImportError:
    pwd = None

# 强制行缓冲输出，保证 FastAPI SSE 控制台实时流式显示
if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(line_buffering=True)
    except Exception:
        pass

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CACHE_DIR = os.path.join(BASE_DIR, "cache")
DEFAULT_CONFIG_FILE = os.path.join(BASE_DIR, "strm_config.ini")

JUNK_FILES = {".ds_store", "thumbs.db", "desktop.ini", ".trashes"}
IGNORE_SUFFIXES = (".tmp", ".part", ".!qb", ".crdownload")

VIDEO_EXTS = {
    ".mkv", ".mp4", ".avi", ".mov", ".wmv", ".flv", ".webm", ".m4v",
    ".mpg", ".mpeg", ".m2ts", ".mts", ".ts", ".iso", ".dat", ".vob",
    ".rmvb", ".rm", ".3gp", ".asf", ".divx", ".f4v", ".ogm", ".bdmv",
}

VIDEO_EXT_PRIORITY = {
    ".mkv": 100,
    ".mp4": 90,
    ".m2ts": 85,
    ".ts": 80,
    ".iso": 75,
    ".mov": 70,
    ".avi": 60,
    ".webm": 55,
    ".wmv": 50,
}

DEFAULT_METADATA_EXTS = {
    ".nfo", ".jpg", ".jpeg", ".png", ".svg", ".webp", ".tbn",
    ".ass", ".srt", ".sup", ".ssa", ".sub", ".idx", ".vtt",
    ".mp3", ".flac", ".wav", ".aac", ".lrc", ".cue", ".txt", ".pdf",
}

RCLONE_LIST_FLAGS = [
    "--recursive",
    "--fast-list",
    "--files-only",
    "--no-mimetype",
    "--drive-skip-gdocs",
    "--tpslimit", "12",
    "--tpslimit-burst", "24",
    "--retries", "5",
    "--low-level-retries", "10",
    "--contimeout", "30s",
    "--timeout", "5m",
]

RCLONE_COPY_FLAGS = [
    "--no-traverse",
    "--transfers", "8",
    "--checkers", "16",
    "--drive-skip-gdocs",
    "--tpslimit", "12",
    "--tpslimit-burst", "24",
    "--retries", "5",
    "--low-level-retries", "10",
    "--contimeout", "30s",
    "--timeout", "5m",
]


def detect_target_owner(strm_root: str) -> Tuple[Optional[int], Optional[int]]:
    """优先使用 EMBY_UID/EMBY_GID 环境变量，其次系统 emby 用户，再次继承父目录属主。"""
    target_uid = None
    target_gid = None
    env_uid = os.environ.get("EMBY_UID")
    env_gid = os.environ.get("EMBY_GID")
    if env_uid:
        try:
            target_uid = int(env_uid)
        except ValueError:
            pass
    if env_gid:
        try:
            target_gid = int(env_gid)
        except ValueError:
            pass
    if target_uid is not None or target_gid is not None:
        return target_uid, target_gid

    if pwd is not None:
        try:
            pw = pwd.getpwnam("emby")
            return pw.pw_uid, pw.pw_gid
        except KeyError:
            pass

    curr = os.path.abspath(strm_root)
    while True:
        if os.path.exists(curr):
            try:
                st = os.stat(curr)
                return st.st_uid, st.st_gid
            except OSError:
                break
        parent = os.path.dirname(curr)
        if parent == curr:
            break
        curr = parent
    return None, None


def safe_chown(path: str, uid: Optional[int], gid: Optional[int]) -> None:
    if os.name == "nt" or (uid is None and gid is None):
        return
    try:
        os.chown(path, uid if uid is not None else -1, gid if gid is not None else -1)
    except OSError:
        pass


def ensure_dir_with_chown(dirpath: str, stop_at: str, uid: Optional[int], gid: Optional[int]) -> None:
    if os.path.isdir(dirpath):
        return
    to_chown: List[str] = []
    cur = os.path.normpath(dirpath)
    stop_norm = os.path.normpath(stop_at)
    while cur and cur != stop_norm and not os.path.exists(cur):
        to_chown.append(cur)
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent
    os.makedirs(dirpath, exist_ok=True)
    for d in reversed(to_chown):
        if os.name != "nt":
            try:
                os.chmod(d, 0o775)
            except OSError:
                pass
        safe_chown(d, uid, gid)


def atomic_write_text(filepath: str, content: str, uid: Optional[int], gid: Optional[int]) -> None:
    parent = os.path.dirname(filepath)
    fd, tmp_path = tempfile.mkstemp(prefix=".strmtmp_", dir=parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(content)
        if os.name != "nt":
            try:
                os.chmod(tmp_path, 0o664)
            except OSError:
                pass
            safe_chown(tmp_path, uid, gid)
        os.replace(tmp_path, filepath)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def parse_rclone_mtime(ts_str: str) -> float:
    if not ts_str:
        return 0.0
    s = ts_str.strip()
    try:
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        if "." in s:
            dot = s.index(".")
            tz_pos = len(s)
            for idx in range(dot + 1, len(s)):
                if s[idx] in "+-":
                    tz_pos = idx
                    break
            frac = (s[dot + 1 : tz_pos][:6]).ljust(6, "0")
            s = s[: dot + 1] + frac + s[tz_pos:]
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        return 0.0


def split_remote_path(remote_path: str) -> Tuple[str, str]:
    """拆分 'gdrive:/movies' -> ('gdrive:', 'movies')"""
    rp = (remote_path or "").strip()
    if ":" not in rp:
        return rp + ":", ""
    rem, sub = rp.split(":", 1)
    return rem.strip() + ":", sub.strip("/")


def save_source_cache(source_name: str, items: List[dict]) -> None:
    try:
        os.makedirs(CACHE_DIR, exist_ok=True)
        cache_file = os.path.join(CACHE_DIR, f"{source_name}.json")
        fd, tmp = tempfile.mkstemp(prefix=f".cache_{source_name}_", dir=CACHE_DIR)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(items, f, ensure_ascii=False)
            os.replace(tmp, cache_file)
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
    except Exception as e:
        print(f"[{source_name}] WARNING: 写入缓存失败: {e}")


def load_source_cache(source_name: str) -> Optional[List[dict]]:
    cache_file = os.path.join(CACHE_DIR, f"{source_name}.json")
    if not os.path.isfile(cache_file):
        return None
    try:
        with open(cache_file, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        print(f"[{source_name}] WARNING: 读取缓存失败，将回退重新拉取: {e}")
        return None


def rclone_lsjson(target: str) -> Tuple[List[dict], float]:
    cmd = ["rclone", "lsjson", target, *RCLONE_LIST_FLAGS]
    print(f"[RCLONE] Executing: lsjson --fast-list {target}")
    t0 = time.monotonic()
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    cost = time.monotonic() - t0
    if proc.returncode != 0:
        err = (proc.stderr or "").strip()[-500:]
        raise RuntimeError(f"rclone lsjson 失败 (rc={proc.returncode}, {cost:.1f}s) {target}: {err}")
    data = json.loads(proc.stdout or "[]")
    print(f"[RCLONE] Finished {target} -> {len(data):,} files ({cost:.2f}s)")
    return data, cost


def fetch_sources_data(
    sources: List[dict],
    force_update: bool,
    source_concurrency: int,
) -> Tuple[Dict[str, List[dict]], Dict[str, str]]:
    """
    智能分组拉取云端数据：
    - 非强制模式下优先命中 cache/<name>.json；
    - 需要从 GD 拉取的源按 Shared Drive(remote) 自动分组：
      同一 remote 下 >=2 个源或包含根目录源 -> 单次全盘 --fast-list + 内存前缀切分 + 分别写入各源缓存；
      不同 Shared Drive 使用独立 SA 池并行拉取。
    """
    data_map: Dict[str, List[dict]] = {}
    err_map: Dict[str, str] = {}
    need_fetch: List[dict] = []

    for s in sources:
        name = s["name"]
        if not force_update:
            cached = load_source_cache(name)
            if cached is not None:
                print(f"[{name}] Cache hit ({len(cached):,} items)")
                data_map[name] = cached
                continue
        need_fetch.append(s)

    if not need_fetch:
        return data_map, err_map

    by_remote: Dict[str, List[dict]] = defaultdict(list)
    for s in need_fetch:
        rem, _ = split_remote_path(s["remote_path"])
        by_remote[rem].append(s)

    def fetch_remote_group(remote: str, group_sources: List[dict]) -> Tuple[Dict[str, List[dict]], Dict[str, str]]:
        ok_res: Dict[str, List[dict]] = {}
        err_res: Dict[str, str] = {}
        has_root = any(not split_remote_path(s["remote_path"])[1] for s in group_sources)

        if len(group_sources) == 1 and not has_root:
            s = group_sources[0]
            name = s["name"]
            _, sub = split_remote_path(s["remote_path"])
            target = f"{remote}{sub}"
            try:
                items, _ = rclone_lsjson(target)
                cleaned = [
                    {"Path": it.get("Path", ""), "Size": it.get("Size", 0), "ModTime": it.get("ModTime", "")}
                    for it in items
                    if not it.get("IsDir")
                ]
                save_source_cache(name, cleaned)
                ok_res[name] = cleaned
            except Exception as e:
                err_res[name] = str(e)
            return ok_res, err_res

        # 同 Shared Drive 多库合并单次 --fast-list！
        names_str = ", ".join(s["name"] for s in group_sources)
        print(f"[GROUP-FASTLIST] 同盘合并单次扫描 {remote} -> 覆盖 {len(group_sources)} 个源 ({names_str})")
        try:
            all_items, _ = rclone_lsjson(remote)
        except Exception as e:
            for s in group_sources:
                err_res[s["name"]] = str(e)
            return ok_res, err_res

        prefix_map: List[Tuple[str, str]] = []
        for s in group_sources:
            ok_res[s["name"]] = []
            _, sub = split_remote_path(s["remote_path"])
            prefix_map.append((s["name"], (sub + "/") if sub else ""))

        for it in all_items:
            if it.get("IsDir"):
                continue
            p = (it.get("Path") or "").lstrip("/")
            if not p:
                continue
            sz = it.get("Size", 0)
            mt = it.get("ModTime", "")
            for sname, pfx in prefix_map:
                if not pfx:
                    ok_res[sname].append({"Path": p, "Size": sz, "ModTime": mt})
                elif p.startswith(pfx):
                    rel = p[len(pfx) :]
                    if rel:
                        ok_res[sname].append({"Path": rel, "Size": sz, "ModTime": mt})

        for s in group_sources:
            sname = s["name"]
            save_source_cache(sname, ok_res[sname])
            print(f"[{sname}] 分派完成 -> {len(ok_res[sname]):,} files (已更新本地缓存)")

        return ok_res, err_res

    workers = max(1, min(source_concurrency, len(by_remote)))
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        futs = [pool.submit(fetch_remote_group, rem, grp) for rem, grp in by_remote.items()]
        for fut in concurrent.futures.as_completed(futs):
            r_ok, r_err = fut.result()
            data_map.update(r_ok)
            err_map.update(r_err)

    return data_map, err_map


def scan_local_tree(root_dir: str) -> Tuple[Set[str], Set[str], Dict[str, Tuple[int, float]]]:
    """使用 os.scandir 极速扫描本地 STRM 树，返回 (strms, mediainfos, others_stat)。"""
    strms: Set[str] = set()
    mediainfos: Set[str] = set()
    others: Dict[str, Tuple[int, float]] = {}

    if not os.path.isdir(root_dir):
        return strms, mediainfos, others

    stack: List[Tuple[str, str]] = [(root_dir, "")]
    while stack:
        cur_abs, cur_rel = stack.pop()
        try:
            with os.scandir(cur_abs) as it:
                for entry in it:
                    name = entry.name
                    rel = f"{cur_rel}/{name}" if cur_rel else name
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append((entry.path, rel))
                        elif entry.is_file(follow_symlinks=False):
                            low = name.lower()
                            if low.endswith(".strm"):
                                strms.add(rel)
                            elif low.endswith("-mediainfo.json"):
                                mediainfos.add(rel)
                            else:
                                st = entry.stat(follow_symlinks=False)
                                others[rel] = (st.st_size, st.st_mtime)
                    except OSError:
                        continue
        except OSError:
            continue

    return strms, mediainfos, others


def prune_empty_dirs(
    root_dir: str,
    protected_abs: Set[str],
    dry_run: bool,
    virtual_deleted_files: Optional[Set[str]] = None,
) -> int:
    if not os.path.isdir(root_dir):
        return 0
    pruned = 0
    root_norm = os.path.normpath(root_dir)
    vdel = virtual_deleted_files or set()
    all_dirs: List[str] = []
    stack = [root_norm]
    while stack:
        d = stack.pop()
        try:
            with os.scandir(d) as it:
                for e in it:
                    if e.is_dir(follow_symlinks=False):
                        p = os.path.normpath(e.path)
                        all_dirs.append(p)
                        stack.append(p)
        except OSError:
            continue

    all_dirs.sort(key=lambda x: x.count(os.sep), reverse=True)
    removed_set: Set[str] = set()
    for d in all_dirs:
        if d == root_norm or d in protected_abs:
            continue
        try:
            with os.scandir(d) as it:
                entries = list(it)
            if not entries:
                if not dry_run:
                    os.rmdir(d)
                removed_set.add(d)
                pruned += 1
            elif dry_run:
                all_gone = True
                for e in entries:
                    ep = os.path.normpath(e.path)
                    if e.is_dir(follow_symlinks=False):
                        if ep not in removed_set:
                            all_gone = False
                            break
                    elif ep not in vdel:
                        all_gone = False
                        break
                if all_gone:
                    removed_set.add(d)
                    pruned += 1
        except OSError:
            pass
    return pruned


def sync_one_source(
    src: dict,
    remote_items: List[dict],
    gcfg: dict,
    dry_run: bool,
    force_delete: bool,
) -> dict:
    t0 = time.monotonic()
    name = src["name"]
    gd_root = src["gd"].rstrip("/")
    strm_root = os.path.normpath(src["strm"])
    remote_path = src["remote_path"]
    sync_metadata = int(src.get("sync_metadata", 1))
    protected_subdirs = src.get("protected_subdirs") or []

    sync_other_mode = gcfg.get("sync_other_mode", "all_others")
    metadata_exts = gcfg.get("metadata_exts", DEFAULT_METADATA_EXTS)
    max_dl_bytes = int(gcfg.get("max_download_size_mb", 500)) * 1024 * 1024
    max_del_ratio = float(gcfg.get("max_delete_ratio", 0.20))
    max_del_abs = int(gcfg.get("max_delete_abs", 200))

    res = {
        "name": name,
        "status": "ok",
        "error": "",
        "items_parsed": 0,
        "remote_others": 0,
        "strm_written": 0,
        "strm_updated": 0,
        "strm_unchanged": 0,
        "metadata_synced": 0,
        "files_removed": 0,
        "mediainfo_removed": 0,
        "dirs_removed": 0,
        "circuit_breaker": False,
        "elapsed": 0.0,
        "changed_dirs": [],
        "emby_updates": [],
    }

    target_uid, target_gid = detect_target_owner(strm_root)
    if target_uid is not None or target_gid is not None:
        print(f"[{name}] Ownership -> UID: {target_uid}, GID: {target_gid}")

    # 1. 拆分远端文件：视频 -> expected_strms；其他 -> expected_others
    expected_strms: Dict[str, str] = {}
    winner_meta: Dict[str, Tuple[int, int, str]] = {}
    expected_others: Dict[str, Tuple[int, float]] = {}
    skipped_large = 0

    for it in remote_items:
        if it.get("IsDir"):
            continue
        rel = (it.get("Path") or "").replace("\\", "/").strip("/")
        if not rel:
            continue
        base = rel.rsplit("/", 1)[-1]
        base_low = base.lower()
        if base_low in JUNK_FILES or base.startswith("._") or base_low.endswith(IGNORE_SUFFIXES):
            continue
        if base_low.endswith("-mediainfo.json"):
            continue

        stem, ext = os.path.splitext(rel)
        ext_low = ext.lower()
        size = int(it.get("Size") or 0)
        mime = (it.get("MimeType") or "").lower()

        is_video = (ext_low in VIDEO_EXTS) or mime.startswith("video/")
        if is_video:
            res["items_parsed"] += 1
            strm_rel = stem + ".strm"
            content = f"{gd_root}/{rel}"
            prio = (VIDEO_EXT_PRIORITY.get(ext_low, 10), size, rel)
            if strm_rel in expected_strms:
                prev = winner_meta[strm_rel]
                print(f"[{name}] WARNING: 同目录同名视频冲突 {prev[2]} vs {rel}（保留更优项）")
                if prio <= prev:
                    continue
            expected_strms[strm_rel] = content
            winner_meta[strm_rel] = prio
        elif sync_metadata:
            if sync_other_mode == "whitelist" and ext_low not in metadata_exts:
                continue
            if max_dl_bytes > 0 and size > max_dl_bytes:
                skipped_large += 1
                print(
                    f"[{name}] WARNING: 跳过超大非视频文件 ({size/(1024*1024):.1f}MB > {max_dl_bytes//(1024*1024)}MB): {rel}"
                )
                continue
            res["remote_others"] += 1
            expected_others[rel] = (size, parse_rclone_mtime(it.get("ModTime") or ""))

    print(
        f"[{name}] Parsed {res['items_parsed']:,} videos and {res['remote_others']:,} non-video files"
        + (f" (skipped {skipped_large} oversized)" if skipped_large else "")
    )

    protected_mediainfos = {rel[:-5] + "-mediainfo.json" for rel in expected_strms}

    # 2. 扫描本地现有 STRM 目录
    if not dry_run:
        os.makedirs(strm_root, exist_ok=True)
        safe_chown(strm_root, target_uid, target_gid)
    local_strms, local_mediainfos, local_others = scan_local_tree(strm_root)

    # 记录同步前已存在的本地叶目录与媒体根目录（用于区分全新剧集 Created vs 已有剧集追更 Modified）
    pre_existing_leaf_dirs: Set[str] = {
        os.path.normpath(os.path.dirname(os.path.join(strm_root, rel))) for rel in local_strms
    }
    pre_existing_media_roots: Set[str] = {
        resolve_media_root(d, strm_root) for d in pre_existing_leaf_dirs
    }

    # 3. 远端空列表硬保护（防止接口异常清空本地 STRM）
    if len(expected_strms) == 0 and len(expected_others) == 0 and (len(local_strms) > 0 or len(local_others) > 0):
        res["status"] = "circuit_breaker"
        res["circuit_breaker"] = True
        res["error"] = f"远端返回 0 文件但本地有 {len(local_strms)} 个 STRM，已硬中止防误删！"
        print(f"[{name}] ERROR: [CIRCUIT_BREAKER] {res['error']}")
        res["elapsed"] = round(time.monotonic() - t0, 3)
        return res

    changed_dirs: Set[str] = set()

    # 4. 写入新增与内容变更的 .strm（忽略末尾换行差异，不变不碰 mtime）
    stale_mediainfo_from_update: Set[str] = set()
    for strm_rel, expected_content in expected_strms.items():
        abs_path = os.path.join(strm_root, strm_rel)
        if strm_rel not in local_strms:
            res["strm_written"] += 1
            changed_dirs.add(os.path.dirname(abs_path))
            if not dry_run:
                ensure_dir_with_chown(os.path.dirname(abs_path), strm_root, target_uid, target_gid)
                atomic_write_text(abs_path, expected_content, target_uid, target_gid)
        else:
            try:
                with open(abs_path, "r", encoding="utf-8", errors="replace") as f:
                    cur = f.read()
            except OSError:
                cur = ""
            if cur.strip() == expected_content.strip():
                res["strm_unchanged"] += 1
            else:
                res["strm_updated"] += 1
                changed_dirs.add(os.path.dirname(abs_path))
                mi_rel = strm_rel[:-5] + "-mediainfo.json"
                if mi_rel in local_mediainfos:
                    stale_mediainfo_from_update.add(mi_rel)
                if not dry_run:
                    atomic_write_text(abs_path, expected_content, target_uid, target_gid)

    # 5. 非视频文件差量比对 + 极速定向下载（--files-from-raw --no-traverse）
    if sync_metadata and expected_others:
        need_download: List[str] = []
        for rel, (rsize, rmtime) in expected_others.items():
            loc = local_others.get(rel)
            if loc is None:
                need_download.append(rel)
            else:
                lsize, lmtime = loc
                if lsize != rsize or (rsize > 0 and rmtime > lmtime + 2.0):
                    need_download.append(rel)

        if need_download:
            need_download.sort()
            res["metadata_synced"] = len(need_download)
            for rel in need_download:
                changed_dirs.add(os.path.dirname(os.path.join(strm_root, rel)))
            if dry_run:
                print(f"[{name}] [DRY-RUN] 需定向下载 {len(need_download)} 个新增/变更非视频文件 (示例: {need_download[:5]})")
            else:
                print(f"[{name}] 定向下载 {len(need_download)} 个新增/变更非视频文件...")
                normal_dl = [r for r in need_download if "\n" not in r and "\r" not in r]
                weird_dl = [r for r in need_download if "\n" in r or "\r" in r]
                rem, sub = split_remote_path(remote_path)
                rclone_src = f"{rem}{sub}" if sub else rem

                if normal_dl:
                    fd, list_path = tempfile.mkstemp(prefix=f"dl_{name}_", suffix=".txt")
                    try:
                        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
                            for rel in normal_dl:
                                f.write(rel + "\n")
                        t_cp = time.monotonic()
                        cmd = ["rclone", "copy", rclone_src, strm_root, "--files-from-raw", list_path, *RCLONE_COPY_FLAGS]
                        proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                        cp_cost = time.monotonic() - t_cp
                        if proc.returncode != 0:
                            err_tail = (proc.stderr or "").strip()[-400:]
                            res["status"] = "warning"
                            res["error"] = f"非视频文件下载部分失败 (rc={proc.returncode}): {err_tail}"
                            print(f"[{name}] ERROR: {res['error']}")
                        else:
                            print(f"[{name}] Rclone copy non-video finished ({len(normal_dl)} files in {cp_cost:.2f}s)")
                    finally:
                        try:
                            os.unlink(list_path)
                        except OSError:
                            pass

                for rel in weird_dl:
                    dst_fp = os.path.join(strm_root, rel)
                    ensure_dir_with_chown(os.path.dirname(dst_fp), strm_root, target_uid, target_gid)
                    subprocess.run(
                        ["rclone", "copyto", f"{rclone_src.rstrip('/')}/{rel}", dst_fp],
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        text=True,
                    )

                # 统一修正新下载文件及其目录属主为 emby:emby
                for rel in need_download:
                    fp = os.path.join(strm_root, rel)
                    if os.path.exists(fp):
                        safe_chown(fp, target_uid, target_gid)
                        cur = os.path.dirname(fp)
                        while cur and os.path.normpath(cur) != strm_root:
                            safe_chown(cur, target_uid, target_gid)
                            parent = os.path.dirname(cur)
                            if parent == cur:
                                break
                            cur = parent
        else:
            print(f"[{name}] 非视频文件全部一致，无需 rclone copy (0s)")

    # 6. 精准清理（已删 STRM + 孤儿 -mediainfo.json + 多余非视频文件）+ 防误删熔断
    del_strms = sorted(p for p in local_strms if p not in expected_strms)
    del_mediainfos = sorted(
        p for p in local_mediainfos if p not in protected_mediainfos or p in stale_mediainfo_from_update
    )
    if sync_metadata:
        if sync_other_mode == "whitelist":
            del_others = sorted(
                p for p in local_others
                if os.path.splitext(p)[1].lower() in metadata_exts and p not in expected_others
            )
        else:
            del_others = sorted(p for p in local_others if p not in expected_others)
    else:
        del_others = []

    planned_core_del = len(del_strms) + len(del_others)
    local_core_total = len(local_strms) + len(local_others)
    del_ratio = (planned_core_del / local_core_total) if local_core_total > 0 else 0.0

    if not force_delete and planned_core_del > max_del_abs and del_ratio > max_del_ratio:
        res["status"] = "circuit_breaker"
        res["circuit_breaker"] = True
        res["error"] = (
            f"触发防误删熔断：拟删 {planned_core_del}/{local_core_total} ({del_ratio*100:.1f}% > {max_del_ratio*100:.0f}% 且 > {max_del_abs})，"
            f"已跳过删除（新增已完成）。确认无误请勾选【强制放行大额删除】重跑。"
        )
        print(f"[{name}] WARNING: [CIRCUIT_BREAKER] {res['error']}")
        res["elapsed"] = round(time.monotonic() - t0, 3)
        res["changed_dirs"] = sorted(changed_dirs)
        res["emby_updates"] = collapse_emby_updates(
            changed_dirs=changed_dirs,
            strm_root=strm_root,
            pre_existing_leaf_dirs=pre_existing_leaf_dirs,
            pre_existing_media_roots=pre_existing_media_roots,
            dry_run=dry_run,
            virtual_deleted_files=None,
            expected_strms=expected_strms,
        )
        return res

    for rel in del_strms:
        abs_path = os.path.join(strm_root, rel)
        changed_dirs.add(os.path.dirname(abs_path))
        if not dry_run:
            try:
                os.unlink(abs_path)
                res["files_removed"] += 1
            except OSError:
                pass
        else:
            res["files_removed"] += 1

    for rel in del_others:
        abs_path = os.path.join(strm_root, rel)
        changed_dirs.add(os.path.dirname(abs_path))
        if not dry_run:
            try:
                os.unlink(abs_path)
                res["files_removed"] += 1
            except OSError:
                pass
        else:
            res["files_removed"] += 1

    for rel in del_mediainfos:
        abs_path = os.path.join(strm_root, rel)
        if not dry_run:
            try:
                os.unlink(abs_path)
                res["mediainfo_removed"] += 1
            except OSError:
                pass
        else:
            res["mediainfo_removed"] += 1

    # 7. 自底向上清理空目录（严格保护根目录与 Emby 监控子目录）
    protected_abs: Set[str] = {strm_root}
    for sub in protected_subdirs:
        sc = str(sub).strip("/")
        if sc:
            p = os.path.normpath(os.path.join(strm_root, sc))
            protected_abs.add(p)
            cur = os.path.dirname(p)
            while cur and cur.startswith(strm_root) and cur != strm_root:
                protected_abs.add(cur)
                cur = os.path.dirname(cur)

    if res["files_removed"] > 0 or res["mediainfo_removed"] > 0:
        vdel = (
            {os.path.normpath(os.path.join(strm_root, p)) for p in (del_strms + del_others + del_mediainfos)}
            if dry_run
            else None
        )
        res["dirs_removed"] = prune_empty_dirs(strm_root, protected_abs, dry_run=dry_run, virtual_deleted_files=vdel)

    res["elapsed"] = round(time.monotonic() - t0, 3)
    res["changed_dirs"] = sorted(changed_dirs)
    res["emby_updates"] = collapse_emby_updates(
        changed_dirs=changed_dirs,
        strm_root=strm_root,
        pre_existing_leaf_dirs=pre_existing_leaf_dirs,
        pre_existing_media_roots=pre_existing_media_roots,
        dry_run=dry_run,
        virtual_deleted_files=(
            {os.path.normpath(os.path.join(strm_root, p)) for p in (del_strms + del_others + del_mediainfos)}
            if dry_run
            else None
        ),
        expected_strms=expected_strms,
    )
    tag = "[DRY-RUN] " if dry_run else ""
    print(
        f"[{name}] {tag}DONE. Videos: {res['items_parsed']:,}, "
        f"STRM: +{res['strm_written']} ~{res['strm_updated']} (kept {res['strm_unchanged']:,}), "
        f"Non-Video: +{res['metadata_synced']}, "
        f"Removed: {res['files_removed']} files / {res['mediainfo_removed']} mediainfo / {res['dirs_removed']} dirs. "
        f"({res['elapsed']:.2f}s)"
    )
    return res


MEDIA_ID_DIR_RE = re.compile(r"\{(?:tmdb|imdb|tvdb)-[^}]+\}", re.I)
SEASON_OR_QUALITY_DIR_RE = re.compile(
    r"^(?:S\d{1,4}|Season\s*\d+|Specials|SPs?|Extras?|Featurettes|"
    r"(?:720p|1080[pi]|2160p|4K|UHD|HDR|HDR10|DV|SDR|REMUX|BluRay|WEB-?DL)(?:[.\-_ ].*)?)$",
    re.I,
)


def resolve_media_root(abs_dir: str, strm_root: str) -> str:
    """
    将深层叶目录（如 .../某剧 (2025) {tmdb-123}/S01/1080p）解析到对应的剧集/电影媒体根目录：
    1. 优先识别含 {tmdb-xxx} / {imdb-xxx} / {tvdb-xxx} 标签的祖先目录；
    2. 否则逐级剥离尾部的季目录 (S01 / Season 1 / Specials) 与画质子目录 (1080p / 2160p.hdr)；
    3. 若均不匹配，返回 abs_dir 自身。
    """
    root_norm = os.path.normpath(strm_root)
    cur = os.path.normpath(abs_dir)
    if cur == root_norm or not cur.startswith(root_norm + os.sep):
        return cur

    rel = os.path.relpath(cur, root_norm)
    parts = [p for p in rel.split(os.sep) if p and p != "."]
    if not parts:
        return root_norm

    # 规则 1：优先命中带 {tmdb-...}/{imdb-...}/{tvdb-...} 的目录段
    for idx, seg in enumerate(parts):
        if MEDIA_ID_DIR_RE.search(seg):
            return os.path.normpath(os.path.join(root_norm, *parts[: idx + 1]))

    # 规则 2：通用剥离尾部的画质/季目录
    end = len(parts)
    while end > 1 and SEASON_OR_QUALITY_DIR_RE.match(parts[end - 1]):
        end -= 1
    return os.path.normpath(os.path.join(root_norm, *parts[:end]))


def collapse_emby_updates(
    changed_dirs: Set[str],
    strm_root: str,
    pre_existing_leaf_dirs: Set[str],
    pre_existing_media_roots: Set[str],
    dry_run: bool,
    virtual_deleted_files: Optional[Set[str]],
    expected_strms: Dict[str, str],
) -> List[Dict[str, str]]:
    """
    智能折叠单源内所有变更叶目录为最小 Emby 通知单元：
    - 全新剧集/电影（同步前媒体根目录不存在） -> 折叠为 1 条媒体根目录 Created，避免 Emby 回溯扫整棵分类树；
    - 整部剧/片被删（同步后该媒体根目录已无任何预期 .strm 或目录已清空） -> 折叠为 1 条媒体根目录 Deleted；
    - 已有剧集仅 1 个已存在叶目录追更/改集 -> 精确保留该叶目录 Modified（最小扫库粒度）；
    - 已有剧集新增了新季/新画质目录、删空了某个子目录、或同剧同时改动 >=2 个叶目录 -> 折叠为 1 条剧根目录 Modified。
    """
    if not changed_dirs:
        return []

    root_norm = os.path.normpath(strm_root)
    # 计算同步后每个媒体根目录下是否仍有有效 .strm
    live_media_roots: Set[str] = {
        resolve_media_root(os.path.dirname(os.path.join(root_norm, rel)), root_norm)
        for rel in expected_strms
    }

    by_media_root: Dict[str, List[str]] = defaultdict(list)
    for d in changed_dirs:
        dn = os.path.normpath(d)
        if not dn or dn == root_norm:
            continue
        mroot = resolve_media_root(dn, root_norm)
        by_media_root[mroot].append(dn)

    updates: List[Dict[str, str]] = []
    for mroot in sorted(by_media_root.keys()):
        leaves = sorted(set(by_media_root[mroot]))
        existed_before = mroot in pre_existing_media_roots
        alive_after = mroot in live_media_roots

        if not alive_after:
            # 整个媒体根目录已无任何有效视频 -> 1 条 Deleted
            updates.append({"Path": mroot, "UpdateType": "Deleted"})
            continue

        if not existed_before:
            # 全新汇总进来的剧集/电影 -> 1 条剧根目录 Created
            updates.append({"Path": mroot, "UpdateType": "Created"})
            continue

        # 已有剧集/电影发生局部变更
        if len(leaves) == 1:
            leaf = leaves[0]
            leaf_alive = (os.path.exists(leaf) if not dry_run else True)
            if leaf in pre_existing_leaf_dirs and leaf_alive:
                # 已有剧集的已有季/画质目录追更 -> 精确推送该叶目录 Modified（最小扫库粒度）
                updates.append({"Path": leaf, "UpdateType": "Modified"})
            else:
                # 已有剧集新增了新季/新画质目录，或删空了某旧画质目录 -> 推剧根目录 Modified
                updates.append({"Path": mroot, "UpdateType": "Modified"})
        else:
            # 同一部剧同时改动了多个季/画质目录 -> 折叠为 1 条剧根目录 Modified
            updates.append({"Path": mroot, "UpdateType": "Modified"})

    return updates


def _fetch_emby_library_locations(base: str, api_key: str) -> List[str]:
    """拉取 Emby 全部已注册媒体库根路径，按路径长度降序排列便于最长前缀匹配。"""
    try:
        url = f"{base}/emby/Library/VirtualFolders?api_key={api_key}"
        with urllib.request.urlopen(url, timeout=10) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="ignore"))
        locs: Set[str] = set()
        for vf in data or []:
            for loc in vf.get("Locations") or []:
                if loc:
                    locs.add(os.path.normpath(loc))
        return sorted(locs, key=len, reverse=True)
    except Exception:
        return []


def _dedupe_created_by_emby_locations(
    updates_list: List[Dict[str, str]],
    emby_locations: List[str],
    dry_run: bool = False,
) -> List[Dict[str, str]]:
    """
    结合 Emby 实际注册的媒体库根路径（VirtualFolders.Locations）做二次精准去重：
    - 全新未入库的 Created 路径，Emby 内部必定向上回溯到最近已注册的 Location；
      因此同属一个 Location 的多条 Created 合并为 1 条，彻底消除重复排队刷新几十次。
    - 整剧/整片被删且目录已清空的 Deleted 路径，Emby 同样会回溯到最近现存父目录/Location；
      因此同属一个 Location（且对应目录已不存在）的多条 Deleted 同样合并为 1 条（若该 Location 已有 Created 则直接并入），
      彻底消除单次清理多部剧/片时 Emby 反复刷新同一库根的问题。
    - 已有剧集的 Modified 若未落在上述已触发整块刷新的 Location 内，保留精确单剧/单季路径（最小扫库）。
    """
    if not emby_locations:
        return updates_list

    def find_loc(path: str) -> Optional[str]:
        pn = os.path.normpath(path)
        for loc in emby_locations:
            if pn == loc or pn.startswith(loc + os.sep):
                return loc
        return None

    created_locs: Dict[str, str] = {}   # loc -> first representative Created path
    deleted_locs: Dict[str, str] = {}   # loc -> first representative Deleted path (missing dir)
    kept: List[Dict[str, str]] = []

    for item in updates_list:
        ut = item.get("UpdateType")
        p = item.get("Path") or ""
        loc = find_loc(p)
        if ut == "Created" and loc:
            if loc not in created_locs:
                created_locs[loc] = p
            continue
        if ut == "Deleted" and loc and (dry_run or not os.path.exists(p)):
            if loc not in deleted_locs:
                deleted_locs[loc] = p
            continue
        kept.append(item)

    if not created_locs and not deleted_locs:
        return updates_list

    # 已被某 Location 的 Created 覆盖的同库 Deleted/Modified 无需重复触发；
    # 仅有 Deleted 的 Location 只保留 1 条代表性 Deleted（防止刷屏 N 次库根）
    final_list: List[Dict[str, str]] = []
    covered_locs: Set[str] = set(created_locs.keys())
    for loc in sorted(created_locs.keys()):
        final_list.append({"Path": created_locs[loc], "UpdateType": "Created"})
    for loc in sorted(deleted_locs.keys()):
        if loc in covered_locs:
            continue
        final_list.append({"Path": deleted_locs[loc], "UpdateType": "Deleted"})
    for item in kept:
        loc = find_loc(item["Path"])
        if loc and loc in covered_locs:
            continue
        final_list.append(item)

    return final_list


def notify_emby(all_results: Sequence[dict], gcfg: dict, dry_run: bool) -> None:
    raw_leaf_count = sum(len(r.get("changed_dirs", [])) for r in all_results)
    # 合并去重各源折叠后的通知条目（同路径优先级: Deleted < Modified < Created）
    prio_map = {"Deleted": 1, "Modified": 2, "Created": 3}
    merged: Dict[str, str] = {}
    for r in all_results:
        for item in r.get("emby_updates", []):
            p = item.get("Path")
            ut = item.get("UpdateType", "Modified")
            if not p:
                continue
            if p not in merged or prio_map.get(ut, 2) > prio_map.get(merged[p], 0):
                merged[p] = ut

    if not merged:
        print("[EMBY] 本次无文件变动，无需通知 Emby。")
        return

    updates_list = [{"Path": p, "UpdateType": merged[p]} for p in sorted(merged.keys())]
    cnt_created = sum(1 for x in updates_list if x["UpdateType"] == "Created")
    cnt_modified = sum(1 for x in updates_list if x["UpdateType"] == "Modified")
    cnt_deleted = sum(1 for x in updates_list if x["UpdateType"] == "Deleted")

    print(
        f"[EMBY] 智能目录折叠: {raw_leaf_count} 个变更叶目录 -> {len(updates_list)} 条精准媒体通知 "
        f"(新增 Created: {cnt_created}, 更新 Modified: {cnt_modified}, 删除 Deleted: {cnt_deleted})"
    )

    base = (gcfg.get("emby_base") or "").strip().rstrip("/")
    api_key = (gcfg.get("emby_api_key") or "").strip()
    env_file = (gcfg.get("emby_env_file") or os.environ.get("EMBY_ENV_FILE") or "").strip()

    if (not base or not api_key) and env_file and os.path.isfile(env_file):
        try:
            with open(env_file, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if "=" in line and not line.startswith("#"):
                        k, v = line.split("=", 1)
                        k = k.strip()
                        v = v.strip().strip('"').strip("'")
                        if k == "EMBY_BASE" and not base:
                            base = v.rstrip("/")
                        elif k == "EMBY_API_KEY" and not api_key:
                            api_key = v
        except OSError:
            pass

    if base and os.path.exists("/.dockerenv"):
        if "://127.0.0.1" in base:
            base = base.replace("://127.0.0.1", "://host.docker.internal", 1)
        elif "://localhost" in base:
            base = base.replace("://localhost", "://host.docker.internal", 1)

    # 若同库存在多条新增/整剧删除且可连通 Emby，按 Emby VirtualFolders 去重同根重复刷新
    if (cnt_created + cnt_deleted) > 1 and base and api_key:
        emby_locs = _fetch_emby_library_locations(base, api_key)
        if emby_locs:
            deduped = _dedupe_created_by_emby_locations(updates_list, emby_locs, dry_run=dry_run)
            if len(deduped) < len(updates_list):
                print(
                    f"[EMBY] Emby 库根去重优化: {len(updates_list)} 条 -> {len(deduped)} 条"
                    f"（避免同媒体库下多部新增/已删剧集重复排队触发父目录刷新）"
                )
                updates_list = deduped

    max_items = int(gcfg.get("emby_notify_max_items", 500))
    if max_items > 0 and len(updates_list) > max_items:
        print(
            f"[EMBY] WARNING: 折叠后媒体变更数 ({len(updates_list)}) 超过上限 ({max_items})，"
            f"为保护 Emby SQLite WAL 已跳过逐条推送，请在 Emby 后台按需扫描对应媒体库（或调大系统设置中的上限）。"
        )
        return

    # 自适应流控：小批量（<=30，如日常追更）快速温和直推；大批量自动切换慢速分波次推送给神医留消化时间
    if len(updates_list) <= 30:
        batch_size = min(15, max(1, int(gcfg.get("emby_notify_batch_size", 12))))
        wave_sleep = 1.5
        pace_mode = "日常快速模式"
    else:
        batch_size = max(1, int(gcfg.get("emby_notify_batch_size", 12)))
        wave_sleep = max(1.0, float(gcfg.get("emby_notify_wave_interval", 10.0)))
        pace_mode = "大批量分波次流控"

    total_waves = (len(updates_list) + batch_size - 1) // batch_size
    if dry_run:
        est_sec = max(0, total_waves - 1) * wave_sleep
        print(
            f"[EMBY] [DRY-RUN] 将以【{pace_mode}】分 {total_waves} 波次推送 {len(updates_list)} 条媒体通知"
            f"（每批 {batch_size} 条，间隔 {wave_sleep:.1f}s，预计流控耗时 {est_sec:.0f}s）。"
        )
        for sample in updates_list[:15]:
            print(f"[EMBY] [DRY-RUN]   [{sample['UpdateType']}] {sample['Path']}")
        if len(updates_list) > 15:
            print(f"[EMBY] [DRY-RUN]   ... 其余 {len(updates_list) - 15} 条省略")
        return

    if not base or not api_key:
        print("[EMBY] WARNING: 未配置 EMBY_BASE / EMBY_API_KEY，跳过 Emby 通知。")
        return

    url = f"{base}/emby/Library/Media/Updated?api_key={api_key}"
    sent = 0
    print(f"[EMBY] 启动【{pace_mode}】：共 {len(updates_list)} 条通知，分 {total_waves} 波次（每批 {batch_size} 条，间隔 {wave_sleep:.1f}s）")
    for wave_idx in range(total_waves):
        start_i = wave_idx * batch_size
        chunk = updates_list[start_i : start_i + batch_size]
        payload = json.dumps({"Updates": chunk}, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(url, data=payload, headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=25) as resp:
                if 200 <= resp.status < 300:
                    sent += len(chunk)
        except Exception as e:
            print(f"[EMBY] WARNING: 波次 {wave_idx+1}/{total_waves} 推送失败: {e}")

        if wave_idx + 1 < total_waves:
            print(f"[EMBY] 波次 {wave_idx+1}/{total_waves} 完成（累计 {sent}/{len(updates_list)}），等待 {wave_sleep:.1f}s 供 Emby/神医消化...")
            time.sleep(wave_sleep)

    print(f"[EMBY] 全部波次推送完毕：成功通知 {sent}/{len(updates_list)} 条精准媒体目录。")


def load_run_config(json_config_path: Optional[str], ini_config_path: Optional[str]) -> Tuple[dict, List[dict]]:
    gcfg = {
        "worker_concurrency": 16,
        "source_concurrency": 4,
        "batch_write_size": 1000,
        "sync_other_mode": "all_others",
        "metadata_exts": set(DEFAULT_METADATA_EXTS),
        "max_download_size_mb": 500,
        "max_delete_ratio": 0.20,
        "max_delete_abs": 200,
        "notify_emby": False,
        "emby_notify_batch_size": 12,
        "emby_notify_wave_interval": 10.0,
        "emby_notify_max_items": 500,
        "emby_base": "",
        "emby_api_key": "",
        "emby_env_file": os.environ.get("EMBY_ENV_FILE", ""),
    }

    if json_config_path:
        data = json.loads(Path(json_config_path).read_text(encoding="utf-8"))
        g = data.get("global", {})
        gcfg["worker_concurrency"] = int(g.get("worker_concurrency", 16))
        gcfg["source_concurrency"] = int(g.get("source_concurrency", 4))
        gcfg["batch_write_size"] = int(g.get("batch_write_size", 1000))
        gcfg["sync_other_mode"] = g.get("sync_other_mode", "all_others")
        mtypes = g.get("metadata_types", "")
        if mtypes:
            gcfg["metadata_exts"] = {f".{x.strip().lower().lstrip('.')}" for x in mtypes.split(",") if x.strip()}
        gcfg["max_download_size_mb"] = int(g.get("max_download_size_mb", 500))
        gcfg["max_delete_ratio"] = float(g.get("max_delete_ratio", 0.20))
        gcfg["max_delete_abs"] = int(g.get("max_delete_abs", 200))
        gcfg["notify_emby"] = bool(g.get("notify_emby", False))
        gcfg["emby_notify_batch_size"] = int(g.get("emby_notify_batch_size", 12))
        gcfg["emby_notify_wave_interval"] = float(g.get("emby_notify_wave_interval", 10.0))
        gcfg["emby_notify_max_items"] = int(g.get("emby_notify_max_items", 500))
        gcfg["emby_base"] = g.get("emby_base", "")
        gcfg["emby_api_key"] = g.get("emby_api_key", "")
        gcfg["emby_env_file"] = g.get("emby_env_file", os.environ.get("EMBY_ENV_FILE", ""))
        return gcfg, data.get("sources", [])

    # 向下兼容旧版 INI 配置
    cfg = ConfigParser()
    if not ini_config_path or not os.path.exists(ini_config_path):
        print(f"[ERROR] Config file not found: {ini_config_path}")
        return gcfg, []
    cfg.read(ini_config_path, encoding="utf-8")
    if "global" in cfg:
        gcfg["worker_concurrency"] = cfg.getint("global", "WORKER_CONCURRENCY", fallback=16)
        gcfg["source_concurrency"] = cfg.getint("global", "SOURCE_CONCURRENCY", fallback=4)
        gcfg["batch_write_size"] = cfg.getint("global", "BATCH_WRITE_SIZE", fallback=1000)
        gcfg["sync_other_mode"] = cfg.get("global", "SYNC_OTHER_MODE", fallback="all_others")
        mstr = cfg.get("global", "METADATA_TYPES", fallback="")
        if mstr:
            gcfg["metadata_exts"] = {f".{x.strip().lower().lstrip('.')}" for x in mstr.split(",") if x.strip()}
    sources = []
    for sec in cfg.sections():
        if sec == "global":
            continue
        if cfg.has_option(sec, "SOURCE_GD") and cfg.has_option(sec, "SOURCE_STRM") and cfg.has_option(sec, "SOURCE_CMD"):
            prot = []
            if cfg.has_option(sec, "PROTECTED_SUBDIRS"):
                try:
                    prot = json.loads(cfg.get(sec, "PROTECTED_SUBDIRS"))
                except Exception:
                    prot = []
            sources.append({
                "name": sec,
                "gd": cfg.get(sec, "SOURCE_GD"),
                "strm": cfg.get(sec, "SOURCE_STRM"),
                "remote_path": cfg.get(sec, "SOURCE_CMD"),
                "sync_metadata": cfg.getint(sec, "SYNC_METADATA", fallback=1),
                "protected_subdirs": prot,
            })
    return gcfg, sources


def scan_recent_for_emby(src: dict, hours: float, dry_run: bool) -> dict:
    """
    零云盘 API 消耗：直接扫描本地 strm_root 下最近 hours 小时内新增/修改的 .strm 与非视频文件，
    通过是否存在更早的 .strm 或已有 -mediainfo.json 自动区分全新剧集(Created)与已有剧追更(Modified)，
    再折叠为最小 Emby 通知单元。
    """
    t0 = time.monotonic()
    name = src["name"]
    strm_root = os.path.normpath(src["strm"])
    cutoff = time.time() - max(0.05, float(hours)) * 3600.0

    res = {
        "name": name,
        "status": "ok",
        "error": "",
        "items_parsed": 0,
        "remote_others": 0,
        "strm_written": 0,
        "strm_updated": 0,
        "strm_unchanged": 0,
        "metadata_synced": 0,
        "files_removed": 0,
        "mediainfo_removed": 0,
        "dirs_removed": 0,
        "circuit_breaker": False,
        "elapsed": 0.0,
        "changed_dirs": [],
        "emby_updates": [],
    }

    if not os.path.isdir(strm_root):
        return res

    recent_leaf_dirs: Set[str] = set()
    pre_existing_leaf_dirs: Set[str] = set()
    pre_existing_media_roots: Set[str] = set()
    all_live_strms: Dict[str, str] = {}
    recent_strm_cnt = 0

    stack: List[str] = [strm_root]
    while stack:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                for entry in it:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
                        elif entry.is_file(follow_symlinks=False):
                            low = entry.name.lower()
                            st = entry.stat(follow_symlinks=False)
                            is_recent = st.st_mtime >= cutoff
                            if low.endswith(".strm"):
                                rel = os.path.relpath(entry.path, strm_root).replace("\\", "/")
                                all_live_strms[rel] = ""
                                res["items_parsed"] += 1
                                if is_recent:
                                    recent_strm_cnt += 1
                                    recent_leaf_dirs.add(cur)
                                else:
                                    pre_existing_leaf_dirs.add(cur)
                                    pre_existing_media_roots.add(resolve_media_root(cur, strm_root))
                            elif low.endswith("-mediainfo.json"):
                                # 已有神医缓存说明该目录此前已入过 Emby 库
                                if not is_recent:
                                    pre_existing_leaf_dirs.add(cur)
                                    pre_existing_media_roots.add(resolve_media_root(cur, strm_root))
                            elif is_recent:
                                recent_leaf_dirs.add(cur)
                    except OSError:
                        continue
        except OSError:
            continue

    updates = collapse_emby_updates(
        changed_dirs=recent_leaf_dirs,
        strm_root=strm_root,
        pre_existing_leaf_dirs=pre_existing_leaf_dirs,
        pre_existing_media_roots=pre_existing_media_roots,
        dry_run=dry_run,
        virtual_deleted_files=None,
        expected_strms=all_live_strms,
    )
    res["strm_written"] = recent_strm_cnt
    res["changed_dirs"] = sorted(recent_leaf_dirs)
    res["emby_updates"] = updates
    res["elapsed"] = round(time.monotonic() - t0, 3)
    print(
        f"[{name}] 近期扫描 (近 {hours:g}h): 命中 {recent_strm_cnt} 个新 STRM / "
        f"{len(recent_leaf_dirs)} 个叶目录 -> 折叠为 {len(updates)} 条媒体通知 ({res['elapsed']:.2f}s)"
    )
    return res


def main() -> int:
    parser = argparse.ArgumentParser(description="GD Emby 高效率通用 STRM 同步引擎 v2.1")
    parser.add_argument("--json-config", default="", help="JSON 运行配置文件路径（由 Web 面板生成）")
    parser.add_argument("--config", default=DEFAULT_CONFIG_FILE, help="兼容旧版 INI 配置文件路径")
    parser.add_argument("--force", action="store_true", help="强制刷新云盘列表（重新执行 rclone lsjson）")
    parser.add_argument("--dry-run", action="store_true", help="只读预览模式，不改动任何本地文件")
    parser.add_argument("--force-delete", action="store_true", help="突破单库防误删熔断阈值，强制执行删除")
    parser.add_argument("--notify-emby", action="store_true", help="同步完成后智能折叠并分波次通知 Emby 刷新")
    parser.add_argument("--notify-recent-hours", type=float, default=0.0, help="跳过云盘同步，仅扫描本地最近 N 小时变动的 STRM 并补推 Emby")
    args = parser.parse_args()

    gcfg, sources = load_run_config(args.json_config or None, args.config)
    if not sources:
        print("[ERROR] 没有可执行的同步源！")
        return 1

    if args.notify_recent_hours and args.notify_recent_hours > 0:
        mode_str = "DRY-RUN 补推预览" if args.dry_run else "EXECUTE 近期变更补推 Emby"
        print(f"Starting Emby Recent Backfill [{mode_str}] | Sources: {len(sources)}, Window: last {args.notify_recent_hours:g}h")
        t_start = time.monotonic()
        all_results = [scan_recent_for_emby(src, args.notify_recent_hours, dry_run=args.dry_run) for src in sources]
        notify_emby(all_results, gcfg, dry_run=args.dry_run)
        wall_time = round(time.monotonic() - t_start, 3)
        tot_parsed = sum(r["items_parsed"] for r in all_results)
        tot_recent = sum(r["strm_written"] for r in all_results)
        tot_notified = sum(len(r["emby_updates"]) for r in all_results)
        print("\n" + "=" * 54)
        print(f"[Summary] EMBY RECENT BACKFILL COMPLETED ({mode_str})")
        print(f"  - Wall Time:         {wall_time:.3f}s")
        print(f"  - Items Scanned:     {tot_parsed}")
        print(f"  - Recent STRMs:      {tot_recent} -> {tot_notified} media notifications")
        print("=" * 54)
        summary_payload = {
            "dry_run": args.dry_run,
            "wall_time": wall_time,
            "items_parsed": tot_parsed,
            "strm_written": tot_recent,
            "strm_updated": 0,
            "metadata_synced": tot_notified,
            "files_removed": 0,
            "mediainfo_removed": 0,
            "dirs_removed": 0,
            "circuit_breaker_count": 0,
            "failed_count": 0,
            "warning_count": 0,
            "sources": [{k: v for k, v in r.items() if k not in ("changed_dirs", "emby_updates")} for r in all_results],
        }
        print("[SUMMARY_JSON] " + json.dumps(summary_payload, ensure_ascii=False))
        return 0

    mode_str = "DRY-RUN 只读预览" if args.dry_run else "EXECUTE 正式同步"
    print(
        f"Starting Sync [{mode_str}] | Sources: {len(sources)}, "
        f"Concurrency: {gcfg['source_concurrency']}, Force Refresh: {args.force}, "
        f"Other Files Mode: {gcfg['sync_other_mode']}, Force Delete: {args.force_delete}"
    )

    t_start = time.monotonic()

    # 阶段 1：按 Shared Drive 合并并并发拉取云端全量清单
    data_map, err_map = fetch_sources_data(sources, force_update=args.force, source_concurrency=gcfg["source_concurrency"])

    # 阶段 2：逐源本地比对、写入 STRM、定向下载非视频、清理孤儿与空目录
    all_results: List[dict] = []
    for src in sources:
        name = src["name"]
        if name in err_map:
            print(f"[{name}] ERROR: 跳过（拉取云端失败）: {err_map[name]}")
            all_results.append({
                "name": name,
                "status": "failed",
                "error": err_map[name],
                "items_parsed": 0,
                "strm_written": 0,
                "strm_updated": 0,
                "metadata_synced": 0,
                "files_removed": 0,
                "mediainfo_removed": 0,
                "dirs_removed": 0,
                "circuit_breaker": False,
                "elapsed": 0.0,
                "changed_dirs": [],
            })
            continue
        r = sync_one_source(
            src=src,
            remote_items=data_map.get(name, []),
            gcfg=gcfg,
            dry_run=args.dry_run,
            force_delete=args.force_delete,
        )
        all_results.append(r)

    # 阶段 3：可选温和通知 Emby
    if args.notify_emby or gcfg.get("notify_emby"):
        notify_emby(all_results, gcfg, dry_run=args.dry_run)

    wall_time = round(time.monotonic() - t_start, 3)

    tot_parsed = sum(r["items_parsed"] for r in all_results)
    tot_written = sum(r["strm_written"] for r in all_results)
    tot_updated = sum(r["strm_updated"] for r in all_results)
    tot_meta = sum(r["metadata_synced"] for r in all_results)
    tot_frem = sum(r["files_removed"] for r in all_results)
    tot_mirem = sum(r["mediainfo_removed"] for r in all_results)
    tot_drem = sum(r["dirs_removed"] for r in all_results)
    cb_cnt = sum(1 for r in all_results if r.get("circuit_breaker"))
    fail_cnt = sum(1 for r in all_results if r["status"] == "failed")
    warn_cnt = sum(1 for r in all_results if r["status"] in ("warning", "circuit_breaker"))

    print("\n" + "=" * 54)
    print(f"[Summary] ALL SOURCES PROCESSED ({mode_str})")
    print(f"  - Wall Time:         {wall_time:.3f}s")
    print(f"  - Items Parsed:      {tot_parsed}")
    print(f"  - Strm Written:      {tot_written} (Updated: {tot_updated})")
    print(f"  - Metadata Synced:   {tot_meta}")
    print(f"  - Files Removed:     {tot_frem} (Mediainfo: {tot_mirem})")
    print(f"  - Dirs Removed:      {tot_drem}")
    if cb_cnt:
        print(f"  - Circuit Breaker:   {cb_cnt} source(s) protected from bulk delete!")
    print("=" * 54)

    summary_payload = {
        "dry_run": args.dry_run,
        "wall_time": wall_time,
        "items_parsed": tot_parsed,
        "strm_written": tot_written,
        "strm_updated": tot_updated,
        "metadata_synced": tot_meta,
        "files_removed": tot_frem,
        "mediainfo_removed": tot_mirem,
        "dirs_removed": tot_drem,
        "circuit_breaker_count": cb_cnt,
        "failed_count": fail_cnt,
        "warning_count": warn_cnt,
        "sources": [
            {k: v for k, v in r.items() if k not in ("changed_dirs", "emby_updates")}
            for r in all_results
        ],
    }
    print("[SUMMARY_JSON] " + json.dumps(summary_payload, ensure_ascii=False))

    if fail_cnt > 0:
        return 2
    if cb_cnt > 0 or warn_cnt > 0:
        return 10  # 特殊退出码：部分触发熔断或警告（web_app 标记为 warning）
    return 0


if __name__ == "__main__":
    sys.exit(main())
