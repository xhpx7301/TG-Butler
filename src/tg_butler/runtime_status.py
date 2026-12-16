"""Extensible runtime status and log aggregator for all TG-Butler modules.

Adding a new feature module to the unified "运行日志与状态" center only requires:
1. Calling ``append_runtime_event(data_dir, "<module_id>", level, message)`` in business code;
2. Registering a status collector via ``@register_status_module(...)``.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from tg_butler.config import Settings
from tg_butler.runtime_log import (
    level_zh,
    module_label,
    read_runtime_events,
    register_module_label,
)

SERVICE_STATE_ZH = {
    "active": "运行中",
    "inactive": "未运行",
    "failed": "启动失败",
    "activating": "启动中",
    "deactivating": "停止中",
    "running": "运行中",
    "exited": "已退出",
    "restarting": "重启中",
    "paused": "已暂停",
    "dead": "已停止",
    "healthy": "健康",
    "unhealthy": "异常",
    "starting": "启动检查中",
    "none": "无健康检查",
    "not_installed": "未部署",
    "unknown": "未知",
}

RUN_STATUS_ZH = {
    "confirmed": "已确认成功",
    "ok": "已完成",
    "sent": "已发送",
    "claimed": "执行中",
    "timeout": "等待超时",
    "uncertain": "结果未确认",
    "rejected": "收到失败回复",
    "failed": "执行失败",
    "error": "执行失败",
}

NODESEEK_STATUS_ZH = {
    "success": "签到成功",
    "already": "今日已签",
    "pending": "执行中",
    "blocked": "触发 Cloudflare 验证",
    "login_required": "需要重新登录",
    "error": "签到失败",
}

NODESEEK_MODE_ZH = {
    "requests": "普通 HTTPS",
    "cloudscraper": "cloudscraper",
    "flaresolverr": "FlareSolverr",
}

NODESEEK_NOTIFY_ZH = {
    "off": "关闭",
    "failure": "仅失败通知",
    "all": "每次通知",
}


def zh_service_state(value: str | None) -> str:
    key = str(value or "").strip()
    return SERVICE_STATE_ZH.get(key, key or "未知")


def format_bytes(size: int | float | None) -> str:
    n = max(0.0, float(size or 0))
    if n >= 1024**3:
        return f"{n / (1024**3):.2f} GB"
    if n >= 1024**2:
        return f"{n / (1024**2):.1f} MB"
    if n >= 1024:
        return f"{n / 1024:.1f} KB"
    return f"{int(n)} B"


def format_speed(bps: int | float | None) -> str:
    n = max(0.0, float(bps or 0))
    if n >= 1024**2:
        return f"{n / (1024**2):.1f} MB/s"
    if n >= 1024:
        return f"{n / 1024:.1f} KB/s"
    return f"{round(n)} B/s"


def format_eta(seconds: int | float | None) -> str:
    sec = max(0, round(float(seconds or 0)))
    if sec < 60:
        return f"{sec}s"
    m, s = divmod(sec, 60)
    if m >= 60:
        h, m = divmod(m, 60)
        return f"{h}h{m}m"
    return f"{m}m{s}s"


def _zone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except Exception:
        return ZoneInfo("Asia/Shanghai")


@dataclass(frozen=True)
class StatusContext:
    root: Path
    config_path: Path
    settings: Settings
    configured_secrets: dict[str, bool]
    service_state: str
    accounts_auth: dict[str, bool]
    runs: list[dict]
    nodeseek_accounts: list[dict]
    nodeseek_settings: dict
    nodeseek_env: dict
    media_runtime: dict
    media_log_lines: list[str]
    system_status: dict
    system_error: str
    backup_schedule: dict
    backup_items: list[dict]
    backup_next: str | None
    docker_mode: bool


@dataclass(frozen=True)
class ModuleCollectorSpec:
    id: str
    name: str
    order: int
    target_page: str
    collector: Callable[[StatusContext], dict]


_COLLECTORS: dict[str, ModuleCollectorSpec] = {}


def register_status_module(
    module_id: str,
    name: str,
    *,
    order: int = 100,
    target_page: str = "overview",
):
    """Register a runtime status collector so the unified status page renders it automatically."""
    key = str(module_id).strip().lower()

    def decorator(fn: Callable[[StatusContext], dict]):
        _COLLECTORS[key] = ModuleCollectorSpec(
            id=key,
            name=name,
            order=order,
            target_page=target_page,
            collector=fn,
        )
        register_module_label(key, name)
        return fn

    return decorator


def registered_modules() -> list[ModuleCollectorSpec]:
    return sorted(_COLLECTORS.values(), key=lambda spec: (spec.order, spec.id))


@register_status_module("core", "核心服务与监控", order=10, target_page="groups")
def _collect_core(ctx: StatusContext) -> dict:
    sys_info = ctx.system_status or {}
    logs = sys_info.get("logs") or {}
    svc = str(sys_info.get("tg_butler_service") or ctx.service_state or "unknown").strip()
    web_svc = str(sys_info.get("tg_butler_web_service") or "active").strip()

    total_accounts = len(ctx.settings.accounts)
    auth_accounts = sum(1 for ok in ctx.accounts_auth.values() if ok)
    total_groups = len(ctx.settings.groups)
    enabled_groups = sum(1 for g in ctx.settings.groups if g.enabled)
    watch_user_count = sum(len(g.watch_users) for g in ctx.settings.groups if g.enabled)
    filter_group_count = sum(
        1 for g in ctx.settings.groups if g.enabled and g.report_filter_enabled
    )

    needs_worker = any(
        [
            enabled_groups > 0,
            any(c.enabled for c in ctx.settings.checkins),
            ctx.settings.summary.enabled,
            ctx.settings.media_download.enabled,
        ]
    )

    warnings: list[dict] = []
    if svc != "active":
        warnings.append(
            {
                "level": "err" if needs_worker else "warn",
                "message": (
                    f"TG-Butler 任务服务当前为「{zh_service_state(svc)}」，"
                    "群组监控、定时签到、每日日报与媒体下载将暂停。"
                ),
            }
        )
    if total_accounts > 0 and auth_accounts == 0:
        warnings.append(
            {
                "level": "warn",
                "message": "当前尚未授权登录任何 Telegram 账号，请前往「Telegram 账号」完成登录。",
            }
        )

    if svc != "active" and needs_worker:
        status, status_label = "err", zh_service_state(svc)
    elif svc != "active" or (total_accounts > 0 and auth_accounts == 0):
        status, status_label = "warn", "待关注"
    else:
        status, status_label = "ok", "运行中"

    metrics = [
        {
            "label": "任务服务",
            "value": zh_service_state(svc),
            "tone": "ok" if svc == "active" else ("err" if needs_worker else "warn"),
        },
        {
            "label": "TG 账号",
            "value": f"{auth_accounts}/{total_accounts} 已登录",
            "tone": "ok" if auth_accounts > 0 else "warn",
        },
        {
            "label": "监控群组",
            "value": f"启用 {enabled_groups}/{total_groups}",
            "tone": "ok" if enabled_groups > 0 else "neutral",
        },
    ]
    if watch_user_count > 0:
        metrics.append({"label": "关注用户", "value": f"{watch_user_count} 个", "tone": "neutral"})

    health_pills = [
        {
            "module": "core",
            "label": "TG-Butler 服务",
            "value": zh_service_state(svc),
            "tone": "ok" if svc == "active" else ("err" if needs_worker else "warn"),
        },
        {
            "module": "core",
            "label": "监控群组",
            "value": f"启用 {enabled_groups} 个" if enabled_groups else "未启用",
            "tone": "ok" if enabled_groups > 0 else "neutral",
        },
    ]

    summary_lines = [
        (
            f"[核心服务] 任务服务={zh_service_state(svc)} | 网页后台={zh_service_state(web_svc)} "
            f"| 部署模式={'Docker Supervisor' if ctx.docker_mode else 'Systemd'} "
            f"| 时区={ctx.settings.timezone}"
        ),
        (
            f"[群组监控] 已登录账号={auth_accounts}/{total_accounts} "
            f"| 启用群组={enabled_groups}/{total_groups} "
            f"| 关注用户规则={watch_user_count} | 启用筛选复制={filter_group_count} 个群"
        ),
    ]

    extra_views: list[dict] = []
    if logs.get("tg_butler_journal"):
        extra_views.append(
            {
                "id": "tg_butler_journal",
                "label": "任务服务系统日志",
                "title": "TG-Butler 任务服务系统日志（最新在最上方 · tg-butler.service）",
                "content": str(logs["tg_butler_journal"]),
            }
        )
    if logs.get("tg_butler_web_journal"):
        extra_views.append(
            {
                "id": "tg_butler_web_journal",
                "label": "网页后台系统日志",
                "title": "TG-Butler 网页后台系统日志（最新在最上方 · tg-butler-web.service）",
                "content": str(logs["tg_butler_web_journal"]),
            }
        )

    return {
        "enabled": True,
        "status": status,
        "status_label": status_label,
        "summary": (
            f"任务服务{zh_service_state(svc)} · {auth_accounts}/{total_accounts} 账号已登录 · "
            f"监控 {enabled_groups} 个群组"
        ),
        "metrics": metrics,
        "health_pills": health_pills,
        "warnings": warnings,
        "active_tasks": [],
        "summary_lines": summary_lines,
        "extra_views": extra_views,
    }


@register_status_module("checkin", "定时签到", order=20, target_page="checkins")
def _collect_checkin(ctx: StatusContext) -> dict:
    total = len(ctx.settings.checkins)
    enabled_jobs = [job for job in ctx.settings.checkins if job.enabled]
    enabled_count = len(enabled_jobs)
    today = datetime.now(_zone(ctx.settings.timezone)).date().isoformat()
    checkin_runs = [r for r in ctx.runs if r.get("kind") == "checkin"]
    today_runs = {r.get("name"): r for r in checkin_runs if r.get("day") == today}

    done_count = 0
    issue_names: list[str] = []
    warnings: list[dict] = []
    for job in enabled_jobs:
        run = today_runs.get(job.name)
        if not run:
            continue
        st = str(run.get("status") or "")
        if st in {"confirmed", "ok"} or (st == "sent" and not job.responder_id):
            done_count += 1
        elif st in {"rejected", "error", "failed", "timeout", "uncertain"}:
            issue_names.append(job.name)
            warnings.append(
                {
                    "level": "err" if st in {"rejected", "error", "failed"} else "warn",
                    "message": (
                        f"定时签到「{job.name}」今日状态为「{RUN_STATUS_ZH.get(st, st)}」"
                        + (f"（{run.get('detail')}）" if run.get("detail") else "")
                    ),
                }
            )

    if enabled_count == 0:
        status, status_label = "off", "未启用"
        summary = (
            f"共配置 {total} 个任务，当前未启用自动签到"
            if total
            else "暂未配置 Telegram 定时签到任务"
        )
    elif issue_names:
        status, status_label = "warn", "今日异常"
        summary = f"今日 {done_count}/{enabled_count} 完成，{len(issue_names)} 个异常"
    else:
        status, status_label = "ok", "正常"
        summary = f"启用 {enabled_count} 个任务 · 今日已完成 {done_count}/{enabled_count}"

    metrics = [
        {
            "label": "启用任务",
            "value": f"{enabled_count}/{total}",
            "tone": "ok" if enabled_count > 0 else "neutral",
        },
        {
            "label": "今日完成",
            "value": f"{done_count}/{enabled_count}" if enabled_count else "—",
            "tone": "warn"
            if issue_names
            else ("ok" if enabled_count and done_count == enabled_count else "neutral"),
        },
    ]
    if issue_names:
        metrics.append({"label": "今日异常", "value": f"{len(issue_names)} 个", "tone": "err"})

    health_pills = []
    if enabled_count > 0:
        health_pills.append(
            {
                "module": "checkin",
                "label": "定时签到",
                "value": (
                    f"异常 ({len(issue_names)} 个)"
                    if issue_names
                    else f"今日 {done_count}/{enabled_count}"
                ),
                "tone": "err" if issue_names else "ok",
            }
        )

    summary_lines = [
        (
            f"[签到概览] 启用任务={enabled_count}/{total} | "
            f"今日({today})完成={done_count} | 异常={len(issue_names)}"
        )
    ]
    if checkin_runs:
        summary_lines.append("--- 最近签到执行记录 ---")
        for row in checkin_runs[:10]:
            st = str(row.get("status") or "")
            detail = f" ({row['detail']})" if row.get("detail") else ""
            st_zh = RUN_STATUS_ZH.get(st, st)
            summary_lines.append(
                f"[{row.get('day', '-')}] {row.get('name', '-')} · {st_zh}{detail}"
            )

    return {
        "enabled": enabled_count > 0,
        "status": status,
        "status_label": status_label,
        "summary": summary,
        "metrics": metrics,
        "health_pills": health_pills,
        "warnings": warnings,
        "active_tasks": [],
        "summary_lines": summary_lines,
        "extra_views": [],
    }


@register_status_module("nodeseek", "NodeSeek", order=30, target_page="nodeseek")
def _collect_nodeseek(ctx: StatusContext) -> dict:
    accounts = ctx.nodeseek_accounts or []
    ns_settings = ctx.nodeseek_settings or {}
    sys_info = ctx.system_status or {}
    logs = sys_info.get("logs") or {}
    flare_c = sys_info.get("flaresolverr_container") or {}

    total = len(accounts)
    enabled_accounts = [acc for acc in accounts if acc.get("enabled")]
    enabled_count = len(enabled_accounts)
    today_bj = datetime.now(_zone("Asia/Shanghai")).date().isoformat()

    done_count = 0
    issue_count = 0
    warnings: list[dict] = []
    account_lines: list[str] = []

    for acc in accounts:
        name = str(acc.get("name") or acc.get("id") or "未命名")
        last = acc.get("last") or {}
        attempted_raw = str(last.get("attempted_at") or "")
        attempted_day = attempted_raw[:10] if len(attempted_raw) >= 10 else ""
        st = str(last.get("status") or "")
        msg = str(last.get("message") or "")
        is_today = attempted_day == today_bj
        is_enabled = bool(acc.get("enabled"))

        if is_enabled and is_today:
            if st in {"success", "already"}:
                done_count += 1
            elif st in {"blocked", "login_required", "error"}:
                issue_count += 1
                st_label = NODESEEK_STATUS_ZH.get(st, st)
                warnings.append(
                    {
                        "level": "err" if st in {"login_required", "error"} else "warn",
                        "message": f"NodeSeek 账号「{name}」今日签到{st_label}：{msg}",
                    }
                )
        if is_enabled and acc.get("login_method") == "browser" and not acc.get("browser_ready"):
            warnings.append(
                {
                    "level": "warn",
                    "message": (
                        f"NodeSeek 账号「{name}」使用浏览器模式但尚未完成登录，"
                        "请前往 NodeSeek 页面完成浏览器登录。"
                    ),
                }
            )

        stamp = attempted_raw[:19].replace("T", " ") if attempted_raw else "尚未签到"
        st_zh = NODESEEK_STATUS_ZH.get(st, "未执行") if st else "未执行"
        account_lines.append(
            f"[账号] {name} ({'启用' if is_enabled else '停用'} · {acc.get('at', '08:00')}) | "
            f"最近={stamp} | 状态={st_zh}" + (f" | {msg}" if msg else "")
        )

    mode = str(ns_settings.get("mode") or "requests")
    notify_on = str(ns_settings.get("notify_on") or "off")
    flare_status = str(flare_c.get("status") or "")
    flare_present = bool(flare_status and flare_status not in {"not_installed", "unknown"})

    if total == 0:
        status, status_label = "off", "未配置"
        summary = "暂未添加 NodeSeek 账号"
    elif enabled_count == 0:
        status, status_label = "off", "未启用"
        summary = f"已添加 {total} 个账号，均已暂停自动签到"
    elif issue_count > 0:
        status, status_label = "err", "存在异常"
        summary = f"今日 {done_count}/{enabled_count} 完成，{issue_count} 个需处理"
    elif warnings:
        status, status_label = "warn", "待关注"
        summary = f"今日 {done_count}/{enabled_count} 完成，部分账号待登录"
    else:
        status, status_label = "ok", "正常"
        summary = (
            f"今日 {done_count}/{enabled_count} 完成 · 模式 {NODESEEK_MODE_ZH.get(mode, mode)}"
        )

    metrics = [
        {
            "label": "启用账号",
            "value": f"{enabled_count}/{total}",
            "tone": "ok" if enabled_count > 0 else "neutral",
        },
        {
            "label": "今日完成",
            "value": f"{done_count}/{enabled_count}" if enabled_count else "—",
            "tone": "err"
            if issue_count
            else ("ok" if enabled_count and done_count == enabled_count else "neutral"),
        },
        {
            "label": "请求模式",
            "value": NODESEEK_MODE_ZH.get(mode, mode),
            "tone": "neutral",
        },
    ]
    if flare_present:
        metrics.append(
            {
                "label": "FlareSolverr",
                "value": zh_service_state(flare_status),
                "tone": "ok" if flare_status == "running" else "warn",
            }
        )

    health_pills = []
    if total > 0:
        health_pills.append(
            {
                "module": "nodeseek",
                "label": "NodeSeek",
                "value": (
                    f"异常 ({issue_count} 个)"
                    if issue_count
                    else (f"今日 {done_count}/{enabled_count}" if enabled_count else "已暂停")
                ),
                "tone": "err" if issue_count else ("ok" if enabled_count else "neutral"),
            }
        )
    if flare_present:
        health_pills.append(
            {
                "module": "nodeseek",
                "label": "FlareSolverr",
                "value": zh_service_state(flare_status),
                "tone": "ok" if flare_status == "running" else "warn",
            }
        )

    mode_zh = NODESEEK_MODE_ZH.get(mode, mode)
    notify_zh = NODESEEK_NOTIFY_ZH.get(notify_on, notify_on)
    summary_lines = [
        (
            f"[NodeSeek 概览] 启用账号={enabled_count}/{total} | 今日({today_bj})完成={done_count} "
            f"| 全局模式={mode_zh} | 通知={notify_zh}"
        )
    ]
    if flare_present:
        summary_lines.append(
            f"[FlareSolverr 容器] 运行状态={zh_service_state(flare_status)} | "
            f"地址={(ns_settings.get('flaresolverr') or {}).get('url', '-')}"
        )
    if account_lines:
        summary_lines.append("--- 账号最近签到状态 ---")
        summary_lines.extend(account_lines)

    extra_views: list[dict] = []
    if logs.get("flaresolverr_logs"):
        extra_views.append(
            {
                "id": "flaresolverr_logs",
                "label": "FlareSolverr 日志",
                "title": "FlareSolverr 容器运行日志（最新在最上方 · tg-butler-flaresolverr）",
                "content": str(logs["flaresolverr_logs"]),
            }
        )

    return {
        "enabled": enabled_count > 0,
        "status": status,
        "status_label": status_label,
        "summary": summary,
        "metrics": metrics,
        "health_pills": health_pills,
        "warnings": warnings,
        "active_tasks": [],
        "summary_lines": summary_lines,
        "extra_views": extra_views,
    }


@register_status_module("summary", "日报与 AI", order=40, target_page="summary")
def _collect_summary(ctx: StatusContext) -> dict:
    cfg = ctx.settings.summary
    summary_groups = [g for g in ctx.settings.groups if g.enabled and g.daily_summary]
    group_count = len(summary_groups)
    ai_enabled = bool(cfg.api_url)
    ai_key_set = bool(ctx.configured_secrets.get("SUMMARY_API_KEY"))
    summary_runs = [r for r in ctx.runs if r.get("kind") == "summary"]
    latest_failed = [r for r in summary_runs[:5] if r.get("status") in {"failed", "error"}]

    warnings: list[dict] = []
    if cfg.enabled and group_count == 0:
        warnings.append(
            {
                "level": "warn",
                "message": "每日日报已开启，但目前没有群组勾选「参与每日日报」。",
            }
        )
    if cfg.enabled and latest_failed:
        first = latest_failed[0]
        warnings.append(
            {
                "level": "err",
                "message": (
                    f"最近日报发送失败：{first.get('day')} 群组 {first.get('name')}"
                    + (f"（{first.get('detail')}）" if first.get("detail") else "")
                ),
            }
        )

    if not cfg.enabled:
        status, status_label = "off", "未启用"
        summary = "每日群聊日报当前未开启"
    elif latest_failed:
        status, status_label = "err", "近期失败"
        summary = f"每日 {cfg.at} · {group_count} 个群组 · 最近发送存在失败"
    elif group_count == 0:
        status, status_label = "warn", "待配置群组"
        summary = f"每日 {cfg.at} · 暂无参与日报的群组"
    else:
        ai_desc = f"AI ({cfg.model or '未选模型'})" if ai_enabled else "本地统计摘要"
        status, status_label = "ok", "正常"
        summary = f"每日 {cfg.at} · {group_count} 个群组 · {ai_desc}"

    metrics = [
        {
            "label": "调度时间",
            "value": f"每日 {cfg.at}" if cfg.enabled else "已关闭",
            "tone": "ok" if cfg.enabled else "neutral",
        },
        {
            "label": "参与群组",
            "value": f"{group_count} 个",
            "tone": "ok" if group_count > 0 else ("warn" if cfg.enabled else "neutral"),
        },
        {
            "label": "摘要方式",
            "value": f"AI · {'已配密钥' if ai_key_set else '未配密钥'}"
            if ai_enabled
            else "本地摘录",
            "tone": "ok" if (not ai_enabled or ai_key_set) else "warn",
        },
    ]

    health_pills = []
    if cfg.enabled:
        health_pills.append(
            {
                "module": "summary",
                "label": "每日日报",
                "value": (f"{cfg.at} · 失败" if latest_failed else f"{cfg.at} · {group_count} 群"),
                "tone": "err" if latest_failed else ("ok" if group_count > 0 else "warn"),
            }
        )

    state_zh = "开启" if cfg.enabled else "关闭"
    engine_zh = f"AI ({cfg.model or '-'})" if ai_enabled else "本地统计"
    summary_lines = [
        (
            f"[日报概览] 状态={state_zh} | 发送时间={cfg.at} ({ctx.settings.timezone}) "
            f"| 参与群组={group_count} 个 | 摘要引擎={engine_zh}"
        )
    ]
    if summary_runs:
        summary_lines.append("--- 最近日报执行记录 ---")
        for row in summary_runs[:10]:
            st = str(row.get("status") or "")
            detail = f" ({row['detail']})" if row.get("detail") else ""
            st_zh = RUN_STATUS_ZH.get(st, st)
            summary_lines.append(
                f"[{row.get('day', '-')}] 群组 {row.get('name', '-')} · {st_zh}{detail}"
            )

    return {
        "enabled": cfg.enabled,
        "status": status,
        "status_label": status_label,
        "summary": summary,
        "metrics": metrics,
        "health_pills": health_pills,
        "warnings": warnings,
        "active_tasks": [],
        "summary_lines": summary_lines,
        "extra_views": [],
    }


def _build_media_tg_view(runtime: dict, media_log_text: str) -> str:
    lines: list[str] = []
    if runtime.get("started_at"):
        lines.append(
            f"[运行摘要] 启动时间={runtime.get('started_at')} | "
            f"账号={runtime.get('account_name') or runtime.get('account_id') or '-'} | "
            f"保存目录={runtime.get('download_dir') or '-'} | "
            f"并发={runtime.get('max_concurrent') or '-'}"
        )
        counters = runtime.get("counters") or {}
        lines.append(
            f"[累计统计] 已下载={counters.get('downloaded', 0)} | "
            f"跳过={counters.get('skipped', 0)} | 失败={counters.get('error', 0)}"
        )
        last_event = runtime.get("last_event") or {}
        if last_event.get("message"):
            lines.append(
                f"[最近事件] {last_event.get('time', '-')} "
                f"[{level_zh(str(last_event.get('level') or 'INFO'))}] {last_event.get('message')}"
            )
        active_list = runtime.get("active_downloads") or []
        if active_list:
            for item in active_list:
                if item.get("status") == "queued":
                    size_txt = (
                        f" ({format_bytes(item.get('total_bytes'))})"
                        if float(item.get("total_bytes") or 0) > 0
                        else ""
                    )
                    fname = item.get("filename") or "-"
                    trig = item.get("trigger") or "-"
                    lines.append(f"[排队等待] {fname}{size_txt} | 来源={trig}")
                else:
                    done = float(item.get("downloaded_bytes") or 0)
                    total = float(item.get("total_bytes") or 0)
                    spd = float(item.get("speed_bps") or item.get("avg_speed_bps") or 0)
                    pct = f"{(done / total) * 100:.1f}%" if total > 0 else "计算中"
                    size_part = (
                        f"{format_bytes(done)} / {format_bytes(total)}"
                        if total > 0
                        else format_bytes(done)
                    )
                    eta_part = (
                        f" | 剩余≈{format_eta((total - done) / spd)}"
                        if total > done and spd > 1024
                        else ""
                    )
                    trig = item.get("trigger") or "-"
                    lines.append(
                        f"[正在下载] {item.get('filename') or '-'} | 进度={pct} ({size_part}) | "
                        f"当前速度={format_speed(spd)}{eta_part} | 来源={trig}"
                    )
        else:
            lines.append("[当前下载] 空闲（当前无正在下载的视频）")
        lines.append("")
    if media_log_text:
        lines.extend(["=== 媒体业务日志（最新在上方 · media.log） ===", media_log_text])
    return "\n".join(lines).strip() or "暂无媒体下载日志。"


def _build_local_inbox_view(sys_info: dict) -> str:
    inbox = sys_info.get("inbox") or {}
    local_sz = format_bytes(inbox.get("total_bytes"))
    arch_sz = format_bytes(inbox.get("archived_bytes"))
    lines = [
        (
            f"[本地目录] {inbox.get('dir') or '/Aurora/TG-Emby'} | "
            f"本地文件={inbox.get('file_count', 0)} 个 ({local_sz}) | "
            f"云盘已备份={inbox.get('archived_count', 0)} 个 ({arch_sz})"
        ),
        "",
    ]
    files = inbox.get("files") or []
    if files:
        lines.append("=== 本地 TG-Emby 文件列表（最新修改在上方） ===")
        for f in files:
            sz_col = format_bytes(f.get("size")).rjust(9)
            lines.append(f"{f.get('mtime', '-')}  {sz_col}  {f.get('name', '-')}")
    else:
        lines.append("（当前目录为空）")
    return "\n".join(lines)


def _build_emby_view(sys_info: dict) -> str:
    logs = sys_info.get("logs") or {}
    emby_c = sys_info.get("emby_container") or {}
    lines = [
        (
            f"[Emby 媒体容器] 运行状态={zh_service_state(emby_c.get('status'))} | "
            f"健康状态={zh_service_state(emby_c.get('health'))}"
        )
    ]
    emby_libs = [m for m in (sys_info.get("drive_mounts") or []) if m.get("library_name")]
    if emby_libs:
        lib_parts = [
            f"{m.get('library_name')}({'已挂载' if m.get('mounted') else '未挂载'})"
            for m in emby_libs
        ]
        lines.append(f"[关联云盘媒体库] {' | '.join(lib_parts)}")
    lines.append("")
    if logs.get("emby_container_logs"):
        lines.extend(
            [
                "=== Emby 容器运行日志（最新在上方 · emby-emby-1） ===",
                str(logs["emby_container_logs"]),
            ]
        )
    else:
        lines.append("（暂无 Emby 容器运行日志）")
    return "\n".join(lines).strip()


def _build_gdrive_sync_view(sys_info: dict) -> str:
    logs = sys_info.get("logs") or {}
    inbox = sys_info.get("inbox") or {}
    lines: list[str] = []
    mounts = sys_info.get("drive_mounts") or []
    if mounts:
        for m in mounts:
            lib_part = f" | 媒体库={m['library_name']}" if m.get("library_name") else ""
            svc_zh = zh_service_state(m.get("service"))
            mp_zh = "已挂载" if m.get("mounted") else "未挂载"
            lines.append(
                f"[挂载 · {m.get('name', '-')}] 服务={svc_zh} | "
                f"{m.get('mount_path', '-')}={mp_zh}{lib_part}"
            )
    elif sys_info:
        svc_zh = zh_service_state(sys_info.get("emby_drive_service"))
        mp_zh = "已挂载" if sys_info.get("emby_drive_mounted") else "未挂载"
        lines.append(
            f"[挂载] 服务状态={svc_zh} | 挂载点(/srv/emby-drive/TG-Emby)={mp_zh}"
        )
    active_syncs = sys_info.get("drive_sync_active") or []
    if active_syncs:
        for s in active_syncs:
            since_part = f"自 {s['since']} · " if s.get("since") else ""
            src_to_dst = f"{s.get('src_dir', '')} -> {s.get('dest', '')}"
            prog = s.get("progress") or "后台上传中..."
            lines.append(f"[正在同步] {s.get('name', '-')}：{src_to_dst} ({since_part}{prog})")
    else:
        lines.append("[多目录同步] 当前空闲（按规则间隔自动巡检）")
    if inbox:
        local_sz = format_bytes(inbox.get("total_bytes"))
        arch_sz = format_bytes(inbox.get("archived_bytes"))
        lines.append(
            f"[TG-Emby 归档] 本地={inbox.get('file_count', 0)} 个 ({local_sz}) | "
            f"云盘已备份={inbox.get('archived_count', 0)} 个 ({arch_sz})"
        )
    lines.append("")
    lines.append("=== Google Drive 多目录同步日志（最新在上方 · /var/log/drive-sync.log） ===")
    lines.append(str(logs.get("archive_log") or "（暂无同步日志记录）"))
    return "\n".join(lines).strip()


def _build_gdrive_mount_view(sys_info: dict) -> str:
    logs = sys_info.get("logs") or {}
    lines: list[str] = []
    mounts = sys_info.get("drive_mounts") or []
    if mounts:
        for m in mounts:
            svc_zh = zh_service_state(m.get("service"))
            mp_zh = "已挂载" if m.get("mounted") else "未挂载"
            lines.append(
                f"[{m.get('unit', '-')}] {m.get('name', '-')} | "
                f"服务={svc_zh} | {m.get('mount_path', '-')}={mp_zh}"
            )
        lines.append("")
    if logs.get("emby_drive_journal"):
        lines.extend(
            ["=== Google Drive 挂载服务日志（最新在上方） ===", str(logs["emby_drive_journal"])]
        )
    else:
        lines.append("（暂无挂载服务日志记录）")
    return "\n".join(lines).strip()


@register_status_module("media", "媒体下载", order=50, target_page="media")
def _collect_media(ctx: StatusContext) -> dict:
    runtime = ctx.media_runtime or {}
    sys_info = ctx.system_status or {}
    media_cfg = ctx.settings.media_download

    enabled = bool(runtime.get("enabled", media_cfg.enabled))
    watch_ids = runtime.get("watch_chat_ids")
    if watch_ids is None:
        watch_ids = list(media_cfg.watch_chat_ids)
    matched = runtime.get("watch_matched") or []
    missing = runtime.get("watch_missing") or []

    warnings: list[dict] = []
    if missing:
        details = []
        for item in missing:
            found_in = item.get("found_in") or []
            if found_in:
                where = "、".join(
                    f"{f.get('account_name')} ({f.get('account_id')}) 下的「{f.get('title')}」"
                    for f in found_in
                )
                details.append(f"{item.get('id')} 不在当前下载账号会话中，但在 {where} 找到")
            else:
                details.append(
                    f"{item.get('id')} 不在任何已连接账号的会话列表中"
                    "（请确认账号已加入该频道并刷新群组列表）"
                )
        warnings.append(
            {"level": "err", "message": "媒体转发监听频道未生效：" + "；".join(details)}
        )

    health_pills: list[dict] = []
    metrics: list[dict] = []

    if not enabled:
        watch_text, watch_tone = "自动下载未开启", "warn"
    elif not watch_ids:
        watch_text, watch_tone = "仅机器人接收", "ok"
    elif missing:
        watch_text, watch_tone = f"异常 ({len(matched)}/{len(watch_ids)} 命中)", "err"
    else:
        watch_text, watch_tone = f"正常 ({len(matched)}/{len(watch_ids)})", "ok"

    health_pills.append(
        {"module": "media", "label": "频道转发监听", "value": watch_text, "tone": watch_tone}
    )
    metrics.append({"label": "转发监听", "value": watch_text, "tone": watch_tone})

    inbox = sys_info.get("inbox") or {}
    if inbox:
        local_cnt = inbox.get("file_count", 0)
        local_sz = format_bytes(inbox.get("total_bytes"))
        metrics.append({"label": "本地暂存", "value": f"{local_cnt} 个 ({local_sz})", "tone": "ok"})

    active_tasks: list[dict] = []
    active_downloads = runtime.get("active_downloads") or []
    if active_downloads:
        first = active_downloads[0]
        spd = float(first.get("speed_bps") or first.get("avg_speed_bps") or 0)
        total_b = float(first.get("total_bytes") or 0)
        done_b = float(first.get("downloaded_bytes") or 0)
        pct_txt = f" {(done_b / total_b) * 100:.0f}%" if total_b > 0 else ""
        health_pills.append(
            {
                "module": "media",
                "label": "下载任务",
                "value": f"{len(active_downloads)} 个进行中{pct_txt} · {format_speed(spd)}",
                "tone": "ok",
            }
        )
        for item in active_downloads:
            d_done = float(item.get("downloaded_bytes") or 0)
            d_total = float(item.get("total_bytes") or 0)
            d_spd = float(item.get("speed_bps") or item.get("avg_speed_bps") or 0)
            pct = round((d_done / d_total) * 100, 1) if d_total > 0 else None
            if item.get("status") == "queued":
                detail = f"排队等待 · 来源 {item.get('trigger') or '-'}"
            else:
                eta = (
                    f" · 剩余≈{format_eta((d_total - d_done) / d_spd)}"
                    if d_total > d_done and d_spd > 1024
                    else ""
                )
                detail = (
                    f"{format_bytes(d_done)} / {format_bytes(d_total)} · {format_speed(d_spd)}{eta}"
                )
            active_tasks.append(
                {
                    "module": "media",
                    "kind": "download",
                    "title": f"视频下载：{item.get('filename') or '-'}",
                    "detail": detail,
                    "progress_pct": pct,
                }
            )

    if any(w["level"] == "err" for w in warnings):
        status, status_label = "err", "存在异常"
    elif warnings:
        status, status_label = "warn", "待关注"
    elif not enabled:
        status, status_label = "off", "未启用"
    else:
        status, status_label = "ok", "正常"

    counters = runtime.get("counters") or {}
    summary_parts = [f"监听 {watch_text}"]
    if active_downloads:
        summary_parts.append(f"下载中 {len(active_downloads)}")
    else:
        summary_parts.append(
            f"已下载 {counters.get('downloaded', 0)} · 失败 {counters.get('error', 0)}"
        )

    media_log_text = "\n".join(ctx.media_log_lines)
    extra_views = [
        {
            "id": "media_log",
            "label": "媒体下载日志",
            "title": "TG-Butler 媒体下载与监听日志（最新在最上方）",
            "content": _build_media_tg_view(runtime, media_log_text),
        },
        {
            "id": "tg_emby_files",
            "label": "本地 TG-Emby 文件",
            "title": "本地 TG-Emby 暂存文件列表（最新修改在上方）",
            "content": _build_local_inbox_view(sys_info),
        },
    ]

    return {
        "enabled": enabled,
        "status": status,
        "status_label": status_label,
        "summary": " · ".join(summary_parts),
        "metrics": metrics,
        "health_pills": health_pills,
        "warnings": warnings,
        "active_tasks": active_tasks,
        "summary_lines": [],
        "extra_views": extra_views,
    }


@register_status_module("emby", "Emby", order=54, target_page="media")
def _collect_emby(ctx: StatusContext) -> dict:
    sys_info = ctx.system_status or {}
    emby_c = sys_info.get("emby_container") or {}
    emby_status = str(emby_c.get("status") or "")
    emby_health = str(emby_c.get("health") or "")
    has_emby = bool(emby_status and emby_status != "unknown")
    emby_ok = emby_status == "running" and emby_health in {"healthy", "none", ""}

    warnings: list[dict] = []
    health_pills: list[dict] = []
    metrics: list[dict] = []

    if has_emby:
        emby_text = zh_service_state(emby_status) + (
            f" · {zh_service_state(emby_health)}" if emby_health and emby_health != "none" else ""
        )
        emby_tone = "ok" if emby_ok else "warn"
        if not emby_ok:
            warnings.append({"level": "warn", "message": f"Emby 容器状态异常：{emby_text}"})
        health_pills.append(
            {"module": "emby", "label": "Emby 容器", "value": emby_text, "tone": emby_tone}
        )
        metrics.append({"label": "容器状态", "value": emby_text, "tone": emby_tone})
        status = "ok" if emby_ok else "warn"
        status_label = "运行中" if emby_ok else "异常"
        summary = f"Emby 容器 {emby_text}"
    else:
        status, status_label = "off", "未检测"
        summary = "当前环境未检测到 Emby 容器"
        metrics.append({"label": "容器状态", "value": "未检测", "tone": "neutral"})

    emby_libs = [m for m in (sys_info.get("drive_mounts") or []) if m.get("library_name")]
    if emby_libs:
        mounted_libs = sum(1 for m in emby_libs if m.get("mounted"))
        metrics.append(
            {
                "label": "云盘媒体库",
                "value": f"{mounted_libs}/{len(emby_libs)} 就绪",
                "tone": "ok" if mounted_libs == len(emby_libs) else "warn",
            }
        )

    extra_views = [
        {
            "id": "emby_logs",
            "label": "Emby 容器日志",
            "title": "Emby 媒体容器状态与运行日志（最新在最上方）",
            "content": _build_emby_view(sys_info),
        }
    ]

    return {
        "enabled": has_emby,
        "status": status,
        "status_label": status_label,
        "summary": summary,
        "metrics": metrics,
        "health_pills": health_pills,
        "warnings": warnings,
        "active_tasks": [],
        "summary_lines": [],
        "extra_views": extra_views,
    }


@register_status_module("gdrive", "Google Drive", order=56, target_page="media")
def _collect_gdrive(ctx: StatusContext) -> dict:
    sys_info = ctx.system_status or {}
    mounts = sys_info.get("drive_mounts") or []
    active_syncs = sys_info.get("drive_sync_active") or []
    inbox = sys_info.get("inbox") or {}

    warnings: list[dict] = []
    health_pills: list[dict] = []
    metrics: list[dict] = []
    active_tasks: list[dict] = []

    has_drive = bool(mounts or sys_info.get("emby_drive_service") or active_syncs)
    mount_ok_all = True
    mount_text = "未配置"

    if mounts:
        ok_count = sum(1 for m in mounts if m.get("service") == "active" and m.get("mounted"))
        mount_ok_all = ok_count == len(mounts)
        mount_text = (
            f"已挂载 ({ok_count}/{len(mounts)})"
            if mount_ok_all
            else f"部分异常 ({ok_count}/{len(mounts)})"
        )
        mount_tone = "ok" if mount_ok_all else "warn"
        if not mount_ok_all:
            bad = [
                m.get("name") or m.get("mount_path")
                for m in mounts
                if not (m.get("service") == "active" and m.get("mounted"))
            ]
            warnings.append(
                {"level": "warn", "message": f"Google Drive 挂载异常：{', '.join(bad)}"}
            )
        health_pills.append(
            {
                "module": "gdrive",
                "label": "Google Drive 挂载",
                "value": mount_text,
                "tone": mount_tone,
            }
        )
        metrics.append({"label": "云盘挂载", "value": mount_text, "tone": mount_tone})
    elif sys_info:
        ed_svc = str(sys_info.get("emby_drive_service") or "unknown")
        ed_mounted = bool(sys_info.get("emby_drive_mounted"))
        mount_ok_all = ed_svc == "active" and ed_mounted
        mount_text = (
            "已挂载"
            if mount_ok_all
            else f"{zh_service_state(ed_svc)}{'' if ed_mounted else ' / 未挂载'}"
        )
        mount_tone = "ok" if mount_ok_all else "warn"
        health_pills.append(
            {
                "module": "gdrive",
                "label": "Google Drive 挂载",
                "value": mount_text,
                "tone": mount_tone,
            }
        )
        metrics.append({"label": "云盘挂载", "value": mount_text, "tone": mount_tone})

    if inbox:
        inbox_text = f"本地 {inbox.get('file_count', 0)} / 云盘 {inbox.get('archived_count', 0)}"
        health_pills.append(
            {"module": "gdrive", "label": "TG-Emby", "value": inbox_text, "tone": "ok"}
        )
        metrics.append({"label": "TG-Emby", "value": inbox_text, "tone": "ok"})

    if active_syncs:
        names = "、".join(str(s.get("name") or s.get("id") or "-") for s in active_syncs)
        health_pills.append(
            {"module": "gdrive", "label": "云盘同步", "value": f"上传中 ({names})", "tone": "warn"}
        )
        metrics.append(
            {"label": "活跃同步", "value": f"{len(active_syncs)} 个上传中", "tone": "warn"}
        )
        for s in active_syncs:
            prog = s.get("progress") or "后台上传中..."
            active_tasks.append(
                {
                    "module": "gdrive",
                    "kind": "drive_sync",
                    "title": f"云盘同步：{s.get('name') or s.get('id') or '-'}",
                    "detail": f"{s.get('src_dir', '')} → {s.get('dest', '')} · {prog}",
                    "progress_pct": None,
                }
            )

    if warnings:
        status, status_label = "warn", "部分异常"
    elif not has_drive:
        status, status_label = "off", "未检测"
    else:
        status, status_label = "ok", "正常"

    summary_parts = [f"挂载 {mount_text}"]
    if active_syncs:
        summary_parts.append(f"上传中 {len(active_syncs)}")
    if inbox:
        summary_parts.append(
            f"本地 {inbox.get('file_count', 0)} / 云盘 {inbox.get('archived_count', 0)}"
        )

    extra_views = [
        {
            "id": "gdrive_sync",
            "label": "多目录同步日志",
            "title": "Google Drive 挂载与多目录同步日志（最新在最上方）",
            "content": _build_gdrive_sync_view(sys_info),
        },
        {
            "id": "gdrive_mount",
            "label": "挂载服务日志",
            "title": "Google Drive rclone 挂载服务系统日志（最新在最上方）",
            "content": _build_gdrive_mount_view(sys_info),
        },
    ]

    return {
        "enabled": has_drive,
        "status": status,
        "status_label": status_label,
        "summary": " · ".join(summary_parts),
        "metrics": metrics,
        "health_pills": health_pills,
        "warnings": warnings,
        "active_tasks": active_tasks,
        "summary_lines": [],
        "extra_views": extra_views,
    }


@register_status_module("backup", "备份与维护", order=60, target_page="settings")
def _collect_backup(ctx: StatusContext) -> dict:
    sched = ctx.backup_schedule or {}
    items = ctx.backup_items or []
    enabled = bool(sched.get("enabled"))
    at_time = str(sched.get("at") or "03:00")
    total_size = sum(int(item.get("size") or 0) for item in items)
    latest = items[0] if items else None

    if enabled:
        status, status_label = "ok", "已开启"
        summary = f"每日 {at_time} 自动备份 · 现存 {len(items)} 份 ({format_bytes(total_size)})"
    else:
        status, status_label = "off", "仅手动"
        summary = f"自动备份未开启 · 现存 {len(items)} 份 ({format_bytes(total_size)})"

    metrics = [
        {
            "label": "自动计划",
            "value": f"每日 {at_time}" if enabled else "关闭",
            "tone": "ok" if enabled else "neutral",
        },
        {
            "label": "现存备份",
            "value": f"{len(items)} 份 ({format_bytes(total_size)})",
            "tone": "ok" if items else "neutral",
        },
    ]

    health_pills = [
        {
            "module": "backup",
            "label": "自动备份",
            "value": f"{at_time} · {len(items)} 份" if enabled else f"手动 · {len(items)} 份",
            "tone": "ok" if enabled else "neutral",
        }
    ]

    auto_txt = f"开启 ({at_time})" if enabled else "关闭"
    size_txt = format_bytes(total_size)
    summary_lines = [
        (
            f"[备份概览] 自动备份={auto_txt} | "
            f"下次计划={ctx.backup_next or '未安排'} | 现存={len(items)} 份 ({size_txt})"
        )
    ]
    if latest:
        summary_lines.append(
            f"[最新备份] {latest.get('name')} ({format_bytes(latest.get('size'))}) · "
            f"{str(latest.get('created_at') or '')[:19].replace('T', ' ')}"
        )
    if len(items) > 1:
        summary_lines.append("--- 最近备份列表 ---")
        for item in items[:5]:
            summary_lines.append(
                f"{str(item.get('created_at') or '')[:19].replace('T', ' ')}  "
                f"{format_bytes(item.get('size')).rjust(9)}  {item.get('name')}"
            )

    return {
        "enabled": enabled,
        "status": status,
        "status_label": status_label,
        "summary": summary,
        "metrics": metrics,
        "health_pills": health_pills,
        "warnings": [],
        "active_tasks": [],
        "summary_lines": summary_lines,
        "extra_views": [],
    }


def collect_runtime_overview(ctx: StatusContext, *, event_limit: int = 300) -> dict:
    """Aggregate status, health pills, warnings, active tasks, and logs across all modules."""
    zone = _zone(ctx.settings.timezone)
    events = read_runtime_events(ctx.settings.data_dir, limit=event_limit)

    modules_out: list[dict] = []
    health_pills: list[dict] = []
    warnings: list[dict] = []
    active_tasks: list[dict] = []

    known_ids: set[str] = set()
    for spec in registered_modules():
        known_ids.add(spec.id)
        try:
            res = spec.collector(ctx)
        except Exception as exc:
            res = {
                "enabled": True,
                "status": "err",
                "status_label": "检测异常",
                "summary": f"状态采集失败：{type(exc).__name__}",
                "metrics": [],
                "health_pills": [
                    {
                        "module": spec.id,
                        "label": spec.name,
                        "value": "检测异常",
                        "tone": "err",
                    }
                ],
                "warnings": [{"level": "err", "message": f"{spec.name}状态采集失败：{exc}"}],
                "active_tasks": [],
                "summary_lines": [],
                "extra_views": [],
            }
        mod_warnings = [
            {
                "module": spec.id,
                "module_name": spec.name,
                "level": str(w.get("level") or "warn"),
                "message": str(w.get("message") or ""),
            }
            for w in (res.get("warnings") or [])
            if w.get("message")
        ]
        mod_entry = {
            "id": spec.id,
            "name": spec.name,
            "target_page": spec.target_page,
            "enabled": bool(res.get("enabled", True)),
            "status": str(res.get("status") or "ok"),
            "status_label": str(res.get("status_label") or "正常"),
            "summary": str(res.get("summary") or ""),
            "metrics": list(res.get("metrics") or []),
            "warnings": mod_warnings,
            "summary_lines": list(res.get("summary_lines") or []),
            "extra_views": list(res.get("extra_views") or []),
        }
        modules_out.append(mod_entry)
        health_pills.extend(res.get("health_pills") or [])
        warnings.extend(mod_warnings)
        active_tasks.extend(res.get("active_tasks") or [])

    # Auto-discover future/custom modules that emitted events without a registered collector.
    seen_extra: dict[str, list[dict]] = {}
    for ev in events:
        mod_id = ev["module"]
        if mod_id not in known_ids:
            seen_extra.setdefault(mod_id, []).append(ev)
    for mod_id, mod_events in seen_extra.items():
        has_err = any(e["level"] == "ERROR" for e in mod_events[:10])
        has_warn = any(e["level"] == "WARNING" for e in mod_events[:10])
        st = "err" if has_err else ("warn" if has_warn else "ok")
        st_label = "存在错误" if has_err else ("待关注" if has_warn else "正常")
        mod_name = module_label(mod_id)
        latest = mod_events[0]
        modules_out.append(
            {
                "id": mod_id,
                "name": mod_name,
                "target_page": "logs",
                "enabled": True,
                "status": st,
                "status_label": st_label,
                "summary": f"最近记录：{latest['ts']} · {latest['message'][:60]}",
                "metrics": [
                    {"label": "日志条数", "value": f"{len(mod_events)} 条", "tone": "neutral"}
                ],
                "warnings": [],
                "summary_lines": [],
                "extra_views": [],
            }
        )

    if ctx.system_error:
        warnings.append(
            {
                "module": "core",
                "module_name": "宿主机状态",
                "level": "warn",
                "message": f"宿主机状态检测异常：{ctx.system_error}",
            }
        )

    err_count = sum(1 for m in modules_out if m["status"] == "err")
    warn_count = sum(1 for m in modules_out if m["status"] == "warn")
    ok_count = sum(1 for m in modules_out if m["status"] == "ok")
    overall_status = "err" if err_count else ("warn" if warn_count else "ok")

    sys_logs = (ctx.system_status or {}).get("logs") or {}
    global_extra_views = []
    if sys_logs.get("tg_butler_journal"):
        global_extra_views.append(
            {
                "id": "tg_butler_journal",
                "label": "任务服务日志",
                "title": "TG-Butler 任务服务系统日志（最新在最上方 · tg-butler.service）",
                "content": str(sys_logs["tg_butler_journal"]),
            }
        )
    if sys_logs.get("tg_butler_web_journal"):
        global_extra_views.append(
            {
                "id": "tg_butler_web_journal",
                "label": "网页后台日志",
                "title": "TG-Butler 网页后台系统日志（最新在最上方 · tg-butler-web.service）",
                "content": str(sys_logs["tg_butler_web_journal"]),
            }
        )

    return {
        "generated_at": datetime.now(zone).strftime("%Y-%m-%d %H:%M:%S"),
        "timezone": ctx.settings.timezone,
        "overall": {
            "status": overall_status,
            "ok_count": ok_count,
            "warn_count": warn_count,
            "err_count": err_count,
            "warning_count": len(warnings),
            "active_task_count": len(active_tasks),
        },
        "health_pills": health_pills,
        "warnings": warnings,
        "active_tasks": active_tasks,
        "modules": modules_out,
        "events": events,
        "global_extra_views": global_extra_views,
        "poll_recommended": len(active_tasks) > 0,
        "system_error": ctx.system_error,
    }
