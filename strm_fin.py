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
    tag = "[DRY-RUN] " if dry_run else ""
    print(
        f"[{name}] {tag}DONE. Videos: {res['items_parsed']:,}, "
        f"STRM: +{res['strm_written']} ~{res['strm_updated']} (kept {res['strm_unchanged']:,}), "
        f"Non-Video: +{res['metadata_synced']}, "
        f"Removed: {res['files_removed']} files / {res['mediainfo_removed']} mediainfo / {res['dirs_removed']} dirs. "
        f"({res['elapsed']:.2f}s)"
    )
    return res


def notify_emby(all_results: Sequence[dict], gcfg: dict, dry_run: bool) -> None:
    changed: Set[str] = set()
    for r in all_results:
        for d in r.get("changed_dirs", []):
            if d:
                changed.add(d)
    if not changed:
        print("[EMBY] 本次无文件变动，无需通知 Emby。")
        return

    sorted_dirs = sorted(changed)
    if len(sorted_dirs) > 200:
        print(
            f"[EMBY] WARNING: 变更目录数 ({len(sorted_dirs)}) > 200，为保护 GD Emby SQLite WAL 已跳过逐目录推送，请按需在 Emby 后台手动扫描对应媒体库。"
        )
        return

    if dry_run:
        print(f"[EMBY] [DRY-RUN] 将向 Emby 推送 {len(sorted_dirs)} 个变更目录刷新通知。")
        return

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

    if not base or not api_key:
        print("[EMBY] WARNING: 未配置 EMBY_BASE / EMBY_API_KEY，跳过 Emby 通知。")
        return

    # 若运行在 Docker bridge 容器内且 env 里写的是 127.0.0.1/localhost，自动切换为 host.docker.internal 访问宿主机 Emby
    if os.path.exists("/.dockerenv"):
        if "://127.0.0.1" in base:
            base = base.replace("://127.0.0.1", "://host.docker.internal", 1)
        elif "://localhost" in base:
            base = base.replace("://localhost", "://host.docker.internal", 1)

    url = f"{base}/emby/Library/Media/Updated?api_key={api_key}"
    sent = 0
    batch_size = 25
    for i in range(0, len(sorted_dirs), batch_size):
        chunk = sorted_dirs[i : i + batch_size]
        updates = [{"Path": p, "UpdateType": ("Modified" if os.path.exists(p) else "Deleted")} for p in chunk]
        payload = json.dumps({"Updates": updates}).encode("utf-8")
        req = urllib.request.Request(url, data=payload, headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                if 200 <= resp.status < 300:
                    sent += len(chunk)
        except Exception as e:
            print(f"[EMBY] WARNING: 批次 {i//batch_size+1} 通知失败: {e}")
        if i + batch_size < len(sorted_dirs):
            time.sleep(1.5)
    print(f"[EMBY] 已温和通知 Emby 刷新 {sent}/{len(sorted_dirs)} 个变更目录。")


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


def main() -> int:
    parser = argparse.ArgumentParser(description="GD Emby 高效率通用 STRM 同步引擎 v2.0")
    parser.add_argument("--json-config", default="", help="JSON 运行配置文件路径（由 Web 面板生成）")
    parser.add_argument("--config", default=DEFAULT_CONFIG_FILE, help="兼容旧版 INI 配置文件路径")
    parser.add_argument("--force", action="store_true", help="强制刷新云盘列表（重新执行 rclone lsjson）")
    parser.add_argument("--dry-run", action="store_true", help="只读预览模式，不改动任何本地文件")
    parser.add_argument("--force-delete", action="store_true", help="突破单库防误删熔断阈值，强制执行删除")
    parser.add_argument("--notify-emby", action="store_true", help="同步完成后温和通知 Emby 刷新变更目录")
    args = parser.parse_args()

    gcfg, sources = load_run_config(args.json_config or None, args.config)
    if not sources:
        print("[ERROR] 没有可执行的同步源！")
        return 1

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
            {k: v for k, v in r.items() if k != "changed_dirs"}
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
