"""
The Trading Assistant service: wires Kite, the ledger, the rules and Telegram together
and runs the one-second loop.

Threads:
  main        this loop (rules, polls, commands, persistence)
  ticker      KiteTicker (twisted): on_ticks -> self.ltp, on_order_update -> self.updates queue
  telegram    long-polls getUpdates into self.commands queue
  sweep       one at a time: runs the exit engine so the loop stays responsive to /kill

Everything that decides is pure (rules.py, ledger.py); this file only moves data
between the broker, those modules and the user.
"""

from __future__ import annotations

import logging
import queue
import threading
import time
from datetime import date, datetime, timedelta

from . import book as bk
from . import brake, rules, slippage, stops
from .broker import Broker, DryRunBroker, KiteBroker
from .clock import IST, at_or_after, before, fmt_hhmm, in_market_hours, is_trading_day, next_trading_day, now_ist, rupees
from .config import Settings, Thresholds
from .exit_engine import TAG_PREFIX, ExitEngine, SweepResult
from .exit_logic import (LONG, build_instrument_index, is_open_order, pending_sell_qty, resting_sell_qty,
                         same_contract, select_index_options)
from .ledger import ContractState, Fill, Ledger, fill_from_order_update, fill_from_trade
from .rules import DayState, Event
from .state import Store, load_day_record, save_day_record
from .telegram import Notifier, Telegram, classify_change, parse_command
from .watchlist import SPOT_KEYS, near_money_tokens

log = logging.getLogger("ta")

ADD_ALERT_SECONDS = 120.0   # at most one "Add detected" alert per contract in this many seconds
LIVE_RULE_NAMES = ("lock", "loss", "eod", "lotcap")   # rules that "/live <rule>" can make real while the rest stay dry-run


class SwitchingBroker:
    """Delegates to the live or dry-run broker depending on the current mode, so the
    exit engine never has to be rebuilt when /live or /dryrun is used."""

    def __init__(self, live: Broker, dry: DryRunBroker, mode_fn):
        self.live, self.dry, self.mode_fn = live, dry, mode_fn

    def __getattr__(self, name):
        target = self.live if self.mode_fn() == "live" else self.dry
        return getattr(target, name)


SESSION_ALERT_REPEAT_SECONDS = 15 * 60   # a dead token is not fixed by nagging every minute


class PinnedSummary:
    """The pinned live summary: one Telegram message per day, pinned silently and then
    edited. The main loop only hands over the latest text (post); the Telegram calls run on
    their own thread when started, so a slow Telegram never holds up the rules. Without a
    thread (tests) each post is sent at once. The message id is kept in store.json, so a
    restart keeps editing the same message; a new day unpins the old one and pins a new one."""

    def __init__(self, telegram, store: Store):
        self.tg, self.store = telegram, store
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._pending: tuple[str, str] | None = None     # (date, text)
        self.threaded = False

    def post(self, day: str, text: str) -> None:
        with self._lock:
            self._pending = (day, text)
        if self.threaded:
            self._wake.set()
        else:
            self.flush()

    def run(self, stop: threading.Event) -> None:
        self.threaded = True
        while not stop.is_set():
            self._wake.wait(timeout=5)
            self._wake.clear()
            self.flush()

    def flush(self) -> None:
        with self._lock:
            item, self._pending = self._pending, None
        if item is None:
            return
        day, text = item
        pinned = self.store.pinned
        if pinned.get("date") == day and pinned.get("id"):
            result = self.tg.edit(int(pinned["id"]), text)
            if result == "ok":
                return
            if result == "error":                     # Telegram hiccup: the next post retries
                return
            log.info("Pinned summary %s is gone; sending a new one", pinned["id"])
        elif pinned.get("id"):
            self.tg.unpin(int(pinned["id"]))          # yesterday's
        mid = self.tg.send_silent(text)
        if mid is None:
            return
        self.tg.pin(mid)
        self.store.pinned = {"date": day, "id": mid}


