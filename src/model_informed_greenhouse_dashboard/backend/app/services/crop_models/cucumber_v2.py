# Copyright (c) 2026 Yu Hyun Moon. All rights reserved.

"""Cucumber crop model for the TRNSYS greenhouse project, version 2.0.

The model couples leaf photosynthesis, stomatal conductance, the canopy energy
balance and crop growth over the time steps of an input table. The leaf
photosynthesis functions and the canopy energy-balance solver are contained in
this file, which needs only NumPy and pandas.

Input table: one row per time step. Each row gives the mean conditions of the
interval that ends at its timestamp. Unless simulation_start_time is given to
run_simulation(), the first row sets the starting state and adds no crop time.

    datetime        YYYY-MM-DD HH:MM:SS
    T_air_C         greenhouse air temperature (degC)
    SW_in_Wm2       total indoor shortwave radiation incident above the crop
                    (W m-2 floor). Required and non-negative.
    CO2_ppm         CO2 concentration (umol mol-1)
    RH_percent      relative humidity (%)
    wind_speed_ms   air speed at the canopy (m s-1)

SW_in_Wm2 supplies the canopy energy balance. For leaf photosynthesis and
stomatal conductance, the model estimates photosynthetic photon flux density
(umol photons m-2 floor s-1) as SW_in_Wm2 x 0.45 x 4.6. The factor 0.45
is the assumed share of shortwave energy in the 400-700 nm band. The factor
4.6 umol J-1 gives the mean photon amount per joule in that band.

Further optional columns are listed in CucumberModel.load_input_data().

Dry masses and the heat, water and CO2 amounts and fluxes are per square
metre of greenhouse floor. LAI is leaf area per floor area (m2 leaf m-2
floor), node and leaf counts are per plant, and the other outputs have the
units listed in CSV_OUTPUT_UNITS. The first row can set plant density in
plant_density_per_m2. When that field is blank, zero or absent, the model
uses the density set through CucumberModel.set_plant_density_per_m2().
The default is 1.72 plants m-2. Leaf area index and the dry mass of pruned
leaves scale with plant density. Initial dry mass is 1.16 g m-2 floor at
every density.

By default, the oldest three leaves are removed in the time step in which
the plant reaches 20 leaves, leaving 17 leaves.

The crop is well watered: transpiration follows from the canopy energy
balance, stomatal conductance and the leaf boundary layer. Starting at the
specified first fruit-bearing node, the plant retains fruit at two of every
three nodes. Net dry matter allocated to fruit accumulates in the attached
fruit dry mass.

Run as a script, the model reads the CSV file given by --input, or
Cucumber_Env.csv in the working directory (see main()).

Example:
    model = CucumberModel()
    inputs = model.load_input_data("environment.csv")
    results = model.run_simulation(inputs)
"""

import math
from dataclasses import dataclass, replace
from typing import Callable, NamedTuple
from copy import deepcopy
import pandas as pd
import numpy as np
import os
import logging
from datetime import datetime, timedelta

MODULE_VERSION = "2.0"


# ============================================================================
# Leaf photosynthesis (FvCB) and stomatal coupling
# ============================================================================

# Leaf photosynthesis (Farquhar-von Caemmerer-Berry, FvCB) coupled with
# stomatal conductance for a single leaf.
#
# Temperatures are in kelvin, energies in J mol-1 and entropy in J mol-1 K-1.
# Ci, Ca, Gamma* and Kc are in umol mol-1; oxygen and Ko are given in the same
# unit as each other (mmol mol-1 in the cucumber model). The crop model sets
# the parameter values.
#
# Temperature response forms: Medlyn et al. (2002),
# doi:10.1046/j.1365-3040.2002.00891.x. Rubisco kinetic constants: Bernacchi
# et al. (2001), doi:10.1111/j.1365-3040.2001.00668.x.

R_GAS = 8.314462618
T_REF_K = 298.15

# Temperature-response coefficients of leaf photosynthesis: activation
# energy (Ha), deactivation energy (Hd) and entropy (S) for Vcmax and Jmax, the
# Q10 of dark respiration, and Gamma*, Kc and Ko at 25 C with their activation
# energies. Gamma*, Kc and Ko are those of Bernacchi et al. (2001). Ha, Hd and S
# of Vcmax and Jmax are the values in Table 1 of Qian et al. (2012),
# doi:10.1016/j.envexpbot.2012.03.014: Ha of Vcmax (91185 J mol-1) was
# estimated there from tomato temperature-response data, and the other values
# are those of Harley et al. (1992). Dark respiration uses a Q10 of 2. These
# prescribed values set the shape of the temperature response; the capacities
# at 25 C are set by leaf rank (rank_params in CucumberModel).
C3_TEMPERATURE_RESPONSE = {
    "R": 8.314,
    "V_Ha": 91185.0, "V_Hd": 202900.0, "V_S": 650.0,
    "J_Ha": 79500.0, "J_Hd": 201000.0, "J_S": 650.0,
    "Rd_Q10": 2.0,
    "gamma_star_25": 42.75, "gamma_star_Ha": 37830.0,
    "Kc_25": 404.9, "Kc_Ha": 79430.0,
    "Ko_25": 278.4, "Ko_Ha": 36380.0,
}

LIGHT_RESPONSE_400 = {
    # Light activation of Vcmax for cucumber: the sigmoid of Qian et al.
    # (2012), Eq. 5, with the slope and midpoint calibrated on cucumber leaf
    # A-Ci data in Shin et al. (2025), doi:10.1093/hr/uhaf124,
    # Supplementary Information S4. No saturation reference is set; the
    # factor is 0.41 at zero PPFD, 0.70 at 400 umol m-2 s-1 and approaches 1.0
    # at high PPFD. Shin et al. (2025) used this function to derive the fully
    # activated Vcmax at 25 C (rank_params in CucumberModel) from the
    # carboxylation rate Vc estimated from A-Ci curves at 400 umol m-2 s-1 PPFD.
    "floor_percent": 31.0, "span_percent": 69.0,
    "slope": 0.005, "midpoint_umol_m2_s": 350.0,
}


def light_activation_factor(par: float, parameters: dict | None) -> float:
    """Return a dimensionless light activation multiplier for Vcmax.

    PAR is the incident photosynthetic photon flux density (umol photons m-2
    leaf s-1); negative values are set to zero. Before any reference
    normalization, the multiplier is
    f(PAR) = [floor_percent + span_percent /
              (1 + exp(-slope (PAR - midpoint_umol_m2_s)))] / 100.
    When parameters contain reference_par_umol_m2_s, the multiplier is
    f(min(PAR, reference)) / f(reference), which equals 1 at and above the
    reference PPFD. Without parameters the multiplier is 1. Only Vcmax is
    scaled; the electron transport rate J has its own light response
    (electron_transport_rate).
    """
    if parameters is None:
        return 1.0
    floor = float(parameters["floor_percent"])
    span = float(parameters["span_percent"])
    slope = float(parameters["slope"])
    midpoint = float(parameters["midpoint_umol_m2_s"])
    if not all(math.isfinite(x) for x in (par, floor, span, slope, midpoint)):
        raise ValueError("light-response inputs must be finite")
    if min(floor, span, slope, midpoint) < 0 or floor + span > 100.0:
        raise ValueError("invalid sigmoid light-response parameters")

    def fraction(light: float) -> float:
        x = slope * (light - midpoint)
        sigmoid = 1.0 / (1.0 + math.exp(-x)) if x >= 0 else math.exp(x) / (1.0 + math.exp(x))
        return (floor + span * sigmoid) / 100.0

    light = max(0.0, float(par))
    reference = parameters.get("reference_par_umol_m2_s")
    if reference is None:
        return fraction(light)
    reference = float(reference)
    if not math.isfinite(reference) or reference <= 0 or fraction(reference) <= 0:
        raise ValueError("reference PAR and its activation fraction must be positive")
    return fraction(min(light, reference)) / fraction(reference)


def _temperature(temperature_k: float) -> float:
    value = float(temperature_k)
    if not math.isfinite(value) or not 200.0 <= value <= 400.0:
        raise ValueError("leaf temperature must be finite kelvin within [200, 400]")
    return value


def arrhenius_factor(temperature_k: float, activation_energy: float, gas_constant: float = R_GAS) -> float:
    """Arrhenius temperature multiplier, equal to 1 at 25 C; temperature in kelvin."""
    t = _temperature(temperature_k)
    if not math.isfinite(activation_energy) or activation_energy < 0 or not math.isfinite(gas_constant) or gas_constant <= 0:
        raise ValueError("invalid Arrhenius energy or gas constant")
    return math.exp(activation_energy / gas_constant * (1.0 / T_REF_K - 1.0 / t))


def peaked_arrhenius_factor(temperature_k: float, activation_energy: float,
                            deactivation_energy: float, entropy: float,
                            gas_constant: float = R_GAS) -> float:
    """Peaked (modified) Arrhenius multiplier, equal to 1 at 25 C.

    The value is computed in log space so that it does not overflow at high
    deactivation energies. Temperature is in kelvin.
    """
    t = _temperature(temperature_k)
    if not all(math.isfinite(x) for x in (activation_energy, deactivation_energy, entropy, gas_constant)):
        raise ValueError("temperature-response coefficients must be finite")
    if not 0 < activation_energy < deactivation_energy or entropy <= 0 or gas_constant <= 0:
        raise ValueError("peaked response requires 0 < Ha < Hd, S > 0 and R > 0")

    def softplus(x: float) -> float:
        return max(x, 0.0) + math.log1p(math.exp(-abs(x)))

    log_factor = activation_energy / gas_constant * (1.0 / T_REF_K - 1.0 / t)
    log_factor += softplus((entropy * T_REF_K - deactivation_energy) / (gas_constant * T_REF_K))
    log_factor -= softplus((entropy * t - deactivation_energy) / (gas_constant * t))
    return math.exp(log_factor)


def q10_factor(temperature_k: float, q10: float = 2.0) -> float:
    t = _temperature(temperature_k)
    if not math.isfinite(q10) or q10 <= 0:
        raise ValueError("Q10 must be positive and finite")
    return q10 ** ((t - T_REF_K) / 10.0)


def electron_transport_rate(par: float, jmax: float, alpha: float, theta: float) -> float:
    """Electron transport rate J (umol m-2 leaf s-1) from a non-rectangular hyperbola.

    J is the smaller root of theta J^2 - (alpha PAR + Jmax) J + alpha PAR Jmax = 0,
    where alpha is the quantum yield of electron transport and theta the
    curvature. theta = 0 gives the rectangular hyperbola.
    """
    if not all(math.isfinite(x) for x in (par, jmax, alpha, theta)):
        raise ValueError("electron transport inputs must be finite")
    if jmax < 0 or not 0 <= alpha <= 1 or not 0 <= theta <= 1:
        raise ValueError("electron transport requires Jmax >= 0 and alpha, theta in [0, 1]")
    light = alpha * max(0.0, par)
    if light == 0.0 or jmax == 0.0:
        return 0.0
    total = light + jmax
    root = math.sqrt(max(0.0, total * total - 4.0 * theta * light * jmax))
    # The root is written in rationalized form, which stays valid at theta = 0
    # and keeps its precision at low light.
    return 2.0 * light * jmax / (total + root)


class LeafExchange(NamedTuple):
    net_assimilation: float
    gsw_mol: float


def solve_leaf_exchange(*, ca: float, rh: float, vcmax: float, j: float, rd: float,
                        gamma_star: float, kc: float, ko: float, oxygen: float,
                        slope: float, intercept: float, water_factor: float = 1.0,
                        stomatal_model: str = "bwb", vpd_kpa: float | None = None) -> LeafExchange:
    """Solve leaf CO2 exchange with Ball-Berry (BWB) or Medlyn stomatal conductance.

    Ci is found by bisection as the intercellular CO2 at which FvCB net
    assimilation equals CO2 diffusion through the stomata. Stomatal conductance
    gsw is in mol H2O m-2 leaf s-1. Both stomatal models use max(A_net, 0),
    whereas CO2 diffusion uses the signed net assimilation; in darkness net
    assimilation is therefore -Rd and Ci can exceed Ca. Air relative humidity
    and Ca stand for the humidity and CO2 at the leaf surface. For the Medlyn
    model, slope and intercept are g1 (kPa^0.5) and g0, and vpd_kpa must be a
    positive vapour pressure deficit in kPa; the caller applies any lower limit
    on VPD. water_factor (0-1) multiplies the whole conductance, which is kept
    at or above 1e-9 mol m-2 s-1.
    """
    if stomatal_model not in ("bwb", "medlyn"):
        raise ValueError("stomatal_model must be 'bwb' or 'medlyn'")
    if stomatal_model == "medlyn":
        if vpd_kpa is None or not math.isfinite(vpd_kpa) or vpd_kpa <= 0:
            raise ValueError("Medlyn VPD must be finite and positive in kPa")
    values = (ca, rh, vcmax, j, rd, gamma_star, kc, ko, oxygen, slope, intercept, water_factor)
    if not all(math.isfinite(x) for x in values):
        raise ValueError("leaf gas-exchange inputs must be finite")
    if ca <= 0 or kc <= 0 or ko <= 0 or gamma_star <= 0:
        raise ValueError("CO2 and kinetic constants must be positive")
    if min(vcmax, j, rd, oxygen, slope, intercept) < 0 or not 0 <= water_factor <= 1:
        raise ValueError("capacities/conductance must be nonnegative and water factor within [0, 1]")
    rh = min(1.0, max(0.0, rh))
    g_min = max(1e-9, water_factor * intercept)
    michaelis = kc * (1.0 + oxygen / ko)

    def state(ci: float) -> tuple[float, float, float]:
        # Farquhar, von Caemmerer & Berry (1980), doi:10.1007/BF00386231.
        # The smaller of the Rubisco-limited and electron-transport-limited
        # carboxylation rates is taken before multiplying by (Ci - Gamma*).
        # Below Gamma* the photorespiratory loss then stays with the limiting
        # process, and with J = 0 in darkness gross assimilation is zero.
        gross = min(vcmax / (ci + michaelis), j / (4.0 * ci + 8.0 * gamma_star)) * (ci - gamma_star)
        net = gross - rd
        if stomatal_model == "bwb":
            # Ball, Woodrow & Berry (1987), doi:10.1007/978-94-017-0519-6_48.
            gsw = max(1e-9, water_factor * (intercept + slope * max(0.0, net) * rh / ca))
        else:
            # Medlyn et al. (2011), doi:10.1111/j.1365-2486.2010.02375.x;
            # 2012 corrigendum, doi:10.1111/j.1365-2486.2012.02790.x.
            # The factor 1.6 converts conductance to CO2 into conductance to
            # water vapour.
            if net <= 0.0 or water_factor == 0.0:
                gsw = g_min
            else:
                gsw = max(1e-9, water_factor * (
                    intercept + 1.6 * (1.0 + slope / math.sqrt(vpd_kpa)) * max(0.0, net) / ca
                ))
        residual = ca - net / (gsw / 1.6) - ci
        return residual, net, gsw

    low = 0.0
    max_photorespiratory_loss = min(vcmax * gamma_star / michaelis, j / 8.0)
    high = ca + 1.6 * (rd + max_photorespiratory_loss) / g_min
    for _ in range(80):
        ci = 0.5 * (low + high)
        residual, net, gsw = state(ci)
        if abs(residual) <= 1e-7:
            return LeafExchange(net, gsw)
        if residual > 0:
            low = ci
        else:
            high = ci
    # Evaluate the fluxes at the midpoint of the final Ci interval.
    ci = 0.5 * (low + high)
    residual, net, gsw = state(ci)
    if abs(residual) > 1e-4:
        raise ArithmeticError("leaf CO2 supply-demand solve did not converge")
    return LeafExchange(net, gsw)


