#!/usr/bin/env bash
# =============================================================================
# Fox Proxy Manager — Auto Installer (Squid HTTP Proxy + CRUD Agent + Vercel + Cloudflare)
# Ho tro: Ubuntu 20.04/22.04/24.04 & Debian 11/12
# Chay:
#   sudo bash vps/install.sh
# Hoac truyen bien moi truong de chay tu dong hoan toan (khong hoi):
#   sudo HTTP_PORT=3128 AGENT_PORT=8787 \
#        VERCEL_TOKEN="..." CF_API_TOKEN="..." CF_ZONE_ID="..." CUSTOM_DOMAIN="proxy.example.com" \
#        bash vps/install.sh
# =============================================================================
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"

# ---- Mau log ----
BLUE='\033[0;34m'; GREEN='\033[0;32m'; YELLOW='\033[1;33m'; RED='\033[0;31m'; NC='\033[0m'
info()    { echo -e "${BLUE}[INFO]${NC} $*"; }
ok()      { echo -e "${GREEN}[OK]${NC} $*"; }
warn()    { echo -e "${YELLOW}[WARN]${NC} $*"; }
err()     { echo -e "${RED}[ERROR]${NC} $*" >&2; }

if [[ "${EUID}" -ne 0 ]]; then
  err "Vui long chay voi quyen root (sudo bash vps/install.sh)"
  exit 1
fi

# ---- Cau hinh mac dinh ----
HTTP_PORT="${HTTP_PORT:-3128}"
AGENT_PORT="${AGENT_PORT:-8787}"
SERVER_IP="${SERVER_IP:-}"
DEFAULT_ADMIN_USER="${DEFAULT_ADMIN_USER:-admin}"
DEFAULT_ADMIN_PASSWORD="${DEFAULT_ADMIN_PASSWORD:-admin}"
PROXY_API_KEY="${PROXY_API_KEY:-}"
CUSTOM_DOMAIN="${CUSTOM_DOMAIN:-}"
CF_API_TOKEN="${CF_API_TOKEN:-}"
CF_ZONE_ID="${CF_ZONE_ID:-}"
CF_PROXIED="${CF_PROXIED:-false}"
VERCEL_TOKEN="${VERCEL_TOKEN:-}"
VERCEL_PROJECT_NAME="${VERCEL_PROJECT_NAME:-fox-proxy-manager}"
CREATE_SWAP="${CREATE_SWAP:-auto}"

# ---- Phat hien IP public ----
if [[ -z "${SERVER_IP}" ]]; then
  SERVER_IP="$(curl -4 -sS -m 6 https://api.ipify.org || curl -4 -sS -m 6 https://ifconfig.me || hostname -I | awk '{print $1}')"
fi
if [[ -z "${SERVER_IP}" ]]; then
  err "Khong tu nhan dien duoc IP public. Hay truyen SERVER_IP=..."
  exit 1
fi

# ---- Hoi tuy chon neu chay tuong tac ----
if [[ -t 0 && -z "${CUSTOM_DOMAIN}" ]]; then
  echo -e "${GREEN}=== FOX PROXY MANAGER — AUTO INSTALLER ===${NC}"
  read -r -p "HTTP Proxy port [${HTTP_PORT}]: " input_hp || true
  HTTP_PORT="${input_hp:-$HTTP_PORT}"
  read -r -p "CRUD Agent API port [${AGENT_PORT}]: " input_ap || true
  AGENT_PORT="${input_ap:-$AGENT_PORT}"
  read -r -p "Domain tuy chinh muon tro ve Vercel (vd: proxy.fox-uni.io.vn, Enter de bo qua): " input_dom || true
  CUSTOM_DOMAIN="${input_dom:-}"
fi

# ---- Tao secret ngau nhien neu chua co ----
if [[ -f /opt/proxy-agent/.env ]]; then
  info "Phat hien /opt/proxy-agent/.env cu, giu nguyen PROXY_API_KEY neu chua ghi de..."
  # shellcheck disable=SC1091
  source /opt/proxy-agent/.env || true
fi
PROXY_API_KEY="${PROXY_API_KEY:-$(openssl rand -hex 24)}"
SESSION_SECRET="${SESSION_SECRET:-$(openssl rand -hex 24)}"

