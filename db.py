# -*- coding: utf-8 -*-
"""
STRM 同步控制面板数据库管理模块 (v2.0)
使用 SQLite 实现轻量持久化存储，100% 向下兼容旧版 strm_sync.db，自动无损迁移新字段。
支持单库独立同步、按分类同步（日常高频 / 电影库 / 剧集库 / 其他）、多选批量同步与全库一次同步，
以及同步源配置的 JSON 导出/导入。
"""
import os
import json
import sqlite3
import datetime
import hashlib
import shutil

_base_dir = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(_base_dir, "cache", "strm_sync.db")

os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)

_old_db_path = os.path.join(_base_dir, "strm_sync.db")
if os.path.exists(_old_db_path) and not os.path.exists(DB_PATH):
    try:
        shutil.move(_old_db_path, DB_PATH)
    except Exception:
        pass

try:
    import bcrypt
    HAS_BCRYPT = True
except ImportError:
    HAS_BCRYPT = False

VALID_GROUPS = ("daily", "movies", "series", "others")


def get_db_connection():
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    return conn


def hash_password(password: str) -> str:
    if HAS_BCRYPT:
        salt = bcrypt.gensalt()
        hashed = bcrypt.hashpw(password.encode("utf-8"), salt)
        return hashed.decode("utf-8")
    salt = "strm_sync_salt_2026"
    return hashlib.sha256((password + salt).encode("utf-8")).hexdigest()


def check_password(password: str, hashed: str) -> bool:
    if HAS_BCRYPT:
        try:
            return bcrypt.checkpw(password.encode("utf-8"), hashed.encode("utf-8"))
        except Exception:
            return False
    salt = "strm_sync_salt_2026"
    expected = hashlib.sha256((password + salt).encode("utf-8")).hexdigest()
    return expected == hashed


def _safe_add_column(cursor, table: str, col_def: str):
    try:
        cursor.execute(f"ALTER TABLE {table} ADD COLUMN {col_def}")
    except sqlite3.OperationalError:
        pass


