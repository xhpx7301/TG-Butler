"""Transfer Telegram video parts with a shared per-account flood cooldown."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from contextlib import suppress
from pathlib import Path
from typing import TypeVar

from telethon import errors

log = logging.getLogger(__name__)
PART_SIZE = 512 * 1024
STALE_REFERENCES = (
    errors.FileReferenceExpiredError,
    errors.FileReferenceInvalidError,
    errors.FilerefUpgradeNeededError,
)
T = TypeVar("T")


class TelegramMediaTransfer:
    def __init__(self) -> None:
        self._slots = asyncio.Condition()
        self._in_flight = 0
        self._downloads = 0
        self._parallelism = 2
        self._retry_at = 0.0

    async def _request(
        self,
        operation: Callable[[], Awaitable[T]],
        on_wait: Callable[[errors.FloodError, int], None],
    ) -> T:
        loop = asyncio.get_running_loop()
        while True:
            async with self._slots:
                await self._slots.wait_for(lambda: self._in_flight < self._parallelism)
                delay = self._retry_at - loop.time()
                if delay <= 0:
                    self._in_flight += 1
            if delay > 0:
                await asyncio.sleep(delay)
                continue

            try:
                return await operation()
            except errors.FloodError as exc:
                seconds = getattr(exc, "seconds", None)
                if seconds is None:
                    # Older Telethon versions leave Premium waits in the raw RPC message.
                    prefix, _, delay_text = exc.message.rpartition("_")
                    if prefix != "FLOOD_PREMIUM_WAIT" or not delay_text.isdecimal():
                        raise
                    seconds = int(delay_text)
                self._retry_at = max(self._retry_at, loop.time() + max(1, seconds))
                self._parallelism = 1
                on_wait(exc, seconds)
            finally:
                async with self._slots:
                    self._in_flight -= 1
                    self._slots.notify_all()

    @staticmethod
    async def _read_part(client, document, offset: int) -> bytes:
        stream = client.iter_download(document, offset=offset, request_size=PART_SIZE, limit=1)
        try:
            return await anext(stream, b"")
        finally:
            # A failed DC handshake can leave Telethon's lazy iterator without a sender.
            with suppress(AttributeError):
                await stream.close()

    async def _read_parts(
        self, client, document, offsets: range, on_wait: Callable[[errors.FloodError, int], None]
    ) -> list[bytes]:
        async def read(offset: int) -> bytes:
            return await self._request(lambda: self._read_part(client, document, offset), on_wait)

        if len(offsets) == 1:
            return [await read(offsets[0])]

        tasks = [asyncio.create_task(read(offset)) for offset in offsets]
        try:
            return await asyncio.gather(*tasks)
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def download(
        self,
        client,
        message,
        path: Path,
        *,
        progress: Callable[[int, int], None] | None = None,
        on_wait: Callable[[int], None] | None = None,
    ) -> Path:
        document = message.document
        total = document.size
        offset = 0
        refreshed = False

        def report_wait(exc: errors.FloodError, seconds: int) -> None:
            log.warning(
                "Telegram %s for media %s/%s at %s/%s bytes; resuming after %ss",
                type(exc).__name__,
                message.chat_id,
                message.id,
                offset,
                total,
                seconds,
            )
            if on_wait is not None:
                on_wait(seconds)

        async def refresh_message():
            chat = await message.get_input_chat()
            return await client.get_messages(chat, ids=message.id)

        if self._downloads == 0 and asyncio.get_running_loop().time() >= self._retry_at:
            self._parallelism = 2
        self._downloads += 1
        try:
            with path.open("ab+") as output:
                saved = output.tell()
                offset = saved if saved == total else min(saved, total) // PART_SIZE * PART_SIZE
                if saved != offset:
                    output.truncate(offset)
                while offset < total:
                    end = min(total, offset + self._parallelism * PART_SIZE)
                    offsets = range(offset, end, PART_SIZE)
                    try:
                        parts = await self._read_parts(client, document, offsets, report_wait)
                    except STALE_REFERENCES:
                        if refreshed:
                            raise
                        latest = await self._request(refresh_message, report_wait)
                        updated = getattr(latest, "document", None)
                        if updated is None or updated.id != document.id or updated.size != total:
                            raise
                        document = updated
                        refreshed = True
                        continue

                    for part in parts:
                        if len(part) != min(PART_SIZE, total - offset):
                            raise OSError(f"Incomplete Telegram file part at byte {offset}")
                        output.write(part)
                        offset += len(part)
                        if progress is not None:
                            progress(offset, total)
                    refreshed = False
        finally:
            self._downloads -= 1
        return path
