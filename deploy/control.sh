#!/usr/bin/env bash
# Narrow privileged helper: no caller-controlled unit, path or command.
set -euo pipefail
[[ $# -eq 1 ]] || exit 2
case "$1" in
    status) /usr/bin/systemctl is-active tg-butler.service || true ;;
    start) /usr/bin/systemctl reset-failed tg-butler.service; /usr/bin/systemctl start tg-butler.service ;;
    stop) /usr/bin/systemctl stop tg-butler.service ;;
    restart) /usr/bin/systemctl restart tg-butler.service ;;
    logs) /usr/bin/journalctl -u tg-butler.service -n 80 --no-pager ;;
    media-status)
        /usr/bin/python3 - <<'PY'
import datetime as dt
import json
from pathlib import Path
import re
import subprocess

CST = dt.timezone(dt.timedelta(hours=8))

def out(cmd, timeout=8):
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
        return p.returncode, (p.stdout or "").strip(), (p.stderr or "").strip()
    except Exception as exc:
        return 1, "", str(exc)

def fmt_iso_ts(raw_ts: str) -> str:
    s = raw_ts.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    m = re.match(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.\d+)?([+-]\d{2}:?\d{2})$", s)
    if m:
        base, off = m.group(1), m.group(2)
        if ":" not in off:
            off = off[:3] + ":" + off[3:]
        s = base + off
    try:
        return dt.datetime.fromisoformat(s).astimezone(CST).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return raw_ts[:19].replace("T", " ")

def zh_systemd_msg(msg: str) -> str:
    if msg.startswith("Starting tg-butler.service"):
        return "正在启动 TG-Butler 任务服务..."
    if msg.startswith("Started tg-butler.service"):
        return "TG-Butler 任务服务已启动"
    if msg.startswith("Stopping tg-butler.service"):
        return "正在停止 TG-Butler 任务服务..."
    if msg.startswith("Stopped tg-butler.service"):
        return "TG-Butler 任务服务已停止"
    if msg.startswith("tg-butler.service: Deactivated successfully"):
        return "TG-Butler 任务服务已正常退出"
    if msg.startswith("tg-butler.service: Consumed "):
        return "本次运行资源消耗：" + msg.split("Consumed ", 1)[1].replace("CPU time", "CPU 时间").replace("memory peak", "内存峰值")
    if msg.startswith("Starting emby-google-drive.service"):
        return "正在启动 Emby Google Drive 只读挂载服务..."
    if msg.startswith("Started emby-google-drive.service"):
        return "Emby Google Drive 只读挂载服务已启动"
    if msg.startswith("Stopping emby-google-drive.service"):
        return "正在停止 Emby Google Drive 挂载服务..."
    if msg.startswith("Stopped emby-google-drive.service"):
        return "Emby Google Drive 挂载服务已停止"
    m = re.search(r"TG-Butler started:\s*(\d+)\s*groups,\s*(\d+)\s*check-ins,\s*timezone=(\S+)", msg)
    if m:
        return f"TG-Butler 已就绪：监控群组 {m.group(1)} 个，定时签到 {m.group(2)} 个，时区 {m.group(3)}"
    m = re.search(r"Media watch chats not in account (\S+) dialogs:\s*(.+)$", msg)
    if m:
        return f"[警告] 账号 {m.group(1)} 会话中未找到监听频道：{m.group(2)}"
    if "GetChannelDifferenceRequest" in msg:
        return "[警告] Telegram 服务端同步频道消息临时波动（将自动重试）"
    if "GetDialogsRequest" in msg:
        return "[警告] Telegram 获取会话列表遇到服务端临时波动（将自动重试）"
    m = re.search(r"vfs cache:\s*(.+)$", msg)
    if m:
        return "rclone VFS 缓存状态：" + m.group(1)
    return msg

def format_journal(raw: str) -> str:
    lines = []
    for line in raw.splitlines():
        line = line.strip()
        if not line or line.startswith("-- "):
            continue
        m = re.match(r"^(\d{4}-\d{2}-\d{2}T\S+)\s+\S+\s+[^:]+:\s*(.*)$", line)
        if m:
            ts = fmt_iso_ts(m.group(1))
            msg = zh_systemd_msg(m.group(2).strip())
            lines.append(f"[{ts}] {msg}")
        else:
            lines.append(zh_systemd_msg(line))
    return "\n".join(reversed(lines))