def init_db():
    """初始化与平滑升级数据库表（绝不覆盖用户已有设置）"""
    conn = get_db_connection()
    cursor = conn.cursor()

    # 1. 用户表
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS users (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        username TEXT UNIQUE NOT NULL,
        password_hash TEXT NOT NULL,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    );
    """)

    # 2. 全局配置表
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS global_configs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        config_key TEXT UNIQUE NOT NULL,
        config_value TEXT NOT NULL
    );
    """)

    # 3. 同步源表
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS sync_sources (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT UNIQUE NOT NULL,
        gd_path TEXT NOT NULL,
        strm_path TEXT NOT NULL,
        remote_path TEXT NOT NULL,
        sync_metadata INTEGER DEFAULT 1,
        sort_order INTEGER DEFAULT 0,
        drive_type TEXT DEFAULT 'GoogleDrive',
        is_pinned INTEGER DEFAULT 0,
        sync_group TEXT DEFAULT 'others',
        library_label TEXT DEFAULT '',
        enabled INTEGER DEFAULT 1,
        protected_subdirs TEXT DEFAULT '[]',
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    );
    """)

    for col in [
        "sync_metadata INTEGER DEFAULT 1",
        "sort_order INTEGER DEFAULT 0",
        "drive_type TEXT DEFAULT 'GoogleDrive'",
        "is_pinned INTEGER DEFAULT 0",
        "sync_group TEXT DEFAULT 'others'",
        "library_label TEXT DEFAULT ''",
        "enabled INTEGER DEFAULT 1",
        "protected_subdirs TEXT DEFAULT '[]'",
    ]:
        _safe_add_column(cursor, "sync_sources", col)

    # 4. 任务历史表
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS sync_tasks (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        status TEXT NOT NULL,
        trigger_type TEXT NOT NULL,
        target_scope TEXT DEFAULT 'all',
        target_label TEXT DEFAULT '全库同步',
        dry_run INTEGER DEFAULT 0,
        start_time TIMESTAMP,
        end_time TIMESTAMP,
        force_update INTEGER DEFAULT 0,
        items_parsed INTEGER DEFAULT 0,
        strm_written INTEGER DEFAULT 0,
        strm_updated INTEGER DEFAULT 0,
        files_removed INTEGER DEFAULT 0,
        mediainfo_removed INTEGER DEFAULT 0,
        dirs_removed INTEGER DEFAULT 0,
        metadata_synced INTEGER DEFAULT 0,
        elapsed_time REAL DEFAULT 0.0,
        log_file TEXT,
        summary_json TEXT DEFAULT ''
    );
    """)

    for col in [
        "metadata_synced INTEGER DEFAULT 0",
        "target_scope TEXT DEFAULT 'all'",
        "target_label TEXT DEFAULT '全库同步'",
        "dry_run INTEGER DEFAULT 0",
        "strm_updated INTEGER DEFAULT 0",
        "mediainfo_removed INTEGER DEFAULT 0",
        "summary_json TEXT DEFAULT ''",
    ]:
        _safe_add_column(cursor, "sync_tasks", col)

    conn.commit()

    # 5. 默认管理员用户 (admin / admin123)
    cursor.execute("SELECT COUNT(*) FROM users")
    if cursor.fetchone()[0] == 0:
        hashed = hash_password("admin123")
        cursor.execute("INSERT INTO users (username, password_hash) VALUES (?, ?)", ("admin", hashed))
        conn.commit()

    # 6. 默认全局配置（INSERT OR IGNORE 保证重启不覆盖已保存配置）
    default_configs = [
        ("WORKER_CONCURRENCY", "16"),
        ("BATCH_WRITE_SIZE", "1000"),
        ("SOURCE_CONCURRENCY", "4"),
        ("CRON_EXPRESSION", ""),
        ("CRON_TARGET_SCOPE", "all"),
        ("CRON_FORCE_UPDATE", "1"),
        ("DAILY_CRON_EXPRESSION", ""),
        ("SYNC_OTHER_MODE", "all_others"),
        ("METADATA_TYPES", "nfo,jpg,jpeg,png,svg,webp,tbn,ass,srt,sup,ssa,sub,idx,vtt,mp3,flac,wav,aac,lrc,cue,txt,pdf"),
        ("MAX_DOWNLOAD_SIZE_MB", "500"),
        ("MAX_DELETE_RATIO", "0.20"),
        ("MAX_DELETE_ABS", "200"),
        ("NOTIFY_EMBY_DEFAULT", "0"),
        ("EMBY_NOTIFY_BATCH_SIZE", "12"),
        ("EMBY_NOTIFY_WAVE_INTERVAL", "10"),
        ("EMBY_NOTIFY_MAX_ITEMS", "500"),
        ("EMBY_BASE", ""),
        ("EMBY_API_KEY", ""),
        ("EMBY_ENV_FILE", os.environ.get("EMBY_ENV_FILE", "")),
    ]
    for key, val in default_configs:
        cursor.execute(
            "INSERT OR IGNORE INTO global_configs (config_key, config_value) VALUES (?, ?)",
            (key, val),
        )
    conn.commit()

    # 7. 若用户通过外部挂载提供了 presets.json（由环境变量 PRESETS_FILE 指定），则自动无损导入
    presets_file = os.environ.get("PRESETS_FILE", "").strip()
    if presets_file and os.path.isfile(presets_file):
        try:
            with open(presets_file, "r", encoding="utf-8") as f:
                preset_items = json.load(f)
            if isinstance(preset_items, list):
                _import_sources_in_conn(conn, preset_items, overwrite_existing=False)
        except Exception as e:
            print(f"[DB] 加载外部预设文件 {presets_file} 失败: {e}")

    conn.close()


def _serialize_protected(protected_subdirs) -> str:
    if not protected_subdirs:
        return "[]"
    if isinstance(protected_subdirs, str):
        items = [x.strip().strip("/") for x in protected_subdirs.splitlines() if x.strip()]
    else:
        items = [str(x).strip().strip("/") for x in protected_subdirs if str(x).strip()]
    return json.dumps(items, ensure_ascii=False)


