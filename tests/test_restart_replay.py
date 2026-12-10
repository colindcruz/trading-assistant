"""A restart replays the day's fills: judged ones stay silent, missed ones are judged at
their own fill time (2026-12-10: an after-hours restart flagged the whole day's buys as
'new position during lockout')."""
from datetime import timedelta

from helpers import FakeBroker, NIFTY, ist
from test_service import advance, build, order_update


def trade(tid, qty, price, at, side="BUY", oid=None):
    return {"trade_id": tid, "order_id": oid or f"o{tid}", "exchange": "NFO", "tradingsymbol": NIFTY["tradingsymbol"],
            "product": "MIS", "transaction_type": side, "quantity": qty, "average_price": price,
            "fill_timestamp": at.strftime("%Y-%m-%d %H:%M:%S")}


def persist(svc, clock):
    svc.dirty = True
    clock.t += 10
    svc._persist()


def squareoffs(tg):
    return [t for t in tg.sent if "squaring off" in t or "square-off" in t]


def test_after_hours_restart_is_silent(tmp_path):
    b = FakeBroker()
    svc, tg, _, holder, clock = build(tmp_path, b, now=ist(2026, 11, 2, 10, 0))
    svc.tick()
    svc.on_order_update(order_update(NIFTY, 65, 100.0, oid="o1"))
    b.trades_rows.append(trade("T1", 65, 100.0, ist(2026, 11, 2, 10, 0), oid="o1"))
    advance(svc, holder, clock)
    svc.on_order_update(order_update(NIFTY, 65, 110.0, side="SELL", oid="o2"))
    b.trades_rows.append(trade("T2", 65, 110.0, ist(2026, 11, 2, 10, 5), side="SELL", oid="o2"))
    advance(svc, holder, clock)
    voids = list(svc.state.void_trades)
    persist(svc, clock)

    svc2, tg2, _, holder2, clock2 = build(tmp_path, b, now=ist(2026, 11, 2, 21, 0))
    svc2.tick()
    advance(svc2, holder2, clock2)
    assert squareoffs(tg2) == [] and svc2.state.void_trades == voids
    assert svc2.ledger.trades_opened == 1


def test_restart_in_a_cool_down_keeps_an_earlier_position(tmp_path):
    b = FakeBroker()
    svc, tg, _, holder, clock = build(tmp_path, b, now=ist(2026, 11, 2, 10, 0))
    svc.tick()
    svc.on_order_update(order_update(NIFTY, 65, 100.0, oid="o1"))
    b.trades_rows.append(trade("T1", 65, 100.0, ist(2026, 11, 2, 10, 0), oid="o1"))
    b.add_position(NIFTY, 65, 100.0, last_price=101.0)
    advance(svc, holder, clock)
    svc.allowed_keys = set()
    svc.state.cooldown_until = ist(2026, 11, 2, 10, 30)    # a cool-down started after the buy
    persist(svc, clock)

    svc2, tg2, _, holder2, clock2 = build(tmp_path, b, now=ist(2026, 11, 2, 10, 20))
    svc2.tick()
    assert not any("during cool-down" in t and "squaring off" in t for t in tg2.sent)
    assert svc2.state.void_trades == []


def test_a_fill_missed_while_down_is_judged_at_its_own_time(tmp_path):
    b = FakeBroker()
    svc, tg, _, holder, clock = build(tmp_path, b, now=ist(2026, 11, 2, 15, 0))
    svc.tick()
    persist(svc, clock)
    # down from 15:00; a buy at 15:05 (allowed) and one at 15:12 (after the 15:10 cut-off)
    b.trades_rows.append(trade("T1", 65, 100.0, ist(2026, 11, 2, 15, 5)))
    b.trades_rows.append(trade("T2", 65, 101.0, ist(2026, 11, 2, 15, 12)))
    svc2, tg2, _, holder2, clock2 = build(tmp_path, b, now=ist(2026, 11, 2, 15, 20))
    svc2.tick()
    blocked = [t for t in tg2.sent if "during after the cut-off" in t]
    assert len(blocked) == 1 and "x65" in blocked[0] and "Added" in blocked[0]


def test_judged_upto_moves_with_live_fills(tmp_path):
    b = FakeBroker()
    svc, tg, _, holder, clock = build(tmp_path, b, now=ist(2026, 11, 2, 10, 0))
    svc.tick()
    b.trades_rows.append(trade("T1", 65, 100.0, ist(2026, 11, 2, 10, 0)))
    advance(svc, holder, clock, seconds=61)
    assert svc.state.judged_upto.startswith("2026-11-02T10:00:00")


def test_a_missed_fill_from_before_a_lockout_is_not_squared_off(tmp_path):
    b = FakeBroker()
    svc, tg, _, holder, clock = build(tmp_path, b, now=ist(2026, 11, 2, 11, 0))
    svc.tick()
    svc.handle_command("/exitall", holder["now"])           # lockout from 11:00
    persist(svc, clock)
    b.trades_rows.append(trade("T1", 65, 100.0, ist(2026, 11, 2, 10, 55)))   # missed, made before it
    b.trades_rows.append(trade("T2", 65, 100.0, ist(2026, 11, 2, 11, 5)))    # missed, made during it
    svc2, tg2, _, holder2, clock2 = build(tmp_path, b, now=ist(2026, 11, 2, 11, 10))
    svc2.tick()
    blocked = [t for t in tg2.sent if "during lockout" in t]
    assert len(blocked) == 1 and "Added" in blocked[0]


def test_a_day_saved_before_this_change_replays_silently(tmp_path):
    import json
    b = FakeBroker()
    svc, tg, _, holder, clock = build(tmp_path, b, now=ist(2026, 11, 2, 15, 0))
    svc.tick()
    b.trades_rows.append(trade("T1", 65, 100.0, ist(2026, 11, 2, 15, 12)))
    advance(svc, holder, clock, seconds=61)
    persist(svc, clock)
    dropped = 0
    for p in tmp_path.rglob("*.json"):                      # drop the new field, as an older record would
        d = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(d, dict) and "judged_upto" in d:
            d.pop("judged_upto"); p.write_text(json.dumps(d), encoding="utf-8"); dropped += 1
    assert dropped == 1
    svc2, tg2, _, holder2, clock2 = build(tmp_path, b, now=ist(2026, 11, 2, 21, 0))
    svc2.tick()
    assert squareoffs(tg2) == []
