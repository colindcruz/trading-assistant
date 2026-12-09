"""NIFTY lot cap (decided 2026-12-09): at most `nifty_max_lots` lots per NIFTY contract;
only the excess is squared off. `/set nifty_max_lots N` changes it for the day, and
`/live lotcap` makes it real on its own.

The rule on a fill only detects (LOT_CAP_OVER); the positions poll is the one place that
sells, from Kite's positions less our pending sells."""

from dataclasses import replace

from ta.config import RulePercents, Thresholds
from ta.ledger import Fill, LedgerEvent
from ta.rules import DayState, LotCapInput, on_ledger_event
from ta.service import LIVE_RULE_NAMES, Service
from ta.telegram import classify_change
from helpers import RULE_TEST_PERCENTS, FakeBroker, NIFTY, ist, thresholds
from test_service import advance, build as build_service
from test_service_stops import buy

NO_NEW = (15, 10)
LOT = 65
NOW = ist(2026, 11, 2, 10, 0)


CAP30 = replace(RULE_TEST_PERCENTS, nifty_max_lots=30)


def build(tmp_path, b=None, **kw):
    return build_service(tmp_path, b, percents=CAP30, **kw)


def state(**th):
    st = DayState(date="2026-11-02", thresholds=thresholds(percents=CAP30))
    for k, v in th.items():
        setattr(st.thresholds, k, v)
    return st


def event(kind="TRADE_OPENED", qty=LOT, sym="NIFTY26N0525000CE", product="MIS", trade_no=1):
    fill = Fill("f1", "o1", "NFO", sym, product, "BUY", qty, 100.0, NOW)
    return LedgerEvent(kind, fill.key, trade_no, fill)


def lot(instrument_qty, key_qty=None, index="NIFTY", lot_size=LOT):
    return LotCapInput(index, lot_size, instrument_qty, instrument_qty if key_qty is None else key_qty)


def caps(events):
    return [e for e in events if e.kind == "LOT_CAP_OVER"]


# ---------------------------------------------------------------- the pure rule

def test_default_cap_is_30_lots():
    assert RulePercents().nifty_max_lots == 30
    assert thresholds(percents=RulePercents()).nifty_max_lots == 30


def test_at_the_cap_nothing_is_squared_off():
    assert caps(on_ledger_event(state(), event(qty=30 * LOT), NOW, 1, NO_NEW, lot(30 * LOT))) == []


def test_one_fill_over_the_cap_squares_off_only_the_excess():
    [e] = caps(on_ledger_event(state(), event(qty=35 * LOT), NOW, 1, NO_NEW, lot(35 * LOT)))
    assert e.reason == "lot cap" and e.square_off is None      # detection only: the poll sells
    assert "35 lots open, cap 30" in e.message and f"excess {5 * LOT}" in e.message


def test_an_add_that_crosses_the_cap_squares_off_the_excess():
    [e] = caps(on_ledger_event(state(), event("POSITION_INCREASED", qty=5 * LOT), NOW, 1, NO_NEW, lot(33 * LOT)))
    assert f"excess {3 * LOT}" in e.message


def test_the_trade_is_still_announced():
    kinds = [e.kind for e in on_ledger_event(state(), event(qty=35 * LOT), NOW, 1, NO_NEW, lot(35 * LOT))]
    assert kinds == ["TRADE_OPENED", "LOT_CAP_OVER"]


def test_both_products_of_one_contract_count_but_only_the_fill_key_is_sold():
    # 20 lots NRML already held, 15 lots MIS bought: 35 in the contract, 5 over, sold from MIS
    [e] = caps(on_ledger_event(state(), event(qty=15 * LOT), NOW, 1, NO_NEW, lot(35 * LOT, key_qty=15 * LOT)))
    assert f"excess {5 * LOT}" in e.message


def test_sensex_is_not_capped():
    ev = event(qty=60 * 20, sym="SENSEX26N0682000CE")
    assert caps(on_ledger_event(state(), ev, NOW, 1, NO_NEW, lot(60 * 20, index="SENSEX", lot_size=20))) == []


def test_zero_means_no_cap():
    assert caps(on_ledger_event(state(nifty_max_lots=0), event(qty=99 * LOT), NOW, 1, NO_NEW, lot(99 * LOT))) == []


