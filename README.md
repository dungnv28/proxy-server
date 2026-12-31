# Fox Proxy Manager — HTTP Proxy (Squid) + Vercel CRUD Panel

Hệ thống dựng **HTTP Proxy Server (Squid 6)** định dạng chuẩn **`ip:port:user:pass`** trên VPS Ubuntu/Debian kèm **REST API Agent** nhẹ (Python stdlib, 0 dependency ngoài), **Web CRUD Dashboard** deploy trên **Vercel**, và tự động trỏ tên miền trên **Cloudflare**.

---

## Cấu trúc dự án

```text
proxy-server/
├── vps/
│   ├── install.sh        # Script cài đặt tự động 1 lệnh (Swap, Squid, Agent, UFW, Vercel, Cloudflare)
│   └── server.py         # REST API Agent quản lý /etc/squid/passwd & /etc/proxy-manager/*
├── web/
│   ├── api/
│   │   ├── _lib/auth.js      # HMAC-SHA256 session token + chặn truy cập nếu chưa đổi pass mặc định
│   │   ├── _lib/agent.js     # Gọi server-side sang VPS Agent (giấu X-API-Key)
│   │   ├── login.js          # POST /api/login (kiểm tra admin.json trên VPS)
│   │   ├── change-password.js# POST /api/change-password (đổi mật khẩu lần đầu / trong panel)
│   │   ├── proxies.js        # GET / POST / PUT / DELETE /api/proxies
│   │   ├── test.js           # POST /api/test (check live exit IP + latency)
│   │   └── squid.js          # POST /api/squid (restart Squid)
│   ├── public/
│   │   ├── favicon.svg   # Favicon SVG Fox Proxy
│   │   └── index.html    # Giao diện quản trị CRUD tiếng Việt (responsive)
│   ├── package.json
│   ├── vercel.json
│   └── .env.example
├── .gitignore
└── README.md
```

---

## 1. Cài đặt tự động lên VPS (1 lệnh duy nhất)

Hỗ trợ **Ubuntu 20.04 / 22.04 / 24.04** và **Debian 11 / 12** (tối ưu sẵn cho cả VPS **1 Core / 1 GB RAM**).

```bash
git clone https://github.com/dungnv28/proxy-server.git
cd proxy-server
sudo bash vps/install.sh
```

Script `vps/install.sh` sẽ tự động làm toàn bộ:
1. Tự nhận diện IP public của VPS.
2. Tự tạo **Swap 2 GB** nếu VPS có RAM ≤ 1.5 GB và chưa có Swap.
3. Cài đặt `squid`, `apache2-utils` (`htpasswd`), `curl`, `openssl`, `python3`, `ufw`, `jq`.
4. Cấu hình **Squid HTTP Proxy** (port mặc định `3128`):
   - Xác thực `basic_ncsa_auth` qua `/etc/squid/passwd` (`ip:port:user:pass`).
   - Ẩn IP gốc (`forwarded_for delete`, `via off`, chặn `X-Forwarded-For` / `Via`).
   - Chế độ RAM thấp (`cache deny all`, `cache_mem 16 MB`).
   - `credentialsttl 10 seconds` + tự động `squid -k reconfigure` mỗi khi CRUD để khóa/đổi mật khẩu có hiệu lực gần như ngay lập tức.
5. Cài đặt và khởi chạy **`proxy-agent.service`** (`systemd`, port mặc định `8787`, tự chạy lại khi reboot/crash), lưu cấu hình bảo mật tại `/opt/proxy-agent/.env` (`chmod 600`).
6. Tự mở **Firewall UFW** cho TCP `22`, `3128` (HTTP Proxy), `8787` (Agent API).
7. *(Tùy chọn)* Nếu truyền `VERCEL_TOKEN`, script tự deploy thư mục `web/` lên Vercel và gắn biến môi trường.
8. *(Tùy chọn)* Nếu truyền `CF_API_TOKEN`, `CF_ZONE_ID`, `CUSTOM_DOMAIN`, script tự tạo/cập nhật bản ghi **CNAME** trên Cloudflare trỏ về Vercel!

### Chế độ chạy tự động 100% không cần hỏi (kèm deploy Vercel + trỏ Cloudflare)

