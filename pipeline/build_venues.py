"""Build the ZCHF venues dataset (DEX pools, lending markets, vaults) with daily history.

Usage:  python -I -X utf8 pipeline/build_venues.py [--fresh]
Output: dashboard/data.json  (consumed by dashboard/index.html)

Sources (all public, no key):
  GeckoTerminal   pool list, current reserves, daily USD volume (OHLCV)
  DefiLlama       yields charts (TVL, base/reward APY), lend/borrow charts, Frankencoin TVL, coin prices
  Ponder          Frankencoin indexer: ZCHF balance of every address on every chain, savings, minting
  Morpho API      ZCHF markets and vaults history
  Merkl           incentive campaigns
  eth.blockscout  token transfers of mainnet pools (non-ZCHF side of pools DefiLlama does not track)
Raw responses are cached in pipeline/cache (20 h TTL) so a rerun is cheap; --fresh ignores the cache.
"""
import datetime as dt
import hashlib
import json
import math
import os
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CACHE = os.path.join(ROOT, 'pipeline', 'cache')
SNAP = os.path.join(ROOT, 'pipeline', 'snapshots.json')
OUT = os.path.join(ROOT, 'dashboard', 'data.json')
FRESH = '--fresh' in sys.argv
TTL_H = float(os.environ.get('FC_TTL_H', 20))   # cache lifetime; the hourly GitHub job sets it below 1 h
TTL_SEALED = 24 * 365                              # history that can no longer change (full past pages, closed windows)
os.makedirs(CACHE, exist_ok=True)

DAY0 = dt.date(2023, 10, 28)                       # Frankencoin launch
TODAY = dt.datetime.now(dt.timezone.utc).date()
N = (TODAY - DAY0).days + 1
DAYS = [(DAY0 + dt.timedelta(i)).isoformat() for i in range(N)]

ZCHF = {1: '0xb58e61c3098d85632df34eecfb899a1ed80921cb'}
for c in (10, 100, 137, 146, 8453, 42161, 43114):
    ZCHF[c] = '0xd4dd9e2f021bb459d5a5f6c24c12fe09c5d45553'
CHAIN = {1: 'Ethereum', 10: 'Optimism', 100: 'Gnosis', 137: 'Polygon', 146: 'Sonic', 8453: 'Base', 42161: 'Arbitrum', 43114: 'Avalanche'}
GT_NET = {1: 'eth', 10: 'optimism', 8453: 'base', 137: 'polygon_pos', 100: 'xdai', 42161: 'arbitrum'}
STABLES = {'USDC', 'USDT', 'CRVUSD', 'USD0', 'DAI', 'USDS'}
FPS_LIKE = {'FCS', 'WFPS', 'FPS'}


def log(*a):
    print(*a, flush=True)


def di(ts):
    """day index of a unix timestamp (seconds)"""
    return (dt.datetime.fromtimestamp(int(ts), dt.timezone.utc).date() - DAY0).days


# ---------------------------------------------------------------- http + cache
_last = {}


def _throttle(host, gap):
    t = _last.get(host, 0)
    w = gap - (time.time() - t)
    if w > 0:
        time.sleep(w)
    _last[host] = time.time()


def fetch(url, body=None, gap=0.0, ttl=TTL_H, tries=6, sealed=None, post=None, stale_ok=True):
    """sealed: check of a cached response that marks it final (kept whatever its age); post: shrink a response before caching;
    stale_ok: when the source keeps refusing, fall back to the last saved reply, however old"""
    key = hashlib.sha1((url + json.dumps(body, sort_keys=True)).encode()).hexdigest()
    path = os.path.join(CACHE, key + '.json')
    if not FRESH and os.path.exists(path):
        age = time.time() - os.path.getmtime(path)
        if age < ttl * 3600 or sealed is not None:
            with open(path, encoding='utf-8') as f:
                cached = json.load(f)
            if age < ttl * 3600 or sealed(cached):
                return cached
    host = url.split('/')[2]
    for i in range(tries):
        _throttle(host, gap)
        cmd = ['curl', '-s', '-m', '120', url]
        inp = None
        if body is not None:
            cmd += ['-H', 'content-type: application/json', '--data-binary', '@-']
            inp = json.dumps(body).encode()
        out = subprocess.run(cmd, input=inp, capture_output=True)
        try:
            data = json.loads(out.stdout.decode('utf-8'))
        except Exception:
            time.sleep(4 * (i + 1))
            continue
        if not isinstance(data, (dict, list)):      # a bare string or number is an error page, never data
            time.sleep(4 * (i + 1))
            continue
        if isinstance(data, dict) and (data.get('status', {}) if isinstance(data.get('status'), dict) else {}).get('error_code') == 429:
            time.sleep(15)
            continue
        if isinstance(data, dict) and ((data.get('status') == '0' and 'No ' not in str(data.get('message')))
                                       or 'too many' in str(data.get('message', '')).lower()):
            time.sleep(30 * (i + 1))     # Blockscout error (rate limit, timeout): retry, never cache
            continue
        if post is not None:
            data = post(data)
        with open(path, 'w', encoding='utf-8') as f:
            json.dump(data, f)
        return data
    if not FRESH and os.path.exists(path) and stale_ok:
        log('   source refused, using the last saved reply:', url[:110])
        with open(path, encoding='utf-8') as f:
            return json.load(f)
    raise RuntimeError('fetch failed: ' + url + ' ' + out.stdout[:300].decode('utf-8', 'replace'))


def gt(path):
    return fetch('https://api.geckoterminal.com/api/v2' + path, gap=2.3)


EVENTS = {'savingsActivitys', 'eRC20Balances'}   # never rewritten: full pages sorted by creation are final


def _full_page(entity):
    return lambda r: bool(((r.get('data') or {}).get(entity) or {}).get('pageInfo', {}).get('hasNextPage'))


def ponder_all(entity, fields, where, order='created'):
    """paginate a Ponder list (limit 1000, cursor)"""
    items, after = [], None
    w = json.dumps(where).replace('"', '\\"')
    while True:
        a = f', after: "{after}"' if after else ''
        q = '{ %s(limit: 1000, orderBy: "%s", orderDirection: "asc", where: %s%s) { items { %s } pageInfo { hasNextPage endCursor } } }' % (
            entity, order, _gql_obj(where), a, fields)
        r = fetch('https://ponder.frankencoin.com/', {'query': q}, gap=0.2,
                  sealed=_full_page(entity) if entity in EVENTS and order == 'created' else None)
        if 'errors' in r:
            raise RuntimeError(json.dumps(r['errors'])[:400])
        d = r['data'][entity]
        items += d['items']
        if not d['pageInfo']['hasNextPage']:
            return items
        after = d['pageInfo']['endCursor']


