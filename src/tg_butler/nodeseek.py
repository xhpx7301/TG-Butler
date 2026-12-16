from __future__ import annotations

import logging
import os
import re
import shutil
import threading
import time
from contextlib import contextmanager
from datetime import datetime
from datetime import time as dt_time
from html.parser import HTMLParser
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit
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
from tg_butler.runtime_log import append_runtime_event

log = logging.getLogger(__name__)

ORIGIN = "https://www.nodeseek.com"
HOST = "www.nodeseek.com"
BASELINE_URL = "https://example.com/"
SITE_ZONE = ZoneInfo("Asia/Shanghai")
COMPLETED = {"success", "already"}
Status = Literal["pending", "success", "already", "error", "blocked", "login_required"]
RequestMode = Literal["requests", "cloudscraper", "flaresolverr"]
AccountRequestMode = Literal["inherit", "requests", "cloudscraper", "flaresolverr"]
NotifyMode = Literal["off", "failure", "all"]

BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}

BLOCKED_MARKERS = (
    "attention required! | cloudflare",
    "sorry, you have been blocked",
    "enable javascript and cookies to continue",
    "performing security verification",
    "verify you are human",
    "turnstile",
    "<title>just a moment",
)

_BROWSER_THREAD_LOCK = threading.Lock()


class RequestServiceError(RuntimeError):
    """Raised when FlareSolverr or cloudscraper cannot execute a request."""


def default_flaresolverr_url() -> str:
    env_url = os.environ.get("TG_BUTLER_FLARESOLVERR_URL", "").strip()
    return env_url.rstrip("/") if env_url else "http://127.0.0.1:8191/v1"


class CloudscraperSettings(StrictModel):
    connect_timeout_seconds: int = Field(default=10, ge=1, le=30)
    read_timeout_seconds: int = Field(default=25, ge=1, le=120)
    challenge_delay_seconds: int = Field(default=5, ge=0, le=15)


class FlareSolverrSettings(StrictModel):
    url: str = Field(default_factory=default_flaresolverr_url)
    timeout_seconds: int = Field(default=60, ge=10, le=180)
    wait_seconds: int = Field(default=0, ge=0, le=30)
    disable_media: bool = True

    @field_validator("url", mode="before")
    @classmethod
    def validate_url(cls, value: object) -> str:
        endpoint = str(value if value is not None else default_flaresolverr_url()).strip()
        if not endpoint:
            endpoint = default_flaresolverr_url()
        parsed = urlsplit(endpoint)
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
            or len(endpoint) > 2048
        ):
            raise ValueError("FlareSolverr API 地址必须是没有查询参数的 HTTP(S) URL")
        return endpoint.rstrip("/")


class BrowserSettings(StrictModel):
    timeout_seconds: int = Field(default=60, ge=15, le=180)
    wait_seconds: int = Field(default=2, ge=0, le=30)
    disable_media: bool = False
    ssh_host: str = ""
    ssh_port: int = Field(default=0, ge=0, le=65535)
    ssh_user: str = ""

    @field_validator("ssh_host", mode="before")
    @classmethod
    def validate_ssh_host(cls, value: object) -> str:
        host = str(value or "").strip()
        if not host:
            return ""
        if host.startswith("-") or not re.fullmatch(r"[A-Za-z0-9._:@-]{1,255}", host):
            raise ValueError("SSH 主机格式无效，请填写 IP、域名、SSH 别名或 用户@主机")
        return host

    @field_validator("ssh_user", mode="before")
    @classmethod
    def validate_ssh_user(cls, value: object) -> str:
        user = str(value or "").strip()
        if not user:
            return ""
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.-]{0,63}", user):
            raise ValueError("SSH 用户名格式无效")
        return user


class NodeSeekRequestSettings(StrictModel):
    mode: RequestMode = "requests"
    notify_on: NotifyMode = "off"
    flaresolverr: FlareSolverrSettings = Field(default_factory=FlareSolverrSettings)
    cloudscraper: CloudscraperSettings = Field(default_factory=CloudscraperSettings)
    browser: BrowserSettings = Field(default_factory=BrowserSettings)


class AccountSettings(StrictModel):
    name: str = Field(min_length=1, max_length=64)
    enabled: bool = True
    at: str = "08:00"
    mode: Literal["fixed", "random"] = "fixed"
    login_method: Literal["cookie", "browser"] = "cookie"
    request_mode: AccountRequestMode = "inherit"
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


