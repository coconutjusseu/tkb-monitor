# -*- coding: utf-8 -*-
"""规则层：①命中筛选条件 ②重复通知去重。两个判断都做成纯函数，方便单测。"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from .config import DedupCfg, FilterCfg
from .parser import Ticket


@dataclass
class Verdict:
    matched: bool
    reason: str = ""          # 未命中原因
    eff_price: int = 0        # 参与比较的价格（price 或 total_price）

    def __bool__(self) -> bool:
        return self.matched


def judge(t: Ticket, f: FilterCfg) -> Verdict:
    """判断单条票是否符合"低价 + 非排除日期 + 可售"。"""
    eff = t.total_price if f.price_field == "total_price" else t.price

    if t.status not in f.allowed_status:
        return Verdict(False, f"状态 {t.status or '未知'} 不在 {f.allowed_status}", eff)

    if eff >= f.max_price:
        return Verdict(False, f"价格 {eff:,} ≥ 阈值 {f.max_price:,}", eff)

    if t.day.day in f.exclude_month_days:
        return Verdict(False, f"{t.month_day} 命中排除日（每月 {t.day.day} 日）", eff)

    ds = t.date_str
    if ds in f.exclude_dates:
        return Verdict(False, f"{ds} 在排除日期列表", eff)

    if f.only_dates and ds not in f.only_dates:
        return Verdict(False, f"{ds} 不在白名单", eff)

    return Verdict(True, "", eff)


def notify_decision(
    rec: dict | None,
    t: Ticket,
    eff_price: int,
    now: datetime,
    d: DedupCfg,
) -> tuple[bool, str]:
    """是否需要为这条票发通知。rec 为该 listing 的历史记录（可能为 None）。

    返回 (要不要通知, 原因)。
    """
    if not rec or not rec.get("notified_at"):
        return True, "new"

    # 曾经通知过，但中间长时间消失（可能被下架又重挂）→ 视为新机会
    last_seen = _dt(rec.get("last_seen_at"))
    if last_seen and now - last_seen >= timedelta(minutes=d.reappear_after_minutes):
        return True, "reappear"

    prev = rec.get("notified_price")
    if not isinstance(prev, int):
        return True, "new"

    drop = prev - eff_price
    if drop > 0 and drop >= d.reprice_abs:
        return True, "price_drop"
    if drop > 0 and prev > 0 and (drop / prev) >= d.reprice_ratio:
        return True, "price_drop"

    # 同价重复提醒（默认关闭）
    if d.renotify_same_price_minutes > 0:
        notified_at = _dt(rec.get("notified_at"))
        if notified_at and now - notified_at >= timedelta(minutes=d.renotify_same_price_minutes):
            return True, "renotify_interval"

    return False, "duplicate"


def _dt(s) -> datetime | None:
    if not s:
        return None
    try:
        return datetime.fromisoformat(str(s))
    except ValueError:
        return None
