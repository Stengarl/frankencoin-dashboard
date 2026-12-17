"""Build the Frankencoin protocol dataset: ZCHF supply, savings and svZCHF, reserve, FPS/FCS gains and losses, liquidations.

Usage:  python -I -X utf8 pipeline/build_protocol.py [--fresh]
Output: dashboard/protocol.json  (read by dashboard/index.html, Protocol tab)

Sources (public, no key):
  API     api.frankencoin.com    daily ZCHF supply (all chains summed), live collateral stats, current KPIs
  Llama   api.llama.fi           daily collateral value by token (Frankencoin CDP adapter)
  Ponder  ponder.frankencoin.com every profit/loss event, equity trade, savings activity, minting update,
                                 challenge and bid; FCS deposits and wraps; the daily equity log
"""
import collections
import datetime as dt
import json
import math
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from fcutil import API, DAYS, N, ROOT, api, di, e18, fetch, log, ponder_all, ponder_block  # noqa: E402

OUT = os.path.join(ROOT, 'dashboard', 'protocol.json')
CHAIN = {1: 'Ethereum', 10: 'Optimism', 100: 'Gnosis', 137: 'Polygon', 146: 'Sonic', 8453: 'Base', 42161: 'Arbitrum', 43114: 'Avalanche'}
A = dict(
    zchf='0xb58e61c3098d85632df34eecfb899a1ed80921cb', equity='0x1ba26788dfde592fec8bcb0eaff472a42be341b2',
    fcs='0xdb861830d9ae2d1fcf99fa0cfd3973de382b0b5b', hub1='0x7546762fdb1a6d9146b33960545c3f6394265219',
    hub2='0xde12b620a8a714476a97efd14e6f7180ca653557', savref='0x27d9ad987bde08a0d083ef7e0e4043c857a17b38',
    savv2='0x3bf301b0e2003e75a3e86ab82bd1eff6a9dfb2ae', bridgeacc='0x88fd2ecd0b9250f203e99e80eb78b0c32b8adb16',
    svzchf='0xe5f130253ff137f9917c0107659a4c5262abf6b0',
)
HUBS = {A['hub1']: 'V1', A['hub2']: 'V2'}


def blank(v=None):
    return [v] * N


def ffill(s, v0=None):
    out, last = [], v0
    for x in s:
        if x is not None:
            last = x
        out.append(last)
    return out


def rnd(x, big=0):
    if x is None:
        return None
    if x == 0:
        return 0
    return round(x, big) if abs(x) >= 100 else round(x, 4)


def clip(i):
    return 0 <= i < N


# ================================================================ ZCHF supply by chain
log('supply ...')
ts = api('/ecosystem/frankencoin/totalsupply')
sup = {c: blank() for c in CHAIN}
for k, row in ts.items():
    i = di(int(k))
    if not clip(i):
        continue
    for c, v in row['allocation'].items():
        if int(c) in sup:
            sup[int(c)][i] = v
sup = {c: ffill(s, 0) for c, s in sup.items()}
sup = {c: s for c, s in sup.items() if max(s) > 1000}
log('  now', {CHAIN[c]: round(s[-1]) for c, s in sup.items()})
SUP = [sum(s[i] for s in sup.values()) for i in range(N)]          # all chains as one

# ================================================================ collateral locked in positions (USD, by token)
# History: DefiLlama's Frankencoin CDP adapter (daily, by token). Today: the API's live collateral stats,
# which also cover the few tokens DefiLlama does not price.
log('collateral ...')
ll = fetch('https://api.llama.fi/protocol/frankencoin')
cst = api('/ecosystem/collateral/stats')
CASE = {v['symbol'].upper(): v['symbol'] for v in cst['map'].values()}
col = collections.defaultdict(lambda: blank())
for pt in ll['chainTvls']['Ethereum']['tokensInUsd']:
    i = di(pt['date'])
    if clip(i):
        for t, v in pt['tokens'].items():
            col[CASE.get(t.upper(), t)][i] = v
for c in list(col):
    col[c] = ffill(col[c], 0)
for c in col:                                                   # last day = live API values
    col[c][N - 1] = 0
for v in cst['map'].values():
    col[v['symbol']][N - 1] = v['totalValueLocked']['usd']
col = {c: [x or 0 for x in s] for c, s in col.items()}
col = {c: s for c, s in col.items() if max(s) > 1000}
COL_LIVE = cst['totalValueLocked']['usd']
log(f'  live {COL_LIVE:,.0f} USD, llama last {ll["tvl"][-1]["totalLiquidityUSD"]:,.0f}, tokens {len(col)}')
corder = sorted(col, key=lambda c: -col[c][-1] - max(col[c]) * 1e-3)
ctop = corder[:9]
COL_OUT = {c: col[c] for c in ctop}
crest = corder[9:]
if crest:
    COL_OUT['Other'] = [sum(col[c][i] for c in crest) for i in range(N)]
COL_OTHER = crest

# ================================================================ daily equity log (mainnet)
log('daily log ...')
dl = ponder_all('analyticDailyLogs', 'date timestamp totalEquity totalSavings totalInflow totalOutflow fpsTotalSupply fpsPrice', order='timestamp')
EQ, FPS_S, FPS_P, NET, TSAV = blank(), blank(), blank(), blank(), blank()
for r in dl:
    i = (dt.date.fromisoformat(r['date']) - dt.date.fromisoformat(DAYS[0])).days
    if clip(i):
        EQ[i], FPS_S[i], FPS_P[i] = e18(r['totalEquity']), e18(r['fpsTotalSupply']), e18(r['fpsPrice'])
        # cumulative net income (profits - losses booked on the Equity) and total savings, as app.frankencoin.com uses them
        NET[i], TSAV[i] = e18(r['totalInflow']) - e18(r['totalOutflow']), e18(r['totalSavings'])
EQ, FPS_S, FPS_P, NET = ffill(EQ, 0), ffill(FPS_S, 0), ffill(FPS_P, 0), ffill(NET, 0)
TSAV = ffill(TSAV)

