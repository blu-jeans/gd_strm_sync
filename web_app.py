# -*- coding: utf-8 -*-
"""
STRM 同步控制面板后端主程序 (v2.0 高效率全库版)
FastAPI + SQLite + APScheduler + SSE 实时日志流，支持：
- 多库独立单跑、自选多源批量跑、按分类跑 (daily/movies/series/others/monthly)、全库一次跑
- 只读预览模式 (Dry-Run)、防误删熔断保护与强制放行、Emby 温和增量通知
- 同 Shared Drive 合并单次 --fast-list + 独立 SA 池并行加速
- 双 Cron 定时调度（日常高频库 + 主全库定时巡检）与 JSON 源配置导入/导出
"""
import os
import sys
import time
import json
import queue
import tempfile
import subprocess
import threading
import datetime
import mimetypes
from typing import Optional, List
from fastapi import FastAPI, Depends, HTTPException, status, Security, Body
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
import jwt
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

mimetypes.add_type("application/javascript", ".js")
mimetypes.add_type("text/css", ".css")

import db

JWT_SECRET = os.environ.get("JWT_SECRET", "strm_sync_dashboard_jwt_secret_2026_key")
JWT_ALGORITHM = "HS256"
TOKEN_EXPIRE_MINUTES = 60 * 24 * 7  # 7 天有效

app = FastAPI(title="STRM Sync Panel API", version="2.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(BASE_DIR, "static")
os.makedirs(os.path.join(STATIC_DIR, "css"), exist_ok=True)
os.makedirs(os.path.join(STATIC_DIR, "js"), exist_ok=True)
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

LOGS_DIR = os.path.join(BASE_DIR, "logs")
os.makedirs(LOGS_DIR, exist_ok=True)

# 全局任务运行态（受 task_lock 保护）
task_lock = threading.Lock()
current_process = None
current_task_id = None
current_task_meta = {}
task_thread = None
log_listeners: List[queue.Queue] = []
latest_logs: List[str] = []
MAX_LATEST_LOGS = 3000

task_stats = {
    "items_parsed": 0,
    "strm_written": 0,
    "strm_updated": 0,
    "files_removed": 0,
    "mediainfo_removed": 0,
    "dirs_removed": 0,
    "metadata_synced": 0,
    "elapsed_time": 0.0,
}

scheduler = BackgroundScheduler()
scheduler.start()

# ----------------- JWT 验证 -----------------
security = HTTPBearer()


def get_current_user(credentials: HTTPAuthorizationCredentials = Security(security)):
    token = credentials.credentials
    try:
        payload = jwt.decode(token, JWT_SECRET, algorithms=[JWT_ALGORITHM])
        username: str = payload.get("sub")
        if username is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="凭证无效",
                headers={"WWW-Authenticate": "Bearer"},
            )
        return username
    except jwt.PyJWTError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="凭证已过期或无效",
            headers={"WWW-Authenticate": "Bearer"},
        )


# ----------------- 数据契约 -----------------
class LoginRequest(BaseModel):
    username: str
    password: str


class PasswordRequest(BaseModel):
    old_password: str
    new_password: str


class SourceRequest(BaseModel):
    name: str
    gd_path: str
    strm_path: str
    remote_path: str
    sync_metadata: Optional[int] = 1
    drive_type: Optional[str] = "GoogleDrive"
    is_pinned: Optional[int] = 0
    sync_group: Optional[str] = "monthly"
    library_label: Optional[str] = ""
    enabled: Optional[int] = 1
    protected_subdirs: Optional[List[str]] = []


class ReorderRequest(BaseModel):
    ordered_ids: List[int]


class SettingsRequest(BaseModel):
    worker_concurrency: int = 16
    batch_write_size: int = 1000
    source_concurrency: int = 4
    cron_expression: str = ""
    cron_target_scope: str = "all"
    cron_force_update: Optional[bool] = True
    daily_cron_expression: str = ""
    sync_other_mode: str = "all_others"
    metadata_types: str = "nfo,jpg,jpeg,png,svg,webp,tbn,ass,srt,sup,ssa,sub,idx,vtt,mp3,flac,wav,aac,lrc,cue,txt,pdf"
    max_download_size_mb: int = 500
    max_delete_ratio: float = 0.20
    max_delete_abs: int = 200
    notify_emby_default: Optional[bool] = False
    emby_notify_batch_size: int = 12
    emby_notify_wave_interval: float = 10.0
    emby_notify_max_items: int = 500
    emby_base: str = ""
    emby_api_key: str = ""


class RunTaskRequest(BaseModel):
    scope: str = "all"  # all | group | single | selected
    group: Optional[str] = ""  # daily | movies | series | others | monthly
    source_id: Optional[int] = None
    source_ids: Optional[List[int]] = None
    force: bool = True
    dry_run: bool = False
    force_delete: bool = False
    notify_emby: bool = False
    notify_recent_hours: Optional[float] = None


