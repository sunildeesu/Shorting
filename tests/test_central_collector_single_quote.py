#!/usr/bin/env python3
"""
The central collector fetches its whole universe in ONE Kite /quote request.

Until 2026-12, each minute's cycle sent the ~440 equity + futures instruments as
3 batches of at most 200 with REQUEST_DELAY_SECONDS (0.4 s) between them, then 2
more single-instrument calls for NIFTY 50 and India VIX: 5 /quote calls and
~1.6 s busy per minute, above Kite's documented 1 request/second quote limit.
Kite accepts 500 instruments per /quote call, and the universe is ~442.

Pinned here:

  * a normal cycle makes exactly one /quote call carrying every equity, every
    futures contract, NIFTY and VIX, and sleeps not at all;
  * the rows handed to the database are unchanged: stock price/volume/OI, NIFTY,
    VIX, the 95% completeness gate, the PARTIAL path when an index is missing;
  * a list over the 500-instrument cap is split into parts of at most 500, each
    instrument requested exactly once, with REQUEST_DELAY_SECONDS between parts;
  * retry semantics are kept: backoff on a network error, sub-batch fallback when
    the whole request keeps failing (indices included), token errors not retried.

Runs offline: a fake Kite client and a mocked database, no credentials.
"""

import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from kiteconnect.exceptions import InputException, NetworkException, TokenException

import central_data_collector as cdc

NIFTY = cdc.NIFTY_INSTRUMENT
VIX = cdc.VIX_INSTRUMENT


class FakeMapper:
    def get_futures_symbol(self, symbol):
        return f"{symbol}26DECFUT"


class FakeKite:
    """Answers /quote like Kite: a dict keyed by instrument, unknown ones omitted."""

    def __init__(self, missing=(), fail=None):
        self.calls = []
        self.missing = set(missing)
        self.fail = fail  # callable(instruments) -> exception to raise, or None

    def quote(self, *instruments):
        self.calls.append(list(instruments))
        if len(instruments) > cdc.KITE_QUOTE_MAX_INSTRUMENTS:
            raise InputException("Too many instruments")
        if self.fail:
            exc = self.fail(instruments)
            if exc:
                raise exc
        out = {}
        for i in instruments:
            if i in self.missing:
                continue
            if i.startswith("NFO:"):
                out[i] = {'last_price': 101.0, 'oi': 5000, 'oi_day_high': 5100, 'oi_day_low': 4900}
            elif i in (NIFTY, VIX):
                out[i] = {'last_price': 24000.0 if i == NIFTY else 13.5, 'volume': 0,
                          'ohlc': {'open': 1.0, 'high': 2.0, 'low': 0.5, 'close': 1.5}}
            else:
                out[i] = {'last_price': 100.0, 'volume': 12345,
                          'ohlc': {'open': 99.0, 'high': 101.0, 'low': 98.0, 'close': 99.5}}
        return out


def make_collector(n_stocks, kite):
    """A CentralDataCollector without __init__ (no Kite login, no real DB)."""
    c = cdc.CentralDataCollector.__new__(cdc.CentralDataCollector)
    c.kite = kite
    c.stocks = [f"SYM{i}" for i in range(n_stocks)]
    c.futures_mapper = FakeMapper()
    c.db = mock.Mock()
    c._consecutive_failures = 0
    c._total_failures = 0
    c._total_successes = 0
    c._last_successful_collection = None
    c._prev_close_stored = False
    return c


def universe(n_stocks):
    stocks = [f"SYM{i}" for i in range(n_stocks)]
    return ([f"NSE:{s}" for s in stocks] + [f"NFO:{s}26DECFUT" for s in stocks]
            + [NIFTY, VIX])