def _import_sources_in_conn(conn, items, overwrite_existing: bool = False):
    cursor = conn.cursor()
    added = 0
    updated = 0
    skipped = 0
    cursor.execute("SELECT COALESCE(MAX(sort_order), -1) + 1 FROM sync_sources")
    next_order = cursor.fetchone()[0]

    for raw in items:
        if not isinstance(raw, dict):
            continue
        name = str(raw.get("name", "")).strip()
        gd_path = str(raw.get("gd_path", "")).strip()
        strm_path = str(raw.get("strm_path", "")).strip()
        remote_path = str(raw.get("remote_path", "")).strip()
        if not (name and gd_path and strm_path and remote_path):
            skipped += 1
            continue

        sync_metadata = 1 if raw.get("sync_metadata", 1) else 0
        drive_type = str(raw.get("drive_type") or "GoogleDrive")
        is_pinned = 1 if raw.get("is_pinned", 0) else 0
        sync_group = str(raw.get("sync_group") or "others")
        if sync_group not in VALID_GROUPS:
            sync_group = "others"
        library_label = str(raw.get("library_label") or "")
        enabled = 1 if raw.get("enabled", 1) else 0
        prot_str = _serialize_protected(raw.get("protected_subdirs"))
        sort_order = int(raw["sort_order"]) if "sort_order" in raw and str(raw["sort_order"]).isdigit() else next_order

        cursor.execute("SELECT id FROM sync_sources WHERE name = ?", (name,))
        row = cursor.fetchone()
        if not row:
            cursor.execute(
                """INSERT INTO sync_sources
                   (name, gd_path, strm_path, remote_path, sync_metadata, sort_order,
                    drive_type, is_pinned, sync_group, library_label, enabled, protected_subdirs)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    name, gd_path, strm_path, remote_path, sync_metadata, sort_order,
                    drive_type, is_pinned, sync_group, library_label, enabled, prot_str,
                ),
            )
            next_order += 1
            added += 1
        elif overwrite_existing:
            cursor.execute(
                """UPDATE sync_sources SET
                   gd_path = ?, strm_path = ?, remote_path = ?, sync_metadata = ?,
                   drive_type = ?, is_pinned = ?, sync_group = ?, library_label = ?,
                   enabled = ?, protected_subdirs = ?
                   WHERE name = ?""",
                (
                    gd_path, strm_path, remote_path, sync_metadata,
                    drive_type, is_pinned, sync_group, library_label,
                    enabled, prot_str, name,
                ),
            )
            updated += 1
        else:
            skipped += 1

    conn.commit()
    return added, updated, skipped


def import_sync_sources(items, overwrite_existing: bool = False):
    conn = get_db_connection()
    try:
        return _import_sources_in_conn(conn, items, overwrite_existing=overwrite_existing)
    finally:
        conn.close()


# ----------------- 用户操作 -----------------

def verify_user(username, password):
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM users WHERE username = ?", (username,))
    user = cursor.fetchone()
    conn.close()
    if user and check_password(password, user["password_hash"]):
        return {"id": user["id"], "username": user["username"]}
    return None


def change_user_password(username, old_password, new_password):
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM users WHERE username = ?", (username,))
    user = cursor.fetchone()
    if not user or not check_password(old_password, user["password_hash"]):
        conn.close()
        return False, "原密码错误"

    new_hashed = hash_password(new_password)
    cursor.execute("UPDATE users SET password_hash = ? WHERE username = ?", (new_hashed, username))
    conn.commit()
    conn.close()
    return True, "密码修改成功"


# ----------------- 全局配置操作 -----------------

def get_all_global_configs():
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT config_key, config_value FROM global_configs")
    rows = cursor.fetchall()
    conn.close()
    return {row["config_key"]: row["config_value"] for row in rows}


def update_global_configs(configs_dict):
    conn = get_db_connection()
    cursor = conn.cursor()
    for key, val in configs_dict.items():
        cursor.execute(
            "INSERT OR REPLACE INTO global_configs (config_key, config_value) VALUES (?, ?)",
            (key, str(val)),
        )
    conn.commit()
    conn.close()
    return True


# ----------------- 数据源操作 -----------------

def _hydrate_source(row) -> dict:
    d = dict(row)
    raw_prot = d.get("protected_subdirs") or "[]"
    if isinstance(raw_prot, str):
        try:
            d["protected_subdirs"] = json.loads(raw_prot)
        except Exception:
            d["protected_subdirs"] = [x.strip() for x in raw_prot.splitlines() if x.strip()]
    if not isinstance(d["protected_subdirs"], list):
        d["protected_subdirs"] = []
    if not d.get("sync_group"):
        d["sync_group"] = "others"
    if d.get("enabled") is None:
        d["enabled"] = 1
    return d


def get_all_sources(only_enabled: bool = False, sync_group: str = ""):
    conn = get_db_connection()
    cursor = conn.cursor()
    sql = "SELECT * FROM sync_sources"
    conds = []
    params = []
    if only_enabled:
        conds.append("COALESCE(enabled, 1) = 1")
    if sync_group:
        if sync_group == "monthly":
            # "常规大库 / 月度大库" 代表除 daily 外的全部启用库（电影库 + 剧集库 + 其他）
            conds.append("COALESCE(sync_group, 'others') != 'daily'")
        else:
            conds.append("sync_group = ?")
            params.append(sync_group)
    if conds:
        sql += " WHERE " + " AND ".join(conds)
    sql += " ORDER BY is_pinned DESC, sort_order ASC, id ASC"
    cursor.execute(sql, params)
    rows = cursor.fetchall()
    conn.close()
    return [_hydrate_source(row) for row in rows]


def get_sources_by_ids(source_ids):
    if not source_ids:
        return []
    conn = get_db_connection()
    cursor = conn.cursor()
    placeholders = ",".join("?" for _ in source_ids)
    cursor.execute(
        f"SELECT * FROM sync_sources WHERE id IN ({placeholders}) ORDER BY is_pinned DESC, sort_order ASC, id ASC",
        list(source_ids),
    )
    rows = cursor.fetchall()
    conn.close()
    return [_hydrate_source(row) for row in rows]


def get_source_by_id(source_id):
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM sync_sources WHERE id = ?", (source_id,))
    row = cursor.fetchone()
    conn.close()
    return _hydrate_source(row) if row else None


def update_sources_order(ordered_ids):
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        for index, source_id in enumerate(ordered_ids):
            cursor.execute("UPDATE sync_sources SET sort_order = ? WHERE id = ?", (index, source_id))
        conn.commit()
        return True
    except Exception as e:
        print(f"[DB] 更新源排序异常: {e}")
        return False
    finally:
        conn.close()


def toggle_pin_source(source_id):
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT is_pinned FROM sync_sources WHERE id = ?", (source_id,))
        row = cursor.fetchone()
        if not row:
            return False, "同步源不存在"
        new_val = 1 if row["is_pinned"] == 0 else 0
        cursor.execute("UPDATE sync_sources SET is_pinned = ? WHERE id = ?", (new_val, source_id))
        conn.commit()
        return True, "取消置顶成功" if new_val == 0 else "置顶成功"
    except Exception as e:
        return False, f"更新置顶失败: {e}"
    finally:
        conn.close()


def toggle_enable_source(source_id):
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT COALESCE(enabled, 1) AS enabled FROM sync_sources WHERE id = ?", (source_id,))
        row = cursor.fetchone()
        if not row:
            return False, "同步源不存在"
        new_val = 0 if row["enabled"] else 1
        cursor.execute("UPDATE sync_sources SET enabled = ? WHERE id = ?", (new_val, source_id))
        conn.commit()
        return True, "已启用（参与全库同步）" if new_val else "已停用（跳过全库同步）"
    except Exception as e:
        return False, f"切换状态失败: {e}"
    finally:
        conn.close()


def add_sync_source(
    name,
    gd_path,
    strm_path,
    remote_path,
    sync_metadata=1,
    drive_type="GoogleDrive",
    is_pinned=0,
    sync_group="others",
    library_label="",
    enabled=1,
    protected_subdirs=None,
):
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT COALESCE(MAX(sort_order), -1) + 1 FROM sync_sources")
        next_order = cursor.fetchone()[0]
        cursor.execute(
            """INSERT INTO sync_sources
               (name, gd_path, strm_path, remote_path, sync_metadata, sort_order,
                drive_type, is_pinned, sync_group, library_label, enabled, protected_subdirs)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                name,
                gd_path,
                strm_path,
                remote_path,
                sync_metadata,
                next_order,
                drive_type,
                is_pinned,
                sync_group if sync_group in VALID_GROUPS else "others",
                library_label or "",
                1 if enabled else 0,
                _serialize_protected(protected_subdirs),
            ),
        )
        conn.commit()
        success, msg = True, "添加源成功"
    except sqlite3.IntegrityError:
        success, msg = False, f"源名称 '{name}' 已存在"
    finally:
        conn.close()
    return success, msg


