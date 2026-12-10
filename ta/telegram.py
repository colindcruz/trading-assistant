"""
Telegram: alerts out, commands in. Plus the pure command parsing and the
tighten-vs-loosen classification behind the force guard.

Only messages from TELEGRAM_USER_ID are accepted as commands (the old monitor only
checked the chat id). The getUpdates offset is persisted by the caller so a restart
never replays old commands, which the old monitor did (offset started at 0).

Send shape copied from zerodha-pnl-monitor/with-websockets/pnl_monitor.py (send_telegram,
send_ntfy); the alert-storm guard from long_option_live.py (notify_with_cooldown).
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from urllib.parse import quote

import requests

log = logging.getLogger("ta.telegram")


@dataclass(frozen=True)
class Command:
    update_id: int
    text: str
    from_id: str
    chat_id: str


class Telegram:
    def __init__(self, bot_token: str, chat_id: str, user_id: str, ntfy_topic: str = "",
                 http=requests, timeout: float = 10.0):
        self.base = f"https://api.telegram.org/bot{bot_token}"
        self.chat_id = str(chat_id)
        self.user_id = str(user_id)
        self.ntfy_topic = ntfy_topic
        self.http = http
        self.timeout = timeout
        self.clock = time.monotonic
        self.blocked_until = 0.0     # Telegram said "Too Many Requests: retry after N": no calls till then

    # ---- rate limit: retrying during a 429 only extends it (2026-12-11: 561 refused sends in 40 min)
    def _blocked(self, what: str) -> bool:
        if self.clock() < self.blocked_until:
            log.warning("Telegram rate-limited for %.0fs more; dropped %s", self.blocked_until - self.clock(), what)
            return True
        return False

    def _note_limit(self, status: int, body: dict | None) -> None:
        if status == 429 or (body and body.get("error_code") == 429):
            retry = ((body or {}).get("parameters") or {}).get("retry_after") or 30
            self.blocked_until = self.clock() + float(retry)

    # ---- out
    def send(self, text: str) -> bool:
        if self._blocked("a message: " + text[:60].replace("\n", " ")):
            return False
        try:
            resp = self.http.post(f"{self.base}/sendMessage",
                                  data={"chat_id": self.chat_id, "text": text}, timeout=self.timeout)
            if not resp.ok:
                log.error("Telegram send failed: %s %s", resp.status_code, resp.text[:200])
                try:
                    self._note_limit(resp.status_code, resp.json())
                except Exception:  # noqa: BLE001
                    self._note_limit(resp.status_code, None)
                return False
            return True
        except Exception as exc:  # noqa: BLE001
            log.error("Telegram send error: %s", exc)
            return False

    def _call(self, method: str, payload: dict) -> dict | None:
        """One Bot API call; the decoded body, or None on a network error. Never raises."""
        if self._blocked(method):
            return None
        try:
            resp = self.http.post(f"{self.base}/{method}", json=payload, timeout=self.timeout)
            body = resp.json()
            self._note_limit(getattr(resp, "status_code", 200), body)
        except Exception as exc:  # noqa: BLE001
            log.error("Telegram %s error: %s", method, exc)
            return None
        if not body.get("ok"):
            log.warning("Telegram %s failed: %s", method, str(body.get("description"))[:200])
        return body

    def send_buttons(self, text: str, buttons: list[tuple[str, str]]) -> bool:
        """A message with one inline button per row: (label, command text sent back when pressed)."""
        body = self._call("sendMessage", {"chat_id": self.chat_id, "text": text, "reply_markup": {
            "inline_keyboard": [[{"text": label, "callback_data": data[:64]}] for label, data in buttons]}})
        return bool(body and body.get("ok"))

    def send_silent(self, text: str) -> int | None:
        """A message without a notification sound; its message_id, or None."""
        body = self._call("sendMessage", {"chat_id": self.chat_id, "text": text, "disable_notification": True})
        return int(body["result"]["message_id"]) if body and body.get("ok") else None

    def edit(self, message_id: int, text: str) -> str:
        """'ok', 'gone' (deleted or not editable: send a new one) or 'error' (try again later)."""
        body = self._call("editMessageText", {"chat_id": self.chat_id, "message_id": message_id, "text": text})
        if body is None:
            return "error"
        if body.get("ok"):
            return "ok"
        desc = str(body.get("description") or "").lower()
        if "not modified" in desc:
            return "ok"
        if "not found" in desc or "can't be edited" in desc:
            return "gone"
        return "error"

    def pin(self, message_id: int) -> bool:
        body = self._call("pinChatMessage", {"chat_id": self.chat_id, "message_id": message_id,
                                             "disable_notification": True})
        return bool(body and body.get("ok"))

    def unpin(self, message_id: int) -> None:
        self._call("unpinChatMessage", {"chat_id": self.chat_id, "message_id": message_id})

    def ntfy(self, title: str, body: str, priority: str = "default") -> None:
        if not self.ntfy_topic:
            return
        try:
            self.http.post(f"https://ntfy.sh/{self.ntfy_topic}", data=body.encode("utf-8"),
                           headers={"Title": quote(title), "Priority": priority}, timeout=self.timeout)
        except Exception as exc:  # noqa: BLE001
            log.error("ntfy send error: %s", exc)

    # ---- in
    def fetch_commands(self, offset: int, timeout: int = 20) -> tuple[list[Command], int]:
        """Long-poll getUpdates. Returns (commands from the authorised user, next offset).
        Messages from anyone else are dropped and logged. Never raises."""
        try:
            resp = self.http.get(f"{self.base}/getUpdates",
                                 params={"offset": offset, "timeout": timeout,
                                         "allowed_updates": '["message","callback_query"]'},
                                 timeout=timeout + 10)
            if not resp.ok:
                log.error("getUpdates failed: %s", resp.status_code)
                return [], offset
            updates = resp.json().get("result", [])
        except Exception as exc:  # noqa: BLE001
            log.error("getUpdates error: %s", exc)
            return [], offset
        out, next_offset = [], offset
        for u in updates:
            next_offset = max(next_offset, int(u.get("update_id", 0)) + 1)
            cb = u.get("callback_query")
            if cb:
                # a button press: its data is the command text (e.g. "/book 50 NFO:...:MIS")
                self._call("answerCallbackQuery", {"callback_query_id": cb.get("id")})
                msg = {"text": cb.get("data"), "from": cb.get("from"), "chat": (cb.get("message") or {}).get("chat")}
            else:
                msg = u.get("message") or {}
            text = (msg.get("text") or "").strip()
            from_id = str((msg.get("from") or {}).get("id", ""))
            chat_id = str((msg.get("chat") or {}).get("id", ""))
            if not text:
                continue
            if from_id != self.user_id or chat_id != self.chat_id:
                log.warning("Ignored command from user %s in chat %s: %r", from_id, chat_id, text[:40])
                continue
            out.append(Command(int(u.get("update_id", 0)), text, from_id, chat_id))
        return out, next_offset


class Notifier:
    """Alerts with mute and a per-kind repeat guard. URGENT alerts always go out."""

    def __init__(self, telegram: Telegram, is_muted, clock=time.time, repeat_seconds: float = 60.0):
        self.tg = telegram
        self.is_muted = is_muted
        self.clock = clock
        self.repeat_seconds = repeat_seconds
        self._last: dict[str, tuple[float, str]] = {}

    def alert(self, text: str, urgent: bool = False, kind: str | None = None,
              repeat_seconds: float | None = None, any_text: bool = False) -> None:
        """`repeat_seconds` overrides the default repeat guard for this kind (e.g. 15 min
        for a session problem that will not fix itself any faster). `any_text`: the guard
        holds whatever the text, for alerts whose text changes every time (a counter of
        seconds); otherwise only the same text is held back."""
        if kind:
            last = self._last.get(kind)
            now = self.clock()
            gap = self.repeat_seconds if repeat_seconds is None else repeat_seconds
            if last and (any_text or last[1] == text) and now - last[0] < gap:
                return
            self._last[kind] = (now, text)
        if self.is_muted() and not urgent:
            log.info("Muted alert: %s", text)
            return
        prefix = "\U0001f6a8 URGENT\n" if urgent else ""
        self.tg.send(prefix + text)
        if urgent:
            self.tg.ntfy("Trading Assistant", text, "urgent")


# ---------------------------------------------------------------- pure command logic

def parse_command(text: str) -> tuple[str, list[str]]:
    """'/set loss_limit 150000 force' -> ('set', ['loss_limit', '150000', 'force']).
    Lower-cases the command name only; arguments keep their case. A '@botname' suffix is dropped."""
    parts = text.strip().split()
    if not parts or not parts[0].startswith("/"):
        return "", []
    name = parts[0][1:].split("@", 1)[0].lower()
    return name, parts[1:]


# For each settable threshold: the direction of change that LOOSENS the rule.
# Loss figures are magnitudes (loss_limit 200000 means -2L).
LOOSEN_WHEN = {
    "loss_limit": "up",          # a bigger loss allowed
    "loss_warn1": "up",          # warned later
    "loss_warn2": "up",
    "lock_arm": "up",            # lock arms later
    "lock_floor": "down",        # less profit protected
    "trail_start": "up",         # trailing starts later
    "trail_distance": "up",      # more give-back allowed
    "max_trades": "up",          # more trades
    "cooldown_minutes": "down",  # shorter pause before re-entry
    "reentry_floor_step": "up",  # more locked profit risked per re-entry
    "nifty_max_lots": "up",      # bigger NIFTY positions allowed
}


def classify_change(name: str, old: float, new: float) -> str:
    """'tighten', 'loosen' or 'same'. Unknown names count as loosen (be safe)."""
    if name in ("max_trades", "nifty_max_lots"):   # 0 = no cap, i.e. unlimited
        old, new = (v if v > 0 else float("inf") for v in (old, new))
    if new == old:
        return "same"
    direction = LOOSEN_WHEN.get(name)
    if direction is None:
        return "loosen"
    went_up = new > old
    return "loosen" if (went_up and direction == "up") or (not went_up and direction == "down") else "tighten"
