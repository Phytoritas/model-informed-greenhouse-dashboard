"""Thin tomato model wrapper for normalized snapshots and fruit-thinning events."""

from __future__ import annotations

from datetime import UTC, date, datetime, time
from typing import Any

from ...adapters.tomato import TomatoAdapter
from . import tomato_v2
from .canopy_integration import CanopyLayerResult, summarize_layer_classes

# Leaf classes of the fifteen canopy layers of tomato model 2.0, top to bottom.
LAYER_LEAF_CLASSES = ("upper",) * 5 + ("middle",) * 5 + ("bottom",) * 5


def _as_datetime(value: datetime | date | None) -> datetime:
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value)
        except ValueError:
            try:
                return datetime.combine(date.fromisoformat(value), time.min, tzinfo=UTC)
            except ValueError:
                return datetime.now(UTC)
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    if isinstance(value, date):
        return datetime.combine(value, time.min, tzinfo=UTC)
    return datetime.now(UTC)


def _serialize_truss_cohorts(adapter: TomatoAdapter) -> list[dict[str, Any]]:
    return [
        {
            "cohort_id": cohort["cohort_id"],
            "truss_id": cohort["truss_id"],
            "tdvs": round(float(cohort["tdvs"]), 6),
            "n_fruits": int(cohort["n_fruits"]),
            "growing_fruits": int(cohort["growing_fruits"]),
            "fruit_dry_matter_g_m2": round(float(cohort["fruit_dry_matter_g_m2"]), 6),
            "sink_demand_g_m2_d": round(float(cohort["sink_demand_g_m2_d"]), 6),
            "active": bool(cohort["active"]),
        }
        for cohort in adapter.truss_cohorts()
    ]


def _sink_demand(adapter: TomatoAdapter) -> float:
    """Potential growth of all growing fruits (g dry matter m-2 d-1)."""
    return sum(cohort["sink_demand_g_m2_d"] for cohort in adapter.truss_cohorts())


def _leaf_limitation(
    model: tomato_v2.TomatoModel,
    leaf_temperature_k: float,
    par: float,
    rank: float,
    net_assimilation: float,
    g_sw_m_s: float,
) -> tuple[float, str]:
    """Intercellular CO2 and the FvCB rate limiting carboxylation of one leaf.

    Ci follows from CO2 diffusion through the stomata, Ci = Ca - 1.6 A / gsw.
    The limiting rate is the smaller of the Rubisco and electron-transport
    carboxylation rates at that Ci, as selected in the model's leaf solver.
    """
    biochemistry = model.calculate_leaf_biochemistry(leaf_temperature_k, rank)
    vcmax = biochemistry["vcmax"] * model.calculate_vcmax_light_factor(par)
    electron_transport = tomato_v2.electron_transport_rate(
        par, biochemistry["jmax"], biochemistry["alpha"], biochemistry["theta"]
    )
    g_sw_mol = g_sw_m_s * model.P_air / (model.fcvb_params["R"] * leaf_temperature_k)
    c_i = float(model.u_CO2) - 1.6 * net_assimilation / g_sw_mol
    michaelis = biochemistry["kc"] * (1.0 + biochemistry["oxygen"] / biochemistry["ko"])
    rubisco_rate = vcmax / (c_i + michaelis)
    electron_transport_limited_rate = electron_transport / (
        4.0 * c_i + 8.0 * biochemistry["gamma_star"]
    )
    limiting_factor = (
        "rubisco" if rubisco_rate <= electron_transport_limited_rate else "electron_transport"
    )
    return c_i, limiting_factor


