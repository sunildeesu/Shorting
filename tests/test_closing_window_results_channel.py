#!/usr/bin/env python3
"""
The closing-window "INSTITUTIONAL ACTIVITY DETECTED" alert goes to the AI Market
Results channel, and never to the main channel.

The contract pinned here:

  * the alert is posted once, to the TELEGRAM_RESULTS_CHANNEL_ID channel;
  * that id is read from the Keychain only (no .env fallback) and never logged;
  * a missing id, a rejected send or a connection error is reported to the debug
    channel, once per reason per day, with nothing sent to main - including when no
    debug channel is configured, where send_debug() itself would fall back to main;
  * the 3:25 PM summary still goes to main.

Runs offline: requests.post is mocked and the credentials are fake.
"""

import os
import subprocess
import sys
import unittest
from unittest import mock

import requests

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import closing_window_detector as cwd
import credentials
from telegram_notifiers.base_notifier import BaseNotifier

MAIN, DEBUG, RESULTS = '-100main', '-100debug', '-100results'

SCORE = {
    'composite': 80, 'is_buying': True, 'price_change_pct': 1.2, 'volume_ratio': 4.0,
    'window_start_price': 100.0, 'current_price': 101.2, 'direction_candles': 4,
    'total_candles': 5, 'relative_move': 1.0, 'new_extreme': False,
}


class _Facade:
    """TelegramNotifier's shape over a real BaseNotifier, so its routing is exercised."""

    def __init__(self, debug_channel):
        with mock.patch.multiple('config',
                                 TELEGRAM_BOT_TOKEN='main-token',
                                 TELEGRAM_CHANNEL_ID=MAIN,
                                 TELEGRAM_DEBUG_BOT_TOKEN='debug-token',
                                 TELEGRAM_DEBUG_CHANNEL_ID=debug_channel,
                                 TELEGRAM_API_BASE='https://example.invalid',
                                 DISCORD_WEBHOOK_URL='',
                                 DISCORD_DEBUG_WEBHOOK_URL=''):
            self.stock_alerts = BaseNotifier()
        self.bot_token = self.stock_alerts.bot_token
        self.channel_id = self.stock_alerts.channel_id

    def send_debug(self, message):
        return self.stock_alerts.send_debug(message)


def _response(status):
    response = requests.Response()
    response.status_code = status
    response.url = 'https://api.telegram.org/botmain-token/sendMessage'
    return response


class ResultsChannelTest(unittest.TestCase):

    def setUp(self):
        self.sent = []            # (chat_id, text) of every attempted post
        self.results_outcome = 200  # status code, or an exception to raise
        patcher = mock.patch('requests.post', side_effect=self._post)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _post(self, url, json=None, timeout=None):
        self.sent.append((json['chat_id'], json['text']))
        if json['chat_id'] != RESULTS:
            return _response(200)
        if isinstance(self.results_outcome, Exception):
            raise self.results_outcome
        return _response(self.results_outcome)

    def _detector(self, results_id=RESULTS, debug_channel=DEBUG):
        with mock.patch.object(credentials, 'get_secret', return_value=results_id):
            return cwd.ClosingWindowDetector(mock.Mock(), mock.Mock(), _Facade(debug_channel))

    def _alert(self, detector, symbol='RELIANCE'):
        return detector._send_stock_alert(symbol, SCORE, 0.1, 5)

    def _channels(self):
        return [chat_id for chat_id, _ in self.sent]

    def test_alert_goes_only_to_results_channel(self):
        self.assertTrue(self._alert(self._detector()))
        self.assertEqual(self._channels(), [RESULTS])
        self.assertIn('INSTITUTIONAL ACTIVITY DETECTED', self.sent[0][1])

    def test_missing_id_goes_to_debug_not_main(self):
        self.assertFalse(self._alert(self._detector(results_id=None)))
        self.assertEqual(self._channels(), [DEBUG])
        self.assertIn('TELEGRAM_RESULTS_CHANNEL_ID', self.sent[0][1])
        self.assertIn('RELIANCE', self.sent[0][1])

    def test_rejected_send_goes_to_debug_not_main(self):
        for status in (400, 403, 429):
            with self.subTest(status=status):
                self.sent.clear()
                self.results_outcome = status
                with self.assertLogs(level='DEBUG') as logs:
                    self.assertFalse(self._alert(self._detector()))
                self.assertEqual(self._channels(), [RESULTS, DEBUG])
                self.assertIn(f'HTTP {status}', self.sent[1][1])
                self.assertNotIn(RESULTS, self.sent[1][1])
                self.assertNotIn(RESULTS, '\n'.join(logs.output))

    def test_connection_error_goes_to_debug_not_main(self):
        self.results_outcome = requests.exceptions.ConnectionError('refused')
        self.assertFalse(self._alert(self._detector()))
        self.assertEqual(self._channels(), [RESULTS, DEBUG])

    def test_repeated_failure_is_reported_once_a_day(self):
        detector = self._detector(results_id=None)
        self._alert(detector)
        self._alert(detector, 'TCS')
        self.assertEqual(self._channels(), [DEBUG])
        detector._reset_daily_state()
        self._alert(detector)
        self.assertEqual(self._channels(), [DEBUG, DEBUG])

    def test_no_debug_channel_still_never_reaches_main(self):
        self.assertFalse(self._alert(self._detector(results_id=None, debug_channel=None)))
        self.assertEqual(self.sent, [])

    def test_summary_still_goes_to_main(self):
        detector = self._detector()
        detector._window_scores = {'RELIANCE': SCORE}
        detector._send_summary(0.1)
        self.assertEqual(self._channels(), [MAIN])
        self.assertIn('CLOSING WINDOW SUMMARY', self.sent[0][1])

    def test_id_is_read_from_keychain_and_never_from_env(self):
        hit = subprocess.CompletedProcess([], 0, stdout=RESULTS + '\n', stderr='')
        miss = subprocess.CompletedProcess([], 44, stdout='', stderr='')
        with mock.patch.dict(os.environ, {'TELEGRAM_RESULTS_CHANNEL_ID': '-100fromenv'}):
            for result, expected in ((hit, RESULTS), (miss, None)):
                with mock.patch.object(credentials, '_security', return_value=result) as security:
                    detector = cwd.ClosingWindowDetector(mock.Mock(), mock.Mock(), _Facade(DEBUG))
                self.assertEqual(detector.results_channel_id, expected)
                self.assertIn('TELEGRAM_RESULTS_CHANNEL_ID', security.call_args[0])


if __name__ == '__main__':
    unittest.main()