class _TitleParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self._in_title = False
        self.parts: list[str] = []

    def handle_starttag(self, tag: str, attrs) -> None:
        if tag.lower() == "title":
            self._in_title = True

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "title":
            self._in_title = False

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.parts.append(data)


class _PreParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self._in_pre = False
        self.parts: list[str] = []

    def handle_starttag(self, tag: str, attrs) -> None:
        if tag.lower() == "pre":
            self._in_pre = True

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "pre":
            self._in_pre = False

    def handle_data(self, data: str) -> None:
        if self._in_pre:
            self.parts.append(data)


class _TextParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self._skip_depth = 0
        self.parts: list[str] = []

    def handle_starttag(self, tag: str, attrs) -> None:
        if tag.lower() in {"script", "style"}:
            self._skip_depth += 1

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() in {"script", "style"} and self._skip_depth > 0:
            self._skip_depth -= 1

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0:
            self.parts.append(data)


def extract_drumsticks_from_text(text: str) -> int | None:
    if not text:
        return None
    collapsed = " ".join(text.split())
    match = re.search(
        r"等级.{0,120}?鸡腿\s*[:：]?\s*(\d{1,9}).{0,120}?星辰",
        collapsed,
    )
    return int(match.group(1)) if match else None


def extract_drumsticks_from_html(html: str) -> int | None:
    if not html:
        return None
    parser = _TextParser()
    parser.feed(html[:400000])
    return extract_drumsticks_from_text(" ".join(parser.parts))


def extract_title(html: str) -> str:
    parser = _TitleParser()
    parser.feed(html[:200000])
    title = " ".join("".join(parser.parts).split())[:160]
    return title or "无页面标题"


def unwrap_browser_json_body(html: str) -> str:
    stripped = html.strip()
    if stripped.startswith("{") or stripped.startswith("["):
        return stripped
    parser = _PreParser()
    parser.feed(html[:200000])
    extracted = "".join(parser.parts).strip()
    return extracted or html


def is_blocked_body(body: str) -> bool:
    if not body:
        return False
    lowered = body[:200000].casefold()
    return any(marker in lowered for marker in BLOCKED_MARKERS)


def _cf_ray(headers) -> str:
    ray = str((headers or {}).get("cf-ray", "")).strip()
    return ray if re.fullmatch(r"[a-zA-Z0-9-]{1,100}", ray) else ""


def _parse_cookie_pairs(cookie_header: str) -> dict[str, str]:
    pairs: dict[str, str] = {}
    for item in cookie_header.split(";"):
        name, sep, value = item.strip().partition("=")
        if sep and name:
            pairs[name] = value
    return pairs


def _attendance_headers(cookie_header: str = "", user_agent: str = "") -> dict[str, str]:
    headers = {
        "Accept": "application/json",
        "Origin": ORIGIN,
        "Referer": ORIGIN + "/",
        "X-Requested-With": "XMLHttpRequest",
        "User-Agent": user_agent or BROWSER_HEADERS["User-Agent"],
        "Sec-Fetch-Dest": "empty",
        "Sec-Fetch-Mode": "cors",
        "Sec-Fetch-Site": "same-origin",
    }
    if cookie_header:
        headers["Cookie"] = cookie_header
    return headers


@contextmanager
def browser_request_slot(directory: Path | None, wait: bool = True):
    """Serialize browser / FlareSolverr requests across threads and processes."""
    acquired = _BROWSER_THREAD_LOCK.acquire(blocking=wait)
    if not acquired:
        raise RequestServiceError("另一个浏览器请求正在执行，请等待完成或停止测试后重试")
    lock: FileLock | None = None
    try:
        if directory is not None:
            directory.mkdir(parents=True, exist_ok=True)
            lock = FileLock(
                str(directory / ".nodeseek-browser.lock"),
                mode=0o600,
                timeout=-1 if wait else 0,
            )
            try:
                lock.acquire()
            except Timeout:
                raise RequestServiceError(
                    "另一个浏览器请求正在执行，请等待完成或停止测试后重试"
                ) from None
        try:
            yield
        finally:
            if lock is not None and lock.is_locked:
                lock.release()
    finally:
        _BROWSER_THREAD_LOCK.release()


def check_browser_memory(flaresolverr_url: str) -> None:
    if urlsplit(flaresolverr_url).hostname not in {"localhost", "127.0.0.1", "::1"}:
        return
    try:
        info = Path("/proc/meminfo").read_text(encoding="utf-8")
    except OSError:
        return
    match = re.search(r"^MemAvailable:\s+(\d+)\s+kB", info, re.MULTILINE)
    if match and int(match.group(1)) < 256 * 1024:
        raise RequestServiceError(
            "服务器可用内存不足 256 MiB，已取消启动浏览器；"
            "请释放内存或改用普通 HTTPS / cloudscraper"
        )


