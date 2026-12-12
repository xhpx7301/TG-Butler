"""Download videos from watched Telegram chats or message links into a staging directory."""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import os
import re
import time
from collections import defaultdict
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime
from html import escape
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4
from zoneinfo import ZoneInfo

from telethon.errors import RPCError
from telethon.tl.types import Document, DocumentAttributeAnimated, DocumentAttributeFilename
from telethon.utils import get_display_name

from tg_butler.media_log import append_media_log, update_active_downloads
from tg_butler.media_retry import DownloadStopped, MediaRetry
from tg_butler.media_transfer import TelegramMediaTransfer

log = logging.getLogger(__name__)

TG_LINK_RE = re.compile(
    r"(?:https?://)?(?:t\.me|telegram\.me|telegram\.dog)/[A-Za-z0-9_/?=&%#+.-]+", re.I
)
URL_STRIP_RE = re.compile(r"https?://\S+|t\.me/\S+", re.I)
UNSAFE_NAME_RE = re.compile(r'[\\/:*?"<>|\x00-\x1f]+')
RESERVED_TG_PATHS = {
    "c",
    "s",
    "addstickers",
    "addemoji",
    "joinchat",
    "share",
    "iv",
    "proxy",
    "socks",
    "login",
    "setlanguage",
}
VIDEO_EXTENSIONS = {".mp4", ".mkv", ".mov", ".webm", ".avi", ".m4v", ".ts", ".flv"}
MIME_EXTENSION_MAP = {
    "video/mp4": ".mp4",
    "video/x-matroska": ".mkv",
    "video/quicktime": ".mov",
    "video/webm": ".webm",
    "video/x-msvideo": ".avi",
    "video/mp2t": ".ts",
    "video/x-flv": ".flv",
}
GENERIC_STEMS = {"video", "document", "file", "media", "unnamed"}


@dataclass(slots=True)
class DownloadResult:
    status: str  # downloaded | skipped | not_video | error
    path: Path | None = None
    size_bytes: int = 0
    detail: str = ""
    duration_sec: float = 0.0


def extract_telegram_links(text: str) -> list[str]:
    """Extract unique Telegram message links from text while preserving order."""
    found: list[str] = []
    seen: set[str] = set()
    for match in TG_LINK_RE.findall(text or ""):
        cleaned = match.rstrip(".,;:!?)'\"")
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            found.append(cleaned)
    return found


def parse_telegram_link(url: str) -> tuple[int | str, int] | None:
    """Parse a public or private Telegram message URL into ``(peer, message_id)``."""
    raw = url.strip()
    if not raw:
        return None
    if not raw.lower().startswith(("http://", "https://")):
        raw = f"https://{raw}"
    parts_url = urlsplit(raw)
    if (parts_url.hostname or "").lower() not in {"t.me", "telegram.me", "telegram.dog"}:
        return None
    segments = [seg for seg in parts_url.path.split("/") if seg]
    if len(segments) < 2:
        return None
    if segments[0].lower() == "c":
        if len(segments) >= 3 and segments[1].isdigit() and segments[-1].isdigit():
            return int(f"-100{segments[1]}"), int(segments[-1])
        return None
    username = segments[0]
    if username.startswith("+") or username.lower() in RESERVED_TG_PATHS:
        return None
    if not segments[-1].isdigit():
        return None
    return username, int(segments[-1])


def _is_animated_document(document) -> bool:
    for attr in getattr(document, "attributes", None) or ():
        if isinstance(attr, DocumentAttributeAnimated) or (
            type(attr).__name__ == "DocumentAttributeAnimated"
        ):
            return True
    return False


def is_video_message(message) -> bool:
    """Return True when the Telegram message carries a downloadable non-GIF video."""
    if message is None or getattr(message, "gif", None) is not None:
        return False
    document = getattr(message, "document", None)
    if document is not None and _is_animated_document(document):
        return False
    if getattr(message, "video", None) is not None:
        return True
    mime = (getattr(document, "mime_type", "") or "").lower()
    return mime.startswith("video/")


def _original_filename(message) -> str:
    document = getattr(message, "document", None) or getattr(message, "video", None)
    for attr in getattr(document, "attributes", None) or ():
        if isinstance(attr, DocumentAttributeFilename) or hasattr(attr, "file_name"):
            name = getattr(attr, "file_name", None)
            if isinstance(name, str) and name.strip():
                return name.strip()
    file_obj = getattr(message, "file", None)
    name = getattr(file_obj, "name", None)
    return name.strip() if isinstance(name, str) and name.strip() else ""