class ImportSourcesRequest(BaseModel):
    sources: List[dict]
    overwrite: bool = False


# ----------------- 核心配置与日志辅助 -----------------

def build_run_json_config(sources: List[dict], notify_emby: bool) -> str:
    """将待执行的源列表与全局配置序列化为临时 JSON 传给 strm_fin.py"""
    gcfg = db.get_all_global_configs()
    payload = {
        "global": {
            "worker_concurrency": int(gcfg.get("WORKER_CONCURRENCY", 16)),
            "batch_write_size": int(gcfg.get("BATCH_WRITE_SIZE", 1000)),
            "source_concurrency": int(gcfg.get("SOURCE_CONCURRENCY", 4)),
            "sync_other_mode": gcfg.get("SYNC_OTHER_MODE", "all_others"),
            "metadata_types": gcfg.get("METADATA_TYPES", ""),
            "max_download_size_mb": int(gcfg.get("MAX_DOWNLOAD_SIZE_MB", 500)),
            "max_delete_ratio": float(gcfg.get("MAX_DELETE_RATIO", 0.20)),
            "max_delete_abs": int(gcfg.get("MAX_DELETE_ABS", 200)),
            "notify_emby": bool(notify_emby) or (gcfg.get("NOTIFY_EMBY_DEFAULT", "0") in ("1", "true", "True")),
            "emby_notify_batch_size": int(gcfg.get("EMBY_NOTIFY_BATCH_SIZE", 12)),
            "emby_notify_wave_interval": float(gcfg.get("EMBY_NOTIFY_WAVE_INTERVAL", 10.0)),
            "emby_notify_max_items": int(gcfg.get("EMBY_NOTIFY_MAX_ITEMS", 500)),
            "emby_base": gcfg.get("EMBY_BASE", ""),
            "emby_api_key": gcfg.get("EMBY_API_KEY", ""),
            "emby_env_file": os.environ.get("EMBY_ENV_FILE") or gcfg.get("EMBY_ENV_FILE", ""),
        },
        "sources": [
            {
                "name": s["name"],
                "gd": s["gd_path"],
                "strm": s["strm_path"],
                "remote_path": s["remote_path"],
                "sync_metadata": int(s.get("sync_metadata", 1)),
                "protected_subdirs": s.get("protected_subdirs") or [],
            }
            for s in sources
        ],
    }
    fd, cfg_path = tempfile.mkstemp(prefix="strm_run_", suffix=".json", dir=BASE_DIR)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    return cfg_path


def broadcast_log(line: str):
    latest_logs.append(line)
    if len(latest_logs) > MAX_LATEST_LOGS:
        del latest_logs[: len(latest_logs) - MAX_LATEST_LOGS]
    for q in list(log_listeners):
        try:
            q.put_nowait(line)
        except Exception:
            pass


def cleanup_old_logs(max_days: int = 14, max_total_size_mb: float = 80.0):
    if not os.path.exists(LOGS_DIR):
        return
    try:
        now = time.time()
        log_files = []
        for fn in os.listdir(LOGS_DIR):
            if fn.startswith("sync_") and fn.endswith(".log"):
                path = os.path.join(LOGS_DIR, fn)
                st = os.stat(path)
                log_files.append((path, st.st_mtime, st.st_size))

        cutoff = now - (max_days * 86400)
        remaining = []
        for path, mtime, size in log_files:
            if mtime < cutoff:
                try:
                    os.remove(path)
                except OSError:
                    pass
            else:
                remaining.append((path, mtime, size))

        remaining.sort(key=lambda x: x[1])
        total_size = sum(f[2] for f in remaining)
        max_bytes = max_total_size_mb * 1024 * 1024
        while total_size > max_bytes and remaining:
            oldest_path, _, oldest_size = remaining.pop(0)
            try:
                os.remove(oldest_path)
                total_size -= oldest_size
            except OSError:
                pass
    except Exception as e:
        print(f"[LogCleanup] Error: {e}")


def extract_task_logs(file_path: str, task_id: int) -> List[str]:
    if not os.path.exists(file_path):
        return []
    try:
        with open(file_path, "r", encoding="utf-8", errors="replace") as f:
            lines = [line.rstrip("\n") for line in f]
        start_marker = f"Task {task_id} Start"
        end_marker = f"Task {task_id} End"
        extracted = []
        recording = False
        for line in lines:
            if start_marker in line:
                recording = True
                extracted.append(line)
                continue
            if end_marker in line:
                extracted.append(line)
                recording = False
                break
            if recording:
                extracted.append(line)
        return extracted if extracted else lines[-500:]
    except Exception:
        return []