class SingleQuoteCallTest(unittest.TestCase):

    def setUp(self):
        self.sleep = mock.patch.object(cdc.time, 'sleep').start()
        self.addCleanup(mock.patch.stopall)

    def test_one_call_carries_every_instrument_and_no_sleep(self):
        kite = FakeKite()
        make_collector(220, kite)._fetch_stock_quotes()

        self.assertEqual(len(kite.calls), 1)
        self.assertEqual(len(kite.calls[0]), 442)
        self.assertEqual(sorted(kite.calls[0]), sorted(universe(220)))
        self.sleep.assert_not_called()

    def test_cycle_stores_same_rows_from_the_single_call(self):
        # Two names in fo_stocks.json are indices whose NSE: quote never resolves
        # (AGENTS.md); 218/220 must still pass the 95% gate as it does today.
        kite = FakeKite(missing={"NSE:SYM0", "NSE:SYM1"})
        c = make_collector(220, kite)

        stats = c.collect_and_store()

        self.assertEqual(len(kite.calls), 1)
        self.assertEqual(stats['data_quality'], 'COMPLETE')
        stored, _ts = c.db.store_stock_quotes.call_args.args
        self.assertEqual(len(stored), 218)
        self.assertNotIn('SYM0', stored)
        self.assertEqual(stored['SYM5'], {'price': 100.0, 'volume': 12345,
                                          'oi': 5000, 'oi_day_high': 5100, 'oi_day_low': 4900})
        # Indices are not stocks and never leak into stock rows or prev_close.
        self.assertFalse(any(k.startswith('NIFTY') or 'VIX' in k for k in stored))
        prev_close = c.db.store_prev_close_prices_batch.call_args.args[0]
        self.assertEqual(len(prev_close), 218)
        self.assertEqual(prev_close['SYM5'], 99.5)

        nifty = c.db.store_nifty_quote.call_args.kwargs
        self.assertEqual(nifty['price'], 24000.0)
        self.assertEqual(nifty['ohlc'], {'open': 1.0, 'high': 2.0, 'low': 0.5, 'volume': 0})
        vix = c.db.store_vix_quote.call_args.kwargs
        self.assertEqual(vix['vix_value'], 13.5)
        self.assertEqual(vix['ohlc'], {'open': 1.0, 'high': 2.0, 'low': 0.5})

    def test_missing_index_is_not_stored_and_cycle_is_partial(self):
        kite = FakeKite(missing={VIX})
        c = make_collector(220, kite)

        stats = c.collect_and_store()

        self.assertEqual(stats['data_quality'], 'PARTIAL')
        self.assertTrue(stats['nifty_stored'])
        self.assertFalse(stats['vix_fetched'])
        c.db.store_vix_quote.assert_not_called()
        c.db.store_stock_quotes.assert_called_once()

    def test_below_95_percent_stocks_are_not_stored(self):
        kite = FakeKite(missing={f"NSE:SYM{i}" for i in range(12)})  # 208/220 < 209
        c = make_collector(220, kite)

        stats = c.collect_and_store()

        self.assertEqual(stats['data_quality'], 'FAILED')
        c.db.store_stock_quotes.assert_not_called()
        c.db.store_nifty_quote.assert_called_once()

    def test_list_over_cap_is_split_into_parts_within_cap(self):
        kite = FakeKite()
        c = make_collector(300, kite)  # 602 instruments

        stock_data, raw, _ = c._fetch_stock_quotes()

        self.assertEqual(len(kite.calls), 2)
        self.assertTrue(all(len(call) <= cdc.KITE_QUOTE_MAX_INSTRUMENTS for call in kite.calls))
        requested = [i for call in kite.calls for i in call]
        self.assertEqual(len(requested), len(set(requested)))
        self.assertEqual(sorted(requested), sorted(universe(300)))
        self.sleep.assert_called_once_with(cdc.config.REQUEST_DELAY_SECONDS)
        self.assertEqual(len(stock_data), 300)
        self.assertIn(NIFTY, raw)
        self.assertIn(VIX, raw)

    def test_network_error_is_retried_with_the_same_single_request(self):
        errors = [NetworkException("timeout")]
        kite = FakeKite(fail=lambda inst: errors.pop() if errors else None)
        c = make_collector(220, kite)

        stats = c.collect_and_store()

        self.assertEqual(len(kite.calls), 2)
        self.assertEqual(kite.calls[0], kite.calls[1])
        self.assertEqual(stats['data_quality'], 'COMPLETE')

    def test_persistent_failure_falls_back_to_sub_batches_including_indices(self):
        # Large requests keep failing; sub-batches of 50 succeed.
        kite = FakeKite(fail=lambda inst: NetworkException("reset") if len(inst) > 50 else None)
        c = make_collector(220, kite)

        stats = c.collect_and_store()

        self.assertEqual(len(kite.calls), cdc.MAX_RETRIES + 9)  # 442 / 50 -> 9 sub-batches
        self.assertEqual(stats['data_quality'], 'COMPLETE')
        c.db.store_nifty_quote.assert_called_once()
        c.db.store_vix_quote.assert_called_once()

    def test_token_error_is_not_retried(self):
        kite = FakeKite(fail=lambda inst: TokenException("expired"))
        c = make_collector(220, kite)

        stats = c.collect_and_store()

        self.assertEqual(len(kite.calls), 1)
        self.assertEqual(stats['data_quality'], 'TOKEN_ERROR')
        c.db.store_stock_quotes.assert_not_called()
        c.db.store_nifty_quote.assert_not_called()


if __name__ == '__main__':
    unittest.main()
