# 15 — WeBull integration plan (data brain now, gated execution later)

> Decision (2026-11): evaluate WeBull as the new primary platform. Do the
> **read-only data layer now**; **plan** real execution as a future, paper-first,
> multi-gate path. This doc is the source of truth for that work.
>
> **Ethos reminder (unchanged):** bounded-risk research tool, not a money printer.
> No system — this one included — can promise "consistent, stable daily income."
> We bound losses, prove expectancy on paper over months, and never promise gains.

## The single most important distinction: MCP ≠ OpenAPI

There are **two separate WeBull surfaces**, and they are NOT interchangeable:

| | **WeBull MCP** | **WeBull OpenAPI** (developer.webull.com) |
|---|---|---|
| Who uses it | Claude **in this chat**, interactively | The **autonomous bot** (`cli.py run-cycle`), an HTTP/SDK client |
| Reach | Only exists inside a Claude chat session | Any Python process with app credentials |
| Trading | **Read-only** — no order-placement tool exists | **Full** — Preview/Place/Modify/Cancel, incl. single- & multi-leg options |
| Good for | Ad-hoc scan/research with me, right now | Both data feed AND (eventually, gated) execution |

**Consequence:** the MCP is a fantastic *interactive* research tool for us here, but
the production data provider and any execution MUST be built against the **OpenAPI**,
because the scheduled bot cannot call MCP tools. Do not design the bot around the MCP.

## How WeBull maps onto the architecture we already built

Nothing about the safety core changes. WeBull slots in as data + (future) a broker
adapter, both **behind the existing deterministic gate**:

```
WeBull OpenAPI (data)  ─▶ DataProvider adapter ─▶ strategies (scan/analyze)
                                                      │
                                                      ▼
                                           core/risk.py  (THE GATE, unchanged)
                                                      │
                                              sizing + veto advisor
                                                      │
                                                      ▼
                           broker adapter: sim (now) │ webull (future, gated)
```

- **Invariant #1 still holds:** the gate is the only path to an order. A WeBull
  execution adapter is called *by* `core/execution.py` AFTER the gate approves —
  never by the LLM, never directly.
- **Invariant #3 still holds:** the advisor stays veto-only/read-only.
- **Invariant #4 still holds:** paper is the default; live needs the multi-gate
  ramp in `docs/14` — WeBull does not get a shortcut around it.

## Part A — Data provider (build now, safe)

New file `core/data/providers/webull.py`, a `DataProvider` subclass per
`core/data/base.py`. Build it exactly like the Finnhub/Tiingo providers:
stdlib HTTP, **injectable transport** so tests run fully offline with a fake.

Target data classes (map to documented OpenAPI endpoints; normalize to our shapes):
- `get_bars(symbol, days)` ← market-data bars endpoint → `{date,o,h,l,c,v}`
- `get_fundamentals(symbol)` ← company profile / financial indicators →
  `{market_cap, pe, sector, beta, shares_out}` (sector is valuable — unlocks the
  deferred sector/correlation caps)
- `get_earnings(symbol)` ← earnings calendar → `{date, time, eps_estimate}`
- `get_news(...)` → leave `NotSupported` for now (MCP has filings, not sentiment)