info "Server IP : ${SERVER_IP}"
info "Squid Port: ${HTTP_PORT}"
info "Agent Port: ${AGENT_PORT}"

# ---- 1. Tao Swap neu VPS <= 1.5GB RAM va chua co swap ----
if [[ "${CREATE_SWAP}" == "auto" ]]; then
  MEM_MB=$(awk '/MemTotal:/ {print int($2/1024)}' /proc/meminfo)
  SWAP_MB=$(awk '/SwapTotal:/ {print int($2/1024)}' /proc/meminfo)
  if [[ "${MEM_MB}" -le 1536 && "${SWAP_MB}" -lt 512 && ! -f /swapfile ]]; then
    info "VPS it RAM (${MEM_MB} MB) — dang tao Swap 2 GB..."
    fallocate -l 2G /swapfile
    chmod 600 /swapfile
    mkswap /swapfile >/dev/null
    swapon /swapfile
    grep -q '/swapfile' /etc/fstab || echo '/swapfile none swap sw 0 0' >> /etc/fstab
    sysctl -w vm.swappiness=20 >/dev/null
    ok "Da kich hoat Swap 2 GB"
  fi
fi

# ---- 2. Cai dat packages ----
info "Dang cai dat squid, apache2-utils, curl, openssl, python3, ufw, jq..."
apt-get update -qq
apt-get install -y -qq squid apache2-utils curl openssl python3 ufw jq >/dev/null

# ---- 3. Cau hinh Squid HTTP Proxy (low RAM, anonymous, instant auth reload) ----
AUTH_HELPER="/usr/lib/squid/basic_ncsa_auth"
if [[ ! -x "${AUTH_HELPER}" ]]; then
  AUTH_HELPER="$(find /usr/lib* -name basic_ncsa_auth 2>/dev/null | head -n 1 || true)"
fi
if [[ -z "${AUTH_HELPER}" || ! -x "${AUTH_HELPER}" ]]; then
  err "Khong tim thay helper basic_ncsa_auth!"
  exit 1
fi

mkdir -p /etc/proxy-manager /opt/proxy-agent
touch /etc/squid/passwd
chown proxy:proxy /etc/squid/passwd 2>/dev/null || chown squid:squid /etc/squid/passwd 2>/dev/null || true
chmod 644 /etc/squid/passwd

[[ -f /etc/squid/squid.conf.orig ]] || cp /etc/squid/squid.conf /etc/squid/squid.conf.orig

cat > /etc/squid/squid.conf <<EOF
http_port ${HTTP_PORT}

# Basic authentication (ip:port:user:pass)
auth_param basic program ${AUTH_HELPER} /etc/squid/passwd
auth_param basic children 5 startup=1 idle=1
auth_param basic realm HTTP Proxy Authentication Required
auth_param basic credentialsttl 5 seconds
auth_param basic casesensitive on

acl authenticated proxy_auth REQUIRED
http_access allow authenticated
http_access deny all

# Low memory profile (phu hop VPS 1GB RAM)
cache deny all
cache_mem 16 MB
maximum_object_size 4 MB
visible_hostname ${CUSTOM_DOMAIN:-proxy-server}

# Privacy (anonymous HTTP proxy)
forwarded_for delete
via off
request_header_access X-Forwarded-For deny all
request_header_access Via deny all

