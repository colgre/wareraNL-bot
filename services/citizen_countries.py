"""Which in-game countries count as "Dutch" for the Nederlander role.

The Netherlands owns Nigeria, so Nigerian players can verify as citizens too.
Extra countries can be added in the config with ``extra_citizen_country_ids``;
without that key Nigeria is the only one.
"""

from __future__ import annotations

NIGERIA_COUNTRY_ID = "683ddd2c24b5a2e114af15fa"
_DEFAULT_EXTRA = (NIGERIA_COUNTRY_ID,)


def citizen_country_ids(config: dict | None) -> list[str]:
    """Country ids whose players may be Nederlander: the Netherlands first."""
    config = config or {}
    ids: list[str] = []
    for raw in (config.get("nl_country_id"), *config.get("extra_citizen_country_ids", _DEFAULT_EXTRA)):
        country_id = str(raw or "").strip()
        if country_id and country_id not in ids:
            ids.append(country_id)
    return ids
