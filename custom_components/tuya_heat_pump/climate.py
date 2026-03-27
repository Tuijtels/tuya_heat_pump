"""Climate platform for Tuya Heat Pump."""
from __future__ import annotations
import logging
from typing import Any

from homeassistant.components.climate import (
    ClimateEntity,
    ClimateEntityFeature,
    HVACAction,
    HVACMode,
)
from homeassistant.const import ATTR_TEMPERATURE, UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.config_entries import ConfigEntry

from .const import DOMAIN
from .coordinator import TuyaScaleDataUpdateCoordinator

_LOGGER = logging.getLogger(__name__)

# Maps work_mode option values (from models) → HA HVACMode
# Each model can use different strings, so we try common patterns
_WORK_MODE_TO_HVAC: dict[str, HVACMode] = {
    # default model
    "cool": HVACMode.COOL,
    "heat": HVACMode.HEAT,
    "auto": HVACMode.HEAT_COOL,
    "hot_water": HVACMode.HEAT,
    "cool_hot_water": HVACMode.COOL,
    "heat_hot_water": HVACMode.HEAT,
    "auto_dhw": HVACMode.HEAT_COOL,
    # e1kd83ng (Poolsana) model
    "Cool_mode": HVACMode.COOL,
    "Heat_mode": HVACMode.HEAT,
    "Auto_mode": HVACMode.HEAT_COOL,
    # e1kcc5hw model
    "cooling": HVACMode.COOL,
    "heating": HVACMode.HEAT,
    # "mode" select values (e1kcc5hw, 000003ynwv, 000004u5nz)
    "cold": HVACMode.COOL,
    "floor_heating": HVACMode.HEAT,
    "hot_water": HVACMode.HEAT,
    "cold_and_hotwater": HVACMode.COOL,
    "heating_and_hot_water": HVACMode.HEAT,
    "floor_heatign_and_hot_water": HVACMode.HEAT,
}

# Reverse: HA HVACMode → preferred work_mode value
# Built dynamically per model in the entity __init__

