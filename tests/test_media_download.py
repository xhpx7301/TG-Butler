from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from tg_butler.bot_menu import TelegramMenu
from tg_butler.config import load_settings
from tg_butler.media_download import (
    MediaDownloader,
    build_video_filename,
    extract_telegram_links,
    is_video_message,
    parse_telegram_link,
)
from tg_butler.menu import save_settings


def _video_msg(
    msg_id: int = 10,
    chat_id: int = -100123456,
    *,
    video: bool = True,
    gif: bool = False,
    mime_type: str = "video/mp4",
    filename: str | None = None,
    raw_text: str = "",
    grouped_id: int | None = None,
    animated_attr: bool = False,
):
    attrs = []
    if filename:
        attrs.append(SimpleNamespace(file_name=filename))
    if animated_attr:
        Animated = type("DocumentAttributeAnimated", (), {})
        attrs.append(Animated())
    doc = SimpleNamespace(mime_type=mime_type, attributes=attrs)
    return SimpleNamespace(
        id=msg_id,
        chat_id=chat_id,
        date=datetime(2026, 12, 4, 12, 0, tzinfo=UTC),
        video=SimpleNamespace() if video else None,
        gif=SimpleNamespace() if gif else None,
        document=doc,
        file=SimpleNamespace(name=filename) if filename else None,
        raw_text=raw_text,
        message=raw_text,
        grouped_id=grouped_id,
    )


def test_extract_and_parse_telegram_links():
    text = (
        "看看这俩 https://t.me/c/1987654321/42?single，还有 "
        "t.me/some_channel/99/123) 和重复 https://t.me/c/1987654321/42。"
    )
    links = extract_telegram_links(text)
    assert links == [
        "https://t.me/c/1987654321/42?single",
        "t.me/some_channel/99/123",
        "https://t.me/c/1987654321/42",
    ]
    assert parse_telegram_link(links[0]) == (-1001987654321, 42)
    assert parse_telegram_link(links[1]) == ("some_channel", 123)
    assert parse_telegram_link("https://t.me/c/555/7/88") == (-100555, 88)
    assert parse_telegram_link("https://t.me/+abcdefg") is None
    assert parse_telegram_link("https://t.me/joinchat/abcdefg") is None
    assert parse_telegram_link("https://example.com/c/123/45") is None


def test_is_video_message_and_filename():
    assert is_video_message(_video_msg(video=True)) is True
    assert is_video_message(_video_msg(video=False, mime_type="video/x-matroska")) is True
    assert is_video_message(_video_msg(video=True, gif=True)) is False
    assert (
        is_video_message(_video_msg(video=False, mime_type="video/mp4", animated_attr=True))
        is False
    )
    assert is_video_message(_video_msg(video=False, mime_type="image/jpeg")) is False

    msg = _video_msg(
        msg_id=88,
        filename="昔涟 2.mp4",
        raw_text="东京Vlog: 夜晚街头/测试?\n第二行忽略",
    )
    assert build_video_filename(msg, "TYO-Emby-Drive") == "昔涟 2.mp4"

    mkv_msg = _video_msg(
        msg_id=90,
        video=False,
        mime_type="video/x-matroska",
        filename="Movie.2026.mkv",
    )
    assert build_video_filename(mkv_msg, "mychan") == "Movie.2026.mkv"

    untitled_msg = _video_msg(msg_id=91, filename=None)
    assert build_video_filename(untitled_msg, "TYO-Emby-Drive") == "video_91.mp4"


def test_media_download_config_validation_and_paths(tmp_path: Path):
    cfg = tmp_path / "config.yaml"
    save_settings(
        cfg,
        {
            "data_dir": "data",
            "media_download": {
                "enabled": True,
                "account_id": "default",
                "download_dir": "inbox",
                "watch_chat_ids": [-1001, -1001, -1002],
            },
        },
    )
    loaded = load_settings(cfg)
    assert loaded.media_download.download_dir == tmp_path / "inbox"
    assert loaded.media_download.watch_chat_ids == [-1001, -1002]

    with pytest.raises(ValueError, match="account"):
        save_settings(
            cfg,
            {
                "data_dir": "data",
                "media_download": {"enabled": True, "account_id": "missing"},
            },
        )


