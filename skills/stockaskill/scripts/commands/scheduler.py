"""CLI command handlers for scheduler, cache, and track functionality."""

import argparse
import sys

from cache import get_cache
from config import get as cfg_get
from data_engine import is_api_limit_exhausted

from commands._common import _cmd_output, _safe_market_regime, _save_report


def cmd_scheduler(args: argparse.Namespace) -> None:
    """Run daily investor routine: sync scope + market regime + alerts + watchlist."""
    watchlist = [str(c) for c in (cfg_get("watchlist", []) or []) if str(c).strip()]
    market = getattr(args, "market", "A") or "A"
    skip_sync = bool(getattr(args, "skip_sync", False))
    run_now = bool(
        getattr(args, "run_now", False)
        or getattr(args, "command", "") == "daily-check"
    )
    output_dir, fmt = _cmd_output(args)
    is_json = bool(
        getattr(args, "json", False) or getattr(args, "format", "") == "json"
    )

    if not run_now:
        print("Scheduler mode: use --run-now or `daily-check` for immediate execution")
        print("In production, integrate with cron/systemd Task Scheduler")
        print(f"Watching: {', '.join(watchlist)}")
        return

    from data_readiness import ensure_symbols_ready
    from market_regime import summarize_market_regime
    from thesis_memory import check_active_theses
    from tracker import check_trackings, list_trackings

    active_trackings = [
        t for t in list_trackings("active") if t.get("market", "A") == market
    ]
    tracked_codes = [str(t.get("code", "")).strip() for t in active_trackings]
    scope_codes = list(dict.fromkeys([c for c in watchlist + tracked_codes if c]))

    if scope_codes and not skip_sync and not is_api_limit_exhausted():
        if not is_json:
            print(
                f"[1/4] Incrementally syncing {len(scope_codes)} symbols ({market})..."
            )
        ensure_symbols_ready(
            scope_codes,
            market=market,
            history_days=250,
            need_fundamentals=False,
        )
    elif not is_json and is_api_limit_exhausted():
        print("[1/4] API limit reached, continuing offline from cache...", flush=True)

    regime = _safe_market_regime(
        market, cached_only=skip_sync or is_api_limit_exhausted()
    )
    if not is_json:
        print(f"[2/4] Market Regime: {summarize_market_regime(regime)}")

    tracking_alerts = check_trackings(market=market, days=5)
    thesis_alerts = check_active_theses(market=market)
    if not is_json:
        triggered_track = [a for a in tracking_alerts if a.get("alert")]
        print(
            f"[3/4] Position Risk Checks: {len(tracking_alerts)} active, "
            f"{len(triggered_track)} alerts"
        )
        for alert in triggered_track:
            print(
                f"  ! {alert['code']}: {alert['alert']} "
                f"(price={alert.get('last_price')}, pnl={alert.get('pnl_pct')}%)"
            )
        flagged_theses = [
            t
            for t in thesis_alerts
            if t.get("status") in ("CAUTION", "INVALIDATED")
        ]
        print(
            f"      Thesis Checks: {len(thesis_alerts)} active, "
            f"{len(flagged_theses)} flagged"
        )
        for item in flagged_theses:
            print(
                f"  ! {item.get('code')} [{item.get('status')}]: "
                f"{', '.join(item.get('triggered_conditions', []) or [])}"
            )

    watchlist_summary = []
    if watchlist:
        from advisor.diagnosis import StockDiagnosis

        if not is_json:
            print(f"[4/4] Watchlist Snapshot ({len(watchlist)} symbols):")
        for code in watchlist:
            report = StockDiagnosis(code, market).full_report(cached_only=True)
            dec = report.get("final_decision", {}) or {}
            tech = report.get("technical", {}) or {}
            conf_level = (report.get("confidence", {}) or {}).get("level", "medium")
            entry = {
                "code": code,
                "signal": dec.get("signal", "HOLD"),
                "score": dec.get("adjusted_score", 50.0),
                "price": tech.get("current_price", 0.0),
                "confidence": conf_level,
            }
            watchlist_summary.append(entry)
            if not is_json:
                print(
                    f"  - {code}: {entry['signal']} (score={entry['score']}, "
                    f"price={entry['price']}, conf={entry['confidence']})"
                )

    payload = {
        "market": market,
        "scope_codes": scope_codes,
        "regime": regime,
        "tracking_alerts": tracking_alerts,
        "thesis_alerts": thesis_alerts,
        "watchlist": watchlist_summary,
    }
    _save_report(
        f"daily_check_{market}",
        fmt,
        output_dir,
        data=payload,
        metadata={"command": "daily-check", "market": market},
    )