# Maps work_mode values to which temp set code to use
_MODE_TEMP_CODES: dict[str, str] = {
    "cool": "cool_temp_set",
    "heat": "heat_temp_set",
    "auto": "auto_temp_set",
    "hot_water": "hot_water_temp_set",
    "cool_hot_water": "cool_temp_set",
    "heat_hot_water": "heat_temp_set",
    "auto_dhw": "auto_temp_set",
    # Poolsana
    "Cool_mode": "set_cold_temp",
    "Heat_mode": "set_heating_temp",
    "Auto_mode": "set_auto_temp",
    # e1kcc5hw
    "cooling": "cool_temp_set",
    "heating": "heat_temp_set",
    # "mode" select values
    "cold": "temp_set",
    "floor_heating": "temp_set",
    "hot_water": "temp_set",
    "cold_and_hotwater": "temp_set",
    "heating_and_hot_water": "temp_set",
    "floor_heatign_and_hot_water": "temp_set",
}


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Tuya Heat Pump climate entity."""
    coordinator: TuyaScaleDataUpdateCoordinator = hass.data[DOMAIN][config_entry.entry_id]

    climate_config = coordinator.model_mapping.get("climate", {})
    if not climate_config:
        _LOGGER.debug(
            "No climate config in model mapping for %s — skipping climate platform",
            coordinator.model_mapping.get("model_id", "unknown"),
        )
        return

    async_add_entities([TuyaHeatPumpClimate(coordinator, climate_config)])


class TuyaHeatPumpClimate(ClimateEntity):
    """Representation of a Tuya Heat Pump as a climate entity."""

    _attr_has_entity_name = True
    _attr_name = "Heat Pump"
    _attr_temperature_unit = UnitOfTemperature.CELSIUS
    _enable_turn_on_off_backwards_compat = False

    def __init__(
        self,
        coordinator: TuyaScaleDataUpdateCoordinator,
        config: dict,
    ) -> None:
        """Initialize the climate entity."""
        self.coordinator = coordinator
        self._config = config

        # Codes from model mapping
        self._switch_code: str = config.get("switch_code", "switch")
        self._work_mode_code: str | None = config.get("work_mode_code")
        self._current_temp_code: str | None = config.get("current_temp_code")
        self._temp_set_codes: dict[str, str] = config.get("temp_set_codes", {})
        self._work_state_code: str | None = config.get("work_state_code")

        # Temperature config
        self._attr_target_temperature_step = config.get("temp_step", 1.0)
        self._attr_min_temp = config.get("min_temp", 7.0)
        self._attr_max_temp = config.get("max_temp", 65.0)
        self._temp_conversion = config.get("temp_conversion", "value / 10")
        self._temp_api_conversion = config.get("temp_api_conversion", "value * 10")

        # Build mode mappings from model's work_mode options
        self._work_mode_options: dict[str, str] = config.get("work_mode_options", {})
        self._hvac_to_work_mode: dict[HVACMode, str] = {}
        self._work_mode_to_hvac: dict[str, HVACMode] = {}

        for wm_value in self._work_mode_options:
            hvac = _WORK_MODE_TO_HVAC.get(wm_value)
            if hvac and hvac not in self._hvac_to_work_mode:
                self._hvac_to_work_mode[hvac] = wm_value
                self._work_mode_to_hvac[wm_value] = hvac

        # Supported features
        features = ClimateEntityFeature.TURN_ON | ClimateEntityFeature.TURN_OFF
        if self._temp_set_codes:
            features |= ClimateEntityFeature.TARGET_TEMPERATURE
        self._attr_supported_features = features

        # Unique ID and device info
        device_name_slug = coordinator.device_name.lower().replace(" ", "_").replace("-", "_")
        self._attr_unique_id = f"{device_name_slug}_climate"
        self._attr_device_info = coordinator.device_info

    # ── HVAC modes ──

    @property
    def hvac_modes(self) -> list[HVACMode]:
        """Return supported HVAC modes."""
        modes = [HVACMode.OFF]
        if self._hvac_to_work_mode:
            modes.extend(sorted(self._hvac_to_work_mode.keys(), key=lambda m: m.value))
        else:
            # No work_mode mapping → simple on/off = HEAT
            modes.append(HVACMode.HEAT)
        return modes

    @property
    def hvac_mode(self) -> HVACMode:
        """Return the current HVAC mode."""
        if not self._is_on:
            return HVACMode.OFF

        if self._work_mode_code:
            wm = self._get_value(self._work_mode_code)
            if wm is not None:
                hvac = self._work_mode_to_hvac.get(wm)
                if hvac:
                    return hvac

        # Fallback: device is on but no mode info
        return HVACMode.HEAT

    @property
    def hvac_action(self) -> HVACAction | None:
        """Return the current running action."""
        if not self._is_on:
            return HVACAction.OFF

        # Try work_state sensor if available
        if self._work_state_code:
            state = self._get_value(self._work_state_code)
            if isinstance(state, str):
                lower = state.lower()
                if "heat" in lower or "running" in lower:
                    return HVACAction.HEATING
                if "cool" in lower:
                    return HVACAction.COOLING
                if "defrost" in lower:
                    return HVACAction.DEFROSTING
                if "standby" in lower or "idle" in lower:
                    return HVACAction.IDLE

        # Infer from mode
        mode = self.hvac_mode
        if mode == HVACMode.COOL:
            return HVACAction.COOLING
        if mode in (HVACMode.HEAT, HVACMode.HEAT_COOL):
            return HVACAction.HEATING
        return HVACAction.IDLE

    # ── Temperatures ──

    @property
    def current_temperature(self) -> float | None:
        """Return the current temperature."""
        if not self._current_temp_code:
            return None
        raw = self._get_value(self._current_temp_code)
        if raw is None:
            return None
        return self._convert_temp(raw)

    @property
    def target_temperature(self) -> float | None:
        """Return the target temperature for the active mode."""
        code = self._active_temp_set_code
        if not code:
            return None
        raw = self._get_value(code)
        if raw is None:
            return None
        return self._convert_temp(raw)

    # ── Commands ──

    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        """Set new HVAC mode."""
        if hvac_mode == HVACMode.OFF:
            await self._send(self._switch_code, False)
            return

        # Turn on if currently off
        if not self._is_on:
            await self._send(self._switch_code, True)

        # Set work mode if available
        if self._work_mode_code and hvac_mode in self._hvac_to_work_mode:
            wm_value = self._hvac_to_work_mode[hvac_mode]
            await self._send(self._work_mode_code, wm_value)

    async def async_set_temperature(self, **kwargs: Any) -> None:
        """Set new target temperature."""
        temp = kwargs.get(ATTR_TEMPERATURE)
        if temp is None:
            return

        code = self._active_temp_set_code
        if not code:
            _LOGGER.warning("No temperature set code for current mode")
            return

        # Convert HA value → API value
        try:
            api_value = eval(self._temp_api_conversion, {"value": temp, "__builtins__": {}})  # noqa: S307
        except Exception:
            api_value = int(temp * 10)

        await self._send(code, api_value)

    async def async_turn_on(self) -> None:
        """Turn the heat pump on."""
        await self._send(self._switch_code, True)

    async def async_turn_off(self) -> None:
        """Turn the heat pump off."""
        await self._send(self._switch_code, False)

    # ── Availability & updates ──

    @property
    def available(self) -> bool:
        """Return if entity is available."""
        return (
            self.coordinator.last_update_success
            and self.coordinator.data is not None
        )

    async def async_added_to_hass(self) -> None:
        """When entity is added to hass."""
        await super().async_added_to_hass()
        self.async_on_remove(
            self.coordinator.async_add_listener(self.async_write_ha_state)
        )

    # ── Private helpers ──

    @property
    def _is_on(self) -> bool:
        """Return whether the heat pump is on."""
        raw = self._get_value(self._switch_code)
        if raw is None:
            return False
        if isinstance(raw, bool):
            return raw
        if isinstance(raw, (int, float)):
            return bool(raw)
        if isinstance(raw, str):
            return raw.lower() in ("true", "1", "on", "yes", "enable", "open")
        return False

    @property
    def _active_temp_set_code(self) -> str | None:
        """Return the temp set code based on current work mode."""
        if not self._temp_set_codes:
            return None

        # If only one temp set code, use it regardless of mode
        if len(self._temp_set_codes) == 1:
            return next(iter(self._temp_set_codes.values()))

        # Find by current work mode
        if self._work_mode_code:
            wm = self._get_value(self._work_mode_code)
            if wm and wm in self._temp_set_codes:
                return self._temp_set_codes[wm]

            # Try the global mapping
            temp_code = _MODE_TEMP_CODES.get(wm)
            if temp_code and temp_code in self._temp_set_codes.values():
                return temp_code

        # Fallback: return the first one
        return next(iter(self._temp_set_codes.values()))

    def _get_value(self, code: str) -> Any:
        """Get a value from coordinator data."""
        if not self.coordinator.data or code not in self.coordinator.data:
            return None
        return self.coordinator.data[code].get("value")

    def _convert_temp(self, raw_value) -> float | None:
        """Convert raw temperature using model conversion."""
        try:
            result = eval(self._temp_conversion, {"value": raw_value, "__builtins__": {}})  # noqa: S307
            return float(result) if isinstance(result, (int, float)) else None
        except Exception:
            _LOGGER.warning("Temperature conversion failed for value: %s", raw_value)
            return None

    async def _send(self, code: str, value: Any) -> None:
        """Send a command via the coordinator."""
        success = await self.coordinator.send_command(code, value)
        if success:
            await self.coordinator.async_request_refresh()
        else:
            _LOGGER.warning("Failed to send command: %s = %s", code, value)
