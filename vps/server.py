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
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote, urlparse

API_KEY = os.environ.get("PROXY_API_KEY", "")
SERVER_IP = os.environ.get("SERVER_IP", "127.0.0.1")
HTTP_PORT = int(os.environ.get("HTTP_PORT", "3128"))
LISTEN_PORT = int(os.environ.get("AGENT_PORT", "8787"))

CONFIG_DIR = "/etc/proxy-manager"
DB_JSON = os.path.join(CONFIG_DIR, "proxy_users.json")
DB_TEXT = os.path.join(CONFIG_DIR, "proxy_users.db")
ADMIN_JSON = os.path.join(CONFIG_DIR, "admin.json")
SQUID_PASSWD = "/etc/squid/passwd"

USER_RE = re.compile(r"^[A-Za-z0-9_.-]{3,32}$")
LOCK = threading.Lock()


def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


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
            return json.load(f)
    except Exception:
        return {}


def sync_files(users):
    os.makedirs(CONFIG_DIR, exist_ok=True)
    tmp_json = DB_JSON + ".tmp"
    with open(tmp_json, "w", encoding="utf-8") as f:
        json.dump(users, f, indent=2, ensure_ascii=False)
    os.replace(tmp_json, DB_JSON)
    os.chmod(DB_JSON, 0o600)

    tmp_db = DB_TEXT + ".tmp"
    with open(tmp_db, "w", encoding="utf-8") as f:
        f.write("# Proxy Users DB - USERNAME:PASSWORD:CREATED_DATE:STATUS\n")
        for u, info in users.items():
            f.write(f"{u}:{info['password']}:{info['createdAt']}:{info['status']}\n")
    os.replace(tmp_db, DB_TEXT)
    os.chmod(DB_TEXT, 0o600)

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


def format_proxy(info):
    u = info["username"]
    p = info["password"]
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
            with LOCK:
                users = load_users()
            total = len(users)
            active = sum(1 for u in users.values() if u.get("status") == "active")
            return self.send_json(
                200,
                {
                    "ok": True,
                    "serverIp": SERVER_IP,
                    "httpPort": HTTP_PORT,
                    "protocol": "HTTP (Squid)",
                    "counts": {"total": total, "active": active, "disabled": total - active},
                    "system": get_system_stats(),
                },
            )
        if path == "/api/proxies":
            with LOCK:
                users = load_users()
            items = [format_proxy(v) for v in users.values()]
            items.sort(key=lambda x: x["createdAt"], reverse=True)
            return self.send_json(
                200,
                {
                    "ok": True,
                    "serverIp": SERVER_IP,
                    "httpPort": HTTP_PORT,
                    "proxies": items,
                    "system": get_system_stats(),
                },
            )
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
            count = int(body.get("count", 1) or 1)
            if count < 1 or count > 100:
                return self.send_json(400, {"ok": False, "error": "count phai tu 1 den 100"})
            note = str(body.get("note", "")).strip()[:120]
            custom_user = str(body.get("username", "")).strip() if count == 1 else ""
            custom_pass = str(body.get("password", "")).strip() if count == 1 else ""

            with LOCK:
                users = load_users()
                created = []
                for _ in range(count):
                    if custom_user:
                        if not USER_RE.match(custom_user):
                            return self.send_json(
                                400,
                                {"ok": False, "error": "Username chi gom chu, so, _, ., - (3-32 ky tu)"},
                            )
                        if custom_user in users:
                            return self.send_json(409, {"ok": False, "error": f"User '{custom_user}' da ton tai"})
                        u = custom_user
                    else:
                        u = gen_username(users)

                    p = custom_pass if custom_pass else gen_password()
                    if len(p) < 4 or len(p) > 64 or ":" in p:
                        return self.send_json(
                            400,
                            {"ok": False, "error": "Password 4-64 ky tu va khong chua dau ':'"},
                        )
                    ts = now_iso()
                    entry = {
                        "username": u,
                        "password": p,
                        "status": "active",
                        "note": note,
                        "createdAt": ts,
                        "updatedAt": ts,
                    }
                    users[u] = entry
                    created.append(format_proxy(entry))
                sync_files(users)

            return self.send_json(201, {"ok": True, "created": created})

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

        return self.send_json(404, {"ok": False, "error": "Not found"})

    def do_PUT(self):
        if not self.require_auth():
            return
        path = urlparse(self.path).path.rstrip("/")
        if not path.startswith("/api/proxies/"):
            return self.send_json(404, {"ok": False, "error": "Not found"})
        username = unquote(path[len("/api/proxies/"):])
        try:
            body = self.read_json()
        except Exception as e:
            return self.send_json(400, {"ok": False, "error": f"Invalid JSON: {e}"})

        with LOCK:
            users = load_users()
            info = users.get(username)
            if not info:
                return self.send_json(404, {"ok": False, "error": "Khong tim thay proxy"})
            if body.get("regeneratePassword"):
                info["password"] = gen_password()
            elif "password" in body and str(body["password"]).strip():
                new_pass = str(body["password"]).strip()
                if len(new_pass) < 4 or len(new_pass) > 64 or ":" in new_pass:
                    return self.send_json(
                        400, {"ok": False, "error": "Password 4-64 ky tu va khong chua ':'"}
                    )
                info["password"] = new_pass
            if "status" in body:
                st = str(body["status"]).strip().lower()
                if st not in ("active", "disabled"):
                    return self.send_json(400, {"ok": False, "error": "Status khong hop le"})
                info["status"] = st
            if "note" in body:
                info["note"] = str(body["note"]).strip()[:120]
            info["updatedAt"] = now_iso()
            sync_files(users)
            out = format_proxy(info)
        return self.send_json(200, {"ok": True, "proxy": out})

    def do_DELETE(self):
        if not self.require_auth():
            return
        path = urlparse(self.path).path.rstrip("/")
        if not path.startswith("/api/proxies/"):
            return self.send_json(404, {"ok": False, "error": "Not found"})
        username = unquote(path[len("/api/proxies/"):])
        with LOCK:
            users = load_users()
            if username not in users:
                return self.send_json(404, {"ok": False, "error": "Khong tim thay proxy"})
            del users[username]
            sync_files(users)
        return self.send_json(200, {"ok": True, "deleted": username})


if __name__ == "__main__":
    os.makedirs(CONFIG_DIR, exist_ok=True)
    with LOCK:
        ensure_admin()
        sync_files(load_users())
    print(f"[proxy-agent] Listening on 0.0.0.0:{LISTEN_PORT} (Squid {SERVER_IP}:{HTTP_PORT})", flush=True)
    ThreadingHTTPServer(("0.0.0.0", LISTEN_PORT), Handler).serve_forever()