def update_sync_source(
    source_id,
    name,
    gd_path,
    strm_path,
    remote_path,
    sync_metadata=1,
    drive_type="GoogleDrive",
    is_pinned=0,
    sync_group="others",
    library_label="",
    enabled=1,
    protected_subdirs=None,
):
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        cursor.execute(
            """UPDATE sync_sources SET
               name = ?, gd_path = ?, strm_path = ?, remote_path = ?, sync_metadata = ?,
               drive_type = ?, is_pinned = ?, sync_group = ?, library_label = ?,
               enabled = ?, protected_subdirs = ?
               WHERE id = ?""",
            (
                name,
                gd_path,
                strm_path,
                remote_path,
                sync_metadata,
                drive_type,
                is_pinned,
                sync_group if sync_group in VALID_GROUPS else "others",
                library_label or "",
                1 if enabled else 0,
                _serialize_protected(protected_subdirs),
                source_id,
            ),
        )
        conn.commit()
        success, msg = True, "修改源成功"
    except sqlite3.IntegrityError:
        success, msg = False, f"源名称 '{name}' 已被占用"
    finally:
        conn.close()
    return success, msg


def delete_sync_source(source_id):
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("DELETE FROM sync_sources WHERE id = ?", (source_id,))
    conn.commit()
    conn.close()
    return True


