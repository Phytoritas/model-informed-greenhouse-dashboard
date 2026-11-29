"""CucumberAdapter on CucumberModel 2.0: intervals, inputs, settings and snapshots."""

from __future__ import annotations

import json
import math
from datetime import UTC, datetime, timedelta

import pytest

from model_informed_greenhouse_dashboard.backend.app.adapters.cucumber import CucumberAdapter
from model_informed_greenhouse_dashboard.backend.app.services.crop_models.cucumber_growth_model import (
    apply_cucumber_work_event,
    build_cucumber_snapshot,
)
from model_informed_greenhouse_dashboard.backend.app.services.model_runtime.model_state_store import (
    _json_safe,
)

START = datetime(2026, 4, 3, 23, 40)


def _row(minutes: int, **overrides) -> dict:
    return {
        "datetime": (START + timedelta(minutes=minutes)).isoformat(),
        "T_air_C": 22.0,
        "PAR_umol": 500.0,
        "CO2_ppm": 450.0,
        "RH_percent": 70.0,
        "wind_speed_ms": 0.3,
        "dt_seconds": 600.0,
        **overrides,
    }


def _seeded_adapter() -> CucumberAdapter:
    adapter = CucumberAdapter(area_m2=1000.0)
    model = adapter.model
    model.nodes = 18
    model.remaining_leaves = 18
    model.cumulative_thermal_time = 640.0
    model.vegetative_dw = 82.0
    model.fruit_dw = 24.0
    model.leaves_info = [{"Thermal Time": float((node - 1) * 18)} for node in range(1, 19)]
    return adapter


def test_rows_across_midnight_advance_the_model_over_each_interval() -> None:
    adapter = _seeded_adapter()
    states = [adapter.step(_row(minutes)) for minutes in (0, 10, 20, 30, 40)]

    assert [state["simulation_status"] for state in states] == ["ok"] * 5
    assert [state["dt_seconds"] for state in states] == [600.0] * 5
    assert adapter.model.start_date == START - timedelta(minutes=10)
    assert adapter.model.current_date == (START + timedelta(minutes=40)).date()
    # Without measured shortwave the model derives it from PAR (0.45 x 4.6 umol J-1).
    assert states[-1]["SW_in_Wm2"] == pytest.approx(500.0 / (0.45 * 4.6))
    assert states[-1]["PAR_umol"] == pytest.approx(500.0)
    assert states[-1]["transpiration_mm"] == pytest.approx(states[-1]["transpiration_g_m2"] / 1000.0)
    assert states[-1]["fruit_fresh_weight_kg_m2"] == pytest.approx(
        states[-1]["fruit_dry_weight_g_m2"] / 1000.0 / 0.03
    )
    assert states[-1]["gross_photosynthesis_umol_m2_s"] > 0
    assert adapter._cumulative["total_transpiration_mm"] == pytest.approx(
        sum(state["transpiration_mm"] for state in states)
    )
    json.dumps(states, allow_nan=False)


def test_measured_shortwave_radiation_takes_priority_over_par() -> None:
    adapter = _seeded_adapter()
    state = adapter.step(_row(0, SW_in_Wm2=150.0))

    assert state["simulation_status"] == "ok"
    assert state["SW_in_Wm2"] == pytest.approx(150.0)
    assert state["PAR_umol"] == pytest.approx(150.0 * 0.45 * 4.6)


def test_leaf_management_applies_before_and_after_the_first_row_and_survives_reset() -> None:
    adapter = _seeded_adapter()
    assert (adapter.model.pruning_threshold, adapter.model.target_leaf_count) == (19, 17)

    adapter.configure({"pruning_threshold": 21, "target_leaf_count": 18})
    first = adapter.step(_row(0))
    adapter.configure({"target_leaf_count": 16})
    second = adapter.step(_row(10))

    assert (first["pruning_threshold"], first["target_leaf_count"]) == (21, 18)
    assert (second["pruning_threshold"], second["target_leaf_count"]) == (21, 16)
    with pytest.raises(ValueError):
        adapter.configure({"target_leaf_count": 22})
    assert (adapter.model.pruning_threshold, adapter.model.target_leaf_count) == (21, 16)

    adapter.reset()
    assert (adapter.model.pruning_threshold, adapter.model.target_leaf_count) == (21, 16)