# Timeouts & DNS
dns_nameservers 1.1.1.1 8.8.8.8
connect_timeout 30 seconds
read_timeout 2 minutes
request_timeout 2 minutes
pid_filename /run/squid.pid
logformat fox_quota %ts.%03tu %[un %>st %<st %st %Ss/%03>Hs %rm
access_log stdio:/var/log/squid/access.log squid
access_log stdio:/var/log/squid/quota.log fox_quota
cache_log /var/log/squid/cache.log
EOF

squid -k parse >/dev/null
systemctl enable squid >/dev/null 2>&1
systemctl restart squid
ok "Squid HTTP Proxy dang chay tai port ${HTTP_PORT}"

# ---- 4. Cai dat CRUD Agent API + Telegram Bot (systemd) ----
if [[ -f "${SCRIPT_DIR}/server.py" ]]; then
  cp "${SCRIPT_DIR}/server.py" /opt/proxy-agent/server.py
else
  err "Khong tim thay ${SCRIPT_DIR}/server.py!"
  exit 1
fi
chmod 755 /opt/proxy-agent/server.py
if [[ -f "${SCRIPT_DIR}/telegram_bot.py" ]]; then
  cp "${SCRIPT_DIR}/telegram_bot.py" /opt/proxy-agent/telegram_bot.py
  chmod 755 /opt/proxy-agent/telegram_bot.py
fi

cat > /opt/proxy-agent/.env <<EOF
PROXY_API_KEY=${PROXY_API_KEY}
SESSION_SECRET=${SESSION_SECRET}
DEFAULT_ADMIN_USER=${DEFAULT_ADMIN_USER}
DEFAULT_ADMIN_PASSWORD=${DEFAULT_ADMIN_PASSWORD}
FORCE_PASSWORD_CHANGE=true
SERVER_IP=${SERVER_IP}
HTTP_PORT=${HTTP_PORT}
AGENT_PORT=${AGENT_PORT}
EOF
chmod 600 /opt/proxy-agent/.env

cat > /etc/systemd/system/proxy-agent.service <<'EOF'
[Unit]
Description=Squid HTTP Proxy CRUD Agent API
After=network.target squid.service

[Service]
Type=simple
WorkingDirectory=/opt/proxy-agent
EnvironmentFile=/opt/proxy-agent/.env
ExecStart=/usr/bin/python3 /opt/proxy-agent/server.py
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable proxy-agent >/dev/null 2>&1
systemctl restart proxy-agent
sleep 2
ok "Proxy CRUD Agent API dang chay tai port ${AGENT_PORT}"

# ---- 5. Mo port Firewall (UFW) ----
info "Cau hinh firewall UFW (mo 22, ${HTTP_PORT}, ${AGENT_PORT})..."
ufw allow 22/tcp >/dev/null
ufw allow "${HTTP_PORT}/tcp" >/dev/null
ufw allow "${AGENT_PORT}/tcp" >/dev/null
ufw --force enable >/dev/null
ok "Da bat UFW va mo cac port can thiet"

# ---- 6. (Tuy chon) Tu dong deploy Web CRUD len Vercel ----
VERCEL_CNAME_TARGET=""
VERCEL_DEPLOY_URL=""
if [[ -n "${VERCEL_TOKEN}" && -d "${REPO_DIR}/web" ]]; then
  info "Phat hien VERCEL_TOKEN — dang tu dong deploy Web Panel len Vercel..."
  if ! command -v node >/dev/null 2>&1 || ! command -v npx >/dev/null 2>&1; then
    warn "Chua co Node.js/npx tren VPS — bo qua auto-deploy Vercel (co the deploy tu may local hoac GitHub)."
  else
    pushd "${REPO_DIR}/web" >/dev/null
    export VERCEL_TOKEN
    npx --yes vercel link --yes --project "${VERCEL_PROJECT_NAME}" --token "${VERCEL_TOKEN}" >/dev/null || true

    set_vercel_env() {
      local k="$1" v="$2"
      printf '%s' "$v" | npx --yes vercel env add "$k" production --force --token "${VERCEL_TOKEN}" >/dev/null 2>&1 || true
    }
    set_vercel_env "PROXY_AGENT_URL" "http://${SERVER_IP}:${AGENT_PORT}"
    set_vercel_env "PROXY_API_KEY"   "${PROXY_API_KEY}"
    set_vercel_env "SESSION_SECRET"  "${SESSION_SECRET}"

    VERCEL_DEPLOY_URL="$(npx --yes vercel deploy --prod --yes --token "${VERCEL_TOKEN}" | tail -n 1 || true)"
    ok "Da deploy Vercel: ${VERCEL_DEPLOY_URL}"

    if [[ -n "${CUSTOM_DOMAIN}" ]]; then
      info "Dang gan custom domain '${CUSTOM_DOMAIN}' tren Vercel..."
      npx --yes vercel domains add "${CUSTOM_DOMAIN}" --token "${VERCEL_TOKEN}" >/dev/null 2>&1 || true
      VERCEL_CNAME_TARGET="$(npx --yes vercel api "/v6/domains/${CUSTOM_DOMAIN}/config" --token "${VERCEL_TOKEN}" 2>/dev/null | jq -r '.recommendedCNAME[0].value // "cname.vercel-dns.com"' | sed 's/\.$//' || echo "cname.vercel-dns.com")"
    fi
    popd >/dev/null
  fi
fi

# ---- 7. (Tuy chon) Tu dong tro DNS tren Cloudflare ----
if [[ -n "${CF_API_TOKEN}" && -n "${CF_ZONE_ID}" && -n "${CUSTOM_DOMAIN}" ]]; then
  CNAME_TARGET="${VERCEL_CNAME_TARGET:-cname.vercel-dns.com}"
  info "Dang tao/cap nhat CNAME tren Cloudflare: ${CUSTOM_DOMAIN} -> ${CNAME_TARGET}..."
  EXISTING_ID="$(curl -sS -H "Authorization: Bearer ${CF_API_TOKEN}" \
    "https://api.cloudflare.com/client/v4/zones/${CF_ZONE_ID}/dns_records?type=CNAME&name=${CUSTOM_DOMAIN}" \
    | jq -r '.result[0].id // empty')"
  PAYLOAD="$(jq -n --arg name "${CUSTOM_DOMAIN}" --arg content "${CNAME_TARGET}" --argjson proxied "${CF_PROXIED}" \
    '{type:"CNAME",name:$name,content:$content,ttl:1,proxied:$proxied,comment:"Managed by fox-proxy-manager install.sh"}')"
  if [[ -n "${EXISTING_ID}" ]]; then
    curl -sS -X PUT -H "Authorization: Bearer ${CF_API_TOKEN}" -H "Content-Type: application/json" \
      --data "${PAYLOAD}" "https://api.cloudflare.com/client/v4/zones/${CF_ZONE_ID}/dns_records/${EXISTING_ID}" | jq -r '"Cloudflare update success=" + (.success|tostring)'
  else
    curl -sS -X POST -H "Authorization: Bearer ${CF_API_TOKEN}" -H "Content-Type: application/json" \
      --data "${PAYLOAD}" "https://api.cloudflare.com/client/v4/zones/${CF_ZONE_ID}/dns_records" | jq -r '"Cloudflare create success=" + (.success|tostring)'
  fi
