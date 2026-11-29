"""RTR crop bridge on the TomatoModel 2.0 and CucumberModel 2.0 adapters.

Each crop is grown by its adapter, persisted and reloaded through the model
state store, and rebuilt by the RTR context builder, which is the path the
RTR endpoints take before they evaluate control candidates.
"""

from __future__ import annotations

import copy
import math
from datetime import datetime, timedelta

import pytest

from model_informed_greenhouse_dashboard.backend.app.adapters.cucumber import CucumberAdapter
from model_informed_greenhouse_dashboard.backend.app.adapters.tomato import TomatoAdapter
from model_informed_greenhouse_dashboard.backend.app.services.crop_models.cucumber_growth_model import (
    build_cucumber_snapshot,
)
from model_informed_greenhouse_dashboard.backend.app.services.crop_models.cucumber_v2 import CucumberModel
from model_informed_greenhouse_dashboard.backend.app.services.crop_models.tomato_growth_model import (
    build_tomato_snapshot,
)
from model_informed_greenhouse_dashboard.backend.app.services.crop_models.tomato_v2 import (
    RadiationState,
    TomatoModel,
    de_koning_flowering_rate_trusses_per_day,
)
from model_informed_greenhouse_dashboard.backend.app.services.model_runtime.model_state_store import (
    ModelStateStore,
)
from model_informed_greenhouse_dashboard.backend.app.services.rtr import (
    controller_contract,
    objective_terms,
)
from model_informed_greenhouse_dashboard.backend.app.services.rtr.crop_bridge import (
    evaluate_post_control_crop_state,
)
from model_informed_greenhouse_dashboard.backend.app.services.rtr.internal_model_bridge import (
    build_internal_model_context,
)
from model_informed_greenhouse_dashboard.backend.app.services.rtr.node_target_engine import (
    predict_development_rate_day,
)
from model_informed_greenhouse_dashboard.backend.app.services.rtr_profiles import (
    DEFAULT_RTR_PROFILE_PAYLOAD,
)
from tomato_runtime_fixture import seed_tomato_adapter

SNAPSHOT_BUILDERS = {"tomato": build_tomato_snapshot, "cucumber": build_cucumber_snapshot}


def _grow_cucumber_adapter() -> CucumberAdapter:
    """Grow cucumber for five and a half days of hourly rows with a midday PAR of 900."""
    adapter = CucumberAdapter()
    start = datetime(2024, 3, 1)
    for hour in range(1, 24 * 5 + 13):
        timestamp = start + timedelta(hours=hour)
        light = max(0.0, math.sin(math.pi * (timestamp.hour - 6) / 12))
        state = adapter.step(
            {
                "datetime": timestamp,
                "T_air_C": 18.0 + 6.0 * light,
                "PAR_umol": 900.0 * light,
                "CO2_ppm": 600.0,
                "RH_percent": 75.0,
                "wind_speed_ms": 0.3,
            }
        )
    assert state["simulation_status"] == "ok"
    return adapter


def _grow_adapter(crop: str, ppfd_umol_m2_s: float = 1080.0):
    if crop == "tomato":
        return seed_tomato_adapter(ppfd_umol_m2_s=ppfd_umol_m2_s)
    return _grow_cucumber_adapter()


def _tomato_adapter_before_first_anthesis() -> TomatoAdapter:
    """Tomato after one 10 min row, ten days before its declared first anthesis."""
    adapter = TomatoAdapter()
    adapter.configure({"first_anthesis_DAT": 10.0})
    state = adapter.step(
        {
            "datetime": datetime(2026, 4, 1, 10).isoformat(),
            "dt_seconds": 600.0,
            "T_air_C": 22.0,
            "PAR_umol": 400.0,
            "CO2_ppm": 600.0,
            "RH_percent": 70.0,
            "wind_speed_ms": 0.3,
        }
    )
    assert state["simulation_status"] == "ok"
    return adapter


def _rtr_context(tmp_path, crop: str, adapter):
    store = ModelStateStore(tmp_path / "model_runtime.sqlite")
    snapshot_time = adapter._last_datetime
    record = store.persist_snapshot(
        greenhouse_id="house-a",
        crop=crop,
        snapshot_time=snapshot_time,
        adapter_name=adapter.name,
        adapter_version=adapter.version,
        normalized_snapshot=SNAPSHOT_BUILDERS[crop](
            adapter, greenhouse_id="house-a", snapshot_time=snapshot_time
        ),
        raw_adapter_state=adapter.dump_state(),
        source="test",
    )
    return build_internal_model_context(
        snapshot_record=store.load_snapshot(record["snapshot_id"]),
        crop_state=None,
        greenhouse_id="house-a",
        profiles_payload=DEFAULT_RTR_PROFILE_PAYLOAD,
    )


