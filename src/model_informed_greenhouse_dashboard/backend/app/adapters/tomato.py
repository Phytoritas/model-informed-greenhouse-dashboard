"""Tomato model adapter wrapping greenhouse tomato model 2.0 (tomato_v2)."""

import copy
import logging
import math
from collections import deque
from collections.abc import Mapping
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List

import numpy as np

from ..services.crop_models import tomato_v2
from ..services.weather import DAEGU_LOCATION
from .base import (
    ENVIRONMENT_RANGES,
    PPFD_PER_SHORTWAVE_W_M2,
    IncompatibleModelSnapshot,
    ModelAdapter,
    environment_quality,
    finite_number,
)

logger = logging.getLogger(__name__)

MODEL_FORMAT = "tomato-model-2.0"

# Photon-to-energy conversion of the earlier dashboard tomato model, used for
# crop efficiency in g dry matter per MJ of intercepted PAR.
PAR_MJ_PER_UMOL = 0.218e-6

# Transplant stocks of the earlier dashboard tomato model (g dry matter m-2).
DEFAULT_FLOOR_STOCKS_G_M2 = {
    "initial_leaf_dm_g_per_plant": 50.0,
    "initial_stem_dm_g_per_plant": 20.0,
    "initial_root_dm_g_per_plant": 10.0,
}

# Crop settings used when neither the first valid row nor configure() gives
# them. Organ stocks and the basal vegetative unit are completed in _crop_inputs.
DEFAULT_CROP_SETTINGS = {
    "initial_mean_temperature_C": 20.0,
    "initial_buffer_g_m2": 0.0,
    "shoots_per_plant": 1.0,
    "leaf_pruning_lai_max": 3.0,
    "latitude_deg": DAEGU_LOCATION["latitude"],
    "longitude_deg": DAEGU_LOCATION["longitude"],
    "utc_offset_hours": 9.0,
    "first_anthesis_DAT": 0.0,
    "n_fruits_per_truss": 4,
}

# Model 2.0 setting columns read from the first valid row and from configure().
CROP_SETTING_KEYS = (
    *tomato_v2._TOMATO_SETTING_FIELDS,
    "first_anthesis_DAT",
    "plant_density_per_m2",
    "n_fruits_per_truss",
)

# A crop that has not started is initialised at this time on a neutral dark row.
PROVISIONAL_START = datetime(2000, 1, 1)


class TomatoSnapshotFormatError(IncompatibleModelSnapshot):
    """A stored tomato state cannot resume with tomato model 2.0."""


class DashboardTomatoGrowth(tomato_v2.TomatoGrowth):
    """Tomato model 2.0 growth that records the truss of each fruit it sets.

    The dashboard needs the fruits of each truss for cohort views and fruit
    thinning. All growth calculations are inherited unchanged.
    """

    def _materialize_fruit(self, truss):
        super()._materialize_fruit(truss)
        self.fruits[-1].dashboard_truss_id = truss["truss_id"]


def _parse_datetime(value: Any) -> datetime:
    if isinstance(value, str):
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    if hasattr(value, "to_pydatetime"):
        return value.to_pydatetime()
    return value


def _is_blank(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, str):
        return not value.strip()
    return isinstance(value, float) and math.isnan(value)


def _fruit_target(value: Any, minimum: int = 1) -> int:
    number = finite_number(value)
    if number is None or not number.is_integer() or number < minimum:
        raise ValueError(f"fruits per truss must be an integer of at least {minimum}")
    return int(number)


def _setting_name(key: str) -> str | None:
    """Return the model 2.0 setting name of a row or configure() key."""
    if key == "fruits_per_truss":
        return "n_fruits_per_truss"
    if key in CROP_SETTING_KEYS or tomato_v2._TOMATO_VEGETATIVE_FIELD.fullmatch(key):
        return key
    return None


def _settings_from(values: Mapping[str, Any]) -> Dict[str, Any]:
    """Collect the non-blank crop settings among the given keys."""
    settings = {}
    for key, value in values.items():
        name = _setting_name(key) if isinstance(key, str) else None
        if name is not None and not _is_blank(value):
            settings[name] = value
    return settings


# ===== Snapshot codec =====
# The model state is written as JSON-compatible values. Datetimes, tuples,
# sets, deques, non-string dictionary keys, non-finite floats and objects of
# the model module carry a type tag so that loading restores them exactly.


def _model_class(name: str) -> type:
    if name == DashboardTomatoGrowth.__name__:
        return DashboardTomatoGrowth
    cls = getattr(tomato_v2, name, None)
    if not isinstance(cls, type) or cls.__module__ != tomato_v2.__name__:
        raise ValueError(f"Unknown tomato model class {name!r}")
    return cls