fi

# ---- 8. In thong tin tong ket ----
echo ""
echo -e "${GREEN}================================================================${NC}"
echo -e "${GREEN}  CAI DAT FOX PROXY MANAGER HOAN TAT!${NC}"
echo -e "${GREEN}================================================================${NC}"
echo "  HTTP Proxy (Squid) : ${SERVER_IP}:${HTTP_PORT} (format: ip:port:user:pass)"
echo "  CRUD Agent API     : http://${SERVER_IP}:${AGENT_PORT}"
echo "  PROXY_API_KEY      : ${PROXY_API_KEY}"
echo "  Admin mac dinh     : ${DEFAULT_ADMIN_USER} / ${DEFAULT_ADMIN_PASSWORD} (BAT BUOC doi mat khau lan dau login)"
echo "  Admin DB           : /etc/proxy-manager/admin.json (SHA-256 + salt)"
echo "  Config luu tai     : /opt/proxy-agent/.env (chmod 600)"
echo "  DB Proxy           : /etc/proxy-manager/proxy_users.db"
[[ -n "${VERCEL_DEPLOY_URL}" ]] && echo "  Vercel URL         : ${VERCEL_DEPLOY_URL}"
[[ -n "${CUSTOM_DOMAIN}" ]] && echo "  Custom Domain      : https://${CUSTOM_DOMAIN}"
echo ""
echo "  Lenh kiem tra nhanh:"
echo "    systemctl status squid proxy-agent"
echo "    curl -H 'X-API-Key: ${PROXY_API_KEY}' http://${SERVER_IP}:${AGENT_PORT}/api/health"
echo -e "${GREEN}================================================================${NC}"