# ================================================================ profit / loss events (mainnet = what moves the Equity)
log('profit/loss events ...')
pl = ponder_all('frankencoinProfitLosss', 'chainId minter created count kind amount', where={'chainId': 1}, order='created')
SAV_MODULES = {A['savref'], A['savv2']}
COMP = ['interest', 'savings', 'fees', 'auction', 'tradefees', 'inflow', 'outflow', 'liqloss', 'otherloss']
F = {k: blank(0.0) for k in COMP}
hub_tx = collections.defaultdict(lambda: [0.0, 0.0])          # (hub, created) -> [profit, loss]
unknown = collections.Counter()
for e in pl:
    i, amt, m, kind = di(e['created']), e18(e['amount']), e['minter'], e['kind']
    if not clip(i) or kind not in ('Profit', 'Loss'):
        continue                                              # ReceivedLosses/ReceivedProfits mirror a Loss/Profit row
    fee_like = abs(amt - round(amt)) < 1e-9 and round(amt) in (1000, 1200, 2000, 3000)
    if kind == 'Loss':
        if m in SAV_MODULES or m == A['bridgeacc']:
            F['savings'][i] -= amt
        elif m in HUBS:
            hub_tx[(m, e['created'])][1] += amt
        else:
            F['otherloss'][i] -= amt
            unknown['loss ' + m] += amt
    else:
        if m in HUBS and not fee_like:
            hub_tx[(m, e['created'])][0] += amt
        elif fee_like and (m in HUBS or m in (A['zchf'], A['bridgeacc'])):
            F['fees'][i] += amt
        else:
            F['interest'][i] += amt                           # mint fees paid upfront by positions, other revenue
for (m, c), (p, l) in hub_tx.items():
    i = di(c)
    net = p - l
    if net >= 0:
        F['auction'][i] += net
    else:
        F['liqloss'][i] += net
if unknown:
    log('  other losses by minter', {k: round(v) for k, v in unknown.most_common(5)})

# ================================================================ equity trades (capital flows, FPS invest/redeem fees)
log('equity trades ...')
tr = ponder_all('equityTrades', 'kind trader amount shares price created', order='created')
kv = api('/ecosystem/frankencoin/keyvalues')
inv_tot = sum(e18(t['amount']) for t in tr if t['kind'] == 'Invested')
red_tot = sum(e18(t['amount']) for t in tr if t['kind'] == 'Redeemed')
inv_fee = e18(kv.get('Equity:InvestedFeePaidPPM', {}).get('amount', 0), 24)
red_fee = e18(kv.get('Equity:RedeemedFeePaidPPM', {}).get('amount', 0), 24)
r_inv = inv_fee / inv_tot if inv_tot else 0
r_red = red_fee / red_tot if red_tot else 0
log(f'  invested {inv_tot:,.0f} (fee {inv_fee:,.0f}, {r_inv*100:.3f}%)  redeemed {red_tot:,.0f} (fee {red_fee:,.0f}, {r_red*100:.3f}%)')
FCS_INV = blank(0.0)
for t in tr:
    i, amt = di(t['created']), e18(t['amount'])
    if not clip(i):
        continue
    if t['kind'] == 'Invested':
        fee = amt * r_inv
        F['inflow'][i] += amt - fee
        F['tradefees'][i] += fee
        if t['trader'] == A['fcs']:
            FCS_INV[i] += amt
    elif t['kind'] == 'Redeemed':
        # amount is what the seller received; the fee stays in the equity
        fee = amt * r_red / (1 - r_red) if r_red < 1 else 0
        F['outflow'][i] -= amt + fee
        F['tradefees'][i] += fee

# FCS redemption fees go to the Equity
fcsfee = ponder_all('fCSFeeDailys', 'date timestamp amount', order='timestamp')
FCS_FEE = blank(0.0)
for r in fcsfee:
    i = di(r['timestamp'])
    if clip(i):
        FCS_FEE[i] += e18(r['amount'])
        F['tradefees'][i] += e18(r['amount'])

# residual: what the events do not explain of the daily equity change (timing of the daily snapshot, rounding)
resid = blank(0.0)
for i in range(1, N):
    resid[i] = (EQ[i] - EQ[i - 1]) - sum(F[k][i] for k in COMP)
F['other'] = resid
log('  equity now %.0f, components sum %.0f, |residual| total %.0f, max day %.0f' % (
    EQ[-1], sum(sum(F[k]) for k in COMP), sum(abs(x) for x in resid), max(abs(x) for x in resid)))
log('  totals', {k: round(sum(F[k])) for k in COMP})

# ================================================================ FCS
log('FCS ...')
dep = ponder_all('fCSDeposits', 'assets shares created', order='created')
wdr = ponder_all('fCSWithdraws', 'assets shares created', order='created')
wrp = ponder_all('fCSWrappeds', 'amount created', order='created')
unw = ponder_all('fCSUnwrappeds', 'amount created', order='created')
dF = blank(0.0)
fcs_in, fcs_out, fcs_disc = blank(0.0), blank(0.0), blank(0.0)
for d in dep:
    i = di(d['created']); dF[i] += e18(d['shares']); fcs_in[i] += e18(d['assets'])
for d in wrp:
    i = di(d['created']); dF[i] += e18(d['amount']); fcs_in[i] += e18(d['amount']) * (EQ[i] / FPS_S[i] if FPS_S[i] else 0)
for d in unw:
    i = di(d['created']); dF[i] -= e18(d['amount']); fcs_out[i] -= e18(d['amount']) * (EQ[i] / FPS_S[i] if FPS_S[i] else 0)
for d in wdr:
    i = di(d['created']); sh, assets = e18(d['shares']), e18(d['assets'])
    dF[i] -= sh
    fair = sh * FPS_P[i]                     # what the shares were worth at the undiscounted price
    fcs_out[i] -= assets
    fcs_disc[i] += max(0.0, fair - assets)
FCS_S, run = blank(0.0), 0.0
for i in range(N):
    run += dF[i]; FCS_S[i] = run
fcs_first = next((i for i in range(N) if FCS_S[i] > 0), N - 1)
log(f'  FCS supply rebuilt {FCS_S[-1]:,.2f}, first day {DAYS[fcs_first]}')
FCS_A = [EQ[i] * FCS_S[i] / FPS_S[i] if FPS_S[i] else 0 for i in range(N)]     # FCS totalAssets
share = [FCS_S[i - 1] / FPS_S[i - 1] if i and FPS_S[i - 1] else 0 for i in range(N)]
G = {}
for k in ('interest', 'savings', 'fees', 'auction', 'liqloss', 'otherloss'):
    G[k] = [F[k][i] * share[i] for i in range(N)]
