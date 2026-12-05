from __future__ import annotations

import asyncio
from collections import Counter
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telethon import TelegramClient, errors, types
from telethon.sessions import MemorySession

from tg_butler.bot_menu import TelegramMenu
from tg_butler.media_bot import MediaBot
from tg_butler.media_download import MediaDownloader
from tg_butler.media_transfer import PART_SIZE, TelegramMediaTransfer


def _client() -> TelegramClient:
    session = MemorySession()
    session.set_dc(2, "127.0.0.1", 443)
    return TelegramClient(session, 123, "hash", flood_sleep_threshold=0)


def _document(content: bytes, reference: bytes = b"original") -> types.Document:
    return types.Document(
        id=7,
        access_hash=8,
        file_reference=reference,
        date=None,
        mime_type="video/mp4",
        size=len(content),
        dc_id=2,
        attributes=[types.DocumentAttributeFilename("video.mp4")],
    )


@pytest.mark.parametrize("error_message", ["FLOOD_WAIT_1", "FLOOD_PREMIUM_WAIT_1"])
async def test_media_resumes_the_limited_part_and_places_complete_file(tmp_path, error_message):
    content = b"".join(bytes([part]) * PART_SIZE for part in range(5)) + b"final part"
    client = _client()
    message = SimpleNamespace(id=4, chat_id=-1005, document=_document(content))
    calls = Counter()
    peak = active = peak_after_wait = 0
    wait_started = None

    async def call(sender, request):
        nonlocal active, peak, peak_after_wait, wait_started
        offset = request.offset
        calls[offset] += 1
        assert request.limit == PART_SIZE
        if offset == 2 * PART_SIZE and calls[offset] == 1:
            await asyncio.sleep(0)
            wait_started = asyncio.get_running_loop().time()
            reply = types.RpcError(error_code=420, error_message=error_message)
            raise errors.rpc_message_to_error(reply, request)
        began_after_wait = wait_started is not None
        if began_after_wait:
            assert asyncio.get_running_loop().time() - wait_started >= 0.99

        active += 1
        peak = max(peak, active)
        if began_after_wait:
            peak_after_wait = max(peak_after_wait, active)
        try:
            # The second part can arrive before the first and must still be written after it.
            await asyncio.sleep(0.01 if offset == 0 else 0.001)
            return types.upload.File(types.storage.FileMp4(), 0, content[offset:offset + PART_SIZE])
        finally:
            active -= 1

    client._call = call
    downloader = MediaDownloader({"default": client}, "default", tmp_path, None)
    result = await downloader.download_message(client, message)

    assert result.status == "downloaded"
    assert result.path.read_bytes() == content
    assert list(tmp_path.iterdir()) == [result.path]
    expected_calls = dict.fromkeys(range(0, len(content), PART_SIZE), 1)
    expected_calls[2 * PART_SIZE] = 2
    assert calls == expected_calls
    assert peak == 2
    assert peak_after_wait == 1


async def test_media_refreshes_an_expired_reference_after_completed_parts(tmp_path):
    content = b"a" * (PART_SIZE * 2) + b"remaining"
    original = _document(content)
    updated = _document(content, b"refreshed")
    client = _client()
    message = SimpleNamespace(
        id=3, chat_id=-1005, document=original, get_input_chat=AsyncMock(return_value="chat")
    )
    client.get_messages = AsyncMock(return_value=SimpleNamespace(document=updated))
    calls = Counter()

    async def call(sender, request):
        calls[request.offset] += 1
        if request.offset == PART_SIZE * 2 and request.location.file_reference == b"original":
            raise errors.FileReferenceExpiredError(request)
        return types.upload.File(
            types.storage.FileMp4(), 0, content[request.offset:request.offset + request.limit]
        )

    client._call = call
    path = tmp_path / "media.part"
    assert await TelegramMediaTransfer().download(client, message, path) == path
    assert path.read_bytes() == content
    assert calls == {0: 1, PART_SIZE: 1, PART_SIZE * 2: 2}
    client.get_messages.assert_awaited_once_with("chat", ids=3)


