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
import fcntl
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
    if msg.startswith("Starting tg-butler-web.service"):
        return "正在启动 TG-Butler 网页后台..."
    if msg.startswith("Started tg-butler-web.service"):
        return "TG-Butler 网页后台已启动"
    if msg.startswith("Stopping tg-butler-web.service"):
        return "正在停止 TG-Butler 网页后台..."
    if msg.startswith("Stopped tg-butler-web.service"):
        return "TG-Butler 网页后台已停止"
    if msg.startswith("tg-butler-web.service: Deactivated successfully"):
        return "TG-Butler 网页后台已正常退出"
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
    m_cons = re.search(r"Consumed (.+)$", msg)
    if m_cons:
        return "本次运行资源消耗：" + m_cons.group(1).replace("CPU time", "CPU 时间").replace("memory peak", "内存峰值")
    m_drv = re.match(r"^(Starting|Started|Stopping|Stopped)\s+(emby-(?:google-drive|gdrive)[^.\s]*\.service)", msg)
    if m_drv:
        verb = {
            "Starting": "正在启动",
            "Started": "已启动",
            "Stopping": "正在停止",
            "Stopped": "已停止",
        }[m_drv.group(1)]
        return f"{verb} Google Drive 挂载服务（{m_drv.group(2)}）"
    if "Main process exited" in msg and "status=143" in msg:
        return "[历史重启] 挂载进程收到停止/重启信号退出 (SIGTERM/143)"
    if "Failed with result 'exit-code'" in msg:
        return "[历史重启] 旧挂载进程退出记录（若上方显示运行中，服务已恢复正常）"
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
    return clip_lines_top(list(reversed(lines)), 3600)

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
    return clip_lines_top(list(reversed(lines)), 3600)

def clip_lines_top(lines: list[str], max_chars: int = 3500) -> str:
    out = []
    total = 0
    for ln in lines:
        if len(ln) > 260:
            ln = ln[:257] + "..."
        if total + len(ln) + 1 > max_chars and out:
            break
        out.append(ln)
        total += len(ln) + 1
    return "\n".join(out)

def format_archive_logs(raw: str) -> str:
    lines = []
    for line in raw.splitlines():
        s = line.strip()
        if not s:
            continue
        s = re.sub(r"^\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\s+CST\]", r"[\1]", s)
        m_pre = re.match(r"^(\[[^\]]+\]\s+\[[^\]]+\]\s+)(.*)$", s)
        prefix, body = (m_pre.group(1), m_pre.group(2)) if m_pre else ("", s)
        body_clean = re.sub(r"^(?:<\d+>)?INFO\s*:\s*", "", body).strip()
        if not body_clean or body_clean == "Transferring:" or body_clean.startswith("* "):
            continue
        if "HTTP response code 429" in body_clean or "automated queries" in body_clean or "<!doctype html" in body_clean.lower() or "<html>" in body_clean.lower():
            m_file = re.match(r"^(?:<\d+>)?ERROR\s*:\s*(.+?):\s*Failed to copy:", body)
            if m_file:
                body_out = f"[限流重试] {m_file.group(1)}（Google 429 临时限流，下轮巡检自动续传）"
            else:
                body_out = "[限流重试] Google Drive 429 临时限流（下轮巡检自动续传）"
            lines.append(prefix + body_out)
            continue
        if body_clean.endswith(": Copied (new)"):
            body_out = "已上传（新文件）：" + body_clean[:-len(": Copied (new)")]
        elif body_clean.endswith(": Copied (replaced existing)"):
            body_out = "已更新覆盖：" + body_clean[:-len(": Copied (replaced existing)")]
        elif body_clean.endswith(": Deleted"):
            body_out = "已清理源文件：" + body_clean[:-len(": Deleted")]
        elif body_clean.startswith("Transferred:"):
            body_out = "传输统计：" + body_clean[len("Transferred:"):].strip()
        elif body_clean.startswith("Elapsed time:"):
            body_out = "本次耗时：" + body_clean[len("Elapsed time:"):].strip()
        elif re.search(r"\bETA\b", body_clean) and "/" in body_clean:
            body_out = "实时进度：" + body_clean
        else:
            body_out = (
                body_clean.replace("Nothing to archive in ", "暂存归档目录为空，无需搬运：")
                .replace("Starting archive from ", "开始归档搬运：")
                .replace("Archive finished successfully.", "Google Drive 归档搬运完成。")
                .replace("Another tg-archive-to-drive run is already in progress; exiting.", "已有归档任务正在运行，跳过本次触发。")
            )
        lines.append(prefix + body_out)
    return clip_lines_top(list(reversed(lines)), 3600)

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
_, tgb_web_state, _ = out(["/usr/bin/systemctl", "is-active", "tg-butler-web.service"])
_, ed_state, _ = out(["/usr/bin/systemctl", "is-active", "emby-google-drive.service"])
rc_mp, _, _ = out(["/usr/bin/mountpoint", "-q", "/srv/emby-drive/TG-Emby"])
rc_emby, emby_raw, _ = out([
    "/usr/bin/docker", "inspect", "-f",
    "{{.State.Status}}|{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}",
    "emby-emby-1",
])
emby_status, emby_health = (emby_raw.split("|", 1) + ["unknown"])[:2] if rc_emby == 0 and "|" in emby_raw else ("unknown", "unknown")
rc_flare, flare_raw, _ = out([
    "/usr/bin/docker", "inspect", "-f",
    "{{.State.Status}}|{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}",
    "tg-butler-flaresolverr",
])
flare_status, flare_health = (
    (flare_raw.split("|", 1) + ["none"])[:2]
    if rc_flare == 0 and "|" in flare_raw
    else ("not_installed", "none")
)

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