# ----------------- 任务历史操作 -----------------

def create_sync_task(trigger_type, force_update, target_scope="all", target_label="全库同步", dry_run=False):
    conn = get_db_connection()
    cursor = conn.cursor()
    start_time = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    cursor.execute(
        """INSERT INTO sync_tasks
           (status, trigger_type, target_scope, target_label, dry_run, start_time, force_update)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (
            "running",
            trigger_type,
            target_scope,
            target_label,
            1 if dry_run else 0,
            start_time,
            1 if force_update else 0,
        ),
    )
    task_id = cursor.lastrowid
    conn.commit()
    conn.close()
    return task_id


def finish_sync_task(
    task_id,
    status,
    items_parsed=0,
    strm_written=0,
    strm_updated=0,
    files_removed=0,
    mediainfo_removed=0,
    dirs_removed=0,
    metadata_synced=0,
    elapsed_time=0.0,
    log_file="",
    summary_json="",
):
    conn = get_db_connection()
    cursor = conn.cursor()
    end_time = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    cursor.execute(
        """UPDATE sync_tasks SET
            status = ?, end_time = ?, items_parsed = ?, strm_written = ?, strm_updated = ?,
            files_removed = ?, mediainfo_removed = ?, dirs_removed = ?, metadata_synced = ?,
            elapsed_time = ?, log_file = ?, summary_json = ?
           WHERE id = ?""",
        (
            status,
            end_time,
            items_parsed,
            strm_written,
            strm_updated,
            files_removed,
            mediainfo_removed,
            dirs_removed,
            metadata_synced,
            elapsed_time,
            log_file,
            summary_json,
            task_id,
        ),
    )
    conn.commit()
    conn.close()


def get_sync_tasks(limit=20):
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM sync_tasks ORDER BY id DESC LIMIT ?", (limit,))
    rows = cursor.fetchall()
    conn.close()
    return [dict(row) for row in rows]


def get_sync_task_by_id(task_id):
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM sync_tasks WHERE id = ?", (task_id,))
    row = cursor.fetchone()
    conn.close()
    return dict(row) if row else None


init_db()