def flaresolverr_health(endpoint: str) -> dict:
    """Check FlareSolverr readiness without launching a browser or hitting NodeSeek."""
    validated = FlareSolverrSettings(url=endpoint).url
    root_url = validated.removesuffix("/v1") + "/"
    try:
        with httpx.Client(trust_env=False, timeout=httpx.Timeout(5.0, connect=3.0)) as client:
            response = client.get(root_url, follow_redirects=False)
        payload = response.json()
    except (httpx.HTTPError, ValueError):
        raise ValueError(
            "无法连接 FlareSolverr 或响应无效，请检查服务是否启动以及 API 地址是否正确"
        ) from None
    if (
        not response.is_success
        or not isinstance(payload, dict)
        or "flaresolverr" not in str(payload.get("msg", "")).casefold()
    ):
        raise ValueError("该地址未返回 FlareSolverr 就绪信息，请检查服务日志与端口")
    return {
        "ok": True,
        "version": str(payload.get("version", "未知"))[:80],
        "message": "FlareSolverr 服务已就绪；此测试不会访问 NodeSeek，不代表站点校验必定放行。",
    }


def _flaresolverr_api_call(
    settings: FlareSolverrSettings, payload_req: dict, timeout_seconds: int | None = None
) -> dict:
    read_timeout = float(timeout_seconds or (settings.timeout_seconds + settings.wait_seconds + 20))
    try:
        with httpx.Client(
            trust_env=False, timeout=httpx.Timeout(read_timeout, connect=10.0)
        ) as client:
            for attempt in range(3):
                response = client.post(settings.url, json=payload_req)
                payload = response.json()
                if isinstance(payload, dict) and payload.get("status") != "ok":
                    busy_message = str(payload.get("message", "")).casefold()
                    busy_markers = (
                        "browser is already",
                        "already running",
                        "browser busy",
                        "occupied",
                        "in use",
                        "正在使用",
                        "已占用",
                    )
                    if any(marker in busy_message for marker in busy_markers) and attempt < 2:
                        time.sleep(0.5 * (attempt + 1))
                        continue
                break
    except httpx.TimeoutException:
        raise RequestServiceError(
            "FlareSolverr 请求超时；请检查服务器资源、目标站点验证与超时设置"
        ) from None
    except httpx.RequestError:
        raise RequestServiceError(
            "无法连接 FlareSolverr；请在“测试 FlareSolverr 连接”检查服务状态或查看容器日志"
        ) from None
    except ValueError:
        raise RequestServiceError(
            "FlareSolverr 返回非 JSON 响应；请核对 API 地址是否以 /v1 结尾"
        ) from None

    if not isinstance(payload, dict):
        raise RequestServiceError(
            f"FlareSolverr API 返回异常（HTTP {response.status_code}）；请检查服务日志"
        )
    if payload.get("status") != "ok":
        message = str(payload.get("message", "")).casefold()
        if "captcha" in message or "challenge" in message:
            raise _FlareChallengeError(
                "NodeSeek 的 Cloudflare 浏览器验证未通过，请改用浏览器会话登录处理"
            )
        if "timeout" in message or "timed out" in message:
            raise RequestServiceError("FlareSolverr 获取页面超时；请检查目标站点与浏览器服务日志")
        raise RequestServiceError("FlareSolverr 无法获取页面；请检查浏览器服务日志")
    if not response.is_success:
        raise RequestServiceError(
            f"FlareSolverr API 返回异常（HTTP {response.status_code}）；请检查服务日志"
        )
    return payload


class _FlareChallengeError(RuntimeError):
    """Internal signal that FlareSolverr hit an interactive/unsolved CF challenge."""


def _flaresolverr_session_create(settings: FlareSolverrSettings) -> str:
    payload = _flaresolverr_api_call(
        settings,
        {"cmd": "sessions.create", "maxTimeout": settings.timeout_seconds * 1000},
    )
    session_id = str(payload.get("session", "")).strip()
    if not session_id:
        raise RequestServiceError("FlareSolverr 未返回浏览器会话编号")
    return session_id


def _flaresolverr_session_destroy(settings: FlareSolverrSettings, session_id: str) -> None:
    if not session_id:
        return
    try:
        _flaresolverr_api_call(
            settings, {"cmd": "sessions.destroy", "session": session_id}, timeout_seconds=15
        )
    except (RequestServiceError, _FlareChallengeError, OSError, ValueError):
        log.warning("FlareSolverr 临时会话释放失败")


