"""Update coordinator for DOMO."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta
import logging
import math
import time
from typing import Any

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.models import (
    StatisticData,
    StatisticMeanType,
    StatisticMetaData,
)
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
    statistics_during_period,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util, slugify
from homeassistant.util.unit_conversion import VolumeConverter

from .api import (
    DomoAuthError,
    DomoClient,
    DomoError,
    daily_readings,
    home_label,
    iter_accounts,
    latest_day,
    running_totals,
)
from .const import (
    CONF_SCAN_INTERVAL,
    DAILY_STATISTICS_SERVICES,
    DAILY_USAGE_SERVICES,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    METERS,
    PULL_COOLDOWN,
    RETRY_AFTER,
    service_name,
)

_LOGGER = logging.getLogger(__name__)


@dataclass
class DomoAccount:
    """One utility account of one home."""

    service: str
    home_id: str
    home_label: str
    account: dict[str, Any]
    analytics: dict[str, Any] | None
    last_day: dict[str, Any] | None = field(default=None)


type DomoData = dict[str, DomoAccount]  # keyed by account id


class DomoCoordinator(DataUpdateCoordinator[DomoData]):
    """Polls HomeList, plus daily usage for metered services."""

    config_entry: ConfigEntry

    def __init__(
        self, hass: HomeAssistant, entry: ConfigEntry, client: DomoClient, language: str
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=timedelta(
                hours=entry.options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)
            ),
        )
        self.client = client
        self.language = language
        self._last_pull: float | None = None
        self.pulling = False
        self.hub_device_id: str | None = None

    async def _async_update_data(self) -> DomoData:
        try:
            # HomeList only returns DOMO's cached copy, so have it re-sync first.
            await self._resync_accounts()
            homes = await self.client.homes()
            data: DomoData = {}
            for home, service, account in iter_accounts(homes):
                data[account["id"]] = DomoAccount(
                    service=service,
                    home_id=home["id"],
                    home_label=home_label(home, self.language),
                    account=account,
                    analytics=home[service].get("analytics"),
                )
            today = dt_util.now().date()
            previous = self.data or {}
            for acc in data.values():
                if acc.service not in DAILY_USAGE_SERVICES:
                    continue
                try:
                    usage = await self._recent_usage(acc, today)
                    acc.last_day = latest_day(usage)
                    if acc.service in DAILY_STATISTICS_SERVICES:
                        await self._import_daily_statistics(acc, usage)
                except DomoAuthError:
                    raise
                except DomoError as err:
                    # Don't drop every balance over one account's daily usage:
                    # keep its last known day until the next poll.
                    _LOGGER.warning(
                        "DOMO daily usage of %s %s failed: %s",
                        acc.service,
                        acc.account["id"],
                        err,
                    )
                    if old := previous.get(acc.account["id"]):
                        acc.last_day = old.last_day
            return data
        except DomoAuthError as err:
            raise ConfigEntryAuthFailed(f"DOMO session expired: {err}") from err
        except DomoError as err:
            raise UpdateFailed(
                f"Error communicating with DOMO: {err}", retry_after=RETRY_AFTER
            ) from err

    def pull_cooldown_left(self) -> int:
        """Seconds until the next manual refresh is allowed."""
        if self._last_pull is None:
            return 0
        return max(0, math.ceil(self._last_pull + PULL_COOLDOWN - time.monotonic()))

    async def async_pull(self) -> None:
        """Re-sync and fetch now, without waiting for the next poll."""
        self.pulling = True
        try:
            await self.async_refresh()
            if self.last_update_success:
                self._last_pull = time.monotonic()
        finally:
            self.pulling = False

    async def _resync_accounts(self) -> None:
        """Make DOMO re-sync every known account with its provider (the app's
        pull-to-refresh); DOMO doesn't do it by itself. The first fetch after
        setup has no accounts yet and reads the cache."""
        for acc in list((self.data or {}).values()):
            try:
                await self.client.refresh_account(acc.service, acc.account["id"])
            except DomoAuthError:
                raise
            except DomoError as err:
                # Some services can't be re-synced; the fetch still covers them.
                _LOGGER.debug(
                    "DOMO refresh of %s %s failed: %s", acc.service, acc.account["id"], err
                )

    async def _recent_usage(self, acc: DomoAccount, today: date) -> list[dict[str, Any]]:
        """Daily usage of the previous and the current month.

        Early in the month the current one can still be empty, and DOMO can publish
        or correct a day late.
        """
        last_month = today.replace(day=1) - timedelta(days=1)
        usage: list[dict[str, Any]] = []
        for month in (last_month, today):
            usage += await self.client.daily_usage(
                acc.service, acc.account["id"], month.year, month.month
            )
        return usage

    async def _import_daily_statistics(
        self, acc: DomoAccount, usage: list[dict[str, Any]]
    ) -> None:
        """Store each day's consumption on the day it belongs to.

        The meter reading sensor can't do that: DOMO publishes readings late, and
        sometimes several days at once, which then all count on the day they arrive.
        """
        unit, _ = METERS[acc.service]
        readings = daily_readings(usage)
        if not readings:
            return
        number = acc.account.get("account_number") or acc.account["id"]
        statistic_id = f"{DOMAIN}:{slugify(f'{acc.service}_{number}_daily')}"
        stored = await get_instance(self.hass).async_add_executor_job(
            statistics_during_period,
            self.hass,
            dt_util.utc_from_timestamp(0),
            dt_util.start_of_local_day(readings[0].day),
            {statistic_id},
            "hour",
            None,
            {"state", "sum"},
        )
        rows = stored.get(statistic_id)
        previous = (rows[-1]["state"], rows[-1]["sum"]) if rows else None
        async_add_external_statistics(
            self.hass,
            StatisticMetaData(
                mean_type=StatisticMeanType.NONE,
                has_sum=True,
                name=f"{service_name(acc.service, self.language)} {number}",
                source=DOMAIN,
                statistic_id=statistic_id,
                unit_class=VolumeConverter.UNIT_CLASS,
                unit_of_measurement=unit,
            ),
            [
                StatisticData(
                    start=dt_util.start_of_local_day(item.day), state=item.reading, sum=total
                )
                for item, total in zip(readings, running_totals(readings, previous), strict=True)
            ],
        )
