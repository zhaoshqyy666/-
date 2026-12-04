#!/usr/bin/env node
/**
 * 把构建产物 site/index.html 加密成「口令解密的静态页」。
 *
 * 为什么这么做：GitHub Pages（免费账号）只支持公开仓库，页面和仓库内容对任何
 * 知道 URL 的人可见。本看板含全量销售额/渠道/省份，属于内部经营数据，不能公开。
 * 免费且不依赖服务器的唯一做法：仓库存密文，浏览器用口令 AES-GCM 解密后渲染。
 *
 * 算法：PBKDF2-SHA256(口令, salt, 120000) -> 256bit key -> AES-GCM(明文)
 * 与浏览器 WebCrypto 完全同构，解密逻辑见下方 LOADER 里的 decrypt()。
 *
 * 用法：DASH_PASSWORD=xxx node scripts/encrypt_site.mjs [--in site/index.html]
 * 产物：原地覆盖 site/index.html（loader + 内联密文），并写 site/payload.meta。
 */
import { readFileSync, writeFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { webcrypto as crypto } from 'node:crypto';

const ITER = 120000;

function arg(name, dflt) {
  const i = process.argv.indexOf(name);
  return i > 0 && process.argv[i + 1] ? process.argv[i + 1] : dflt;
}

const inPath = arg('--in', 'site/index.html');
const pass = (process.env.DASH_PASSWORD || '').trim();
if (!pass) {
  console.error('[encrypt] 缺少 DASH_PASSWORD，拒绝生成明文页面（安全兜底）');
  process.exit(2);
}

const html = readFileSync(inPath, 'utf8');
if (!html.includes('dashLogic')) {
  console.error('[encrypt] 输入文件不像看板构建产物，终止');
  process.exit(2);
}

const enc = new TextEncoder();
const salt = crypto.getRandomValues(new Uint8Array(16));
const iv = crypto.getRandomValues(new Uint8Array(12));

const km = await crypto.subtle.importKey('raw', enc.encode(pass), { name: 'PBKDF2' }, false, ['deriveKey']);
const key = await crypto.subtle.deriveKey(
  { name: 'PBKDF2', salt, iterations: ITER, hash: 'SHA-256' },
  km,
  { name: 'AES-GCM', length: 256 },
  false,
  ['encrypt'],
);
const ct = await crypto.subtle.encrypt({ name: 'AES-GCM', iv }, key, enc.encode(html));
const b64 = Buffer.from(new Uint8Array(ct)).toString('base64');

const hex = (u8) => Buffer.from(u8).toString('hex');

const LOADER = `<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex,nofollow">
<meta name="wb-build" content="__BUILD__">
<title>社区团购销售数据看板</title>
<style>
  :root{--ink:#1d1f23;--ink2:#5b6068;--line:#e3e4e6;--paper:#f6f6f4;--card:#fff;--brand:#14532d;--danger:#b42318}
  *{box-sizing:border-box}
  html,body{margin:0;height:100%}
  body{background:var(--paper);color:var(--ink);font:15px/1.6 -apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif;
       display:flex;align-items:center;justify-content:center;padding:24px}
  .gate{width:100%;max-width:380px;background:var(--card);border:1px solid var(--line);border-radius:14px;padding:26px 24px 22px}
  .gate h1{margin:0 0 4px;font-size:17px;letter-spacing:.2px}
  .gate .sub{margin:0 0 20px;font-size:12.5px;color:var(--ink2)}
  label{display:block;font-size:12.5px;color:var(--ink2);margin-bottom:6px}
  input[type=password]{width:100%;height:40px;padding:0 12px;font-size:15px;border:1px solid var(--line);border-radius:8px;background:#fff;color:var(--ink)}
  input[type=password]:focus{outline:2px solid #14532d33;border-color:var(--brand)}
  button{width:100%;height:40px;margin-top:14px;border:0;border-radius:8px;background:var(--brand);color:#fff;font-size:14.5px;font-weight:600;cursor:pointer}
  button:disabled{opacity:.55;cursor:progress}
  .row{display:flex;align-items:center;gap:7px;margin-top:12px;font-size:12.5px;color:var(--ink2)}
  .err{margin-top:12px;font-size:12.5px;color:var(--danger);min-height:18px}
  .foot{margin-top:18px;font-size:11.5px;color:#8a8f96;border-top:1px solid var(--line);padding-top:12px}
</style>
</head>
<body data-salt="__SALT__" data-iv="__IV__" data-iter="__ITER__">
<main class="gate">
  <h1>社区团购销售数据看板</h1>
  <p class="sub">内部经营数据 · 需要口令才能打开</p>
  <form id="f" autocomplete="off">
    <label for="pw">访问口令</label>
    <input id="pw" type="password" autocomplete="current-password" required>
    <button id="go" type="submit">打开看板</button>
    <div class="row"><input id="keep" type="checkbox" checked><label for="keep" style="margin:0">在这台设备上记住</label></div>
    <div class="err" id="err" role="alert"></div>
  </form>
  <div class="foot">数据每日 10:00 自动更新。忘记口令请联系管理员重置。</div>
</main>
<script id="dash-payload" type="text/plain">__CIPHER__</script>
<script>
(function(){
  var LS='dash_pw_v1', body=document.body, errEl=document.getElementById('err'), btn=document.getElementById('go');
  var salt=hex(body.dataset.salt), iv=hex(body.dataset.iv), iter=+body.dataset.iter;
  function hex(s){var n=s.length/2,u=new Uint8Array(n);for(var i=0;i<n;i++)u[i]=parseInt(s.substr(i*2,2),16);return u;}
  function b64(s){var bin=atob(s),u=new Uint8Array(bin.length);for(var i=0;i<bin.length;i++)u[i]=bin.charCodeAt(i);return u;}
  function fail(msg){errEl.textContent=msg;btn.disabled=false;}
  if(!window.crypto||!crypto.subtle){fail('当前环境不支持解密，请用 https 打开（或升级浏览器）。');return;}
  async function open(pw){
    var km=await crypto.subtle.importKey('raw',new TextEncoder().encode(pw),{name:'PBKDF2'},false,['deriveKey']);
    var key=await crypto.subtle.deriveKey({name:'PBKDF2',salt:salt,iterations:iter,hash:'SHA-256'},km,{name:'AES-GCM',length:256},false,['decrypt']);
    var raw=b64(document.getElementById('dash-payload').textContent.replace(/\\s+/g,''));
    var plain=await crypto.subtle.decrypt({name:'AES-GCM',iv:iv},key,raw);
    var html=new TextDecoder('utf-8').decode(plain);
    document.open();document.write(html);document.close();
  }
  async function tryOpen(pw,remember){
    btn.disabled=true;errEl.textContent='';
    try{ await open(pw); if(remember) localStorage.setItem(LS,pw); }
    catch(e){ localStorage.removeItem(LS); fail('口令不正确，请重新输入。'); }
  }
  document.getElementById('f').addEventListener('submit',function(e){
    e.preventDefault();
    var pw=document.getElementById('pw').value.trim();
    if(!pw){fail('请输入口令');return;}
    tryOpen(pw, document.getElementById('keep').checked);
  });
  var cached=localStorage.getItem(LS);
  if(cached){ document.getElementById('pw').value=cached; tryOpen(cached,true); }
  else { document.getElementById('pw').focus(); }
})();
</script>
</body>
</html>
`;

const dir = dirname(inPath);
const build = (readFileSync(join(dir, 'version.txt'), 'utf8') || '').trim();
const out = LOADER
  .replace('__BUILD__', build)
  .replace('__SALT__', hex(salt))
  .replace('__IV__', hex(iv))
  .replace('__ITER__', String(ITER))
  .replace('__CIPHER__', b64);

writeFileSync(inPath, out, 'utf8');
writeFileSync(join(dir, 'payload.meta'), JSON.stringify({ build, iter: ITER, bytes: ct.byteLength, at: new Date().toISOString() }), 'utf8');
console.log(`[encrypt] 明文 ${(html.length / 1024).toFixed(0)}KB -> 密文 ${(ct.byteLength / 1024).toFixed(0)}KB, 页面 ${(out.length / 1024).toFixed(0)}KB, build=${build}`);