def _encode(value: Any) -> Any:
    if value is None or isinstance(value, (bool, str)):
        return value
    if isinstance(value, np.generic):
        return _encode(value.item())
    if isinstance(value, int):
        return int(value)
    if isinstance(value, float):
        number = float(value)
        return number if math.isfinite(number) else {"__float__": repr(number)}
    if isinstance(value, datetime):
        return {"__datetime__": value.isoformat()}
    if isinstance(value, date):
        return {"__date__": value.isoformat()}
    if isinstance(value, list):
        return [_encode(item) for item in value]
    if isinstance(value, deque):
        return {"__deque__": [_encode(item) for item in value], "maxlen": value.maxlen}
    if type(value) is tuple:
        return {"__tuple__": [_encode(item) for item in value]}
    if isinstance(value, (set, frozenset)):
        return {"__set__": [_encode(item) for item in sorted(value, key=repr)]}
    if isinstance(value, dict):
        if all(isinstance(key, str) and not key.startswith("__") for key in value):
            return {key: _encode(item) for key, item in value.items()}
        return {"__dict__": [[_encode(key), _encode(item)] for key, item in value.items()]}
    if type(value).__module__ == tomato_v2.__name__ or type(value) is DashboardTomatoGrowth:
        if isinstance(value, tuple):
            return {"__object__": type(value).__name__, "items": [_encode(item) for item in value]}
        if hasattr(value, "__dict__"):
            return {"__object__": type(value).__name__, "state": _encode(vars(value))}
    raise TypeError(f"Unsupported value in tomato model state: {type(value).__name__}")


def _decode(value: Any) -> Any:
    if isinstance(value, list):
        return [_decode(item) for item in value]
    if not isinstance(value, dict):
        return value
    if "__float__" in value:
        return float(value["__float__"])
    if "__datetime__" in value:
        return datetime.fromisoformat(value["__datetime__"])
    if "__date__" in value:
        return date.fromisoformat(value["__date__"])
    if "__deque__" in value:
        return deque((_decode(item) for item in value["__deque__"]), maxlen=value["maxlen"])
    if "__tuple__" in value:
        return tuple(_decode(item) for item in value["__tuple__"])
    if "__set__" in value:
        return {_decode(item) for item in value["__set__"]}
    if "__dict__" in value:
        return {_decode(key): _decode(item) for key, item in value["__dict__"]}
    if "__object__" in value:
        cls = _model_class(value["__object__"])
        if "items" in value:
            return cls(*(_decode(item) for item in value["items"]))
        instance = cls.__new__(cls)
        instance.__dict__.update(_decode(value["state"]))
        return instance
    return {key: _decode(item) for key, item in value.items()}


