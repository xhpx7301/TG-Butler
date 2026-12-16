import json

from tg_butler.media_log import append_media_log, write_media_runtime
from tg_butler.menu import save_settings
from tg_butler.runtime_log import append_runtime_event, read_runtime_events, register_module_label
from tg_butler.web import create_app


def _authenticate(client):
    info = client.get("/api/session").get_json()
    response = client.post(
        "/api/login",
        json={"username": "admin", "password": "correct-password-123"},
        headers={"X-CSRF-Token": info["csrf"]},
    )
    assert response.status_code == 200
    return {"X-CSRF-Token": response.get_json()["csrf"]}


def test_runtime_event_log_append_filter_and_media_mirror(tmp_path):
    data_dir = tmp_path / "data"
    append_runtime_event(data_dir, "core", "INFO", "服务已启动")
    append_runtime_event(data_dir, "nodeseek", "WARNING", "触发 Cloudflare 校验")
    append_runtime_event(data_dir, "checkin", "ERROR", "签到超时失败")
    append_media_log(data_dir, "INFO", "视频下载完成：demo.mp4", counter="downloaded")

    all_events = read_runtime_events(data_dir, limit=20)
    assert len(all_events) == 4
    # Newest first
    assert all_events[0]["module"] == "media"
    assert all_events[0]["module_name"] == "媒体下载"
    assert "demo.mp4" in all_events[0]["message"]

    only_errors = read_runtime_events(data_dir, level="ERROR")
    assert len(only_errors) == 1
    assert only_errors[0]["module"] == "checkin"

    warn_and_err = read_runtime_events(data_dir, level="WARNING")
    assert {ev["module"] for ev in warn_and_err} == {"nodeseek", "checkin"}

    nodeseek_only = read_runtime_events(data_dir, module="nodeseek")
    assert len(nodeseek_only) == 1
    assert nodeseek_only[0]["level_zh"] == "警告"