def test_set_value_applies_immediately():
    st = state(nifty_max_lots=40)
    assert caps(on_ledger_event(st, event(qty=35 * LOT), NOW, 1, NO_NEW, lot(35 * LOT))) == []
    st.thresholds.nifty_max_lots = 20
    [e] = caps(on_ledger_event(st, event("POSITION_INCREASED", qty=LOT), NOW, 1, NO_NEW, lot(35 * LOT)))
    assert f"excess {15 * LOT}" in e.message


def test_lockout_square_off_wins_and_the_cap_never_sells_the_same_lots_twice():
    st = state()
    st.lockout, st.lockout_reason = True, "loss limit"
    events = on_ledger_event(st, event(qty=35 * LOT), NOW, 1, NO_NEW, lot(35 * LOT))
    assert [e.kind for e in events] == ["BLOCKED_SQUAREOFF"]


def test_reductions_and_unknown_contracts_do_nothing():
    assert caps(on_ledger_event(state(), event("POSITION_REDUCED"), NOW, 1, NO_NEW, lot(35 * LOT))) == []
    assert caps(on_ledger_event(state(), event(qty=35 * LOT), NOW, 1, NO_NEW, None)) == []


# ---------------------------------------------------------------- /set and saved days

def test_raising_the_cap_loosens_lowering_tightens():
    assert classify_change("nifty_max_lots", 30, 40) == "loosen"
    assert classify_change("nifty_max_lots", 30, 20) == "tighten"
    assert classify_change("nifty_max_lots", 30, 0) == "loosen"     # 0 = no cap
    assert classify_change("nifty_max_lots", 0, 30) == "tighten"


def test_day_saved_before_the_cap_existed_still_loads():
    d = thresholds(percents=CAP30).to_dict()
    d.pop("nifty_max_lots")
    assert Thresholds.from_dict(d).nifty_max_lots == 30


def test_set_command_changes_the_cap_and_raising_it_in_market_hours_needs_force(tmp_path):
    svc, tg, b, holder, clock = build(tmp_path, now=ist(2026, 11, 2, 10, 0))
    svc.tick()
    assert "nifty_max_lots = 30" in svc.handle_command("/set", holder["now"])
    assert "Refused" in svc.handle_command("/set nifty_max_lots 40", holder["now"])
    assert svc.state.thresholds.nifty_max_lots == 30
    assert "LOOSEN" not in svc.handle_command("/set nifty_max_lots 25", holder["now"])
    assert svc.state.thresholds.nifty_max_lots == 25
    svc.handle_command("/set nifty_max_lots 40 force", holder["now"])
    assert svc.state.thresholds.nifty_max_lots == 40 and isinstance(svc.state.thresholds.nifty_max_lots, int)


# ---------------------------------------------------------------- through the service

def test_lotcap_is_a_live_rule_name():
    assert "lotcap" in LIVE_RULE_NAMES
    assert Service.rule_of("lot cap") == "lotcap"


def live_lotcap(tmp_path, b, **kw):
    svc, tg, _, holder, clock = build(tmp_path, b, now=ist(2026, 11, 2, 9, 5), **kw)
    svc.tick()
    assert "LIVE: lotcap" in svc.handle_command("/live lotcap", holder["now"])
    holder["now"] = ist(2026, 11, 2, 10, 0)
    return svc, tg, holder, clock


def sold(b):
    return sum(o["quantity"] for o in b.placed)


def test_live_lotcap_sells_exactly_the_excess_once(tmp_path):
    b = FakeBroker(bids={"NFO:NIFTY26N0525000CE": 99.0})
    svc, tg, holder, clock = live_lotcap(tmp_path, b)
    buy(svc, b, NIFTY, 35 * LOT, 100.0)
    advance(svc, holder, clock, ticks=5)
    assert sold(b) == 5 * LOT                                   # once, not per fill and per poll
    assert all(o["tradingsymbol"] == NIFTY["tradingsymbol"] for o in b.placed)
    assert b.positions[0]["quantity"] == 30 * LOT
    assert any("NIFTY LOT CAP" in t and "Selling the excess" in t for t in tg.sent)


def test_our_own_pending_sell_is_not_sold_again(tmp_path):
    b = FakeBroker(bids={"NFO:NIFTY26N0525000CE": 99.0}, fill_mode="never")   # our sells stay resting
    svc, tg, holder, clock = live_lotcap(tmp_path, b)
    buy(svc, b, NIFTY, 35 * LOT, 100.0)
    advance(svc, holder, clock, ticks=6)
    assert sold(b) == 5 * LOT