def video_extension(message) -> str:
    """Determine a safe video file extension for Emby compatibility."""
    orig = _original_filename(message)
    if orig:
        suffix = Path(orig).suffix.lower()
        if suffix in VIDEO_EXTENSIONS:
            return suffix
    document = getattr(message, "document", None) or getattr(message, "video", None)
    mime = (getattr(document, "mime_type", "") or "").lower()
    return MIME_EXTENSION_MAP.get(mime, ".mp4")


def _sanitize_component(value: str, max_len: int = 40) -> str:
    cleaned = UNSAFE_NAME_RE.sub("_", value or "")
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" ._")
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len].rstrip(" ._")
    return cleaned


def build_video_filename(message, source_label: str = "") -> str:
    """Build the target filename directly from the original video filename."""
    del source_label
    orig = _original_filename(message)
    stem = _sanitize_component(Path(orig).stem, max_len=120) if orig else ""
    ext = video_extension(message)
    if stem:
        return f"{stem}{ext}"
    msg_id = getattr(message, "id", None) or 0
    return f"video_{msg_id}{ext}"


def _message_size(message) -> int:
    document = getattr(message, "document", None) or getattr(message, "video", None)
    size = getattr(document, "size", None)
    if isinstance(size, int) and size > 0:
        return size
    file_obj = getattr(message, "file", None)
    fsize = getattr(file_obj, "size", None)
    return int(fsize) if isinstance(fsize, int) and fsize > 0 else 0


def _format_size(num_bytes: int) -> str:
    if num_bytes >= 1024**3:
        return f"{num_bytes / (1024**3):.2f} GB"
    if num_bytes >= 1024**2:
        return f"{num_bytes / (1024**2):.1f} MB"
    if num_bytes >= 1024:
        return f"{num_bytes / 1024:.1f} KB"
    return f"{num_bytes} B"


def _format_speed(bytes_per_sec: float) -> str:
    bps = max(0.0, float(bytes_per_sec or 0.0))
    if bps >= 1024**2:
        return f"{bps / (1024**2):.1f} MB/s"
    if bps >= 1024:
        return f"{bps / 1024:.1f} KB/s"
    return f"{int(bps)} B/s"


def _format_duration(seconds: float) -> str:
    sec = max(0.0, float(seconds or 0.0))
    if sec < 60:
        return f"{sec:.1f}s"
    mins, rem = divmod(int(sec), 60)
    hours, mins = divmod(mins, 60)
    if hours:
        return f"{hours}h{mins}m{rem}s"
    return f"{mins}m{rem}s"


def _supports_progress_callback(fn) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    for name, param in sig.parameters.items():
        if name == "progress_callback" or param.kind == inspect.Parameter.VAR_KEYWORD:
            return True
    return False


