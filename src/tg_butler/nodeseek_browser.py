"""Use isolated Chromium profiles for NodeSeek on a Debian server."""

from __future__ import annotations

import json
import os
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import time
from contextlib import contextmanager, suppress
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx

from tg_butler.menu import atomic_write
from tg_butler.nodeseek import ORIGIN, Status, attendance_response, blocked_response

LOGIN_PAGE = ORIGIN + "/signIn.html"
NOVNC_PORT = 15900
VNC_PORT = 15901
NOVNC = Path("/usr/share/novnc")


def _command(program: str) -> str:
    binary = shutil.which(program)
    if binary is None:
        raise RuntimeError(f"NodeSeek 浏览器缺少 {program}，请安装 README 中列出的依赖。")
    return binary


def _worker_command(action: str, profile: Path, *args: str) -> list[str]:
    return [
        _command("xvfb-run"),
        "-a",
        "--server-args=-screen 0 1366x900x24",
        sys.executable,
        "-m",
        "tg_butler.nodeseek_browser",
        action,
        str(profile),
        *args,
    ]


def _run_worker(
    action: str, profile: Path, *args: str, interactive: bool = False
) -> subprocess.CompletedProcess:
    command = _worker_command(action, profile, *args)
    with subprocess.Popen(
        command,
        stdin=subprocess.DEVNULL,
        stdout=None if interactive else subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        start_new_session=True,
    ) as worker:
        try:
            output, _ = worker.communicate(timeout=660 if interactive else 45)
        except BaseException:
            with suppress(ProcessLookupError):
                os.killpg(worker.pid, signal.SIGTERM)
            try:
                worker.wait(timeout=4)
            except subprocess.TimeoutExpired:
                with suppress(ProcessLookupError):
                    os.killpg(worker.pid, signal.SIGKILL)
                worker.wait()
            raise
        return subprocess.CompletedProcess(command, worker.returncode, output)


def login_in_browser(profile: Path) -> None:
    result = _run_worker("login", profile, interactive=True)
    if result.returncode != 0:
        raise RuntimeError("NodeSeek 浏览器登录未完成，请检查上方提示后重试。")


def browser_attendance(profile: Path, mode: str) -> tuple[Status, str]:
    try:
        result = _run_worker("attend", profile, mode)
        if result.returncode == 0:
            status, message = json.loads(result.stdout)
            return status, message
    except (OSError, RuntimeError, subprocess.TimeoutExpired, ValueError):
        pass
    return "error", "NodeSeek 浏览器启动或连接失败，请检查浏览器依赖后手动重试。"


@contextmanager
def _process(args: list[str]):
    with subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as process:
        try:
            yield process
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=4)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()


def _listening(port: int) -> bool:
    with socket.socket() as sock:
        sock.settimeout(0.2)
        return sock.connect_ex(("127.0.0.1", port)) == 0


def _wait_until_listening(process: subprocess.Popen, port: int) -> None:
    deadline = time.monotonic() + 5
    while process.poll() is None and time.monotonic() < deadline:
        if _listening(port):
            return
        time.sleep(0.1)
    raise RuntimeError(f"NodeSeek 远程浏览器无法打开本机端口 {port}。")


def _profile_preferences(profile: Path) -> None:
    path = profile / "Default" / "Preferences"
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    prefs = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    prefs["credentials_enable_service"] = False
    prefs.setdefault("profile", {})["password_manager_enabled"] = False
    # Chromium can retain a session cookie when restoring the previous session.
    prefs.setdefault("session", {})["restore_on_startup"] = 1
    atomic_write(path, json.dumps(prefs))


