"""Keep a failed media job retryable and expose a per-job stop button."""

from __future__ import annotations

import asyncio
import logging
from contextlib import suppress
from dataclasses import dataclass
from html import escape
from pathlib import Path
from uuid import uuid4

from telethon.errors import FloodError, RPCError

log = logging.getLogger(__name__)
RETRY_DELAY = 5
MAX_RETRY_DELAY = 300
STOP_PREFIX = "media_stop:"


class DownloadStopped(Exception):
    pass


@dataclass
class _Job:
    task: asyncio.Task
    part: Path
    stopping: bool = False


def _remove_part(part: Path) -> None:
    part.unlink(missing_ok=True)


class MediaRetry:
    def __init__(self, notifier) -> None:
        self._notifier = notifier
        self._jobs: dict[str, _Job] = {}

    async def run(self, part: Path, filename: str, attempt, *, on_wait=None):
        token = uuid4().hex
        notified = False

        def waiting(reason: str, seconds: int) -> None:
            nonlocal notified
            if on_wait is not None:
                on_wait(reason, seconds)
            if self._notifier is not None and not notified:
                queued = self._notifier.enqueue(
                    f"⚠️ <b>视频下载暂时中断</b>\n<code>{escape(filename)}</code>\n"
                    f"{escape(reason)}，{seconds} 秒后自动继续。",
                    parse_mode="HTML",
                    reply_markup={"inline_keyboard": [[{
                        "text": "停止下载并清理", "callback_data": f"{STOP_PREFIX}{token}",
                    }]]},
                )
                notified = queued is not False

        async def download():
            delay = RETRY_DELAY
            try:
                while True:
                    try:
                        return await attempt(waiting)
                    except (RPCError, OSError, ValueError) as exc:
                        server_wait = (
                            getattr(exc, "seconds", 0) if isinstance(exc, FloodError) else 0
                        )
                        seconds = max(delay, server_wait)
                        log.warning(
                            "Media attempt failed (%s); retrying in %ss",
                            type(exc).__name__,
                            seconds,
                        )
                        waiting(type(exc).__name__, seconds)
                    await asyncio.sleep(seconds)
                    delay = min(delay * 2, MAX_RETRY_DELAY)
            finally:
                try:
                    _remove_part(part)
                except OSError:
                    log.exception("Failed to clean a media temporary file")

        task = asyncio.create_task(download())
        job = self._jobs[token] = _Job(task, part)
        try:
            return await task
        except asyncio.CancelledError:
            if job.stopping and not asyncio.current_task().cancelling():
                raise DownloadStopped from None
            raise
        finally:
            self._jobs.pop(token, None)

    async def stop(self, token: str) -> str:
        job = self._jobs.get(token)
        if job is None or (job.task.done() and not job.stopping):
            return "该下载已结束或按钮已失效。"
        if not job.stopping:
            job.stopping = True
            job.task.cancel()
        await asyncio.shield(asyncio.gather(job.task, return_exceptions=True))
        try:
            _remove_part(job.part)
        except OSError:
            return "已停止下载，临时文件清理失败。"
        return "已停止下载并清理临时文件。"


async def handle_stop_callback(call, callback: dict, stop) -> None:
    status = await stop(callback["data"].removeprefix(STOP_PREFIX)) if stop else "下载器未就绪。"
    if callback_id := callback.get("id"):
        with suppress(RuntimeError):
            await call("answerCallbackQuery", {"callback_query_id": callback_id, "text": status})
    message = callback.get("message") or {}
    chat_id = (message.get("chat") or {}).get("id")
    if chat_id is not None and (message_id := message.get("message_id")) is not None:
        # Keep the filename and failure context visible after removing the button.
        text = f"{message.get('text', '').rstrip()}\n\n{status}".lstrip()
        with suppress(RuntimeError):
            await call("editMessageText", {
                "chat_id": chat_id,
                "message_id": message_id,
                "text": text,
                "reply_markup": {"inline_keyboard": []},
            })
