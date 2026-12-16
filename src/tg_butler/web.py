from __future__ import annotations

import argparse
import getpass
import hashlib
import json
import os
import secrets
import socket
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime, timedelta
from functools import wraps
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from dotenv import dotenv_values
from filelock import Timeout
from flask import Flask, jsonify, make_response, render_template, request, send_file, session
from pydantic import ValidationError
from waitress import serve

from tg_butler.admin import AdminStore, web_options
from tg_butler.config import NotificationCredentials, Settings, load_settings
from tg_butler.media_log import read_media_log_lines, read_media_runtime
from tg_butler.menu import configuration_lock, save_credentials, save_settings
from tg_butler.nodeseek import (
    COMPLETED as NODESEEK_COMPLETED,
)
from tg_butler.nodeseek import (
    AccountSettings,
    NodeSeekAccounts,
    NodeSeekRequestSettings,
    RequestServiceError,
    browser_environment_status,
    flaresolverr_health,
    probe_nodeseek_access,
)
from tg_butler.runtime_log import append_runtime_event
from tg_butler.runtime_status import StatusContext, collect_runtime_overview
from tg_butler.store import Store
from tg_butler.summary import check_connection, list_models, send_test_daily
from tg_butler.web_telegram import TelegramGateway

AI_MODELS_CACHE_TTL = 900.0
MAX_AI_MODELS_CACHE = 32

SECRET_FIELDS = {
    "TG_API_HASH",
    "TG_BOT_TOKEN",
    "TG_MONITOR_BOT_TOKEN",
    "TG_REPORT_BOT_TOKEN",
    "TG_MEDIA_BOT_TOKEN",
    "SUMMARY_API_KEY",
}
SECTIONS = {
    "application": {"TG_API_ID", "TG_API_HASH"},
    "notification": {
        "TG_BOT_TOKEN",
        "TG_NOTIFY_CHAT_ID",
        "TG_MONITOR_BOT_TOKEN",
        "TG_MONITOR_NOTIFY_CHAT_ID",
        "TG_REPORT_BOT_TOKEN",
        "TG_REPORT_NOTIFY_CHAT_ID",
        "TG_MEDIA_BOT_TOKEN",
        "TG_MEDIA_NOTIFY_CHAT_ID",
    },
    "monitor": {"TG_MONITOR_BOT_TOKEN", "TG_MONITOR_NOTIFY_CHAT_ID"},
    "report": {"TG_REPORT_BOT_TOKEN", "TG_REPORT_NOTIFY_CHAT_ID"},
    "media": {"TG_MEDIA_BOT_TOKEN", "TG_MEDIA_NOTIFY_CHAT_ID"},
    "ai": {"SUMMARY_API_KEY"},
}


