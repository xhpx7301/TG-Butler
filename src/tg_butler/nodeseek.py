from __future__ import annotations

import re
import shutil
from datetime import datetime, time
from pathlib import Path
from typing import Literal
from uuid import uuid4
from zoneinfo import ZoneInfo

import httpx
from filelock import FileLock, Timeout
from pydantic import (
    Field,
    SecretStr,
    TypeAdapter,
    ValidationError,
    field_serializer,
    field_validator,
)

from tg_butler.config import StrictModel, time_parts
from tg_butler.menu import atomic_write

ORIGIN = "https://www.nodeseek.com"
SITE_ZONE = ZoneInfo("Asia/Shanghai")
COMPLETED = {"success", "already"}
Status = Literal["pending", "success", "already", "error", "blocked", "login_required"]


class AccountSettings(StrictModel):
    name: str = Field(min_length=1, max_length=64)
    enabled: bool = True
    at: str = "08:00"
    mode: Literal["fixed", "random"] = "fixed"
    login_method: Literal["cookie", "browser"] = "cookie"
    cookie: SecretStr = SecretStr("")

    @field_validator("name", mode="before")
    @classmethod
    def trim_name(cls, value):
        return value.strip() if isinstance(value, str) else value

    @field_validator("at")
    @classmethod
    def validate_time(cls, value: str) -> str:
        time_parts(value)
        return value

    @field_validator("cookie")
    @classmethod
    def session_cookie(cls, secret: SecretStr) -> SecretStr:
        cookie = secret.get_secret_value().strip()
        if not cookie:
            return SecretStr("")
        if len(cookie) > 8192 or "\r" in cookie or "\n" in cookie:
            raise ValueError("请填写一行有效的 NodeSeek Cookie")
        if cookie.lower().startswith("cookie:"):
            cookie = cookie[7:]
        session = {}
        for item in cookie.split(";"):
            name, _, value = item.strip().partition("=")
            if name not in {"session", "token"}:
                continue
            if name in session or not re.fullmatch(
                r"[\x21\x23-\x2B\x2D-\x3A\x3C-\x5B\x5D-\x7E]+", value
            ):
                raise ValueError("NodeSeek 登录 Cookie 格式无效")
            session[name] = value
        if not session:
            raise ValueError("NodeSeek Cookie 须包含 session 或 token")
        return SecretStr("; ".join(f"{name}={value}" for name, value in session.items()))


class Attendance(StrictModel):
    attempted_at: datetime
    status: Status
    message: str


class SavedAccount(AccountSettings):
    last: Attendance | None = None
    browser_ready: bool = False

    @field_serializer("cookie", when_used="json")
    def serialize_cookie(self, cookie: SecretStr) -> str:
        return cookie.get_secret_value()


ACCOUNT_RECORDS = TypeAdapter(dict[str, SavedAccount])


def submit_attendance(account: AccountSettings) -> tuple[Status, str]:
    try:
        response = httpx.post(
            ORIGIN + "/api/attendance",
            params={"random": "true" if account.mode == "random" else "false"},
            headers={
                "Accept": "application/json",
                "Cookie": account.cookie.get_secret_value(),
                "Origin": ORIGIN,
                "Referer": ORIGIN + "/",
                "X-Requested-With": "XMLHttpRequest",
                "User-Agent": "TG-Butler",
            },
            follow_redirects=False,
            timeout=10,
        )
    except httpx.RequestError:
        return "error", "连接 NodeSeek 失败，签到结果未确认，可手动重试。"

    return attendance_response(response)


def blocked_response(response: httpx.Response) -> tuple[Status, str] | None:
    if response.headers.get("cf-mitigated", "").lower() == "challenge":
        ray = response.headers.get("cf-ray", "")
        detail = f"（Cloudflare Ray ID {ray}）" if re.fullmatch(r"[a-zA-Z0-9-]{1,100}", ray) else ""
        return "blocked", "NodeSeek 要求浏览器验证，请重新打开浏览器会话处理。" + detail
    if response.status_code == 403:
        return "blocked", "NodeSeek 拒绝了请求，请在浏览器检查登录或验证状态。"
    if response.status_code == 429:
        return "error", "NodeSeek 请求过于频繁，请稍后重试。"
    return None


def attendance_response(response: httpx.Response) -> tuple[Status, str]:
    if blocked := blocked_response(response):
        return blocked
    try:
        data = response.json()
    except ValueError:
        data = None
    data = data if isinstance(data, dict) else {}
    message = next(
        (data[key] for key in ("message", "msg", "info") if isinstance(data.get(key), str)),
        "",
    )
    if response.is_success and data.get("success") is True:
        gain = data.get("gain", data.get("amount"))
        if type(gain) is int and gain >= 0:
            return "success", f"签到成功，获得 {gain} 个鸡腿。"
        return "success", "签到成功。"
    # NodeSeek can return HTTP 500 when another client already signed in today.
    if any(text in message for text in ("已完成签到", "已经签到", "已签到")):
        return "already", "当日已签到。"
    needs_login = "USER NOT FOUND" in message.upper() or any(
        text in message for text in ("未登录", "请先登录", "请登录")
    )
    if response.status_code == 401 or response.is_redirect or needs_login:
        return "login_required", "NodeSeek 登录会话已失效，请重新登录或更新 Cookie。"
    return "error", f"NodeSeek 未确认签到（HTTP {response.status_code}），可手动重试。"


