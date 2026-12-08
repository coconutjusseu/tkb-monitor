# -*- coding: utf-8 -*-
"""状态存储：去重所需的"历史通知记录"，落盘为单个 JSON，原子写入。"""
from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

STATE_VERSION = 1


class State:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.data: dict = {
            "version": STATE_VERSION,
            "created_at": _now(),
            "updated_at": None,
            "last_run_at": None,
            "last_success_at": None,
            "last_error": None,
            "consecutive_failures": 0,
            "last_alert_at": None,
            "last_alert_kind": None,
            "listings": {},
            "stats": {"runs": 0, "failures": 0, "notifications": 0, "items_seen": 0},
        }
        self.load()

    # ---------- 读写 ----------

    def load(self) -> None:
        if not self.path.exists():
            return
        try:
            with open(self.path, encoding="utf-8") as f:
                loaded = json.load(f)
            if isinstance(loaded, dict):
                base = self.data
                base.update(loaded)
                base["listings"] = loaded.get("listings") or {}
                base["stats"] = {**self.data["stats"], **(loaded.get("stats") or {})}
        except (json.JSONDecodeError, OSError):
            # 状态文件损坏不应阻断监控：备份后从空状态开始（可能导致一次重复通知，可接受）
            try:
                self.path.replace(self.path.with_suffix(".corrupt.json"))
            except OSError:
                pass

    def save(self) -> None:
        self.data["updated_at"] = _now()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(self.path.parent), suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(self.data, f, ensure_ascii=False, indent=1)
            os.replace(tmp, self.path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    # ---------- 记录访问 ----------

    @property
    def listings(self) -> dict:
        return self.data["listings"]

    def get(self, listing_id: int) -> dict | None:
        return self.listings.get(str(listing_id))

    def touch(self, t, status: str, now: datetime) -> None:
        """记录"本轮看到了这条票"。"""
        key = str(t.id)
        rec = self.listings.get(key)
        if rec is None:
            rec = self.listings[key] = {
                "first_seen_at": now.isoformat(timespec="seconds"),
                "notified_at": None,
                "notified_price": None,
                "notify_count": 0,
            }
        rec["last_seen_at"] = now.isoformat(timespec="seconds")
        rec["last_status"] = status
        rec["last_price"] = t.price
        rec["last_total_price"] = t.total_price
        rec["perform_date"] = t.perform_date
        rec["seat"] = t.name

    def mark_notified(self, listing_id: int, eff_price: int, now: datetime) -> None:
        rec = self.listings.setdefault(str(listing_id), {})
        rec["notified_at"] = now.isoformat(timespec="seconds")
        rec["notified_price"] = eff_price
        rec["notify_count"] = int(rec.get("notify_count") or 0) + 1

    def prune(self, ttl_days: int, now: datetime) -> int:
        """清理长期未出现的记录，避免状态文件无限增长。未通知过的记录也一并清理。"""
        cutoff = now - timedelta(days=ttl_days)
        dead = []
        for key, rec in self.listings.items():
            last = rec.get("last_seen_at") or rec.get("first_seen_at")
            try:
                if not last or datetime.fromisoformat(last) < cutoff:
                    dead.append(key)
            except ValueError:
                dead.append(key)
        for key in dead:
            del self.listings[key]
        return len(dead)

    # ---------- 健康度 ----------

    def bump_failure(self, err: str, now: datetime) -> int:
        self.data["consecutive_failures"] = int(self.data.get("consecutive_failures") or 0) + 1
        self.data["last_error"] = f"{now.isoformat(timespec='seconds')} {err}"[:500]
        self.data["stats"]["failures"] = int(self.data["stats"].get("failures") or 0) + 1
        return self.data["consecutive_failures"]

    def mark_success(self, now: datetime) -> None:
        self.data["consecutive_failures"] = 0
        self.data["last_success_at"] = now.isoformat(timespec="seconds")
        self.data["last_error"] = None

    def alert_allowed(self, kind: str, cooldown_minutes: int, now: datetime) -> bool:
        """同一类告警在冷却期内不重复发送。"""
        last_at = self.data.get("last_alert_at")
        last_kind = self.data.get("last_alert_kind")
        if not last_at:
            return True
        if last_kind != kind:
            return True
        try:
            gap = now - datetime.fromisoformat(last_at)
        except ValueError:
            return True
        return gap >= timedelta(minutes=cooldown_minutes)

    def mark_alert(self, kind: str, now: datetime) -> None:
        self.data["last_alert_at"] = now.isoformat(timespec="seconds")
        self.data["last_alert_kind"] = kind


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")