def _gql_obj(o):
    parts = []
    for k, v in o.items():
        parts.append(f'{k}: ' + (json.dumps(v) if not isinstance(v, dict) else _gql_obj(v)))
    return '{' + ', '.join(parts) + '}'


def morpho(q):
    r = fetch('https://api.morpho.org/graphql', {'query': q}, gap=0.5)
    if 'errors' in r:
        raise RuntimeError(json.dumps(r['errors'])[:300])
    return r['data']


# ---------------------------------------------------------------- series helpers
def blank():
    return [None] * N


def ffill(s, start=None, stop=None):
    """forward-fill from first value; leaves None before first value (or before start)"""
    out, last = list(s), None
    for i in range(N):
        if out[i] is not None:
            last = out[i]
        elif last is not None and (start is None or i >= start) and (stop is None or i <= stop):
            out[i] = last
    return out


def from_points(points, agg='last'):
    """points: [(day_index, value)] -> daily list"""
    s = blank()
    for i, v in points:
        if 0 <= i < N and v is not None:
            if agg == 'sum':
                s[i] = (s[i] or 0) + v
            else:
                s[i] = v
    return s


def mul(a, b):
    return [None if (x is None or y is None) else x * y for x, y in zip(a, b)]


def add(*ss):
    out = blank()
    for i in range(N):
        vals = [s[i] for s in ss if s[i] is not None]
        out[i] = sum(vals) if vals else None
    return out


def zero_after(s, first):
    """fill None with 0 from `first` on (for flows such as volume)"""
    return [(0 if (v is None and i >= first) else v) for i, v in enumerate(s)]


# ---------------------------------------------------------------- prices
def llama_price_series(coin):
    pts = []
    start = int(dt.datetime(2023, 10, 28, tzinfo=dt.timezone.utc).timestamp())
    while True:
        r = fetch(f'https://coins.llama.fi/chart/{coin}?start={start}&span=500&period=1d', gap=0.3)
        p = (r.get('coins', {}).get(coin) or {}).get('prices', [])
        if not p:
            break
        pts += [(di(x['timestamp']), x['price']) for x in p]
        last = p[-1]['timestamp']
        if di(last) >= N - 2:      # pages can hold fewer points than the span when the source has gaps
            break
        start = last + 86400
    s = ffill(from_points(pts))
    first = next((v for v in s if v is not None), None)
    return [first if v is None else v for v in s]


log('prices ...')
ZCHF_USD = llama_price_series('ethereum:' + ZCHF[1])
ETH_USD = llama_price_series('coingecko:ethereum')
dlog = ponder_all('analyticDailyLogs', 'date timestamp fpsPrice totalSavings', {}, order='timestamp')
FPS_CHF = ffill(from_points([(di(x['timestamp']), int(x['fpsPrice']) / 1e18) for x in dlog]))
FPS_USD = mul(FPS_CHF, ZCHF_USD)


def price_series(sym):
    s = sym.upper()
    if s in STABLES:
        return [1.0] * N
    if s == 'ZCHF':
        return ZCHF_USD
    if s in ('WETH', 'ETH'):
        return ETH_USD
    if s in FPS_LIKE:
        return FPS_USD
    return None


# ---------------------------------------------------------------- balances
def zchf_balance(chain, addr):
    """daily ZCHF balance (token units) of an address, from Ponder transfer index"""
    addr = addr.lower()
    tok = ZCHF[chain]
    ev = []
    for side, bal in (('to', 'balanceTo'), ('from', 'balanceFrom')):
        for x in ponder_all('eRC20Balances', f'created count {bal}', {'chainId': chain, 'token': tok, side: addr}):
            ev.append((int(x['created']), int(x['count']), int(x[bal]) / 1e18))
    ev.sort()
    return ffill(from_points([(di(c), b) for c, _, b in ev])), (di(ev[0][0]) if ev else None)


V2_MAX_PAGES = 150     # 7,500 transfers at most; past that the history is left to the ZCHF-side estimate


def blockscout_v2_tail(token, addr, from_block):
    """transfers from `from_block` (inclusive) to now with Blockscout's v2 API (newest first, 50 per page).
    Returns [(block, log_index, day, to, from, value_raw, hash)]."""
    items, params = [], ''
    for k in range(V2_MAX_PAGES + 1):
        if k == V2_MAX_PAGES:
            raise RuntimeError(f'v2 tail longer than {V2_MAX_PAGES} pages from block {from_block}')
        r = fetch(f'https://eth.blockscout.com/api/v2/addresses/{addr}/token-transfers?type=ERC-20&token={token}' + params, gap=0.4, tries=6)
        if not isinstance(r, dict):
            raise RuntimeError('blockscout v2 reply is not an object')
        page = r.get('items') or []
        items += [x for x in page if int(x['block_number']) >= from_block]
        nxt = r.get('next_page_params')
        if not page or not nxt or int(page[-1]['block_number']) < from_block:
            break
        params = ''.join(f'&{k}={v}' for k, v in nxt.items())
    return [(int(x['block_number']), int(x['log_index']), di(ts_of(x['timestamp'])), x['to']['hash'].lower(),
             x['from']['hash'].lower(), int(x['total']['value']), x['transaction_hash'] if 'transaction_hash' in x else x.get('tx_hash'))
            for x in items]


def _slim_tokentx(d):
    """keep only the fields blockscout_balance reads (full pages are cached for good)"""
    if isinstance(d.get('result'), list):
        d['result'] = [{k: t.get(k) for k in ('hash', 'logIndex', 'from', 'to', 'value', 'timeStamp', 'blockNumber')} for t in d['result']]
    return d


# Checkpoints of Blockscout histories, committed with the repo: balance and daily points up to a block whose
# transfers are all more than two days old, so a run with an empty cache (the hourly GitHub job) only reads what follows.
BS_CKPT = os.path.join(ROOT, 'pipeline', 'blockscout_history.json')
bs_ckpt = {}
if os.path.exists(BS_CKPT):
    with open(BS_CKPT, encoding='utf-8') as f:
        bs_ckpt = json.load(f)