def _model_conditions(model) -> dict[str, float]:
    return {
        "T_air_C": model.T_a - 273.15,
        "T_leaf_C": model.T_c - 273.15,
        "RH_pct": model.RH * 100.0,
        "CO2_ppm": model.u_CO2,
        "PAR_umol_m2_s": model.u_PAR,
    }


def _evaluate(context, phase: str, env: dict[str, float]) -> dict:
    return evaluate_post_control_crop_state(
        context=context, phase=phase, post_control_state={"env": env}
    )


@pytest.mark.parametrize(
    ("crop", "model_class"), [("tomato", TomatoModel), ("cucumber", CucumberModel)]
)
def test_rtr_context_reloads_v2_model_and_reproduces_its_photosynthesis(
    tmp_path, crop, model_class
) -> None:
    context = _rtr_context(tmp_path, crop, _grow_adapter(crop))
    model = context.adapter.model
    assert isinstance(model, model_class)
    assert model.u_PAR > 0.0

    own_gross, own_conductance = model.calculate_canopy_photosynthesis(model.T_c)
    result = _evaluate(context, "day", _model_conditions(model))

    assert own_gross > 0.0
    assert result["gross_assim_umol_m2_s"] == pytest.approx(own_gross, abs=1e-6)
    assert result["stomatal_conductance_m_s"] == pytest.approx(own_conductance, abs=1e-6)
    assert result["respiration_umol_m2_s"] > 0.0


@pytest.mark.parametrize("crop", ["tomato", "cucumber"])
def test_rtr_candidate_par_drives_v2_canopy_photosynthesis(tmp_path, crop) -> None:
    context = _rtr_context(tmp_path, crop, _grow_adapter(crop))
    model = context.adapter.model
    snapshot_par = model.u_PAR
    snapshot_radiation = getattr(model, "radiation_state", None)
    conditions = _model_conditions(model)

    results = {
        par: _evaluate(context, "day", {**conditions, "PAR_umol_m2_s": par})
        for par in (0.0, 300.0, 900.0)
    }

    assert results[0.0]["gross_assim_umol_m2_s"] == 0.0
    assert 0.0 < results[300.0]["gross_assim_umol_m2_s"] < results[900.0]["gross_assim_umol_m2_s"]
    assert results[300.0]["net_assim_umol_m2_s"] < results[900.0]["net_assim_umol_m2_s"]
    # Maintenance respiration depends on temperature and organ mass only.
    assert results[300.0]["respiration_umol_m2_s"] == results[900.0]["respiration_umol_m2_s"]
    # Candidates are evaluated on a copy of the snapshot model.
    assert model.u_PAR == snapshot_par
    assert getattr(model, "radiation_state", None) == snapshot_radiation


def test_tomato_rtr_candidate_light_keeps_snapshot_diffuse_fraction(tmp_path) -> None:
    context = _rtr_context(tmp_path, "tomato", _grow_adapter("tomato"))
    model = context.adapter.model
    snapshot = model.radiation_state
    assert isinstance(snapshot, RadiationState)
    assert snapshot.direct_par_umol_m2_s > 0.0
    assert snapshot.diffuse_par_umol_m2_s > 0.0
    conditions = _model_conditions(model)

    # Half the snapshot PAR with the same direct and diffuse shares.
    halved = _evaluate(context, "day", {**conditions, "PAR_umol_m2_s": model.u_PAR / 2.0})
    reference = copy.deepcopy(model)
    reference.radiation_state = RadiationState(
        direct_par_umol_m2_s=snapshot.direct_par_umol_m2_s / 2.0,
        diffuse_par_umol_m2_s=snapshot.diffuse_par_umol_m2_s / 2.0,
        direct_sw_w_m2=snapshot.direct_sw_w_m2 / 2.0,
        diffuse_sw_w_m2=snapshot.diffuse_sw_w_m2 / 2.0,
        sine_solar_elevation=snapshot.sine_solar_elevation,
    )
    expected_gross, _ = reference.calculate_canopy_photosynthesis(reference.T_c)

    assert halved["gross_assim_umol_m2_s"] == pytest.approx(expected_gross, abs=1e-6)


def test_tomato_rtr_dark_snapshot_receives_diffuse_candidate_light(tmp_path) -> None:
    context = _rtr_context(tmp_path, "tomato", _grow_adapter("tomato", ppfd_umol_m2_s=0.0))
    model = context.adapter.model
    assert model.u_PAR == 0.0
    conditions = _model_conditions(model)

    night = _evaluate(context, "night", {**conditions, "PAR_umol_m2_s": 5.0})
    day = _evaluate(context, "day", {**conditions, "PAR_umol_m2_s": 300.0})

    assert 0.0 < night["gross_assim_umol_m2_s"] < day["gross_assim_umol_m2_s"]
    assert math.isfinite(day["net_assim_umol_m2_s"])


