const { requireActiveSession } = require('./_lib/auth');
const { agentFetch } = require('./_lib/agent');

module.exports = async function handler(req, res) {
  if (!requireActiveSession(req, res)) return;
  try {
    if (req.method === 'GET') {
      const r = await agentFetch('/api/proxies');
      return res.status(r.status).json(r.data);
    }
    if (req.method === 'POST') {
      const r = await agentFetch('/api/proxies', { method: 'POST', body: req.body || {} });
      return res.status(r.status).json(r.data);
    }
    if (req.method === 'PUT') {
      const { username, ...rest } = req.body || {};
      if (!username) return res.status(400).json({ ok: false, error: 'Thiếu username' });
      const r = await agentFetch(`/api/proxies/${encodeURIComponent(username)}`, { method: 'PUT', body: rest });
      return res.status(r.status).json(r.data);
    }
    if (req.method === 'PATCH') {
      const r = await agentFetch('/api/proxies/reset-usage', { method: 'POST', body: req.body || {} });
      return res.status(r.status).json(r.data);
    }
    if (req.method === 'DELETE') {
      const b = req.body || {};
      if (b.mode === 'all' || Array.isArray(b.usernames)) {
        const r = await agentFetch('/api/proxies/bulk-delete', { method: 'POST', body: b });
        return res.status(r.status).json(r.data);
      }
      const username = req.query.username || b.username;
      if (!username) return res.status(400).json({ ok: false, error: 'Thiếu username' });
      const r = await agentFetch(`/api/proxies/${encodeURIComponent(username)}`, { method: 'DELETE' });
      return res.status(r.status).json(r.data);
    }
    return res.status(405).json({ ok: false, error: 'Method not allowed' });
  } catch (err) {
    return res.status(502).json({ ok: false, error: 'Không kết nối được VPS Agent: ' + err.message });
  }
};
