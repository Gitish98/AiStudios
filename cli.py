#!/usr/bin/env python3
"""
AiStudios — single entrypoint. Designed for one-command operation from a phone.

  python cli.py status        plain-text summary (mode, account, orders, kill switch)
  python cli.py run-cycle     run ONE paper cycle (data -> signals -> risk -> orders)
  python cli.py dry-run       same, but never places orders (shows what WOULD happen)
  python cli.py dashboard     rebuild the self-contained HTML dashboard
  python cli.py reconcile     compare broker truth vs local journal
  python cli.py kill          engage the kill switch (gate rejects everything)
  python cli.py clear-kill    clear the kill switch
  python cli.py go-live       arm LIVE for today — interactive, five-gate, journaled
  python cli.py go-paper      stand LIVE back down instantly (back to paper)

PAPER is the default. LIVE is reachable ONLY through `go-live`, which requires all
five independent human-controlled gates (core.golive / docs/05 §1.2) to pass; an
LLM can satisfy none of them. Even armed, the deterministic risk gate still binds
and live size is clamped to the smallest ramp tier.
"""

from __future__ import annotations

import argparse
import sys
from datetime import date, datetime, timezone

from core.config import load_config, REPO_ROOT
from core.brokers.factory import build_execution_adapter
from core.store import Store
from core.execution import run_cycle
from strategies.premium_harvest import PremiumHarvest


