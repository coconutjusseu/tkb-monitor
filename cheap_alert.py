# -*- coding: utf-8 -*-

"""12/25 一层、12/27 任意楼层 30 万원及以下好价巡逻。



单独跑，不写票价页快照、不碰 reports/share/，所以不会污染线上页的对比基准。



规则（用户 2026-12-09 定义）：

    - 12/25：只看一层看台 1층 (1F)

    - 12/27：任意楼层（一层 / 二层 / 内场都算）

    - 价格死线：两个日期都是单张价 ≤ 30 万원



用法：

    python cheap_alert.py                       # 本地跑，命中只打印

    SERVERCHAN_SENDKEY=xxx python cheap_alert.py  # 命中后推微信（Server酱）



环境变量：

    SERVERCHAN_SENDKEY   Server酱 SendKey，非空则命中时推微信

    CHEAP_ALERT_STATE    去重状态文件路径（云端持久化用），默认 data/cheap_alert_state.json

    CHEAP_ALERT_DRYRUN   设为 1 时只打印推送内容、不实际发请求

"""

from __future__ import annotations



import json

import os

import re

import sys

import urllib.parse

import urllib.request

from datetime import datetime, timedelta

from pathlib import Path



from ticket_monitor.config import load_config

from ticket_monitor.note_cn import translate as translate_note

from ticket_monitor.report import harvest

from ticket_monitor.runner import setup_logger



ROOT = Path(__file__).resolve().parent

STATE = Path(os.environ.get("CHEAP_ALERT_STATE") or str(ROOT / "data" / "cheap_alert_state.json"))

SENDKEY = os.environ.get("SERVERCHAN_SENDKEY", "").strip()

DRYRUN = os.environ.get("CHEAP_ALERT_DRYRUN", "") == "1"



# 巡逻规则：日期 -> 楼层限制。None = 该日期任意楼层都盯。

# 25 只盯一层看台；27 任意楼层（一层 / 二层 / 内场都算）。

WATCH: dict[str, str | None] = {

    "2026-12-25": "1층 (1F)",

    "2026-12-27": None,

}

THRESHOLD = 300_000          # 单张价 ≤ 30 万원（死线，两个日期一致）

DROP_ABS = 20_000            # 同链接降价 2 万원以上再提醒

REAPPEAR_HOURS = 6           # 消失 6 小时后重挂，视为新机会

DETAIL = "https://www.ticketbay.co.kr/deal/detail?deal_seq=%d"





def _floor_tag(r: dict) -> str:

    """从 floor 原始字段取 ASCII 楼层标记，如 1F / 2F / Floor。"""

    raw = str(r.get("floor") or "")

    m = re.search(r"\(([^)]+)\)", raw)

    return m.group(1) if m else raw





def _is_valid_1f_area(r: dict) -> bool:
    """1F 只接受 1–15 区；楼层字段误标时，以区域号再次兜底校验。"""
    raw_area = str(r.get("area") or "").strip()
    m = re.search(r"(\d+)", raw_area)
    if not m:
        # area 字段缺失时，从座位名称中提取区域号；无法确认则不放行
        m = re.search(r"(\d+)\s*(?:구역|区)", str(r.get("name") or ""))
    if not m:
        return False
    area_no = int(m.group(1))
    return 1 <= area_no <= 15


def _load_state() -> dict:

    try:

        return json.loads(STATE.read_text(encoding="utf-8"))

    except (OSError, ValueError):

        return {}





def _save_state(state: dict) -> None:

    STATE.parent.mkdir(parents=True, exist_ok=True)

    STATE.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")





def _push_wechat(title: str, markdown: str) -> bool:

    """命中推送微信（Server酱 Turbo 版）。未配置 SendKey 返回 False。失败不影响主流程。"""

    if not SENDKEY:

        return False

    url = f"https://sctapi.ftqq.com/{SENDKEY}.send"

    data = urllib.parse.urlencode({"title": title[:100], "desp": markdown[:30000]}).encode()

    if DRYRUN:

        print("[DRYRUN] 微信推送内容：")

        print(f"  标题: {title[:100]}")

        print(f"  正文: {markdown[:500]}")

        return True

    try:

        req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/x-www-form-urlencoded"})

        with urllib.request.urlopen(req, timeout=15) as r:

            body = r.read().decode("utf-8", "replace")

        ok = '"code":0' in body.replace(" ", "")

        print(f"微信推送 {'成功' if ok else '失败'}: {body[:160]}")

        return ok

    except Exception as e:  # noqa: BLE001 推送失败不能影响巡逻本身

        print(f"微信推送失败: {type(e).__name__}: {e}")

        return False





