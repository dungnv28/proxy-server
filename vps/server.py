#!/usr/bin/env python3
import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import string
import subprocess
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote, urlparse

try:
    from telegram_bot import TelegramBotManager
except ImportError:
    TelegramBotManager = None

API_KEY = os.environ.get("PROXY_API_KEY", "")
SERVER_IP = os.environ.get("SERVER_IP", "127.0.0.1")
HTTP_PORT = int(os.environ.get("HTTP_PORT", "3128"))
LISTEN_PORT = int(os.environ.get("AGENT_PORT", "8787"))

CONFIG_DIR = "/etc/proxy-manager"
DB_JSON = os.path.join(CONFIG_DIR, "proxy_users.json")
DB_TEXT = os.path.join(CONFIG_DIR, "proxy_users.db")
ADMIN_JSON = os.path.join(CONFIG_DIR, "admin.json")
QUOTA_STATE_JSON = os.path.join(CONFIG_DIR, "quota_state.json")
TELEGRAM_JSON = os.path.join(CONFIG_DIR, "telegram.json")
SQUID_PASSWD = "/etc/squid/passwd"
SQUID_QUOTA_LOG = os.environ.get("SQUID_QUOTA_LOG", "/var/log/squid/quota.log")
SQUID_ACCESS_LOG = os.environ.get("SQUID_ACCESS_LOG", "/var/log/squid/access.log")

USER_RE = re.compile(r"^[A-Za-z0-9_.-]{3,32}$")
VALID_CYCLES = ("none", "monthly")
MONTHLY_DAYS = 30
QUOTA_POLL_INTERVAL = 2.0
LOCK = threading.Lock()
_LAST_FLUSH_TS = 0.0
_DIRTY_USERS = False
BOT = None


def now_utc():
    return datetime.now(timezone.utc)


def now_iso():
    return now_utc().strftime("%Y-%m-%d %H:%M:%S UTC")


