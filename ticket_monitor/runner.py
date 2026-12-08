# -*- coding: utf-8 -*-
"""执行层：抓取 -> 解析 -> 筛选 -> 去重 -> 通知 -> 落状态。"""
from __future__ import annotations

import logging
import logging.handlers
import time
import traceback
from datetime import datetime
from pathlib import Path

from . import notifiers
from .config import Config
from .fetcher import FetchError, http_get
from .parser import StructureError, Ticket, parse_listing
from .rules import judge, notify_decision
from .state import State


# ---------------------------------------------------------------- 日志

def setup_logger(cfg: Config, verbose: bool = False) -> logging.Logger:
    logger = logging.getLogger("ticket_monitor")
    logger.setLevel(logging.DEBUG if verbose else logging.INFO)
    if logger.handlers:
        return logger
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", "%Y-%m-%d %H:%M:%S")

    sh = logging.StreamHandler()
    sh.setLevel(logging.DEBUG if verbose else logging.INFO)
    sh.setFormatter(fmt)
    logger.addHandler(sh)

    try:
        cfg.log_dir.mkdir(parents=True, exist_ok=True)
        fh = logging.handlers.TimedRotatingFileHandler(
            cfg.log_dir / "monitor.log", when="midnight", backupCount=14, encoding="utf-8"
        )
        fh.setLevel(logging.DEBUG)
        fh.setFormatter(fmt)
        logger.addHandler(fh)
    except OSError:
        pass
    return logger


# ---------------------------------------------------------------- 抓取+解析

def fetch_tickets(cfg: Config, logger: logging.Logger) -> tuple[list[Ticket], dict]:
    """按 offset 翻页抓列表。利用"页面默认价格升序"，一旦当前页最低价 ≥ 阈值就提前停。

    返回 (去重后的票列表, 统计信息)。
    """
    m, f = cfg.monitor, cfg.filter
    seen: dict[int, Ticket] = {}
    pages = 0
    offset = 0
    total = -1
    prev_min: int | None = None
    ascending = True
    last_html = ""

    while pages < m.max_pages:
        url = m.list_url(offset)
        try:
            html = http_get(
                url,
                timeout=m.timeout_seconds,
                retries=m.retries,
                backoff=m.retry_backoff_seconds,
                user_agent=m.user_agent,
                referer=m.page_url(),
                logger=logger,
            )
        except FetchError as e:
            if pages > 0:  # 已经拿到部分数据，可以用，但要记录
                logger.warning("翻页到 offset=%d 失败，使用已获取的 %d 条: %s", offset, len(seen), e)
                break
            raise
        last_html = html
        pages += 1

        page = parse_listing(html, expected_offset=offset)
        total = page.total

        if offset == 0 and page.total > 0 and not page.items:
            cfg.debug_dir.mkdir(parents=True, exist_ok=True)
            (cfg.debug_dir / f"empty_{datetime.now():%Y%m%d_%H%M%S}.html").write_text(html, encoding="utf-8")
            raise StructureError(
                "列表总数 > 0 但首页条目为空",
                "疑似页面改版或接口返回了空壳数据，已保存现场 HTML 到 data/debug/",
            )

        for t in page.items:
            seen[t.id] = t

        if not page.items:
            break

        prices = [t.price for t in page.items]
        page_min = min(prices)
        if prev_min is not None and page_min < prev_min:
            ascending = False
            logger.warning(
                "价格顺序异常（本页最低 %s < 上页最低 %s），本轮关闭提前停止，改为完整扫描",
                f"{page_min:,}", f"{prev_min:,}",
            )
        prev_min = page_min

        # 提前停止：整页最便宜的都超过阈值，后面（按价格升序）不可能有符合条件的
        if m.stop_when_price_above_threshold and ascending and page_min >= f.max_price:
            logger.debug("第 %d 页最低价 %s ≥ 阈值 %s，提前停止翻页", pages, f"{page_min:,}", f"{f.max_price:,}")
            break

        if page.offset + len(page.items) >= page.total:
            break

        offset += m.page_size
        if m.page_delay_seconds:
            time.sleep(m.page_delay_seconds)

    if not seen and total > 0:
        cfg.debug_dir.mkdir(parents=True, exist_ok=True)
        (cfg.debug_dir / f"empty_{datetime.now():%Y%m%d_%H%M%S}.html").write_text(last_html, encoding="utf-8")
        raise StructureError("一条票都没解析出来", "总条目数 > 0 但解析结果为空，页面结构可能已变化")

    return list(seen.values()), {
        "pages": pages,
        "total": total,
        "unique": len(seen),
        "ascending": ascending,
    }


# ---------------------------------------------------------------- 文案

