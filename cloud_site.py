"""云端票价页生成：抓取 → 渲染 → 写出 site/index.html + site/index.csv。

给 GitHub Actions 定时跑，产物提交回仓库；线上 WorkBuddy 页再拉走显示。

基准（涨跌对比）用仓库里 data/site_snapshot.json —— 上一轮生成的快照，
即「线上前一版」，间隔数小时，绝不用几分钟前的同一轮快照自比。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

from ticket_monitor.config import load_config
from ticket_monitor.report import fetch_fx, harvest, load_prev_prices, render
from ticket_monitor.runner import setup_logger

ROOT = Path(__file__).resolve().parent
REPORTS = ROOT / "reports"
SITE = ROOT / "site"
# 文件名必须匹配 load_prev_prices 的 snapshot_ticketbay_7002_*.json 规则，
# 且每轮覆盖自己，下一轮才能把上一轮当基准。
SNAPSHOT = REPORTS / "snapshot_ticketbay_7002_cloud.json"
TITLE = "THE BOYZ 2026 首尔场"


def main() -> int:
    cfg = load_config(ROOT / "config.toml")
    logger = setup_logger(cfg, verbose=True)

    # 基准必须在写入本轮快照之前读
    prev_prices, prev_time = load_prev_prices(REPORTS)

    # --from-json <快照>：从指定快照重出页面，不重新抓、不写回基准。
    # 仅用于补译后重出；基准仍按仓库里现有的快照，不因重出而改变。
    from_json = None
    if "--from-json" in sys.argv:
        i = sys.argv.index("--from-json")
        if i + 1 >= len(sys.argv):
            print("【票价页生成失败】--from-json 缺少快照路径")
            return 2
        from_json = Path(sys.argv[i + 1])
        if not from_json.is_absolute():
            from_json = ROOT / from_json

    if from_json is not None:
        try:
            data = json.loads(from_json.read_text(encoding="utf-8"))
            meta = data["meta"]
            records = {str(r.get("id", i)): r for i, r in enumerate(data["rows"])}
        except Exception as e:  # noqa: BLE001
            print(f"【票价页生成失败】读快照失败: {type(e).__name__}: {e}")
            return 2
    else:
        try:
            records, meta = harvest(cfg, logger)
        except Exception as e:  # noqa: BLE001
            print(f"【票价页生成失败】{type(e).__name__}: {e}")
            return 2
    if not records:
        print("【票价页生成失败】抓取 0 条，保留上一版")
        return 2

    rate, fx_src = fetch_fx(logger)
    out_dir = SITE
    html_path, csv_path = render(
        records, meta, rate, fx_src, out_dir, [],
        title=TITLE, filename="index",
        prev_prices=prev_prices, prev_time=prev_time,
    )

    if from_json is None:
        try:
            REPORTS.mkdir(parents=True, exist_ok=True)
            SNAPSHOT.write_text(
                json.dumps({"meta": meta, "rows": list(records.values())}, ensure_ascii=False),
                encoding="utf-8",
            )
        except OSError as e:
            logger.warning("快照写入失败（不影响本轮页面）: %s", e)

    print(f"OK · {html_path} · {csv_path}")
    print(f"抓取 {meta.get('fetched_at', '')} · {len(records)} 条 · 基准 {prev_time or '无'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