G['tradefees'] = [(F['tradefees'][i] - FCS_FEE[i]) * share[i] for i in range(N)]
G['fcsfee'] = [-FCS_FEE[i] * (1 - share[i]) for i in range(N)]      # paid by FCS exiters, only FCS's own share comes back
G['discount'] = fcs_disc
G['inflow'] = fcs_in
G['outflow'] = fcs_out
# entries and exits of the other FPS holders move FCS's slice of the equity along the curve
G['others'] = blank(0.0)
for i in range(1, N):
    expl = sum(G[k][i] for k in G if k != 'others')
    G['others'][i] = (FCS_A[i] - FCS_A[i - 1]) - expl

# ================================================================ savings (modules, svZCHF)
log('savings ...')
sa = ponder_all('savingsActivitys', 'chainId module account created kind amount rate balance', order='created')
kinds = collections.Counter(a['kind'] for a in sa)
log('  kinds', dict(kinds))
SIGN = {'Saved': 1, 'Withdrawn': -1, 'InterestCollected': 1}


def sav_key(a):
    if a['account'] == A['svzchf'] and a['chainId'] == 1:
        return 'svzchf'
    if a['chainId'] == 1:
        return 'legacy' if a['module'] == A['savv2'] else 'main'
    return 'c%d' % a['chainId']


bal_d = collections.defaultdict(lambda: blank(0.0))
rate_pts = collections.defaultdict(list)                     # key -> [(i, ppm)]
for a in sa:
    i = di(a['created'])
    if not clip(i):
        continue
    k = sav_key(a)
    s = SIGN.get(a['kind'])
    if s:
        bal_d[k][i] += s * e18(a['amount'])
    if a.get('rate') is not None:
        rate_pts[k].append((i, a['rate']))
for r in ponder_all('leadrateRateChangeds', 'chainId module created approvedRate', order='created'):
    i = di(r['created'])
    ks = ['legacy'] if r['module'] == A['savv2'] else (['main', 'svzchf'] if r['chainId'] == 1 else ['c%d' % r['chainId']])
    for k in ks:
        rate_pts[k].append((i, r['approvedRate']))
SAV, RATE = {}, {}
for k, d in bal_d.items():
    run, s = 0.0, []
    for i in range(N):
        run += d[i]; s.append(max(0.0, run))
    if max(s) < 5000:
        continue
    SAV[k] = s
    pts = sorted(rate_pts[k])
    rs, j, cur = [], 0, None
    for i in range(N):
        while j < len(pts) and pts[j][0] <= i:
            cur = pts[j][1]; j += 1
        rs.append(cur / 1e6 if cur is not None else None)
    RATE[k] = rs
status = ponder_all('savingsStatuss', 'chainId module balance', order='updated')
log('  rebuilt', {k: round(v[-1]) for k, v in SAV.items()}, ' indexed', {(s['chainId'], s['module'][:8]): round(e18(s['balance'])) for s in status})
SAV_NAME = {'svzchf': 'svZCHF vault', 'main': 'Savings, Ethereum (direct)', 'legacy': 'Savings V2 legacy, Ethereum'}
for k in SAV:
    if k.startswith('c'):
        SAV_NAME[k] = 'Savings, ' + CHAIN.get(int(k[1:]), k)

# ================================================================ reserve: equity + minter reserve by collateral
log('minting updates ...')
mu1 = ponder_all('mintingHubV1MintingUpdateV1s', 'position created collateral collateralSymbol collateralDecimals minted reserveContribution price size feePaid feeTimeframe annualInterestPPM', order='created')
mu2 = ponder_all('mintingHubV2MintingUpdateV2s', 'position created collateral collateralSymbol collateralDecimals minted reserveContribution price size feePaid feeTimeframe annualInterestPPM', order='created')
pos_res = {}
res_d = collections.defaultdict(lambda: blank(0.0))
for u in sorted(mu1 + mu2, key=lambda u: int(u['created'])):
    i = di(u['created'])
    r = e18(u['minted']) * u['reserveContribution'] / 1e6
    p = u['position']
    old_sym, old = pos_res.get(p, (u['collateralSymbol'], 0.0))
    res_d[old_sym][i] -= old
    res_d[u['collateralSymbol']][i] += r
    pos_res[p] = (u['collateralSymbol'], r)
RES = {}
for sym, d in res_d.items():
    run, s = 0.0, []
    for i in range(N):
        run += d[i]; s.append(max(0.0, run))
    RES[sym] = s
fps_info = api('/ecosystem/fps/info')
mr_live = fps_info['reserve']['minter']
mr_rebuilt = sum(s[-1] for s in RES.values())
log(f'  minter reserve rebuilt {mr_rebuilt:,.0f} vs live {mr_live:,.0f}; equity {EQ[-1]:,.0f} vs live {fps_info["reserve"]["equity"]:,.0f}')
# keep the 7 largest collaterals (by peak), fold the rest
order = sorted(RES, key=lambda s: -max(RES[s]))
top = [s for s in order if max(RES[s]) > 0][:7]
RES_OUT = {s: RES[s] for s in top}
rest = [s for s in order if s not in top]
if rest:
    RES_OUT['Other'] = [sum(RES[s][i] for s in rest) for i in range(N)]

# ================================================================ challenges
log('challenges ...')
pos_fields = 'position owner collateral collateralSymbol collateralDecimals price minimumCollateral reserveContribution start cooldown expiration challengePeriod created original minted collateralBalance denied closed limitForClones'
pos1 = {p['position']: p for p in ponder_all('mintingHubV1PositionV1s', pos_fields + ' annualInterestPPM', order='created')}
pos2 = {p['position']: p for p in ponder_all('mintingHubV2PositionV2s', pos_fields + ' riskPremiumPPM', order='created')}
ch_fields = 'position number txHash challenger start created duration size liqPrice bids filledSize acquiredCollateral status'
bid_fields = 'position number numberBid txHash bidder created bidType bid price filledSize acquiredCollateral challengeSize'
CH = []
mu_by_pos = collections.defaultdict(list)
for u in mu1 + mu2:
    mu_by_pos[u['position']].append(u)
# collateral market prices (daily, CHF) for the challenged collaterals
price_hist = {}