def build_message(cfg: Config, hits: list[tuple[Ticket, str, int]], stats: dict, now: datetime) -> tuple[str, str, str]:
    """返回 (标题, markdown 正文, 纯文本正文)。"""
    f = cfg.filter
    field_name = "整单总价" if f.price_field == "total_price" else "单价"
    cond = f"{field_name} < {f.max_price:,}원"
    if f.exclude_month_days:
        cond += " · 排除每月 " + "/".join(str(d) for d in f.exclude_month_days) + " 日"
    if f.only_dates:
        cond += " · 仅 " + ", ".join(f.only_dates)
    cond += " · 状态 " + "/".join(f.allowed_status)

    title = f"🎫 发现 {len(hits)} 张符合条件 · 低于 {f.max_price:,}원"
    lines: list[str] = [f"筛选条件：{cond}", ""]

    shown = hits[: cfg.dedup.max_items_per_message]
    for i, (t, reason, eff) in enumerate(shown, 1):
        head = f"**{i}. {t.day.strftime('%m-%d')} {t.time_hm}** · **{eff:,}원**"
        if eff != t.price:
            head += f"（单价 {t.price:,}원）"
        tag = {"price_drop": "降价", "reappear": "重新上架",
               "renotify_interval": "再次提醒", "force": "强制"}.get(reason, "")
        if tag:
            head += f"　〔{tag}〕"
        lines.append(head)

        detail = [t.name.strip() or f"{t.area}구역"]
        if t.sale_quantity > 1:
            detail.append(f"{t.sale_quantity}张连座" if t.is_together == "YES" else f"{t.sale_quantity}张（不连座）")
        else:
            detail.append("1张")
        if t.grade:
            detail.append(t.grade)
        if t.floor:
            detail.append(t.floor)
        lines.append("   " + " · ".join(detail))

        meta = [f"面值 {t.list_price:,}원", f"编号 #{t.id}",
                f"上架 {t.created_at[:16].replace('T', ' ')}"]
        if t.description:
            meta.insert(1, f"备注：{t.description[:50]}")
        lines.append("   " + " · ".join(meta))
        lines.append("")

    if len(hits) > len(shown):
        lines.append(f"（另有 {len(hits) - len(shown)} 条，见 data/hits/ 下的完整记录）")
        lines.append("")

    lines.append(f"👉 {cfg.monitor.page_url()}")
    lines.append(
        f"本轮扫描 {stats.get('pages', 0)} 页 / {stats.get('unique', 0)} 条在售 · "
        f"检查时间 {now:%Y-%m-%d %H:%M:%S}"
    )
    text = "\n".join(lines)
    return title, text, _strip_md(text)


def _strip_md(s: str) -> str:
    return s.replace("**", "")


# ---------------------------------------------------------------- 单轮执行