def _flaresolverr_request(
    settings: FlareSolverrSettings,
    url: str,
    *,
    session_id: str = "",
    method: str = "get",
    post_data: str = "",
    cookies: list[dict[str, str]] | None = None,
) -> dict:
    command = "request.post" if method.casefold() == "post" else "request.get"
    body: dict[str, object] = {
        "cmd": command,
        "url": url,
        "maxTimeout": settings.timeout_seconds * 1000,
        "disableMedia": settings.disable_media,
    }
    if session_id:
        body["session"] = session_id
    if settings.wait_seconds:
        body["waitInSeconds"] = settings.wait_seconds
    if command == "request.post":
        body["postData"] = post_data
    if cookies:
        body["cookies"] = cookies
    payload = _flaresolverr_api_call(settings, body)
    solution = payload.get("solution")
    if (
        not isinstance(solution, dict)
        or not isinstance(solution.get("response"), str)
        or not isinstance(solution.get("url"), str)
        or not isinstance(solution.get("status"), int)
    ):
        raise RequestServiceError("FlareSolverr 响应缺少有效页面结果")
    return solution


def _extract_clearance_cookies(
    solution: dict, expected_host: str = HOST
) -> tuple[dict[str, str], str]:
    user_agent = str(solution.get("userAgent", "")).strip()
    if len(user_agent) > 512 or "\r" in user_agent or "\n" in user_agent:
        user_agent = ""
    raw_cookies = solution.get("cookies", [])
    if isinstance(raw_cookies, dict):
        raw_cookies = [{"name": k, "value": v} for k, v in raw_cookies.items()]
    collected: dict[str, str] = {}
    if isinstance(raw_cookies, list):
        host = expected_host.casefold().lstrip(".")
        for cookie in raw_cookies:
            if not isinstance(cookie, dict):
                continue
            name = str(cookie.get("name", ""))
            value = str(cookie.get("value", ""))
            domain = str(cookie.get("domain", "")).strip().casefold().lstrip(".") or host
            path = str(cookie.get("path", "/"))
            if (
                not name
                or len(name) > 256
                or len(value) > 4096
                or "\r" in name
                or "\n" in name
                or "\r" in value
                or "\n" in value
                or not path.startswith("/")
                or not (host == domain or host.endswith("." + domain))
            ):
                continue
            collected[name] = value
    return collected, user_agent


def _submit_with_requests(account: AccountSettings) -> tuple[Status, str]:
    try:
        response = httpx.post(
            ORIGIN + "/api/attendance",
            params={"random": "true" if account.mode == "random" else "false"},
            headers=_attendance_headers(account.cookie.get_secret_value()),
            follow_redirects=False,
            timeout=10,
        )
    except httpx.RequestError:
        return "error", "连接 NodeSeek 失败，签到结果未确认，可手动重试。"
    return attendance_response(response)


def _submit_with_cloudscraper(
    account: AccountSettings, options: CloudscraperSettings
) -> tuple[Status, str]:
    try:
        import cloudscraper
        from cloudscraper.exceptions import CloudflareException
    except ImportError:
        return "error", "cloudscraper 依赖未安装或不完整，请更新依赖后重试。"

    import requests as std_requests

    timeout = (options.connect_timeout_seconds, options.read_timeout_seconds)
    try:
        with cloudscraper.create_scraper(
            interpreter="native",
            delay=options.challenge_delay_seconds,
            solveDepth=1,
            doubleDown=False,
            debug=False,
        ) as scraper:
            for name, value in _parse_cookie_pairs(account.cookie.get_secret_value()).items():
                scraper.cookies.set(name, value, domain=HOST, path="/")
            landing = scraper.get(
                ORIGIN + "/",
                headers=BROWSER_HEADERS,
                timeout=timeout,
                allow_redirects=True,
            )
            landing_hx = httpx.Response(
                landing.status_code,
                headers=dict(landing.headers),
                text=landing.text,
            )
            if blocked := blocked_response(landing_hx):
                return blocked
            resp = scraper.post(
                ORIGIN + "/api/attendance",
                params={"random": "true" if account.mode == "random" else "false"},
                headers={
                    "Accept": "application/json",
                    "Origin": ORIGIN,
                    "Referer": ORIGIN + "/",
                    "X-Requested-With": "XMLHttpRequest",
                    "Sec-Fetch-Dest": "empty",
                    "Sec-Fetch-Mode": "cors",
                    "Sec-Fetch-Site": "same-origin",
                },
                timeout=timeout,
                allow_redirects=False,
            )
            page_drumsticks = extract_drumsticks_from_html(landing.text)
            return attendance_response(
                httpx.Response(resp.status_code, headers=dict(resp.headers), text=resp.text),
                current_drumsticks=page_drumsticks,
            )
    except CloudflareException:
        return (
            "blocked",
            "NodeSeek 的 Cloudflare 验证未通过或不受 cloudscraper 支持，"
            "请改用 FlareSolverr 或浏览器会话。",
        )
    except std_requests.Timeout:
        return "error", "cloudscraper 连接 NodeSeek 超时，签到结果未确认，可手动重试。"
    except std_requests.RequestException:
        return "error", "cloudscraper 访问 NodeSeek 失败，请检查服务器网络与 DNS 后重试。"
    except (ImportError, RuntimeError):
        return "error", "cloudscraper 初始化或解释器运行失败，请检查依赖后重试。"