Auth note: WeBull OpenAPI uses **app key/secret with request signing**, not a
simple `?apikey=`. So this provider needs a small WeBull-specific signing wrapper
around the transport. Keys come from env (`WEBULL_APP_KEY`, `WEBULL_APP_SECRET`,
region/endpoint) — **never committed** (invariant #5). Until real credentials
exist, the adapter ships **offline-tested against the normalized shapes**, with the
exact endpoint URLs/signing marked TODO-verify against developer.webull.com.

Then register it in `core/data/factory.py` and let `DataHub` prefer/aggregate it.

**Definition of done (Part A):** provider conforms to the interface; offline tests
cover each supported class + graceful `DataUnavailable` on missing key; factory +
DataHub wired; no secrets committed. No live-API claim until creds verified.

## Part B — Execution (PLAN ONLY; build later, paper-first, multi-gate)

WeBull OpenAPI *does* support options orders, so a `core/brokers/webull.py` adapter
is feasible — but it is the most safety-critical code in the project and gets the
full treatment:

1. Implement the broker `base.py` interface (place/cancel/positions/account) against
   the OpenAPI **Preview → Place → Modify → Cancel** option endpoints, multi-leg for
   our spreads. Fill-aware lifecycle (invariant #6): `open` only on fill, etc.
2. **Paper first.** Use WeBull's paper/simulated trading endpoint if available; else
   the adapter stays behind the `sim` default and is exercised only against preview.
3. **No live shortcut.** Live routes only through the `docs/14` go-live gate (5
   independent human gates + size ramp). WeBull inherits that unchanged.
4. Adversarial review (Workflow) + a regression test per fix, same bar as the rest.

## Open items to confirm BEFORE any WeBull execution (operator actions)

1. **Spread-level options approval.** ✅ **FULLY CONFIRMED 2026-11-03** — operator
   holds **Level 3** on a non-registered **margin** account, with **Credit Spreads,
   Debit Spreads, and Short Iron Condor all explicitly approved** (plus butterflies,
   condors, CSPs, long puts/calls, straddles/strangles, collar, protective puts).
   **All three engines are tradeable** — premium-harvest (credit spreads), breakout
   (debit verticals), earnings (iron condors). No options-permission blocker remains.
2. **OpenAPI availability in Canada.** The OpenAPI's options endpoints exist, but
   regional coverage differs (e.g. the Malaysia launch was stocks/ETFs only).
   Confirm WeBull **Canada** exposes the OpenAPI *options* endpoints to retail.
3. **Account type / tax.** Keep trading in a **non-registered margin** account
   (prior CRA guidance: active options trading in a TFSA/RRSP risks being taxed as
   business income). Confirm with a Canadian tax professional before live.
4. **Paper endpoint.** Verify whether WeBull OpenAPI offers a paper/simulated
   trading environment; the whole validation plan depends on it.

## Live MCP scan finding (2026-11-03)
A live `get_stock_snapshot` on the ETF universe returned real-time price/volume/
52-wk range — but **NO implied volatility**. The premium-harvest engine runs on
**IV rank**, so the data provider must also wire WeBull's **options-chain** endpoints
(ATM IV per expiry) to feed the IV-rank bootstrap; price snapshots alone are not
enough to green-light a credit spread. (`get_most_active` returned penny/meme names
with no usable options — confirming we keep the liquid-ETF/large-cap universe, not
the raw "most active" tape.)

## Market Data API findings (operator-supplied docs PDF, 2026-11-03)
- **Options data IS supported** for WeBull users (US Stocks/ETFs, Options, Overnight,
  Futures, Crypto, Event Contracts). WeBull can be the single data + execution vendor.
- **Sandbox environment exists** — 15-min delayed data by default (real-time if the
  production account subscribes). This is the paper/validation environment.
- **Real-time options requires the "OPRA Real-Time Non-display" subscription**
  (stocks/ETFs: Nasdaq Basic L1 / TotalView L2 non-display). App/QT subscriptions are
  **separate** from OpenAPI; only one device may hold LV1/LV2 at a time.
  → Do NOT buy until paper-validated; delayed sandbox data suffices for build + paper.
- **IV/greeks not explicitly listed** ("last sale and quotation"). Fallback: compute
  ATM IV from option mid-quotes via `core/options_math` (Black-Scholes) and feed the
  existing IV-rank bootstrap. Check the API Reference for a chain endpoint with IV.
- Access patterns: HTTP Data API (bars/snapshots) + MQTT streaming. WeBull SDK
  handles auth/signing — build the adapter on the SDK, not hand-rolled HTTP.

## Status & next steps
- [ ] Part A: `webull.py` data provider — **must include options-chain/ATM-IV**, not
      just bars/snapshots — + offline tests + factory/DataHub wiring.
- [ ] Operator confirms items 1–4 above.
- [ ] Part B: `core/brokers/webull.py` (paper), reviewed, gated by `docs/14`.
- Keep IBKR/sim paths intact until WeBull execution is paper-validated.

> Sources consulted (2026-11): developer.webull.com Trading API docs & changelog
> (option Preview/Place/Modify/Cancel, position_intent field, Agent Skills single-
> & multi-leg option placement); webull.ca (cash/margin/TFSA/RRSP + options);
> Finance Magnates / FOW on WeBull Canada options & zero-commission derivatives.
> Verify current pricing, regional API coverage, and approval levels directly.

## Pivot: WeBull Canada has no self-serve OpenAPI → SnapTrade (2026-11-03)
Operator found WeBull **Canada** developer tools have **no API Management** (the
OpenAPI app/key flow is US-market). Workaround: **SnapTrade**, a brokerage-
aggregation API that WeBull Canada makes its developer API available to.

What we know (verify on a test connection before relying on it):
- **Trading on WeBull CA is supported** "with user permission" (SnapTrade's WeBull
  CA page). SnapTrade supports option orders and *some* multi-leg strategies where
  the broker allows.
- **2-leg spreads verified by one third-party developer** (CASH + MARGIN) via
  SnapTrade's order-impact preview — secondhand, not official docs.
- **4-leg iron condors: UNVERIFIED.** If multi-leg >2 isn't supported we must NOT
  "leg in" two verticals (legging risk = momentarily undefined risk) — the earnings
  engine would stay disabled on this route until 4-leg is confirmed.
- **Cost:** SnapTrade **Personal** (own accounts) is free (docs: one personal
  client ID/consumer key). Trading allowed where the broker enables it.
- **No paper environment** that we know of — orders hit the REAL account. Paper
  validation therefore stays in our `sim`/backtest + SnapTrade's **order-impact
  preview** (check without placing). Live orders only through the docs/14 gates.
- **Data:** treat SnapTrade as the *execution + account* path; keep market data
  (bars, chains/IV) on our existing providers / WeBull MCP research.
- **Security:** SnapTrade holds a broker authorization; start with a READ-ONLY
  connection, keep SNAPTRADE_CLIENT_ID / CONSUMER_KEY / user secret in `.env` only.

Revised plan: `core/brokers/snaptrade.py` implementing the broker interface —
account/positions/orders read first (reconcile), then **preview-only** order
submission, then (behind docs/14) real placement for 2-leg verticals only.

## DECISION (2026-11-03): SnapTrade is the execution route
WeBull Canada support (virtual assistant) confirmed: **WeBull Canada supports API
access via SnapTrade; no direct API access is available at this time** ("actively
working on expanding integration offerings"). Operator retains **full control and
sole responsibility** for trades placed through SnapTrade.

Direct OpenAPI vs SnapTrade (why this is acceptable for us): direct would be fewer
hops, native combo orders, gRPC fill streaming and a sandbox — but it is US-only.
Our strategies are 30–45 DTE defined-risk spreads, one cycle/day, LIMIT orders only,
so seconds of latency cannot worsen a fill past the limit. The real risks are:
1. **Multi-leg atomicity** → submit every spread as ONE multi-leg order; never leg.
2. **Stale account/fill state** → fill-aware lifecycle + reconcile already guard
   this; add a freshness check (skip the cycle if SnapTrade data is stale).
3. Limit orders only. Keep the broker adapter swappable for a future direct API.

## Step 3 BUILT: read-only SnapTrade adapter (2026-11-03)
`core/brokers/snaptrade.py` + `tests/test_snaptrade.py` (13 offline tests).
- Reads balances (account currency only — never sums CAD+USD), stock positions,
  option legs (strike/right/expiry for reconcile), and open orders.
- **Fail-closed freshness:** every account/position read checks the holdings sync
  timestamp; missing or older than `snaptrade.max_staleness_minutes` (30) raises
  `SnapTradeStale` → reconcile reports `broker_unreachable`, never "clean".
- **Cannot trade:** `place_order` returns rejected with no network call;
  `cancel_order` is a no-op; `is_paper=False` so the gate also rejects.
- Not a market-data source (quotes/chains raise unless a data adapter is injected).
- CLI: `python cli.py snaptrade-status`, `python cli.py reconcile --broker snaptrade`.

Setup on the droplet (.env, never git): SNAPTRADE_CLIENT_ID, SNAPTRADE_CONSUMER_KEY,
SNAPTRADE_USER_ID, SNAPTRADE_USER_SECRET, SNAPTRADE_ACCOUNT_ID.

**To verify on first live connect (unverified until then):** request signing
scheme, endpoint paths (`/accounts/{id}`, `/balances`, `/positions`, `/options`,
`/orders`) and response field names. The chat's SnapTrade connector is linked under
SnapTrade's MCP app; your own API keys may require **re-linking WeBull CA under
your own SnapTrade client ID** to get a user ID/secret the bot can use.
Note: account balances are in **CAD**; the risk gate's dollar limits assume the
account currency — confirm before any execution work.