# ============================================================================
# Canopy energy balance
# ============================================================================

# Canopy energy balance and heat and water-vapour exchange.
#
# The solver finds the canopy (leaf) temperature at which absorbed shortwave
# radiation plus net longwave radiation equals sensible plus latent heat.
# Sensible heat passes through the leaf boundary-layer resistance from mixed
# forced and natural convection. Transpiration follows a positive leaf-to-air
# vapour-pressure difference through the boundary-layer and stomatal
# resistances in series. Condensation follows a negative difference through
# the boundary-layer resistance of the wet leaf surface alone. The crop model
# supplies the radiation terms and the canopy stomatal conductance as functions
# of leaf temperature. Leaf exchange areas are the active leaf area index (LAI)
# multiplied by the number of exchanging leaf sides.
#
# Sign convention: all fluxes are per m2 of greenhouse floor. Positive
# sensible and latent heat leave the canopy. Net latent heat flux is the
# latent heat flux from transpiration minus that from condensation.
#
# The canopy balance uses one temperature for the canopy and exchanges
# heat and water vapour with bulk greenhouse air. Collatz et al. (1991),
# doi:10.1016/0168-1923(91)90002-8, describe coupled leaf heat and vapour
# transport.

WATER_TO_DRY_AIR_MASS_RATIO = 0.622
DRY_AIR_GAS_CONSTANT_J_KG_K = 287.05
GRAVITY_M_S2 = 9.80665


@dataclass(frozen=True)
class CoupledEnergyBalanceConfig:
    """Transfer coefficients, air properties and solver settings for one crop."""

    crop: str
    characteristic_length_m: float
    heat_exchange_sides: float
    wet_surface_fraction: float
    mixed_convection_exponent: float
    vapour_exchange_sides: float = 1.0  # Stomatal conductance uses one-sided leaf area.
    wet_exchange_sides: float = 2.0  # Condensation can occur on either leaf surface.
    air_pressure_pa: float = 101325.0
    air_specific_heat_j_kg_k: float = 1004.0
    latent_heat_j_kg: float = 2.45e6
    residual_tolerance_w_m2: float = 0.05
    temperature_tolerance_k: float = 1.0e-4
    maximum_iterations: int = 100
    temperature_span_k: float = 40.0
    minimum_temperature_k: float = 223.15
    maximum_temperature_k: float = 373.15
    bracket_scan_points: int = 161

    def __post_init__(self) -> None:
        if not self.crop:
            raise ValueError("crop must be non-empty")
        positive_values = (
            self.characteristic_length_m,
            self.heat_exchange_sides,
            self.mixed_convection_exponent,
            self.vapour_exchange_sides,
            self.wet_exchange_sides,
            self.air_pressure_pa,
            self.air_specific_heat_j_kg_k,
            self.latent_heat_j_kg,
            self.residual_tolerance_w_m2,
            self.temperature_tolerance_k,
            self.temperature_span_k,
        )
        if not all(math.isfinite(value) and value > 0.0 for value in positive_values):
            raise ValueError("energy-balance configuration values must be finite and positive")
        if not 0.0 <= self.wet_surface_fraction <= 1.0:
            raise ValueError("wet_surface_fraction must be between 0 and 1")
        if self.maximum_iterations < 1 or self.bracket_scan_points < 3:
            raise ValueError("solver iteration and scan counts are too small")
        if self.minimum_temperature_k >= self.maximum_temperature_k:
            raise ValueError("minimum temperature must be lower than maximum temperature")


@dataclass(frozen=True)
class EnergyBalanceForcing:
    """Air temperature, relative humidity, air speed and active LAI for one time step."""

    air_temperature_k: float
    relative_humidity_fraction: float
    air_speed_m_s: float
    active_lai: float

    def normalized(self) -> "EnergyBalanceForcing":
        air_temperature_k = float(self.air_temperature_k)
        if not math.isfinite(air_temperature_k) or air_temperature_k <= 0.0:
            raise ValueError("air_temperature_k must be finite and positive")
        relative_humidity_fraction = min(
            1.0,
            max(0.0, float(self.relative_humidity_fraction)),
        )
        air_speed_m_s = max(0.0, float(self.air_speed_m_s))
        active_lai = max(0.0, float(self.active_lai))
        if not all(
            math.isfinite(value)
            for value in (
                relative_humidity_fraction,
                air_speed_m_s,
                active_lai,
            )
        ):
            raise ValueError("forcing values must be finite")
        return EnergyBalanceForcing(
            air_temperature_k=air_temperature_k,
            relative_humidity_fraction=relative_humidity_fraction,
            air_speed_m_s=air_speed_m_s,
            active_lai=active_lai,
        )


@dataclass(frozen=True)
class RadiationComponents:
    """Absorbed shortwave and net longwave radiation (W m-2 floor) at one leaf temperature."""

    absorbed_shortwave_w_m2: float
    net_longwave_w_m2: float


@dataclass(frozen=True)
class MixedConvectionTransfer:
    """Leaf boundary-layer resistances (s m-1, per leaf area) and convection regime."""

    heat_resistance_s_m_leaf: float
    vapour_resistance_s_m_leaf: float
    regime_code: str


@dataclass(frozen=True)
class EnergyBalanceResult:
    """Energy-balance solution for one time step, per m2 of greenhouse floor."""

    leaf_temperature_k: float
    absorbed_shortwave_w_m2: float
    net_longwave_w_m2: float
    net_radiation_w_m2: float
    sensible_heat_w_m2: float
    transpiration_latent_heat_w_m2: float
    condensation_latent_heat_w_m2: float
    net_latent_heat_w_m2: float
    residual_w_m2: float
    iterations: int
    termination_code: str
    converged: bool
    active_lai: float
    heat_exchange_area_index: float
    vapour_exchange_area_index: float
    wet_exchange_area_index: float
    heat_boundary_resistance_s_m_leaf: float
    vapour_boundary_resistance_s_m_leaf: float
    stomatal_resistance_s_m_ground: float
    mixed_convection_regime_code: str


RadiationFunction = Callable[[float], RadiationComponents]
StomatalConductanceFunction = Callable[[float], float]


ENERGY_DIAGNOSTIC_OUTPUT_FIELDS = (
    "absorbed_shortwave_W_m2",
    "net_longwave_W_m2",
    "energy_balance_residual_W_m2",
    "energy_balance_iterations",
    "energy_balance_termination_code",
    "active_LAI_energy_balance",
    "heat_exchange_area_index",
    "vapor_exchange_area_index",
    "wet_exchange_area_index",
    "boundary_layer_heat_resistance_s_m_leaf",
    "boundary_layer_vapor_resistance_s_m_leaf",
    "stomatal_resistance_s_m_ground",
    "mixed_convection_regime_code",
)

ENERGY_DIAGNOSTIC_OUTPUT_UNITS = {
    "absorbed_shortwave_W_m2": "W m-2 floor",
    "net_longwave_W_m2": "W m-2 floor",
    "energy_balance_residual_W_m2": "W m-2 floor",
    "energy_balance_iterations": "count",
    "energy_balance_termination_code": "enum-code",
    "active_LAI_energy_balance": "m2 active leaf m-2 floor",
    "heat_exchange_area_index": "m2 heat-exchange surface m-2 floor",
    "vapor_exchange_area_index": "m2 vapour-exchange surface m-2 floor",
    "wet_exchange_area_index": "m2 wet-exchange surface m-2 floor",
    "boundary_layer_heat_resistance_s_m_leaf": "s m-1 leaf",
    "boundary_layer_vapor_resistance_s_m_leaf": "s m-1 leaf",
    "stomatal_resistance_s_m_ground": "s m-1 floor",
    "mixed_convection_regime_code": "enum-code",
}


def saturation_vapour_pressure_pa(temperature_c: float) -> float:
    """Saturation vapour pressure over liquid water (Pa), Buck equation; temperature in C."""

    temperature_c = float(temperature_c)
    exponent = (18.678 - temperature_c / 234.5) * (
        temperature_c / (257.14 + temperature_c)
    )
    return float(611.21 * math.exp(exponent))


def _air_properties(
    temperature_k: float,
    pressure_pa: float,
    specific_heat_j_kg_k: float,
) -> dict[str, float]:
    """Return dry-air kinematic viscosity, thermal conductivity, and Prandtl and Lewis numbers."""

    temperature_k = max(180.0, float(temperature_k))
    pressure_pa = max(1000.0, float(pressure_pa))
    density = pressure_pa / (DRY_AIR_GAS_CONSTANT_J_KG_K * temperature_k)
    dynamic_viscosity = (
        1.716e-5
        * (temperature_k / 273.15) ** 1.5
        * (273.15 + 111.0)
        / (temperature_k + 111.0)
    )
    kinematic_viscosity = dynamic_viscosity / density
    thermal_conductivity = 0.0241 * (temperature_k / 273.15) ** 0.90
    thermal_diffusivity = thermal_conductivity / (
        density * specific_heat_j_kg_k
    )
    vapour_diffusivity = (
        2.12e-5
        * (temperature_k / 273.15) ** 1.94
        * (101325.0 / pressure_pa)
    )
    prandtl = kinematic_viscosity / max(thermal_diffusivity, 1.0e-12)
    lewis = thermal_diffusivity / max(vapour_diffusivity, 1.0e-12)
    return {
        "kinematic_viscosity": kinematic_viscosity,
        "thermal_conductivity": thermal_conductivity,
        "prandtl": prandtl,
        "lewis": lewis,
    }


def mixed_convection_transfer(
    *,
    leaf_temperature_k: float,
    air_temperature_k: float,
    air_speed_m_s: float,
    characteristic_length_m: float,
    pressure_pa: float,
    specific_heat_j_kg_k: float,
    combination_exponent: float,
) -> MixedConvectionTransfer:
    """Return leaf boundary-layer resistances from mixed forced and natural convection.

    Forced convection uses the mean Nusselt number of a flat plate (laminar up
    to Re = 5e5, turbulent above). Natural convection uses the Churchill-Chu
    correlation for a vertical plate. The two Nusselt numbers are combined as
    (Nu_forced^n + Nu_natural^n)^(1/n), with n = combination_exponent. The
    vapour resistance is the heat resistance times Le^(2/3) (Lewis analogy).
    The regime is natural-dominant for Gr/Re^2 >= 10, forced-dominant for
    Gr/Re^2 <= 0.1, and mixed in between.

    See Yan et al. (2020), doi:10.3390/w12020517, for mixed convection and
    canopy aggregation, and Kimura et al. (2020),
    doi:10.1016/j.agrformet.2019.107773, for leaf boundary-layer conductance.
    """

    leaf_temperature_k = float(leaf_temperature_k)
    air_temperature_k = float(air_temperature_k)
    air_speed_m_s = max(0.0, float(air_speed_m_s))
    characteristic_length_m = max(1.0e-4, float(characteristic_length_m))
    combination_exponent = max(1.0, float(combination_exponent))
    film_temperature_k = max(
        180.0,
        0.5 * (leaf_temperature_k + air_temperature_k),
    )
    properties = _air_properties(
        film_temperature_k,
        pressure_pa,
        specific_heat_j_kg_k,
    )
    nu_air = properties["kinematic_viscosity"]
    prandtl = properties["prandtl"]
    reynolds = (
        air_speed_m_s * characteristic_length_m / max(nu_air, 1.0e-12)
    )
    if reynolds <= 5.0e5:
        nusselt_forced = 0.664 * math.sqrt(max(reynolds, 0.0)) * prandtl ** (1.0 / 3.0)
    else:
        nusselt_forced = max(
            0.0,
            (0.037 * reynolds**0.8 - 871.0) * prandtl ** (1.0 / 3.0),
        )

    temperature_difference_k = abs(leaf_temperature_k - air_temperature_k)
    thermal_expansion_k_inv = 1.0 / film_temperature_k
    grashof = (
        GRAVITY_M_S2
        * thermal_expansion_k_inv
        * temperature_difference_k
        * characteristic_length_m**3
        / max(nu_air**2, 1.0e-24)
    )
    rayleigh = grashof * prandtl
    if rayleigh <= 0.0:
        nusselt_natural = 1.0
    else:
        nusselt_natural = (
            0.825
            + (
                0.387
                * rayleigh ** (1.0 / 6.0)
                / (
                    1.0
                    + (0.492 / max(prandtl, 1.0e-12)) ** (9.0 / 16.0)
                )
                ** (8.0 / 27.0)
            )
        ) ** 2
        nusselt_natural = max(1.0, nusselt_natural)

    nusselt_mixed = (
        nusselt_forced**combination_exponent
        + nusselt_natural**combination_exponent
    ) ** (1.0 / combination_exponent)
    nusselt_mixed = max(1.0e-9, nusselt_mixed)
    heat_transfer_coefficient = (
        nusselt_mixed
        * properties["thermal_conductivity"]
        / characteristic_length_m
    )
    reference_density = pressure_pa / (
        DRY_AIR_GAS_CONSTANT_J_KG_K * air_temperature_k
    )
    heat_resistance = (
        reference_density
        * specific_heat_j_kg_k
        / max(heat_transfer_coefficient, 1.0e-12)
    )
    vapour_resistance = heat_resistance * properties["lewis"] ** (2.0 / 3.0)

    if reynolds <= 1.0e-12:
        regime_code = (
            "natural_dominant" if grashof > 1.0e-12 else "conductive_limit"
        )
    else:
        buoyancy_ratio = grashof / max(reynolds**2, 1.0e-24)
        if buoyancy_ratio >= 10.0:
            regime_code = "natural_dominant"
        elif buoyancy_ratio <= 0.1:
            regime_code = "forced_dominant"
        else:
            regime_code = "mixed"

    return MixedConvectionTransfer(
        heat_resistance_s_m_leaf=float(heat_resistance),
        vapour_resistance_s_m_leaf=float(vapour_resistance),
        regime_code=regime_code,
    )