def _submit_with_flaresolverr(
    account: AccountSettings,
    options: FlareSolverrSettings,
    *,
    lock_dir: Path | None = None,
) -> tuple[Status, str]:
    account_cookies = _parse_cookie_pairs(account.cookie.get_secret_value())
    session_id = ""
    try:
        with browser_request_slot(lock_dir, wait=True):
            check_browser_memory(options.url)
            session_id = _flaresolverr_session_create(options)
            solution = _flaresolverr_request(options, ORIGIN + "/", session_id=session_id)
            final_host = (urlsplit(solution["url"]).hostname or "").casefold()
            raw_headers = solution.get("headers")
            page_headers = raw_headers if isinstance(raw_headers, dict) else {}
            landing = httpx.Response(
                solution["status"],
                headers=page_headers,
                text=solution["response"],
            )
            if blocked := blocked_response(landing):
                return blocked
            if final_host != HOST:
                return "error", "NodeSeek 页面重定向到非预期地址，签到已停止。"
            if not landing.is_success:
                return "error", f"NodeSeek 首页加载失败（HTTP {solution['status']}），可手动重试。"

            clearance, ua = _extract_clearance_cookies(solution, HOST)
            merged_cookies = {**clearance, **account_cookies}
            cookie_header = "; ".join(f"{k}={v}" for k, v in merged_cookies.items())
            try:
                api_response = httpx.post(
                    ORIGIN + "/api/attendance",
                    params={"random": "true" if account.mode == "random" else "false"},
                    headers=_attendance_headers(cookie_header, ua),
                    follow_redirects=False,
                    timeout=15,
                )
            except httpx.RequestError:
                return "error", "已通过 FlareSolverr 验证，但提交签到请求失败，可手动重试。"

            status, message = attendance_response(api_response)
            if status == "already":
                try:
                    home = httpx.get(
                        ORIGIN + "/",
                        headers=_attendance_headers(cookie_header, ua),
                        follow_redirects=True,
                        timeout=10,
                    )
                    if home.is_success:
                        status, message = attendance_response(
                            api_response,
                            current_drumsticks=extract_drumsticks_from_html(home.text),
                        )
                except httpx.RequestError:
                    pass
            if status != "blocked":
                return status, message

            # When Cloudflare binds cf_clearance strictly to Chromium's TLS
            # fingerprint, replay the POST inside the active FlareSolverr session.
            cookie_items = [
                {"name": name, "value": value} for name, value in account_cookies.items()
            ]
            page_drumsticks: int | None = None
            if cookie_items:
                auth_home = _flaresolverr_request(
                    options,
                    ORIGIN + "/",
                    session_id=session_id,
                    cookies=cookie_items,
                )
                page_drumsticks = extract_drumsticks_from_html(str(auth_home.get("response", "")))
            post_solution = _flaresolverr_request(
                options,
                f"{ORIGIN}/api/attendance?random={'true' if account.mode == 'random' else 'false'}",
                session_id=session_id,
                method="post",
                post_data="",
            )
            post_headers = (
                post_solution.get("headers")
                if isinstance(post_solution.get("headers"), dict)
                else {}
            )
            return attendance_response(
                httpx.Response(
                    post_solution["status"],
                    headers=post_headers,
                    text=unwrap_browser_json_body(post_solution["response"]),
                ),
                current_drumsticks=page_drumsticks,
            )
    except _FlareChallengeError as exc:
        return "blocked", str(exc)
    except RequestServiceError as exc:
        return "error", str(exc)
    finally:
        if session_id:
            _flaresolverr_session_destroy(options, session_id)