class TomatoAdapter(ModelAdapter):
    """Adapter for greenhouse tomato model 2.0 by Yu Hyun Moon."""

    name = "tomato"
    version = "2.0.0"

    def __init__(self, area_m2: float = 3305.8, plant_density: float = 2.5):
        """Initialize tomato model adapter.

        Args:
            area_m2: Greenhouse area in square meters
            plant_density: Plants per square meter
        """
        self.area_m2 = area_m2
        self.plant_density = plant_density
        self._settings: Dict[str, Any] = {}
        self._start_new_run()
        logger.info(
            f"Initialized TomatoAdapter (area={area_m2} m², density={plant_density} plants/m²)"
        )

    def reset(self) -> None:
        """Reset model to initial state, keeping configured crop settings."""
        self._start_new_run()
        logger.info("TomatoAdapter reset")

    def _start_new_run(self) -> None:
        self._row_settings: Dict[str, Any] = {}
        self.model = self._provisional_crop()
        self._crop_started = False
        self._last_state = None
        self._last_datetime = None
        self._init_statistics()

    def _init_statistics(self) -> None:
        """Initialize/reset daily and cumulative statistics."""
        self._daily_cache = {
            "date": None,
            "transpiration_sum": 0.0,
            "harvest_start_g_m2": 0.0,
            "daily_harvest_g_m2": 0.0,
            "harvest_fresh_start_kg_m2": 0.0,
            "daily_harvest_fresh_kg_m2": 0.0,
            "dry_matter_gain_g_m2": 0.0,
            "intercepted_par_umol_m2": 0.0,
        }
        self._previous_day = {
            "harvest_kg": 0.0,
            "harvest_fresh_kg": 0.0,
            "transpiration_mm": 0.0,
            "epsilon": 0.0,
        }
        self._cumulative = {
            "total_transpiration_mm": 0.0,
        }

    # ===== Crop construction =====

    def _merged_settings(self) -> Dict[str, Any]:
        """Defaults < settings of the first valid row < configure()."""
        return {
            **DEFAULT_CROP_SETTINGS,
            "plant_density_per_m2": self.plant_density,
            **self._row_settings,
            **self._settings,
        }

    def _crop_inputs(self, start: datetime) -> Dict[str, Any]:
        """Transplant inputs of model 2.0 for a crop starting at the given time."""
        inputs = self._merged_settings()
        density = finite_number(inputs["plant_density_per_m2"])
        if density is None or density <= 0:
            raise ValueError("plant_density_per_m2 must be finite and positive")
        for name, floor_stock in DEFAULT_FLOOR_STOCKS_G_M2.items():
            inputs.setdefault(name, floor_stock / density)
        if not any(key.startswith("veg_unit_") for key in inputs):
            # One basal vegetative unit carries the transplant's leaves.
            inputs["veg_unit_1_initial_stage"] = 0.0
            inputs["veg_unit_1_potential_scale"] = 1.0
        inputs["datetime"] = start
        return inputs

    def _build_crop(self, start: datetime) -> tomato_v2.TomatoModel:
        inputs = self._crop_inputs(start)
        settings = tomato_v2.tomato_settings_from_row(inputs)
        model = tomato_v2.tomato_model_from_inputs(start, settings, inputs)
        model.growth.__class__ = DashboardTomatoGrowth
        return model

    def _new_crop(self, start: datetime) -> tomato_v2.TomatoModel:
        """Transplant the crop at the start of the first valid interval."""
        return self._build_crop(start)

    def _provisional_crop(self) -> tomato_v2.TomatoModel:
        """Crop at its transplant state, with canopy exchange on a neutral dark row."""
        model = self._build_crop(PROVISIONAL_START)
        neutral = {key: default for key, (_, _, default) in ENVIRONMENT_RANGES.items()}
        inputs = {
            **neutral,
            "SW_in_Wm2": neutral["PAR_umol"] / PPFD_PER_SHORTWAVE_W_M2,
            "SW_out_Wm2": 0.0,
        }
        model.initialize_from_first_row(
            tomato_v2.tomato_forcing_row(inputs, PROVISIONAL_START, self._site()),
            PROVISIONAL_START,
        )
        return model

    def _site(self) -> Dict[str, float]:
        merged = self._merged_settings()
        return {name: float(merged[name]) for name in tomato_v2._TOMATO_SITE_FIELDS}

    def _local_time(self, dt: datetime) -> datetime:
        """Express a timestamp in the greenhouse's local standard time without zone."""
        if dt.tzinfo is None or dt.utcoffset() is None:
            return dt
        offset = timezone(timedelta(hours=self._site()["utc_offset_hours"]))
        return dt.astimezone(offset).replace(tzinfo=None)

    def _forcing(self, row: Dict[str, Any], midpoint: datetime) -> tuple[Dict[str, Any], str]:
        """Build the model forcing row and name the outdoor shortwave source.

        Indoor shortwave comes from SW_in_Wm2, or from PAR_umol with the
        model's PAR conversion. Measured outdoor shortwave (SW_out_Wm2)
        partitions beam and diffuse light. Without it, the model's rule for
        zero outdoor irradiance treats indoor light as diffuse.
        """
        inputs = {
            key: float(row[key]) for key in ("T_air_C", "CO2_ppm", "RH_percent", "wind_speed_ms")
        }
        shortwave = finite_number(row.get("SW_in_Wm2"))
        if shortwave is None:
            shortwave = float(row["PAR_umol"]) / PPFD_PER_SHORTWAVE_W_M2
        inputs["SW_in_Wm2"] = shortwave
        outdoor = finite_number(row.get("SW_out_Wm2"))
        if outdoor is not None and outdoor >= 0:
            inputs["SW_out_Wm2"] = outdoor
            source = "measured"
        else:
            inputs["SW_out_Wm2"] = 0.0
            source = (
                "not_supplied_all_diffuse"
                if _is_blank(row.get("SW_out_Wm2"))
                else "invalid_all_diffuse"
            )
        radiative = finite_number(row.get("T_rad_C"))
        if radiative is not None:
            inputs["T_rad_C"] = radiative
        return tomato_v2.tomato_forcing_row(inputs, midpoint, self._site()), source

    # ===== Simulation =====

    def step(self, row: Dict[str, Any]) -> Dict[str, Any]:
        """Execute one simulation timestep.

        Each valid row advances the crop by the interval since the previous
        row, using that row's environment. Invalid or failed rows are
        consumed without crop growth, so the crop skips their intervals and
        its clock falls behind the timestamps by the skipped time.

        Args:
            row: Environmental data with datetime, T_air_C, PAR_umol or
                SW_in_Wm2, CO2_ppm, RH_percent and wind_speed_ms; optional
                SW_out_Wm2, T_rad_C and model 2.0 crop settings

        Returns:
            State dict with common + tomato-specific variables
        """
        try:
            dt = _parse_datetime(row["datetime"])
            delta_s = self._step_duration_seconds(dt, row)
            quality = environment_quality(row)
            if quality["status"] == "invalid":
                self._last_datetime = dt
                self._last_state = self._fallback_state(row, "invalid_input")
                return self._last_state

            # Consume this input interval even if its model calculation fails.
            self._last_datetime = dt
            interval = timedelta(seconds=delta_s)
            local_end = self._local_time(dt)
            if not self._crop_started:
                self._row_settings = _settings_from(row)
                self._row_settings.setdefault("initial_mean_temperature_C", float(row["T_air_C"]))
                self.model = self._new_crop(local_end - interval)
                self._crop_started = True
                self.plant_density = float(self._merged_settings()["plant_density_per_m2"])

            model = self.model
            forcing, outdoor_source = self._forcing(row, local_end - interval / 2)
            buffer_before = model.growth.buffer_g_m2
            try:
                model.run_timestep_calculations(
                    delta_s, model.growth.current_time + interval, input_row=forcing
                )
            except ArithmeticError as error:
                # The model restores its state when the energy balance does not converge.
                logger.warning(f"TomatoAdapter: {error}")
                self._last_state = self._fallback_state(row, "unconverged")
                return self._last_state

            state = self._extract_state(dt, row, delta_s, outdoor_source)
            if any(
                finite_number(value) is None
                for value in state.values()
                if isinstance(value, (int, float))
            ):
                raise ValueError("Model returned a non-finite state")

            state["data_quality"] = quality
            state["source"] = "model_prediction"
            state["simulation_status"] = "ok" if state["converged"] == 1 else "unconverged"
            if state["converged"] == 1:
                self._update_daily_cache(
                    state,
                    local_end.date(),
                    dry_matter_gain_g_m2=(
                        state["co2_flux_g_m2_s"] * delta_s * 30.0 / 44.01
                        - (model.growth.buffer_g_m2 - buffer_before)
                    ),
                    intercepted_par_umol_m2=self._intercepted_par_umol_m2_s() * delta_s,
                )
            state["crop_efficiency"] = self._current_epsilon()

            self._last_state = state
            return state

        except Exception as e:
            logger.error(f"TomatoAdapter.step() error: {e}", exc_info=True)
            # Return safe fallback state
            self._last_state = self._fallback_state(row)
            return self._last_state

    def _intercepted_par_umol_m2_s(self) -> float:
        """PAR intercepted by the canopy, using the model's shortwave interception."""
        m = self.model
        if m.u_PAR <= 0 or m.SW_in_Wm2 <= 0:
            return 0.0
        return m.u_PAR * m._canopy_interception().intercepted_sw_w_m2 / m.SW_in_Wm2

    def _extract_state(
        self, dt: datetime, row: Dict[str, Any], dt_seconds: float, outdoor_source: str
    ) -> Dict[str, Any]:
        """Extract the interval outputs of the model into the standardized state."""
        m = self.model
        outputs = m.get_current_outputs()
        gross, gsw = m.calculate_canopy_photosynthesis(m.T_c)
        transpiration_g_m2 = float(outputs["transpiration_g_m2"])
        co2_flux_g_m2_s = float(outputs["co2_flux_g_m2_s"])
        par = finite_number(row.get("PAR_umol"))

        return {
            "datetime": dt.isoformat(),
            "LAI": float(outputs["LAI"]),
            "T_canopy_C": float(outputs["T_canopy_C"]),
            "H_W_m2": float(outputs["sensible_heat_W_m2"]),
            "LE_W_m2": float(outputs["latent_heat_W_m2"]),
            "transpiration_g_m2": transpiration_g_m2,
            "transpiration_mm": transpiration_g_m2 / 1000.0,
            "condensation_g_m2": float(outputs["condensation_g_m2"]),
            "net_radiation_W_m2": float(outputs["net_radiation_W_m2"]),
            "co2_flux_g_m2_s": co2_flux_g_m2_s,
            # Net crop CO2 uptake after growth and maintenance respiration.
            "net_assimilation_umol_m2_s": co2_flux_g_m2_s / 44.01 * 1e6,
            "gross_photosynthesis_umol_m2_s": float(gross),
            "stomatal_conductance_m_s": float(max(0.0, gsw)),
            "fractional_cover": float(m.f_c),
            "converged": int(outputs["energy_balance_converged"]),
            # Environment echo for downstream aggregation/forecast
            "T_air_C": float(row["T_air_C"]),
            "PAR_umol": float(m.u_PAR if par is None else par),
            "SW_in_Wm2": float(m.SW_in_Wm2),
            "outdoor_shortwave_source": outdoor_source,
            "CO2_ppm": float(row["CO2_ppm"]),
            "RH_percent": float(row["RH_percent"]),
            "wind_speed_ms": float(row["wind_speed_ms"]),
            "dt_seconds": float(dt_seconds),
            # Tomato-specific
            "leaf_dry_weight_g_m2": float(outputs["leaf_dry_weight_g_m2"]),
            "stem_dry_weight_g_m2": float(outputs["stem_dry_weight_g_m2"]),
            "root_dry_weight_g_m2": float(outputs["root_dry_weight_g_m2"]),
            "fruit_dry_weight_g_m2": float(outputs["fruit_dry_weight_g_m2"]),
            "total_dry_weight_g_m2": float(outputs["total_dry_weight_g_m2"]),
            "harvested_fruit_g_m2": float(outputs["harvested_fruit_g_m2"]),
            "harvested_fruit_fresh_weight_kg_m2": float(
                outputs["harvested_fruit_fresh_weight_kg_m2"]
            ),
            "harvest_basis": "dry_matter",
            "truss_count": int(outputs["truss_count"]),
            "active_trusses": len(self.truss_cohorts()),
            "SLA_m2_g": float(m.SLA),
            "crop_efficiency": 0.0,
            "n_fruits_per_truss": self.n_fruits_per_truss,
        }

    def _fallback_state(
        self, row: Dict[str, Any], status: str = "failed"
    ) -> Dict[str, Any]:
        """Return safe fallback state on error; crop stocks keep their last values."""
        previous = self._last_state or {}
        return {
            "datetime": row.get("datetime"),
            "LAI": previous.get("LAI", 0.0),
            "T_canopy_C": finite_number(row.get("T_air_C")),
            "H_W_m2": 0.0,
            "LE_W_m2": 0.0,
            "transpiration_g_m2": 0.0,
            "transpiration_mm": 0.0,
            "condensation_g_m2": 0.0,
            "co2_flux_g_m2_s": 0.0,
            "net_assimilation_umol_m2_s": 0.0,
            "gross_photosynthesis_umol_m2_s": 0.0,
            "stomatal_conductance_m_s": 0.0,
            "fractional_cover": previous.get("fractional_cover", 0.0),
            "converged": 0,
            "simulation_status": status,
            "source": "model_prediction",
            "data_quality": environment_quality(row),
            "T_air_C": finite_number(row.get("T_air_C")),
            "PAR_umol": finite_number(row.get("PAR_umol")),
            "CO2_ppm": finite_number(row.get("CO2_ppm")),
            "RH_percent": finite_number(row.get("RH_percent")),
            "wind_speed_ms": finite_number(row.get("wind_speed_ms")),
            "dt_seconds": 0.0,
            "leaf_dry_weight_g_m2": previous.get("leaf_dry_weight_g_m2", 0.0),
            "stem_dry_weight_g_m2": previous.get("stem_dry_weight_g_m2", 0.0),
            "root_dry_weight_g_m2": previous.get("root_dry_weight_g_m2", 0.0),
            "fruit_dry_weight_g_m2": previous.get("fruit_dry_weight_g_m2", 0.0),
            "total_dry_weight_g_m2": previous.get("total_dry_weight_g_m2", 0.0),
            "harvested_fruit_g_m2": previous.get("harvested_fruit_g_m2", 0.0),
            "harvested_fruit_fresh_weight_kg_m2": previous.get(
                "harvested_fruit_fresh_weight_kg_m2", 0.0
            ),
            "harvest_basis": "dry_matter",
            "truss_count": previous.get("truss_count", 0),
            "active_trusses": previous.get("active_trusses", 0),
            "SLA_m2_g": previous.get("SLA_m2_g", 0.0),
            "crop_efficiency": 0.0,
            "n_fruits_per_truss": previous.get("n_fruits_per_truss"),
        }

    # ===== Daily statistics =====

    def _update_daily_cache(
        self,
        state: Dict[str, Any],
        local_date: date,
        *,
        dry_matter_gain_g_m2: float,
        intercepted_par_umol_m2: float,
    ) -> None:
        """Update daily accumulation cache."""
        day = local_date.isoformat()
        if self._daily_cache["date"] != day:
            if self._daily_cache["date"] is not None:
                ended = self._daily_cache
                self._previous_day = {
                    "harvest_kg": ended["daily_harvest_g_m2"] * self.area_m2 / 1000,
                    "harvest_fresh_kg": ended["daily_harvest_fresh_kg_m2"] * self.area_m2,
                    "transpiration_mm": ended["transpiration_sum"] / 1000,
                    "epsilon": self._current_epsilon(),
                }
                logger.info(
                    "TomatoAdapter: End of day, "
                    f"harvest={self._previous_day['harvest_fresh_kg']:.3f} kg fresh, "
                    f"transp={self._previous_day['transpiration_mm']:.2f} mm"
                )

            # Harvest in the first interval of a day counts for that day.
            previous = self._last_state or {}
            self._daily_cache = {
                "date": day,
                "transpiration_sum": 0.0,
                "harvest_start_g_m2": previous.get("harvested_fruit_g_m2", 0.0),
                "daily_harvest_g_m2": 0.0,
                "harvest_fresh_start_kg_m2": previous.get(
                    "harvested_fruit_fresh_weight_kg_m2", 0.0
                ),
                "daily_harvest_fresh_kg_m2": 0.0,
                "dry_matter_gain_g_m2": 0.0,
                "intercepted_par_umol_m2": 0.0,
            }

        cache = self._daily_cache
        cache["transpiration_sum"] += state["transpiration_g_m2"]
        self._cumulative["total_transpiration_mm"] += state["transpiration_g_m2"] / 1000.0
        cache["daily_harvest_g_m2"] = state["harvested_fruit_g_m2"] - cache["harvest_start_g_m2"]
        cache["daily_harvest_fresh_kg_m2"] = (
            state["harvested_fruit_fresh_weight_kg_m2"] - cache["harvest_fresh_start_kg_m2"]
        )
        cache["dry_matter_gain_g_m2"] += dry_matter_gain_g_m2
        cache["intercepted_par_umol_m2"] += intercepted_par_umol_m2

    def _current_epsilon(self) -> float:
        """Crop efficiency (g DM per MJ intercepted PAR) of the day so far.

        Before the canopy has intercepted light on a day, the previous day's
        value is used, as in the earlier dashboard model.
        """
        intercepted_mj = self._daily_cache["intercepted_par_umol_m2"] * PAR_MJ_PER_UMOL
        if intercepted_mj <= 1e-9:
            return max(0.0, self._previous_day.get("epsilon", 0.0))
        epsilon = self._daily_cache["dry_matter_gain_g_m2"] / intercepted_mj
        return max(0.0, min(epsilon, 10.0))

    def kpis(self, last_state: Dict[str, Any]) -> Dict[str, Any]:
        """Calculate KPIs for UI display.

        Returns:
            Dict with keys: harvest_kg_ha, harvest_kg_total, daily_harvest_kg,
                            harvest_fresh_kg_total, daily_harvest_fresh_kg,
                            epsilon, active_trusses, daily_transpiration_mm, truss_count
        """
        if last_state is None:
            last_state = self._last_state or {}

        # Total cumulative harvest
        harvest_g_m2 = last_state.get("harvested_fruit_g_m2", 0)
        harvest_kg_ha = harvest_g_m2 * 10  # g/m² * 10 = kg/ha
        harvest_kg_total = (harvest_g_m2 * self.area_m2) / 1000
        harvest_fresh_kg_m2 = last_state.get("harvested_fruit_fresh_weight_kg_m2", 0)

        # Daily harvest increment
        daily_harvest_g_m2 = self._daily_cache.get("daily_harvest_g_m2", 0)
        daily_harvest_kg = (daily_harvest_g_m2 * self.area_m2) / 1000
        daily_harvest_fresh_kg = (
            self._daily_cache.get("daily_harvest_fresh_kg_m2", 0) * self.area_m2
        )

        # Daily transpiration (mm)
        daily_transp_mm = self._daily_cache.get("transpiration_sum", 0) / 1000

        kpi = {
            # Legacy harvest keys carry dry matter; fresh keys carry fresh mass.
            "harvest_basis": "dry_matter",
            "harvest_dry_kg_total": round(harvest_kg_total, 2),
            "daily_harvest_dry_kg": round(daily_harvest_kg, 3),
            "previous_day_harvest_dry_kg": round(
                self._previous_day.get("harvest_kg", 0), 3
            ),
            "harvest_fresh_kg_total": round(harvest_fresh_kg_m2 * self.area_m2, 2),
            "daily_harvest_fresh_kg": round(daily_harvest_fresh_kg, 3),
            "previous_day_harvest_fresh_kg": round(
                self._previous_day.get("harvest_fresh_kg", 0), 3
            ),
            "harvest_kg_ha": round(harvest_kg_ha, 2),
            "harvest_kg_total": round(harvest_kg_total, 2),
            "daily_harvest_kg": round(daily_harvest_kg, 3),  # Today's harvest increment
            "epsilon": round(last_state.get("crop_efficiency", 0), 3),
            "active_trusses": int(last_state.get("active_trusses", 0)),
            "daily_transpiration_mm": round(daily_transp_mm, 2),
            "truss_count": int(last_state.get("truss_count", 0)),
            # Previous day data
            "previous_day_harvest_kg": round(
                self._previous_day.get("harvest_kg", 0), 3
            ),
            "previous_day_transpiration_mm": round(
                self._previous_day.get("transpiration_mm", 0), 2
            ),
            # Cumulative data
            "cumulative_transpiration_mm": round(
                self._cumulative.get("total_transpiration_mm", 0), 2
            ),
        }

        return kpi

    # ===== Trusses and fruits =====

    def truss_fruits(self, truss_id: int) -> List[Any]:
        """Growing fruits of one truss, oldest first."""
        return [
            fruit
            for fruit in self.model.growth.fruits
            if fruit.status == "growing" and getattr(fruit, "dashboard_truss_id", None) == truss_id
        ]

    def truss_cohorts(self) -> List[Dict[str, Any]]:
        """Flowered trusses that still carry growing fruits or are still setting fruit.

        cohort_id is the zero-based truss index (truss_id - 1) and stays
        stable while earlier trusses are harvested.
        """
        if not self._crop_started:
            return []
        growth = self.model.growth
        now = growth.current_time
        cohorts = []
        for truss in growth.trusses:
            anthesis = truss["anthesis_time"]
            if anthesis is None or now is None or anthesis > now:
                continue
            truss_id = truss["truss_id"]
            fruits = self.truss_fruits(truss_id)
            if not fruits and truss["set_complete"]:
                continue
            dry_matter = math.fsum(
                f.dry_weight_g_per_fruit * f.represented_fruits_per_m2 for f in fruits
            )
            cohorts.append(
                {
                    "cohort_id": truss_id - 1,
                    "truss_id": truss_id,
                    "tdvs": (
                        math.fsum(f.development for f in fruits) / len(fruits) if fruits else 0.0
                    ),
                    "n_fruits": int(truss["target_n_fruits"]),
                    "growing_fruits": len(fruits),
                    "set_fruits": int(truss["n_set_fruits"]),
                    "fruit_dry_matter_g_m2": dry_matter,
                    "w_fr_cohort": dry_matter,
                    "sink_demand_g_m2_d": math.fsum(
                        f.represented_fruits_per_m2 * growth._maximum_potential_g_per_day(f)
                        for f in fruits
                    ),
                    "active": True,
                }
            )
        return cohorts

    @property
    def n_fruits_per_truss(self) -> int:
        """Fruit target of trusses that flower from now on."""
        if self._crop_started:
            growth = self.model.growth
            if growth.anthesis_clock is not None:
                return int(growth.anthesis_clock.target_n_fruits)
            for truss in growth.trusses:
                if truss["truss_id"] == 1:
                    return int(truss["target_n_fruits"])
        return _fruit_target(self._merged_settings()["n_fruits_per_truss"])

    def set_future_fruit_target(self, n_fruits: int) -> None:
        """Set the fruit target of trusses that have not flowered yet."""
        growth = self.model.growth
        if growth.anthesis_clock is not None:
            growth.anthesis_clock.target_n_fruits = n_fruits
        for truss in growth.trusses:
            anthesis = truss["anthesis_time"]
            if truss["truss_id"] != 1 or (anthesis is not None and anthesis <= growth.current_time):
                continue
            truss["target_n_fruits"] = n_fruits
            truss["set_complete"] = truss["n_set_fruits"] >= n_fruits
            for schedule in (growth.anthesis_schedule, self.model.anthesis_schedule):
                for event in schedule:
                    if event["truss_id"] == 1:
                        event["target_n_fruits"] = n_fruits

    def set_truss_fruit_target(self, truss_id: int, n_fruits: int) -> int:
        """Lower the fruit target of a flowered truss, removing its youngest excess fruits.

        Returns the number of growing fruits removed.
        """
        growth = self.model.growth
        truss = next((t for t in growth.trusses if t["truss_id"] == truss_id), None)
        if (
            truss is None
            or truss["anthesis_time"] is None
            or truss["anthesis_time"] > growth.current_time
        ):
            raise ValueError(f"Tomato truss {truss_id} has not flowered")
        previous_target = int(truss["target_n_fruits"])
        target = max(0, min(previous_target, int(n_fruits)))
        # Fruits stop setting at the target and earlier thinning removed fruits
        # above it, so the truss retains min(previous target, set fruits).
        excess = max(0, min(previous_target, truss["n_set_fruits"]) - target)
        truss["target_n_fruits"] = target
        truss["set_complete"] = truss["n_set_fruits"] >= target
        removed = self.truss_fruits(truss_id)[::-1][:excess]
        if removed:
            removed_ids = {id(fruit) for fruit in removed}
            growth.fruits = [fruit for fruit in growth.fruits if id(fruit) not in removed_ids]
        return len(removed)

    # ===== Snapshot / Restore for Branch Forecasting =====

    def dump_state(self) -> Dict[str, Any]:
        """Serialize the full model 2.0 state as JSON-compatible values."""
        model = self.model
        harvested = float(model.W_fr_harvested)
        return {
            "model_format": MODEL_FORMAT,
            "crop_started": self._crop_started,
            "model_state": _encode(model.__dict__) if self._crop_started else None,
            # Flat summaries read by advisors and scenario tools.
            "T_c": float(model.T_c),
            "T_a": float(model.T_a),
            "RH": float(model.RH),
            "u_CO2": float(model.u_CO2),
            "u_PAR": float(model.u_PAR),
            "LAI": float(model.LAI),
            "W_lv": float(model.W_lv),
            "W_st": float(model.W_st),
            "W_rt": float(model.W_rt),
            "W_fr": float(model.W_fr),
            "W_fr_harvested": harvested,
            "harvested_fruit_fresh_weight_kg_m2": (
                harvested / (1000.0 * tomato_v2.TOMATO_FRUIT_DRY_MATTER_FRACTION)
            ),
            "truss_count": int(model.truss_count),
            "n_f": self.n_fruits_per_truss,
            "truss_cohorts": self.truss_cohorts(),
            "_adapter_meta": {
                "model_version": self.version,
                "last_datetime": (
                    self._last_datetime.isoformat() if self._last_datetime else None
                ),
                "last_state": copy.deepcopy(self._last_state),
                "daily_cache": copy.deepcopy(self._daily_cache),
                "previous_day": copy.deepcopy(self._previous_day),
                "cumulative": copy.deepcopy(self._cumulative),
                "area_m2": self.area_m2,
                "plant_density": self.plant_density,
                "settings": _encode(self._settings),
                "row_settings": _encode(self._row_settings),
            },
        }

    def load_state(self, state: Dict[str, Any]) -> None:
        """Restore a model 2.0 snapshot without modifying it.

        Raises:
            TomatoSnapshotFormatError: The snapshot was written by tomato
                adapter 1.0 or cannot be restored.
        """
        if not isinstance(state, Mapping) or state.get("model_format") != MODEL_FORMAT:
            raise TomatoSnapshotFormatError(
                "This tomato snapshot was written by tomato adapter 1.0 and cannot resume "
                "with tomato model 2.0. Start a new simulation run."
            )
        try:
            meta = copy.deepcopy(state.get("_adapter_meta") or {})
            crop_started = bool(state["crop_started"])
            model = None
            if crop_started:
                model = tomato_v2.TomatoModel.__new__(tomato_v2.TomatoModel)
                model.__dict__.update(_decode(state["model_state"]))
            last_datetime = (
                datetime.fromisoformat(meta["last_datetime"]) if meta.get("last_datetime") else None
            )
            settings = _decode(meta.get("settings") or {})
            row_settings = _decode(meta.get("row_settings") or {})
            area_m2 = meta.get("area_m2", self.area_m2)
            plant_density = meta.get("plant_density", self.plant_density)
        except (KeyError, TypeError, ValueError, AttributeError) as error:
            raise TomatoSnapshotFormatError(
                f"Tomato model 2.0 snapshot could not be restored: {error}"
            ) from error

        self._settings = settings
        self._row_settings = row_settings
        self.area_m2 = area_m2
        self.plant_density = plant_density
        self.model = model if crop_started else self._provisional_crop()
        self._crop_started = crop_started
        self._last_datetime = last_datetime
        self._last_state = meta.get("last_state")
        self._init_statistics()
        self._daily_cache.update(meta.get("daily_cache") or {})
        self._previous_day.update(meta.get("previous_day") or {})
        self._cumulative.update(meta.get("cumulative") or {})
        logger.info("TomatoAdapter state restored")

    def run_batch(self, rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Run simulation for multiple timesteps."""
        results = []
        for row in rows:
            state = self.step(row)
            results.append(state)
        return results

    def configure(self, config: Dict[str, Any]) -> None:
        """Update model configuration.

        area_m2 applies at any time. Plant density (plant_density or
        plant_density_per_m2) and the model 2.0 transplant settings apply
        until the crop starts. n_fruits_per_truss (or fruits_per_truss) sets
        the fruit target of trusses that have not flowered yet.
        """
        settings = dict(self._settings)
        for key, value in config.items():
            name = "plant_density_per_m2" if key == "plant_density" else _setting_name(key)
            if name is None:
                continue
            if name == "n_fruits_per_truss":
                settings[name] = _fruit_target(value)
            elif self._crop_started:
                logger.warning(f"TomatoAdapter: {key} applies only before the crop starts")
            else:
                settings[name] = value

        if self._crop_started:
            if "n_fruits_per_truss" in settings:
                self.set_future_fruit_target(settings["n_fruits_per_truss"])
            self._settings = settings
        else:
            previous = (self._settings, self.plant_density)
            self._settings = settings
            try:
                self.plant_density = float(self._merged_settings()["plant_density_per_m2"])
                self.model = self._provisional_crop()
            except Exception:
                self._settings, self.plant_density = previous
                raise
        if "area_m2" in config:
            self.area_m2 = config["area_m2"]

        logger.info(f"TomatoAdapter configured: {config}")
