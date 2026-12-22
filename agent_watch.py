"""One read-only Ticketbay poll for a scheduling agent. Python 3.11+."""
import argparse
import hashlib
import json
import logging
import os
import re
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from ticket_monitor.config import MonitorCfg
from ticket_monitor.report import harvest


def product(value):
    match = re.fullmatch(
        r"(?:https?://(?:www\.|m\.)?ticketbay\.co\.kr/product/([0-9]+)"
        r"(?:/list/[0-9]+)?/?(?:[?#].*)?|([0-9]+))", value.strip(), re.I)
    if not match or not int(match[1] or match[2]):
        raise ValueError("请由 Agent 搜索并核实 Ticketbay 公演列表链接。单张票链接不能当公演编号。")
    return int(match[1] or match[2])


def poll(pid, rules, directory, preview=False):
    cfg = SimpleNamespace(monitor=MonitorCfg(product_id=pid))
    records, meta = harvest(cfg, logging.getLogger("watch"))
    if not meta["product"] or len(records) != meta["grand_total"]:
        raise ValueError("公演名称缺失或抓取不完整，保留上轮记录")
    key = hashlib.sha256(json.dumps(rules, sort_keys=True).encode()).hexdigest()[:20]
    path = directory / f"{pid}-{key}.json"
    previous = json.loads(path.read_text(encoding="utf8")) if path.exists() else None
    old = previous["prices"] if previous else {}
    prices, sessions, changes = {}, {}, []
    for ident, row in records.items():
        if int(row["category_id"]) != pid:
            raise ValueError("返回的公演编号不一致")
        if row["product_status"] != "SALE":
            continue
        when = row.get("perform_date") or row.get("start_perform_date")
        if not when:
            raise ValueError("缺少场次日期")
        price = int(row["price"])
        floor = str(row.get("floor") or "")
        area = str(row.get("area") or "").strip()
        if price <= 0 or (rules["max_price"] and price > rules["max_price"]):
            continue
        if rules["date"] and when[:10] not in rules["date"]:
            continue
        if rules["floor"] and floor not in rules["floor"]:
            continue
        if rules["area"] and area not in rules["area"]:
            continue
        if rules["together"] and (row.get("is_together") != "YES" or int(row["sale_quantity"]) < 2):
            continue
        item = dict(time=when, krw=price, floor=floor, area=area, seat=row.get("name"),
                    quantity=row.get("sale_quantity"), together=row.get("is_together"),
                    url=f"https://www.ticketbay.co.kr/deal/detail?deal_seq={int(ident)}")
        session = sessions.setdefault(when, {"count": 0, "lowest": item})
        session["count"] += 1
        if price < session["lowest"]["krw"]:
            session["lowest"] = item
        before = old.get(str(ident))
        prices[str(ident)] = price
        if previous and (before is None or price < before):
            changes.append(dict(item, previous_krw=before, event="new" if before is None else "drop"))
    now = datetime.now(timezone.utc).isoformat()
    result = dict(title=meta["product"], url=cfg.monitor.page_url(), checked_at=now,
                  dates=meta["perform_dates"], baseline=previous is None,
                  previous_check=previous and previous["at"], matches=len(prices),
                  sessions=dict(sorted(sessions.items())),
                  changes=sorted(changes, key=lambda x: x["krw"]))
    if not preview:
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        with tempfile.NamedTemporaryFile("w", dir=directory, delete=False) as f:
            json.dump(dict(at=now, prices=prices), f)
        os.replace(f.name, path)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("show", help="Ticketbay 公演列表 URL 或已核实的公演编号")
    parser.add_argument("--max-price", type=int, help="单张韩元上限，含该价格")
    for name in ("date", "floor", "area"):
        parser.add_argument("--" + name, action="append", default=[])
    parser.add_argument("--together", action="store_true")
    parser.add_argument("--preview", action="store_true", help="不写入状态")
    parser.add_argument("--state-dir", type=Path, default=Path.home()/".tkb-watch")
    args = vars(parser.parse_args())
    pid = product(args.pop("show"))
    directory = args.pop("state_dir")
    preview = args.pop("preview")
    if args["max_price"] is not None and args["max_price"] <= 0:
        parser.error("价格须为正数")
    for name in ("date", "floor", "area"):
        args[name] = sorted(set(args[name]))
    for day in args["date"]:
        datetime.strptime(day, "%Y-%m-%d")
    print(json.dumps(poll(pid, args, directory, preview), ensure_ascii=False))


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"监控失败，请重试并核对来源。{exc}", file=sys.stderr)
        sys.exit(1)
