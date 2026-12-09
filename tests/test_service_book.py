"""/book and the pinned live summary through the Service."""

from helpers import FakeBroker, NIFTY, NIFTY2, ist, make_settings
from test_service import advance, build
from test_service_stops import buy, start, tick

from ta.exit_engine import ExitEngine

NKEY = "NFO:NIFTY26N0525000CE:MIS"


def replies(tg):
    return "\n".join(tg.sent)


def test_book_half_in_live_sells_at_the_bid_and_keeps_the_stop(tmp_path):
    b = FakeBroker(bids={"NFO:NIFTY26N0525000CE": 229.0})
    svc, tg, b, holder, clock = start(tmp_path, b, live=True)
    buy(svc, b, NIFTY, 2600, 200.0)
    advance(svc, holder, clock)
    reply = svc.handle_command("/book 50", holder["now"])
    assert reply == "/book NIFTY26N0525000CE: selling 1300 of 2600 at the best bid."
    svc.sweep_thread.join(timeout=5)
    assert [(o["quantity"], o["price"], o["order_type"]) for o in b.placed] == [(1300, 229.0, "LIMIT")]
    assert b.placed[0]["tag"].startswith("TAB")
    assert "/book NIFTY26N0525000CE: sold 1300 @ 229, P&L +₹37,700 (vs avg 200); left 1300, stop 180 (initial)" \
        in replies(tg)
    assert svc.state.stops[NKEY]["ladders"]["v1"]["stop"] == 180.0     # the stop level stays


def test_book_leaves_resting_sells_alone_and_never_oversells(tmp_path):
    svc, tg, b, holder, clock = start(tmp_path, live=True)
    buy(svc, b, NIFTY, 2600, 200.0)
    tp = b.add_resting_order(NIFTY, order_type="LIMIT", qty=1950)     # your take-profit
    advance(svc, holder, clock)
    reply = svc.handle_command("/book 100", holder["now"])
    assert "selling 650 of 2600" in reply and "1950 already in resting sell orders" in reply
    svc.sweep_thread.join(timeout=5)
    assert sum(o["quantity"] for o in b.placed) == 650
    assert tp not in b.cancelled


def test_book_asks_which_position_and_the_button_books_it(tmp_path):
    svc, tg, b, holder, clock = start(tmp_path, live=True)
    buy(svc, b, NIFTY, 2600, 200.0)
    buy(svc, b, NIFTY2, 1300, 50.0, oid="buy2")
    advance(svc, holder, clock)
    assert svc.handle_command("/book 50", holder["now"]) == ""
    text, buttons = tg.buttons[-1]
    assert text == "/book 50: which position?"
    assert buttons[1] == ("NIFTY26N0524800PE x1300", "/book 50 NFO:NIFTY26N0524800PE:MIS")
    assert "selling 650 of 1300" in svc.handle_command(buttons[1][1], holder["now"])
    svc.sweep_thread.join(timeout=5)
    assert {o["tradingsymbol"] for o in b.placed} == {"NIFTY26N0524800PE"}


def test_book_unfilled_is_repriced_three_times_then_cancelled(tmp_path):
    b = FakeBroker(fill_mode="never", bids={"NFO:NIFTY26N0525000CE": 200.0})
    svc, tg, b, holder, clock = start(tmp_path, b, live=True)
    buy(svc, b, NIFTY, 2600, 200.0)
    advance(svc, holder, clock)
    svc.handle_command("/book 1300", holder["now"])
    svc.sweep_thread.join(timeout=5)
    assert [p for _, p in b.modified] == [190.0, 185.0, 180.0]
    assert b.cancelled == [b.placed[0]["order_id"]]
    assert "nothing sold of 1300; left 2600" in replies(tg) and "Unfilled after the re-prices, cancelled" in replies(tg)


def test_book_in_dry_run_is_simulated(tmp_path):
    svc, tg, b, holder, clock = start(tmp_path)
    buy(svc, b, NIFTY, 2600, 200.0)
    advance(svc, holder, clock)
    assert svc.handle_command("/book 50", holder["now"]).startswith("DRY RUN /book")
    svc.sweep_thread.join(timeout=5)
    assert not b.placed
    assert "DRY RUN /book NIFTY26N0525000CE: sold 1300" in replies(tg) and "left 2600" in replies(tg)
    assert any(o.get("order_id", "").startswith("DRY") for o in svc.state.orders)


def test_book_with_only_some_rules_live_is_refused(tmp_path):
    svc, tg, b, holder, clock = build(tmp_path, now=ist(2026, 11, 2, 9, 5))
    svc.tick()
    svc.handle_command("/live lock", holder["now"])
    holder["now"] = ist(2026, 11, 2, 10, 0)
    buy(svc, b, NIFTY, 2600, 200.0)
    advance(svc, holder, clock)
    assert svc.handle_command("/book 50", holder["now"]) == "Not sent: only lock is live. Sell in Kite yourself."


def test_book_refusals(tmp_path):
    svc, tg, b, holder, clock = start(tmp_path, live=True)
    assert svc.handle_command("/book 50", holder["now"]) == "No open position to book."
    buy(svc, b, NIFTY, 2600, 200.0)
    advance(svc, holder, clock)
    assert svc.handle_command("/book", holder["now"]).startswith("Usage")
    assert "No single open position matches FOO" in svc.handle_command("/book 50 FOO", holder["now"])
    svc.handle_command("/kill", holder["now"])
    assert svc.handle_command("/book 50", holder["now"]).startswith("KILLED")
    assert not b.placed


