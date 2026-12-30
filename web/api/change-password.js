const { verifyToken, signToken } = require('./_lib/auth');
const { agentFetch } = require('./_lib/agent');

module.exports = async function handler(req, res) {
  if (req.method !== 'POST') return res.status(405).json({ ok: false, error: 'Method not allowed' });
  const session = verifyToken(req);
  if (!session) {
    return res.status(401).json({ ok: false, error: 'Phiên đăng nhập hết hạn, vui lòng đăng nhập lại.' });
  }
  const { currentPassword, newPassword, newUsername } = req.body || {};
  try {
    const r = await agentFetch('/api/auth/change-password', {
      method: 'POST',
      body: { currentPassword, newPassword, newUsername }
    });
    if (!r.data || !r.data.ok) {
      return res.status(r.status).json(r.data || { ok: false, error: 'Không thể đổi mật khẩu!' });
    }
    return res.status(200).json({
      ok: true,
      username: r.data.username,
      mustChangePassword: false,
      token: signToken(r.data.username, false),
      message: r.data.message || 'Đổi mật khẩu thành công!'
    });
  } catch (err) {
    return res.status(502).json({ ok: false, error: 'Không kết nối được VPS Agent: ' + err.message });
  }
};
