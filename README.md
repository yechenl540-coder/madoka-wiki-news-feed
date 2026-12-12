# Madoka Wiki News Feed

为离线版《魔法少女小圆中文 Wiki》提供极简云端「近期消息（News）」热更新源（JSONP `news_latest.js`，零外网框架依赖，兼容 `file://` 与手机浏览器）。

## 上线 3 步指引

1. 在 GitHub 新建公开仓库：`https://github.com/yechenl540-coder/madoka-wiki-news-feed`（默认分支 `main`）。
2. 进入仓库 **Settings → Secrets and variables → Actions → New repository secret**，新增：
   - Name: `GEMINI_API_KEY`
   - Secret: 你的 Gemini API Key
3. 在本目录执行推送：
   ```powershell
   cd D:\madoka-wiki-zh\news-feed-repo
   git init -b main
   git add .
   git commit -m "init: madoka wiki news feed"
   git remote add origin https://github.com/yechenl540-coder/madoka-wiki-news-feed.git
   git push -u origin main
   ```

推送完成后，离线版首页会自动通过 jsDelivr CDN 静默拉取最新版本：
`https://cdn.jsdelivr.net/gh/yechenl540-coder/madoka-wiki-news-feed@main/news_latest.js`

- 每天北京时间 10:00 自动检查原站 `News` 更新并翻译合并；也可在 GitHub Actions 页面点击 **Run workflow** 手动触发。
- 断网时离线网页自动回退显示打包内置的「近期消息」，零报错提示。
