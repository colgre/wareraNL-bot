# WarEra API changes — scan of 2026-11-17 (game v0.28.3)

Found with `python scan_warera_endpoints.py --verify` (290 frontend chunks), plus a
direct probe of the procedures named in the game's own survey that the bundle
scan could not see. Every endpoint below was called live with our key.

## New endpoints (added to `openapi.json`, 17)

| Endpoint | Input | Returns |
|---|---|---|
| `league.getUserLeague` | `userId` | Player's weekly league group (profile League tab) |
| `muLeague.getMuLeague` | `muId` | Weekly unit league group: rank, points, division, move, prize pot |
| `muLeague.getDivisionCounts` | – | Units per division (16 numbers) |
| `muSponsorship.getSponsorable` | `countryId` | Units a country can sponsor as State Army |
| `muSponsorship.getByCountry` | `countryId` | `active` / `offered` / `past` sponsorships + unit lookup |
| `muSponsorship.getActiveByCountryPaginated` | `countryId`, `limit`, `cursor` | Active State Armies |
| `muSponsorship.getForMu` | `muId` | A unit's sponsorship, `null` if none |
| `stateArmyExpense.getOverview` | `countryId` | Expense totals by kind / unit / day |
| `stateArmyExpense.getLedger` | `countryId`, `limit`, `cursor` | Individual expense entries |
| `ranking.getRankingPage` | `rankingType`, `limit`, `cursor` | One page of a ranking |
| `ranking.getRankingAround` | `rankingType`, `entityId` | Rows around an entity |
| `rankingSnapshot.getEntityRecentRanks` | `entityId` | Daily ranks per ranking type, last days |
| `rankingSnapshot.getHistory` | `entityId`, `rankingType`, `range` (7d/30d/90d/1y) | Rank history for the charts |
| `rankingSnapshot.getPreviousRanks` | `rankingType`, `entityIds[]` | Rank in the previous daily snapshot |
| `battleRanking.getPrivateMercenaryDamage` | `battleId` | Private Mercenary damage per side |
| `mercenaryContractAuction.getBidEligibility` | `muId`, `auctionIds[]` | Per-auction bid eligibility (shape unseen: no active auction) |
| `skinStudio.getImageVersions` | – | Skin image key → version timestamp |

## Not added

- **Blocked for API tokens** ("API tokens cannot access this endpoint"):
  `mu.getTypeChangePreview`, `muSponsorship.getAcceptPreview`, `userMapLoot.getMine`,
  `adminLog.getTypes`, `userFlag.adminGetTypes` and 156 other frontend queries.
- **Premium only:** `userFavoriteGif.list`, `klipy.trending` (and `klipy.search` answers 401).
  `userFavoriteGif.list` would also expose the premium account's private favourites
  through the public explorer, so it is deliberately not added.
- **Login flow** (need a captcha token): `auth.discordUrl`, `auth.googleUrl`, `auth.googleIdToken`.
- **Mutations** (329 found, not testable, not added): `mu.setType`,
  `muSponsorship.accept` / `decline` / `abandon`, ...

## Gone / no longer used

- `user.moveToRegion`, `user.moveToHomeRegion` answer 404; `userMapLoot.moveAndCollect` is gone too
  (none of them were in the spec).
- `ranking.getRanking`, `upgrade.getMapUpgrades` and `upgradeConstruction.getMapConstructions`
  are no longer called by the client but **still answer**, so they stay (description updated).
- Nothing else that is in the spec started answering 404.

## Data changes

- `rankingType` (live enum, 36 values): added `userMercenaryEarnings`, `userMilestoneTiers`,
  `userMissionsClaimed`, `muMercenaryEarnings`; removed `countryProductionBonus`.
  `ranking.getRanking` in the spec now uses the live list.
- `ranking.getRankingPage` ignores `page`, `offset` and `yearWeek`; only `limit` and `cursor` work.
- `muLeague.getMuLeague` and `league.getUserLeague` only return the current week; a `yearWeek` input is ignored.

## Second check: 88 endpoints from the game's "requires login" list

Probed live with both the normal and the premium key pool. None are usable with an API key, so none were added.

- 80 answer 403 "API tokens cannot access this endpoint" (all the `get My...`, `getMine`, inventory, mission, notification, announcement, skin/skinPack, referral, badgeCollection, `law.getPaginatedLaws`, `whatsUp.*`, `battle.get*ActiveBattles`, ...).
- 15 answered 401 "Unauthorized" with the normal pool; they too answer the 403 above with the premium key.
- 5 are mutations (GET gives 405): `centrifugo.getSubscriptionToken`, `dot.read`, `mission.claimMissionReward`, `whatsUp.updateUserCheck`; `whatsUp.getWhatsUpDeltaDates` does not exist (404).
