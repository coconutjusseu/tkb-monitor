# Ticketbay 公演监控

把下面两行发给能联网、运行 Python 和创建定时任务的 Agent，把公演名换成你想看的，也可以直接贴 Ticketbay 公演列表链接。

> https://github.com/coconutjusseu/tkb-monitor  
> 按 AGENTS.md 帮我定时监控 THE BOYZ 2026 首尔场

默认每天按你的时区在 9、12、15、18、21 点发各场最低价、在售数量和商品链接，标出新挂和降价。最后一个目标场次开场后停止。可以追加「只看 12 月 25 日，单张 30 万韩元以内，每晚八点发」或「只在有新票或降价时提醒」。

公演名由 Agent 搜索核对，重名时可能需要补充城市或链接。仅适用 Ticketbay 韩国站公开公演列表。Agent 负责定时和通知，脚本每次检查一轮。需要持久存储才能跨轮比较。请确认 Agent 已返回任务和下次运行时间。

### 本地试跑

Python 3.11 及以上，在仓库根目录运行以下命令。去掉 `--preview` 会在用户目录保存对比记录。更多参数见 [Agent 使用说明](AGENTS.md)。

```bash
python agent_watch.py 'https://www.ticketbay.co.kr/product/7002/list/0' --preview
```

使用上面的方式无需修改任何仓库配置。以下内容仅介绍作者正在运行的独立网页和微信提醒。

---

# THE BOYZ 2026 首尔场｜票价整理与低价提醒

这个项目主要做两件事：

1. **整理 Ticketbay 在售票价**：自动更新票价网页，方便按日期、楼层、区域和价格查看。
2. **监控目标低价票**：发现符合条件的新挂商品或降价商品时，通过微信发送提醒。

数据来自 Ticketbay 公开在售页面，仅供查询和个人整理。项目与 Ticketbay、主办方及官方票务无关，不提供代购或自动下单。

---

## 直接查看票价