def test_book_gives_way_when_told_to(tmp_path):
    """The stop was hit (or an exit needs the sweep): the /book order is cancelled at the next check."""
    b = FakeBroker(fill_mode="never")
    b.add_position(NIFTY, 2600, 200.0)
    from helpers import Clock, INSTRUMENT_ROWS
    from ta.exit_logic import build_instrument_index
    clock = Clock()
    eng = ExitEngine(b, make_settings(), build_instrument_index(INSTRUMENT_ROWS), lambda *a, **k: None, lambda e: None,
                     clock=clock, sleep=clock.sleep, now_fn=lambda: ist(2026, 11, 2, 10, 0))
    r = eng.book(NKEY, 1300, should_abort=lambda: "its stop was hit")
    assert r.aborted == "its stop was hit" and b.cancelled == [b.placed[0]["order_id"]] and not b.modified


def test_exit_refused_during_a_book_asks_the_book_to_stop(tmp_path):
    svc, tg, b, holder, clock = start(tmp_path, live=True)
    svc.sweep_reason = "book"
    svc.sweep_thread = type("Alive", (), {"is_alive": lambda self: True})()
    assert svc._start_sweep(lambda: None, "loss limit") is False
    assert svc._book_abort(NKEY) == "loss limit needs the exit"


# ---------------------------------------------------------------- pinned summary

def test_summary_is_pinned_then_edited(tmp_path):
    svc, tg, b, holder, clock = start(tmp_path)
    buy(svc, b, NIFTY, 2600, 200.0)
    advance(svc, holder, clock)
    (mid, text), = tg.messages.items()
    assert tg.pins == [("pin", mid)] and svc.store.pinned == {"date": "2026-11-02", "id": mid}
    assert "NIFTY26N0525000CE x2600 @ 200 | LTP 200 (+₹0) | stop 180 initial" in text
    assert text.startswith("LIVE SUMMARY DRYRUN") and "updated 10:00:02" in text
    tick(svc, NIFTY, 212.0)
    advance(svc, holder, clock, seconds=1.0)               # a change goes out at once
    assert "LTP 212 (+₹31,200)" in tg.messages[mid]
    advance(svc, holder, clock, seconds=1.0)               # no change, under 5 s: not edited
    assert "updated 10:00:03" in tg.messages[mid]
    advance(svc, holder, clock, seconds=5.0)               # 5 s: edited for the time
    assert "updated 10:00:09" in tg.messages[mid] and len(tg.messages) == 1


def test_summary_survives_a_restart_and_a_deleted_message(tmp_path):
    svc, tg, b, holder, clock = start(tmp_path)
    advance(svc, holder, clock)
    mid = svc.store.pinned["id"]
    svc2, tg2, _, holder2, clock2 = build(tmp_path, b, now=ist(2026, 11, 2, 10, 5))
    svc2.tick()
    assert tg2.messages[mid].startswith("LIVE SUMMARY") and not tg2.__dict__.get("pins")   # same message, edited
    tg2.edit_result = "gone"
    clock2.t += 10
    holder2["now"] = ist(2026, 11, 2, 10, 6)
    svc2.tick()
    assert tg2.pins == [("pin", svc2.store.pinned["id"])] and svc2.store.pinned["id"] != mid


def test_summary_new_day_unpins_yesterday(tmp_path):
    svc, tg, b, holder, clock = start(tmp_path)
    advance(svc, holder, clock)
    old = svc.store.pinned["id"]
    holder["now"] = ist(2026, 11, 3, 9, 20)
    advance(svc, holder, clock)
    assert ("unpin", old) in tg.pins and svc.store.pinned["date"] == "2026-11-03"


def test_summary_last_edit_after_the_close(tmp_path):
    svc, tg, b, holder, clock = start(tmp_path)
    advance(svc, holder, clock)
    holder["now"] = ist(2026, 11, 2, 15, 45)
    advance(svc, holder, clock)
    mid = svc.store.pinned["id"]
    assert "(market closed)" in tg.messages[mid]
    final = tg.messages[mid]
    advance(svc, holder, clock, seconds=10.0)
    assert tg.messages[mid] == final                         # no more edits


def test_summary_off(tmp_path):
    svc, tg, b, holder, clock = start(tmp_path, pinned_summary_seconds=0)
    advance(svc, holder, clock)
    assert not tg.__dict__.get("messages")


def test_book_is_allowed_in_lockout_and_cool_down(tmp_path):
    """Spec: booking only reduces a position, so it is allowed during lockout and cool-down.
    (The position is the trader's here, e.g. the exit was paused, so the lockout poll leaves it.)"""
    from datetime import timedelta
    for blocked in ("lockout", "cool-down"):
        b = FakeBroker(bids={"NFO:NIFTY26N0525000CE": 229.0})
        svc, tg, b, holder, clock = start(tmp_path / blocked, b, live=True)
        buy(svc, b, NIFTY, 2600, 200.0)
        advance(svc, holder, clock)
        st = svc.state
        if blocked == "lockout":
            st.lockout, st.lockout_reason = True, "loss limit"
        else:
            st.cooldown_until = holder["now"] + timedelta(minutes=3)
        svc.allowed_keys.add(NKEY)
        assert st.blocked_reason(holder["now"], svc.s.no_new_time)
        reply = svc.handle_command("/book 50", holder["now"])
        assert reply.startswith("/book NIFTY26N0525000CE: selling 1300 of 2600"), (blocked, reply)
        svc.sweep_thread.join(timeout=5)
        assert sum(o["quantity"] for o in b.placed) == 1300, blocked
