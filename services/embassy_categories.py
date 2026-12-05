"""Which Discord categories hold the embassy channels, and which one a country goes in.

Discord allows 50 channels per category and the game has ~180 countries, so the
original three categories (A-I, J-R, S-Z) could overflow.  ``/ambassadesverdelen``
spreads the channels over five and stores the category ids in ``poll_state``;
until it has been run, the configured categories are used as before.
"""

from __future__ import annotations

import json
import re

CATEGORY_LIMIT = 50  # Discord's maximum number of channels in one category

# Last initial letter of each bucket, keyed by number of categories.  With five,
# no bucket exceeds 44 even if every country in the game has an embassy.
_BUCKET_ENDS: dict[int, tuple[str, ...]] = {
    3: ("i", "r", "z"),
    5: ("c", "h", "m", "r", "z"),
}
TARGET_CATEGORY_COUNT = 5

_STATE_KEY = "embassy_categories:{guild_id}"


def bucket_index(country: str, n_categories: int) -> int:
    """Index of the category for *country* (a country or channel name)."""
    ends = _BUCKET_ENDS.get(n_categories, _BUCKET_ENDS[TARGET_CATEGORY_COUNT])
    match = re.search(r"[a-z]", country.lower())
    first = match.group(0) if match else "z"
    index = next(i for i, end in enumerate(ends) if first <= end)
    return max(0, min(index, n_categories - 1))


def bucket_label(index: int, n_categories: int) -> str:
    """Letter range of a bucket, e.g. ``"D-H"``."""
    ends = _BUCKET_ENDS[n_categories]
    start = "a" if index == 0 else chr(ord(ends[index - 1]) + 1)
    return f"{start}-{ends[index]}".upper()


def pick_category(categories: list, country: str):
    """The category a new embassy channel for *country* should go in.

    That is the country's letter bucket, or — if that one is full — whichever
    category has the most room.  ``None`` when there is none with room.
    """
    if not categories:
        return None
    preferred = categories[bucket_index(country, len(categories))]
    if len(preferred.channels) < CATEGORY_LIMIT:
        return preferred
    roomiest = min(categories, key=lambda c: len(c.channels))
    return roomiest if len(roomiest.channels) < CATEGORY_LIMIT else None


def configured_category_ids(config: dict | None) -> list[int]:
    """Embassy category ids from the config file, in order."""
    channels_cfg = (config or {}).get("channels", {})

    raw_ids: list = []
    explicit_list = channels_cfg.get("embassy_categories")
    if isinstance(explicit_list, list) and explicit_list:
        raw_ids.extend(explicit_list)
    else:
        # Backward-compatible single key, plus embassy_category_2, _3, etc.
        if channels_cfg.get("embassy_category"):
            raw_ids.append(channels_cfg["embassy_category"])
        numbered: list[tuple[int, object]] = []
        for key, value in channels_cfg.items():
            suffix = key.removeprefix("embassy_category_")
            if suffix != key and suffix.isdigit():
                numbered.append((int(suffix), value))
        raw_ids.extend(value for _order, value in sorted(numbered, key=lambda i: i[0]))

    return _clean_ids(raw_ids)


def _clean_ids(raw_ids: list) -> list[int]:
    ids: list[int] = []
    for raw in raw_ids:
        try:
            category_id = int(raw)
        except (TypeError, ValueError):
            continue
        if category_id > 0 and category_id not in ids:
            ids.append(category_id)
    return ids


async def category_ids(db, config: dict | None, guild_id: int) -> list[int]:
    """Embassy category ids for a guild: the stored layout, else the config."""
    if db is not None:
        stored = await db.get_poll_state(_STATE_KEY.format(guild_id=guild_id))
        if stored:
            return _clean_ids(json.loads(stored))
    return configured_category_ids(config)


async def store_category_ids(db, guild_id: int, ids: list[int]) -> None:
    await db.set_poll_state(_STATE_KEY.format(guild_id=guild_id), json.dumps(ids))
