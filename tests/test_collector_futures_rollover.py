#!/usr/bin/env python3
"""
Regression test: the central collector never quotes an expired futures contract.

On 2026-10-28 and 2026-11-25 - the first session after each monthly expiry - every
stock_quotes row stored OI 0. The collector loads data/futures_mapping.json once at
start-up through the per-process singleton get_futures_mapper(); the file is only
refreshed by stock_monitor at ~09:25 in another process, so the collector asked Kite
for the expired contract all session, Kite omitted it from /quote, and OI fell back
to 0. The contract pinned here:

  * an expired cached mapping is refreshed at collector init, and the quote request
    names the new contract, not the expired one;
  * a current cache is not refreshed (no NFO download added to every start-up);
  * if the refresh fails, the expired contract is still not requested.

Runs offline: Kite, the database and the clock-relative cache are stubs.
"""

import json
import os
import sys
import tempfile
import unittest
from datetime import date, timedelta
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config
import central_data_collector
import futures_mapper

TODAY = date.today()
YESTERDAY = TODAY - timedelta(days=1)
NEXT_MONTH = TODAY + timedelta(days=28)

EXPIRED = 'RELIANCEOLDFUT'
CURRENT = 'RELIANCENEWFUT'


def nfo_instruments():
    """What kite.instruments('NFO') lists the day after expiry: only live contracts."""
    return [
        {'instrument_type': 'FUT', 'name': 'RELIANCE', 'tradingsymbol': CURRENT,
         'expiry': NEXT_MONTH, 'exchange': 'NFO'},
        {'instrument_type': 'FUT', 'name': 'RELIANCE', 'tradingsymbol': 'RELIANCEFARFUT',
         'expiry': NEXT_MONTH + timedelta(days=28), 'exchange': 'NFO'},
    ]


def fake_quote(*instruments):
    """Kite /quote: omits any instrument it does not know (an expired contract)."""
    quotes = {}
    for inst in instruments:
        if inst == 'NSE:RELIANCE':
            quotes[inst] = {'last_price': 1500.0, 'volume': 1000}
        elif inst == f'NFO:{CURRENT}':
            quotes[inst] = {'oi': 123456, 'oi_day_high': 130000, 'oi_day_low': 120000}
    return quotes


class CollectorFuturesRolloverTest(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.mapping_file = os.path.join(self.tmp.name, 'futures_mapping.json')
        self.stock_file = os.path.join(self.tmp.name, 'fo_stocks.json')
        with open(self.stock_file, 'w') as f:
            json.dump({'stocks': ['RELIANCE']}, f)

        self.kite = MagicMock()
        self.kite.profile.return_value = {'user_name': 'test'}
        self.kite.instruments.side_effect = lambda exchange: nfo_instruments()
        self.kite.quote.side_effect = fake_quote

        futures_mapper._futures_mapper_instance = None
        self.patches = [
            patch.object(central_data_collector, 'KiteConnect', return_value=self.kite),
            patch.object(central_data_collector, 'get_central_db_writer', return_value=MagicMock()),
            patch.object(config, 'STOCK_LIST_FILE', self.stock_file),
            patch.object(config, 'FUTURES_MAPPING_FILE', self.mapping_file),
            patch.object(config, 'ENABLE_FUTURES_OI', True),
            patch.object(config, 'REQUEST_DELAY_SECONDS', 0),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        futures_mapper._futures_mapper_instance = None
        self.tmp.cleanup()

    def write_cache(self, symbol, expiry):
        # last_updated is yesterday, as it always is at 09:15: stock_monitor writes at ~09:25.
        with open(self.mapping_file, 'w') as f:
            json.dump({
                'metadata': {'last_updated': f'{YESTERDAY.isoformat()}T09:25:00', 'total_mappings': 1},
                'mappings': {'RELIANCE': {'futures_symbol': symbol, 'expiry': expiry.isoformat(),
                                          'exchange': 'NFO'}},
                'stats': {'with_futures': 1, 'without_futures': 0},
            }, f)

    def requested_instruments(self):
        return [inst for call in self.kite.quote.call_args_list for inst in call.args]

    def test_expired_cache_is_refreshed_and_new_contract_quoted(self):
        self.write_cache(EXPIRED, YESTERDAY)

        collector = central_data_collector.CentralDataCollector()
        stock_data, _, _ = collector._fetch_stock_quotes()

        requested = self.requested_instruments()
        self.assertIn(f'NFO:{CURRENT}', requested)
        self.assertNotIn(f'NFO:{EXPIRED}', requested)
        self.assertEqual(stock_data['RELIANCE']['oi'], 123456)
        # The refresh is persisted, so other readers of the file see it too.
        with open(self.mapping_file) as f:
            saved = json.load(f)['mappings']['RELIANCE']['futures_symbol']
        self.assertEqual(saved, CURRENT)

    def test_current_cache_is_not_refreshed(self):
        self.write_cache(CURRENT, TODAY)  # expiry day itself: the contract still trades

        collector = central_data_collector.CentralDataCollector()
        collector._fetch_stock_quotes()

        self.kite.instruments.assert_not_called()
        self.assertIn(f'NFO:{CURRENT}', self.requested_instruments())

    def test_failed_refresh_does_not_quote_expired_contract(self):
        self.write_cache(EXPIRED, YESTERDAY)
        self.kite.instruments.side_effect = Exception('NFO download failed')

        collector = central_data_collector.CentralDataCollector()
        collector._fetch_stock_quotes()

        requested = self.requested_instruments()
        self.assertIn('NSE:RELIANCE', requested)
        self.assertNotIn(f'NFO:{EXPIRED}', requested)


if __name__ == '__main__':
    unittest.main()