def _direct_gradient_mass_fluxes(
    *,
    vapour_pressure_difference_pa: float,
    air_density_kg_m3: float,
    pressure_pa: float,
    vapour_boundary_resistance_s_m_leaf: float,
    vapour_exchange_area_index: float,
    wet_exchange_area_index: float,
    stomatal_resistance_s_m_ground: float,
) -> tuple[float, float]:
    """Return transpiration and condensation (kg m-2 floor s-1), both non-negative.

    Transpiration follows a positive leaf-to-air vapour-pressure difference
    through the canopy boundary-layer and stomatal resistances in series.
    Condensation follows a negative difference onto the wet leaf surface
    through the boundary-layer resistance alone. The model prescribes the
    wet fraction of the exposed leaf surface. Zhang et al. (2002),
    doi:10.13031/2013.7870, discuss leaf microclimate and surface wetness.
    """

    mass_gradient_factor = (
        air_density_kg_m3 * WATER_TO_DRY_AIR_MASS_RATIO / pressure_pa
    )
    transpiration_kg_m2_s = 0.0
    if vapour_pressure_difference_pa > 0.0 and vapour_exchange_area_index > 0.0:
        canopy_boundary_resistance = (
            vapour_boundary_resistance_s_m_leaf / vapour_exchange_area_index
        )
        total_resistance = (
            canopy_boundary_resistance + stomatal_resistance_s_m_ground
        )
        transpiration_kg_m2_s = (
            mass_gradient_factor
            * vapour_pressure_difference_pa
            / max(total_resistance, 1.0e-12)
        )

    condensation_kg_m2_s = 0.0
    if vapour_pressure_difference_pa < 0.0 and wet_exchange_area_index > 0.0:
        wet_boundary_resistance = (
            vapour_boundary_resistance_s_m_leaf / wet_exchange_area_index
        )
        condensation_kg_m2_s = (
            mass_gradient_factor
            * (-vapour_pressure_difference_pa)
            / max(wet_boundary_resistance, 1.0e-12)
        )

    return (
        max(0.0, float(transpiration_kg_m2_s)),
        max(0.0, float(condensation_kg_m2_s)),
    )


def evaluate_energy_balance_at_temperature(
    *,
    leaf_temperature_k: float,
    forcing: EnergyBalanceForcing,
    config: CoupledEnergyBalanceConfig,
    radiation_function: RadiationFunction,
    stomatal_conductance_function: StomatalConductanceFunction,
) -> EnergyBalanceResult:
    """Evaluate radiation, sensible heat and latent heat at one leaf temperature.

    The result holds the fluxes and the energy-balance residual at this
    temperature, with converged set to False. With no active leaf area, all
    fluxes are zero and converged is True.
    """

    forcing = forcing.normalized()
    leaf_temperature_k = float(leaf_temperature_k)
    if not math.isfinite(leaf_temperature_k) or leaf_temperature_k <= 0.0:
        raise ValueError("leaf_temperature_k must be finite and positive")

    transfer = mixed_convection_transfer(
        leaf_temperature_k=leaf_temperature_k,
        air_temperature_k=forcing.air_temperature_k,
        air_speed_m_s=forcing.air_speed_m_s,
        characteristic_length_m=config.characteristic_length_m,
        pressure_pa=config.air_pressure_pa,
        specific_heat_j_kg_k=config.air_specific_heat_j_kg_k,
        combination_exponent=config.mixed_convection_exponent,
    )
    air_density = config.air_pressure_pa / (
        DRY_AIR_GAS_CONSTANT_J_KG_K * forcing.air_temperature_k
    )

    active_lai = forcing.active_lai
    heat_exchange_area_index = active_lai * config.heat_exchange_sides
    vapour_exchange_area_index = active_lai * config.vapour_exchange_sides
    wet_exchange_area_index = (
        active_lai * config.wet_exchange_sides * config.wet_surface_fraction
    )

    if active_lai <= 1.0e-12:
        return EnergyBalanceResult(
            leaf_temperature_k=forcing.air_temperature_k,
            absorbed_shortwave_w_m2=0.0,
            net_longwave_w_m2=0.0,
            net_radiation_w_m2=0.0,
            sensible_heat_w_m2=0.0,
            transpiration_latent_heat_w_m2=0.0,
            condensation_latent_heat_w_m2=0.0,
            net_latent_heat_w_m2=0.0,
            residual_w_m2=0.0,
            iterations=0,
            termination_code="temperature_evaluation",
            converged=True,
            active_lai=0.0,
            heat_exchange_area_index=0.0,
            vapour_exchange_area_index=0.0,
            wet_exchange_area_index=0.0,
            heat_boundary_resistance_s_m_leaf=transfer.heat_resistance_s_m_leaf,
            vapour_boundary_resistance_s_m_leaf=transfer.vapour_resistance_s_m_leaf,
            stomatal_resistance_s_m_ground=1.0e12,
            mixed_convection_regime_code=transfer.regime_code,
        )

    radiation = radiation_function(leaf_temperature_k)
    radiation_values = (
        float(radiation.absorbed_shortwave_w_m2),
        float(radiation.net_longwave_w_m2),
    )
    if not all(math.isfinite(value) for value in radiation_values):
        raise ValueError("radiation components must be finite")

    sensible_heat_w_m2 = 0.0
    if heat_exchange_area_index > 0.0:
        heat_canopy_resistance = (
            transfer.heat_resistance_s_m_leaf / heat_exchange_area_index
        )
        sensible_heat_w_m2 = (
            air_density
            * config.air_specific_heat_j_kg_k
            * (leaf_temperature_k - forcing.air_temperature_k)
            / max(heat_canopy_resistance, 1.0e-12)
        )

    stomatal_conductance_m_s_ground = float(stomatal_conductance_function(leaf_temperature_k))
    if not math.isfinite(stomatal_conductance_m_s_ground):
        raise ValueError("stomatal conductance must be finite")
    stomatal_conductance_m_s_ground = max(
        0.0,
        stomatal_conductance_m_s_ground,
    )
    stomatal_resistance_s_m_ground = (
        1.0 / stomatal_conductance_m_s_ground
        if stomatal_conductance_m_s_ground > 1.0e-12
        else 1.0e12
    )

    air_temperature_c = forcing.air_temperature_k - 273.15
    leaf_temperature_c = leaf_temperature_k - 273.15
    air_vapour_pressure_pa = (
        saturation_vapour_pressure_pa(air_temperature_c) * forcing.relative_humidity_fraction
    )
    leaf_saturation_vapour_pressure_pa = saturation_vapour_pressure_pa(
        leaf_temperature_c
    )
    vapour_pressure_difference_pa = (
        leaf_saturation_vapour_pressure_pa - air_vapour_pressure_pa
    )
    transpiration_kg_m2_s, condensation_kg_m2_s = (
        _direct_gradient_mass_fluxes(
            vapour_pressure_difference_pa=vapour_pressure_difference_pa,
            air_density_kg_m3=air_density,
            pressure_pa=config.air_pressure_pa,
            vapour_boundary_resistance_s_m_leaf=(
                transfer.vapour_resistance_s_m_leaf
            ),
            vapour_exchange_area_index=vapour_exchange_area_index,
            wet_exchange_area_index=wet_exchange_area_index,
            stomatal_resistance_s_m_ground=stomatal_resistance_s_m_ground,
        )
    )
    transpiration_latent_heat_w_m2 = (
        config.latent_heat_j_kg * transpiration_kg_m2_s
    )
    condensation_latent_heat_w_m2 = (
        config.latent_heat_j_kg * condensation_kg_m2_s
    )
    net_latent_heat_w_m2 = (
        transpiration_latent_heat_w_m2 - condensation_latent_heat_w_m2
    )
    net_radiation_w_m2 = float(sum(radiation_values))
    residual_w_m2 = (
        net_radiation_w_m2 - sensible_heat_w_m2 - net_latent_heat_w_m2
    )

    return EnergyBalanceResult(
        leaf_temperature_k=leaf_temperature_k,
        absorbed_shortwave_w_m2=radiation_values[0],
        net_longwave_w_m2=radiation_values[1],
        net_radiation_w_m2=net_radiation_w_m2,
        sensible_heat_w_m2=float(sensible_heat_w_m2),
        transpiration_latent_heat_w_m2=float(
            transpiration_latent_heat_w_m2
        ),
        condensation_latent_heat_w_m2=float(
            condensation_latent_heat_w_m2
        ),
        net_latent_heat_w_m2=float(net_latent_heat_w_m2),
        residual_w_m2=float(residual_w_m2),
        iterations=0,
        termination_code="temperature_evaluation",
        converged=False,
        active_lai=active_lai,
        heat_exchange_area_index=float(heat_exchange_area_index),
        vapour_exchange_area_index=float(vapour_exchange_area_index),
        wet_exchange_area_index=float(wet_exchange_area_index),
        heat_boundary_resistance_s_m_leaf=(
            transfer.heat_resistance_s_m_leaf
        ),
        vapour_boundary_resistance_s_m_leaf=(
            transfer.vapour_resistance_s_m_leaf
        ),
        stomatal_resistance_s_m_ground=float(
            stomatal_resistance_s_m_ground
        ),
        mixed_convection_regime_code=transfer.regime_code,
    )


def _solve_single(
    *,
    forcing: EnergyBalanceForcing,
    config: CoupledEnergyBalanceConfig,
    radiation_function: RadiationFunction,
    stomatal_conductance_function: StomatalConductanceFunction,
) -> EnergyBalanceResult:
    forcing = forcing.normalized()
    if forcing.active_lai <= 1.0e-12:
        result = evaluate_energy_balance_at_temperature(
            leaf_temperature_k=forcing.air_temperature_k,
            forcing=forcing,
            config=config,
            radiation_function=radiation_function,
            stomatal_conductance_function=stomatal_conductance_function,
        )
        return replace(
            result,
            iterations=0,
            termination_code="no_active_canopy",
            converged=True,
        )

    lower_temperature_k = max(
        config.minimum_temperature_k,
        forcing.air_temperature_k - config.temperature_span_k,
    )
    upper_temperature_k = min(
        config.maximum_temperature_k,
        forcing.air_temperature_k + config.temperature_span_k,
    )

    def evaluate(temperature_k: float) -> EnergyBalanceResult:
        return evaluate_energy_balance_at_temperature(
            leaf_temperature_k=temperature_k,
            forcing=forcing,
            config=config,
            radiation_function=radiation_function,
            stomatal_conductance_function=stomatal_conductance_function,
        )

    return _solve_temperature_interval(
        evaluate=evaluate, config=config, lower_temperature_k=lower_temperature_k,
        upper_temperature_k=upper_temperature_k,
    )


def _solve_temperature_interval(
    *,
    evaluate: Callable[[float], EnergyBalanceResult],
    config: CoupledEnergyBalanceConfig,
    lower_temperature_k: float,
    upper_temperature_k: float,
) -> EnergyBalanceResult:
    """Find the leaf temperature where the residual is zero, by bracket scan and bisection.

    If the residuals at the two interval ends have the same sign, the interval
    is scanned at config.bracket_scan_points equally spaced temperatures for a
    sign change. The bracket is then bisected until the residual or temperature
    interval falls within tolerance. When no solution is found, the result
    with the smallest residual is returned with converged=False. Errors raised
    by evaluate end the solve.
    """
    lower_result = evaluate(lower_temperature_k)
    upper_result = evaluate(upper_temperature_k)
    if abs(lower_result.residual_w_m2) <= config.residual_tolerance_w_m2:
        return replace(
            lower_result,
            iterations=0,
            termination_code="lower_endpoint_root",
            converged=True,
        )
    if abs(upper_result.residual_w_m2) <= config.residual_tolerance_w_m2:
        return replace(
            upper_result,
            iterations=0,
            termination_code="upper_endpoint_root",
            converged=True,
        )

    best_result = (
        lower_result
        if abs(lower_result.residual_w_m2) <= abs(upper_result.residual_w_m2)
        else upper_result
    )
    lower = lower_temperature_k
    upper = upper_temperature_k
    lower_residual = lower_result.residual_w_m2
    bracket_scan_iterations = 0

    if lower_result.residual_w_m2 * upper_result.residual_w_m2 > 0.0:
        previous_temperature_k = lower_temperature_k
        previous_result = lower_result
        bracket_found = False
        for index in range(1, config.bracket_scan_points):
            bracket_scan_iterations = index
            fraction = index / (config.bracket_scan_points - 1)
            candidate_temperature_k = (
                lower_temperature_k
                + fraction * (upper_temperature_k - lower_temperature_k)
            )
            candidate_result = evaluate(candidate_temperature_k)
            if abs(candidate_result.residual_w_m2) < abs(
                best_result.residual_w_m2
            ):
                best_result = candidate_result
            if (
                abs(candidate_result.residual_w_m2)
                <= config.residual_tolerance_w_m2
            ):
                return replace(
                    candidate_result,
                    iterations=index,
                    termination_code="grid_residual_tolerance",
                    converged=True,
                )
            if (
                previous_result.residual_w_m2
                * candidate_result.residual_w_m2
                < 0.0
            ):
                lower = previous_temperature_k
                upper = candidate_temperature_k
                lower_residual = previous_result.residual_w_m2
                bracket_found = True
                break
            previous_temperature_k = candidate_temperature_k
            previous_result = candidate_result
        if not bracket_found:
            return replace(
                best_result,
                iterations=bracket_scan_iterations,
                termination_code="root_not_bracketed",
                converged=False,
            )

    for iteration in range(1, config.maximum_iterations + 1):
        midpoint = 0.5 * (lower + upper)
        midpoint_result = evaluate(midpoint)
        if abs(midpoint_result.residual_w_m2) < abs(
            best_result.residual_w_m2
        ):
            best_result = midpoint_result
        if (
            abs(midpoint_result.residual_w_m2)
            <= config.residual_tolerance_w_m2
        ):
            return replace(
                midpoint_result,
                iterations=bracket_scan_iterations + iteration,
                termination_code="bisection_residual_tolerance",
                converged=True,
            )
        if abs(upper - lower) <= config.temperature_tolerance_k:
            residual_within_tolerance = (
                abs(best_result.residual_w_m2)
                <= config.residual_tolerance_w_m2
            )
            return replace(
                best_result,
                iterations=bracket_scan_iterations + iteration,
                termination_code=(
                    "bisection_temperature_tolerance"
                    if residual_within_tolerance
                    else "temperature_tolerance_without_residual_closure"
                ),
                converged=residual_within_tolerance,
            )
        if lower_residual * midpoint_result.residual_w_m2 <= 0.0:
            upper = midpoint
        else:
            lower = midpoint
            lower_residual = midpoint_result.residual_w_m2

    return replace(
        best_result,
        iterations=bracket_scan_iterations + config.maximum_iterations,
        termination_code="maximum_iterations_reached",
        converged=False,
    )


