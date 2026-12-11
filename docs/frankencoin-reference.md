# Frankencoin — fiche de référence pour le dashboard

Synthèse établie le 9 décembre 2026 à partir de la doc (docs.frankencoin.com), de l'API (v0.4.6), du serveur MCP (v4.0.1), de l'indexeur Ponder et des repos GitHub `Frankencoin`, `ponder`, `frankencoin-api`, `frankencoin-dapp` et `frankencoin-mcp`. Toutes les valeurs chiffrées ont été relevées en direct ce jour-là.

Fichiers bruts dans `docs/reference/` :
- `api-openapi-0.4.6.json` : spec Swagger complète de l'API.
- `ponder-graphql-entities.txt` : toutes les entités GraphQL avec leurs champs et types.
- `mcp-tools-4.0.1.json` : les 27 outils MCP avec leurs schémas d'entrée.

---

## 1. Le protocole en bref

| Brique | Rôle | Point clé pour le dashboard |
|---|---|---|
| **ZCHF** | Stablecoin qui suit le franc suisse, adossé à du collatéral | Pas de rachat garanti à 1 CHF. Le peg tient grâce au collatéral, aux réserves, aux taux et au marché |
| **Positions** (MintingHub V1 et V2) | Un emprunteur dépose du collatéral et mint du ZCHF. Une position est soit un *original* (proposition, frais de 1 000 ZCHF, ≥ 3 jours de veto possible), soit un *clone* (reprend les paramètres d'un original) | `price` est un **prix de liquidation stocké, choisi par l'emprunteur**. Ce n'est pas un oracle |
| **Challenges / enchères** | N'importe qui peut challenger une position en déposant le même collatéral. Phase 1 à prix fixe (le challenger est racheté, la position est « avertie »), puis phase 2 en enchère hollandaise (le collatéral de la position est vendu) | Pas d'oracle de prix : le marché teste la valeur du collatéral. Le challenger touche 2 % de l'enchère. Chaque phase dure `challengePeriod` |
| **Frais de mint** | Les intérêts sont prélevés **d'avance** : `taux × durée restante`. Une `reserveContribution` (en ppm) est retenue en réserve minter | V2 : taux = leadrate global (« mint rate ») + `riskPremiumPPM`. Net reçu = brut − réserve − frais |
| **Réserve / Equity** | Contrat Equity : réserve = réserve minter + equity. Les pertes touchent d'abord la réserve de la position, puis l'equity, puis les réserves minter partagées | `x + m + r = z + b + e` (bilan stylisé, §2) |
| **FPS** (Frankencoin Pool Share) | Token d'equité sous-jacent. Courbe : `prix = 3 × equity / supply` | Rachat direct possible si la durée de détention moyenne est ≥ 90 jours |
| **FCS** (Frankencoin Share Token) | Wrapper ERC-4626 au ratio 1:1 sur FPS, sur mainnet uniquement. C'est le token canonique de gouvernance et de parts depuis l'audit de juillet 2026 | Ne jamais présenter les métriques FPS comme des métriques FCS. *Binding* = FCS détient plus des 2/3 des votes FPS. Une décote s'applique aux rachats |
| **Gouvernance** | Par veto : un acteur qualifié a plus de 1 % des votes. Les votes = solde × durée de détention | Minters (60 jours, 1 200 ZCHF), taux (7 jours de grâce), CCIP |
| **Savings** | Taux simple fixé par la gouvernance, délai de 3 jours avant que les intérêts courent | Modules : SavingsV2 legacy (1 %, verrou de retrait) et Savings avec referral (3,5 %) |
| **Multichain** | ZCHF circule sur 8 chaînes via Chainlink CCIP (burn/mint). FCS reste sur mainnet, seuls des snapshots de votes sont envoyés aux autres chaînes | Même adresse `0xD4dD…5553` sur toutes les L2 |
| **Stablecoin bridges** | Conversion 1:1 avec un stablecoin CHF externe. Actif : **CHFAU** (AllUnity). XCHF et VCHF sont historiques | Limite de 10 M, environ 994 k mintés |
| **Amplifier** | Minter qui fournit de la liquidité ZCHF/USD sur Uniswap v3. Deux déploiements : mainnet ZCHF/USDT et Optimism ZCHF/USDC | Routes `/amplifier/*`, non documentées dans la GitBook |

## 2. Formules utiles

```
Bilan :        bridge assets x + créances minters m + réserve r = supply z + réserve minter b + equity e
Prix FPS :     p = 3·K / s     (K = equity en ZCHF, s = supply FPS)
Equilibre :    3e ≈ z − x      (modèle, pas une contrainte du code)
Revenu net :   intérêts emprunteurs + autres revenus − coût savings − pertes
Frais V2 :     frais = minted × (mintRate + riskPremium) × jours restants / 365
Intérêts V2 :  annualInterests = Σ minted × (riskPremiumPPM + mintLeadRate) / 1e6
Prix contrat → ZCHF par token entier : rawPrice × 10^collateralDecimals / 10^36
Décote FCS :   d = ((S − q/2) / (S + R))^4   (R décroît sur 7 jours)
FCS totalAssets = ZCHF.equity() × FCS.supply / FPS.supply
```

## 3. Architecture des données

```
 Contrats on-chain (8 chaînes)
        │  events
        ▼
 Ponder (ponder.frankencoin.com)  ← GraphQL public, ~58 tables, temps réel
        │
        ├──► API REST (api.frankencoin.com, NestJS)  ← cache, agrégats, enrichissement
        │       · interroge Ponder toutes les 6 s, chaque module est rafraîchi toutes les 1 à 10 min
        │       · ajoute les prix (DefiLlama/CoinGecko) et des lectures on-chain (viem/Alchemy)
        │
        └──► MCP (mcp.frankencoin.com)  ← au-dessus de l'API, de Ponder, de RPC publics, Kraken, CoinGecko, Dune…
                · REST sans session : GET /api/<tool>
```

Le dapp officiel combine les trois couches : `@frankencoin/api` (Axios), Ponder (Apollo GraphQL) et des lectures de contrats (wagmi/viem).

### Quelle source pour quel besoin

| Besoin | Source recommandée | Pourquoi |
|---|---|---|
| KPIs actuels (supply, TVL, réserve, savings, FCS) | **API REST** | Déjà agrégés et mis en cache, la plupart des valeurs sont déjà mises à l'échelle |
| Séries historiques fines ou filtrées | **Ponder GraphQL** | Pagination par curseur, filtres `where`, pas de plafond de 1 000 lignes |
| Peg ZCHF/CHF, profondeur DEX/CEX, stress test, ratings | **MCP REST** | N'existe que là (Kraken, CoinGecko, Pharos/Xerberus) |
| Valeurs exactes en temps réel (intérêts courus, votes, previews FCS) | **Lecture on-chain** (viem + ABIs `@frankencoin/zchf`) | L'API et Ponder ne calculent pas l'accrual |

---

## 4. API REST — `https://api.frankencoin.com` (v0.4.6, sans clé)

La doc GitBook décrit la v0.4.2. Les routes marquées ★ existent uniquement dans la v0.4.6 et ne sont pas documentées.

| Domaine | Routes | Contenu et unités |
|---|---|---|
| Statut | `/status` | Santé de l'API et bloc Ponder courant |
| ZCHF | `/ecosystem/frankencoin/info` | `token.supply` (mis à l'échelle), `token.usd`, `chains[id].supply` et compteurs, `tvl.{chf,usd}` |
| | `/ecosystem/frankencoin/totalsupply` | Historique journalier `{ts: {supply, allocation{chainId}}}` (mis à l'échelle) |
| | `/ecosystem/frankencoin/keyvalues` | Compteurs globaux en valeurs brutes (`Equity:Profits`, `Savings:TotalSaved`, `MintingHubV2:TotalChallenges`…) |
| FPS / réserve | `/ecosystem/fps/info` | `token.price`, `totalSupply`, `marketCap`, `earnings.{profit,loss}`, `reserve.{balance,equity,minter}` (mis à l'échelle) |
| FCS | `/fcs/info`, `/fcs/discount`, ★`/fcs/fees` | Prix ask/bid de référence, totalAssets, isBinding. La décote vaut 1 quand il n'y a pas de décote |
| Collatéral | `/ecosystem/collateral/{list,mapping,positions,positions/details,stats}` | `stats` : TVL et prix par collatéral, nombre de positions |
| Positions | `/positions/{list,mapping,open,requests,owners}` | Valeurs brutes : `minted` en 1e18, `collateralBalance` avec `collateralDecimals`, `price` à l'échelle 1e36/décimales, taux en ppm |
| | `/positions/mintingupdates/{list,mapping,position/:v/:addr,owner/:addr}` | Historique des mints/remboursements avec `feePaid` |
| | `/positions/owner/:addr/{fees,debt,history,transfers}` | Vues par emprunteur |
| Challenges | `/challenges/{list,mapping,challengers,positions,prices}`, `/challenges/bids/*` | `status` est un label d'indexeur : un `Success` ne signifie pas forcément une liquidation |
| Prix | `/prices/{list,mapping,ticker/:t,erc20/*}` | `price.{chf,usd}` par token entier, `timestamp` en **millisecondes** |
| | `/prices/history/{list,:addr,ratio}`, `/prices/marketChart` | Prix journaliers des collatéraux. `ratio` : collatéral/supply et collatéral/free float |
| Savings | `/savings/core/{info,ranked,balance/:a,activity/:a}` | Module : valeurs brutes, `rate` en ppm. Totaux à la racine déjà mis à l'échelle |
| | `/savings/leadrate/{info,rates,proposals}`, `/savings/referrer/:r/*` | Taux approuvés, propositions de taux, referrals |
| Analytics | `/analytics/dailyLog/json` | Environ 900 jours depuis le 28/10/2023 : equity, savings, prix FPS, gains réalisés (bruts, 1e18) |
| | `/analytics/transactionLog/json` | **Toujours passer `limit` et `firstItem`**, sinon erreur 500. Pagination via `after=endCursor` |
| | `/analytics/profitLossLog`, `/analytics/fps/{earnings,exposure}`, ★`/analytics/mintingRevenue` | Ventilation des revenus, exposition par collatéral, P/E, P/B |
| Gouvernance | `/ecosystem/minter/list[/:chainId]` | Propositions de minters avec message et veto |
| ★ Bridge CCIP | `/bridge/{chains,proposals,proposals/pending}` | Couloirs, rate limits, propositions AddChain/RemoveChain |
| ★ Stablecoin bridge | `/ecosystem/stablecoin-bridge/{list,events}` | État et flux du bridge CHFAU |
| ★ Amplifier | `/amplifier/{list,positions/:a,activity/:a}` | Limite, emprunts, valeur du pool, ratio de collatéralisation moyen |
| ★ GodEye | `/godeye/{tokens,timeline,holders,graph,addressbook,search,address/:a[/journey,/transfers]}` | Ledger complet des transferts : holders, concentration (top1/10/100), flux, timeline supply/holders/volume |
| ★ Reporting | `/reporting/fps/yearly?address=&token=&year=` | Revenu annuel FPS/FCS attribuable à une adresse |
| Transferts | `/transfer/reference/*` | Seulement les transferts avec référence |

## 5. Ponder GraphQL — `POST https://ponder.frankencoin.com/`

Les champs de liste sont au pluriel avec un `s` final, même quand ça donne une forme bizarre (`frankencoinProfitLosss`, `eRC20Statuss`). Les types sont en PascalCase.

```graphql
{
  positionAggregatesV2Historys(limit: 100, orderBy: "updated", orderDirection: "desc",
                               where: { chainId: 1 }, after: "<endCursor>") {
    totalCount
    items { chainId updated totalMinted annualInterests }
    pageInfo { hasNextPage endCursor }
  }
  _meta { status }   # bloc indexé par chaîne
}
```

Les BigInt arrivent sous forme de chaînes brutes. Entités les plus utiles pour un dashboard :
- `eRC20TotalSupplys` : supply journalière par chaîne. Les jours sans événement sont absents, il faut reporter la dernière valeur connue.
- `positionAggregatesV{1,2}History` : historique du total minté et des intérêts annuels.
- `analyticDailyLogs` / `analyticTransactionLogs` : mainnet uniquement.
- `savingsActivitys`, `leadrateRateChangeds`, `mintingRevenueDailys`, `fCSFeeDailys`, `equityTrades`, `fCSDeposits`/`fCSWithdraws`/`fCSWrappeds`
- `mintingHubV2ChallengeV2s`, `mintingHubV2MintingUpdateV2s`, `stablecoinBridgeHistorys`, `amplifierActivitys`, `priceDiscoverys` (prix ZCHF tiré du pool Uniswap ZCHF/USDT)

## 6. MCP — `https://mcp.frankencoin.com`

- MCP Streamable HTTP : `POST /mcp`. Pour un dashboard, le plus simple est le **REST** `GET /api/<tool>?…` (aucune session nécessaire). Limite : 120 requêtes par minute.
- Outils propres au MCP (absents de l'API) :
  - `get_peg_history` : bougies Kraken ZCHF/CHF et écarts en bps. Il faut obligatoirement `from` et `to` en secondes Unix, sur des bougies clôturées, et `interval` en minutes.
  - `get_market_data` : peg, comparaison avec les autres stablecoins CHF, BTC/ETH.
  - `get_dex_pools`, `get_liquidity` (impact d'un ordre d'une taille donnée), `stress_collateral?shockPercent=`
  - `get_risk` (Pharos et Xerberus), `get_fcs_votes`, `preview_fcs`, `get_bridge_message` (CCIP)
  - `get_protocol_report?report=` : `revenue`, `collateral_stats`, `bridge_lanes`, `equity_exposure`, `fcs_fees`, `position_lifecycle`, etc.
  - `get_protocol_activity?view=events&kind=` : `loans_v2`, `savings`, `fcs_deposit`, `equity`, `amplifier`…
  - `get_token_ledger?view=` : `holders`, `timeline`, `graph`, `wallet`, `portfolio`…
  - `query_ponder` : proxy GraphQL
- Les montants sont déjà décodés et les taux exprimés en %. Les valeurs monétaires sont des paires `{chf, usd}` accompagnées d'un bloc `fx`.
- `get_dune_stats` : Dune renvoie 402 actuellement, ces données sont indisponibles.

## 7. Adresses clés (Ethereum mainnet)

| Contrat | Adresse |
|---|---|
| ZCHF | `0xB58E61C3098d85632Df34EecfB899A1Ed80921cB` |
| Equity (FPS) | `0x1bA26788dfDe592fec8bcB0Eaff472a42BE341B2` |
| FCS | `0xDb861830D9Ae2d1fCF99fA0cfd3973de382B0B5b` |
| MintingHub V1 / V2 | `0x7546762fdb1a6d9146b33960545C3f6394265219` / `0xDe12B620A8a714476A97EfD14E6F7180Ca653557` |
| Savings (referral) / SavingsV2 legacy | `0x27d9AD987BdE08a0d083ef7e0e4043C857A17B38` / `0x3BF301B0e2003E75A3e86AB82bD1EFF6A9dFB2aE` |
| Stablecoin bridge CHFAU | `0x3e445ff4ddDf0ff8aE7458c9746eD80bD664F6C1` |
| TransferReference | `0xf98c221661F51578f5E5236B189a493E2a8a1916` |
| Pool Uniswap v3 ZCHF/USDT | `0x8E4318E2cb1ae291254B187001a59a1f8ac78cEF` |
| ZCHF sur les L2 (OP, Gnosis, Polygon, Sonic, Base, Arbitrum, Avalanche) | `0xD4dD9e2F021BB459D5A5f6c24C12fE09c5D45553` |

Liste complète par chaîne (modules savings des L2, CCIP, gouvernance) : `exports/address.config.ts` du repo `Frankencoin`, aussi publié sur npm sous le nom `@frankencoin/zchf`.

## 8. Pièges d'unités et de données (à vérifier pour chaque champ)

1. **Pas de règle globale d'échelle.** Selon l'endpoint, une valeur est brute (chaîne en 1e18) ou déjà mise à l'échelle (nombre JSON). Il ne faut jamais diviser deux fois.
2. Collatéral : utiliser `collateralDecimals` (0, 6, 8 ou 18). Le `price` d'une position s'exprime en `10^(36 − décimales)`.
3. Timestamps : en général des secondes, sauf `/prices/*` (millisecondes) et `/status` (ISO). Certains arrivent sous forme de chaîne.
4. Les taux sont en **ppm** : 35000 = 3,5 %. `targetChain` est un sélecteur CCIP (chaîne, BigInt), pas un chainId.
5. Plusieurs routes plafonnent à **1 000 lignes** sans pagination (profitLossLog, activity, mintingupdates). Pour un historique complet, passer par Ponder.
6. Prix indisponibles : `source: null`, `timestamp: 0` ou `9999999999999` (valeur bidon pour CHFAU). Les traiter comme absents, pas comme zéro.
7. `cooldown` peut contenir une valeur sentinelle énorme (≈1e77) pour une position refusée.
8. Les analytics Ponder (`dailyLog`, `transactionLog`) ne couvrent que mainnet. Les champs `totalSupply`, `totalMintedV1/V2` et les taux y sont désormais `null`.
9. Les soldes savings indexés n'incluent pas l'accrual en cours. Il faut le calculer ou lire `accruedInterest` on-chain.
10. Une erreur peut arriver avec un HTTP 200 (`{"error": …}`). Vérifier le contenu de la réponse, pas seulement le statut.

## 9. Anomalies constatées le 9/12/2026

- **Sonic** : la proposition CCIP `RemoveChain` pour Sonic a été exécutée et le couloir mainnet→Sonic est inactif. Le couloir mainnet→**Avalanche** est aussi inactif. Supply restante : Sonic ≈ 4 ZCHF, Avalanche ≈ 17 ZCHF. La doc liste encore 8 chaînes.
- `/analytics/transactionLog/json` renvoie une erreur 500 sans paramètres et fonctionne avec `limit` et `firstItem`.
- La doc API décrit la 0.4.2 alors que la 0.4.6 est en ligne : les routes ★ ne sont pas documentées, `/fcs/info` a gagné un bloc `metadata` (bloc et statut de lecture).
- Le prix ZCHF en USD est d'environ 1,168. C'est le taux CHF/USD, pas une dérive du peg. Le peg se mesure en CHF : Kraken ZCHF/CHF à ±25 bps sur 7 jours.

## 10. Valeurs de référence (9/12/2026, ~17h45 UTC)

| Indicateur | Valeur |
|---|---|
| Supply ZCHF | 31,17 M (mainnet 26,08 M · Optimism 2,28 M · Base 1,73 M · Gnosis 1,07 M) |
| TVL collatéral | 45,2 M CHF (52,8 M USD), 18 collatéraux |
| Ratio collatéral / supply | ≈ 1,7 (série `/prices/history/ratio`) |
| Positions | 290 indexées, 73 ouvertes · total minté V2 mainnet 29,5 M |
| Réserve | 11,26 M = equity 3,88 M + réserve minter 7,37 M |
| FPS | prix 1 351,79 ZCHF · supply 8 615,6 · cap 11,65 M · P/E 21,9 · P/B 3 |
| FCS | supply 5 782,8 (≈ 67 % des FPS wrappés) · totalAssets 2,61 M · non binding · décote 1 |
| Savings | 10,62 M (34 % de la supply) · taux 3,5 % (module referral et L2), 1 % (legacy) |
| Résultat cumulé | profits 1,96 M · pertes 0,35 M (essentiellement le coût des intérêts savings) |
| Challenges | 34 au total, 0 actif |
| Holders ZCHF mainnet | 1 740 · top 1 = 43 % (contrat Equity) · top 10 = 90 % |
| Bridge CHFAU | 994 k mintés sur une limite de 10 M |
| Rating | Pharos A (84/100) |