def cmd_cache(args: argparse.Namespace) -> None:
    """Cache management: stats, cleanup, migrate, engine."""
    action = args.action
    cache = get_cache()
    output_dir, fmt = _cmd_output(args)

    if action == "stats":
        s = cache.stats()
        print(f"DB size: {s['db_size_mb']:.1f} MB")
        if is_api_limit_exhausted():
            print("[WARN] Some upstream APIs are currently rate-limited.")
        print("Table row counts:")
        for tbl, cnt in sorted(s.items()):
            if tbl in ("db_size_mb", "api_calls_today"):
                continue
            print(f"  {tbl}: {cnt}")
        _save_report(
            "cache_stats",
            fmt,
            output_dir,
            data=s,
            metadata={"command": "cache", "action": "stats"},
        )
    elif action == "cleanup":
        days = getattr(args, "days", 30)
        removed = cache.cleanup(max_age_days=days)
        total = sum(removed.values())
        print(f"Cleaned up {total} old entries:")
        for tbl, cnt in removed.items():
            if cnt:
                print(f"  {tbl}: {cnt} rows removed")
        _save_report(
            "cache_cleanup",
            fmt,
            output_dir,
            data={"removed": removed, "total": total},
            metadata={"command": "cache", "action": "cleanup"},
        )
    elif action == "engine":
        engine = type(cache.engine).__name__.removesuffix("Engine").lower()
        print(f"Active storage engine: {engine}")
        print(f"Cache path: {cache.db_path}")
        _save_report(
            "cache_engine",
            fmt,
            output_dir,
            data={"engine": engine, "db_path": str(cache.db_path)},
            metadata={"command": "cache", "action": "engine"},
        )
    elif action == "migrate":
        from data_engine.migrate import migrate_sqlite_to_duckdb

        sqlite_path = getattr(args, "sqlite_path", None)
        duckdb_path = getattr(args, "duckdb_path", None)
        print("Migrating SQLite cache -> DuckDB cache (this may take a while)...")
        results = migrate_sqlite_to_duckdb(
            sqlite_path=sqlite_path,
            duckdb_path=duckdb_path,
        )
        total = sum(results.values())
        print(f"Migrated {total} rows:")
        for tbl, cnt in sorted(results.items()):
            print(f"  {tbl}: {cnt}")
    elif action == "validate":
        from data_engine.sql_checks import run_sql_checks

        market_filter = getattr(args, "market", "") or ""
        strict = bool(getattr(args, "strict", False))
        report = run_sql_checks(cache.engine, market=market_filter)
        status_word = "OK" if report["ok"] else "FAILED"
        print(
            f"Cache SQL validation [{status_word}] (market={report['market']}, "
            f"checks={report['checks_run']}, errors={report['error_count']}, "
            f"warnings={report['warn_count']})"
        )
        for issue in report["issues"]:
            print(
                f"  [{issue['severity'].upper()}] {issue['check']}: "
                f"{issue['detail']} (count={issue['count']})"
            )
        _save_report(
            "cache_validate",
            fmt,
            output_dir,
            data=report,
            metadata={"command": "cache", "action": "validate"},
        )
        if strict and not report["ok"]:
            raise SystemExit(1)
    elif action == "describe":
        from data_engine.sql_checks import describe_database

        desc = describe_database(cache.engine)
        print(
            f"DuckDB schema ({desc['table_count']} tables): {desc['db_path']}"
        )
        for tname, info in desc["tables"].items():
            print(
                f"  {tname}: {info['row_count']} rows, "
                f"{len(info['columns'])} cols"
            )
        _save_report(
            "cache_describe",
            fmt,
            output_dir,
            data=desc,
            metadata={"command": "cache", "action": "describe"},
        )
    else:
        print(f"Unknown cache action: {action}")


