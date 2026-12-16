from datetime import datetime
from unittest.mock import Mock

import httpx
import pytest
from filelock import Timeout

from tg_butler.nodeseek import (
    SITE_ZONE,
    AccountSettings,
    NodeSeekAccounts,
    NodeSeekRequestSettings,
    submit_attendance,
)


def test_daily_schedule_keeps_accounts_independent_and_persists_last_attempt(tmp_path, monkeypatch):
    clock = Mock()
    clock.now.return_value = datetime(2026, 12, 16, 8, 30, tzinfo=SITE_ZONE)
    monkeypatch.setattr("tg_butler.nodeseek.datetime", clock)
    request = Mock(
        side_effect=[
            httpx.Response(200, json={"success": True, "gain": 5, "current": 42}),
            httpx.Response(500, json={"success": False, "message": "今天已完成签到，请勿重复操作"}),
            httpx.Response(200, json={"success": True, "gain": 5}),
        ]
    )
    monkeypatch.setattr("tg_butler.nodeseek.httpx.post", request)
    accounts = NodeSeekAccounts(tmp_path)
    accounts.save(AccountSettings(name="主账号", cookie="session=test-first"))
    accounts.save(
        AccountSettings(
            name="备用账号", at="09:00", mode="random", cookie="token=test-second"
        )
    )

    accounts.run_due()
    first, second = accounts.list()
    assert first["last"]["status"] == "success"
    assert "5 个鸡腿" in first["last"]["message"]
    assert second["last"] is None
    assert not any("cookie" in account for account in (first, second))

    restarted = NodeSeekAccounts(tmp_path)
    clock.now.return_value = datetime(2026, 12, 16, 9, 30, tzinfo=SITE_ZONE)
    restarted.run_due()
    assert restarted.list()[1]["last"]["status"] == "already"
    assert [call.kwargs["headers"]["Cookie"] for call in request.call_args_list] == [
        "session=test-first",
        "token=test-second",
    ]
    assert [call.kwargs["params"] for call in request.call_args_list] == [
        {"random": "false"},
        {"random": "true"},
    ]
    assert restarted.run(first["id"]).status == "success"
    assert request.call_count == 2

    clock.now.return_value = datetime(2026, 12, 17, 8, 30, tzinfo=SITE_ZONE)
    restarted.run_due()
    assert restarted.list()[0]["last"]["attempted_at"].startswith("2026-12-17")
    assert request.call_count == 3


def test_failed_attempt_can_be_retried_manually_without_racing_the_scheduler(tmp_path, monkeypatch):
    accounts = NodeSeekAccounts(tmp_path)
    accounts.save(AccountSettings(name="账号", at="00:00", cookie="session=test"))
    account_id = accounts.list()[0]["id"]
    request = Mock(side_effect=[("error", "签到失败"), ("success", "签到成功")])
    monkeypatch.setattr("tg_butler.nodeseek.submit_attendance", request)

    with accounts._account_lock(account_id), pytest.raises(Timeout):
        accounts.run_due()
        accounts.run(account_id)
    request.assert_not_called()

    accounts.run_due()
    accounts.run_due()
    assert accounts.list()[0]["last"]["status"] == "error"
    request.assert_called_once()
    assert accounts.run(account_id).status == "success"
    assert request.call_count == 2


@pytest.mark.parametrize(
    ("response", "expected", "message"),
    [
        (httpx.Response(403, headers={"cf-mitigated": "challenge"}), "blocked", "浏览器验证"),
        (httpx.Response(500, json={"message": "USER NOT FOUND"}), "login_required", "更新 Cookie"),
        (
            httpx.Response(200, json={"success": False, "message": "secret-from-response"}),
            "error",
            "HTTP 200",
        ),
    ],
)
def test_failed_response_never_echoes_remote_body(response, expected, message, monkeypatch):
    request = Mock(return_value=response)
    monkeypatch.setattr("tg_butler.nodeseek.httpx.post", request)
    account = AccountSettings(name="账号", cookie="Cookie: session=test; other=unused")

    status, description = submit_attendance(account)

    assert status == expected
    assert message in description
    assert "secret-from-response" not in description
    assert request.call_args.kwargs["headers"]["Cookie"] == "session=test"
    assert request.call_args.kwargs["follow_redirects"] is False