def _failure_result(
    forcing: EnergyBalanceForcing,
    termination_code: str,
) -> EnergyBalanceResult:
    """Return the result of a failed solve with the given termination code.

    Fluxes, resistances and the residual are NaN; the leaf temperature is the
    air temperature.
    """

    air_temperature_k = float(forcing.air_temperature_k)
    active_lai = max(0.0, float(forcing.active_lai))
    return EnergyBalanceResult(
        leaf_temperature_k=air_temperature_k,
        absorbed_shortwave_w_m2=math.nan,
        net_longwave_w_m2=math.nan,
        net_radiation_w_m2=math.nan,
        sensible_heat_w_m2=math.nan,
        transpiration_latent_heat_w_m2=math.nan,
        condensation_latent_heat_w_m2=math.nan,
        net_latent_heat_w_m2=math.nan,
        residual_w_m2=math.nan,
        iterations=0,
        termination_code=termination_code,
        converged=False,
        active_lai=active_lai,
        heat_exchange_area_index=math.nan,
        vapour_exchange_area_index=math.nan,
        wet_exchange_area_index=math.nan,
        heat_boundary_resistance_s_m_leaf=math.nan,
        vapour_boundary_resistance_s_m_leaf=math.nan,
        stomatal_resistance_s_m_ground=math.nan,
        mixed_convection_regime_code="not_evaluated",
    )


def solve_coupled_energy_balance(
    *,
    forcing: EnergyBalanceForcing,
    config: CoupledEnergyBalanceConfig,
    radiation_function: RadiationFunction,
    stomatal_conductance_function: StomatalConductanceFunction,
) -> EnergyBalanceResult:
    """Solve the canopy energy balance for one time step.

    When a calculation raises an exception, return NaN fluxes and the
    termination code 'solver_exception'.
    """

    try:
        forcing = forcing.normalized()
        return _solve_single(
            forcing=forcing,
            config=config,
            radiation_function=radiation_function,
            stomatal_conductance_function=stomatal_conductance_function,
        )
    except Exception:
        return _failure_result(forcing, "solver_exception")


def energy_result_to_output_record(
    result: EnergyBalanceResult,
) -> dict[str, object]:
    """Return the energy-balance diagnostic output columns of one result."""

    return {
        "absorbed_shortwave_W_m2": result.absorbed_shortwave_w_m2,
        "net_longwave_W_m2": result.net_longwave_w_m2,
        "energy_balance_residual_W_m2": result.residual_w_m2,
        "energy_balance_iterations": int(result.iterations),
        "energy_balance_termination_code": result.termination_code,
        "active_LAI_energy_balance": result.active_lai,
        "heat_exchange_area_index": result.heat_exchange_area_index,
        "vapor_exchange_area_index": result.vapour_exchange_area_index,
        "wet_exchange_area_index": result.wet_exchange_area_index,
        "boundary_layer_heat_resistance_s_m_leaf": (
            result.heat_boundary_resistance_s_m_leaf
        ),
        "boundary_layer_vapor_resistance_s_m_leaf": (
            result.vapour_boundary_resistance_s_m_leaf
        ),
        "stomatal_resistance_s_m_ground": (
            result.stomatal_resistance_s_m_ground
        ),
        "mixed_convection_regime_code": (
            result.mixed_convection_regime_code
        ),
    }


def energy_diagnostic_error_record(reason_code: str) -> dict[str, object]:
    """Return the energy-balance diagnostic output columns for a failed time step."""

    record: dict[str, object] = {
        field: math.nan for field in ENERGY_DIAGNOSTIC_OUTPUT_FIELDS
    }
    record.update(
        {
            "energy_balance_iterations": 0,
            "energy_balance_termination_code": str(reason_code),
            "mixed_convection_regime_code": "not_evaluated",
        }
    )
    return record


# ============================================================================
# Cucumber crop model
# ============================================================================

# Greenhouse cucumber growth and canopy energy balance.
#
# Leaf photosynthesis is computed for each leaf with FvCB parameters that
# depend on leaf rank, counted from the top of the canopy. New leaves (nodes)
# appear as thermal time accumulates, the area of each leaf follows a Gompertz
# function of its thermal age, and dry matter is divided between vegetative
# organs and fruits. After each node appears, the oldest leaves are pruned
# if the leaf count exceeds the pruning threshold. The dry-matter allocation
# phase is set at the start of each calendar day from the supplied first
# anthesis day, or from the
# node count when that day is unspecified. The configured first fruit-bearing
# node sets where fruits are retained. Canopy temperature and the heat and
# water-vapour fluxes come from the energy balance.
#
# The crop model follows Shin et al. (2025) for the semi-forcing crop: leaf
# photosynthesis with light activation of Rubisco (Supplementary Information
# S4) and the temperature responses of Kc, Ko, Gamma*, Vcmax, Jmax and Rd,
# Ball-Berry stomatal conductance, node appearance, Gompertz leaf expansion,
# light extinction through the leaf ranks, the specific leaf area of pruned
# leaves and the assimilate requirement for dry matter.
# Leaf photosynthesis and maintenance respiration use the canopy temperature
# solved by the energy balance above; thermal time and the fruit share of dry
# matter use air temperature. Fruit retained on the plants contributes to
# maintenance respiration.
#
# Reference:
# Shin, H. R., Moon, Y. H., Sim, H. S., Lee, T. Y., Jung, S. B., Kim, Y. J.,
# Kim, N. K., Lee, J., Kim, T. H., Ban, S., and Kim, S. K. (2025).
# "Simulation of dry matter partitioning in cucumber fruits: reflecting gas
# exchange characteristics based on leaf position and cropping type."
# Horticulture Research, 12(8), uhaf124. https://doi.org/10.1093/hr/uhaf124

# Logging: messages go to the caller's logging configuration; this module adds
# only a null handler.
try:
    thisModule = os.path.splitext(os.path.basename(__file__))[0]
except NameError:
    thisModule = "CucumberModel"

logger = logging.getLogger(thisModule)
logger.setLevel(logging.INFO)
if not logger.handlers:
    handler = logging.NullHandler()
    logger.addHandler(handler)
    logger.propagate = True


CSV_INPUT_FIELDS = (
    "datetime",
    "T_air_C",
    "SW_in_Wm2",
    "CO2_ppm",
    "RH_percent",
    "wind_speed_ms",
    "T_rad_C",
    "pruning_threshold",
    "target_leaf_count",
    "reproductive_node_threshold",
    "first_anthesis_DAT",
    "plant_density_per_m2",
)
CSV_REQUIRED_INPUT_FIELDS = CSV_INPUT_FIELDS[:6]
CSV_OPTIONAL_INPUT_DEFAULTS = {
    "T_rad_C": np.nan,
    "pruning_threshold": 19,
    "target_leaf_count": 17,
    "reproductive_node_threshold": 15,
    "first_anthesis_DAT": -1,
    "plant_density_per_m2": np.nan,
}

CUCUMBER_FRUIT_DRY_MATTER_FRACTION = 0.03

CROP_OUTPUT_FIELDS = (
    "datetime",
    "dt_seconds",
    "LAI",
    "T_canopy_C",
    "total_dry_weight_g_m2",
    "sensible_heat_W_m2",
    "latent_heat_W_m2",
    "LE_W_m2_raw",
    "evaporation_W_m2",
    "condensation_W_m2",
    "transpiration_g_m2",
    "condensation_g_m2",
    "energy_balance_converged",
    "node_count",
    "remaining_leaves",
    "fruit_dry_weight_g_m2",
    "vegetative_dry_weight_g_m2",
    "co2_flux_g_m2_s",
    "transpiration_rate_g_m2_s",
    "fractional_cover",
    "SLA_m2_g",
    "thermal_time_sum",
    "cumulative_thermal_time",
    "net_radiation_W_m2",
    "error",
    "fruit_fresh_weight_kg_m2",
)
CSV_OUTPUT_FIELDS = CROP_OUTPUT_FIELDS + ENERGY_DIAGNOSTIC_OUTPUT_FIELDS
CSV_OUTPUT_UNITS = {
    "datetime": "YYYY-MM-DD HH:MM:SS",
    "dt_seconds": "s",
    "LAI": "m2 leaf m-2 floor",
    "T_canopy_C": "degC",
    "total_dry_weight_g_m2": "g DW m-2 floor",
    "sensible_heat_W_m2": "W m-2 floor",
    "latent_heat_W_m2": "W m-2 floor",
    "LE_W_m2_raw": "W m-2 floor",
    "evaporation_W_m2": "W m-2 floor",
    "condensation_W_m2": "W m-2 floor",
    "transpiration_g_m2": "g H2O m-2 floor",
    "condensation_g_m2": "g H2O m-2 floor",
    "energy_balance_converged": "0-or-1",
    "node_count": "count",
    "remaining_leaves": "count",
    "fruit_dry_weight_g_m2": "g DW m-2 floor",
    "vegetative_dry_weight_g_m2": "g DW m-2 floor",
    "co2_flux_g_m2_s": "g CO2 m-2 floor s-1",
    "transpiration_rate_g_m2_s": "g H2O m-2 floor s-1",
    "fractional_cover": "fraction",
    "SLA_m2_g": "m2 leaf g-1 DW",
    "thermal_time_sum": "degC d",
    "cumulative_thermal_time": "degC d",
    "net_radiation_W_m2": "W m-2 floor",
    "error": "boolean",
    "fruit_fresh_weight_kg_m2": "kg FW m-2 floor",
}
CSV_OUTPUT_UNITS.update(ENERGY_DIAGNOSTIC_OUTPUT_UNITS)

MODEL_CROP = "cucumber"
ENERGY_BALANCE_CONFIG = CoupledEnergyBalanceConfig(
    crop=MODEL_CROP,
    # Characteristic length based on cucumber leaf dimensions in Yan et al. (2020),
    # doi:10.3390/w12020517.
    characteristic_length_m=0.15,
    # Upper and lower leaf surfaces exchange sensible heat.
    heat_exchange_sides=2.0,
    # Fraction of exposed leaf surface treated as wet.
    wet_surface_fraction=0.50,
    # Exponent in the power sum of forced and natural convection Nusselt numbers.
    mixed_convection_exponent=3.0,
)


def _validate_environment_row(row):
    """Validate one input row and convert its supplied climate values to floats.

    Required climate values must be finite and within their physical range.
    The optional T_rad_C is checked when supplied. The model uses air
    temperature when T_rad_C is absent. A direct input row may supply
    PAR_umol when SW_in_Wm2 is absent.
    """
    values = dict(row)
    attrs = getattr(row, "attrs", None) or {}
    tabular = "explicit_input_fields" in attrs
    declared = set(attrs["explicit_input_fields"]) if tabular else set(row.keys())
    radiation_field = (
        "PAR_umol" if "SW_in_Wm2" not in values and "PAR_umol" in values else "SW_in_Wm2"
    )
    bounds = {"T_air_C": (-50., 100.), radiation_field: (0., None),
              "CO2_ppm": (0., None), "RH_percent": (0., 100.),
              "wind_speed_ms": (0., None)}
    for key, (lower, upper) in bounds.items():
        try:
            value = float(values[key])
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"{key} must be a finite climate input") from exc
        if (not math.isfinite(value) or value < lower
                or (upper is not None and value > upper)
                or (key == "CO2_ppm" and value == 0)):
            raise ValueError(f"{key} is outside its physical/supported domain")
        values[key] = value
    if "T_rad_C" not in declared:
        values.pop("T_rad_C", None)
        return values
    try:
        radiative_temperature = float(values["T_rad_C"])
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError("supplied T_rad_C must be finite") from exc
    if tabular and math.isnan(radiative_temperature):
        values.pop("T_rad_C", None)
        return values
    if not math.isfinite(radiative_temperature) or not -50. <= radiative_temperature <= 100.:
        raise ValueError("supplied T_rad_C is outside its physical/supported domain")
    values["T_rad_C"] = radiative_temperature
    return values


def _normalize_csv_output_record(record, missing_value):
    """Return an output row with the standard output columns in standard order.

    Columns missing from record get missing_value.
    """

    return {field: record.get(field, missing_value) for field in CSV_OUTPUT_FIELDS}


def _normalize_csv_input_frame(input_df):
    """Return the input table with the standard input columns in standard order.

    Absent optional columns get their default values. The table attribute
    explicit_input_fields records which columns the caller supplied.
    """

    source_attrs = getattr(input_df, "attrs", {})
    explicit_input_fields = source_attrs.get("explicit_input_fields")
    df = pd.DataFrame(input_df).copy()
    if explicit_input_fields is None:
        explicit_input_fields = tuple(df.columns)
    required_columns = list(CSV_REQUIRED_INPUT_FIELDS)
    missing_columns = [col for col in required_columns if col not in df.columns]
    if missing_columns:
        raise ValueError(f"Missing required columns: {missing_columns}")

    df["datetime"] = pd.to_datetime(df["datetime"])
    for column, default in CSV_OPTIONAL_INPUT_DEFAULTS.items():
        if column not in df.columns:
            df[column] = default
    for column in CSV_INPUT_FIELDS:
        if column != "datetime":
            df[column] = pd.to_numeric(df[column], errors="raise")
    normalized = df.loc[:, list(CSV_INPUT_FIELDS)]
    normalized.attrs["explicit_input_fields"] = tuple(
        field for field in CSV_INPUT_FIELDS if field in set(explicit_input_fields)
    )
    return normalized


def check_and_clip_value(value, min_val, max_val, default_val=0):
    """Clip a finite numeric value to [min_val, max_val]; otherwise return default_val unchanged."""
    try:
        if isinstance(value, np.ndarray):
            value = value.item() if value.size == 1 else value.flat[0]
        value_f = float(value)
    except Exception:
        value_f = float("nan")

    if not np.isfinite(value_f):
        logger.warning(f"Invalid value detected: {value}. Using default: {default_val}")
        return default_val

    return float(np.clip(value_f, min_val, max_val))