@pytest.mark.asyncio
async def test_downloader_writes_atomically_and_resolves_album_and_fallback(tmp_path: Path):
    target_dir = tmp_path / "TG-Inbox"
    notifier = SimpleNamespace(enqueue=lambda *args, **kwargs: None)
    enqueued: list[str] = []
    notifier.enqueue = lambda text, **kwargs: enqueued.append(text)

    async def fake_download(message, file=None, **_kwargs):
        with open(file, "wb") as handle:  # noqa: ASYNC230
            handle.write(f"video-{message.id}".encode())
        return file

    primary = SimpleNamespace(
        get_entity=AsyncMock(side_effect=ValueError("no access")),
        get_messages=AsyncMock(),
        download_media=AsyncMock(side_effect=fake_download),
    )
    album_msg1 = _video_msg(msg_id=50, chat_id=-100999, grouped_id=777, raw_text="Part 1")
    album_msg2 = _video_msg(msg_id=51, chat_id=-100999, grouped_id=777, raw_text="Part 2")
    secondary = SimpleNamespace(
        get_entity=AsyncMock(return_value=SimpleNamespace(title="PrivChan", id=-100999)),
        get_messages=AsyncMock(side_effect=[album_msg1, [album_msg1, album_msg2]]),
        download_media=AsyncMock(side_effect=fake_download),
    )

    downloader = MediaDownloader(
        {"default": primary, "alt": secondary},
        "default",
        target_dir,
        notifier,
        max_concurrent=2,
    )
    await downloader.handle_links(["https://t.me/c/999/50"])

    files = sorted(p.name for p in target_dir.iterdir())
    assert files == ["video_50.mp4", "video_51.mp4"]
    assert len(enqueued) == 2

    # Second run detects duplicates and prompts user for confirmation
    enqueued.clear()
    secondary.get_messages = AsyncMock(side_effect=[album_msg1, [album_msg1, album_msg2]])
    await downloader.handle_links(["https://t.me/c/999/50"])
    assert len(enqueued) == 2
    assert all("检测到同名文件已存在" in text for text in enqueued)


@pytest.mark.asyncio
async def test_bot_menu_handles_dl_command_and_bare_links(tmp_path: Path):
    cfg = tmp_path / "config.yaml"
    save_settings(cfg, {"data_dir": "data"})
    received: list[list[str]] = []

    async def on_media_link(links: list[str]) -> None:
        received.append(links)

    menu = TelegramMenu("token", 123, cfg, on_media_link=on_media_link)
    menu.send = AsyncMock()

    await menu.handle_text("/dl https://t.me/c/12345/67")
    await menu.handle_text("https://t.me/mychan/88")
    for task in list(menu._bg_tasks):
        await task

    assert received == [["https://t.me/c/12345/67"], ["https://t.me/mychan/88"]]
    assert menu.send.await_count == 2
    await menu.close()


def test_media_credentials_optional_and_clearable(tmp_path: Path):
    from tg_butler.config import Credentials
    from tg_butler.menu import save_credentials

    creds = Credentials(
        api_id=123,
        api_hash="hash",
        monitor_bot_token="m-tok",
        monitor_notify_chat_id=111,
        report_bot_token="r-tok",
        report_notify_chat_id=111,
    )
    assert creds.media_notification() is None

    creds_with_media = Credentials(
        api_id=123,
        api_hash="hash",
        monitor_bot_token="m-tok",
        monitor_notify_chat_id=111,
        report_bot_token="r-tok",
        report_notify_chat_id=111,
        media_bot_token="media-tok",
        media_notify_chat_id=222,
    )
    media = creds_with_media.media_notification()
    assert media is not None
    assert media.bot_token.get_secret_value() == "media-tok"
    assert media.notify_chat_id == 222

    env_path = tmp_path / ".env"
    save_credentials(
        env_path,
        {"TG_MEDIA_BOT_TOKEN": "media-tok", "TG_MEDIA_NOTIFY_CHAT_ID": "222"},
        "media",
    )
    assert "TG_MEDIA_BOT_TOKEN='media-tok'" in env_path.read_text(encoding="utf-8")
    save_credentials(
        env_path,
        {"TG_MEDIA_BOT_TOKEN": "", "TG_MEDIA_NOTIFY_CHAT_ID": ""},
        "media",
    )
    assert "TG_MEDIA_BOT_TOKEN=''" in env_path.read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_media_bot_handles_links_forwards_and_watch_commands(tmp_path: Path):
    from tg_butler.media_bot import MediaBot

    cfg = tmp_path / "config.yaml"
    save_settings(
        cfg,
        {
            "data_dir": "data",
            "media_download": {"enabled": True, "download_dir": "inbox", "bot_link_enabled": True},
        },
    )
    downloader = SimpleNamespace(
        active_count=0,
        handle_links=AsyncMock(),
        handle_targets=AsyncMock(),
    )
    on_changed = AsyncMock()
    bot = MediaBot("token", 999, cfg, downloader, on_changed=on_changed)
    bot.send = AsyncMock()

    assert MediaBot._is_admin({"message": {"chat": {"id": 999}, "from": {"id": 999}}}, 999)
    assert not MediaBot._is_admin({"message": {"chat": {"id": 999}, "from": {"id": 111}}}, 999)

    await bot.handle_message({"text": "看看这个 https://t.me/c/123456/77"})
    await bot.handle_message(
        {
            "forward_origin": {
                "type": "channel",
                "chat": {"id": -100555666},
                "message_id": 88,
            }
        }
    )
    for task in list(bot._bg_tasks):
        await task

    downloader.handle_links.assert_awaited_once_with(["https://t.me/c/123456/77"])
    downloader.handle_targets.assert_awaited_once_with([(-100555666, 88)])

    await bot.handle_message({"text": "/watch add -100777888"})
    assert load_settings(cfg).media_download.watch_chat_ids == [-100777888]
    assert on_changed.await_count == 1
    await bot.close()