def blockscout_balance(token, addr, decimals, created=None):  # created kept for callers
    """daily balance of `token` held by `addr` on Ethereum, from eth.blockscout token transfers"""
    addr = addr.lower()
    ck_id = f'{token.lower()}:{addr}'
    ck = bs_ckpt.get(ck_id)                          # kept even with --fresh: Blockscout v1 no longer serves old pages
    bal0, pts0, start = (ck['bal'], [(DAY0_ORD(d), b) for d, b in ck['pts']], ck['next']) if ck else (0, [], 0)
    # v1 rows carry no log index: a transfer is identified by (block, tx hash, to, from, value), ordered by its
    # position in the reply (v1) or its log index (v2)
    ev, page_start = {}, start                       # key -> (block, order, day, to, from, value_raw)
    while True:
        try:
            r = fetch(f'https://eth.blockscout.com/api?module=account&action=tokentx&address={addr}&contractaddress={token}&page=1&offset=5000&sort=asc&startblock={page_start}', gap=3, tries=2, stale_ok=False,
                      sealed=lambda d: len(d.get('result') or []) >= 5000, post=_slim_tokentx)
        except RuntimeError:
            log('   blockscout v1 refused, finishing from block', page_start, 'with the v2 API')
            for b, li, d, to, fr, val, h in blockscout_v2_tail(token, addr, page_start):
                ev.setdefault((b, (h or '').lower(), to, fr, val), (b, li, d, to, fr, val))
            break
        rows = r.get('result') or []
        new = 0
        for n, t in enumerate(rows):
            b, to, fr, val = int(t['blockNumber']), t['to'].lower(), t['from'].lower(), int(t['value'])
            key = (b, t['hash'].lower(), to, fr, val)
            if key in ev:
                continue
            ev[key] = (b, len(ev) + n, di(t['timeStamp']), to, fr, val)
            new += 1
        if len(rows) < 5000 or not new:
            break
        page_start = int(rows[-1]['blockNumber'])
    bal, pts, frozen = bal0, list(pts0), None
    cut = N - 3                                      # transfers on or before this day are final
    for b, _, d, to, fr, val in sorted(ev.values(), key=lambda e: (e[0], e[1])):
        v = val / 10 ** decimals
        if to == addr:
            bal += v
        if fr == addr:
            bal -= v
        pts.append((d, bal))
        if d <= cut:
            frozen = (b, bal, len(pts))
    if frozen and (not ck or frozen[0] + 1 > ck['next']):
        daily = {}
        for d, b in pts[:frozen[2]]:
            daily[d] = b
        bs_ckpt[ck_id] = dict(next=frozen[0] + 1, bal=frozen[1], pts=[[DAYS[d] if 0 <= d < N else d, b] for d, b in sorted(daily.items())])
        with open(BS_CKPT, 'w', encoding='utf-8') as f:
            json.dump(bs_ckpt, f, indent=0, sort_keys=True)
    return ffill(from_points(pts))


def DAY0_ORD(d):
    """day index of an ISO date saved in a checkpoint"""
    return (dt.date.fromisoformat(d) - DAY0).days if isinstance(d, str) else d


# ---------------------------------------------------------------- snapshots (forward history for what has no backfill)
snaps = {}
if os.path.exists(SNAP):
    with open(SNAP, encoding='utf-8') as f:
        snaps = json.load(f)


def snap_series(vid, key):
    pts = [(DAYS.index(d), v[vid][key]) for d, v in snaps.items() if d in DAYS and vid in v and v[vid].get(key) is not None]
    return from_points(pts)


