"""/book quantity rules and the pinned summary text (pure)."""

from ta.book import BookAsk, book_quantity, booked_reply, parse_book_args, summary_text


def test_parse_percent_quantity_and_selector():
    assert parse_book_args(["50"]) == (BookAsk(50.0, True), None, "")
    assert parse_book_args(["100"]) == (BookAsk(100.0, True), None, "")
    assert parse_book_args(["1300"]) == (BookAsk(1300.0, False), None, "")
    assert parse_book_args(["1,300"]) == (BookAsk(1300.0, False), None, "")
    assert parse_book_args(["25%", "NFO:X:MIS"]) == (BookAsk(25.0, True), "NFO:X:MIS", "")
    assert parse_book_args([])[2].startswith("Usage")
    assert "Bad amount" in parse_book_args(["half"])[2]
    assert "more than 0" in parse_book_args(["0"])[2]
    assert "more than 100%" in parse_book_args(["150%"])[2]
    assert "whole number" in parse_book_args(["130.5"])[2]


def test_percent_rounds_down_to_whole_lots():
    assert book_quantity(BookAsk(50, True), 2600, 65, 0) == (1300, "")
    qty, note = book_quantity(BookAsk(30, True), 2600, 65, 0)       # 780 -> 12 lots
    assert qty == 780 and note == ""
    qty, note = book_quantity(BookAsk(33, True), 2600, 65, 0)       # 858 -> 13 lots = 845
    assert qty == 845 and "13 lots" in note


def test_at_least_one_lot():
    assert book_quantity(BookAsk(1, True), 2600, 65, 0)[0] == 65
    assert book_quantity(BookAsk(101, False), 2600, 65, 0)[0] == 65   # 101 -> 1 lot


def test_quantity_and_all():
    assert book_quantity(BookAsk(1300, False), 2600, 65, 0) == (1300, "")
    assert book_quantity(BookAsk(100, True), 2600, 65, 0) == (2600, "")
    assert book_quantity(BookAsk(5000, False), 2600, 65, 0) == (2600, "")
    assert book_quantity(BookAsk(100, True), 2610, 65, 0) == (2610, "")   # closing sells a stub too


def test_never_more_than_the_free_quantity():
    qty, note = book_quantity(BookAsk(100, True), 2600, 65, 1950)
    assert qty == 650 and "1950 already in resting sell orders" in note
    qty, note = book_quantity(BookAsk(50, True), 2600, 65, 1950)    # wants 1300, only 650 free
    assert qty == 650 and "capped" in note
    assert book_quantity(BookAsk(50, True), 2600, 65, 2600) == (0, "nothing free to sell (2600 already in resting sell orders)")


def test_reply_has_sold_price_pnl_left_and_stop():
    text = booked_reply("NIFTY26N0525000CE", 1300, 230.0, 200.0, 1300, 212.0, "trail", 1300, dry=False)
    assert text == ("/book NIFTY26N0525000CE: sold 1300 @ 230, P&L +₹39,000 (vs avg 200); "
                    "left 1300, stop 212 (trail)")
    dry = booked_reply("X", 65, 190.0, 200.0, 130, None, "", 65, dry=True, note="rounded")
    assert dry.startswith("DRY RUN /book X: sold 65 @ 190, P&L -₹650") and "no stop. rounded." in dry
    assert "Simulated" in dry
    none = booked_reply("X", 0, None, 200.0, 130, 180.0, "initial", 65, dry=False)
    assert none.startswith("/book X: nothing sold of 65; left 130")


def test_summary_text():
    text = summary_text("LIVE SUMMARY LIVE", [
        {"symbol": "NIFTY26N0525000CE", "qty": 2600, "avg": 200.0, "ltp": 215.0, "stop": 200.0, "stage": "breakeven",
         "tp": "650@260", "hedge": False},
        {"symbol": "NIFTY26N0524000PE", "qty": 650, "avg": 6.0, "ltp": 5.5, "stop": None, "stage": "", "tp": "", "hedge": True},
        {"symbol": "SENSEX26N0682000CE", "qty": 20, "avg": 300.0, "ltp": None, "stop": None, "stage": "", "tp": "", "hedge": False},
    ], net=38_675.0, trades="trades 2", floor=None, footer="Blocked: cool-down (60s left)", updated="10:00:05")
    lines = text.splitlines()
    assert lines[1] == "NIFTY26N0525000CE x2600 @ 200 | LTP 215 (+₹39,000) | stop 200 breakeven | TP 650@260"
    assert lines[2] == "NIFTY26N0524000PE x650 @ 6 | LTP 5.5 (-₹325) | hedge, no stop"
    assert lines[3] == "SENSEX26N0682000CE x20 @ 300 | LTP ? | NO STOP"
    assert lines[4] == "Net +₹38,675 | trades 2 | floor not armed"
    assert lines[-2:] == ["Blocked: cool-down (60s left)", "updated 10:00:05"]
    assert "No open positions" in summary_text("H", [], 0.0, "trades 0", 1000.0)