def run_sync_process(
    task_id: int,
    config_file: str,
    force_update: bool,
    dry_run: bool,
    force_delete: bool,
    notify_emby: bool,
    target_label: str,
    notify_recent_hours: Optional[float] = None,
):
    global current_process, current_task_id, current_task_meta, task_stats

    today_str = datetime.date.today().strftime("%Y-%m-%d")
    log_file_name = f"sync_{today_str}.log"
    log_file_path = os.path.join(LOGS_DIR, log_file_name)

    try:
        log_file = open(log_file_path, "a", encoding="utf-8")
    except Exception as e:
        print(f"[Log] Failed to open log file {log_file_path}: {e}")
        db.finish_sync_task(task_id, "failed", log_file=log_file_name)
        with task_lock:
            current_process = None
            current_task_id = None
            current_task_meta = {}
        return

    latest_logs.clear()
    task_stats = {
        "items_parsed": 0,
        "strm_written": 0,
        "strm_updated": 0,
        "files_removed": 0,
        "mediainfo_removed": 0,
        "dirs_removed": 0,
        "metadata_synced": 0,
        "elapsed_time": 0.0,
    }

    mode_desc = "只读预览" if dry_run else ("强刷直连" if force_update else "缓存加速")
    start_marker_msg = (
        f"\n[{datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] "
        f"==================== Task {task_id} Start [{target_label} | {mode_desc}] ===================="
    )
    try:
        log_file.write(start_marker_msg + "\n")
        log_file.flush()
    except OSError:
        pass

    broadcast_log(f"[{datetime.datetime.now().strftime('%H:%M:%S')}] >>> 任务 #{task_id} 启动 | 目标: {target_label} | 模式: {mode_desc}")

    cmd = [sys.executable, "-u", "strm_fin.py", "--json-config", config_file]
    if notify_recent_hours and notify_recent_hours > 0:
        cmd.extend(["--notify-recent-hours", str(notify_recent_hours)])
    elif force_update:
        cmd.append("--force")
    if dry_run:
        cmd.append("--dry-run")
    if force_delete:
        cmd.append("--force-delete")
    if notify_emby:
        cmd.append("--notify-emby")

    start_time = time.time()
    captured_summary = None

    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
            cwd=BASE_DIR,
        )
        with task_lock:
            current_process = proc

        for raw_line in iter(proc.stdout.readline, ""):
            line = raw_line.rstrip("\n")
            if line.startswith("[SUMMARY_JSON] "):
                try:
                    captured_summary = json.loads(line[len("[SUMMARY_JSON] ") :])
                except Exception:
                    pass
                continue  # 机读汇总行不刷屏控制台，仅入库
            try:
                log_file.write(raw_line)
                log_file.flush()
            except OSError:
                pass
            broadcast_log(line)

        proc.wait()
        return_code = proc.returncode
        elapsed = round(time.time() - start_time, 3)

        if captured_summary:
            task_stats["items_parsed"] = int(captured_summary.get("items_parsed", 0))
            task_stats["strm_written"] = int(captured_summary.get("strm_written", 0))
            task_stats["strm_updated"] = int(captured_summary.get("strm_updated", 0))
            task_stats["metadata_synced"] = int(captured_summary.get("metadata_synced", 0))
            task_stats["files_removed"] = int(captured_summary.get("files_removed", 0))
            task_stats["mediainfo_removed"] = int(captured_summary.get("mediainfo_removed", 0))
            task_stats["dirs_removed"] = int(captured_summary.get("dirs_removed", 0))
            task_stats["elapsed_time"] = float(captured_summary.get("wall_time", elapsed))
        else:
            task_stats["elapsed_time"] = elapsed

        if return_code == 0:
            status_str = "success"
            broadcast_log(f"[{datetime.datetime.now().strftime('%H:%M:%S')}] >>> 任务 #{task_id} 完成（耗时 {task_stats['elapsed_time']:.2f}s）。")
        elif return_code == 10:
            status_str = "warning"
            broadcast_log(f"[{datetime.datetime.now().strftime('%H:%M:%S')}] >>> 任务 #{task_id} 完成（含防误删熔断或部分警告，请核查上方日志）。")
        elif return_code in (-15, -9, 127, 143):
            status_str = "stopped"
            broadcast_log(f"[{datetime.datetime.now().strftime('%H:%M:%S')}] >>> 任务 #{task_id} 已被用户终止。")
        else:
            status_str = "failed"
            broadcast_log(f"[{datetime.datetime.now().strftime('%H:%M:%S')}] >>> 任务 #{task_id} 执行失败，退出码: {return_code}")

        db.finish_sync_task(
            task_id,
            status_str,
            items_parsed=task_stats["items_parsed"],
            strm_written=task_stats["strm_written"],
            strm_updated=task_stats["strm_updated"],
            files_removed=task_stats["files_removed"],
            mediainfo_removed=task_stats["mediainfo_removed"],
            dirs_removed=task_stats["dirs_removed"],
            metadata_synced=task_stats["metadata_synced"],
            elapsed_time=task_stats["elapsed_time"],
            log_file=log_file_name,
            summary_json=json.dumps(captured_summary, ensure_ascii=False) if captured_summary else "",
        )
    except Exception as e:
        broadcast_log(f"ERROR: 执行异常: {str(e)}")
        db.finish_sync_task(task_id, "failed", elapsed_time=round(time.time() - start_time, 3), log_file=log_file_name)
    finally:
        try:
            end_marker_msg = f"[{datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] ==================== Task {task_id} End ====================\n"
            log_file.write(end_marker_msg)
            log_file.flush()
            log_file.close()
        except OSError:
            pass
        with task_lock:
            current_process = None
            current_task_id = None
            current_task_meta = {}
        try:
            if os.path.exists(config_file):
                os.remove(config_file)
        except OSError:
            pass
        cleanup_old_logs(max_days=14, max_total_size_mb=80.0)