def _build_tomato_gas_exchange(adapter: TomatoAdapter) -> dict[str, Any]:
    """Canopy gas exchange of tomato model 2.0 by canopy layer.

    Each of the fifteen layers weights sunlit and shaded leaves by area, as
    in the model's canopy photosynthesis, so the canopy gross uptake equals
    the model's. Layer net uptake counts positive leaf net assimilation.
    """
    model = adapter.model
    lai = float(model.LAI)
    if lai <= 1e-9 or model.radiation_state is None:
        return {
            "canopy_gross_assimilation_umol_m2_s": 0.0,
            "canopy_net_assimilation_umol_m2_s": 0.0,
            "canopy_stomatal_conductance_m_s": 0.0,
            "canopy_transpiration_proxy": 0.0,
            "limiting_layer": None,
            "limiting_factor": None,
            "layer_classes": [],
        }

    leaf_temperature_k = float(model.T_c)
    rh_eff = min(1.0, max(0.05, float(model.RH)))
    layers: list[CanopyLayerResult] = []
    canopy_gross = 0.0
    lai_above = 0.0
    for index, (rank, area_fraction) in enumerate(
        zip(tomato_v2.TOMATO_CANOPY_REFERENCE_RANKS, tomato_v2.TOMATO_CANOPY_LAI_FRACTIONS)
    ):
        lai_layer = lai * area_fraction
        irradiance = tomato_v2.layer_irradiance(
            lai_above=lai_above,
            lai_layer=lai_layer,
            radiation=model.radiation_state,
            k_diffuse=model.k_ext,
        )
        sunlit = min(1.0, max(0.0, float(irradiance.sunlit_fraction)))
        leaves = []
        for fraction, par in (
            (sunlit, irradiance.sunlit_par_umol_m2_leaf_s),
            (1.0 - sunlit, irradiance.shaded_par_umol_m2_leaf_s),
        ):
            a_n, r_d, g_sw = model.calculate_leaf_fvcb(leaf_temperature_k, par, reference_rank=rank)
            leaves.append((fraction, max(0.0, float(par)), a_n, r_d, g_sw))

        gross = lai_layer * sum(f * max(0.0, a_n + r_d) for f, _, a_n, r_d, _ in leaves)
        g_sw_layer = lai_layer * sum(f * g_sw for f, _, _, _, g_sw in leaves)
        _, dominant_par, dominant_a_n, _, dominant_g_sw = max(leaves, key=lambda leaf: leaf[0])
        c_i, limiting_factor = _leaf_limitation(
            model, leaf_temperature_k, dominant_par, rank, dominant_a_n, dominant_g_sw
        )
        canopy_gross += gross
        layers.append(
            CanopyLayerResult(
                label=f"layer-{index + 1}",
                leaf_class=LAYER_LEAF_CLASSES[index],
                leaf_area_index=lai_layer,
                cumulative_lai_above=lai_above,
                ppfd_umol_m2_s=sum(f * par for f, par, _, _, _ in leaves),
                net_assimilation_umol_m2_s=lai_layer
                * sum(f * max(0.0, a_n) for f, _, a_n, _, _ in leaves),
                gross_assimilation_umol_m2_s=gross,
                stomatal_conductance_m_s=g_sw_layer,
                intercellular_co2_ppm=c_i,
                transpiration_proxy=max(0.0, g_sw_layer * (1.0 - rh_eff)),
                limiting_factor=limiting_factor,
                converged=True,
                guardrail_state=None,
            )
        )
        lai_above += lai_layer

    layer_classes = summarize_layer_classes(layers)
    bottleneck = min(layer_classes, key=lambda item: float(item["net_assimilation_umol_m2_s"]))
    return {
        "canopy_gross_assimilation_umol_m2_s": round(canopy_gross, 6),
        "canopy_net_assimilation_umol_m2_s": round(
            max(0.0, sum(layer.net_assimilation_umol_m2_s for layer in layers)), 6
        ),
        "canopy_stomatal_conductance_m_s": round(
            sum(layer.stomatal_conductance_m_s for layer in layers), 6
        ),
        "canopy_transpiration_proxy": round(sum(layer.transpiration_proxy for layer in layers), 6),
        "limiting_layer": str(bottleneck["leaf_class"]),
        "limiting_factor": str(bottleneck["limiting_factor"]),
        "layer_classes": layer_classes,
    }


def build_tomato_snapshot(
    adapter: TomatoAdapter,
    *,
    greenhouse_id: str,
    snapshot_time: datetime | None = None,
) -> dict[str, Any]:
    """Build a versioned normalized tomato snapshot on top of the adapter seam."""
    model = adapter.model
    last_state = adapter._last_state or {}
    snapshot_dt = snapshot_time or _as_datetime(getattr(adapter, "_last_datetime", None))
    truss_cohorts = _serialize_truss_cohorts(adapter)
    gas_exchange = _build_tomato_gas_exchange(adapter)
    # Crop age counts the intervals the crop has grown through.
    crop_age = (
        model.growth.current_time - model.simulation_start_time
        if adapter._crop_started
        else None
    )
    harvested_dry = float(model.W_fr_harvested)
    vegetative = float(model.W_lv) + float(model.W_st) + float(model.W_rt)
    fruit = float(model.W_fr)
    layer_activity = {
        entry["leaf_class"]: entry["relative_activity"]
        for entry in gas_exchange["layer_classes"]
    }

    return {
        "snapshot_version": "tomato-runtime-v1",
        "greenhouse_id": greenhouse_id,
        "crop": "tomato",
        "captured_at": snapshot_dt.isoformat(),
        "state": {
            "stage": "reproductive" if model.truss_count > 0 else "vegetative",
            "days_after_transplant": max(0, crop_age.days) if crop_age is not None else 0,
            "lai": round(float(model.LAI), 6),
            "truss_count": int(model.truss_count),
            "active_trusses": len(truss_cohorts),
            "truss_cohorts": truss_cohorts,
            "vegetative_dry_matter_g_m2": round(vegetative, 6),
            "fruit_dry_matter_g_m2": round(fruit, 6),
            "harvested_fruit_dry_matter_g_m2": round(harvested_dry, 6),
            "harvested_fruit_fresh_weight_kg_m2": round(
                harvested_dry / (1000.0 * tomato_v2.TOMATO_FRUIT_DRY_MATTER_FRACTION), 6
            ),
            # Growing fruits on the flowered trusses.
            "fruit_load": sum(cohort["growing_fruits"] for cohort in truss_cohorts),
            "crop_growth_efficiency": round(float(last_state.get("crop_efficiency", 0.0)), 6),
            "source_capacity": round(float(gas_exchange["canopy_gross_assimilation_umol_m2_s"]), 6),
            "sink_demand": round(
                sum(cohort["sink_demand_g_m2_d"] for cohort in truss_cohorts), 6
            ),
            "current_fruit_partition_ratio": round(fruit / max(1e-9, fruit + vegetative), 6),
            "upper_leaf_activity": round(float(layer_activity.get("upper", 0.0)), 6),
            "middle_leaf_activity": round(float(layer_activity.get("middle", 0.0)), 6),
            "bottom_leaf_activity": round(float(layer_activity.get("bottom", 0.0)), 6),
            "limiting_factor": gas_exchange["limiting_factor"],
        },
        "live_observation": {
            "canopy_temperature_c": round(
                float(last_state.get("T_canopy_C", float(model.T_c) - 273.15)), 6
            ),
            "transpiration_g_m2": round(float(last_state.get("transpiration_g_m2", 0.0)), 6),
            "stomatal_conductance_m_s": round(
                float(gas_exchange["canopy_stomatal_conductance_m_s"]), 6
            ),
        },
        "gas_exchange": gas_exchange,
        "supported_work_events": ["fruit_thinning"],
    }