def zh_emby_msg(msg: str) -> str:
    m = re.match(r"^Info App: Starting entry point (.+)$", msg)
    if m:
        return f"[信息] 正在加载模块：{m.group(1)}"
    m = re.match(r"^Info App: Entry point completed: (.+?)\. Duration: ([0-9.E+-]+) seconds$", msg)
    if m:
        return f"[信息] 模块加载完成：{m.group(1)}（耗时 {m.group(2)} 秒）"
    if msg == "Info App: All entry points have started":
        return "[信息] Emby 全部核心模块已启动完成"
    m = re.match(r"^Info Notifications: Registering event factory (.+)$", msg)
    if m:
        return f"[信息] 注册通知事件工厂：{m.group(1)}"
    m = re.match(r"^Info Server: (.+)$", msg)
    if m:
        return f"[信息] Emby 服务：{m.group(1)}"
    m = re.match(r"^Info LibraryMonitor: (.+)$", msg)
    if m:
        return f"[信息] 媒体库监控：{m.group(1)}"
    m = re.match(r"^Info TaskManager: (.+)$", msg)
    if m:
        return f"[信息] 计划任务：{m.group(1)}"
    m = re.match(r"^Info HttpServer: (.+)$", msg)
    if m:
        return f"[信息] HTTP 服务：{m.group(1)}"
    m = re.match(r"^Info ([^:]+): (.+)$", msg)
    if m:
        return f"[信息] {m.group(1)}：{m.group(2)}"
    m = re.match(r"^Warn ([^:]+): (.+)$", msg)
    if m:
        return f"[警告] {m.group(1)}：{m.group(2)}"
    m = re.match(r"^Error ([^:]+): (.+)$", msg)
    if m:
        return f"[错误] {m.group(1)}：{m.group(2)}"
    return msg

def format_docker_logs(raw: str) -> str:
    lines = []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        m = re.match(r"^(\d{4}-\d{2}-\d{2}T\S+)\s+(.*)$", line)
        if m:
            ts = fmt_iso_ts(m.group(1))
            lines.append(f"[{ts}] {zh_emby_msg(m.group(2).strip())}")
        else:
            lines.append(zh_emby_msg(line))
    return "\n".join(reversed(lines))

def format_archive_logs(raw: str) -> str:
    lines = []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        line = (
            line.replace("Nothing to archive in ", "暂存归档目录为空，无需搬运：")
            .replace("Starting archive from ", "开始归档搬运：")
            .replace("Archive finished successfully.", "Google Drive 归档搬运完成。")
            .replace("Another tg-archive-to-drive run is already in progress; exiting.", "已有归档任务正在运行，跳过本次触发。")
        )
        lines.append(line)
    return "\n".join(reversed(lines))

download_dir = Path("/Aurora/TG-Emby")
cfg = Path("/opt/tg-butler/config.yaml")
if cfg.is_file():
    try:
        in_media = False
        for line in cfg.read_text(encoding="utf-8").splitlines():
            if re.match(r"^media_download\s*:", line):
                in_media = True
                continue
            if in_media and re.match(r"^\S", line):
                break
            if in_media:
                m = re.match(r"^\s+download_dir\s*:\s*(.+)$", line)
                if m:
                    d = m.group(1).strip().strip("'\"")
                    if d:
                        p = Path(d)
                        download_dir = p if p.is_absolute() else (cfg.parent / p)
                    break
    except Exception:
        pass

_, tgb_state, _ = out(["/usr/bin/systemctl", "is-active", "tg-butler.service"])
_, ed_state, _ = out(["/usr/bin/systemctl", "is-active", "emby-google-drive.service"])
rc_mp, _, _ = out(["/usr/bin/mountpoint", "-q", "/srv/emby-drive/TG-Emby"])
rc_emby, emby_raw, _ = out([
    "/usr/bin/docker", "inspect", "-f",
    "{{.State.Status}}|{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}",
    "emby-emby-1",
])
emby_status, emby_health = (emby_raw.split("|", 1) + ["unknown"])[:2] if rc_emby == 0 and "|" in emby_raw else ("unknown", "unknown")