def _start_sync_task(
    sources: List[dict],
    trigger_type: str,
    target_scope: str,
    target_label: str,
    force: bool,
    dry_run: bool = False,
    force_delete: bool = False,
    notify_emby: bool = False,
    notify_recent_hours: Optional[float] = None,
) -> int:
    global current_process, current_task_id, current_task_meta, task_thread

    if not sources:
        raise HTTPException(status_code=400, detail="没有匹配到任何可同步的数据源，请先检查同步源配置或启用状态。")

    with task_lock:
        if current_process is not None or current_task_id is not None:
            raise HTTPException(status_code=400, detail="当前已有同步任务正在运行中，请等待完成或先终止。")
        config_file = build_run_json_config(sources, notify_emby=notify_emby)
        task_id = db.create_sync_task(
            trigger_type=trigger_type,
            force_update=force,
            target_scope=target_scope,
            target_label=target_label,
            dry_run=dry_run,
        )
        current_task_id = task_id
        current_task_meta = {
            "target_scope": target_scope,
            "target_label": target_label,
            "dry_run": dry_run,
            "force": force,
            "source_count": len(sources),
        }
        task_thread = threading.Thread(
            target=run_sync_process,
            args=(task_id, config_file, force, dry_run, force_delete, notify_emby, target_label, notify_recent_hours),
            daemon=True,
        )
        task_thread.start()
        return task_id


# ----------------- 认证路由 -----------------

@app.post("/api/auth/login")
def login(req: LoginRequest):
    user = db.verify_user(req.username, req.password)
    if not user:
        raise HTTPException(status_code=400, detail="用户名或密码错误")
    payload = {
        "sub": user["username"],
        "exp": datetime.datetime.utcnow() + datetime.timedelta(minutes=TOKEN_EXPIRE_MINUTES),
    }
    token = jwt.encode(payload, JWT_SECRET, algorithm=JWT_ALGORITHM)
    return {"token": token, "username": user["username"]}


@app.get("/api/auth/me")
def get_me(username: str = Depends(get_current_user)):
    return {"username": username}


@app.post("/api/auth/password")
def change_password(req: PasswordRequest, username: str = Depends(get_current_user)):
    success, msg = db.change_user_password(username, req.old_password, req.new_password)
    if not success:
        raise HTTPException(status_code=400, detail=msg)
    return {"message": msg}


# ----------------- 源管理 API -----------------

@app.get("/api/sources")
def list_sources(username: str = Depends(get_current_user)):
    return db.get_all_sources()


@app.post("/api/sources")
def create_source(req: SourceRequest, username: str = Depends(get_current_user)):
    success, msg = db.add_sync_source(
        name=req.name,
        gd_path=req.gd_path,
        strm_path=req.strm_path,
        remote_path=req.remote_path,
        sync_metadata=req.sync_metadata,
        drive_type=req.drive_type,
        is_pinned=req.is_pinned,
        sync_group=req.sync_group,
        library_label=req.library_label,
        enabled=req.enabled,
        protected_subdirs=req.protected_subdirs,
    )
    if not success:
        raise HTTPException(status_code=400, detail=msg)
    return {"message": msg}


@app.put("/api/sources/{source_id}")
def update_source(source_id: int, req: SourceRequest, username: str = Depends(get_current_user)):
    success, msg = db.update_sync_source(
        source_id=source_id,
        name=req.name,
        gd_path=req.gd_path,
        strm_path=req.strm_path,
        remote_path=req.remote_path,
        sync_metadata=req.sync_metadata,
        drive_type=req.drive_type,
        is_pinned=req.is_pinned,
        sync_group=req.sync_group,
        library_label=req.library_label,
        enabled=req.enabled,
        protected_subdirs=req.protected_subdirs,
    )
    if not success:
        raise HTTPException(status_code=400, detail=msg)
    return {"message": msg}


@app.delete("/api/sources/{source_id}")
def delete_source(source_id: int, username: str = Depends(get_current_user)):
    db.delete_sync_source(source_id)
    return {"message": "删除成功"}


@app.post("/api/sources/{source_id}/pin")
def pin_source(source_id: int, username: str = Depends(get_current_user)):
    success, msg = db.toggle_pin_source(source_id)
    if not success:
        raise HTTPException(status_code=400, detail=msg)
    return {"message": msg}


