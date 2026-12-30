const { signToken } = require('./_lib/auth');
const { agentFetch } = require('./_lib/agent');

module.exports = async function handler(req, res) {
  if (req.method !== 'POST') return res.status(405).json({ ok: false, error: 'Method not allowed' });
  const { username, password } = req.body || {};
  const cleanUser = String(username || '').trim();
  const cleanPass = String(password || '');
  if (!cleanUser || !cleanPass) {
    return res.status(400).json({ ok: false, error: 'Vui lòng nhập đầy đủ tài khoản và mật khẩu!' });
  }
  try {
    const r = await agentFetch('/api/auth/login', {
      method: 'POST',
      body: { username: cleanUser, password: cleanPass }
    });
    if (!r.data || !r.data.ok) {
      return res.status(r.status).json({ ok: false, error: (r.data && r.data.error) || 'Sai tài khoản hoặc mật khẩu!' });
    }
    const mustChange = Boolean(r.data.mustChangePassword);
    return res.status(200).json({
      ok: true,
      username: r.data.username,
      mustChangePassword: mustChange,
      token: signToken(r.data.username, mustChange)
    });
  } catch (err) {
    return res.status(502).json({ ok: false, error: 'Không kết nối được VPS Agent: ' + err.message });
  }
};
