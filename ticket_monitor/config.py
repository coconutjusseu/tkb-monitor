# -*- coding: utf-8 -*-
"""配置加载：TOML -> 强类型 dataclass，缺失项一律回落到内置默认值。"""
from __future__ import annotations

import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .show import load_show

DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


@dataclass
class MonitorCfg:
    product_id: int = 0  # 实际由 show.toml 提供
    base_url: str = "https://www.ticketbay.co.kr"
    interval_seconds: int = 300
    timeout_seconds: int = 20
    retries: int = 3
    retry_backoff_seconds: list[int] = field(default_factory=lambda: [2, 6, 15])
    page_delay_seconds: float = 0.5
    page_size: int = 10
    max_pages: int = 10
    stop_when_price_above_threshold: bool = True
    user_agent: str = DEFAULT_UA

    def list_url(self, offset: int = 0) -> str:
        return f"{self.base_url}/product/{self.product_id}/list/0?offset={offset}"

    def page_url(self) -> str:
        return f"{self.base_url}/product/{self.product_id}/list/0"


@dataclass
class FilterCfg:
    max_price: int = 200000
    price_field: str = "price"  # price=单张价 / total_price=整单总价
    exclude_month_days: list[int] = field(default_factory=lambda: [24])
    exclude_dates: list[str] = field(default_factory=list)
    only_dates: list[str] = field(default_factory=list)
    allowed_status: list[str] = field(default_factory=lambda: ["SALE"])


@dataclass
class DedupCfg:
    reprice_abs: int = 20000
    reprice_ratio: float = 0.05
    reappear_after_minutes: int = 720
    renotify_same_price_minutes: int = 0  # 0 = 同价永不重复通知
    state_ttl_days: int = 30
    max_items_per_message: int = 8
    notify_when_empty: bool = False


@dataclass
class NotifyCfg:
    channels: list[str] = field(default_factory=lambda: ["console", "file"])
    file_dir: str = "data/hits"
    wecom_webhook: str = ""
    serverchan_key: str = ""
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    smtp_host: str = ""
    smtp_port: int = 465
    smtp_user: str = ""
    smtp_password: str = ""
    mail_from: str = ""
    mail_to: list[str] = field(default_factory=list)


@dataclass
class HealthCfg:
    fail_alert_after: int = 3
    alert_cooldown_minutes: int = 360
    structure_alert: bool = True
    save_error_html: bool = True


@dataclass
class Config:
    root: Path
    monitor: MonitorCfg
    filter: FilterCfg
    dedup: DedupCfg
    notify: NotifyCfg
    health: HealthCfg
    raw: dict[str, Any]

    @property
    def data_dir(self) -> Path:
        return self.root / "data"

    @property
    def state_path(self) -> Path:
        return self.data_dir / "state.json"

    @property
    def log_dir(self) -> Path:
        return self.data_dir / "logs"

    @property
    def hits_dir(self) -> Path:
        p = Path(self.notify.file_dir)
        return p if p.is_absolute() else self.root / p

    @property
    def debug_dir(self) -> Path:
        return self.data_dir / "debug"


def _d(cfg: dict, key: str, default):
    v = cfg.get(key, None)
    return default if v is None else v


def _section(raw: dict, name: str) -> dict:
    v = raw.get(name) or {}
    return v if isinstance(v, dict) else {}


def load_config(path: str | Path | None = None) -> Config:
    show = load_show()
    if path is None:
        path = Path(__file__).resolve().parent.parent / "config.toml"
    path = Path(path).resolve()
    raw: dict[str, Any] = {}
    if path.exists():
        with open(path, "rb") as f:
            raw = tomllib.load(f)

    m = _section(raw, "monitor")
    monitor = MonitorCfg(
        product_id=int(_d(m, "product_id", show.product_id)),
        base_url=str(_d(m, "base_url", show.base_url)).rstrip("/"),
        interval_seconds=max(30, int(_d(m, "interval_seconds", 900))),
        timeout_seconds=max(5, int(_d(m, "timeout_seconds", 20))),
        retries=max(1, int(_d(m, "retries", 3))),
        retry_backoff_seconds=list(_d(m, "retry_backoff_seconds", [2, 6, 15])),
        page_delay_seconds=max(0.0, float(_d(m, "page_delay_seconds", 0.5))),
        page_size=max(1, int(_d(m, "page_size", 10))),
        max_pages=max(1, int(_d(m, "max_pages", 10))),
        stop_when_price_above_threshold=bool(_d(m, "stop_when_price_above_threshold", True)),
        user_agent=str(_d(m, "user_agent", DEFAULT_UA)),
    )

    f = _section(raw, "filter")
    filter_cfg = FilterCfg(
        max_price=int(_d(f, "max_price", 200000)),
        price_field=str(_d(f, "price_field", "price")),
        exclude_month_days=[int(x) for x in _d(f, "exclude_month_days", [24])],
        exclude_dates=[str(x) for x in _d(f, "exclude_dates", [])],
        only_dates=[str(x) for x in _d(f, "only_dates", [])],
        allowed_status=[str(x).upper() for x in _d(f, "allowed_status", ["SALE"])],
    )
    if filter_cfg.price_field not in ("price", "total_price"):
        filter_cfg.price_field = "price"

    d = _section(raw, "dedup")
    dedup = DedupCfg(
        reprice_abs=int(_d(d, "reprice_abs", 20000)),
        reprice_ratio=float(_d(d, "reprice_ratio", 0.05)),
        reappear_after_minutes=int(_d(d, "reappear_after_minutes", 720)),
        renotify_same_price_minutes=int(_d(d, "renotify_same_price_minutes", 0)),
        state_ttl_days=int(_d(d, "state_ttl_days", 30)),
        max_items_per_message=int(_d(d, "max_items_per_message", 8)),
        notify_when_empty=bool(_d(d, "notify_when_empty", False)),
    )

    n = _section(raw, "notify")
    nw = _section(n, "wecom")
    ns = _section(n, "serverchan")
    nt = _section(n, "telegram")
    ne = _section(n, "email")
    nf = _section(n, "file")
    notify = NotifyCfg(
        channels=[str(x) for x in _d(n, "channels", ["console", "file"])],
        file_dir=str(_d(nf, "dir", "data/hits")),
        wecom_webhook=str(_d(nw, "webhook", "")),
        serverchan_key=str(_d(ns, "send_key", "")),
        telegram_bot_token=str(_d(nt, "bot_token", "")),
        telegram_chat_id=str(_d(nt, "chat_id", "")),
        smtp_host=str(_d(ne, "smtp_host", "")),
        smtp_port=int(_d(ne, "smtp_port", 465)),
        smtp_user=str(_d(ne, "username", "")),
        smtp_password=str(_d(ne, "password", "")),
        mail_from=str(_d(ne, "from_addr", "")),
        mail_to=[str(x) for x in _d(ne, "to_addrs", [])],
    )

    h = _section(raw, "health")
    health = HealthCfg(
        fail_alert_after=int(_d(h, "fail_alert_after", 3)),
        alert_cooldown_minutes=int(_d(h, "alert_cooldown_minutes", 360)),
        structure_alert=bool(_d(h, "structure_alert", True)),
        save_error_html=bool(_d(h, "save_error_html", True)),
    )

    return Config(
        root=path.parent,
        monitor=monitor,
        filter=filter_cfg,
        dedup=dedup,
        notify=notify,
        health=health,
        raw=raw,
    )
