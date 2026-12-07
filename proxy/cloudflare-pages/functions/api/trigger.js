/**
 * 一键抓取触发代理（Cloudflare Pages Functions，备选）
 *
 * Pages 项目设置：
 *   Build output directory: proxy/cloudflare-pages/public
 *   Functions directory:    proxy/cloudflare-pages/functions
 *   环境变量: GH_TOKEN（Fine-grained PAT，仅 Actions: write）
 * 访问地址：https://<项目>.pages.dev/api/trigger
 */

const REPO = 'zhaoshqyy666/-';
const WORKFLOW = 'update.yml';

const CORS = {
  'Access-Control-Allow-Origin': '*',
  'Access-Control-Allow-Methods': 'POST, OPTIONS',
  'Access-Control-Allow-Headers': 'Content-Type, X-Dash-Key',
  'Content-Type': 'application/json; charset=utf-8',
};

export async function onRequest(context) {
  const { request, env } = context;
  if (request.method === 'OPTIONS') return new Response('', { status: 204, headers: CORS });
  if (request.method !== 'POST') {
    return new Response(JSON.stringify({ ok: false, error: 'method not allowed' }), { status: 405, headers: CORS });
  }
  const origin = request.headers.get('Origin') || '';
  if (origin && !/^https:\/\/[a-z0-9.-]*github\.io$/i.test(origin)) {
    return new Response(JSON.stringify({ ok: false, error: 'origin not allowed' }), { status: 403, headers: CORS });
  }
  const token = env.GH_TOKEN;
  if (!token) {
    return new Response(JSON.stringify({ ok: false, error: 'GH_TOKEN not configured' }), { status: 500, headers: CORS });
  }

  const r = await fetch(`https://api.github.com/repos/${REPO}/actions/workflows/${WORKFLOW}/dispatches`, {
    method: 'POST',
    headers: {
      Authorization: `token ${token}`,
      Accept: 'application/vnd.github+json',
      'Content-Type': 'application/json',
      'User-Agent': 'dash-trigger-proxy',
    },
    body: JSON.stringify({ ref: 'main' }),
  });

  if (r.status !== 204) {
    const text = await r.text().catch(() => '');
    return new Response(JSON.stringify({ ok: false, status: r.status, error: (text || '').slice(0, 200) }),
      { status: r.status === 401 || r.status === 403 ? 502 : 500, headers: CORS });
  }

  let runId = null;
  try {
    await new Promise((s) => setTimeout(s, 1200));
    const lr = await fetch(`https://api.github.com/repos/${REPO}/actions/workflows/${WORKFLOW}/runs?per_page=1`, {
      headers: { Authorization: `token ${token}`, Accept: 'application/vnd.github+json', 'User-Agent': 'dash-trigger-proxy' },
    });
    const j = await lr.json();
    runId = (j.workflow_runs && j.workflow_runs[0] && j.workflow_runs[0].id) || null;
  } catch (e) { /* 忽略 */ }

  return new Response(JSON.stringify({ ok: true, runId }), { status: 200, headers: CORS });
}
