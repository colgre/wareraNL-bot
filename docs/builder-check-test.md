# Builder "History" mode (test), formerly "Check"

Status: **experiment**, added 2026-12-13. It sits next to Builder / Tournament / Current damage as a mode marked TEST.

## What it does

For one player and the last 7, 14 or 27 finished UTC days it puts the Builder's fight numbers
(for the player's *current* skills and gear) next to what the player really did:

| Source | Gives |
|---|---|
| `rankingSnapshot.getHistory` (`userDamages`, `userBounty`, `userCasesOpened`) | damage, bounty and cases per day. A running total, so a day is the difference with the day before. Only exists since 2026-11-16. This endpoint answers 403 to a request that carries an API key, so it is read with a key-less client. |
| `transaction.getPaginatedTransactions` (`trading`, `itemMarket`, `craftItem`, `dismantleItem`, `battleLoot`, `openCase`) | ammo, food, pills, cases bought and sold; gear bought, crafted, dismantled; battle loot; cases opened and what they gave. |
| our own `citizen_daily_damage` | a second record of the same damage, to see if the two agree |
| `user.getUserById`, `inventory.fetchCurrentEquipment` | the gear and skills of right now, saved once per day in `database/builder_check.db` (table `gear_snapshots`) |

Code: `app/services/builder_check.py`, endpoint `GET /api/builder/check`, page script in `templates/builder.html` (`runCheck`, `checkPredict`, `checkRows`).

## What we do not know

These limits are shown on the page as well (the list comes from `builder_check.UNKNOWN`).

1. What the player wore on an earlier day. The game only returns the gear and skills of right now. A check is compared with the current gear, which is only right if the gear did not change in the period. Every check saves today's gear, so later checks can show what was worn on those days.
2. How many shots were fired. There is no list of a player's hits. The number of shots is only guessed from the ammo that was bought (one ammo per shot), which fails for ammo that came from your own companies, a unit or a gift, and for ammo that was bought earlier and used later.
3. What was eaten, taken or worn out. Only purchases are visible, not use. Food, ammo and pills that were bought but not used, or made by your own companies or received, are not seen. Over a few days this can be far off; over a few weeks it evens out.
4. How much a piece of gear really wore. The game logs when gear is dismantled (with the durability left), not the wear along the way. The gear cost in this check is what was bought and made, not what wore out.
5. The steel used to craft gear. The list of crafts only shows the scraps that were spent, so the crafting cost here is too low by the steel.
6. The battle bonus and the military rank of each battle. The Builder uses one bonus (the setting on the page) for every shot. A real day has many battles with different bonuses, so damage per shot will differ.
7. Whether the player used a pill, and which food. This is guessed from what they bought; pills or food that came from elsewhere are not seen.
8. Where a day starts and ends. All days here are UTC days, as the game's history reports them. The game's own ranking changed day by a few hours in the past, so a day's damage can shift to the day next to it.
9. The prices of the day. Loot and cases are valued at today's market prices, not at what they were worth then. What was bought is counted at the real price that was paid.
10. Anything on the economy side: companies, employees, wages, missions and league prizes are not checked at all. Only the fighting part of the Builder is compared.
11. Days before 2026-11-16 (damage, bounty, cases) and transactions beyond what was read in one go (the page says when a list was cut off).
12. Whether the Builder is right. A difference in this test can come from the Builder, from the points above, or from how the player actually plays (not using the full day, selling ammo, hoarding). Treat it as a hint to look at, not as proof either way.

## Not built yet

* Comparing the Builder with a *saved* day's gear and skills (the records are being collected; nothing reads them for a comparison yet).
* Hits per battle and per day (`battleLootSummary.getByBattleAndUser` exists, but there is no list of the battles a player fought, so it would take a sweep of every battle).
* The economy side (companies, wages, missions, league prizes).