@app.post("/api/sources/{source_id}/toggle-enable")
def toggle_enable_source(source_id: int, username: str = Depends(get_current_user)):
    success, msg = db.toggle_enable_source(source_id)
    if not success:
        raise HTTPException(status_code=400, detail=msg)
    return {"message": msg}


@app.post("/api/sources/reorder")
def reorder_sources(req: ReorderRequest, username: str = Depends(get_current_user)):
    success = db.update_sources_order(req.ordered_ids)
    if not success:
        raise HTTPException(status_code=400, detail="更新排序失败")
    return {"message": "更新排序成功"}


@app.get("/api/sources/export")
def export_sources(username: str = Depends(get_current_user)):
    """导出全部同步源为通用 JSON（不含数据库内部自增 ID）"""
    rows = db.get_all_sources()
    exported = [
        {
            "name": s["name"],
            "library_label": s.get("library_label", ""),
            "sync_group": s.get("sync_group", "others"),
            "gd_path": s["gd_path"],
            "strm_path": s["strm_path"],
            "remote_path": s["remote_path"],
            "sync_metadata": int(s.get("sync_metadata", 1)),
            "drive_type": s.get("drive_type", "GoogleDrive"),
            "is_pinned": int(s.get("is_pinned", 0)),
            "enabled": int(s.get("enabled", 1)),
            "sort_order": int(s.get("sort_order", 0)),
            "protected_subdirs": s.get("protected_subdirs") or [],
        }
        for s in rows
    ]
    return {"sources": exported}


@app.post("/api/sources/import")
def import_sources(req: ImportSourcesRequest, username: str = Depends(get_current_user)):
    """从 JSON 批量导入同步源配置"""
    added, updated, skipped = db.import_sync_sources(req.sources, overwrite_existing=req.overwrite)
    return {
        "message": f"导入完成：新增 {added} 个，覆盖更新 {updated} 个，跳过 {skipped} 个。",
        "added": added,
        "updated": updated,
        "skipped": skipped,
    }


# ----------------- Rclone 与目录接口 -----------------

@app.get("/api/system/config-paths")
def get_system_config_paths(username: str = Depends(get_current_user)):
    return {
        "gd_root": os.environ.get("GD_ROOT", "/mnt"),
        "strm_root": os.environ.get("STRM_ROOT", "/mnt/strm"),
    }


@app.get("/api/system/dirs")
def get_system_directories(parent_path: Optional[str] = None, username: str = Depends(get_current_user)):
    gd_root = os.environ.get("GD_ROOT", "/mnt")
    strm_root = os.environ.get("STRM_ROOT", "/mnt/strm")
    if not parent_path:
        parent_path = gd_root
    normalized_path = os.path.abspath(parent_path)
    gd_root_abs = os.path.abspath(gd_root)
    strm_root_abs = os.path.abspath(strm_root)

    is_allowed = (
        normalized_path.startswith(gd_root_abs)
        or normalized_path.startswith(strm_root_abs)
        or normalized_path.startswith("C:\\")
        or normalized_path.startswith("D:\\")
    )
    if not is_allowed:
        raise HTTPException(status_code=403, detail="无权读取该路径下的文件夹列表")
    if not os.path.exists(normalized_path):
        return []
    try:
        subdirs = [
            name
            for name in os.listdir(normalized_path)
            if os.path.isdir(os.path.join(normalized_path, name)) and not name.startswith(".")
        ]
        subdirs.sort()
        return subdirs
    except Exception:
        return []


@app.get("/api/rclone/remotes")
def get_rclone_remotes(username: str = Depends(get_current_user)):
    try:
        proc = subprocess.run(["rclone", "listremotes"], capture_output=True, text=True, timeout=5)
        if proc.returncode != 0:
            return []
        return [line.strip() for line in proc.stdout.strip().splitlines() if line.strip()]
    except Exception:
        return []


@app.post("/api/rclone/test")
def test_rclone_connection(path: str, username: str = Depends(get_current_user)):
    if not path or not path.strip():
        raise HTTPException(status_code=400, detail="测试路径不能为空")
    try:
        proc = subprocess.run(
            ["rclone", "lsf", "--max-depth", "1", path.strip()],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if proc.returncode != 0:
            err_msg = proc.stderr.strip() or f"rclone 退出码: {proc.returncode}"
            raise HTTPException(status_code=400, detail=f"连接测试失败: {err_msg}")
        files = [line.strip() for line in proc.stdout.strip().splitlines() if line.strip()][:5]
        return {"success": True, "message": "连接测试成功！已成功读取目录。", "preview": files}
    except subprocess.TimeoutExpired:
        raise HTTPException(status_code=408, detail="连接测试超时，请检查网盘配置或网络连接。")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"系统错误: {str(e)}")


# ----------------- 系统配置 API -----------------

