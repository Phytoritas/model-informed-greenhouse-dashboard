"""Tomato model 2.0 behind the dashboard TomatoAdapter."""

import copy
import json
from datetime import timedelta
from pathlib import Path

import pandas as pd
import pytest

from model_informed_greenhouse_dashboard.backend.app.adapters.base import (
    IncompatibleModelSnapshot,
)
from model_informed_greenhouse_dashboard.backend.app.adapters.tomato import (
    TomatoAdapter,
    TomatoSnapshotFormatError,
)
from model_informed_greenhouse_dashboard.backend.app.services.crop_models.tomato_growth_model import (
    apply_tomato_work_event,
    build_tomato_snapshot,
)
from model_informed_greenhouse_dashboard.backend.app.services.model_runtime.model_state_store import (
    _json_safe,
)

DATA_PATH = Path(__file__).resolve().parents[1] / "data" / "Tomato_Env.CSV"


@pytest.fixture(scope="module")
def environment() -> pd.DataFrame:
    frame = pd.read_csv(DATA_PATH)
    frame["datetime"] = pd.to_datetime(frame["datetime"])
    return frame


def _rows(environment: pd.DataFrame, start: int, count: int, spacing: int = 10) -> list[dict]:
    """Rows every spacing minutes from the one-minute record, starting in daylight."""
    rows = environment.iloc[start : start + count * spacing : spacing].to_dict("records")
    return [{**row, "dt_seconds": spacing * 60.0} for row in rows]


def _round_trip(snapshot: dict) -> dict:
    return json.loads(json.dumps(_json_safe(snapshot)))


@pytest.fixture(scope="module")
def flowering_snapshot(environment: pd.DataFrame) -> dict:
    """Crop grown on three-hour means until its third truss has set all fruits."""
    means = environment.set_index("datetime").resample("3h").mean().reset_index()
    adapter = TomatoAdapter()
    for row in means.to_dict("records"):
        state = adapter.step({**row, "dt_seconds": 3 * 3600.0})
        assert state["simulation_status"] == "ok"
        trusses = adapter.model.growth.trusses
        if len(trusses) >= 3 and trusses[2]["set_complete"]:
            break
    return _round_trip(adapter.dump_state())


def _flowering_adapter(snapshot: dict) -> TomatoAdapter:
    adapter = TomatoAdapter()
    adapter.load_state(snapshot)
    return adapter


def test_step_reports_native_fresh_harvest_and_interval(environment):
    adapter = TomatoAdapter()
    states = adapter.run_batch(_rows(environment, start=9 * 60, count=6))

    state = states[-1]
    assert all(item["simulation_status"] == "ok" for item in states)
    assert state["dt_seconds"] == 600.0
    assert state["outdoor_shortwave_source"] == "not_supplied_all_diffuse"
    assert state["harvested_fruit_fresh_weight_kg_m2"] == pytest.approx(
        adapter.model.get_current_outputs()["harvested_fruit_fresh_weight_kg_m2"]
    )
    assert adapter._last_state["harvested_fruit_fresh_weight_kg_m2"] == state[
        "harvested_fruit_fresh_weight_kg_m2"
    ]
    assert state["gross_photosynthesis_umol_m2_s"] > 0
    assert state["transpiration_g_m2"] > 0
    kpis = adapter.kpis(state)
    assert {"harvest_fresh_kg_total", "daily_harvest_fresh_kg", "epsilon"} <= set(kpis)


def test_measured_outdoor_shortwave_partitions_light(environment):
    adapter = TomatoAdapter()
    rows = _rows(environment, start=11 * 60, count=2)
    rows[0]["SW_out_Wm2"] = 600.0
    rows[1]["SW_out_Wm2"] = -5.0

    measured, invalid = adapter.run_batch(rows)

    assert measured["outdoor_shortwave_source"] == "measured"
    assert invalid["outdoor_shortwave_source"] == "invalid_all_diffuse"


def test_invalid_interval_does_not_grow_the_crop(environment):
    adapter = TomatoAdapter()
    rows = _rows(environment, start=10 * 60, count=4)
    adapter.run_batch(rows[:2])
    crop_time = adapter.model.growth.current_time
    leaf = adapter.model.W_lv

    invalid = adapter.step({**rows[2], "T_air_C": float("nan")})

    assert invalid["simulation_status"] == "invalid_input"
    assert invalid["dt_seconds"] == 0.0
    assert adapter.model.growth.current_time == crop_time
    assert adapter.model.W_lv == leaf

    resumed = adapter.step(rows[3])

    assert resumed["simulation_status"] == "ok"
    assert resumed["dt_seconds"] == 600.0
    assert adapter.model.growth.current_time == crop_time + timedelta(seconds=600)
    wall_time = rows[3]["datetime"].to_pydatetime()
    assert wall_time - adapter.model.growth.current_time == timedelta(seconds=600)


