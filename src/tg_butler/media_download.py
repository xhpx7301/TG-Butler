"""Download videos from watched Telegram chats or message links into a staging directory."""

from __future__ import annotations

import asyncio
import logging
import os
import re
from collections import defaultdict
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime
from html import escape
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

from telethon.errors import FloodWaitError, RPCError
from telethon.tl.types import Document, DocumentAttributeAnimated, DocumentAttributeFilename
from telethon.utils import get_display_name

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
    """Build a deterministic, readable filename for Emby and FileBrowser."""
    msg_date = getattr(message, "date", None)
    if isinstance(msg_date, datetime):
        date_tag = msg_date.astimezone().strftime("%Y%m%d")
    else:
        date_tag = datetime.now().astimezone().strftime("%Y%m%d")
    chat_id = getattr(message, "chat_id", None) or 0
    msg_id = getattr(message, "id", None) or 0
    source_tag = _sanitize_component(source_label, max_len=24) or f"chat{abs(int(chat_id))}"

    orig = _original_filename(message)
    stem = _sanitize_component(Path(orig).stem, max_len=40) if orig else ""
    if stem.lower() in GENERIC_STEMS:
        stem = ""

    caption_raw = getattr(message, "raw_text", None) or getattr(message, "message", None) or ""
    first_line = ""
    for line in str(caption_raw).splitlines():
        candidate = URL_STRIP_RE.sub("", line).strip()
        if candidate:
            first_line = _sanitize_component(candidate, max_len=40)
            if first_line:
                break

    label = stem or first_line
    ext = video_extension(message)
    parts = [date_tag, source_tag, str(msg_id)]
    if label:
        parts.append(label)
    return "_".join(parts) + ext


def _format_size(num_bytes: int) -> str:
    if num_bytes >= 1024**3:
        return f"{num_bytes / (1024**3):.2f} GB"
    if num_bytes >= 1024**2:
        return f"{num_bytes / (1024**2):.1f} MB"
    if num_bytes >= 1024:
        return f"{num_bytes / 1024:.1f} KB"
    return f"{num_bytes} B"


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
    ) -> None:
        self.clients = clients
        self.primary_account_id = primary_account_id
        self.download_dir = Path(download_dir)
        self.notifier = notifier
        self._semaphore = asyncio.Semaphore(max_concurrent)
        self._transfers: dict[int, TelegramMediaTransfer] = defaultdict(TelegramMediaTransfer)
        self._active_keys: set[tuple[int, int]] = set()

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

    async def download_message(
        self, client, message, *, source_label: str = ""
    ) -> DownloadResult:
        """Download a single video message atomically into ``download_dir``."""
        if not is_video_message(message):
            return DownloadResult(status="not_video", detail="消息不含可下载的视频")

        chat_id = int(getattr(message, "chat_id", 0) or 0)
        msg_id = int(getattr(message, "id", 0) or 0)
        key = (chat_id, msg_id)
        if key in self._active_keys:
            return DownloadResult(status="skipped", detail="该视频正在下载中，已跳过重复任务")

        self._active_keys.add(key)
        tmp_path: Path | None = None
        try:
            async with self._semaphore:
                self._ensure_download_dir()
                filename = build_video_filename(message, source_label)
                target = self.download_dir / filename
                if target.is_file() and target.stat().st_size > 0:
                    return DownloadResult(
                        status="skipped",
                        path=target,
                        size_bytes=target.stat().st_size,
                        detail="目标文件已存在",
                    )
                ext = target.suffix or ".mp4"
                part_name = f".part-{abs(chat_id)}-{msg_id}-{uuid4().hex[:6]}{ext}"
                tmp_path = self.download_dir / part_name
                document = getattr(message, "document", None)
                if isinstance(document, Document) and document.size > 0:
                    saved = await self._transfers[id(client)].download(client, message, tmp_path)
                else:
                    saved = await client.download_media(message, file=str(tmp_path))
                if not saved or not await asyncio.to_thread(os.path.isfile, saved):
                    return DownloadResult(status="error", detail="Telegram 未返回有效的视频文件")
                saved_path = Path(saved)
                with suppress(OSError):
                    os.chmod(saved_path, 0o664)
                os.replace(saved_path, target)
                size = target.stat().st_size
                return DownloadResult(status="downloaded", path=target, size_bytes=size)
        except FloodWaitError as exc:
            log.warning(
                "Telegram FloodWait while downloading %s/%s: %ss",
                chat_id,
                msg_id,
                exc.seconds,
            )
            return DownloadResult(
                status="error", detail=f"触发 Telegram 限流，请 {exc.seconds} 秒后重试"
            )
        except (RPCError, OSError, ValueError) as exc:
            log.exception("Video download failed for %s/%s", chat_id, msg_id)
            return DownloadResult(status="error", detail=f"下载失败：{type(exc).__name__}")
        finally:
            self._active_keys.discard(key)
            if tmp_path is not None:
                with suppress(OSError):
                    tmp_path.unlink(missing_ok=True)

    def _notify_result(self, result: DownloadResult, *, trigger: str) -> None:
        if result.status == "downloaded" and result.path is not None:
            self.notifier.enqueue(
                "🎬 <b>视频已下载到暂存库</b>\n"
                f"📌 <b>来源方式：</b>{escape(trigger)}\n"
                f"📄 <b>文件名：</b><code>{escape(result.path.name)}</code>\n"
                f"📦 <b>大小：</b>{_format_size(result.size_bytes)}\n"
                f"📁 <b>目录：</b><code>{escape(str(result.path.parent))}</code>",
                parse_mode="HTML",
            )
        elif result.status == "skipped":
            self.notifier.enqueue(
                f"⏭️ <b>已跳过视频下载</b>（{escape(result.detail)}）"
                + (
                    f"\n📄 <code>{escape(result.path.name)}</code>"
                    if result.path is not None
                    else ""
                ),
                parse_mode="HTML",
            )
        elif result.status == "error":
            self.notifier.enqueue(
                f"⚠️ <b>视频下载失败</b>（{escape(trigger)}）\n{escape(result.detail)}",
                parse_mode="HTML",
            )

    async def handle_watch_message(self, event) -> None:
        """Handle a newly received/forwarded message in a watched media chat."""
        message = getattr(event, "message", None)
        if not is_video_message(message):
            return
        chat = getattr(event, "chat", None)
        source_label = get_display_name(chat) if chat else str(getattr(event, "chat_id", ""))
        client = getattr(event, "client", None) or self.clients[self.primary_account_id]
        result = await self.download_message(client, message, source_label=source_label)
        self._notify_result(result, trigger=f"频道/群组转发 · {source_label or event.chat_id}")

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
            result = await self.download_message(client, item, source_label=source_label)
            self._notify_result(result, trigger=f"链接/转存 · {source_label}")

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