def submit_attendance(
    account: AccountSettings,
    settings: NodeSeekRequestSettings | None = None,
    *,
    lock_dir: Path | None = None,
) -> tuple[Status, str]:
    effective_settings = settings or NodeSeekRequestSettings()
    mode = (
        effective_settings.mode
        if account.request_mode == "inherit"
        else account.request_mode
    )
    if mode == "cloudscraper":
        return _submit_with_cloudscraper(account, effective_settings.cloudscraper)
    if mode == "flaresolverr":
        return _submit_with_flaresolverr(
            account, effective_settings.flaresolverr, lock_dir=lock_dir
        )
    return _submit_with_requests(account)


def blocked_response(response: httpx.Response) -> tuple[Status, str] | None:
    ray = _cf_ray(response.headers)
    detail = f"（Cloudflare Ray ID {ray}）" if ray else ""
    if response.status_code == 429:
        return "error", f"NodeSeek 请求过于频繁（HTTP 429），请稍后重试。{detail}"
    if (
        response.headers.get("cf-mitigated", "").lower() == "challenge"
        or is_blocked_body(response.text)
    ):
        return (
            "blocked",
            "NodeSeek 要求浏览器验证，请在请求设置切换 FlareSolverr 或重新打开浏览器会话处理。"
            + detail,
        )
    if response.status_code == 403:
        return "blocked", "NodeSeek 拒绝了请求，请在浏览器检查登录或验证状态。" + detail
    return None


def attendance_response(
    response: httpx.Response, *, current_drumsticks: int | None = None
) -> tuple[Status, str]:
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
    raw_current = data.get("current", data.get("total", data.get("coin")))
    current = (
        raw_current
        if type(raw_current) is int and raw_current >= 0
        else (
            current_drumsticks
            if type(current_drumsticks) is int and current_drumsticks >= 0
            else None
        )
    )
    if response.is_success and data.get("success") is True:
        gain = data.get("gain", data.get("amount"))
        if type(gain) is int and gain >= 0:
            if type(raw_current) is int and raw_current >= 0:
                return "success", f"签到成功，获得 {gain} 个鸡腿，当前共有 {raw_current} 个鸡腿。"
            if current is not None:
                return (
                    "success",
                    f"签到成功，获得 {gain} 个鸡腿，当前共有 {current + gain} 个鸡腿。",
                )
            return "success", f"签到成功，获得 {gain} 个鸡腿。"
        if current is not None:
            return "success", f"签到成功，当前共有 {current} 个鸡腿。"
        return "success", "签到成功。"
    # NodeSeek can return HTTP 500 when another client already signed in today.
    if any(text in message for text in ("已完成签到", "已经签到", "已签到")):
        if current is not None:
            return "already", f"当日已签到，当前共有 {current} 个鸡腿。"
        return "already", "当日已签到。"
    needs_login = "USER NOT FOUND" in message.upper() or any(
        text in message for text in ("未登录", "请先登录", "请登录")
    )
    if response.status_code == 401 or response.is_redirect or needs_login:
        return "login_required", "NodeSeek 登录会话已失效，请重新登录或更新 Cookie。"
    return "error", f"NodeSeek 未确认签到（HTTP {response.status_code}），可手动重试。"