@app.get("/api/settings")
def get_settings(username: str = Depends(get_current_user)):
    cfg = db.get_all_global_configs()
    return {
        "worker_concurrency": int(cfg.get("WORKER_CONCURRENCY", 16)),
        "batch_write_size": int(cfg.get("BATCH_WRITE_SIZE", 1000)),
        "source_concurrency": int(cfg.get("SOURCE_CONCURRENCY", 4)),
        "cron_expression": cfg.get("CRON_EXPRESSION", ""),
        "cron_target_scope": cfg.get("CRON_TARGET_SCOPE", "all"),
        "cron_force_update": cfg.get("CRON_FORCE_UPDATE", "1") in ("1", "true", "True"),
        "daily_cron_expression": cfg.get("DAILY_CRON_EXPRESSION", ""),
        "sync_other_mode": cfg.get("SYNC_OTHER_MODE", "all_others"),
        "metadata_types": cfg.get("METADATA_TYPES", ""),
        "max_download_size_mb": int(cfg.get("MAX_DOWNLOAD_SIZE_MB", 500)),
        "max_delete_ratio": float(cfg.get("MAX_DELETE_RATIO", 0.20)),
        "max_delete_abs": int(cfg.get("MAX_DELETE_ABS", 200)),
        "notify_emby_default": cfg.get("NOTIFY_EMBY_DEFAULT", "0") in ("1", "true", "True"),
        "emby_notify_batch_size": int(cfg.get("EMBY_NOTIFY_BATCH_SIZE", 12)),
        "emby_notify_wave_interval": float(cfg.get("EMBY_NOTIFY_WAVE_INTERVAL", 10.0)),
        "emby_notify_max_items": int(cfg.get("EMBY_NOTIFY_MAX_ITEMS", 500)),
        "emby_base": cfg.get("EMBY_BASE", ""),
        "emby_api_key": cfg.get("EMBY_API_KEY", ""),
        "has_emby_env_file": bool((os.environ.get("EMBY_ENV_FILE") or cfg.get("EMBY_ENV_FILE", "")) and os.path.isfile(os.environ.get("EMBY_ENV_FILE") or cfg.get("EMBY_ENV_FILE", ""))),
    }


@app.post("/api/settings")
def update_settings(req: SettingsRequest, username: str = Depends(get_current_user)):
    if req.cron_expression and req.cron_expression.strip():
        try:
            CronTrigger.from_crontab(req.cron_expression.strip())
        except Exception:
            raise HTTPException(status_code=400, detail="全库/主定时 Cron 表达式格式无效")
    if req.daily_cron_expression and req.daily_cron_expression.strip():
        try:
            CronTrigger.from_crontab(req.daily_cron_expression.strip())
        except Exception:
            raise HTTPException(status_code=400, detail="日常库定时 Cron 表达式格式无效")

    configs = {
        "WORKER_CONCURRENCY": str(req.worker_concurrency),
        "BATCH_WRITE_SIZE": str(req.batch_write_size),
        "SOURCE_CONCURRENCY": str(req.source_concurrency),
        "CRON_EXPRESSION": req.cron_expression.strip(),
        "CRON_TARGET_SCOPE": req.cron_target_scope or "all",
        "CRON_FORCE_UPDATE": "1" if req.cron_force_update else "0",
        "DAILY_CRON_EXPRESSION": req.daily_cron_expression.strip(),
        "SYNC_OTHER_MODE": req.sync_other_mode if req.sync_other_mode in ("all_others", "whitelist") else "all_others",
        "METADATA_TYPES": req.metadata_types,
        "MAX_DOWNLOAD_SIZE_MB": str(max(1, int(req.max_download_size_mb))),
        "MAX_DELETE_RATIO": str(min(1.0, max(0.01, float(req.max_delete_ratio)))),
        "MAX_DELETE_ABS": str(max(1, int(req.max_delete_abs))),
        "NOTIFY_EMBY_DEFAULT": "1" if req.notify_emby_default else "0",
        "EMBY_NOTIFY_BATCH_SIZE": str(max(1, min(100, int(req.emby_notify_batch_size)))),
        "EMBY_NOTIFY_WAVE_INTERVAL": str(max(1.0, min(120.0, float(req.emby_notify_wave_interval)))),
        "EMBY_NOTIFY_MAX_ITEMS": str(max(10, min(5000, int(req.emby_notify_max_items)))),
        "EMBY_BASE": req.emby_base.strip(),
        "EMBY_API_KEY": req.emby_api_key.strip(),
    }
    db.update_global_configs(configs)
    setup_cron_jobs()
    return {"message": "配置更新成功"}


# ----------------- 任务同步执行 API -----------------