def test_skipped_and_unconverged_intervals_do_not_block_the_next_row(monkeypatch) -> None:
    adapter = _seeded_adapter()
    adapter.step(_row(0))
    invalid = adapter.step(_row(10, CO2_ppm=0.0))
    fruit_before = adapter.model.fruit_dw

    def no_convergence(*args, **kwargs):
        raise ArithmeticError("canopy energy balance did not converge")

    monkeypatch.setattr(adapter.model, "run_timestep_calculations", no_convergence)
    unconverged = adapter.step(_row(20))
    monkeypatch.undo()
    resumed = adapter.step(_row(30))

    assert invalid["simulation_status"] == "invalid_input"
    assert unconverged["simulation_status"] == "unconverged"
    assert unconverged["converged"] == 0
    assert unconverged["fruit_dry_weight_g_m2"] == pytest.approx(fruit_before)
    assert resumed["simulation_status"] == "ok"
    assert resumed["dt_seconds"] == 600.0


def test_saved_operator_leaf_target_takes_precedence_over_recorded_target() -> None:
    running = _seeded_adapter()
    first = running.step(_row(0, pruning_threshold=22, target_leaf_count=18))
    assert (first["pruning_threshold"], first["target_leaf_count"]) == (22, 18)
    running.configure({"target_leaf_count": 16})

    restored = CucumberAdapter()
    restored.load_state(json.loads(json.dumps(_json_safe(running.dump_state()))))
    next_row = _row(10, pruning_threshold=23, target_leaf_count=18)
    for adapter in (running, restored):
        state = adapter.step(next_row)
        assert (state["pruning_threshold"], state["target_leaf_count"]) == (23, 16)


def test_json_snapshot_round_trip_continues_like_the_running_adapter() -> None:
    running = _seeded_adapter()
    for minutes in (0, 10, 20, 30):
        running.step(_row(minutes))
    snapshot = json.loads(json.dumps(_json_safe(running.dump_state())))

    restored = CucumberAdapter(area_m2=1000.0)
    restored.load_state(snapshot)
    expected = running.step(_row(40))
    actual = restored.step(_row(40))

    for key in ("fruit_dry_weight_g_m2", "vegetative_dry_weight_g_m2", "LAI", "T_canopy_C",
                "transpiration_g_m2", "node_count", "leaf_count"):
        assert actual[key] == pytest.approx(expected[key])
    assert actual["simulation_status"] == "ok"
    assert restored.kpis(actual) == running.kpis(expected)


def test_earlier_model_snapshot_restores_its_crop_state() -> None:
    legacy_snapshot = {
        "start_date": "2026-03-01T00:00:00",
        "current_date": "2026-04-03",
        "nodes": 18,
        "remaining_leaves": 18,
        "leaves_info": [
            {"Leaf Number": node, "Date": "2026-03-10", "Thermal Time": float((node - 1) * 18)}
            for node in range(1, 19)
        ],
        "cumulative_thermal_time": 640.0,
        "thermal_time_sum": 4.0,
        "vegetative_dw": 82.0,
        "fruit_dw": 24.0,
        "pruning_threshold": 18,
        "target_leaf_count": 15,
        "fcvb_params": {"R": 8.314},
        "r_ah": 120.0,
        "_adapter_meta": {
            "last_datetime": (START - timedelta(minutes=10)).isoformat(),
            "leaf_prune_baseline": 18.0,
            "plant_density": 1.72,
        },
    }
    adapter = CucumberAdapter(area_m2=1000.0)
    adapter.load_state(legacy_snapshot)

    assert adapter.model.nodes == 18
    assert adapter.model.fruit_dw == 24.0
    assert adapter.model.start_date == datetime(2026, 3, 1)
    assert not hasattr(adapter.model, "fcvb_params")
    state = adapter.step(_row(0))
    assert state["simulation_status"] == "ok"
    assert state["dt_seconds"] == 600.0


def test_snapshot_and_leaf_removal_use_the_running_model() -> None:
    adapter = _seeded_adapter()
    adapter.step(_row(0))
    snapshot = build_cucumber_snapshot(
        adapter,
        greenhouse_id="cucumber",
        snapshot_time=datetime(2026, 4, 4, 0, 0, tzinfo=UTC),
    )
    ranks = [entry["rank"] for entry in snapshot["state"]["leaf_area_by_rank"]]

    assert ranks == list(range(1, 19))
    assert snapshot["gas_exchange"]["limiting_factor"] in {"rubisco", "electron_transport"}
    assert snapshot["gas_exchange"]["canopy_gross_assimilation_umol_m2_s"] > 0

    effect = apply_cucumber_work_event(
        adapter, {"event_type": "leaf_removal", "target_leaf_count": 16}
    )
    assert effect["applied"] is True
    assert adapter.model.remaining_leaves == 16
    assert adapter.model.f_c == pytest.approx(1.0 - math.exp(-0.8 * adapter.model.LAI))