def _force_utf8_console() -> None:
    """Windows consoles often default to a legacy code page (cp1252) that cannot
    encode the box-drawing / emoji characters this CLI prints — which would crash
    `status`, `run-cycle`, etc. on a fresh Windows box. Reconfigure stdout/stderr
    to UTF-8 where the runtime supports it (Python 3.7+); a no-op elsewhere."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
        except Exception:
            pass


def _strategies(config):
    s = config.strategies or {}
    out = []
    ph = s.get("premium_harvest")
    if ph is None or ph.get("enabled", True):
        out.append(PremiumHarvest(ph or {}))
    vb = s.get("volatility_breakout")
    if vb is not None and vb.get("enabled", True):
        from strategies.breakout import VolatilityBreakout
        out.append(VolatilityBreakout(vb))
    ev = s.get("earnings_vol")
    if ev is not None and ev.get("enabled", True):
        from strategies.earnings import EarningsVol
        out.append(EarningsVol(ev))
    return out


def _banner(adapter) -> str:
    mode = "PAPER" if adapter.is_paper else "LIVE"
    return f"  MODE: {mode}   BROKER: {adapter.name}"


def cmd_status(args):
    config = load_config()
    store = Store()
    build_res = build_execution_adapter(config, asof=args.asof, store=store)
    adapter = build_res.adapter

    print("─" * 56)
    print(_banner(adapter))
    print("─" * 56)
    print(f"  {build_res.note}")
    from core.execution import capability_warnings
    for w in capability_warnings(adapter, config):
        print(f"  ⚠️  {w}")
    if store.kill_switch:
        print("\n  ⚠️  KILL SWITCH ENGAGED — orders are blocked. Clear with: python cli.py clear-kill")
    froz = store.frozen_underlyings()
    if froz:
        print("\n  🧊 FROZEN (assignment review): "
              + ", ".join(f"{k} — {v.get('reason','')}" for k, v in froz.items()))
        print("     No new entries or automated closes on these until: python cli.py unfreeze <SYMBOL>")

    try:
        a = adapter.get_account()
        print(f"\n  Account type     : {a.account_type}")
        print(f"  Equity           : ${a.equity:,.2f}")
        print(f"  Cash             : ${a.cash:,.2f}")
        print(f"  Buying power     : ${a.buying_power:,.2f}")
        print(f"  Day trades (5d)  : {a.pdt_day_trade_count}")
        fx_note = getattr(adapter, "fx_note", None)
        if fx_note:
            print(f"  FX               : {fx_note}")
        try:
            from core.risk import RiskLimits
            L = RiskLimits.from_config(config.risk,
                                       (config.raw.get("overnight", {}) or {}))
            worst = L.max_concurrent_positions * L.per_trade_risk_pct * a.equity
            binding = min(("cluster", L.max_cluster_risk_pct),
                          ("overnight", L.max_overnight_defined_risk_pct),
                          ("heat", L.portfolio_heat_pct), key=lambda t: t[1])
            print(f"  Risk structure   : worst-case book "
                  f"{L.max_concurrent_positions}x{L.per_trade_risk_pct:.2%} = "
                  f"${worst:,.0f}; tightest portfolio cap: {binding[0]} "
                  f"({binding[1]:.1%} = ${binding[1]*a.equity:,.0f})")
        except Exception:
            pass
    except Exception as e:
        print(f"\n  Account: unavailable ({e})")

    open_pos = store.get_open_positions()
    print(f"\n  Open positions   : {len(open_pos)} (tracked)")
    for p in open_pos[:12]:
        from core.positions import dte_from
        dte = dte_from(p["expiration"], datetime.now(timezone.utc).date().isoformat())
        fam = (p.get("family") or "put").upper()[0]
        net = "credit" if p.get("is_credit", 1) else "debit"
        print(f"    {p['underlying']:<5} {p['short_strike']:g}/{p['long_strike']:g}{fam} "
              f"{p['expiration']} ({dte}d)  {net} ${p['entry_credit_ps']*100:.0f}  "
              f"maxloss ${p['max_loss']:.0f}")

    orders = store.all_orders(limit=8)
    print(f"\n  Recent orders    : {len(store.all_orders(limit=200))} total")
    for o in orders:
        print(f"    {str(o['ts'])[:19]}  {str(o.get('underlying') or ''):<6} "
              f"{str(o.get('strategy') or ''):<18} {o.get('status')}")
    from core.reconcile import reconcile
    rec = reconcile(adapter, store)
    if rec.get("note"):
        print(f"\n  Reconcile        : {rec['note']}")
    elif rec["ok"]:
        print(f"\n  Reconcile        : ✓ in sync with broker")
    else:
        print(f"\n  Reconcile        : ⚠️  {len(rec['drift'])} drift item(s) — run: python cli.py reconcile")

    print(f"\n  Watchlist        : {', '.join(config.watchlist) or '(empty)'}")
    store.close()


_CYCLE_LOCK_HANDLE = None


def _acquire_cycle_lock(path=None) -> bool:
    """Cross-entrypoint single-instance lock. The shell wrapper's flock only
    covers cron; the documented manual path (`python cli.py run-cycle`, the VM's
    `ais` alias) bypassed it, and two concurrent cycles fight over the one IB
    clientId, the one market-data session, and the SQLite store. Held for the
    process lifetime; released by the OS on any exit, crash included.

    TWO SEPARATE FAILURE MODES, two behaviors (review finding — the original
    conflated them into one except-OSError, so a broken data/ dir read as
    "another cycle is running" and became a PERMANENT silent skip with a green
    heartbeat):
      - environment failure (mkdir/open: permissions, disk, exotic FS) ->
        fail OPEN with a loud note. The guard exists to serialize cycles, not to
        gate trading; a genuinely broken data/ dir crashes Store() loudly two
        lines later anyway, which alarms through the heartbeat.
      - the LOCK CALL itself raising OSError -> genuinely held -> skip."""
    global _CYCLE_LOCK_HANDLE
    import os
    from pathlib import Path
    try:
        lock_path = Path(path) if path else (REPO_ROOT / "data" / ".cycle.pylock")
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        f = open(lock_path, "a+")
    except Exception:
        print("  ⚠️  cycle-lock unavailable (cannot create data/.cycle.pylock) — "
              "proceeding WITHOUT single-instance protection.")
        return True
    try:
        f.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        return False                     # held by another cycle: the honest skip
    except Exception:
        return True                      # lock machinery absent -> don't block trading
    _CYCLE_LOCK_HANDLE = f
    return True


def _degraded_action(factory_fallback: bool, sticky_real_history: bool,
                     dry_run: bool, allow: bool) -> str:
    """What to do about a sim adapter that wasn't explicitly chosen.

    'run'      — nothing degraded, or a FRESH-store dry-run (the documented dev
                 flow: poke at signals with no gateway; a fresh sim-only store
                 taking synthetic IV is exactly what sim development is).
    'override' — the operator passed the DEDICATED --allow-degraded-sim flag.
                 Generic --force deliberately does NOT satisfy this (review
                 finding: one consent token was silently authorizing two
                 unrelated overrides — a --force passed for a calendar reason
                 during a Gateway outage would have run a sim cycle that
                 OVERWRITES that day's real IV snapshot).
    'refuse'   — everything else: exit 1, loudly, through the heartbeat."""
    if not (factory_fallback or sticky_real_history):
        return "run"
    if allow:
        return "override"
    if dry_run and not sticky_real_history:
        return "run"
    return "refuse"


def cmd_run_cycle(args, dry_run=False):
    """Wrapper so an unattended cron run FAILS LOUDLY. The body used to swallow
    everything and always return 0, so a monitor could never distinguish a healthy
    cycle from a broker outage or a hung fetch. Now a real error exits non-zero
    (the crontab's `; ping $?` reports it) while still journaling the failure."""
    try:
        _run_cycle_body(args, dry_run=dry_run)
    except Exception as e:
        import traceback
        try:
            store = Store()
            store.append(datetime.now(timezone.utc).isoformat(), "cycle_fatal",
                         {"error": str(e), "trace": traceback.format_exc()[:2000]})
            store.close()
        except Exception:
            pass
        print(f"\n  ✗ CYCLE FAILED: {e}")
        traceback.print_exc()
        sys.exit(1)


def _run_cycle_body(args, dry_run=False):
    # SINGLE INSTANCE, before anything else: two cycles fight over the one IB
    # clientId, the one market-data session, and the store. The overlapping run
    # skips benignly (the other instance is doing the work).
    if not _acquire_cycle_lock():
        print("  Another cycle is already running — skipping (single-instance lock).")
        return

    config = load_config()

    # Market-calendar + market-hours guards, sharing ONE clock: on a live run the
    # ET wall clock supplies BOTH the date and the hour, so a UTC system clock
    # can never split them (date from one timezone, hour from another).
    from datetime import date as _date
    from core.market_calendar import (early_close_et, is_trading_day,
                                      trading_day_reason, within_rth)
    enforce = (config.raw.get("market", {}) or {}).get("enforce_calendar", True)
    force = getattr(args, "force", False)
    now_et = None
    if args.asof is None:
        try:
            from zoneinfo import ZoneInfo
            now_et = datetime.now(ZoneInfo("America/New_York"))
        except Exception:
            # tzdata is in requirements (load-bearing on Windows); if it is
            # still missing, say loudly that the time-of-day guards are off
            # rather than silently failing open.
            print("  ⚠️  tz database unavailable — half-day and market-hours "
                  "guards are DISABLED. Install tzdata.")
    check_day = (_date.fromisoformat(args.asof) if args.asof
                 else (now_et.date() if now_et is not None else None))
    if enforce and not force and not is_trading_day(check_day):
        print(f"  Skipping cycle — {trading_day_reason(check_day)}. "
              f"Use --force to override.")
        return
    if enforce and not force and now_et is not None:
        ec = early_close_et(check_day)
        if not within_rth(now_et.hour, now_et.minute, close_hour=(ec or 16)):
            half_day_pm = ec is not None and (now_et.hour, now_et.minute) >= (ec, 0)
            if half_day_pm:
                # Normal calendar behavior: the 15:30 cron on a 13:00-close day.
                print(f"  Skipping cycle — market closed early today ({ec}:00 ET "
                      f"half day); quotes are stale. Use --force to override.")
                return
            # OFF-HOURS on a full trading day = schedule/timezone drift or a
            # stale-quote manual run. This must NOT read as success: journal it
            # and exit 3 so the cron heartbeat carries the alarm — a permanently
            # mis-scheduled VM would otherwise ping green forever while never
            # actually managing the book. Ubuntu's cron schedules by the SYSTEM
            # timezone (the crontab TZ= line sets only the job environment).
            print(f"  Skipping cycle — {now_et:%H:%M} ET is outside regular "
                  "trading hours (system clock/timezone drift?). "
                  "Use --force to override.")
            if dry_run:
                # A deliberate evening dry-run is inspection, not drift: no
                # severity-high journal row, no alarming exit code — the
                # drift-alarm stream must stay meaningful for real cron runs.
                return
            try:
                _s = Store()
                _s.append(datetime.now(timezone.utc).isoformat(), "offhours_skip", {
                    "et": f"{now_et:%H:%M}", "severity": "high",
                    "note": "unattended cycle attempted outside RTH — schedule or "
                            "timezone drift; investigate the VM clock/crontab"})
                _s.close()
            except Exception:
                pass
            sys.exit(3)

    store = Store()
    build_res = build_execution_adapter(config, asof=args.asof, store=store)
    adapter = build_res.adapter
    print(_banner(adapter))
    print(f"  {build_res.note}\n")

    # DEGRADED-SIM GUARD: refuse to run a sim cycle that would pollute a real
    # store (synthetic IV OVERWRITING that day's real snapshot — record_iv_snapshot
    # is INSERT OR REPLACE — and fictional sim-filled positions in the real book).
    # Two independent signals, either suffices:
    #   - the FACTORY says it fell back (a real broker was requested and the
    #     connect failed) — authoritative, catches even a fresh store;
    #   - the STICKY ever_real_broker marker says this store has real history.
    # The override is a DEDICATED flag; generic --force never satisfies it.
    from core.execution import degraded_sim
    _sticky = degraded_sim(store, adapter)
    _fallback = getattr(build_res, "degraded", False)
    _act = _degraded_action(_fallback, _sticky, dry_run,
                            getattr(args, "allow_degraded_sim", False))
    if _act == "override":
        print("  ⚠️  --allow-degraded-sim: running a SIM cycle over this store.")
        print("      Synthetic quotes will drive every decision, and today's REAL")
        print("      IV snapshot (if banked) will be OVERWRITTEN by a synthetic one.")
        store.append(datetime.now(timezone.utc).isoformat(), "degraded_sim_override", {
            "note": "operator explicitly allowed a degraded sim cycle "
                    "(--allow-degraded-sim)", "dry_run": dry_run})
    elif _act == "refuse":
        if _sticky:
            _note = ("sim adapter over a store with REAL broker history — a sim "
                     "cycle would overwrite real IV snapshots and could book "
                     "fictional fills. No cycle ran.")
            _sev = "critical"
        else:
            _note = ("real broker requested but unreachable, and this looks like an "
                     "unattended run — refusing to substitute SIM. (For deliberate "
                     "sim runs set brokers.execution: sim.) No cycle ran.")
            _sev = "high"
        store.append(datetime.now(timezone.utc).isoformat(), "degraded_sim_cycle",
                     {"severity": _sev, "note": _note, "dry_run": dry_run})
        print(f"  ✗ {_note}")
        print("      Override deliberately with --allow-degraded-sim.")
        store.close()
        sys.exit(1)

    summary = run_cycle(adapter, _strategies(config), store, config,
                        asof=args.asof, dry_run=dry_run)

    for w in summary.get("warnings", []):
        print(f"  ⚠️  {w}")
    m = summary.get("manage", {})
    if m.get("evaluated"):
        print(f"  Management: {m['evaluated']} open · closed {len(m.get('closed', []))} "
              f"· realized today ${m.get('realized_today', 0):+.0f} "
              f"· unrealized ${m.get('unrealized_open', 0):+.0f}")
        for c in m.get("closed", []):
            print(f"    ↩ {c['underlying']} {c['reason']} → ${c['realized_pnl']:+.0f}")
    print(f"  Daily P&L  : ${summary.get('daily_pnl', 0):+.0f}")

    print(f"  Cycle {summary['asof']} — {summary['broker']} "
          f"({'DRY-RUN' if dry_run else summary['mode']})")
    print(f"  Signals generated : {len(summary['signals'])}")
    for s in summary["signals"]:
        print(f"    • {s['rationale']}")
    print(f"\n  Placed   : {len(summary['placed'])}")
    for p in summary["placed"]:
        tag = " [DRY]" if p.get("dry_run") else ""
        nc = p.get("contracts", 1)
        print(f"    ✓ {p['underlying']} {p['strategy']} ×{nc} "
              f"(credit ${p.get('est_credit', 0):.0f}){tag}")
    print(f"  Rejected : {len(summary['rejected'])}")
    for r in summary["rejected"]:
        print(f"    ✗ {r['underlying']} {r['strategy']}: {'; '.join(r['reasons'])}")
    if summary.get("vetoed"):
        print(f"  Vetoed by advisor : {len(summary['vetoed'])}")
        for v in summary["vetoed"]:
            print(f"    ⊘ {v['underlying']} {v['strategy']}: {v['thesis'][:80]}")
    if summary.get("ib_notices") is not None:
        from core.ib_noise import summary_line
        print(f"  IB notices: {summary_line(summary['ib_notices'], summary.get('ib_market_data_type'))}")
    if summary["skipped_duplicates"]:
        print(f"  Skipped (already placed today): {len(summary['skipped_duplicates'])}")
    if summary.get("kill_switch"):
        print("\n  ⚠️  Kill switch is now ENGAGED.")
    store.close()
    # Regenerate the self-contained dashboard each cycle (best-effort; a dashboard
    # error must never affect the trading cycle). This is what keeps the cron's
    # dashboard fresh.
    try:
        import dashboard_pro
        dashboard_pro.build_pro()
    except Exception:
        pass


def cmd_dashboard(args):
    import dashboard_pro
    p = dashboard_pro.build_pro()
    print(f"Dashboard written to: {p}")
    print("Open it in any browser (works on iPhone).")


def cmd_kill(args):
    store = Store()
    store.set_kill_switch(True)
    store.append(datetime.now(timezone.utc).isoformat(), "kill_switch", {"engaged": True})
    print("Kill switch ENGAGED. All orders will be rejected until cleared.")
    store.close()


def cmd_clear_kill(args):
    store = Store()
    store.set_kill_switch(False)
    store.append(datetime.now(timezone.utc).isoformat(), "kill_switch", {"engaged": False})
    print("Kill switch CLEARED.")
    store.close()


def cmd_reconcile(args):
    from datetime import datetime, timezone
    from core.reconcile import reconcile
    config = load_config()
    store = Store()
    if getattr(args, "broker", None) == "snaptrade":
        adapter = _snaptrade_adapter(config)
        print("Reconcile vs SnapTrade (READ-ONLY, real account)")
    else:
        build_res = build_execution_adapter(config, asof=args.asof, store=store)
        adapter = build_res.adapter
        print(_banner(adapter))

    report = reconcile(adapter, store)
    print(f"  Tracked open legs source : {report['tracked_open']} position(s)")
    if report.get("note"):
        print(f"  Note: {report['note']}")
    if report["ok"]:
        print("  ✓ In sync — no drift between our book and the broker.")
    else:
        print(f"  ⚠️  DRIFT DETECTED ({len(report['drift'])} item(s)):")
        for d in report["drift"]:
            if d["kind"] == "broker_unreachable":
                print(f"    ✗ broker unreachable: {d['detail']}")
            else:
                print(f"    ✗ {d['kind']}: {d['leg']} "
                      f"(we={d['expected_qty']:+g}, broker={d['broker_qty']:+g})")
        # Surface loudly + journal. Optionally trip the kill switch.
        store.append(datetime.now(timezone.utc).isoformat(), "reconcile_drift",
                     {"drift": report["drift"]})
        if (config.raw.get("reconcile", {}) or {}).get("auto_kill_on_drift", False):
            store.set_kill_switch(True)
            # Journal it like every other KILL: the live ramp's clean-day clock
            # is built from kill_switch rows, and this path used to engage the
            # switch with no row at all -- a KILL the evidence never saw.
            store.append(datetime.now(timezone.utc).isoformat(), "kill_switch",
                         {"engaged": True, "reason": "auto_kill_on_drift",
                          "drift_items": len(report["drift"])})
            print("\n  Kill switch ENGAGED (reconcile.auto_kill_on_drift = true).")
        else:
            print("\n  Investigate before trading. Trip the kill switch with: "
                  "python cli.py kill")
    store.close()


def cmd_performance(args):
    from core.costs import CostModel
    from core.performance import compute_metrics, graduation_status
    config = load_config()
    store = Store()
    closed = store.get_closed_positions()
    days = sorted({p.get("closed_asof") for p in closed if p.get("closed_asof")})
    from core.performance import paper_record_sessions
    m = compute_metrics(closed, days, CostModel.from_config(config),
                        sessions=paper_record_sessions(store))
    grad = graduation_status(m)

    print("─" * 56)
    print("  PAPER PERFORMANCE  (net of modeled commissions + slippage)")
    print("─" * 56)
    print(f"  Paper record   : {m['days']} trading sessions "
          f"({m['closing_days']} with a close)")
    print(f"  Closed trades  : {m['trades']}   (win rate {m['win_rate']*100:.1f}%)")
    print(f"  Gross P&L      : ${m['gross_pnl']:+,.2f}")
    _cov = m.get("cost_measured_pct", 0.0)
    print(f"  Costs          : -${m['total_costs']:,.2f}  (${m['cost_per_trade']:.2f}/trade)"
          f"  [{_cov:.0%} from MEASURED fills, rest modeled]")
    print(f"  NET P&L        : ${m['net_pnl']:+,.2f}")
    print(f"  Net expectancy : ${m['expectancy_net']:+.2f} / trade")
    print(f"  Profit factor  : {m['profit_factor']}")
    print(f"  Max drawdown   : ${m['max_drawdown']:,.2f}")
    print(f"  Exits          : {m['exits_by_reason']}")
    print()
    if grad["graduated"]:
        print("  ✅ Clears the minimum paper bar (>=60 days, >=40 trades, positive net "
              "expectancy). This is a HURDLE, not a recommendation to go live.")
    else:
        print("  ⛔ Not yet eligible to even consider live:")
        for r in grad["reasons"]:
            print(f"       - {r}")
    n_paper = store.conn.execute(
        "SELECT COUNT(*) FROM positions WHERE fill_mode='paper'").fetchone()[0]
    n_live = store.conn.execute(
        "SELECT COUNT(*) FROM positions WHERE fill_mode='live'").fetchone()[0]
    if n_paper and not n_live:
        print("\n  ⚠️  All measured fills are PAPER: IBKR paper fills optimistically, so")
        print("  realized slippage here is a LOWER bound. Live re-validation required.")
    print("\n  Reminder: paper/backtest curves are optimistic; option prices here are")
    print("  modeled. Not financial advice.")
    store.close()


def cmd_audit(args):
    """Assert what we believe about our own book, and say what fails.

    Separate from `reconcile` on purpose: reconcile asks whether the BROKER
    agrees with us about what we hold. This asks whether OUR OWN records are
    internally coherent — chiefly, whether the measurements we depend on
    actually got taken. A NULL is an honest way to store a missing number and a
    terrible way to notice one."""
    from core.selfaudit import run_self_audit, SEV_ORDER
    store = Store()
    findings = run_self_audit(store)

    if getattr(args, "brief", False):
        # For the heartbeat body. Codes and severities ONLY — deliberately no
        # dollar figures: this leaves the VM for a third-party monitor, and an
        # alert that says "go look" is as actionable as one that publishes the
        # book. See scripts/run_cycle.sh.
        if not findings:
            print("audit: clean")
        else:
            print(f"audit: {len(findings)} finding(s) worst={findings[0].severity} :: "
                  + " ".join(f"{f.code}({f.severity})" for f in findings))
        store.close()
        # 3 = CRITICAL (pages), 2 = HIGH (rides in the body), 0 = otherwise.
        if not findings:
            return 0
        w = findings[0].severity
        return 3 if w == "critical" else (2 if w == "high" else 0)

    print("─" * 56)
    print("  SELF-AUDIT  (our records vs what we believe about them)")
    print("─" * 56)
    if not findings:
        print("  ✓ No open questions. Every invariant checked is satisfied.")
        print()
        print("  Note: a clean audit means the checks we WROTE all pass. It is")
        print("  not proof the book is correct — only that nothing we know how")
        print("  to ask about is currently wrong.")
        store.close()
        return 0
    mark = {"critical": "⛔", "high": "⚠️ ", "medium": "•", "low": "·"}
    for f in findings:
        print(f"  {mark.get(f.severity, '•')} [{f.severity.upper()}] {f.code}")
        print(f"      {f.summary}")
        if f.evidence:
            ev = ", ".join(f"{k}={v}" for k, v in list(f.evidence.items())[:4])
            print(f"      evidence: {ev}")
        if f.remedy:
            print(f"      -> {f.remedy}")
        print()
    worst = findings[0].severity
    print(f"  {len(findings)} finding(s); worst severity: {worst.upper()}")
    store.close()
    # 3 = CRITICAL, 2 = HIGH, 0 otherwise -- so a monitor can act by degree.
    return 3 if worst == "critical" else (2 if worst == "high" else 0)


def cmd_export_trades(args):
    import csv
    from core.costs import CostModel
    from core.performance import trade_rows
    config = load_config()
    store = Store()
    rows = trade_rows(store.get_closed_positions(), CostModel.from_config(config))
    store.close()
    if not rows:
        print("No closed trades to export yet.")
        return
    out_dir = REPO_ROOT / "exports"
    out_dir.mkdir(exist_ok=True)
    out = out_dir / "trades.csv"
    with open(out, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)
    print(f"Exported {len(rows)} trades to: {out}")
    print("For Canadian tax: this is a trade log (gross, cost, net per trade). Your")
    print("adjusted cost base / capital-gains-vs-business-income treatment is a")
    print("question for a tax professional — this export is records, not advice.")


def _snaptrade_adapter(config):
    from core.brokers.snaptrade import SnapTradeAdapter
    st = (config.raw.get("snaptrade", {}) or {})
    return SnapTradeAdapter(
        account_id=st.get("account_id") or None,
        max_staleness_min=float(st.get("max_staleness_minutes", 30)))


def cmd_snaptrade_status(args):
    """READ-ONLY snapshot of the real WeBull CA account via SnapTrade."""
    from core.brokers.snaptrade import SnapTradeError
    config = load_config()
    a = _snaptrade_adapter(config)
    print("SnapTrade (READ-ONLY) — real account; no orders can be placed here.")
    missing = a.missing_credentials()
    if missing:
        print("  Not configured. Add to .env: " + ", ".join(missing))
        print("  See docs/15-webull-integration.md (SnapTrade setup).")
        sys.exit(2)
    try:
        acct = a.get_account()
        positions = a.get_positions()
    except SnapTradeError as e:
        print(f"  ✗ {e}")
        print("  Fail-closed: the bot will not trade on stale/unreachable data.")
        sys.exit(1)
    cur = a.currency or "?"
    print(f"  Data synced : {a.last_sync.isoformat() if a.last_sync else '?'}")
    print(f"  Equity      : {acct.equity:,.2f} {cur}")
    print(f"  Cash        : {acct.cash:,.2f} {cur}")
    print(f"  Buying power: {acct.buying_power:,.2f} {cur}   ({acct.account_type})")
    if not positions:
        print("  Positions   : none")
    for p in positions:
        if p.asset_class == "option":
            print(f"  {p.underlying} {p.option_expiration} {p.option_strike:g}{p.option_right}"
                  f"  qty {p.qty:+g}")
        else:
            print(f"  {p.symbol}  qty {p.qty:+g}  avg {p.avg_price:,.2f}")


def cmd_vrp(args):
    """Measure the VOLATILITY RISK PREMIUM — the premise premium_harvest rests on.

    Pairs each day's implied vol with the realized vol that actually followed it,
    over decades of Cboe index history. If IV does not systematically exceed
    subsequent RV on the instruments we trade, selling premium is not a business
    and no amount of engineering fixes that."""
    from core.data.cboe import PROXY_INDEX, load_index_history
    from core.vrp import DEFAULT_HORIZON_TD, by_period, pair_iv_with_forward_rv, vrp_stats

    config = load_config()
    store = Store()
    adapter = build_execution_adapter(config, store=store).adapter
    horizon = int(getattr(args, "horizon", None) or DEFAULT_HORIZON_TD)

    print("-" * 68)
    print("  VOLATILITY RISK PREMIUM - IV vs the realized vol that followed it")
    print(f"  horizon {horizon} trading days | prices from {adapter.name}")
    print("-" * 68)

    for etf, index in sorted(PROXY_INDEX.items()):
        try:
            iv_rows = load_index_history(index)
            if not iv_rows:
                print()
                print(f"  {etf}: no {index} history available")
                continue
            bars = adapter.get_history(etf, days=6000)
            closes = {str(b["date"])[:10]: b["c"] for b in bars if b.get("c")}
            iv_by_date = {d.isoformat(): v for d, v in iv_rows}
            pairs = pair_iv_with_forward_rv(iv_by_date, closes, horizon)
            st = vrp_stats(pairs)
            print()
            if not st.get("observations"):
                print(f"  {etf} ({index}): no overlapping days "
                      f"(iv={len(iv_by_date)}, closes={len(closes)})")
                continue
            print(f"  {etf}  (IV from {index}, {st['observations']} paired days)")
            print(f"    mean IV {st['mean_iv']:.1%}  vs  mean RV {st['mean_rv']:.1%}"
                  f"   ->  MEAN VRP {st['mean_vrp']:+.2%}")
            print(f"    median {st['median_vrp']:+.2%} | p25 {st['p25_vrp']:+.2%} | "
                  f"p05 {st['p05_vrp']:+.2%} | worst {st['worst_vrp']:+.2%}")
            print(f"    IV exceeded RV on {st['hit_rate']:.0%} of days")
            split = by_period(pairs, years=5)
            r, o = split["recent"], split["older"]
            if r.get("observations") and o.get("observations"):
                print(f"    DECAY CHECK - last 5y {r['mean_vrp']:+.2%} (n={r['observations']})"
                      f"  vs  older {o['mean_vrp']:+.2%} (n={o['observations']})")
        except Exception as e:
            print()
            print(f"  {etf}: unavailable ({e})")

    print()
    print("-" * 68)
    print("  Read the TAIL, not just the mean: short premium wins often and loses")
    print("  rarely and large, so a positive mean with a deep p05 can still be a")
    print("  losing business after costs. GROSS of commissions/slippage; index vol")
    print("  is a proxy for the ETF's own. Not financial advice.")
    store.close()


def cmd_go_live(args):
    """Interactive, five-gate, journaled path to ARM LIVE for today. Refuses unless
    ALL five go-live gates pass (core.golive / docs/05 §1.2). The per-session typed
    confirmation is read from the operator's terminal here — never an argument or
    model text — and is date-bound, so it can't be replayed tomorrow."""
    from core.golive import (ARMED_KV_KEY, GoLiveGate, confirmation_phrase,
                             current_ramp_tier)
    ts = lambda: datetime.now(timezone.utc).isoformat()
    config = load_config()
    store = Store()
    gate = GoLiveGate(config, store=store)

    # Show exactly where each of the seven gates stands (no confirmation supplied
    # yet, so the confirmation gate reads 'missing').
    pre = gate.evaluate(confirmation=None)
    print("─" * 56)
    print("  GO-LIVE GATE — all seven must pass (an LLM can satisfy NONE)")
    print("─" * 56)
    for c in pre.conditions:
        print(f"  {'✅' if c.ok else '❌'} {c.name:<20} {c.detail}")

    ramp = current_ramp_tier(config)
    if ramp:
        print(f"\n  Ramp tier {ramp.get('tier')}: max "
              f"${float(ramp.get('max_notional_usd', 0)):.0f}/position, "
              f"{ramp.get('max_positions')} concurrent. Even armed, the risk gate "
              "clamps every live order to this tier.")

    # If anything OTHER than the typed confirmation is unmet, don't prompt — fix
    # those first. Nothing is changed.
    blockers = [c for c in pre.conditions
                if c.name != "session_confirmation" and not c.ok]
    if blockers:
        print("\n  ⛔ Cannot arm live — resolve the ❌ gate(s) above first. Nothing changed.")
        store.append(ts(), "go_live_blocked", {"unmet": [c.name for c in blockers]})
        store.close()
        sys.exit(2)

    # All non-confirmation gates pass. Collect the dated phrase from the TTY ONLY —
    # never an argument, never model text. No interactive terminal => refuse.
    if not sys.stdin.isatty():
        print("\n  ⛔ Refusing to arm live without an interactive terminal to type the "
              "confirmation. Run `python cli.py go-live` in a real terminal.")
        store.close()
        sys.exit(2)

    expected = confirmation_phrase()
    print("\n  Six of seven gates pass. To ARM LIVE for today, type EXACTLY:")
    print(f"      {expected}")
    print("  (anything else aborts — nothing is changed)")
    try:
        typed = input("  > ").strip()
    except (EOFError, KeyboardInterrupt):
        print("\n  Aborted. Live NOT armed.")
        store.close()
        sys.exit(2)

    final = gate.evaluate(confirmation=typed)
    if not final.allowed:
        print("\n  ❌ Confirmation did not match (or a gate changed). Live NOT armed.")
        store.append(ts(), "go_live_aborted", {"reason": "confirmation_mismatch"})
        store.close()
        sys.exit(2)

    store.set_kv(ARMED_KV_KEY, typed)   # the dated phrase; stale at the date rollover
    store.append(ts(), "go_live_armed",
                 {"date": date.today().isoformat(), "tier": (ramp or {}).get("tier"),
                  "max_notional_usd": (ramp or {}).get("max_notional_usd")})
    print("\n  ✅ LIVE ARMED for today. `run-cycle` now routes LIVE on the IBKR live")
    print("     Gateway, clamped to the ramp tier. Stand down any time with:")
    print("        python cli.py go-paper")
    print("  Watch the first live fills closely — this path remains UNTESTED until you")
    print("  run it against a real live Gateway.")
    store.close()


def cmd_ramp(args):
    """Where the live ramp stands. Read-only: the seven gates with no
    confirmation supplied, the active tier, its clean live days, live-only
    metrics, and whether the evidence says the NEXT tier is earned. The human
    edits go_live.ramp_tier; this never promotes and never arms."""
    from core.golive import GoLiveGate
    from core.ramp import ramp_status
    config = load_config()
    store = Store()
    pre = GoLiveGate(config, store=store).evaluate(confirmation=None)
    print("─" * 56)
    print("  LIVE RAMP — the seven gates (read-only) and the evidence")
    print("─" * 56)
    for c in pre.conditions:
        if c.name == "session_confirmation" and not c.ok:
            mark, detail = "⌨️ ", "typed by the operator at arming time (go-live)"
        else:
            mark, detail = ("✅" if c.ok else "❌"), c.detail
        print(f"  {mark} {c.name:<20} {detail}")
    try:
        rs = ramp_status(store, config)
    except Exception as e:                       # noqa: BLE001 -- report, never traceback
        print(f"\n  Could not compute the ramp evidence: {e}")
        print("  (gate #7 treats this as NOT earned; fix the cause before arming a tier above 1)")
        store.close()
        return 2
    adv = rs.get("advancement") or {}
    print()
    if rs.get("error"):
        print(f"  ⚠️  Evidence unavailable: {rs['error']}")
    if (rs.get("tier") or 0) < 1:
        print("  Ramp tier 0 — paper. Tier 1 is the VALIDATION tier: permitted before")
        print("  graduation, every order clamped to its cap. Tiers above 1 require the")
        print("  paper record to graduate AND the previous tier's live evidence.")
    else:
        cfg = rs.get("tier_cfg") or {}
        lm = rs.get("live_metrics") or {}
        print(f"  Active tier      : {rs['tier']}  (max ${float(cfg.get('max_notional_usd', 0)):.0f}/position, "
              f"{cfg.get('max_positions')} concurrent)")
        print(f"  Armed since      : {rs.get('started') or 'never'}")
        print(f"  Live sessions    : {rs.get('live_sessions', 0)}")
        print(f"  Clean live days  : {rs.get('clean_days', 0)} / {cfg.get('clean_days_to_advance', '?')}")
        lb = rs.get("last_breach")
        if lb:
            print(f"  Clock last reset : {lb.get('kind')} at {str(lb.get('ts'))[:16]}")
        print(f"  Closed LIVE trades: {lm.get('trades', 0)}   net expectancy "
              f"${float(lm.get('expectancy_net', 0.0)):+.2f}/trade")
        print(f"  Next tier earned : {'YES' if adv.get('ready_to_advance') else 'no'}")
    for r in adv.get("reasons") or []:
        print(f"      - {r}")
    store.close()


def cmd_snapshot_executions(args):
    """Journal today's execution report. Read-only against the broker.

    The per-cycle snapshot is taken at cycle END, so a close placed by the
    15:30 cycle that fills at 15:48 is never captured before IB's nightly reset
    empties the day's report — and the next morning's finalizer finds nothing.
    Run this after the close (cron 17:00 ET) so the last fills of the day are
    on disk before the reset."""
    from core.brokers.factory import build_execution_adapter
    config = load_config()
    store = Store()
    try:
        build = build_execution_adapter(config, store=store)
        adapter = build.adapter
        if getattr(adapter, "name", "") == "sim":
            # A configured sim has nothing to snapshot (exit 0). A DEGRADED sim
            # means the Gateway did not answer -- the day's fills are about to
            # be lost at the reset, and this is the only job that saves them.
            exec_cfg = str((config.brokers or {}).get("execution", "")).lower()
            if getattr(build, "degraded", False) or exec_cfg.startswith("ibkr"):
                print("  could not reach the broker (degraded sim) -- NOTHING snapshotted")
                store.append(datetime.now(timezone.utc).isoformat(), "executions_unreadable",
                             {"source": "cli snapshot-executions", "error": str(build.note)[:200]})
                return 1
            print("  sim adapter — no execution report to snapshot")
            return 0
        try:
            execs = adapter.get_executions() or []
        finally:
            try:
                adapter.disconnect()
            except Exception:
                pass
        if not execs:
            print("  no executions reported today")
            return 0
        store.append(datetime.now(timezone.utc).isoformat(), "executions_snapshot", {
            "source": "cli snapshot-executions", "count": len(execs),
            "fills": [dict(vars(e)) for e in execs]})
        print(f"  journaled executions_snapshot with {len(execs)} fill(s)")
        return 0
    except Exception as e:                        # noqa: BLE001 — report, never traceback
        print(f"  could not snapshot executions: {e}")
        return 1
    finally:
        store.close()


def cmd_go_paper(args):
    """Instantly disarm LIVE — clear the armed marker so the factory immediately
    stops building a live adapter and falls back to paper."""
    from core.golive import ARMED_KV_KEY
    store = Store()
    was = store.get_kv(ARMED_KV_KEY)
    store.set_kv(ARMED_KV_KEY, "")
    store.append(datetime.now(timezone.utc).isoformat(), "go_paper", {"was_armed": bool(was)})
    print("Live DISARMED — back to PAPER. run-cycle/status now build the paper adapter.")
    print("To make paper permanent, set `mode: paper` in config/config.yaml.")
    store.close()


def cmd_unfreeze(args):
    """Clear an assignment-review freeze. Deliberately manual: the freeze exists
    because the broker's book diverged from ours in a way that needs eyes — only
    the operator, having looked, should clear it."""
    store = Store()
    if store.unfreeze_underlying(args.symbol):
        store.append(datetime.now(timezone.utc).isoformat(), "underlying_unfrozen",
                     {"underlying": args.symbol.upper(), "by": "operator"})
        print(f"  {args.symbol.upper()} unfrozen — trading re-enabled next cycle.")
    else:
        froz = store.frozen_underlyings()
        print(f"  {args.symbol.upper()} was not frozen."
              + (f" Currently frozen: {', '.join(froz)}" if froz else " Nothing is frozen."))
    store.close()


def main():
    _force_utf8_console()
    p = argparse.ArgumentParser(prog="aistudios", description="AiStudios paper trading CLI")
    p.add_argument("--asof", help="Override the as-of date (YYYY-MM-DD) for deterministic runs")
    p.add_argument("--horizon", type=int, help="VRP horizon in trading days (default 21)")
    p.add_argument("--allow-degraded-sim", action="store_true",
                   help="explicitly permit a SIM cycle when a real broker was "
                        "requested/used before (overwrites real IV with synthetic; "
                        "deliberately NOT covered by --force)")
    p.add_argument("--force", action="store_true",
                   help="ignore the market-calendar guard (run even on a closed day)")
    sub = p.add_subparsers(dest="command", required=True)

    sub.add_parser("status", help="Plain-text account/order summary").set_defaults(func=cmd_status)
    sub.add_parser("run-cycle", help="Run one paper cycle").set_defaults(func=cmd_run_cycle)
    sub.add_parser("dry-run", help="Run a cycle without placing orders").set_defaults(
        func=lambda a: cmd_run_cycle(a, dry_run=True))
    sub.add_parser("dashboard", help="Rebuild the HTML dashboard").set_defaults(func=cmd_dashboard)
    rp = sub.add_parser("reconcile", help="Diff broker vs local journal")
    rp.add_argument("--broker", choices=["execution", "snaptrade"], default="execution",
                    help="compare against the execution broker (default) or SnapTrade")
    rp.set_defaults(func=cmd_reconcile)
    sub.add_parser("snaptrade-status", help="READ-ONLY real-account snapshot via SnapTrade").set_defaults(func=cmd_snaptrade_status)
    sub.add_parser("vrp", help="measure the volatility risk premium (the strategy premise)").set_defaults(func=cmd_vrp)
    sub.add_parser("performance", help="Net-of-cost paper performance + graduation status").set_defaults(func=cmd_performance)
    sub.add_parser("export-trades", help="Export closed trades to a CSV (tax/records)").set_defaults(func=cmd_export_trades)
    pa = sub.add_parser("audit", help="Assert our own records are coherent (missing measurements, stale cycles, unresolved drift)")
    pa.add_argument("--brief", action="store_true",
                    help="one compact line (codes + severities, no dollar figures) "
                         "for the heartbeat body")
    pa.set_defaults(func=cmd_audit)
    pu = sub.add_parser("unfreeze", help="clear an assignment-review freeze on an underlying")
    pu.add_argument("symbol", help="underlying to unfreeze, e.g. SPY")
    pu.set_defaults(func=cmd_unfreeze)
    sub.add_parser("kill", help="Engage the kill switch").set_defaults(func=cmd_kill)
    sub.add_parser("clear-kill", help="Clear the kill switch").set_defaults(func=cmd_clear_kill)
    sub.add_parser("go-live", help="arm LIVE for today (interactive five-gate check)").set_defaults(func=cmd_go_live)
    sub.add_parser("go-paper", help="stand LIVE back down instantly (back to paper)").set_defaults(func=cmd_go_paper)
    sub.add_parser("snapshot-executions", help="Journal today's broker execution report (run after the close, before IB's nightly reset)").set_defaults(func=cmd_snapshot_executions)
    sub.add_parser("ramp", help="Where the live ramp stands: the seven gates (read-only) + clean days + live-only evidence").set_defaults(func=cmd_ramp)

    args = p.parse_args()
    # Propagate a command's exit code. `audit` is the first command to return
    # one: a monitor needs a non-zero status to act on, and a check that can only
    # print is a check nothing can be wired to.
    rc = args.func(args)
    if isinstance(rc, int) and rc:
        sys.exit(rc)


if __name__ == "__main__":
    main()