@app.post("/api/tasks/run")
def run_task(
    force: Optional[bool] = None,
    source_id: Optional[int] = None,
    scope: Optional[str] = None,
    group: Optional[str] = None,
    dry_run: Optional[bool] = None,
    force_delete: Optional[bool] = None,
    notify_emby: Optional[bool] = None,
    body: Optional[RunTaskRequest] = Body(default=None),
    username: str = Depends(get_current_user),
):
    """
    统一同步触发接口（同时兼容旧版 Query 参数与新版 JSON Body）：
    - scope='all'：全库一次跑（全部启用源）
    - scope='group' + group='daily'|'monthly'：按分组一次跑
    - scope='single' + source_id=N：单库独立跑
    - scope='selected' + source_ids=[...]：多选库一次跑
    """
    if body is not None:
        eff_scope = body.scope
        eff_group = body.group or ""
        eff_source_id = body.source_id
        eff_source_ids = body.source_ids or []
        eff_force = body.force
        eff_dry_run = body.dry_run
        eff_force_delete = body.force_delete
        eff_notify_emby = body.notify_emby
        eff_recent_hours = body.notify_recent_hours
    else:
        eff_source_id = source_id
        eff_source_ids = []
        eff_group = group or ""
        if eff_source_id is not None:
            eff_scope = "single"
        elif scope:
            eff_scope = scope
        elif eff_group:
            eff_scope = "group"
        else:
            eff_scope = "all"
        eff_force = True if force is None else force
        eff_dry_run = bool(dry_run) if dry_run is not None else False
        eff_force_delete = bool(force_delete) if force_delete is not None else False
        eff_notify_emby = bool(notify_emby) if notify_emby is not None else False
        eff_recent_hours = None

    if eff_scope == "single" and eff_source_id is not None:
        src = db.get_source_by_id(eff_source_id)
        if not src:
            raise HTTPException(status_code=404, detail=f"找不到同步源 ID: {eff_source_id}")
        sources = [src]
        lbl = f"单库: {src.get('library_label') or src['name']}"
        scope_key = f"single:{src['name']}"
    elif eff_scope == "selected":
        sources = db.get_sources_by_ids(eff_source_ids)
        lbl = f"自选多库 ({len(sources)}源)"
        scope_key = "selected"
    elif eff_scope == "group" and eff_group:
        sources = db.get_all_sources(only_enabled=True, sync_group=eff_group)
        grp_name = {
            "daily": "日常高频库",
            "movies": "电影库",
            "series": "剧集库",
            "others": "其他库",
            "monthly": "常规大库",
        }.get(eff_group, eff_group)
        lbl = f"分组: {grp_name} ({len(sources)}源)"
        scope_key = f"group:{eff_group}"
    else:
        sources = db.get_all_sources(only_enabled=True)
        lbl = f"全库同步 ({len(sources)}源)"
        scope_key = "all"

    if eff_recent_hours and eff_recent_hours > 0:
        lbl = f"补推Emby (近{eff_recent_hours:g}h · {lbl})"
        eff_force = False
        eff_notify_emby = True

    task_id = _start_sync_task(
        sources=sources,
        trigger_type="manual",
        target_scope=scope_key,
        target_label=lbl,
        force=eff_force,
        dry_run=eff_dry_run,
        force_delete=eff_force_delete,
        notify_emby=eff_notify_emby,
        notify_recent_hours=eff_recent_hours,
    )
    return {"task_id": task_id, "status": "running", "target_label": lbl, "source_count": len(sources)}


@app.post("/api/tasks/stop")
def stop_task(username: str = Depends(get_current_user)):
    with task_lock:
        proc = current_process
    if proc is None:
        raise HTTPException(status_code=400, detail="没有运行中的任务")
    try:
        proc.terminate()
        return {"message": "终止指令已发送"}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"终止任务失败: {str(e)}")


def _get_job_next_run(job_id: str) -> str:
    job = scheduler.get_job(job_id)
    if job and job.next_run_time:
        return job.next_run_time.strftime("%Y-%m-%d %H:%M:%S")
    return ""


@app.get("/api/tasks/status")
def get_task_status(username: str = Depends(get_current_user)):
    with task_lock:
        running = current_process is not None or current_task_id is not None
        tid = current_task_id
        meta = dict(current_task_meta) if running else {}
    history = db.get_sync_tasks(25)
    return {
        "running": running,
        "current_task_id": tid,
        "current_task_meta": meta,
        "stats": task_stats if running else None,
        "history": history,
        "schedule": {
            "main_next_run": _get_job_next_run("cron_sync_main"),
            "daily_next_run": _get_job_next_run("cron_sync_daily"),
        },
    }


@app.get("/api/tasks/logs/stream")
def stream_logs(token: Optional[str] = None):
    if not token:
        raise HTTPException(status_code=401, detail="未授权访问")
    try:
        jwt.decode(token, JWT_SECRET, algorithms=[JWT_ALGORITHM])
    except jwt.PyJWTError:
        raise HTTPException(status_code=401, detail="凭证无效")

    def event_generator():
        q = queue.Queue()
        log_listeners.append(q)
        for old_line in list(latest_logs):
            yield f"data: {old_line}\n\n"
        try:
            while True:
                try:
                    line = q.get(timeout=20)
                    yield f"data: {line}\n\n"
                except queue.Empty:
                    yield ": keepalive\n\n"
        except GeneratorExit:
            pass
        finally:
            if q in log_listeners:
                log_listeners.remove(q)

    return StreamingResponse(event_generator(), media_type="text/event-stream")