**[打开 THE BOYZ 首尔场票价表](https://ticketbay-price-list.app.workbuddy.host/?sharecode=UVHEC2VL36)**

票价表覆盖 12/24–12/27 场次，主要功能：

- 按演出日期查看在售商品，价格由低到高排列。
- 按楼层、区域筛选，查看座位排数、票数和交付方式。
- 对比同一条 Ticketbay 商品链接上一轮的价格变化。
- 查看卖家备注及中文对照，必要时展开韩文原文核对。
- 下载 CSV 表格。

价格变化按 **Ticketbay 商品 ID** 对比，不按“同一区、同一排”配对。相同位置可能是不同卖家发布的不同商品，因此新链接会显示为新挂出。

---

## 自动任务

两项任务都由 GitHub Actions 在云端运行，不需要自己的电脑保持开机。

| 任务 | 做什么 | 运行间隔 |
| --- | --- | --- |
| 首尔场票价页更新 | 重新抓取在售商品，生成网页和 CSV | 约 2 小时 |
| 好价巡逻 | 检查目标场次的低价票，命中后推送微信 | 约 25–30 分钟 |

### 票价页更新

每轮抓取 Ticketbay 当前公开在售商品，并更新：

- `site/index.html`：票价网页读取的数据。
- `site/index.csv`：可下载的表格。
- `reports/snapshot_ticketbay_7002_cloud.json`：本轮数据快照，用于下一轮比较价格变化。

网页通过上方的 WorkBuddy 链接读取仓库中的最新页面数据。更新任务设有 **105 分钟间隔保护**：距离上次成功更新太近时会跳过，避免短时间重复更新。

### 好价提醒条件

目前的监控范围：

| 场次 | 监控范围 |
| --- | --- |
| **12/25** | 一层看台（1F），且区域号必须为 **1–15 区** |
| **12/27** | 任意楼层（1F、2F、Floor 内场均可） |

- 单张价格：**≤ ₩300,000**
- 只提醒仍在售的商品。
- 12/26 当前不在监控范围内。

12/25 会同时核对 Ticketbay 的楼层标记和区域号。即使商品被标成 1F，若区域号不在 1–15 区或无法确认，也会排除，避免把二层区域误报成一层。

**以下情况会触发提醒：**

- 首次发现符合条件的在售商品。
- 同一商品链接降价至少 ₩20,000。
- 商品消失至少 6 小时后重新出现。

同一商品价格不变时不会每轮重复提醒。去重记录保存在 `data/cheap_alert_state.json`。

---

## 如何查看运行状态或手动启动

打开仓库的 **[Actions 页面](https://github.com/coconutjusseu/tkb-monitor/actions)**，可以查看每轮运行记录和报错日志。

需要手动运行时：

1. 进入仓库的 Actions 页面。
2. 在左侧选择对应任务：**首尔场票价页定时更新** 或 **THE BOYZ 25一层/27任意 好价巡逻**。
3. 点击右侧 **Run workflow**，再点击绿色的 **Run workflow** 按钮。

两项任务各自运行、各自接力。手动启动一次后，工作流会在每轮结束时安排下一轮。

目前主要依靠工作流之间的接力维持运行：票价页更新约每 2 小时一轮，好价巡逻约每 25 分钟一轮。GitHub 云端任务可能排队，实际间隔会有波动，并非精确到秒。

---

## 微信提醒配置

好价巡逻通过 **Server酱** 推送到微信。

首次配置或更换 SendKey 时：

1. 在 [Server酱](https://sct.ftqq.com/) 获取 SendKey。
2. 打开 GitHub 仓库的 **Settings → Secrets and variables → Actions**。
3. 新建 Repository secret：
   - Name：`SERVERCHAN_SENDKEY`
   - Secret：填入 Server酱的 SendKey。

密钥只应保存在 GitHub Secrets 中，不要写进代码、README 或公开聊天记录。没有配置 `SERVERCHAN_SENDKEY` 时，巡逻任务仍会运行，但不会收到微信提醒。

---

## 常用文件

| 文件 | 用途 |
| --- | --- |
| `cloud_site.py` | 生成票价网页和 CSV |
| `cheap_alert.py` | 低价筛选、去重和微信提醒 |
| `config.toml` | Ticketbay 抓取参数及票价页配置 |
| `ticket_monitor/` | 抓取、解析、页面渲染和备注翻译等核心模块 |
| `site/index.html`、`site/index.csv` | 票价页数据 |
| `reports/` | 票价页历史快照 |
| `data/cheap_alert_state.json` | 低价提醒去重状态 |
| `.github/workflows/` | GitHub Actions 自动任务与接力任务 |
| `更新说明.md` | 票价网页页尾显示的更新记录 |

### 修改监控条件

监控日期、楼层范围和价格上限定义在 `show.toml` 的 `[alert.watch]` 与 `alert.threshold`，商品编号与标题在 `[show]`。提醒去重规则在 `cheap_alert.py` 中维护。

修改后提交到 `main` 分支，后续运行会使用新配置。

---

## 使用说明

- 票价和库存来自 Ticketbay 公开页面，可能随时变化；网页数据和微信提醒均不代表商品仍可购买。
- 收到提醒后，请打开商品详情核对场次、楼层、排数、票数、交付方式和卖家备注，再自行判断是否购买。
- 本项目只整理公开挂牌信息，不验证卖家资质、不担保交易，也不会替用户下单。

---

## 仅在自己的独立副本中更换网页公演

这套代码已做成**通用模板**：所有场次相关信息集中在 `show.toml`，换场次不用改代码。

1. 打开 `show.toml`，改这几处：
   - `show.product_id`：Ticketbay 商品页 `/product/<id>/list/0` 里的数字。
   - `show.title`：票价页标题、通知标题。
   - `[alert.watch]`：`日期 = 楼层限制`（值写 `""` 表示任意楼层，写 `"1층 (1F)"` 只盯一层；留空整个表则关闭好价巡逻）。
   - `alert.threshold`：好价阈值（원）。
   - `[publish]` / `[github]`：发布应用名、域名前缀，以及云端加载器指向的仓库地址。
2. 不需要好价巡逻时，把 `[alert.watch]` 留空，并在 Actions 里禁用 `好价巡逻` 与 `巡逻中继` 两个工作流。
3. 提交到 `main` 后，票价页更新链（`票价页定时更新` + `定时中继`）会自动按新配置抓取并出页。
4. 若启用云端定时更新且换了商品编号，需在 GitHub 网页把 `.github/workflows/site-update.yml` 中 `git add` 的 `reports/snapshot_ticketbay_*_cloud.json` 确认与该编号匹配（用通配符 `* cloud.json` 可免改）。

`config.toml` 是抓取频率、筛选、去重、通知渠道等通用运行参数，换场次一般不用动。
本地生成票价页：`python -m ticket_monitor report --both --title "你的演出名"`；离线自检：`python -m ticket_monitor self-test`。
