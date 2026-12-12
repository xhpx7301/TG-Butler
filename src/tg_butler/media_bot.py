"""Dedicated Telegram bot for managing media link downloads and forwarded channel saves."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from contextlib import suppress
from pathlib import Path

import httpx
import yaml

from tg_butler.config import Settings, load_settings
from tg_butler.media_download import MediaDownloader, extract_telegram_links
from tg_butler.media_log import append_media_log
from tg_butler.media_retry import STOP_PREFIX, handle_stop_callback
from tg_butler.menu import save_settings

log = logging.getLogger(__name__)

MEDIA_MAIN_KEYBOARD = {
    "inline_keyboard": [
        [
            {"text": "📊 下载状态", "callback_data": "media:status"},
            {"text": "⚙️ 下载设置", "callback_data": "media:config"},
        ],
        [{"text": "❓ 使用帮助", "callback_data": "media:help"}],
    ]
}
MEDIA_CONFIG_KEYBOARD = {
    "inline_keyboard": [
        [
            {"text": "🔄 开关自动下载", "callback_data": "media:toggle_enabled"},
            {"text": "🔗 开关链接下载", "callback_data": "media:toggle_link"},
        ],
        [{"text": "⬅️ 返回主菜单", "callback_data": "media:main"}],
    ]
}
MEDIA_BACK_KEYBOARD = {
    "inline_keyboard": [[{"text": "⬅️ 返回主菜单", "callback_data": "media:main"}]]
}


def _extract_links_from_message(message: dict) -> list[str]:
    texts = [str(message.get("text") or ""), str(message.get("caption") or "")]
    for key in ("entities", "caption_entities"):
        for entity in message.get(key) or ():
            if isinstance(entity, dict) and entity.get("url"):
                texts.append(str(entity["url"]))
    return extract_telegram_links("\n".join(texts))


def _extract_forward_target(message: dict) -> tuple[int, int] | None:
    origin = message.get("forward_origin")
    if isinstance(origin, dict) and origin.get("type") == "channel":
        chat = origin.get("chat") or {}
        chat_id = chat.get("id")
        msg_id = origin.get("message_id")
        if chat_id is not None and msg_id is not None:
            return int(chat_id), int(msg_id)
    chat = message.get("forward_from_chat")
    msg_id = message.get("forward_from_message_id")
    if isinstance(chat, dict) and chat.get("id") is not None and msg_id is not None:
        return int(chat["id"]), int(msg_id)
    return None


class MediaBot:
    """Long-poll the dedicated media download bot for admin link/forward commands."""

    def __init__(
        self,
        token: str,
        admin_chat_id: int,
        config: Path,
        downloader: MediaDownloader | None,
        *,
        on_changed: Callable[[], Awaitable[None]] | None = None,
        data_dir: Path | None = None,
        timezone_name: str = "Asia/Shanghai",
    ) -> None:
        self.base_url = f"https://api.telegram.org/bot{token}"
        self.admin_chat_id = int(admin_chat_id)
        self.config = config.resolve()
        self.downloader = downloader
        self.on_changed = on_changed
        self.data_dir = Path(data_dir) if data_dir is not None else None
        self.timezone_name = timezone_name
        self.http = httpx.AsyncClient(timeout=35)
        self.offset = 0
        self._bg_tasks: set[asyncio.Task] = set()
        self._stopped = False

    async def _call(self, method: str, payload: dict) -> dict:
        try:
            response = await self.http.post(f"{self.base_url}/{method}", json=payload)
            data = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise RuntimeError("媒体机器人网络请求失败") from exc
        if response.status_code != 200 or data.get("ok") is not True:
            raise RuntimeError(f"媒体机器人请求失败（HTTP {response.status_code}）")
        return data.get("result")

    async def send(self, text: str, *, keyboard: dict | None = None) -> None:
        payload: dict = {"chat_id": self.admin_chat_id, "text": text}
        if keyboard is not None:
            payload["reply_markup"] = keyboard
        await self._call("sendMessage", payload)

    @staticmethod
    def _is_admin(update: dict, admin_chat_id: int) -> bool:
        callback = update.get("callback_query") or {}
        message = callback.get("message") or update.get("message") or {}
        chat = message.get("chat") or {}
        user = callback.get("from") or message.get("from") or {}
        return int(chat.get("id", 0)) == admin_chat_id and int(user.get("id", 0)) == admin_chat_id

    def _read(self) -> dict:
        data = yaml.safe_load(self.config.read_text(encoding="utf-8")) or {}
        Settings.model_validate(data)
        return data

    async def _save(self, data: dict) -> None:
        save_settings(self.config, data)
        await self.send("✅ 已保存下载配置，服务正在重启生效。", keyboard=MEDIA_MAIN_KEYBOARD)
        if self.on_changed:
            await self.on_changed()

    def _spawn(self, coro) -> None:
        task = asyncio.create_task(coro)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    async def _status(self) -> None:
        settings = load_settings(self.config)
        media = settings.media_download
        active = self.downloader.active_count if self.downloader is not None else 0
        watch_text = (
            "、".join(str(item) for item in media.watch_chat_ids)
            if media.watch_chat_ids
            else "未设置"
        )
        await self.send(
            "🎬 媒体下载机器人状态\n"
            f"自动下载：{'已开启' if media.enabled else '已关闭'}\n"
            f"链接触发：{'已开启' if media.bot_link_enabled else '已关闭'}\n"
            f"保存目录：{media.download_dir}\n"
            f"下载账号：{media.account_id}\n"
            f"并发情况：{active} / {media.max_concurrent}\n"
            f"转发监听频道：{watch_text}",
            keyboard=MEDIA_MAIN_KEYBOARD,
        )

    async def _config_view(self) -> None:
        settings = load_settings(self.config)
        media = settings.media_download
        await self.send(
            "⚙️ 下载设置\n"
            f"自动下载：{'开' if media.enabled else '关'}\n"
            f"链接下载：{'开' if media.bot_link_enabled else '关'}\n"
            f"保存目录：{media.download_dir}\n\n"
            "快捷命令：\n"
            "/media on | off（开关下载）\n"
            "/watch add -100123456（添加转发监听频道）\n"
            "/watch del -100123456（移除转发监听频道）",
            keyboard=MEDIA_CONFIG_KEYBOARD,
        )

    async def _help(self) -> None:
        await self.send(
            "❓ 媒体下载机器人使用说明\n\n"
            "1. 直接发送一条或多条 Telegram 消息链接（如 https://t.me/c/123456/78），"
            "或发送 /dl <链接>（可下载禁止转发频道的视频与相册）。\n"
            "2. 也可直接把频道视频消息转发给本机器人，系统会通过你的账号拉取完整原视频。\n"
            "3. 管理命令：/status、/media on|off、/watch add|del <频道ID>。",
            keyboard=MEDIA_MAIN_KEYBOARD,
        )

    async def _toggle_field(self, field: str) -> None:
        data = self._read()
        media = data.setdefault("media_download", {})
        current = bool(media.get(field, field == "bot_link_enabled"))
        media[field] = not current
        await self._save(data)

    async def _handle_watch_command(self, text: str) -> None:
        parts = text.split()
        if len(parts) != 3 or parts[1] not in {"add", "del"}:
            raise ValueError("格式：/watch add -100123456 或 /watch del -100123456")
        chat_id = int(parts[2])
        data = self._read()
        media = data.setdefault("media_download", {})
        watch_ids = [int(x) for x in media.get("watch_chat_ids", [])]
        if parts[1] == "add":
            if chat_id not in watch_ids:
                watch_ids.append(chat_id)
        else:
            watch_ids = [x for x in watch_ids if x != chat_id]
        media["watch_chat_ids"] = watch_ids
        await self._save(data)

    async def _ensure_downloader_ready(self) -> bool:
        settings = load_settings(self.config)
        if not settings.media_download.enabled or not settings.media_download.bot_link_enabled:
            await self.send(
                "⚠️ 视频下载或链接触发当前已关闭，请先开启。",
                keyboard=MEDIA_CONFIG_KEYBOARD,
            )
            return False
        if self.downloader is None:
            await self.send(
                "⚠️ 下载器未就绪，请检查配置后重启服务。",
                keyboard=MEDIA_MAIN_KEYBOARD,
            )
            return False
        return True

    async def _queue_links(self, links: list[str]) -> None:
        if not await self._ensure_downloader_ready():
            return
        await self.send(f"⏳ 已加入下载队列（{len(links)} 条链接），完成后将通知你。")
        self._spawn(self.downloader.handle_links(links))

    async def _queue_forward(self, target: tuple[int, int]) -> None:
        if not await self._ensure_downloader_ready():
            return
        await self.send("⏳ 已识别转发来源频道，正在后台拉取原视频。")
        self._spawn(self.downloader.handle_targets([target]))

    async def handle_message(self, message: dict) -> None:
        text = str(message.get("text") or "").strip()
        if text in {"/start", "/menu"}:
            await self.send(
                "🎬 欢迎使用 TG-Butler 媒体下载机器人\n"
                "直接发送 t.me 视频消息链接，或把频道帖子转发给我即可下载到暂存库。",
                keyboard=MEDIA_MAIN_KEYBOARD,
            )
            return
        if text == "/status":
            await self._status()
            return
        if text == "/help":
            await self._help()
            return
        if text.startswith("/media "):
            mode = text.removeprefix("/media ").strip().lower()
            if mode not in {"on", "off"}:
                raise ValueError("格式：/media on 或 /media off")
            data = self._read()
            data.setdefault("media_download", {})["enabled"] = mode == "on"
            await self._save(data)
            return
        if text.startswith("/watch "):
            await self._handle_watch_command(text)
            return

        links = _extract_links_from_message(message)
        if links:
            await self._queue_links(links)
            return
        if text == "/dl" or text.startswith("/dl "):
            await self.send(
                "请附上有效链接，例如：/dl https://t.me/c/123456/78",
                keyboard=MEDIA_BACK_KEYBOARD,
            )
            return

        forward_target = _extract_forward_target(message)
        if forward_target is not None:
            await self._queue_forward(forward_target)
            return

        if message.get("forward_origin") or message.get("forward_date"):
            await self.send(
                "⚠️ 仅支持频道转发来源或 t.me 消息链接；若是群组或受限来源，"
                "请复制消息链接发送给我。",
                keyboard=MEDIA_MAIN_KEYBOARD,
            )
            return

        await self.send(
            "请直接发送 t.me 视频消息链接、转发频道消息，或发送 /menu 打开管理菜单。",
            keyboard=MEDIA_MAIN_KEYBOARD,
        )

    async def handle_callback(self, callback: dict) -> None:
        callback_id = str(callback.get("id", ""))
        data = str(callback.get("data", ""))
        if data.startswith(STOP_PREFIX):
            if self._is_admin({"callback_query": callback}, self.admin_chat_id):
                stop = self.downloader.stop_download if self.downloader is not None else None
                await handle_stop_callback(self._call, callback, stop)
            return
        if data.startswith("media_dup:"):
            parts = data.split(":", 2)
            if len(parts) != 3 or parts[1] not in {"go", "cancel"}:
                if callback_id:
                    await self._call("answerCallbackQuery", {"callback_query_id": callback_id})
                raise ValueError("按钮参数无效")
            _, action, token = parts
            if self.downloader is None:
                if callback_id:
                    await self._call(
                        "answerCallbackQuery",
                        {"callback_query_id": callback_id, "text": "下载器未就绪"},
                    )
                return
            _ok, html_msg, toast_msg = await self.downloader.handle_confirmation(
                token, proceed=(action == "go")
            )
            if callback_id:
                await self._call(
                    "answerCallbackQuery",
                    {"callback_query_id": callback_id, "text": toast_msg[:180]},
                )
            msg = callback.get("message") or {}
            chat_id = (msg.get("chat") or {}).get("id")
            msg_id = msg.get("message_id")
            if chat_id is not None and msg_id is not None:
                try:
                    await self._call(
                        "editMessageText",
                        {
                            "chat_id": int(chat_id),
                            "message_id": int(msg_id),
                            "text": html_msg,
                            "parse_mode": "HTML",
                            "reply_markup": {"inline_keyboard": []},
                        },
                    )
                except RuntimeError:
                    await self._call(
                        "sendMessage",
                        {
                            "chat_id": self.admin_chat_id,
                            "text": html_msg,
                            "parse_mode": "HTML",
                        },
                    )
            return
        if callback_id:
            await self._call("answerCallbackQuery", {"callback_query_id": callback_id})
        if data == "media:main":
            await self.handle_message({"text": "/menu"})
        elif data == "media:status":
            await self._status()
        elif data == "media:config":
            await self._config_view()
        elif data == "media:help":
            await self._help()
        elif data == "media:toggle_enabled":
            await self._toggle_field("enabled")
        elif data == "media:toggle_link":
            await self._toggle_field("bot_link_enabled")
        else:
            raise ValueError("按钮已失效，请重新发送 /menu")

    async def run(self) -> None:
        try:
            await self._call("deleteWebhook", {})
            await self._call(
                "setMyCommands",
                {
                    "commands": [
                        {"command": "menu", "description": "打开媒体下载机器人菜单"},
                        {"command": "status", "description": "查看下载状态与并发"},
                        {"command": "dl", "description": "下载 t.me 消息链接视频"},
                        {"command": "help", "description": "查看使用帮助"},
                    ]
                },
            )
            if self.data_dir is not None:
                with suppress(Exception):
                    append_media_log(
                        self.data_dir,
                        "INFO",
                        "专属媒体机器人已上线，开始监听链接与转发",
                        timezone_name=self.timezone_name,
                    )
            while not self._stopped:
                updates = await self._call(
                    "getUpdates",
                    {
                        "offset": self.offset,
                        "timeout": 25,
                        "allowed_updates": ["message", "callback_query"],
                    },
                )
                for update in updates or []:
                    self.offset = int(update["update_id"]) + 1
                    if not self._is_admin(update, self.admin_chat_id):
                        continue
                    try:
                        if update.get("callback_query"):
                            await self.handle_callback(update["callback_query"])
                        elif update.get("message"):
                            await self.handle_message(update["message"])
                    except (ValueError, TypeError) as exc:
                        await self.send(f"⚠️ {exc}", keyboard=MEDIA_MAIN_KEYBOARD)
                    except Exception as exc:
                        log.error("MediaBot action failed (%s)", type(exc).__name__)
                        await self.send(
                            "⚠️ 操作失败，请检查日志后重试。",
                            keyboard=MEDIA_MAIN_KEYBOARD,
                        )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if self.data_dir is not None:
                with suppress(Exception):
                    append_media_log(
                        self.data_dir,
                        "ERROR",
                        f"专属媒体机器人异常退出：{type(exc).__name__}",
                        timezone_name=self.timezone_name,
                        counter="error",
                    )
            log.error("MediaBot stopped (%s)", type(exc).__name__)

    async def close(self) -> None:
        self._stopped = True
        for task in list(self._bg_tasks):
            task.cancel()
        for task in list(self._bg_tasks):
            with suppress(asyncio.CancelledError):
                await task
        await self.http.aclose()


__all__ = ["MediaBot"]
