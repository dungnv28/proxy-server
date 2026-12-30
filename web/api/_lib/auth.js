const crypto = require('crypto');

function getSecret() {
  return process.env.SESSION_SECRET || process.env.PROXY_API_KEY || 'change-me-secret';
}

function signToken(username = 'admin', mustChangePassword = false) {
  const exp = Date.now() + 24 * 60 * 60 * 1000;
  const payload = Buffer.from(
    JSON.stringify({ exp, role: 'admin', username, mustChangePassword: Boolean(mustChangePassword) })
  ).toString('base64url');
  const sig = crypto.createHmac('sha256', getSecret()).update(payload).digest('base64url');
  return `${payload}.${sig}`;
}

function verifyToken(req) {
  const auth = String(req.headers.authorization || '');
  const token = auth.startsWith('Bearer ') ? auth.slice(7).trim() : String(req.headers['x-session-token'] || '');
  if (!token || !token.includes('.')) return null;
  const [payload, sig] = token.split('.', 2);
  const expected = crypto.createHmac('sha256', getSecret()).update(payload).digest('base64url');
  const a = Buffer.from(sig);
  const b = Buffer.from(expected);
  if (a.length !== b.length || !crypto.timingSafeEqual(a, b)) return null;
  try {
    const data = JSON.parse(Buffer.from(payload, 'base64url').toString('utf8'));
    if (data.exp > Date.now() && data.role === 'admin') {
      return data;
    }
    return null;
  } catch {
    return null;
  }
}

function requireActiveSession(req, res) {
  const session = verifyToken(req);
  if (!session) {
    res.status(401).json({ ok: false, error: 'Phiên đăng nhập hết hạn, vui lòng đăng nhập lại.' });
    return null;
  }
  if (session.mustChangePassword) {
    res.status(403).json({
      ok: false,
      code: 'PASSWORD_CHANGE_REQUIRED',
      error: 'Bạn bắt buộc phải đổi mật khẩu mặc định trước khi sử dụng!'
    });
    return null;
  }
  return session;
}

module.exports = { signToken, verifyToken, requireActiveSession };