class NodeSeekAccounts:
    def __init__(self, directory: Path):
        directory.mkdir(parents=True, exist_ok=True)
        self.path = directory / "nodeseek.json"
        self.lock = FileLock(str(directory / "nodeseek.lock"), mode=0o600, timeout=2)

    def _records(self) -> dict[str, SavedAccount]:
        if not self.path.is_file():
            return {}
        try:
            return ACCOUNT_RECORDS.validate_json(self.path.read_bytes())
        except ValidationError:
            raise RuntimeError("NodeSeek 账号文件格式无效") from None

    def _write(self, records: dict[str, SavedAccount]) -> None:
        atomic_write(self.path, ACCOUNT_RECORDS.dump_json(records, indent=2).decode())

    def _account_lock(self, account_id: str) -> FileLock:
        if not re.fullmatch(r"[0-9a-f]{32}", account_id):
            raise ValueError("无效的 NodeSeek 账号 ID")
        return FileLock(str(self.path.with_suffix(f".{account_id}.lock")), mode=0o600, timeout=0)

    def _profile(self, account_id: str) -> Path:
        base = self.path.parent / "nodeseek-browser"
        profile = base / account_id
        if base.is_symlink() or profile.is_symlink():
            raise ValueError("NodeSeek 浏览器会话目录不能使用符号链接")
        return profile

    def list(self) -> list[dict]:
        with self.lock:
            return [
                {"id": account_id, **account.model_dump(mode="json", exclude={"cookie"})}
                for account_id, account in self._records().items()
            ]

    def save(self, options: AccountSettings, account_id: str | None = None) -> None:
        key = account_id if account_id is not None else uuid4().hex
        with self._account_lock(key), self.lock:
            records = self._records()
            existing = records.get(key)
            if account_id is not None and existing is None:
                raise ValueError("NodeSeek 账号不存在，请刷新列表")
            cookie = options.cookie
            if options.login_method == "browser":
                cookie = SecretStr("")
            elif not cookie.get_secret_value():
                if existing is None or not existing.cookie.get_secret_value():
                    raise ValueError("添加账号需要 NodeSeek 登录 Cookie")
                cookie = existing.cookie
            records[key] = SavedAccount(
                **options.model_dump(exclude={"cookie"}),
                cookie=cookie,
                last=existing.last if existing else None,
                browser_ready=bool(existing and existing.browser_ready),
            )
            self._write(records)

    def remove(self, account_id: str) -> None:
        with self._account_lock(account_id), self.lock:
            records = self._records()
            if records.pop(account_id, None) is None:
                raise ValueError("NodeSeek 账号不存在，请刷新列表")
            profile = self._profile(account_id)
            if profile.is_dir():
                shutil.rmtree(profile)
            self._write(records)

    def login(self, account_id: str) -> None:
        from tg_butler.nodeseek_browser import login_in_browser

        login_lock = FileLock(str(self.path.with_suffix(".browser-login.lock")), timeout=0)
        with login_lock, self._account_lock(account_id):
            with self.lock:
                records = self._records()
                account = records.get(account_id)
                if not account or account.login_method != "browser":
                    raise ValueError("请先在网页添加使用浏览器登录的 NodeSeek 账号")
            login_in_browser(self._profile(account_id))
            with self.lock:
                records = self._records()
                records[account_id].browser_ready = True
                self._write(records)

    def run(self, account_id: str, *, scheduled: bool = False) -> Attendance | None:
        with self._account_lock(account_id):
            now = datetime.now(SITE_ZONE)
            with self.lock:
                records = self._records()
                account = records.get(account_id)
                if account is None:
                    if scheduled:
                        return None
                    raise ValueError("NodeSeek 账号不存在，请刷新列表")
                last = account.last
                attempted_today = last is not None and last.attempted_at.date() == now.date()
                if scheduled:
                    due = account.enabled and now.time() >= time(*time_parts(account.at))
                    if not due or attempted_today:
                        return None
                if account.login_method == "browser" and not account.browser_ready:
                    if scheduled:
                        return None
                    raise ValueError("请先完成此 NodeSeek 账号的浏览器登录")
                if last and attempted_today and last.status in COMPLETED:
                    return last
                account.last = Attendance(
                    attempted_at=now, status="pending", message="签到结果尚未确认，可手动重试。"
                )
                self._write(records)
            if account.login_method == "browser":
                from tg_butler.nodeseek_browser import browser_attendance

                status, message = browser_attendance(self._profile(account_id), account.mode)
            else:
                status, message = submit_attendance(account)
            last = Attendance(attempted_at=now, status=status, message=message)
            with self.lock:
                records = self._records()
                records[account_id].last = last
                if status in {"blocked", "login_required"}:
                    records[account_id].browser_ready = False
                self._write(records)
            return last

    def run_due(self) -> None:
        with self.lock:
            keys = list(self._records())
        for account_id in keys:
            try:
                self.run(account_id, scheduled=True)
            except Timeout:
                # A manual attempt or an edit already holds this account's lock.
                continue
