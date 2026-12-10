# -*- coding: utf-8 -*-
"""导出「按日期整理的在售记录表」（HTML + CSV）。

抓取方式：
    站点前端翻页调用的是公开接口 POST /ticketbayApi/product/v1/public/products，
    游客态（不传 Authorization）即可访问，size 可设 100，offset 是页码。
    因此按页码顺序请求若干次即可拿到 100% 的在售记录，无需登录、无需分片。
    SSR 页面仅用于读取商品名与场次等元信息，并在接口异常时作为降级备用。
"""
from __future__ import annotations

import csv
import json
import logging
import re
import time
import urllib.parse
import urllib.request
from collections import Counter, defaultdict
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path

from .config import Config
from .fetcher import FetchError, http_get
from .note_cn import translate as translate_note
from .note_cn import has_hangul
from .parser import parse_listing

WEEKDAY = {0: "周一", 1: "周二", 2: "周三", 3: "周四", 4: "周五", 5: "周六", 6: "周日"}
GRADE = {"지정석": "指定席", "자유석": "自由席", "스탠딩": "站席", "입석": "站席"}
FLOOR = {"2층 (2F)": "2F", "1층 (1F)": "1F", "플로어 (Floor)": "Floor"}
REMARK = {
    "26": "需预订人账号", "112": "条形码转让", "115": "PIN 赠送", "90": "需身份证",
    "87": "现场出票", "88": "电子票", "118": "实体票", "89": "折扣票（需凭证）",
}
# 券种英文名取自站点 filterItem 的 content_en，方便韩国/海外粉丝对照
REMARK_EN = {
    "26": "Purchaser's Account Required", "112": "Send Barcode", "115": "Send PIN",
    "90": "ID Required", "87": "Box Office Pickup", "88": "Mobile Ticket",
    "118": "Paper Ticket", "89": "Discounted Ticket",
}
PAGE_CAP = 7      # 游客态最多 7 页
SLICE_QTY = ("1", "2")
SLICE_TOG = ("YES", "NO")


# ---------------------------------------------------------------- 抓取

def _get(cfg: Config, params: dict | None, logger: logging.Logger) -> str:
    qs = ("?" + urllib.parse.urlencode(params)) if params else ""
    return http_get(
        cfg.monitor.page_url() + qs,
        timeout=cfg.monitor.timeout_seconds,
        retries=cfg.monitor.retries,
        backoff=cfg.monitor.retry_backoff_seconds,
        user_agent=cfg.monitor.user_agent,
        referer=cfg.monitor.page_url(),
        logger=logger,
    )


API_SIZE = 100  # 公开接口单页上限实测可到 500，取 100 稳妥


def _post_products(cfg: Config, page: int, logger: logging.Logger) -> dict:
    """调用站点前端同款公开接口。游客态即可，无需 Authorization。"""
    url = cfg.monitor.base_url + "/ticketbayApi/product/v1/public/products"
    body = {
        "category_id": cfg.monitor.product_id,
        "depth1_id": 3,
        "size": API_SIZE,
        "offset": page,  # 注意：offset 是页码，不是条数
    }
    payload = json.dumps(body).encode("utf-8")
    last_error: Exception | None = None
    for attempt in range(cfg.monitor.retries):
        try:
            req = urllib.request.Request(
                url, data=payload, method="POST",
                headers={
                    "User-Agent": cfg.monitor.user_agent,
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                    "Origin": cfg.monitor.base_url,
                    "Referer": cfg.monitor.page_url(),
                },
            )
            with urllib.request.urlopen(req, timeout=cfg.monitor.timeout_seconds) as resp:
                raw = resp.read().decode("utf-8", "replace")
            data = json.loads(raw)
            if data.get("code") != "OK" or not isinstance(data.get("data"), dict):
                raise FetchError(f"公开接口返回异常: code={data.get('code')}")
            return data["data"]
        except (FetchError, OSError, ValueError, json.JSONDecodeError) as e:
            last_error = e
            if attempt < cfg.monitor.retries - 1:
                backoff = cfg.monitor.retry_backoff_seconds[
                    min(attempt, len(cfg.monitor.retry_backoff_seconds) - 1)]
                logger.warning("公开接口第 %d 页第 %d 次失败：%s，%ss 后重试",
                               page, attempt + 1, e, backoff)
                time.sleep(backoff)
    raise FetchError(f"公开接口第 {page} 页请求失败: {last_error}")


