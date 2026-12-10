"""2026-12-11: 'No ticks for Ns' went out every 2 s (its text changes, so the repeat guard
never held it) and every send during Telegram's 429 extended the block."""
from ta.telegram import Notifier, Telegram


class Resp:
    def __init__(self, status, body):
        self.status_code, self._body, self.ok = status, body, status == 200
        self.text = str(body)

    def json(self):
        return self._body


class Http:
    def __init__(self, status=200, body=None):
        self.calls, self.status, self.body = 0, status, body or {"ok": True, "result": {"message_id": 1}}

    def post(self, *a, **k):
        self.calls += 1
        return Resp(self.status, self.body)


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def test_a_429_stops_calls_until_retry_after():
    http = Http(429, {"ok": False, "error_code": 429, "parameters": {"retry_after": 175}})
    tg = Telegram("b", "c", "u", http=http)
    clock = Clock(); tg.clock = clock
    assert tg.send("one") is False and http.calls == 1
    for _ in range(50):
        clock.t += 2
        tg.send("again")
        tg.edit(1, "pinned")
    assert http.calls == 1                         # nothing sent while blocked (100 s < 175 s)
    clock.t += 80
    http.status, http.body = 200, {"ok": True, "result": {"message_id": 2}}
    assert tg.send("after") is True and http.calls == 2


def test_heartbeat_with_a_changing_count_is_held_back():
    sent = []
    tg = type("T", (), {"send": lambda self, t: sent.append(t), "ntfy": lambda self, *a: None})()
    clock = Clock()
    n = Notifier(tg, lambda: False, clock=clock)
    for s in range(0, 600, 2):
        clock.t = 1000 + s
        n.alert(f"No ticks for {14000 + s}s with positions open.", urgent=True, kind="heartbeat",
                repeat_seconds=300, any_text=True)
    assert len(sent) == 2                          # at 0 s and at 300 s


def test_different_texts_of_other_kinds_still_go_out():
    sent = []
    tg = type("T", (), {"send": lambda self, t: sent.append(t), "ntfy": lambda self, *a: None})()
    n = Notifier(tg, lambda: False, clock=Clock())
    n.alert("Added A x65", kind="BLOCKED_SQUAREOFF")
    n.alert("Added B x65", kind="BLOCKED_SQUAREOFF")
    assert len(sent) == 2
