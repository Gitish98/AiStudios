"""SnapTrade read-only adapter — fully offline (fake transport, no keys/network)."""

import base64
import hashlib
import hmac
import json
import tempfile
import urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path

from core.brokers.base import OrderLeg, OrderRequest
from core.brokers.snaptrade import (
    SnapTradeAdapter, SnapTradeError, SnapTradeStale, sign_request,
)
from core.reconcile import reconcile
from core.store import Store

NOW = datetime(2026, 11, 3, 19, 0, tzinfo=timezone.utc)
ACCT = "2ccc6f84-d1f2-4c81-816c-0c02c14caced"


def _detail(sync_age_min=5, sync=True):
    last = (NOW - timedelta(minutes=sync_age_min)).isoformat() if sync else None
    return {"id": ACCT, "raw_type": "MARGIN",
            "balance": {"total": {"amount": 5000.0, "currency": "CAD"}},
            "sync_status": {"holdings": {"last_successful_sync": last}}}


class FakeTransport:
    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    def __call__(self, method, url, headers, body):
        parsed = urllib.parse.urlparse(url)
        self.calls.append((method, parsed.path, dict(urllib.parse.parse_qsl(parsed.query)),
                           headers))
        assert method == "GET", "read-only adapter must only GET"
        for suffix, payload in self.routes.items():
            if parsed.path.endswith(suffix):
                if isinstance(payload, Exception):
                    raise payload
                return payload
        raise AssertionError(f"unexpected path {parsed.path}")


def _adapter(routes, **kw):
    return SnapTradeAdapter(client_id="cid", consumer_key="ck", user_id="uid",
                            user_secret="us", account_id=ACCT,
                            transport=FakeTransport(routes), now=lambda: NOW, **kw)


def _base_routes(**over):
    r = {
        f"/accounts/{ACCT}": _detail(),
        "/balances": [{"currency": {"code": "USD"}, "cash": 999, "buying_power": 999},
                      {"currency": {"code": "CAD"}, "cash": 1200.0, "buying_power": 2400.0}],
        "/positions": [{"symbol": {"symbol": {"symbol": "SPY"}}, "units": 2,
                        "price": 755.0, "average_purchase_price": 700.0}],
        "/options": [
            {"symbol": {"option_symbol": {"ticker": "SPY 261218P00540000",
                                          "option_type": "PUT", "strike_price": 540,
                                          "expiration_date": "2026-12-18",
                                          "underlying_symbol": {"symbol": "SPY"}}},
             "units": -1, "price": 1.2, "average_purchase_price": 1.5},
            {"symbol": {"option_symbol": {"ticker": "SPY 261218P00539000",
                                          "option_type": "PUT", "strike_price": 539,
                                          "expiration_date": "2026-12-18",
                                          "underlying_symbol": {"symbol": "SPY"}}},
             "units": 1, "price": 1.0, "average_purchase_price": 1.2}],
        "/orders": [{"brokerage_order_id": "B1", "status": "EXECUTED",
                     "filled_quantity": 1, "execution_price": 0.25},
                    {"brokerage_order_id": "B2", "status": "WEIRD_NEW_STATE"}],
    }
    r.update(over)
    return r


def test_signature_matches_independent_hmac():
    query = "clientId=cid&timestamp=1&userId=uid&userSecret=us"
    canon = json.dumps({"content": None, "path": "/api/v1/accounts", "query": query},
                       separators=(",", ":"), sort_keys=True)
    want = base64.b64encode(hmac.new(b"ck", canon.encode(), hashlib.sha256).digest()).decode()
    assert sign_request("ck", "/api/v1/accounts", query) == want


def test_requests_are_signed_and_carry_auth_params():
    a = _adapter(_base_routes())
    a.get_account()
    method, path, q, headers = a._transport.calls[0]
    assert path == f"/api/v1/accounts/{ACCT}"
    assert {"clientId", "timestamp", "userId", "userSecret"} <= set(q)
    assert headers["Signature"]


def test_account_parses_and_uses_account_currency_only():
    a = _adapter(_base_routes())
    acct = a.get_account()
    assert acct.equity == 5000.0
    assert acct.cash == 1200.0 and acct.buying_power == 2400.0  # CAD row, not USD
    assert acct.account_type == "margin" and acct.is_paper is False
    assert a.currency == "CAD"


