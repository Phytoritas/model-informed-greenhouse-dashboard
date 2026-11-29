"""Three flowering tomato trusses grown from synthetic inputs for runtime tests."""

from datetime import datetime, timedelta

from model_informed_greenhouse_dashboard.backend.app.adapters.base import (
    PPFD_PER_SHORTWAVE_W_M2,
)
from model_informed_greenhouse_dashboard.backend.app.adapters.tomato import TomatoAdapter


def seed_tomato_adapter(
    fruits_per_truss: int = 4, *, ppfd_umol_m2_s: float = 0.0, co2_ppm: float = 760.0
) -> TomatoAdapter:
    end = datetime(2026, 4, 7, 10)
    start = end - timedelta(days=17, hours=21)
    interval = timedelta(minutes=10)
    inside_shortwave = ppfd_umol_m2_s / PPFD_PER_SHORTWAVE_W_M2
    weather = {
        "T_air_C": 24.0,
        "PAR_umol": ppfd_umol_m2_s,
        "SW_in_Wm2": inside_shortwave,
        "SW_out_Wm2": inside_shortwave * 2,
        "CO2_ppm": co2_ppm,
        "RH_percent": 72.0,
        "wind_speed_ms": 0.4,
    }
    transplant = {
        "initial_leaf_dm_g_per_plant": 31.2,
        "initial_stem_dm_g_per_plant": 14.4,
        "initial_root_dm_g_per_plant": 7.2,
        "initial_mean_temperature_C": 24.0,
        "initial_buffer_g_m2": 0.0,
        "first_anthesis_DAT": 0.0,
        "shoots_per_plant": 1,
        "leaf_pruning_lai_max": 3.0,
        "latitude_deg": 35.9,
        "longitude_deg": 128.6,
        "utc_offset_hours": 9.0,
        "veg_unit_1_initial_stage": 0.8,
        "veg_unit_1_potential_scale": 1.0,
        "veg_unit_2_initial_stage": 0.5,
        "veg_unit_2_potential_scale": 1.0,
        "veg_unit_3_initial_stage": 0.2,
        "veg_unit_3_potential_scale": 1.0,
    }
    adapter = TomatoAdapter()
    adapter.configure({"n_fruits_per_truss": fruits_per_truss})
    first = adapter.step({
        **weather,
        **transplant,
        "datetime": (start + interval).isoformat(),
        "dt_seconds": interval.total_seconds(),
    })
    assert first["simulation_status"] == "ok"

    # Grow the fixture at a constant 24 °C and 9 µmol CO₂ m⁻² s⁻¹ gross assimilation.
    # Use canopy exchange for the final interval, which each test reads or forks.
    growth = adapter.model.growth
    before_sample = end - interval
    growth.advance(
        (before_sample - growth.current_time).total_seconds(),
        24.0,
        9.0,
        before_sample,
        greenhouse_air_temperature_c=24.0,
    )
    adapter._last_datetime = before_sample
    state = adapter.step({**weather, "datetime": end.isoformat()})
    assert state["simulation_status"] == "ok"
    assert adapter.model.truss_count == 3
    assert len(growth.active_fruits) == 3 * fruits_per_truss
    return adapter
