const { requireActiveSession } = require('./_lib/auth');
const { agentFetch } = require('./_lib/agent');

module.exports = async function handler(req, res) {
  if (!requireActiveSession(req, res)) return;
  try {
    if (req.method === 'GET') {
      const r = await agentFetch('/api/telegram');
      return res.status(r.status).json(r.data);
    }
    if (req.method === 'PUT' || req.method === 'POST') {
      const b = req.body || {};
      const action = String(b.action || '').trim().toLowerCase();
      if (action === 'test') {
        const r = await agentFetch('/api/telegram/test', { method: 'POST', body: { chatId: b.chatId || '' } });
        return res.status(r.status).json(r.data);
      }
      if (action === 'sync-commands') {
        const r = await agentFetch('/api/telegram/sync-commands', { method: 'POST', body: {} });
        return res.status(r.status).json(r.data);
      }
      if (action === 'pair-code') {
        const r = await agentFetch('/api/telegram/pair-code', { method: 'POST', body: {} });
        return res.status(r.status).json(r.data);
      }
      const r = await agentFetch('/api/telegram', { method: 'POST', body: b });
      return res.status(r.status).json(r.data);
    }
    return res.status(405).json({ ok: false, error: 'Method not allowed' });
  } catch (err) {
    return res.status(502).json({ ok: false, error: 'Không kết nối được VPS Agent: ' + err.message });
  }
};
