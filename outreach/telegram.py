"""Send your best job matches to Telegram.

Setup: create a bot with @BotFather, message it once, then put TELEGRAM_BOT_TOKEN and
TELEGRAM_CHAT_ID in .env. Sending never raises: failures are logged and return False,
so a Telegram problem can't break the pipeline.
"""
import html
import logging
from typing import Iterable, Optional

import httpx

from core.models import Job
from observability.logger import get_logger
import config


logger = get_logger(__name__)
# httpx logs each request URL at INFO, and the Telegram URL contains the bot token
logging.getLogger("httpx").setLevel(logging.WARNING)

TELEGRAM_API = "https://api.telegram.org"
MAX_MESSAGE_LENGTH = 4096  # Telegram's limit for one message
_TRUNCATION_NOTE = "\n\n… (message shortened)"


class TelegramNotifier:
    """Formats job matches and sends them through a Telegram bot."""

    def __init__(
        self,
        token: Optional[str] = None,
        chat_id: Optional[str] = None,
        timeout: float = 15.0,
    ):
        self.token = config.TELEGRAM_BOT_TOKEN if token is None else token
        self.chat_id = config.TELEGRAM_CHAT_ID if chat_id is None else chat_id
        self.timeout = timeout

    def is_configured(self) -> bool:
        """True only if both the bot token and the chat ID are set."""
        return bool(self.token and str(self.chat_id).strip())

    @staticmethod
    def format_matches(jobs: Iterable[Job], title: str = "Your top 3 jobs today") -> str:
        """Build the HTML message text. Pure function: no network calls."""
        jobs = list(jobs)
        if not jobs:
            return f"<b>{html.escape(title)}</b>\n\nNo new matches this time."

        parts = [f"<b>{html.escape(title)}</b>"]
        for i, job in enumerate(jobs, 1):
            lines = [
                f"{i}. <b>{html.escape(job.role)}</b> at {html.escape(job.company)} (score {job.score})"
            ]
            if job.location:
                lines.append(f"📍 {html.escape(job.location)}")
            if job.reason:
                lines.append(f"Why: {html.escape(job.reason)}")
            if job.job_url:
                url = html.escape(job.job_url, quote=True)
                lines.append(f'<a href="{url}">Open job posting</a>')
            parts.append("\n".join(lines))

        text = "\n\n".join(parts)
        return TelegramNotifier._truncate(text)

    @staticmethod
    def _truncate(text: str, limit: int = MAX_MESSAGE_LENGTH) -> str:
        """Cut to Telegram's limit without leaving a broken HTML tag or entity behind."""
        if len(text) <= limit:
            return text
        cut = text[: limit - len(_TRUNCATION_NOTE)]
        # Drop back to the last full line so no <b>/<a> tag or &amp; entity is cut in half
        if "\n" in cut:
            cut = cut[: cut.rfind("\n")]
        return cut.rstrip() + _TRUNCATION_NOTE

    def send(self, text: str) -> bool:
        """Send one HTML message. Returns True if Telegram accepted it."""
        if not self.is_configured():
            logger.warning("Telegram not configured: set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID in .env")
            return False

        url = f"{TELEGRAM_API}/bot{self.token}/sendMessage"
        payload = {
            "chat_id": self.chat_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        try:
            response = httpx.post(url, json=payload, timeout=self.timeout)
            data = response.json() if response.content else {}
            if response.status_code != 200 or not data.get("ok"):
                # Telegram explains the problem in "description" (bad token, chat not found, ...)
                logger.error(
                    f"Telegram send failed ({response.status_code}): "
                    f"{data.get('description', response.text[:200])}"
                )
                return False
            logger.info("Sent job matches to Telegram")
            return True
        except Exception as e:
            # Never let the token leak into logs through the request URL
            logger.error(f"Telegram send failed: {str(e).replace(self.token, '***')}")
            return False

    def send_matches(self, jobs: Iterable[Job], title: str = "Your top 3 jobs today") -> bool:
        """Format and send in one call."""
        return self.send(self.format_matches(jobs, title))
