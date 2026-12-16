from datetime import datetime
from unittest.mock import Mock

import httpx
import pytest
from filelock import Timeout

from tg_butler.nodeseek import SITE_ZONE, AccountSettings, NodeSeekAccounts, submit_attendance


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
    ("response", "message"),
    [
        (httpx.Response(403, headers={"cf-mitigated": "challenge"}), "浏览器验证"),
        (httpx.Response(500, json={"message": "USER NOT FOUND"}), "更新 Cookie"),
        (
            httpx.Response(200, json={"success": False, "message": "secret-from-response"}),
            "HTTP 200",
        ),
    ],
)
def test_failed_response_never_echoes_remote_body(response, message, monkeypatch):
    request = Mock(return_value=response)
    monkeypatch.setattr("tg_butler.nodeseek.httpx.post", request)
    account = AccountSettings(name="账号", cookie="Cookie: session=test; other=unused")

    status, description = submit_attendance(account)

    assert status == "error"
    assert message in description
    assert "secret-from-response" not in description
    assert request.call_args.kwargs["headers"]["Cookie"] == "session=test"
    assert request.call_args.kwargs["follow_redirects"] is False