async def test_media_never_publishes_a_truncated_file(tmp_path):
    client = _client()
    message = SimpleNamespace(id=4, chat_id=-1005, document=_document(b"expected more"))
    client._call = AsyncMock(return_value=types.upload.File(types.storage.FileMp4(), 0, b"short"))
    notice = asyncio.Queue()
    notifier = SimpleNamespace(enqueue=lambda text, **kw: notice.put_nowait(kw["reply_markup"]))
    downloader = MediaDownloader({"default": client}, "default", tmp_path, notifier)
    existing = tmp_path / "keep.mp4"
    existing.write_bytes(b"existing file")
    job = asyncio.create_task(downloader.download_message(client, message))
    markup = await asyncio.wait_for(notice.get(), 2)
    data = markup["inline_keyboard"][0][0]["callback_data"]
    assert sorted(path.name for path in tmp_path.iterdir()) == [
        next(tmp_path.glob(".part-*")).name, "keep.mp4"
    ]
    assert await downloader.stop_download(data.split(":", 1)[1]) == "已停止下载并清理临时文件。"
    assert (await job).status == "stopped"
    assert list(tmp_path.iterdir()) == [existing]
    assert existing.read_bytes() == b"existing file"


async def test_media_retries_a_network_failure_from_the_saved_part(tmp_path, monkeypatch):
    monkeypatch.setattr("tg_butler.media_retry.RETRY_DELAY", 0)
    content = b"a" * (2 * PART_SIZE) + b"end"
    client = _client()
    message = SimpleNamespace(id=4, chat_id=-1005, document=_document(content))
    calls = Counter()
    notices = []
    notifier = SimpleNamespace(enqueue=lambda text, **kw: notices.append((text, kw)))

    async def call(sender, request):
        offset = request.offset
        calls[offset] += 1
        if offset == 2 * PART_SIZE and calls[offset] == 1:
            raise ConnectionResetError("simulated interruption")
        return types.upload.File(types.storage.FileMp4(), 0, content[offset:offset + PART_SIZE])

    client._call = call
    downloader = MediaDownloader({"default": client}, "default", tmp_path, notifier)
    result = await downloader.download_message(client, message)

    assert result.path.read_bytes() == content
    assert calls == {0: 1, PART_SIZE: 1, 2 * PART_SIZE: 2}
    assert len(notices) == 1
    button = notices[0][1]["reply_markup"]["inline_keyboard"][0][0]
    assert "已结束" in await downloader.stop_download(button["callback_data"].split(":", 1)[1])
    assert result.path.is_file()


@pytest.mark.parametrize("dedicated", [False, True])
async def test_media_stop_button_checks_admin_and_updates_notice(tmp_path, dedicated):
    stop = AsyncMock(return_value="已停止下载并清理临时文件。")
    if dedicated:
        bot = MediaBot("token", 42, tmp_path, SimpleNamespace(stop_download=stop))
    else:
        bot = TelegramMenu("token", 42, tmp_path, on_media_stop=stop)
    bot._call = AsyncMock()
    callback = {
        "id": "any",
        "data": "media_stop:test-token",
        "from": {"id": 99},
        "message": {"chat": {"id": 42}, "message_id": 8, "text": "视频下载暂时中断"},
    }
    await bot.handle_callback(callback)
    stop.assert_not_called()
    callback["from"]["id"] = 42
    await bot.handle_callback(callback)
    stop.assert_awaited_once_with("test-token")
    assert [call.args[0] for call in bot._call.await_args_list] == [
        "answerCallbackQuery", "editMessageText",
    ]
    assert bot._call.await_args.args[1]["reply_markup"] == {"inline_keyboard": []}
    await bot.close()
