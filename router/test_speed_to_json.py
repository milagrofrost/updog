"""Run with: python -m unittest test_speed_to_json (needs pytz)."""

import importlib.util
import io
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location('speed_to_json', os.path.join(HERE, 'speed-to-json.py'))
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)

NOW = datetime(2026, 12, 20, 18, 30, 0, tzinfo=timezone.utc)


def result(when, down=500, up=300, ping=35.0, status='completed', loss=0.5):
    """A result as the API sends it. Speeds are in Mbps here, bits per second there."""
    return {
        'id': 1550,
        'status': status,
        'created_at': when.strftime('%Y-%m-%d %H:%M:%S'),
        'download_bits': down * 1_000_000,
        'upload_bits': up * 1_000_000,
        'ping': ping,
        'data': json.dumps({'packetLoss': loss, 'isp': 'Spectrum', 'interface': {'externalIp': '203.0.113.9'}}),
    }


def day_of_results(day, downs, hour=12):
    return [result(day.replace(hour=hour + i), down=d) for i, d in enumerate(downs)]


class Statistics(unittest.TestCase):
    def test_median_of_odd_and_even_counts(self):
        self.assertEqual(m.median([5, 1, 3]), 3)
        self.assertEqual(m.median([4, 1, 3, 2]), 2.5)

    def test_percentile_picks_a_low_value(self):
        values = list(range(1, 11))
        self.assertEqual(m.percentile(values, 0.1), 2)
        self.assertEqual(m.percentile([7], 0.1), 7)


class Summary(unittest.TestCase):
    def test_a_day_is_summarized(self):
        day = NOW - timedelta(days=1)
        summary = m.summarize(day_of_results(day, [100, 500, 600, 700]), NOW)
        row = summary['daily'][0]
        self.assertEqual(row['tests'], 4)
        self.assertEqual(row['down_median'], 550.0)
        self.assertEqual(row['down_worst'], 100.0)
        self.assertEqual(row['ping_median'], 35.0)
        self.assertEqual(row['loss_average'], 0.5)

    def test_failed_tests_are_left_out(self):
        day = NOW - timedelta(days=1)
        rows = day_of_results(day, [500, 500, 500])
        rows.append(result(day.replace(hour=20), status='failed', down=1))
        rows.append({'status': 'completed', 'created_at': '2026-12-19 20:00:00', 'download_bits': None})
        row = m.summarize(rows, NOW)['daily'][0]
        self.assertEqual(row['tests'], 3)
        self.assertEqual(row['down_worst'], 500.0)

    def test_days_with_too_few_tests_are_skipped(self):
        day = NOW - timedelta(days=1)
        self.assertEqual(m.summarize(day_of_results(day, [500, 500]), NOW)['daily'], [])

    def test_old_results_fall_out_of_the_window(self):
        old = NOW - timedelta(days=m.DAYS + 5)
        self.assertEqual(m.summarize(day_of_results(old, [500, 500, 500]), NOW)['daily'], [])

    def test_days_use_new_york_time_not_utc(self):
        # 03:00 UTC on the 20th is 22:00 on the 19th in New York.
        late = datetime(2026, 12, 20, 3, 0, 0, tzinfo=timezone.utc)
        rows = [result(late + timedelta(minutes=i)) for i in range(3)]
        self.assertEqual(m.summarize(rows, NOW)['daily'][0]['date'], '2026-12-19')

    def test_hourly_averages_use_new_york_hours(self):
        # 15:00 UTC in winter is 10:00 in New York.
        base = datetime(2026, 12, 10, 15, 0, 0, tzinfo=timezone.utc)
        rows = [result(base + timedelta(days=i), down=400 + 100 * i) for i in range(3)]
        hourly = m.summarize(rows, NOW)['hourly']
        self.assertEqual([h['hour'] for h in hourly], [10])
        self.assertEqual(hourly[0]['down_average'], 500.0)

    def test_nothing_private_is_published(self):
        day = NOW - timedelta(days=1)
        text = json.dumps(m.summarize(day_of_results(day, [500, 500, 500]), NOW))
        for secret in ('203.0.113.9', 'Spectrum', 'externalIp', '"id"', 'created_at', 'server'):
            self.assertNotIn(secret, text)

    def test_a_missing_packet_loss_is_not_a_zero(self):
        day = NOW - timedelta(days=1)
        rows = day_of_results(day, [500, 500, 500])
        for row in rows:
            row['data'] = None
        self.assertIsNone(m.summarize(rows, NOW)['daily'][0]['loss_average'])


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


class Fetching(unittest.TestCase):
    def test_it_pages_until_a_short_page(self):
        pages = [[{'n': i} for i in range(m.PAGE_SIZE)], [{'n': 1}, {'n': 2}]]
        seen = []

        def opener(request, timeout):
            seen.append(request)
            return FakeResponse(json.dumps({'data': pages[len(seen) - 1]}).encode())

        results = m.fetch_results('http://speed.example/', 'secret', NOW, opener)
        self.assertEqual(len(results), m.PAGE_SIZE + 2)
        self.assertEqual(len(seen), 2)
        self.assertEqual(seen[0].get_header('Authorization'), 'Bearer secret')
        self.assertIn('filter%5Bstatus%5D=completed', seen[0].full_url)
        self.assertIn('page%5Bnumber%5D=2', seen[1].full_url)

    def test_it_stops_even_if_the_api_never_runs_out(self):
        calls = []

        def opener(request, timeout):
            calls.append(1)
            return FakeResponse(json.dumps({'data': [{}] * m.PAGE_SIZE}).encode())

        m.fetch_results('http://speed.example', 'secret', NOW, opener)
        self.assertEqual(len(calls), m.MAX_PAGES)


class Main(unittest.TestCase):
    def test_a_missing_token_stops_before_writing(self):
        with tempfile.TemporaryDirectory() as folder:
            output = os.path.join(folder, 'speed.json')
            with self.assertRaises(SystemExit):
                m.main('http://speed.example', os.path.join(folder, 'nope'), output)
            self.assertFalse(os.path.exists(output))

    def test_a_failed_fetch_keeps_the_last_good_file(self):
        with tempfile.TemporaryDirectory() as folder:
            token = os.path.join(folder, 'token')
            output = os.path.join(folder, 'speed.json')
            with open(token, 'w') as f:
                f.write('secret\n')
            with open(output, 'w') as f:
                f.write('last good')
            # Nothing listens on this port, so the fetch fails.
            with self.assertRaises(SystemExit):
                m.main('http://127.0.0.1:9', token, output)
            with open(output) as f:
                self.assertEqual(f.read(), 'last good')


if __name__ == '__main__':
    unittest.main()