# ---------------------------------------------------------------- venue registry
# DEX pools. llama = DefiLlama yields pool id when it tracks the pool (exact TVL + reward APY history).
DEX = [
    dict(id='uni3-usdt', chain=1, name='Uniswap v3 ZCHF/USDT', proto='Uniswap v3', pool='0x8e4318e2cb1ae291254b187001a59a1f8ac78cef', fee=0.0001, llama='fd20e294-586b-46c6-ae46-260b0940d3b4',
         url='https://app.uniswap.org/explore/pools/ethereum/0x8E4318E2cb1ae291254B187001a59a1f8ac78cEF'),
    dict(id='curve-crvusd', chain=1, name='Curve crvUSD/ZCHF', proto='Curve', pool='0x027b40f5917fcd0eac57d7015e120096a5f92ca9', fee='curve', llama='d85aeae0-e233-4c1e-8620-66569a571609',
         url='https://www.curve.finance/dex/ethereum/pools/0x027B40F5917FCd0eac57d7015e120096A5F92ca9', note="LP fees = daily growth of the pool's virtual price (Curve's base APR, what LPs keep after rebalancing). CRV gauge rewards at minimum boost counted as incentives."),
    dict(id='uni3-weth', chain=1, name='Uniswap v3 ZCHF/WETH', proto='Uniswap v3', pool='0x79dc831d556954fbc37615a711df16b0b61df083', fee=0.003, llama='4ce93f84-a3dd-45fe-9bb0-515c8c5a00ae', tvl='llama',
         url='https://app.uniswap.org/explore/pools/ethereum/0x79DC831D556954FBC37615A711DF16B0B61DF083'),
    dict(id='uni2-xauh', chain=1, name='Uniswap v2 XAUH/ZCHF', proto='Uniswap v2', pool='0x9f237eab28907781834182a6ee1f0a321c4e9aff', fee=0.003, tvl='v2',
         url='https://app.uniswap.org/explore/pools/ethereum/0x9f237eab28907781834182a6ee1f0a321c4e9aff'),
    dict(id='uni3-fcs', chain=1, name='Uniswap v3 FCS/ZCHF', proto='Uniswap v3', pool='0xcd795ae77a7318a396d6645baf0562d8a0312323', fee=0.003, tvl='balances',
         url='https://app.uniswap.org/explore/pools/ethereum/0xcd795ae77a7318a396d6645baf0562d8a0312323'),
    dict(id='uni4-fcs', chain=1, name='Uniswap v4 ZCHF/FCS', proto='Uniswap v4', pool='0xad28ee353871bbf60e413df297379c8d70420e34a9369ea95c5db8b388c4ed9a', fee=0.0025, tvl='snap',
         url='https://app.uniswap.org/explore/pools/ethereum/0xad28ee353871bbf60e413df297379c8d70420e34a9369ea95c5db8b388c4ed9a', note='Uniswap v4 keeps all pools in one contract: TVL history starts when this dashboard began tracking it.'),
    dict(id='uni4-xan', chain=1, name='Uniswap v4 ZCHF/XAN', proto='Uniswap v4', pool='0x12718afa3f4488a9ad47a882754c7950611feac52ee7d7f6244e2209066a75aa', fee=0.01, tvl='snap',
         url='https://app.uniswap.org/explore/pools/ethereum/0x12718afa3f4488a9ad47a882754c7950611feac52ee7d7f6244e2209066a75aa', note='Uniswap v4: TVL history starts when this dashboard began tracking it.'),
    dict(id='uni4-usdt', chain=1, name='Uniswap v4 ZCHF/USDT', proto='Uniswap v4', pool='0x9b46d1f6ae0173e0', fee=0.0001, tvl='snap', fullid=True,
         url='https://app.uniswap.org/explore/pools/ethereum'),
    dict(id='curve-usdt', chain=1, name='Curve ZCHF/USDT', proto='Curve', pool='0x6031bdd613e6a2f587b244e078053fe7bbabe3b5', fee='curve', tvl='balances',
         url='https://www.curve.finance/dex/ethereum/pools/0x6031bDd613E6A2F587b244e078053Fe7BbaBE3B5', note="LP fees = daily growth of the pool's virtual price (Curve's base APR)."),
    dict(id='uni3-usdt05', chain=1, name='Uniswap v3 ZCHF/USDT 0.05%', proto='Uniswap v3', pool='0x6a1591698d46102aa19371b6ee2d4bdf8edca009', fee=0.0005, tvl='balances',
         url='https://app.uniswap.org/explore/pools/ethereum/0x6a1591698d46102aa19371b6ee2d4bdf8edca009'),
    dict(id='uni3-wfps', chain=1, name='Uniswap v3 WFPS/ZCHF', proto='Uniswap v3', pool='0x62ed2dcd7f7eeff5', fee=0.0001, tvl='balances', fullid=True,
         url='https://app.uniswap.org/explore/pools/ethereum'),
    dict(id='op-uni3-usdc05', chain=10, name='Uniswap v3 ZCHF/USDC 0.05%', proto='Uniswap v3', pool='0xc8a2e29d58b91c37a9d8dc6ab2535eb0b42c8f4b', fee=0.0005, llama='3544718f-aafa-56cf-8d75-5e05c2cc2b1c',
         url='https://app.uniswap.org/explore/pools/optimism/0xc8a2e29d58b91c37a9d8dc6ab2535eb0b42c8f4b', note='Pool used by the Frankencoin Amplifier (protocol-minted ZCHF liquidity).'),
    dict(id='op-uni3-usdc01', chain=10, name='Uniswap v3 ZCHF/USDC 0.01%', proto='Uniswap v3', pool='0x56c7e6b073ea8437936b503f583d91d8651ee064', fee=0.0001, llama='594cb408-4201-5ce9-bbf4-4dde49cfa675',
         url='https://app.uniswap.org/explore/pools/optimism/0x56c7e6b073ea8437936b503f583d91d8651ee064'),
    dict(id='base-aero-usdc', chain=8453, name='Aerodrome ZCHF/USDC', proto='Aerodrome Slipstream', pool='0x80891885537e20e240987385490017fc03d9d7ed', fee=0.0005, tvl='balances',
         url='https://aerodrome.finance/deposit?token0=0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913&token1=0xD4dD9e2F021BB459D5A5f6c24C12fE09c5D45553', note='No Aerodrome gauge, so no AERO emissions.'),
    dict(id='base-stabull', chain=8453, name='Stabull ZCHF/USDC', proto='Stabull', pool='0xc77c42baa1bdf2708c5ef8cfca3533b3e09b058f', fee=None, tvl='balances', merkl=True, gt=False,
         url='https://app.stabull.finance/add-liquidity/0xd4dd9e2f021bb459d5a5f6c24c12fe09c5d45553?chain=8453', note='Not indexed by GeckoTerminal: no volume data. STABUL incentives via Merkl.'),
    dict(id='poly-stabull', chain=137, name='Stabull ZCHF/USDC', proto='Stabull', pool='0xd840d0361c36709e62c13ec42253dc0c3e326c1d', fee=None, tvl='balances', merkl=True, gt=False,
         url='https://app.stabull.finance', note='Not indexed by GeckoTerminal: no volume data. STABUL incentives via Merkl.'),
]

MORPHO_MARKETS = []          # discovered
LEND_CURVE = [dict(id='llamalend-svzchf', chain=1, name='Llamalend svZCHF/crvUSD', proto='Curve Llamalend', controller='0xFd85e847cDd2549f213E276e4B57B0690169F043',
                   url='https://www.curve.finance/llamalend/ethereum/markets/', note='svZCHF (savings-wrapped ZCHF) is the collateral; lenders supply crvUSD. Lender incentives = CRV at minimum boost. Source: Curve prices API.')]
VAULT_LLAMA = [
    dict(id='convex-crvusd', chain=1, name='Convex crvUSD/ZCHF', proto='Convex', llama='34f1ecee-852f-4720-8371-b83cde5ea86b', url='https://curve.convexfinance.com/stake/ethereum/514',
         note='Stakes Curve crvUSD/ZCHF LP tokens: its TVL is part of the Curve pool TVL.'),
    dict(id='stakedao-crvusd', chain=1, name='Stake DAO crvUSD/ZCHF', proto='Stake DAO', llama='fd66e795-75cc-493c-9afd-a7d91ffa00ac', url='https://www.stakedao.org/yield',
         note='Stakes Curve crvUSD/ZCHF LP tokens: its TVL is part of the Curve pool TVL.'),
]
MORPHO_VAULTS = [
    dict(id='morpho-alpha', chain=1, name='Alpha ZCHF Vault', proto='Morpho vault', address='0xFa7ED49Eb24A6117D8a3168EEE69D26b45C40C63', url='https://app.morpho.org/ethereum/vault/0xFa7ED49Eb24A6117D8a3168EEE69D26b45C40C63'),
    dict(id='morpho-alpha-safe', chain=1, name='Alpha ZCHF Safe Vault', proto='Morpho vault', address='0x6619F92861C760AD11BA0D56E8ED63A33EccE22B', url='https://app.morpho.org/ethereum/vault/0x6619F92861C760AD11BA0D56E8ED63A33EccE22B'),
]

venues = []


def mk(v, cat, series, current=None, est=False, first=None):
    v = dict(v)
    v.update(cat=cat, chainName=CHAIN.get(v['chain'], str(v['chain'])), series=series, est=est)
    if first is not None:
        v['first'] = first
    v['current'] = current or {}
    venues.append(v)
    return v


# ---------------------------------------------------------------- DefiLlama yields
def llama_chart(pool):
    r = fetch(f'https://yields.llama.fi/chart/{pool}', gap=0.5)
    return r.get('data') or []