def test_snapshot_json_round_trip_continues_identically(environment):
    adapter = TomatoAdapter()
    rows = _rows(environment, start=8 * 60, count=5)
    adapter.run_batch(rows[:4])
    snapshot = _round_trip(adapter.dump_state())
    stored = copy.deepcopy(snapshot)

    restored = TomatoAdapter()
    restored.load_state(snapshot)

    assert snapshot == stored
    assert restored.model.radiation_state == adapter.model.radiation_state
    assert adapter.step(dict(rows[4])) == restored.step(dict(rows[4]))


def test_unstarted_snapshot_restores_the_configured_transplant(environment):
    adapter = TomatoAdapter()
    adapter.configure({"n_fruits_per_truss": 3, "plant_density": 3.0})
    snapshot = _round_trip(adapter.dump_state())

    assert snapshot["crop_started"] is False
    assert snapshot["model_state"] is None

    restored = TomatoAdapter()
    restored.load_state(snapshot)
    state = restored.step(_rows(environment, start=12 * 60, count=1)[0])

    assert state["simulation_status"] == "ok"
    assert restored.plant_density == 3.0
    assert restored.n_fruits_per_truss == 3
    assert restored.model.growth.trusses[0]["target_n_fruits"] == 3


@pytest.mark.parametrize(
    "snapshot",
    [
        {"T_c": 293.15, "LAI": 1.2, "truss_cohorts": [], "_adapter_meta": {}},
        {"model_format": "tomato-model-2.0", "crop_started": True, "model_state": {"growth": {"__object__": "Missing", "state": {}}}},
    ],
)
def test_incompatible_snapshot_is_rejected(snapshot):
    adapter = TomatoAdapter()

    with pytest.raises(TomatoSnapshotFormatError) as error:
        adapter.load_state(snapshot)

    assert isinstance(error.value, IncompatibleModelSnapshot)
    assert adapter._crop_started is False


def test_fruit_target_configuration_before_and_after_start(environment):
    adapter = TomatoAdapter()
    adapter.configure({"fruits_per_truss": 5})
    adapter.step(_rows(environment, start=12 * 60, count=1)[0])

    assert adapter.model.growth.trusses[0]["target_n_fruits"] == 5

    adapter.configure({"n_fruits_per_truss": 3})

    assert adapter.n_fruits_per_truss == 3
    with pytest.raises(ValueError):
        adapter.configure({"n_fruits_per_truss": 0})


def test_fruits_belong_to_the_truss_that_set_them(flowering_snapshot):
    adapter = _flowering_adapter(flowering_snapshot)
    growth = adapter.model.growth

    for truss in growth.trusses:
        fruits = [f for f in growth.fruits if f.dashboard_truss_id == truss["truss_id"]]
        assert len(fruits) == truss["n_set_fruits"]


def test_cohort_zero_thinning_removes_fruit_from_the_first_truss_once(flowering_snapshot):
    adapter = _flowering_adapter(flowering_snapshot)
    first = adapter.truss_cohorts()[0]
    assert (first["cohort_id"], first["truss_id"]) == (0, 1)

    result = apply_tomato_work_event(
        adapter,
        {"event_type": "fruit_thinning", "cohort_id": 0, "target_fruits_per_truss": 3},
    )
    repeated = apply_tomato_work_event(
        adapter,
        {"event_type": "fruit_thinning", "truss_id": 1, "target_fruits_per_truss": 3},
    )

    assert (result["cohort_id"], result["truss_id"]) == (0, 1)
    assert result["growing_fruits_removed"] == 1
    assert result["sink_demand_after"] < result["sink_demand_before"]
    assert repeated["growing_fruits_removed"] == 0
    assert adapter.truss_cohorts()[0]["growing_fruits"] == 3
    with pytest.raises(ValueError):
        apply_tomato_work_event(
            adapter,
            {"event_type": "fruit_thinning", "cohort_id": 0, "truss_id": 2},
        )


def test_snapshot_gas_exchange_matches_model_canopy(flowering_snapshot):
    adapter = _flowering_adapter(flowering_snapshot)
    model = adapter.model

    snapshot = build_tomato_snapshot(adapter, greenhouse_id="tomato")

    gross, _ = model.calculate_canopy_photosynthesis(model.T_c)
    assert snapshot["gas_exchange"]["canopy_gross_assimilation_umol_m2_s"] == pytest.approx(
        gross, abs=1e-6
    )
    assert snapshot["state"]["truss_count"] == model.truss_count
    assert snapshot["state"]["fruit_load"] == sum(
        cohort["growing_fruits"] for cohort in snapshot["state"]["truss_cohorts"]
    )