@pytest.mark.parametrize("crop", ["tomato", "cucumber"])
def test_rtr_screen_candidate_lowers_v2_crop_light_and_assimilation(tmp_path, crop) -> None:
    context = _rtr_context(tmp_path, crop, _grow_adapter(crop))
    optimization_inputs = controller_contract.build_service_inputs(
        {
            "crop": crop,
            "greenhouse_id": "house-a",
            "target_node_development_per_day": 0.64 if crop == "tomato" else 0.72,
            "optimization_mode": "balanced",
            "include_energy_cost": True,
            "include_labor_cost": False,
            "target_horizon": "today",
        },
        greenhouse_id="house-a",
    )
    weights = {
        key: 1.0
        for key in ("temp", "node", "carbon", "sink", "resp", "risk", "energy", "labor")
    }

    def day_phase(screen_bias_pct: float) -> dict:
        candidate = objective_terms.evaluate_rtr_candidate(
            context=context,
            optimization_inputs=optimization_inputs,
            weights=weights,
            day_min_temp_c=20.0,
            night_min_temp_c=17.0,
            screen_bias_pct=screen_bias_pct,
        )
        assert math.isfinite(candidate["objective_value"])
        assert candidate["crop_phase_trace"]["night"]["gross_assim_umol_m2_s"] >= 0.0
        return candidate["crop_phase_trace"]["day"]

    open_screen = day_phase(0.0)
    closed_screen = day_phase(60.0)

    assert closed_screen["env"]["PAR_umol_m2_s"] < open_screen["env"]["PAR_umol_m2_s"]
    assert 0.0 < closed_screen["gross_assim_umol_m2_s"] < open_screen["gross_assim_umol_m2_s"]


def _tomato_development_rate(raw_adapter_state, mean_air_temp_c: float) -> float:
    return predict_development_rate_day(
        crop="tomato", raw_adapter_state=raw_adapter_state, mean_air_temp_c=mean_air_temp_c
    )


def test_tomato_v2_development_fallback_follows_the_snapshot_anthesis_clock(tmp_path) -> None:
    context = _rtr_context(tmp_path, "tomato", _grow_adapter("tomato"))
    clock = context.adapter.model.growth.anthesis_clock
    raw_adapter_state = context.adapter.dump_state()
    assert raw_adapter_state["truss_cohorts"]
    without_active_trusses = {**raw_adapter_state, "truss_cohorts": []}

    # At the clock's trailing 24 h mean the forecast is the rate the clock runs at,
    # in node equivalents (three per truss).
    assert _tomato_development_rate(
        without_active_trusses, clock.mean_temperature_c
    ) == pytest.approx(clock.last_flowering_rate_trusses_per_day * 3.0, rel=1e-12)
    # A candidate temperature keeps the clock's crop age A and parameters.
    crop_age = 1.0 + clock.cumulative_appearance_progress
    assert crop_age > 3.0
    assert _tomato_development_rate(without_active_trusses, 18.0) == pytest.approx(
        de_koning_flowering_rate_trusses_per_day(18.0, crop_age, clock.parameters) * 3.0,
        rel=1e-12,
    )
    assert _tomato_development_rate(without_active_trusses, 0.0) == 0.0
    # Active trusses still set the rate from their fruit development stages.
    for mean_air_temp_c in (18.0, 24.0):
        assert _tomato_development_rate(raw_adapter_state, mean_air_temp_c) == (
            _tomato_development_rate(
                {"truss_cohorts": raw_adapter_state["truss_cohorts"]}, mean_air_temp_c
            )
        )


def test_tomato_v2_crop_before_first_anthesis_keeps_the_earlier_flowering_fallback(
    tmp_path,
) -> None:
    context = _rtr_context(tmp_path, "tomato", _tomato_adapter_before_first_anthesis())
    assert context.adapter.model.growth.anthesis_clock is None
    raw_adapter_state = context.adapter.dump_state()
    assert raw_adapter_state["truss_cohorts"] == []

    # TomatoModel 2.0 takes the first anthesis time from the transplant settings,
    # so before it the earlier temperature response of truss appearance applies.
    earlier_rate = max(0.0, -0.2903 + 0.1454 * math.log(20.0)) * 3.0
    assert _tomato_development_rate(raw_adapter_state, 20.0) == pytest.approx(
        earlier_rate, rel=1e-12
    )
