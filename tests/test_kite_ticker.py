"""start_ticker connects on the reactor's thread once the reactor runs (2026-12-11)."""
import sys
import types

from ta import kite_io


class FakeTicker:
    made = []

    def __init__(self, api_key, token):
        self.connected_with, self.closed = None, False
        FakeTicker.made.append(self)

    def connect(self, threaded=False):
        self.connected_with = threaded

    def close(self):
        self.closed = True


def make_session(monkeypatch, running):
    calls = []
    reactor = types.SimpleNamespace(running=running, callFromThread=lambda fn, *a: calls.append((fn, a)))
    monkeypatch.setitem(sys.modules, "twisted.internet", types.SimpleNamespace(reactor=reactor))
    monkeypatch.setitem(sys.modules, "kiteconnect", types.SimpleNamespace(KiteTicker=FakeTicker))
    s = object.__new__(kite_io.KiteSession)
    s.api_key, s.token, s.kws, s.ticker_connected = "k", "t", None, False
    return s, calls


def test_first_ticker_connects_directly(monkeypatch):
    s, calls = make_session(monkeypatch, running=False)
    s.start_ticker()
    assert s.kws.connected_with is True and calls == []


def test_a_fresh_ticker_connects_on_the_reactor_thread(monkeypatch):
    s, calls = make_session(monkeypatch, running=True)
    s.start_ticker()
    assert s.kws.connected_with is None            # not from this thread
    assert len(calls) == 1
    fn, args = calls[0]
    fn(*args)                                      # what the reactor thread runs
    assert s.kws.connected_with is True
