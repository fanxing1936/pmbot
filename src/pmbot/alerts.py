"""通知：始终写日志；如果开启 Telegram 并配置了 .env，就同时推送到你自己的机器人。"""
from __future__ import annotations

import logging
import os

import httpx

log = logging.getLogger("pmbot.alert")


class Alerter:
    def __init__(self, telegram: bool):
        from .config import load_env as load_dotenv

        load_dotenv()
        self.token = os.environ.get("TELEGRAM_BOT_TOKEN") if telegram else None
        self.chat = os.environ.get("TELEGRAM_CHAT_ID") if telegram else None
        if telegram and not (self.token and self.chat):
            log.warning("已开启 Telegram 通知，但 .env 里缺少 TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID")

    def __call__(self, msg: str) -> None:
        log.info("📣 %s", msg)
        if self.token and self.chat:
            try:
                httpx.post(f"https://api.telegram.org/bot{self.token}/sendMessage",
                           json={"chat_id": self.chat, "text": msg}, timeout=10)
            except httpx.HTTPError as e:
                log.warning("Telegram 发送失败：%s", e)
