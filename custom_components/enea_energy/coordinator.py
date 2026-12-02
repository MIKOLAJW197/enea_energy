"""Coordinator: daily period totals from Portal Odbiorcy (po bilansowaniu)."""

from __future__ import annotations

import logging
from datetime import date, timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .billing_period import current_period_start, period_end
from .const import (
    CONF_EXPORT_RECOVERY_PERCENT,
    CONF_MANUAL_START_DATE,
    CONF_METER_CODE,
    CONF_METER_ID,
    CONF_PASSWORD,
    CONF_START_DATE,
    CONF_USERNAME,
    DEFAULT_EXPORT_RECOVERY_PERCENT,
    DOMAIN,
    UPDATE_INTERVAL_HOURS,
)
from .enea_client import (
    EneaClient,
    EneaClientAuthError,
    EneaClientConfigError,
    EneaClientUnavailableError,
)
from .portal_parser import EneaPortalParseError, period_total_kwh

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)

PERIOD_SOURCE_MANUAL = "manual"
PERIOD_SOURCE_PORTAL = "portal"


def _parse_date(value: Any) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(str(value))
    except ValueError:
        return None


class EneaEnergyCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Fetch period import/export totals every few hours."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.entry = entry
        self._meter_id = int(entry.data[CONF_METER_ID])
        self._meter_code = str(entry.data.get(CONF_METER_CODE) or self._meter_id)
        self._start_date = _parse_date(entry.data.get(CONF_START_DATE))
        self._manual_start_date = _parse_date(entry.data.get(CONF_MANUAL_START_DATE))
        pct = int(entry.data.get(CONF_EXPORT_RECOVERY_PERCENT, DEFAULT_EXPORT_RECOVERY_PERCENT))
        self._export_recovery_ratio = max(0.0, min(1.0, pct / 100.0))
        self._client = EneaClient(
            entry.data[CONF_USERNAME],
            entry.data[CONF_PASSWORD],
            meter_id=self._meter_id,
        )

        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(hours=UPDATE_INTERVAL_HOURS),
        )

    async def async_shutdown_client(self) -> None:
        await self._client.close()

    async def _async_ensure_client(self) -> EneaClient:
        try:
            await self._client.async_validate()
        except EneaClientAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except EneaClientConfigError as err:
            raise UpdateFailed(str(err)) from err
        except EneaClientUnavailableError as err:
            raise UpdateFailed(str(err)) from err
        return self._client

    @property
    def device_info(self) -> DeviceInfo:
        return DeviceInfo(
            identifiers={(DOMAIN, self.entry.entry_id)},
            name=self.entry.title,
            manufacturer="Enea Operator",
            model=f"PPE {self._meter_code}",
        )

    async def _async_refresh_period_start_from_portal(self) -> date | None:
        try:
            client = await self._async_ensure_client()
            portal_start = await client.async_billing_period_start()
        except (ConfigEntryAuthFailed, UpdateFailed, EneaClientConfigError) as err:
            _LOGGER.debug("Enea: billing period from portal unavailable: %s", err)
            return self._start_date

        if portal_start != self._start_date:
            _LOGGER.info(
                "Enea: portal billing period start is now %s (was %s)",
                portal_start.isoformat(),
                self._start_date.isoformat() if self._start_date else None,
            )
            self._start_date = portal_start
            new_data = {**self.entry.data, CONF_START_DATE: portal_start.isoformat()}
            self.hass.config_entries.async_update_entry(self.entry, data=new_data)
        return portal_start

    def _resolve_period_start(self, portal_start: date | None) -> tuple[date, str]:
        if self._manual_start_date is not None:
            start = current_period_start(self._manual_start_date, dt_util.now().date())
            if portal_start is not None and portal_start != start:
                _LOGGER.debug(
                    "Enea: using manual period start %s (portal reports %s)",
                    start.isoformat(),
                    portal_start.isoformat(),
                )
            return start, PERIOD_SOURCE_MANUAL
        if portal_start is None:
            raise UpdateFailed("Billing period start unknown: portal returned none.")
        return portal_start, PERIOD_SOURCE_PORTAL

    async def _async_update_data(self) -> dict[str, Any]:
        portal_start = await self._async_refresh_period_start_from_portal()
        period_start, period_source = self._resolve_period_start(portal_start)
        period_last_day = period_end(period_start)

        _LOGGER.info(
            "Enea portal: period totals %s → %s (po bilansowaniu, start from %s)",
            period_start.isoformat(),
            period_last_day.isoformat(),
            period_source,
        )

        client = await self._async_ensure_client()
        try:
            consumed, returned = await client.async_fetch_energy_range(
                period_start, period_last_day, after_balancing=True
            )
            period_imp = period_total_kwh(consumed)
            period_exp = period_total_kwh(returned)
        except EneaClientAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except (EneaClientUnavailableError, EneaClientConfigError) as err:
            raise UpdateFailed(str(err)) from err
        except EneaPortalParseError as err:
            raise UpdateFailed(str(err)) from err

        balance = period_exp * self._export_recovery_ratio - period_imp
        _LOGGER.info(
            "Enea: period import=%.3f export=%.3f balance=%.3f kWh (recovery %s%%)",
            period_imp,
            period_exp,
            balance,
            round(self._export_recovery_ratio * 100),
        )

        return {
            "configured_start_date": period_start.isoformat(),
            "balance_period_start": period_start.isoformat(),
            "balance_period_end": period_last_day.isoformat(),
            "period_start_source": period_source,
            "portal_start_date": portal_start.isoformat() if portal_start else None,
            "manual_start_date": (
                self._manual_start_date.isoformat() if self._manual_start_date else None
            ),
            "period_import_kwh": period_imp,
            "period_export_kwh": period_exp,
            "energy_balance_kwh": balance,
            "export_recovery_percent": round(self._export_recovery_ratio * 100),
            "meter_id": self._meter_id,
            "meter_code": self._meter_code,
            "refreshed_at": dt_util.now().isoformat(),
        }
