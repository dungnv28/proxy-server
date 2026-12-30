async function agentFetch(path, options = {}) {
  const baseUrl = (process.env.PROXY_AGENT_URL || '').replace(/\/$/, '');
  const apiKey = process.env.PROXY_API_KEY || '';
  if (!baseUrl || !apiKey) {
    return { status: 503, data: { ok: false, error: 'Chưa cấu hình PROXY_AGENT_URL / PROXY_API_KEY trên Vercel.' } };
  }
  const resp = await fetch(`${baseUrl}${path}`, {
    method: options.method || 'GET',
    headers: {
      'Content-Type': 'application/json',
      'X-API-Key': apiKey
    },
    body: options.body !== undefined ? JSON.stringify(options.body) : undefined,
    signal: AbortSignal.timeout(15000)
  });
  const text = await resp.text();
  let data;
  try {
    data = JSON.parse(text);
  } catch {
    data = { ok: false, error: text || `Agent HTTP ${resp.status}` };
  }
  return { status: resp.status, data };
}

module.exports = { agentFetch };
