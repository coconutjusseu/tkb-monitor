# -*- coding: utf-8 -*-
"""通知层：多渠道，任一渠道失败不影响其他渠道和主流程。

渠道：console（控制台）/ file（落盘 md）/ wecom（企业微信群机器人）
      / serverchan（Server酱）/ telegram / email（SMTP）
"""
from __future__ import annotations

import smtplib
import urllib.parse
from datetime import datetime
from email.header import Header
from email.mime.text import MIMEText
from pathlib import Path

from .config import NotifyCfg
from .fetcher import FetchError, http_post_json


class ChannelResult:
    def __init__(self, name: str, ok: bool, detail: str = ""):
        self.name = name
        self.ok = ok
        self.detail = detail

    def __repr__(self) -> str:
        return f"{self.name}:{'ok' if self.ok else 'fail'}({self.detail})"


def send_all(
    cfg: NotifyCfg,
    title: str,
    text: str,
    *,
    logger=None,
    markdown: str | None = None,
    base_dir: Path | None = None,
) -> list[ChannelResult]:
    """按配置依次投递。text 为纯文本兜底，markdown 用于支持 md 的渠道。

    base_dir：相对路径（file 渠道的落盘目录）的基准目录，一般传项目根目录。
    """
    md = markdown or text
    base = Path(base_dir) if base_dir else Path.cwd()
    results: list[ChannelResult] = []
    for ch in cfg.channels:
        ch = (ch or "").strip().lower()
        if not ch:
            continue
        try:
            if ch == "console":
                print(f"\n{title}\n{text}\n", flush=True)
                results.append(ChannelResult(ch, True))
            elif ch == "file":
                results.append(_send_file(cfg, title, text, base))
            elif ch in ("wecom", "wecom_bot"):
                results.append(_send_wecom(cfg, f"**{title}**\n\n{md}"))
            elif ch == "serverchan":
                results.append(_send_serverchan(cfg, title, md))
            elif ch == "telegram":
                results.append(_send_telegram(cfg, f"{title}\n\n{text}"))
            elif ch == "email":
                results.append(_send_email(cfg, title, text))
            else:
                results.append(ChannelResult(ch, False, "未知渠道"))
        except FetchError as e:
            results.append(ChannelResult(ch, False, str(e)))
        except Exception as e:  # noqa: BLE001 通知失败绝不能中断监控
            results.append(ChannelResult(ch, False, f"{type(e).__name__}: {e}"))
        if logger:
            r = results[-1]
            if r.ok:
                logger.info("通知渠道 %s 发送成功", r.name)
            else:
                logger.warning("通知渠道 %s 发送失败: %s", r.name, r.detail)
    return results


# ---------------- 各渠道实现 ----------------

def _send_file(cfg: NotifyCfg, title: str, text: str, base: Path) -> ChannelResult:
    root = Path(cfg.file_dir)
    if not root.is_absolute():
        root = base / root
    root.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    fp = root / f"{stamp}_hit.md"
    fp.write_text(f"# {title}\n\n{text}\n", encoding="utf-8")
    index = root / "index.md"
    with open(index, "a", encoding="utf-8") as f:
        f.write(f"- {datetime.now().strftime('%Y-%m-%d %H:%M:%S')} | {title} | `{fp.name}`\n")
    return ChannelResult("file", True, str(fp))


def _send_wecom(cfg: NotifyCfg, markdown: str) -> ChannelResult:
    if not cfg.wecom_webhook:
        return ChannelResult("wecom", False, "未配置 webhook")
    payload = {"msgtype": "markdown", "markdown": {"content": markdown[:4000]}}
    status, body = http_post_json(cfg.wecom_webhook, payload)
    ok = status == 200 and '"errcode":0' in body.replace(" ", "")
    return ChannelResult("wecom", ok, f"HTTP {status} {body[:160]}")


def _send_serverchan(cfg: NotifyCfg, title: str, markdown: str) -> ChannelResult:
    if not cfg.serverchan_key:
        return ChannelResult("serverchan", False, "未配置 send_key")
    url = f"https://sctapi.ftqq.com/{cfg.serverchan_key}.send"
    data = urllib.parse.urlencode({"title": title[:100], "desp": markdown[:30000]}).encode()
    import urllib.request

    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/x-www-form-urlencoded"})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            body = r.read().decode("utf-8", "replace")
        ok = '"code":0' in body.replace(" ", "")
        return ChannelResult("serverchan", ok, body[:160])
    except Exception as e:  # noqa: BLE001
        return ChannelResult("serverchan", False, str(e))


def _send_telegram(cfg: NotifyCfg, text: str) -> ChannelResult:
    if not cfg.telegram_bot_token or not cfg.telegram_chat_id:
        return ChannelResult("telegram", False, "未配置 bot_token / chat_id")
    url = f"https://api.telegram.org/bot{cfg.telegram_bot_token}/sendMessage"
    payload = {
        "chat_id": cfg.telegram_chat_id,
        "text": text[:4000],
        "disable_web_page_preview": True,
    }
    status, body = http_post_json(url, payload)
    return ChannelResult("telegram", status == 200 and '"ok":true' in body.replace(" ", ""), f"HTTP {status}")


def _send_email(cfg: NotifyCfg, title: str, text: str) -> ChannelResult:
    if not (cfg.smtp_host and cfg.mail_from and cfg.mail_to):
        return ChannelResult("email", False, "SMTP 配置不完整")
    msg = MIMEText(text, "plain", "utf-8")
    msg["Subject"] = Header(title, "utf-8")
    msg["From"] = cfg.mail_from
    msg["To"] = ", ".join(cfg.mail_to)
    try:
        if cfg.smtp_port == 465:
            server = smtplib.SMTP_SSL(cfg.smtp_host, cfg.smtp_port, timeout=20)
        else:
            server = smtplib.SMTP(cfg.smtp_host, cfg.smtp_port, timeout=20)
            server.starttls()
        with server:
            if cfg.smtp_user:
                server.login(cfg.smtp_user, cfg.smtp_password)
            server.sendmail(cfg.mail_from, cfg.mail_to, msg.as_string())
        return ChannelResult("email", True)
    except Exception as e:  # noqa: BLE001
        return ChannelResult("email", False, f"{type(e).__name__}: {e}")