def test_positions_include_stock_and_option_legs():
    pos = _adapter(_base_routes()).get_positions()
    stock = [p for p in pos if p.asset_class == "us_equity"]
    opts = [p for p in pos if p.asset_class == "option"]
    assert stock[0].symbol == "SPY" and stock[0].qty == 2
    assert {(p.option_strike, p.option_right, p.qty) for p in opts} == \
        {(540.0, "P", -1.0), (539.0, "P", 1.0)}
    assert all(p.option_expiration == "2026-12-18" and p.underlying == "SPY" for p in opts)


def test_stale_data_fails_closed():
    a = _adapter(_base_routes(**{f"/accounts/{ACCT}": _detail(sync_age_min=120)}))
    for fn in (a.get_account, a.get_positions):
        try:
            fn()
            raise AssertionError("stale data must raise")
        except SnapTradeStale:
            pass


def test_missing_sync_timestamp_fails_closed():
    a = _adapter(_base_routes(**{f"/accounts/{ACCT}": _detail(sync=False)}))
    try:
        a.get_positions()
        raise AssertionError("missing sync must raise")
    except SnapTradeStale:
        pass


def test_unknown_option_type_fails_closed():
    bad = _base_routes()
    bad["/options"] = [{"symbol": {"option_symbol": {"option_type": "??",
                                                     "underlying_symbol": {"symbol": "X"}}}}]
    try:
        _adapter(bad).get_positions()
        raise AssertionError("unknown option type must raise")
    except SnapTradeError:
        pass


def test_missing_credentials_raise_without_network():
    t = FakeTransport({})
    a = SnapTradeAdapter(client_id="", consumer_key="", user_id="", user_secret="",
                         account_id="", transport=t, now=lambda: NOW)
    assert not a.has_credentials and len(a.missing_credentials()) == 5
    try:
        a.get_account()
        raise AssertionError("must raise")
    except SnapTradeError:
        pass
    assert t.calls == []


def test_place_order_is_read_only_and_never_hits_network():
    a = _adapter(_base_routes())
    order = OrderRequest(client_order_id="X1", legs=[OrderLeg("SPY", "sell", 1)],
                         limit_price=0.3, max_loss=70)
    res = a.place_order(order)
    assert not res.accepted and res.status == "rejected"
    assert a.cancel_order("B1") is False
    assert a._transport.calls == []
    assert a.is_paper is False  # second, independent block: gate rejects non-paper


def test_orders_status_canonicalised_unknown_kept_unknown():
    orders = _adapter(_base_routes()).list_orders()
    st = {o.broker_order_id: o.status for o in orders}
    assert st == {"B1": "filled", "B2": "unknown"}


def test_market_data_not_provided_raises():
    try:
        _adapter(_base_routes()).get_quote("SPY")
        raise AssertionError("must raise")
    except SnapTradeError:
        pass


def _store_with_spread(tmp):
    store = Store(Path(tmp) / "t.db")
    store.open_position({
        "client_order_id": "x", "strategy": "put_credit_spread", "underlying": "SPY",
        "status": "open", "opened_asof": "2026-11-01", "opened_ts": "t",
        "expiration": "2026-12-18", "contracts": 1, "short_strike": 540,
        "long_strike": 539, "width": 1, "entry_credit_ps": 0.3, "max_loss": 70.0})
    return store


def test_reconcile_in_sync_against_snaptrade():
    # Only the tracked spread is at the broker -> clean.
    with tempfile.TemporaryDirectory() as tmp:
        store = _store_with_spread(tmp)
        rep = reconcile(_adapter(_base_routes(**{"/positions": []})), store)
        assert rep["ok"], rep
        store.close()


def test_reconcile_flags_untracked_stock_at_snaptrade():
    # Shares we never traded (e.g. an assignment) must surface as critical drift,
    # not be silently ignored.
    with tempfile.TemporaryDirectory() as tmp:
        store = _store_with_spread(tmp)
        rep = reconcile(_adapter(_base_routes()), store)
        assert not rep["ok"]
        kinds = [d["kind"] for d in rep["drift"]]
        assert kinds == ["untracked_equity_at_broker"], rep
        store.close()


def test_reconcile_stale_snaptrade_reports_unreachable_not_clean():
    with tempfile.TemporaryDirectory() as tmp:
        store = _store_with_spread(tmp)
        stale = _adapter(_base_routes(**{f"/accounts/{ACCT}": _detail(sync_age_min=999)}))
        rep = reconcile(stale, store)
        assert not rep["ok"]
        assert rep["drift"][0]["kind"] == "broker_unreachable"
        store.close()
