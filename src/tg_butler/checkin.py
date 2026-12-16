from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime
from zoneinfo import ZoneInfo

from telethon import events

from tg_butler.config import Checkin
from tg_butler.notify import Notifier
from tg_butler.runtime_log import append_runtime_event
from tg_butler.store import Store

log = logging.getLogger(__name__)


def match_response(job: Checkin, message, command_id: int) -> str | None:
    if message.sender_id != job.responder_id:
        return None
    if message.id <= command_id:
        return None
    reply_id = message.reply_to_msg_id
    if reply_id != command_id and (job.require_reply or reply_id is not None):
        return None
    text = message.raw_text or ""
    if job.failure_pattern and re.search(job.failure_pattern, text):
        return "rejected"
    if job.success_pattern and re.search(job.success_pattern, text):
        return "confirmed"
    return None


async def run_checkin(
    client,
    job: Checkin,
    store: Store,
    notifier: Notifier,
    timezone: str,
    account_name: str | None = None,
    chat_name: str | None = None,
) -> None:
    day = datetime.now(ZoneInfo(timezone)).date().isoformat()
    if not store.claim("checkin", job.name, day):
        return
    store_path = getattr(store, "path", None)
    data_dir = store_path.parent if store_path is not None else None
    target_chat = chat_name or str(job.chat_id)
    loop = asyncio.get_running_loop()
    result = loop.create_future()
    sent = None
    early: list = []

    async def handler(event):
        if event.sender_id != job.responder_id:
            return
        if sent is None:
            if len(early) < 100:
                early.append(event.message)
            return
        status = match_response(job, event.message, sent.id)
        if status and not result.done():
            result.set_result((status, event.message.raw_text or "（非文本回复）"))

    builder = events.NewMessage(chats=[job.chat_id], incoming=True)
    if job.responder_id:
        client.add_event_handler(handler, builder)
    try:
        # Claim is committed before this call. Never retry an ambiguous command send.
        sent = await client.send_message(job.chat_id, job.command, parse_mode=None)
        store.finish("checkin", job.name, day, "sent", str(sent.id))
        notifier.enqueue(f"📤 {job.name}：签到命令已发送（消息 {sent.id}）。")
        if data_dir is not None:
            append_runtime_event(
                data_dir,
                "checkin",
                "INFO",
                f"定时签到「{job.name}」已发送命令至「{target_chat}」（消息 {sent.id}）",
                timezone_name=timezone,
            )
        if not job.responder_id:
            return
        for message in early:
            status = match_response(job, message, sent.id)
            if status and not result.done():
                result.set_result((status, message.raw_text or "（非文本回复）"))
        try:
            status, reply_text = await asyncio.wait_for(result, timeout=job.timeout_seconds)
        except TimeoutError:
            status = "timeout"
            reply_text = "未收到符合规则的回复"
        store.finish("checkin", job.name, day, status, str(sent.id))
        labels = {
            "confirmed": "✅ 签到成功",
            "rejected": "❌ 签到失败",
            "timeout": "⏳ 等待超时，结果尚未确认",
        }
        if data_dir is not None:
            lvl = (
                "INFO"
                if status == "confirmed"
                else ("WARNING" if status == "timeout" else "ERROR")
            )
            short_reply = " ".join(str(reply_text or "").split())[:120]
            append_runtime_event(
                data_dir,
                "checkin",
                lvl,
                f"定时签到「{job.name}」结果：{labels[status]}（群组：{target_chat}，回复：{short_reply}）",
                timezone_name=timezone,
            )
        notifier.enqueue(
            f"{labels[status]}\n"
            f"任务：{job.name}\n"
            f"账号：{account_name or job.account_id}\n"
            f"群组：{chat_name or str(job.chat_id)}（{job.chat_id}）\n"
            f"签到结果：{labels[status]}\n"
            f"收到回复：{reply_text}"
        )
    except Exception as exc:
        # A network error can occur after Telegram accepted a command.
        # 'uncertain' deliberately avoids claiming that nothing was sent.
        status = "uncertain" if sent is None else "error"
        store.finish("checkin", job.name, day, status, type(exc).__name__)
        if data_dir is not None:
            append_runtime_event(
                data_dir,
                "checkin",
                "ERROR",
                f"定时签到「{job.name}」执行异常（{type(exc).__name__}，群组：{target_chat}）",
                timezone_name=timezone,
            )
        notifier.enqueue(
            f"⚠️ {job.name}：执行异常（{type(exc).__name__}），"
            "请检查群内记录；为避免重复签到，本日不会自动重发。"
        )
        log.error("Check-in %s failed (%s)", job.name, type(exc).__name__)
    finally:
        if job.responder_id:
            client.remove_event_handler(handler, builder)
        if not result.done():
            result.cancel()