def coll_price(addr):
    if addr in price_hist:
        return price_hist[addr]
    try:
        r = fetch(API + '/prices/history/' + addr)
    except Exception:
        r = None
    pts = []
    if isinstance(r, dict) and isinstance(r.get('history'), dict):
        for k, v in r['history'].items():
            if isinstance(v, (int, float)) and v > 0:
                pts.append((int(k) // 1000, v))
    price_hist[addr] = sorted(pts)
    return price_hist[addr]


pl_hub = collections.defaultdict(lambda: [0.0, 0.0])
for (m, c), v in hub_tx.items():
    pl_hub[(HUBS[m], int(c))] = v
for ver, chs, bids, pos in (
        ('V1', ponder_all('mintingHubV1ChallengeV1s', ch_fields, order='created'), ponder_all('mintingHubV1ChallengeBidV1s', bid_fields, order='created'), pos1),
        ('V2', ponder_all('mintingHubV2ChallengeV2s', ch_fields, order='created'), ponder_all('mintingHubV2ChallengeBidV2s', bid_fields, order='created'), pos2)):
    bmap = collections.defaultdict(list)
    for b in bids:
        bmap[(b['position'], b['number'])].append(b)
    for c in chs:
        p = pos.get(c['position'], {})
        dec = int(p['collateralDecimals']) if p.get('collateralDecimals') is not None else 18
        pscale = 10 ** (36 - dec)
        bl = sorted(bmap[(c['position'], c['number'])], key=lambda b: int(b['created']))
        size = int(c['size']) / 10 ** dec
        out_bids, reward, repaid_gross, fps_net, fps_profit, fps_loss = [], 0.0, 0.0, 0.0, 0.0, 0.0
        seen_t = set()
        for b in bl:
            bid_z = e18(b['bid'])
            succeeded = b['bidType'] == 'Succeeded'
            imp = None
            if succeeded:
                reward += bid_z * 0.02
                t = int(b['created'])
                if t not in seen_t:
                    seen_t.add(t)
                    pr, lo = pl_hub.get((ver, t), (0.0, 0.0))
                    fps_profit += pr; fps_loss += lo
                    imp = pr - lo
            out_bids.append(dict(t=int(b['created']), who=b['bidder'], type=b['bidType'], bid=rnd(bid_z, 2),
                                 price=rnd(int(b['price']) / pscale, 4), filled=rnd(int(b['filledSize']) / 10 ** dec, 6),
                                 acquired=rnd(int(b['acquiredCollateral']) / 10 ** dec, 6), impact=rnd(imp, 2) if imp is not None else None,
                                 tx=b['txHash']))
        fps_net = fps_profit - fps_loss
        succ = [b for b in out_bids if b['type'] == 'Succeeded']
        avert = [b for b in out_bids if b['type'] == 'Averted']
        sold = sum(b['acquired'] or 0 for b in succ)
        proceeds = sum(b['bid'] or 0 for b in succ)
        # collateral the position held when the challenge started (last minting update before it)
        start = int(c['start'])
        before = [u for u in mu_by_pos.get(c['position'], []) if int(u['created']) <= start]
        minted_before = e18(before[-1]['minted']) if before else None
        rc = p.get('reserveContribution')
        # debt cleared: what buyers paid net of the challenger reward, plus the shortfall the equity covered
        repaid = max(0.0, proceeds - reward + fps_loss) if succ else 0.0
        if minted_before is not None and succ:
            repaid = min(repaid, minted_before)
        cp = coll_price(p.get('collateral', '')) if p.get('collateral') else []
        dur = int(c['duration'])
        mk = [(t, round(v, 6)) for t, v in cp if start - 3 * 86400 <= t <= start + 2 * dur + 3 * 86400]
        CH.append(dict(
            hub=ver, position=c['position'], number=int(c['number']), challenger=c['challenger'], tx=c['txHash'],
            start=start, duration=dur, status=c['status'],
            coll=p.get('collateralSymbol'), collAddr=p.get('collateral'), dec=dec, owner=p.get('owner'),
            pos=dict(price=rnd(int(p['price']) / pscale, 4) if p.get('price') else None,
                     challengePeriod=int(p['challengePeriod']) if p.get('challengePeriod') else None,
                     minimumCollateral=rnd(int(p['minimumCollateral']) / 10 ** dec, 6) if p.get('minimumCollateral') else None,
                     reserveContribution=(rc / 1e6) if rc is not None else None,
                     riskPremium=(p['riskPremiumPPM'] / 1e6) if p.get('riskPremiumPPM') is not None else None,
                     annualInterest=(p['annualInterestPPM'] / 1e6) if p.get('annualInterestPPM') is not None else None,
                     expiration=int(p['expiration']) if p.get('expiration') else None,
                     cooldown=int(p['cooldown']) if p.get('cooldown') and int(p['cooldown']) < 1e12 else None,
                     created=int(p['created']) if p.get('created') else None,
                     isClone=p.get('original', c['position']) != c['position'],
                     mintedBefore=rnd(minted_before, 2)),
            size=rnd(size, 6), liqPrice=rnd(int(c['liqPrice']) / pscale, 4),
            filled=rnd(int(c['filledSize']) / 10 ** dec, 6), acquired=rnd(int(c['acquiredCollateral']) / 10 ** dec, 6),
            bids=out_bids, market=mk,
            res=dict(reward=rnd(reward, 2), proceeds=rnd(proceeds, 2), sold=rnd(sold, 6), repaid=rnd(repaid, 2),
                     averted=rnd(sum(b['filled'] or 0 for b in avert), 6), returned=rnd(max(0.0, size - sum(b['filled'] or 0 for b in out_bids)), 6),
                     fpsProfit=rnd(fps_profit, 2), fpsLoss=rnd(fps_loss, 2), fpsNet=rnd(fps_net, 2),
                     fpsNetPct=rnd(fps_net / EQ[di(start)] if EQ[di(start)] else None, 6)),
        ))
CH.sort(key=lambda c: -c['start'])
log(f'  {len(CH)} challenges, {sum(len(c["bids"]) for c in CH)} bids, FPS net {sum(c["res"]["fpsNet"] or 0 for c in CH):,.0f}')

# ================================================================ loans: total debt and average rate (official aggregates)
# Ponder keeps, after every minting update, the total minted of each hub and its annual interest
# (sum of minted x (leadrate + risk premium) for V2, minted x annualInterest for V1); rate = interest / minted.
log('loans ...')
DEBT, ANN = blank(0.0), blank(0.0)
for ent in ('positionAggregatesV1Historys', 'positionAggregatesV2Historys'):
    dd, aa = blank(), blank()
    for x in ponder_all(ent, 'chainId updated totalMinted annualInterests', order='updated'):
        i = di(x['updated'])
        if clip(i):
            dd[i], aa[i] = e18(x['totalMinted']), e18(x['annualInterests'])    # last update of the day wins
    dd, aa = ffill(dd, 0), ffill(aa, 0)
    for i in range(N):
        DEBT[i] += dd[i]; ANN[i] += aa[i]
LRATE = [ANN[i] / DEBT[i] if DEBT[i] > 1000 else None for i in range(N)]
# base rate of new V2 loans: the leadrate of the SavingsV2 module, which MintingHub V2 reads (not the savings rate)
_pts, BRATE, _j, _cur = sorted(rate_pts['legacy']), [], 0, None
for i in range(N):
    while _j < len(_pts) and _pts[_j][0] <= i:
        _cur = _pts[_j][1]; _j += 1
    BRATE.append(_cur / 1e6 if _cur is not None else None)
log(f'  debt {DEBT[-1]:,.0f}, annual interest {ANN[-1]:,.0f}, average rate {(LRATE[-1] or 0)*100:.3f}%')

# savings cost, accrued: balance x rate of each module, the total scaled to the daily log figure
_svz = SAV.get('svzchf', blank(0))
COST_SV, COST_DIR, SRATE = blank(0.0), blank(0.0), blank()
for i in range(N):
    num = den = 0.0
    for k, s in SAV.items():
        r = RATE.get(k, [None] * N)[i]
        if k != 'svzchf' and r is not None and s[i] > 0:
            num += s[i] * r; den += s[i]
    r_sv = RATE.get('svzchf', [None] * N)[i] or RATE.get('main', [None] * N)[i]
    r_dir = num / den if den else r_sv
    tot = TSAV[i] if TSAV[i] is not None else (_svz[i] or 0) + sum(s[i] for k, s in SAV.items() if k != 'svzchf')
    direct = max(0.0, tot - (_svz[i] or 0))
    COST_SV[i] = (_svz[i] or 0) * (r_sv or 0) / 365
    COST_DIR[i] = direct * (r_dir or 0) / 365
    SRATE[i] = (COST_SV[i] + COST_DIR[i]) * 365 / tot if tot else None
INC_ACC = [ANN[i] / 365 for i in range(N)]
log(f'  accrued per year now: borrowers {ANN[-1]:,.0f}, savers {(COST_SV[-1] + COST_DIR[-1]) * 365:,.0f} (rate {(SRATE[-1] or 0)*100:.3f}%)')

# ================================================================ positions: debt, liquidation price and collateral over time
log('positions ...')
POS_META = {}
for ver, pos in (('V1', pos1), ('V2', pos2)):
    for a, p in pos.items():
        POS_META[a] = (ver, p)
upd = collections.defaultdict(dict)                              # position -> day -> [minted, liqPrice, size]
for u in sorted(mu1 + mu2, key=lambda u: int(u['created'])):
    i = di(u['created'])
    if not clip(i):
        continue
    dec = int(u['collateralDecimals']) if u.get('collateralDecimals') is not None else 18
    ppm = u.get('annualInterestPPM')
    upd[u['position']][i] = [rnd(e18(u['minted']), 2), float('%.6g' % (int(u['price']) / 10 ** (36 - dec))), float('%.8g' % (int(u['size']) / 10 ** dec)),
                             round(ppm / 1e6, 6) if ppm is not None else None]     # [minted, liqPrice, size, annual rate]
POS = []
coll_addr = {}
for a, days_ in upd.items():
    ver, p = POS_META.get(a, ('V2', {}))
    if not any(v[0] for v in days_.values()) and (p.get('denied') or not any(v[2] for v in days_.values())):
        continue                                                 # never borrowed and held no collateral (or was denied)
    u0 = next(u for u in (mu1 + mu2) if u['position'] == a)
    addr = (p.get('collateral') or u0['collateral']).lower()
    sym = p.get('collateralSymbol') or u0['collateralSymbol']
    coll_addr[addr] = sym
    POS.append(dict(a=a, h=ver, c=addr, exp=int(p['expiration']) if p.get('expiration') else None,
                    u=[[i] + v for i, v in sorted(days_.items())]))
log(f'  {len(POS)} positions with debt or collateral, {len(coll_addr)} collaterals; debt today {sum(p["u"][-1][1] for p in POS):,.0f}')

# borrow capacity by collateral: the minting limit of every position family (an original and its clones share one limit),
# counted from the end of the original's cooldown to its expiry. V2 keeps the family limit on the original (limitForClones);
# V1 splits it between the original and each clone, so the family limit is the sum. Denied originals never count. A closed
# original still counts: its clones can mint up to the family limit until expiry.
CAP = collections.defaultdict(lambda: blank(0.0))
fam = collections.defaultdict(float)
for a, p in pos1.items():
    fam[('V1', p.get('original') or a)] += e18(p.get('limitForClones') or 0)
for a, p in pos2.items():
    if (p.get('original') or a) == a:
        fam[('V2', a)] = e18(p.get('limitForClones') or 0)
for (ver, o), lim in fam.items():
    p = (pos1 if ver == 'V1' else pos2).get(o)
    if not p or p.get('denied') or lim <= 0:
        continue
    i0, i1 = max(0, di(int(p['start']))), min(N, di(int(p['expiration'])))
    addr = p['collateral'].lower()
    for i in range(i0, i1):
        CAP[addr][i] += lim
CAP_OUT = {}
for addr, s in CAP.items():
    if addr not in coll_addr or not max(s):
        continue
    f = next(i for i in range(N) if s[i])
    CAP_OUT[addr] = dict(first=f, v=[rnd(x) for x in s[f:]])
log('  capacity today', {coll_addr[a]: round(CAP[a][N - 1]) for a in CAP_OUT})

# collateral market prices, CHF, daily (Frankencoin API history; the last day from its live list)
plist = {x['address'].lower(): x for x in api('/prices/list') if isinstance(x, dict) and x.get('address')}
CPRICE = {}
for addr in coll_addr:
    s = blank()
    for t, v in coll_price(addr):
        i = di(t)
        if clip(i):
            s[i] = v
    live = plist.get(addr, {})
    if live.get('source') and live.get('price', {}).get('chf'):
        s[N - 1] = live['price']['chf']
    first = next((i for i in range(N) if s[i] is not None), None)
    if first is None:
        continue
    s = ffill(s)
    CPRICE[addr] = dict(first=first, p=[float('%.6g' % x) for x in s[first:]])
log(f'  market prices for {len(CPRICE)} of {len(coll_addr)} collaterals; earliest {DAYS[min(v["first"] for v in CPRICE.values())] if CPRICE else "-"}')

# DEX liquidity of each collateral on Ethereum today (GeckoTerminal: every indexed pool holding the token)
CLIQ = {}
open_now = {p['c'] for p in POS if p['u'][-1][1] > 0}
for addr in sorted(open_now):
    try:
        r = fetch('https://api.geckoterminal.com/api/v2/networks/eth/tokens/%s/pools?page=1' % addr, gap=2.5, tries=2, ok=lambda r: isinstance(r, dict) and isinstance(r.get('data'), list))
        pools = r.get('data', []) if isinstance(r, dict) else []
    except Exception as ex:
        pools = [] if 'Not Found' in str(ex) or '404' in str(ex) else None      # token unknown to GeckoTerminal = no pool
    if pools is None:
        continue
    usd = sum(float(p['attributes'].get('reserve_in_usd') or 0) for p in pools)
    vol = sum(float((p['attributes'].get('volume_usd') or {}).get('h24') or 0) for p in pools)
    top = max(pools, key=lambda p: float(p['attributes'].get('reserve_in_usd') or 0)) if pools else None
    CLIQ[addr] = dict(usd=round(usd), vol=round(vol), pools=len(pools), top=top['attributes']['name'] if top else None)
log('  DEX liquidity', {coll_addr[a]: v['usd'] for a, v in CLIQ.items()})

# ================================================================ prepaid interest: booked at mint, earned over the loan's term
# Every "borrower interest" profit is the feePaid of a minting update: interest for the whole time left to expiry,
# paid when the ZCHF is minted and not refunded on early repayment. Spread evenly over that term (the rest is
# recognised when the position closes), it gives the interest actually earned each day; the gap is still unearned.
log('prepaid interest ...')
_upd = collections.defaultdict(list)
for u in sorted(mu1 + mu2, key=lambda u: int(u['created'])):
    _upd[u['position']].append((di(u['created']), e18(u['minted'])))
TR = []
for u in mu1 + mu2:
    fp = e18(u.get('feePaid') or 0)
    if fp <= 0:
        continue
    i, T = di(u['created']), max(1.0, int(u.get('feeTimeframe') or 0) / 86400)
    close = next((j for j, m in _upd[u['position']] if j >= i and m <= 0), None)
    TR.append(dict(i=i, T=T, a=fp, close=close, addr=u['collateral'].lower(), sym=u['collateralSymbol'], pos=u['position']))
UNEARN, EARN, INT_ILLIQ = blank(0.0), blank(0.0), blank(0.0)
illiq_addr = {a for a, v in CLIQ.items() if v['usd'] < 10000}
for t in TR:
    end = t['close'] if t['close'] is not None else None
    for d in range(max(0, t['i']), N):
        if end is not None and d >= end:
            break
        UNEARN[d] += t['a'] * max(0.0, 1 - (d - t['i']) / t['T'])
    if 0 <= t['i'] < N and t['addr'] in illiq_addr:
        INT_ILLIQ[t['i']] += t['a']
for i in range(N):            # earned = booked − increase in what is still unearned
    EARN[i] = F['interest'][i] - (UNEARN[i] - (UNEARN[i - 1] if i else 0.0))
BIGFEES = sorted([dict(day=t['i'], amt=round(t['a']), sym=t['sym'], term=round(t['T']), pos=t['pos'], illiq=t['addr'] in illiq_addr)
                  for t in TR if t['a'] >= 20000 and 0 <= t['i'] < N], key=lambda x: -x['amt'])
log(f'  {len(TR)} upfront payments, total {sum(t["a"] for t in TR):,.0f} (booked interest {sum(F["interest"]):,.0f}); unearned today {UNEARN[-1]:,.0f}; '
    f'from collateral without DEX market {sum(INT_ILLIQ):,.0f}')

# ================================================================ FCS on DEXes: price history and the cost of buying
log('FCS DEX ...')
FCS_POOLS = [('Uniswap v3 FCS/ZCHF 0.3%', '0xcd795ae77a7318a396d6645baf0562d8a0312323'),
             ('Uniswap v4 ZCHF/FCS 0.25%', '0xad28ee353871bbf60e413df297379c8d70420e34a9369ea95c5db8b388c4ed9a')]
DEXP = []
for name, pool in FCS_POOLS:
    s = blank()
    try:
        r = fetch('https://api.geckoterminal.com/api/v2/networks/eth/pools/%s/ohlcv/day?aggregate=1&limit=1000&currency=token&token=%s' % (pool, A['fcs']), gap=2.5, ok=lambda r: isinstance(r, dict) and 'data' in r)
        for row in r['data']['attributes']['ohlcv_list']:
            i = di(row[0])
            if clip(i) and row[4]:
                s[i] = row[4]                                    # close, ZCHF per FCS
    except Exception as ex:
        log('  ohlcv failed', name, str(ex)[:120])
    first = next((i for i in range(N) if s[i] is not None), None)
    if first is None:
        continue
    s = ffill(s)
    DEXP.append(dict(name=name, pool=pool, first=first, p=[rnd(x, 2) for x in s[first:]]))
    log(f'  {name}: from {DAYS[first]}, last close {s[-1]:.2f}')

ZCHF_T, FCS_T = '0xB58E61C3098d85632Df34EecfB899A1Ed80921cB', '0xDb861830D9Ae2d1fCF99fA0cfd3973de382B0B5b'
QUOTES = []
for amt in (100, 1000, 5000, 10000, 25000, 50000, 100000, 250000):
    row = dict(amt=amt)
    try:
        r = fetch('https://aggregator-api.kyberswap.com/ethereum/api/v1/routes?tokenIn=%s&tokenOut=%s&amountIn=%d' % (ZCHF_T, FCS_T, amt * 10 ** 18), gap=1.2, tries=4,
                  ok=lambda r: isinstance(r, dict) and ((r.get('data') or {}).get('routeSummary') or {}).get('amountOut'))
        rs = r['data']['routeSummary']
        row['dex'] = e18(rs['amountOut'])
        row['via'] = sorted({h['exchange'] for path in rs['route'] for h in path})
    except Exception as ex:
        log('  kyber failed', amt, str(ex)[:120])
    try:
        r = fetch('https://mcp.frankencoin.com/api/preview_fcs?operation=deposit&amount=%d' % amt, gap=1.0)
        row['contract'] = float(r['result']['preview'])
    except Exception as ex:
        log('  preview_fcs failed', amt, str(ex)[:120])
    QUOTES.append(row)
fcs_info = api('/fcs/info')
fcs_disc = api('/fcs/discount')
log('  quotes', [(q['amt'], round(q['amt'] / q['dex'], 1) if q.get('dex') else None, round(q['amt'] / q['contract'], 1) if q.get('contract') else None) for q in QUOTES])

# ================================================================ ZCHF market: price in CHF, CEX volume, depth at 1% price impact
log('market ...')
MKT_FILE = os.path.join(ROOT, 'pipeline', 'market_history.json')   # Kraken keeps 720 days and depth has no history: kept here
try:
    with open(MKT_FILE, encoding='utf-8') as f:
        MH = json.load(f)
except FileNotFoundError:
    MH = {}
for k in ('usdchf', 'zchfchf', 'zchfusd', 'depth'):
    MH.setdefault(k, {})


def kraken_daily(pair, key):
    """daily bars of a Kraken pair, merged into MH[key] as {day: [close, volume]}; the day is the bar's start (UTC)"""
    try:
        r = fetch('https://api.kraken.com/0/public/OHLC?pair=%s&interval=1440' % pair, gap=1.0,
                  ok=lambda r: isinstance(r, dict) and not r.get('error') and r.get('result'))
        rows = next(v for k, v in r['result'].items() if k != 'last')
        for row in rows:
            i = di(row[0])
            if 0 <= i < N:
                MH[key][DAYS[i]] = [float(row[4]), round(float(row[6]), 2)]
    except Exception as ex:
        log('  kraken failed', pair, str(ex)[:120])


kraken_daily('USDCHF', 'usdchf')
kraken_daily('ZCHFCHF', 'zchfchf')
kraken_daily('ZCHFUSD', 'zchfusd')

# ZCHF in USD: DefiLlama's daily price (taken a few minutes before 00:00 UTC, so it lines up with Kraken's daily close)
PEG_SRC = 'DefiLlama'
DEXUSD = blank()
coin = 'ethereum:' + A['zchf']
start = int(dt.datetime(2023, 10, 28, tzinfo=dt.timezone.utc).timestamp())
while True:
    try:
        r = fetch(f'https://coins.llama.fi/chart/{coin}?start={start}&span=500&period=1d', gap=0.3)
    except Exception as ex:
        log('  llama price failed', str(ex)[:120])
        break
    pts = (r.get('coins', {}).get(coin) or {}).get('prices', [])
    for x in pts:
        if clip(di(x['timestamp'])):
            DEXUSD[di(x['timestamp'])] = x['price']
    if not pts or di(pts[-1]['timestamp']) >= N - 2:
        break
    start = pts[-1]['timestamp'] + 86400

FX = ffill([MH['usdchf'][d][0] if d in MH['usdchf'] else None for d in DAYS])
PEG_DEX = [None if DEXUSD[i] is None or FX[i] is None else DEXUSD[i] * FX[i] for i in range(N)]
PEG_CEX = [MH['zchfchf'][d][0] if d in MH['zchfchf'] and MH['zchfchf'][d][1] > 0 else None for d in DAYS]
USD_CEX = [MH['zchfusd'][d][0] if d in MH['zchfusd'] and MH['zchfusd'][d][1] > 0 else None for d in DAYS]
VOL_CHF = [MH['zchfchf'][d][1] if d in MH['zchfchf'] else None for d in DAYS]
VOL_USD = [MH['zchfusd'][d][1] if d in MH['zchfusd'] else None for d in DAYS]
CEX_VOL = [(MH['zchfchf'].get(d, [0, 0])[1] + MH['zchfusd'].get(d, [0, 0])[1]) if (d in MH['zchfchf'] or d in MH['zchfusd']) else None for d in DAYS]
peg_first = next((i for i in range(N) if PEG_DEX[i] is not None or PEG_CEX[i] is not None), N - 1)
dv = [abs(x - 1) for x in PEG_DEX if x is not None]
log(f'  peg from {DAYS[peg_first]}: {len(dv)} DEX days, median |dev| {sorted(dv)[len(dv) // 2] * 1e4:.0f} bps' if dv else '  no peg data')

# depth: the largest trade that moves the price by at most 1%, from KyberSwap routes, on each chain with ZCHF/USDC pools
ZCHF_L2 = '0xd4dd9e2f021bb459d5a5f6c24c12fe09c5d45553'
DEPTH_CHAINS = [('Ethereum', 'ethereum', A['zchf'], '0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48'),
                ('Base', 'base', ZCHF_L2, '0x833589fcd6edb6e08f4c7c32d4f71b54bda02913'),
                ('Optimism', 'optimism', ZCHF_L2, '0x0b2c639c533813f4aa9d7837caf62653d097ff85')]
SIZES = [100, 10000, 25000, 50000, 100000, 200000, 400000, 800000, 1600000, 3200000]   # ZCHF; the first one is the reference price


def kyber_out(chain, tin, tout, wei):
    r = fetch('https://aggregator-api.kyberswap.com/%s/api/v1/routes?tokenIn=%s&tokenOut=%s&amountIn=%d' % (chain, tin, tout, wei), gap=1.2, tries=2,
              ok=lambda r: isinstance(r, dict) and ((r.get('data') or {}).get('routeSummary') or {}).get('amountOut'))
    return int(r['data']['routeSummary']['amountOut'])


def depth_side(chain, z, usdc, side):
    """[(size in ZCHF, impact)] until the impact passes 1%, and the size at 1% (log-interpolated)"""
    pts, ref = [], None
    for s in SIZES:
        try:
            if side == 'sell':                                   # ZCHF -> USDC: USDC received per ZCHF
                rate = kyber_out(chain, z, usdc, s * 10 ** 18) / 1e6 / s
            else:                                                # USDC -> ZCHF: ZCHF received per USDC, for s ZCHF worth of USDC
                usd_in = s * (ref_usd or 1.15)
                rate = kyber_out(chain, usdc, z, int(usd_in * 1e6)) / 1e18 / usd_in
        except Exception as ex:
            log('  kyber failed', chain, side, s, str(ex)[:100])
            return pts, None
        if ref is None:
            ref = rate
            continue
        imp = 1 - rate / ref
        pts.append((s, round(imp, 5)))
        if imp > 0.01:
            break
    at1 = None
    below = [p for p in pts if p[1] <= 0.01]
    above = [p for p in pts if p[1] > 0.01]
    if above:
        (s0, i0), (s1, i1) = (below[-1] if below else (SIZES[0], 0.0)), above[0]
        f = (0.01 - i0) / (i1 - i0) if i1 > i0 else 0
        at1 = round(math.exp(math.log(s0) + f * (math.log(s1) - math.log(s0))))
    elif pts:
        at1 = -SIZES[-1]                                         # more than the largest size tried
    return pts, at1


DEPTH = []
for name, chain, z, usdc in DEPTH_CHAINS:
    try:
        ref_usd = kyber_out(chain, z, usdc, 100 * 10 ** 18) / 1e6 / 100
    except Exception:
        ref_usd = None
    row = dict(chain=name)
    for side in ('sell', 'buy'):
        pts, at1 = depth_side(chain, z, usdc, side)
        row[side], row[side + 'Pts'] = at1, pts
    DEPTH.append(row)
    log(f'  depth {name}: sell {row["sell"]}, buy {row["buy"]} ZCHF at 1%')
depth_ok = [r for r in DEPTH if r['sell'] is not None and r['buy'] is not None]
if depth_ok:
    MH['depth'][DAYS[N - 1]] = {r['chain']: [r['sell'], r['buy']] for r in depth_ok}
with open(MKT_FILE, 'w', encoding='utf-8') as f:
    json.dump(MH, f, separators=(',', ':'), sort_keys=True)
DEPTH_H = {}
for d, rows in MH['depth'].items():
    if d in DAYS:
        for ch, (s, b) in rows.items():
            DEPTH_H.setdefault(ch, dict(sell=blank(), buy=blank()))
            DEPTH_H[ch]['sell'][DAYS.index(d)], DEPTH_H[ch]['buy'][DAYS.index(d)] = s, b
# live price: 100 ZCHF sold on Ethereum, at Kraken's last USD/CHF
PEG_NOW = None
try:
    t = fetch('https://api.kraken.com/0/public/Ticker?pair=USDCHF', gap=1.0, ok=lambda r: isinstance(r, dict) and r.get('result'))
    fx_now = float(next(iter(t['result'].values()))['c'][0])
    PEG_NOW = dict(dex=round(kyber_out('ethereum', A['zchf'], DEPTH_CHAINS[0][3], 100 * 10 ** 18) / 1e6 / 100 * fx_now, 5), fx=fx_now)
    log(f'  ZCHF now {PEG_NOW["dex"]:.4f} CHF (USD/CHF {fx_now})')
except Exception as ex:
    log('  live peg failed', str(ex)[:120])

# ================================================================ write
SV_OTHER =[sum(s[i] for k, s in SAV.items() if k != 'svzchf') for i in range(N)]
# total deposited in savings = the official daily log figure; direct savings = that total minus svZCHF
_sv = SAV.get('svzchf', blank(0))
SV_OTHER = [max(0.0, TSAV[i] - (_sv[i] or 0)) if TSAV[i] is not None else SV_OTHER[i] for i in range(N)]
log(f'  savings total today {(_sv[N-1] or 0) + SV_OTHER[N-1]:,.0f} (daily log {TSAV[N-1]})')
data = dict(
    generatedAt=dt.datetime.now(dt.timezone.utc).strftime('%Y-%m-%dT%H:%MZ'),
    block=ponder_block(),
    day0=DAYS[0], days=N,
    supply=[rnd(x) for x in SUP],
    collateral=dict(usd={k: [rnd(x) for x in s] for k, s in COL_OUT.items()}, other=COL_OTHER, live=COL_LIVE),
    savings=dict(svzchf=[rnd(x) for x in SAV.get('svzchf', blank(0))], other=[rnd(x) for x in SV_OTHER],
                 rate=RATE.get('svzchf') or RATE.get('main')),
    reserve=dict(equity=[rnd(x) for x in EQ], minter={k: [rnd(x) for x in s] for k, s in RES_OUT.items()},
                 live=dict(equity=fps_info['reserve']['equity'], minter=mr_live, balance=fps_info['reserve']['balance'])),
    fps=dict(price=[rnd(x) for x in FPS_P], supply=[rnd(x) for x in FPS_S], equity=[rnd(x) for x in EQ],
             comp={k: [rnd(x, 2) for x in s] for k, s in F.items()}, net=[rnd(x, 2) for x in NET],
             unearned=[rnd(x, 2) for x in UNEARN], earned=[rnd(x, 2) for x in EARN], intIlliq=[rnd(x, 2) for x in INT_ILLIQ], bigFees=BIGFEES),
    fcs=dict(first=fcs_first, supply=[rnd(x) for x in FCS_S], assets=[rnd(x) for x in FCS_A],
             comp={k: [rnd(x, 2) for x in s] for k, s in G.items()}),
    challenges=CH,
    loans=dict(debt=[rnd(x) for x in DEBT], rate=[round(x, 6) if x is not None else None for x in LRATE],
               income=[rnd(x, 2) for x in INC_ACC], costSv=[rnd(x, 2) for x in COST_SV], costDirect=[rnd(x, 2) for x in COST_DIR],
               srate=[round(x, 6) if x is not None else None for x in SRATE], base=BRATE),
    positions=dict(pos=POS, coll={a: s for a, s in coll_addr.items()}, prices=CPRICE, liq=CLIQ, cap=CAP_OUT),
    fcsdex=dict(pools=DEXP, quotes=QUOTES, at=dt.datetime.now(dt.timezone.utc).strftime('%Y-%m-%dT%H:%MZ'),
                ask=fcs_info['token']['ask'], bid=fcs_info['token']['bid'], discount=fcs_disc.get('discount'), invFee=r_inv),
    market=dict(first=peg_first, pegSrc=PEG_SRC, pegDex=[None if x is None else round(x, 5) for x in PEG_DEX[peg_first:]],
                pegCex=[None if x is None else round(x, 5) for x in PEG_CEX[peg_first:]],
                cexVol=[None if x is None else round(x) for x in CEX_VOL[peg_first:]],
                usdDex=[None if x is None else round(x, 5) for x in DEXUSD[peg_first:]],
                usdCex=[None if x is None else round(x, 5) for x in USD_CEX[peg_first:]],
                volChf=[None if x is None else round(x) for x in VOL_CHF[peg_first:]],
                volUsd=[None if x is None else round(x) for x in VOL_USD[peg_first:]],
                depth=DEPTH, depthHist={ch: {k: v[peg_first:] for k, v in h.items()} for ch, h in DEPTH_H.items()},
                now=PEG_NOW, at=dt.datetime.now(dt.timezone.utc).strftime('%Y-%m-%dT%H:%MZ')),
)
with open(OUT, 'w', encoding='utf-8') as f:
    json.dump(data, f, separators=(',', ':'))
log(f'wrote {OUT}: {os.path.getsize(OUT)//1024} KB')