def llama_lb_chart(pool):
    r = fetch(f'https://yields.llama.fi/chartLendBorrow/{pool}', gap=0.5)
    return r.get('data') or []


def ts_of(iso):
    return int(dt.datetime.fromisoformat(iso.replace('Z', '+00:00')).timestamp())


# ---------------------------------------------------------------- DEX build
def gt_pool_info(net, pool):
    r = gt(f'/networks/{net}/pools/{pool}?include=base_token,quote_token')
    d = r.get('data')
    if not d:
        return None
    toks = {t['id']: t['attributes'] for t in r.get('included', [])}
    a = d['attributes']
    base = toks.get(d['relationships']['base_token']['data']['id'], {})
    quote = toks.get(d['relationships']['quote_token']['data']['id'], {})
    return dict(address=a['address'], tvl=float(a['reserve_in_usd'] or 0), vol24=float((a.get('volume_usd') or {}).get('h24') or 0),
                created=a.get('pool_created_at'), tokens=[base, quote], name=a['name'])


def gt_volume(net, pool):
    pts, before = [], None
    for _ in range(3):
        q = f'/networks/{net}/pools/{pool}/ohlcv/day?aggregate=1&limit=1000&currency=usd' + (f'&before_timestamp={before}' if before else '')
        r = gt(q)
        lst = (((r.get('data') or {}).get('attributes') or {}).get('ohlcv_list')) or []
        pts += [(di(c[0]), float(c[5])) for c in lst]
        if len(lst) < 1000:
            break
        before = min(c[0] for c in lst)
    return from_points(pts)


def curve_fee(pool):
    r = fetch('https://ethereum-rpc.publicnode.com', {'jsonrpc': '2.0', 'id': 1, 'method': 'eth_call', 'params': [{'to': pool, 'data': '0xddca3f43'}, 'latest']}, gap=0.3)
    try:
        return int(r['result'], 16) / 1e10
    except Exception:
        return 0.0004


CURVE_PRICES = 'https://prices.curve.finance/v1'
_curve_gauges = None


def curve_crv_min_apr(pool):
    """live CRV gauge APR at minimum boost (%), as curve.finance shows it; None if the pool has no gauge"""
    global _curve_gauges
    if _curve_gauges is None:
        r = fetch('https://api.curve.finance/v1/getPools/big/ethereum', gap=0.5, ttl=1)
        _curve_gauges = {p['address'].lower(): p.get('gaugeCrvApy') for p in ((r.get('data') or {}).get('poolData') or [])}
    g = _curve_gauges.get(pool.lower())
    return g[0] if g and g[0] is not None else None


def curve_lp_fees(pool, tvl):
    """What Curve LPs actually earn: daily growth of the pool's virtual price x TVL (Curve's base APR).
    Twocrypto pools spend part of their fees on rebalancing, so volume x fee overstates it.
    Last day = live base_daily_apr, the figure curve.finance displays. Returns (fees, live base APR as a fraction)."""
    info = fetch(f'{CURVE_PRICES}/pools/ethereum/{pool}', gap=0.3, ttl=1)
    start, end = int(info.get('creation_ts') or 0), int(time.time())
    vp = {}
    s = start
    while s < end:
        e = s + 29 * 86400                       # the API refuses windows longer than ~30 days
        r = fetch(f'{CURVE_PRICES}/snapshots/ethereum/{pool}?agg=day&start={s}&end={e}', gap=0.3, ttl=TTL_SEALED if e < end - 2 * 86400 else 1)
        for x in r.get('data') or []:
            if x.get('virtual_price'):
                vp[int(x['timestamp'])] = float(x['virtual_price'])
        s = e
    day_vp = from_points([(di(t), v) for t, v in sorted(vp.items())])
    fees = blank()
    for i in range(1, N):
        if day_vp[i] and day_vp[i - 1] and tvl[i]:
            fees[i] = (day_vp[i] / day_vp[i - 1] - 1) * tvl[i]
    base = info.get('base_daily_apr')
    if base is not None and tvl[N - 1]:
        fees[N - 1] = base * tvl[N - 1] / 365
    return fees, base


def resolve_full_pool(v):
    """some pools were listed with a short id; look them up in the GeckoTerminal token pool list"""
    for pg in range(1, 4):
        r = gt(f'/networks/eth/tokens/{ZCHF[1]}/pools?page={pg}')
        for p in r.get('data') or []:
            if p['attributes']['address'].lower().startswith(v['pool']):
                return p['attributes']['address']
    return None


def merkl_incentives(addr, chain):
    r = fetch(f'https://api.merkl.xyz/v4/opportunities?search=ZCHF&items=100', gap=1)
    s = blank()
    camps_out = []
    for o in r if isinstance(r, list) else []:
        if o.get('identifier', '').lower() != addr.lower() or o.get('chainId') != chain:
            continue
        cs = fetch(f"https://api.merkl.xyz/v4/campaigns?opportunityId={o['id']}", gap=1)
        for c in cs if isinstance(cs, list) else []:
            tok = c.get('rewardToken') or {}
            amt = int(c['amount']) / 10 ** int(tok.get('decimals', 18))
            price = tok.get('price') or 0
            a, b = di(c['startTimestamp']), di(c['endTimestamp'])
            n = max(1, b - a + 1)
            for i in range(max(0, a), min(N - 1, b) + 1):
                s[i] = (s[i] or 0) + amt * price / n
            camps_out.append(dict(start=DAYS[max(0, min(N - 1, a))], end=DAYS[max(0, min(N - 1, b))], token=tok.get('symbol'), amount=round(amt), usdNow=round(amt * price)))
    return s, camps_out