def test_browser_login_profiles_are_isolated_and_challenge_pauses_account(tmp_path, monkeypatch):
    accounts = NodeSeekAccounts(tmp_path)
    accounts.save(AccountSettings(name="主账号", login_method="browser", at="00:00"))
    accounts.save(AccountSettings(name="备用账号", login_method="browser", at="00:00"))
    first, second = accounts.list()
    login = Mock()
    attend = Mock(side_effect=[("blocked", "需要浏览器验证"), ("success", "签到成功")])
    monkeypatch.setattr("tg_butler.nodeseek_browser.login_in_browser", login)
    monkeypatch.setattr("tg_butler.nodeseek_browser.browser_attendance", attend)

    accounts.run_due()
    attend.assert_not_called()
    assert all(not account["browser_ready"] for account in accounts.list())

    accounts.login(first["id"])
    accounts.login(second["id"])
    profiles = [call.args[0] for call in login.call_args_list]
    assert profiles == [tmp_path / "nodeseek-browser" / row["id"] for row in (first, second)]
    accounts.run_due()
    first, second = accounts.list()
    assert [call.args[0] for call in attend.call_args_list] == profiles
    assert first["last"]["status"] == "blocked"
    assert not first["browser_ready"]
    assert second["last"]["status"] == "success"
    assert second["browser_ready"]
    with pytest.raises(ValueError, match="请先完成"):
        accounts.run(first["id"])
    accounts.login(first["id"])
    assert accounts.list()[0]["browser_ready"]


def test_request_settings_persist_and_validate_flaresolverr_url(tmp_path, monkeypatch):
    monkeypatch.setenv("TG_BUTLER_FLARESOLVERR_URL", "http://flaresolverr:8191/v1/")
    accounts = NodeSeekAccounts(tmp_path)
    default = accounts.get_settings()
    assert default.flaresolverr.url == "http://flaresolverr:8191/v1"
    assert default.mode == "requests"

    with pytest.raises(ValueError, match="HTTP"):
        NodeSeekRequestSettings.model_validate({"flaresolverr": {"url": "ftp://127.0.0.1:8191/v1"}})
    with pytest.raises(ValueError, match="HTTP"):
        NodeSeekRequestSettings.model_validate(
            {"flaresolverr": {"url": "http://user:pass@127.0.0.1:8191/v1"}}
        )

    custom = NodeSeekRequestSettings.model_validate(
        {
            "mode": "flaresolverr",
            "notify_on": "failure",
            "flaresolverr": {
                "url": "http://127.0.0.1:8191/v1/",
                "timeout_seconds": 90,
                "wait_seconds": 3,
                "disable_media": False,
            },
            "cloudscraper": {
                "connect_timeout_seconds": 8,
                "read_timeout_seconds": 30,
                "challenge_delay_seconds": 4,
            },
            "browser": {
                "timeout_seconds": 75,
                "wait_seconds": 5,
                "disable_media": True,
            },
        }
    )
    accounts.save_settings(custom)
    reloaded = NodeSeekAccounts(tmp_path).get_settings()
    assert reloaded == custom


def test_cloudflare_body_and_ray_id_detection():
    from tg_butler.nodeseek import blocked_response

    html = (
        "<html><title>Just a moment...</title>"
        "<body>Enable JavaScript and cookies to continue</body></html>"
    )
    resp = httpx.Response(200, headers={"cf-ray": "9a1b2c3d4e5f-NRT"}, text=html)
    blocked = blocked_response(resp)
    assert blocked is not None
    assert blocked[0] == "blocked"
    assert "Cloudflare Ray ID 9a1b2c3d4e5f-NRT" in blocked[1]

    rate_limited = blocked_response(httpx.Response(429, headers={"cf-ray": "bad ray!"}))
    assert rate_limited is not None
    assert rate_limited[0] == "error"
    assert "Ray ID" not in rate_limited[1]


