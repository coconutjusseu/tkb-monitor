# -*- coding: utf-8 -*-
"""命令行入口。

用法：
    python -m ticket_monitor once          # 跑一轮（适合任务计划程序）
    python -m ticket_monitor run           # 常驻循环，按 config 里的间隔检查
    python -m ticket_monitor dry-run       # 只看会不会命中，不发通知、不写状态
    python -m ticket_monitor inspect       # 打印当前最便宜的若干条（调试用）
    python -m ticket_monitor test-notify   # 给已配置的渠道发一条测试消息
    python -m ticket_monitor self-test     # 用离线样本验证解析规则
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from . import __version__
from .config import load_config
from .fetcher import FetchError, http_get
from .parser import StructureError, parse_listing
from .runner import run_loop, run_once, setup_logger


def _load(args):
    cfg = load_config(args.config)
    logger = setup_logger(cfg, verbose=args.verbose)
    return cfg, logger


def cmd_once(args) -> int:
    cfg, logger = _load(args)
    s = run_once(cfg, logger, dry_run=args.dry_run, force=args.force, seed=args.seed)
    if not s["ok"]:
        return 2
    return 0


def cmd_run(args) -> int:
    cfg, logger = _load(args)
    logger.info("ticket-monitor v%s 启动 · 商品 %s · 阈值 %s원",
                __version__, cfg.monitor.product_id, f"{cfg.filter.max_price:,}")
    run_loop(cfg, logger, interval=args.interval)
    return 0


def cmd_inspect(args) -> int:
    """不筛选，直接看当前列表最便宜的 N 条，用于确认页面与解析是否正常。"""
    cfg, logger = _load(args)
    try:
        html = http_get(
            cfg.monitor.list_url(0),
            timeout=cfg.monitor.timeout_seconds,
            retries=cfg.monitor.retries,
            backoff=cfg.monitor.retry_backoff_seconds,
            user_agent=cfg.monitor.user_agent,
            referer=cfg.monitor.page_url(),
            logger=logger,
        )
        page = parse_listing(html)
    except (FetchError, StructureError) as e:
        print(f"失败：{e}")
        return 2

    print(f"总数 {page.total} 条，本页 {len(page.items)} 条（offset={page.offset}）")
    print("-" * 76)
    for t in page.items[: args.limit]:
        print(f"#{t.id:<10} {t.day} {t.time_hm}  {t.price:>9,}원  {t.status:<9} qty={t.sale_quantity}  {t.name}")
    print("-" * 76)

    f = cfg.filter
    print(f"筛选条件：{'整单总价' if f.price_field == 'total_price' else '单价'} < {f.max_price:,}원"
          f" · 排除每月 {f.exclude_month_days} 日 · 状态 {f.allowed_status}")
    hit = [t for t in page.items if t.price < f.max_price and t.day.day not in f.exclude_month_days]
    print(f"本页命中 {len(hit)} 条")
    return 0


def cmd_test_notify(args) -> int:
    cfg, logger = _load(args)
    from . import notifiers

    title = "【测试】ticket-monitor 通知链路"
    body = (
        f"这是一条测试消息。\n\n渠道：{', '.join(cfg.notify.channels)}\n"
        f"监控地址：{cfg.monitor.page_url()}\n"
        f"阈值：{cfg.filter.max_price:,}원，排除每月 {cfg.filter.exclude_month_days} 日"
    )
    results = notifiers.send_all(cfg.notify, title, body, logger=logger, base_dir=cfg.root)
    ok = [r for r in results if r.ok]
    for r in results:
        print(f"  {'✔' if r.ok else '✘'} {r.name}  {r.detail}")
    return 0 if ok else 2


def cmd_self_test(args) -> int:
    """离线验证：解析器能否从样本页取到数据，规则是否按预期判断。"""
    cfg, logger = _load(args)
    root = Path(__file__).resolve().parent.parent
    fixture = Path(args.fixture) if args.fixture else root / "fixtures" / "sample_page.html"
    if not fixture.exists():
        print(f"缺少样本文件：{fixture}")
        return 2
    html = fixture.read_text(encoding="utf-8", errors="replace")
    try:
        page = parse_listing(html)
    except StructureError as e:
        print(f"解析失败：{e} {e.detail}")
        return 2

    print(f"[1/3] 解析成功：总数 {page.total}，本页 {len(page.items)} 条")
    t = page.items[0]
    print(f"      样例 #{t.id} {t.day} {t.time_hm} {t.price:,}원 {t.status} {t.name}")

    from .rules import judge

    hit = [x for x in page.items if judge(x, cfg.filter).matched]
    print(f"[2/3] 按当前配置命中 {len(hit)} 条（阈值 {cfg.filter.max_price:,}원，"
          f"排除每月 {cfg.filter.exclude_month_days} 日）")

    from .state import State
    from .rules import notify_decision
    from datetime import datetime

    now = datetime.now()
    fake = {"notified_at": now.isoformat(timespec="seconds"), "notified_price": 300000,
            "last_seen_at": now.isoformat(timespec="seconds")}
    need, reason = notify_decision(fake, t, 190000, now, cfg.dedup)
    print(f"[3/3] 去重逻辑：同票从 300,000 降到 190,000 -> 通知={need}（{reason}）")
    ok = need is True
    print("自检通过" if ok else "自检未通过：降价未触发通知")
    return 0 if ok else 1


def cmd_report(args) -> int:
    """导出「按日期整理」的在售表。默认现抓，也可用已有快照。"""
    import json
    from datetime import datetime
    from decimal import Decimal

    from .report import fetch_fx, harvest, load_prev_prices, render

    cfg, logger = _load(args)
    snap_dir = cfg.root / "reports"
    if args.from_json:
        p = Path(args.from_json)
        if not p.is_absolute():
            p = cfg.root / p
        data = json.loads(p.read_text(encoding="utf-8"))
        records = {int(r["id"]): r for r in data["rows"]}
        meta = data.get("meta") or {}
        meta.setdefault("grand_total", len(records))
        meta.setdefault("fetched_at", p.stem)
        logger.info("从快照载入 %d 条：%s", len(records), p)
        # 排除自身，否则会拿本轮跟本轮比，全是「持平」
        prev_prices, prev_time = load_prev_prices(snap_dir, exclude=p)
    else:
        # 必须在写入本轮快照之前读上一份
        prev_prices, prev_time = load_prev_prices(snap_dir)
        records, meta = harvest(cfg, logger)
        # 顺手留一份快照：以后想重出表不必再抓站点
        try:
            snap_dir.mkdir(parents=True, exist_ok=True)
            snap = snap_dir / f"snapshot_ticketbay_{cfg.monitor.product_id}_{datetime.now():%Y-%m-%d_%H%M}.json"
            snap.write_text(json.dumps({"meta": meta, "rows": list(records.values())},
                                       ensure_ascii=False), encoding="utf-8")
            logger.info("快照已保存：%s", snap)
        except OSError as e:  # 快照失败不该拖累出表
            logger.warning("快照保存失败：%s", e)
    logger.info("涨跌对比基准：%s（%d 条）", prev_time or "无历史快照", len(prev_prices))

    if args.fx:
        rate, src = Decimal(str(args.fx)), "手动指定"
    else:
        rate, src = fetch_fx(logger)

    # 一次抓取可出多份产物：--share 只出分享页，--both 两份都出（避免抓两遍）
    jobs: list[tuple[Path, list[int], str, str]] = []
    if args.share or args.both:
        # 分享页面向其他粉丝：不带「排除日」这类只属于整理者行程的标记
        jobs.append((cfg.root / "reports" / "share", [], "index", "分享页"))
    if args.both or not args.share:
        jobs.append((cfg.root / args.out, cfg.filter.exclude_month_days,
                     f"ticketbay_{cfg.monitor.product_id}_by_date", "本地版"))

    print(f"记录 {len(records)} 条 · 汇率 {rate:.6f}")
    for out_dir, skip, filename, label in jobs:
        html_path, csv_path = render(records, meta, rate, src, out_dir, skip,
                                     title=args.title, filename=filename,
                                     prev_prices=prev_prices, prev_time=prev_time)
        print(f"[{label}] HTML: {html_path}")
        print(f"[{label}] CSV : {csv_path}")
    if args.share or args.both:
        print(f"分享页目录：{cfg.root / 'reports' / 'share'}（发布后即为首页）")
    return 0

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser("ticket_monitor", description="Ticketbay 低价票监控")
    p.add_argument("--config", default=None, help="配置文件路径，默认 ./config.toml")
    p.add_argument("-v", "--verbose", action="store_true")
    p.add_argument("--version", action="version", version=f"ticket-monitor {__version__}")
    sub = p.add_subparsers(dest="cmd")

    def common(sp):
        sp.add_argument("--dry-run", action="store_true", help="只判断不发送、不写状态")
        sp.add_argument("--force", action="store_true", help="忽略去重，强制通知")
        sp.add_argument("--seed", action="store_true", help="把当前命中标记为已通知但不发送（首跑建立基线）")

    sp = sub.add_parser("once", help="跑一轮")
    common(sp)
    sp = sub.add_parser("run", help="常驻循环")
    sp.add_argument("--interval", type=int, default=None, help="覆盖配置里的间隔（秒）")
    sp = sub.add_parser("dry-run", help="等价于 once --dry-run")
    common(sp)
    sp = sub.add_parser("inspect", help="打印当前最便宜的票（调试）")
    sp.add_argument("--limit", type=int, default=10)
    sub.add_parser("test-notify", help="发送测试通知")
    sp = sub.add_parser("report", help="导出按日期整理的在售表（HTML + CSV）")
    sp.add_argument("--out", default="reports", help="输出目录，默认 reports/")
    sp.add_argument("--from-json", default=None, help="用已有快照生成，不重新抓取")
    sp.add_argument("--fx", type=float, default=None, help="手动指定 KRW→CNY 汇率")
    sp.add_argument("--title", default=None, help="标题里的演出名（默认取站点商品名）")
    sp.add_argument("--share", action="store_true",
                    help="生成可分享的单页版：输出到 reports/share/index.html，可直接发布为链接")
    sp.add_argument("--both", action="store_true",
                    help="同时输出本地版与分享页（只抓取一次，更新数据时用这个）")
    sp = sub.add_parser("self-test", help="离线校验解析器")
    sp.add_argument("--fixture", default=None)
    return p


def main(argv: list[str] | None = None) -> int:
    # Windows 控制台默认 cp936，直接打印韩文/符号会抛 UnicodeEncodeError，这里统一成 UTF-8 兜底
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
        except (AttributeError, OSError):
            pass

    args = build_parser().parse_args(argv)
    cmd = args.cmd or "once"
    if not getattr(args, "dry_run", False):
        args.dry_run = False
    if not getattr(args, "force", False):
        args.force = False
    if not getattr(args, "seed", False):
        args.seed = False

    if cmd == "once":
        return cmd_once(args)
    if cmd == "dry-run":
        args.dry_run = True
        return cmd_once(args)
    if cmd == "run":
        return cmd_run(args)
    if cmd == "inspect":
        return cmd_inspect(args)
    if cmd == "test-notify":
        return cmd_test_notify(args)
    if cmd == "report":
        return cmd_report(args)
    if cmd == "self-test":
        return cmd_self_test(args)
    build_parser().print_help()
    return 1


if __name__ == "__main__":
    sys.exit(main())