class MediaDownloader:
    """Coordinate concurrent video downloads and Telegram completion notifications."""

    def __init__(
        self,
        clients: dict,
        primary_account_id: str,
        download_dir: Path,
        notifier,
        *,
        max_concurrent: int = 2,
        data_dir: Path | None = None,
        timezone_name: str = "Asia/Shanghai",
    ) -> None:
        self.clients = clients
        self.primary_account_id = primary_account_id
        self.download_dir = Path(download_dir)
        self.notifier = notifier
        self.data_dir = Path(data_dir) if data_dir is not None else None
        self.timezone_name = timezone_name
        self._semaphore = asyncio.Semaphore(max_concurrent)
        self._transfers: dict[int, TelegramMediaTransfer] = defaultdict(TelegramMediaTransfer)
        self._retry = MediaRetry(notifier)
        self._active_keys: set[tuple[int, int]] = set()
        self._active_tasks: dict[tuple[int, int], dict] = {}
        self._pending_confirmations: dict[str, dict] = {}
        self._bg_tasks: set[asyncio.Task] = set()
        self._last_progress_flush: float = 0.0

    def _now_ts(self) -> str:
        try:
            tz = ZoneInfo(self.timezone_name)
        except Exception:
            tz = ZoneInfo("Asia/Shanghai")
        return datetime.now(tz).strftime("%Y-%m-%d %H:%M:%S")

    def _flush_active_downloads(self, *, force: bool = False) -> None:
        if self.data_dir is None:
            return
        now = time.monotonic()
        if not force and (now - self._last_progress_flush) < 1.0:
            return
        self._last_progress_flush = now
        snapshot = [dict(item) for item in self._active_tasks.values()]
        with suppress(Exception):
            update_active_downloads(self.data_dir, snapshot)

    def _pending_file(self) -> Path | None:
        return (self.data_dir / "media-pending.json") if self.data_dir is not None else None

    def _save_pending_disk(self) -> None:
        path = self._pending_file()
        if path is None:
            return
        cutoff = time.time() - 86400
        serializable = {}
        for tok, item in self._pending_confirmations.items():
            if float(item.get("created_wall", 0)) < cutoff:
                continue
            serializable[tok] = {
                "chat_id": item["chat_id"],
                "msg_id": item["msg_id"],
                "source_label": item["source_label"],
                "trigger_name": item["trigger_name"],
                "base_filename": item["base_filename"],
                "created_wall": item["created_wall"],
            }
        with suppress(Exception):
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(f".{path.name}.{uuid4().hex[:6]}.tmp")
            tmp.write_text(
                json.dumps(serializable, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )
            os.chmod(tmp, 0o600)
            os.replace(tmp, path)

    def _pop_pending_from_disk(self, token: str) -> dict | None:
        path = self._pending_file()
        if path is None or not path.is_file():
            return None
        with suppress(Exception):
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and token in raw and isinstance(raw[token], dict):
                entry = raw.pop(token)
                tmp = path.with_name(f".{path.name}.{uuid4().hex[:6]}.tmp")
                tmp.write_text(
                    json.dumps(raw, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
                )
                os.chmod(tmp, 0o600)
                os.replace(tmp, path)
                return entry
        return None

    def _gdrive_index(self) -> dict[str, int]:
        if self.data_dir is None:
            return {}
        idx_path = self.data_dir / "gdrive-index.json"
        if not idx_path.is_file():
            return {}
        with suppress(Exception):
            raw = json.loads(idx_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                return {str(k): int(v or 0) for k, v in raw.items()}
        return {}

    def _existing_location(self, filename: str) -> tuple[str, int] | None:
        inbox_target = self.download_dir / filename
        if inbox_target.is_file() and inbox_target.stat().st_size > 0:
            return "本地暂存目录", inbox_target.stat().st_size
        archive_target = self.download_dir / "_to_gdrive" / filename
        if archive_target.is_file() and archive_target.stat().st_size > 0:
            return "待归档目录", archive_target.stat().st_size
        gdrive_map = self._gdrive_index()
        if filename in gdrive_map:
            return "Google Drive (TG-Emby)", gdrive_map[filename]
        for item in self._active_tasks.values():
            if item.get("filename") == filename:
                return "当前正在下载队列中", int(item.get("total_bytes") or 0)
        return None

    def _next_available_filename(self, base_filename: str) -> str:
        p = Path(base_filename)
        stem = p.stem
        suffix = p.suffix
        idx = 1
        while True:
            candidate = f"{stem}_{idx}{suffix}"
            if self._existing_location(candidate) is None:
                return candidate
            idx += 1

    def _record(self, level: str, message: str, *, counter: str | None = None) -> None:
        if self.data_dir is None:
            return
        with suppress(Exception):
            append_media_log(
                self.data_dir,
                level,
                message,
                timezone_name=self.timezone_name,
                counter=counter,
            )

    @property
    def active_count(self) -> int:
        """Number of currently active video downloads."""
        return len(self._active_keys)

    def _ordered_clients(self) -> list[tuple[str, object]]:
        ordered: list[tuple[str, object]] = []
        if self.primary_account_id in self.clients:
            ordered.append((self.primary_account_id, self.clients[self.primary_account_id]))
        for account_id, client in self.clients.items():
            if account_id != self.primary_account_id:
                ordered.append((account_id, client))
        return ordered

    def _ensure_download_dir(self) -> None:
        self.download_dir.mkdir(parents=True, exist_ok=True)
        with suppress(OSError):
            os.chmod(self.download_dir, 0o2775)

    async def stop_download(self, token: str) -> str:
        return await self._retry.stop(token)

    async def download_message(
        self,
        client,
        message,
        *,
        source_label: str = "",
        start_trigger: str = "",
        log_trigger: str = "",
        force_new_name: bool = False,
    ) -> DownloadResult:
        """Download a single video message atomically into ``download_dir``."""
        if not is_video_message(message):
            return DownloadResult(status="not_video", detail="消息不含可下载的视频")

        chat_id = int(getattr(message, "chat_id", 0) or 0)
        msg_id = int(getattr(message, "id", 0) or 0)
        key = (chat_id, msg_id)
        if not force_new_name and key in self._active_keys:
            return DownloadResult(status="skipped", detail="该视频正在下载中，已跳过重复任务")

        run_key = (chat_id, msg_id, uuid4().hex[:6]) if force_new_name else key
        self._active_keys.add(run_key)
        try:
            base_filename = build_video_filename(message, source_label)
            trigger_name = start_trigger or log_trigger or (source_label or f"chat{abs(chat_id)}")
            expected_bytes = _message_size(message)
            existing = self._existing_location(base_filename)
            if existing is not None and not force_new_name:
                where, exist_size = existing
                suggested_name = self._next_available_filename(base_filename)
                token = uuid4().hex[:10]
                now_wall = time.time()
                self._pending_confirmations[token] = {
                    "client": client,
                    "message": message,
                    "chat_id": chat_id,
                    "msg_id": msg_id,
                    "source_label": source_label,
                    "trigger_name": trigger_name,
                    "base_filename": base_filename,
                    "created_wall": now_wall,
                }
                if len(self._pending_confirmations) > 100:
                    oldest = sorted(
                        self._pending_confirmations.items(),
                        key=lambda kv: float(kv[1].get("created_wall", 0)),
                    )[: len(self._pending_confirmations) - 100]
                    for old_tok, _ in oldest:
                        self._pending_confirmations.pop(old_tok, None)
                self._save_pending_disk()
                self._record(
                    "INFO",
                    f"检测到同名文件 [{trigger_name}]：{base_filename} 已存在于{where}，"
                    f"等待确认（继续将存为 {suggested_name}）",
                )
                size_note = f"，{_format_size(exist_size)}" if exist_size > 0 else ""
                exist_info = f"（{where}{size_note}）"
                btn_label = (
                    f"✅ 继续下载（存为 {suggested_name}）"
                    if len(suggested_name) <= 22
                    else "✅ 继续下载（编号保存）"
                )
                keyboard = {
                    "inline_keyboard": [
                        [
                            {"text": btn_label, "callback_data": f"media_dup:go:{token}"},
                            {"text": "❌ 取消下载", "callback_data": f"media_dup:cancel:{token}"},
                        ]
                    ]
                }
                prompt_lines = [
                    "⚠️ <b>检测到同名文件已存在</b>",
                    f"📌 <b>来源方式：</b>{escape(trigger_name)}",
                    f"📄 <b>原文件名：</b><code>{escape(base_filename)}</code>{escape(exist_info)}",
                ]
                if expected_bytes > 0:
                    prompt_lines.append(f"📦 <b>新文件大小：</b>{_format_size(expected_bytes)}")
                prompt_lines.append(
                    f"➡️ <b>继续将保存为：</b><code>{escape(suggested_name)}</code>"
                )
                self.notifier.enqueue(
                    "\n".join(prompt_lines),
                    parse_mode="HTML",
                    reply_markup=keyboard,
                )
                return DownloadResult(
                    status="pending_confirm",
                    path=self.download_dir / base_filename,
                    detail=f"同名文件已存在，已发送确认提示（{suggested_name}）",
                )

            filename = (
                self._next_available_filename(base_filename)
                if (force_new_name and existing is not None)
                else base_filename
            )
            target = self.download_dir / filename
            size_hint = f" ({_format_size(expected_bytes)})" if expected_bytes > 0 else ""
            queued = self._semaphore.locked()
            self._active_tasks[run_key] = {
                "key": f"{chat_id}:{msg_id}",
                "filename": filename,
                "trigger": trigger_name,
                "status": "queued" if queued else "downloading",
                "downloaded_bytes": 0,
                "total_bytes": expected_bytes,
                "speed_bps": 0.0,
                "avg_speed_bps": 0.0,
                "started_at": self._now_ts(),
                "updated_at": self._now_ts(),
            }
            self._flush_active_downloads(force=True)
            self._record(
                "INFO",
                f"{'已加入队列' if queued else '开始下载'} [{trigger_name}] "
                f"-> {filename}{size_hint}",
            )
            if start_trigger:
                lines = [
                    "⏳ <b>已加入下载队列（排队中）</b>" if queued else "⏳ <b>正在下载视频</b>",
                    f"📌 <b>来源方式：</b>{escape(start_trigger)}",
                    f"📄 <b>预计文件名：</b><code>{escape(filename)}</code>",
                ]
                if expected_bytes > 0:
                    lines.append(f"📦 <b>大小：</b>{_format_size(expected_bytes)}")
                self.notifier.enqueue("\n".join(lines), parse_mode="HTML")
            ext = target.suffix or ".mp4"
            part_name = f".part-{abs(chat_id)}-{msg_id}-{uuid4().hex[:6]}{ext}"
            tmp_path = self.download_dir / part_name
            dl_start = 0.0
            task_entry = self._active_tasks[run_key]

            def on_wait(reason: str, seconds: int) -> None:
                task_entry["speed_bps"] = 0.0
                task_entry["updated_at"] = self._now_ts()
                self._flush_active_downloads(force=True)
                self._record(
                    "WARNING", f"{reason}，等待 {seconds} 秒后自动续传 {filename}",
                )

            async def attempt(waiting) -> DownloadResult:
                nonlocal filename, target, queued, dl_start
                async with self._semaphore:
                    self._ensure_download_dir()
                    if target.is_file() and target.stat().st_size > 0:
                        if force_new_name:
                            filename = self._next_available_filename(base_filename)
                            target = self.download_dir / filename
                            self._active_tasks[run_key]["filename"] = filename
                        else:
                            return DownloadResult(
                                status="skipped",
                                path=target,
                                size_bytes=target.stat().st_size,
                                detail="目标文件已存在",
                            )
                    if queued:
                        self._record("INFO", f"开始下载 [{trigger_name}] -> {filename}{size_hint}")
                        queued = False
                    if not dl_start:
                        dl_start = time.monotonic()
                        task_entry["started_at"] = self._now_ts()
                    sample_t = time.monotonic()
                    sample_b = task_entry["downloaded_bytes"]
                    task_entry["status"] = "downloading"
                    task_entry["updated_at"] = self._now_ts()
                    self._flush_active_downloads(force=True)

                    def on_progress(received: int, total: int) -> None:
                        nonlocal sample_t, sample_b
                        now = time.monotonic()
                        rec = max(0, int(received or 0))
                        tot = max(0, int(total or expected_bytes or 0))
                        avg_bps = rec / max(now - dl_start, 0.1)
                        dt = now - sample_t
                        if dt >= 0.8:
                            inst_bps = max(0.0, (rec - sample_b) / dt)
                            prev_bps = float(task_entry.get("speed_bps") or 0.0)
                            task_entry["speed_bps"] = (
                                round(0.6 * inst_bps + 0.4 * prev_bps, 1)
                                if prev_bps > 0
                                else round(inst_bps, 1)
                            )
                            sample_t = now
                            sample_b = rec
                        elif not task_entry.get("speed_bps"):
                            task_entry["speed_bps"] = round(avg_bps, 1)
                        task_entry["downloaded_bytes"] = rec
                        task_entry["total_bytes"] = tot
                        task_entry["avg_speed_bps"] = round(avg_bps, 1)
                        task_entry["updated_at"] = self._now_ts()
                        self._flush_active_downloads(force=False)

                    document = getattr(message, "document", None)
                    if isinstance(document, Document) and document.size > 0:
                        saved = await self._transfers[id(client)].download(
                            client, message, tmp_path, progress=on_progress,
                            on_wait=lambda seconds: waiting("Telegram 限流", seconds),
                        )
                    elif _supports_progress_callback(client.download_media):
                        saved = await client.download_media(
                            message, file=str(tmp_path), progress_callback=on_progress
                        )
                    else:
                        saved = await client.download_media(message, file=str(tmp_path))
                    if not saved or not await asyncio.to_thread(os.path.isfile, saved):
                        raise OSError("Telegram 未返回有效的视频文件")
                    saved_path = Path(saved)
                    size = await asyncio.to_thread(os.path.getsize, saved_path)
                    if target.is_file() and target.stat().st_size > 0:
                        if not force_new_name:
                            return DownloadResult(
                                status="skipped",
                                path=target,
                                size_bytes=target.stat().st_size,
                                detail="目标文件已存在",
                            )
                        filename = self._next_available_filename(base_filename)
                        target = self.download_dir / filename
                    with suppress(OSError):
                        os.chmod(saved_path, 0o664)
                    os.replace(saved_path, target)
                    elapsed = max(0.0, time.monotonic() - dl_start)
                    return DownloadResult(
                        status="downloaded",
                        path=target,
                        size_bytes=size,
                        duration_sec=elapsed,
                    )

            return await self._retry.run(tmp_path, filename, attempt, on_wait=on_wait)
        except DownloadStopped:
            self._record("INFO", f"已停止下载 {filename}")
            return DownloadResult(status="stopped")
        except (RPCError, OSError, ValueError) as exc:
            log.exception("Video download failed for %s/%s", chat_id, msg_id)
            return DownloadResult(status="error", detail=f"下载失败：{type(exc).__name__}")
        finally:
            self._active_keys.discard(run_key)
            self._active_tasks.pop(run_key, None)
            self._flush_active_downloads(force=True)

    def _notify_result(self, result: DownloadResult, *, trigger: str) -> None:
        if result.status == "downloaded" and result.path is not None:
            speed_note = ""
            speed_html = ""
            if result.duration_sec > 0.05:
                avg_bps = result.size_bytes / result.duration_sec
                dur_str = _format_duration(result.duration_sec)
                spd_str = _format_speed(avg_bps)
                speed_note = f", 用时 {dur_str}, 均速 {spd_str}"
                speed_html = f"\n⏱ <b>耗时：</b>{escape(dur_str)}（均速 {escape(spd_str)}）"
            self._record(
                "INFO",
                f"下载完成 [{trigger}] -> {result.path.name} "
                f"({_format_size(result.size_bytes)}{speed_note})",
                counter="downloaded",
            )
            self.notifier.enqueue(
                "🎬 <b>视频已下载到暂存库</b>\n"
                f"📌 <b>来源方式：</b>{escape(trigger)}\n"
                f"📄 <b>文件名：</b><code>{escape(result.path.name)}</code>\n"
                f"📦 <b>大小：</b>{_format_size(result.size_bytes)}"
                f"{speed_html}\n"
                f"📁 <b>目录：</b><code>{escape(str(result.path.parent))}</code>",
                parse_mode="HTML",
            )
        elif result.status == "skipped":
            self._record(
                "INFO",
                f"跳过下载 [{trigger}]：{result.detail}"
                + (f" ({result.path.name})" if result.path is not None else ""),
                counter="skipped",
            )
            self.notifier.enqueue(
                f"⏭️ <b>已跳过视频下载</b>（{escape(result.detail)}）"
                + (
                    f"\n📄 <code>{escape(result.path.name)}</code>"
                    if result.path is not None
                    else ""
                ),
                parse_mode="HTML",
            )
        elif result.status == "pending_confirm":
            return
        elif result.status == "error":
            self._record(
                "ERROR",
                f"下载失败 [{trigger}]：{result.detail}",
                counter="error",
            )
            self.notifier.enqueue(
                f"⚠️ <b>视频下载失败</b>（{escape(trigger)}）\n{escape(result.detail)}",
                parse_mode="HTML",
            )

    async def handle_confirmation(self, token: str, *, proceed: bool) -> tuple[bool, str, str]:
        """Handle user confirmation callback for duplicate filenames."""
        entry = self._pending_confirmations.pop(token, None)
        if entry is not None:
            self._save_pending_disk()
        else:
            entry = self._pop_pending_from_disk(token)
        if entry is None:
            return False, "⚠️ 该确认提示已处理或已失效。", "该确认已处理或已失效"

        base_filename = str(entry.get("base_filename") or "video.mp4")
        trigger_name = str(entry.get("trigger_name") or "确认下载")
        source_label = str(entry.get("source_label") or "")

        if not proceed:
            self._record("INFO", f"用户取消重复文件下载 [{trigger_name}] -> {base_filename}")
            return (
                True,
                f"❌ <b>已取消下载重复文件</b>\n📄 <code>{escape(base_filename)}</code>",
                "已取消下载",
            )

        client = entry.get("client")
        message = entry.get("message")
        if client is None or message is None:
            chat_id = int(entry["chat_id"])
            msg_id = int(entry["msg_id"])
            resolved = None
            for _, cand_client in self._ordered_clients():
                with suppress(Exception):
                    entity = await cand_client.get_entity(chat_id)
                    msg = await cand_client.get_messages(entity, ids=msg_id)
                    if msg is not None and is_video_message(msg):
                        client = cand_client
                        message = msg
                        resolved = True
                        break
            if not resolved:
                return (
                    False,
                    f"⚠️ 无法重新拉取原消息，请重新转发：<code>{escape(base_filename)}</code>",
                    "原消息拉取失败",
                )

        final_name = (
            self._next_available_filename(base_filename)
            if self._existing_location(base_filename) is not None
            else base_filename
        )

        async def _run_confirmed() -> None:
            result = await self.download_message(
                client,
                message,
                source_label=source_label,
                start_trigger=f"{trigger_name}（确认覆盖编号）",
                force_new_name=True,
            )
            self._notify_result(result, trigger=trigger_name)

        task = asyncio.create_task(_run_confirmed())
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)
        return (
            True,
            f"✅ <b>已确认继续下载</b>\n📄 <b>将保存为：</b><code>{escape(final_name)}</code>",
            f"开始下载：{final_name}",
        )

    async def handle_watch_message(self, event) -> None:
        """Handle a newly received/forwarded message in a watched media chat."""
        message = getattr(event, "message", None)
        if not is_video_message(message):
            return
        chat = getattr(event, "chat", None)
        source_label = get_display_name(chat) if chat else str(getattr(event, "chat_id", ""))
        client = getattr(event, "client", None) or self.clients[self.primary_account_id]
        trigger_label = f"频道/群组转发 · {source_label or event.chat_id}"
        result = await self.download_message(
            client,
            message,
            source_label=source_label,
            start_trigger=trigger_label,
        )
        self._notify_result(result, trigger=trigger_label)

    async def _resolve_link_messages(
        self, peer: int | str, msg_id: int
    ) -> tuple[object, list, str]:
        last_error = ""
        for account_id, client in self._ordered_clients():
            try:
                entity = await client.get_entity(peer)
                target = await client.get_messages(entity, ids=msg_id)
                if target is None:
                    last_error = "未找到对应消息或无权访问"
                    continue
                source_label = get_display_name(entity) or str(peer)
                grouped_id = getattr(target, "grouped_id", None)
                if grouped_id:
                    nearby_ids = list(range(max(1, msg_id - 9), msg_id + 10))
                    nearby = await client.get_messages(entity, ids=nearby_ids)
                    album = [
                        item
                        for item in (nearby or [])
                        if item is not None
                        and getattr(item, "grouped_id", None) == grouped_id
                        and is_video_message(item)
                    ]
                    if album:
                        album.sort(key=lambda item: item.id)
                        return client, album, source_label
                return client, [target], source_label
            except (RPCError, ValueError) as exc:
                log.debug("Account %s failed resolving %s/%s: %s", account_id, peer, msg_id, exc)
                last_error = f"无法访问目标消息（{type(exc).__name__}）"
        raise ValueError(last_error or "当前账号均无法访问该消息链接")

    async def _download_target(self, peer: int | str, msg_id: int, label: str) -> None:
        try:
            client, messages, source_label = await self._resolve_link_messages(peer, msg_id)
        except ValueError as exc:
            self._record("ERROR", f"拉取目标消息失败 [{label}]：{exc}", counter="error")
            self.notifier.enqueue(
                f"⚠️ <b>拉取消息失败</b>\n🔗 <code>{escape(label)}</code>\n{escape(str(exc))}",
                parse_mode="HTML",
            )
            return

        videos = [item for item in messages if is_video_message(item)]
        if not videos:
            self.notifier.enqueue(
                f"ℹ️ <b>该消息不包含可下载的视频</b>\n🔗 <code>{escape(label)}</code>",
                parse_mode="HTML",
            )
            return

        for item in videos:
            trig = f"链接/转存 · {source_label}"
            result = await self.download_message(
                client, item, source_label=source_label, log_trigger=trig
            )
            self._notify_result(result, trigger=trig)

    async def handle_targets(self, targets: list[tuple[int | str, int]]) -> None:
        """Resolve and download videos from ``(peer, message_id)`` targets."""
        for peer, msg_id in targets:
            await self._download_target(peer, msg_id, f"{peer}/{msg_id}")

    async def handle_links(self, links: list[str]) -> None:
        """Resolve and download videos from one or more Telegram message links."""
        for link in links:
            parsed = parse_telegram_link(link)
            if parsed is None:
                self.notifier.enqueue(
                    f"⚠️ <b>无法识别的消息链接</b>\n<code>{escape(link)}</code>",
                    parse_mode="HTML",
                )
                continue
            peer, msg_id = parsed
            await self._download_target(peer, msg_id, link)
