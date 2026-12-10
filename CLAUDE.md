# Trading Assistant — context for Claude

Phase 1 "Account Guardian" for Colin's Zerodha account: watches net day P&L on bought
NIFTY/SENSEX options and places real exit orders. Replaces `pnl-monitor` (and
`long-option-live`) on the droplet.

- **Spec and all decisions:** https://claude.ai/artifact/6LngquB8RRehHFjzsQX8Hb (read it first).
- **Run:** `venv\Scripts\python -m ta`. **Tests:** `venv\Scripts\python -m pytest -q` (all must pass).
- **Deploy:** `deploy.md`. Droplet 157.245.102.152 (Ubuntu 24.04, user `pnlmon`, `/opt/<service>`),
  reachable as `root@157.245.102.152` with the ED25519 key. Its address is the Kite-whitelisted
  static IP; API orders from anywhere else are rejected.
- **Token file:** `/opt/pnl-monitor/.access_token`, refreshed 08:45 IST by `auto_token.py` (cron).
- **Old code for reference:** github.com/colindcruz/zerodha-pnl-monitor (`with-websockets/pnl_monitor.py`
  is the retired live monitor; its exit path ran for real on 2026-09-16) and the quick-exit
  dashboard (`trading-dashboard/exit_logic.py`, copied into `ta/exit_logic.py`).
- **Data for replays:** Console tradebook export (Google Drive: `colin drive/investments/`), and
  1-minute option candles on the droplet at `/opt/pnl-monitor/option_data_archive/{NIFTY,SENSEX}/<date>.json`
  (archived nightly; not recoverable if a night is missed). `replay/replay_october.py` runs the
  account rules over a tradebook (what-ifs: `target`, `lock_ends_day`, `--qty-scale`);
  `replay/trade_ladder_sim.py` compares per-trade ladders at rulebook size, with slippage and a
  day-level loss limit (`run_day`); `replay/trade_adds_sim.py` tests stop policies on adds.

## Conventions

- `ta/rules.py`, `ledger.py`, `stops.py`, `brake.py`, `slippage.py`, `watchlist.py` and `book.py` are pure:
  no I/O, fully unit-tested. Keep them that way.
- Every order goes through `ta/broker.py`; `DryRunBroker` simulates fills. Never a raw MARKET order
  (Kite rejects it); LIMIT sells below the bid inside the LPP band, prices rounded to tick.
- One exit sweep at a time; never sell what the TA is already selling (2026-09-09 near-miss).
- Thresholds are percentages of the day's capital (Kite `opening_balance` + pledged `collateral`,
  decided 2026-11-02), fixed at the open; `/set`
  can change them for the day, loosening needs `force` during market hours.
- Exception: the loss limit and warnings are fixed rupees (`LOSS_*_RS`, decided 2026-11-28):
  -5L limit, warnings -2.5L / -4L, halved by the weekly brake (was -3.5L earlier the same day; the
  November replay had -3.5L firing early on recovery days at current size). 0 falls back to the percentage.
- Hedges: bought options with LTP under ₹10 (`SKIP_BELOW_PRICE`, decided 2026-11-28) are never sold
  by any exit, get no stop, and alone never trigger an exit; their P&L still counts in net.
- No daily trade cap (`MAX_TRADES=0`, decided 2026-10-31); the loss limit ends the day.
- NIFTY lot cap (`MAX_LOTS_NIFTY=30`, decided 2026-12-09): a NIFTY contract (both products) above the cap
  has only the excess squared off. The fill rule only detects (`LOT_CAP_OVER`, skipped when a lockout or
  trade-cap square-off already sells that fill); `Service._enforce_lot_cap` on the positions poll is the one
  place that sells, from Kite's positions less our pending sells, so nothing is sold twice. It is also the
  retry, the missed-fill backstop and what applies a lowered cap. Live rule `lotcap`; `/set nifty_max_lots`.
  Positions squared off on sight (lockout, cool-down) are void trades and are not counted.
- Modes: `/dryrun`; `/live <rule>` (e.g. `/live lock`) makes only that rule's exits real while the
  others alert without simulating; `/live` is everything. Per-trade stops sell only with
  `STOP_EXITS=live` AND `/live`; otherwise they alert and record (v1 and wide ladders side by side).
- `/book` (`ExitEngine.book`) is the one sell that is not an exit: it cancels nothing, sells at most
  position − every resting SELL (anyone's), does not set `exiting` (rules keep running), and gives way
  when its stop is hit or an exit is refused because it holds the sweep. Real only where an exit is.
- The books hold only real fills, in every mode (fixed 2026-11-28). A dry-run exit is simulated and
  logged (`DRY` orders, `dry_exits`) but never booked, and the real positions it "sold" are then the
  trader's (no repeat sweeps). Positions polls read the real broker, never `DryRunBroker`, whose
  simulated sales only count inside their own sweep. Every poll compares the TA's gross with Kite's
  positions `pnl` (`RECONCILE_ALERT_RS`, 10k for 60 s -> one URGENT alert).
- Deploy = `git archive HEAD` to the droplet, `pytest` there, `systemctl restart trading-assistant`;
  `/opt/trading-assistant/DEPLOYED_COMMIT` records what runs. Mode and live rules live in `store.json`.

## Status

The spec's last section, "Open items", is the to-do list; keep it current. As of 2026-10-31:
deployed in dry-run (`ab5f1bb`, 2026-12-11: ticker restarts on the reactor thread after an overnight give-up; heartbeat alerts every 5 min at most; no Telegram calls during a 429; before it `42e01c0`, 2026-12-10: a restart replays the day's fills without re-judging them (missed fills judged at their own time), market close 15:45 (summary 15:45, close-of-day 15:55); before it `ca3ba0c`, 2026-12-09: lot cap keeps your stop-loss, cut to the lots left; before it `5dbc16f`, 2026-12-09: `/book`, pinned live summary and NIFTY lot cap 30; before that `5ce7c8f`, lot cap alone; before that `1f29d03`, 2026-11-28: fixed -5L loss limit; dry-run books fixed, Kite check; hedges under ₹10 never exited) with the stop/trail engine (log mode), weekly brake, slippage
logging and near-the-money watchlist. First session Monday 2026-11-02; `/live lock` planned from
Tuesday if Monday's checks pass. Code is frozen while Colin is away (2026-11-02 to about
2026-11-14). `/book` and the pinned live summary are built (2026-12-09, spec "The /book command" and
"Pinned live summary"). Next: rerun the replays on November's day files and candles, decide v1 vs wide,
check real slippage.