@app.get("/api/tasks/logs/download/{task_id}")
def download_log(task_id: int, token: Optional[str] = None):
    if not token:
        raise HTTPException(status_code=401, detail="未授权访问")
    try:
        jwt.decode(token, JWT_SECRET, algorithms=[JWT_ALGORITHM])
    except jwt.PyJWTError:
        raise HTTPException(status_code=401, detail="凭证无效")

    task = db.get_sync_task_by_id(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    log_file_name = task.get("log_file")
    if not log_file_name:
        raise HTTPException(status_code=404, detail="此任务没有关联的日志文件")
    log_file_path = os.path.join(LOGS_DIR, log_file_name)
    if not os.path.exists(log_file_path):
        raise HTTPException(status_code=404, detail="日志文件不存在或已被自动清理")
    return FileResponse(log_file_path, filename=log_file_name, media_type="text/plain")


@app.get("/api/tasks/logs/text/{task_id}")
def get_task_log_text(task_id: int, username: str = Depends(get_current_user)):
    if current_task_id == task_id:
        return {"logs": list(latest_logs)}
    task = db.get_sync_task_by_id(task_id)
    if not task:
        return {"logs": ["未找到指定任务信息"]}
    log_file_name = task.get("log_file")
    if not log_file_name:
        return {"logs": ["该任务无可用日志文件名"]}
    log_file_path = os.path.join(LOGS_DIR, log_file_name)
    if not os.path.exists(log_file_path):
        return {"logs": ["该日志文件已被自动清理或不存在"]}
    try:
        return {"logs": extract_task_logs(log_file_path, task_id), "task": task}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"读取日志失败: {str(e)}")


# ----------------- 页面路由 -----------------

@app.get("/")
def read_index():
    return FileResponse(os.path.join(STATIC_DIR, "index.html"))


@app.get("/login")
def read_login():
    return FileResponse(os.path.join(STATIC_DIR, "login.html"))


# ----------------- 双定时任务调度 -----------------

def run_scheduled_sync(scope_mode: str = "all"):
    with task_lock:
        if current_process is not None or current_task_id is not None:
            print(f"[Cron:{scope_mode}] 已有同步任务运行中，跳过本次定时触发。")
            return

    configs = db.get_all_global_configs()
    force_update = configs.get("CRON_FORCE_UPDATE", "1") in ("1", "true", "True")
    notify_emby = configs.get("NOTIFY_EMBY_DEFAULT", "0") in ("1", "true", "True")

    if scope_mode == "daily":
        sources = db.get_all_sources(only_enabled=True, sync_group="daily")
        lbl = f"定时-日常库 ({len(sources)}源)"
        scope_key = "group:daily"
    elif scope_mode == "monthly":
        sources = db.get_all_sources(only_enabled=True, sync_group="monthly")
        lbl = f"定时-月度库 ({len(sources)}源)"
        scope_key = "group:monthly"
    else:
        sources = db.get_all_sources(only_enabled=True)
        lbl = f"定时-全库 ({len(sources)}源)"
        scope_key = "all"

    if not sources:
        print(f"[Cron:{scope_mode}] 无启用同步源，跳过。")
        return

    try:
        _start_sync_task(
            sources=sources,
            trigger_type="cron",
            target_scope=scope_key,
            target_label=lbl,
            force=force_update,
            dry_run=False,
            force_delete=False,
            notify_emby=notify_emby,
        )
    except Exception as e:
        print(f"[Cron:{scope_mode}] 启动失败: {e}")


def setup_cron_jobs():
    for job in scheduler.get_jobs():
        job.remove()

    cfg = db.get_all_global_configs()
    main_cron = (cfg.get("CRON_EXPRESSION") or "").strip()
    main_scope = (cfg.get("CRON_TARGET_SCOPE") or "all").strip()
    daily_cron = (cfg.get("DAILY_CRON_EXPRESSION") or "").strip()

    if main_cron:
        try:
            scheduler.add_job(
                run_scheduled_sync,
                CronTrigger.from_crontab(main_cron),
                args=[main_scope],
                id="cron_sync_main",
                name=f"Main cron sync ({main_scope})",
            )
            print(f"[Scheduler] 主定时已生效: {main_cron} (scope={main_scope})")
        except Exception as e:
            print(f"[Scheduler] 主定时配置失败: {e}")

    if daily_cron:
        try:
            scheduler.add_job(
                run_scheduled_sync,
                CronTrigger.from_crontab(daily_cron),
                args=["daily"],
                id="cron_sync_daily",
                name="Daily cron sync",
            )
            print(f"[Scheduler] 日常库定时已生效: {daily_cron}")
        except Exception as e:
            print(f"[Scheduler] 日常库定时配置失败: {e}")


try:
    setup_cron_jobs()
except Exception as e:
    print(f"[Startup] Error initializing cron jobs: {e}")
