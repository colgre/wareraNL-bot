# WarEra API changes — scan of 2026-12-06 (mastery replaces prestige)

Found with `python scan_warera_endpoints.py --verify --dump` (553 frontend chunks, 217 query candidates not
in `openapi.json`), run at about 16:20 UTC, 15 minutes after the mastery switch (`masteryMigratedAt`
2026-12-06T16:04Z on every account).

## Mastery in the API (read from live accounts and from the game's own frontend)

| Where | Before | Now |
|---|---|---|
| `user.getUserById` → `skills.<name>.prestige` | levels from prestige points | **gone**, `skills.<name>.mastery` has the same meaning |
| `user.getUserById` → `leveling.prestige` (unspent prestige points) | present | **gone**; unspent mastery points are not reported, work them out (below) |
| `leveling.prestigeLevel` | times pressed | still there (a badge now, and the old point count) |
| `leveling.masteryMigratedAt`, `leveling.masteryCompensationXp` | | new: when the account was migrated, and the climb-back XP it got (0 for players who never pressed) |
| `leveling.level` | max 50 | max **70**; `totalSkillPoints` stops at 200 (level 50) |
| `gameConfig.getGameConfig` → `user.prestige` | `skillBonusLevels: 1` | **gone** (no mastery section; the rules are only in the frontend) |

Rules (the frontend's own code, confirmed against 500 live accounts: none spends more than it has):

- **Points earned** = `max(max(0, min(level, 70) - 50), prestigeLevel)`: one per level past 50, or the old
  prestige count if that is more.
- **Points spent** = sum over skills of `2^n - 1`, with `n = skills.<name>.mastery`. The n-th mastery level on
  one skill costs `2^(n-1)` points: 1, 2, 4, 8 ... (the old builder assumed 1, 2, 3, 4).
- A skill's value at a mastery level continues the 0-10 table linearly (same as prestige did).
- XP to reach level 51 is 10,000, each next level 20% more; cumulative XP for level 60 is 346,200 and for
  level 70 is 1,953,600 (frontend table).

## New endpoints allowed with a normal key (5 added to `openapi.json`)

| Endpoint | Input | Returns |
|---|---|---|
| `map.getRegionState` | none | The live map state: `version`, `shapesVersion`, `countryShapesVersion`, `regions[]` (742: `regionId`, `props` with `countryId`, `development`, `revenue`, `population`, `residents`, `employees`, `resourceType`, `isLinkedToCapital`, `label` with name/capital/`countryCode`/`isResistance`) and `attackLines[]` (`from`/`to` coordinates of running battles) |
| `map.getCountryShapes` | none | Borders as TopoJSON plus `relations` per country (`enemy`, `warsWith`); cache by `version` |
| `employee.getCompanyRosters` | `companyIds[]` | Per company: `employees[]` (full records: traits, potential, wage, wageExpectation, retireInDays, trainingHistory...) and `hourly` (production, wageCost, managerCost, cap, engineMultiplier) |
| `seasonalEvent.getOpen` | none | `{ event: "christmas2026" }` |
| `skinStudio.getHitSounds` | none | Skin key → hit sound |

Also allowed but not added: `auth.appleUrl` (needs a `captchaToken`), `auth.discordUrl`, `auth.googleUrl`,
`klipy.search`, `klipy.trending`, `userFavoriteGif.list` (seen in earlier scans).

## New in the frontend but not usable with an API key

204 queries answer "API tokens cannot access this endpoint" (they are about the logged-in player or are admin
tools). The ones behind this update's features: `employee.getCandidates`, `employee.getPaidRecruits`,
`employee.previewTraining`, `employee.simulateWorkforce` (recruiting and training cards),
`league.getMyLeague`, `tool.getMine`, `dailyInventoryAccount.getDailyInventoryAccounts` (the Daily account view),
`mission.getMyMissions` / `getMissionsResumee` / `getUserMissions`, `userSkillPreset.getAll`,
`partyApplication.*`, `partyMotion.*`.

340 mutations were found (not listed, awareness only). New ones tied to this update include
`employee.recruit` / `rerollAll` / `hire` / `pickTraining` / `drawTraining`, `inventory.craftTool`,
`user.saveNewSkillLevels`, `party.rename` / `removeAvatar`.

## Still to check

The unit league changes from 2026-12-07 (places 250 down to 182 for every member, divisions x1 to x69): the
builder's weekly league tables (`LEAGUE_MU_BASE`, `leagueDivMult`) were written against the old values and
`muLeague.getMuLeague` placePots should be compared tomorrow.

## Country income and the Account tab (checked later on 2026-12-06)

- `country.getCountryById` and every region in `region.getRegionsObject` carry an `income` object, **per hour**:
  `development`, `strategicResourcesBonus`, `employeeIncomeTax`, `managerIncomeTax`, `govType`, `total`.
  A country's `income` equals the sum of its regions' (Nigeria: 54.2557 against 54.2554), and `total` x 24 is the
  "Daily income" in the in-game country header. No formula is needed.
- The in-game Account tab (income and spendings per category, weekly and daily) comes from
  `inventoryAccount.getInventoryAccounts` and `dailyInventoryAccount.getDailyInventoryAccounts`, both with `{ownerId}`.
  They are not in `openapi.json` and answer **403** for our API keys (found in the frontend, c282/c363/c420).
- `transaction.getPaginatedTransactions` with `countryId` returns only `trading`, `donation` and
  `countryMoneyTransfer`, and covers the citizens' trades too, not just the treasury's. About 18 days is 1200+ items.
- `government.getByCountryId` has no wage information.
- Our own tables match the game's weekly Account figures for transfers exactly (Nigeria: 64.35K received, 1.5K sent)
  and roughly for contracts spent (27.3K against 30.5K); bounty paid is about 75% (56.2K against 74.9K).

### Donations and treasury market trading (checked against the Netherlands' in-game weekly Account, 2026-12-06)

- `transaction.getPaginatedTransactions` with `{countryId, transactionType: "donation"}`: every record has `buyerId`
  (the donor) and `sellerCountryId` (the receiving country). The Netherlands: 1,171 records / 87.5K in 7 days against
  85.1K "Donation" income in the game. About 1,200 a week for the Netherlands, so ~12 calls of 100 (the website
  reads at most 7 days and keeps them in memory). Without `countryId` the feed has ~11K donations a day worldwide,
  a third of them without `sellerCountryId`: too busy to track.
- `trading` records for a country are its citizens' trades (`buyerId` and `sellerId` are users), so the treasury's own
  "Trading Market" spending (43K for the Netherlands in a week) is not visible. `stateArmyExpense.getLedger` is not
  it either (HQ oil of 1,680 a day, a few hundred coins).
- Weekly check, Netherlands (game / our estimate over 7 days): employee tax 48.1K / 48.8K, regions development
  39.6K / 43.6K (development + strategic bonus), transfers received 2.0K / 2.0K, transfers sent 77.5K / 79.1K,
  contracts 12.6K / 10.7K, bounty paid 10.1K / 7.5K. The game's daily-income header (13.2K) is the hourly `income.total` x 24.