def _dt(s: str | None) -> datetime | None:

    if not s:

        return None

    try:

        return datetime.fromisoformat(s)

    except ValueError:

        return None





def _should_notify(rec: dict | None, price: int, now: datetime) -> tuple[bool, str]:

    if not rec:

        return True, "新挂出"

    last_seen = _dt(rec.get("last_seen_at"))

    if last_seen and now - last_seen >= timedelta(hours=REAPPEAR_HOURS):

        return True, "重新挂出"

    prev = rec.get("notified_price")

    if not isinstance(prev, int):

        return True, "新挂出"

    if prev - price >= DROP_ABS:

        return True, f"降价 {prev - price:,}원"

    return False, ""





def main() -> int:

    cfg = load_config()

    logger = setup_logger(cfg)

    try:

        records, meta = harvest(cfg, logger)

    except Exception as e:  # noqa: BLE001 巡逻失败也要让用户知道

        msg = f"【巡逻失败】{type(e).__name__}: {e}"

        print(msg)

        print("请检查 Ticketbay 页面是否改版或网络是否异常。")

        # 失败告警 6 小时冷却，避免云端 IP 被拦时每 20 分钟刷屏

        st = _load_state()

        last_err = _dt(st.get("last_error_alert_at"))

        now_err = datetime.now()

        if not last_err or now_err - last_err >= timedelta(hours=6):

            _push_wechat("好价巡逻异常", msg + "\n请检查 Ticketbay 页面是否改版或网络是否异常。")

            st["last_error_alert_at"] = now_err.isoformat(timespec="seconds")

            _save_state(st)

        return 2



    hits = []

    for r in records.values():

        day = r.get("perform_date", "")[:10]

        if day not in WATCH:

            continue

        floor_limit = WATCH[day]

        if floor_limit is not None:
            if r.get("floor") != floor_limit:
                continue
            # Ticketbay 偶尔会把 26–42 区误标成 1F，必须二次校验区域号。
            if not _is_valid_1f_area(r):
                continue
        price = int(r.get("price") or 0)

        if price <= 0 or price > THRESHOLD:

            continue

        hits.append((price, r))



    hits.sort(key=lambda x: (x[1]["perform_date"][:10], x[0]))

    cheapest = hits[0][0] if hits else None



    now = datetime.now()

    state = _load_state()

    to_notify = []

    for price, r in hits:

        key = str(r["id"])

        need, why = _should_notify(state.get(key), price, now)

        rec = state.setdefault(key, {})

        rec["last_seen_at"] = now.isoformat(timespec="seconds")

        if need:

            rec["notified_at"] = now.isoformat(timespec="seconds")

            rec["notified_price"] = price

            to_notify.append((price, r, why))



    # 清理 30 天没见过的记录（跳过 last_error_alert_at 等非记录键，避免字符串 .get 崩溃）

    for key in list(state):

        rec = state[key]

        if not isinstance(rec, dict):

            continue

        seen = _dt(rec.get("last_seen_at"))

        if seen and now - seen > timedelta(days=30):

            del state[key]



    _save_state(state)



    if not to_notify:

        line = f"无新低价票 · 25一层/27任意 ≤{THRESHOLD:,}원 当前 {len(hits)} 条"

        if cheapest:

            line += f"，最低 {cheapest:,}원"

        print(line)

        return 0



    lines = [f"【低价命中】{len(to_notify)} 张 · 25一层/27任意 ≤{THRESHOLD:,}원"]

    for price, r, why in to_notify:

        day = r["perform_date"][:10]

        tm = r["perform_date"][11:16]

        area = str(r.get("area") or "")

        seat = str(r.get("name") or "").strip()

        note = str(r.get("description") or "").replace("\n", " ").strip()

        note_cn = translate_note(note)[:60] if note else ""

        lines.append(f"- {day} {tm} · {price:,}원（约 ¥{price * 0.005063:.0f}）· {why}")

        lines.append(f"  {_floor_tag(r)} {area}区 {seat} · {note_cn}")

        lines.append(f"  {DETAIL % int(r['id'])}")

    lines.append(f"抓取 {meta.get('fetched_at', '')} · 全站 {len(records)} 条")

    print("\n".join(lines))



    _push_wechat(

        f"THE BOYZ 25一层/27任意低价 · {len(to_notify)} 张",

        "\n\n".join(lines),

    )

    return 0





if __name__ == "__main__":

    sys.exit(main())

