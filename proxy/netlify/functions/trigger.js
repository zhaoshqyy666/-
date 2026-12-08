/**
 * 一键抓取触发代理（Netlify Function）
 *
 * 为什么需要它：GitHub Pages 是纯静态托管，页面要触发 workflow_dispatch 必须持有 PAT；
 * 而把 PAT 内联进公开页会被 GitHub 密钥扫描在十几分钟内自动吊销（2026-12-05 实测）。
 * 因此把令牌放到服务端环境变量，页面只向本代理发一个空 POST。
 *
 * 环境变量（Netlify 站点设置 → Environment variables）：
 *   GH_TOKEN  必填，Fine-grained PAT，仅授权本仓库 Actions: write（不要用 classic PAT）
 *   GH_REPO   可选，默认 zhaoshqyy666/-
 *   DASH_KEY  可选，简单挡扫描器；设置后页面需在 X-Dash-Key 头带上同值
 *
 * 安全边界：令牌权限只有 Actions:write，泄露最坏是被刷触发（public 仓库 Actions 分钟免费）。
 * 代理自身只允许 POST，且校验 Origin 为 github.io，降低被任意站点借用的风险。
 */

const REPO = process.env.GH_REPO || 'zhaoshqyy666/-';
const TOKEN = process.env.GH_TOKEN || '';
const DASH_KEY = process.env.DASH_KEY || '';
const WORKFLOW = 'update.yml';

const CORS = {
  'Access-Control-Allow-Origin': '*',
  'Access-Control-Allow-Methods': 'POST, OPTIONS',
  'Access-Control-Allow-Headers': 'Content-Type, X-Dash-Key',
  'Access-Control-Max-Age': '86400',
  'Content-Type': 'application/json; charset=utf-8',
};

const reply = (code, body) => ({ statusCode: code, headers: CORS, body: JSON.stringify(body) });

exports.handler = async (event) => {
  if (event.httpMethod === 'OPTIONS') return { statusCode: 204, headers: CORS, body: '' };
  if (event.httpMethod !== 'POST') return reply(405, { ok: false, error: 'method not allowed' });

  // 只接受来自 GitHub Pages 的调用；直接访问/脚本扫描会被挡掉
  const origin = event.headers.origin || event.headers.Origin || '';
  if (origin && !/^https:\/\/[a-z0-9.-]*github\.io$/i.test(origin)) {
    return reply(403, { ok: false, error: 'origin not allowed' });
  }
  if (DASH_KEY) {
    const k = event.headers['x-dash-key'] || event.headers['X-Dash-Key'] || '';
    if (k !== DASH_KEY) return reply(403, { ok: false, error: 'bad key' });
  }
  if (!TOKEN) return reply(500, { ok: false, error: 'GH_TOKEN not configured' });

  const auth = {
    Authorization: `token ${TOKEN}`,
    Accept: 'application/vnd.github+json',
    'User-Agent': 'dash-trigger-proxy',
  };

  // ---- 状态查询：前端每 2–3 秒轮询一次 ----
  // 为什么要走代理：页面直连 api.github.com 是「匿名调用」，额度只有 60 次/小时，
  // 一次抓取的进度轮询就能把额度打光（表现为进度条卡住、甚至整页 API 全挂）。
  // 代理带令牌是 5000 次/小时，且顺带受 Origin 白名单保护。
  let payload = {};
  try { payload = JSON.parse(event.body || '{}'); } catch (e) { payload = {}; }
  if (payload.action === 'status') {
    const rid = payload.runId ? Number(payload.runId) : null;
    let run = null;
    if (rid) {
      const rr = await fetch(`https://api.github.com/repos/${REPO}/actions/runs/${rid}`, { headers: auth });
      if (rr.ok) run = await rr.json();
    } else {
      const lr = await fetch(`https://api.github.com/repos/${REPO}/actions/workflows/${WORKFLOW}/runs?per_page=1`, { headers: auth });
      if (lr.ok) {
        const j = await lr.json();
        run = (j.workflow_runs && j.workflow_runs[0]) || null;
      }
    }
    if (!run) return reply(200, { ok: true, run: null });
    let steps = [];
    try {
      const jr = await fetch(`https://api.github.com/repos/${REPO}/actions/runs/${run.id}/jobs`, { headers: auth });
      if (jr.ok) {
        const jd = await jr.json();
        for (const job of jd.jobs || []) {
          // 只回业务步骤：GitHub 的 Post 收尾步骤编号是 31+，混进来会把总数撑到 18，
          // 页面就出现「第 8/18 步」而 GitHub 上明明是第 9/15 步。重排成 1..N。
          const raw = (job.steps || []).filter(
            (s) => !/^Post /.test(s.name) && s.name !== 'Complete job');
          raw.forEach((s, i) => {
            steps.push({ n: i + 1, name: s.name, status: s.status, conclusion: s.conclusion });
          });
        }
      }
    } catch (e) { /* 进度拿不到不影响主流程 */ }
    return reply(200, {
      ok: true,
      run: {
        id: run.id, status: run.status, conclusion: run.conclusion,
        createdAt: run.created_at, updatedAt: run.updated_at,
        event: run.event, htmlUrl: run.html_url,
      },
      steps,
    });
  }

  const api = `https://api.github.com/repos/${REPO}/actions/workflows/${WORKFLOW}/dispatches`;
  const r = await fetch(api, {
    method: 'POST',
    headers: { ...auth, 'Content-Type': 'application/json' },
    body: JSON.stringify({ ref: 'main' }),
  });

  if (r.status !== 204) {
    const text = await r.text().catch(() => '');
    return reply(r.status === 401 || r.status === 403 ? 502 : 500, {
      ok: false, status: r.status, error: (text || 'dispatch failed').slice(0, 200),
    });
  }

  // 顺手把刚创建的 runId 带回去，前端可精确轮询这一次。
  // 注意：dispatch 后 GitHub 的 runs 列表有 1–5 秒索引延迟，只取 "最新一条" 会拿到
  // 上一轮（2026-12-07 实测：新 run 已在跑，返回的却是 1 小时前的 runId）。
  // 因此要求 created_at 不早于本次请求时刻，最多轮询 4 次；仍拿不到就返回 null，
  // 前端会退化成「不指定 runId 的轮询」，不影响功能。
  const startedAt = Date.now();
  let runId = null;
  let runs = [];
  try {
    for (let i = 0; i < 4 && !runId; i++) {
      await new Promise((s) => setTimeout(s, 1200));
      const lr = await fetch(
        `https://api.github.com/repos/${REPO}/actions/workflows/${WORKFLOW}/runs?per_page=5`,
        { headers: { Authorization: `token ${TOKEN}`, Accept: 'application/vnd.github+json', 'User-Agent': 'dash-trigger-proxy' } }
      );
      if (!lr.ok) break;
      const j = await lr.json();
      runs = j.workflow_runs || [];
      const hit = runs.find((r) => r.event === 'workflow_dispatch'
        && new Date(r.created_at).getTime() >= startedAt - 20000);
      if (hit) runId = hit.id;
    }
  } catch (e) { /* 忽略：runId 只是锦上添花 */ }

  // 顺手把「上一次成功的数据截至日」带回去，页面可以立刻显示，不用先查文件
  let lastRun = null;
  try {
    const done = runs.find((r) => r.event === 'workflow_dispatch' && r.id !== runId && r.conclusion);
    if (done) lastRun = { id: done.id, at: done.updated_at, ok: done.conclusion === 'success' };
  } catch (e) { /* 忽略 */ }

  return reply(200, { ok: true, runId, dispatchedAt: new Date(startedAt).toISOString(), lastRun });
};