def test_missed_fill_is_caught_by_the_poll(tmp_path):
    b = FakeBroker(bids={"NFO:NIFTY26N0525000CE": 99.0})
    svc, tg, holder, clock = live_lotcap(tmp_path, b)
    b.add_position(NIFTY, 33 * LOT, 100.0)                     # bought, but no order update reached us
    advance(svc, holder, clock, ticks=3)
    assert sold(b) == 3 * LOT


def test_lowering_the_cap_squares_off_what_is_now_over_it(tmp_path):
    b = FakeBroker(bids={"NFO:NIFTY26N0525000CE": 99.0})
    svc, tg, holder, clock = live_lotcap(tmp_path, b)
    buy(svc, b, NIFTY, 30 * LOT, 100.0)
    advance(svc, holder, clock, ticks=2)
    assert sold(b) == 0
    svc.handle_command("/set nifty_max_lots 25", holder["now"])
    advance(svc, holder, clock, ticks=3)
    assert sold(b) == 5 * LOT


def test_both_products_count_and_the_larger_row_is_sold(tmp_path):
    b = FakeBroker(bids={"NFO:NIFTY26N0525000CE": 99.0})
    svc, tg, holder, clock = live_lotcap(tmp_path, b)
    b.add_position(NIFTY, 12 * LOT, 100.0, product="NRML")
    buy(svc, b, NIFTY, 20 * LOT, 100.0)                         # MIS: 32 lots in the contract
    advance(svc, holder, clock, ticks=3)
    assert sold(b) == 2 * LOT and {o["product"] for o in b.placed} == {"MIS"}


def test_sensex_is_never_capped_by_the_poll(tmp_path):
    from helpers import SENSEX
    b = FakeBroker(bids={"BFO:SENSEX26N0682000CE": 99.0})
    svc, tg, holder, clock = live_lotcap(tmp_path, b)
    buy(svc, b, SENSEX, 80 * 20, 100.0)
    advance(svc, holder, clock, ticks=3)
    assert sold(b) == 0


def test_dry_run_simulates_once_and_leaves_the_position(tmp_path):
    b = FakeBroker(bids={"NFO:NIFTY26N0525000CE": 99.0})
    svc, tg, _, holder, clock = build(tmp_path, b, now=ist(2026, 11, 2, 10, 0))
    svc.tick()
    buy(svc, b, NIFTY, 35 * LOT, 100.0)
    advance(svc, holder, clock, ticks=5)
    assert b.placed == [] and b.positions[0]["quantity"] == 35 * LOT     # nothing real
    alerts = [t for t in tg.sent if "NIFTY LOT CAP" in t]
    assert len(alerts) == 1 and "DRY RUN" in alerts[0]                     # told once, not every poll
    dry = [o for o in svc.state.orders if o["action"] == "place"]
    assert sum(o["qty"] for o in dry) == 5 * LOT


def test_other_live_rules_only_alert_once_for_the_cap(tmp_path):
    b = FakeBroker(bids={"NFO:NIFTY26N0525000CE": 99.0})
    svc, tg, _, holder, clock = build(tmp_path, b, now=ist(2026, 11, 2, 9, 5))
    svc.tick()
    svc.handle_command("/live lock", holder["now"])
    holder["now"] = ist(2026, 11, 2, 10, 0)
    buy(svc, b, NIFTY, 35 * LOT, 100.0)
    advance(svc, holder, clock, ticks=4)
    assert b.placed == []
    alerts = [t for t in tg.sent if "NIFTY LOT CAP" in t]
    assert len(alerts) == 1 and "only lock is live" in alerts[0]


def test_pause_squareoff_also_pauses_the_cap(tmp_path):
    b = FakeBroker(bids={"NFO:NIFTY26N0525000CE": 99.0})
    svc, tg, holder, clock = live_lotcap(tmp_path, b)
    assert "over the cap" in svc.handle_command("/pause_squareoff", holder["now"])
    buy(svc, b, NIFTY, 35 * LOT, 100.0)
    advance(svc, holder, clock, ticks=3)
    assert b.placed == []
    svc.handle_command("/resume_squareoff", holder["now"])
    advance(svc, holder, clock, ticks=3)
    assert sold(b) == 5 * LOT


