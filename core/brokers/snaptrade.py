"""
SnapTrade adapter — READ-ONLY account truth for WeBull Canada (and any broker
SnapTrade connects). Step 3 of docs/15: balances, positions (stock + option
legs), and orders, so reconcile can compare our book against the REAL account.

Why SnapTrade: WeBull Canada offers no self-serve OpenAPI; WeBull CA support
confirmed API access is via SnapTrade only (docs/15 DECISION).

SAFETY CONTRACT (do not loosen without the docs/14 go-live ramp):
  - READ-ONLY. `place_order` never sends anything — it returns a rejected result
    without touching the network. `cancel_order` is a no-op returning False.
  - `is_paper` is False: this is a REAL account. The risk gate therefore rejects
    every order through this adapter (gate rule #2), a second, independent block.
  - FAIL CLOSED ON STALE DATA. SnapTrade's WeBull CA link is an *unofficial* API
    and can silently stop syncing. Every account/position read first checks the
    holdings sync timestamp; if it is missing or older than `max_staleness_min`
    the read raises `SnapTradeStale` — reconcile then reports `broker_unreachable`
    instead of pretending the book is clean.
  - Not a market-data source. Quotes/chains are delegated to an injected
    `market_data` adapter if given; otherwise they raise.
  - Credentials come from the environment only (SNAPTRADE_* in .env, gitignored).

Auth (VERIFY against live on first connect): every request carries query params
clientId, timestamp, userId, userSecret and a `Signature` header =
base64(HMAC-SHA256(consumerKey, canonical JSON of {content, path, query})),
canonical JSON = sorted keys, compact separators. The transport is injectable so
all tests run offline with no keys and no network.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from .base import (
    Account, BrokerAdapter, OptionContract, OrderRequest, OrderResult, Position,
    Quote,
)

BASE_URL = "https://api.snaptrade.com"
API_PREFIX = "/api/v1"
DEFAULT_MAX_STALENESS_MIN = 30.0

# transport: (method, url, headers, body_bytes_or_None) -> parsed JSON
Transport = Callable[[str, str, dict, Optional[bytes]], Any]


class SnapTradeError(RuntimeError):
    pass


class SnapTradeStale(SnapTradeError):
    """Account data is missing a sync timestamp or older than allowed. Fail closed."""


def sign_request(consumer_key: str, path: str, query: str,
                 content: Optional[dict] = None) -> str:
    """SnapTrade request signature (base64 HMAC-SHA256 over canonical JSON)."""
    sig_object = {"content": content, "path": path, "query": query}
    canonical = json.dumps(sig_object, separators=(",", ":"), sort_keys=True)
    digest = hmac.new(consumer_key.encode(), canonical.encode(), hashlib.sha256).digest()
    return base64.b64encode(digest).decode()


def _urllib_transport(method: str, url: str, headers: dict,
                      body: Optional[bytes]) -> Any:
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            raw = resp.read().decode()
            return json.loads(raw) if raw else None
    except urllib.error.HTTPError as e:
        raise SnapTradeError(f"HTTP {e.code}: {e.read().decode(errors='replace')[:300]}") from e
    except urllib.error.URLError as e:
        raise SnapTradeError(f"network error: {e.reason}") from e
    except (ValueError, json.JSONDecodeError) as e:
        raise SnapTradeError(f"bad response: {e}") from e


def _parse_ts(value: Any) -> Optional[datetime]:
    if not value:
        return None
    s = str(value).strip()
    try:
        if len(s) == 10:  # bare date -> start of that day UTC (treated as old)
            return datetime.fromisoformat(s).replace(tzinfo=timezone.utc)
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _f(x: Any, default: float = 0.0) -> float:
    try:
        return float(x)
    except (TypeError, ValueError):
        return default


_STATUS_MAP = {
    "EXECUTED": "filled", "FILLED": "filled",
    "PARTIAL": "partially_filled", "PARTIALLY_FILLED": "partially_filled",
    "CANCELED": "canceled", "CANCELLED": "canceled", "EXPIRED": "canceled",
    "REJECTED": "rejected", "FAILED": "rejected",
    "PENDING": "new", "ACCEPTED": "new", "OPEN": "new", "QUEUED": "new",
    "TRIGGERED": "new", "ACTIVATED": "new", "REPLACED": "new",
}


class SnapTradeAdapter(BrokerAdapter):
    name = "snaptrade"

    def __init__(self, client_id: Optional[str] = None,
                 consumer_key: Optional[str] = None,
                 user_id: Optional[str] = None,
                 user_secret: Optional[str] = None,
                 account_id: Optional[str] = None,
                 transport: Optional[Transport] = None,
                 market_data: Optional[BrokerAdapter] = None,
                 max_staleness_min: float = DEFAULT_MAX_STALENESS_MIN,
                 now: Optional[Callable[[], datetime]] = None,
                 base_url: str = BASE_URL):
        env = os.environ.get
        self._client_id = client_id or env("SNAPTRADE_CLIENT_ID", "")
        self._consumer_key = consumer_key or env("SNAPTRADE_CONSUMER_KEY", "")
        self._user_id = user_id or env("SNAPTRADE_USER_ID", "")
        self._user_secret = user_secret or env("SNAPTRADE_USER_SECRET", "")
        self.account_id = account_id or env("SNAPTRADE_ACCOUNT_ID", "")
        self._transport: Transport = transport or _urllib_transport
        self._market_data = market_data
        self.max_staleness_min = float(max_staleness_min)
        self._now = now or (lambda: datetime.now(timezone.utc))
        self._base = base_url.rstrip("/")
        self.currency: Optional[str] = None
        self.last_sync: Optional[datetime] = None

    # ── identity ─────────────────────────────────────────────────────────────
    @property
    def is_paper(self) -> bool:
        return False  # REAL account. The gate blocks orders on non-paper adapters.

    @property
    def read_only(self) -> bool:
        return True

    @property
    def has_credentials(self) -> bool:
        return all([self._client_id, self._consumer_key, self._user_id,
                    self._user_secret, self.account_id])

    def missing_credentials(self) -> list[str]:
        pairs = [("SNAPTRADE_CLIENT_ID", self._client_id),
                 ("SNAPTRADE_CONSUMER_KEY", self._consumer_key),
                 ("SNAPTRADE_USER_ID", self._user_id),
                 ("SNAPTRADE_USER_SECRET", self._user_secret),
                 ("SNAPTRADE_ACCOUNT_ID", self.account_id)]
        return [k for k, v in pairs if not v]

    # ── HTTP ─────────────────────────────────────────────────────────────────
    def _get(self, path: str, params: Optional[dict] = None) -> Any:
        missing = self.missing_credentials()
        if missing:
            raise SnapTradeError("SnapTrade credentials missing: " + ", ".join(missing))
        full_path = API_PREFIX + path
        q = {"clientId": self._client_id, "timestamp": str(int(time.time())),
             "userId": self._user_id, "userSecret": self._user_secret}
        if params:
            q.update({k: v for k, v in params.items() if v is not None})
        query = urllib.parse.urlencode(q)
        headers = {
            "Signature": sign_request(self._consumer_key, full_path, query, None),
            "Accept": "application/json",
        }
        return self._transport("GET", f"{self._base}{full_path}?{query}", headers, None)

    def _acct(self, suffix: str = "") -> str:
        return f"/accounts/{urllib.parse.quote(self.account_id, safe='')}{suffix}"

    # ── freshness (fail closed) ──────────────────────────────────────────────
    def check_freshness(self) -> dict:
        """Raise SnapTradeStale unless holdings synced within max_staleness_min.
        Returns the account detail payload on success."""
        detail = self._get(self._acct())
        if not isinstance(detail, dict):
            raise SnapTradeStale("account detail response was not an object")
        sync = ((detail.get("sync_status") or {}).get("holdings") or {})
        last = _parse_ts(sync.get("last_successful_sync"))
        if last is None:
            raise SnapTradeStale("holdings sync timestamp missing — refusing to trust data")
        age_min = (self._now() - last).total_seconds() / 60.0
        if age_min > self.max_staleness_min:
            raise SnapTradeStale(
                f"holdings data is {age_min:.0f} min old (> {self.max_staleness_min:g} "
                "min allowed) — skipping rather than guessing")
        self.last_sync = last
        return detail

    # ── account truth ────────────────────────────────────────────────────────
    def get_account(self) -> Account:
        detail = self.check_freshness()
        total = (detail.get("balance") or {}).get("total") or {}
        equity = _f(total.get("amount"))
        currency = str(total.get("currency") or "").upper() or None
        cash = bp = None
        for b in self._get(self._acct("/balances")) or []:
            code = str(((b.get("currency") or {}).get("code")) or "").upper()
            if currency and code and code != currency:
                continue  # never sum across currencies without FX
            cash = _f(b.get("cash"))
            bp = _f(b.get("buying_power"), cash)
            currency = currency or code or None
            break
        self.currency = currency
        raw_type = str(detail.get("raw_type") or detail.get("type") or "").lower()
        return Account(
            equity=equity,
            cash=cash if cash is not None else 0.0,
            buying_power=bp if bp is not None else 0.0,
            account_type="margin" if "margin" in raw_type else "cash",
            is_paper=False,
        )

    def get_positions(self) -> list[Position]:
        self.check_freshness()
        out: list[Position] = []
        for p in self._get(self._acct("/positions")) or []:
            sym = p.get("symbol") or {}
            inner = sym.get("symbol") if isinstance(sym.get("symbol"), dict) else sym
            ticker = str((inner or {}).get("symbol") or (inner or {}).get("raw_symbol") or "")
            units, price = _f(p.get("units")), _f(p.get("price"))
            out.append(Position(symbol=ticker, qty=units,
                                avg_price=_f(p.get("average_purchase_price")),
                                market_value=units * price, asset_class="us_equity",
                                underlying=ticker))
        for o in self._get(self._acct("/options")) or []:
            osym = ((o.get("symbol") or {}).get("option_symbol")) or {}
            under = str(((osym.get("underlying_symbol") or {}).get("symbol")) or "")
            right = str(osym.get("option_type") or "").upper()[:1]  # CALL->C, PUT->P
            if right not in ("C", "P"):
                raise SnapTradeError(f"unrecognised option type: {osym.get('option_type')!r}")
            units, price = _f(o.get("units")), _f(o.get("price"))
            out.append(Position(
                symbol=str(osym.get("ticker") or ""), qty=units,
                avg_price=_f(o.get("average_purchase_price")),
                market_value=units * price * 100.0, asset_class="option",
                underlying=under, option_expiration=str(osym.get("expiration_date") or "")[:10],
                option_strike=_f(osym.get("strike_price")), option_right=right))
        return out

    def list_orders(self) -> list[OrderResult]:
        out: list[OrderResult] = []
        for o in self._get(self._acct("/orders"), {"state": "open"}) or []:
            raw_status = str(o.get("status") or "").upper()
            status = _STATUS_MAP.get(raw_status, "unknown")
            out.append(OrderResult(
                accepted=status not in ("rejected",),
                client_order_id=str(o.get("brokerage_order_id") or ""),
                broker_order_id=str(o.get("brokerage_order_id") or "") or None,
                status=status, filled_qty=_f(o.get("filled_quantity")),
                filled_avg_price=_f(o.get("execution_price")), raw=o))
        return out

    # ── execution: deliberately disabled (Step 3 is read-only) ───────────────
    def place_order(self, order: OrderRequest) -> OrderResult:
        return OrderResult(
            accepted=False, client_order_id=order.client_order_id, status="rejected",
            reason="SnapTrade adapter is READ-ONLY (docs/15 step 3). No order sent.")

    def cancel_order(self, broker_order_id: str) -> bool:
        return False

    # ── market data: not SnapTrade's job ─────────────────────────────────────
    def get_quote(self, symbol: str) -> Quote:
        if self._market_data is None:
            raise SnapTradeError("SnapTrade is not a market-data source; inject market_data")
        return self._market_data.get_quote(symbol)

    def get_option_chain(self, underlying: str,
                         expiration: Optional[str] = None) -> list[OptionContract]:
        if self._market_data is None:
            raise SnapTradeError("SnapTrade is not a market-data source; inject market_data")
        return self._market_data.get_option_chain(underlying, expiration)