def run_once(
    cfg: Config,
    logger: logging.Logger,
    *,
    dry_run: bool = False,
    force: bool = False,
    seed: bool = False,
) -> dict:
    """跑一轮。dry_run 不通知不写状态；seed 把当前命中标记为"已通知"但不说。"""
    now = datetime.now()
    state = State(cfg.state_path)
    state.data["last_run_at"] = now.isoformat(timespec="seconds")
    state.data["stats"]["runs"] = int(state.data["stats"].get("runs") or 0) + 1

    summary = {
        "ok": False, "pages": 0, "unique": 0, "matched": 0,
        "notified": 0, "errors": [], "hits": [],
    }

    try:
        tickets, stats = fetch_tickets(cfg, logger)
    except StructureError as e:
        summary["errors"].append(f"structure: {e}")
        logger.error("页面结构异常：%s | %s", e, e.detail)
        _handle_health_alert(cfg, state, logger, kind="structure",
                             title="⚠️ 监控异常：页面结构变化",
                             body=(f"解析失败：{e}\n{('详情：' + e.detail) if e.detail else ''}\n\n"
                                   f"地址：{cfg.monitor.page_url()}\n\n"
                                   "处理建议：1) 手动打开页面确认是否改版/需登录；"
                                   "2) 查看 data/debug/ 下的现场 HTML；3) 更新 parser.py 的字段映射。"),
                             now=now, dry_run=dry_run)
        if not dry_run:
            state.save()
        return summary
    except FetchError as e:
        summary["errors"].append(f"fetch: {e}")
        logger.error("抓取失败：%s", e)
        fails = state.bump_failure(str(e), now)
        _handle_health_alert(
            cfg, state, logger, kind="network",
            title="⚠️ 监控异常：连续抓取失败",
            body=(f"已连续 {fails} 次抓取失败。\n最后错误：{e}\n"
                  f"{'疑似被限流/风控，建议把 interval_seconds 调大。' if e.is_block else ''}\n\n"
                  f"地址：{cfg.monitor.page_url()}"),
            now=now, dry_run=dry_run,
        )
        if not dry_run:
            state.save()
        return summary

    summary.update(ok=True, pages=stats["pages"], unique=stats["unique"])
    state.data["stats"]["items_seen"] = int(state.data["stats"].get("items_seen") or 0) + stats["unique"]

    matched: list[tuple[Ticket, str, int]] = []
    for t in tickets:
        state.touch(t, t.status, now)
        v = judge(t, cfg.filter)
        if not v.matched:
            logger.debug("跳过 #%s %s：%s", t.id, t.label, v.reason)
            continue
        matched.append((t, "", v.eff_price))

    summary["matched"] = len(matched)
    logger.info(
        "扫描 %d 页 / %d 条在售 · 命中 %d 条 · 价格升序=%s",
        stats["pages"], stats["unique"], len(matched), stats["ascending"],
    )

    to_notify: list[tuple[Ticket, str, int]] = []
    for t, _, eff in matched:
        rec = state.get(t.id)
        need, reason = (True, "force") if force else notify_decision(rec, t, eff, now, cfg.dedup)
        if need:
            to_notify.append((t, reason, eff))
            logger.info("→ 需要通知 #%s %s（%s）", t.id, t.label, reason)
        else:
            logger.info("→ 已通知过，跳过 #%s %s", t.id, t.label)

    summary["hits"] = [
        {"id": t.id, "date": t.date_str, "time": t.time_hm, "price": t.price,
         "total_price": t.total_price, "qty": t.sale_quantity, "seat": t.name,
         "status": t.status, "reason": reason}
        for t, reason, _ in to_notify
    ]

    if dry_run:
        logger.info("[dry-run] 将通知 %d 条，跳过实际发送与状态写入", len(to_notify))
        for t, reason, eff in to_notify:
            print(f"  · {t.label}  [{reason}]")
        return summary

    if to_notify:
        title, text, plain = build_message(cfg, to_notify, stats, now)
        results = notifiers.send_all(cfg.notify, title, plain, logger=logger, markdown=text, base_dir=cfg.root)
        if any(r.ok for r in results):
            for t, _, eff in to_notify:
                state.mark_notified(t.id, eff, now)
            state.data["stats"]["notifications"] = int(state.data["stats"].get("notifications") or 0) + 1
            summary["notified"] = len(to_notify)
            logger.info("已通知 %d 条", len(to_notify))
        else:
            # 全部渠道失败：不写"已通知"，下一轮会重试，避免漏掉机会
            logger.error("所有通知渠道均失败，保留去重状态以便下轮重试：%s", results)
            summary["errors"].append("notify: 所有渠道均失败")
    elif cfg.dedup.notify_when_empty:
        title = "✅ 监控正常：暂无符合条件的票"
        body = (f"本轮扫描 {stats['pages']} 页 / {stats['unique']} 条在售，无低于 "
                f"{cfg.filter.max_price:,}원 且非排除日期的票。\n\n{now:%Y-%m-%d %H:%M}")
        notifiers.send_all(cfg.notify, title, body, logger=logger, base_dir=cfg.root)

    if seed:
        for t, _, eff in matched:
            if not state.get(t.id) or not state.get(t.id).get("notified_at"):
                state.mark_notified(t.id, eff, now)
        logger.info("[seed] 已把 %d 条当前命中标记为已通知（不发送）", len(matched))

    pruned = state.prune(cfg.dedup.state_ttl_days, now)
    if pruned:
        logger.info("清理 %d 条过期记录", pruned)

    state.mark_success(now)
    state.save()
    return summary


# ---------------------------------------------------------------- 健康告警

def _handle_health_alert(cfg: Config, state: State, logger: logging.Logger, *, kind: str,
                         title: str, body: str, now: datetime, dry_run: bool) -> None:
    h = cfg.health
    if kind == "structure" and not h.structure_alert:
        return
    if kind == "network" and int(state.data.get("consecutive_failures") or 0) < h.fail_alert_after:
        logger.warning("未达告警阈值（%d 次），暂不通知", h.fail_alert_after)
        return
    if not state.alert_allowed(kind, h.alert_cooldown_minutes, now):
        logger.info("告警处于冷却期，跳过（%s）", kind)
        return
    if dry_run:
        logger.info("[dry-run] 将发送健康告警：%s", title)
        return
    notifiers.send_all(cfg.notify, title, f"{body}\n\n{now:%Y-%m-%d %H:%M}", logger=logger, base_dir=cfg.root)
    state.mark_alert(kind, now)


# ---------------------------------------------------------------- 循环模式

def run_loop(cfg: Config, logger: logging.Logger, *, interval: int | None = None) -> None:
    secs = interval or cfg.monitor.interval_seconds
    logger.info("进入循环监控：每 %d 秒检查一次（Ctrl+C 退出）", secs)
    while True:
        started = time.monotonic()
        try:
            run_once(cfg, logger)
        except KeyboardInterrupt:
            raise
        except Exception:  # noqa: BLE001 单轮异常不能让循环停掉
            logger.error("本轮执行抛出未捕获异常：\n%s", traceback.format_exc())
        elapsed = time.monotonic() - started
        sleep_for = max(5.0, secs - elapsed)
        logger.debug("本轮耗时 %.1fs，休眠 %.1fs", elapsed, sleep_for)
        try:
            time.sleep(sleep_for)
        except KeyboardInterrupt:
            logger.info("已退出监控")
            return
