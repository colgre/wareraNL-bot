"""WarEra bot database module.

The :class:`Database` class is the single entry point for all DB operations.
It is composed of domain-specific mixins:

===================  ========================================
Mixin                Tables
===================  ========================================
:mod:`.state`        ``poll_state``, ``jobs``
:mod:`.production`   ``country_snapshots``, ``specialization_top``, ``deposit_top``
:mod:`.citizens`     ``citizen_levels``, ``citizen_weekly_damages``
:mod:`.events`       ``seen_articles``, ``seen_events``, ``war_events``
:mod:`.luck`         ``citizen_luck``
:mod:`.resistance`   ``resistance_state``
:mod:`.region_status`   ``region_upgrade_status``, ``region_resistance``
:mod:`.country_proxy`   ``country_proxy_status``
:mod:`.intel_feed`      ``intel_feed_items``
:mod:`.mus_registry` ``known_mus``
:mod:`.battle_drops`    ``battle_drops``
:mod:`.battle_rankings` ``battle_hits``, ``processed_battles``
:mod:`.article_tips`    ``article_tips``
:mod:`.company_census`  ``company_census``, ``company_census_runs``, ``region_snapshots``
:mod:`.company_tax`     ``company_tax_revenue``, ``worker_company_map``
:mod:`.damage_projection` ``alliance_countries``, ``citizen_combat_state``
:mod:`.gems`            ``event_gems``
:mod:`.tx_cache`        ``player_tx_cache``
:mod:`.trades`          ``item_trades``
:mod:`.item_prices`     ``item_price_history``
:mod:`.extension_auth`  ``extension_sessions``
:mod:`.mercenary_contracts` ``mercenary_contracts``, ``mercenary_mu_agg``
===================  ========================================
Usage::

    db = Database("database/external.db")
    await db.setup()
    await db.set_poll_state("my_key", "value")
    await db.close()
"""

from .alliances_page import AlliancesPageMixin
from .article_tips import ArticleTipsMixin
from .base import DatabaseBase
from .eco_donations import EcoDonationsMixin
from .extension_auth import ExtensionAuthMixin
from .bounty_order_alerts import BountyOrderAlertsMixin
from .contract_order_alerts import ContractOrderAlertsMixin
from .battle_drops import BattleDropsMixin
from .battle_rankings import BattleRankingsMixin
from .citizens import CitizensMixin
from .company_census import CompanyCensusMixin
from .company_tax import CompanyTaxMixin
from .country_proxy import CountryProxyMixin
from .damage_projection import DamageProjectionMixin
from .daily_dmg import DailyDmgMixin
from .damage_history import DamageHistoryMixin
from .discord_allies import DiscordAlliesMixin
from .division_overrides import DivisionOverridesMixin
from .events import EventsMixin
from .freshness import FreshnessMixin
from .gems import GemsMixin
from .giveaways_db import GiveawaysMixin
from .identities import IdentityLinksMixin
from .item_prices import ItemPricesMixin
from .level5_notified import Level5NotifiedMixin
from .luck import LuckMixin
from .mercenary_contracts import MercenaryContractsMixin
from .mu_subscriptions import MuSubscriptionsMixin
from .mus_registry import MusRegistryMixin
from .pill_reminders import PillRemindersMixin
from .league_snapshots import LeagueSnapshotsMixin
from .loot_alerts import LootAlertsMixin
from .pill_tracking import PillTrackingMixin
from .production import ProductionMixin
from .intel_feed import IntelFeedMixin
from .region_status import RegionStatusMixin
from .resistance import ResistanceMixin
from .state import StateMixin
from .trades import TradesMixin
from .tx_cache import TxCacheMixin
from .war_guild import WarGuildMixin
from .war_status import WarStatusMixin
from .wealth import WealthMixin


class Database(
    AlliancesPageMixin,
    MuSubscriptionsMixin,
    MercenaryContractsMixin,
    EcoDonationsMixin,
    ExtensionAuthMixin,
    DailyDmgMixin,
    DamageHistoryMixin,
    GemsMixin,
    DiscordAlliesMixin,
    Level5NotifiedMixin,
    StateMixin,
    ProductionMixin,
    CitizensMixin,
    IdentityLinksMixin,
    EventsMixin,
    GiveawaysMixin,
    LuckMixin,
    ResistanceMixin,
    RegionStatusMixin,
    IntelFeedMixin,
    CountryProxyMixin,
    MusRegistryMixin,
    DivisionOverridesMixin,
    BattleDropsMixin,
    BountyOrderAlertsMixin,
    ContractOrderAlertsMixin,
    BattleRankingsMixin,
    ArticleTipsMixin,
    CompanyCensusMixin,
    CompanyTaxMixin,
    DamageProjectionMixin,
    PillRemindersMixin,
    LeagueSnapshotsMixin,
    LootAlertsMixin,
    PillTrackingMixin,
    TxCacheMixin,
    TradesMixin,
    ItemPricesMixin,
    WarGuildMixin,
    WarStatusMixin,
    WealthMixin,
    FreshnessMixin,
    DatabaseBase,
):
    """Async SQLite database for the WarEra Discord bot.

    Call :meth:`setup` once before using any other method, and :meth:`close`
    when done (or use as an async context manager).
    """


__all__ = ["Database"]
