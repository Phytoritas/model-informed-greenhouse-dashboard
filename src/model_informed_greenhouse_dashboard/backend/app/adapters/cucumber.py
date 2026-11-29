"""Cucumber model adapter wrapping CucumberModel 2.0."""

import copy
import logging
from datetime import date, datetime, timedelta
from typing import Any, Dict, List

from ..services.crop_models.cucumber_v2 import (
    CSV_OPTIONAL_INPUT_DEFAULTS,
    MODULE_VERSION,
    CucumberModel,
    EnergyBalanceResult,
)
from .base import ModelAdapter, environment_quality, finite_number

logger = logging.getLogger(__name__)

DEFAULT_PRUNING_THRESHOLD = CSV_OPTIONAL_INPUT_DEFAULTS["pruning_threshold"]
DEFAULT_TARGET_LEAF_COUNT = CSV_OPTIONAL_INPUT_DEFAULTS["target_leaf_count"]

# Optional row fields that CucumberModel 2.0 reads when a row supplies them.
OPTIONAL_MODEL_INPUTS = (
    "T_rad_C",
    "pruning_threshold",
    "target_leaf_count",
    "reproductive_node_threshold",
    "first_anthesis_DAT",
    "plant_density_per_m2",
)

# Crop state that snapshots of the earlier CucumberModel share with version 2.0.
# Parameters and solver caches of the earlier model are not carried over.
LEGACY_SNAPSHOT_KEYS = (
    "start_date",
    "current_date",
    "nodes",
    "remaining_leaves",
    "leaves_info",
    "thermal_time_sum",
    "cumulative_thermal_time",
    "vegetative_dw",
    "fruit_dw",
    "part_fruit",
    "reproductive_node_threshold",
    "pruning_threshold",
    "target_leaf_count",
    "T_a",
    "T_c",
    "H",
    "LE",
    "LAI",
    "f_c",
    "convergence_status_Tc",
    "co2_flux_g_m2_s",
    "dt_seconds",
    "u_PAR",
    "u_CO2",
    "RH",
    "u",
)


def _as_datetime(value: Any) -> datetime:
    return value if isinstance(value, datetime) else datetime.fromisoformat(str(value))


def _as_date(value: Any) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return datetime.fromisoformat(str(value)).date()