def mount_unit_for_rule(rid: str) -> str:
    if rid == "tg-emby":
        return "emby-google-drive.service"
    if rid == "googledrive-emby":
        return "emby-google-drive-library.service"
    return f"emby-gdrive-{rid}.service"

rules_data = []
rules_file = Path("/opt/emby-drive/drive-sync-rules.json")
if rules_file.is_file():
    try:
        loaded = json.loads(rules_file.read_text(encoding="utf-8"))
        rules_data = loaded.get("rules") or []
    except Exception:
        rules_data = []

state_data = {}
state_file = Path("/opt/emby-drive/drive-sync-state.json")
if state_file.is_file():
    try:
        state_data = json.loads(state_file.read_text(encoding="utf-8"))
    except Exception:
        state_data = {}

drive_mounts = []
mount_units = []
drive_sync_active = []
for rule in rules_data:
    rid = str(rule.get("id") or "")
    if not rid:
        continue
    lock_path = Path(f"/run/drive-sync-{rid}.lock")
    is_running = False
    if lock_path.exists():
        try:
            with lock_path.open("a+", encoding="utf-8") as lfh:
                try:
                    fcntl.flock(lfh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    fcntl.flock(lfh.fileno(), fcntl.LOCK_UN)
                except BlockingIOError:
                    is_running = True
        except OSError:
            pass
    if is_running:
        st_r = state_data.get(rid) or {}
        dest_name = rule.get("drive_folder_name") or rid
        if rule.get("drive_subdir"):
            dest_name += "/" + str(rule.get("drive_subdir")).strip("/")
        drive_sync_active.append({
            "id": rid,
            "name": rule.get("name") or rid,
            "mode": rule.get("mode") or "copy",
            "src_dir": rule.get("src_dir") or "",
            "dest": dest_name,
            "since": st_r.get("running_since") or "",
            "progress": st_r.get("running_progress") or "后台上传中...",
        })
    if rule.get("mount_enabled") and rule.get("mount_path"):
        unit = mount_unit_for_rule(rid)
        mount_units.append(unit)
        _, svc_st, _ = out(["/usr/bin/systemctl", "is-active", unit])
        mp_rc, _, _ = out(["/usr/bin/mountpoint", "-q", str(rule.get("mount_path"))])
        drive_mounts.append({
            "id": rid,
            "name": rule.get("name") or rid,
            "unit": unit,
            "mount_path": str(rule.get("mount_path")),
            "library_name": rule.get("emby_library_name") or "",
            "service": svc_st or "unknown",
            "mounted": mp_rc == 0,
        })

if not mount_units:
    mount_units = ["emby-google-drive.service"]

_, tgb_journal, _ = out(["/usr/bin/journalctl", "-u", "tg-butler.service", "-n", "60", "--no-pager", "-o", "short-iso"])
_, tgb_web_journal, _ = out(["/usr/bin/journalctl", "-u", "tg-butler-web.service", "-n", "50", "--no-pager", "-o", "short-iso"])
j_cmd = ["/usr/bin/journalctl"]
for u in mount_units:
    j_cmd.extend(["-u", u])
j_cmd.extend(["-n", "45", "--no-pager", "-o", "short-iso"])
_, ed_journal, _ = out(j_cmd)
p_emby = subprocess.run(["/usr/bin/docker", "logs", "--timestamps", "--tail", "40", "emby-emby-1"], capture_output=True, text=True, timeout=8, check=False)
emby_logs_raw = ((p_emby.stdout or "") + "\n" + (p_emby.stderr or "")).strip()
flare_logs_raw = ""
if rc_flare == 0:
    p_flare = subprocess.run(["/usr/bin/docker", "logs", "--timestamps", "--tail", "40", "tg-butler-flaresolverr"], capture_output=True, text=True, timeout=8, check=False)
    flare_logs_raw = ((p_flare.stdout or "") + "\n" + (p_flare.stderr or "")).strip()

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
    archive_log_raw = "\n".join(drive_log_path.read_text(encoding="utf-8", errors="replace").splitlines()[-150:])
elif legacy_log_path.is_file():
    archive_log_raw = "\n".join(legacy_log_path.read_text(encoding="utf-8", errors="replace").splitlines()[-50:])

print(json.dumps({
    "tg_butler_service": tgb_state or "unknown",
    "tg_butler_web_service": tgb_web_state or "unknown",
    "emby_drive_service": ed_state or "unknown",
    "emby_drive_mounted": rc_mp == 0,
    "drive_mounts": drive_mounts,
    "drive_sync_active": drive_sync_active,
    "emby_container": {"status": emby_status, "health": emby_health},
    "flaresolverr_container": {"status": flare_status, "health": flare_health},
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
        "tg_butler_web_journal": format_journal(tgb_web_journal),
        "emby_drive_journal": format_journal(ed_journal),
        "emby_container_logs": format_docker_logs(emby_logs_raw),
        "flaresolverr_logs": format_docker_logs(flare_logs_raw) if flare_logs_raw else "",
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
    ssh-info)
        /usr/bin/python3 - <<'PY'
import ipaddress
import json
import re
import shutil
import socket
import subprocess
import urllib.request

port = 22
user = "root"
sshd = shutil.which("sshd") or "/usr/sbin/sshd"
try:
    out = subprocess.check_output([sshd, "-T"], text=True, stderr=subprocess.DEVNULL, timeout=3)
    for line in out.splitlines():
        parts = line.split(None, 1)
        if len(parts) == 2:
            key, val = parts[0].lower(), parts[1].strip().lower()
            if key == "port" and val.isdigit():
                port = int(val)
            elif key == "permitrootlogin" and val == "no":
                user = ""
except Exception:
    pass

if not user:
    try:
        with open("/etc/passwd", encoding="utf-8") as fh:
            for line in fh:
                fields = line.split(":")
                if len(fields) >= 7 and fields[2].isdigit() and 1000 <= int(fields[2]) < 65534:
                    if not fields[6].strip().endswith(("nologin", "false")):
                        user = fields[0]
                        break
    except Exception:
        pass
    user = user or "root"

public_ip = ""
ip_bin = shutil.which("ip") or "/usr/sbin/ip"
try:
    out = subprocess.check_output(
        [ip_bin, "-4", "-o", "addr", "show", "scope", "global"],
        text=True,
        stderr=subprocess.DEVNULL,
        timeout=2,
    )
    for line in out.splitlines():
        m = re.search(r"\binet\s+(\d+\.\d+\.\d+\.\d+)/", line)
        if m:
            addr = ipaddress.ip_address(m.group(1))
            if addr.is_global:
                public_ip = str(addr)
                break
except Exception:
    pass

if not public_ip:
    for url in ("https://api.ipify.org", "https://ifconfig.me/ip"):
        try:
            with urllib.request.urlopen(url, timeout=2) as resp:
                candidate = resp.read().decode("utf-8", errors="ignore").strip()
                addr = ipaddress.ip_address(candidate)
                if addr.version == 4 and addr.is_global:
                    public_ip = str(addr)
                    break
        except Exception:
            continue

print(json.dumps({
    "port": port,
    "user": user,
    "public_ip": public_ip,
    "hostname": socket.gethostname(),
}, ensure_ascii=False))
PY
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