def test_runtime_logs_api_covers_all_modules_and_auto_discovers_future_modules(tmp_path):
    config = tmp_path / "config.yaml"
    save_settings(
        config,
        {
            "groups": [
                {
                    "id": -100123456,
                    "name": "测试监控群",
                    "enabled": True,
                    "daily_summary": True,
                }
            ],
            "checkins": [
                {
                    "name": "每日群签到",
                    "chat_id": -100123456,
                    "command": "/checkin",
                    "at": "09:00",
                    "enabled": True,
                }
            ],
            "summary": {"enabled": True, "at": "08:30"},
            "media_download": {
                "enabled": True,
                "download_dir": str(tmp_path / "downloads"),
                "watch_chat_ids": [-100999],
            },
            "data_dir": "data",
        },
    )
    (tmp_path / ".env").write_text(
        "TG_API_ID=123\nTG_API_HASH=private-hash\n"
        "TG_BOT_TOKEN=private-token\nTG_NOTIFY_CHAT_ID=456\n",
        encoding="utf-8",
    )
    data_dir = tmp_path / "data"
    write_media_runtime(
        data_dir,
        {
            "started_at": "2026-12-16 11:51:05",
            "enabled": True,
            "account_id": "default",
            "account_name": "默认账号",
            "download_dir": "/Aurora/TG-Emby",
            "max_concurrent": 2,
            "watch_chat_ids": [-100999],
            "watch_matched": [{"id": -100999, "name": "转发频道"}],
            "watch_missing": [],
            "active_downloads": [
                {
                    "filename": "movie.mp4",
                    "status": "downloading",
                    "downloaded_bytes": 50 * 1024 * 1024,
                    "total_bytes": 100 * 1024 * 1024,
                    "speed_bps": 5 * 1024 * 1024,
                    "trigger": "媒体机器人",
                }
            ],
        },
    )
    append_media_log(data_dir, "INFO", "开始下载 movie.mp4")

    # Simulate a future feature module emitting runtime logs without modifying frontend
    register_module_label("rss_watch", "RSS 订阅监控")
    append_runtime_event(data_dir, "rss_watch", "WARNING", "订阅源连接缓慢，已自动重试")

    fake_host_status = {
        "tg_butler_service": "active",
        "tg_butler_web_service": "active",
        "emby_drive_service": "active",
        "emby_drive_mounted": True,
        "drive_mounts": [
            {
                "id": "tg-emby",
                "name": "TG-Emby",
                "unit": "emby-google-drive.service",
                "mount_path": "/srv/emby-drive/TG-Emby",
                "library_name": "TG-Emby",
                "service": "active",
                "mounted": True,
            }
        ],
        "drive_sync_active": [],
        "emby_container": {"status": "running", "health": "healthy"},
        "flaresolverr_container": {"status": "running", "health": "none"},
        "inbox": {
            "dir": "/Aurora/TG-Emby",
            "exists": True,
            "file_count": 15,
            "total_bytes": 1024 * 1024 * 100,
            "archived_count": 15,
            "archived_bytes": 1024 * 1024 * 100,
            "files": [],
        },
        "logs": {
            "tg_butler_journal": "[2026-12-16 11:51:05] TG-Butler 已就绪",
            "tg_butler_web_journal": "[2026-12-16 11:50:00] TG-Butler 网页后台已启动",
            "emby_drive_journal": "[2026-12-16 11:00:00] rclone VFS 缓存状态：正常",
            "emby_container_logs": "[2026-12-16 11:00:00] [信息] Emby 全部核心模块已启动完成",
            "flaresolverr_logs": "[2026-12-16 11:00:00] FlareSolverr ready",
            "archive_log": "[2026-12-16 11:20:00] Google Drive 归档搬运完成。",
        },
    }

    def fake_control(action: str, _stdin=None) -> str:
        if action == "status":
            return "active"
        if action == "media-status":
            return json.dumps(fake_host_status, ensure_ascii=False)
        return ""

    app = create_app(config, control=fake_control)
    app.config["TESTING"] = True
    app.extensions["admin_store"].set("admin", "correct-password-123")
    client = app.test_client()

    html = client.get("/").get_data(as_text=True)
    assert 'data-page="logs"' in html
    assert 'data-section="logs"' in html
    assert client.get("/api/runtime/logs").status_code == 401

    _authenticate(client)
    resp = client.get("/api/runtime/logs")
    assert resp.status_code == 200
    payload = resp.get_json()

    module_ids = [m["id"] for m in payload["modules"]]
    assert module_ids[:8] == [
        "core",
        "checkin",
        "nodeseek",
        "summary",
        "media",
        "emby",
        "gdrive",
        "backup",
    ]
    # Auto-discovered future module!
    assert "rss_watch" in module_ids
    rss_mod = next(m for m in payload["modules"] if m["id"] == "rss_watch")
    assert rss_mod["name"] == "RSS 订阅监控"
    assert rss_mod["status"] == "warn"

    # Media, Emby, and Google Drive are cleanly separated into dedicated modules
    media_mod = next(m for m in payload["modules"] if m["id"] == "media")
    assert [v["id"] for v in media_mod["extra_views"]] == ["media_log", "tg_emby_files"]
    emby_mod = next(m for m in payload["modules"] if m["id"] == "emby")
    assert [v["id"] for v in emby_mod["extra_views"]] == ["emby_logs"]
    gdrive_mod = next(m for m in payload["modules"] if m["id"] == "gdrive")
    assert [v["id"] for v in gdrive_mod["extra_views"]] == ["gdrive_sync", "gdrive_mount"]
    assert payload["poll_recommended"] is True
    assert any(
        t["kind"] == "download" and t["progress_pct"] == 50.0
        for t in payload["active_tasks"]
    )

    # Core & NodeSeek expose systemd / FlareSolverr extra logs
    core_mod = next(m for m in payload["modules"] if m["id"] == "core")
    assert {v["id"] for v in core_mod["extra_views"]} == {
        "tg_butler_journal",
        "tg_butler_web_journal",
    }
    ns_mod = next(m for m in payload["modules"] if m["id"] == "nodeseek")
    assert [v["id"] for v in ns_mod["extra_views"]] == ["flaresolverr_logs"]

    # Backward-compatible /api/media/logs still works
    legacy = client.get("/api/media/logs")
    assert legacy.status_code == 200
    assert "movie.mp4" in legacy.get_json()["media_log"]
