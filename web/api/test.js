const { requireActiveSession } = require('./_lib/auth');
const { agentFetch } = require('./_lib/agent');

module.exports = async function handler(req, res) {
  if (!requireActiveSession(req, res)) return;
  if (req.method !== 'POST') return res.status(405).json({ ok: false, error: 'Method not allowed' });
  try {
    const r = await agentFetch('/api/proxies/test', { method: 'POST', body: req.body || {} });
    return res.status(r.status).json(r.data);
  } catch (err) {
    return res.status(502).json({ ok: false, error: err.message });
  }
};