def system_control(action: str, stdin_data: str | None = None) -> str:
    allowed = {
        "status",
        "start",
        "stop",
        "restart",
        "logs",
        "media-status",
        "drive-rules-get",
        "drive-rules-save",
        "drive-rules-run",
        "ssh-info",
        "update",
    }
    if action not in allowed:
        raise ValueError("不支持的服务操作")
    if os.environ.get("TG_BUTLER_CONTROL_MODE") == "supervisor":
        if action == "update":
            raise ValueError("Docker 部署请在宿主机执行 docker compose up -d --build 更新")
        command = ["/usr/local/bin/tg-butler-control", action]
    else:
        command = ["sudo", "-n", "/usr/local/libexec/tg-butler-control", action]
    result = subprocess.run(
        command,
        input=stdin_data,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        if detail:
            raise ValueError(f"服务操作失败：{detail[-1000:]}")
        raise ValueError("服务操作失败，请运行 deploy/setup-web.sh 检查网页管理服务的安装和授权")
    if action in {"media-status", "drive-rules-get", "drive-rules-save", "drive-rules-run"}:
        return result.stdout[-262144:]
    return result.stdout[-20000:]


def create_app(config: Path, *, control=system_control) -> Flask:
    config = config.resolve()
    root = config.parent
    admin = AdminStore(root)
    admin.initialize_default()
    options = web_options(root)
    app = Flask(__name__)
    app.config.update(
        SECRET_KEY=admin.secret(),
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Strict",
        SESSION_COOKIE_SECURE=options["secure_cookie"],
        PERMANENT_SESSION_LIFETIME=timedelta(hours=8),
        MAX_CONTENT_LENGTH=50 * 1024 * 1024,
    )
    gateway = TelegramGateway(config, control)
    app.extensions["admin_store"] = admin
    app.extensions["telegram_gateway"] = gateway

    ai_cache_lock = threading.Lock()
    ai_models_cache: dict[tuple[str, str], tuple[float, float, list[str]]] = {}

    def prune_ai_cache_locked(now: float) -> None:
        expired = [k for k, v in ai_models_cache.items() if now - v[0] >= AI_MODELS_CACHE_TTL]
        for key in expired:
            ai_models_cache.pop(key, None)

    def clear_ai_cache() -> None:
        with ai_cache_lock:
            ai_models_cache.clear()

    def ai_cache_count() -> int:
        with ai_cache_lock:
            prune_ai_cache_locked(time.monotonic())
            return len(ai_models_cache)

    static_root = Path(__file__).resolve().parent / "static"

    def asset_version(filename: str) -> str:
        target = static_root / filename
        if not target.is_file():
            return "1"
        return hashlib.sha256(target.read_bytes()).hexdigest()[:12]

    asset_versions = {
        "css": asset_version("app.css"),
        "js": asset_version("app.js"),
    }

    from tg_butler.backup import backup_dir, create_backup, prune_backups, read_schedule

    def notify_nodeseek(account_name: str, result) -> None:
        env_values = dotenv_values(root / ".env")
        token = str(
            env_values.get("TG_MONITOR_BOT_TOKEN") or env_values.get("TG_BOT_TOKEN") or ""
        ).strip()
        chat_id = str(
            env_values.get("TG_MONITOR_NOTIFY_CHAT_ID") or env_values.get("TG_NOTIFY_CHAT_ID") or ""
        ).strip()
        if not token or not chat_id or token.startswith("replace_with_"):
            return
        icon = "✅" if result.status in NODESEEK_COMPLETED else "⚠️"
        text = f"{icon} NodeSeek 签到通知（{account_name}）\n{result.message}"
        import httpx

        httpx.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={
                "chat_id": chat_id,
                "text": text,
                "link_preview_options": {"is_disabled": True},
            },
            timeout=15,
        )

    web_scheduler = BackgroundScheduler(timezone="UTC")
    app.extensions["web_scheduler"] = web_scheduler
    nodeseek = NodeSeekAccounts(root / "data", on_notify=notify_nodeseek)
    web_scheduler.add_job(
        nodeseek.run_due,
        "interval",
        minutes=1,
        next_run_time=datetime.now(UTC),
        id="nodeseek-attendance",
        coalesce=True,
        max_instances=1,
    )

    def configure_backup_job(schedule: dict) -> None:
        if schedule["enabled"]:
            web_scheduler.add_job(
                create_backup,
                CronTrigger(
                    hour=int(schedule["at"][:2]),
                    minute=int(schedule["at"][3:]),
                    timezone=load_settings(config).timezone,
                ),
                args=[root, config],
                id="daily-backup",
                replace_existing=True,
                coalesce=True,
                max_instances=1,
                misfire_grace_time=86400,
            )
        elif web_scheduler.get_job("daily-backup"):
            web_scheduler.remove_job("daily-backup")

    initial_schedule = read_schedule(root)
    if config.is_file():
        configure_backup_job(initial_schedule)
        if (root / "data" / "backups").is_dir():
            prune_backups(root)

    def csrf():
        if "csrf" not in session:
            session["csrf"] = secrets.token_hex(32)
        return session["csrf"]

    def authenticated():
        account = admin.get()
        return account and secrets.compare_digest(session.get("revision", ""), account["revision"])

    def protected(function):
        @wraps(function)
        def wrapped(*args, **kwargs):
            if not authenticated():
                return jsonify(error="请先登录管理员账号"), 401
            return function(*args, **kwargs)

        return wrapped

    @app.before_request
    def protect_writes():
        if request.method in {"POST", "PUT", "DELETE", "PATCH"}:
            if not secrets.compare_digest(
                session.get("csrf", "").encode(), request.headers.get("X-CSRF-Token", "").encode()
            ) or not session.get("csrf"):
                return jsonify(error="页面验证已失效，请刷新页面重试"), 403
            if not request.is_json and request.endpoint != "import_backup":
                return jsonify(error="请使用 JSON 请求"), 415

    @app.after_request
    def headers(response):
        if request.path.startswith("/static/"):
            cache_control = (
                "public, max-age=31536000, immutable"
                if request.args.get("v")
                else "public, max-age=3600, must-revalidate"
            )
        else:
            cache_control = "no-store"
        response.headers.update(
            {
                "Cache-Control": cache_control,
                "X-Content-Type-Options": "nosniff",
                "X-Frame-Options": "DENY",
                "Referrer-Policy": "no-referrer",
                "Content-Security-Policy": "default-src 'self'; script-src 'self'; "
                "style-src 'self'; "
                "frame-ancestors 'none'; base-uri 'self'; form-action 'self'",
            }
        )
        return response

    @app.errorhandler(Exception)
    def error(exc):
        from werkzeug.exceptions import HTTPException

        if isinstance(exc, HTTPException):
            return jsonify(error=exc.description), exc.code
        if isinstance(exc, ValidationError):
            locations = [
                ".".join(map(str, item["loc"])) or "配置"
                for item in exc.errors(include_input=False)
            ]
            return jsonify(error="请检查填写格式：" + "、".join(locations)), 400
        if isinstance(exc, (ValueError, RequestServiceError)):
            return jsonify(error=str(exc)), 400
        if isinstance(exc, Timeout):
            return jsonify(error="其他管理操作正在执行，请稍后重试"), 409
        # Never serialize network exceptions or Telegram request bodies/passwords.
        app.logger.warning("Web action failed (%s)", type(exc).__name__)
        return jsonify(error=f"操作失败（{type(exc).__name__}），请检查配置与连接后重试"), 500

    @app.get("/")
    def index():
        return render_template(
            "index.html",
            backup_dir=backup_dir(root),
            docker_mode=os.environ.get("TG_BUTLER_CONTROL_MODE") == "supervisor",
            asset_versions=asset_versions,
        )

    @app.get("/api/session")
    def session_info():
        account = admin.get()
        return jsonify(
            csrf=csrf(),
            authenticated=bool(authenticated()),
            initialized=bool(account),
            username=account["username"] if authenticated() else "",
        )

    @app.post("/api/login")
    def login():
        if not admin.allow_attempt(request.remote_addr or "unknown"):
            return jsonify(error="登录尝试过多，请 15 分钟后再试"), 429
        data = request.get_json()
        account = admin.verify(str(data.get("username", "")), str(data.get("password", "")))
        if not account:
            return jsonify(
                error="用户名或密码错误；忘记密码可在 bu → 1 网页后台 → 2 管理员账户 重置"
            ), 401
        session.clear()
        session.update(revision=account["revision"])
        session.permanent = True
        return jsonify(csrf=csrf(), username=account["username"])

    @app.post("/api/logout")
    @protected
    def logout():
        session.clear()
        return jsonify(ok=True)

    @app.post("/api/admin")
    @protected
    def change_admin():
        data = request.get_json()
        account = admin.get()
        if not admin.allow_attempt("admin-change:" + (request.remote_addr or "unknown")):
            return jsonify(error="验证尝试过多，请稍后再试"), 429
        if not admin.verify(account["username"], str(data.get("current_password", ""))):
            return jsonify(error="当前管理员密码错误"), 403
        admin.set(str(data.get("username", "")), str(data.get("password", "")))
        session.clear()
        return jsonify(message="管理员已修改，全部登录会话已失效，请重新登录。")

    def read_config():
        data = yaml.safe_load(config.read_text(encoding="utf-8")) or {}
        Settings.model_validate(data)
        return data

    def revision():
        return hashlib.sha256(config.read_bytes()).hexdigest()

    def log_web_event(module: str, level: str, message: str) -> None:
        try:
            settings = load_settings(config)
            data_dir = settings.data_dir
            tz_name = settings.timezone
        except Exception:
            data_dir = root / "data"
            tz_name = "Asia/Shanghai"
        append_runtime_event(data_dir, module, level, message, timezone_name=tz_name)

    def _read_media_lines_zh(data_dir: Path, limit: int = 160) -> list[str]:
        raw_lines = read_media_log_lines(data_dir, limit=limit)
        lines = []
        for ln in reversed(raw_lines):
            ln = (
                ln.replace("] [INFO] ", "] [信息] ")
                .replace("] [WARNING] ", "] [警告] ")
                .replace("] [ERROR] ", "] [错误] ")
            )
            lines.append(ln)
        return lines

    def _collect_host_status() -> tuple[dict, str]:
        docker_mode = os.environ.get("TG_BUTLER_CONTROL_MODE") == "supervisor"
        if docker_mode:
            logs_dict = {}
            try:
                raw_logs = control("logs").strip()
                if raw_logs:
                    logs_dict["tg_butler_journal"] = "\n".join(reversed(raw_logs.splitlines()))
            except Exception:
                pass
            return {"tg_butler_service": control("status").strip(), "logs": logs_dict}, ""
        try:
            raw = control("media-status").strip()
            if raw:
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    return parsed, ""
        except Exception as exc:
            return {}, str(exc)
        return {}, ""

    def apply_saved_changes() -> str:
        """Reload saved settings without starting a deliberately stopped service."""
        if control("status").strip() != "active":
            return "任务服务当前未运行，保存的修改将在下次启动时生效。"
        try:
            control("restart")
        except (ValueError, OSError, subprocess.TimeoutExpired):
            return "任务服务自动重启失败，请检查概览中的服务状态与日志。"
        return "任务服务已自动重启，保存的修改已生效。"

    @app.get("/api/state")
    @protected
    def state():
        with configuration_lock(config):
            data = read_config()
            version = revision()
            values = dotenv_values(root / ".env")
        visible = {
            key: value
            for key, value in values.items()
            if key
            in {
                "TG_API_ID",
                "TG_NOTIFY_CHAT_ID",
                "TG_MONITOR_NOTIFY_CHAT_ID",
                "TG_REPORT_NOTIFY_CHAT_ID",
                "TG_MEDIA_NOTIFY_CHAT_ID",
            }
        }
        configured = {
            key: bool(values.get(key)) and not str(values[key]).startswith("replace_with_")
            for key in SECRET_FIELDS
        }
        for role in ("MONITOR", "REPORT"):
            if not configured[f"TG_{role}_BOT_TOKEN"]:
                configured[f"TG_{role}_BOT_TOKEN"] = configured["TG_BOT_TOKEN"]
        settings = load_settings(config)
        data.setdefault("accounts", [account.model_dump() for account in settings.accounts])
        store = Store(settings.data_dir / "butler.sqlite3")
        try:
            runs = store.runs()
        finally:
            store.close()
        return jsonify(
            config=data,
            accounts=[
                {
                    "id": account.id,
                    "authorized": (
                        settings.data_dir / "user.session"
                        if account.id == "default"
                        else settings.data_dir / "accounts" / f"{account.id}.session"
                    ).is_file(),
                }
                for account in settings.accounts
            ],
            revision=version,
            credentials=visible,
            configured=configured,
            service=control("status").strip(),
            runs=runs,
        )

    @app.post("/api/config")
    @protected
    def update_config():
        body = request.get_json()
        with configuration_lock(config):
            if body.get("revision") != revision():
                return jsonify(error="配置已被其他页面或菜单修改，请刷新后重试"), 409
            old = read_config()
            new = body.get("config")
            if not isinstance(new, dict) or new.get("data_dir", "data") != old.get(
                "data_dir", "data"
            ):
                raise ValueError("网页不能修改数据目录")
            save_settings(config, new, locked=True)
        configure_backup_job(read_schedule(root))
        result_msg = apply_saved_changes()
        log_web_event("core", "INFO", "网页后台已保存配置并触发同步")
        return jsonify(message="配置已保存。" + result_msg)

    @app.post("/api/credentials/<section>")
    @protected
    def update_credentials(section):
        if section not in SECTIONS:
            raise ValueError("无效凭据类别")
        supplied = request.get_json()
        with configuration_lock(config):
            existing = dotenv_values(root / ".env")
            values = {}
            for key in SECTIONS[section]:
                value = str(supplied.get(key, ""))
                # Empty secret means preserve; explicit flag permits clearing AI key.
                if key in SECRET_FIELDS and not value:
                    value = existing.get(key) or ""
                values[key] = value
            if section == "ai" and supplied.get("clear_key") is True:
                values["SUMMARY_API_KEY"] = ""
            elif section == "media":
                if supplied.get("clear_media") is True:
                    values["TG_MEDIA_BOT_TOKEN"] = ""
                    values["TG_MEDIA_NOTIFY_CHAT_ID"] = ""
                elif not values.get("TG_MEDIA_BOT_TOKEN") and not values.get(
                    "TG_MEDIA_NOTIFY_CHAT_ID"
                ):
                    raise ValueError(
                        "请填写 Bot Token 和管理员用户 ID；如需清除请点击「清空专属机器人」。"
                    )
            save_credentials(root / ".env", values, section, locked=True)
        if section == "application":
            gateway.clear_cache()
        elif section == "ai":
            clear_ai_cache()
        section_names = {
            "application": "Telegram 应用凭据",
            "notification": "通知机器人凭据",
            "monitor": "关注-日报机器人凭据",
            "report": "自定义机器人凭据",
            "media": "专属媒体机器人凭据",
            "ai": "AI 服务密钥",
        }
        log_web_event("core", "INFO", f"已更新{section_names.get(section, section)}")
        return jsonify(message="凭据已保存。" + apply_saved_changes() + "密钥不会回传至浏览器。")

    @app.post("/api/service/<action>")
    @protected
    def service(action):
        if action not in {"start", "stop", "restart", "logs"}:
            raise ValueError("无效服务操作")
        output = control(action)
        if action in {"start", "stop", "restart"}:
            action_zh = {"start": "启动", "stop": "停止", "restart": "重启"}[action]
            log_web_event("core", "INFO", f"网页后台执行了任务服务{action_zh}操作")
        return jsonify(message=output or "服务操作已提交，请查看服务状态与日志。")

    @app.get("/api/nodeseek")
    @protected
    def nodeseek_accounts():
        return jsonify(accounts=nodeseek.list())

    @app.get("/api/nodeseek/settings")
    @protected
    def get_nodeseek_settings():
        return jsonify(
            settings=nodeseek.get_settings().model_dump(mode="json"),
            environment=browser_environment_status(),
        )

    ssh_info_lock = threading.Lock()
    ssh_info_cache: dict[str, object] = {"expires": 0.0, "data": None}

    @app.get("/api/nodeseek/ssh-info")
    @protected
    def get_nodeseek_ssh_info():
        now = time.monotonic()
        with ssh_info_lock:
            cached = ssh_info_cache["data"] if now < float(ssh_info_cache["expires"]) else None
        if cached is None:
            detected: dict[str, object] = {
                "port": 22,
                "user": "root",
                "public_ip": "",
                "hostname": socket.gethostname(),
            }
            if os.environ.get("TG_BUTLER_CONTROL_MODE") != "supervisor":
                try:
                    raw = control("ssh-info").strip()
                    parsed_info = json.loads(raw) if raw else None
                    if isinstance(parsed_info, dict):
                        port_val = parsed_info.get("port")
                        if type(port_val) is int and 1 <= port_val <= 65535:
                            detected["port"] = port_val
                        user_val = str(parsed_info.get("user") or "").strip()
                        if user_val:
                            detected["user"] = user_val
                        ip_val = str(parsed_info.get("public_ip") or "").strip()
                        if ip_val:
                            detected["public_ip"] = ip_val
                        host_val = str(parsed_info.get("hostname") or "").strip()
                        if host_val:
                            detected["hostname"] = host_val
                except Exception:
                    pass
            with ssh_info_lock:
                ssh_info_cache["data"] = detected
                ssh_info_cache["expires"] = now + 300.0
            cached = detected

        saved_browser = nodeseek.get_settings().browser
        cli_candidate = Path(sys.executable).resolve().parent / "tg-butler"
        cli_path = (
            str(cli_candidate)
            if cli_candidate.exists()
            else "/opt/tg-butler/.venv/bin/tg-butler"
        )
        return jsonify(
            detected=cached,
            override={
                "ssh_host": saved_browser.ssh_host,
                "ssh_port": saved_browser.ssh_port,
                "ssh_user": saved_browser.ssh_user,
            },
            runtime={
                "cli_path": cli_path,
                "config_path": str(config),
                "service_user": getpass.getuser(),
                "docker_mode": os.environ.get("TG_BUTLER_CONTROL_MODE") == "supervisor",
            },
        )

    @app.post("/api/nodeseek/settings")
    @protected
    def save_nodeseek_settings():
        saved = nodeseek.save_settings(NodeSeekRequestSettings.model_validate(request.get_json()))
        return jsonify(
            settings=saved.model_dump(mode="json"),
            message="NodeSeek 请求与 Cloudflare 验证设置已保存。",
        )

    @app.post("/api/nodeseek/flaresolverr/test")
    @protected
    def test_nodeseek_flaresolverr():
        body = request.get_json() or {}
        if not isinstance(body, dict):
            raise ValueError("请求格式无效")
        url = str(body.get("url") or nodeseek.get_settings().flaresolverr.url)
        result = flaresolverr_health(url)
        flare_status = "正常" if result.get("ok") else "异常"
        log_web_event(
            "nodeseek",
            "INFO" if result.get("ok") else "WARNING",
            f"FlareSolverr 连接测试：{flare_status}（{result.get('message', '')}）",
        )
        return jsonify(result)

    @app.post("/api/nodeseek/probe")
    @protected
    def probe_nodeseek():
        body = request.get_json() or {}
        if not isinstance(body, dict):
            raise ValueError("请求格式无效")
        target = str(body.get("target", "nodeseek"))
        mode = body.get("mode")
        if mode is not None and mode not in {"requests", "cloudscraper", "flaresolverr"}:
            raise ValueError("不支持的测试请求方式")
        raw_settings = body.get("settings")
        parsed = (
            NodeSeekRequestSettings.model_validate(raw_settings)
            if isinstance(raw_settings, dict)
            else nodeseek.get_settings()
        )
        probe_mode = mode or parsed.mode
        result = probe_nodeseek_access(
            parsed,
            mode=probe_mode,
            target=target,
            lock_dir=root / "data",
        )
        log_web_event(
            "nodeseek",
            "INFO" if result.get("ok") else "WARNING",
            f"访问测试（模式={probe_mode}，目标={target}）：{result.get('message', '')}",
        )
        return jsonify(result)

    @app.post("/api/nodeseek/accounts", defaults={"account_id": None})
    @app.post("/api/nodeseek/accounts/<account_id>")
    @protected
    def save_nodeseek_account(account_id):
        nodeseek.save(AccountSettings.model_validate(request.get_json()), account_id)
        return jsonify(message="NodeSeek 账号设置已保存。")

    @app.post("/api/nodeseek/accounts/<account_id>/delete")
    @protected
    def delete_nodeseek_account(account_id):
        nodeseek.remove(account_id)
        return jsonify(message="NodeSeek 账号已移除。")

    @app.post("/api/nodeseek/accounts/<account_id>/run")
    @protected
    def run_nodeseek_account(account_id):
        before = next(
            (item.get("last") for item in nodeseek.list() if item["id"] == account_id),
            None,
        )
        result = nodeseek.run(account_id)
        skipped_duplicate = bool(
            before
            and before.get("status") in NODESEEK_COMPLETED
            and result.status in NODESEEK_COMPLETED
            and datetime.fromisoformat(before["attempted_at"]) == result.attempted_at
        )
        return jsonify(**result.model_dump(mode="json"), skipped_duplicate=skipped_duplicate)

    @app.get("/api/runtime/logs")
    @protected
    def runtime_logs():
        from tg_butler.backup import list_backups, next_backup, read_schedule

        with configuration_lock(config):
            settings = load_settings(config)
            values = dotenv_values(root / ".env")
        configured = {
            key: bool(values.get(key)) and not str(values[key]).startswith("replace_with_")
            for key in SECRET_FIELDS
        }
        for role in ("MONITOR", "REPORT"):
            if not configured[f"TG_{role}_BOT_TOKEN"]:
                configured[f"TG_{role}_BOT_TOKEN"] = configured["TG_BOT_TOKEN"]
        accounts_auth = {
            account.id: (
                settings.data_dir / "user.session"
                if account.id == "default"
                else settings.data_dir / "accounts" / f"{account.id}.session"
            ).is_file()
            for account in settings.accounts
        }
        store = Store(settings.data_dir / "butler.sqlite3")
        try:
            runs = store.runs()
        finally:
            store.close()
        service_state = control("status").strip()
        system_status, system_error = _collect_host_status()
        media_runtime = read_media_runtime(settings.data_dir)
        media_lines = _read_media_lines_zh(settings.data_dir, limit=160)
        ctx = StatusContext(
            root=root,
            config_path=config,
            settings=settings,
            configured_secrets=configured,
            service_state=service_state,
            accounts_auth=accounts_auth,
            runs=runs,
            nodeseek_accounts=nodeseek.list(),
            nodeseek_settings=nodeseek.get_settings().model_dump(mode="json"),
            nodeseek_env=browser_environment_status(),
            media_runtime=media_runtime,
            media_log_lines=media_lines,
            system_status=system_status,
            system_error=system_error,
            backup_schedule=read_schedule(root),
            backup_items=list_backups(root),
            backup_next=next_backup(root, settings.timezone),
            docker_mode=os.environ.get("TG_BUTLER_CONTROL_MODE") == "supervisor",
        )
        return jsonify(collect_runtime_overview(ctx))

    @app.get("/api/media/logs")
    @protected
    def media_logs():
        settings = load_settings(config)
        runtime = read_media_runtime(settings.data_dir)
        lines = _read_media_lines_zh(settings.data_dir, limit=160)
        system, system_error = _collect_host_status()
        return jsonify(
            runtime=runtime,
            media_log="\n".join(lines),
            system=system,
            system_error=system_error,
        )

    def _control_call(action: str, stdin_data: str | None = None) -> str:
        return control(action) if stdin_data is None else control(action, stdin_data)

    @app.get("/api/media/drive-rules")
    @protected
    def get_drive_rules():
        raw = _control_call("drive-rules-get").strip()
        data = json.loads(raw) if raw else {"rules": []}
        return jsonify(rules=data.get("rules", []))

    @app.post("/api/media/drive-rules")
    @protected
    def save_drive_rules():
        body = request.get_json() or {}
        if not isinstance(body, dict) or not isinstance(body.get("rules"), list):
            raise ValueError("请求格式无效，缺少 rules 列表")
        raw = _control_call("drive-rules-save", json.dumps(body, ensure_ascii=False)).strip()
        data = json.loads(raw) if raw else {"rules": [], "message": "已保存"}
        rule_count = len(data.get("rules", []))
        log_web_event("gdrive", "INFO", f"已更新 Google Drive 同步规则（共 {rule_count} 条）")
        return jsonify(rules=data.get("rules", []), message=data.get("message", "已保存"))

    @app.post("/api/media/drive-rules/run")
    @protected
    def run_drive_rule():
        body = request.get_json() or {}
        rid = str(body.get("rule_id") or "").strip()
        if not rid:
            raise ValueError("缺少 rule_id")
        raw = _control_call(
            "drive-rules-run", json.dumps({"rule_id": rid}, ensure_ascii=False)
        ).strip()
        data = json.loads(raw) if raw else {"message": "已触发后台同步"}
        log_web_event("gdrive", "INFO", f"手动触发 Google Drive 规则同步：{rid}")
        return jsonify(message=data.get("message", "已触发后台同步"))

    @app.post("/api/update")
    @protected
    def update():
        if os.environ.get("TG_BUTLER_CONTROL_MODE") == "supervisor":
            return jsonify(
                message=(
                    "Docker 部署不会在容器内更新，请在宿主机项目目录执行："
                    "docker compose up -d --build；或输入 bu 选择 6. 更新项目。"
                )
            )
        log_web_event("core", "INFO", "网页后台已触发项目版本更新")
        return jsonify(
            message=control("update")
            or "更新已开始，网页会短暂断开；完成后请刷新页面确认版本和服务状态。"
        )

    @app.get("/api/backups")
    @protected
    def backups():
        from tg_butler.backup import (
            BACKUP_RETENTION,
            BACKUP_RETENTION_DAYS,
            list_backups,
            next_backup,
            read_schedule,
        )

        items = list_backups(root)
        return jsonify(
            schedule=read_schedule(root),
            next=next_backup(root, load_settings(config).timezone),
            items=items,
            total_size=sum(item["size"] for item in items),
            retention_days=BACKUP_RETENTION_DAYS,
            max_count=BACKUP_RETENTION,
        )

    @app.post("/api/backups/schedule")
    @protected
    def backup_schedule():
        from tg_butler.backup import next_backup, write_schedule

        schedule = write_schedule(root, request.get_json() or {})
        configure_backup_job(schedule)
        return jsonify(schedule=schedule, next=next_backup(root, load_settings(config).timezone))

    @app.post("/api/backups/create")
    @protected
    def create_backup_now():
        target = create_backup(root, config)
        return jsonify(message="备份已创建。", name=target.name)

    @app.post("/api/backups/prune")
    @protected
    def prune_backups_now():
        removed, freed = prune_backups(root)
        if not removed:
            return jsonify(message="当前备份均在 7 天保留策略内，无需清理。", removed=0, freed=0)
        mb = freed / (1024 * 1024)
        log_web_event("backup", "INFO", f"已清理 {removed} 份过期备份，释放 {mb:.1f} MB 空间")
        return jsonify(
            message=f"已清理 {removed} 份过期或异常备份，释放 {mb:.1f} MB 空间。",
            removed=removed,
            freed=freed,
        )

    @app.post("/api/backups/delete")
    @protected
    def delete_backup_now():
        from tg_butler.backup import delete_backup

        name = str((request.get_json() or {}).get("name", "")).strip()
        try:
            delete_backup(root, name)
        except FileNotFoundError:
            return jsonify(error="备份文件不存在"), 404
        log_web_event("backup", "INFO", f"已手动删除备份文件：{name}")
        return jsonify(message=f"已删除备份：{name}")

    @app.get("/api/backups/<name>")
    @protected
    def download_backup(name):
        from tg_butler.backup import backup_dir, validate_backup_name

        safe_name = validate_backup_name(name)
        target = backup_dir(root) / safe_name
        if not target.is_file() or target.is_symlink():
            return jsonify(error="备份文件不存在"), 404
        return send_file(
            target, mimetype="application/gzip", as_attachment=True, download_name=safe_name
        )

    @app.post("/api/backups/import")
    @protected
    def import_backup():
        import tempfile

        from tg_butler.backup import (
            backup_dir,
            create_backup,
            read_schedule,
            restore_backup,
            validate_backup,
        )

        upload = request.files.get("file")
        if upload is None or not upload.filename:
            raise ValueError("请选择 .tar.gz 备份文件")
        with tempfile.NamedTemporaryFile(
            dir=backup_dir(root), suffix=".upload", delete=False
        ) as temp:
            path = Path(temp.name)
            upload.save(temp)
        try:
            if path.stat().st_size > 20 * 1024 * 1024:
                raise ValueError("上传文件超过 20 MB 限制")
            validate_backup(path)
            create_backup(root, config)
            was_running = control("status").strip() == "active"
            if was_running:
                control("stop")
            try:
                restore_backup(root, config, path)
            finally:
                if was_running:
                    control("start")
        finally:
            path.unlink(missing_ok=True)
        configure_backup_job(read_schedule(root))
        gateway.clear_cache()
        clear_ai_cache()
        log_web_event("backup", "INFO", f"已导入并恢复备份：{upload.filename}")
        return jsonify(message="备份已导入并恢复。恢复后的监控服务已重新启动，请刷新页面。")

    def ai_request_values(body: dict, *, require_model: bool = True) -> tuple[str, str, str]:
        api_url = str(body.get("api_url", "")).strip()
        model = str(body.get("model", "")).strip()
        if not api_url or not api_url.startswith("https://"):
            raise ValueError("请填写 HTTPS 的 OpenAI Responses 或 Chat Completions 接口地址")
        if require_model and not model:
            raise ValueError("请先选择或填写模型名称")
        values = dotenv_values(root / ".env")
        api_key = str(body.get("api_key", "")).strip() or str(values.get("SUMMARY_API_KEY") or "")
        return api_url, model, api_key

    @app.post("/api/ai/models")
    @protected
    def ai_models():
        import asyncio

        body = request.get_json() or {}
        refresh = bool(body.get("refresh"))
        api_url, _, api_key = ai_request_values(body, require_model=False)
        key_hash = hashlib.sha256(api_key.encode("utf-8")).hexdigest()
        cache_key = (api_url, key_hash)
        now = time.monotonic()
        if not refresh:
            with ai_cache_lock:
                prune_ai_cache_locked(now)
                entry = ai_models_cache.get(cache_key)
                if entry is not None:
                    response = make_response(jsonify(models=list(entry[2])))
                    response.headers["X-Cache"] = "HIT"
                    response.headers["X-Cache-At"] = str(int(entry[1]))
                    return response
        models = asyncio.run(list_models(api_url, api_key))
        wall = time.time()
        with ai_cache_lock:
            prune_ai_cache_locked(time.monotonic())
            if len(ai_models_cache) >= MAX_AI_MODELS_CACHE:
                oldest_key = min(ai_models_cache.items(), key=lambda item: item[1][0])[0]
                ai_models_cache.pop(oldest_key, None)
            ai_models_cache[cache_key] = (time.monotonic(), wall, list(models))
        response = make_response(jsonify(models=models))
        response.headers["X-Cache"] = "MISS"
        response.headers["X-Cache-At"] = str(int(wall))
        return response

    @app.post("/api/ai/test")
    @protected
    def ai_test():
        import asyncio

        api_url, model, api_key = ai_request_values(request.get_json() or {})
        answer = asyncio.run(check_connection(api_url, model, api_key))
        log_web_event("summary", "INFO", f"AI 连接测试成功（模型：{model}）")
        return jsonify(message=f"连接正常，模型已返回：{answer}")

    @app.post("/api/telegram/<action>")
    @protected
    def telegram(action):
        if action not in {
            "send-code",
            "verify-code",
            "password",
            "dialogs",
            "members",
            "resolve",
            "identify",
            "history",
        }:
            raise ValueError("无效 Telegram 操作")
        result = gateway.execute(action, request.get_json(), session["revision"])
        response = make_response(jsonify(result))
        if action in {"dialogs", "members", "resolve", "identify"}:
            hit, cached_at = gateway.consume_last_meta()
            response.headers["X-Cache"] = "HIT" if hit else "MISS"
            if cached_at is not None:
                response.headers["X-Cache-At"] = str(int(cached_at))
        return response

    @app.get("/api/cache")
    @protected
    def cache_info():
        return jsonify(
            telegram=gateway.cache_stats(),
            ai_models=ai_cache_count(),
            ai_ttl_seconds=int(AI_MODELS_CACHE_TTL),
        )

    @app.post("/api/cache/clear")
    @protected
    def cache_clear():
        body = request.get_json() or {}
        scope = str(body.get("scope", "all")).strip()
        if scope not in {"all", "telegram", "ai"}:
            raise ValueError("无效缓存范围")
        if scope in {"all", "telegram"}:
            gateway.clear_cache()
        if scope in {"all", "ai"}:
            clear_ai_cache()
        return jsonify(
            message="缓存已清空，下次查询将实时拉取最新数据。",
            telegram=gateway.cache_stats(),
            ai_models=ai_cache_count(),
            ai_ttl_seconds=int(AI_MODELS_CACHE_TTL),
        )

    @app.post("/api/checkin-test")
    @protected
    def checkin_test():
        payload = request.get_json() or {}
        result = gateway.execute("checkin-test", payload, session["revision"])
        job_name = str(payload.get("name") or payload.get("chat_id") or "测试任务")
        msg_detail = result.get("message", "已完成")
        log_web_event("checkin", "INFO", f"手动测试签到「{job_name}」：{msg_detail}")
        return jsonify(result)

    @app.post("/api/notify-test")
    @protected
    def notify_test():
        import asyncio

        from tg_butler.app import make_notifier

        async def send():
            values = dotenv_values(root / ".env")
            role = str((request.get_json() or {}).get("role", "monitor"))
            if role not in {"monitor", "report", "media"}:
                raise ValueError("无效通知机器人角色")
            if role == "media":
                credentials = NotificationCredentials(
                    bot_token=values.get("TG_MEDIA_BOT_TOKEN") or "",
                    notify_chat_id=values.get("TG_MEDIA_NOTIFY_CHAT_ID") or "",
                )
            else:
                token_key = (
                    "TG_MONITOR_BOT_TOKEN" if role == "monitor" else "TG_REPORT_BOT_TOKEN"
                )
                chat_key = (
                    "TG_MONITOR_NOTIFY_CHAT_ID"
                    if role == "monitor"
                    else "TG_REPORT_NOTIFY_CHAT_ID"
                )
                credentials = NotificationCredentials(
                    bot_token=values.get(token_key) or values.get("TG_BOT_TOKEN", ""),
                    notify_chat_id=values.get(chat_key) or values.get("TG_NOTIFY_CHAT_ID", ""),
                )
            notifier = make_notifier(load_settings(config), credentials)
            try:
                await notifier.send("✅ TG-Butler 网页通知测试成功。")
            finally:
                await notifier.close()

        asyncio.run(send())
        return jsonify(message="测试通知已发送。")

    @app.post("/api/group-test")
    @protected
    def group_test():
        import asyncio
        from types import SimpleNamespace

        from tg_butler.app import live_alert, make_notifier
        from tg_butler.config import Group

        group = Group.model_validate(request.get_json() or {})
        values = dotenv_values(root / ".env")
        monitor = NotificationCredentials(
            bot_token=values.get("TG_MONITOR_BOT_TOKEN") or values.get("TG_BOT_TOKEN", ""),
            notify_chat_id=values.get("TG_MONITOR_NOTIFY_CHAT_ID")
            or values.get("TG_NOTIFY_CHAT_ID", ""),
        )
        report = NotificationCredentials(
            bot_token=values.get("TG_REPORT_BOT_TOKEN") or values.get("TG_BOT_TOKEN", ""),
            notify_chat_id=values.get("TG_REPORT_NOTIFY_CHAT_ID")
            or values.get("TG_NOTIFY_CHAT_ID", ""),
        )
        settings = load_settings(config)
        zone = ZoneInfo(settings.timezone)
        sender = SimpleNamespace(username="tg_butler_test")
        sample = live_alert(
            group,
            sender,
            "TG-Butler 测试用户",
            123456789,
            "这是一条测试消息，用于检查监控群组通知与消息模板。",
            datetime.now(zone),
            1,
            zone,
        )
        report_sample = sample.replace("监控预警：目标用户已发言", "筛选提醒：目标用户消息命中条件")

        async def send():
            monitor_notifier = make_notifier(settings, monitor)
            same_notifier = (
                monitor.bot_token.get_secret_value() == report.bot_token.get_secret_value()
                and monitor.notify_chat_id == report.notify_chat_id
            )
            report_notifier = monitor_notifier if same_notifier else make_notifier(settings, report)
            try:
                await monitor_notifier.send(sample, parse_mode="HTML")
                await report_notifier.send(report_sample, parse_mode="HTML")
            finally:
                await monitor_notifier.close()
                if not same_notifier:
                    await report_notifier.close()

        asyncio.run(send())
        return jsonify(message="监控通知与筛选提醒模板测试已发送。")

    @app.post("/api/summary-test")
    @protected
    def summary_test():
        import asyncio

        from tg_butler.app import make_notifier

        async def send():
            values = dotenv_values(root / ".env")
            credentials = NotificationCredentials(
                bot_token=values.get("TG_REPORT_BOT_TOKEN") or values.get("TG_BOT_TOKEN", ""),
                notify_chat_id=values.get("TG_REPORT_NOTIFY_CHAT_ID")
                or values.get("TG_NOTIFY_CHAT_ID", ""),
            )
            settings = load_settings(config)
            store = Store(settings.data_dir / "butler.sqlite3")
            notifier = make_notifier(settings, credentials)
            day = datetime.now(ZoneInfo(settings.timezone)).date() - timedelta(days=1)
            try:
                count = await send_test_daily(
                    settings,
                    store,
                    notifier,
                    day,
                    str(values.get("SUMMARY_API_KEY") or ""),
                )
                return day, count
            finally:
                store.close()
                await notifier.close()

        day, count = asyncio.run(send())
        if not count:
            raise ValueError("没有启用日报的群组，请先在群组设置中开启“参与每日日报”。")
        log_web_event(
            "summary", "INFO", f"已手动发送测试日报（日期：{day.isoformat()}，共 {count} 份）"
        )
        return jsonify(message=f"测试日报已发送：{day.isoformat()}，共 {count} 份。")

    return app


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description="TG-Butler 中文网页后台")
    parser.add_argument("--config", type=Path, default=Path("/opt/tg-butler/config.yaml"))
    args = parser.parse_args()
    options = web_options(args.config.resolve().parent)
    app = create_app(args.config)
    app.extensions["web_scheduler"].start()
    serve(
        app,
        host=options["host"],
        port=int(options["port"]),
        threads=4,
        max_request_body_size=21 * 1024 * 1024,
        ident="TG-Butler",
    )


if __name__ == "__main__":
    main()