def harvest(cfg: Config, logger: logging.Logger) -> tuple[dict[int, dict], dict]:
    """通过站点公开接口抓取全部在售记录。返回 (id->记录, 元信息)。"""
    counter = [0]

    # 元信息仍从 SSR 页面读取（商品名 / 场次）
    try:
        first_html = _get(cfg, None, logger)
        counter[0] += 1
        first = parse_listing(first_html)
        data = json.loads(_first_next(first_html))
        fi = data["props"]["pageProps"]["filterItem"]
        meta = {
            "grand_total": first.total,
            "fetched_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "page_url": cfg.monitor.page_url(),
            "product": (fi.get("name") or "").strip(),
            "perform_dates": fi.get("perform_date_list") or [],
        }
    except (FetchError, KeyError, TypeError, ValueError, json.JSONDecodeError) as e:
        raise FetchError(f"页面元信息解析失败: {e}") from e

    records: dict[int, dict] = {}
    page = 0
    total_pages = 1
    grand_total = 0
    while page < total_pages:
        block = _post_products(cfg, page, logger)
        counter[0] += 1
        if page == 0:
            grand_total = int(block.get("totalElements") or 0)
            total_pages = int(block.get("totalPages") or 1)
            meta["grand_total"] = grand_total
            logger.info("公开接口：站点在售 %d 条，共 %d 页", grand_total, total_pages)
        content = block.get("content") or []
        for raw in content:
            # 接口返回的价格是浮点数（210000.0），归一成整数与展示层保持一致
            for key in ("price", "total_price", "list_price"):
                if raw.get(key) is not None:
                    raw[key] = int(raw[key])
            records[int(raw["id"])] = raw
        if not content:
            logger.warning("第 %d 页返回空，提前结束", page)
            break
        if page % 5 == 0:
            logger.info("已取 %d/%d 页，累计 %d 条", page + 1, total_pages, len(records))
        page += 1
        if page < total_pages:
            time.sleep(cfg.monitor.page_delay_seconds)

    meta["requests"] = counter[0]
    meta["fetched_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    meta["coverage"] = len(records) / grand_total if grand_total else 0
    logger.info("完成：%d 条 / 站点 %d 条（覆盖 %.1f%%），共 %d 个请求",
                len(records), grand_total, meta["coverage"] * 100, counter[0])
    return records, meta


def load_prev_prices(reports_dir: Path, exclude: Path | None = None
                     ) -> tuple[dict[int, int], str]:
    """取上一份快照的「商品链接编号 -> 价格」，供本轮涨跌对比。

    快照文件名自带时间戳，排序即可。--from-json 重出表时要把自己排除掉，
    否则会拿本轮数据跟自己比，结果全是「持平」。

    涨跌只在**同一个 tkb 商品链接**之间比较：键是 id（详情页编号，
    ticketbay.co.kr/deal/detail?deal_seq=<id>），不是「x区x排」的位置。
    同一场次、同一区、同一排可能挂着多个不同卖家的商品，位置相同不等于
    同一条 listing，绝不能按位置配对算涨跌；不同 id 一律视为「新挂出」。
    """
    cands = []
    for p in reports_dir.glob("snapshot_ticketbay_7002_*.json"):
        if exclude and p.resolve() == exclude.resolve():
            continue
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            rows = data.get("rows") or []
            if not rows:
                continue
            prices = {int(r["id"]): int(r["price"]) for r in rows}
        except (OSError, ValueError, KeyError, TypeError):
            continue
        fetched = (data.get("meta") or {}).get("fetched_at") or p.stem
        cands.append((p.name, fetched, prices))
    if not cands:
        return {}, ""
    cands.sort(key=lambda x: x[0])
    _, fetched, prices = cands[-1]
    return prices, fetched


def _first_next(html: str) -> str:
    m = re.search(r'(?is)<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', html)
    if not m:
        raise ValueError("__NEXT_DATA__ 缺失")
    return m.group(1)


def fetch_fx(logger: logging.Logger | None = None) -> tuple[Decimal, str]:
    """KRW -> CNY 汇率。失败时回落到内置近似值并注明来源。"""
    for url, label in (("https://open.er-api.com/v6/latest/KRW", "open.er-api.com"),
                       ("https://api.frankfurter.app/latest?from=KRW&to=CNY", "frankfurter.app")):
        try:
            raw = http_get(url, timeout=15, retries=2, backoff=[2], referer="", logger=None)
            data = json.loads(raw)
            return Decimal(str(data["rates"]["CNY"])), label
        except Exception as e:  # noqa: BLE001
            if logger:
                logger.warning("汇率接口失败 %s: %s", url, e)
    return Decimal("0.00498"), "内置近似值（接口不可用）"


# ---------------------------------------------------------------- 小工具

def _esc(s) -> str:
    return (str(s).replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;").replace('"', "&quot;"))


def _norm(s: str) -> str:
    return " ".join((s or "").split())


def _cny(krw: int, rate: Decimal) -> Decimal:
    return (Decimal(krw) * rate).quantize(Decimal("1"), rounding=ROUND_HALF_UP)


def _weekday(d: str) -> str:
    return WEEKDAY[datetime.strptime(d, "%Y-%m-%d").weekday()]


def _floor_of(r: dict, name: str) -> str:
    """楼层前缀。以区域号为准（1–15→1F，25–42→2F，Floor A~D→Floor），
    区域号缺失时才退回站点的 floor 字段——站点偶尔把 26/30/39 错标成 1F。
    Floor 层的区域名本身就叫 Floor A/B/C/D，前缀会重复，置空。
    """
    floor = _floor_tag(r)
    if floor == "Floor" and name.startswith("Floor"):
        return ""
    return floor


def _location(r: dict) -> str:
    name = _norm(r.get("name")).replace("(존/블럭)", "").strip()
    return " · ".join(p for p in (_floor_of(r, name), name.replace("구역", "区").replace("실질", "实际").replace("통로", "过道").replace("열", "排")) if p)


def _location_short(r: dict) -> str:
    """列表用短位置：楼层 + 区域 + 排号，去掉后面一长串座位朝向描述。
    完整描述放进 title 属性，鼠标悬停仍可看到。"""
    name = _norm(r.get("name")).replace("(존/블럭)", "").strip()
    floor = _floor_of(r, name)
    parts = [p for p in name.split(" ") if p]
    # Floor A~D 的区域名是「Floor + 字母」，占两个词，要多取一个才轮得到排号
    take = 3 if len(parts) > 2 and parts[0] == "Floor" else 2
    short = " ".join(parts[:take]) if len(parts) > take else name
    return " · ".join(p for p in (floor, short) if p)


def _zone(r: dict) -> str:
    """区域标签：25구역 / Floor B。用 area 字段，缺了再从 name 里抠。"""
    a = _norm(r.get("area"))
    if a.isdigit():
        return f"{a}구역"
    if a:
        return a
    m = re.search(r"(\d+)\s*구역", _norm(r.get("name")))
    if m:
        return f"{m.group(1)}구역"
    return "其他"


def _zone_key(z: str) -> tuple:
    """Floor A~D 是内场平面区，排在最前方便一眼看到；数字区按编号升序；其余按字母序。"""
    if z.startswith("Floor"):
        return (0, 0, z)
    m = re.match(r"(\d+)", z)
    return (1, int(m.group(1)), "") if m else (2, 0, z)


def _floor_tag(r: dict) -> str:
    """楼层维度标签：1F / 2F / Floor。

    以区域号为准：1–15 → 1F，25–42 → 2F，Floor A~D → Floor。
    区域号缺失时退回站点的 floor 字段（站点偶有错标，如把 26/30/39 标成 1F）。
    """
    area = _norm(r.get("area"))
    if area.startswith("Floor"):
        return "Floor"
    if area.isdigit():
        n = int(area)
        if 1 <= n <= 15:
            return "1F"
        if 25 <= n <= 42:
            return "2F"
    return FLOOR.get(r.get("floor", ""), r.get("floor", "") or "其他")


def _floor_key(f: str) -> tuple:
    """按 Floor → 1F → 2F → 其他的顺序排列楼层标签。"""
    return ({"Floor": 0, "1F": 1, "2F": 2}.get(f, 3), f)


def _row_key(r: dict) -> tuple:
    """表格行排序：场次 → 价格（低→高）。同一场次内最便宜的记录排在最前。

    楼层、区域仅用于筛选标签的顺序，不再作为数据行的分组层级。
    """
    return (r["perform_date"][:10], int(r["price"]))


def _loc_cell(r: dict) -> str:
    """列表用短位置：楼层 · 区域 · 排号，和参考版一致。"""
    zone = _zone(r)
    seat = _norm(r.get("seat_number")).replace("실질", "实际").replace("통로", "过道").replace("열", "排")
    parts = [p for p in (_floor_of(r, zone), zone.replace("구역", "区"), seat) if p]
    return " · ".join(parts)


def _ticket_kind(r: dict) -> str:
    """券种：站点给的 content_en 原名（Paper Ticket / Mobile Ticket…），多个用 / 连接。"""
    raw = str(r.get("product_remark_str") or "").replace(" ", "")
    out = []
    for pid in [x for x in raw.split(",") if x]:
        out.append(REMARK_EN.get(pid) or REMARK.get(pid) or "")
    return " / ".join(x for x in out if x)


def _qty_tag(r: dict) -> str:
    """票数维度：1张 / 连座（多张同卖且 is_together=YES）/ 多张（不连座）。

    tkb 的连座靠 is_together=YES 标记，不是 is_bundle_seat（实测全为 False）；
    sale_quantity 是这条 listing 一次卖几张。两者结合判定，避免把"2张分开卖"标成连座。
    """
    qty = int(r.get("sale_quantity") or 1)
    if qty > 1 and r.get("is_together") == "YES":
        return "连座"
    if qty > 1:
        return "多张"
    return "1张"


def _content(r: dict) -> str:
    bits = []
    qty = r.get("sale_quantity") or 1
    bits.append(f"{qty}张连座" if r.get("is_together") == "YES" and qty > 1 else f"{qty}张")
    g = r.get("grade", "")
    if g:
        bits.append(GRADE.get(g, g))
    lp = r.get("list_price") or 0
    if lp:
        bits.append(f"溢价 {(r['price'] - lp) / lp * 100:+.0f}%")
    kind = _ticket_kind(r)
    if kind:
        bits.append(kind)
    ways = [w for k, w in (("is_use_delivery", "配送"), ("is_use_field", "现场"),
                           ("is_use_immediately", "即时"), ("is_use_etc", "其它"))
            if r.get(k) == "YES"]
    if ways:
        bits.append("/".join(ways))
    return " · ".join(bits)


def _note(r: dict) -> str:
    """卖家备注：原样保留换行，表格里截三行，悬停看全文。"""
    return (r.get("description") or "").strip()


def price_delta(r: dict, prev_prices: dict[int, int] | None) -> int | None:
    """相对上一份快照的涨跌（韩元）。

    只在**同一个 tkb 商品链接**（按 id）之间比较。相同「x区x排」的位置可能
    对应多个不同卖家的独立商品，位置相同 ≠ 同一条 listing，绝不能按位置配对；
    上一份快照里没有这个 id 就一律视为「新挂出」，返回 None。
    0=持平，正=涨价，负=跌价。
    """
    if not prev_prices:
        return None
    key = int(r["id"])
    if key not in prev_prices:
        return None
    return int(r["price"]) - prev_prices[key]


# ---------------------------------------------------------------- 渲染

def _changelog_html() -> str:
    """把项目根目录的「更新说明.md」渲染成页尾可折叠的更新说明块。

    只处理文档实际用到的轻量 Markdown（## 标题 / **加粗** / - 列表 / `代码`）。
    第一个水平分隔线之后是文档尾注，页面已有免责声明，不重复渲染。
    """
    md_path = Path(__file__).resolve().parent.parent / "更新说明.md"
    try:
        text = md_path.read_text(encoding="utf-8")
    except OSError:
        return ""

    def inline(s: str) -> str:
        s = _esc(s)
        s = re.sub(r"`([^`]+)`", r"<code>\1</code>", s)
        s = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", s)
        return s

    body: list[str] = []
    in_list = False
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("---"):
            break
        if not line or line.startswith("# "):
            continue
        if line.startswith("## "):
            if in_list:
                body.append("</ul>")
                in_list = False
            body.append(f"<h3>{inline(line[3:])}</h3>")
        elif line.startswith("- "):
            if not in_list:
                body.append("<ul>")
                in_list = True
            body.append(f"<li>{inline(line[2:])}</li>")
        else:
            if in_list:
                body.append("</ul>")
                in_list = False
            body.append(f'<p class="cl-label">{inline(line)}</p>')
    if in_list:
        body.append("</ul>")
    if not body:
        return ""
    return (
        '<details class="release">'
        '<summary>更新说明 <span>历次改动记录 · 点开查看</span></summary>'
        '<div class="release-body">' + "".join(body) + "</div>"
        "</details>"
    )


def _viz_block(rows: list[dict], dates: list[str], by_date: dict[str, list[dict]],
               prev_prices: dict[int, int] | None, prev_time: str,
               rate: Decimal) -> str:
    """价格变化可视化：增减比（环形）/ 价位走势（折线）/ 明细（表格）。

    三个视图由页内按钮切换，同屏只显示一个。图形全部在 Python 端算好后输出
    静态 SVG，不引入任何前端图表库，离线打开也能正常显示。

    注意：本函数当前不在页面上输出。模板占位、.viz 系列样式与 .vchip 切换脚本
    均已移除，只剩这段生成逻辑备用。重新启用时需一并恢复：模板占位、render 替换表
    中的一行、样式，以及脚本里的视图切换。
    """
    if not prev_prices:
        return ""

    dn_n = up_n = same_n = 0
    dn_amt = up_amt = 0
    for r in rows:
        dv = price_delta(r, prev_prices)
        if dv is None:
            continue
        if dv < 0:
            dn_n += 1
            dn_amt += -dv
        elif dv > 0:
            up_n += 1
            up_amt += dv
        else:
            same_n += 1
    if not (dn_n or up_n):
        return ""
    new_n = len(rows) - dn_n - up_n - same_n

    GREEN, RED, BLUE = "#0a7d4f", "#b3261e", "#2f6df6"
    INK, INK2, INK3, LINE = "#1a1d21", "#5b6470", "#8b95a1", "#e6e9ee"

    def m0(v: int) -> str:
        return f"{int(v):,}"

    # ---- 分场次汇总（价位 + 涨跌分解）
    stat = []
    for d in dates:
        grp = by_date[d]
        ps = sorted(int(x["price"]) for x in grp)
        dnv: list[int] = []
        upv: list[int] = []
        for r in grp:
            dv = price_delta(r, prev_prices)
            if dv is None:
                continue
            if dv < 0:
                dnv.append(-dv)
            elif dv > 0:
                upv.append(dv)
        stat.append({
            "d": d, "n": len(ps),
            "min": ps[0], "avg": int(round(sum(ps) / len(ps))), "max": ps[-1],
            "dn_n": len(dnv),
            "dn_avg": int(round(sum(dnv) / len(dnv))) if dnv else 0,
            "dn_amt": sum(dnv),
            "up_n": len(upv),
            "up_avg": int(round(sum(upv) / len(upv))) if upv else 0,
            "up_amt": sum(upv),
        })
    ap = sorted(int(r["price"]) for r in rows)
    all_min, all_avg, all_max = ap[0], int(round(sum(ap) / len(ap))), ap[-1]

    # ---- ① 增减比：降价额 / 涨价额的占比，环形图
    total = dn_amt + up_amt
    circ = 2 * 3.14159265 * 54
    arc_dn = circ * (dn_amt / total) if total else 0
    arc_up = circ - arc_dn
    pct_dn = dn_amt / total * 100 if total else 0
    pct_up = 100 - pct_dn
    net = dn_amt - up_amt
    net_lbl = "净降" if net >= 0 else "净涨"
    donut = (
        '<svg viewBox="0 0 176 176" width="168" height="168" role="img" '
        f'aria-label="降价金额占 {pct_dn:.0f}%，涨价金额占 {pct_up:.0f}%">'
        f'<circle cx="88" cy="88" r="54" fill="none" stroke="{LINE}" stroke-width="22"/>'
        f'<circle cx="88" cy="88" r="54" fill="none" stroke="{GREEN}" stroke-width="22" '
        f'stroke-dasharray="{arc_dn:.2f} {circ - arc_dn:.2f}" transform="rotate(-90 88 88)"/>'
        f'<circle cx="88" cy="88" r="54" fill="none" stroke="{RED}" stroke-width="22" '
        f'stroke-dasharray="{arc_up:.2f} {circ - arc_up:.2f}" '
        f'stroke-dashoffset="{-arc_dn:.2f}" transform="rotate(-90 88 88)"/>'
        f'<text x="88" y="77" text-anchor="middle" font-size="10.5" fill="{INK3}">{net_lbl}</text>'
        f'<text x="88" y="95" text-anchor="middle" font-size="13.5" font-weight="700" fill="{INK}">'
        f'{m0(abs(net))}</text>'
        f'<text x="88" y="110" text-anchor="middle" font-size="9.5" fill="{INK3}">'
        f'≈¥{_cny(abs(net), rate):,}</text>'
        '</svg>'
    )
    legend = (
        '<ul class="dvlegend">'
        f'<li><i class="dvd" style="background:{GREEN}"></i>降价合计'
        f'<b>{m0(dn_amt)}<small>원</small></b>'
        f'<span>{dn_n} 条 · 占 {pct_dn:.1f}% · 平均 {m0(int(round(dn_amt / max(1, dn_n))))}원</span></li>'
        f'<li><i class="dvd" style="background:{RED}"></i>涨价合计'
        f'<b>{m0(up_amt)}<small>원</small></b>'
        f'<span>{up_n} 条 · 占 {pct_up:.1f}% · 平均 {m0(int(round(up_amt / max(1, up_n))))}원</span></li>'
        f'<li class="dvmuted">持平 {same_n} 条 · 新挂出 {new_n} 条 · '
        f'同链接可比 {dn_n + up_n + same_n} 条</li>'
        '</ul>'
    )

    # ---- ② 价位走势：各场次最低 / 均价 / 最高，折线图
    W, H = 660, 268
    PL, PR, PT, PB = 64, 26, 24, 34
    pw, ph = W - PL - PR, H - PT - PB
    step = 500000
    vmax = max(s["max"] for s in stat)
    ytop = int((vmax * 1.05 + step - 1) // step * step)
    ytop = max(ytop, step)

    def px(i: int) -> float:
        return PL + (pw * i / max(1, len(stat) - 1))

    def py(v: float) -> float:
        return PT + ph * (1 - v / ytop)

    grid_parts: list[str] = []
    k = 0
    while k <= ytop:
        y = py(k)
        lbl = "0" if k == 0 else f"{int(k / 10000)}万"
        grid_parts.append(f'<line x1="{PL}" y1="{y:.1f}" x2="{W - PR}" y2="{y:.1f}" '
                          f'stroke="{LINE}" stroke-width="1"/>')
        grid_parts.append(f'<text x="{PL - 8}" y="{y + 3.6:.1f}" text-anchor="end" '
                          f'font-size="10" fill="{INK3}">{lbl}</text>')
        k += step

    xlab: list[str] = []
    for i, s in enumerate(stat):
        xlab.append(f'<text x="{px(i):.1f}" y="{H - 13}" text-anchor="middle" '
                    f'font-size="10.5" fill="{INK2}">{s["d"][5:]}</text>')
        xlab.append(f'<text x="{px(i):.1f}" y="{H - 3}" text-anchor="middle" '
                    f'font-size="9" fill="{INK3}">{_weekday(s["d"])}</text>')

    series = (
        ("最低", [s["min"] for s in stat], GREEN, "circle"),
        ("均价", [s["avg"] for s in stat], BLUE, "square"),
        ("最高", [s["max"] for s in stat], RED, "tri"),
    )
    draw: list[str] = []
    ends: list[str] = []
    for name, vals, color, shape in series:
        pts = " ".join(f"{px(i):.1f},{py(v):.1f}" for i, v in enumerate(vals))
        dash = ' stroke-dasharray="5 4"' if name == "均价" else ""
        draw.append(f'<polyline points="{pts}" fill="none" stroke="{color}" '
                    f'stroke-width="2"{dash} stroke-linejoin="round" stroke-linecap="round"/>')
        for i, v in enumerate(vals):
            x, y = px(i), py(v)
            if shape == "circle":
                draw.append(f'<circle cx="{x:.1f}" cy="{y:.1f}" r="3.4" fill="{color}"/>')
            elif shape == "square":
                draw.append(f'<rect x="{x - 3.2:.1f}" y="{y - 3.2:.1f}" width="6.4" '
                            f'height="6.4" fill="{color}"/>')
            else:
                draw.append(f'<polygon points="{x:.1f},{y - 4:.1f} {x - 3.8:.1f},{y + 3:.1f} '
                            f'{x + 3.8:.1f},{y + 3:.1f}" fill="{color}"/>')
        dy = 14 if name == "最低" else -9
        vt = vals[-1] / 10000
        vtxt = f"{vt:.0f}万" if abs(vt - round(vt)) < 0.05 else f"{vt:.1f}万"
        ends.append(f'<text x="{px(len(vals) - 1):.1f}" y="{py(vals[-1]) + dy:.1f}" '
                    f'text-anchor="end" font-size="10" font-weight="700" fill="{color}">'
                    f'{vtxt}</text>')

    lgd_parts = []
    for nm, vals, c, sh in series:
        if sh == "circle":
            st = f"border-radius:50%;background:{c};border:0"
        elif sh == "square":
            st = f"border:1.5px dashed {c};background:transparent"
        else:
            st = f"clip-path:polygon(50% 0,100% 100%,0 100%);border:0;background:{c}"
        lgd_parts.append(f'<span class="dlg"><i class="dvs" style="{st}"></i>{nm}</span>')
    lgd = "".join(lgd_parts)

    svg_line = (
        f'<svg viewBox="0 0 {W} {H}" width="100%" role="img" '
        'aria-label="各场次最低价、均价、最高价走势">'
        + "".join(grid_parts) + "".join(xlab) + "".join(draw)
        + f'<line x1="{PL}" y1="{PT}" x2="{PL}" y2="{H - PB}" stroke="{LINE}" stroke-width="1"/>'
        + "".join(ends) + '</svg>'
    )

    # ---- ③ 明细表
    trs: list[str] = []
    for s in stat:
        trs.append(
            f'<tr><td><b>{s["d"][5:]}</b><span>{_weekday(s["d"])} · {s["n"]} 条</span></td>'
            f'<td>{m0(s["min"])}</td><td>{m0(s["avg"])}</td><td>{m0(s["max"])}</td>'
            f'<td class="dn">{s["dn_n"]}</td><td class="dn">{m0(s["dn_avg"])}</td>'
            f'<td class="dn">{m0(s["dn_amt"])}</td>'
            f'<td class="up">{s["up_n"]}</td><td class="up">{m0(s["up_avg"])}</td>'
            f'<td class="up">{m0(s["up_amt"])}</td></tr>'
        )
    trs.append(
        f'<tr class="vtotal"><td>全部<span>{len(rows)} 条</span></td>'
        f'<td>{m0(all_min)}</td><td>{m0(all_avg)}</td><td>{m0(all_max)}</td>'
        f'<td class="dn">{dn_n}</td><td class="dn">{m0(int(round(dn_amt / max(1, dn_n))))}</td>'
        f'<td class="dn">{m0(dn_amt)}</td>'
        f'<td class="up">{up_n}</td><td class="up">{m0(int(round(up_amt / max(1, up_n))))}</td>'
        f'<td class="up">{m0(up_amt)}</td></tr>'
    )
    table = (
        '<div class="vscroll"><table class="vtable">'
        '<thead>'
        '<tr><th rowspan="2">场次</th><th colspan="3">在售价位（원）</th>'
        '<th colspan="3" class="dn">降价</th><th colspan="3" class="up">涨价</th></tr>'
        '<tr><th>最低</th><th>均价</th><th>最高</th>'
        '<th>条数</th><th>平均</th><th>合计</th>'
        '<th>条数</th><th>平均</th><th>合计</th></tr>'
        '</thead><tbody>' + "".join(trs) + '</tbody></table></div>'
    )

    label = prev_time[5:16] if prev_time else "上次快照"
    cmp_n = dn_n + up_n + same_n
    return (
        '<section class="viz">'
        '<div class="vizhead"><span class="vtitle">价格变化</span>'
        f'<span class="vsub">较上次快照 {_esc(label)} · 同链接可比 {cmp_n} 条</span></div>'
        '<div class="chips vizchips" id="f-viz">'
        '<button class="vchip on" data-viz="pie">增减比</button>'
        '<button class="vchip" data-viz="line">价位走势</button>'
        '<button class="vchip" data-viz="table">明细表</button>'
        '</div>'
        '<div class="vizbody">'
        f'<div class="vpanel" data-vizp="pie"><div class="donutwrap">{donut}{legend}</div></div>'
        f'<div class="vpanel" data-vizp="line" hidden><div class="dvlgd">{lgd}</div>'
        f'<div class="vscroll">{svg_line}</div></div>'
        f'<div class="vpanel" data-vizp="table" hidden>{table}</div>'
        '</div></section>'
    )


def render(records: dict[int, dict], meta: dict, rate: Decimal, fx_src: str,
           out_dir: Path, skip_days: list[int] | None = None,
           title: str | None = None, filename: str = "ticketbay_7002_by_date",
           prev_prices: dict[int, int] | None = None, prev_time: str = "",
           prev_day_low: int | None = None, prev_day_label: str = ""
           ) -> tuple[Path, Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    rows = sorted(records.values(), key=_row_key)
    by_date: dict[str, list[dict]] = defaultdict(list)
    for r in rows:
        by_date[r["perform_date"][:10]].append(r)
    dates = sorted(by_date)
    # 新布局按场次分块、块内筛选，页面不再出现「排除日」这类个人行程标记；
    # skip_days 仅保留签名兼容，避免影响已有调用方。
    _ = skip_days
    grand = meta.get("grand_total") or len(rows)
    cover = len(rows) / grand * 100 if grand else 100.0

    def money(v: int) -> str:
        return f"{v:,}"

    # 第四张卡片「前日最低」：前一天（北京自然日）全天出现过的最低价。
    # 由 cloud_site 的按日最低档案算出并传入；本地无档案时退回「上一份快照最低」。
    if prev_day_low is not None:
        prev_low = money(prev_day_low)
        prev_stamp = prev_day_label
    else:
        # 兜底：与「全场最低」同口径（全场单张最低），供第四张卡片对比。
        # 时间同天只写时:分，跨天才带月-日，避免小卡片里被截断。
        prev_low = money(min(prev_prices.values())) if prev_prices else "—"
        prev_stamp = ""
        if prev_time:
            m = re.match(r"(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2})", prev_time)
            if m:
                cur_day = (meta.get("fetched_at") or "")[:10]
                prev_stamp = (m.group(2) if m.group(1) == cur_day
                              else f"{m.group(1)[5:]} {m.group(2)}")
            else:
                prev_stamp = prev_time[:16]

    # 涨跌：同一 tkb 链接（按 id）与上一份快照比。跌=绿（对买家有利），涨=红，新挂出=黄。
    # 约定：站点用韩元，1원 的变动也标出来，但只显示有变化的，持平不显示。
    delta_of = lambda r: price_delta(r, prev_prices)

    # ---- CSV（保持全量，方便下载后自己筛）
    csv_path = out_dir / f"{filename}.csv"
    with open(csv_path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["日期", "星期", "场次时间", "价格(韩元)", "折合人民币(元)",
                    "涨跌(韩元)", "楼层", "区域", "位置", "内容", "备注(韩文原文)",
                    "备注(中文参考译)", "编号"])
        for r in rows:
            d = r["perform_date"][:10]
            dv = delta_of(r)
            chg_txt = "新" if dv is None else (dv if dv else "")
            note = _note(r)
            note_cn = translate_note(note) if note and has_hangul(note) else ""
            w.writerow([d, _weekday(d), r["perform_date"][11:16],
                        r["price"], str(_cny(r["price"], rate)),
                        chg_txt,
                        _floor_tag(r), _zone(r).replace("구역", "区"), _loc_cell(r),
                        _content(r), note, note_cn, r["id"]])

    # ---- 场次标签（带条数，兼作汇总）
    chips_date = ['<button class="chip on" data-kind="date" data-val="all">'
                  f'全部<i>{len(rows)}</i></button>']
    for d in dates:
        grp = by_date[d]
        ps = sorted(x["price"] for x in grp)
        chips_date.append(
            f'<button class="chip" data-kind="date" data-val="{d}">'
            f'{d[5:]} {_weekday(d)}<i>{len(ps)}</i></button>'
        )

    # ---- 楼层标签（1F / 2F / Floor），与区域各自独立、可叠加
    floor_cnt = Counter(_floor_tag(r) for r in rows)
    chips_floor = ['<button class="chip on" data-kind="floor" data-val="all">'
                   f'全部<i>{len(rows)}</i></button>']
    for fl in sorted(floor_cnt, key=_floor_key):
        chips_floor.append(f'<button class="chip" data-kind="floor" data-val="{_esc(fl)}">'
                           f'{_esc(fl)}<i>{floor_cnt[fl]}</i></button>')

    # ---- 特殊标签：连座 / 降价 / 涨价 / 新挂出
    # 票数不再单独成行——绝大多数 listing 都是 1 张，按张数筛没有实际意义，
    # 只把「连座」这种真正影响选票的情形单独列出来。
    spec_cnt = Counter()
    for r in rows:
        if _qty_tag(r) == "连座":
            spec_cnt["连座"] += 1
        dv = delta_of(r)
        if dv is None:
            if prev_prices:  # 没有上一份快照时不标「新」，否则全部都是新
                spec_cnt["新挂出"] += 1
        elif dv < 0:
            spec_cnt["降价"] += 1
        elif dv > 0:
            spec_cnt["涨价"] += 1
    chips_spec = ['<button class="chip on" data-kind="spec" data-val="all">'
                  f'全部<i>{len(rows)}</i></button>']
    for sp in ("连座", "降价", "涨价", "新挂出"):
        if spec_cnt.get(sp):
            chips_spec.append(f'<button class="chip" data-kind="spec" data-val="{sp}">'
                              f'{sp}<i>{spec_cnt[sp]}</i></button>')

    # ---- 区域标签（Floor 区在前，其后数字区升序）
    zone_cnt = Counter(_zone(r) for r in rows)
    chips_zone = ['<button class="chip on" data-kind="zone" data-val="all">'
                  f'全部<i>{len(rows)}</i></button>']
    for z in sorted(zone_cnt, key=_zone_key):
        chips_zone.append(f'<button class="chip" data-kind="zone" data-val="{_esc(z)}">'
                          f'{_esc(z.replace("구역", "区"))}<i>{zone_cnt[z]}</i></button>')

    # ---- 楼层 ↔ 区域映射：给前端做联动用，直接由数据生成，保证与标签/表格一致
    floor_zones = {
        fl: sorted({_zone(r) for r in rows if _floor_tag(r) == fl}, key=_zone_key)
        for fl in ("Floor", "1F", "2F")
    }
    zone_floor = {_zone(r): _floor_tag(r) for r in rows}

    # ---- 每个场次一个独立面板（面板内滚动，表头吸附）
    panels = []
    for d in dates:
        grp = by_date[d]
        ps = sorted(x["price"] for x in grp)
        trs = []
        for r in grp:
            dv = delta_of(r)
            if dv is None:
                chg = '<span class="new">新</span>' if prev_prices else ''
                chg_tag = "nw" if prev_prices else ""
            elif dv < 0:
                chg = f'<span class="down">↓{money(-dv)}</span>'
                chg_tag = "dn"
            elif dv > 0:
                chg = f'<span class="up">↑{money(dv)}</span>'
                chg_tag = "up"
            else:
                chg = ''  # 持平不标记，避免满屏噪音
                chg_tag = ""
            note = _note(r)
            if note:
                # 默认显示中文参考译（易读），韩文原文折叠在下方、始终可查，
                # 点「原文」展开核对；以原文为准。译文翻不出的片段原样保留。
                cn = translate_note(note) if has_hangul(note) else ""
                if cn:
                    note_cell = (
                        f'<td class="c-note">'
                        f'<span class="note-txt" title="{_esc(cn)}">{_esc(cn)}</span>'
                        '<details class="note-tr"><summary>韩文原文</summary>'
                        f'<div title="{_esc(note)}">{_esc(note)}</div></details>'
                        '</td>'
                    )
                else:
                    # 含韩文但短语词典翻不出整句：不硬拼成中韩混排（那是页面故障观感），
                    # 而是淡色显示原文 + 蓝色「原文」标记，明示这是卖家原文、暂未译出。
                    if has_hangul(note):
                        note_cell = (
                            f'<td class="c-note"><span class="note-raw" '
                            f'title="{_esc(note)}"><i>原文</i>{_esc(note)}</span></td>'
                        )
                    else:
                        # 非韩文备注（英文/数字等）：原文本身即主内容，无需折叠
                        note_cell = (f'<td class="c-note"><span class="note-txt" '
                                     f'title="{_esc(note)}">{_esc(note)}</span></td>')
            else:
                note_cell = '<td class="c-note"><span class="muted">—</span></td>'
            trs.append(
                f'<tr data-floor="{_esc(_floor_tag(r))}" data-zone="{_esc(_zone(r))}" '
                f'data-together="{1 if _qty_tag(r) == "连座" else 0}" '
                f'data-chg="{chg_tag}">'
                f'<td class="c-date"><b>{r["perform_date"][5:10]}</b>'
                f'<span class="hm">{r["perform_date"][11:16]}</span></td>'
                f'<td class="c-price"><b>{money(r["price"])}</b><span class="won">원</span>'
                f'<span class="cny">≈¥{_cny(r["price"], rate):,}</span>{chg}</td>'
                f'<td class="c-loc" title="{_esc(_location(r))}">{_esc(_loc_cell(r))}</td>'
                f'<td class="c-desc">{_esc(_content(r))}<span class="id">#{r["id"]}</span></td>'
                f'{note_cell}</tr>'
            )
        panels.append(
            f'<section class="panel" data-date="{d}">'
            f'<div class="phead">'
            f'<span class="pdate">{d[5:]}</span>'
            f'<span class="pwd">{_weekday(d)}</span>'
            f'<span class="pstats">最低 <b>{money(ps[0])}원</b>（≈¥{_cny(ps[0], rate):,}）'
            f' · 中位 {money(ps[len(ps) // 2])}원 · 最高 {money(ps[-1])}원</span>'
            f'<span class="pcount">{len(grp)} 条</span>'
            f'</div>'
            f'<div class="scroll">'
            f'<table class="main">'
            f'<colgroup><col style="width:112px"><col style="width:130px"><col>'
            f'<col style="width:210px"><col style="width:190px"></colgroup>'
            f'<thead><tr><th>日期 / 时间</th><th style="text-align:right">价格 ₩ / ¥</th>'
            f'<th>位置</th><th>内容</th><th>备注（中文参考译 / 原文）</th></tr></thead>'
            f'<tbody>{"".join(trs)}</tbody></table></div>'
            f'<div class="empty" hidden>该场次没有符合所选条件的记录</div>'
            f'</section>'
        )

    all_price = sorted(r["price"] for r in rows)
    # 在售均价：全部在售挂牌的单张价算术平均。站点不公开成交价，
    # 这里只做「当前在售」口径，卡片标题写明「在售均价」，避免被读成成交价。
    avg_price = int(round(sum(all_price) / len(all_price))) if all_price else 0
    # 自动化不带 --title 时也用固定英文标题，避免取到快照里的韩语商品名
    product = title or "THE BOYZ 2026 首尔场"
    face = Counter(r.get("list_price") or 0 for r in rows).most_common(1)
    face = face[0][0] if face and face[0][0] else 0

    # 只有本地版才提「排除日」；分享版传 skip_days=[] 时这一段不出现
    page = _TPL
    for k, v in (
        ("@@PRODUCT@@", _esc(product)),
        ("@@FETCHED@@", _esc(meta.get("fetched_at", ""))),
        ("@@RATE@@", f"{float(rate):.6f}"),
        ("@@FXSRC@@", _esc(fx_src)),
        ("@@N@@", f"{len(rows):,}"),
        ("@@GRAND@@", f"{grand:,}"),
        ("@@COVER@@", f"{cover:.1f}"),
        ("@@LOW@@", money(all_price[0])),
        ("@@LOWCNY@@", f"{_cny(all_price[0], rate):,}"),
        ("@@AVG@@", money(avg_price)),
        ("@@AVGCNY@@", f"{_cny(avg_price, rate):,}"),
        ("@@PREVLOW@@", prev_low),
        ("@@PREVSTAMP@@", _esc(prev_stamp)),
        ("@@FACE@@", f"{face:,}" if face else "—"),
        ("@@CHIPS_DATE@@", "".join(chips_date)),
        ("@@CHIPS_FLOOR@@", "".join(chips_floor)),
        ("@@CHIPS_SPEC@@", "".join(chips_spec)),
        ("@@CHIPS_ZONE@@", "".join(chips_zone)),
        ("@@FLOOR_ZONES@@", json.dumps(floor_zones, ensure_ascii=False)),
        ("@@ZONE_FLOOR@@", json.dumps(zone_floor, ensure_ascii=False)),
        ("@@PANELS@@", "".join(panels)),
        ("@@CHANGELOG@@", _changelog_html()),
        ("@@CHGLEGEND@@", _esc(prev_time)),
    ):
        page = page.replace(k, v)

    html_path = out_dir / f"{filename}.html"
    html_path.write_text(page, encoding="utf-8")
    return html_path, csv_path


_TPL = """<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<!-- 禁止缓存：静态托管没有统一的 Cache-Control 头，Threads/微信内置浏览器会
     拿首次打开的旧页面一直复用。加这三条让每次点开都回源取最新数据。 -->
<meta http-equiv="Cache-Control" content="no-cache, no-store, must-revalidate">
<meta http-equiv="Pragma" content="no-cache">
<meta http-equiv="Expires" content="0">
<title>在售票整理 · @@PRODUCT@@</title>
<style>
:root{
  --bg:#f6f7f9;--card:#fff;--ink:#1a1d21;--ink2:#5b6470;--ink3:#8b95a1;
  --line:#e6e9ee;--line2:#f0f2f5;--accent:#2f6df6;--accent-soft:#eef4ff;
}
*{box-sizing:border-box}
html{-webkit-text-size-adjust:100%}
body{margin:0;background:var(--bg);color:var(--ink);
  font:14px/1.6 -apple-system,"Segoe UI","Malgun Gothic","Microsoft YaHei",sans-serif;
  -webkit-font-smoothing:antialiased}
.wrap{max-width:1060px;margin:0 auto;padding:26px 18px 52px}

/* ---- 头部 ---- */
header{margin-bottom:14px}
.kicker{color:var(--ink3);font-size:11.5px;letter-spacing:.14em;text-transform:uppercase;margin-bottom:7px}
h1{font-size:21px;margin:0 0 6px;letter-spacing:-.01em;line-height:1.35}
.sub{color:var(--ink2);font-size:12.3px;line-height:1.7}

/* ---- 顶部提示条 ---- */
.dbar{display:flex;gap:8px;align-items:flex-start;background:#f2f8ff;border:1px solid #cddff2;
  border-left:3px solid #4a8fd0;border-radius:9px;padding:9px 12px;margin:0 0 12px;
  font-size:12.2px;line-height:1.7;color:#31557c}
.dbar .ic{flex:0 0 auto;font-size:13px}
.dbar b{color:#1d5388}

/* ---- 统计 ---- */
.cards{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:8px;margin:0 0 12px}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:10px 12px}
.card .k{color:var(--ink3);font-size:11px;letter-spacing:.05em;margin-bottom:3px}
.card .v{font-size:16.5px;font-weight:650;letter-spacing:-.01em;font-variant-numeric:tabular-nums;
  white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.card .v small{font-size:11px;font-weight:500;color:var(--ink3);margin-left:3px}

/* ---- 筛选条 ---- */
.filters{position:sticky;top:0;z-index:9;background:rgba(246,247,249,.96);
  border:1px solid var(--line);border-radius:11px;padding:8px 10px;margin:0 0 10px;
  backdrop-filter:saturate(180%) blur(8px);-webkit-backdrop-filter:saturate(180%) blur(8px)}
.frow{display:flex;gap:8px;align-items:center;min-width:0;position:relative}
.frow+.frow{margin-top:5px}
/* 右侧渐隐，暗示标签栏还能继续横向滑动 */
.frow::after{content:"";position:absolute;right:0;top:0;bottom:0;width:20px;pointer-events:none;
  background:linear-gradient(90deg,rgba(255,255,255,0),#fbfcfd)}
.flab{flex:0 0 30px;font-size:11px;color:var(--ink3);letter-spacing:.05em}
/* min-width:0 是必须的：否则 flex 子项会被 40 个标签的固有宽度撑破整页 */
.chips{flex:1 1 auto;min-width:0;display:flex;gap:5px;overflow-x:auto;padding:2px 0;
  scrollbar-width:thin;-webkit-overflow-scrolling:touch}
.chips::-webkit-scrollbar{height:4px}
.chips::-webkit-scrollbar-thumb{background:#d8dee8;border-radius:4px}
.chip{flex:0 0 auto;border:1px solid var(--line);background:#fff;color:var(--ink2);
  border-radius:999px;padding:4px 10px;font-size:12.2px;cursor:pointer;white-space:nowrap;
  transition:background .15s,color .15s,border-color .15s;font-family:inherit;line-height:1.5}
.chip:hover{border-color:#c3d3ef;color:var(--ink)}
.chip.on{background:var(--accent);border-color:var(--accent);color:#fff}
.chip i{font-style:normal;opacity:.65;font-size:10.5px;margin-left:4px}
.chip.on i{opacity:.85}
.secbar{display:flex;justify-content:space-between;align-items:baseline;gap:10px;
  flex-wrap:wrap;color:var(--ink3);font-size:11.8px;margin:0 2px 8px}
.secbar b{color:var(--ink2);font-weight:600}
.chg-legend b{font-weight:700;padding:0 3px}
.chg-legend .dn{color:#0a7d4f}
.chg-legend .up{color:#b3261e}
.chg-legend .nw{color:#8a5a08}

/* ---- 场次面板 ---- */
.panel{background:var(--card);border:1px solid var(--line);border-radius:11px;
  margin:0 0 10px;overflow:hidden;min-width:0}
.phead{display:flex;align-items:center;gap:8px;padding:9px 13px;
  border-bottom:1px solid var(--line);background:#fbfcfe;flex-wrap:wrap;min-width:0}
.pdate{font-weight:700;font-size:14px;font-variant-numeric:tabular-nums}
.pwd{color:var(--accent);font-size:11.5px}
.pstats{color:var(--ink3);font-size:11.8px;margin-left:auto;font-variant-numeric:tabular-nums;
  min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.pstats b{color:var(--ink2);font-weight:600}
.pcount{flex:0 0 auto;background:var(--accent-soft);color:#3a63b0;border-radius:20px;
  padding:1px 9px;font-size:11.2px;font-variant-numeric:tabular-nums;white-space:nowrap}
.scroll{width:100%;max-height:312px;overflow:auto;overscroll-behavior:contain;
  -webkit-overflow-scrolling:touch;scrollbar-width:thin}
.scroll::-webkit-scrollbar{width:7px;height:7px}
.scroll::-webkit-scrollbar-thumb{background:#d5dbe4;border-radius:6px}
.scroll::-webkit-scrollbar-thumb:hover{background:#c2cad6}
.scroll::-webkit-scrollbar-track{background:#f4f6f9}
table{width:100%;border-collapse:separate;border-spacing:0}
table.main{table-layout:fixed;min-width:800px}
thead th{position:sticky;top:0;z-index:2;background:#fafbfd;border-bottom:1px solid var(--line);
  text-align:left;font-size:11.5px;font-weight:600;color:var(--ink3);letter-spacing:.04em;
  padding:8px 11px;box-shadow:0 1px 0 var(--line)}
tbody td{padding:9px 11px;border-bottom:1px solid var(--line2);vertical-align:top}
tbody tr:last-child td{border-bottom:none}
tbody tr:hover td{background:#fafbfd}
tbody tr[hidden]{display:none}
.c-date{white-space:nowrap;font-variant-numeric:tabular-nums;color:var(--ink2)}
.c-date b{color:var(--ink);font-weight:650}
.c-date .hm{margin-left:4px;font-size:12px}
/* 价格用中性墨色 + 浅灰底，把绿色唯一留给「降价」，避免价格与降价撞色 */
.c-price{white-space:nowrap;font-variant-numeric:tabular-nums;background:#f4f6f9;
  text-align:right;padding-left:8px;padding-right:8px}
.c-price b{font-size:15px;color:var(--ink);font-weight:700}
.c-price .won{color:var(--ink3);font-size:10.5px;margin-left:1px}
.c-price .cny{display:block;color:var(--ink3);font-size:10.5px;margin-top:1px}
/* 涨跌：相对上一份快照，沿用国内惯例——降价绿、涨价红，并配 ↓↑ 箭头防混淆 */
.c-price .down,.c-price .up,.c-price .new{display:inline-block;margin-top:3px;
  font-size:10.5px;font-weight:700;padding:0 5px;border-radius:3px;line-height:1.6}
.c-price .down{color:#0a7d4f;background:#e9f7f0}
.c-price .up{color:#b3261e;background:#fdeceb}
.c-price .new{color:#8a5a08;background:#fff4dc}
.c-loc{color:var(--ink);word-break:break-word;font-size:12.8px}
.c-desc{color:var(--ink2);font-size:12.2px;word-break:break-word}
.id{display:block;color:var(--ink3);font-family:ui-monospace,Consolas,monospace;font-size:10px;
  margin-top:3px;white-space:nowrap}
.c-note{color:var(--ink2);font-size:12px;word-break:break-word}
.note-txt{display:-webkit-box;-webkit-line-clamp:3;-webkit-box-orient:vertical;overflow:hidden}
/* 翻不出的韩文原文：淡色 + 「原文」标记，明示未译，不与中文混排 */
.note-raw{display:-webkit-box;-webkit-line-clamp:3;-webkit-box-orient:vertical;overflow:hidden;
  color:var(--ink3)}
.note-raw i{font-style:normal;font-size:10px;color:var(--accent);background:var(--accent-soft);
  border-radius:3px;padding:0 4px;margin-right:4px;vertical-align:1px}
/* 韩文原文：默认折叠成一行小字，点开核对；淡色显示，提示以原文为准 */
.note-tr{margin-top:4px}
.note-tr summary{cursor:pointer;list-style:none;display:inline-block;
  font-size:10px;color:var(--ink3);border-bottom:1px dotted var(--ink3);line-height:1.4}
.note-tr summary::-webkit-details-marker{display:none}
.note-tr summary::before{content:"原文 ";font-weight:600}
.note-tr[open] summary::before{content:"原文▾ "}
.note-tr div{margin-top:3px;font-size:11px;line-height:1.55;color:var(--ink3);
  border-left:2px solid var(--line);padding-left:7px;word-break:break-word}
.muted{color:var(--ink3);opacity:.55}
.empty{padding:22px 14px;text-align:center;color:var(--ink3);font-size:12.5px}
.empty[hidden],.panel[hidden]{display:none}

/* ---- 脚注 / 声明 ---- */
footer{margin-top:16px;color:var(--ink3);font-size:11.8px;line-height:1.8}
/* 页尾两个折叠块：更新说明 + 免责。核心防御句留在 summary 上，完整条款点开可见，
   这样滑到页尾第一眼就能看到署名 */
.legal,.release{margin-top:14px;background:var(--card);border:1px solid var(--line);
  border-radius:11px;padding:11px 18px}
.legal summary,.release summary{cursor:pointer;list-style:none;display:flex;align-items:baseline;gap:9px;
  color:var(--ink2);font-size:12.2px;font-weight:600}
.legal summary::-webkit-details-marker,.release summary::-webkit-details-marker{display:none}
.legal summary::before,.release summary::before{content:"▸";color:var(--ink3);font-size:11px;flex:0 0 auto}
.legal[open] summary::before,.release[open] summary::before{content:"▾"}
.legal summary span,.release summary span{color:var(--ink3);font-weight:400;font-size:11.3px}
.legal-body,.release-body{margin-top:11px;padding-top:11px;border-top:1px dashed var(--line)}
.legal ol,.release ul{margin:0;padding-left:19px;color:var(--ink2);font-size:11.9px;line-height:1.85}
.legal li,.release li{margin-bottom:4px}
.legal li b,.release li b{color:var(--ink);font-weight:600}
.release h3{margin:14px 0 6px;font-size:12.8px;color:var(--ink);font-weight:650}
.release h3:first-child{margin-top:0}
.release .cl-label{margin:9px 0 3px;font-size:11.8px;color:var(--ink2);font-weight:600}
.release code{background:var(--bg);border:1px solid var(--line);border-radius:4px;
  padding:0 3px;font-size:11px;color:var(--ink2)}
.legal-foot{margin:10px 0 0;padding-top:9px;border-top:1px dashed var(--line);
  color:var(--ink3);font-size:11.5px;line-height:1.8}
.credit{margin:14px 0 0;text-align:center;color:var(--ink3);font-size:11.5px;
  letter-spacing:.02em}
.credit a{color:var(--ink2);text-decoration:none;border-bottom:1px dotted var(--ink3);
  padding-bottom:1px}
.credit a:hover{color:var(--ink);border-bottom-color:var(--ink)}

@media(max-width:800px){
  .cards{grid-template-columns:repeat(2,minmax(0,1fr))}
  .wrap{padding:16px 10px 36px}
  h1{font-size:18px}
  /* 手机上筛选条不吸顶，否则三行标签会占掉小半个屏幕 */
  .filters{position:static}
  .scroll{max-height:64vh}
  .pstats{width:100%;margin-left:0;order:3;white-space:normal}
  .c-date .hm{margin-left:3px}
  table.main{min-width:740px}
  tbody td{padding:8px 9px}
  .c-price b{font-size:16px}
}
</style></head><body><div class="wrap">

<header>
  <div class="kicker">Ticketbay · 公开信息整理（非官方）</div>
  <h1>@@PRODUCT@@ · 在售票按日期汇总</h1>
  <div class="sub">票档面值 @@FACE@@원 · 溢价 = 售价相对面值<br>
  数据抓取 @@FETCHED@@ · 汇率 1 KRW = @@RATE@@ CNY（@@FXSRC@@）</div>
</header>

<div class="dbar">
  <span class="ic">⚠️</span>
  <div><b>非官方信息整理，仅供参考，不构成购买建议。</b><br>
  数据整理自 Ticketbay 公开页面，与 Ticketbay 平台、主办方、艺人及官方票务无关。<br>
  票价及库存信息可能随时变动，请以 Ticketbay 站点实时页面为准。<br>
  页面通常每两小时自动更新一次。如数据长时间未更新，可点击右上角「重新整理」手动刷新。<br>
  备注默认显示中文翻译，点击「原文」可展开查看韩文原文。翻译仅供理解参考，具体内容请以韩文原文为准。</div>
</div>

<div class="cards">
  <div class="card"><div class="k">收录 / 在售</div><div class="v">@@N@@/@@GRAND@@<small>条</small></div></div>
  <div class="card"><div class="k">在售均价</div><div class="v">@@AVG@@<small>원 ≈¥@@AVGCNY@@</small></div></div>
  <div class="card"><div class="k">全场最低</div><div class="v">@@LOW@@<small>원 ≈¥@@LOWCNY@@</small></div></div>
  <div class="card"><div class="k">前日最低</div><div class="v">@@PREVLOW@@<small>원 · @@PREVSTAMP@@</small></div></div>
</div>

<div class="filters">
  <div class="frow"><span class="flab">场次</span>
    <div class="chips" id="f-date">@@CHIPS_DATE@@</div></div>
  <div class="frow"><span class="flab">楼层</span>
    <div class="chips" id="f-floor">@@CHIPS_FLOOR@@</div></div>
  <div class="frow"><span class="flab">区域</span>
    <div class="chips" id="f-zone">@@CHIPS_ZONE@@</div></div>
  <div class="frow"><span class="flab">特殊</span>
    <div class="chips" id="f-spec">@@CHIPS_SPEC@@</div></div>
</div>

<div class="secbar">
  <span>点楼层一键勾选该层全部区域 · 区域可单独增减 · 特殊项可筛「连座」与涨跌 · 每场单独成块</span>
  <span class="chg-legend">较 @@CHGLEGEND@@：
    <b class="dn">↓降价</b> <b class="up">↑涨价</b> <b class="nw">新挂出</b></span>
  <span>当前显示 <b id="shown">@@N@@</b> 条</span>
</div>

@@PANELS@@

<footer>
  价格取单张价 · 人民币按 1 KRW = @@RATE@@ 折算（四舍五入，仅供参考）· 数据来源 ticketbay.co.kr 公开列表，实际以站点实时信息为准。
</footer>

@@CHANGELOG@@

<details class="legal">
  <summary>免责声明 <span>非官方整理，仅供参考，不作购买推荐 · 点开查看完整条款</span></summary>
  <div class="legal-body">
  <ol>
    <li><b>数据来源与非官方性。</b>本页仅整理 ticketbay.co.kr 商品页（product 7002）<b>对未登录访客公开</b>的信息，未绕过登录、验证或风控；由个人整理，与 Ticketbay、主办方、艺人及官方票务<b>无任何隶属、代理或授权关系</b>，演出名称仅用于说明数据对象。</li>
    <li><b>仅供参考，不作推荐。</b>本页不对任何记录作推荐、背书、担保或价格评估，「最低」「均价」「中位」「溢价」均为机械统计；其中<b>「在售均价」为当前全部在售记录单张价的算术平均</b>，站点不公开历史成交价，该值<b>不代表实际成交水平</b>，也不代表价格合理，<b>不构成购买建议</b>；是否购买由读者自行判断。</li>
    <li><b>涨跌对比口径。</b>「涨跌 / 新挂出」仅在<b>同一 tkb 商品链接</b>（详情页编号 id）之间与上一份快照对比；相同「x区x排」但 id 不同属于不同卖家的独立 listing，一律标「新」，<b>不按座位位置配对计算涨跌</b>。</li>
    <li><b>不保证准确、完整与及时。</b>数据由程序自动抓取，可能有延迟、遗漏或解析误差；记录可能已被修改、下架或售出，实际价格与可售状态<b>一律以站点实时页面为准</b>。</li>
    <li><b>交易风险自负。</b>二手票务存在无法验真、无法改名、重复出售、卖家失联、临场加价、票据形式不符、入场被拒等风险；本页<b>不提供代购、代抢、担保或居间服务</b>，因使用本页信息产生的损失，整理者不承担责任。</li>
    <li><b>汇率与权利。</b>人民币金额按抓取时点公开汇率折算，仅作大致比较，实际以支付结算为准；相关信息的权利归各自权利人，如有不当可联系整理者，核实后及时修改或删除。继续浏览或转发即视为已阅读并理解上述说明，请完整保留本声明。</li>
  </ol>
  <p class="legal-foot">
    本页为公开信息的技术性汇总，不含任何营销、导流或招揽意图。若你需要权威价格与购票保障，请以官方售票渠道与站点实时信息为准。
  </p>
  </div>
</details>

<p class="credit"><a href="https://www.threads.com/@k1ssdlwndus" target="_blank" rel="noopener nofollow">Thread©️k1ssdlwndus</a></p>
</div>
<script>
(function(){
  var FLOOR_ZONES = @@FLOOR_ZONES@@;  // {"1F":["1구역"...],"2F":[...],"Floor":["Floor A"...]}
  var ZONE_FLOOR  = @@ZONE_FLOOR@@;   // {"25구역":"2F","Floor A":"Floor",...}
  // 区域勾选集是唯一真相源（用对象当 Set，天然去重）；空集 = 不按区域过滤
  var st={date:'all', spec:'all', zones:{}};
  var CHG={'降价':'dn','涨价':'up','新挂出':'nw'};
  var panels=[].slice.call(document.querySelectorAll('.panel'));
  var chips=[].slice.call(document.querySelectorAll('.chip'));
  function rowsOf(p){return [].slice.call(p.querySelectorAll('tbody tr'));}
  function zkeys(){return Object.keys(st.zones);}
  function hasZone(z){return Object.prototype.hasOwnProperty.call(st.zones,z);}
  function addZone(z){ if(!hasZone(z)) st.zones[z]=true; }
  function delZone(z){ if(hasZone(z)) delete st.zones[z]; }
  function clearZones(){ st.zones={}; }
  // 某层的区域是否全部被勾选 —— 决定该层标签是否高亮
  function floorAllOn(f){
    var zs=FLOOR_ZONES[f]||[];
    if(!zs.length) return false;
    for(var i=0;i<zs.length;i++){ if(!hasZone(zs[i])) return false; }
    return true;
  }
  // 标签高亮完全由状态推导，避免任何两处状态各自为政导致不同步
  function syncChips(){
    var any=zkeys().length>0;
    chips.forEach(function(b){
      var k=b.getAttribute('data-kind'), v=b.getAttribute('data-val'), on;
      if(k==='date') on=(v===st.date);
      else if(k==='spec') on=(v===st.spec);
      else if(k==='floor') on=(v==='all')?!any:floorAllOn(v);
      else on=(v==='all')?!any:hasZone(v);
      if(on) b.classList.add('on'); else b.classList.remove('on');
    });
  }
  // 特殊项：连座看 data-together，涨跌看 data-chg（dn/up/nw），单选
  function okSpec(tr){
    var v=st.spec;
    if(v==='all') return true;
    if(v==='连座') return tr.getAttribute('data-together')==='1';
    return tr.getAttribute('data-chg')===(CHG[v]||'');
  }
  function apply(){
    var zs=zkeys(), any=zs.length>0, total=0;
    panels.forEach(function(p){
      var okDate=(st.date==='all')||(p.getAttribute('data-date')===st.date);
      if(!okDate){ p.hidden=true; return; }
      p.hidden=false;
      var n=0;
      rowsOf(p).forEach(function(tr){
        var okZone=!any||hasZone(tr.getAttribute('data-zone'));
        tr.hidden=!(okZone&&okSpec(tr));
        if(!tr.hidden) n++;
      });
      total+=n;
      var pc=p.querySelector('.pcount'); if(pc) pc.textContent=n+' 条';
      var sc=p.querySelector('.scroll'); if(sc) sc.hidden=(n===0);
      var em=p.querySelector('.empty'); if(em) em.hidden=(n>0);
      var pn=p.querySelector('.pstats'); if(pn) pn.style.opacity=(n===0?'.45':'1');
    });
    var s=document.getElementById('shown'); if(s) s.textContent=total;
    syncChips();
  }
  function reveal(b){
    var box=b.parentNode;
    if(box && box.scrollWidth>box.clientWidth){
      box.scrollLeft=b.offsetLeft-box.clientWidth/2+b.offsetWidth/2;
    }
  }
  // 点楼层 = 切换：用该层全部区域替换当前选择（区域之间仍可自由多选叠加）
  function selectFloor(f){
    if(f==='all'){ clearZones(); return; }
    st.zones={};
    (FLOOR_ZONES[f]||[]).forEach(addZone);
  }
  chips.forEach(function(b){
    b.addEventListener('click',function(){
      var k=b.getAttribute('data-kind'), v=b.getAttribute('data-val');
      if(k==='date'){
        st.date=v;
      }else if(k==='spec'){
        st.spec=v;
      }else if(k==='floor'){
        // 点楼层幂等：该层已全选则取消该层全部区域，否则补全该层（保留其它已选，不重复勾选）
        if(v==='all'){ clearZones(); }
        else if(floorAllOn(v)){ (FLOOR_ZONES[v]||[]).forEach(delZone); }
        else { selectFloor(v); }
      }else if(k==='zone'){
        // 区域多选：全部→清空；其余勾选/取消切换，楼层高亮随后由 syncChips 反推
        if(v==='all'){ clearZones(); }
        else if(hasZone(v)){ delZone(v); }
        else { addZone(v); }
      }
      apply();
      reveal(b);
    });
  });
  // 直达链接：?d=2026-12-25&f=2F&z=25구역&z=26구역（f/z 可重复或逗号分隔）
  function chipExists(k,v){
    return !!document.querySelector('.chip[data-kind="'+k+'"][data-val="'+v+'"]');
  }
  try{
    var q=new URLSearchParams(location.search);
    if(q.get('d') && chipExists('date',q.get('d'))) st.date=q.get('d');
    // 特殊项：新链接用 s，旧链接的 q=连座 继续兼容
    var sp=q.get('s')||q.get('q');
    if(sp && chipExists('spec',sp)) st.spec=sp;
    q.getAll('f').forEach(function(f){
      if(FLOOR_ZONES[f]) (FLOOR_ZONES[f]||[]).forEach(addZone);
    });
    var zs=[];
    q.getAll('z').forEach(function(z){ zs=zs.concat(z.split(',')); });
    zs.forEach(function(z){ z=z.trim(); if(z && ZONE_FLOOR[z]) addZone(z); });
  }catch(e){}
  apply();
})();
</script>
</body></html>"""
