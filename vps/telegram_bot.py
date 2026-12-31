#!/usr/bin/env python3
"""
Fox Proxy Manager — Telegram Management Bot (stdlib only, 0 external dependencies).

Features:
- Long polling (getUpdates) running in a daemon thread with hot-reload when config changes.
- Admin Chat ID whitelist + optional one-time 6-digit pairing code (/pair <code>).
- Full Telegram command menu registered automatically via setMyCommands.
- Rich inline keyboard UI for full CRUD, data quota management, monthly cycle, live test,
  .txt export, Squid restart, and proactive 80% / 100% quota alerts.
"""
import html
import io
import json
import mimetypes
import os
import re
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

BOT_COMMANDS = [
    {"command": "menu", "description": "Mở bảng điều khiển chính (nút bấm)"},
    {"command": "stats", "description": "Thống kê Squid, RAM, tổng data & proxy"},
    {"command": "list", "description": "Danh sách proxy (lọc & quản lý nhanh)"},
    {"command": "create", "description": "Tạo 1 proxy mới (wizard / tham số)"},
    {"command": "bulk", "description": "Tạo hàng loạt proxy (1-100)"},
    {"command": "info", "description": "Xem chi tiết & thao tác 1 proxy"},
    {"command": "quota", "description": "Đặt giới hạn data cho proxy"},
    {"command": "reset", "description": "Reset dung lượng đã dùng về 0"},
    {"command": "lock", "description": "Khóa tạm thời 1 proxy"},
    {"command": "unlock", "description": "Mở khóa 1 proxy"},
    {"command": "passwd", "description": "Đổi / random mật khẩu proxy"},
    {"command": "note", "description": "Sửa ghi chú proxy"},
    {"command": "test", "description": "Check live proxy (exit IP & ms)"},
    {"command": "delete", "description": "Xóa 1 proxy (có xác nhận)"},
    {"command": "export", "description": "Xuất toàn bộ proxy ra file .txt"},
    {"command": "restart", "description": "Khởi động lại dịch vụ Squid"},
    {"command": "cancel", "description": "Hủy thao tác đang nhập dở"},
    {"command": "help", "description": "Hướng dẫn đầy đủ tất cả lệnh"},
]

QUOTA_PRESETS = [
    ("∞ Không GH", 0),
    ("500 MB", 500 * 1024 ** 2),
    ("1 GB", 1 * 1024 ** 3),
    ("5 GB", 5 * 1024 ** 3),
    ("10 GB", 10 * 1024 ** 3),
    ("50 GB", 50 * 1024 ** 3),
]

PAGE_SIZE = 5
SIZE_RE = re.compile(r"^\s*([0-9]+(?:\.[0-9]+)?)\s*(b|kb|mb|gb|tb)?\s*$", re.IGNORECASE)
PAIR_TTL_SECONDS = 600


def fmt_bytes(n):
    val = max(0, int(n or 0))
    if val < 1024:
        return f"{val} B"
    if val < 1024 ** 2:
        return f"{val / 1024:.1f} KB"
    if val < 1024 ** 3:
        return f"{val / (1024 ** 2):.2f} MB"
    if val < 1024 ** 4:
        return f"{val / (1024 ** 3):.2f} GB"
    return f"{val / (1024 ** 4):.2f} TB"


def fmt_uptime(seconds):
    s = max(0, int(seconds or 0))
    d, rem = divmod(s, 86400)
    h, rem = divmod(rem, 3600)
    m, _ = divmod(rem, 60)
    if d > 0:
        return f"{d}d {h}h {m}m"
    if h > 0:
        return f"{h}h {m}m"
    return f"{m}m"


def parse_size_str(raw):
    """Parse '0', '500mb', '1.5gb', '10', '2tb' -> integer bytes. Bare positive number defaults to GB."""
    s = str(raw or "").strip().lower()
    if s in ("0", "none", "unlim", "unlimited", "inf", "khong", "max"):
        return 0
    m = SIZE_RE.match(s)
    if not m:
        raise ValueError("Định dạng dung lượng không hợp lệ (vd: 0, 500mb, 1gb, 2.5gb)")
    num = float(m.group(1))
    unit = (m.group(2) or "gb").lower()
    mult = {
        "b": 1,
        "kb": 1024,
        "mb": 1024 ** 2,
        "gb": 1024 ** 3,
        "tb": 1024 ** 4,
    }[unit]
    val = int(round(num * mult))
    if val < 0 or val > 1024 ** 5:
        raise ValueError("Dung lượng ngoài phạm vi cho phép")
    return val


def parse_cycle_str(raw):
    s = str(raw or "").strip().lower()
    if s in ("monthly", "month", "m", "thang", "30d", "30"):
        return "monthly"
    if s in ("none", "fixed", "n", "codinh", "off", "0", ""):
        return "none"
    return None


def mask_token(tok):
    t = str(tok or "").strip()
    if not t:
        return ""
    if len(t) <= 12:
        return t[:3] + "..." + t[-2:]
    return t[:9] + "..." + t[-4:]


def normalize_chat_ids(val):
    if isinstance(val, str):
        parts = re.split(r"[,;\s]+", val.strip())
    elif isinstance(val, (list, tuple, set)):
        parts = [str(x).strip() for x in val]
    else:
        return []
    out = []
    for p in parts:
        if not p:
            continue
        if re.match(r"^-?\d+$", p) and p not in out:
            out.append(p)
    return out


def esc(s):
    return html.escape(str(s if s is not None else ""))


def status_emoji(st):
    if st == "active":
        return "🟢"
    if st == "quota_exceeded":
        return "🟡"
    return "🔴"


def status_label(st):
    if st == "active":
        return "Hoạt động"
    if st == "quota_exceeded":
        return "Hết dung lượng"
    return "Đã khóa"


def make_bar(used, quota, width=10):
    if quota <= 0:
        return ""
    pct = min(1.0, max(0.0, used / quota))
    filled = int(round(pct * width))
    return "▓" * filled + "░" * (width - filled)


