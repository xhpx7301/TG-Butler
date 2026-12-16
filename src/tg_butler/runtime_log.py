"""Unified persistent rotating runtime event log for all TG-Butler modules."""

from __future__ import annotations

import json
import os
import threading
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from filelock import FileLock, Timeout

MAX_LOG_BYTES = 512 * 1024
BACKUP_COUNT = 3
MAX_MESSAGE_CHARS = 1000
_THREAD_LOCK = threading.Lock()

LEVEL_ZH = {
    "INFO": "信息",
    "WARNING": "警告",
    "ERROR": "错误",
}

_MODULE_LABELS: dict[str, str] = {
    "core": "核心服务与监控",
    "checkin": "定时签到",
    "nodeseek": "NodeSeek",
    "summary": "日报与 AI",
    "media": "媒体下载",
    "emby": "Emby",
    "gdrive": "Google Drive",
    "backup": "备份与维护",
}


def runtime_log_path(data_dir: Path) -> Path:
    return Path(data_dir) / "runtime-events.jsonl"


def _lock_path(data_dir: Path) -> Path:
    return Path(data_dir) / ".runtime-events.lock"


def register_module_label(module_id: str, label: str) -> None:
    key = str(module_id or "").strip().lower()
    if key and label:
        _MODULE_LABELS[key] = str(label).strip()


def module_label(module_id: str) -> str:
    key = str(module_id or "").strip().lower()
    return _MODULE_LABELS.get(key, key or "未分类")


def level_zh(level: str) -> str:
    lvl = str(level or "INFO").upper()
    return LEVEL_ZH.get(lvl, lvl)


def _now_str(timezone_name: str = "Asia/Shanghai") -> str:
    try:
        tz = ZoneInfo(timezone_name)
    except Exception:
        tz = ZoneInfo("Asia/Shanghai")
    return datetime.now(tz).strftime("%Y-%m-%d %H:%M:%S")


def _rotate_if_needed(path: Path) -> None:
    if not path.is_file() or path.stat().st_size < MAX_LOG_BYTES:
        return
    for idx in range(BACKUP_COUNT, 0, -1):
        src = path if idx == 1 else path.with_name(f"{path.name}.{idx - 1}")
        dst = path.with_name(f"{path.name}.{idx}")
        if dst.exists() and idx == BACKUP_COUNT:
            dst.unlink(missing_ok=True)
        if src.exists():
            os.replace(src, dst)


def append_runtime_event(
    data_dir: Path,
    module: str,
    level: str,
    message: str,
    *,
    timezone_name: str = "Asia/Shanghai",
    meta: dict | None = None,
) -> None:
    """Append a structured runtime event safely across processes.

    Designed to never raise into business workflows on transient IO/lock errors.
    """
    mod = str(module or "core").strip().lower() or "core"
    lvl = str(level or "INFO").upper()
    if lvl not in LEVEL_ZH:
        lvl = "INFO"
    clean_msg = " ".join(str(message or "").splitlines()).strip()
    if not clean_msg:
        return
    if len(clean_msg) > MAX_MESSAGE_CHARS:
        clean_msg = clean_msg[: MAX_MESSAGE_CHARS - 3] + "..."
    record: dict = {
        "ts": _now_str(timezone_name),
        "module": mod,
        "level": lvl,
        "message": clean_msg,
    }
    if isinstance(meta, dict) and meta:
        record["meta"] = meta
    encoded = json.dumps(record, ensure_ascii=False) + "\n"
    try:
        target_dir = Path(data_dir)
        target_dir.mkdir(parents=True, exist_ok=True)
        log_file = runtime_log_path(target_dir)
        file_lock = FileLock(str(_lock_path(target_dir)), mode=0o600, timeout=2)
        with _THREAD_LOCK, file_lock:
            _rotate_if_needed(log_file)
            with log_file.open("a", encoding="utf-8") as handle:
                handle.write(encoded)
            try:
                os.chmod(log_file, 0o600)
            except OSError:
                pass
    except (OSError, Timeout, ValueError):
        return


def read_runtime_events(
    data_dir: Path,
    *,
    limit: int = 300,
    module: str | None = None,
    level: str | None = None,
) -> list[dict]:
    """Read recent unified runtime events in reverse chronological order (newest first)."""
    path = runtime_log_path(data_dir)
    if not path.is_file():
        return []
    mod_filter = str(module or "").strip().lower() or None
    lvl_filter = str(level or "").strip().upper() or None
    try:
        raw_lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []

    events: list[dict] = []
    for raw in reversed(raw_lines):
        line = raw.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if not isinstance(item, dict):
            continue
        mod = str(item.get("module") or "core").strip().lower()
        lvl = str(item.get("level") or "INFO").strip().upper()
        if mod_filter and mod_filter != "all" and mod != mod_filter:
            continue
        if lvl_filter == "ERROR" and lvl != "ERROR":
            continue
        if lvl_filter == "WARNING" and lvl not in {"WARNING", "ERROR"}:
            continue
        events.append(
            {
                "ts": str(item.get("ts") or ""),
                "module": mod,
                "module_name": module_label(mod),
                "level": lvl,
                "level_zh": level_zh(lvl),
                "message": str(item.get("message") or ""),
                "meta": item.get("meta") if isinstance(item.get("meta"), dict) else {},
            }
        )
        if len(events) >= limit:
            break
    return events


def format_event_line(event: dict, *, include_module: bool = True) -> str:
    ts = event.get("ts") or "-"
    lvl = event.get("level_zh") or level_zh(str(event.get("level") or "INFO"))
    msg = event.get("message") or ""
    if include_module:
        mod_name = event.get("module_name") or module_label(str(event.get("module") or "core"))
        return f"[{ts}] [{lvl}] [{mod_name}] {msg}"
    return f"[{ts}] [{lvl}] {msg}"
