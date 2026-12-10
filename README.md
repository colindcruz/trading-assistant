# Trading Assistant — Phase 1: Account Guardian

One service that watches net day P&L on bought NIFTY and SENSEX options in a Zerodha
account, places real exit orders when a rule trips, and stops new trading once the day is
over. It replaces `pnl-monitor` and `long-option-live` on the droplet.

Spec and decisions: https://claude.ai/artifact/6LngquB8RRehHFjzsQX8Hb

## What it enforces

| Rule | At ₹20L capital |
|---|---|
| Loss warnings | −₹2.5L, −₹4L (alerts; fixed rupees at any capital) |
| Loss limit | −₹5L (fixed rupees): exit all, lockout for the day |
| Profit lock | arms at +₹2L with a floor at +₹1.33L; from a +₹2.5L peak the floor trails ₹68k below the peak, never down |
| Lock exit | net at the floor: exit all, 3-minute cool-down, then re-entry allowed with the floor ₹50k lower |
| Trade cap | 4 trades; a 5th is squared off; when the 4th closes, lockout |
| Time | 15:06 exit all; no new positions after 15:10; summary after 15:45 (the market closes at 15:45) |
| NIFTY lot cap | At most 30 lots per NIFTY contract (`MAX_LOTS_NIFTY`, 0 = off); a fill above it is squared off, only the excess |

Net P&L = booked + open (marked to live ticks) − charges computed per fill.
Capital is Kite's `opening_balance` plus pledged-holdings `collateral`, read before the open and fixed for the day.

## Telegram

`/status`, `/kill`, `/live`, `/dryrun` (both only before 09:15), `/exitall`,
`/set` (list) or `/set <name> <value> [force]`, `/pause` `/resume` (auto-exit),
`/stop` `/start` (notifications), `/pause_squareoff` `/resume_squareoff`.

`/book 50` sells 50% of a position, `/book 1300` sells 1,300, `/book 100` closes it (100 or
less is a percent; more is a quantity). Whole lots, at the best bid, re-priced up to 3 times,
then the rest is cancelled. It never touches other orders and never sells what a resting
SELL already covers. With several positions open, buttons pick one. The stop stays and keeps
trailing the rest. Real in `/live`, simulated in dry-run, refused when only some rules are live.

A pinned message shows each position (quantity, average, LTP, stop and stage, resting
take-profit), net, trades and the lock floor, edited every 5 s in market hours.

`/live lotcap` makes only the NIFTY lot cap's square-offs real; `/set nifty_max_lots 40` changes the cap
for the day (raising it is loosening). Unlike the other square-offs it keeps your stop-loss and
take-profit on the contract: they are cut down (take-profits first) to the lots left after the sale, so
together they never cover more than the position. If Kite refuses or does not confirm the cut, they are
cancelled instead, as the cap must still be applied.

Loosening a rule during market hours needs `force`. Pauses expire at the next session.
Only `TELEGRAM_USER_ID` is accepted.

## Run locally

```
python -m venv venv && venv\Scripts\pip install -r requirements.txt
copy .env.example .env   # fill in
venv\Scripts\python -m pytest -q
venv\Scripts\python -m ta
```

Deployment: see `deploy.md`. Replay of a Zerodha tradebook: `python replay/replay_october.py <tradebook.csv>`.

## Layout

`ta/rules.py` and `ta/ledger.py` are pure (no I/O) and carry the logic. `ta/exit_engine.py`
runs the exit sweep against a `Broker` (`ta/broker.py`: Kite, dry-run, or a test fake).
`ta/service.py` is the loop. `ta/exit_logic.py` is copied from the quick-exit dashboard.
