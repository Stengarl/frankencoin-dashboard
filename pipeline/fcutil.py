"""Shared helpers for the protocol pipeline: cached curl fetch and Ponder pagination.

Raw responses go to pipeline/cache (TTL in hours); pass --fresh on the command line to ignore the cache.
"""
import datetime as dt
import hashlib
import json
import os
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CACHE = os.path.join(ROOT, 'pipeline', 'cache')
FRESH = '--fresh' in sys.argv
TTL_H = float(os.environ.get('FC_TTL_H', 20))   # cache lifetime; the hourly GitHub job sets it below 1 h
# event lists that never change once written: their full pages (sorted by creation) are kept whatever their age
EVENTS = {'frankencoinProfitLosss', 'equityTrades', 'fCSDeposits', 'fCSWithdraws', 'fCSWrappeds', 'fCSUnwrappeds', 'savingsActivitys',
          'leadrateRateChangeds', 'mintingHubV1MintingUpdateV1s', 'mintingHubV2MintingUpdateV2s', 'mintingHubV1ChallengeBidV1s',
          'mintingHubV2ChallengeBidV2s', 'eRC20Balances'}
os.makedirs(CACHE, exist_ok=True)

DAY0 = dt.date(2023, 10, 28)                       # Frankencoin launch
TODAY = dt.datetime.now(dt.timezone.utc).date()
N = (TODAY - DAY0).days + 1
DAYS = [(DAY0 + dt.timedelta(i)).isoformat() for i in range(N)]
PONDER = 'https://ponder.frankencoin.com/'
API = 'https://api.frankencoin.com'


def log(*a):
    print(*a, flush=True)


def di(ts):
    """day index of a unix timestamp (seconds)"""
    return (dt.datetime.fromtimestamp(int(ts), dt.timezone.utc).date() - DAY0).days


_last = {}


def fetch(url, body=None, gap=0.2, ttl=TTL_H, tries=5, ok=None, sealed=None):
    """ok: optional check of the parsed response; a response that fails it is neither cached nor returned.
    sealed: check of a cached response that marks it final, so it is used whatever its age"""
    key = hashlib.sha1((url + json.dumps(body, sort_keys=True)).encode()).hexdigest()
    path = os.path.join(CACHE, key + '.json')
    if not FRESH and os.path.exists(path):
        age = time.time() - os.path.getmtime(path)
        if age < ttl * 3600 or sealed is not None:
            with open(path, encoding='utf-8') as f:
                cached = json.load(f)
            if (ok is None or ok(cached)) and (age < ttl * 3600 or sealed(cached)):
                return cached
    host = url.split('/')[2]
    out = None
    for i in range(tries):
        w = gap - (time.time() - _last.get(host, 0))
        if w > 0:
            time.sleep(w)
        _last[host] = time.time()
        cmd = ['curl', '-s', '-m', '120', url]
        inp = None
        if body is not None:
            cmd += ['-H', 'content-type: application/json', '--data-binary', '@-']
            inp = json.dumps(body).encode()
        out = subprocess.run(cmd, input=inp, capture_output=True)
        try:
            data = json.loads(out.stdout.decode('utf-8'))
        except Exception:
            time.sleep(3 * (i + 1))
            continue
        if not isinstance(data, (dict, list)):      # a bare string or number is an error page, never data
            time.sleep(3 * (i + 1))
            continue
        if isinstance(data, dict) and data.get('errors') and not data.get('data'):
            time.sleep(3 * (i + 1))
            continue
        if ok is not None and not ok(data):
            time.sleep(8 * (i + 1))
            continue
        with open(path, 'w', encoding='utf-8') as f:
            json.dump(data, f)
        return data
    if not FRESH and os.path.exists(path):
        with open(path, encoding='utf-8') as f:
            cached = json.load(f)
        if ok is None or ok(cached):
            log('   source refused, using the last saved reply:', url[:110])
            return cached
    raise RuntimeError('fetch failed: ' + url + ' ' + (out.stdout[:300].decode('utf-8', 'replace') if out else ''))


def _gql_obj(o):
    parts = []
    for k, v in o.items():
        parts.append(f'{k}: ' + (json.dumps(v) if not isinstance(v, dict) else _gql_obj(v)))
    return '{' + ', '.join(parts) + '}'


def _full_page(entity):
    return lambda r: bool(((r.get('data') or {}).get(entity) or {}).get('pageInfo', {}).get('hasNextPage'))


def ponder_block():
    """Ethereum block the Frankencoin indexer has reached, read fresh: {number, timestamp}"""
    try:
        b = fetch(PONDER, {'query': '{ _meta { status } }'}, ttl=0)['data']['_meta']['status']['Ethereum']['block']
        return dict(number=int(b['number']), timestamp=int(b['timestamp']))
    except Exception as e:  # noqa: BLE001 - the page then shows no block
        log('  indexer block unavailable:', e)
        return None


def ponder_all(entity, fields, where=None, order='created'):
    """every row of a Ponder list, paginated by cursor (1000 a page)"""
    items, after = [], None
    w = f', where: {_gql_obj(where)}' if where else ''
    while True:
        a = f', after: "{after}"' if after else ''
        q = '{ %s(limit: 1000, orderBy: "%s", orderDirection: "asc"%s%s) { items { %s } pageInfo { hasNextPage endCursor } } }' % (
            entity, order, w, a, fields)
        r = fetch(PONDER, {'query': q}, sealed=_full_page(entity) if entity in EVENTS and order == 'created' else None)
        if 'errors' in r:
            raise RuntimeError(json.dumps(r['errors'])[:400])
        d = r['data'][entity]
        items += d['items']
        if not d['pageInfo']['hasNextPage']:
            return items
        after = d['pageInfo']['endCursor']


def api(path):
    r = fetch(API + path)
    if isinstance(r, dict) and r.get('error'):
        raise RuntimeError(path + ': ' + str(r)[:300])
    return r


def e18(x, dec=18):
    return int(x) / 10 ** dec