log('DEX pools ...')
for v in DEX:
    net = GT_NET[v['chain']]
    if v.get('fullid'):
        full = resolve_full_pool(v)
        if not full:
            log('  skip (not found)', v['id'])
            continue
        v['pool'] = full
    info = gt_pool_info(net, v['pool']) if v.get('gt', True) else None
    cur = dict(tvl=info['tvl'] if info else None, vol24=info['vol24'] if info else None)
    fee = v.get('fee')
    if fee == 'curve':
        fee = curve_fee(v['pool'])
        lp_share = 0.5
    else:
        lp_share = 1.0
    v['feeTier'] = fee
    est = False
    reward = blank()
    zb = None                          # ZCHF held by the pool (token units), when its transfers can be read
    # ---- TVL
    if v['chain'] == 1 and v.get('llama') and v.get('tvl') is None:
        v['tvl'] = 'balances'          # mainnet: exact rebuild from transfers beats DefiLlama's gappy series
        ch = llama_chart(v['llama'])
        reward = from_points([(di(ts_of(x['timestamp'])), (x.get('apyReward') or 0) / 100 * x['tvlUsd'] / 365) for x in ch])
    if v.get('llama') and v.get('tvl') in (None, 'llama'):
        ch = llama_chart(v['llama'])
        raw = from_points([(di(ts_of(x['timestamp'])), x['tvlUsd']) for x in ch])
        reward = from_points([(di(ts_of(x['timestamp'])), (x.get('apyReward') or 0) / 100 * x['tvlUsd'] / 365) for x in ch])
        # 3-day median removes DefiLlama's one-day glitches
        med = blank()
        for i in range(N):
            if raw[i] is None:
                continue
            w = [raw[j] for j in (i - 1, i, i + 1) if 0 <= j < N and raw[j] is not None]
            med[i] = sorted(w)[len(w) // 2]
        zb, zfirst = zchf_balance(v['chain'], v['pool'])
        zside = mul(zb, ZCHF_USD)
        # days DefiLlama misses (late start, gaps): exact ZCHF side x last known total/ZCHF ratio
        tvl, ratio, gap, last_obs = blank(), None, 0, None
        for i in range(N):
            if med[i] is not None and zside[i]:
                ratio = min(max(med[i] / zside[i], 1.0), 20.0)
            if med[i] is not None:
                tvl[i], last_obs = med[i], i
            elif zside[i] is not None:
                r = ratio if ratio is not None else next((min(max(med[j] / zside[j], 1.0), 20.0) for j in range(i, N) if med[j] is not None and zside[j]), 2.0)
                tvl[i] = zside[i] * r
                if last_obs is None or i - last_obs > 3:
                    gap += 1
        est = gap > 7
        first = zfirst if zfirst is not None else next((i for i, x in enumerate(tvl) if x is not None), None)
    elif v.get('tvl') == 'v2':
        zb, first = zchf_balance(v['chain'], v['pool'])
        tvl = [None if x is None else 2 * x for x in mul(zb, ZCHF_USD)]
    elif v.get('tvl') == 'balances':
        zb, first = zchf_balance(v['chain'], v['pool'])
        zside = mul(zb, ZCHF_USD)
        others = []
        toks = info['tokens'] if info else []
        if v['chain'] == 1 and toks:
            for t in toks:
                if t.get('symbol', '').upper() == 'ZCHF':
                    continue
                ps = price_series(t.get('symbol', ''))
                if ps is None:
                    continue
                try:
                    bal = blockscout_balance(t['address'], v['pool'], int(t.get('decimals') or 18), info.get('created'))
                except (RuntimeError, AttributeError, KeyError, TypeError) as e:
                    log('   transfer history unavailable, TVL estimated from the ZCHF side:', str(e)[:120])
                    others = []
                    break
                others.append(mul(bal, ps))
        if others:
            tvl = add(zside, *others)
        else:
            # no transfer history for the other token: scale the exact ZCHF side by today's ratio
            zc = zside[N - 1] or 0
            ratio = (cur['tvl'] / zc) if (cur.get('tvl') and zc > 1) else 2.0
            ratio = min(max(ratio, 1.0), 10.0)
            tvl = [None if x is None else x * ratio for x in zside]
            est = True
    else:  # snapshots only (Uniswap v4)
        tvl = snap_series(v['id'], 'tvl')
        first = None
    if cur.get('tvl') is not None:
        tvl[N - 1] = cur['tvl']
    tvl = ffill(tvl)
    if first is None:
        first = next((i for i, x in enumerate(tvl) if x is not None), N - 1)
    # ---- volume and fees
    if v.get('gt', True):
        vol = zero_after(gt_volume(net, v['pool']), first)
        if cur.get('vol24') is not None and vol[N - 1] is None:
            vol[N - 1] = cur['vol24']
        fees = [None if x is None else x * fee * lp_share for x in vol] if fee else blank()
    else:
        vol, fees = blank(), blank()
    inc = zero_after(reward, first)
    camps = []
    if v.get('merkl'):
        m, camps = merkl_incentives(v['pool'], v['chain'])
        inc = add(inc, m)
    # "APR now": the rates each venue's own site shows today
    t_now = cur.get('tvl') or tvl[N - 1]
    if v.get('fee') == 'curve':
        fees, base = curve_lp_fees(v['pool'], tvl)
        crv = curve_crv_min_apr(v['pool'])
        if crv is not None and t_now:
            inc[N - 1] = crv / 100 * t_now / 365
        cur['feeApr'], cur['incApr'] = base, (crv / 100 if crv is not None else 0)
        if crv is not None:
            log(f"  curve live {v['id']}: base {base * 100:.2f}% + CRV {crv:.2f}%")
    elif t_now:
        cur['feeApr'] = (cur['vol24'] * fee * lp_share * 365 / t_now) if (fee and cur.get('vol24') is not None) else None
        cur['incApr'] = (inc[N - 1] or 0) * 365 / t_now
    v['campaigns'] = camps
    v['lpShare'] = lp_share
    ser = dict(tvl=tvl, vol=vol, fees=zero_after(fees, first) if fee else fees, inc=zero_after(inc, first))
    if zb is not None:
        ser['zbal'] = mul(zb, ZCHF_USD)                          # USD value of the ZCHF side, like every other money series
    mk(v, 'dex', ser, cur, est=est, first=first)
    log(f"  {v['id']:16s} tvl now {round(tvl[N-1] or 0):>10,} first {DAYS[first]} {'est' if est else ''}")

# ---------------------------------------------------------------- lending
log('lending ...')
# Frankencoin minting positions (protocol is the lender)
minted_pts, int_pts = {}, {}
for ver in ('V1', 'V2'):
    rows = ponder_all(f'positionAggregates{ver}Historys', 'chainId updated totalMinted annualInterests', {}, order='updated')
    per_chain = {}
    for x in rows:
        per_chain.setdefault(x['chainId'], []).append(x)
    ms, as_ = [], []
    for c, xs in per_chain.items():
        ms.append(ffill(from_points([(di(x['updated']), int(x['totalMinted']) / 1e18) for x in xs])))
        as_.append(ffill(from_points([(di(x['updated']), int(x['annualInterests']) / 1e18) for x in xs])))
    minted_pts[ver] = add(*ms) if ms else blank()
    int_pts[ver] = add(*as_) if as_ else blank()
minted = add(minted_pts['V1'], minted_pts['V2'])
annual = add(int_pts['V1'], int_pts['V2'])
proto = fetch('https://api.llama.fi/protocol/frankencoin', gap=0.5)
coll = ffill(from_points([(di(x['date']), x['totalLiquidityUSD']) for x in proto.get('tvl', [])]))
borrowed = mul(minted, ZCHF_USD)
lrev = [None if x is None else x / 365 for x in mul(annual, ZCHF_USD)]
bapr = [None if (m is None or not m or a is None) else a / m for m, a in zip(minted, annual)]
first = next(i for i, x in enumerate(minted) if x)
mk(dict(id='fc-positions', chain=1, name='Frankencoin minting positions', proto='Frankencoin', url='https://app.frankencoin.com/mint',
        note='The protocol itself is the lender: ZCHF is minted against collateral. TVL = collateral value (DefiLlama). Lender revenue = interest run-rate earned by the reserve / FPS holders (V1 + V2 hubs).'),
   'lend', dict(tvl=coll, borrowed=borrowed, lrev=zero_after(lrev, first), linc=zero_after(blank(), first), binc=zero_after(blank(), first), bapr=bapr, lapr=bapr),
   dict(tvl=coll[N - 1], borrowed=borrowed[N - 1]), first=first)

# Morpho markets lending ZCHF
mk_list = morpho('{ markets(first: 60, where: {search: "ZCHF"}) { items { marketId morphoBlue { chain { id } } creationTimestamp loanAsset { symbol } collateralAsset { symbol } lltv } } }')['markets']['items']
OPT = 'options: {startTimestamp: %d, endTimestamp: %d, interval: DAY}' % (int(dt.datetime(2025, 1, 1, tzinfo=dt.timezone.utc).timestamp()), int(time.time()))
for m in mk_list:
    if m['loanAsset']['symbol'] != 'ZCHF' or m['morphoBlue']['chain']['id'] != 1:
        continue
    ser = {}
    for f in ('supplyAssetsUsd', 'borrowAssetsUsd', 'collateralAssetsUsd', 'supplyApy', 'borrowApy'):
        d = morpho('{ markets(first: 1, where: {uniqueKey_in: ["%s"]}) { items { historicalState { %s(%s) { x y } } } } }' % (m['marketId'], f, OPT))
        pts = d['markets']['items'][0]['historicalState'][f] or []
        ser[f] = ffill(from_points([(di(p['x']), p['y']) for p in pts if p['y'] is not None]))
    sup = ser['supplyAssetsUsd']
    if max([x or 0 for x in sup]) < 20000:
        continue
    col = (m['collateralAsset'] or {}).get('symbol') or 'idle'
    lltv = round(int(m['lltv'] or 0) / 1e16, 1)
    tvl = sup  # Morpho's own convention: TVL = total supplied (market size)
    lrev = [None if (s is None or a is None) else s * a / 365 for s, a in zip(sup, ser['supplyApy'])]
    first = next((i for i, x in enumerate(sup) if x), N - 1)
    mk(dict(id='morpho-' + m['marketId'][2:10], chain=1, name=f'Morpho {col}/ZCHF' + (f' ({lltv}%)' if col != 'idle' else ''), proto='Morpho', marketId=m['marketId'],
            url='https://app.morpho.org/ethereum/market/' + m['marketId'], note='TVL = total ZCHF supplied (Morpho convention; collateral not counted).'),
       'lend', dict(tvl=tvl, borrowed=ser['borrowAssetsUsd'], lrev=zero_after(lrev, first), linc=zero_after(blank(), first), binc=zero_after(blank(), first),
                    bapr=ser['borrowApy'], lapr=ser['supplyApy'], supply=sup), dict(tvl=tvl[N - 1]), first=first)
    log('  morpho', col, lltv)

def curve_lend_snapshots(controller):
    rows, end = [], None
    for _ in range(20):
        u = f'https://prices.curve.finance/v1/lending/markets/ethereum/{controller}/snapshots?fetch_on_chain=false&agg=day&limit=100' + (f'&end={end}' if end else '')
        d = fetch(u, gap=0.5).get('data') or []
        if not d:
            break
        rows += d
        end = min(ts_of(x['timestamp'] + 'Z') for x in d) - 86400
    return rows


for v in LEND_CURVE:
    rows = curve_lend_snapshots(v['controller'])
    g = lambda k: ffill(from_points([(di(ts_of(x['timestamp'] + 'Z')), x.get(k)) for x in rows if x.get(k) is not None]))
    sup, bor, colv = g('total_assets_usd'), g('total_debt_usd'), g('collateral_balance_usd')
    apy, bapy, crv = g('lend_apy'), g('borrow_apy'), g('lend_apr_crv_0_boost')
    # the last daily snapshot lags: overwrite today with the live market state
    live = next((m for m in fetch('https://prices.curve.finance/v1/lending/markets/ethereum?fetch_on_chain=true&page=1&per_page=100', gap=0.5, ttl=1).get('data') or []
                 if m['controller'].lower() == v['controller'].lower()), None)
    if live:
        for s_, k in ((sup, 'total_assets_usd'), (bor, 'total_debt_usd'), (colv, 'collateral_balance_usd'), (apy, 'lend_apy'), (bapy, 'borrow_apy'), (crv, 'lend_apr_crv_0_boost')):
            if live.get(k) is not None:
                s_[N - 1] = live[k]
        log(f"  llamalend live: lend {live.get('lend_apy'):.2f}% + CRV {live.get('lend_apr_crv_0_boost')}%")
    tvl = [None if s is None else s - (b or 0) + (c or 0) for s, b, c in zip(sup, bor, colv)]
    lrev = [None if (s is None or a is None) else s * a / 100 / 365 for s, a in zip(sup, apy)]
    linc = [None if (s is None or a is None) else s * a / 100 / 365 for s, a in zip(sup, crv)]
    first = next((i for i, x in enumerate(tvl) if x is not None), N - 1)
    mk(v, 'lend', dict(tvl=tvl, borrowed=bor, lrev=zero_after(lrev, first), linc=zero_after(linc, first), binc=zero_after(blank(), first),
                       bapr=[None if x is None else x / 100 for x in bapy], lapr=[None if x is None else x / 100 for x in apy], supply=sup),
       dict(tvl=tvl[N - 1]), first=first)

# ---------------------------------------------------------------- vaults
log('vaults ...')
acts = ponder_all('savingsActivitys', 'chainId module account created count balance rate', {})
status = ponder_all('savingsStatuss', 'chainId module balance rate', {}, order='updated')
by_mod = {}
for x in acts:
    by_mod.setdefault((x['chainId'], x['module']), []).append(x)
MOD_NAME = {('1', '0x27d9ad987bde08a0d083ef7e0e4043c857a17b38'): 'Frankencoin Savings', ('1', '0x3bf301b0e2003e75a3e86ab82bd1eff6a9dfb2ae'): 'Frankencoin Savings (legacy V2)'}
for (chain, mod), xs in by_mod.items():
    xs.sort(key=lambda x: (int(x['created']), int(x['count'])))
    accts, total, pts, rpts = {}, 0.0, [], []
    for x in xs:
        b = int(x['balance']) / 1e18
        total += b - accts.get(x['account'], 0.0)
        accts[x['account']] = b
        pts.append((di(x['created']), total))
        rpts.append((di(x['created']), int(x['rate']) / 1e6))
    bal = ffill(from_points(pts))
    rate = ffill(from_points(rpts))
    if max([x or 0 for x in bal]) < 20000:
        continue
    st = next((s for s in status if s['chainId'] == chain and s['module'] == mod), None)
    live = int(st['balance']) / 1e18 if st else None
    tvl = mul(bal, ZCHF_USD)
    rev = [None if (t is None or r is None) else t * r / 365 for t, r in zip(tvl, rate)]
    first = next(i for i, x in enumerate(bal) if x is not None)
    cid = int(chain)
    name = MOD_NAME.get((str(chain), mod), 'Frankencoin Savings')
    mk(dict(id=f'savings-{cid}-{mod[2:8]}', chain=cid, name=name, proto='Frankencoin', module=mod, url='https://app.frankencoin.com/savings',
            note='Depositor revenue = balance x savings rate (simple interest, before the 3-day start delay).'),
       'vault', dict(tvl=tvl, rev=zero_after(rev, first), inc=zero_after(blank(), first), apr=rate),
       dict(tvl=tvl[N - 1], balanceZchf=bal[N - 1], liveBalanceZchf=live, rate=rate[N - 1]), first=first)
    log(f'  savings {cid} {mod[:8]} rebuilt {round(bal[N-1] or 0):,} live {round(live or 0):,}')

for v in MORPHO_VAULTS:
    ser = {}
    for f in ('totalAssetsUsd', 'netApy'):
        d = morpho('{ vaultByAddress(address: "%s", chainId: %d) { historicalState { %s(%s) { x y } } } }' % (v['address'], v['chain'], f, OPT))
        pts = d['vaultByAddress']['historicalState'][f] or []
        ser[f] = ffill(from_points([(di(p['x']), p['y']) for p in pts if p['y'] is not None]))
    tvl = ser['totalAssetsUsd']
    rev = [None if (t is None or a is None) else t * a / 365 for t, a in zip(tvl, ser['netApy'])]
    first = next((i for i, x in enumerate(tvl) if x is not None), N - 1)
    mk(v, 'vault', dict(tvl=tvl, rev=zero_after(rev, first), inc=zero_after(blank(), first), apr=ser['netApy']), dict(tvl=tvl[N - 1]), first=first)

for v in VAULT_LLAMA:
    ch = llama_chart(v['llama'])
    tvl = ffill(from_points([(di(ts_of(x['timestamp'])), x['tvlUsd']) for x in ch]))
    base = ffill(from_points([(di(ts_of(x['timestamp'])), (x.get('apyBase') or 0) / 100) for x in ch]))
    rew = ffill(from_points([(di(ts_of(x['timestamp'])), (x.get('apyReward') or 0) / 100) for x in ch]))
    rev = [None if (t is None or a is None) else t * a / 365 for t, a in zip(tvl, base)]
    inc = [None if (t is None or a is None) else t * a / 365 for t, a in zip(tvl, rew)]
    first = next((i for i, x in enumerate(tvl) if x is not None), N - 1)
    mk(v, 'vault', dict(tvl=tvl, rev=zero_after(rev, first), inc=zero_after(inc, first), apr=add(base, rew)), dict(tvl=tvl[N - 1]), first=first)

# ---------------------------------------------------------------- filter, snapshot, write
# Frankencoin's own minting and Savings get their own dashboard section; the Safe vault never held enough to matter.
# Alpha ZCHF Vault only supplies the xCVX Morpho market (double count); WBTC market and Stabull pools are too small (user, 2026-12-10).
EXCLUDE_IDS = {'fc-positions', 'morpho-alpha-safe', 'morpho-alpha', 'morpho-e3a65a68', 'base-stabull', 'poly-stabull'}
EXCLUDE_PREFIX = ('savings-',)
keep = []
for v in venues:
    if v['id'] in EXCLUDE_IDS or v['id'].startswith(EXCLUDE_PREFIX):
        log('  drop (excluded)', v['id'])
        continue
    t = [x for x in v['series']['tvl'] if x is not None]
    vol = sum(x for x in v['series'].get('vol', []) if x) if v['cat'] == 'dex' else 0
    if (max(t) if t else 0) >= 20000 or (t and t[-1] >= 10000) or vol >= 500000:
        keep.append(v)
    else:
        log('  drop (small)', v['id'])

today = DAYS[N - 1]
snaps.setdefault(today, {})
for v in keep:
    snaps[today][v['id']] = {'tvl': v['series']['tvl'][N - 1]}
with open(SNAP, 'w', encoding='utf-8') as f:
    json.dump(snaps, f, indent=0)


def pack(s, first):
    out = []
    for x in s[first:]:
        if x is None:
            out.append(None)
        elif abs(x) < 1 and x != 0:
            out.append(round(x, 6))
        else:
            out.append(round(x, 2) if abs(x) < 1000 else round(x))
    return out


data = dict(
    generatedAt=dt.datetime.now(dt.timezone.utc).strftime('%Y-%m-%dT%H:%MZ'),
    day0=DAYS[0], days=N,
    fx=dict(zchfUsd=[round(x, 5) for x in ZCHF_USD]),
    venues=[dict({k: v[k] for k in v if k not in ('series', 'llama', 'fullid', 'gt', 'merkl', 'tvl', 'fee')},
                 series={k: pack(s, v['first']) for k, s in v['series'].items()}) for v in keep],
)
os.makedirs(os.path.dirname(OUT), exist_ok=True)
with open(OUT, 'w', encoding='utf-8') as f:
    json.dump(data, f, separators=(',', ':'))
log(f'wrote {OUT}: {len(keep)} venues, {os.path.getsize(OUT)//1024} KB')
