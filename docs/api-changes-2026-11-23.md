# WarEra API changes — scan of 2026-11-23 (karma / giveaways / welcome gifts update)

Found with `python scan_warera_endpoints.py --verify --dump` (283 frontend chunks), diffed
against the 2026-11-17 scan, then every new query was called live with the normal and the
premium key pool.

## New endpoints (added to `openapi.json`, 2)

| Endpoint | Input | Returns |
|---|---|---|
| `subGiftDrop.getView` | `dropId` | A giveaway: prize (`supporterPlan` / `gems`), winners `count`, `gems`, `endsAt`, `entrantsCount`, `recentEntrantIds`, `isDrawn`, `winnerUserIds` |
| `subGiftDrop.getEntrants` | `dropId`, `limit` (max 100), `cursor` | Players who joined, newest first |

Giveaways are called `subGiftDrop` in the API. An article's giveaway id is in its content as
`data-giveaway-id` (`article.getArticleById`).

## New in the frontend but not usable with an API key

- **403 "API tokens cannot access this endpoint"** (normal and premium pool):
  `karma.getUserKarma`, `sanction.getUserSanctions` (profile Logs tab), `mu.getTakeoverStatus`,
  `welcomeGift.getById`, `welcomeGift.getNewcomers`, `welcomeGift.getSendInfo`,
  `poll.getRunningInConversation`, `subGiftDrop.hasJoined`, `article.getMyPublishCost`.
- **401 → 403 with premium**: `subGiftDrop.getRunningInConversation`, `giveaway.getLastGiveaway`.
- **401 with both pools (moderator only)**: `karma.getQueue`, `karma.previewUndoHandled`, `sanction.previewUndo`.
- **Mutations** (19 new, not added): `karma.applySanction` / `applyRecommendation` / `dismiss` / `done` /
  `undoHandled` / `unfair`, `sanction.issue` / `undo`, `user.acknowledgeSanctions`, `mu.takeOver`, `mu.reclaim`,
  `welcomeGift.send` / `claim`, `subGiftDrop.drop` / `join` / `createArticleDraft`, `poll.createChatPoll`,
  `inventory.donateFromMu`, `auth.appleCode`.

## Gone

- `sanction.getPaginated` answers 404 "No procedure found" (replaced by karma); marked deprecated in the spec.
- No longer called by the client (none were in the spec): `ranking.getMyEstimatedCases`,
  `userReports.getAllReportsPaginated` / `getAllReportsStats` / `getMyReportsPaginated` /
  `getOtherActiveReportsCount` / `getUnreadReportsCountForAdmin`.
- Every other endpoint in the spec still answers (the work/workOffer/worker ones were already marked removed).

## Second check: calls recorded in a logged-in browser

96 procedures recorded while clicking through the game (PerformanceObserver on `/trpc/`).
45 are already in the spec. Of the other 51, every one was already found by the bundle scan
except `dot.getAll` and `tutorialProgress.getMyProgress`. All 51 were probed live with both key pools:

- 49 blocked (403 "API tokens cannot access this endpoint", or 401 for the `getMy...` / `userBlocks.get` kind).
- `userFavoriteGif.list` now answers 200 with the normal pool too (was premium only). Still not added: it
  returns the key owner's private GIF favourites.
- `whatsUp.updateUserCheck` is a mutation, not probed.

Nothing new to add.

A second browser round (unit, alliance, market, region and giveaway pages) recorded 30 more: 11 already
in the spec, 2 mutations (`subGiftDrop.join`, `poll.vote`), and 17 queries that are all blocked
(`mu.getTakeoverStatus`, `muOffer.*`, `muOfferApplication.getManyPaginated`, `muHelp.getManyPaginated`,
`badgeCollection.getByMuId`, `allianceLaw.getPaginated`, `war.getActiveWarBetweenCountries`, ...).

## Scanner widened (`scan_warera_endpoints.py`)

The browser rounds showed names the scanner missed. It now also:

- downloads the 48 on-demand chunks listed in the webpack runtime (`dot.getAll`,
  `upgrade.getMapUpgrades`, `upgradeConstruction.getMapConstructions`, ... live only there);
- catches procedures used outside a hook: query-utils calls (`.fetch(`, `.invalidate(`, ...),
  `useQueries` callbacks (`rankingSnapshot.getPreviousRanks`) and query-key helpers
  (`message.getMessagesAround`, `mu.getTypeChangePreview`, ...);
- reports 405 answers as mutations, and lists spec entries the frontend no longer calls.

After the change every name from both browser rounds is found. The extra finds
(`mission.getById`, `tutorialProgress.getMyChapterActionDone`) are blocked for API keys.

## Data changes

- `article.getArticleById` has a new `publishPaperCost` field (paper paid to publish).
- `article.getArticlesPaginated` accepts `type: "saved"` (v0.27 Saved tab); added to the spec's enum.
- `rankingSnapshot.getHistory`: `userGemsPurchased` answers 403 "Only the player can see this history"
  for other players. `userWealth` still answers for anyone, although the 11-17 notes call it private.