def probe_nodeseek_access(
    settings: NodeSeekRequestSettings,
    *,
    mode: RequestMode | None = None,
    target: Literal["nodeseek", "baseline"] = "nodeseek",
    lock_dir: Path | None = None,
) -> dict:
    """Test target reachability using the submitted request parameters without mutating accounts."""
    targets = {
        "nodeseek": ("NodeSeek 官网", ORIGIN + "/", HOST),
        "baseline": ("公共 HTTPS 基准（example.com）", BASELINE_URL, "example.com"),
    }
    if target not in targets:
        raise ValueError("请选择支持的测试目标")
    target_name, url, expected_host = targets[target]
    selected_mode = mode or settings.mode
    started = time.monotonic()

    status_code = 0
    final_url = url
    body = ""
    headers: dict[str, str] = {}
    library_version = ""

    if selected_mode == "requests":
        try:
            with httpx.Client(timeout=httpx.Timeout(15.0, connect=10.0)) as client:
                resp = client.get(url, headers=BROWSER_HEADERS, follow_redirects=True)
            status_code = resp.status_code
            final_url = str(resp.url)
            body = resp.text
            headers = {k.lower(): v for k, v in resp.headers.items()}
        except httpx.RequestError as exc:
            raise RequestServiceError(
                f"普通 HTTPS 访问 {target_name} 失败：{type(exc).__name__}"
            ) from None
    elif selected_mode == "cloudscraper":
        try:
            from importlib.metadata import version

            import cloudscraper
            import requests as std_requests
            from cloudscraper.exceptions import CloudflareException
        except ImportError:
            raise RequestServiceError("cloudscraper 依赖未安装或不完整，请更新依赖后重试") from None
        library_version = version("cloudscraper")
        opts = settings.cloudscraper
        try:
            with cloudscraper.create_scraper(
                interpreter="native",
                delay=opts.challenge_delay_seconds,
                solveDepth=1,
                doubleDown=False,
                debug=False,
            ) as scraper:
                resp = scraper.get(
                    url,
                    headers=BROWSER_HEADERS,
                    timeout=(opts.connect_timeout_seconds, opts.read_timeout_seconds),
                    allow_redirects=True,
                )
            status_code = resp.status_code
            final_url = str(resp.url)
            body = resp.text
            headers = {k.lower(): v for k, v in resp.headers.items()}
        except CloudflareException:
            raise ValueError(
                f"{target_name} 的 Cloudflare 验证未通过或不受 cloudscraper 支持，"
                "请尝试 FlareSolverr"
            ) from None
        except std_requests.Timeout:
            raise RequestServiceError(
                f"cloudscraper 访问 {target_name} 超时，请检查服务器网络"
            ) from None
        except std_requests.RequestException:
            raise RequestServiceError(
                f"cloudscraper 访问 {target_name} 失败，请检查 DNS 和网络"
            ) from None
    elif selected_mode == "flaresolverr":
        opts = settings.flaresolverr
        session_id = ""
        try:
            with browser_request_slot(lock_dir, wait=False):
                check_browser_memory(opts.url)
                session_id = _flaresolverr_session_create(opts)
                solution = _flaresolverr_request(options := opts, url, session_id=session_id)
                _ = options
            status_code = int(solution["status"])
            final_url = str(solution["url"])
            body = str(solution["response"])
            raw_headers = (
                solution.get("headers") if isinstance(solution.get("headers"), dict) else {}
            )
            headers = {str(k).lower(): str(v) for k, v in raw_headers.items()}
        except _FlareChallengeError as exc:
            raise ValueError(str(exc)) from None
        finally:
            if session_id:
                _flaresolverr_session_destroy(opts, session_id)
    else:
        raise ValueError("不支持的测试请求方式")

    elapsed_ms = round((time.monotonic() - started) * 1000)
    probe_hx = httpx.Response(status_code, headers=headers, text=body)
    blocked = blocked_response(probe_hx)
    cf_ray = _cf_ray(headers)
    title = extract_title(body)
    actual_host = (urlsplit(final_url).hostname or "").casefold()
    host_ok = actual_host == expected_host
    ok = blocked is None and 200 <= status_code < 300 and host_ok

    result: dict[str, object] = {
        "ok": ok,
        "mode": selected_mode,
        "target": target,
        "target_name": target_name,
        "url": final_url,
        "status_code": status_code,
        "response_bytes": len(body.encode("utf-8", errors="ignore")),
        "elapsed_ms": elapsed_ms,
        "title": title,
        "cf_blocked": blocked is not None and blocked[0] == "blocked",
        "cf_ray": cf_ray,
        "library_version": library_version,
        "message": (
            f"访问成功（HTTP {status_code} · 耗时 {elapsed_ms} ms）"
            if ok
            else (blocked[1] if blocked else f"访问异常（HTTP {status_code}）")
        ),
    }
    if os.name != "nt":
        try:
            import resource

            result["peak_memory_mb"] = round(
                resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, 1
            )
        except Exception:
            pass
    return result