def cmd_track(args: argparse.Namespace) -> None:
    """Manage portfolio stop-loss/take-profit tracking."""
    action = getattr(args, "action", "")
    output_dir, fmt = _cmd_output(args)

    if action == "start":
        code = args.code
        market = getattr(args, "market", "A") or "A"
        price = getattr(args, "price", 0) or 0
        stop_loss = (getattr(args, "stop_loss", 15) or 15) / 100.0
        take_profit = (getattr(args, "take_profit", 30) or 30) / 100.0
        notes = getattr(args, "notes", "") or ""

        from tracker import start_tracking

        record = start_tracking(code, market, price, stop_loss, take_profit, notes)

        print(f"开始跟踪: {record['code']} ({record['market']})")
        print(f"  跟踪ID: {record['tracking_id']}")
        print(f"  买入价: {record['entry_price']}")
        print(f"  止损价: {record['stop_loss_price']} ({record['stop_loss_pct']:.0%})")
        print(
            f"  止盈价: {record['take_profit_price']} ({record['take_profit_pct']:.0%})"
        )
        print(f"  日期: {record['entry_date']}")
        if notes:
            print(f"  备注: {notes}")

        if fmt != "none":
            _save_report(
                f"track_start_{record['tracking_id']}",
                fmt,
                output_dir,
                data=record,
                metadata={"command": "track-start", "code": code},
            )
        return

    if action == "status":
        from tracker import list_trackings

        status_filter = getattr(args, "status", "active") or "active"
        market = getattr(args, "market", "A") or "A"
        trackings = list_trackings(status_filter)
        trackings = [t for t in trackings if t.get("market") == market]

        if not trackings:
            print(f"无跟踪记录 ({market}, {status_filter})")
            return

        print(f"跟踪记录 ({market}, {status_filter}, 共{len(trackings)}条):")
        for t in trackings:
            pnl_str = ""
            if t.get("pnl_pct") is not None:
                pnl_str = f" | 盈亏={t['pnl_pct']:+.2f}%"
            elif t.get("status") == "closed" and t.get("exit_pnl_pct") is not None:
                pnl_str = f" | 已平仓 盈亏={t['exit_pnl_pct']:+.2f}%"
            alert_str = f" | ⚠️ {t['alert']}" if t.get("alert") else ""
            print(
                f"  [{t['tracking_id']}] {t['code']}: 买入价={t['entry_price']}"
                f" | 止损={t['stop_loss_price']} | 止盈={t['take_profit_price']}"
                f"{pnl_str}{alert_str}"
            )

        if fmt != "none":
            _save_report(
                "track_status",
                fmt,
                output_dir,
                data={"trackings": trackings},
                metadata={"command": "track-status", "market": market},
            )
        return

    if action == "check":
        from tracker import check_trackings

        market = getattr(args, "market", "A") or "A"
        days = getattr(args, "days", 5) or 5

        print(f"检查持仓预警 ({market})...")
        alerts = check_trackings(market, days)

        if not alerts:
            print("  无活跃跟踪")
            return

        triggered = [a for a in alerts if a.get("alert")]
        print(f"  共 {len(alerts)} 个持仓:")
        for a in alerts:
            price_str = (
                f"当前价={a['last_price']}" if a.get("last_price") else "价格未知"
            )
            pnl_str = ""
            if a.get("pnl_pct") is not None:
                pnl_str = f" | 盈亏={a['pnl_pct']:+.2f}%"
            alert_str = f" | ⚠️ {a['alert']}" if a.get("alert") else " | 正常"
            print(f"    {a['code']}: {price_str}{pnl_str}{alert_str}")

        if triggered:
            print(f"\n  ⚠️ {len(triggered)} 个持仓触发预警!")
            for a in triggered:
                advice = "止损离场" if "止损" in str(a["alert"]) else "止盈减仓"
                print(f"    {a['code']}: {a['alert']} (建议: {advice})")

        if fmt != "none":
            _save_report(
                "track_check",
                fmt,
                output_dir,
                data={"alerts": alerts},
                metadata={"command": "track-check", "market": market},
            )
        return

    if action == "close":
        from tracker import close_tracking

        tid = args.tracking_id
        price = getattr(args, "price", 0) or 0
        notes = getattr(args, "notes", "") or ""

        result = close_tracking(tid, price, notes)
        if result:
            print(f"已平仓: {result['code']} (跟踪ID: {tid})")
            if price > 0:
                print(f"  平仓价: {price}")
                if result.get("exit_pnl_pct") is not None:
                    print(f"  盈亏: {result['exit_pnl_pct']:+.2f}%")
            if notes:
                print(f"  备注: {notes}")
        else:
            print(f"未找到跟踪记录: {tid}", file=sys.stderr)
        return

    print(f"Unknown track action: {action}", file=sys.stderr)
