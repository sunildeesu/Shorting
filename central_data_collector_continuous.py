#!/usr/bin/env python3
"""
Central Data Collector - CONTINUOUS MODE
Runs from 9:15 AM to 3:30 PM with internal 1-minute loop

Efficiency:
- Starts ONCE at 9:14 AM via launchd
- Runs continuous loop during market hours
- Exits cleanly after 3:30 PM
- Zero checks outside market hours

Author: Claude Sonnet 4.5
Date: 2026-01-19
"""

import sys
import time
import logging
from datetime import datetime, time as dt_time
from central_data_collector import CentralDataCollector
from market_utils import is_market_open, get_market_status
from central_quote_db import get_central_db
from alert_history_manager import AlertHistoryManager
from telegram_notifier import TelegramNotifier
from rapid_drop_detector import RapidAlertDetector
from early_warning_detector import EarlyWarningDetector
from closing_window_detector import ClosingWindowDetector
from futures_bid_ask_detector import FuturesBidAskDetector
from quarterly_results_checker import send_morning_results_alert, get_results_checker
from auto_trader import get_auto_trader
import config

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    handlers=[
        logging.FileHandler('logs/central_collector.log'),
        logging.StreamHandler()
    ]
)
logger = logging.getLogger(__name__)


def is_within_market_hours() -> bool:
    """Check if current time is between 9:15 AM and 3:30 PM"""
    now = datetime.now().time()
    market_start = dt_time(9, 15)
    market_end = dt_time(15, 30)
    return market_start <= now <= market_end


def wait_for_market_open():
    """Wait until market opens (9:15 AM)"""
    while True:
        now = datetime.now().time()
        market_start = dt_time(9, 15)

        if now >= market_start:
            logger.info("✅ Market is open - starting collection")
            break

        wait_seconds = ((market_start.hour - now.hour) * 3600 +
                       (market_start.minute - now.minute) * 60 +
                       (market_start.second - now.second))

        if wait_seconds > 0:
            logger.info(f"⏳ Waiting {wait_seconds}s for market to open at 9:15 AM...")
            time.sleep(min(wait_seconds, 30))  # Check every 30s max