def gompertz_growth(t, a, b, c):
    """Return the area of one leaf (cm2) at thermal age t (degree-days).

    Gompertz function: a exp(-exp(-(t - b) / c)).
    """
    if c == 0:
        return 0
    return a * np.exp(-np.exp(-(t - b) / c))


class CucumberModel:
    PAR_FRACTION_OF_SW = 0.45  # Fraction of shortwave energy in the 400-700 nm band
    W_TO_UMOL_CONVERSION = 4.6  # umol photons per joule in the 400-700 nm band

    def __init__(self, fixed_lai: float = None):
        """Set the cucumber model parameters and the initial crop state.

        Args:
            fixed_lai: LAI (m2 leaf / m2 floor) to use instead of the LAI
                computed from leaf areas. Leaf-rank photosynthesis divides this
                LAI among the leaves in proportion to their computed areas.
        """
        logger.info("Initializing CucumberModel")
        self.fixed_lai = fixed_lai

        # ------------------------------------------------------------------
        # Area and unit conventions
        # ------------------------------------------------------------------
        # Dry masses and the heat, water and CO2 pools and fluxes are per
        # greenhouse floor area [per m2-floor]. Leaf areas from gompertz_growth
        # and node and leaf counts are per plant, with one shoot per plant.
        #
        # Density:
        #   plant_density_per_m2 [plants / m2-floor]
        #
        # Per-plant (examples):
        #   leaf_area_cm2_* [cm2 leaf / plant] (from gompertz_growth)
        #
        # Per-floor (exported pools/fluxes; examples):
        #   LAI [m2 leaf / m2-floor], vegetative_dw [g DW / m2-floor],
        #   fruit_dw [g DW / m2-floor], H/LE [W / m2-floor],
        #   transpiration_g_m2 [g H2O / m2-floor], co2_flux_g_m2_s [g CO2 / m2-floor / s]

        # Growth parameters. The node thresholds, Gompertz parameters and SLA
        # are those of Shin et al. (2025) for the semi-forcing crop.
        # initial_nodes: number of leaves (nodes) at the start.
        # threshold_before / threshold_after: thermal time (degree-days above
        #   10 C) per new node before and after the reproductive phase starts.
        #   The switch uses elapsed calendar days if first_anthesis_DAT is
        #   supplied, and reproductive_node_threshold otherwise. The phase
        #   used for dry-matter partitioning is fixed for each calendar day.
        # gompertz_a, _b, _c: leaf-area function of gompertz_growth (cm2,
        #   degree-days, degree-days).
        # partitioning_fruit_before: share of dry matter to fruit before the
        #   reproductive phase.
        # pruning_threshold / target_leaf_count: when the plant carries more
        #   leaves than pruning_threshold, the oldest are removed down to
        #   target_leaf_count.
        self.initial_nodes = 3
        self.threshold_before = 26.3
        self.threshold_after = 15.6
        self.reproductive_node_threshold = 15
        self.SLA = 0.025  # [m2 leaf / gDW]; converts pruned leaf area to dry mass
        self.plant_density_per_m2 = 1.72
        self._plant_density_before_forcing = None
        self.gompertz_a, self.gompertz_b, self.gompertz_c = 582.06, 45.33, 45.31
        # leaf_area_conversion_factor converts [cm2 leaf / plant] -> [m2 leaf / m2-floor] (LAI)
        # = plant_density_per_m2 [plant/m2-floor] / 10000 [cm2/m2]
        self.leaf_area_conversion_factor = self.plant_density_per_m2 / 10000
        self.partitioning_fruit_before = 0.0
        self.pruning_threshold = CSV_OPTIONAL_INPUT_DEFAULTS["pruning_threshold"]
        self.target_leaf_count = CSV_OPTIONAL_INPUT_DEFAULTS["target_leaf_count"]

        # Energy-balance constants
        self.lambda_v = 2.45e6  # Latent heat used to report water amounts (J kg^-1)
        self.sigma = 5.67e-8  # Stefan-Boltzmann constant (W m-2 K-4)
        self.alpha_c = 0.15  # Canopy albedo for shortwave radiation
        self.emissivity_c = 0.98  # Canopy emissivity for longwave radiation
        self.emissivity_cover = 0.84  # Greenhouse cover emissivity, typical of single-layer glass
        self.P_air = 101325.0  # Air pressure (Pa)

        # Leaf photosynthesis parameters. ball_berry_m is the dimensionless
        # slope and ball_berry_b the intercept (mol H2O m-2 leaf s-1) of the
        # Ball-Berry stomatal conductance model. "O" is the oxygen concentration
        # (mmol mol-1, the unit of Ko) and "a" the quantum yield of electron
        # transport (alpha, mol electrons per mol photons). rank_params holds
        # Vcmax, Jmax and Rd at 25 C (umol m-2 leaf s-1) and the dimensionless
        # curvature theta for leaves of ranks 1-5, ranks 6-10 and ranks 11 and
        # higher, counted from the top. Vcmax, Jmax and Rd are the semi-forcing
        # upper, middle and bottom leaf values of Shin et al. (2025), Table 1,
        # with the bottom-leaf Jmax of 108.49 in that table rounded to 108.50.
        self.ball_berry_m = 8.376
        self.ball_berry_b = 0.045
        self.fvcb_params = {
            **C3_TEMPERATURE_RESPONSE,
            "O": 210.0,  # mmol O2 mol-1, matching Ko
            "a": 0.3,
        }
        self.rank_params = {
            "rank_5": {
                "Vcmax_25": 77.91,
                "Jmax_25": 132.45,
                "Rd_25": 0.63,
                "theta": 0.71,
            },
            "rank_10": {
                "Vcmax_25": 74.35,
                "Jmax_25": 126.40,
                "Rd_25": 0.35,
                "theta": 0.76,
            },
            "rank_else": {
                "Vcmax_25": 63.82,
                "Jmax_25": 108.50,
                "Rd_25": 0.56,
                "theta": 0.88,
            },
        }

        # Light activation of Vcmax uses the sigmoid form of Qian et al. (2012),
        # Eq. 5, doi:10.1016/j.envexpbot.2012.03.014, which was fitted for
        # tomato. The slope 0.005 and midpoint 350 umol m-2 s-1
        # (LIGHT_RESPONSE_400) were calibrated on cucumber leaf A-Ci data (Shin
        # et al. 2025, Supplementary Information S4); Qian's original fit uses
        # 0.009 and 500 umol m-2 s-1.
        self.rubisco_activation = dict(LIGHT_RESPONSE_400)
        self.use_par_dependency = True

        self.reset_state()

    def reset_state(self):
        """Reset biomass, canopy, dates, and accumulators to model defaults."""
        if self._plant_density_before_forcing is not None:
            self.set_plant_density_per_m2(self._plant_density_before_forcing)
        self.start_date = datetime(2021, 2, 23)
        self.current_date = self.start_date.date()
        self.first_anthesis_DAT = None
        self._start_inputs_read = False
        self.nodes = self.initial_nodes
        self.remaining_leaves = self.initial_nodes
        self.leaves_info = [{"Thermal Time": 0} for _ in range(self.initial_nodes)]
        self.thermal_time_sum = 0.0
        self.cumulative_thermal_time = 0.0
        self.vegetative_dw = 1.16  # Initial dry mass (g DW m-2 floor) at every plant density
        self.fruit_dw = 0.0
        self._fruit_count_per_plant = 0
        self._last_fruit_node = 0
        self.part_fruit = self.partitioning_fruit_before
        self._daily_temperature_k_s = 0.0
        self._daily_elapsed_s = 0.0
        self.T_c = 293.15
        self.T_a = 293.15
        self.SW_in_Wm2 = 0.0
        self.T_rad_K = self.T_a
        self.H = 0.0
        self.LE = 0.0
        self.LE_raw = 0.0
        self.LE_evap = 0.0
        self.LE_cond = 0.0
        self.LAI = self.fixed_lai if self.fixed_lai is not None else 0.1
        self.f_c = 0.1
        self.convergence_status_Tc = False
        self.energy_balance_result = None
        self.co2_flux_g_m2_s = 0.0
        self.dt_seconds = 0.0

        self.LAI = self.calculate_current_lai()
        self.f_c = self.calculate_vegetation_cover()

        self._reset_interval_reporting()

    def set_plant_density_per_m2(self, new_density):
        """Set plant density and update the leaf-area conversion factor that depends on it.

        Args:
            new_density: plant_density_per_m2 [plants / m2-floor]
        """
        density = float(new_density)
        if not math.isfinite(density) or density <= 0:
            raise ValueError("plant density must be finite and positive")
        self.plant_density_per_m2 = density
        self._plant_density_before_forcing = None
        self.leaf_area_conversion_factor = self.plant_density_per_m2 / 10000.0
        logger.info(
            f"Plant density updated: {self.plant_density_per_m2:.3f} plants/m2-floor"
        )

    def load_input_data(self, csv_file_path):
        """
        Read an input CSV file and return it with the standard input columns.
        Columns:
        - datetime: Date and time (YYYY-MM-DD HH:MM:SS format)
        - T_air_C: Air temperature (°C)
        - SW_in_Wm2: Indoor shortwave radiation above the crop (W m-2 floor).
          Required, finite and non-negative. The model estimates the photon
          flux for photosynthesis from this radiation.
        - CO2_ppm: CO2 concentration (ppm)
        - RH_percent: Relative humidity (%)
        - wind_speed_ms: Air speed at the canopy (m s-1)
        - T_rad_C: Radiative temperature of the surroundings that exchange
          longwave radiation with the canopy (°C) (optional; air temperature
          when absent)
        - pruning_threshold: Maximum leaf count before pruning (optional,
          default 19, so pruning occurs when the twentieth leaf appears)
        - target_leaf_count: Leaf count left after pruning (optional, default 17)
        - reproductive_node_threshold: First fruit-bearing node and default
          threshold for entering the reproductive phase (optional, default 15)
        - first_anthesis_DAT: First day of reproductive allocation as whole
          days after transplanting (start date is day 0). Optional, read from
          the first row. A blank or negative value uses the node threshold.
        - plant_density_per_m2: Plants per square metre of greenhouse floor.
          Optional, read from the first row. A blank or zero uses the density
          set before the run (default 1.72 plants m-2).
        """
        try:
            df = pd.read_csv(csv_file_path)
            logger.info(f"Loaded input data from {csv_file_path}")
            df = _normalize_csv_input_frame(df)

            return df

        except Exception as e:
            logger.error(f"Error loading input data: {e}")
            raise

    def run_simulation(self, input_df, output_csv_path=None, *, simulation_start_time=None):
        """Run the model over the rows of an input table; return one output row per input row.

        Each row holds the conditions of the interval that ends at its
        timestamp, and timestamps must increase strictly. Without
        simulation_start_time, the first row sets the starting state and adds
        no crop time; with it, the first row closes the interval that begins at
        that time. If a time step fails, that row and all later rows are
        returned with NaN values. Daily totals are attached as
        result.attrs["daily_records"]. The results are also written to
        output_csv_path when it is given.
        """
        frame = _normalize_csv_input_frame(input_df)
        records = []
        for _, row in frame.iterrows():
            row.attrs["explicit_input_fields"] = frame.attrs.get("explicit_input_fields", tuple(frame.columns))
            records.append(row)
        if not records:
            raise ValueError("input table must contain at least one row")
        times = []
        for index, row in enumerate(records):
            timestamp = pd.Timestamp(row["datetime"]).to_pydatetime()
            if timestamp is None or timestamp != timestamp:
                raise ValueError("datetime must be nonmissing")
            if times and timestamp <= times[-1]:
                raise ValueError("datetime must be unique and strictly increasing in supplied order")
            times.append(timestamp)
        declared_start = simulation_start_time
        if declared_start is not None:
            declared_start = pd.Timestamp(declared_start).to_pydatetime()
            if declared_start != declared_start or declared_start >= times[0]:
                raise ValueError("simulation_start_time must precede the first interval end")
        self.reset_state()
        self.start_date = declared_start or times[0]
        self.current_date = self.start_date.date()
        self._last_interval_end = self.start_date if declared_start is not None else None
        results = []
        failed = False
        for index, (row, current) in enumerate(zip(records, times)):
            dt = ((current - (times[index-1] if index else declared_start)).total_seconds()
                  if index or declared_start is not None else 0.)
            if not failed:
                try:
                    if dt == 0.:
                        self.initialize_from_first_row(row, current)
                    else:
                        self.run_timestep_calculations(dt, current, input_row=row)
                    results.append(self.get_current_outputs(current))
                    continue
                except Exception as exc:
                    logger.error("Simulation stopped at row %s: %s", index, exc)
                    failed = True
            error = self.get_error_outputs(current)
            error["dt_seconds"] = dt
            results.append(error)
        if not failed:
            self.finalize_run()
        result = pd.DataFrame(results)
        result.attrs["daily_records"] = self.get_daily_records()
        if output_csv_path is not None:
            result.to_csv(output_csv_path, index=False)
        return result

    def update_inputs_from_row(self, row):
        snapshot = dict(self.__dict__)
        try:
            validated = _validate_environment_row(row)
            return self._apply_inputs_from_row(validated)
        except Exception:
            self.__dict__.clear()
            self.__dict__.update(snapshot)
            raise

    def _apply_inputs_from_row(self, row):
        """Set the model inputs from one validated row."""
        self._last_row_used_T_rad = "T_rad_C" in row

        self.T_a = float(float(row["T_air_C"])) + 273.15
        if "SW_in_Wm2" in row:
            self.SW_in_Wm2 = row["SW_in_Wm2"]
            self.u_PAR = self.SW_in_Wm2 * self.PAR_FRACTION_OF_SW * self.W_TO_UMOL_CONVERSION
        else:
            self.u_PAR = row["PAR_umol"]
            par_w_m2 = self.u_PAR / self.W_TO_UMOL_CONVERSION
            self.SW_in_Wm2 = par_w_m2 / max(1e-6, float(self.PAR_FRACTION_OF_SW))
        self.u_CO2 = float(float(row["CO2_ppm"]))
        self.RH = float(float(row["RH_percent"])) / 100.0
        self.u = float(float(row["wind_speed_ms"]))
        self.pruning_threshold = int(
            check_and_clip_value(row.get("pruning_threshold", self.pruning_threshold), 1, 100,
                                 CSV_OPTIONAL_INPUT_DEFAULTS["pruning_threshold"])
        )
        self.target_leaf_count = int(
            check_and_clip_value(row.get("target_leaf_count", self.target_leaf_count), 1, 100,
                                 CSV_OPTIONAL_INPUT_DEFAULTS["target_leaf_count"])
        )
        if self.target_leaf_count > self.pruning_threshold:
            raise ValueError("target_leaf_count must not exceed pruning_threshold")
        self.reproductive_node_threshold = int(
            check_and_clip_value(row.get("reproductive_node_threshold", self.reproductive_node_threshold), 5, 100, 15)
        )
        if not self._start_inputs_read:
            dat = float(row.get("first_anthesis_DAT", CSV_OPTIONAL_INPUT_DEFAULTS["first_anthesis_DAT"]))
            if math.isinf(dat) or (dat >= 0 and not dat.is_integer()):
                raise ValueError("first_anthesis_DAT must be a whole number of days or a negative value")
            self.first_anthesis_DAT = int(dat) if dat >= 0 else None
            density = row.get("plant_density_per_m2")
            density = 0.0 if pd.isna(density) else float(density)
            if density != 0.0:
                previous_density = self.plant_density_per_m2
                self.set_plant_density_per_m2(density)
                self._plant_density_before_forcing = previous_density
                self.LAI = self.calculate_current_lai()
                self.f_c = self.calculate_vegetation_cover()
            self._start_inputs_read = True

        if self._last_row_used_T_rad:
            self.T_rad_K = row["T_rad_C"] + 273.15
        else:
            self.T_rad_K = self.T_a

    @property
    def fruit_fresh_weight_kg_m2(self):
        """Fruit fresh mass in kg per square metre of greenhouse floor."""
        return float(self.fruit_dw) / (1000.0 * CUCUMBER_FRUIT_DRY_MATTER_FRACTION)

    def _get_endpoint_outputs(self, current_time):
        """Return the current crop state and the most recently computed exchange values.

        In each segment the energy balance is solved before dry matter,
        thermal time, nodes and LAI are updated. The canopy temperature, heat
        fluxes and CO2 flux in the row were therefore computed with the LAI at
        the start of the segment, while LAI, cover fraction, node count and dry
        masses are the values after the update. Water amounts are the stored
        transpiration or condensation rate multiplied by self.dt_seconds.
        get_current_outputs replaces the rate and amount fields with their
        values over the whole interval: amounts summed and rates time-weighted
        over its calendar-day segments.
        """
        transp_rate_evap_g_s_m2 = (
            (self.LE_evap / self.lambda_v * 1000.0) if self.lambda_v > 0 else 0.0
        )
        transpiration_amount_g_m2 = transp_rate_evap_g_s_m2 * self.dt_seconds

        cond_rate_g_s_m2 = (
            (self.LE_cond / self.lambda_v * 1000.0) if self.lambda_v > 0 else 0.0
        )
        cond_amount_g_m2 = cond_rate_g_s_m2 * self.dt_seconds

        return _normalize_csv_output_record({
            "datetime": current_time,
            "dt_seconds": self.dt_seconds,
            "LAI": float(self.LAI),
            "T_canopy_C": float(self.T_c - 273.15),
            "total_dry_weight_g_m2": float(self.vegetative_dw + self.fruit_dw),
            "sensible_heat_W_m2": float(self.H),
            "latent_heat_W_m2": float(self.LE),
            "LE_W_m2_raw": float(self.LE_raw),
            "evaporation_W_m2": float(self.LE_evap),
            "condensation_W_m2": float(self.LE_cond),
            "transpiration_g_m2": float(transpiration_amount_g_m2),
            "condensation_g_m2": float(cond_amount_g_m2),
            "energy_balance_converged": float(self.convergence_status_Tc),
            "node_count": float(self.nodes),
            "remaining_leaves": float(self.remaining_leaves),
            "fruit_dry_weight_g_m2": float(self.fruit_dw),
            "fruit_fresh_weight_kg_m2": self.fruit_fresh_weight_kg_m2,
            "vegetative_dry_weight_g_m2": float(self.vegetative_dw),
            "co2_flux_g_m2_s": float(self.co2_flux_g_m2_s),
            "transpiration_rate_g_m2_s": float(transp_rate_evap_g_s_m2),
            "fractional_cover": float(self.f_c),
            "SLA_m2_g": self.SLA,
            "thermal_time_sum": self.thermal_time_sum,
            "cumulative_thermal_time": self.cumulative_thermal_time,
            "net_radiation_W_m2": float(self.energy_balance_result.net_radiation_w_m2),
            **energy_result_to_output_record(self.energy_balance_result),
            "error": not bool(self.convergence_status_Tc),
        }, np.nan)

    def get_error_outputs(self, current_time):
        """Return the output row of a failed time step.

        The row keeps its timestamp and step length. Crop states and exchange
        fluxes are NaN, error is True and energy_balance_converged is 0. The
        energy-balance diagnostics are NaN except the termination code
        runtime_timestep_error, the regime code not_evaluated and zero counts.
        """
        return _normalize_csv_output_record({
            "datetime": current_time,
            "dt_seconds": getattr(self, "dt_seconds", np.nan),
            "LAI": np.nan,
            "T_canopy_C": np.nan,
            "total_dry_weight_g_m2": np.nan,
            "sensible_heat_W_m2": np.nan,
            "latent_heat_W_m2": np.nan,
            "LE_W_m2_raw": np.nan,
            "evaporation_W_m2": np.nan,
            "condensation_W_m2": np.nan,
            "transpiration_g_m2": np.nan,
            "condensation_g_m2": np.nan,
            "energy_balance_converged": 0.0,
            "node_count": np.nan,
            "remaining_leaves": np.nan,
            "fruit_dry_weight_g_m2": np.nan,
            "fruit_fresh_weight_kg_m2": np.nan,
            "vegetative_dry_weight_g_m2": np.nan,
            "co2_flux_g_m2_s": np.nan,
            "fractional_cover": np.nan,
            "thermal_time_sum": np.nan,
            "cumulative_thermal_time": np.nan,
            **energy_diagnostic_error_record("runtime_timestep_error"),
            "error": True,
        }, np.nan)

    def _advance_crop_segment(self, dt_seconds):
        """Advance the crop over one segment of a time step within one calendar day.

        The canopy state is updated for the date, the energy balance is solved,
        and gross photosynthesis and maintenance respiration at the solved
        canopy temperature give the dry-matter increment, which is divided
        between vegetative organs and fruits. Returns the dry mass of
        pruned leaves (g m-2 floor).
        """
        self.dt_seconds = dt_seconds

        self.LAI = self.calculate_current_lai()
        self.f_c = self.calculate_vegetation_cover()

        self.solve_coupled_energy_balance()
        if not self.convergence_status_Tc:
            raise ArithmeticError("canopy energy balance did not converge; growth not advanced")

        total_gross_photosynthesis_rate_umol, _ = (
            self.calculate_canopy_photosynthesis(self.T_c)
        )
        instantaneous_respiration_rate_g_ch2o = (
            self.calculate_instantaneous_respiration(self.T_c)
        )

        if self._daily_elapsed_s == 0.0:
            self._daily_reproductive = self.is_reproductive(self.current_date)
        self._daily_temperature_k_s += self.T_a * dt_seconds
        self._daily_elapsed_s += dt_seconds

        gross_ch2o_prod_g = (
            total_gross_photosynthesis_rate_umol * 1e-6 * 30.03
        ) * dt_seconds
        respiration_demand_g = instantaneous_respiration_rate_g_ch2o * dt_seconds
        # Net carbohydrate production (gross photosynthesis minus maintenance
        # respiration) is converted to dry matter with the assimilate
        # requirement of 1.45 g CH2O g-1 dry matter (Shin et al. 2025, Eq. 18)
        # and keeps its sign, so respiration at night reduces dry mass.
        # Respiration is limited to the carbohydrate available, gross
        # production plus the standing dry mass converted at the same 1.45;
        # any shortfall is recorded as unmet maintenance. co2_flux_g_m2_s is
        # this net carbohydrate production before its conversion to dry
        # matter, expressed as CO2 mass per second and positive for uptake.
        available_ch2o_equivalent = gross_ch2o_prod_g + 1.45 * (
            self.vegetative_dw + self.fruit_dw)
        respiration_loss_g = min(respiration_demand_g, available_ch2o_equivalent)
        self._segment_unmet_maintenance = respiration_demand_g - respiration_loss_g
        net_ch2o = gross_ch2o_prod_g - respiration_loss_g
        dry_matter_prod = net_ch2o / 1.45
        self._segment_dry_weight_gain = dry_matter_prod
        self.co2_flux_g_m2_s = net_ch2o * (44.01 / 30.03) / dt_seconds
        self._daily_net_dry_weight += dry_matter_prod
        mean_temperature_c = self._daily_temperature_k_s / self._daily_elapsed_s - 273.15
        if self._daily_reproductive:
            self.part_fruit = float(np.clip(0.00786 * mean_temperature_c + 0.2886, 0.0, 1.0))
        else:
            self.part_fruit = self.partitioning_fruit_before
        # Apply the change in today's fruit allocation to the attached fruit.
        # The daily allocation is based on net production and mean temperature
        # to date.
        self._set_new_fruits()
        total = max(0.0, self.vegetative_dw + self.fruit_dw + dry_matter_prod)
        daily_allocation = self._daily_net_dry_weight * self.part_fruit
        allocation = daily_allocation - self._daily_fruit_allocation
        self._daily_fruit_allocation = daily_allocation
        if self._fruit_count_per_plant:
            self.fruit_dw = min(max(0.0, self.fruit_dw + allocation), total)
        self.vegetative_dw = max(0.0, total - self.fruit_dw)
        pruned_leaf_dw = self._advance_thermal_development(dt_seconds)
        self.LAI = self.calculate_current_lai()
        self.f_c = self.calculate_vegetation_cover()
        return pruned_leaf_dw

    def is_reproductive(self, sim_date):
        """Return the reproductive phase on a given date.

        The supplied first anthesis day sets the start of the phase. When the
        day is unspecified, the phase begins at the first fruit-bearing node.
        """
        if self.first_anthesis_DAT is not None:
            return (sim_date - self.start_date.date()).days >= self.first_anthesis_DAT
        return self.nodes >= self.reproductive_node_threshold

    def node_appearance_threshold(self, sim_date):
        """Return the thermal time for the next node based on first anthesis day or plant node count."""
        if self.first_anthesis_DAT is not None:
            return self.threshold_after if self.is_reproductive(sim_date) else self.threshold_before
        if self.nodes < self.reproductive_node_threshold:
            return self.threshold_before
        return self.threshold_after

    def _set_new_fruits(self):
        """Retain fruits at two of every three nodes from the specified first fruit-bearing node."""
        first_node = self.reproductive_node_threshold
        for node in range(max(first_node, self._last_fruit_node + 1), self.nodes + 1):
            if (node - first_node) % 3 < 2:
                self._fruit_count_per_plant += 1
        self._last_fruit_node = self.nodes

    def _advance_thermal_development(self, seconds):
        """Add thermal time, form new nodes and return the dry mass of pruned leaves.

        Thermal time is in degree-days above 10 C air temperature. A node is
        added each time the accumulated thermal time reaches the current
        requirement, set by node count or the supplied first anthesis day.
        If a new leaf puts the count above the pruning threshold, the oldest
        leaves are removed before another node forms.
        """
        increment = max(0.0, self.T_a - 273.15 - 10.0) * seconds / 86400.0
        self.cumulative_thermal_time += increment
        self.thermal_time_sum += increment
        pruned_leaf_dw = 0.0
        while True:
            removed_dw = min(self.vegetative_dw, self.perform_leaf_pruning())
            self.vegetative_dw -= removed_dw
            pruned_leaf_dw += removed_dw
            threshold = self.node_appearance_threshold(self.current_date)
            if not math.isfinite(threshold) or threshold <= 0:
                raise ValueError("leaf appearance thresholds must be positive")
            # After subtracting the previous threshold, a sum that lies a few
            # floating-point steps below the next threshold counts as reached.
            at_boundary = math.isclose(self.thermal_time_sum, threshold,
                                       rel_tol=0.0, abs_tol=4.0 * math.ulp(threshold))
            if self.thermal_time_sum < threshold and not at_boundary:
                break
            self.nodes += 1
            self.remaining_leaves += 1
            self.thermal_time_sum = max(0.0, self.thermal_time_sum - threshold)
            self.leaves_info.append(
                {"Thermal Time": self.cumulative_thermal_time - self.thermal_time_sum}
            )
            logger.info(f"New node added. Total nodes: {self.nodes}")
        return pruned_leaf_dw

    def update_daily_growth(self, sim_date):
        """Start the next day of dry-matter allocation.

        The reproductive phase is set from the supplied first anthesis day,
        or from the node count when that day is unspecified.
        """
        self._daily_temperature_k_s = 0.0
        self._daily_elapsed_s = 0.0
        self._daily_net_dry_weight = 0.0
        self._daily_fruit_allocation = 0.0
        self._daily_reproductive = self.is_reproductive(sim_date)
        self.LAI = self.calculate_current_lai()
        self.f_c = self.calculate_vegetation_cover()

    def perform_leaf_pruning(self):
        """Remove the oldest leaves when there are too many and return the removed dry mass.

        When the plant carries more than pruning_threshold leaves, the oldest
        are removed until target_leaf_count remain.

        Returns:
            removed_dw: Removed vegetative dry matter [gDW / m2-floor]

        Notes:
            - total_removed_leaf_area_cm2 is per plant [cm2 leaf / plant]
            - leaf_area_conversion_factor includes density and cm2->m2 conversion:
                [cm2/plant] * (plant_density_per_m2/10000) -> [m2 leaf / m2-floor] (LAI equivalent)
            - vegetative_dw is a per-floor pool [gDW / m2-floor]
        """
        removed_dw = 0.0
        if self.remaining_leaves > self.pruning_threshold:
            leaves_to_remove_count = self.remaining_leaves - self.target_leaf_count
            if leaves_to_remove_count > 0:
                logger.info(f"Pruning {leaves_to_remove_count} leaves.")
                removed_leaves_info = self.leaves_info[:leaves_to_remove_count]
                total_removed_leaf_area_cm2 = sum(
                    gompertz_growth(
                        self.cumulative_thermal_time - leaf["Thermal Time"],
                        self.gompertz_a,
                        self.gompertz_b,
                        self.gompertz_c,
                    )
                    for leaf in removed_leaves_info
                )

                # Convert removed leaf area from cm2/plant to m2 leaf/m2 floor.
                removed_LAI = total_removed_leaf_area_cm2 * self.leaf_area_conversion_factor

                removed_dw = removed_LAI / self.SLA if self.SLA > 0 else 0.0
                self.leaves_info = self.leaves_info[leaves_to_remove_count:]
                self.remaining_leaves -= leaves_to_remove_count
                logger.info(
                    f"Removed {removed_dw:.2f} gDW/m2-floor of vegetative DW from pruning."
                )
        return removed_dw

    # ----------------------------------------
    # Energy Balance Calculation
    # ----------------------------------------
    def solve_coupled_energy_balance(self):
        """Solve the canopy energy balance and store canopy temperature (K) and fluxes.

        Heat fluxes are per m2 greenhouse floor.
        """

        result = solve_coupled_energy_balance(
            forcing=self._energy_forcing(),
            config=ENERGY_BALANCE_CONFIG,
            radiation_function=self._radiation_components,
            stomatal_conductance_function=self._stomatal_conductance_ground,
        )
        self.energy_balance_result = result
        self.T_c = result.leaf_temperature_k
        self.H = result.sensible_heat_w_m2
        self.LE = result.net_latent_heat_w_m2
        self.LE_raw = result.net_latent_heat_w_m2
        self.LE_evap = result.transpiration_latent_heat_w_m2
        self.LE_cond = result.condensation_latent_heat_w_m2
        self.convergence_status_Tc = result.converged
        if not result.converged:
            logger.warning(
                "Canopy energy balance did not converge (%s, residual %s W m-2 floor)",
                result.termination_code,
                result.residual_w_m2,
            )
        return result

    def _energy_forcing(self):
        return EnergyBalanceForcing(
            air_temperature_k=float(self.T_a),
            relative_humidity_fraction=float(self.RH),
            air_speed_m_s=float(self.u),
            active_lai=max(0.0, float(self.LAI)),
        )

    def _stomatal_conductance_ground(self, t_c_k):
        """Return canopy stomatal conductance to water vapour (m s-1, on a floor area basis)."""

        leaf_temperature_k = float(t_c_k)
        _, conductance = self.calculate_canopy_photosynthesis(leaf_temperature_k)
        # The leaf conductance was converted from mol m-2 s-1 to m s-1 at leaf
        # temperature. The energy balance uses air density at air temperature,
        # so the conductance is rescaled to air temperature here.
        return max(0.0, float(conductance)) * self.T_a / leaf_temperature_k

    def _radiation_components(self, t_c_k):
        """Return absorbed shortwave and net longwave radiation (W m-2 floor) at canopy temperature t_c_k.

        Absorbed shortwave is SW_in x (1 - canopy albedo) x canopy cover
        fraction. Net longwave is exchanged between the canopy and surroundings
        at T_rad_C, or at air temperature when T_rad_C is not supplied, with the
        effective emissivity of two parallel surfaces (cover and leaf), times
        the canopy cover fraction.
        """

        SW_in = max(0.0, float(getattr(self, "SW_in_Wm2", 0.0)))
        r_sw_abs = SW_in * (1.0 - self.alpha_c) * self.f_c
        T_env = float(self.T_a)
        if bool(getattr(self, "_last_row_used_T_rad", False)):
            T_env = float(getattr(self, "T_rad_K", self.T_a))

        eps_cover = float(getattr(self, "emissivity_cover", 0.84))
        eps_leaf = float(self.emissivity_c)
        eps_cover = float(np.clip(eps_cover, 1e-6, 1.0))
        eps_leaf = float(np.clip(eps_leaf, 1e-6, 1.0))

        denom = (1.0 / eps_cover + 1.0 / eps_leaf - 1.0)
        eps_eff = 1.0 / max(1e-6, denom)
        eps_eff = float(np.clip(eps_eff, 0.0, 1.0))

        r_lw_net = eps_eff * self.sigma * (T_env**4 - t_c_k**4) * self.f_c
        return RadiationComponents(
            absorbed_shortwave_w_m2=float(r_sw_abs),
            net_longwave_w_m2=float(r_lw_net),
        )



    def calculate_instantaneous_respiration(self, t_c_k):
        """Return maintenance respiration (g CH2O m-2 floor s-1) at canopy temperature t_c_k.

        Rates at 25 C are 0.033 g CH2O g-1 d-1 for vegetative dry mass and
        0.015 g CH2O g-1 d-1 for fruit dry mass, with Q10 = 2. The fruit
        term uses the standing fruit dry mass.
        """
        t_c_c = t_c_k - 273.15
        rm_veg_day = 0.033 * (2 ** ((t_c_c - 25) / 10))
        rm_fruit_day = 0.015 * (2 ** ((t_c_c - 25) / 10))
        seconds_in_day = 24 * 3600
        rm_veg_sec = rm_veg_day / seconds_in_day
        rm_fruit_sec = rm_fruit_day / seconds_in_day
        total_rm_g_s = self.vegetative_dw * rm_veg_sec + self.fruit_dw * rm_fruit_sec
        return total_rm_g_s

    # ----------------------------------------
    # Canopy Structure and Photosynthesis Calculations
    # ----------------------------------------
    def calculate_current_lai(self):
        """Calculates LAI [m2 leaf / m2-floor] at the current moment.

        Notes:
            - If fixed_lai is provided, this method returns that value (already per-floor).
            - gompertz_growth returns leaf area per leaf per plant [cm2/plant]
            - leaf_area_conversion_factor = plant_density_per_m2/10000 converts:
                [cm2/plant] -> [m2 leaf / m2-floor] (LAI equivalent)
        """
        # fixed_lai, when set, replaces the LAI computed from leaf areas.
        if self.fixed_lai is not None:
            return self.fixed_lai

        total_leaf_area = (
            sum(
                gompertz_growth(
                    self.cumulative_thermal_time - leaf["Thermal Time"],
                    self.gompertz_a,
                    self.gompertz_b,
                    self.gompertz_c,
                )
                for leaf in self.leaves_info[-self.remaining_leaves :]
            )
            if self.remaining_leaves > 0 and self.leaves_info
            else 0
        )
        return total_leaf_area * self.leaf_area_conversion_factor

    def calculate_vegetation_cover(self):
        """Return the fraction of floor covered by the canopy, 1 - exp(-0.8 LAI).

        0.8 is the cucumber light extinction coefficient used by Shin et al.
        (2025). The fraction scales the absorbed shortwave and net longwave
        radiation of the energy balance and the intercepted PAR of the daily
        records.
        """
        k_ext = 0.8
        lai = float(getattr(self, "LAI", 0.0))
        if (not np.isfinite(lai)) or lai <= 1e-6:
            return 0.0
        f_c = 1 - np.exp(-k_ext * lai)
        return float(np.clip(f_c, 0.0, 1.0))

    def calculate_canopy_photosynthesis(self, t_c_k):
        """Sum gross CO2 uptake and stomatal conductance of the leaves over the canopy.

        Leaves are ranked from the top. Each leaf receives the incident PAR
        attenuated by the leaf area above it (extinction coefficient 0.8),
        averaged over its own leaf area, and uses the FvCB parameters of its
        rank group. Returns gross uptake (umol CO2 m-2 floor s-1) and canopy
        stomatal conductance to water vapour (m s-1, on a floor area basis).
        """
        total_gross_a = 0
        total_gsw = 0
        lai_above = 0

        active_leaves = (
            self.leaves_info[-self.remaining_leaves :]
            if self.remaining_leaves > 0 and self.leaves_info
            else []
        )
        canopy_lai = self.calculate_current_lai()
        if canopy_lai <= 1e-9:
            return 0.0, 0.0
        if not active_leaves:
            # With fixed_lai and no leaves yet, the canopy is treated as one
            # layer of bottom leaves (rank_else parameters) that receives the
            # mean PAR of the canopy.
            par_mean = self.u_PAR * (-np.expm1(-0.8 * canopy_lai)) / (0.8 * canopy_lai)
            A, Rd, gsw = self.calculate_leaf_fvcb(
                t_c_k, par_mean, self.rank_params["rank_else"]
            )
            return max(0.0, A + Rd) * canopy_lai, gsw * canopy_lai
        area_weights = [max(0.0, gompertz_growth(
            self.cumulative_thermal_time - leaf["Thermal Time"],
            self.gompertz_a, self.gompertz_b, self.gompertz_c,
        ) * self.leaf_area_conversion_factor) for leaf in active_leaves]
        area_sum = sum(area_weights)

        for rank, leaf_area_index in enumerate(reversed(area_weights), start=1):
            # Each leaf's share of LAI follows its computed area, scaled so the
            # shares add up to the canopy LAI (which may be fixed_lai).
            lai_leaf = (leaf_area_index * canopy_lai / area_sum if area_sum > 1e-12
                        else canopy_lai / len(active_leaves))

            # Average the exponential attenuation over the leaf's own LAI;
            # using the value at its top would give thick leaf layers too much
            # light.
            attenuation_mean = (-np.expm1(-0.8 * lai_leaf) / (0.8 * lai_leaf)
                                if lai_leaf > 1e-12 else 1.0)
            par_leaf_umol = self.u_PAR * np.exp(-0.8 * lai_above) * attenuation_mean

            if rank <= 5:
                p = self.rank_params["rank_5"]
            elif rank <= 10:
                p = self.rank_params["rank_10"]
            else:
                p = self.rank_params["rank_else"]

            A, Rd, gsw = self.calculate_leaf_fvcb(t_c_k, par_leaf_umol, p)
            gross_a = max(0.0, A + Rd)

            total_gross_a += gross_a * lai_leaf
            total_gsw += gsw * lai_leaf
            lai_above += lai_leaf

        return total_gross_a, total_gsw

    def calculate_leaf_biochemistry(self, T_K, p=None):
        """Return the FvCB parameters of rank group p at leaf temperature T_K (K).

        Vcmax, Jmax and Rd are adjusted from 25 C; Gamma*, Kc and Ko follow
        their temperature responses. Oxygen (O) and Ko are in mmol mol-1.
        """
        p = self.rank_params["rank_else"] if p is None else p
        f = self.fvcb_params
        R = f["R"]
        return {
            "vcmax": p["Vcmax_25"] * peaked_arrhenius_factor(T_K, f["V_Ha"], f["V_Hd"], f["V_S"], R),
            "jmax": p["Jmax_25"] * peaked_arrhenius_factor(T_K, f["J_Ha"], f["J_Hd"], f["J_S"], R),
            "rd": p["Rd_25"] * q10_factor(T_K, f["Rd_Q10"]),
            "gamma_star": f["gamma_star_25"] * arrhenius_factor(T_K, f["gamma_star_Ha"], R),
            "kc": f["Kc_25"] * arrhenius_factor(T_K, f["Kc_Ha"], R),
            "ko": f["Ko_25"] * arrhenius_factor(T_K, f["Ko_Ha"], R),
            "oxygen": f["O"], "alpha": f["a"], "theta": p["theta"],
        }

    def calculate_vcmax_light_factor(self, par):
        """Return the dimensionless Vcmax activation factor at PPFD par (umol photons m-2 leaf s-1).

        The factor is 1 when use_par_dependency is False.
        """
        return light_activation_factor(par, self.rubisco_activation) if self.use_par_dependency else 1.0

    def calculate_leaf_fvcb(self, T_K, PARi, p):
        """Compute leaf photosynthesis and Ball-Berry stomatal conductance.

        Inputs are leaf temperature T_K (K), PPFD PARi (umol m-2 leaf s-1) and
        the rank parameters p. Returns net assimilation A (umol CO2 m-2 leaf
        s-1, negative when respiration exceeds photosynthesis), Rd (umol m-2
        leaf s-1) and stomatal conductance to water vapour (m s-1, converted
        from mol m-2 s-1 at leaf temperature). The function solves Ci from
        the balance of CO2 demand and stomatal supply.
        """
        b = self.calculate_leaf_biochemistry(T_K, p)
        par = max(0.0, float(PARi))
        b["vcmax"] *= self.calculate_vcmax_light_factor(par)
        exchange = solve_leaf_exchange(
            ca=float(self.u_CO2), rh=float(self.RH), vcmax=b["vcmax"],
            j=electron_transport_rate(par, b["jmax"], b["alpha"], b["theta"]),
            rd=b["rd"], gamma_star=b["gamma_star"], kc=b["kc"], ko=b["ko"],
            oxygen=b["oxygen"], slope=self.ball_berry_m, intercept=self.ball_berry_b,
        )
        gsw_ms = exchange.gsw_mol * self.fvcb_params["R"] * T_K / self.P_air
        return exchange.net_assimilation, b["rd"], gsw_ms




    def _reset_interval_reporting(self):
        self._last_interval_end = None
        self._interval_output = {}
        self._daily_records = {}
        self._daily_net_dry_weight = 0.0
        self._daily_fruit_allocation = 0.0
        self._daily_reproductive = self.nodes >= self.reproductive_node_threshold
        self._segment_unmet_maintenance = 0.0

    def _interval_checkpoint(self):
        # Copy the model state so a failed interval can be undone: functions are
        # kept as they are and all other values are deep-copied.
        return {key: value if callable(value) else deepcopy(value)
                for key, value in self.__dict__.items()}

    def _restore_interval(self, checkpoint):
        self.__dict__.clear()
        self.__dict__.update(checkpoint)

    def get_daily_records(self):
        return [dict(self._daily_records[day]) for day in sorted(self._daily_records)]

    def finalize_run(self):
        """Mark each daily record as full (24 h covered) or partial and return the records.

        Called at the end of a run; the crop is not advanced.
        """
        for record in self._daily_records.values():
            record["status"] = ("full" if record["coverage_seconds"] >= 86400.-1e-6 else "partial")
        return self.get_daily_records()

    def _record_segment(self, day, seconds, opening_dry_weight_g_m2, after, pruned_leaf_dw):
        record = self._daily_records.setdefault(day, {
            "date": day, "coverage_seconds": 0., "status": "open",
            "par_incident_umol_m2": 0., "par_intercepted_umol_m2": 0.,
            "transpiration_g_m2": 0., "condensation_g_m2": 0.,
            "standing_dry_weight_change_g_m2": 0., "dry_weight_gain_g_m2": 0.,
            "pruned_leaf_dry_weight_g_m2": 0., "net_CO2_uptake_g_m2": 0.})
        record["coverage_seconds"] += seconds
        for key in ("transpiration_g_m2", "condensation_g_m2"):
            record[key] += float(after.get(key, 0.))
        record["standing_dry_weight_change_g_m2"] += (
            float(after["total_dry_weight_g_m2"]) - opening_dry_weight_g_m2)
        record["pruned_leaf_dry_weight_g_m2"] += pruned_leaf_dw
        record["net_CO2_uptake_g_m2"] += float(after.get("co2_flux_g_m2_s", math.nan)) * seconds
        record["dry_weight_gain_g_m2"] += self._segment_dry_weight_gain
        record["unmet_maintenance_g_ch2o_m2"] = (
            record.get("unmet_maintenance_g_ch2o_m2", 0.0) + self._segment_unmet_maintenance)
        par = self._forcing_par_umol()
        record["par_incident_umol_m2"] += par * seconds
        record["par_intercepted_umol_m2"] += self._opening_intercepted_par * seconds
        mj = record["par_intercepted_umol_m2"] * (1. / self.W_TO_UMOL_CONVERSION) * 1e-6
        record["radiation_use_efficiency_g_mj"] = (
            record["dry_weight_gain_g_m2"] / mj if mj > 0 else math.nan)

    def get_current_outputs(self, current_time):
        record = self._get_endpoint_outputs(current_time)
        if current_time == self._last_interval_end:
            record.update(self._interval_output)
        return record

    def initialize_from_first_row(self, row, current_time):
        checkpoint = self._interval_checkpoint()
        try:
            self.update_inputs_from_row(row)
            self.dt_seconds = 0.
            self.current_date = current_time.date()
            self.start_date = current_time
            self._daily_reproductive = self.is_reproductive(self.current_date)
            self._initialize_exchange()
            self._last_interval_end = current_time
            self._interval_output = {}
            self.get_current_outputs(current_time)
        except Exception:
            self._restore_interval(checkpoint)
            raise

    def run_timestep_calculations(self, dt_seconds, current_time, *, input_row=None):
        """Advance the crop over one interval of dt_seconds that ends at current_time.

        The conditions of input_row hold over the whole interval, which must
        start where the previous interval ended. An interval that crosses
        midnight is split at midnight so that the daily updates happen at the
        change of day. Amount outputs are summed over the segments, and rate
        outputs are time-weighted means. If any segment fails, the model state
        is restored to the start of the interval and the error is raised.
        """
        seconds = float(dt_seconds)
        if not math.isfinite(seconds) or seconds <= 0:
            raise ValueError("dt_seconds must be finite and positive")
        start = current_time - timedelta(seconds=seconds)
        previous = self._last_interval_end
        if previous is not None and not math.isclose(
                (start-previous).total_seconds(), 0., abs_tol=1e-6):
            raise ValueError("end_time must advance by dt_seconds without gaps or overlaps")
        checkpoint = self._interval_checkpoint()
        try:
            if input_row is not None:
                self.update_inputs_from_row(input_row)
            self._interval_output = {}
            amounts, rates = {}, {}
            cursor = start
            while cursor < current_time:
                end = min(current_time, cursor.replace(hour=0, minute=0, second=0,
                          microsecond=0) + timedelta(days=1))
                h = (end-cursor).total_seconds()
                self._roll_calendar_day(cursor.date())
                opening_dry_weight_g_m2 = float(self.vegetative_dw + self.fruit_dw)
                self._opening_intercepted_par = self._intercepted_par_umol()
                pruned_leaf_dw = self._advance_crop_segment(h)
                after = self._get_endpoint_outputs(end)
                if after.get("error"):
                    raise ArithmeticError("canopy energy balance did not converge")
                self._record_segment(cursor.date(), h, opening_dry_weight_g_m2, after, pruned_leaf_dw)
                for key, value in after.items():
                    if isinstance(value, (int, float)) and not isinstance(value, bool):
                        if self._is_interval_amount(key):
                            amounts[key] = amounts.get(key, 0.) + value
                        elif self._is_interval_rate(key):
                            rates[key] = rates.get(key, 0.) + value * h
                self._last_interval_end = end
                if end.date() > cursor.date():
                    self._roll_calendar_day(end.date())
                cursor = end
            self.dt_seconds = seconds
            self._interval_output = {**amounts, **{key: value / seconds for key, value in rates.items()},
                                     "dt_seconds": seconds}
            self.get_current_outputs(current_time)
        except Exception:
            self._restore_interval(checkpoint)
            raise

    @staticmethod
    def _is_interval_amount(key):
        return key in {"transpiration_g_m2", "condensation_g_m2"}

    @staticmethod
    def _is_interval_rate(key):
        return (key.endswith("_W_m2") or key.endswith("_g_m2_s")
                or key in {"T_canopy_C", "LE_W_m2_raw"})

    def _initialize_exchange(self):
        self.LAI = self.calculate_current_lai()
        self.f_c = self.calculate_vegetation_cover()
        self.solve_coupled_energy_balance()
        if not self.convergence_status_Tc:
            raise ArithmeticError("energy balance did not converge on the initialization row")
        gross, _ = self.calculate_canopy_photosynthesis(self.T_c)
        respiration = self.calculate_instantaneous_respiration(self.T_c)
        self.co2_flux_g_m2_s = (gross * 1e-6 * 30.03 - respiration) * (44.01 / 30.03)

    def _forcing_par_umol(self):
        return float(self.u_PAR)

    def _intercepted_par_umol(self):
        return self._forcing_par_umol() * float(self.f_c)

    def _roll_calendar_day(self, day):
        previous = self.current_date
        if previous is not None and day > previous:
            if previous in self._daily_records:
                record = self._daily_records[previous]
                record["status"] = ("full" if record["coverage_seconds"] >= 86400.-1e-6 else "partial")
            self.update_daily_growth(day)
        self.current_date = day