inbox_files = []
file_count = 0
total_bytes = 0
gdrive_count = 0
gdrive_bytes = 0
if download_dir.is_dir():
    for entry in download_dir.rglob("*"):
        if not entry.is_file():
            continue
        if entry.name.startswith("."):
            continue
        try:
            st = entry.stat()
        except OSError:
            continue
        rel = str(entry.relative_to(download_dir))
        if rel == "_to_gdrive" or rel.startswith("_to_gdrive/"):
            gdrive_count += 1
            gdrive_bytes += st.st_size
        else:
            file_count += 1
            total_bytes += st.st_size
        inbox_files.append({
            "name": rel,
            "size": st.st_size,
            "mtime": dt.datetime.fromtimestamp(st.st_mtime, CST).strftime("%Y-%m-%d %H:%M:%S"),
            "ts": st.st_mtime,
        })
    inbox_files.sort(key=lambda x: x["ts"], reverse=True)

_, tgb_journal, _ = out(["/usr/bin/journalctl", "-u", "tg-butler.service", "-n", "60", "--no-pager", "-o", "short-iso"])
_, ed_journal, _ = out(["/usr/bin/journalctl", "-u", "emby-google-drive.service", "-n", "30", "--no-pager", "-o", "short-iso"])
p_emby = subprocess.run(["/usr/bin/docker", "logs", "--timestamps", "--tail", "40", "emby-emby-1"], capture_output=True, text=True, timeout=8, check=False)
emby_logs_raw = ((p_emby.stdout or "") + "\n" + (p_emby.stderr or "")).strip()

gdrive_index_path = Path("/opt/tg-butler/data/gdrive-index.json")
archived_count = 0
archived_bytes = 0
if gdrive_index_path.is_file():
    try:
        idx_map = json.loads(gdrive_index_path.read_text(encoding="utf-8"))
        if isinstance(idx_map, dict):
            archived_count = len(idx_map)
            archived_bytes = sum(int(v or 0) for v in idx_map.values())
    except Exception:
        pass

drive_log_path = Path("/var/log/drive-sync.log")
legacy_log_path = Path("/var/log/tg-archive-to-drive.log")
archive_log_raw = ""
if drive_log_path.is_file():
    archive_log_raw = "\n".join(drive_log_path.read_text(encoding="utf-8", errors="replace").splitlines()[-80:])
elif legacy_log_path.is_file():
    archive_log_raw = "\n".join(legacy_log_path.read_text(encoding="utf-8", errors="replace").splitlines()[-50:])

print(json.dumps({
    "tg_butler_service": tgb_state or "unknown",
    "emby_drive_service": ed_state or "unknown",
    "emby_drive_mounted": rc_mp == 0,
    "emby_container": {"status": emby_status, "health": emby_health},
    "inbox": {
        "dir": str(download_dir),
        "exists": download_dir.is_dir(),
        "file_count": file_count,
        "total_bytes": total_bytes,
        "to_gdrive_count": gdrive_count,
        "to_gdrive_bytes": gdrive_bytes,
        "archived_count": archived_count,
        "archived_bytes": archived_bytes,
        "files": [{"name": f["name"], "size": f["size"], "mtime": f["mtime"]} for f in inbox_files[:25]],
    },
    "logs": {
        "tg_butler_journal": format_journal(tgb_journal),
        "emby_drive_journal": format_journal(ed_journal),
        "emby_container_logs": format_docker_logs(emby_logs_raw),
        "archive_log": format_archive_logs(archive_log_raw),
    },
}, ensure_ascii=False))
PY
        ;;
    drive-rules-get)
        exec /usr/local/sbin/drive-sync.py --get-rules
        ;;
    drive-rules-save)
        exec /usr/bin/systemd-run --quiet --pipe --wait --collect /usr/local/sbin/drive-sync.py --save-rules
        ;;
    drive-rules-run)
        exec /usr/local/sbin/drive-sync.py --run-rule-async
        ;;
    update)
        if /usr/bin/systemctl is-active --quiet tg-butler-update.service; then
            printf '更新已在进行中，请稍后刷新页面查看结果。\n'
            exit 0
        fi
        /usr/bin/systemctl reset-failed tg-butler-update.service >/dev/null 2>&1 || true
        /usr/bin/systemd-run --unit=tg-butler-update.service --collect --no-block \
            /usr/bin/bash /opt/tg-butler/deploy/update.sh
        printf '更新已开始，网页会短暂断开；完成后请刷新页面确认版本和服务状态。\n'
        ;;
    *) exit 2 ;;
esac
