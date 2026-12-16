"""Persistent rotating runtime log and status snapshot for TG-Butler media downloads."""

from __future__ import annotations

import json
import os
import threading
from datetime import datetime
from pathlib import Path
from uuid import uuid4
from zoneinfo import ZoneInfo

from tg_butler.runtime_log import append_runtime_event

MAX_LOG_BYTES = 512 * 1024
BACKUP_COUNT = 3
_LOCK = threading.Lock()


def media_log_path(data_dir: Path) -> Path:
    return Path(data_dir) / "media.log"


def media_runtime_path(data_dir: Path) -> Path:
    return Path(data_dir) / "media-runtime.json"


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


def _write_json_atomic(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid4().hex[:6]}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def read_media_runtime(data_dir: Path) -> dict:
    path = media_runtime_path(data_dir)
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def write_media_runtime(data_dir: Path, payload: dict) -> None:
    with _LOCK:
        existing = read_media_runtime(data_dir)
        merged = dict(payload)
        if "counters" not in merged:
            merged["counters"] = existing.get(
                "counters", {"downloaded": 0, "skipped": 0, "error": 0}
            )
        if "last_event" not in merged and "last_event" in existing:
            merged["last_event"] = existing["last_event"]
        merged.setdefault("active_downloads", [])
        _write_json_atomic(media_runtime_path(data_dir), merged)


def update_active_downloads(data_dir: Path, downloads: list[dict]) -> None:
    with _LOCK:
        runtime = read_media_runtime(data_dir)
        runtime["active_downloads"] = list(downloads)
        _write_json_atomic(media_runtime_path(data_dir), runtime)


def append_media_log(
    data_dir: Path,
    level: str,
    message: str,
    *,
    timezone_name: str = "Asia/Shanghai",
    counter: str | None = None,
) -> None:
    ts = _now_str(timezone_name)
    lvl = (level or "INFO").upper()
    clean_msg = " ".join(str(message or "").splitlines()).strip()
    lvl_zh = {"INFO": "信息", "WARNING": "警告", "ERROR": "错误"}.get(lvl, lvl)
    line = f"[{ts}] [{lvl_zh}] {clean_msg}\n"
    with _LOCK:
        log_file = media_log_path(data_dir)
        log_file.parent.mkdir(parents=True, exist_ok=True)
        _rotate_if_needed(log_file)
        with log_file.open("a", encoding="utf-8") as handle:
            handle.write(line)
        try:
            os.chmod(log_file, 0o600)
        except OSError:
            pass
        runtime = read_media_runtime(data_dir)
        counters = runtime.setdefault("counters", {"downloaded": 0, "skipped": 0, "error": 0})
        if counter in {"downloaded", "skipped", "error"}:
            counters[counter] = int(counters.get(counter, 0)) + 1
        runtime["last_event"] = {"time": ts, "level": lvl, "message": clean_msg}
        _write_json_atomic(media_runtime_path(data_dir), runtime)
    append_runtime_event(data_dir, "media", lvl, clean_msg, timezone_name=timezone_name)


def read_media_log_lines(data_dir: Path, limit: int = 160) -> list[str]:
    path = media_log_path(data_dir)
    if not path.is_file():
        return []
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        return lines[-limit:]
    except Exception:
        return []