# ----------------------------------------
# Self-tests of the plant-density and leaf-area unit conversions
# (run with --self-test)
# ----------------------------------------
def _seed_self_test_leaves(model, cumulative_thermal_time=100.0, remaining_leaves=20):
    """Set a fixed canopy of equal-age leaves for the density tests."""
    model.cumulative_thermal_time = float(cumulative_thermal_time)
    model.remaining_leaves = int(remaining_leaves)
    model.pruning_threshold = CSV_OPTIONAL_INPUT_DEFAULTS["pruning_threshold"]
    model.target_leaf_count = CSV_OPTIONAL_INPUT_DEFAULTS["target_leaf_count"]
    model.leaves_info = [{"Thermal Time": 0.0}] * int(remaining_leaves)


def _self_test_density_scaling():
    """Check that doubling plant density doubles LAI and the dry mass removed by pruning."""
    base_density = 1.5
    m1 = CucumberModel()
    m1.set_plant_density_per_m2(base_density)
    _seed_self_test_leaves(m1)
    lai1 = float(m1.calculate_current_lai())
    rem1 = float(m1.perform_leaf_pruning())

    m2 = CucumberModel()
    m2.set_plant_density_per_m2(base_density * 2.0)
    _seed_self_test_leaves(m2)
    lai2 = float(m2.calculate_current_lai())
    rem2 = float(m2.perform_leaf_pruning())

    if (not np.isfinite(lai1)) or lai1 <= 0:
        raise AssertionError(f"Self-test invalid LAI baseline: {lai1}")
    if (not np.isfinite(rem1)) or rem1 <= 0:
        raise AssertionError(f"Self-test invalid pruning baseline: {rem1}")

    lai_ratio = lai2 / lai1
    rem_ratio = rem2 / rem1
    if abs(lai_ratio - 2.0) > 1e-6:
        raise AssertionError(f"LAI scaling failed: ratio={lai_ratio} (expected 2.0)")
    if abs(rem_ratio - 2.0) > 1e-6:
        raise AssertionError(f"Pruning scaling failed: ratio={rem_ratio} (expected 2.0)")