class NodeSeekAccounts:
    def __init__(self, directory: Path, *, on_notify=None):
        directory.mkdir(parents=True, exist_ok=True)
        self.path = directory / "nodeseek.json"
        self.settings_path = directory / "nodeseek-settings.json"
        self.lock = FileLock(str(directory / "nodeseek.lock"), mode=0o600, timeout=2)
        self.on_notify = on_notify

    def _records(self) -> dict[str, SavedAccount]:
        if not self.path.is_file():
            return {}
        try:
            return ACCOUNT_RECORDS.validate_json(self.path.read_bytes())
        except ValidationError:
            raise RuntimeError("NodeSeek 账号文件格式无效") from None

    def _write(self, records: dict[str, SavedAccount]) -> None:
        atomic_write(self.path, ACCOUNT_RECORDS.dump_json(records, indent=2).decode())

    def _read_settings(self) -> NodeSeekRequestSettings:
        if not self.settings_path.is_file():
            return NodeSeekRequestSettings()
        try:
            return NodeSeekRequestSettings.model_validate_json(self.settings_path.read_bytes())
        except ValidationError:
            raise RuntimeError("NodeSeek 请求配置文件格式无效") from None

    def get_settings(self) -> NodeSeekRequestSettings:
        with self.lock:
            return self._read_settings()

    def save_settings(self, settings: NodeSeekRequestSettings) -> NodeSeekRequestSettings:
        with self.lock:
            atomic_write(self.settings_path, settings.model_dump_json(indent=2))
            return settings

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
                account_name = records[account_id].name
                self._write(records)
            append_runtime_event(
                self.path.parent,
                "nodeseek",
                "INFO",
                f"账号「{account_name}」已完成服务器浏览器登录",
            )

    def run(self, account_id: str, *, scheduled: bool = False) -> Attendance | None:
        with self._account_lock(account_id):
            now = datetime.now(SITE_ZONE)
            with self.lock:
                records = self._records()
                settings = self._read_settings()
                account = records.get(account_id)
                if account is None:
                    if scheduled:
                        return None
                    raise ValueError("NodeSeek 账号不存在，请刷新列表")
                last = account.last
                attempted_today = last is not None and last.attempted_at.date() == now.date()
                if scheduled:
                    due = account.enabled and now.time() >= dt_time(*time_parts(account.at))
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

                status, message = browser_attendance(
                    self._profile(account_id),
                    account.mode,
                    timeout_seconds=settings.browser.timeout_seconds,
                    wait_seconds=settings.browser.wait_seconds,
                    disable_media=settings.browser.disable_media,
                )
            else:
                status, message = submit_attendance(
                    account, settings, lock_dir=self.path.parent
                )
            last = Attendance(attempted_at=now, status=status, message=message)
            with self.lock:
                records = self._records()
                records[account_id].last = last
                if status in {"blocked", "login_required"}:
                    records[account_id].browser_ready = False
                self._write(records)
            trigger_label = "定时签到" if scheduled else "手动签到"
            log_level = (
                "INFO"
                if status in COMPLETED
                else ("WARNING" if status == "blocked" else "ERROR")
            )
            append_runtime_event(
                self.path.parent,
                "nodeseek",
                log_level,
                f"账号「{account.name}」{trigger_label}（{status}）：{message}",
            )
            if self.on_notify and settings.notify_on != "off":
                if settings.notify_on == "all" or status not in COMPLETED:
                    try:
                        self.on_notify(account.name, last)
                    except Exception:
                        log.warning("NodeSeek 签到通知发送失败")
                        append_runtime_event(
                            self.path.parent,
                            "nodeseek",
                            "WARNING",
                            f"账号「{account.name}」签到完成，但 Telegram 通知发送失败",
                        )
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


def browser_environment_status() -> dict:
    """Inspect local browser and Cloudflare helper readiness without executing browsers."""
    from importlib.util import find_spec

    from tg_butler.nodeseek_browser import NOVNC

    checks = {
        "chromium": shutil.which("chromium") is not None,
        "xvfb_run": shutil.which("xvfb-run") is not None,
        "x11vnc": shutil.which("x11vnc") is not None,
        "websockify": shutil.which("websockify") is not None,
        "tigervncpasswd": shutil.which("tigervncpasswd") is not None,
        "novnc": NOVNC.is_dir(),
        "playwright": find_spec("playwright") is not None,
        "cloudscraper": find_spec("cloudscraper") is not None,
    }
    labels = {
        "chromium": "Chromium",
        "xvfb_run": "xvfb-run",
        "x11vnc": "x11vnc",
        "websockify": "websockify",
        "tigervncpasswd": "tigervncpasswd",
        "novnc": "noVNC (/usr/share/novnc)",
        "playwright": "Playwright",
        "cloudscraper": "cloudscraper",
    }
    checkin_keys = ("chromium", "xvfb_run", "playwright")
    login_keys = (
        "chromium",
        "xvfb_run",
        "x11vnc",
        "websockify",
        "tigervncpasswd",
        "novnc",
        "playwright",
    )
    missing_checkin = [labels[k] for k in checkin_keys if not checks[k]]
    missing_login = [labels[k] for k in login_keys if not checks[k]]
    return {
        "checks": checks,
        "browser_checkin_ready": not missing_checkin,
        "browser_login_ready": not missing_login,
        "cloudscraper_ready": checks["cloudscraper"],
        "missing_checkin": missing_checkin,
        "missing_login": missing_login,
    }