def _event_truss_id(event: dict[str, Any]) -> int | None:
    """Native one-based truss of an event; cohort_id is the zero-based truss index."""
    cohort_id = event.get("cohort_id")
    truss_id = event.get("truss_id")
    from_cohort = None if cohort_id is None else int(cohort_id) + 1
    native = None if truss_id is None else int(truss_id)
    if from_cohort is not None and native is not None and from_cohort != native:
        raise ValueError(
            f"cohort_id {cohort_id} and truss_id {truss_id} name different tomato trusses"
        )
    return native if native is not None else from_cohort


def _thinning_target(event: dict[str, Any], previous_value: int) -> int:
    requested = event.get("target_fruits_per_truss")
    if requested is None:
        target = previous_value - int(event.get("fruits_removed_count") or 0)
    else:
        target = int(requested)
    return max(0, min(previous_value, target))


def apply_tomato_work_event(
    adapter: TomatoAdapter,
    event: dict[str, Any],
) -> dict[str, Any]:
    """Apply a canonical tomato fruit-thinning event to the adapter state.

    With a cohort_id or truss_id, the event lowers the fruit target of that
    flowered truss and removes its youngest excess fruits. Without one, it
    lowers the target of every flowered truss and of the trusses still to
    flower.
    """
    event_type = event.get("event_type")
    if event_type != "fruit_thinning":
        raise ValueError(f"Unsupported tomato work event: {event_type}")

    truss_id = _event_truss_id(event)
    sink_before = _sink_demand(adapter)
    removed_now = 0

    if truss_id is None:
        previous_value = adapter.n_fruits_per_truss
        target_value = _thinning_target(event, previous_value)
        if adapter._crop_started:
            for cohort in adapter.truss_cohorts():
                removed_now += adapter.set_truss_fruit_target(cohort["truss_id"], target_value)
            adapter.set_future_fruit_target(target_value)
        else:
            adapter.configure({"n_fruits_per_truss": target_value})
    else:
        cohort = next(
            (item for item in adapter.truss_cohorts() if item["truss_id"] == truss_id),
            None,
        )
        if cohort is None:
            raise ValueError(f"Unknown tomato cohort index: {truss_id - 1}")
        previous_value = int(cohort["n_fruits"])
        target_value = _thinning_target(event, previous_value)
        removed_now = adapter.set_truss_fruit_target(truss_id, target_value)

    sink_after = _sink_demand(adapter)
    model = adapter.model
    if adapter._last_state is not None:
        adapter._last_state.update(
            {
                "n_fruits_per_truss": adapter.n_fruits_per_truss,
                "active_trusses": len(adapter.truss_cohorts()),
                "truss_count": int(model.truss_count),
                "fruit_dry_weight_g_m2": float(model.W_fr),
                "total_dry_weight_g_m2": float(
                    model.W_lv + model.W_st + model.W_rt + model.W_fr
                ),
            }
        )

    return {
        "event_type": event_type,
        "applied": True,
        "cohort_id": None if truss_id is None else truss_id - 1,
        "truss_id": truss_id,
        "previous_fruits_per_truss": previous_value,
        "target_fruits_per_truss": target_value,
        "fruits_removed_count": previous_value - target_value,
        "growing_fruits_removed": removed_now,
        "sink_demand_before": round(sink_before, 6),
        "sink_demand_after": round(sink_after, 6),
    }