def test_cloudscraper_mode_solves_and_preserves_session_cookie(monkeypatch):
    import sys
    from types import SimpleNamespace

    class FakeJar(dict):
        def set(self, name, value, domain="", path="/"):
            self[name] = value

    class FakeScraper:
        def __init__(self):
            self.cookies = FakeJar()
            self.calls = []

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, url, **kwargs):
            self.calls.append(("get", url, dict(self.cookies)))
            self.cookies["cf_clearance"] = "cleared-token"
            return SimpleNamespace(
                status_code=200, headers={}, text="<html><title>NodeSeek</title></html>"
            )

        def post(self, url, **kwargs):
            self.calls.append(("post", url, dict(self.cookies), kwargs.get("params")))
            return SimpleNamespace(
                status_code=200,
                headers={},
                text='{"success": true, "gain": 5}',
            )

    fake_scraper = FakeScraper()
    fake_module = SimpleNamespace(create_scraper=Mock(return_value=fake_scraper))
    fake_exc = SimpleNamespace(CloudflareException=type("CloudflareException", (Exception,), {}))
    monkeypatch.setitem(sys.modules, "cloudscraper", fake_module)
    monkeypatch.setitem(sys.modules, "cloudscraper.exceptions", fake_exc)

    account = AccountSettings(
        name="CS", request_mode="cloudscraper", mode="random", cookie="session=abc-123"
    )
    status, message = submit_attendance(account, NodeSeekRequestSettings(mode="requests"))
    assert status == "success"
    assert "5 个鸡腿" in message
    assert fake_scraper.calls[1][2] == {"session": "abc-123", "cf_clearance": "cleared-token"}
    assert fake_scraper.calls[1][3] == {"random": "true"}


def test_flaresolverr_copies_clearance_then_falls_back_to_session_post(tmp_path, monkeypatch):
    calls = []

    def fake_api(settings, req, timeout_seconds=None):
        calls.append(req["cmd"])
        if req["cmd"] == "sessions.create":
            return {"status": "ok", "session": "sess-1"}
        if req["cmd"] == "request.get":
            return {
                "status": "ok",
                "solution": {
                    "status": 200,
                    "url": "https://www.nodeseek.com/",
                    "response": "<html><title>NodeSeek</title></html>",
                    "userAgent": "Mozilla/5.0 TestChrome",
                    "cookies": [
                        {
                            "name": "cf_clearance",
                            "value": "cf-val",
                            "domain": ".nodeseek.com",
                            "path": "/",
                        }
                    ],
                },
            }
        if req["cmd"] == "request.post":
            return {
                "status": "ok",
                "solution": {
                    "status": 200,
                    "url": "https://www.nodeseek.com/api/attendance?random=false",
                    "response": '<html><body><pre>{"success": true, "gain": 5}</pre></body></html>',
                },
            }
        if req["cmd"] == "sessions.destroy":
            return {"status": "ok"}
        raise AssertionError(req)

    monkeypatch.setattr("tg_butler.nodeseek._flaresolverr_api_call", fake_api)
    monkeypatch.setattr("tg_butler.nodeseek.check_browser_memory", lambda url: None)
    httpx_post = Mock(
        return_value=httpx.Response(403, headers={"cf-mitigated": "challenge"})
    )
    monkeypatch.setattr("tg_butler.nodeseek.httpx.post", httpx_post)

    account = AccountSettings(name="Flare", cookie="session=user-sess")
    settings = NodeSeekRequestSettings(mode="flaresolverr")
    status, message = submit_attendance(account, settings, lock_dir=tmp_path)

    assert status == "success"
    assert "5 个鸡腿" in message
    assert httpx_post.call_args.kwargs["headers"]["User-Agent"] == "Mozilla/5.0 TestChrome"
    assert "cf_clearance=cf-val" in httpx_post.call_args.kwargs["headers"]["Cookie"]
    assert "session=user-sess" in httpx_post.call_args.kwargs["headers"]["Cookie"]
    assert calls == [
        "sessions.create",
        "request.get",
        "request.get",
        "request.post",
        "sessions.destroy",
    ]