class TelegramBotManager:
    def __init__(self, config_path, callbacks):
        self.config_path = config_path
        self.cb = callbacks
        self.cfg_lock = threading.Lock()
        self.state_lock = threading.Lock()
        self.stop_event = threading.Event()
        self.worker_thread = None
        self.current_token = ""
        self.offset = 0
        self.running = False
        self.last_error = ""
        self.last_poll_at = ""
        self.sessions = {}  # chat_id -> dict(step=..., data=..., ts=...)
        self.pair_code = ""
        self.pair_expires = 0.0
        self.cfg = self._load_config()

    def _default_config(self):
        return {
            "enabled": False,
            "botToken": "",
            "botUsername": "",
            "adminChatIds": [],
            "notifyQuotaExceeded": True,
            "notifyQuotaWarning80": True,
            "updatedAt": "",
        }

    def _load_config(self):
        if not os.path.exists(self.config_path):
            return self._default_config()
        try:
            with open(self.config_path, "r", encoding="utf-8") as f:
                raw = json.load(f)
            cfg = self._default_config()
            if isinstance(raw, dict):
                cfg.update(raw)
            cfg["adminChatIds"] = normalize_chat_ids(cfg.get("adminChatIds", []))
            cfg["enabled"] = bool(cfg.get("enabled", False))
            cfg["notifyQuotaExceeded"] = bool(cfg.get("notifyQuotaExceeded", True))
            cfg["notifyQuotaWarning80"] = bool(cfg.get("notifyQuotaWarning80", True))
            cfg["botToken"] = str(cfg.get("botToken", "") or "").strip()
            cfg["botUsername"] = str(cfg.get("botUsername", "") or "").strip()
            return cfg
        except Exception:
            return self._default_config()

    def _save_config(self, cfg):
        os.makedirs(os.path.dirname(self.config_path), exist_ok=True)
        tmp = self.config_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2, ensure_ascii=False)
        os.replace(tmp, self.config_path)
        os.chmod(self.config_path, 0o600)

    def _now_iso(self):
        return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")

    def get_public_status(self):
        with self.cfg_lock:
            cfg = dict(self.cfg)
            pair_active = bool(self.pair_code and time.time() < self.pair_expires)
            return {
                "enabled": bool(cfg.get("enabled")),
                "configured": bool(cfg.get("botToken")),
                "botTokenMasked": mask_token(cfg.get("botToken")),
                "botUsername": cfg.get("botUsername", ""),
                "adminChatIds": list(cfg.get("adminChatIds", [])),
                "notifyQuotaExceeded": bool(cfg.get("notifyQuotaExceeded", True)),
                "notifyQuotaWarning80": bool(cfg.get("notifyQuotaWarning80", True)),
                "running": self.running,
                "lastError": self.last_error,
                "lastPollAt": self.last_poll_at,
                "updatedAt": cfg.get("updatedAt", ""),
                "pairCode": self.pair_code if pair_active else "",
                "pairExpiresIn": max(0, int(self.pair_expires - time.time())) if pair_active else 0,
            }

    def generate_pair_code(self):
        with self.cfg_lock:
            self.pair_code = f"{secrets.randbelow(1000000):06d}"
            self.pair_expires = time.time() + PAIR_TTL_SECONDS
            return self.pair_code, PAIR_TTL_SECONDS

    def api_call(self, method, params=None, token=None, timeout=15):
        tok = (token if token is not None else self.current_token) or self.cfg.get("botToken", "")
        if not tok:
            raise RuntimeError("Chưa cấu hình Telegram Bot Token")
        url = f"https://api.telegram.org/bot{tok}/{method}"
        data = json.dumps(params or {}).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=data,
            method="POST",
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                body = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8", errors="ignore")
            try:
                err_obj = json.loads(raw)
                raise RuntimeError(err_obj.get("description") or f"Telegram HTTP {e.code}")
            except json.JSONDecodeError:
                raise RuntimeError(f"Telegram HTTP {e.code}: {raw[:160]}")
        if not body.get("ok"):
            raise RuntimeError(body.get("description") or "Telegram API error")
        return body.get("result")

    def send_document(self, chat_id, filename, content_bytes, caption="", token=None):
        tok = (token if token is not None else self.current_token) or self.cfg.get("botToken", "")
        if not tok:
            raise RuntimeError("Chưa cấu hình Telegram Bot Token")
        boundary = "----FoxProxyBot" + secrets.token_hex(8)
        parts = []

        def add_field(name, value):
            parts.append(f"--{boundary}\r\n".encode())
            parts.append(f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode())
            parts.append(f"{value}\r\n".encode())

        add_field("chat_id", str(chat_id))
        if caption:
            add_field("caption", caption)
            add_field("parse_mode", "HTML")
        ctype = mimetypes.guess_type(filename)[0] or "text/plain"
        parts.append(f"--{boundary}\r\n".encode())
        parts.append(f'Content-Disposition: form-data; name="document"; filename="{filename}"\r\n'.encode())
        parts.append(f"Content-Type: {ctype}\r\n\r\n".encode())
        parts.append(content_bytes)
        parts.append(f"\r\n--{boundary}--\r\n".encode())
        body = b"".join(parts)

        req = urllib.request.Request(
            f"https://api.telegram.org/bot{tok}/sendDocument",
            data=body,
            method="POST",
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        )
        with urllib.request.urlopen(req, timeout=20) as resp:
            res = json.loads(resp.read().decode("utf-8"))
        if not res.get("ok"):
            raise RuntimeError(res.get("description") or "Gửi file thất bại")
        return res.get("result")

    def sync_commands(self, token=None):
        self.api_call("setMyCommands", {"commands": BOT_COMMANDS}, token=token)
        # Ensure menu button shows commands list
        try:
            self.api_call("setChatMenuButton", {"menu_button": {"type": "commands"}}, token=token)
        except Exception:
            pass
        return len(BOT_COMMANDS)

    def send_message(self, chat_id, text, reply_markup=None, parse_mode="HTML", disable_preview=True):
        params = {
            "chat_id": str(chat_id),
            "text": text,
            "parse_mode": parse_mode,
            "disable_web_page_preview": disable_preview,
        }
        if reply_markup is not None:
            params["reply_markup"] = reply_markup
        return self.api_call("sendMessage", params)

    def edit_or_send(self, chat_id, message_id, text, reply_markup=None):
        if message_id:
            try:
                params = {
                    "chat_id": str(chat_id),
                    "message_id": message_id,
                    "text": text,
                    "parse_mode": "HTML",
                    "disable_web_page_preview": True,
                }
                if reply_markup is not None:
                    params["reply_markup"] = reply_markup
                return self.api_call("editMessageText", params)
            except Exception as e:
                if "message is not modified" in str(e).lower():
                    return None
        return self.send_message(chat_id, text, reply_markup=reply_markup)

    def answer_callback(self, cb_id, text="", show_alert=False):
        try:
            params = {"callback_query_id": cb_id}
            if text:
                params["text"] = text[:190]
            if show_alert:
                params["show_alert"] = True
            self.api_call("answerCallbackQuery", params)
        except Exception:
            pass

    def update_config(self, body):
        with self.cfg_lock:
            new_cfg = dict(self.cfg)
            token_changed = False
            if "botToken" in body and body["botToken"] is not None:
                tok = str(body["botToken"]).strip()
                if tok:
                    if tok != new_cfg.get("botToken"):
                        token_changed = True
                    new_cfg["botToken"] = tok
            if body.get("clearToken"):
                new_cfg["botToken"] = ""
                new_cfg["botUsername"] = ""
                new_cfg["enabled"] = False
                token_changed = True
            if "enabled" in body:
                new_cfg["enabled"] = bool(body["enabled"])
            if "adminChatIds" in body:
                new_cfg["adminChatIds"] = normalize_chat_ids(body["adminChatIds"])
            if "notifyQuotaExceeded" in body:
                new_cfg["notifyQuotaExceeded"] = bool(body["notifyQuotaExceeded"])
            if "notifyQuotaWarning80" in body:
                new_cfg["notifyQuotaWarning80"] = bool(body["notifyQuotaWarning80"])

        # Verify token & sync commands if token present and either changed or enabled
        if new_cfg["botToken"] and (token_changed or new_cfg["enabled"]):
            me = self.api_call("getMe", token=new_cfg["botToken"], timeout=12)
            new_cfg["botUsername"] = me.get("username", "")
            # Clear webhook if any so long polling always works
            try:
                self.api_call("deleteWebhook", {"drop_pending_updates": False}, token=new_cfg["botToken"], timeout=10)
            except Exception:
                pass
            self.sync_commands(token=new_cfg["botToken"])

        new_cfg["updatedAt"] = self._now_iso()
        with self.cfg_lock:
            self.cfg = new_cfg
            self._save_config(new_cfg)
            self.last_error = ""

        self.restart_poller()
        return self.get_public_status()

    def send_test_message(self, chat_id=None):
        with self.cfg_lock:
            tok = self.cfg.get("botToken", "")
            uname = self.cfg.get("botUsername", "")
            admins = list(self.cfg.get("adminChatIds", []))
        if not tok:
            raise RuntimeError("Chưa cấu hình Telegram Bot Token")
        targets = [str(chat_id).strip()] if chat_id else admins
        if not targets:
            raise RuntimeError("Chưa có Admin Chat ID! Hãy gửi /start cho bot @" + (uname or "bot") + " để lấy Chat ID rồi thêm vào đây (hoặc dùng Mã ghép nối).")
        sent = 0
        errors = []
        for tid in targets:
            try:
                self.send_message(
                    tid,
                    "✅ <b>Fox Proxy Bot đã kết nối thành công!</b>\n"
                    f"Bot: @{esc(uname or 'proxy_bot')}\n"
                    "Gõ /menu hoặc bấm nút menu lệnh góc trái để quản lý proxy.",
                    reply_markup=self.kb_main(),
                )
                sent += 1
            except Exception as e:
                errors.append(f"{tid}: {e}")
        if sent == 0:
            raise RuntimeError("Gửi tin test thất bại: " + "; ".join(errors))
        return {"sent": sent, "errors": errors}

    def notify_admins_async(self, text, reply_markup=None, kind="exceeded"):
        with self.cfg_lock:
            if not self.cfg.get("enabled") or not self.cfg.get("botToken"):
                return
            if kind == "exceeded" and not self.cfg.get("notifyQuotaExceeded", True):
                return
            if kind == "warning80" and not self.cfg.get("notifyQuotaWarning80", True):
                return
            admins = list(self.cfg.get("adminChatIds", []))
        if not admins:
            return

        def _send():
            for cid in admins:
                try:
                    self.send_message(cid, text, reply_markup=reply_markup)
                except Exception as e:
                    print(f"[telegram-bot] notify error to {cid}: {e}", flush=True)

        threading.Thread(target=_send, daemon=True).start()

    def notify_quota_exceeded(self, info):
        u = info["username"]
        qb = int(info.get("quotaBytes") or 0)
        ub = int(info.get("usedBytes") or 0)
        text = (
            "🚨 <b>CẢNH BÁO: Proxy đã hết dung lượng!</b>\n\n"
            f"👤 Proxy: <code>{esc(u)}</code>\n"
            f"📊 Đã dùng: <b>{fmt_bytes(ub)} / {fmt_bytes(qb)}</b> (100%)\n"
            f"↑ Upload: {fmt_bytes(info.get('uploadBytes'))} | ↓ Download: {fmt_bytes(info.get('downloadBytes'))}\n"
            "🛑 Trạng thái: <b>Đã tự dừng hoạt động</b>"
        )
        kb = {
            "inline_keyboard": [
                [
                    {"text": "↺ Reset Data & Mở lại", "callback_data": f"reset_ok:{u}"},
                    {"text": "📊 Xem / Tăng Quota", "callback_data": f"qmenu:{u}"},
                ],
                [{"text": "🔎 Chi tiết Proxy", "callback_data": f"info:{u}"}],
            ]
        }
        self.notify_admins_async(text, reply_markup=kb, kind="exceeded")

    def notify_quota_warning80(self, info):
        u = info["username"]
        qb = int(info.get("quotaBytes") or 0)
        ub = int(info.get("usedBytes") or 0)
        pct = (ub / qb * 100.0) if qb > 0 else 0.0
        rem = max(0, qb - ub)
        text = (
            "⚠️ <b>Sắp hết dung lượng (≥ 80%)</b>\n\n"
            f"👤 Proxy: <code>{esc(u)}</code>\n"
            f"📊 Đã dùng: <b>{fmt_bytes(ub)} / {fmt_bytes(qb)}</b> ({pct:.1f}%)\n"
            f"💾 Còn lại: <b>{fmt_bytes(rem)}</b>"
        )
        kb = {
            "inline_keyboard": [
                [
                    {"text": "🔎 Chi tiết", "callback_data": f"info:{u}"},
                    {"text": "📊 Đổi Quota", "callback_data": f"qmenu:{u}"},
                ]
            ]
        }
        self.notify_admins_async(text, reply_markup=kb, kind="warning80")

    def start(self):
        self.restart_poller()

    def stop(self):
        self.stop_event.set()
        if self.worker_thread and self.worker_thread.is_alive():
            self.worker_thread.join(timeout=3)
        self.running = False

    def restart_poller(self):
        self.stop()
        self.stop_event = threading.Event()
        with self.cfg_lock:
            enabled = self.cfg.get("enabled", False)
            tok = self.cfg.get("botToken", "")
            self.current_token = tok
        if not enabled or not tok:
            self.running = False
            return
        self.worker_thread = threading.Thread(target=self._poll_loop, args=(tok, self.stop_event), daemon=True)
        self.worker_thread.start()

    def _poll_loop(self, tok, ev):
        self.running = True
        print("[telegram-bot] Polling started", flush=True)
        while not ev.is_set():
            try:
                res = self.api_call(
                    "getUpdates",
                    {
                        "offset": self.offset,
                        "timeout": 20,
                        "allowed_updates": ["message", "callback_query"],
                    },
                    token=tok,
                    timeout=28,
                )
                self.last_poll_at = self._now_iso()
                if self.last_error:
                    self.last_error = ""
                for upd in (res or []):
                    uid = upd.get("update_id", 0)
                    if uid >= self.offset:
                        self.offset = uid + 1
                    try:
                        self._handle_update(upd)
                    except Exception as e:
                        print(f"[telegram-bot] handle update error: {e}", flush=True)
            except Exception as e:
                if ev.is_set():
                    break
                self.last_error = str(e)[:200]
                print(f"[telegram-bot] poll error: {e}", flush=True)
                ev.wait(4)
        self.running = False
        print("[telegram-bot] Polling stopped", flush=True)

    # ---------- Auth ----------
    def _is_admin(self, chat_id):
        with self.cfg_lock:
            return str(chat_id) in self.cfg.get("adminChatIds", [])

    def _try_pair(self, chat_id, code):
        with self.cfg_lock:
            if not self.pair_code or time.time() > self.pair_expires:
                return False, "Mã ghép nối không tồn tại hoặc đã hết hạn. Hãy bấm tạo mã mới trên Web Panel."
            if not secrets.compare_digest(str(code).strip(), self.pair_code):
                return False, "Mã ghép nối không đúng!"
            cid = str(chat_id)
            if cid not in self.cfg["adminChatIds"]:
                self.cfg["adminChatIds"].append(cid)
            self.cfg["updatedAt"] = self._now_iso()
            self._save_config(self.cfg)
            self.pair_code = ""
            self.pair_expires = 0.0
            return True, "Ghép nối thành công!"

    # ---------- Keyboards ----------
    def kb_main(self):
        return {
            "inline_keyboard": [
                [
                    {"text": "📊 Thống kê", "callback_data": "stats"},
                    {"text": "📋 Danh sách Proxy", "callback_data": "list:all:0"},
                ],
                [
                    {"text": "➕ Tạo 1 Proxy", "callback_data": "wiz_create"},
                    {"text": "📦 Tạo hàng loạt", "callback_data": "wiz_bulk"},
                ],
                [
                    {"text": "🟡 Hết dung lượng", "callback_data": "list:quota_exceeded:0"},
                    {"text": "📤 Xuất .txt", "callback_data": "export"},
                ],
                [
                    {"text": "↻ Restart Squid", "callback_data": "restart_ask"},
                    {"text": "❓ Hướng dẫn", "callback_data": "help"},
                ],
            ]
        }

    def kb_proxy_detail(self, p):
        u = p["username"]
        st = p.get("status", "active")
        if st == "quota_exceeded":
            lock_btn = {"text": "↺ Reset & Mở lại", "callback_data": f"reset_ok:{u}"}
        elif st == "active":
            lock_btn = {"text": "🔒 Khóa", "callback_data": f"lock:{u}"}
        else:
            lock_btn = {"text": "🔓 Mở khóa", "callback_data": f"unlock:{u}"}
        return {
            "inline_keyboard": [
                [
                    {"text": "📋 Copy chuỗi", "callback_data": f"copy:{u}"},
                    {"text": "⚡ Test live", "callback_data": f"test:{u}"},
                ],
                [
                    lock_btn,
                    {"text": "↺ Reset Data", "callback_data": f"reset_ok:{u}"},
                ],
                [
                    {"text": "📊 Đổi Quota", "callback_data": f"qmenu:{u}"},
                    {"text": "🔑 Đổi Pass", "callback_data": f"pw_ask:{u}"},
                ],
                [
                    {"text": "📝 Ghi chú", "callback_data": f"note_ask:{u}"},
                    {"text": "🗑 Xóa", "callback_data": f"del_ask:{u}"},
                ],
                [
                    {"text": "⬅ Danh sách", "callback_data": "list:all:0"},
                    {"text": "🏠 Menu", "callback_data": "menu"},
                ],
            ]
        }

    # ---------- Rendering ----------
    def render_stats_text(self):
        h = self.cb["health"]()
        sys = h.get("system", {})
        c = h.get("counts", {})
        sq = "🟢 Online" if sys.get("squidActive") else "🔴 Offline"
        return (
            "📊 <b>Thống kê Fox Proxy Manager</b>\n\n"
            f"🖥 Server: <code>{esc(h['serverIp'])}:{h['httpPort']}</code>\n"
            f"🔌 Squid: <b>{sq}</b>\n"
            f"👥 Tổng Proxy: <b>{c.get('total', 0)}</b> "
            f"(🟢 {c.get('active', 0)} | 🟡 {c.get('quotaExceeded', 0)} | 🔴 {c.get('disabled', 0)})\n"
            f"📶 Tổng Data đã dùng: <b>{fmt_bytes(h.get('totalUsedBytes', 0))}</b>\n"
            f"🧠 RAM VPS: <b>{sys.get('memUsedMB', 0)} / {sys.get('memTotalMB', 0)} MB</b>\n"
            f"⏱ Uptime: <b>{fmt_uptime(sys.get('uptimeSeconds', 0))}</b>\n"
            "⚡ Tốc độ: <b>Không giới hạn</b>"
        )

    def render_proxy_text(self, p):
        qb = int(p.get("quotaBytes") or 0)
        ub = int(p.get("usedBytes") or 0)
        up = int(p.get("uploadBytes") or 0)
        down = int(p.get("downloadBytes") or 0)
        if qb > 0:
            pct = min(100.0, ub / qb * 100.0)
            bar = make_bar(ub, qb, 10)
            rem = max(0, qb - ub)
            cycle = "Tự reset 30 ngày" if p.get("quotaCycle") == "monthly" else "Cố định"
            q_line = f"{bar} <b>{pct:.1f}%</b>\n📊 Đã dùng: <b>{fmt_bytes(ub)} / {fmt_bytes(qb)}</b> (còn {fmt_bytes(rem)})\n🔄 Chu kỳ: <b>{cycle}</b>"
            if p.get("quotaCycle") == "monthly" and p.get("quotaResetAt"):
                q_line += f"\n🗓 Reset kế tiếp: <code>{esc(p['quotaResetAt'])}</code>"
        else:
            q_line = f"📊 Đã dùng: <b>{fmt_bytes(ub)}</b> (∞ <b>Không giới hạn</b>)"
        note = p.get("note") or "-"
        return (
            f"{status_emoji(p['status'])} <b>Proxy: <code>{esc(p['username'])}</code></b>\n"
            f"🔗 <code>{esc(p['proxyString'])}</code>\n"
            f"📌 Trạng thái: <b>{status_label(p['status'])}</b>\n"
            f"{q_line}\n"
            f"↑ Upload: {fmt_bytes(up)} | ↓ Download: {fmt_bytes(down)}\n"
            f"📝 Ghi chú: {esc(note)}\n"
            f"🕒 Tạo lúc: <code>{esc(p.get('createdAt', '-'))}</code>"
        )

    def render_list(self, status_filter="all", page=0):
        items = self.cb["list_proxies"]()
        if status_filter != "all":
            items = [x for x in items if x.get("status") == status_filter]
        total = len(items)
        pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
        page = max(0, min(page, pages - 1))
        chunk = items[page * PAGE_SIZE : (page + 1) * PAGE_SIZE]
        title_map = {
            "all": "Tất cả Proxy",
            "active": "Proxy Đang bật",
            "quota_exceeded": "Proxy Hết dung lượng",
            "disabled": "Proxy Đã khóa",
        }
        lines = [f"📋 <b>{title_map.get(status_filter, 'Danh sách Proxy')}</b> ({total}) — Trang {page+1}/{pages}\n"]
        kb_rows = []
        if not chunk:
            lines.append("<i>Không có proxy nào trong mục này.</i>")
        else:
            for p in chunk:
                qb = int(p.get("quotaBytes") or 0)
                ub = int(p.get("usedBytes") or 0)
                qtxt = f"{fmt_bytes(ub)}/{fmt_bytes(qb)}" if qb > 0 else f"{fmt_bytes(ub)}/∞"
                lines.append(
                    f"{status_emoji(p['status'])} <code>{esc(p['username'])}</code> — {qtxt}"
                    + (f" <i>({esc(p['note'][:24])})</i>" if p.get("note") else "")
                )
                kb_rows.append([
                    {"text": f"{status_emoji(p['status'])} {p['username']} • {qtxt}", "callback_data": f"info:{p['username']}"}
                ])

        # Filter tabs
        kb_rows.append([
            {"text": ("• " if status_filter == "all" else "") + "Tất cả", "callback_data": "list:all:0"},
            {"text": ("• " if status_filter == "active" else "") + "🟢 Bật", "callback_data": "list:active:0"},
            {"text": ("• " if status_filter == "quota_exceeded" else "") + "🟡 Hết", "callback_data": "list:quota_exceeded:0"},
            {"text": ("• " if status_filter == "disabled" else "") + "🔴 Khóa", "callback_data": "list:disabled:0"},
        ])
        nav = []
        if page > 0:
            nav.append({"text": "⬅ Trước", "callback_data": f"list:{status_filter}:{page-1}"})
        if page + 1 < pages:
            nav.append({"text": "Sau ➡", "callback_data": f"list:{status_filter}:{page+1}"})
        if nav:
            kb_rows.append(nav)
        kb_rows.append([
            {"text": "➕ Tạo mới", "callback_data": "wiz_create"},
            {"text": "🔄 Làm mới", "callback_data": f"list:{status_filter}:{page}"},
            {"text": "🏠 Menu", "callback_data": "menu"},
        ])
        return "\n".join(lines), {"inline_keyboard": kb_rows}

    def render_help(self):
        return (
            "❓ <b>Hướng dẫn lệnh Fox Proxy Bot</b>\n\n"
            "• /menu — Mở bảng điều khiển nút bấm\n"
            "• /stats — Xem trạng thái Squid, RAM, tổng data\n"
            "• /list — Xem danh sách &amp; lọc proxy\n"
            "• /info <code>&lt;user&gt;</code> — Chi tiết &amp; thao tác 1 proxy\n"
            "• /create — Tạo 1 proxy (wizard hoặc:\n"
            "  <code>/create user pass 1gb monthly ghi chu</code>)\n"
            "• /bulk <code>&lt;sl&gt; [quota] [monthly|none] [ghi chu]</code>\n"
            "  Vd: <code>/bulk 5 1gb monthly Khach A</code>\n"
            "• /quota <code>&lt;user&gt; &lt;0|500mb|1gb&gt; [monthly|none]</code>\n"
            "• /reset <code>&lt;user|all&gt;</code> — Reset data về 0\n"
            "• /lock <code>&lt;user&gt;</code> | /unlock <code>&lt;user&gt;</code>\n"
            "• /passwd <code>&lt;user&gt; [newpass|random]</code>\n"
            "• /note <code>&lt;user&gt; &lt;ghi chú&gt;</code>\n"
            "• /test <code>&lt;user&gt;</code> — Check live proxy\n"
            "• /delete <code>&lt;user&gt;</code> — Xóa proxy\n"
            "• /export — Tải file <code>http_proxies.txt</code>\n"
            "• /restart — Khởi động lại Squid\n"
            "• /cancel — Hủy thao tác đang nhập dở"
        )

    def render_quota_picker(self, username):
        p = self.cb["get_proxy"](username)
        if not p:
            return "Không tìm thấy proxy.", self.kb_main()
        cur_cycle = p.get("quotaCycle", "none")
        rows = [
            [
                {"text": "∞ Không GH", "callback_data": f"qset:{username}:0"},
                {"text": "500 MB", "callback_data": f"qset:{username}:{500*1024**2}"},
                {"text": "1 GB", "callback_data": f"qset:{username}:{1024**3}"},
            ],
            [
                {"text": "5 GB", "callback_data": f"qset:{username}:{5*1024**3}"},
                {"text": "10 GB", "callback_data": f"qset:{username}:{10*1024**3}"},
                {"text": "50 GB", "callback_data": f"qset:{username}:{50*1024**3}"},
            ],
            [
                {
                    "text": ("✅ " if cur_cycle == "none" else "") + "Cố định",
                    "callback_data": f"qcyc:{username}:none",
                },
                {
                    "text": ("✅ " if cur_cycle == "monthly" else "") + "Tự reset 30 ngày",
                    "callback_data": f"qcyc:{username}:monthly",
                },
            ],
            [
                {"text": "✏ Nhập tùy chỉnh", "callback_data": f"qcustom:{username}"},
                {"text": "↺ Reset về 0", "callback_data": f"reset_ok:{username}"},
            ],
            [{"text": "⬅ Quay lại Proxy", "callback_data": f"info:{username}"}],
        ]
        qb = int(p.get("quotaBytes") or 0)
        qtxt = fmt_bytes(qb) if qb > 0 else "Không giới hạn"
        text = (
            f"📊 <b>Đặt dung lượng cho <code>{esc(username)}</code></b>\n"
            f"Hiện tại: <b>{fmt_bytes(p.get('usedBytes'))} / {qtxt}</b>\n"
            f"Chu kỳ: <b>{'Tự reset 30 ngày' if cur_cycle == 'monthly' else 'Cố định'}</b>\n\n"
            "Chọn mức giới hạn mới bên dưới (tốc độ luôn không giới hạn):"
        )
        return text, {"inline_keyboard": rows}

    # ---------- Session helpers ----------
    def _set_sess(self, chat_id, step, data=None):
        with self.state_lock:
            self.sessions[str(chat_id)] = {"step": step, "data": data or {}, "ts": time.time()}

    def _get_sess(self, chat_id):
        with self.state_lock:
            s = self.sessions.get(str(chat_id))
            if not s:
                return None
            if time.time() - s.get("ts", 0) > 600:
                del self.sessions[str(chat_id)]
                return None
            return s

    def _clear_sess(self, chat_id):
        with self.state_lock:
            self.sessions.pop(str(chat_id), None)

    # ---------- Update router ----------
    def _handle_update(self, upd):
        if "callback_query" in upd:
            self._handle_callback(upd["callback_query"])
        elif "message" in upd:
            self._handle_message(upd["message"])

    def _handle_message(self, msg):
        chat = msg.get("chat") or {}
        chat_id = str(chat.get("id", ""))
        if not chat_id:
            return
        text = str(msg.get("text") or "").strip()
        if not text:
            return

        # Pairing command works before authorization
        if text.startswith("/pair"):
            parts = text.split(maxsplit=1)
            if len(parts) < 2:
                self.send_message(chat_id, "Dùng: <code>/pair &lt;mã 6 số từ Web Panel&gt;</code>")
                return
            ok, msg_txt = self._try_pair(chat_id, parts[1])
            if ok:
                self.send_message(
                    chat_id,
                    f"✅ <b>{esc(msg_txt)}</b>\nChat ID của bạn: <code>{chat_id}</code>\n\n"
                    "Gõ /menu để bắt đầu quản lý Proxy!",
                    reply_markup=self.kb_main(),
                )
            else:
                self.send_message(chat_id, f"❌ {esc(msg_txt)}")
            return

        # Check admin authorization
        if not self._is_admin(chat_id):
            self.send_message(
                chat_id,
                "🔒 <b>Bạn chưa được cấp quyền quản trị Bot này.</b>\n\n"
                f"🆔 Chat ID của bạn: <code>{chat_id}</code>\n\n"
                "Hãy thêm Chat ID này vào <b>Web Panel → 🤖 Telegram Bot → Admin Chat IDs</b> "
                "hoặc dùng lệnh <code>/pair &lt;mã ghép nối&gt;</code> từ Web Panel.",
            )
            return

        # Handle /cancel anytime
        if text.startswith("/cancel"):
            self._clear_sess(chat_id)
            self.send_message(chat_id, "✅ Đã hủy thao tác hiện tại.", reply_markup=self.kb_main())
            return

        # Check command vs wizard text input
        if text.startswith("/"):
            self._clear_sess(chat_id)
            self._handle_command(chat_id, text)
            return

        sess = self._get_sess(chat_id)
        if sess:
            self._handle_wizard_input(chat_id, sess, text)
        else:
            self.send_message(chat_id, "Dùng /menu để mở bảng điều khiển hoặc /help để xem tất cả lệnh.", reply_markup=self.kb_main())

    def _handle_command(self, chat_id, text):
        parts = text.split()
        cmd = parts[0].split("@")[0].lower()
        args = parts[1:]

        if cmd in ("/start", "/menu"):
            self.send_message(
                chat_id,
                "🦊 <b>Fox Proxy Manager Bot</b>\n"
                "Quản lý HTTP Squid Proxy • Giới hạn Data (tốc độ không giới hạn)\n\n"
                "Chọn chức năng bên dưới hoặc nhấn nút <b>Menu</b> lệnh:",
                reply_markup=self.kb_main(),
            )
            return

        if cmd == "/help":
            self.send_message(chat_id, self.render_help(), reply_markup=self.kb_main())
            return

        if cmd == "/stats":
            self.send_message(chat_id, self.render_stats_text(), reply_markup=self.kb_main())
            return

        if cmd == "/list":
            filt = "all"
            if args and args[0].lower() in ("active", "disabled", "quota_exceeded"):
                filt = args[0].lower()
            txt, kb = self.render_list(filt, 0)
            self.send_message(chat_id, txt, reply_markup=kb)
            return

        if cmd == "/info":
            if not args:
                self.send_message(chat_id, "Dùng: <code>/info &lt;username&gt;</code>")
                return
            p = self.cb["get_proxy"](args[0])
            if not p:
                self.send_message(chat_id, f"❌ Không tìm thấy proxy <code>{esc(args[0])}</code>")
                return
            self.send_message(chat_id, self.render_proxy_text(p), reply_markup=self.kb_proxy_detail(p))
            return

        if cmd == "/create":
            if not args:
                self._start_create_wizard(chat_id)
                return
            # /create [user] [pass] [quota] [cycle] [note...]
            try:
                user = args[0] if args[0] not in ("-", "auto") else ""
                pw = args[1] if len(args) >= 2 and args[1] not in ("-", "auto") else ""
                qb = parse_size_str(args[2]) if len(args) >= 3 else 0
                cyc = parse_cycle_str(args[3]) if len(args) >= 4 else "none"
                if cyc is None:
                    raise ValueError("Chu kỳ phải là 'none' hoặc 'monthly'")
                note = " ".join(args[4:])[:120] if len(args) >= 5 else ""
                created = self.cb["create_proxies"]({
                    "count": 1,
                    "username": user,
                    "password": pw,
                    "quotaBytes": qb,
                    "quotaCycle": cyc,
                    "note": note,
                })
                p = created[0]
                self.send_message(
                    chat_id,
                    "✅ <b>Đã tạo proxy thành công!</b>\n\n" + self.render_proxy_text(p),
                    reply_markup=self.kb_proxy_detail(p),
                )
            except Exception as e:
                self.send_message(chat_id, f"❌ Lỗi: {esc(e)}")
            return

        if cmd == "/bulk":
            if not args:
                self._start_bulk_wizard(chat_id)
                return
            try:
                count = int(args[0])
                qb = parse_size_str(args[1]) if len(args) >= 2 else 0
                cyc = parse_cycle_str(args[2]) if len(args) >= 3 else "none"
                if cyc is None:
                    raise ValueError("Chu kỳ phải là 'none' hoặc 'monthly'")
                note = " ".join(args[3:])[:120] if len(args) >= 4 else ""
                created = self.cb["create_proxies"]({
                    "count": count,
                    "quotaBytes": qb,
                    "quotaCycle": cyc,
                    "note": note,
                })
                self._send_created_bulk(chat_id, created, qb, cyc)
            except Exception as e:
                self.send_message(chat_id, f"❌ Lỗi: {esc(e)}")
            return

        if cmd == "/quota":
            if len(args) < 1:
                self.send_message(chat_id, "Dùng: <code>/quota &lt;user&gt; &lt;0|500mb|1gb&gt; [monthly|none]</code>")
                return
            if len(args) == 1:
                txt, kb = self.render_quota_picker(args[0])
                self.send_message(chat_id, txt, reply_markup=kb)
                return
            try:
                qb = parse_size_str(args[1])
                payload = {"quotaBytes": qb}
                if len(args) >= 3:
                    cyc = parse_cycle_str(args[2])
                    if cyc is None:
                        raise ValueError("Chu kỳ phải là 'none' hoặc 'monthly'")
                    payload["quotaCycle"] = cyc
                p = self.cb["update_proxy"](args[0], payload)
                self.send_message(
                    chat_id,
                    "✅ <b>Đã cập nhật giới hạn data!</b>\n\n" + self.render_proxy_text(p),
                    reply_markup=self.kb_proxy_detail(p),
                )
            except Exception as e:
                self.send_message(chat_id, f"❌ Lỗi: {esc(e)}")
            return

        if cmd == "/reset":
            if not args:
                self.send_message(chat_id, "Dùng: <code>/reset &lt;username|all&gt;</code>")
                return
            target = args[0]
            if target.lower() == "all":
                self.send_message(
                    chat_id,
                    "⚠️ <b>Xác nhận reset data TOÀN BỘ proxy về 0?</b>",
                    reply_markup={"inline_keyboard": [[
                        {"text": "✅ Đồng ý Reset tất cả", "callback_data": "reset_all_yes"},
                        {"text": "Hủy", "callback_data": "menu"},
                    ]]},
                )
                return
            try:
                res = self.cb["reset_usage"]({"usernames": [target]})
                p = self.cb["get_proxy"](target)
                if not p or res.get("reset", 0) == 0:
                    self.send_message(chat_id, f"❌ Không tìm thấy proxy <code>{esc(target)}</code>")
                    return
                self.send_message(
                    chat_id,
                    f"✅ <b>Đã reset data cho <code>{esc(target)}</code>!</b>\n\n" + self.render_proxy_text(p),
                    reply_markup=self.kb_proxy_detail(p),
                )
            except Exception as e:
                self.send_message(chat_id, f"❌ Lỗi: {esc(e)}")
            return

        if cmd in ("/lock", "/unlock"):
            if not args:
                self.send_message(chat_id, f"Dùng: <code>{cmd} &lt;username&gt;</code>")
                return
            new_st = "disabled" if cmd == "/lock" else "active"
            try:
                p = self.cb["update_proxy"](args[0], {"status": new_st})
                verb = "Đã khóa" if new_st == "disabled" else "Đã mở khóa"
                self.send_message(
                    chat_id,
                    f"✅ <b>{verb} <code>{esc(args[0])}</code></b>\n\n" + self.render_proxy_text(p),
                    reply_markup=self.kb_proxy_detail(p),
                )
            except Exception as e:
                self.send_message(chat_id, f"❌ Lỗi: {esc(e)}")
            return

        if cmd == "/passwd":
            if not args:
                self.send_message(chat_id, "Dùng: <code>/passwd &lt;username&gt; [newpass|random]</code>")
                return
            try:
                if len(args) < 2 or args[1].lower() in ("random", "rand", "auto"):
                    payload = {"regeneratePassword": True}
                else:
                    payload = {"password": args[1]}
                p = self.cb["update_proxy"](args[0], payload)
                self.send_message(
                    chat_id,
                    f"✅ <b>Đã đổi mật khẩu <code>{esc(args[0])}</code>!</b>\n"
                    f"🔗 <code>{esc(p['proxyString'])}</code>",
                    reply_markup=self.kb_proxy_detail(p),
                )
            except Exception as e:
                self.send_message(chat_id, f"❌ Lỗi: {esc(e)}")
            return

        if cmd == "/note":
            if len(args) < 2:
                self.send_message(chat_id, "Dùng: <code>/note &lt;username&gt; &lt;ghi chú&gt;</code>")
                return
            note = " ".join(args[1:])[:120]
            try:
                p = self.cb["update_proxy"](args[0], {"note": note})
                self.send_message(
                    chat_id,
                    f"✅ <b>Đã cập nhật ghi chú cho <code>{esc(args[0])}</code>!</b>\n\n" + self.render_proxy_text(p),
                    reply_markup=self.kb_proxy_detail(p),
                )
            except Exception as e:
                self.send_message(chat_id, f"❌ Lỗi: {esc(e)}")
            return

        if cmd == "/test":
            if not args:
                self.send_message(chat_id, "Dùng: <code>/test &lt;username&gt;</code>")
                return
            self._run_test(chat_id, args[0])
            return

        if cmd == "/delete":
            if not args:
                self.send_message(chat_id, "Dùng: <code>/delete &lt;username&gt;</code>")
                return
            u = args[0]
            if not self.cb["get_proxy"](u):
                self.send_message(chat_id, f"❌ Không tìm thấy proxy <code>{esc(u)}</code>")
                return
            self.send_message(
                chat_id,
                f"🗑 <b>Xác nhận xóa proxy <code>{esc(u)}</code>?</b>\nHành động này không thể hoàn tác.",
                reply_markup={"inline_keyboard": [[
                    {"text": "🗑 Xóa ngay", "callback_data": f"del_yes:{u}"},
                    {"text": "Hủy", "callback_data": f"info:{u}"},
                ]]},
            )
            return

        if cmd == "/export":
            self._export_txt(chat_id)
            return

        if cmd == "/restart":
            self.send_message(
                chat_id,
                "↻ <b>Xác nhận khởi động lại dịch vụ Squid?</b>",
                reply_markup={"inline_keyboard": [[
                    {"text": "✅ Restart ngay", "callback_data": "restart_yes"},
                    {"text": "Hủy", "callback_data": "menu"},
                ]]},
            )
            return

        self.send_message(chat_id, "Lệnh không hợp lệ. Gõ /help để xem tất cả lệnh.", reply_markup=self.kb_main())

    def _start_create_wizard(self, chat_id):
        self._set_sess(chat_id, "create_user", {})
        self.send_message(
            chat_id,
            "➕ <b>Tạo 1 Proxy mới (Bước 1/4)</b>\n"
            "Nhập <b>username</b> (3–32 ký tự) hoặc gửi <code>-</code> để tự sinh:\n<i>(/cancel để hủy)</i>",
        )

    def _start_bulk_wizard(self, chat_id):
        self._set_sess(chat_id, "bulk_count", {})
        self.send_message(
            chat_id,
            "📦 <b>Tạo hàng loạt Proxy (Bước 1/3)</b>\n"
            "Nhập <b>số lượng proxy</b> muốn tạo (1–100):\n<i>(/cancel để hủy)</i>",
        )

    def _handle_wizard_input(self, chat_id, sess, text):
        step = sess["step"]
        data = dict(sess.get("data") or {})

        if step == "create_user":
            data["username"] = "" if text == "-" else text.strip()
            self._set_sess(chat_id, "create_pass", data)
            self.send_message(chat_id, "Bước 2/4: Nhập <b>mật khẩu</b> (≥ 4 ký tự) hoặc gửi <code>-</code> để tự sinh:")
            return

        if step == "create_pass":
            data["password"] = "" if text == "-" else text.strip()
            self._set_sess(chat_id, "create_quota", data)
            self.send_message(
                chat_id,
                "Bước 3/4: Nhập <b>giới hạn dung lượng Data</b> (vd: <code>0</code> không giới hạn, <code>500mb</code>, <code>1gb</code>, <code>10gb</code>):",
            )
            return

        if step == "create_quota":
            try:
                data["quotaBytes"] = parse_size_str(text)
            except Exception as e:
                self.send_message(chat_id, f"❌ {esc(e)} — hãy nhập lại (hoặc /cancel):")
                return
            self._set_sess(chat_id, "create_note", data)
            kb = {
                "inline_keyboard": [[
                    {"text": "Cố định (không tự reset)", "callback_data": "wiz_cyc:none"},
                    {"text": "Tự reset 30 ngày", "callback_data": "wiz_cyc:monthly"},
                ]]
            }
            data["quotaCycle"] = "none"
            self._set_sess(chat_id, "create_cycle", data)
            self.send_message(chat_id, "Bước 4/4: Chọn <b>chu kỳ dung lượng</b>:", reply_markup=kb)
            return

        if step == "create_note":
            note = "" if text == "-" else text.strip()[:120]
            data["note"] = note
            self._clear_sess(chat_id)
            try:
                created = self.cb["create_proxies"]({
                    "count": 1,
                    "username": data.get("username", ""),
                    "password": data.get("password", ""),
                    "quotaBytes": data.get("quotaBytes", 0),
                    "quotaCycle": data.get("quotaCycle", "none"),
                    "note": data["note"],
                })
                p = created[0]
                self.send_message(
                    chat_id,
                    "✅ <b>Đã tạo proxy thành công!</b>\n\n" + self.render_proxy_text(p),
                    reply_markup=self.kb_proxy_detail(p),
                )
            except Exception as e:
                self.send_message(chat_id, f"❌ Tạo proxy lỗi: {esc(e)}", reply_markup=self.kb_main())
            return

        if step == "bulk_count":
            try:
                cnt = int(text)
                if cnt < 1 or cnt > 100:
                    raise ValueError("Số lượng phải từ 1 đến 100")
            except Exception:
                self.send_message(chat_id, "❌ Vui lòng nhập số nguyên từ 1 đến 100 (hoặc /cancel):")
                return
            data["count"] = cnt
            self._set_sess(chat_id, "bulk_quota", data)
            self.send_message(chat_id, "Bước 2/3: Nhập <b>giới hạn dung lượng mỗi proxy</b> (vd: <code>0</code>, <code>500mb</code>, <code>1gb</code>):")
            return

        if step == "bulk_quota":
            try:
                data["quotaBytes"] = parse_size_str(text)
            except Exception as e:
                self.send_message(chat_id, f"❌ {esc(e)} — hãy nhập lại:")
                return
            self._set_sess(chat_id, "bulk_note", data)
            kb = {
                "inline_keyboard": [[
                    {"text": "Cố định (không tự reset)", "callback_data": "wiz_bcyc:none"},
                    {"text": "Tự reset 30 ngày", "callback_data": "wiz_bcyc:monthly"},
                ]]
            }
            self.send_message(chat_id, "Bước 3/3: Chọn <b>chu kỳ dung lượng</b>:", reply_markup=kb)
            return

        if step == "bulk_note":
            note = "" if text == "-" else text.strip()[:120]
            self._clear_sess(chat_id)
            try:
                created = self.cb["create_proxies"]({
                    "count": data["count"],
                    "quotaBytes": data.get("quotaBytes", 0),
                    "quotaCycle": data.get("quotaCycle", "none"),
                    "note": note,
                })
                self._send_created_bulk(chat_id, created, data.get("quotaBytes", 0), data.get("quotaCycle", "none"))
            except Exception as e:
                self.send_message(chat_id, f"❌ Lỗi: {esc(e)}", reply_markup=self.kb_main())
            return

        if step == "quota_custom":
            u = data["username"]
            try:
                qb = parse_size_str(text)
                p = self.cb["update_proxy"](u, {"quotaBytes": qb})
                self._clear_sess(chat_id)
                self.send_message(
                    chat_id,
                    "✅ <b>Đã cập nhật giới hạn data!</b>\n\n" + self.render_proxy_text(p),
                    reply_markup=self.kb_proxy_detail(p),
                )
            except Exception as e:
                self.send_message(chat_id, f"❌ {esc(e)} — nhập lại hoặc /cancel:")
            return

        if step == "edit_pass":
            u = data["username"]
            try:
                payload = {"regeneratePassword": True} if text.lower() in ("random", "-") else {"password": text.strip()}
                p = self.cb["update_proxy"](u, payload)
                self._clear_sess(chat_id)
                self.send_message(
                    chat_id,
                    f"✅ <b>Đã đổi mật khẩu <code>{esc(u)}</code>!</b>\n🔗 <code>{esc(p['proxyString'])}</code>",
                    reply_markup=self.kb_proxy_detail(p),
                )
            except Exception as e:
                self.send_message(chat_id, f"❌ {esc(e)} — nhập lại hoặc /cancel:")
            return

        if step == "edit_note":
            u = data["username"]
            note = "" if text == "-" else text.strip()[:120]
            try:
                p = self.cb["update_proxy"](u, {"note": note})
                self._clear_sess(chat_id)
                self.send_message(
                    chat_id,
                    f"✅ <b>Đã lưu ghi chú cho <code>{esc(u)}</code>!</b>\n\n" + self.render_proxy_text(p),
                    reply_markup=self.kb_proxy_detail(p),
                )
            except Exception as e:
                self.send_message(chat_id, f"❌ {esc(e)}")
            return

        self._clear_sess(chat_id)

    def _send_created_bulk(self, chat_id, created, qb, cyc):
        qtxt = fmt_bytes(qb) if qb > 0 else "Không giới hạn"
        ctext = "Tự reset 30 ngày" if cyc == "monthly" else "Cố định"
        lines = [x["proxyString"] for x in created]
        header = f"✅ <b>Đã tạo {len(created)} proxy!</b>\n📊 Quota: <b>{qtxt}</b> • Chu kỳ: <b>{ctext}</b>"
        if len(created) <= 15:
            body = "\n".join(f"<code>{esc(l)}</code>" for l in lines)
            self.send_message(chat_id, f"{header}\n\n{body}", reply_markup=self.kb_main())
        else:
            content = ("\n".join(lines) + "\n").encode("utf-8")
            self.send_document(chat_id, "new_proxies.txt", content, caption=header)
            self.send_message(chat_id, "Chọn thao tác tiếp theo:", reply_markup=self.kb_main())

    def _export_txt(self, chat_id):
        items = self.cb["list_proxies"]()
        if not items:
            self.send_message(chat_id, "Chưa có proxy nào để xuất.", reply_markup=self.kb_main())
            return
        lines = [p["proxyString"] for p in items]
        content = ("\n".join(lines) + "\n").encode("utf-8")
        self.send_document(
            chat_id,
            "http_proxies.txt",
            content,
            caption=f"📤 Đã xuất <b>{len(items)}</b> HTTP Proxy (định dạng <code>ip:port:user:pass</code>)",
        )

    def _run_test(self, chat_id, username):
        p = self.cb["get_proxy"](username)
        if not p:
            self.send_message(chat_id, f"❌ Không tìm thấy proxy <code>{esc(username)}</code>")
            return
        self.send_message(chat_id, f"⏳ Đang kiểm tra live <code>{esc(username)}</code>...")
        r = self.cb["test_proxy"](username)
        if r.get("ok"):
            msg = (
                f"✅ <b>Proxy <code>{esc(username)}</code> đang SỐNG!</b>\n"
                f"🌍 Exit IP: <code>{esc(r.get('exitIp'))}</code>\n"
                f"⚡ Độ trễ: <b>{r.get('latencyMs')} ms</b>"
            )
        else:
            msg = (
                f"❌ <b>Proxy <code>{esc(username)}</code> KHÔNG hoạt động!</b>\n"
                f"Chi tiết: <code>{esc(r.get('error') or r.get('httpCode'))}</code>"
            )
        self.send_message(chat_id, msg, reply_markup=self.kb_proxy_detail(p))

    def _handle_callback(self, cb):
        cb_id = cb.get("id", "")
        msg = cb.get("message") or {}
        chat_id = str((msg.get("chat") or {}).get("id", ""))
        msg_id = msg.get("message_id")
        data = str(cb.get("data") or "")
        if not chat_id:
            return
        if not self._is_admin(chat_id):
            self.answer_callback(cb_id, "Bạn chưa có quyền quản trị bot này.", show_alert=True)
            return

        if data == "menu":
            self._clear_sess(chat_id)
            self.answer_callback(cb_id)
            self.edit_or_send(
                chat_id,
                msg_id,
                "🦊 <b>Fox Proxy Manager Bot</b>\nChọn chức năng bên dưới:",
                reply_markup=self.kb_main(),
            )
            return

        if data == "stats":
            self.answer_callback(cb_id)
            self.edit_or_send(chat_id, msg_id, self.render_stats_text(), reply_markup=self.kb_main())
            return

        if data == "help":
            self.answer_callback(cb_id)
            self.edit_or_send(chat_id, msg_id, self.render_help(), reply_markup=self.kb_main())
            return

        if data.startswith("list:"):
            _, filt, page_s = data.split(":", 2)
            self.answer_callback(cb_id)
            txt, kb = self.render_list(filt, int(page_s or 0))
            self.edit_or_send(chat_id, msg_id, txt, reply_markup=kb)
            return

        if data.startswith("info:"):
            u = data.split(":", 1)[1]
            p = self.cb["get_proxy"](u)
            if not p:
                self.answer_callback(cb_id, "Proxy không còn tồn tại!", show_alert=True)
                return
            self.answer_callback(cb_id)
            self.edit_or_send(chat_id, msg_id, self.render_proxy_text(p), reply_markup=self.kb_proxy_detail(p))
            return

        if data.startswith("copy:"):
            u = data.split(":", 1)[1]
            p = self.cb["get_proxy"](u)
            if not p:
                self.answer_callback(cb_id, "Không tìm thấy proxy", show_alert=True)
                return
            self.answer_callback(cb_id, "Đã gửi chuỗi proxy để copy!")
            self.send_message(chat_id, f"<code>{esc(p['proxyString'])}</code>")
            return

        if data.startswith("test:"):
            u = data.split(":", 1)[1]
            self.answer_callback(cb_id, "Đang kiểm tra...")
            self._run_test(chat_id, u)
            return

        if data.startswith("lock:") or data.startswith("unlock:"):
            act, u = data.split(":", 1)
            new_st = "disabled" if act == "lock" else "active"
            try:
                p = self.cb["update_proxy"](u, {"status": new_st})
                self.answer_callback(cb_id, "Đã khóa!" if act == "lock" else "Đã mở khóa!")
                self.edit_or_send(chat_id, msg_id, self.render_proxy_text(p), reply_markup=self.kb_proxy_detail(p))
            except Exception as e:
                self.answer_callback(cb_id, str(e), show_alert=True)
            return

        if data.startswith("reset_ok:"):
            u = data.split(":", 1)[1]
            try:
                self.cb["reset_usage"]({"usernames": [u]})
                p = self.cb["get_proxy"](u)
                if not p:
                    self.answer_callback(cb_id, "Không tìm thấy proxy", show_alert=True)
                    return
                self.answer_callback(cb_id, "Đã reset data về 0!")
                self.edit_or_send(chat_id, msg_id, self.render_proxy_text(p), reply_markup=self.kb_proxy_detail(p))
            except Exception as e:
                self.answer_callback(cb_id, str(e), show_alert=True)
            return

        if data == "reset_all_yes":
            res = self.cb["reset_usage"]({"mode": "all"})
            self.answer_callback(cb_id, f"Đã reset {res.get('reset', 0)} proxy!")
            self.edit_or_send(
                chat_id,
                msg_id,
                f"✅ Đã reset dung lượng về 0 cho <b>{res.get('reset', 0)}</b> proxy.",
                reply_markup=self.kb_main(),
            )
            return

        if data.startswith("qmenu:"):
            u = data.split(":", 1)[1]
            self.answer_callback(cb_id)
            txt, kb = self.render_quota_picker(u)
            self.edit_or_send(chat_id, msg_id, txt, reply_markup=kb)
            return

        if data.startswith("qset:"):
            _, u, bstr = data.split(":", 2)
            try:
                p = self.cb["update_proxy"](u, {"quotaBytes": int(bstr)})
                self.answer_callback(cb_id, "Đã cập nhật giới hạn!")
                self.edit_or_send(chat_id, msg_id, self.render_proxy_text(p), reply_markup=self.kb_proxy_detail(p))
            except Exception as e:
                self.answer_callback(cb_id, str(e), show_alert=True)
            return

        if data.startswith("qcyc:"):
            _, u, cyc = data.split(":", 2)
            try:
                self.cb["update_proxy"](u, {"quotaCycle": cyc})
                self.answer_callback(cb_id, "Đã đổi chu kỳ!")
                txt, kb = self.render_quota_picker(u)
                self.edit_or_send(chat_id, msg_id, txt, reply_markup=kb)
            except Exception as e:
                self.answer_callback(cb_id, str(e), show_alert=True)
            return

        if data.startswith("qcustom:"):
            u = data.split(":", 1)[1]
            self._set_sess(chat_id, "quota_custom", {"username": u})
            self.answer_callback(cb_id)
            self.send_message(
                chat_id,
                f"✏ Nhập giới hạn data mới cho <code>{esc(u)}</code>\n(vd: <code>0</code> không giới hạn, <code>500mb</code>, <code>2.5gb</code> — /cancel để hủy):",
            )
            return

        if data.startswith("pw_ask:"):
            u = data.split(":", 1)[1]
            self._set_sess(chat_id, "edit_pass", {"username": u})
            self.answer_callback(cb_id)
            self.send_message(
                chat_id,
                f"🔑 Nhập mật khẩu mới cho <code>{esc(u)}</code> (hoặc gửi <code>random</code> để tự sinh — /cancel để hủy):",
            )
            return

        if data.startswith("note_ask:"):
            u = data.split(":", 1)[1]
            self._set_sess(chat_id, "edit_note", {"username": u})
            self.answer_callback(cb_id)
            self.send_message(
                chat_id,
                f"📝 Nhập ghi chú mới cho <code>{esc(u)}</code> (gửi <code>-</code> để xóa ghi chú — /cancel để hủy):",
            )
            return

        if data.startswith("del_ask:"):
            u = data.split(":", 1)[1]
            self.answer_callback(cb_id)
            self.edit_or_send(
                chat_id,
                msg_id,
                f"🗑 <b>Xác nhận xóa proxy <code>{esc(u)}</code>?</b>\nKhông thể hoàn tác.",
                reply_markup={"inline_keyboard": [[
                    {"text": "🗑 Xóa ngay", "callback_data": f"del_yes:{u}"},
                    {"text": "Hủy", "callback_data": f"info:{u}"},
                ]]},
            )
            return

        if data.startswith("del_yes:"):
            u = data.split(":", 1)[1]
            try:
                self.cb["delete_proxy"](u)
                self.answer_callback(cb_id, "Đã xóa proxy!")
                txt, kb = self.render_list("all", 0)
                self.edit_or_send(chat_id, msg_id, txt, reply_markup=kb)
            except Exception as e:
                self.answer_callback(cb_id, str(e), show_alert=True)
            return

        if data == "export":
            self.answer_callback(cb_id, "Đang xuất file...")
            self._export_txt(chat_id)
            return

        if data == "restart_ask":
            self.answer_callback(cb_id)
            self.edit_or_send(
                chat_id,
                msg_id,
                "↻ <b>Xác nhận khởi động lại Squid Proxy?</b>",
                reply_markup={"inline_keyboard": [[
                    {"text": "✅ Restart ngay", "callback_data": "restart_yes"},
                    {"text": "Hủy", "callback_data": "menu"},
                ]]},
            )
            return

        if data == "restart_yes":
            ok, err = self.cb["restart_squid"]()
            if ok:
                self.answer_callback(cb_id, "Đã restart Squid!")
                self.edit_or_send(chat_id, msg_id, "✅ <b>Đã restart Squid thành công!</b>\n\n" + self.render_stats_text(), reply_markup=self.kb_main())
            else:
                self.answer_callback(cb_id, "Restart thất bại!", show_alert=True)
                self.send_message(chat_id, f"❌ Restart lỗi: <code>{esc(err)}</code>")
            return

        if data == "wiz_create":
            self.answer_callback(cb_id)
            self._start_create_wizard(chat_id)
            return

        if data == "wiz_bulk":
            self.answer_callback(cb_id)
            self._start_bulk_wizard(chat_id)
            return

        if data.startswith("wiz_cyc:"):
            cyc = data.split(":", 1)[1]
            sess = self._get_sess(chat_id)
            if not sess:
                self.answer_callback(cb_id, "Phiên đã hết hạn", show_alert=True)
                return
            d = dict(sess["data"])
            d["quotaCycle"] = cyc
            self._set_sess(chat_id, "create_note", d)
            self.answer_callback(cb_id)
            self.send_message(chat_id, "Nhập <b>ghi chú</b> cho proxy (gửi <code>-</code> để bỏ qua):")
            return

        if data.startswith("wiz_bcyc:"):
            cyc = data.split(":", 1)[1]
            sess = self._get_sess(chat_id)
            if not sess:
                self.answer_callback(cb_id, "Phiên đã hết hạn", show_alert=True)
                return
            d = dict(sess["data"])
            d["quotaCycle"] = cyc
            self._set_sess(chat_id, "bulk_note", d)
            self.answer_callback(cb_id)
            self.send_message(chat_id, "Nhập <b>ghi chú</b> chung cho lô proxy (gửi <code>-</code> để bỏ qua):")
            return

        self.answer_callback(cb_id)