```bash
sudo HTTP_PORT=3128 \
     AGENT_PORT=8787 \
     VERCEL_TOKEN="vercel_token_cua_ban" \
     VERCEL_PROJECT_NAME="proxy-manager-fox" \
     CUSTOM_DOMAIN="proxy.fox-uni.io.vn" \
     CF_API_TOKEN="cloudflare_dns_edit_token" \
     CF_ZONE_ID="cloudflare_zone_id" \
     CF_PROXIED="false" \
     bash vps/install.sh
```

> Lưu ý: để auto-deploy Vercel ngay trên VPS, VPS cần có sẵn `node` / `npx`. Nếu VPS chưa có Node.js, script sẽ tự bỏ qua bước Vercel và in ra `PROXY_API_KEY` + thông tin đăng nhập mặc định (`admin` / `admin`) để bạn deploy thủ công theo mục 2.

---

## 2. Quy trình Deploy Web CRUD lên Vercel & trỏ Domain Cloudflare (thủ công)

### Bước 1: Deploy thư mục `web/` lên Vercel
1. Vào [Vercel](https://vercel.com/new) → **Import** repo `dungnv28/proxy-server`.
2. Đặt **Root Directory** = `web`.
3. Thêm các **Environment Variables** (Production) theo giá trị `vps/install.sh` đã in ra (hoặc xem trong `/opt/proxy-agent/.env` trên VPS):
   | Biến | Ví dụ | Ghi chú |
   |---|---|---|
   | `PROXY_AGENT_URL` | `http://IP_VPS:8787` | Địa chỉ API Agent trên VPS |
   | `PROXY_API_KEY` | `(48 ký tự hex)` | Trùng với VPS, chỉ server-side Vercel dùng |
   | `SESSION_SECRET` | `(chuỗi ngẫu nhiên)` | Khóa ký HMAC-SHA256 cho session token |
4. Bấm **Deploy**.
5. Mở domain đã deploy và đăng nhập lần đầu bằng **`admin` / `admin`** → hệ thống sẽ **bắt buộc đổi mật khẩu mới** (tối thiểu 6 ký tự, không được đặt lại là `admin`) trước khi mở bảng điều khiển CRUD! Mật khẩu được băm **SHA-256 + random salt** và lưu tại `/etc/proxy-manager/admin.json` trên VPS.

### Bước 2: Gắn Custom Domain & trỏ DNS Cloudflare
1. Trên Vercel Project → **Settings → Domains** → thêm domain (vd: `proxy.fox-uni.io.vn`).
2. Xem giá trị **CNAME** Vercel khuyến nghị (vd: `cname.vercel-dns.com` hoặc `xxxx.vercel-dns-017.com`).
3. Trên **Cloudflare DNS** → tạo bản ghi:
   - **Type:** `CNAME`
   - **Name:** `proxy` (hoặc subdomain bạn muốn)
   - **Target:** giá trị CNAME Vercel cấp
   - **Proxy status:** **DNS only** (đám mây xám) để Vercel cấp SSL HTTPS tự động không bị vòng lặp redirect.

---

## 3. Sử dụng & Kiểm tra Proxy

### Định dạng proxy
```text
IP_VPS:3128:USERNAME:PASSWORD
```

### Test nhanh bằng `curl`
```bash
curl -x http://USER:PASS@IP_VPS:3128 http://api.ipify.org
```
Nếu trả về đúng `IP_VPS` là proxy hoạt động tốt!

### Kiểm tra sức khỏe dịch vụ trên VPS
```bash
systemctl status squid proxy-agent
curl -H "X-API-Key: YOUR_API_KEY" http://127.0.0.1:8787/api/health
tail -f /var/log/squid/access.log
```

---

## 4. Danh sách Endpoint API

### Trên VPS Agent (`http://IP_VPS:8787`, bắt buộc header `X-API-Key`)
| Method | Path | Chức năng |
|---|---|---|
| `POST` | `/api/auth/login` | Xác thực tài khoản Admin (`admin.json`, mặc định `admin/admin`) |
| `POST` | `/api/auth/change-password` | Đổi mật khẩu Admin (tắt cờ `mustChangePassword`) |
| `GET` | `/api/health` | Trạng thái Squid, RAM, uptime, tổng data đã dùng, số lượng proxy (gồm `quotaExceeded`) |
| `GET` | `/api/proxies` | Liệt kê tất cả proxy kèm `quotaBytes`, `usedBytes`, `uploadBytes`, `downloadBytes`, `remainingBytes`, `quotaPercent`, `quotaCycle`, `quotaResetAt` |
| `POST` | `/api/proxies` | Tạo 1 hoặc hàng loạt (`count`: 1–100, `username`, `password`, `note`, `quotaBytes`/`quotaGB`/`quotaMB`, `quotaCycle`: `"none"`/`"monthly"`) |
| `PUT` | `/api/proxies/:username` | Sửa `password`, `regeneratePassword`, `status`, `note`, `quotaBytes`/`quotaGB`/`quotaMB`, `quotaCycle`, `resetUsage: true` |
| `POST` | `/api/proxies/reset-usage` | Reset dung lượng đã dùng về 0 (`usernames: [...]` hoặc `mode: "all"`) — tự mở lại proxy `quota_exceeded` |
| `DELETE` | `/api/proxies/:username` | Xóa 1 proxy |
| `POST` | `/api/proxies/bulk-delete` | Xóa nhiều (`usernames: [...]`) hoặc tất cả (`mode: "all"`) |
| `POST` | `/api/proxies/test` | Test live 1 proxy qua Squid (`http://api.ipify.org`) |
| `POST` | `/api/squid/restart` | Khởi động lại dịch vụ Squid |
| `GET / POST / PUT` | `/api/telegram` | Xem/cập nhật Bot Token, bật/tắt Bot, `adminChatIds`, cảnh báo 80%/100% |
| `POST` | `/api/telegram/test` | Gửi tin nhắn kiểm tra tới Admin Telegram |
| `POST` | `/api/telegram/sync-commands` | Đồng bộ lại menu lệnh (`setMyCommands`) |
| `POST` | `/api/telegram/pair-code` | Tạo mã ghép nối `/pair <6 số>` dùng 1 lần để cấp quyền Admin |

> **Lưu ý:** Tính năng giới hạn chỉ áp dụng cho **tổng dung lượng dữ liệu (upload + download)** — hết dung lượng sẽ tự chuyển trạng thái `quota_exceeded` và dừng hoạt động. **Tốc độ/băng thông vẫn không giới hạn.**

### Trên Web Panel Vercel (yêu cầu `Authorization: Bearer <token>` sau `/api/login`)
- `POST /api/login` — `{ "username": "...", "password": "..." }` → trả HMAC token 24h + cờ `mustChangePassword`
- `POST /api/change-password` — `{ "currentPassword": "...", "newPassword": "..." }` → đổi mật khẩu & cấp lại token mới
- `GET / POST / PUT / PATCH / DELETE /api/proxies` *(PATCH dùng để reset dung lượng đã dùng; bị chặn `403 PASSWORD_CHANGE_REQUIRED` nếu chưa đổi mật khẩu mặc định)*
- `GET / POST / PUT /api/telegram` *(nút **🤖 Telegram Bot** trên giao diện web; lưu token tại `/etc/proxy-manager/telegram.json` trên VPS)*
- `POST /api/test`
- `POST /api/squid`

---

## 5. Khuyến nghị bảo mật khi chạy Production
- **Không commit** file `.env`, `PROXY_API_KEY`, `ADMIN_PASSWORD` hoặc `proxy_users.db` lên GitHub.
- Đổi mật khẩu admin trực tiếp trong trang quản trị (nút **Đổi mật khẩu**). Tài khoản mặc định khi cài mới là `admin` / `admin` và bắt buộc đổi ở lần đăng nhập đầu tiên.
- Nếu VPS chỉ phục vụ Vercel, có thể giới hạn port `8787` hoặc đặt reverse proxy HTTPS (Nginx/Caddy) trước `proxy-agent`.
- Dữ liệu người dùng proxy được lưu đồng bộ tại:
  - `/etc/proxy-manager/proxy_users.json` (JSON đầy đủ kèm ghi chú & trạng thái)
  - `/etc/proxy-manager/proxy_users.db` (`USERNAME:PASSWORD:CREATED_DATE:STATUS`)
  - `/etc/squid/passwd` (htpasswd cho Squid, chỉ chứa user `active`)