def _self_test_no_double_counting():
    """Check that plant density is applied once in the LAI and pruning calculations."""
    density = 2.2
    m = CucumberModel()
    m.set_plant_density_per_m2(density)
    _seed_self_test_leaves(m)

    leaf_area_cm2_one = gompertz_growth(
        m.cumulative_thermal_time,
        m.gompertz_a,
        m.gompertz_b,
        m.gompertz_c,
    )
    total_leaf_area_cm2_per_plant = leaf_area_cm2_one * m.remaining_leaves
    expected_lai = total_leaf_area_cm2_per_plant * (m.plant_density_per_m2 / 10000.0)
    lai = float(m.calculate_current_lai())
    if abs(lai - expected_lai) > 1e-9:
        raise AssertionError(
            f"Leaf area index was {lai}, expected {expected_lai} m2 leaf m-2 floor"
        )

    leaves_to_remove = m.remaining_leaves - m.target_leaf_count
    removed_leaf_area_cm2_per_plant = leaf_area_cm2_one * leaves_to_remove
    expected_removed_dw = (
        (removed_leaf_area_cm2_per_plant * (m.plant_density_per_m2 / 10000.0)) / m.SLA
        if m.SLA > 0
        else 0.0
    )
    removed_dw = float(m.perform_leaf_pruning())
    if abs(removed_dw - expected_removed_dw) > 1e-9:
        raise AssertionError(
            f"Pruned leaf dry mass was {removed_dw}, expected {expected_removed_dw} g m-2 floor"
        )


