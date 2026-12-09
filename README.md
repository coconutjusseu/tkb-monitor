# Ticketbay 票价监控

自己的追票小工具，整理 THE BOYZ 2026 首尔场票价，并盯 12/25、12/26 的一层低价票。

## 票价网页

[打开票价表](https://ticketbay-price-list.app.workbuddy.host/?sharecode=UVHEC2VL36)

覆盖 12/24–12/27，可按日期、楼层、区域和价格筛选，也能看价格变化、卖家备注和 CSV。

## 自动任务

在 [GitHub Actions](https://github.com/coconutjusseu/tkb-monitor/actions) 查看运行记录，出问题时看对应任务日志。

| Workflow | 做什么 | 大致间隔 |
| --- | --- | --- |
| 首尔场票价页更新 | 更新网页和 CSV | 约 2 小时 |
| 25/26 一层好价巡逻 | 检查低价票并发微信提醒 | 约 25–30 分钟 |

两项任务需要各自启动一次，之后靠 workflow 接力继续跑。GitHub 运行可能排队，间隔不保证精确。需要手动启动时，在 Actions 里选对应 workflow，点 **Run workflow**。

### 目前的低价提醒条件

- 日期：12/25、12/26
- 楼层：1F，区域 1–15
- 单张价格：≤ ₩300,000
- 只看仍在售的商品

首次发现符合条件的票、同一商品降价至少 ₩20,000，或消失至少 6 小时后重新出现时提醒。区域或楼层无法确认的商品会跳过，避免把二层误报成一层。

微信提醒依赖 GitHub Secrets 里的 `SERVERCHAN_SENDKEY`。更换时到 **Settings → Secrets and variables → Actions** 修改；没有配置的话任务会跑，但不会推送微信。

## 常改的文件

| 文件 | 用途 |
| --- | --- |
| `cheap_alert.py` | 监控日期、价格门槛和提醒规则 |
| `cloud_site.py` | 生成票价网页和 CSV |
| `config.toml` | 抓取参数 |
| `ticket_monitor/` | 抓取和解析逻辑 |
| `site/index.html`、`site/index.csv` | 票价页数据 |
| `reports/` | 历史票价快照 |
| `data/cheap_alert_state.json` | 提醒去重记录 |
| `.github/workflows/` | 自动任务和接力 |

改完相关代码后提交到 `main`。低价提醒相关文件的更新会触发一轮巡逻。

> 票价和库存以 Ticketbay 商品页面为准，提醒只是帮我发现目标票，不代表票还在或一定值得买。
