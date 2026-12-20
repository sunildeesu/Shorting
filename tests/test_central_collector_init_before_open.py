#!/usr/bin/env python3
"""
The central collector finishes its start-up work before 09:15, not after.

com.nse.central.collector starts ~09:05. Until 2026-12 the process slept until
09:15 and only then spent ~14 s initialising (startup backfill check, detector
and Excel load, NFO instrument download, NSE results call), so the first tick of
every day landed at 09:15:14-09:15:16 instead of 09:15:00.

Pinned here:

  * started before the open, main() runs every start-up step, THEN waits for
    09:15, then ticks;
  * started after the open (a watchdog restart), it initialises and ticks with no
    wait, as before;
  * the startup backfill, now run before 09:15, never tries to fetch today: today
    has no bars yet. Today is skipped until the session ends at 15:30, and is
    still backfilled by the 15:45 job.

Runs offline: every collaborator is mocked; no Kite, Telegram or database.
"""

import os
import sys
import unittest
from datetime import date, datetime, time as dt_time
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import central_data_backfill as cdb
import central_data_collector_continuous as ccc

TODAY = date(2026, 12, 21)  # a Monday


def fake_datetime(clock):
    """A datetime class whose now() reads clock[0]."""
    class FakeDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock[0]
    return FakeDatetime


class InitBeforeOpenTest(unittest.TestCase):

    def setUp(self):
        self.events = []
        self.clock = [datetime.combine(TODAY, dt_time(9, 5, 3))]
        ev = self.events

        def record(name, result=None):
            def f(*a, **k):
                ev.append(name)
                return result if result is not None else mock.MagicMock()
            return f

        collector = mock.MagicMock()
        collector.futures_mapper = None
        collector.collect_and_store.side_effect = record(
            'tick', {'stocks_fetched': 0, 'stocks_stored': 0})
        collector.refresh_daily_candles.side_effect = record('daily_candles', 0)

        backfill = mock.MagicMock()
        backfill.run_backfill.side_effect = record(
            'backfill', {'complete': True, 'days_backfilled': 0})

        def wait():
            ev.append('wait')
            self.clock[0] = datetime.combine(TODAY, dt_time(9, 15, 0))

        hours = iter([True])
        results_checker = mock.MagicMock()
        results_checker.fetch_from_nse.side_effect = record('results_fetch')

        patches = [
            mock.patch.object(ccc, 'datetime', fake_datetime(self.clock)),
            mock.patch.object(ccc, 'get_market_status', return_value={'is_trading_day': True}),
            mock.patch.object(ccc, 'CentralDataCollector', side_effect=record('collector_init', collector)),
            mock.patch.object(cdb, 'CentralDataBackfill', return_value=backfill),
            mock.patch.object(ccc, 'AlertHistoryManager', side_effect=record('alert_history')),
            mock.patch.object(ccc, 'TelegramNotifier', side_effect=record('telegram')),
            mock.patch.object(ccc, 'get_central_db', side_effect=record('detection_db')),
            mock.patch.object(ccc, 'RapidAlertDetector', side_effect=record('rapid_detector')),
            mock.patch.object(ccc, 'EarlyWarningDetector', side_effect=record('early_warning')),
            mock.patch.object(ccc, 'ClosingWindowDetector', side_effect=record('closing_window')),
            mock.patch.object(ccc, 'get_results_checker', return_value=results_checker),
            mock.patch.object(ccc, 'send_morning_results_alert', side_effect=record('results_alert')),
            mock.patch.object(ccc, 'wait_for_market_open', side_effect=wait),
            mock.patch.object(ccc, 'is_within_market_hours', side_effect=lambda: next(hours, False)),
            mock.patch.object(ccc.time, 'sleep'),
            mock.patch.multiple(ccc.config, ENABLE_AUTO_TRADING=False, ENABLE_EARLY_WARNING=True,
                                ENABLE_CLOSING_WINDOW_MONITOR=True, ENABLE_ALERT_PNL_TRACKER=False),
        ]
        for p in patches:
            p.start()
        self.addCleanup(mock.patch.stopall)

    STARTUP = ['collector_init', 'backfill', 'daily_candles', 'alert_history', 'telegram',
               'detection_db', 'rapid_detector', 'early_warning', 'closing_window',
               'results_fetch', 'results_alert']

    def test_started_before_open_initialises_then_waits_then_ticks(self):
        ccc.main()

        self.assertEqual(self.events, self.STARTUP + ['wait', 'tick'])

    def test_started_after_open_initialises_and_ticks_without_waiting(self):
        self.clock[0] = datetime.combine(TODAY, dt_time(11, 0, 7))

        ccc.main()

        self.assertEqual(self.events, self.STARTUP + ['tick'])


class BackfillSkipsTodayBeforeCloseTest(unittest.TestCase):

    def setUp(self):
        self.fetched = []
        patches = [
            mock.patch.object(cdb, 'get_central_db_writer', return_value=mock.Mock()),
            mock.patch.object(cdb.CentralDataBackfill, '_load_stock_list', return_value=['RELIANCE']),
            mock.patch.object(cdb.CentralDataBackfill, '_load_instrument_tokens',
                              return_value={'RELIANCE': 738561}),
            mock.patch.object(cdb.CentralDataBackfill, 'get_last_data_timestamp', return_value=None),
            mock.patch.object(cdb.CentralDataBackfill, 'get_trading_days_to_backfill',
                              return_value=[TODAY]),
            mock.patch.object(cdb.CentralDataBackfill, 'backfill_nifty_data',
                              side_effect=lambda day: self.fetched.append(('NIFTY', day)) or 1),
            mock.patch.object(cdb.CentralDataBackfill, 'backfill_vix_data',
                              side_effect=lambda day: self.fetched.append(('VIX', day)) or 1),
            mock.patch.object(cdb.CentralDataBackfill, 'backfill_stock_data',
                              side_effect=lambda sym, day: self.fetched.append((sym, day)) or 375),
            mock.patch('time.sleep'),
        ]
        for p in patches:
            p.start()
        self.addCleanup(mock.patch.stopall)

    def _run_at(self, t):
        with mock.patch.object(cdb, 'datetime', fake_datetime([datetime.combine(TODAY, t)])):
            return cdb.CentralDataBackfill(mock.Mock()).run_backfill()

    def test_before_open_today_is_not_fetched(self):
        stats = self._run_at(dt_time(9, 5, 10))
        self.assertEqual(self.fetched, [])
        self.assertEqual(stats['days_backfilled'], 0)

    def test_during_session_today_is_not_fetched(self):
        stats = self._run_at(dt_time(11, 0))
        self.assertEqual(self.fetched, [])
        self.assertEqual(stats['days_backfilled'], 0)

    def test_after_close_today_is_backfilled(self):
        stats = self._run_at(dt_time(15, 45))
        self.assertEqual(self.fetched, [('NIFTY', TODAY), ('VIX', TODAY), ('RELIANCE', TODAY)])
        self.assertEqual(stats['days_backfilled'], 1)


if __name__ == '__main__':
    unittest.main()