def test_a_resting_book_sell_counts_so_the_cap_does_not_sell_the_same_lots(tmp_path):
    # 35 lots held while a /book sell of 5 lots (tag TAB..., our prefix) is still resting:
    # that already covers the excess, so the cap sells nothing on top of it.
    b = FakeBroker(bids={"NFO:NIFTY26N0525000CE": 99.0})
    svc, tg, holder, clock = live_lotcap(tmp_path, b)
    b.add_position(NIFTY, 35 * LOT, 100.0)
    b.add_resting_order(NIFTY, order_type="LIMIT", transaction="SELL", qty=5 * LOT, tag="TAB10000001")
    advance(svc, holder, clock, ticks=3)
    assert b.placed == []
    # someone else's resting sell (no TA tag) does not count: the cap still sells the excess
    b2 = FakeBroker(bids={"NFO:NIFTY26N0525000CE": 99.0})
    svc2, tg2, holder2, clock2 = live_lotcap(tmp_path / "other", b2)
    b2.add_position(NIFTY, 35 * LOT, 100.0)
    b2.add_resting_order(NIFTY, order_type="SL", transaction="SELL", qty=35 * LOT, tag=None)
    advance(svc2, holder2, clock2, ticks=3)
    assert sold(b2) == 5 * LOT


# ---- the cap keeps your stop and other orders, cut down to the lots left (2026-12-09)
def over_cap_with(tmp_path, orders, **broker_kw):
    """35 lots held (cap 30) with these resting orders [(order_type, lots)]; lot cap live."""
    b = FakeBroker(bids={"NFO:NIFTY26N0525000CE": 99.0})
    for k, v in broker_kw.items():
        setattr(b, k, v)
    svc, tg, holder, clock = live_lotcap(tmp_path, b)
    b.add_position(NIFTY, 35 * LOT, 100.0)
    ids = [b.add_resting_order(NIFTY, order_type=t, transaction="SELL", qty=n * LOT) for t, n in orders]
    advance(svc, holder, clock, ticks=3)
    if svc.sweep_thread:
        svc.sweep_thread.join(timeout=5)
    return b, ids, tg


def pending(b, oid):
    return b._orders[oid]["pending_quantity"] if b._orders[oid]["status"] != "CANCELLED" else 0


def test_cap_keeps_a_full_size_stop_cut_to_the_lots_left(tmp_path):
    b, (sl,), tg = over_cap_with(tmp_path, [("SL", 35)])
    assert sold(b) == 5 * LOT
    assert sl not in b.cancelled and pending(b, sl) == 30 * LOT      # the stop still covers all 30
    assert b.positions[0]["quantity"] == 30 * LOT


def test_cap_cuts_take_profits_before_the_stop(tmp_path):
    b, (tp, sl), _ = over_cap_with(tmp_path, [("LIMIT", 10), ("SL", 35)])
    assert sold(b) == 5 * LOT
    assert tp in b.cancelled                      # 10 lots cut to nothing: cancelled
    assert pending(b, sl) == 30 * LOT             # then the stop cut by 5
    assert pending(b, tp) + pending(b, sl) <= b.positions[0]["quantity"]


def test_cap_leaves_a_smaller_stop_alone(tmp_path):
    b, (sl,), _ = over_cap_with(tmp_path, [("SL", 20)])
    assert sold(b) == 5 * LOT
    assert b.resized == [] and b.cancelled == [] and pending(b, sl) == 20 * LOT


def test_cap_cancels_instead_when_kite_refuses_the_cut(tmp_path):
    b, (sl,), _ = over_cap_with(tmp_path, [("SL", 35)], modify_fails=True)
    assert sl in b.cancelled and sold(b) == 5 * LOT          # the cap still happens


def test_cap_cancels_instead_when_the_cut_is_not_confirmed(tmp_path):
    b, (sl,), _ = over_cap_with(tmp_path, [("SL", 35)], ignore_modify=True)
    assert b.resized and sl in b.cancelled and sold(b) == 5 * LOT


def test_cap_in_dry_run_touches_no_real_order(tmp_path):
    b = FakeBroker(bids={"NFO:NIFTY26N0525000CE": 99.0})
    svc, tg, _, holder, clock = build(tmp_path, b, now=ist(2026, 11, 2, 10, 0))
    b.add_position(NIFTY, 35 * LOT, 100.0)
    sl = b.add_resting_order(NIFTY, order_type="SL", transaction="SELL", qty=35 * LOT)
    advance(svc, holder, clock, ticks=3)
    if svc.sweep_thread:
        svc.sweep_thread.join(timeout=5)
    assert b.placed == [] and b.resized == [] and b.cancelled == [] and pending(b, sl) == 35 * LOT
    assert any("DRY RUN" in t for t in tg.sent)
    notes = " | ".join(svc.state.notes)
    assert f"would change {sl} quantity to {30 * LOT}" in notes      # simulated: the stop cut, not cancelled
    assert f"would cancel {sl}" not in notes
