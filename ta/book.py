"""
/book and the pinned live summary. Pure: no Kite, no Telegram, no clock.

/book (spec "The /book command"):
  /book 50     books 50% of the position (a value of 100 or less is a percent; 100 closes it)
  /book 1300   books 1,300 (a value over 100 is a quantity)
Rounded down to whole lots, at least 1 lot, at most what is free to sell: the position less
every SELL already resting on it (anyone's: the TA's, OptionX's, yours), so a /book can never
add up with another order to a short. The stop level stays; trailing continues on the rest.

Stops live in the TA (stop_mode = ta), so there is no exchange SL order to shrink first; the
spec's SL-order steps apply only once stop_mode = exchange or ta+gtt exists.
"""

from __future__ import annotations

from dataclasses import dataclass

PERCENT_MAX = 100   # /book N with N <= this is a percent of the position


@dataclass(frozen=True)
class BookAsk:
    value: float
    percent: bool


def parse_book_args(args: list[str]) -> tuple[BookAsk | None, str | None, str]:
    """(ask, position selector or None, error). '/book 50', '/book 50%', '/book 1300',
    '/book 50 NFO:NIFTY26N0525000CE:MIS' (the buttons send the key)."""
    if not args:
        return None, None, "Usage: /book 50 (percent) | /book 1300 (quantity) | /book 100 (all)"
    raw = args[0].strip().rstrip("%")
    try:
        value = float(raw.replace(",", ""))
    except ValueError:
        return None, None, f"Bad amount {args[0]!r}. Usage: /book 50 | /book 1300 | /book 100"
    if value <= 0:
        return None, None, "The amount must be more than 0."
    percent = args[0].strip().endswith("%") or value <= PERCENT_MAX
    if percent and value > PERCENT_MAX:
        return None, None, f"{args[0]} is more than 100%."
    if not percent and value != int(value):
        return None, None, f"A quantity must be a whole number, not {args[0]}."
    return BookAsk(value, percent), (args[1] if len(args) > 1 else None), ""


def book_quantity(ask: BookAsk, position: int, lot_size: int, resting_sells: int) -> tuple[int, str]:
    """(quantity to sell, note). 0 with a reason when nothing can be sold.

    Whole lots, at least one lot, never more than position - resting_sells. Closing the
    whole position (100%, or a quantity >= the position) sells every free unit, a stub
    included."""
    lot = max(1, int(lot_size))
    free = max(0, int(position) - max(0, int(resting_sells)))
    if free <= 0:
        held = f" ({resting_sells} already in resting sell orders)" if resting_sells else ""
        return 0, f"nothing free to sell{held}"
    wants_all = (ask.percent and ask.value >= PERCENT_MAX) or (not ask.percent and ask.value >= position)
    if wants_all:
        note = "" if free == position else f"capped at {free}: {resting_sells} already in resting sell orders"
        return free, note
    raw = position * ask.value / 100 if ask.percent else ask.value
    qty = max(lot, int(raw // lot) * lot)
    note = ""
    if qty > free:
        qty = (free // lot) * lot or free
        note = f"capped at {qty}: {resting_sells} already in resting sell orders"
    elif qty != raw:
        note = f"rounded to {qty // lot} lot{'s' if qty // lot != 1 else ''}"
    return qty, note


def booked_reply(symbol: str, sold: int, avg_price: float | None, cost: float, left: int,
                 stop: float | None, stage: str, asked: int, dry: bool, note: str = "") -> str:
    """Spec: quantity sold, average price, P&L booked, quantity left, current stop."""
    head = "DRY RUN /book" if dry else "/book"
    if sold <= 0:
        text = f"{head} {symbol}: nothing sold of {asked}"
    else:
        pnl = sold * ((avg_price or 0.0) - cost)
        text = (f"{head} {symbol}: sold {sold}{'' if sold == asked else f' of {asked}'} @ {avg_price:g}, "
                f"P&L {'+' if pnl >= 0 else '-'}₹{abs(pnl):,.0f} (vs avg {cost:g})")
    text += f"; left {left}"
    text += f", stop {stop:g} ({stage})" if stop is not None else ", no stop"
    if note:
        text += f". {note}"
    if dry:
        text += ". Simulated: nothing was sent, your position is unchanged."
    return text


# ---------------------------------------------------------------- pinned live summary

def summary_text(header: str, positions: list[dict], net: float, trades: str, floor: float | None,
                 footer: str = "", updated: str = "") -> str:
    """The pinned message. `positions`: dicts with symbol, qty, avg, ltp, stop, stage,
    tp (resting take-profit 'qty@price' or ''), hedge (bool)."""
    lines = [header]
    if not positions:
        lines.append("No open positions")
    for p in positions:
        ltp = p.get("ltp")
        pnl = (ltp - p["avg"]) * p["qty"] if ltp else None
        line = f"{p['symbol']} x{p['qty']} @ {p['avg']:g}"
        line += f" | LTP {ltp:g}" if ltp else " | LTP ?"
        if pnl is not None:
            line += f" ({'+' if pnl >= 0 else '-'}₹{abs(pnl):,.0f})"
        if p.get("hedge"):
            line += " | hedge, no stop"
        elif p.get("stop") is not None:
            line += f" | stop {p['stop']:g} {p.get('stage', '')}".rstrip()
        else:
            line += " | NO STOP"
        if p.get("tp"):
            line += f" | TP {p['tp']}"
        lines.append(line)
    lines.append(f"Net {'+' if net >= 0 else '-'}₹{abs(net):,.0f} | {trades} | "
                 + (f"floor {'+' if floor >= 0 else '-'}₹{abs(floor):,.0f}" if floor is not None else "floor not armed"))
    if footer:
        lines.append(footer)
    lines.append(f"updated {updated}")
    return "\n".join(lines)
