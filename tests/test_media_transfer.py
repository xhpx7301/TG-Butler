from __future__ import annotations

import asyncio
from collections import Counter
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telethon import TelegramClient, errors, types
from telethon.sessions import MemorySession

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
    downloader = MediaDownloader({"default": client}, "default", tmp_path, None)

    result = await downloader.download_message(client, message)

    assert result.status == "error"
    assert list(tmp_path.iterdir()) == []
