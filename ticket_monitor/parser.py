# -*- coding: utf-8 -*-
"""解析层：从列表页 HTML 里取出票务记录，并对页面结构做严格校验。

页面是 Next.js SSR，数据在 <script id="__NEXT_DATA__"> 的 JSON 里：
    props.pageProps.listServer.content[]   每条 = 一条在售票
    props.pageProps.listServer.totalElements / number / size
本模块不做任何筛选判断（那是 rules.py 的事），只负责"把 HTML 变成 Ticket 列表"。
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

# 缺少任何一个字段，就认为页面结构变了（宁可报警，不要静默漏票）
REQUIRED_ITEM_FIELDS = ("id", "price", "product_status")
# 日期字段二选一：perform_date 或 start_perform_date
DATE_FIELDS = ("perform_date", "start_perform_date")

NEXT_DATA_RE = re.compile(
    r'<script[^>]*id=["\']__NEXT_DATA__["\'][^>]*>(.*?)</script>', re.S | re.I
)


class StructureError(Exception):
    """页面结构/数据契约变化，解析结果不可信。"""

    def __init__(self, message: str, detail: str = ""):
        super().__init__(message)
        self.detail = detail


@dataclass
class Ticket:
    """一条在售票（字段语义见 README 的字段表）。"""

    id: int
    price: int                 # 单张价（원）
    total_price: int           # 整单总价 = price × sale_quantity
    sale_quantity: int
    status: str                # SALE / 其它
    perform_date: str          # 原始 ISO 串，如 2026-12-25T18:00
    day: date                  # 场次日期
    time_hm: str               # 场次时间 HH:MM
    name: str                  # 座位描述，如 "39구역(존/블럭) 7ROW"
    area: str
    floor: str
    grade: str                 # 票档，如 지정석
    seat_number: str
    list_price: int            # 面值
    is_together: str           # YES=连座
    is_have_ticket: str
    description: str           # 卖家备注
    created_at: str            # 上架时间
    display_number: str
    raw: dict[str, Any] = field(default_factory=dict, repr=False)

    @property
    def date_str(self) -> str:
        return self.day.isoformat()

    @property
    def month_day(self) -> str:
        return self.day.strftime("%m-%d")

    @property
    def label(self) -> str:
        """一行式描述，用于日志与通知。"""
        qty = f"{self.sale_quantity}张"
        seat = self.name.strip() or f"{self.area}구역"
        return f"{self.day.strftime('%m-%d')} {self.time_hm} · {self.price:,}원 · {seat} · {qty}"


@dataclass
class ListingPage:
    offset: int
    total: int
    size: int
    items: list[Ticket]


def _parse_dt(value: str) -> tuple[date, str]:
    """'2026-12-25T18:00' / '2026-12-25T18:00:00' -> (date(2026,12,25), '18:00')"""
    s = (value or "").strip()
    if not s:
        raise StructureError("场次日期为空")
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return dt.date(), dt.strftime("%H:%M")
    except ValueError:
        pass
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2})", s)
    if m:
        y, mo, d, hh, mm = (int(x) for x in m.groups())
        return date(y, mo, d), f"{hh:02d}:{mm:02d}"
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})", s)
    if m:
        y, mo, d = (int(x) for x in m.groups())
        return date(y, mo, d), "--:--"
    raise StructureError(f"无法解析场次日期: {s!r}")


def _to_int(v: Any, default: int = 0) -> int:
    try:
        return int(str(v).replace(",", "").strip())
    except (TypeError, ValueError):
        return default


def _ticket_from_item(item: dict) -> Ticket:
    missing = [k for k in REQUIRED_ITEM_FIELDS if item.get(k) in (None, "")]
    if missing:
        raise StructureError("票务记录缺少必需字段", f"缺少: {', '.join(missing)}")
    date_raw = ""
    for key in DATE_FIELDS:
        if item.get(key):
            date_raw = str(item[key])
            break
    if not date_raw:
        raise StructureError("票务记录缺少场次日期字段", f"id={item.get('id')}")

    day, hm = _parse_dt(date_raw)
    price = _to_int(item.get("price"))
    qty = _to_int(item.get("sale_quantity"), 1) or 1
    return Ticket(
        id=_to_int(item.get("id")),
        price=price,
        total_price=_to_int(item.get("total_price"), price * qty),
        sale_quantity=qty,
        status=str(item.get("product_status") or "").upper(),
        perform_date=date_raw,
        day=day,
        time_hm=hm,
        name=str(item.get("name") or "").strip(),
        area=str(item.get("area") or ""),
        floor=str(item.get("floor") or ""),
        grade=str(item.get("grade") or ""),
        seat_number=str(item.get("seat_number") or ""),
        list_price=_to_int(item.get("list_price")),
        is_together=str(item.get("is_together") or ""),
        is_have_ticket=str(item.get("is_have_ticket") or ""),
        description=str(item.get("description") or "").strip(),
        created_at=str(item.get("created_at") or ""),
        display_number=str(item.get("display_number") or ""),
        raw=item,
    )


def extract_next_data(html: str) -> dict:
    m = NEXT_DATA_RE.search(html or "")
    if not m:
        raise StructureError(
            "页面里没有 __NEXT_DATA__",
            "可能原因：站点改版、被重定向到验证/登录页、或返回了风控页",
        )
    try:
        data = json.loads(m.group(1))
    except json.JSONDecodeError as e:
        raise StructureError("__NEXT_DATA__ 不是合法 JSON", str(e)) from e
    if not isinstance(data, dict):
        raise StructureError("__NEXT_DATA__ 顶层不是对象")
    return data


def parse_listing(html: str, expected_offset: int = 0) -> ListingPage:
    data = extract_next_data(html)
    try:
        ls = data["props"]["pageProps"]["listServer"]
    except (KeyError, TypeError) as e:
        raise StructureError(
            "缺少 listServer 数据块",
            f"命中路径 props.pageProps.listServer 失败: {e}",
        ) from e

    if not isinstance(ls, dict):
        raise StructureError("listServer 不是对象", type(ls).__name__)

    content = ls.get("content")
    if not isinstance(content, list):
        raise StructureError("listServer.content 不是列表", type(content).__name__)

    total = _to_int(ls.get("totalElements"), -1)
    if total < 0:
        raise StructureError("listServer.totalElements 缺失或非数字", repr(ls.get("totalElements")))

    offset = _to_int(ls.get("number"), expected_offset)
    size = _to_int(ls.get("size"), len(content)) or 10

    items: list[Ticket] = []
    for item in content:
        if not isinstance(item, dict):
            raise StructureError("content 中存在非对象元素", repr(item)[:200])
        items.append(_ticket_from_item(item))

    return ListingPage(offset=offset, total=total, size=size, items=items)


def fingerprint(html: str) -> dict:
    """页面"形状"指纹，用于识别改版。不含业务数据，便于跨天比较。"""
    data = extract_next_data(html)
    ls = (((data.get("props") or {}).get("pageProps") or {}).get("listServer") or {})
    content = ls.get("content") or []
    keys: list[str] = []
    if content and isinstance(content[0], dict):
        keys = sorted(content[0].keys())
    return {
        "has_list_server": isinstance(ls, dict) and bool(ls),
        "item_keys": keys,
        "total": ls.get("totalElements"),
        "size": ls.get("size"),
    }