def _interactive_login(profile: Path) -> None:
    chromium = _command("chromium")
    x11vnc = _command("x11vnc")
    websockify = _command("websockify")
    vncpasswd = _command("tigervncpasswd")
    if find_spec("playwright") is None:
        raise RuntimeError("NodeSeek 浏览器缺少 Playwright，请安装 nodeseek-browser 依赖。")
    if not NOVNC.is_dir():
        raise RuntimeError("NodeSeek 浏览器缺少 noVNC，请安装 novnc。")
    if _listening(NOVNC_PORT) or _listening(VNC_PORT):
        raise RuntimeError("NodeSeek 登录端口已在使用，请退出另一个登录窗口。")
    _profile_preferences(profile)
    with TemporaryDirectory(prefix="nodeseek-login-") as directory:
        password = secrets.token_urlsafe(6)
        secret = Path(directory) / "vnc-password"
        with secret.open("wb") as handle:
            subprocess.run(
                [vncpasswd, "-f"],
                input=(password + "\n").encode(),
                stdout=handle,
                stderr=subprocess.DEVNULL,
                check=True,
                timeout=5,
            )
        vnc = [
            x11vnc, "-norc", "-localhost", "-listen", "127.0.0.1", "-forever",
            "-rfbport", str(VNC_PORT), "-rfbauth", str(secret),
        ]
        proxy = [
            websockify, f"--web={NOVNC}", f"127.0.0.1:{NOVNC_PORT}", f"127.0.0.1:{VNC_PORT}"
        ]
        chrome = [
            chromium, f"--user-data-dir={profile}", "--no-first-run", "--no-default-browser-check",
            "--disable-background-mode", "--window-size=1280,840", LOGIN_PAGE,
        ]
        with _process(vnc) as framebuffer, _process(proxy) as gateway, _process(chrome) as browser:
            _wait_until_listening(framebuffer, VNC_PORT)
            _wait_until_listening(gateway, NOVNC_PORT)
            url = f"http://127.0.0.1:{NOVNC_PORT}/vnc.html?autoconnect=1&resize=scale"
            print(f"打开 {url}", flush=True)
            print(f"本次远程浏览器连接密码：{password}", flush=True)
            print("在 NodeSeek 官网完成登录，然后关闭 Chromium 窗口（Ctrl+Shift+W）。", flush=True)
            if browser.wait(timeout=600) != 0:
                raise RuntimeError("Chromium 意外退出，请重新打开登录窗口。")
    with _context(profile) as context:
        if not _logged_in(context):
            raise RuntimeError("浏览器中没有 NodeSeek 登录会话，请在官网完成登录后重试。")


@contextmanager
def _context(profile: Path):
    from playwright.sync_api import sync_playwright

    with sync_playwright() as playwright:
        context = playwright.chromium.launch_persistent_context(
            profile,
            executable_path=_command("chromium"),
            headless=False,
            chromium_sandbox=True,
            args=["--restore-last-session"],
            timeout=12000,
        )
        try:
            yield context
        finally:
            context.close()


def _logged_in(context) -> bool:
    return any(
        cookie["name"] in {"session", "token"} and cookie["value"]
        for cookie in context.cookies([ORIGIN])
    )


def _browser_checkin(profile: Path, mode: str) -> tuple[Status, str]:
    with _context(profile) as context:
        if not _logged_in(context):
            return "login_required", "NodeSeek 登录会话已失效，请重新打开浏览器登录。"
        page = context.pages[0] if context.pages else context.new_page()
        response = page.goto(ORIGIN + "/", wait_until="domcontentloaded", timeout=14000)
        if response is None or not page.url.startswith(ORIGIN + "/"):
            return "error", "NodeSeek 页面未加载，请在浏览器检查连接。"
        landing = httpx.Response(response.status, headers=response.headers)
        if blocked := blocked_response(landing):
            return blocked
        if not landing.is_success:
            return "error", f"NodeSeek 页面加载失败（HTTP {response.status}）。"
        result = page.evaluate(
            """async ({origin, random}) => {
                if (location.origin !== origin) throw Error("NodeSeek origin changed");
                const res = await fetch("/api/attendance?random=" + random, {
                    method: "POST",
                    credentials: "same-origin",
                    redirect: "manual",
                    signal: AbortSignal.timeout(10000),
                    headers: {"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"}
                });
                return {
                    status: res.type === "opaqueredirect" ? 302 : res.status,
                    headers: {
                        "cf-mitigated": res.headers.get("cf-mitigated") || "",
                        "cf-ray": res.headers.get("cf-ray") || ""
                    },
                    text: await res.text()
                };
            }""",
            {"origin": ORIGIN, "random": mode == "random"},
        )
        return attendance_response(
            httpx.Response(result["status"], headers=result["headers"], text=result["text"])
        )


def main() -> None:
    action, profile, *args = sys.argv[1:]
    try:
        if action == "login":
            _interactive_login(Path(profile))
            print("NodeSeek 浏览器会话已保存。", flush=True)
        else:
            print(json.dumps(_browser_checkin(Path(profile), *args)))
    except (RuntimeError, ImportError, subprocess.TimeoutExpired) as exc:
        if action == "login":
            message = (
                str(exc) if type(exc) is RuntimeError else "浏览器依赖缺失或登录窗口已超时。"
            )
            print(message, flush=True)
        raise SystemExit(1) from None
    except Exception:
        if action == "login":
            print("NodeSeek 浏览器启动失败，请检查依赖和 Chromium 沙箱。", flush=True)
        raise SystemExit(1) from None


if __name__ == "__main__":
    os.umask(0o077)
    main()
