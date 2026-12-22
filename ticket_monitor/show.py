# -*- coding: utf-8 -*-
"""演出配置加载：读项目根的 show.toml，集中所有场次相关的参数。

换公演场次时只改 show.toml，其余代码一律从此处读取，不再写死商品号、
演出名、巡逻日期、阈值或仓库地址。
"""
from __future__ import annotations

import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

DEFAULT_BASE_URL = "https://www.ticketbay.co.kr"


def _section(raw: dict, name: str) -> dict:
    v = raw.get(name) or {}
    return v if isinstance(v, dict) else {}


@dataclass
class ShowCfg:
    product_id: int = 7002
    title: str = "在售票整理"
    base_url: str = DEFAULT_BASE_URL
    watch: dict[str, str | None] = field(default_factory=dict)
    threshold: int = 300_000
    drop_abs: int = 20_000
    reappear_hours: int = 6
    app_name: str = "在售票价目表"
    domain_prefix: str = "ticketbay-price-list"
    gh_owner: str = ""
    gh_repo: str = ""
    gh_branch: str = "main"

    @property
    def detail_url(self) -> str:
        return f"{self.base_url.rstrip('/')}/deal/detail?deal_seq=%d"

    @property
    def page_url(self) -> str:
        return f"{self.base_url.rstrip('/')}/product/{self.product_id}/list/0"

    @property
    def snapshot_prefix(self) -> str:
        """快照文件名前缀，load_prev_prices 与 cloud_site 共用。"""
        return f"snapshot_ticketbay_{self.product_id}"

    @property
    def gh_slug(self) -> str:
        return f"{self.gh_owner}/{self.gh_repo}"


def load_show(path: str | Path | None = None) -> ShowCfg:
    if path is None:
        path = Path(__file__).resolve().parent.parent / "show.toml"
    path = Path(path).resolve()
    raw: dict[str, Any] = {}
    if path.exists():
        with open(path, "rb") as f:
            raw = tomllib.load(f)

    s = _section(raw, "show")
    a = _section(raw, "alert")
    aw = _section(a, "watch")
    p = _section(raw, "publish")
    g = _section(raw, "github")

    watch: dict[str, str | None] = {}
    for day, floor in aw.items():
        val = "" if floor is None else str(floor).strip()
        watch[str(day)] = val or None  # 空串 -> None（任意楼层）

    return ShowCfg(
        product_id=int(s.get("product_id") or 7002),
        title=str(s.get("title") or "在售票整理"),
        base_url=str(s.get("base_url") or DEFAULT_BASE_URL).rstrip("/"),
        watch=watch,
        threshold=int(a.get("threshold") or 300_000),
        drop_abs=int(a.get("drop_abs") or 20_000),
        reappear_hours=int(a.get("reappear_hours") or 6),
        app_name=str(p.get("app_name") or "在售票价目表"),
        domain_prefix=str(p.get("domain_prefix") or "ticketbay-price-list"),
        gh_owner=str(g.get("owner") or ""),
        gh_repo=str(g.get("repo") or ""),
        gh_branch=str(g.get("branch") or "main"),
    )
