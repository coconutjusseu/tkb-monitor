# THE BOYZ 2026 首尔场 · 票价页与好价巡逻

这个仓库是给 **THE BOYZ 2026 首尔场（12/24–12/27）** 做二级市场票价整理用的：一边自动更新一张在售票价目表网页，一边盯着 **12/25 一层**、**12/27 任意楼层** 有没有 30 万韩元及以下的低价票，有就推微信提醒。

数据来自公开票务站 [Ticketbay](https://www.ticketbay.co.kr)（商品 ID 7002），不是官方数据，也不涉及任何交易，只是自己看票 + 给同担做工具。

## 能直接看的东西

- **票价目表网页**：https://ticketbay-price-list.app.workbuddy.host/?sharecode=UVHEC2VL36
  按场次分组、单张价从低到高排列，可筛选楼层/区域，对比上一轮显示涨跌，页尾可展开「更新说明」。
- **本仓库 `site/index.html`**：网页的数据源。上面那个链接在打开时会拉取这里的最新版本显示，所以本文件更新后网页不用重新发布。
- **`site/index.csv`**：同一份数据的表格版，可下载。

## 两条自动任务

都在 GitHub Actions 上跑，**不需要本地电脑开机**。

| 工作流 | 做什么 | 节奏 | 产物 |
| --- | --- | --- | --- |
| `site-update.yml`（首尔场票价页定时更新） | 抓取在售票价 → 重新生成网页和 CSV → 提交回仓库 | 约每 2 小时 | `site/index.html`、`site/index.csv` |
| `cheap-alert.yml`（25一层/27任意 好价巡逻） | 只盯 **12/25 一层（1F）** 和 **12/27 任意楼层**、单张价 ≤ 300,000 원的票，命中推微信 | 约每 25–30 分钟 | 微信提醒（Server酱），去重状态写回仓库 |

巡逻的判定条件（在 `cheap_alert.py` 顶部的 `WATCH` / `THRESHOLD`）：

- **12/25**：只看一层看台 `1층 (1F)`，并且区域号必须为 **1–15 区**；即使 Ticketbay 把 26–42 区误标成 1F，也会排除。
- **12/27**：任意楼层（一层 1F / 二层 2F / 内场 Floor 都算）
- 价格死线：两个场次均为单张 ≤ `300,000` 원
- 再次提醒：同链接降价 ≥ 2 万원，或消失 6 小时后重新挂出
- 12/26 已不再监控（2026-12-09 用户调整）

巡逻**只读抓取**，不写票价页快照、不改 `site/`，所以不会影响网页的涨跌对比基准。

## 为什么用「自我接力」而不是 GitHub 定时

这个仓库实测 GitHub 自带的 `schedule` 调度器从不触发（运行记录里全是手动触发）。所以两条任务都改成了自我接力：每轮跑完，用 GitHub 内置令牌触发一个中继工作流（下面两个 `*-relay.yml`），中继等待一段时间后触发回主任务，链条自己维持。定时任务里仍保留 `schedule` 作为备用。

运行记录入口：仓库页面上方 **Actions** 标签。

## 目录说明

```
cloud_site.py              生成票价页（抓取 → 渲染 → site/）
cheap_alert.py             好价巡逻（命中推微信）
config.toml                抓取参数、过滤器、告警渠道配置
ticket_monitor/            抓取/解析/渲染/翻译等核心代码
  report.py                抓取与页面渲染（含更新说明渲染）
  note_exact.py / note_cn.py  韩文备注 → 中文对照词典
  fetcher.py / parser.py    Ticketbay 公开接口抓取与解析
  rules.py / state.py / runner.py / config.py / notifiers.py
site/
  index.html               票价页数据源（线上链接拉的就是它）
  index.csv                可下载的表格版
  last_update_ts           上次更新时间戳（用于更新间隔判断）
reports/snapshot_ticketbay_7002_cloud.json   上一轮数据快照，用作涨跌对比基准
data/
  cheap_alert_state.json   巡逻去重状态（每次运行写回仓库）
  last_run.txt             最近一次巡逻时间
.github/workflows/
  site-update.yml / timer-relay.yml      票价页更新 + 其中继
  cheap-alert.yml / cheap-relay.yml      好价巡逻 + 其中继
更新说明.md                网页页尾「更新说明」折叠块的内容源
云端部署说明.md            最初搭建时的部署步骤（部分频率描述已过时，以本 README 为准）
```

## 手动触发（想立刻跑一次）

仓库页面 → **Actions** → 左侧选 `首尔场票价页定时更新` 或 `THE BOYZ 25一层/27任意 好价巡逻` → 右侧 **Run workflow** → 绿色按钮 **Run workflow**。

票价页更新有 105 分钟间隔判断：距上次更新太近时本轮会跳过，不会重新抓数据。

中继工作流支持 `wait_seconds` 输入参数，默认票价页约 6900 秒（约 2 小时）、巡逻 1500 秒（25 分钟），测试时可传小值。

## 密钥与隐私

- 仓库里**不含任何密钥**。微信推送用的 Server酱 SendKey 存在 GitHub Actions Secret `SERVERCHAN_SENDKEY` 里（仓库 Settings → Secrets and variables → Actions）。
- 中继用的 `GITHUB_TOKEN` 是 GitHub 每次运行自动颁发的内置令牌，不需要手动配置。
- 如果之前把 SendKey 或 PAT 明文贴到过聊天/代码里，建议去 sct.ftqq.com 重置 SendKey、到 GitHub 设置里撤销对应 PAT，并把新值更新到 Secret。

## 改配置

- 巡逻日期/楼层/价格阈值：改 `cheap_alert.py` 顶部 `WATCH`（日期→楼层限制，`None`=该日任意楼层）/ `THRESHOLD`。
- 抓取频率、排除日期、去重规则、通知渠道：改 `config.toml`。
- 网页页尾更新说明：改 `更新说明.md`（只记结构性改动，日常数据/翻译补丁不写进去）。

改完提交到 `main` 分支，下一轮自动生效。
