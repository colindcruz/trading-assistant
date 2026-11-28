"""Books vs Kite: the TA's gross P&L against Kite's own positions P&L on every positions poll."""

from helpers import FakeBroker, NIFTY, ist
from test_service import advance, build, order_update


def with_kite_pnl(b, pnl):
    for p in b.positions:
        p["pnl"] = pnl(p)


def session(tmp_path, **settings):
    b = FakeBroker()
    svc, tg, _, holder, clock = build(tmp_path, b, now=ist(2026, 11, 2, 10, 0), **settings)
    svc.tick()
    svc.on_order_update(order_update(NIFTY, 650, 100.0))
    b.add_position(NIFTY, 650, 100.0, last_price=110.0)
    return svc, tg, b, holder, clock


def test_matching_books_record_the_gap_and_stay_quiet(tmp_path):
    svc, tg, b, holder, clock = session(tmp_path)
    with_kite_pnl(b, lambda p: p["quantity"] * (p["last_price"] - p["average_price"]))   # +6,500
    advance(svc, holder, clock, ticks=40)
    rec = svc.state.reconcile
    assert rec["kite_gross"] == 6500 and rec["ta_gross"] == 6500 and rec["last_gap"] == 0
    assert not any("BOOKS DON'T MATCH" in t for t in tg.sent)
    assert "Kite check" in svc.handle_command("/status", holder["now"])


def test_a_lasting_gap_alerts_once_then_clears(tmp_path):
    svc, tg, b, holder, clock = session(tmp_path)
    with_kite_pnl(b, lambda p: -50_000.0)                        # Kite says -50k; the TA says +6.5k
    advance(svc, holder, clock, ticks=20)                        # 40 s: not yet
    assert not any("BOOKS DON'T MATCH" in t for t in tg.sent)
    advance(svc, holder, clock, ticks=20)                        # 80 s: one URGENT alert
    advance(svc, holder, clock, ticks=20)
    alerts = [t for t in tg.sent if "BOOKS DON'T MATCH" in t]
    assert len(alerts) == 1 and "gap +₹56k" in alerts[0] and "Kite -₹50k" in alerts[0]
    assert svc.state.reconcile["alerts"] == 1 and svc.state.reconcile["max_gap"] == 56_500
    with_kite_pnl(b, lambda p: p["quantity"] * (p["last_price"] - p["average_price"]))
    advance(svc, holder, clock)
    assert any("Books match Kite again" in t for t in tg.sent)


def test_a_short_gap_while_fills_arrive_does_not_alert(tmp_path):
    svc, tg, b, holder, clock = session(tmp_path)
    with_kite_pnl(b, lambda p: -50_000.0)
    advance(svc, holder, clock, ticks=10)                        # 20 s of mismatch
    with_kite_pnl(b, lambda p: p["quantity"] * (p["last_price"] - p["average_price"]))
    advance(svc, holder, clock, ticks=40)
    assert not any("BOOKS DON'T MATCH" in t for t in tg.sent)


def test_check_off_and_positions_without_pnl(tmp_path):
    svc, tg, b, holder, clock = session(tmp_path, reconcile_alert_rs=0)
    with_kite_pnl(b, lambda p: -50_000.0)
    advance(svc, holder, clock, ticks=40)
    assert svc.state.reconcile == {} and not any("BOOKS DON'T MATCH" in t for t in tg.sent)
    svc2, tg2, b2, holder2, clock2 = session(tmp_path / "b")    # FakeBroker rows carry no pnl: skipped
    advance(svc2, holder2, clock2, ticks=40)
    assert svc2.state.reconcile == {}


def test_the_november_dry_run_bug_would_have_been_caught(tmp_path):
    """Kite's P&L follows the real account. With the dry-run fix the TA's books follow it too,
    so a simulated exit followed by a real sale leaves no gap."""
    b = FakeBroker(bids={"NFO:NIFTY26N0525000CE": 70.0})
    svc, tg, _, holder, clock = build(tmp_path, b, now=ist(2026, 11, 2, 10, 0))
    svc.tick()
    svc.on_order_update(order_update(NIFTY, 6500, 100.0))
    b.add_position(NIFTY, 6500, 100.0, last_price=68.0)
    real = lambda p: -6500 * 32.0 if p["quantity"] else -6500 * 25.0   # open at 68, or sold at 75
    with_kite_pnl(b, real)
    svc.ltp["NFO:NIFTY26N0525000CE"] = 68.0
    advance(svc, holder, clock, ticks=3)
    assert svc.state.dry_exits                                   # the loss limit fired a simulated exit
    svc.on_order_update(order_update(NIFTY, 6500, 75.0, side="SELL", oid="real-sell"))
    b.positions[0]["quantity"] = 0
    with_kite_pnl(b, real)
    advance(svc, holder, clock, ticks=40)
    assert svc.state.reconcile["last_gap"] == 0
    assert not any("BOOKS DON'T MATCH" in t for t in tg.sent)