def fmt_iso(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def parse_iso(s):
    if not s:
        return None
    try:
        return datetime.strptime(str(s), "%Y-%m-%d %H:%M:%S UTC").replace(tzinfo=timezone.utc)
    except Exception:
        return None


def next_reset_iso(cycle, base_dt=None):
    if cycle != "monthly":
        return ""
    base = base_dt or now_utc()
    return fmt_iso(base + timedelta(days=MONTHLY_DAYS))


def parse_quota_bytes(body):
    """Parse quotaBytes / quotaGB / quotaMB from API payload. Returns int or None if not provided."""
    if not isinstance(body, dict):
        return None
    if "quotaBytes" in body and body["quotaBytes"] is not None and body["quotaBytes"] != "":
        val = int(float(body["quotaBytes"]))
    elif "quotaGB" in body and body["quotaGB"] is not None and body["quotaGB"] != "":
        val = int(round(float(body["quotaGB"]) * (1024 ** 3)))
    elif "quotaMB" in body and body["quotaMB"] is not None and body["quotaMB"] != "":
        val = int(round(float(body["quotaMB"]) * (1024 ** 2)))
    else:
        return None
    if val < 0:
        raise ValueError("Gioi han dung luong khong duoc am")
    # Sanity cap: 1 PB
    if val > 1024 ** 5:
        raise ValueError("Gioi han dung luong qua lon")
    return val


def normalize_user_quota(info):
    """Ensure legacy user records always have valid quota fields."""
    changed = False
    defaults = {
        "quotaBytes": 0,
        "usedBytes": 0,
        "uploadBytes": 0,
        "downloadBytes": 0,
        "quotaCycle": "none",
        "quotaPeriodStart": info.get("createdAt") or now_iso(),
        "quotaResetAt": "",
        "quotaExceededAt": "",
        "quotaWarned80": False,
    }
    for k, v in defaults.items():
        if k not in info or info[k] is None:
            info[k] = v
            changed = True
    info["quotaBytes"] = max(0, int(info.get("quotaBytes") or 0))
    info["uploadBytes"] = max(0, int(info.get("uploadBytes") or 0))
    info["downloadBytes"] = max(0, int(info.get("downloadBytes") or 0))
    info["usedBytes"] = max(0, int(info.get("usedBytes") or 0))
    if info["quotaCycle"] not in VALID_CYCLES:
        info["quotaCycle"] = "none"
        changed = True
    if info["quotaCycle"] == "monthly" and not info.get("quotaResetAt"):
        info["quotaResetAt"] = next_reset_iso("monthly")
        changed = True
    if info["quotaCycle"] == "none" and info.get("quotaResetAt"):
        info["quotaResetAt"] = ""
        changed = True
    return changed


def hash_password(plain):
    salt = secrets.token_bytes(16)
    digest = hashlib.sha256(salt + plain.encode("utf-8")).digest()
    return base64.b64encode(salt).decode() + ":" + base64.b64encode(digest).decode()


def verify_password(plain, stored):
    if not plain or not stored or ":" not in stored:
        return False
    try:
        salt_b64, expected_b64 = stored.split(":", 1)
        salt = base64.b64decode(salt_b64)
        expected = base64.b64decode(expected_b64)
        actual = hashlib.sha256(salt + plain.encode("utf-8")).digest()
        return hmac.compare_digest(expected, actual)
    except Exception:
        return False


def ensure_admin():
    os.makedirs(CONFIG_DIR, exist_ok=True)
    if os.path.exists(ADMIN_JSON):
        return load_admin()
    default_user = os.environ.get("DEFAULT_ADMIN_USER", "admin").strip() or "admin"
    default_pass = os.environ.get("DEFAULT_ADMIN_PASSWORD", "admin")
    must_change = default_pass == "admin" or os.environ.get("FORCE_PASSWORD_CHANGE", "true").lower() == "true"
    data = {
        "username": default_user,
        "passwordHash": hash_password(default_pass),
        "mustChangePassword": must_change,
        "updatedAt": now_iso(),
    }
    save_admin(data)
    return data


def load_admin():
    try:
        with open(ADMIN_JSON, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return ensure_admin()


def save_admin(data):
    os.makedirs(CONFIG_DIR, exist_ok=True)
    tmp = ADMIN_JSON + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    os.replace(tmp, ADMIN_JSON)
    os.chmod(ADMIN_JSON, 0o600)


def gen_username(existing):
    for _ in range(200):
        u = "proxy_" + secrets.token_hex(4)
        if u not in existing:
            return u
    raise RuntimeError("Khong the tao username unique")


def gen_password():
    alphabet = string.ascii_letters + string.digits
    return "pass_" + "".join(secrets.choice(alphabet) for _ in range(12))


def load_users():
    if not os.path.exists(DB_JSON):
        return {}
    try:
        with open(DB_JSON, "r", encoding="utf-8") as f:
            users = json.load(f)
        for info in users.values():
            if isinstance(info, dict):
                normalize_user_quota(info)
        return users
    except Exception:
        return {}


def save_users_only(users):
    """Persist proxy_users.json and proxy_users.db without rewriting squid passwd or reconfiguring."""
    os.makedirs(CONFIG_DIR, exist_ok=True)
    tmp_json = DB_JSON + ".tmp"
    with open(tmp_json, "w", encoding="utf-8") as f:
        json.dump(users, f, indent=2, ensure_ascii=False)
    os.replace(tmp_json, DB_JSON)
    os.chmod(DB_JSON, 0o600)

    tmp_db = DB_TEXT + ".tmp"
    with open(tmp_db, "w", encoding="utf-8") as f:
        f.write("# Proxy Users DB - USERNAME:PASSWORD:CREATED_DATE:STATUS:QUOTA_BYTES:USED_BYTES\n")
        for u, info in users.items():
            qb = int(info.get("quotaBytes") or 0)
            ub = int(info.get("usedBytes") or 0)
            f.write(f"{u}:{info['password']}:{info['createdAt']}:{info['status']}:{qb}:{ub}\n")
    os.replace(tmp_db, DB_TEXT)
    os.chmod(DB_TEXT, 0o600)


def sync_files(users):
    save_users_only(users)

    tmp_pw = SQUID_PASSWD + ".tmp"
    open(tmp_pw, "w").close()
    for u, info in users.items():
        if info.get("status") == "active":
            subprocess.run(
                ["htpasswd", "-b", tmp_pw, u, info["password"]],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
    os.chmod(tmp_pw, 0o644)
    os.replace(tmp_pw, SQUID_PASSWD)
    subprocess.run(
        ["chown", "proxy:proxy", SQUID_PASSWD],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    subprocess.run(
        ["squid", "-k", "reconfigure"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def load_quota_state():
    if not os.path.exists(QUOTA_STATE_JSON):
        return None
    try:
        with open(QUOTA_STATE_JSON, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def save_quota_state(state):
    os.makedirs(CONFIG_DIR, exist_ok=True)
    tmp = QUOTA_STATE_JSON + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)
    os.replace(tmp, QUOTA_STATE_JSON)
    os.chmod(QUOTA_STATE_JSON, 0o600)


def parse_quota_log_line(line):
    """
    Parse custom fox_quota line:
      %ts.%03tu %[un %>st %<st %st %Ss/%03>Hs %rm
    Returns (username, upload_bytes, download_bytes, total_bytes) or None.
    """
    parts = line.split()
    if len(parts) < 7:
        return None
    username = parts[1]
    if not username or username == "-":
        return None
    status = parts[5]
    if "/407" in status or status.startswith("TCP_DENIED/"):
        return None
    try:
        up = max(0, int(parts[2]))
        down = max(0, int(parts[3]))
        total = max(0, int(parts[4]))
    except ValueError:
        return None
    if total < up + down:
        total = up + down
    if total == 0:
        return None
    return username, up, down, total


def parse_legacy_access_line(line):
    """Fallback parser for default Squid log: %ts.%03tu %6tr %>a %Ss/%03>Hs %<st %rm %ru %[un ..."""
    parts = line.split()
    if len(parts) < 8:
        return None
    username = parts[7]
    if not username or username == "-":
        return None
    status = parts[3]
    if "/407" in status or status.startswith("TCP_DENIED/"):
        return None
    try:
        down = max(0, int(parts[4]))
    except ValueError:
        return None
    if down == 0:
        return None
    return username, 0, down, down


def _read_lines_from(path, offset):
    """Read complete newline-terminated lines from path starting at byte offset. Returns (lines, new_offset)."""
    if not os.path.exists(path):
        return [], offset
    lines = []
    with open(path, "rb") as f:
        f.seek(offset)
        while True:
            pos = f.tell()
            raw = f.readline()
            if not raw:
                break
            if not raw.endswith(b"\n"):
                # Incomplete line still being written by Squid; retry next cycle
                return lines, pos
            lines.append(raw.decode("utf-8", errors="ignore"))
        return lines, f.tell()


def _init_quota_state_locked():
    """On very first run with quota tracking, seed prior usage from access.log if quota.log is empty."""
    use_quota_log = os.path.exists(SQUID_QUOTA_LOG) and os.path.getsize(SQUID_QUOTA_LOG) > 0
    users = load_users()
    if not use_quota_log and os.path.exists(SQUID_ACCESS_LOG) and users:
        seeded = False
        try:
            with open(SQUID_ACCESS_LOG, "rb") as f:
                for raw in f:
                    parsed = parse_legacy_access_line(raw.decode("utf-8", errors="ignore"))
                    if not parsed:
                        continue
                    uname, up, down, total = parsed
                    if uname in users:
                        users[uname]["uploadBytes"] += up
                        users[uname]["downloadBytes"] += down
                        users[uname]["usedBytes"] += total
                        seeded = True
            if seeded:
                save_users_only(users)
        except Exception:
            pass

    target = SQUID_QUOTA_LOG if os.path.exists(SQUID_QUOTA_LOG) else SQUID_ACCESS_LOG
    inode = 0
    offset = 0
    if os.path.exists(target):
        st = os.stat(target)
        inode = st.st_ino
        offset = st.st_size if target == SQUID_ACCESS_LOG else 0
    state = {
        "logPath": target,
        "inode": inode,
        "offset": offset,
        "updatedAt": now_iso(),
    }
    save_quota_state(state)
    return state


def apply_quota_checks(users, now_dt=None):
    """
    Apply monthly cycle auto-resets, 80% warning checks, and auto-disable proxies that hit quotaBytes.
    Returns (changed_users_json, need_squid_sync, alerts_list).
    alerts_list items: ("exceeded"|"warning80", user_snapshot_dict)
    """
    dt = now_dt or now_utc()
    ts = fmt_iso(dt)
    changed = False
    need_sync = False
    alerts = []
    for u, info in users.items():
        if normalize_user_quota(info):
            changed = True
        cycle = info.get("quotaCycle", "none")
        if cycle == "monthly":
            reset_dt = parse_iso(info.get("quotaResetAt"))
            if reset_dt and dt >= reset_dt:
                info["usedBytes"] = 0
                info["uploadBytes"] = 0
                info["downloadBytes"] = 0
                info["quotaPeriodStart"] = ts
                info["quotaResetAt"] = next_reset_iso("monthly", dt)
                info["quotaExceededAt"] = ""
                info["quotaWarned80"] = False
                info["updatedAt"] = ts
                changed = True
                if info.get("status") == "quota_exceeded":
                    info["status"] = "active"
                    need_sync = True

        qb = int(info.get("quotaBytes") or 0)
        ub = int(info.get("usedBytes") or 0)
        if qb > 0 and ub >= qb and info.get("status") == "active":
            info["status"] = "quota_exceeded"
            info["quotaExceededAt"] = ts
            info["quotaWarned80"] = True
            info["updatedAt"] = ts
            changed = True
            need_sync = True
            alerts.append(("exceeded", dict(info)))
            print(
                f"[proxy-agent] Proxy '{u}' exceeded quota ({ub}/{qb} bytes) -> auto disabled",
                flush=True,
            )
        elif qb > 0 and ub < qb and info.get("status") == "active":
            if (ub / qb) >= 0.8 and not info.get("quotaWarned80"):
                info["quotaWarned80"] = True
                info["updatedAt"] = ts
                changed = True
                alerts.append(("warning80", dict(info)))
            elif (ub / qb) < 0.8 and info.get("quotaWarned80"):
                info["quotaWarned80"] = False
                changed = True
    return changed, need_sync, alerts


def poll_quota_once(force_flush=False):
    """Tail Squid quota log (or fallback access.log), update user counters, enforce limits."""
    global _LAST_FLUSH_TS, _DIRTY_USERS
    alerts = []
    with LOCK:
        state = load_quota_state()
        if state is None:
            state = _init_quota_state_locked()

        # Automatically upgrade from legacy access.log to dedicated quota.log once Squid creates it
        active_path = SQUID_QUOTA_LOG if os.path.exists(SQUID_QUOTA_LOG) else SQUID_ACCESS_LOG
        is_quota_fmt = (active_path == SQUID_QUOTA_LOG)
        parser = parse_quota_log_line if is_quota_fmt else parse_legacy_access_line

        lines = []
        prev_path = state.get("logPath", "")
        prev_inode = int(state.get("inode") or 0)
        prev_offset = int(state.get("offset") or 0)

        if prev_path != active_path:
            # Switching log source (e.g. access.log -> quota.log): start reading new log from 0
            st = os.stat(active_path) if os.path.exists(active_path) else None
            if st:
                lines, new_offset = _read_lines_from(active_path, 0)
                state = {"logPath": active_path, "inode": st.st_ino, "offset": new_offset, "updatedAt": now_iso()}
        elif os.path.exists(active_path):
            st = os.stat(active_path)
            cur_inode = st.st_ino
            cur_size = st.st_size
            if prev_inode and (cur_inode != prev_inode or cur_size < prev_offset):
                # File rotated by logrotate: finish reading rotated .1 file if it matches old inode
                rotated = active_path + ".1"
                if os.path.exists(rotated):
                    try:
                        if os.stat(rotated).st_ino == prev_inode and os.path.getsize(rotated) > prev_offset:
                            r_lines, _ = _read_lines_from(rotated, prev_offset)
                            lines.extend(r_lines)
                    except Exception:
                        pass
                new_lines, new_offset = _read_lines_from(active_path, 0)
                lines.extend(new_lines)
                state["inode"] = cur_inode
                state["offset"] = new_offset
                state["updatedAt"] = now_iso()
            else:
                new_lines, new_offset = _read_lines_from(active_path, prev_offset)
                lines.extend(new_lines)
                state["inode"] = cur_inode
                state["offset"] = new_offset
                if new_lines:
                    state["updatedAt"] = now_iso()

        users = load_users()
        bytes_changed = False
        if lines:
            for line in lines:
                parsed = parser(line)
                if not parsed:
                    continue
                uname, up, down, total = parsed
                info = users.get(uname)
                if not info:
                    continue
                info["uploadBytes"] = int(info.get("uploadBytes") or 0) + up
                info["downloadBytes"] = int(info.get("downloadBytes") or 0) + down
                info["usedBytes"] = int(info.get("usedBytes") or 0) + total
                bytes_changed = True

        rule_changed, need_sync, alerts = apply_quota_checks(users)
        if bytes_changed or rule_changed:
            _DIRTY_USERS = True

        now_ts = time.time()
        if need_sync:
            sync_files(users)
            save_quota_state(state)
            _DIRTY_USERS = False
            _LAST_FLUSH_TS = now_ts
        elif _DIRTY_USERS or force_flush:
            save_users_only(users)
            save_quota_state(state)
            _DIRTY_USERS = False
            _LAST_FLUSH_TS = now_ts
        elif lines:
            save_quota_state(state)

    if BOT and alerts:
        for kind, snap in alerts:
            if kind == "exceeded":
                BOT.notify_quota_exceeded(snap)
            elif kind == "warning80":
                BOT.notify_quota_warning80(snap)


def quota_worker_loop():
    while True:
        try:
            poll_quota_once()
        except Exception as e:
            print(f"[proxy-agent] quota_worker error: {e}", flush=True)
        time.sleep(QUOTA_POLL_INTERVAL)


def reset_user_usage(info, now_dt=None):
    dt = now_dt or now_utc()
    ts = fmt_iso(dt)
    info["usedBytes"] = 0
    info["uploadBytes"] = 0
    info["downloadBytes"] = 0
    info["quotaPeriodStart"] = ts
    info["quotaResetAt"] = next_reset_iso(info.get("quotaCycle", "none"), dt)
    info["quotaExceededAt"] = ""
    info["quotaWarned80"] = False
    info["updatedAt"] = ts
    if info.get("status") == "quota_exceeded":
        info["status"] = "active"
        return True
    return False


def format_proxy(info):
    normalize_user_quota(info)
    u = info["username"]
    p = info["password"]
    qb = int(info.get("quotaBytes") or 0)
    ub = int(info.get("usedBytes") or 0)
    up = int(info.get("uploadBytes") or 0)
    down = int(info.get("downloadBytes") or 0)
    remaining = max(0, qb - ub) if qb > 0 else None
    percent = round(min(100.0, (ub / qb) * 100.0), 2) if qb > 0 else 0.0
    return {
        "username": u,
        "password": p,
        "ip": SERVER_IP,
        "port": HTTP_PORT,
        "protocol": "http",
        "proxyString": f"{SERVER_IP}:{HTTP_PORT}:{u}:{p}",
        "proxyUrl": f"http://{u}:{p}@{SERVER_IP}:{HTTP_PORT}",
        "status": info.get("status", "active"),
        "note": info.get("note", ""),
        "quotaBytes": qb,
        "usedBytes": ub,
        "uploadBytes": up,
        "downloadBytes": down,
        "remainingBytes": remaining,
        "quotaPercent": percent,
        "quotaCycle": info.get("quotaCycle", "none"),
        "quotaPeriodStart": info.get("quotaPeriodStart", ""),
        "quotaResetAt": info.get("quotaResetAt", ""),
        "quotaExceededAt": info.get("quotaExceededAt", ""),
        "createdAt": info.get("createdAt", ""),
        "updatedAt": info.get("updatedAt", ""),
    }


def get_system_stats():
    squid_active = (
        subprocess.run(["systemctl", "is-active", "--quiet", "squid"]).returncode == 0
    )
    mem_total = mem_avail = 0
    try:
        with open("/proc/meminfo", "r") as f:
            for line in f:
                if line.startswith("MemTotal:"):
                    mem_total = int(line.split()[1]) // 1024
                elif line.startswith("MemAvailable:"):
                    mem_avail = int(line.split()[1]) // 1024
    except Exception:
        pass
    uptime_s = 0
    try:
        with open("/proc/uptime", "r") as f:
            uptime_s = int(float(f.read().split()[0]))
    except Exception:
        pass
    return {
        "squidActive": squid_active,
        "memTotalMB": mem_total,
        "memUsedMB": max(0, mem_total - mem_avail),
        "memAvailMB": mem_avail,
        "uptimeSeconds": uptime_s,
    }


def test_single_proxy(username, password):
    proxy_url = f"http://{username}:{password}@127.0.0.1:{HTTP_PORT}"
    t0 = time.time()
    try:
        res = subprocess.run(
            [
                "curl",
                "-sS",
                "-m",
                "8",
                "-x",
                proxy_url,
                "-w",
                "\n%{http_code}",
                "http://api.ipify.org",
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )
        latency_ms = int((time.time() - t0) * 1000)
        lines = res.stdout.strip().splitlines()
        http_code = lines[-1] if lines else "0"
        exit_ip = lines[0].strip() if len(lines) >= 2 else ""
        ok = res.returncode == 0 and http_code == "200" and bool(exit_ip)
        return {
            "ok": ok,
            "httpCode": http_code,
            "exitIp": exit_ip,
            "latencyMs": latency_ms,
            "error": "" if ok else (res.stderr.strip() or f"HTTP {http_code}"),
        }
    except Exception as e:
        return {
            "ok": False,
            "httpCode": "0",
            "exitIp": "",
            "latencyMs": int((time.time() - t0) * 1000),
            "error": str(e),
        }


class Handler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def send_json(self, code, payload):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def require_auth(self):
        if not API_KEY:
            self.send_json(500, {"ok": False, "error": "PROXY_API_KEY not configured"})
            return False
        given = self.headers.get("X-API-Key", "")
        if not hmac.compare_digest(given, API_KEY):
            self.send_json(401, {"ok": False, "error": "Unauthorized"})
            return False
        return True

    def read_json(self):
        length = int(self.headers.get("Content-Length", "0") or "0")
        if length <= 0:
            return {}
        if length > 1024 * 1024:
            raise ValueError("Payload too large")
        return json.loads(self.rfile.read(length).decode("utf-8"))

    def do_GET(self):
        if not self.require_auth():
            return
        path = urlparse(self.path).path.rstrip("/")
        if path == "/api/health":
            poll_quota_once()
            with LOCK:
                users = load_users()
            total = len(users)
            active = sum(1 for u in users.values() if u.get("status") == "active")
            quota_exceeded = sum(1 for u in users.values() if u.get("status") == "quota_exceeded")
            total_used = sum(int(u.get("usedBytes") or 0) for u in users.values())
            return self.send_json(
                200,
                {
                    "ok": True,
                    "serverIp": SERVER_IP,
                    "httpPort": HTTP_PORT,
                    "protocol": "HTTP (Squid)",
                    "counts": {
                        "total": total,
                        "active": active,
                        "disabled": total - active - quota_exceeded,
                        "quotaExceeded": quota_exceeded,
                    },
                    "totalUsedBytes": total_used,
                    "system": get_system_stats(),
                },
            )
        if path == "/api/proxies":
            poll_quota_once()
            with LOCK:
                users = load_users()
            items = [format_proxy(v) for v in users.values()]
            items.sort(key=lambda x: x["createdAt"], reverse=True)
            total_used = sum(int(x.get("usedBytes") or 0) for x in items)
            return self.send_json(
                200,
                {
                    "ok": True,
                    "serverIp": SERVER_IP,
                    "httpPort": HTTP_PORT,
                    "proxies": items,
                    "totalUsedBytes": total_used,
                    "system": get_system_stats(),
                },
            )
        if path == "/api/telegram":
            if not BOT:
                return self.send_json(503, {"ok": False, "error": "Module telegram_bot.py chưa sẵn sàng."})
            return self.send_json(200, {"ok": True, "telegram": BOT.get_public_status()})
        return self.send_json(404, {"ok": False, "error": "Not found"})

    def do_POST(self):
        if not self.require_auth():
            return
        path = urlparse(self.path).path.rstrip("/")
        try:
            body = self.read_json()
        except Exception as e:
            return self.send_json(400, {"ok": False, "error": f"Invalid JSON: {e}"})

        if path == "/api/auth/login":
            username = str(body.get("username", "")).strip()
            password = str(body.get("password", ""))
            with LOCK:
                admin = load_admin()
            if not hmac.compare_digest(username, admin.get("username", "admin")) or not verify_password(
                password, admin.get("passwordHash", "")
            ):
                return self.send_json(401, {"ok": False, "error": "Sai tài khoản hoặc mật khẩu!"})
            return self.send_json(
                200,
                {
                    "ok": True,
                    "username": admin["username"],
                    "mustChangePassword": bool(admin.get("mustChangePassword", False)),
                },
            )

        if path == "/api/auth/change-password":
            current_pw = str(body.get("currentPassword", ""))
            new_pw = str(body.get("newPassword", ""))
            new_user = str(body.get("newUsername", "")).strip()
            if len(new_pw) < 6 or len(new_pw) > 128:
                return self.send_json(400, {"ok": False, "error": "Mật khẩu mới phải từ 6 đến 128 ký tự!"})
            if new_pw.lower() == "admin":
                return self.send_json(400, {"ok": False, "error": "Không được dùng lại mật khẩu mặc định 'admin'!"})
            if new_user and not USER_RE.match(new_user):
                return self.send_json(400, {"ok": False, "error": "Tên tài khoản mới không hợp lệ (3-32 ký tự)!"})
            with LOCK:
                admin = load_admin()
                if not verify_password(current_pw, admin.get("passwordHash", "")):
                    return self.send_json(401, {"ok": False, "error": "Mật khẩu hiện tại không đúng!"})
                if new_user:
                    admin["username"] = new_user
                admin["passwordHash"] = hash_password(new_pw)
                admin["mustChangePassword"] = False
                admin["updatedAt"] = now_iso()
                save_admin(admin)
                updated_user = admin["username"]
            return self.send_json(
                200,
                {
                    "ok": True,
                    "username": updated_user,
                    "mustChangePassword": False,
                    "message": "Đổi mật khẩu thành công!",
                },
            )

        if path == "/api/proxies":
            try:
                created = _create_proxies_op(body)
                return self.send_json(201, {"ok": True, "created": created})
            except LookupError as e:
                return self.send_json(409, {"ok": False, "error": str(e)})
            except ValueError as e:
                return self.send_json(400, {"ok": False, "error": str(e)})

        if path == "/api/proxies/reset-usage":
            res = _reset_usage_op(body)
            return self.send_json(200, {"ok": True, **res})

        if path == "/api/proxies/bulk-delete":
            mode = body.get("mode", "selected")
            with LOCK:
                users = load_users()
                deleted = 0
                if mode == "all":
                    deleted = len(users)
                    users = {}
                else:
                    names = body.get("usernames", [])
                    for u in names:
                        if u in users:
                            del users[u]
                            deleted += 1
                sync_files(users)
            return self.send_json(200, {"ok": True, "deleted": deleted})

        if path == "/api/proxies/test":
            u = str(body.get("username", "")).strip()
            with LOCK:
                users = load_users()
                info = users.get(u)
            if not info:
                return self.send_json(404, {"ok": False, "error": "Khong tim thay proxy"})
            result = test_single_proxy(info["username"], info["password"])
            return self.send_json(200, {"ok": True, "username": u, **result})

        if path == "/api/squid/restart":
            r = subprocess.run(["systemctl", "restart", "squid"], capture_output=True, text=True)
            ok = r.returncode == 0
            return self.send_json(
                200 if ok else 500,
                {"ok": ok, "error": r.stderr.strip(), "system": get_system_stats()},
            )

        if path == "/api/telegram":
            if not BOT:
                return self.send_json(503, {"ok": False, "error": "Module telegram_bot.py chưa sẵn sàng."})
            try:
                st = BOT.update_config(body)
                return self.send_json(200, {"ok": True, "telegram": st})
            except Exception as e:
                return self.send_json(400, {"ok": False, "error": str(e)})

        if path == "/api/telegram/test":
            if not BOT:
                return self.send_json(503, {"ok": False, "error": "Module telegram_bot.py chưa sẵn sàng."})
            try:
                r = BOT.send_test_message(body.get("chatId"))
                return self.send_json(200, {"ok": True, **r, "telegram": BOT.get_public_status()})
            except Exception as e:
                return self.send_json(400, {"ok": False, "error": str(e)})

        if path == "/api/telegram/sync-commands":
            if not BOT:
                return self.send_json(503, {"ok": False, "error": "Module telegram_bot.py chưa sẵn sàng."})
            try:
                cnt = BOT.sync_commands()
                return self.send_json(200, {"ok": True, "commandsCount": cnt, "telegram": BOT.get_public_status()})
            except Exception as e:
                return self.send_json(400, {"ok": False, "error": str(e)})

        if path == "/api/telegram/pair-code":
            if not BOT:
                return self.send_json(503, {"ok": False, "error": "Module telegram_bot.py chưa sẵn sàng."})
            code, ttl = BOT.generate_pair_code()
            return self.send_json(200, {"ok": True, "pairCode": code, "expiresIn": ttl, "telegram": BOT.get_public_status()})

        return self.send_json(404, {"ok": False, "error": "Not found"})

    def do_PUT(self):
        if not self.require_auth():
            return
        path = urlparse(self.path).path.rstrip("/")
        if path == "/api/telegram":
            if not BOT:
                return self.send_json(503, {"ok": False, "error": "Module telegram_bot.py chưa sẵn sàng."})
            try:
                body = self.read_json()
                st = BOT.update_config(body)
                return self.send_json(200, {"ok": True, "telegram": st})
            except Exception as e:
                return self.send_json(400, {"ok": False, "error": str(e)})
        if not path.startswith("/api/proxies/"):
            return self.send_json(404, {"ok": False, "error": "Not found"})
        username = unquote(path[len("/api/proxies/"):])
        try:
            body = self.read_json()
        except Exception as e:
            return self.send_json(400, {"ok": False, "error": f"Invalid JSON: {e}"})
        try:
            out = _update_proxy_op(username, body)
            return self.send_json(200, {"ok": True, "proxy": out})
        except FileNotFoundError as e:
            return self.send_json(404, {"ok": False, "error": str(e)})
        except ValueError as e:
            return self.send_json(400, {"ok": False, "error": str(e)})

    def do_DELETE(self):
        if not self.require_auth():
            return
        path = urlparse(self.path).path.rstrip("/")
        if not path.startswith("/api/proxies/"):
            return self.send_json(404, {"ok": False, "error": "Not found"})
        username = unquote(path[len("/api/proxies/"):])
        try:
            _delete_proxy_op(username)
            return self.send_json(200, {"ok": True, "deleted": username})
        except FileNotFoundError as e:
            return self.send_json(404, {"ok": False, "error": str(e)})


# ---------- Shared operations for HTTP API & Telegram Bot ----------
def _health_op():
    poll_quota_once()
    with LOCK:
        users = load_users()
    total = len(users)
    active = sum(1 for u in users.values() if u.get("status") == "active")
    quota_exceeded = sum(1 for u in users.values() if u.get("status") == "quota_exceeded")
    total_used = sum(int(u.get("usedBytes") or 0) for u in users.values())
    return {
        "ok": True,
        "serverIp": SERVER_IP,
        "httpPort": HTTP_PORT,
        "protocol": "HTTP (Squid)",
        "counts": {
            "total": total,
            "active": active,
            "disabled": total - active - quota_exceeded,
            "quotaExceeded": quota_exceeded,
        },
        "totalUsedBytes": total_used,
        "system": get_system_stats(),
    }


def _list_proxies_op():
    poll_quota_once()
    with LOCK:
        users = load_users()
    items = [format_proxy(v) for v in users.values()]
    items.sort(key=lambda x: x["createdAt"], reverse=True)
    return items


def _get_proxy_op(username):
    poll_quota_once()
    with LOCK:
        users = load_users()
        info = users.get(username)
        return format_proxy(info) if info else None


def _create_proxies_op(body):
    count = int(body.get("count", 1) or 1)
    if count < 1 or count > 100:
        raise ValueError("count phai tu 1 den 100")
    note = str(body.get("note", "")).strip()[:120]
    custom_user = str(body.get("username", "")).strip() if count == 1 else ""
    custom_pass = str(body.get("password", "")).strip() if count == 1 else ""
    parsed_quota = parse_quota_bytes(body)
    quota_bytes = 0 if parsed_quota is None else parsed_quota
    quota_cycle = str(body.get("quotaCycle", "none") or "none").strip().lower()
    if quota_cycle not in VALID_CYCLES:
        raise ValueError("quotaCycle phai la 'none' hoac 'monthly'")

    with LOCK:
        users = load_users()
        created = []
        for _ in range(count):
            if custom_user:
                if not USER_RE.match(custom_user):
                    raise ValueError("Username chi gom chu, so, _, ., - (3-32 ky tu)")
                if custom_user in users:
                    raise LookupError(f"User '{custom_user}' da ton tai")
                u = custom_user
            else:
                u = gen_username(users)

            p = custom_pass if custom_pass else gen_password()
            if len(p) < 4 or len(p) > 64 or ":" in p:
                raise ValueError("Password 4-64 ky tu va khong chua dau ':'")
            dt = now_utc()
            ts = fmt_iso(dt)
            entry = {
                "username": u,
                "password": p,
                "status": "active",
                "note": note,
                "quotaBytes": quota_bytes,
                "usedBytes": 0,
                "uploadBytes": 0,
                "downloadBytes": 0,
                "quotaCycle": quota_cycle,
                "quotaPeriodStart": ts,
                "quotaResetAt": next_reset_iso(quota_cycle, dt),
                "quotaExceededAt": "",
                "quotaWarned80": False,
                "createdAt": ts,
                "updatedAt": ts,
            }
            users[u] = entry
            created.append(format_proxy(entry))
        sync_files(users)
    return created


def _update_proxy_op(username, body):
    new_quota = parse_quota_bytes(body)
    with LOCK:
        users = load_users()
        info = users.get(username)
        if not info:
            raise FileNotFoundError("Khong tim thay proxy")
        normalize_user_quota(info)
        if body.get("regeneratePassword"):
            info["password"] = gen_password()
        elif "password" in body and str(body["password"]).strip():
            new_pass = str(body["password"]).strip()
            if len(new_pass) < 4 or len(new_pass) > 64 or ":" in new_pass:
                raise ValueError("Password 4-64 ky tu va khong chua ':'")
            info["password"] = new_pass
        if "note" in body:
            info["note"] = str(body["note"]).strip()[:120]

        dt = now_utc()
        if "quotaCycle" in body:
            qc = str(body["quotaCycle"] or "none").strip().lower()
            if qc not in VALID_CYCLES:
                raise ValueError("quotaCycle phai la 'none' hoac 'monthly'")
            prev_qc = info.get("quotaCycle", "none")
            info["quotaCycle"] = qc
            if qc == "monthly" and (prev_qc != "monthly" or not info.get("quotaResetAt")):
                info["quotaPeriodStart"] = fmt_iso(dt)
                info["quotaResetAt"] = next_reset_iso("monthly", dt)
            elif qc == "none":
                info["quotaResetAt"] = ""

        if new_quota is not None:
            info["quotaBytes"] = new_quota

        if body.get("resetUsage"):
            reset_user_usage(info, dt)

        qb = int(info.get("quotaBytes") or 0)
        ub = int(info.get("usedBytes") or 0)

        if qb == 0 or (ub / qb) < 0.8:
            info["quotaWarned80"] = False

        if "status" in body:
            st = str(body["status"]).strip().lower()
            if st not in ("active", "disabled"):
                raise ValueError("Status khong hop le")
            if st == "active" and qb > 0 and ub >= qb:
                raise ValueError("Proxy đã hết dung lượng! Hãy reset data hoặc tăng giới hạn trước khi mở lại.")
            info["status"] = st
            if st == "active":
                info["quotaExceededAt"] = ""
        else:
            if info.get("status") == "quota_exceeded" and (qb == 0 or ub < qb):
                info["status"] = "active"
                info["quotaExceededAt"] = ""
            elif info.get("status") == "active" and qb > 0 and ub >= qb:
                info["status"] = "quota_exceeded"
                info["quotaExceededAt"] = fmt_iso(dt)

        info["updatedAt"] = fmt_iso(dt)
        sync_files(users)
        return format_proxy(info)


def _reset_usage_op(body):
    mode = str(body.get("mode", "selected") or "selected").strip().lower()
    with LOCK:
        users = load_users()
        reset_count = 0
        need_sync = False
        targets = list(users.keys()) if mode == "all" else [str(x).strip() for x in (body.get("usernames") or [])]
        if not targets and body.get("username"):
            targets = [str(body.get("username")).strip()]
        dt = now_utc()
        for u in targets:
            info = users.get(u)
            if not info:
                continue
            if reset_user_usage(info, dt):
                need_sync = True
            reset_count += 1
        if need_sync:
            sync_files(users)
        elif reset_count > 0:
            save_users_only(users)
    return {"reset": reset_count, "reactivated": need_sync}


def _delete_proxy_op(username):
    with LOCK:
        users = load_users()
        if username not in users:
            raise FileNotFoundError("Khong tim thay proxy")
        del users[username]
        sync_files(users)


def _test_proxy_op(username):
    with LOCK:
        users = load_users()
        info = users.get(username)
    if not info:
        return {"ok": False, "error": "Khong tim thay proxy", "httpCode": "404", "latencyMs": 0}
    return test_single_proxy(info["username"], info["password"])


def _restart_squid_op():
    r = subprocess.run(["systemctl", "restart", "squid"], capture_output=True, text=True)
    return r.returncode == 0, r.stderr.strip()


if __name__ == "__main__":
    os.makedirs(CONFIG_DIR, exist_ok=True)
    with LOCK:
        ensure_admin()
        users = load_users()
        apply_quota_checks(users)
        sync_files(users)
    poll_quota_once(force_flush=True)
    if TelegramBotManager is not None:
        BOT = TelegramBotManager(
            TELEGRAM_JSON,
            {
                "health": _health_op,
                "list_proxies": _list_proxies_op,
                "get_proxy": _get_proxy_op,
                "create_proxies": _create_proxies_op,
                "update_proxy": _update_proxy_op,
                "reset_usage": _reset_usage_op,
                "delete_proxy": _delete_proxy_op,
                "test_proxy": _test_proxy_op,
                "restart_squid": _restart_squid_op,
            },
        )
        BOT.start()
    t = threading.Thread(target=quota_worker_loop, daemon=True)
    t.start()
    print(
        f"[proxy-agent] Listening on 0.0.0.0:{LISTEN_PORT} (Squid {SERVER_IP}:{HTTP_PORT}, quota log={SQUID_QUOTA_LOG})",
        flush=True,
    )
    ThreadingHTTPServer(("0.0.0.0", LISTEN_PORT), Handler).serve_forever()