def main():
    """Main continuous collection loop"""

    logger.info("=" * 80)
    logger.info("CENTRAL DATA COLLECTOR - CONTINUOUS MODE")
    logger.info("=" * 80)

    # Check if trading day
    status = get_market_status()
    if not status['is_trading_day']:
        logger.info("❌ Not a trading day (weekend/holiday) - exiting")
        return

    logger.info("✅ Trading day confirmed")

    # Initialise everything BEFORE waiting for the open: the job starts ~09:05 and
    # start-up takes ~15 s (backfill check, detector/Excel load, NFO instrument
    # download, NSE results call), so doing it after 09:15 made the first tick late.

    # Initialize collector ONCE
    try:
        logger.info("Initializing central data collector...")
        collector = CentralDataCollector()
        logger.info("✅ Collector initialized successfully")
    except Exception as e:
        logger.error(f"❌ Failed to initialize collector: {e}", exc_info=True)
        sys.exit(1)

    # Run backfill to fill any missing historical data (e.g., from network downtime)
    try:
        from central_data_backfill import CentralDataBackfill
        logger.info("🔄 Checking for missing historical data...")
        backfill = CentralDataBackfill(collector.kite)
        backfill_stats = backfill.run_backfill()
        if not backfill_stats['complete']:
            logger.error(f"❌ Backfill INCOMPLETE: {len(backfill_stats['missing_token_symbols'])} symbols "
                         f"had no instrument token ({backfill_stats['stock_records']} stock records, "
                         f"{backfill_stats['nifty_records']} NIFTY, {backfill_stats['vix_records']} VIX)")
        elif backfill_stats['days_backfilled'] > 0:
            logger.info(f"✅ Backfill complete: {backfill_stats['stock_records']} stock records, "
                       f"{backfill_stats['nifty_records']} NIFTY, {backfill_stats['vix_records']} VIX")
        else:
            logger.info("✅ Data is up to date - no backfill needed")
    except Exception as e:
        logger.warning(f"⚠️ Backfill check failed (continuing with live collection): {e}")

    # Refresh 50-day daily candles once/day so consumers read them from the central
    # DB instead of calling Kite directly (no-op unless ENABLE_CENTRAL_DAILY_CANDLES).
    try:
        written = collector.refresh_daily_candles()
        if written:
            logger.info(f"✅ Daily candles refreshed: {written} rows in central DB")
    except Exception as e:
        logger.warning(f"⚠️ Daily-candle refresh failed (continuing): {e}")

    # Initialize rapid alert detector (error-isolated - collection continues if this fails)
    rapid_detector = None
    early_warning = None
    closing_window_detector = None
    futures_bid_ask = None
    auto_trader = None
    telegram = None
    detection_db = None
    try:
        logger.info("Initializing alert detectors...")
        alert_history = AlertHistoryManager()
        telegram = TelegramNotifier()
        detection_db = get_central_db(mode="reader")

        # Initialize auto-trader if enabled (uses collector's Kite client)
        if config.ENABLE_AUTO_TRADING:
            auto_trader = get_auto_trader(collector.kite)
            if auto_trader:
                mode = "PAPER" if auto_trader.paper_mode else "LIVE"
                logger.info(f"✅ Auto-trader initialized ({mode} mode)")

        # 5-minute alert detector (with optional auto-trader)
        rapid_detector = RapidAlertDetector(detection_db, alert_history, telegram, auto_trader)
        logger.info("✅ Rapid alert detector initialized (5-min drop + rise alerts)")

        # Early warning detector (pre-alerts)
        if config.ENABLE_EARLY_WARNING:
            early_warning = EarlyWarningDetector(detection_db, alert_history, telegram)
            logger.info("✅ Early warning detector initialized (pre-alerts enabled)")
        else:
            logger.info("ℹ️ Early warning detector disabled in config")

        # Institutional closing window detector (3:10-3:25 PM)
        if config.ENABLE_CLOSING_WINDOW_MONITOR:
            closing_window_detector = ClosingWindowDetector(detection_db, alert_history, telegram)
            logger.info("✅ Closing window detector initialized (3:10-3:25 PM institutional activity)")
        else:
            logger.info("ℹ️ Closing window detector disabled in config")

        # Futures bid/ask imbalance (top 5 every 5 min)
        if collector.futures_mapper:
            futures_bid_ask = FuturesBidAskDetector(collector.kite, collector.futures_mapper, telegram)
            logger.info("✅ Futures bid/ask detector initialized (top-5 every 5 min → debug channel)")

    except Exception as e:
        logger.error(f"⚠️ Detector init failed (collection will continue): {e}")
        rapid_detector = None
        early_warning = None
        closing_window_detector = None
        futures_bid_ask = None

    # Initialize Alert P&L Tracker (error-isolated, guarded import)
    pnl_tracker = None
    try:
        if config.ENABLE_ALERT_PNL_TRACKER and detection_db and telegram:
            from alert_pnl_tracker import AlertPnLTracker
            pnl_tracker = AlertPnLTracker(detection_db, telegram, collector.kite)
            logger.info("✅ Alert P&L Tracker initialized (futures simulation)")
    except Exception as e:
        logger.warning(f"⚠️ P&L Tracker init failed (continuing without): {e}")
        pnl_tracker = None

    # Send the morning quarterly results alert (before the open, see above)
    try:
        logger.info("Checking for quarterly results today...")
        results_checker = get_results_checker()
        results_checker.fetch_from_nse()  # Fetch latest schedule
        logger.info(f"Results check: {results_checker.get_status()}")

        if telegram:
            send_morning_results_alert(telegram)
            logger.info("✅ Morning results alert sent")
    except Exception as e:
        logger.error(f"⚠️ Failed to send morning results alert: {e}")

    # Wait for market open if we're early (start-up work is already done)
    if datetime.now().time() < dt_time(9, 15):
        logger.info("⏳ Initialised before market open - waiting...")
        wait_for_market_open()

    # Continuous collection loop
    cycle_count = 0
    total_stocks_collected = 0

    logger.info("=" * 80)
    logger.info("🚀 Starting continuous collection loop")
    logger.info("📊 Market hours: 9:15 AM - 3:30 PM")
    logger.info("⏱️  Collection interval: Every 60 seconds")
    logger.info("=" * 80)

    while True:
        try:
            # Check if still within market hours
            if not is_within_market_hours():
                logger.info("=" * 80)
                logger.info("🏁 Market hours ended (3:30 PM) - exiting")
                logger.info(f"📊 Total cycles completed: {cycle_count}")
                logger.info(f"📈 Total stock records collected: {total_stocks_collected}")
                logger.info("=" * 80)
                break

            cycle_count += 1
            logger.info(f"\n{'=' * 80}")
            logger.info(f"CYCLE #{cycle_count} - {datetime.now().strftime('%H:%M:%S')}")
            logger.info(f"{'=' * 80}")

            # Run collection cycle
            stats = collector.collect_and_store()
            total_stocks_collected += stats['stocks_fetched']

            # Run detection immediately after collection
            # (error-isolated - collection continues if detection fails)
            if stats.get('stocks_stored', stats.get('stocks_fetched', 0)) > 0:
                stock_quotes = stats.get('stock_quotes', {})
                if stock_quotes:
                    ew_stats = None
                    detection_stats = None

                    # Early warning detection (pre-alerts for 5-min moves)
                    if early_warning:
                        try:
                            ew_stats = early_warning.detect_all(stock_quotes)
                            if ew_stats['prealerts_sent'] > 0:
                                logger.info(f"⚠️ Early warning: {ew_stats['prealerts_sent']} pre-alerts sent")
                        except Exception as e:
                            logger.error(f"⚠️ Early warning failed: {e}")

                    # Rapid drop/rise detection (5-min alerts)
                    if rapid_detector:
                        try:
                            detection_stats = rapid_detector.detect_all(stock_quotes)
                            if detection_stats['alerts_sent'] > 0 or detection_stats.get('rise_alerts_sent', 0) > 0:
                                logger.info(f"🚨 Rapid detection: {detection_stats['alerts_sent']} drop, "
                                           f"{detection_stats.get('rise_alerts_sent', 0)} rise alerts")
                        except Exception as e:
                            logger.error(f"⚠️ Rapid detection failed: {e}")

                    # Futures bid/ask imbalance (every 5 cycles = 5 min)
                    if futures_bid_ask and futures_bid_ask.should_run():
                        try:
                            futures_bid_ask.run(collector.stocks)
                        except Exception as e:
                            logger.error(f"⚠️ Futures bid/ask detection failed: {e}")

                    # Closing window detection (3:10-3:25 PM institutional activity)
                    if closing_window_detector:
                        try:
                            cw_stats = closing_window_detector.detect_all(stock_quotes)
                            if cw_stats['alerts_sent'] > 0:
                                logger.info(f"🏛 Closing window: {cw_stats['alerts_sent']} institutional alerts")
                        except Exception as e:
                            logger.error(f"⚠️ Closing window detection failed: {e}")

                    # Feed alerts to P&L tracker
                    if pnl_tracker:
                        try:
                            if ew_stats and ew_stats.get('alerted_symbols'):
                                pnl_tracker.record_alerts(ew_stats['alerted_symbols'])
                            if detection_stats and detection_stats.get('alerted_symbols'):
                                pnl_tracker.record_alerts(detection_stats['alerted_symbols'])
                        except Exception as e:
                            logger.error(f"⚠️ P&L tracker alert recording failed: {e}")

                    # Check for auto-trade exits
                    if auto_trader and auto_trader.positions:
                        try:
                            exits = auto_trader.check_exits(stock_quotes)
                            for exit_info in exits:
                                mode_emoji = "📝" if exit_info.get('paper_mode') else "🤖"
                                mode_text = "PAPER " if exit_info.get('paper_mode') else ""
                                pnl = exit_info.get('pnl')
                                pnl_pct = exit_info.get('pnl_pct')

                                if pnl is not None:
                                    pnl_emoji = "✅" if pnl >= 0 else "❌"
                                    telegram.send_message(
                                        f"{mode_emoji} <b>{mode_text}AUTO-TRADE EXIT</b>\n\n"
                                        f"{'🔻' if exit_info['direction'] == 'DROP' else '🔺'} {exit_info['symbol']} "
                                        f"({exit_info['direction']})\n"
                                        f"Entry: ₹{exit_info['entry_price']:.2f}\n"
                                        f"Exit: ₹{exit_info.get('exit_price', 0):.2f}\n"
                                        f"Qty: {exit_info['quantity']}\n\n"
                                        f"{pnl_emoji} <b>P&L: ₹{pnl:+,.2f} ({pnl_pct:+.2f}%)</b>"
                                    )
                                    logger.info(f"🤖 Auto-trade exit: {exit_info['symbol']} P&L: ₹{pnl:+,.2f}")
                                else:
                                    telegram.send_message(
                                        f"{mode_emoji} <b>{mode_text}AUTO-TRADE EXIT</b>\n\n"
                                        f"{'🔻' if exit_info['direction'] == 'DROP' else '🔺'} {exit_info['symbol']} "
                                        f"({exit_info['direction']})\n"
                                        f"Entry: ₹{exit_info['entry_price']:.2f}\n"
                                        f"Qty: {exit_info['quantity']}\n"
                                        f"Hold time: {exit_info['hold_time']} min"
                                    )
                        except Exception as e:
                            logger.error(f"⚠️ Auto-trade exit check failed: {e}")

            # Process pending P&L trades (runs every cycle regardless of quote collection)
            if pnl_tracker:
                try:
                    pnl_tracker.process_pending_prices()
                except Exception as e:
                    logger.error(f"⚠️ P&L tracker price processing failed: {e}")

            # Sleep until next minute
            # Sleep logic: If current time is 10:30:15, sleep until 10:31:00
            now = datetime.now()
            seconds_past_minute = now.second
            sleep_seconds = 60 - seconds_past_minute

            logger.info(f"⏸️  Sleeping {sleep_seconds}s until next collection...")
            time.sleep(sleep_seconds)

        except KeyboardInterrupt:
            logger.info("\n🛑 Interrupted by user - exiting gracefully")
            break
        except Exception as e:
            logger.error(f"❌ Cycle {cycle_count} error: {e}", exc_info=True)
            logger.info("⏸️  Waiting 60s before retry...")
            time.sleep(60)

    # Send EOD P&L report after market close
    if pnl_tracker:
        try:
            pnl_tracker.send_eod_report()
        except Exception as e:
            logger.error(f"⚠️ P&L tracker EOD report failed: {e}")

    # Final summary
    logger.info("\n" + "=" * 80)
    logger.info("CENTRAL DATA COLLECTOR - Shutdown Complete")
    logger.info(f"Total cycles: {cycle_count}")
    logger.info(f"Total stock records: {total_stocks_collected}")
    logger.info("=" * 80)


if __name__ == "__main__":
    import proctitle; proctitle.set_title("nse-central-collector")
    main()
