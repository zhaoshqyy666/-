# 一键抓取触发代理

看板是纯静态页面，直接调 GitHub `workflow_dispatch` 必须带 PAT；而 PAT 内联进公开页会被
GitHub 密钥扫描在十几分钟内吊销。所以把令牌放进一个免费的服务端函数，页面只发空 POST。

## 方案 A：Netlify（推荐，国内实测可达）

1. 打开 https://app.netlify.com → 用 GitHub 登录 → **Add new site → Import an existing project** → 选本仓库。
2. 构建配置会被仓库根目录的 `netlify.toml` 自动识别（只部署函数，不构建看板本体），直接 Deploy。
3. 站点设置 → **Environment variables** 添加：
   - `GH_TOKEN`：新建 **Fine-grained PAT**，只勾选本仓库，权限只给 **Actions: Read and write**（不要 Contents 写权限）。
   - 可选 `DASH_KEY`：随意一串字符，页面侧当前不发送该头，留空即可。
4. 部署完成后，函数地址是：
   `https://<你的站点>.netlify.app/.netlify/functions/trigger`
5. 打开 GitHub 仓库 → Settings → Secrets and variables → Actions → **Variables** → 新建
   `DASH_PROXY_URL`，值填上面的函数地址。
6. 手动跑一次 `update.yml`（或等下一轮自动），页面构建时会把该地址注入按钮。

## 方案 B：Cloudflare Pages（备选，pages.dev 实测可达）

1. https://dash.cloudflare.com → Workers & Pages → Create → Pages → Connect to Git → 选本仓库。
2. 构建输出目录填 `proxy/cloudflare-pages/public`，Functions 目录填 `proxy/cloudflare-pages/functions`。
3. Settings → Environment variables 添加 `GH_TOKEN`（同上 Fine-grained PAT）。
4. 地址为 `https://<项目>.pages.dev/api/trigger`，其余同方案 A 第 5–6 步。

## 安全边界

- 令牌只有 **Actions: write**，泄露最坏是被刷触发；public 仓库 Actions 分钟免费。
- 函数只接受 POST，并校验 `Origin` 为 `*.github.io`；可再加 `DASH_KEY` 提高扫描门槛。
- 不要把 PAT 写进仓库、不要内联进 HTML——这是本方案存在的原因。

## 未配置时页面行为

`DASH_PROXY_URL` 为空时，按钮不弹 GitHub，改为显示「数据截至哪天 / 数据版本 / 下一轮自动抓取时间」，
不会误导用户以为已经触发。