class CucumberAdapter(ModelAdapter):
    """Adapter for CucumberModel 2.0 (node-based growth)."""

    name = "cucumber"
    version = "2.0.0"

    def __init__(self, area_m2: float = 3305.8, plant_density: float = 1.72):
        """Initialize cucumber model adapter.

        Args:
            area_m2: Greenhouse area in square meters
            plant_density: Plants per square meter
        """
        self.area_m2 = area_m2
        self.plant_density = plant_density
        self._leaf_management: Dict[str, int] = {}
        self.model = self._new_model()
        self._last_state = None
        self._last_datetime = None
        self._init_statistics()
        logger.info(
            f"Initialized CucumberAdapter (area={area_m2} m², density={plant_density} plants/m²)"
        )

    def reset(self) -> None:
        """Reset model to initial state, keeping configured leaf management."""
        self.model = self._new_model()
        self._last_state = None
        self._last_datetime = None
        self._init_statistics()
        logger.info("CucumberAdapter reset")

    def _new_model(self) -> CucumberModel:
        model = CucumberModel()
        self._apply_plant_density(model)
        for key, value in self._leaf_management.items():
            setattr(model, key, value)
        return model

    def _apply_plant_density(self, model: CucumberModel) -> None:
        model.set_plant_density_per_m2(self.plant_density)
        model.LAI = model.calculate_current_lai()
        model.f_c = model.calculate_vegetation_cover()

    def _init_statistics(self) -> None:
        """Initialize/reset daily statistics."""
        self._daily_cache = {
            "date": None,
            "transpiration_sum": 0.0,
            "fruit_dw_start_g_m2": 0.0,
            "daily_fruit_dw_g_m2": 0.0,
        }
        self._previous_day = {
            "fruit_growth_g_m2": 0.0,
            "transpiration_mm": 0.0,
        }
        self._cumulative = {
            "total_transpiration_mm": 0.0,
        }
        # Leaf pruning baseline for manual tracking
        self._leaf_prune_baseline = float(getattr(self.model, "remaining_leaves", 0))

    def step(self, row: Dict[str, Any]) -> Dict[str, Any]:
        """Execute one simulation timestep.

        Args:
            row: Environmental data with datetime, T_air_C, PAR_umol or
                SW_in_Wm2, CO2_ppm, RH_percent and wind_speed_ms

        Returns:
            State dict with common + cucumber-specific variables
        """
        try:
            # Parse datetime
            if isinstance(row["datetime"], str):
                dt = datetime.fromisoformat(row["datetime"].replace("Z", "+00:00"))
            else:
                dt = row["datetime"]

            delta_s = self._step_duration_seconds(dt, row)
            quality = environment_quality(row)
            if quality["status"] == "invalid":
                self._last_datetime = dt
                self._last_state = self._fallback_state(row, "invalid_input")
                return self._last_state

            self._align_model_interval(dt, delta_s)
            # Consume this input interval even if its model calculation fails.
            self._last_datetime = dt
            try:
                self.model.run_timestep_calculations(
                    delta_s, dt, input_row=self._model_input_row(row)
                )
            except ArithmeticError as error:
                # The model restores its state when the energy balance does not converge.
                logger.warning(f"CucumberAdapter: {error}")
                self._last_state = self._fallback_state(row, "unconverged")
                return self._last_state
            self._keep_recent_daily_records()

            # Extract output state
            state = self._extract_state(dt, row)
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
                self._update_daily_cache(state, dt)

            self._last_state = state
            return state

        except Exception as e:
            logger.error(f"CucumberAdapter.step() error: {e}", exc_info=True)
            # Return safe fallback state
            self._last_state = self._fallback_state(row)
            return self._last_state

    def _align_model_interval(self, dt: datetime, delta_s: float) -> None:
        """Start the model interval where the adapter's interval starts."""
        start = dt - timedelta(seconds=delta_s)
        if self.model._last_interval_end is None:
            # A new run starts at the beginning of its first interval.
            self.model.start_date = start
            self.model.current_date = start.date()
        else:
            # Intervals consumed by invalid or failed rows pass without crop growth.
            self.model._last_interval_end = start

    def _model_input_row(self, row: Dict[str, Any]) -> Dict[str, Any]:
        """Return the row fields CucumberModel 2.0 reads.

        Measured indoor shortwave radiation (SW_in_Wm2) is used when the row
        supplies it. Otherwise the model takes PAR_umol and derives shortwave
        radiation from it.
        """
        inputs = {
            key: float(row[key])
            for key in ("T_air_C", "CO2_ppm", "RH_percent", "wind_speed_ms")
        }
        shortwave = finite_number(row.get("SW_in_Wm2"))
        if shortwave is not None:
            inputs["SW_in_Wm2"] = shortwave
        else:
            inputs["PAR_umol"] = float(row["PAR_umol"])
        for key in OPTIONAL_MODEL_INPUTS:
            value = finite_number(row.get(key))
            if value is not None:
                inputs[key] = value
        inputs.update(self._leaf_management)
        return inputs

    def _keep_recent_daily_records(self) -> None:
        """Keep the model's daily records of the current and previous day only."""
        records = self.model._daily_records
        for day in sorted(records)[:-2]:
            del records[day]

    def _extract_state(self, dt: datetime, row: Dict[str, Any]) -> Dict[str, Any]:
        """Extract the interval outputs of the model into the standardized state."""
        m = self.model
        outputs = m.get_current_outputs(dt)
        gross_photosynthesis, stomatal_conductance = m.calculate_canopy_photosynthesis(m.T_c)
        transpiration_g_m2 = float(outputs["transpiration_g_m2"])
        co2_flux_g_m2_s = float(outputs["co2_flux_g_m2_s"])
        leaf_count = int(m.remaining_leaves)

        return {
            "datetime": dt.isoformat(),
            "LAI": float(outputs["LAI"]),
            "T_canopy_C": float(outputs["T_canopy_C"]),
            "H_W_m2": float(outputs["sensible_heat_W_m2"]),
            "LE_W_m2": float(outputs["latent_heat_W_m2"]),
            "transpiration_g_m2": transpiration_g_m2,
            "transpiration_mm": transpiration_g_m2 / 1000.0,
            "condensation_g_m2": float(outputs["condensation_g_m2"]),
            "co2_flux_g_m2_s": co2_flux_g_m2_s,
            "net_assimilation_umol_m2_s": co2_flux_g_m2_s / 44.01 * 1e6,
            "gross_photosynthesis_umol_m2_s": float(gross_photosynthesis),
            "stomatal_conductance_m_s": max(0.0, float(stomatal_conductance)),
            "fractional_cover": float(outputs["fractional_cover"]),
            "converged": int(outputs["energy_balance_converged"]),
            # Echo environmental inputs for downstream aggregation/forecast
            "T_air_C": float(row["T_air_C"]),
            "PAR_umol": float(m.u_PAR),
            "SW_in_Wm2": float(m.SW_in_Wm2),
            "CO2_ppm": float(m.u_CO2),
            "RH_percent": float(row["RH_percent"]),
            "wind_speed_ms": float(m.u),
            "dt_seconds": float(outputs["dt_seconds"]),
            # Cucumber-specific
            "node_count": int(m.nodes),
            "cumulative_thermal_time": float(outputs["cumulative_thermal_time"]),
            "fruit_dry_weight_g_m2": float(outputs["fruit_dry_weight_g_m2"]),
            "fruit_fresh_weight_kg_m2": float(outputs["fruit_fresh_weight_kg_m2"]),
            "vegetative_dry_weight_g_m2": float(outputs["vegetative_dry_weight_g_m2"]),
            "total_dry_weight_g_m2": float(outputs["total_dry_weight_g_m2"]),
            "leaf_count": leaf_count,
            "pruning_threshold": int(m.pruning_threshold),
            "target_leaf_count": int(m.target_leaf_count),
            "leaf_since_prune": max(0, leaf_count - int(round(self._leaf_prune_baseline))),
        }

    def _fallback_state(
        self, row: Dict[str, Any], status: str = "failed"
    ) -> Dict[str, Any]:
        """Return safe fallback state on error."""
        previous = self._last_state or {}
        return {
            "datetime": row.get("datetime"),
            "T_air_C": finite_number(row.get("T_air_C")),
            "PAR_umol": finite_number(row.get("PAR_umol")),
            "CO2_ppm": finite_number(row.get("CO2_ppm")),
            "RH_percent": finite_number(row.get("RH_percent")),
            "wind_speed_ms": finite_number(row.get("wind_speed_ms")),
            "LAI": previous.get("LAI", 0.0),
            "T_canopy_C": finite_number(row.get("T_air_C")),
            "H_W_m2": 0.0,
            "LE_W_m2": 0.0,
            "transpiration_g_m2": 0.0,
            "transpiration_mm": 0.0,
            "co2_flux_g_m2_s": 0.0,
            "net_assimilation_umol_m2_s": 0.0,
            "gross_photosynthesis_umol_m2_s": 0.0,
            "dt_seconds": 0.0,
            "fractional_cover": previous.get("fractional_cover", 0.0),
            "converged": 0,
            "simulation_status": status,
            "source": "model_prediction",
            "data_quality": environment_quality(row),
            "node_count": previous.get("node_count", 0),
            "fruit_dry_weight_g_m2": previous.get("fruit_dry_weight_g_m2", 0.0),
            "vegetative_dry_weight_g_m2": previous.get("vegetative_dry_weight_g_m2", 0.0),
            "total_dry_weight_g_m2": previous.get("total_dry_weight_g_m2", 0.0),
            "leaf_count": int(getattr(self.model, "remaining_leaves", 0)),
            "pruning_threshold": int(getattr(self.model, "pruning_threshold", DEFAULT_PRUNING_THRESHOLD)),
            "target_leaf_count": int(getattr(self.model, "target_leaf_count", DEFAULT_TARGET_LEAF_COUNT)),
        }

    def _update_daily_cache(self, state: Dict[str, Any], dt: datetime) -> None:
        """Update daily accumulation cache."""
        current_date = dt.date()

        # Reset cache on new day
        if self._daily_cache["date"] != current_date:
            # Save previous day's data before resetting
            if self._daily_cache["date"] is not None:
                prev_growth_g_m2 = self._daily_cache.get("daily_fruit_dw_g_m2", 0)
                prev_transp_mm = self._daily_cache.get("transpiration_sum", 0) / 1000
                self._previous_day["fruit_growth_g_m2"] = prev_growth_g_m2
                self._previous_day["transpiration_mm"] = prev_transp_mm
                logger.info(
                    f"CucumberAdapter: End of day, fruit growth={prev_growth_g_m2:.2f} g/m², transp={prev_transp_mm:.2f} mm"
                )

            prev_state_fruit_dw = 0.0
            if self._last_state and "fruit_dry_weight_g_m2" in self._last_state:
                prev_state_fruit_dw = self._last_state["fruit_dry_weight_g_m2"]
            else:
                prev_state_fruit_dw = 0.0

            logger.info(
                f"CucumberAdapter: New day {current_date}, previous fruit DW={prev_state_fruit_dw:.2f} g/m²"
            )
            self._daily_cache = {
                "date": current_date,
                "transpiration_sum": 0.0,
                "fruit_dw_start_g_m2": prev_state_fruit_dw,  # Starting point for daily delta
                "daily_fruit_dw_g_m2": 0.0,
            }

        # Accumulate
        self._daily_cache["transpiration_sum"] += state["transpiration_g_m2"]
        # Also update cumulative transpiration continuously (mm)
        self._cumulative["total_transpiration_mm"] += (
            state["transpiration_g_m2"] / 1000.0
        )

        # Calculate daily growth increment
        fruit_dw_start = self._daily_cache.get("fruit_dw_start_g_m2", 0)
        self._daily_cache["daily_fruit_dw_g_m2"] = (
            state["fruit_dry_weight_g_m2"] - fruit_dw_start
        )

    def kpis(self, last_state: Dict[str, Any]) -> Dict[str, Any]:
        """Calculate KPIs for UI display.

        Returns:
            Dict with keys: node_count, LAI, daily_transpiration_mm,
                            fruit_dry_weight_g_m2, daily_fruit_growth_g_m2,
                            vegetative_dry_weight_g_m2
        """
        if last_state is None:
            last_state = self._last_state or {}

        # Daily transpiration (mm)
        daily_transp_mm = self._daily_cache.get("transpiration_sum", 0) / 1000

        # Daily fruit growth increment
        daily_fruit_dw_g_m2 = self._daily_cache.get("daily_fruit_dw_g_m2", 0)

        kpi = {
            "fruit_growth_basis": "dry_matter",
            "node_count": int(last_state.get("node_count", 0)),
            "LAI": round(last_state.get("LAI", 0), 2),
            "daily_transpiration_mm": round(daily_transp_mm, 2),
            "fruit_dry_weight_g_m2": round(
                last_state.get("fruit_dry_weight_g_m2", 0), 2
            ),
            "daily_fruit_growth_g_m2": round(
                daily_fruit_dw_g_m2, 3
            ),  # Today's fruit growth
            "vegetative_dry_weight_g_m2": round(
                last_state.get("vegetative_dry_weight_g_m2", 0), 2
            ),
            # Previous day data
            "previous_day_fruit_growth_g_m2": round(
                self._previous_day.get("fruit_growth_g_m2", 0), 3
            ),
            "previous_day_transpiration_mm": round(
                self._previous_day.get("transpiration_mm", 0), 2
            ),
            # Cumulative data
            "cumulative_transpiration_mm": round(
                self._cumulative.get("total_transpiration_mm", 0), 2
            ),
            # Leaf management data
            "leaf_count": int(last_state.get("leaf_count", 0)),
            "pruning_threshold": int(last_state.get("pruning_threshold", DEFAULT_PRUNING_THRESHOLD)),
            "target_leaf_count": int(last_state.get("target_leaf_count", DEFAULT_TARGET_LEAF_COUNT)),
            "leaf_since_prune": int(last_state.get("leaf_since_prune", 0)),
        }

        return kpi

    def mark_pruned(self) -> None:
        """Mark a manual pruning event to reset leaf baseline."""
        if self._last_state:
            current_leaves = int(
                self._last_state.get(
                    "leaf_count", getattr(self.model, "remaining_leaves", 0)
                )
            )
        else:
            current_leaves = int(getattr(self.model, "remaining_leaves", 0))

        self._leaf_prune_baseline = float(current_leaves)
        logger.info(
            f"CucumberAdapter: Manual pruning recorded at {self._leaf_prune_baseline} leaves"
        )

    # ===== Snapshot / Restore for Branch Forecasting =====

    def dump_state(self) -> Dict[str, Any]:
        """Serialize model state."""
        try:
            state = copy.deepcopy(self.model.__dict__)
            # The energy-balance diagnostics are recomputed at the next step.
            state["energy_balance_result"] = None
            state["_adapter_meta"] = {
                "model_version": MODULE_VERSION,
                "last_datetime": (
                    self._last_datetime.isoformat() if self._last_datetime else None
                ),
                "last_state": copy.deepcopy(self._last_state),
                "daily_cache": copy.deepcopy(self._daily_cache),
                "previous_day": copy.deepcopy(self._previous_day),
                "cumulative": copy.deepcopy(self._cumulative),
                "leaf_prune_baseline": self._leaf_prune_baseline,
                "area_m2": self.area_m2,
                "plant_density": self.plant_density,
                "leaf_management": self._leaf_management.copy(),
            }
            return state
        except Exception as e:
            logger.error(f"CucumberAdapter.dump_state() error: {e}")
            return {}

    def load_state(self, state: Dict[str, Any]) -> None:
        """Restore model state from a snapshot of this or the earlier model."""
        try:
            state = copy.deepcopy(state)
            meta = state.pop("_adapter_meta", None) or {}
            last_datetime = (
                _as_datetime(meta["last_datetime"]) if meta.get("last_datetime") else None
            )
            plant_density = meta.get("plant_density", self.plant_density)
            model = CucumberModel()

            if meta.get("model_version"):
                model.__dict__.update(state)
                model.start_date = _as_datetime(model.start_date)
                model.current_date = _as_date(model.current_date)
                if model._last_interval_end is not None:
                    model._last_interval_end = _as_datetime(model._last_interval_end)
                model._daily_records = {
                    _as_date(day): {**record, "date": _as_date(day)}
                    for day, record in model._daily_records.items()
                }
                if not isinstance(model.energy_balance_result, EnergyBalanceResult):
                    model.energy_balance_result = None
            else:
                # Snapshot of the earlier CucumberModel: carry over the crop state only.
                model.set_plant_density_per_m2(plant_density)
                for key in LEGACY_SNAPSHOT_KEYS:
                    if key in state:
                        setattr(model, key, state[key])
                model.start_date = _as_datetime(model.start_date)
                model.current_date = _as_date(model.current_date)
                model._last_interval_end = last_datetime

            self.model = model
            self._last_datetime = last_datetime
            self._last_state = meta.get("last_state")
            self._init_statistics()
            self._daily_cache = meta.get("daily_cache") or self._daily_cache
            if self._daily_cache["date"] is not None:
                self._daily_cache["date"] = _as_date(self._daily_cache["date"])
            self._previous_day = meta.get("previous_day") or self._previous_day
            self._cumulative = meta.get("cumulative") or self._cumulative
            self._leaf_prune_baseline = float(
                meta.get("leaf_prune_baseline", self._leaf_prune_baseline)
            )
            self.area_m2 = meta.get("area_m2", self.area_m2)
            self.plant_density = plant_density
            self._leaf_management = dict(meta.get("leaf_management") or {})

            logger.info("CucumberAdapter state restored")
        except Exception as e:
            logger.error(f"CucumberAdapter.load_state() error: {e}")

    def run_batch(self, rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Run simulation for multiple timesteps."""
        results = []
        for row in rows:
            state = self.step(row)
            results.append(state)
        return results

    def configure(self, config: Dict[str, Any]) -> None:
        """Update model configuration.

        Leaf management (pruning_threshold, target_leaf_count) applies from the
        next row and is kept through reset(). Plant density reaches the model
        only before its first interval; later it is stored on the adapter.
        """
        if "area_m2" in config:
            self.area_m2 = config["area_m2"]
        if "plant_density" in config:
            self.plant_density = config["plant_density"]
            if self.model._last_interval_end is None:
                self._apply_plant_density(self.model)
        if "pruning_threshold" in config or "target_leaf_count" in config:
            threshold = int(config.get("pruning_threshold", self.model.pruning_threshold))
            target = int(config.get("target_leaf_count", self.model.target_leaf_count))
            if target > threshold:
                raise ValueError("target_leaf_count must not exceed pruning_threshold")
            for key in ("pruning_threshold", "target_leaf_count"):
                if key in config:
                    self._leaf_management[key] = int(config[key])
            self.model.pruning_threshold = threshold
            self.model.target_leaf_count = target

        logger.info(f"CucumberAdapter configured: {config}")
