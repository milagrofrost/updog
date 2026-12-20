#!/usr/bin/env python3
"""Turn Matt's speed test history into a small public summary, speed.json.

Neighbors can compare their own speeds with it. It reads the results from the
speed test app's API and writes /www/logs/speed.json, which the status page
reads from uplog.frostbit.in.

Only the summary is published: daily medians and low points for 90 days, and
an average for each hour of the day. Never the IP address, the test server,
the result ids or the exact time of a test, so a neighbor can't tell more
than what a speed chart shows.

The API token only needs the results:read ability. Keep it in TOKEN_PATH,
readable by root only, and never in this repo.

Run it from cron, once an hour (the speed test runs hourly):
    7 * * * * /usr/bin/python3 /root/speed-to-json.py http://192.168.1.50

Needs pytz, like log-to-html.py. No other packages.
"""

import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

import pytz

# Where the speed test app lives. Pass the real address as the first argument in cron.
SPEED_URL = 'http://192.168.1.50'
TOKEN_PATH = '/root/speed-api.token'
OUTPUT_PATH = '/www/logs/speed.json'
TIMEZONE = pytz.timezone('US/Eastern')

DAYS = 90
PAGE_SIZE = 500
# A summary of one or two tests says nothing, so a day needs a few.
MIN_TESTS_PER_DAY = 3
# More pages than DAYS of hourly tests could ever need, so a broken API can't loop forever.
MAX_PAGES = 20
TIMEOUT_SECONDS = 20


def percentile(values, share):
    """The value that `share` (0 to 1) of the list falls below, by nearest rank."""
    ordered = sorted(values)
    index = max(0, min(len(ordered) - 1, int(round(share * (len(ordered) - 1)))))
    return ordered[index]


def median(values):
    ordered = sorted(values)
    middle = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[middle]
    return (ordered[middle - 1] + ordered[middle]) / 2


def mbps(bits):
    return bits / 1_000_000


def packet_loss(result):
    data = result.get('data')
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except ValueError:
            return None
    if isinstance(data, dict) and isinstance(data.get('packetLoss'), (int, float)):
        return data['packetLoss']
    return None


def usable(result):
    """A finished test with real numbers. Failed or skipped tests are left out."""
    return (result.get('status') == 'completed'
            and isinstance(result.get('download_bits'), (int, float))
            and isinstance(result.get('upload_bits'), (int, float))
            and isinstance(result.get('ping'), (int, float))
            and bool(result.get('created_at')))


def parse_time(text):
    """The app gives UTC times like 2026-12-20 23:00:39."""
    return datetime.strptime(text, '%Y-%m-%d %H:%M:%S').replace(tzinfo=timezone.utc)


def one(value):
    return round(value, 1)


def summarize(results, now):
    """Build the public summary from the app's results."""
    first_day = (now.astimezone(TIMEZONE) - timedelta(days=DAYS - 1)).date()
    by_day = {}
    by_hour = {hour: [] for hour in range(24)}

    for result in results:
        if not usable(result):
            continue
        when = parse_time(result['created_at']).astimezone(TIMEZONE)
        if when.date() < first_day:
            continue
        down = mbps(result['download_bits'])
        up = mbps(result['upload_bits'])
        by_day.setdefault(when.date(), []).append((down, up, result['ping'], packet_loss(result)))
        by_hour[when.hour].append((down, up))

    daily = []
    for day in sorted(by_day):
        tests = by_day[day]
        if len(tests) < MIN_TESTS_PER_DAY:
            continue
        downs = [t[0] for t in tests]
        ups = [t[1] for t in tests]
        losses = [t[3] for t in tests if t[3] is not None]
        daily.append({
            'date': day.isoformat(),
            'tests': len(tests),
            'down_median': one(median(downs)),
            'down_low': one(percentile(downs, 0.1)),
            'down_worst': one(min(downs)),
            'up_median': one(median(ups)),
            'up_low': one(percentile(ups, 0.1)),
            'up_worst': one(min(ups)),
            'ping_median': one(median([t[2] for t in tests])),
            'loss_average': round(sum(losses) / len(losses), 2) if losses else None,
        })

    hourly = []
    for hour in range(24):
        tests = by_hour[hour]
        if len(tests) < MIN_TESTS_PER_DAY:
            continue
        hourly.append({
            'hour': hour,
            'down_average': one(sum(t[0] for t in tests) / len(tests)),
            'up_average': one(sum(t[1] for t in tests) / len(tests)),
        })

    return {
        'updated': now.strftime('%Y-%m-%dT%H:%M:%SZ'),
        'days': DAYS,
        'timezone': 'US/Eastern',
        'daily': daily,
        'hourly': hourly,
    }


def fetch_results(base_url, token, now, opener=urllib.request.urlopen):
    """Every finished result from the last DAYS days, newest first, one page at a time."""
    start = (now - timedelta(days=DAYS + 1)).strftime('%Y-%m-%d')
    results = []
    for page in range(1, MAX_PAGES + 1):
        query = urllib.parse.urlencode({
            'filter[status]': 'completed',
            'filter[start_at]': start,
            'sort': '-created_at',
            'page[size]': PAGE_SIZE,
            'page[number]': page,
        })
        request = urllib.request.Request(
            '%s/api/v1/results?%s' % (base_url.rstrip('/'), query),
            headers={'Authorization': 'Bearer ' + token, 'Accept': 'application/json'})
        with opener(request, timeout=TIMEOUT_SECONDS) as response:
            rows = json.load(response).get('data') or []
        results.extend(rows)
        if len(rows) < PAGE_SIZE:
            break
    return results


def write_atomic(path, text):
    # Rename into place so nothing can ever read a half-written file.
    temp_path = path + '.tmp'
    with open(temp_path, 'w', encoding='utf-8') as out_file:
        out_file.write(text)
    os.replace(temp_path, path)


def main(base_url=SPEED_URL, token_path=TOKEN_PATH, output_path=OUTPUT_PATH):
    try:
        with open(token_path, encoding='utf-8') as f:
            token = f.read().strip()
    except FileNotFoundError:
        sys.exit('No API token at %s. Create one in the speed test app (results:read only).' % token_path)
    if not token:
        sys.exit('The API token file %s is empty.' % token_path)

    now = datetime.now(timezone.utc)
    try:
        results = fetch_results(base_url, token, now)
    except (urllib.error.URLError, OSError, ValueError) as error:
        # Keep the last good speed.json rather than publishing nothing.
        sys.exit('Could not read the speed test results, so speed.json was left as it was: %s' % error)

    summary = summarize(results, now)
    if not summary['daily']:
        sys.exit('The speed test app returned no usable results, so speed.json was left as it was.')

    os.makedirs(os.path.dirname(output_path), exist_ok=True)
    write_atomic(output_path, json.dumps(summary, separators=(',', ':')))


if __name__ == '__main__':
    main(*sys.argv[1:4])