def test_probe_and_flaresolverr_health(tmp_path, monkeypatch):
    from tg_butler.nodeseek import flaresolverr_health, probe_nodeseek_access

    class FakeClient:
        def __init__(self, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, url, **kwargs):
            req = httpx.Request("GET", url)
            if url == "http://127.0.0.1:8191/":
                return httpx.Response(
                    200,
                    request=req,
                    json={"msg": "FlareSolverr is ready!", "version": "3.3.21"},
                )
            return httpx.Response(
                200, request=req, text="<html><title>Example Domain</title></html>"
            )

    monkeypatch.setattr("tg_butler.nodeseek.httpx.Client", FakeClient)
    health = flaresolverr_health("http://127.0.0.1:8191/v1")
    assert health["ok"] is True
    assert health["version"] == "3.3.21"

    probe = probe_nodeseek_access(
        NodeSeekRequestSettings(mode="requests"),
        mode="requests",
        target="baseline",
        lock_dir=tmp_path,
    )
    assert probe["ok"] is True
    assert probe["title"] == "Example Domain"


def test_scheduled_run_triggers_notification_on_failure(tmp_path, monkeypatch):
    clock = Mock()
    clock.now.return_value = datetime(2026, 12, 16, 8, 30, tzinfo=SITE_ZONE)
    monkeypatch.setattr("tg_butler.nodeseek.datetime", clock)
    monkeypatch.setattr(
        "tg_butler.nodeseek.submit_attendance",
        Mock(return_value=("blocked", "NodeSeek 要求浏览器验证")),
    )
    sent = []
    accounts = NodeSeekAccounts(
        tmp_path, on_notify=lambda name, res: sent.append((name, res.status))
    )
    accounts.save_settings(NodeSeekRequestSettings(notify_on="failure"))
    accounts.save(AccountSettings(name="测试号", at="08:00", cookie="session=x"))

    accounts.run_due()
    assert sent == [("测试号", "blocked")]


def test_manual_run_notifies_once_and_skips_duplicate_same_day(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "tg_butler.nodeseek.submit_attendance",
        Mock(return_value=("success", "签到成功，获得 5 个鸡腿。")),
    )
    sent = []
    accounts = NodeSeekAccounts(
        tmp_path, on_notify=lambda name, res: sent.append((name, res.status))
    )
    accounts.save_settings(NodeSeekRequestSettings(notify_on="all"))
    accounts.save(AccountSettings(name="测试号", at="08:00", cookie="session=x"))
    account_id = accounts.list()[0]["id"]

    first = accounts.run(account_id)
    second = accounts.run(account_id)
    assert first is not None and first.status == "success"
    assert second is not None and second.attempted_at == first.attempted_at
    assert sent == [("测试号", "success")]


def test_drumstick_balance_extracted_from_json_and_user_card():
    from tg_butler.nodeseek import attendance_response, extract_drumsticks_from_html

    ok_status, ok_msg = attendance_response(
        httpx.Response(200, json={"success": True, "gain": 6, "current": 208})
    )
    assert ok_status == "success"
    assert "获得 6 个鸡腿" in ok_msg
    assert "当前共有 208 个鸡腿" in ok_msg

    sample_html = """
    <html><body>
      <div>帖子：送 999 个鸡腿抽奖</div>
      <aside>
        <div>等级 Lv 1</div>
        <div>主题帖 0</div>
        <div>鸡腿 202</div>
        <div>评论数 0</div>
        <div>星辰 0</div>
      </aside>
    </body></html>
    """
    current = extract_drumsticks_from_html(sample_html)
    assert current == 202
    already_status, already_msg = attendance_response(
        httpx.Response(500, json={"success": False, "message": "今天已完成签到"}),
        current_drumsticks=current,
    )
    assert already_status == "already"
    assert already_msg == "当日已签到，当前共有 202 个鸡腿。"


def test_browser_ssh_override_validation():
    valid = NodeSeekRequestSettings.model_validate(
        {"browser": {"ssh_host": "oracle-tyo", "ssh_port": 28377, "ssh_user": "root"}}
    )
    assert valid.browser.ssh_host == "oracle-tyo"
    assert valid.browser.ssh_port == 28377
    assert valid.browser.ssh_user == "root"

    with pytest.raises(ValueError, match="SSH 主机"):
        NodeSeekRequestSettings.model_validate({"browser": {"ssh_host": "host; rm -rf /"}})
    with pytest.raises(ValueError, match="SSH 主机"):
        NodeSeekRequestSettings.model_validate({"browser": {"ssh_host": "-oProxyCommand=bad"}})
    with pytest.raises(ValueError, match="SSH 用户名"):
        NodeSeekRequestSettings.model_validate({"browser": {"ssh_user": "bad user"}})

