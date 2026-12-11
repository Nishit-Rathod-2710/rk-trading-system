"""MT5Gateway call plumbing (no terminal needed)."""

from types import SimpleNamespace

from fxbot.mt5 import gateway as gwmod


def make_gw(monkeypatch, fake):
    monkeypatch.setattr(gwmod, "mt5", fake)
    gw = gwmod.MT5Gateway.__new__(gwmod.MT5Gateway)
    gw.last_none_error = None
    gw._ensure = lambda: None
    return gw


def test_none_result_captures_error_immediately(monkeypatch):
    class Fake:
        def __init__(self):
            self.err = (1, "Success")

        def order_check(self, *args, **kwargs):
            self.err = (-2, "Unnamed arguments not allowed")
            return None

        def last_error(self):
            e, self.err = self.err, (1, "Success")  # a later call resets it, like the real library
            return e

    gw = make_gw(monkeypatch, Fake())
    assert gw._run("order_check", {}) is None
    assert gw.last_none_error == (-2, "Unnamed arguments not allowed")


def test_result_passed_through(monkeypatch):
    class Fake:
        def order_check(self, *args, **kwargs):
            return SimpleNamespace(retcode=0, comment="Done")

    gw = make_gw(monkeypatch, Fake())
    assert gw._run("order_check", {"symbol": "EURUSD"}).comment == "Done"
    assert gw.last_none_error is None
