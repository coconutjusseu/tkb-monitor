"""云端票价页生成：抓取 → 渲染 → 写出 site/index.html + site/index.csv。

给 GitHub Actions 定时跑，产物提交回仓库；线上 WorkBuddy 页再拉走显示。

基准（涨跌对比）用仓库里 data/site_snapshot.json —— 上一轮生成的快照，
即「线上前一版」，间隔数小时，绝不用几分钟前的同一轮快照自比。
"""
from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta
from pathlib import Path

from ticket_monitor.config import load_config
from ticket_monitor.show import load_show
from ticket_monitor.report import fetch_fx, harvest, load_prev_prices, render
from ticket_monitor.runner import setup_logger

ROOT = Path(__file__).resolve().parent
REPORTS = ROOT / "reports"
SITE = ROOT / "site"
# 文件名必须匹配 load_prev_prices 的 snapshot_ticketbay_*.json 规则，
# 且每轮覆盖自己，下一轮才能把上一轮当基准。
SHOW = load_show()
SNAPSHOT = REPORTS / f"{SHOW.snapshot_prefix}_cloud.json"
# 按日最低档案在内存里维护，最终写进快照 meta.daily_low 随 workflow 一起提交，
# 因此不需要额外文件、也不需要改 workflow 的 git add 列表。
# 种子文件只用于历史回填（12-08 起），仓库里存在则并入，不存在则忽略。
SEED_DAILY = REPORTS / "daily_low.json"
TITLE = SHOW.title


def _load_daily_archive() -> dict:
    """合并档案来源：上一轮快照 meta 内嵌档案 + 历史种子文件（取更小值）。"""
    arch: dict[str, int] = {}
    try:
        snap = json.loads(SNAPSHOT.read_text(encoding="utf-8"))
        raw = (snap.get("meta") or {}).get("daily_low") or {}
        for k, v in raw.items():
            arch[str(k)] = int(v)
    except (OSError, ValueError, TypeError, AttributeError):
        pass
    try:
        seed = json.loads(SEED_DAILY.read_text(encoding="utf-8"))
        for k, v in seed.items():
            k = str(k)
            arch[k] = min(int(v), arch[k]) if k in arch else int(v)
    except (OSError, ValueError, TypeError, AttributeError):
        pass
    return arch


def _update_daily_low(daily: dict, records: dict, fetched_at: str) -> dict:
    """把本轮全场最低并入按日档案（取当日更小值），返回更新后的档案。"""
    prices = [int(r["price"]) for r in records.values() if r.get("price")]
    if not prices or not fetched_at:
        return daily
    day = fetched_at[:10]
    cur = min(prices)
    daily[day] = min(int(daily[day]), cur) if day in daily else cur
    # 只保留最近 14 天，避免快照里塞太多历史
    for old in sorted(daily)[:-14]:
        daily.pop(old, None)
    return daily


def _prev_day_low(daily: dict, fetched_at: str) -> tuple[int | None, str]:
    """取 fetched_at 前一天的全天最低，返回 (最低价, 标签如 '12-09')。"""
    try:
        day = datetime.strptime(fetched_at[:10], "%Y-%m-%d").date()
    except (ValueError, TypeError):
        return None, ""
    prev = day - timedelta(days=1)
    key = prev.isoformat()
    if key in daily:
        return int(daily[key]), f"{key[5:]}"
    return None, ""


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

    # 前日最低：读档案 → 并入本轮最低 → 取「昨天」的值
    fetched_at = meta.get("fetched_at", "")
    daily = _load_daily_archive()
    if from_json is None:
        daily = _update_daily_low(daily, records, fetched_at)
        # 档案随快照提交，下一轮才能读到（workflow 已提交快照文件，无需改 workflow）
        meta["daily_low"] = daily
    prev_day_low, prev_day_label = _prev_day_low(daily, fetched_at)

    rate, fx_src = fetch_fx(logger)
    out_dir = SITE
    html_path, csv_path = render(
        records, meta, rate, fx_src, out_dir, [],
        title=TITLE, filename="index",
        prev_prices=prev_prices, prev_time=prev_time,
        prev_day_low=prev_day_low, prev_day_label=prev_day_label,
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