def _run_self_tests():
    _self_test_density_scaling()
    _self_test_no_double_counting()
    print("Self-tests passed.")


# Command-line helpers
def create_sample_input_csv(filename="sample_cucumber_input.csv", days=30):
    """Write synthetic hourly weather with indoor shortwave radiation in W m-2 floor."""
    start_date = datetime(2021, 2, 23)
    dates = [start_date + timedelta(hours=i) for i in range(days * 24)]

    data = []
    for dt in dates:
        hour = dt.hour
        day_of_year = dt.timetuple().tm_yday

        T_air = (
            22
            + 8 * np.sin(2 * np.pi * (hour - 6) / 24)
            + 2 * np.sin(2 * np.pi * day_of_year / 365)
        )

        if 6 <= hour <= 18:
            sample_photon_flux = 800 + 400 * np.sin(np.pi * (hour - 6) / 12) * np.sin(
                2 * np.pi * day_of_year / 365 + np.pi / 2
            )
        else:
            sample_photon_flux = 0
        shortwave_w_m2 = max(0., sample_photon_flux) / (
            CucumberModel.PAR_FRACTION_OF_SW * CucumberModel.W_TO_UMOL_CONVERSION
        )

        CO2 = 400 + 50 * np.sin(2 * np.pi * hour / 24)
        RH = 70 + 20 * np.sin(2 * np.pi * (hour - 12) / 24)
        wind_speed = 0.5 + 0.3 * np.random.random()

        data.append(
            {
                "datetime": dt.strftime("%Y-%m-%d %H:%M:%S"),
                "T_air_C": round(T_air, 1),
                "SW_in_Wm2": round(shortwave_w_m2, 3),
                "CO2_ppm": round(CO2, 1),
                "RH_percent": round(np.clip(RH, 30, 95), 1),
                "wind_speed_ms": round(wind_speed, 2),
                "pruning_threshold": CSV_OPTIONAL_INPUT_DEFAULTS["pruning_threshold"],
                "target_leaf_count": CSV_OPTIONAL_INPUT_DEFAULTS["target_leaf_count"],
                "reproductive_node_threshold": 15,
            }
        )

    df = pd.DataFrame(data)
    df.to_csv(filename, index=False)
    print(f"Sample input CSV created: {filename}")
    return filename


def main(argv=()):
    """Run the model on an input CSV file and write cucumber_simulation_results.csv.

    argv holds the command-line arguments (see --help). --input PATH or
    --input=PATH selects the input file, and the program ends with exit
    status 1 when that file does not exist. Without --input,
    Cucumber_Env.csv in the working directory is used, and when it is absent
    the user may generate synthetic sample data. --self-test runs the
    unit-conversion self-tests instead of a simulation. An unknown,
    abbreviated or incomplete argument ends the program with exit status 2.
    A summary is printed; a failed run ends with exit status 1.
    """
    import argparse

    parser = argparse.ArgumentParser(
        description=("Run the cucumber crop model on an input CSV file "
                     "and write cucumber_simulation_results.csv."),
        allow_abbrev=False,
    )
    parser.add_argument(
        "--input", metavar="PATH",
        help=("input CSV with SW_in_Wm2 (W m-2 floor). "
              "The default is Cucumber_Env.csv in the working directory."),
    )
    parser.add_argument(
        "--self-test", action="store_true",
        help="run the plant-density and leaf-area unit-conversion self-tests",
    )
    arguments = parser.parse_args(list(argv))
    if arguments.self_test:
        _run_self_tests()
        return

    print("Starting Cucumber model")
    input_file = arguments.input
    if input_file is not None:
        if not os.path.isfile(input_file):
            print(f"Input file '{input_file}' not found.")
            raise SystemExit(1)
    else:
        input_file = "Cucumber_Env.csv"

    if not os.path.exists(input_file):
        print(f"Input file '{input_file}' not found.")
        print("Create sample data? (y/n): ", end="")
        if input().lower().startswith("y"):
            create_sample_input_csv("sample_cucumber_input.csv", days=30)
            input_file = "sample_cucumber_input.csv"
        else:
            print("Exiting.")
            return

    model = CucumberModel()

    try:
        print(f"Loading input data: {input_file}")
        input_df = model.load_input_data(input_file)
        print(f"Loaded data points: {len(input_df)}")

        print("Running simulation...")
        output_file = "cucumber_simulation_results.csv"
        results_df = model.run_simulation(input_df, output_file)
        if results_df["error"].any():
            raise RuntimeError("simulation stopped with unavailable output rows")

        print("\n=== Simulation Summary ===")
        print(f"Total timesteps: {len(results_df)}")
        print(f"Final LAI: {results_df['LAI'].iloc[-1]:.2f}")
        print(
            f"Final total dry weight: {results_df['total_dry_weight_g_m2'].iloc[-1]:.2f} g/m²"
        )
        print(
            f"Final attached fruit dry weight: {results_df['fruit_dry_weight_g_m2'].iloc[-1]:.2f} g/m²"
        )
        print(f"Final fruit fresh weight: {results_df['fruit_fresh_weight_kg_m2'].iloc[-1]:.2f} kg/m²")
        print(f"Final node count: {results_df['node_count'].iloc[-1]:.0f}")
        print(
            f"Energy balance convergence rate: {results_df['energy_balance_converged'].mean()*100:.1f}%"
        )
        print(f"\nResults saved: {output_file}")

    except Exception as e:
        print(f"Error: {e}")
        logger.error(f"Main function error: {e}", exc_info=True)
        raise SystemExit(1) from e


if __name__ == "__main__":
    import sys

    main(sys.argv[1:])