class Service:
    def __init__(self, settings: Settings, store: Store, telegram: Telegram, broker: Broker,
                 session=None, now_fn=now_ist, clock=time.time, sleep=time.sleep):
        self.s = settings
        self.store = store
        self.tg = telegram
        self.session = session                     # KiteSession, or None in tests
        self.now_fn = now_fn
        self.clock = clock
        self.sleep = sleep
        self.real = broker                          # positions polls and the Kite check always read this
        self.dry = DryRunBroker(broker, on_action=self._dry_action, clock=clock)
        self.broker = SwitchingBroker(broker, self.dry, lambda: self.store.mode)
        self.notifier = Notifier(telegram, is_muted=lambda: bool(self.state and self.state.pause_notifications), clock=clock)
        self._quiet_session_msg = ""                # last session problem logged while alerts are quiet

        self.state: DayState | None = None
        self.ledger: Ledger | None = None
        self.instruments: dict = {}
        self.lot_cap_told: dict[str, tuple] = {}   # lot cap alerts already sent for unsold excess
        self.token_to_key: dict[int, str] = {}
        self.engine: ExitEngine | None = None            # follows the mode (dry-run broker in dryrun)
        self.live_engine: ExitEngine | None = None       # always the real broker: live rules while in dryrun

        self.ltp: dict[str, float] = {}             # "EX:SYM" -> price, from ticks
        self.ltp_at: dict[str, float] = {}          # "EX:SYM" -> clock() of that tick
        self.order_ref: dict[str, tuple[float | None, float | None]] = {}  # order id -> (LTP, tick age) when first reported
        self.ltp_lock = threading.Lock()
        self.updates: queue.Queue = queue.Queue()  # order updates from the ticker thread
        self.commands: queue.Queue = queue.Queue()
        self.order_filled_seen: dict[str, int] = {}
        self.watch_tokens: set[int] = set()         # near-the-money contracts kept subscribed
        self.last_watch_refresh = 0.0
        self.replaying = False                      # applying the day's fills after a (re)start
        self.stop_exit_requested: dict[str, float] = {}   # contract key -> clock() of the last stop-exit request
        self.unprotected_since: dict[str, float] = {}     # open contract key without a stop -> first seen
        self.unprotected_alerted: set[str] = set()
        self.reconcile_since: float | None = None   # clock() when the TA-vs-Kite gap first went over the limit
        self.reconcile_alerted = False
        self.dry_squared: dict[str, tuple] = {}     # dry-run: contract key -> the blocked period it was simulated in
        self.add_alert_at: dict[str, float] = {}    # contract key -> clock() of its last "Add detected" alert
        self.pinned = PinnedSummary(telegram, store)
        self.pinned_at = -1e9                       # clock() of the last post to the pinned summary
        self.pinned_body: tuple = ()                # (date, what it showed apart from the "updated" time)
        self.pinned_closed_for = ""                 # date the after-close version was posted for
        self.sweep_reason = ""                      # what the running sweep is for
        self.book_abort = ""                        # set when an exit is refused because a /book holds the sweep

        self.sweep_thread: threading.Thread | None = None
        self.allowed_keys: set[str] = set()         # positions allowed to stay open during a trade-cap lockout
        self.last_positions_poll = 0.0
        self.last_positions_ok = 0.0
        self.last_trades_reconcile = 0.0
        self.last_save = 0.0
        self.last_pause_reminder = 0.0
        self.dirty = False
        self.rows: list[dict] = []
        self.shorts: list[dict] = []
        self.stop = threading.Event()

    # ================================================================ lifecycle
    def run(self) -> None:
        problems = self.s.validate()
        if problems:
            for p in problems:
                log.error("Config: %s", p)
            raise SystemExit("Fix .env: " + "; ".join(problems))
        log.info("Trading Assistant starting, mode=%s, state_dir=%s", self.store.mode, self.s.state_dir)
        threading.Thread(target=self._telegram_loop, name="telegram", daemon=True).start()
        if self.s.pinned_summary_seconds > 0:
            self.pinned.threaded = True
            threading.Thread(target=self.pinned.run, args=(self.stop,), name="pinned", daemon=True).start()
        while not self.stop.is_set():
            try:
                self.tick()
            except Exception as exc:  # noqa: BLE001
                log.exception("Loop error: %s", exc)
                self.notifier.alert(f"Loop error: {exc}", urgent=True, kind="loop_error")
                self.sleep(5)
            self.sleep(1.0)

    def tick(self) -> None:
        now = self.now_fn()
        self._handle_commands(now)
        if not is_trading_day(now.date()):
            if self.state is not None and self.state.date != now.date().isoformat():
                self.state = None
            return
        if not self._ensure_session(now):
            return
        if self.state is None or self.state.date != now.date().isoformat():
            self._start_day(now)
            if self.state is None:
                return
        self._pre_open_messages(now)
        self._drain_order_updates(now)
        self._refresh_watchlist(now)
        self._poll_positions(now)
        self._reconcile_trades(now)
        if in_market_hours(now, self.s.market_open, self.s.market_close) or at_or_after(now, self.s.market_close):
            self._run_rules(now)
            self._run_stops(now)
        self._pinned_summary(now)
        self._heartbeat(now)
        self._eod_summary(now)
        self._persist()

    # ================================================================ session / day
    def _ensure_session(self, now: datetime) -> bool:
        if self.session is None:
            return True
        if self.clock() - self.session.last_token_check < self.s.token_check_seconds and self.session.token:
            return True
        self.session.last_token_check = self.clock()
        ok, msg = self.session.ensure_session(verify=self.session.kite.profile)
        if not ok:
            if before(now, self.s.token_expected_time):
                # Yesterday's token is expected to be dead until the 08:45 cron writes a new one.
                if msg != self._quiet_session_msg:
                    log.info("Session: %s (no alert before %s)", msg, fmt_hhmm(self.s.token_expected_time))
                    self._quiet_session_msg = msg
            elif before(now, self.s.pre_open) or in_market_hours(now, self.s.market_open, self.s.market_close):
                self.notifier.alert(f"Kite session problem: {msg}", urgent=True, kind="session",
                                    repeat_seconds=SESSION_ALERT_REPEAT_SECONDS)
            return False
        self._quiet_session_msg = ""
        if msg != "ok":
            log.info("Session: %s", msg)
            self._load_instruments()
        return True

    def _load_instruments(self) -> None:
        try:
            rows = self.broker.instruments("NFO") + self.broker.instruments("BFO")
        except Exception as exc:  # noqa: BLE001
            log.error("instruments() failed: %s", exc)
            return
        self.instruments = build_instrument_index(rows)
        self.token_to_key = {m["instrument_token"]: f"{ex}:{sym}" for (ex, sym), m in self.instruments.items()}
        for engine in (self.engine, self.live_engine):
            if engine is not None:
                engine.instruments = self.instruments
        log.info("Instruments loaded: %d NIFTY/SENSEX option contracts", len(self.instruments))

    def _start_day(self, now: datetime) -> None:
        if not self.instruments:
            self._load_instruments()
            if not self.instruments:
                return
        self.dry.reset_day()
        self.dry_squared = {}
        self.reconcile_since, self.reconcile_alerted = None, False
        self.ledger = Ledger(self.s.charges)
        self.allowed_keys = set()
        self.order_filled_seen = {}
        self.order_ref = {}
        self.stop_exit_requested, self.unprotected_since, self.unprotected_alerted = {}, {}, set()
        record = load_day_record(self.s.state_dir, now.date())
        if record:
            self.state = DayState.from_dict(record)
            if "judged_upto" not in record:
                # saved before judged_upto existed: every fill so far was judged live
                self.state.judged_upto = now.isoformat()
            self.state.mode = self.store.mode
            if self.state.exiting:
                self.state.exiting = False
                self.state.notes.append(f"{now:%H:%M:%S} restarted mid-sweep; positions re-read from Kite")
                self.notifier.alert("Restarted during an exit sweep. Re-reading positions; the lockout poll will finish the job.",
                                    urgent=True)
            log.info("Day record restored for %s", now.date())
        else:
            capital, source = self._read_capital()
            th = Thresholds.from_capital(capital, self.s.percents)
            level, n_days, missing = self._weekly_brake(now.date())
            if level != brake.OFF:
                th = brake.halve(th)
            self.state = DayState(date=now.date().isoformat(), thresholds=th, mode=self.store.mode, capital_source=source,
                                  brake=level, brake_days=n_days)
            log.info("New day %s: capital %s (%s), weekly brake %s", now.date(), capital, source, level)
            if level == brake.WEEK_OVER:
                self.state.lockout, self.state.lockout_reason = True, "weekly brake: 3 max-loss days"
            if level != brake.OFF:
                gap = f" (missing records counted: {', '.join(missing)})" if missing else ""
                self.notifier.alert(
                    (f"WEEKLY BRAKE: {n_days} max-loss days this week{gap}. No trading until Monday."
                     if level == brake.WEEK_OVER else
                     f"WEEKLY BRAKE: {n_days} max-loss days this week{gap}. Thresholds halved for the rest of the week: "
                     f"loss limit {rupees(-th.loss_limit)}. Trade half size: 1,300 NIFTY / 500 SENSEX."), urgent=True)
        if self.store.kill_pending:
            self.state.killed = True
            self.store.kill_pending = False
            self.notifier.alert("KILLED (sent before today's session): no orders will be placed today. Alerts continue.",
                                urgent=True)
        self.engine = ExitEngine(self.broker, self.s, self.instruments, self._engine_notify, self._record_order,
                                 clock=self.clock, sleep=self.sleep, now_fn=self.now_fn)
        self.live_engine = ExitEngine(self.broker.live, self.s, self.instruments, self._engine_notify, self._record_order,
                                      clock=self.clock, sleep=self.sleep, now_fn=self.now_fn)
        self.dirty = True
        self.replaying = True
        try:
            self._reconcile_trades(now, force=True)
        finally:
            self.replaying = False
        for key, t in self.state.stops.items():
            if t.pop("replayed", False):     # open at (re)start with no saved stop: armed now, from its first fill
                stop = stops.active_stop(self.state.stops, key)
                self.notifier.alert(f"Stop armed on restart: {t['symbol']} x{t['qty']} @ {t['first']:g}, stop {stop:g} "
                                    f"({t['active']}), risk ₹{t['qty'] * (t['avg'] - stop):,.0f}")

    def _weekly_brake(self, today: date) -> tuple[str, int, list[str]]:
        """Recount this week's max-loss days from the saved day records (never from memory)."""
        if not self.store.first_day:
            self.store.first_day = today.isoformat()
        records = {d: load_day_record(self.s.state_dir, d) for d in brake.past_trading_days_this_week(today)}
        n, missing = brake.count_max_loss_days(today, records, date.fromisoformat(self.store.first_day))
        return brake.level(n), n, missing

    def _week_lines(self, today: date) -> str:
        """Last trading day of the week: the week's line and the step-up check (4 clean weeks)."""
        weeks = []
        for k in range(3, -1, -1):
            start = brake.monday(today) - timedelta(weeks=k)
            recs = []
            for i in range(5):
                d = start + timedelta(days=i)
                if d == today:
                    recs.append(self.state.to_dict())
                elif d < today and is_trading_day(d):
                    r = load_day_record(self.s.state_dir, d)
                    if r:
                        recs.append(r)
            weeks.append(brake.week_summary(recs))
        w, streak = weeks[-1], brake.clean_streak(weeks)
        line = (f"Week: net {rupees(w['net'])}, max-loss days {w['max_loss_days']}, brake {'on' if w['brake'] else 'off'}, "
                f"forced overrides {w['overrides']}. Clean weeks in a row: {min(streak, 4)} of 4")
        if streak >= 4:
            line += ". Eligible to step up to 3,250 / 1,500: change the size in config before an open, if you choose."
        return line

    def _read_capital(self) -> tuple[float, str]:
        if self.s.capital_override > 0:
            return self.s.capital_override, "CAPITAL_OVERRIDE"
        last = self.store.last_good_capital
        try:
            avail = self.broker.margins_equity().get("available") or {}
            # Capital = cash (opening_balance) + pledged-holdings collateral (decided 2026-11-02;
            # Zerodha allows option buying against collateral since 2026, see the spec's funds note).
            cash = float(avail.get("opening_balance") or 0)
            collateral = float(avail.get("collateral") or 0)
        except Exception as exc:  # noqa: BLE001
            log.error("margins() failed: %s", exc)
            cash = collateral = 0.0
        capital = cash + collateral
        if capital <= 0 or (last > 0 and abs(capital - last) / last * 100 > self.s.capital_sanity_pct):
            if last > 0:
                self.notifier.alert(f"Capital read failed or implausible ({rupees(capital)}); using last good {rupees(last)}.", urgent=True)
                return last, f"last good (read {capital})"
            if capital <= 0:
                self.notifier.alert("Capital read failed and no last good value. Set CAPITAL_OVERRIDE or fix Kite.", urgent=True)
                return 0.0, "none"
        self.store.last_good_capital = capital
        return capital, f"cash {rupees(cash).lstrip('+')} + collateral {rupees(collateral).lstrip('+')}"

    # ================================================================ data in
    def on_ticks(self, ticks: list[dict]) -> None:
        """Ticker thread."""
        with self.ltp_lock:
            for t in ticks:
                key = self.token_to_key.get(t.get("instrument_token"))
                price = t.get("last_price")
                if key and price:
                    self.ltp[key] = float(price)
                    self.ltp_at[key] = self.clock()

    def on_order_update(self, data: dict) -> None:
        """Ticker thread. Notes the contract's last tick the first time an order is seen:
        that is the slippage reference for orders the TA did not place."""
        oid = str(data.get("order_id") or "")
        if oid and oid not in self.order_ref:
            key = f"{data.get('exchange')}:{data.get('tradingsymbol')}"
            with self.ltp_lock:
                px, at = self.ltp.get(key), self.ltp_at.get(key)
            self.order_ref[oid] = (px, None if at is None else self.clock() - at)
        self.updates.put(dict(data))

    def _drain_order_updates(self, now: datetime) -> None:
        while True:
            try:
                data = self.updates.get_nowait()
            except queue.Empty:
                return
            self._apply_order_update(data, now)

    def _apply_order_update(self, data: dict, now: datetime) -> None:
        oid = str(data.get("order_id") or "")
        if data.get("exchange") not in ("NFO", "BFO") or not oid:
            return
        key = (data.get("exchange"), data.get("tradingsymbol"))
        if key not in self.instruments:
            return
        prev = self.order_filled_seen.get(oid, 0)
        fill = fill_from_order_update(data, prev, now)
        if fill is None:
            return
        self.order_filled_seen[oid] = prev + fill.quantity
        self._record_slippage(fill)
        self._apply_fill(fill, now)

    def _record_slippage(self, fill: Fill) -> None:
        if self.state is None:
            return
        placed = next((o for o in self.state.orders if o.get("action") == "place" and o.get("order_id") == fill.order_id), None)
        if placed is not None and placed.get("bid_at_send"):
            ref, kind, age = float(placed["bid_at_send"]), "bid_at_send", None
        else:
            ref, age = self.order_ref.get(fill.order_id, (None, None))
            kind = "ltp"
        self.state.slippage.append(slippage.record(fill.order_id, fill.exchange, fill.tradingsymbol, fill.side,
                                                   fill.quantity, fill.price, ref, kind, age))
        self.dirty = True

    def _lot_cap_input(self, fill: Fill) -> rules.LotCapInput | None:
        """Index, lot size and open quantities the NIFTY lot cap needs; None for a contract
        outside the instrument index (the cap then does nothing)."""
        meta = self.instruments.get((fill.exchange, fill.tradingsymbol)) if self.instruments else None
        if meta is None or self.ledger is None:
            return None
        inst_key = f"{fill.exchange}:{fill.tradingsymbol}"
        contracts = self.ledger.contracts
        return rules.LotCapInput(
            index=meta["index"], lot_size=int(meta["lot_size"]),
            instrument_qty=sum(c.qty for c in contracts.values() if c.instrument_key == inst_key),
            key_qty=contracts[fill.key].qty if fill.key in contracts else 0)

    def _apply_fill(self, fill: Fill, now: datetime) -> None:
        """A fill into the ledger, then the rules. On a restart the day's fills are replayed
        (self.replaying): the ones judged before the restart only rebuild the books (their
        square-offs, voids and alerts are in the saved day state already); one that came in
        while we were down is judged at its own fill time, not at the restart's time: a buy
        made before a cool-down or the 15:10 cut-off was allowed when it was made (2026-12-10)."""
        if self.ledger is None or self.state is None:
            return
        st = self.state
        at = fill.ts if fill.ts.tzinfo else fill.ts.replace(tzinfo=IST)
        upto = datetime.fromisoformat(st.judged_upto) if st.judged_upto else None
        judged = self.replaying and upto is not None and at <= upto
        when = at if self.replaying else now
        for ev in self.ledger.apply(fill):
            log.info("Ledger: %s %s trade=%s%s", ev.kind, ev.key, ev.trade_no, " (replay)" if self.replaying else "")
            if not judged:
                for event in rules.on_ledger_event(st, ev, when, self.ledger.trades_opened, self.s.no_new_time,
                                                   self._lot_cap_input(fill)):
                    self._act(event, now)
            self._stop_on_ledger(ev, fill, now)
            self.dirty = True
        if upto is None or at > upto:
            st.judged_upto = at.isoformat()

    def _reconcile_trades(self, now: datetime, force: bool = False) -> None:
        """The trades API is exact; apply anything the socket missed (idempotent)."""
        if self.ledger is None:
            return
        if not force and self.clock() - self.last_trades_reconcile < 60:
            return
        self.last_trades_reconcile = self.clock()
        try:
            trades = self.broker.trades()
        except Exception as exc:  # noqa: BLE001
            log.warning("trades() failed: %s", exc)
            return
        fills = []
        for t in trades:
            if t.get("exchange") not in ("NFO", "BFO") or (t.get("exchange"), t.get("tradingsymbol")) not in self.instruments:
                continue
            try:
                fills.append(fill_from_trade(t))
            except (KeyError, ValueError, TypeError) as exc:
                log.warning("Bad trade row %s: %s", t.get("trade_id"), exc)
        for f in sorted(fills, key=lambda x: (x.ts, x.fill_id)):
            if f.fill_id not in self.ledger.seen_fill_ids:
                # a socket delta for the same order may already be in; count by order fill totals
                self._apply_fill(f, now)

    def _poll_positions(self, now: datetime) -> None:
        if self.clock() - self.last_positions_poll < self.s.positions_poll_seconds:
            return
        self.last_positions_poll = self.clock()
        try:
            net = self.real.positions_net()   # the real account, in every mode (never the dry-run view)
        except Exception as exc:  # noqa: BLE001
            log.warning("positions() failed: %s", exc)
            return
        self.last_positions_ok = self.clock()
        rows, _unknown = select_index_options(net, self.instruments)
        self.rows = [r for r in rows if r["side"] == LONG]
        self.shorts = [r for r in rows if r["side"] != LONG]
        # subscribe to what is open plus the near-the-money watchlist; fall back to positions' last_price for LTP
        if self.session is not None:
            self.session.subscribe({r["instrument_token"] for r in rows} | self.watch_tokens)
        with self.ltp_lock:
            for r in rows:
                self.ltp.setdefault(f"{r['exchange']}:{r['tradingsymbol']}", r["last_price"])
        self._adopt_unknown_positions(now)
        self._check_books_match_kite(net, now)
        self._enforce_lockout(now)
        self._enforce_lot_cap(now)
        self._check_unprotected(now)

    def _check_books_match_kite(self, net: list[dict], now: datetime) -> None:
        """The TA's gross P&L (booked + open, before charges) against the sum of Kite's own
        `pnl` over the same NIFTY/SENSEX option rows, both marked at Kite's last_price so tick
        timing cannot open a gap. A gap over RECONCILE_ALERT_RS for RECONCILE_AFTER_SECONDS is
        one URGENT alert per episode: the rules are acting on the TA's number, not Kite's."""
        st, lg = self.state, self.ledger
        if st is None or lg is None or self.s.reconcile_alert_rs <= 0:
            return
        kite_rows = [p for p in net if (p.get("exchange"), p.get("tradingsymbol")) in self.instruments]
        if not kite_rows or any(p.get("pnl") is None for p in kite_rows):
            return                                   # nothing traded yet, or a read without P&L: nothing to compare
        marks = {f"{p['exchange']}:{p['tradingsymbol']}": float(p.get("last_price") or 0) for p in kite_rows}
        kite = sum(float(p["pnl"]) for p in kite_rows)
        ta = lg.booked + lg.open_pnl({k: v for k, v in marks.items() if v > 0})
        gap = ta - kite
        rec = st.reconcile
        rec.update(last_gap=round(gap), ta_gross=round(ta), kite_gross=round(kite), at=f"{now:%H:%M:%S}")
        if abs(gap) > abs(rec.get("max_gap", 0)):
            rec["max_gap"] = round(gap)
        self.dirty = True
        if abs(gap) <= self.s.reconcile_alert_rs:
            if self.reconcile_alerted:
                self.notifier.alert(f"Books match Kite again (gap {rupees(gap)}).")
            self.reconcile_since, self.reconcile_alerted = None, False
            return
        if self.reconcile_since is None:
            self.reconcile_since = self.clock()
        if self.reconcile_alerted or self.clock() - self.reconcile_since < self.s.reconcile_after_seconds:
            return
        self.reconcile_alerted = True
        rec["alerts"] = rec.get("alerts", 0) + 1
        by_contract = {f"{p['exchange']}:{p['tradingsymbol']}": float(p["pnl"]) for p in kite_rows}
        for c in lg.contracts.values():
            k = c.instrument_key
            mine = c.booked + (c.qty * (marks[k] - c.avg_cost) if c.qty and marks.get(k) else 0.0)
            if abs(mine - by_contract.get(k, 0.0)) > 1:
                log.warning("Books vs Kite %s: TA %.0f (qty %d), Kite %.0f", k, mine, c.qty, by_contract.get(k, 0.0))
        log.warning("Books vs Kite: TA gross %.0f, Kite %.0f, gap %.0f", ta, kite, gap)
        self.notifier.alert(f"BOOKS DON'T MATCH KITE: TA gross {rupees(ta)}, Kite {rupees(kite)}, gap {rupees(gap)} "
                            f"for {int(self.clock() - self.reconcile_since)}s. The rules act on the TA's number; "
                            f"check the log and Kite before trusting an exit.", urgent=True, kind="reconcile")

    def _refresh_watchlist(self, now: datetime) -> None:
        """Re-centre the near-the-money watchlist on spot, every watch_refresh_seconds.
        A failed spot read keeps the previous list."""
        if self.s.watch_strikes <= 0 or not self.instruments:
            return
        if self.last_watch_refresh and self.clock() - self.last_watch_refresh < self.s.watch_refresh_seconds:
            return
        self.last_watch_refresh = self.clock()
        try:
            quotes = self.broker.ltp(list(SPOT_KEYS.values()))
        except Exception as exc:  # noqa: BLE001
            log.warning("spot ltp() failed: %s", exc)
            return
        spot = {name: quotes.get(key, 0.0) for name, key in SPOT_KEYS.items()}
        tokens = near_money_tokens(self.instruments, spot, now.date(), self.s.watch_strikes, self.s.watch_expiries)
        if tokens and tokens != self.watch_tokens:
            log.info("Watchlist: %d contracts around NIFTY %s / SENSEX %s", len(tokens), spot["NIFTY"], spot["SENSEX"])
            self.watch_tokens = tokens

    def _adopt_unknown_positions(self, now: datetime) -> None:
        """A long position Kite reports that the ledger has never seen (carried overnight,
        or opened before the TA started and missing from trades()) is adopted at its
        average price so it counts in open P&L, without a trade number."""
        if self.ledger is None:
            return
        for r in self.rows:
            c = self.ledger.contracts.get(r["key"])
            if c is None:
                self.ledger.contracts[r["key"]] = ContractState(r["key"], r["exchange"], r["tradingsymbol"], r["product"],
                                                                 qty=r["quantity"], avg_cost=r["average_price"])
                log.info("Adopted %s x%d @ %s (not in ledger)", r["tradingsymbol"], r["quantity"], r["average_price"])
                self.dirty = True

    # ================================================================ rules
    def _hedge(self, exchange: str, symbol: str, fallback: float = 0.0) -> bool:
        """A bought option under SKIP_BELOW_PRICE (₹10) is a hedge: the TA never sells it, never
        arms a stop on it, and it alone never triggers an exit. Its P&L still counts in net."""
        thr = self.s.skip_below_price
        with self.ltp_lock:
            price = self.ltp.get(f"{exchange}:{symbol}") or fallback
        return 0 < thr and 0 < price < thr

    def _hedge_row(self, r: dict) -> bool:
        return self._hedge(r["exchange"], r["tradingsymbol"], r.get("last_price") or 0.0)

    def _ltp_by_key(self) -> dict[str, float]:
        with self.ltp_lock:
            return dict(self.ltp)

    def net_pnl(self) -> float:
        return self.ledger.net_pnl(self._ltp_by_key()) if self.ledger else 0.0

    def _run_rules(self, now: datetime) -> None:
        if self.state is None or self.ledger is None:
            return
        net = self.net_pnl()
        has_open = any(not self._hedge_row(r) for r in self.rows)   # hedges alone never trigger an exit
        for event in rules.evaluate(self.state, net, now, has_open, self.s.exit_all_time):
            self._act(event, now)

    def _act(self, event: Event, now: datetime) -> None:
        st = self.state
        log.info("Event %s: %s", event.kind, event.message)
        self.dirty = True
        if event.kind == "LOT_CAP_OVER":
            # Detection only: check the real positions right away. _enforce_lot_cap is the one
            # place that sells over-cap lots, and it alerts.
            st.notes.append(f"{now:%H:%M:%S} {event.message}")
            self.last_positions_poll = 0.0
            return
        if event.kind == "TRADE_CAP_LOCKOUT":
            self.allowed_keys = {r["key"] for r in self.rows}
        urgent = event.urgent
        text = event.message
        if event.exit_all:
            if st.killed or st.pause_auto_exit:
                # These positions are now the trader's responsibility: the lockout poll
                # must not sell them later. Anything NEW that appears is still squared off.
                self.allowed_keys = {r["key"] for r in self.rows}
                text += ("\nKILLED: no orders will be sent. Exit manually." if st.killed
                         else "\nAUTO-EXIT PAUSED: no orders will be sent. Exit manually or /resume.")
            elif (engine := self._engine_for(event.reason)) is None:
                self.allowed_keys = {r["key"] for r in self.rows}
                text += f"\nNot sold: only {', '.join(self.store.live_rules)} is live. Exit yourself."
                st.notes.append(f"{now:%H:%M:%S} would exit all ({event.reason}); not a live rule")
            elif self._simulated(engine):
                # dry-run: the orders are simulated and logged; the real positions stay open, so they
                # are the trader's from here (the lockout poll must not "sell" them again and again)
                self.allowed_keys = {r["key"] for r in self.rows}
                self._start_sweep(lambda: engine.exit_all(event.reason), event.reason)
                text += "\nDRY RUN: exit simulated and logged, nothing sent. Your positions stay open."
            else:
                self.allowed_keys = set()
                self._start_sweep(lambda: engine.exit_all(event.reason), event.reason)
                text += "\nExit orders going out."
        elif event.square_off:
            ex, sym = event.square_off.split(":")[:2]
            if self._hedge(ex, sym):
                self.allowed_keys.add(event.square_off)
                st.notes.append(f"{now:%H:%M:%S} hedge {sym} bought during {event.reason}: left alone")
                log.info("Hedge %s bought during %s: not squared off", sym, event.reason)
                return
            if st.killed:
                text += "\nKILLED: not squaring off."
            elif st.pause_squareoff:
                text += "\nSQUARE-OFF PAUSED: left open."
            elif (engine := self._engine_for(event.reason)) is None:
                text += f"\nNot sold: only {', '.join(self.store.live_rules)} is live."
                st.notes.append(f"{now:%H:%M:%S} would square off {event.square_off} ({event.reason}); not a live rule")
            elif self._simulated(engine):
                # one simulated square-off per contract per blocked period; the real position stays open,
                # so every further partial fill of the same buy would otherwise simulate (and alert) again
                episode = (st.lockout, st.lockout_reason, st.cooldown_until)
                self.allowed_keys.add(event.square_off)
                if self.dry_squared.get(event.square_off) == episode:
                    st.notes.append(f"{now:%H:%M:%S} would square off {event.square_off} again ({event.reason})")
                    return
                self.dry_squared[event.square_off] = episode
                text += "\nDRY RUN: square-off simulated, not sold."
                self._start_sweep(lambda: engine.square_off(event.square_off, event.reason, event.square_off_qty), event.reason)
            else:
                self._start_sweep(lambda: engine.square_off(event.square_off, event.reason, event.square_off_qty), event.reason)
        self.notifier.alert(text, urgent=urgent, kind=event.kind if event.kind.endswith("SQUAREOFF") else None)

    def _enforce_lockout(self, now: datetime) -> None:
        """Positions poll path: anything open that should not be gets squared off. This
        is the retry for an incomplete sweep and the backstop for a missed fill."""
        st = self.state
        if st is None or not self.rows or st.exiting or st.killed or st.pause_squareoff:
            return
        reason = st.blocked_reason(now, self.s.no_new_time)
        if reason is None:
            return
        offenders = [r for r in self.rows if r["key"] not in self.allowed_keys and not self._hedge_row(r)]
        if not offenders:
            return
        names = ", ".join(f"{r['tradingsymbol']} x{r['quantity']}" for r in offenders)
        engine = self._engine_for(reason)
        if engine is None:
            # not a live rule: tell once, then these positions are the trader's to manage
            self.allowed_keys |= {r["key"] for r in offenders}
            self.notifier.alert(f"Open during {reason}: {names}. Not sold: only {', '.join(self.store.live_rules)} is live.",
                                urgent=True, kind="lockout_poll")
            return
        if self._simulated(engine):
            # one simulated square-off for the log, then they are the trader's (the real ones stay open)
            self.allowed_keys |= {r["key"] for r in offenders}
            self.notifier.alert(f"Open during {reason}: {names}. DRY RUN: square-off simulated, not sold.",
                                urgent=True, kind="lockout_poll")
        else:
            self.notifier.alert(f"Open during {reason}: {names}. Squaring off.", urgent=True, kind="lockout_poll")
        self._start_sweep(lambda: engine.exit_all(f"{reason} square-off") if len(offenders) == len(self.rows)
                          else self._square_off_many(engine, offenders, reason), reason)

    def _enforce_lot_cap(self, now: datetime) -> None:
        """NIFTY lot cap, positions poll path: the one place that squares off over-cap lots.
        Reads the real account's positions (both products of a contract count) less our own
        pending sells, so it never sells the same excess twice. It is also the retry when a
        sweep was already running, the backstop for a missed fill, and what applies a cap
        lowered with /set. Sells only the excess, from the contract's largest product row."""
        st = self.state
        if st is None or not self.rows or st.exiting or st.killed or st.pause_squareoff:
            return
        cap = st.thresholds.nifty_max_lots
        if cap <= 0:
            return
        by_contract: dict[str, list[dict]] = {}
        for r in self.rows:
            if r.get("index") == "NIFTY" and not self._hedge_row(r):
                by_contract.setdefault(f"{r['exchange']}:{r['tradingsymbol']}", []).append(r)
        over = [(rs, sum(r["quantity"] for r in rs) - cap * int(rs[0]["lot_size"]))
                for rs in by_contract.values()]
        over = [(rs, excess) for rs, excess in over if excess > 0]
        if not over:
            return
        try:
            orders = self.real.orders()
        except Exception as exc:  # noqa: BLE001
            log.warning("orders() failed in the lot cap check: %s", exc)
            return
        for rows_, excess in over:
            excess -= sum(pending_sell_qty(orders, r, TAG_PREFIX) for r in rows_)
            if excess <= 0:
                continue
            row = max(rows_, key=lambda r: r["quantity"])
            qty = min(excess, row["quantity"])
            total = sum(r["quantity"] for r in rows_)
            lot_size = int(row["lot_size"])
            text = (f"NIFTY LOT CAP: {row['tradingsymbol']} {total // lot_size} lots open, cap {cap} "
                    f"({cap * lot_size} qty). Excess {qty}.")
            reason = "lot cap"
            engine = self._engine_for(reason)
            if engine is None or self._simulated(engine):
                # not sold for real: tell once per situation, not every poll
                told = (row["key"], total, cap)
                if self.lot_cap_told.get(row["key"]) == told:
                    continue
                self.lot_cap_told[row["key"]] = told
                st.notes.append(f"{now:%H:%M:%S} {text}")
                if engine is None:
                    self.notifier.alert(f"{text}\nNot sold: only {', '.join(self.store.live_rules)} is live.",
                                        urgent=True, kind="LOT_CAP_SQUAREOFF")
                    continue
                self.notifier.alert(f"{text}\nDRY RUN: square-off simulated, not sold.",
                                    urgent=True, kind="LOT_CAP_SQUAREOFF")
            else:
                self.notifier.alert(f"{text}\nSelling the excess. Your stop and other orders on it stay, "
                                    "cut down to the lots left.", urgent=True, kind="LOT_CAP_SQUAREOFF")
            key = row["key"]
            self._start_sweep(lambda: engine.square_off(key, reason, qty, keep_others=True), reason)
            return   # one sweep at a time; the next poll handles any other contract

    def _square_off_many(self, engine: ExitEngine, rows: list[dict], reason: str) -> SweepResult:
        last = SweepResult(reason=reason, nothing_to_do=True)
        for r in rows:
            last = engine.square_off(r["key"], reason)
        return last

    # ================================================================ which rules are live
    @staticmethod
    def rule_of(reason: str) -> str:
        """The rule an exit belongs to, from its reason: 'lock' (profit-lock exit and the
        cool-down after it), 'loss', 'eod' (3:06pm exit, 3:10pm cut-off), 'lotcap' (NIFTY
        lots over the cap), 'manual', 'other'."""
        r = reason.lower()
        if r == "lot cap":
            return "lotcap"
        if "profit lock" in r or r.startswith("cool-down"):
            return "lock"
        if "loss limit" in r:
            return "loss"
        if "end of day" in r or "cut-off" in r:
            return "eod"
        if "manual" in r:
            return "manual"
        return "other"

    def _engine_for(self, reason: str) -> ExitEngine | None:
        """LIVE: the engine on the real broker. DRYRUN with no live rules: the dry-run engine
        (simulated fills, as before). DRYRUN with live rules ("/live lock"): the real broker for
        those rules, and None for the rest, which then only alert, so the books stay matched to
        the real account."""
        live_rules = self.store.live_rules
        if self.store.mode == "live" or not live_rules:
            return self.engine
        return self.live_engine if self.rule_of(reason) in live_rules else None

    def _simulated(self, engine: ExitEngine | None) -> bool:
        """True when `engine` will only simulate (plain dry-run): its orders are logged, its
        fills never reach the books, and the real positions stay open."""
        return engine is not None and engine is self.engine and self.store.mode != "live"

    def mode_label(self) -> str:
        if self.store.mode == "live":
            return "LIVE"
        rules = self.store.live_rules
        return f"DRYRUN, LIVE: {', '.join(rules)}" if rules else "DRYRUN"

    # ================================================================ per-trade stops
    def _stop_on_ledger(self, ev, fill: Fill, now: datetime) -> None:
        """Keep the stop book in step with the ledger. A trade's stop carries its ledger trade
        number, so replaying the day's fills after a restart neither re-arms a saved stop
        (which would lose its ratchet) nor closes it on an older trade's close."""
        st, c = self.state, self.ledger.contracts.get(ev.key)
        t = st.stops.get(ev.key)
        same_trade = t is not None and t.get("trade_no") == ev.trade_no
        if ev.kind == "TRADE_OPENED":
            if ev.trade_no in st.void_trades or same_trade or (t is not None and self.replaying):
                return
            meta = self.instruments.get((fill.exchange, fill.tradingsymbol))
            if meta is None or c is None or 0 < fill.price < self.s.skip_below_price:
                return                                # a hedge (bought under ₹10) gets no stop
            events = stops.open_trade(st.stops, ev.key, fill.tradingsymbol, meta["index"], c.qty, fill.price,
                                      self.s.stop_ladder, f"{fill.ts:%H:%M:%S}")
            st.stops[ev.key]["trade_no"] = ev.trade_no
            if self.replaying:
                st.stops[ev.key]["replayed"] = True   # announced once the replay is done, if still open
                return
        elif ev.kind == "POSITION_INCREASED" and same_trade:
            if self.replaying and not t.get("replayed"):
                return                                # a saved stop already includes this add
            events = stops.add_to_trade(st.stops, ev.key, c.qty, c.avg_cost)
            if self.replaying:
                return
        elif ev.kind == "POSITION_REDUCED" and same_trade:
            stops.reduce_trade(st.stops, ev.key, c.qty)
            return
        elif ev.kind == "TRADE_CLOSED" and same_trade:
            closed = stops.close_trade(st.stops, ev.key)
            self.stop_exit_requested.pop(ev.key, None)
            if not closed.get("replayed"):
                st.stop_log.append(stops.summary_row(ev.key, closed, f"{fill.ts:%H:%M:%S}", fill.price))
            return
        else:
            return
        for e in events:
            self._stop_event(e, now)

    def _stops_act(self) -> str | None:
        """None if a stop hit should sell now, else why not."""
        st = self.state
        if self.s.stop_exits != "live":
            return "stop exits are in LOG mode (STOP_EXITS=log)"
        if self.store.mode != "live":
            return "the TA is in DRY-RUN"
        if st.killed:
            return "KILLED"
        if st.pause_auto_exit:
            return "auto-exit is paused"
        return None

    def _stop_event(self, e, now: datetime) -> None:
        st = self.state
        self.dirty = True
        log.info("Stop %s %s: %s", e.kind, e.key, e.message)
        if e.kind == "SHADOW_HIT":
            st.notes.append(f"{now:%H:%M:%S} {e.message}")
            return
        if e.kind == "ADD_DETECTED":
            # a big buy fills in dozens of pieces, each an add: one alert per contract per 2 minutes
            if self.clock() - self.add_alert_at.get(e.key, -1e9) < ADD_ALERT_SECONDS:
                st.notes.append(f"{now:%H:%M:%S} {e.message}")
                return
            self.add_alert_at[e.key] = self.clock()
        text = e.message
        if e.kind == "STOP_HIT":
            why_not = self._stops_act()
            if why_not is None:
                text += "\nSelling."
                self._request_stop_exit(e.key)
            else:
                text += f"\nNot sold: {why_not}."
        self.notifier.alert(text, urgent=e.urgent)

    def _request_stop_exit(self, key: str) -> None:
        """Sell the whole position (the engine skips quantity already being sold). Repeats every
        5 s while the stop is hit and the position is open; a sweep already running refuses it."""
        if self.clock() - self.stop_exit_requested.get(key, -1e9) < 5:
            return
        self.stop_exit_requested[key] = self.clock()
        self._start_sweep(lambda: self.engine.square_off(key, "stop hit"), "stop hit")

    def _run_stops(self, now: datetime) -> None:
        st = self.state
        if st is None or not st.stops:
            return
        with self.ltp_lock:
            prices = dict(self.ltp)
        at = f"{now:%H:%M:%S}"
        for key in list(st.stops):
            ex, sym = key.split(":")[:2]
            price = prices.get(f"{ex}:{sym}")
            if price:
                for e in stops.on_price(st.stops, key, price, at):
                    self._stop_event(e, now)
            t = st.stops.get(key)
            if t is not None and t["ladders"][t["active"]]["hit_at"] is not None and self._stops_act() is None:
                self._request_stop_exit(key)

    def _check_unprotected(self, now: datetime) -> None:
        """Spec: any position without an armed stop for more than 3 s is an URGENT alarm.
        Positions being squared off on sight (void trades, lockout, cool-down) are exempt."""
        st, lg = self.state, self.ledger
        if st is None or lg is None:
            return
        open_keys = {r["key"] for r in self.rows}
        for k in list(self.unprotected_since):
            if k not in open_keys or k in st.stops:
                del self.unprotected_since[k]
                self.unprotected_alerted.discard(k)
        if st.lockout or st.in_cooldown(now):
            return
        for r in self.rows:
            k = r["key"]
            c = lg.contracts.get(k)
            if k in st.stops or (c is not None and c.trade_no in st.void_trades):
                continue
            if self._hedge_row(r) or (c is not None and 0 < c.avg_cost < self.s.skip_below_price):
                continue                              # hedges carry no stop by design
            first = self.unprotected_since.setdefault(k, self.clock())
            if self.clock() - first > 3 and k not in self.unprotected_alerted:
                self.unprotected_alerted.add(k)
                self.notifier.alert(f"UNPROTECTED: {r['tradingsymbol']} x{r['quantity']} has no stop. "
                                    f"Treat it as unprotected and exit or watch it yourself.", urgent=True)

    # ================================================================ sweeps
    def _sweep_busy(self) -> bool:
        return self.sweep_thread is not None and self.sweep_thread.is_alive()

    def _start_sweep(self, fn, reason: str, report=None) -> bool:
        """Run `fn` on the sweep thread (one at a time). `report(result)` replaces the default
        exit alert. False if another sweep holds the thread: an exit refused because a /book
        holds it asks the /book to stop, and the stop retry or the positions poll sends it again."""
        if self._sweep_busy():
            if self.sweep_reason == "book" and reason != "book":
                self.book_abort = reason
            log.info("Sweep already running; %s will be retried by the positions poll", reason)
            return False
        # A /book is not an exit: it must not hold back the rules (evaluate() does nothing while
        # `exiting`). A rule that fires during one has its sweep refused, which stops the /book.
        exiting = reason != "book"
        if exiting:
            self.state.exiting = True
        self.dirty = True
        self.sweep_reason, self.book_abort = reason, ""

        def run():
            try:
                result = fn()
            except Exception as exc:  # noqa: BLE001
                log.exception("Sweep failed: %s", exc)
                self.notifier.alert(f"{'/book' if reason == 'book' else 'EXIT SWEEP'} FAILED ({reason}): {exc}. "
                                    f"{'Check Kite' if reason == 'book' else 'Exit manually'}.", urgent=True)
                result = None
            finally:
                self.dry.end_sweep()       # simulated sales stop counting: the real positions are still open
                if exiting:
                    self.state.exiting = False
                self.dirty = True
            if report is not None:
                if result is not None:
                    report(result)
            elif result is not None and not result.already_running and not result.nothing_to_do:
                self._record_dry_exit(result, reason)
                self.notifier.alert(f"Exit ({reason}): {result.summary()}", urgent=not result.flat)
            self.last_positions_poll = 0.0   # poll right away

        self.sweep_thread = threading.Thread(target=run, name="sweep", daemon=True)
        self.sweep_thread.start()
        return True

    def _record_dry_exit(self, result: SweepResult, reason: str) -> None:
        """Dry-run orders never reach Kite. Their fills are NOT booked: the books hold only the
        real account's fills, so the net the rules act on is Kite's (until 2026-11-28 they were
        booked, and every later real sale was counted twice). What the exit would have done is
        recorded instead: the net when it fired and what the simulated limit prices gave up
        against the last tick (the end-of-day summary reports both)."""
        dry = [o for o in result.placed if str(o.get("order_id", "")).startswith("DRY")]
        if not dry or self.state is None:
            return
        now, ltp = self.now_fn(), self._ltp_by_key()
        given_up = 0.0
        for o in dry:
            px = float(o.get("avg_price") or o["price"])
            mark = ltp.get(f"{o['exchange']}:{o['symbol']}")
            if mark:
                given_up += int(o["qty"]) * max(0.0, mark - px)
        self.state.dry_exits.append({
            "at": f"{now:%H:%M:%S}", "reason": reason, "net_at": round(self.net_pnl()),
            "qty": sum(int(o["qty"]) for o in dry), "orders": len(dry),
            "proceeds": round(sum(int(o["qty"]) * float(o.get("avg_price") or o["price"]) for o in dry)),
            "given_up": round(given_up),
        })
        self.dirty = True

    def _engine_notify(self, text: str, urgent: bool = False) -> None:
        self.notifier.alert(text, urgent=urgent)

    def _record_order(self, entry: dict) -> None:
        if self.state is not None:
            self.state.orders.append({k: v for k, v in entry.items() if k != "placed_at"})
            self.dirty = True

    def _dry_action(self, msg: str) -> None:
        log.info("[DRY RUN] %s", msg)
        if self.state is not None:
            self.state.notes.append(f"{self.now_fn():%H:%M:%S} DRY RUN {msg}")

    # ================================================================ messages
    def _pre_open_messages(self, now: datetime) -> None:
        st = self.state
        if not st.guardian_check_sent and at_or_after(now, self.s.guardian_check_time):
            st.guardian_check_sent = True
            self.dirty = True
            self.notifier.alert(f"Trading Assistant is running ({self.mode_label()}). "
                                f"Token OK, ticker {'connected' if self.session is None or self.session.ticker_connected else 'connecting'}. "
                                f"pnl-monitor is replaced by this service.")
        if not st.setup_sent and (at_or_after(now, self.s.guardian_check_time) or at_or_after(now, self.s.pre_open)):
            st.setup_sent = True
            self.dirty = True
            self.notifier.alert(self._setup_text())

    def _setup_text(self) -> str:
        th = self.state.thresholds
        return (f"Morning setup ({self.state.date}) — {self.mode_label()}\n"
                f"Capital {rupees(th.capital)} ({self.state.capital_source})\n"
                f"Loss: warn {rupees(-th.loss_warn1)} / {rupees(-th.loss_warn2)}, limit {rupees(-th.loss_limit)}\n"
                f"Lock: arms {rupees(th.lock_arm)}, floor {rupees(th.lock_floor)}; trail from {rupees(th.trail_start)}, "
                f"distance {rupees(th.trail_distance)}\n"
                f"Trades: {f'max {th.max_trades}' if th.max_trades > 0 else 'no cap'}, "
                f"risk/trade {rupees(th.reentry_floor_step)}; cool-down {th.cooldown_minutes} min\n"
                f"Exit all {fmt_hhmm(self.s.exit_all_time)}, no new after {fmt_hhmm(self.s.no_new_time)}\n"
                f"Weekly brake: {self.state.brake.upper().replace('_', ' ')} "
                f"({self.state.brake_days} max-loss day{'s' if self.state.brake_days != 1 else ''} earlier this week)")

    def status_text(self, now: datetime) -> str:
        st, lg = self.state, self.ledger
        if st is None or lg is None:
            return f"No session today ({now:%a %d %b}). Mode {self.mode_label()}."
        b = lg.breakdown(self._ltp_by_key())
        lines = [
            f"{now:%H:%M} {self.mode_label()}{' KILLED' if st.killed else ''}{' EXITING' if st.exiting else ''}",
            f"Net {rupees(b['net'])} (gross {rupees(b['gross'])}, charges {rupees(-b['charges'])})",
            f"Peak {rupees(st.peak)}, trough {rupees(st.trough)}",
            f"Floor {rupees(st.floor) if st.floor is not None else 'not armed'}"
            + (f" (re-entries {st.reentries})" if st.reentries else ""),
            (f"Trades {st.trades_used(lg.trades_opened)}/{st.thresholds.max_trades} used" if st.thresholds.max_trades > 0
             else f"Trades {st.trades_used(lg.trades_opened)} taken")
            + (f" ({len(st.void_trades)} squared off on sight)" if st.void_trades else ""),
        ]
        blocked = st.blocked_reason(now, self.s.no_new_time)
        if blocked:
            lines.append(f"Trading blocked: {blocked}")
        if st.brake != brake.OFF:
            lines.append(f"Weekly brake: {st.brake.upper().replace('_', ' ')} ({st.brake_days} max-loss days this week)")
        if st.stops:
            lines.append(f"Stops ({self.s.stop_ladder}, exits {self.s.stop_exits.upper()}):")
            lines += ["  " + line for line in stops.status_lines(st.stops)]
        if self.rows:
            lines.append("Open: " + ", ".join(f"{r['tradingsymbol']} x{r['quantity']}" for r in self.rows))
        if self.shorts:
            lines.append("Shorts (ignored): " + ", ".join(r["tradingsymbol"] for r in self.shorts))
        if st.reconcile:
            lines.append(f"Kite check {st.reconcile.get('at', '')}: gap {rupees(st.reconcile.get('last_gap', 0))}"
                         + (" (MISMATCH)" if self.reconcile_alerted else ""))
        if st.dry_exits:
            d = st.dry_exits[0]
            lines.append(f"Dry-run exits: {len(st.dry_exits)} (first {d['at']}, {d['reason']}, net then {rupees(d['net_at'])})")
        pauses = [n for n, on in (("auto-exit", st.pause_auto_exit), ("notifications", st.pause_notifications),
                                  ("square-off", st.pause_squareoff)) if on]
        if pauses:
            lines.append("PAUSED: " + ", ".join(pauses))
        if self.session is not None:
            age = self.clock() - self.session.last_tick_at if self.session.last_tick_at else None
            lines.append(f"Ticker {'connected' if self.session.ticker_connected else 'down'}"
                         + (f", last tick {age:.0f}s ago" if age is not None else ""))
        return "\n".join(lines)

    def _heartbeat(self, now: datetime) -> None:
        if self.session is None or not in_market_hours(now, self.s.market_open, self.s.market_close):
            return
        timeout = self.s.heartbeat_timeout_seconds
        if self.rows and self.session.last_tick_at and self.clock() - self.session.last_tick_at > timeout:
            self.notifier.alert(f"No ticks for {int(self.clock() - self.session.last_tick_at)}s with positions open. Check the connection.",
                                urgent=True, kind="heartbeat", repeat_seconds=300, any_text=True)
        if self.last_positions_ok and self.clock() - self.last_positions_ok > timeout:
            self.notifier.alert(f"Kite REST not responding for {int(self.clock() - self.last_positions_ok)}s.", urgent=True,
                                kind="heartbeat_rest", repeat_seconds=300, any_text=True)
        st = self.state
        if st and (st.pause_auto_exit or st.pause_squareoff) and self.clock() - self.last_pause_reminder > 1800:
            self.last_pause_reminder = self.clock()
            self.notifier.alert("Reminder: a pause switch is ON. /status for details.")

    def _eod_summary(self, now: datetime) -> None:
        st, lg = self.state, self.ledger
        if st is None or lg is None or st.summary_sent or not at_or_after(now, self.s.summary_time):
            return
        st.summary_sent = True
        self.dirty = True
        b = lg.breakdown(self._ltp_by_key())
        exits = [o for o in st.orders if o.get("action") == "place"]
        self.notifier.alert(
            f"End of day {st.date} ({self.mode_label()})\n"
            f"Gross {rupees(b['gross'])}, charges {rupees(-b['charges'])} (flat-rate estimate {rupees(-lg.flat_charge_estimate())}), "
            f"net {rupees(b['net'])}\n"
            f"Trades {lg.trades_opened} opened / {lg.trades_closed} closed; peak {rupees(st.peak)}, trough {rupees(st.trough)}\n"
            f"Lockout: {st.lockout_reason or 'none'}; re-entries {st.reentries}; exit orders {len(exits)}; "
            f"turnover {rupees(b['turnover'])}\n"
            f"{slippage.summary(st.slippage)}\n"
            f"{stops.compare(st.stop_log)}"
            + self._dry_exit_lines(b["net"])
            + (f"\nBooks vs Kite: largest gap {rupees(st.reconcile.get('max_gap', 0))}"
               + (f", {st.reconcile['alerts']} mismatch alert(s)" if st.reconcile.get("alerts") else "")
               if st.reconcile else "")
            + (f"\n{self._week_lines(now.date())}"
               if brake.monday(next_trading_day(now.date())) != brake.monday(now.date()) else ""))

    def _dry_exit_lines(self, actual_net: float) -> str:
        """Dry-run: the first simulated exit against the day's real result. The first one is
        the one that counts: in live mode it would have closed the book there, and the rest
        of the day would have been a different day."""
        exits = self.state.dry_exits
        if not exits:
            return ""
        d = exits[0]
        would = d["net_at"] - d["given_up"]
        return (f"\nDry-run: first exit {d['at']} ({d['reason']}) at net {rupees(d['net_at'])}, "
                f"about {rupees(would)} after the simulated limit prices; the day ended {rupees(actual_net)} "
                f"({len(exits)} simulated exit(s) in all)")

    # ================================================================ telegram
    def _telegram_loop(self) -> None:
        while not self.stop.is_set():
            cmds, offset = self.tg.fetch_commands(self.store.telegram_offset, self.s.telegram_poll_timeout)
            if offset != self.store.telegram_offset:
                self.store.telegram_offset = offset
            for c in cmds:
                self.commands.put(c.text)
            if not cmds:
                self.sleep(1.0)

    def _handle_commands(self, now: datetime) -> None:
        while True:
            try:
                text = self.commands.get_nowait()
            except queue.Empty:
                return
            try:
                reply = self.handle_command(text, now)
            except Exception as exc:  # noqa: BLE001
                log.exception("Command %r failed: %s", text, exc)
                reply = f"Command failed: {exc}"
            if reply:
                self.tg.send(reply)

    def handle_command(self, text: str, now: datetime) -> str:
        name, args = parse_command(text)
        st = self.state
        if name == "status":
            return self.status_text(now)
        if name == "kill":
            if st is None:
                self.store.kill_pending = True
                return "KILLED for the next trading day: no orders will be placed that day. Alerts continue."
            st.killed = True
            self.dirty = True
            return "KILLED: no orders will be placed for the rest of today, even after a restart. Alerts continue."
        if name in ("live", "dryrun"):
            if (is_trading_day(now.date()) and not before(now, self.s.pre_open)
                    and before(now, self.s.market_close)):
                return (f"/{name} is only accepted before {fmt_hhmm(self.s.pre_open)} "
                        f"or after {fmt_hhmm(self.s.market_close)}.")
            rules = [a.lower() for a in args]
            unknown = [r for r in rules if r not in LIVE_RULE_NAMES]
            if name == "live" and unknown:
                return f"Unknown rule {', '.join(unknown)}. Use /live (everything) or /live {' | '.join(LIVE_RULE_NAMES)}."
            if name == "live" and rules:
                self.store.mode, self.store.live_rules = "dryrun", rules
            else:
                self.store.mode, self.store.live_rules = ("live" if name == "live" else "dryrun"), []
            if st is not None:
                st.mode = self.store.mode
            extra = ("\nThese rules' exits are REAL orders; the others only alert." if self.store.live_rules else "")
            return f"Mode is now {self.mode_label()}.{extra}"
        if name == "exitall":
            if st is None or self.engine is None:
                return "No session today."
            st.lockout = True
            st.lockout_reason = "manual /exitall"
            st.lockout_at = now.isoformat()
            self._act(Event("MANUAL_EXIT", "Manual exit-all requested.", urgent=True, exit_all=True, reason="manual"), now)
            return "Exit-all started; lockout for the day."
        if name == "set":
            return self._handle_set(args, now)
        if name == "book":
            return self._handle_book(args, now)
        pause_map = {
            "pause": ("pause_auto_exit", True, "Auto-exit PAUSED: rules alert only, no exit orders."),
            "resume": ("pause_auto_exit", False, "Auto-exit resumed."),
            "stop": ("pause_notifications", False, None),
            "start": ("pause_notifications", False, "Notifications on."),
            "pause_squareoff": ("pause_squareoff", True, "Square-off PAUSED: new positions during lockout and NIFTY lots over the cap are alerted, not sold."),
            "resume_squareoff": ("pause_squareoff", False, "Square-off resumed (lockout and NIFTY lot cap)."),
        }
        if name in pause_map:
            if st is None:
                return "No session today."
            field_, value, msg = pause_map[name]
            if name == "stop":
                st.pause_notifications = True
                self.dirty = True
                return "Notifications muted (URGENT alerts still come through). /start to unmute."
            setattr(st, field_, value)
            self.dirty = True
            st.notes.append(f"{now:%H:%M:%S} /{name}")
            return msg
        if name in ("help", "start_help"):
            return ("/status /kill /live /dryrun /exitall /book <50 = percent | 1300 = quantity | 100 = all> "
                    "/set [name value [force]] /pause /resume /stop /start /pause_squareoff /resume_squareoff")
        return f"Unknown command: {text[:30]}"

    # ================================================================ /book
    def _handle_book(self, args: list[str], now: datetime) -> str:
        """Spec "The /book command". Sells part of one position at the best bid; the stop stays
        and keeps trailing the rest. Allowed in lockout and cool-down (it only reduces a
        position); not a trade. Real only where an exit would be: /live, or a dry-run simulation."""
        st = self.state
        if st is None or self.engine is None:
            return "No session today."
        ask, selector, err = bk.parse_book_args(args)
        if err:
            return err
        if st.killed:
            return "KILLED: no orders today, /book included. Sell in Kite."
        rows = list(self.rows)
        if not rows:
            return "No open position to book."
        if selector:
            picked = [r for r in rows if r["key"] == selector] or \
                     [r for r in rows if r["tradingsymbol"].upper() == selector.upper()]
            if len(picked) != 1:
                return f"No single open position matches {selector}. Open: " + \
                       ", ".join(f"{r['tradingsymbol']} x{r['quantity']}" for r in rows)
            row = picked[0]
        elif len(rows) == 1:
            row = rows[0]
        else:
            self.tg.send_buttons(f"/book {args[0]}: which position?",
                                 [(f"{r['tradingsymbol']} x{r['quantity']}", f"/book {args[0]} {r['key']}") for r in rows])
            return ""
        engine = self._engine_for("manual book")
        if engine is None:
            return f"Not sent: only {', '.join(self.store.live_rules)} is live. Sell in Kite yourself."
        dry = self._simulated(engine)
        try:
            resting = resting_sell_qty(self.real.orders(), row)
        except Exception as exc:  # noqa: BLE001
            return f"/book not sent: could not read orders ({exc})."
        qty, note = bk.book_quantity(ask, row["quantity"], row["lot_size"], resting)
        if qty <= 0:
            return f"/book {row['tradingsymbol']}: {note}."
        if self._sweep_busy():
            return "/book not sent: an exit is running. Try again in a few seconds."
        key = row["key"]
        st.notes.append(f"{now:%H:%M:%S} /book {' '.join(args[:1])} {row['tradingsymbol']}: {qty} of {row['quantity']}")
        self.dirty = True
        self._start_sweep(lambda: engine.book(key, qty, should_abort=lambda: self._book_abort(key)), "book",
                          report=lambda r: self._book_report(r, row, qty, note, dry))
        return (f"{'DRY RUN ' if dry else ''}/book {row['tradingsymbol']}: selling {qty} of {row['quantity']} at the best bid"
                + (f" ({note})" if note else "") + ".")

    def _book_abort(self, key: str) -> str:
        """Why a running /book must give way, or "": its stop was hit and will sell, or an exit
        was refused because the /book holds the sweep."""
        if self.book_abort:
            return f"{self.book_abort} needs the exit"
        t = self.state.stops.get(key) if self.state else None
        if t is not None and t["ladders"][t["active"]]["hit_at"] is not None and self._stops_act() is None:
            return "its stop was hit"
        return ""

    def _book_report(self, result: SweepResult, row: dict, asked: int, note: str, dry: bool) -> None:
        sym = row["tradingsymbol"]
        if result.already_running:
            self.notifier.alert(f"/book {sym} not sent: an exit is running.")
            return
        if result.nothing_to_do:
            self.notifier.alert(f"/book {sym}: nothing sold; the position is closed or covered by resting sell orders.")
            return
        st = self.state
        c = self.ledger.contracts.get(row["key"]) if self.ledger else None
        cost = c.avg_cost if c is not None and c.avg_cost else row["average_price"]
        t = st.stops.get(row["key"])
        stop = stops.active_stop(st.stops, row["key"])
        stage = t["ladders"][t["active"]]["stage"] if t else ""
        left = result.position_before - (0 if dry else result.filled)
        extra = [note] if note else []
        if result.aborted:
            extra.append(f"Stopped early: {result.aborted}")
        if result.still_open:
            extra.append("Unfilled after the re-prices, cancelled: " + ", ".join(result.still_open))
        if result.failed:
            extra.append("FAILED: " + "; ".join(result.failed))
        self.notifier.alert(bk.booked_reply(sym, result.filled, result.avg_fill, cost, left, stop, stage, asked, dry, ". ".join(extra)),
                            urgent=bool(result.failed))
        self.last_positions_poll = 0.0

    # ================================================================ pinned live summary
    def _pinned_summary(self, now: datetime) -> None:
        """Spec "Seeing your stops": one pinned message, edited every PINNED_SUMMARY_SECONDS and
        on any change, during market hours; one last edit after the close."""
        st, lg = self.state, self.ledger
        if st is None or lg is None or self.s.pinned_summary_seconds <= 0:
            return
        market = in_market_hours(now, self.s.market_open, self.s.market_close)
        closed = at_or_after(now, self.s.market_close)
        if not market and not (closed and self.pinned_closed_for != st.date):
            return
        body = (st.date, self._pinned_body(now, closed))
        since = self.clock() - self.pinned_at
        if not closed and since < self.s.pinned_summary_seconds and (body == self.pinned_body or since < 1.0):
            return
        self.pinned_at, self.pinned_body = self.clock(), body
        if closed:
            self.pinned_closed_for = st.date
        self.pinned.post(st.date, bk.summary_text(*body[1], updated=f"{now:%H:%M:%S}"))

    def _pinned_body(self, now: datetime, closed: bool) -> tuple:
        st, lg = self.state, self.ledger
        ltp = self._ltp_by_key()
        orders: list[dict] = []
        if self.rows and not closed:
            try:
                orders = self.real.orders()
            except Exception as exc:  # noqa: BLE001
                log.warning("orders() failed for the pinned summary: %s", exc)
        positions = []
        for r in self.rows:
            t = st.stops.get(r["key"])
            tps = [o for o in orders if is_open_order(o) and o.get("transaction_type") == "SELL"
                   and o.get("order_type") == "LIMIT" and same_contract(o, r)
                   and not str(o.get("tag") or "").startswith(TAG_PREFIX)]
            positions.append({
                "symbol": r["tradingsymbol"], "qty": r["quantity"], "avg": r["average_price"],
                "ltp": ltp.get(f"{r['exchange']}:{r['tradingsymbol']}") or r.get("last_price"),
                "stop": stops.active_stop(st.stops, r["key"]),
                "stage": (t["ladders"][t["active"]]["stage"] + (" HIT" if t["ladders"][t["active"]]["hit_at"] else "")) if t else "",
                "tp": ", ".join(f"{int(o.get('pending_quantity') or o.get('quantity') or 0)}@{float(o.get('price') or 0):g}"
                                for o in tps),
                "hedge": self._hedge_row(r),
            })
        trades = (f"trades {st.trades_used(lg.trades_opened)}/{st.thresholds.max_trades}" if st.thresholds.max_trades > 0
                  else f"trades {st.trades_used(lg.trades_opened)}")
        blocked = st.blocked_reason(now, self.s.no_new_time)
        header = (f"LIVE SUMMARY {self.mode_label()}{' KILLED' if st.killed else ''}{' EXITING' if st.exiting else ''}"
                  + (" (market closed)" if closed else ""))
        footer = f"Blocked: {blocked}" if blocked and not closed else ""
        return (header, positions, self.net_pnl(), trades, st.floor, footer)

    def _handle_set(self, args: list[str], now: datetime) -> str:
        st = self.state
        if st is None:
            return "No session today."
        th = st.thresholds
        if not args:
            return "Settable (today only):\n" + "\n".join(f"{n} = {getattr(th, n)}" for n in Thresholds.SETTABLE)
        if len(args) < 2:
            return "Usage: /set <name> <value> [force]"
        name, raw = args[0].lower(), args[1]
        force = len(args) > 2 and args[2].lower() == "force"
        if name not in Thresholds.SETTABLE:
            return f"Unknown setting {name}. /set alone lists them."
        try:
            new = int(raw) if name in ("max_trades", "cooldown_minutes", "nifty_max_lots") else float(raw)
        except ValueError:
            return f"Bad value {raw!r}."
        if new < 0:
            return "Values are magnitudes; use a positive number (loss_limit 200000 means -2L)."
        old = getattr(th, name)
        change = classify_change(name, old, new)
        if change == "same":
            return f"{name} is already {old}."
        market = in_market_hours(now, self.s.market_open, self.s.market_close)
        if change == "loosen" and market and not force:
            return (f"{name} {old} -> {new} LOOSENS the rule during market hours. "
                    f"Refused. Add 'force' if you mean it: /set {name} {raw} force")
        setattr(th, name, new)
        if name == "lock_floor" and st.lock_armed and st.floor is not None:
            st.floor = max(st.floor, float(new)) if change == "tighten" else float(new)
        st.settings_changes.append({"at": now.strftime("%H:%M:%S"), "name": name, "old": old, "new": new,
                                    "change": change, "forced": force})
        self.dirty = True
        note = f"/set {name} {old} -> {new} ({change}{', FORCED' if force else ''})"
        self.notifier.alert(note, urgent=force)
        return note + ". Lasts for today."

    # ================================================================ persistence
    def _persist(self) -> None:
        if self.state is None or not self.dirty or self.clock() - self.last_save < 1.0:
            return
        try:
            save_day_record(self.s.state_dir, self.state.to_dict())
            self.last_save = self.clock()
            self.dirty = False
        except Exception as exc:  # noqa: BLE001
            log.error("Could not save day record: %s", exc)


# ==================================================================== wiring

def build_live_service(settings: Settings) -> Service:
    from .kite_io import KiteSession
    store = Store(settings.state_dir)
    telegram = Telegram(settings.telegram_bot_token, settings.telegram_chat_id, settings.telegram_user_id, settings.ntfy_topic)
    holder: dict = {}

    def on_ticks(ticks):
        holder["svc"].on_ticks(ticks)

    def on_order_update(data):
        holder["svc"].on_order_update(data)

    session = KiteSession(settings.kite_api_key, settings.access_token_path, on_ticks, on_order_update)
    svc = Service(settings, store, telegram, KiteBroker(session.kite), session=session)
    holder["svc"] = svc
    return svc


def setup_logging(log_file) -> None:
    fmt = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"
    handlers = [logging.StreamHandler()]
    try:
        handlers.append(logging.FileHandler(log_file))
    except OSError:
        pass
    logging.basicConfig(level=logging.INFO, format=fmt, handlers=handlers)
    logging.getLogger("kiteconnect").setLevel(logging.WARNING)
