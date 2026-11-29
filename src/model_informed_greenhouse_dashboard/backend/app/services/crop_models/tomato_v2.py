# Copyright (c) 2026 Yu Hyun Moon. All rights reserved.
#
# Greenhouse tomato model 2.0 by Yu Hyun Moon, reproduced unchanged from
# TomatoModel_2.0.py. The cited scientific sources remain credited in the
# docstrings and comments below.

"""Greenhouse tomato development, canopy exchange, and growth from transplanting.

Tomato flowering and fruit development.

The first truss is anchored at its first flower's anthesis. Later trusses
follow De Koning (1994), Eq. 3.2.3. Flowers within each truss open at five
times the truss flowering rate (section 5.3.1). Each fruit starts developing
at anthesis. Management determines the number of retained fruits.

Direct and diffuse irradiance and its interception by canopy leaves.

The same diffuse fraction partitions the measured indoor shortwave irradiance
(W m-2 ground) and the photosynthetic photon flux density calculated from it
(umol photons m-2 ground s-1). Photosynthesis uses incident photons per unit leaf
area. The energy balance applies broadband absorptance to canopy-intercepted
shortwave.

Solar declination, mean solar time, solar elevation and the diffuse fraction
of outdoor irradiance follow the ASKAM routines ASTROG, SUNPOS and FRACDF in
Gijzen (1992), CABO-DLO Simulation Report TT 28. The 0.72 diffuse extinction
coefficient from Heuvelink (1996), Table 1, is used here as an effective
interception coefficient. Direct-beam extinction is 0.5 / sin(elevation)
for a spherical leaf-angle distribution.

Direct and diffuse shortwave irradiance under greenhouse glazing.

Outdoor irradiance and solar elevation determine the outdoor diffuse
fraction using FRACDF (Gijzen 1992). Glazing transmission and haze determine
the indoor diffuse fraction, which partitions the measured indoor total.

Canopy energy balance, leaf temperature, and heat and water vapour exchange.

Energy fluxes use greenhouse floor area. Positive sensible and latent heat
leave the canopy. Condensation contributes a negative term to net latent heat.

Greenhouse tomato growth and canopy energy balance.

The TOMSIM growth equations use Richards fruit sinks, threefold vegetative
sinks and maintenance respiration governed by relative growth rate
(Heuvelink 1996). The model allocates assimilates from a common pool and uses
leaf, stem and root growth demand in the proportions 7:3:1.5. Assimilation
and reserves supply maintenance before growth. Individual fruits start
with zero dry mass at anthesis and begin requesting assimilates immediately.

The canopy has 15 height layers. Leaf area by layer follows a beta
distribution fitted to Acock et al. (1978) upper, middle and lower
stratum leaf area indices of 2.0, 3.2 and 3.4, respectively. Farquhar,
von Caemmerer and Berry photosynthesis parameters vary with canopy depth.
Reference positions are the first, sixth and eleventh leaves counted
downward from the highest flowering truss. De Koning flowering uses
the mean greenhouse air temperature over the preceding 24 hours.

Tomato parameters and initialization from transplant measurements."""

import logging
import math
import re
from collections import deque
from copy import deepcopy
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta, timezone
from typing import Callable, NamedTuple

import numpy as np
import pandas as pd


# One microsecond matches the resolution of datetime.
_RESOLUTION_S = 1e-6


def _as_datetime(value, name):
    # datetime, not date: date also has isoformat but carries no tzinfo.
    if not hasattr(value, "isoformat") or not hasattr(value, "tzinfo"):
        raise ValueError("{0} must be a datetime".format(name))
    return value


def _require_matching_awareness(value, anchor, name):
    if (value.tzinfo is None) != (anchor.tzinfo is None):
        raise ValueError(
            "{0} must use the same naive or aware datetime convention as the "
            "declared first anthesis".format(name))


def _finite_value(value, name, minimum=None):
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ValueError("{0} must be a real number".format(name)) from None
    if not math.isfinite(number):
        raise ValueError("{0} must be finite".format(name))
    if minimum is not None and number < minimum:
        raise ValueError("{0} must be >= {1}".format(name, minimum))
    return number


def _count(value, name, minimum=0):
    # Management can specify zero fruit on a truss.
    number = _finite_value(value, name, minimum=minimum)
    if not number.is_integer():
        raise ValueError("{0} must be an integer".format(name))
    return int(number)


@dataclass(frozen=True)
class DeKoningParameters:
    """Flowering and development parameters for Calypso from De Koning (1994).

    Eq. 3.2.3 gives the truss flowering rate. Eq. 5.3.1 gives the ratio
    of within-truss to whole-truss flowering rates.
    """

    flowering_intercept: float = -0.296
    flowering_ln_temperature: float = 0.1454
    flowering_crop_age: float = -0.0010
    flowers_per_truss_cycle: float = 5.0
    relative_potential_fruit_weight: float = 1.0
    harvest_development_stage: float = 1.0

    def __post_init__(self):
        for name, value in asdict(self).items():
            _finite_value(value, name)
        for name in ('flowering_ln_temperature', 'flowers_per_truss_cycle',
                     'relative_potential_fruit_weight'):
            if getattr(self, name) <= 0:
                raise ValueError(f'{name} must be positive')
        if self.harvest_development_stage != 1.0:
            raise ValueError('harvest_development_stage must be 1.0 (colouring)')


def de_koning_flowering_rate_trusses_per_day(mean_temperature_c, crop_age=1.0,
                                            parameters=None):
    """Eq.3.2.3; crop_age is the continuous flowering-truss ordinal A."""
    p = parameters or DeKoningParameters()
    temperature = _finite_value(mean_temperature_c, 'mean_temperature_c')
    age = _finite_value(crop_age, 'crop_age', minimum=1.0)
    if temperature <= 0:
        raise ValueError('De Koning phenology needs positive mean temperature for ln(T)')
    # Nonnegative extension prevents reverse organ formation outside the fit.
    return max(0.0, p.flowering_intercept + p.flowering_ln_temperature * math.log(temperature)
               + p.flowering_crop_age * age)


class DeKoningAnthesisClock:
    """De Koning rates driven by a trailing 24 h greenhouse-air mean.

    Each interval uses its opening flowering rate. The temperature mean
    uses the specified initial temperature for the part of the preceding
    24 h before transplanting.
    """

    def __init__(self, start_time, target_n_fruits, initial_temperature_c=20.0,
                 parameters=None, next_truss_ordinal=2):
        self.parameters = parameters or DeKoningParameters()
        self.current_time = _as_datetime(start_time, 'start_time')
        self.cycle_start = self.current_time
        self.target_n_fruits = _count(target_n_fruits, 'target_n_fruits')
        self.next_truss_ordinal = _count(next_truss_ordinal, 'next_truss_ordinal', minimum=2)
        self.cumulative_appearance_progress = float(self.next_truss_ordinal - 2)
        self.mean_temperature_c = _finite_value(initial_temperature_c, 'initial_temperature_c')
        self.initial_temperature_c = self.mean_temperature_c
        self.temperature_history = []
        self.last_flowering_rate_trusses_per_day = de_koning_flowering_rate_trusses_per_day(
            self.mean_temperature_c, 1 + self.cumulative_appearance_progress, self.parameters)


    def seconds_to_cycle_boundary(self):
        return (self.cycle_start + timedelta(days=1) - self.current_time).total_seconds()

    def seconds_to_next_truss(self):
        rate = self.last_flowering_rate_trusses_per_day
        if rate <= 0:
            return math.inf
        progress = self.cumulative_appearance_progress
        return max(0.0, self.next_truss_ordinal - 1 - progress) * 86400 / rate

    def advance(self, air_temperature_c, interval_start, interval_end):
        temperature = _finite_value(air_temperature_c, 'air_temperature_c')
        start = _as_datetime(interval_start, 'interval_start')
        end = _as_datetime(interval_end, 'interval_end')
        _require_matching_awareness(start, self.current_time, 'interval_start')
        _require_matching_awareness(end, self.current_time, 'interval_end')
        if abs((start - self.current_time).total_seconds()) > _RESOLUTION_S:
            raise ValueError('De Koning clock interval must continue its current time')
        if end < self.current_time:
            raise ValueError('interval_end must not precede the phenology clock')
        events = []
        while self.current_time < end:
            cursor = self.current_time
            boundary = self.cycle_start + timedelta(days=1)
            stop = min(end, boundary)
            seconds = (stop - cursor).total_seconds()
            rate = self.last_flowering_rate_trusses_per_day
            opening = self.cumulative_appearance_progress
            closing = opening + rate * seconds / 86400
            while self.next_truss_ordinal - 1 <= closing + 1e-10 and rate > 0:
                offset = max(0.0, self.next_truss_ordinal - 1 - opening) * 86400 / rate
                event_time = min(stop, cursor + timedelta(seconds=offset))
                events.append(dict(time=event_time, target_n_fruits=self.target_n_fruits,
                                   truss_id=self.next_truss_ordinal))
                self.next_truss_ordinal += 1
            self.cumulative_appearance_progress = closing
            self.temperature_history.append((cursor, stop, temperature))
            self.current_time = stop
            cutoff = stop - timedelta(days=1)
            self.temperature_history = [item for item in self.temperature_history if item[1] > cutoff]
            integral = coverage = 0.0
            for segment_start, segment_end, value in self.temperature_history:
                duration = (segment_end - max(segment_start, cutoff)).total_seconds()
                integral += duration * value
                coverage += duration
            self.mean_temperature_c = (integral + max(0.0, 86400 - coverage)
                                       * self.initial_temperature_c) / 86400
            self.last_flowering_rate_trusses_per_day = de_koning_flowering_rate_trusses_per_day(
                self.mean_temperature_c, 1 + closing, self.parameters)
            if stop == boundary:
                self.cycle_start = stop
        return events


class RadiationInputError(ValueError):
    """An input is missing, out of range, or inconsistent with another input."""


class UnresolvedDiffuseFraction(RadiationInputError):
    """The diffuse fraction is unavailable for positive irradiance."""


class SolarGeometryUnavailable(RadiationInputError):
    """The solar geometry is outside the range required by the equation."""


# ASKAM constants from ASTROG page IV-5 and SUNPOS page IV-6.
_ASTROG_PI = 3.141592654
_ASTROG_RADN = 0.017453292
_SUNPOS_PI = 3.1415926

# Latitude limit of the ASTROG equation (page IV-5).
ASTROG_LATITUDE_LIMIT_DEG = 67.0

# Spherical leaf-angle projection in kb = SPHERICAL_PROJECTION / sin(elevation).
SPHERICAL_PROJECTION = 0.5


def _finite_radiation_input(name, value):
    if value is None:
        raise RadiationInputError(name + " is required")
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise RadiationInputError(
            name + " must be a real number, received " + repr(value)
        ) from exc
    if not math.isfinite(number):
        raise RadiationInputError(name + " must be finite, received " + repr(number))
    return number


def _non_negative(name, value):
    number = _finite_radiation_input(name, value)
    if number < 0.0:
        raise RadiationInputError(name + " must be nonnegative, received " + repr(number))
    return number


def _positive(name, value):
    number = _finite_radiation_input(name, value)
    if number <= 0.0:
        raise RadiationInputError(name + " must be positive, received " + repr(number))
    return number


def _unit_interval(name, value):
    number = _finite_radiation_input(name, value)
    if not 0.0 <= number <= 1.0:
        raise RadiationInputError(
            name + " must lie in the closed interval 0 to 1, received " + repr(number)
        )
    return number


@dataclass(frozen=True)
class RadiationConfig:
    """Greenhouse latitude, longitude and fixed local offset in hours east of UTC."""

    latitude_deg: float | None = None
    longitude_deg: float | None = None
    utc_offset_hours: float | None = None

    def __post_init__(self):
        site = {
            "latitude_deg": self.latitude_deg,
            "longitude_deg": self.longitude_deg,
            "utc_offset_hours": self.utc_offset_hours,
        }
        _require_joint("site coordinates", site)
        latitude = _finite_radiation_input("latitude_deg", self.latitude_deg)
        if abs(latitude) > ASTROG_LATITUDE_LIMIT_DEG:
            raise RadiationInputError(
                "ASTROG requires latitude_deg from -67 to 67, received " + repr(latitude)
            )
        longitude = _finite_radiation_input("longitude_deg", self.longitude_deg)
        if not -180.0 <= longitude <= 180.0:
            raise RadiationInputError(
                "longitude_deg must lie in -180 to 180, received " + repr(longitude)
            )
        offset = _finite_radiation_input("utc_offset_hours", self.utc_offset_hours)
        if not -14.0 <= offset <= 14.0:
            raise RadiationInputError(
                "utc_offset_hours must lie in -14 to 14, received " + repr(offset)
            )


def _require_joint(label, group):
    missing = [name for name, value in group.items() if value is None]
    if missing:
        raise RadiationInputError(f"Missing fields for {label} ({', '.join(missing)})")


@dataclass(frozen=True)
class RadiationState:
    """Above-canopy PAR and shortwave components, per unit ground area."""

    direct_par_umol_m2_s: float
    diffuse_par_umol_m2_s: float
    direct_sw_w_m2: float
    diffuse_sw_w_m2: float
    sine_solar_elevation: float

    @property
    def has_beam(self):
        """True when either series carries a positive direct component."""
        return self.direct_par_umol_m2_s > 0.0 or self.direct_sw_w_m2 > 0.0


@dataclass(frozen=True)
class _SolarGeometry:
    sine_elevation: float


def _date_corrected_solar_constant(day_number):
    """Return ASTROG's solar irradiance in W m-2 normal to the beam.

    The annual cycle is 365 days (ASTROG, page IV-5).
    """
    return 1370.0 * (1.0 + 0.033 * math.cos(2.0 * _ASTROG_PI * day_number / 365.0))


def _solar_geometry(timestamp, config):
    """Calculate the SUNPOS sine of solar elevation using ASTROG declination.

    The equations follow ASTROG page IV-5, ASKAM page II-3 and SUNPOS page IV-6.

        DECL   = -ASIN( SIN(23.45*RADN)*COS(2.*PI*(DAYNR+10.)/365.) )
        SINLD  = SIN(LAT) * SIN(DECL)
        COSLD  = COS(LAT) * COS(DECL)
        TIMCOR = LONG/15. - UTC_OFFSET
        SOLHR  = HOUR + TIMCOR
        SINELV = SINLD + COSLD*COS(2*PI*(SOLHR+12.)/24.)

    Declination uses a fixed 365-day cycle. The civil time is read in the
    greenhouse's fixed UTC offset. SINELV is zero at or below the horizon.
    """
    if not isinstance(timestamp, datetime):
        raise RadiationInputError(
            "timestamp must be a datetime, received " + repr(type(timestamp).__name__)
        )
    if timestamp != timestamp:
        raise RadiationInputError("timestamp must be a valid datetime")

    offset_hours = _finite_radiation_input("utc_offset_hours", config.utc_offset_hours)
    if timestamp.tzinfo is not None and timestamp.utcoffset() is not None:
        local = timestamp.astimezone(timezone(timedelta(hours=offset_hours)))
    else:
        local = timestamp

    day_number = local.timetuple().tm_yday
    civil_hour = (
        local.hour
        + local.minute / 60.0
        + (local.second + local.microsecond / 1.0e6) / 3600.0
    )

    latitude_rad = _finite_radiation_input("latitude_deg", config.latitude_deg) * _ASTROG_RADN
    longitude_deg = _finite_radiation_input("longitude_deg", config.longitude_deg)

    declination = -math.asin(
        math.sin(23.45 * _ASTROG_RADN)
        * math.cos(2.0 * _ASTROG_PI * (day_number + 10.0) / 365.0)
    )
    seasonal_offset = math.sin(latitude_rad) * math.sin(declination)
    elevation_amplitude = math.cos(latitude_rad) * math.cos(declination)

    solar_hour = civil_hour + (longitude_deg / 15.0 - offset_hours)
    sine_elevation = seasonal_offset + elevation_amplitude * math.cos(
        2 * _SUNPOS_PI * (solar_hour + 12.0) / 24.0
    )
    if not math.isfinite(sine_elevation):
        raise RadiationInputError(
            "The solar geometry is not finite for timestamp " + repr(timestamp)
        )
    if sine_elevation < 0.0:
        sine_elevation = 0.0
    return _SolarGeometry(sine_elevation=sine_elevation)


def _diffuse_fraction_de_bilt(solar_constant_w_m2, outside_global_w_m2, sine_elevation):
    """Estimate the diffuse fraction of outdoor horizontal irradiance.

    FRACDF in Gijzen (1992), page IV-7, uses atmospheric transmission and a
    lower bound that depends on solar elevation.

        SO     = SOLARC * SINELV
        ATMTR  = GLRADO/SO
        FRACDF = 1.47 - 1.66 * ATMTR
        IF (ATMTR .LE. 0.35 .AND. ATMTR .GT. 0.22) FRACDF = 1. - 6.4*(ATMTR-0.22)**2
        IF (ATMTR .LE. 0.22)                       FRACDF = 1.
        FRACDF = AMAX1( FRACDF, 0.15+0.85*(1.-EXP(-0.1/SINELV)) )

    The empirical relation comes from hourly observations at De Bilt in
    1961–1977 (De Jong 1980, cited in Spitters et al. 1986).
    """
    extraterrestrial = solar_constant_w_m2 * sine_elevation
    if extraterrestrial <= 0.0 or not math.isfinite(extraterrestrial):
        raise SolarGeometryUnavailable(
            "FRACDF requires finite, positive extraterrestrial irradiance"
        )
    atmospheric_transmission = outside_global_w_m2 / extraterrestrial
    if not math.isfinite(atmospheric_transmission):
        raise RadiationInputError(
            "The atmospheric transmission ratio is not finite for outside shortwave "
            + repr(outside_global_w_m2) + " W m-2."
        )
    fraction = 1.47 - 1.66 * atmospheric_transmission
    if 0.22 < atmospheric_transmission <= 0.35:
        fraction = 1.0 - 6.4 * (atmospheric_transmission - 0.22) ** 2
    elif atmospheric_transmission <= 0.22:
        fraction = 1.0
    return max(fraction, 0.15 + 0.85 * (1.0 - math.exp(-0.1 / sine_elevation)))


def partition_outside_radiation(
    *, timestamp, utc_offset_hours_east, global_horizontal_w_m2,
    sine_solar_elevation,
):
    """Split daylight outdoor horizontal shortwave irradiance in W m-2.

    FRACDF uses the SUNPOS sine of solar elevation and the ASTROG solar
    irradiance for the date in the greenhouse's fixed UTC offset.
    """
    def number(name, value):
        if type(value) not in (int, float):
            raise RadiationInputError(name + " must be a finite real number")
        try:
            return _finite_radiation_input(name, value)
        except OverflowError as exc:
            raise RadiationInputError(name + " must be finite") from exc

    global_sw = number("global_horizontal_w_m2", global_horizontal_w_m2)
    sine = number("sine_solar_elevation", sine_solar_elevation)
    offset = number("utc_offset_hours_east", utc_offset_hours_east)
    if global_sw <= 0.0:
        raise RadiationInputError("global_horizontal_w_m2 must be positive")
    if not -1.0 <= sine <= 1.0:
        raise RadiationInputError("sine_solar_elevation must lie in [-1, 1]")
    if not -12.0 <= offset <= 14.0:
        raise RadiationInputError("utc_offset_hours_east must lie in [-12, 14]")
    if (not isinstance(timestamp, datetime) or timestamp != timestamp
            or timestamp.utcoffset() is None):
        raise RadiationInputError("timestamp must be an aware datetime")
    if sine <= 0.0:
        raise UnresolvedDiffuseFraction("FRACDF requires the sun above the horizon")
    local = timestamp.astimezone(timezone(timedelta(hours=offset)))
    day_number = local.timetuple().tm_yday
    solar_constant = _date_corrected_solar_constant(day_number)

    fraction = _unit_interval("outside diffuse fraction", _diffuse_fraction_de_bilt(
        solar_constant, global_sw, sine,
    ))
    diffuse = fraction * global_sw
    direct = global_sw - diffuse
    return {
        "direct_horizontal_w_m2": direct,
        "diffuse_horizontal_w_m2": diffuse,
    }


def partition_radiation(
    *,
    timestamp,
    par_umol_m2_s,
    sw_inside_w_m2,
    config,
    indoor_diffuse_fraction,
):
    """Apply the greenhouse diffuse fraction to above-canopy PAR and shortwave.

    Diffuse PAR and shortwave are the fraction times their respective totals.
    The direct component is the remainder and requires the sun above the horizon.
    """
    if not isinstance(config, RadiationConfig):
        raise RadiationInputError(
            "config must be a RadiationConfig, received " + repr(type(config).__name__)
        )
    par_total = _non_negative("par_umol_m2_s", par_umol_m2_s)
    sw_total = _non_negative("sw_inside_w_m2", sw_inside_w_m2)

    geometry = _solar_geometry(timestamp, config)
    sine = geometry.sine_elevation

    if par_total == 0.0 and sw_total == 0.0:
        return RadiationState(
            direct_par_umol_m2_s=0.0,
            diffuse_par_umol_m2_s=0.0,
            direct_sw_w_m2=0.0,
            diffuse_sw_w_m2=0.0,
            sine_solar_elevation=sine,
        )

    if indoor_diffuse_fraction is None:
        raise UnresolvedDiffuseFraction(
            "indoor_diffuse_fraction is required when indoor irradiance is positive"
        )
    fraction = _unit_interval("indoor_diffuse_fraction", indoor_diffuse_fraction)

    diffuse_par = par_total * fraction
    diffuse_sw = sw_total * fraction
    direct_par = par_total - diffuse_par
    direct_sw = sw_total - diffuse_sw

    if (direct_par > 0.0 or direct_sw > 0.0) and sine <= 0.0:
        raise SolarGeometryUnavailable(
            "Direct irradiance requires the sun above the horizon"
        )

    return RadiationState(
        direct_par_umol_m2_s=direct_par,
        diffuse_par_umol_m2_s=diffuse_par,
        direct_sw_w_m2=direct_sw,
        diffuse_sw_w_m2=diffuse_sw,
        sine_solar_elevation=sine,
    )


@dataclass(frozen=True)
class LayerIrradiance:
    """Incident PAR for one canopy layer, per unit leaf area.

    The sunlit fraction is the share of leaf area reached by the direct
    beam. Sunlit and shaded PAR are in umol photons m-2 leaf s-1.
    """

    sunlit_fraction: float
    shaded_par_umol_m2_leaf_s: float
    sunlit_par_umol_m2_leaf_s: float


@dataclass(frozen=True)
class Interception:
    """Shortwave intercepted by the canopy in W m-2 of ground area."""

    intercepted_sw_w_m2: float


def _bin_mean_exp(k, lai_top, lai_layer):
    """Return the mean of exp(-k L) over the layer.

    The cumulative leaf area index L ranges from lai_top to lai_top + lai_layer.
    A layer with zero leaf area takes the value at lai_top.
    """
    top = math.exp(-k * lai_top)
    x = k * lai_layer
    if x <= 0.0:
        return top
    return top * (-math.expm1(-x)) / x


def _beam_extinction(radiation):
    sine = radiation.sine_solar_elevation
    if sine is None or sine <= 0.0:
        raise SolarGeometryUnavailable(
            "Beam extinction requires positive sine of solar elevation, received " + repr(sine)
        )
    kb = SPHERICAL_PROJECTION / sine
    if not math.isfinite(kb):
        raise SolarGeometryUnavailable(
            "The beam extinction coefficient is not finite at sine of solar elevation "
            + repr(sine) + "."
        )
    return kb


def layer_irradiance(*, lai_above, lai_layer, radiation, k_diffuse):
    """Incident PAR on shaded and sunlit leaves of one canopy layer.

    The two leaf area indices measure area above and within the layer in
    m2 leaf per m2 ground. Shaded and sunlit leaves receive the same diffuse
    PAR per unit leaf area. Sunlit leaves also receive the direct flux
    projected onto them. Their fraction is the layer mean of exp(-kb * L),
    where kb is the beam extinction coefficient and L is the cumulative
    leaf area index.
    """
    lai_above = _non_negative("lai_above", lai_above)
    lai_layer = _non_negative("lai_layer", lai_layer)
    kd = _positive("k_diffuse", k_diffuse)
    if not isinstance(radiation, RadiationState):
        raise RadiationInputError(
            "radiation must be a RadiationState from partition_radiation(), received "
            + repr(type(radiation).__name__)
        )

    diffuse_leaf = radiation.diffuse_par_umol_m2_s * kd * _bin_mean_exp(kd, lai_above, lai_layer)
    beam = radiation.direct_par_umol_m2_s
    if beam <= 0.0:
        return LayerIrradiance(
            sunlit_fraction=0.0,
            shaded_par_umol_m2_leaf_s=diffuse_leaf,
            sunlit_par_umol_m2_leaf_s=diffuse_leaf,
        )

    kb = _beam_extinction(radiation)
    sunlit_fraction = _bin_mean_exp(kb, lai_above, lai_layer)
    return LayerIrradiance(
        sunlit_fraction=sunlit_fraction,
        shaded_par_umol_m2_leaf_s=diffuse_leaf,
        sunlit_par_umol_m2_leaf_s=diffuse_leaf + kb * beam,
    )


def canopy_interception(*, leaf_area_index, radiation, k_diffuse):
    """Calculate shortwave intercepted by the canopy before leaf absorption.

        intercepted = B * (1 - exp(-kb * LAI)) + D * (1 - exp(-kd * LAI))

    B and D are direct and diffuse shortwave irradiance above the canopy.
    kb and kd are the respective extinction coefficients.
    """
    lai = _non_negative("leaf_area_index", leaf_area_index)
    kd = _positive("k_diffuse", k_diffuse)
    if not isinstance(radiation, RadiationState):
        raise RadiationInputError(
            "radiation must be a RadiationState from partition_radiation(), received "
            + repr(type(radiation).__name__)
        )

    diffuse_share = -math.expm1(-kd * lai)
    if radiation.has_beam:
        beam_share = -math.expm1(-_beam_extinction(radiation) * lai)
    else:
        beam_share = 0.0

    return Interception(
        intercepted_sw_w_m2=(
            radiation.diffuse_sw_w_m2 * diffuse_share
            + radiation.direct_sw_w_m2 * beam_share
        ),
    )


def _fraction(name, value):
    value = float(value)
    if not math.isfinite(value) or not 0 <= value <= 1:
        raise ValueError(f'{name} must be finite and in [0, 1]')
    return value


def transfer_components(beam, diffuse, *, transmission, haze):
    """Transmit direct and diffuse shortwave irradiance through glazing."""
    transmission = _fraction('transmission', transmission)
    haze = _fraction('haze', haze)
    beam, diffuse = float(beam), float(diffuse)
    if not all(math.isfinite(x) and x >= 0 for x in (beam, diffuse)):
        raise ValueError('nonnegative finite horizontal components are required')
    new_beam = beam * (transmission * (1 - haze))
    new_diffuse = diffuse * transmission
    new_diffuse += beam * transmission * haze
    return new_beam, new_diffuse


def partition_measured_indoor(
    *, timestamp, inside_w_m2, outside_w_m2, site, glazing_transmission, glazing_haze,
):
    """Return the diffuse share of measured indoor shortwave irradiance (W m-2).

    Indoor irradiance is diffuse at or below the horizon or when outdoor
    irradiance is zero.
    """
    inside_w_m2, outside_w_m2 = float(inside_w_m2), float(outside_w_m2)
    if not all(math.isfinite(x) and x >= 0 for x in (inside_w_m2, outside_w_m2)):
        raise ValueError('indoor and outdoor radiation must be finite and nonnegative')
    config = RadiationConfig(**site)
    if timestamp.tzinfo is None or timestamp.utcoffset() is None:
        timestamp = timestamp.replace(tzinfo=timezone(timedelta(hours=site['utc_offset_hours'])))
    geometry = _solar_geometry(timestamp, config)
    _fraction('glazing_transmission', glazing_transmission)
    _fraction('glazing_haze', glazing_haze)
    if inside_w_m2 == 0:
        return 0.0
    if geometry.sine_elevation <= 0 or outside_w_m2 == 0:
        return 1.0
    outside = partition_outside_radiation(
        timestamp=timestamp, utc_offset_hours_east=site['utc_offset_hours'],
        global_horizontal_w_m2=outside_w_m2,
        sine_solar_elevation=geometry.sine_elevation)
    beam, diffuse = transfer_components(
        outside['direct_horizontal_w_m2'], outside['diffuse_horizontal_w_m2'],
        transmission=glazing_transmission, haze=glazing_haze)
    if beam + diffuse <= 0:
        raise ValueError('glazing transmits no shortwave while indoor irradiance is positive')
    return diffuse / (beam + diffuse)


WATER_TO_DRY_AIR_MASS_RATIO = 0.622
DRY_AIR_GAS_CONSTANT_J_KG_K = 287.05
GRAVITY_M_S2 = 9.80665


@dataclass(frozen=True)
class CoupledEnergyBalanceConfig:
    """Leaf exchange coefficients and canopy temperature solver settings."""

    characteristic_length_m: float
    heat_exchange_sides: float
    wet_surface_fraction: float
    mixed_convection_exponent: float
    vapour_exchange_sides: float = 1.0
    wet_exchange_sides: float = 2.0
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
        exchange_coefficients = (
            self.characteristic_length_m,
            self.heat_exchange_sides,
            self.wet_surface_fraction,
            self.mixed_convection_exponent,
        )
        if not all(math.isfinite(float(value)) for value in exchange_coefficients):
            raise ValueError("leaf exchange coefficients must be finite")
        positive_values = (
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
        if self.maximum_iterations < 1 or self.bracket_scan_points < 3:
            raise ValueError("solver iteration and scan counts are too small")
        if self.minimum_temperature_k >= self.maximum_temperature_k:
            raise ValueError("minimum temperature must be lower than maximum temperature")


def build_tomato_energy_balance_config() -> CoupledEnergyBalanceConfig:
    """Define heat and vapour exchange coefficients for tomato leaves."""
    return CoupledEnergyBalanceConfig(
        # Kimura et al. (2020) used a 7 cm by 5 cm artificial tomato leaf.
        # DOI 10.1016/j.agrformet.2019.107773
        characteristic_length_m=0.05,
        heat_exchange_sides=2.0,
        wet_surface_fraction=0.50,
        mixed_convection_exponent=3.0,
        vapour_exchange_sides=1.0,
        wet_exchange_sides=2.0,
    )


@dataclass(frozen=True)
class EnergyBalanceForcing:
    """Environmental state and active canopy area for one timestep."""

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
    """Ground-area radiation components at one candidate leaf temperature."""

    absorbed_shortwave_w_m2: float
    net_longwave_w_m2: float


@dataclass(frozen=True)
class MixedConvectionTransfer:
    """Leaf-scale heat and vapour boundary-layer transfer state."""

    heat_resistance_s_m_leaf: float
    vapour_resistance_s_m_leaf: float


@dataclass(frozen=True)
class EnergyBalanceResult:
    """Canopy energy balance on a greenhouse-floor-area basis."""

    leaf_temperature_k: float
    net_radiation_w_m2: float
    sensible_heat_w_m2: float
    transpiration_latent_heat_w_m2: float
    condensation_latent_heat_w_m2: float
    net_latent_heat_w_m2: float
    residual_w_m2: float
    termination_code: str
    converged: bool


RadiationFunction = Callable[[float], RadiationComponents]
StomatalConductanceFunction = Callable[[float], float]


def saturation_vapour_pressure_pa(temperature_c: float) -> float:
    """Buck saturation vapour pressure over liquid water in Pa."""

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
    """Return temperature-dependent dry-air transport properties."""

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
    """Return heat and vapour boundary-layer resistances in s/m of leaf area.

    Forced transfer uses the flat-plate mean Nusselt correlation. Natural
    transfer uses the Churchill-Chu plate correlation. The two positive
    contributions are combined by a power sum.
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

    return MixedConvectionTransfer(
        heat_resistance_s_m_leaf=float(heat_resistance),
        vapour_resistance_s_m_leaf=float(vapour_resistance),
    )


def _nominal_coefficients(config: CoupledEnergyBalanceConfig) -> dict[str, float]:
    return {
        "characteristic_length_m": float(config.characteristic_length_m),
        "heat_exchange_sides": float(config.heat_exchange_sides),
        "wet_surface_fraction": float(config.wet_surface_fraction),
        "mixed_convection_exponent": float(config.mixed_convection_exponent),
    }


def _exchange_area_indices(
    active_lai: float,
    config: CoupledEnergyBalanceConfig,
    coefficients: dict[str, float],
) -> tuple[float, float, float]:
    """Return heat, vapour and wet leaf exchange areas per unit floor area."""
    return (
        active_lai * max(0.0, coefficients["heat_exchange_sides"]),
        active_lai * max(0.0, config.vapour_exchange_sides),
        active_lai * max(0.0, config.wet_exchange_sides)
        * min(1.0, max(0.0, coefficients["wet_surface_fraction"])),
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
    """Return non-negative stomatal transpiration and wet deposition."""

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
    """Evaluate radiation and heat exchange at the same leaf temperature."""

    forcing = forcing.normalized()
    coefficients = _nominal_coefficients(config)
    leaf_temperature_k = float(leaf_temperature_k)
    if not math.isfinite(leaf_temperature_k) or leaf_temperature_k <= 0.0:
        raise ValueError("leaf_temperature_k must be finite and positive")

    transfer = mixed_convection_transfer(
        leaf_temperature_k=leaf_temperature_k,
        air_temperature_k=forcing.air_temperature_k,
        air_speed_m_s=forcing.air_speed_m_s,
        characteristic_length_m=coefficients["characteristic_length_m"],
        pressure_pa=config.air_pressure_pa,
        specific_heat_j_kg_k=config.air_specific_heat_j_kg_k,
        combination_exponent=coefficients["mixed_convection_exponent"],
    )
    air_density = config.air_pressure_pa / (
        DRY_AIR_GAS_CONSTANT_J_KG_K * forcing.air_temperature_k
    )

    active_lai = forcing.active_lai
    (
        heat_exchange_area_index,
        vapour_exchange_area_index,
        wet_exchange_area_index,
    ) = _exchange_area_indices(active_lai, config, coefficients)

    if active_lai <= 1.0e-12:
        return EnergyBalanceResult(
            leaf_temperature_k=forcing.air_temperature_k,
            net_radiation_w_m2=0.0,
            sensible_heat_w_m2=0.0,
            transpiration_latent_heat_w_m2=0.0,
            condensation_latent_heat_w_m2=0.0,
            net_latent_heat_w_m2=0.0,
            residual_w_m2=0.0,
            termination_code="temperature_evaluation",
            converged=True,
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

    stomatal_conductance_m_s_ground = float(
        stomatal_conductance_function(leaf_temperature_k)
    )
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
        saturation_vapour_pressure_pa(air_temperature_c)
        * forcing.relative_humidity_fraction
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
        termination_code="temperature_evaluation",
        converged=False,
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
    """Bracket the energy-balance root and solve it by bisection."""
    lower_result = evaluate(lower_temperature_k)
    upper_result = evaluate(upper_temperature_k)
    if abs(lower_result.residual_w_m2) <= config.residual_tolerance_w_m2:
        return replace(
            lower_result,
            termination_code="lower_endpoint_root",
            converged=True,
        )
    if abs(upper_result.residual_w_m2) <= config.residual_tolerance_w_m2:
        return replace(
            upper_result,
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

    if lower_result.residual_w_m2 * upper_result.residual_w_m2 > 0.0:
        previous_temperature_k = lower_temperature_k
        previous_result = lower_result
        bracket_found = False
        for index in range(1, config.bracket_scan_points):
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
                termination_code="root_not_bracketed",
                converged=False,
            )

    for _ in range(1, config.maximum_iterations + 1):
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
                termination_code="bisection_residual_tolerance",
                converged=True,
            )
        if abs(upper - lower) <= config.temperature_tolerance_k:
            residual_closed = (
                abs(best_result.residual_w_m2)
                <= config.residual_tolerance_w_m2
            )
            return replace(
                best_result,
                termination_code=(
                    "bisection_temperature_tolerance"
                    if residual_closed
                    else "temperature_tolerance_without_residual_closure"
                ),
                converged=residual_closed,
            )
        if lower_residual * midpoint_result.residual_w_m2 <= 0.0:
            upper = midpoint
        else:
            lower = midpoint
            lower_residual = midpoint_result.residual_w_m2

    return replace(
        best_result,
        termination_code="maximum_iterations_reached",
        converged=False,
    )


def _failure_result(
    forcing: EnergyBalanceForcing,
    termination_code: str,
) -> EnergyBalanceResult:
    """Report the air temperature and failed fluxes when the solver raises."""

    air_temperature_k = float(forcing.air_temperature_k)
    return EnergyBalanceResult(
        leaf_temperature_k=air_temperature_k,
        net_radiation_w_m2=math.nan,
        sensible_heat_w_m2=math.nan,
        transpiration_latent_heat_w_m2=math.nan,
        condensation_latent_heat_w_m2=math.nan,
        net_latent_heat_w_m2=math.nan,
        residual_w_m2=math.nan,
        termination_code=termination_code,
        converged=False,
    )


def solve_coupled_energy_balance(
    *,
    forcing: EnergyBalanceForcing,
    config: CoupledEnergyBalanceConfig,
    radiation_function: RadiationFunction,
    stomatal_conductance_function: StomatalConductanceFunction,
) -> EnergyBalanceResult:
    """Find the canopy temperature that closes the energy balance."""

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
) -> dict[str, float]:
    """Report net canopy radiation in W per square metre of greenhouse floor."""
    return {"net_radiation_W_m2": result.net_radiation_w_m2}


# --- Tomato leaf physiology: C3 temperature response, FvCB and stomata ---
# Units: K; energies J mol-1; entropy J mol-1 K-1. Ci/Ca/Gamma*/Kc are
# umol mol-1. Oxygen and Ko use the same concentration units.
# Temperature forms: Medlyn et al. (2002),
# doi:10.1046/j.1365-3040.2002.00891.x. Rubisco kinetics: Bernacchi
# et al. (2001), doi:10.1111/j.1365-3040.2001.00668.x.

R_GAS = 8.314462618
T_REF_K = 298.15

# Temperature-response coefficients for C3 leaf photosynthesis (25 C reference).
C3_TEMPERATURE_RESPONSE = {
    "R": 8.314,
    "V_Ha": 91185.0, "V_Hd": 202900.0, "V_S": 650.0,
    "J_Ha": 79500.0, "J_Hd": 201000.0, "J_S": 650.0,
    "Rd_Q10": 2.0,
    "gamma_star_25": 42.75, "gamma_star_Ha": 37830.0,
    "Kc_25": 404.9, "Kc_Ha": 79430.0,
    "Ko_25": 278.4, "Ko_Ha": 36380.0,
}

TOMATO_LIGHT_RESPONSE = {
    "floor_percent": 31.0, "span_percent": 69.0,
    # Qian et al. (2012), Eq. (5), p. 68.
    "slope": 0.009, "midpoint_umol_m2_s": 500.0,
    "reference_par_umol_m2_s": 1500.0,
}


def light_activation_factor(par: float, parameters: dict | None) -> float:
    """Empirical Vcmax light factor; an optional saturation reference has factor 1.

    PAR is incident PPFD (umol photons m-2 leaf s-1). With a reference,
    f(min(PAR, reference))/f(reference) preserves the capacity fitted at that
    light level. This factor acts on Vcmax only; J uses its own light equation.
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
    """Multiplier equal to one at 25 C; no implicit Celsius conversion."""
    t = _temperature(temperature_k)
    if not math.isfinite(activation_energy) or activation_energy < 0 or not math.isfinite(gas_constant) or gas_constant <= 0:
        raise ValueError("invalid Arrhenius energy or gas constant")
    return math.exp(activation_energy / gas_constant * (1.0 / T_REF_K - 1.0 / t))


def peaked_arrhenius_factor(temperature_k: float, activation_energy: float,
                            deactivation_energy: float, entropy: float,
                            gas_constant: float = R_GAS) -> float:
    """Modified Arrhenius multiplier normalized at 25 C, evaluated in log space."""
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
    """Nonrectangular hyperbola, including its finite theta=0 limit."""
    if not all(math.isfinite(x) for x in (par, jmax, alpha, theta)):
        raise ValueError("electron transport inputs must be finite")
    if jmax < 0 or not 0 <= alpha <= 1 or not 0 <= theta <= 1:
        raise ValueError("electron transport requires Jmax >= 0 and alpha, theta in [0, 1]")
    light = alpha * max(0.0, par)
    if light == 0.0 or jmax == 0.0:
        return 0.0
    total = light + jmax
    root = math.sqrt(max(0.0, total * total - 4.0 * theta * light * jmax))
    # Rationalizing avoids both division by theta and low-light cancellation.
    return 2.0 * light * jmax / (total + root)


class LeafExchange(NamedTuple):
    net_assimilation: float
    gsw_mol: float


def solve_leaf_exchange(*, ca: float, vcmax: float, j: float, rd: float,
                        gamma_star: float, kc: float, ko: float, oxygen: float,
                        slope: float, intercept: float, vpd_kpa: float,
                        leuning_d0_kpa: float) -> LeafExchange:
    """Solve FvCB photosynthesis, Leuning conductance and signed CO2 diffusion."""
    if not math.isfinite(vpd_kpa) or vpd_kpa < 0:
        raise ValueError("leaf vapour pressure deficit must be finite and nonnegative in kPa")
    if not math.isfinite(leuning_d0_kpa) or leuning_d0_kpa <= 0:
        raise ValueError("Leuning D0 must be finite and positive in kPa")
    values = (ca, vcmax, j, rd, gamma_star, kc, ko, oxygen, slope, intercept)
    if not all(math.isfinite(x) for x in values):
        raise ValueError("leaf gas-exchange inputs must be finite")
    if ca <= 0 or kc <= 0 or ko <= 0 or gamma_star <= 0:
        raise ValueError("CO2 and kinetic constants must be positive")
    if min(vcmax, j, rd, oxygen, slope, intercept) < 0:
        raise ValueError("capacities and conductance must be nonnegative")
    g_min = max(1e-9, intercept)
    michaelis = kc * (1.0 + oxygen / ko)

    def state(ci: float) -> tuple[float, float, float]:
        # Farquhar, von Caemmerer & Berry (1980), doi:10.1007/BF00386231.
        # Select the limiting carboxylation rate BEFORE the photorespiratory
        # factor. Below Gamma*, min(Ac, Aj) would reverse the limitation and
        # could even predict light-driven losses in darkness when J is zero.
        gross = min(vcmax / (ci + michaelis), j / (4.0 * ci + 8.0 * gamma_star)) * (ci - gamma_star)
        net = gross - rd
        if net <= 0.0 or ca <= gamma_star:
            gsw = g_min
        else:
            gsw = max(1e-9, intercept
                      + slope * net / ((ca - gamma_star) * (1.0 + vpd_kpa / leuning_d0_kpa)))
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
    # Evaluate at the returned Ci, never at the previous iteration's state.
    ci = 0.5 * (low + high)
    residual, net, gsw = state(ci)
    if abs(residual) > 1e-4:
        raise ArithmeticError("leaf CO2 supply-demand solve did not converge")
    return LeafExchange(net, gsw)


# --- Tomato growth and TOMSIM dry matter allocation ---
# De Koning (1994), doi:10.18174/205947, sections 5.3-5.6 and 7.3.
# TOMSIM allocation and root coefficients: Heuvelink (1996),
# doi:10.18174/206832, chapter 6.1. Organ stocks are g DW/m2 floor;
# assimilation and reserve are g CH2O/m2 floor, with ASRQ conversion costs.

def _finite(value, name, minimum=None, strictly_positive=False):
    value = float(value)
    if not math.isfinite(value):
        raise ValueError(f"{name} must be finite")
    if minimum is not None and value < minimum:
        raise ValueError(f"{name} must be >= {minimum}")
    if strictly_positive and value <= 0:
        raise ValueError(f"{name} must be positive")
    return value


def tomsim_potential_fruit_growth_g_per_day(development, relative_potential_fruit_weight=1.0):
    """One fruit's Richards sink, Heuvelink (1996), Ch.5.5 Eq.5, p.189.

    The published expression is already g DW per fruit per DAY as a function
    of developmental stage. Do not multiply it by the development rate.
    The cultivar multiplier scales a; it is not a final-fruit-mass ceiling.
    Source parameters: a=.138, b=4.34, c=.278, d=1.31 (105 C dry-mass basis).
    """
    stage = _finite(development, 'TOMSIM fruit development', minimum=0)
    relative = _finite(relative_potential_fruit_weight, 'relative potential fruit weight', strictly_positive=True)
    if stage >= 1.0:
        return 0.0
    a, b, c, d = .138, 4.34, .278, 1.31
    z = b * (stage - c)
    return (relative * a * b * (1.0 + math.exp(-z)) ** (1.0 / (1.0 - d))
            / ((d - 1.0) * (math.exp(z) + 1.0)))


def tomsim_fruit_development_rate_per_day(development, mean_temperature_c):
    """Counter organ development, Heuvelink (1996), Ch.5.5 Eq.3, p.189.

    Temperature is the trailing 24 h greenhouse-air mean. The potential
    curve above and this clock together determine the fruit growth period.
    """
    stage = _finite(development, 'TOMSIM organ development', minimum=0)
    temperature = _finite(mean_temperature_c, 'TOMSIM 24 h air temperature', strictly_positive=True)
    rate = .0181 + math.log(temperature / 20.) * (
        .0392 - .213 * stage + .451 * stage ** 2 - .240 * stage ** 3)
    if rate < 0:
        raise ValueError('TOMSIM organ development rate is negative at this temperature and stage')
    return rate


@dataclass(frozen=True)
class TomatoGrowthParameters:
    """TOMSIM growth and maintenance respiration (Heuvelink 1996, Table 1)."""

    leaf_growth_respiration: float
    stem_growth_respiration: float
    root_growth_respiration: float
    fruit_growth_respiration: float
    leaf_maintenance_s: float
    stem_maintenance_s: float
    root_maintenance_s: float
    fruit_maintenance_s: float
    max_internal_step_s: float
    relative_potential_vegetative_growth: float
    maintenance_q10: float = 2.0
    rgr_window_days: float = 5.0

    @classmethod
    def for_model(cls, *, max_internal_step_s, relative_potential_vegetative_growth):
        """Set TOMSIM carbon costs (Heuvelink 1996, Ch. 6.1, Table 1, p. 236)."""
        return cls(
            leaf_growth_respiration=.39, stem_growth_respiration=.45,
            root_growth_respiration=.39, fruit_growth_respiration=.37,
            leaf_maintenance_s=.03 / 86400, stem_maintenance_s=.015 / 86400,
            root_maintenance_s=.01 / 86400, fruit_maintenance_s=.01 / 86400,
            max_internal_step_s=max_internal_step_s,
            relative_potential_vegetative_growth=relative_potential_vegetative_growth,
        )

    def __post_init__(self):
        for name, value in asdict(self).items():
            _finite(value, name, minimum=0)
        for name in ('maintenance_q10', 'rgr_window_days', 'max_internal_step_s',
                     'relative_potential_vegetative_growth'):
            _finite(getattr(self, name), name, strictly_positive=True)


@dataclass
class FruitState:
    """One representative shoot's fruit with a fixed floor-area multiplicity."""

    represented_fruits_per_m2: float
    development: float = 0.0
    dry_weight_g_per_fruit: float = 0.0
    status: str = "growing"


class CropRelativeGrowthRate:
    """Time-weighted rate of structural growth (Heuvelink 1996, pp. 108–109).

    Each interval contributes log(1 + growth / starting dry mass), using
    structural dry mass gained after maintenance. The mean of the completed
    24 h periods determines TOMSIM maintenance respiration.
    """

    DAY_SECONDS = 86400.0
    def __init__(self, window_days=5.0):
        days = _finite(window_days, "RGR window days", strictly_positive=True)
        if not days.is_integer():
            raise ValueError("RGR window must span a whole number of days")
        self.daily_rates = deque(maxlen=max(1, round(days)))
        self.day_integral = 0.0
        self.day_elapsed_s = 0.0

    def seconds_to_day_boundary(self):
        """Remaining seconds in the current 24 h growth period."""
        return max(0.0, self.DAY_SECONDS - self.day_elapsed_s)

    @property
    def mean_s(self):
        return sum(self.daily_rates) / len(self.daily_rates) if self.daily_rates else None

    def record(self, seconds, net_growth_g_m2, standing_dm_g_m2):
        h = _finite(seconds, "RGR interval", strictly_positive=True)
        mass = _finite(standing_dm_g_m2, "RGR standing dry mass", minimum=0)
        gain = _finite(net_growth_g_m2, "RGR net growth")
        if mass > 0 and gain > -mass:
            increment = math.log1p(gain / mass)
        elif mass == 0 and gain == 0:
            increment = 0.0
        else:
            raise ValueError("RGR requires positive surviving structural biomass")
        if h > self.seconds_to_day_boundary() + 1e-9:
            raise ValueError("the relative growth interval crosses its 24 h boundary")
        self.day_elapsed_s += h
        self.day_integral += increment
        if self.day_elapsed_s >= self.DAY_SECONDS - 1e-9:
            self.daily_rates.append(self.day_integral / self.DAY_SECONDS)
            self.day_integral = 0.0
            self.day_elapsed_s = 0.0

    def respiration_factor(self, response_s):
        """Use the full maintenance coefficient during the first 24 h."""
        value = self.mean_s
        return 1.0 if value is None else -math.expm1(-response_s * max(0.0, value))


def _positive_int(value, name, minimum=0):
    """Validate a finite whole-number count without a fruit-specific message."""
    value = _finite(value, name, minimum=minimum)
    if not value.is_integer():
        raise ValueError(f"{name} must be an integer")
    return int(value)


ANTHESIS_EVENT_FIELDS = ("time", "target_n_fruits", "truss_id")


def _normalize_anthesis_event(event):
    """Validate one explicit anthesis declaration; no timing is inferred here."""
    if not isinstance(event, dict):
        raise ValueError("each anthesis_schedule entry must be a mapping")
    unsupported = set(event) - set(ANTHESIS_EVENT_FIELDS)
    if unsupported:
        raise ValueError(f"unsupported anthesis fields: {sorted(unsupported)}")
    time = event.get("time")
    if not hasattr(time, "isoformat"):
        raise ValueError("anthesis event 'time' must be a datetime")
    target = _positive_int(event.get("target_n_fruits"), "target_n_fruits")
    truss_id = event.get("truss_id")
    if truss_id is not None:
        truss_id = _positive_int(truss_id, "truss_id", minimum=1)
        if truss_id < 1:
            raise ValueError("anthesis truss_id must be positive")
    return {"time": time, "target_n_fruits": target, "truss_id": truss_id}


def _normalize_anthesis_schedule(schedule):
    """Validate the declared first truss anthesis."""
    if not schedule or len(schedule) != 1:
        raise ValueError("declare one first-flower event for truss 1")
    first = _normalize_anthesis_event(schedule[0])
    if first["truss_id"] not in (None, 1):
        raise ValueError("the first-flower event must belong to truss 1")
    return [first]


class TomatoGrowth:
    """Track vegetative units and fruits per unit of greenhouse floor area."""

    def __init__(self, parameters, *, shoots_per_m2, initial_mean_temperature_c,
                 initial_leaf_g_m2, initial_stem_g_m2, initial_root_g_m2,
                 initial_buffer_g_m2, anthesis_schedule, phenology_parameters,
                 initial_vegetative_units, preanthesis_vegetative_schedule=None):
        self.parameters = parameters
        self.phenology_parameters = phenology_parameters
        self.anthesis_pruning_trusses = set()
        self.shoots_per_m2 = _finite(shoots_per_m2, "shoots_per_m2", strictly_positive=True)
        self.mean_temperature_c = _finite(initial_mean_temperature_c, "initial_mean_temperature_c")
        self._initial_air_temperature_c = self.mean_temperature_c
        self._pre_anthesis_temperature_history = []
        initial_leaf = _finite(initial_leaf_g_m2, "initial_leaf_g_m2", minimum=0)
        self.stem_g_m2 = _finite(initial_stem_g_m2, "initial_stem_g_m2", minimum=0)
        self.root_g_m2 = _finite(initial_root_g_m2, "initial_root_g_m2", minimum=0)
        self.buffer_g_m2 = _finite(initial_buffer_g_m2, "initial_buffer_g_m2", minimum=0)
        self.harvested_fruit_g_m2 = 0.0
        self.fruits = []
        self.trusses = []
        self.vegetative_units = []
        for unit_id, development, scale in initial_vegetative_units:
            ordinal = self._fruit_count(unit_id)
            stage = _finite(development, 'vegetative development', minimum=0)
            if ordinal < 1 or stage > 1 or any(u['unit_id'] == ordinal for u in self.vegetative_units):
                raise ValueError('vegetative unit IDs must be unique and positive, with development in [0,1]')
            self.vegetative_units.append(dict(unit_id=ordinal, development=stage,
                potential_scale=_finite(scale, 'vegetative potential scale', minimum=0),
                represented_shoots_per_m2=self.shoots_per_m2,
                leaf_g_m2=0.0, leaf_removed=False))
        self.preanthesis_vegetative_schedule = []
        occupied_units = {u['unit_id'] for u in self.vegetative_units}
        for event in preanthesis_vegetative_schedule or []:
            if not isinstance(event, dict) or set(event) != {'time', 'unit_id', 'potential_scale'}:
                raise ValueError('preanthesis vegetative entries require time, unit_id and potential_scale')
            ordinal = self._fruit_count(event['unit_id'])
            if ordinal not in (1, 2, 3) or ordinal in occupied_units:
                raise ValueError('preanthesis vegetative IDs must be unique unrepresented initial units 1–3')
            if not hasattr(event['time'], 'isoformat'):
                raise ValueError('preanthesis vegetative time must be a datetime')
            self.preanthesis_vegetative_schedule.append(dict(time=event['time'], unit_id=ordinal,
                potential_scale=_finite(event['potential_scale'], 'potential_scale', minimum=0)))
            occupied_units.add(ordinal)
        self.preanthesis_vegetative_schedule.sort(key=lambda event: event['time'])
        self._vegetative_trusses_started = set()
        self.elapsed_seconds = 0.0
        self.current_time = None
        self.anthesis_schedule = _normalize_anthesis_schedule(anthesis_schedule)
        self.rgr_history = CropRelativeGrowthRate(self.parameters.rgr_window_days)
        self._install_scheduled_truss(self.anthesis_schedule[0])
        self.anthesis_clock = None
        self._initialize_vegetative_mass_distribution(initial_leaf)

    def _install_scheduled_truss(self, event):
        """Create the declared truss record; anthesis time gates its use."""
        truss_id = event["truss_id"]
        if truss_id is None:
            truss_id = len(self.trusses) + 1
        while len(self.trusses) < truss_id:
            self.trusses.append(self._new_truss(len(self.trusses) + 1, 0))
        truss = self.trusses[truss_id - 1]
        if truss["anthesis_time"] is not None:
            raise ValueError(f"truss {truss_id} already has a declared anthesis")
        truss["target_n_fruits"] = event["target_n_fruits"]
        truss["anthesis_time"] = event["time"]
        truss["set_complete"] = event["target_n_fruits"] == 0
        event["truss_id"] = truss_id

    @staticmethod
    def _new_truss(truss_id, target_n_fruits):
        return {"truss_id": truss_id, "target_n_fruits": target_n_fruits,
                "n_set_fruits": 0, "set_complete": target_n_fruits == 0,
                "anthesis_time": None,
                "flower_progress": 0.0}

    @property
    def shoots_per_m2(self):
        return self._shoots_per_m2

    @shoots_per_m2.setter
    def shoots_per_m2(self, value):
        self._shoots_per_m2 = _finite(value, "shoots_per_m2", strictly_positive=True)

    @property
    def stem_root_g_m2(self):
        """Standing stem and root dry mass (g m-2)."""
        return self.stem_g_m2 + self.root_g_m2

    @property
    def leaf_g_m2(self):
        """Standing leaf dry mass (g m-2)."""
        return math.fsum(unit['leaf_g_m2'] for unit in self.vegetative_units)

    @property
    def open_trusses(self):
        """Trusses with retained flowers still to reach anthesis, oldest first."""
        return [t for t in self.trusses
                if not t["set_complete"] and t["target_n_fruits"] > 0]


    @property
    def active_fruits(self):
        return [fruit for fruit in self.fruits if fruit.status == "growing"]

    @property
    def fruit_g_m2(self):
        return sum(
            f.dry_weight_g_per_fruit * f.represented_fruits_per_m2 for f in self.active_fruits
        )

    def _initialize_vegetative_mass_distribution(self, leaf):
        """Allocate initial leaf dry mass among the existing vegetative units.

        C_j = integral(PVGR_j(D) / VDR_j(D), D=0..initial_D_j).
        The rates use the declared initial temperature.
        """
        if leaf == 0:
            return
        temperature = self._initial_air_temperature_c
        nodes, weights = np.polynomial.legendre.leggauss(16)
        cumulative = {}
        for unit in self.vegetative_units:
            stage = unit['development']
            scale = unit['potential_scale']
            if stage == 0 or scale == 0:
                cumulative[unit['unit_id']] = 0.0
                continue
            integrand = []
            for node, weight in zip(nodes, weights):
                development = stage * (float(node) + 1) / 2
                development_rate = tomsim_fruit_development_rate_per_day(development, temperature)
                fruit_potential = tomsim_potential_fruit_growth_g_per_day(
                    development, self.vegetative_potential_multiplier)
                if development_rate <= 0:
                    raise ValueError('initial organ development rate must be positive')
                integrand.append(float(weight) * fruit_potential / development_rate)
            cumulative[unit['unit_id']] = stage / 2 * math.fsum(integrand) * scale * 3.0
        floor_potentials = {unit['unit_id']: cumulative[unit['unit_id']]
                            * unit['represented_shoots_per_m2'] for unit in self.vegetative_units}
        total = math.fsum(floor_potentials.values())
        single_initial_unit = total == 0.0 and len(self.vegetative_units) == 1
        if single_initial_unit:
            # A transplant can already carry measured leaves while its only
            # declared basal unit has age zero. There is no distribution to
            # infer: all supplied stock belongs to that sole existing unit.
            fractions = {self.vegetative_units[0]['unit_id']: 1.0}
        elif not math.isfinite(total) or total <= 0:
            raise ValueError('initial cumulative growth potential must be finite and positive')
        else:
            fractions = {key: value / total for key, value in floor_potentials.items()}
        # Preserve the total by assigning the remainder to the largest unit.
        largest = max(fractions, key=fractions.get)
        assigned = {key: leaf * fraction for key, fraction in fractions.items()}
        assigned[largest] = leaf - math.fsum(value for key, value in assigned.items() if key != largest)
        for unit in self.vegetative_units:
            unit['leaf_g_m2'] = assigned[unit['unit_id']]

    @property
    def vegetative_potential_multiplier(self):
        """TOMSIM reference-fruit multiplier for leaf, stem and root demand."""
        return self.parameters.relative_potential_vegetative_growth

    def _maximum_potential_g_per_day(self, organ):
        is_unit = isinstance(organ, dict)
        stage = organ['development'] if is_unit else organ.development
        if is_unit and (stage >= 1 or organ['leaf_removed']):
            return 0.0
        rate = tomsim_potential_fruit_growth_g_per_day(
            stage, self.vegetative_potential_multiplier if is_unit
            else self.phenology_parameters.relative_potential_fruit_weight)
        return rate * 3.0 * organ['potential_scale'] if is_unit else rate

    def _organ_development_rate_per_day(self, organ, temperature):
        is_unit = isinstance(organ, dict)
        stage = organ['development'] if is_unit else organ.development
        return tomsim_fruit_development_rate_per_day(stage, temperature)


    def _remove_truss_leaves(self, truss_id, *, live_leaf_fraction=1.0):
        """Remove a fraction of the target unit's live leaf mass.

        The removed fraction also reduces the unit's future leaf growth.
        """
        unit = next((item for item in self.vegetative_units if item['unit_id'] == truss_id), None)
        if unit is None or unit['leaf_removed']:
            return None
        fraction = _finite(live_leaf_fraction, 'live_leaf_fraction', strictly_positive=True)
        if fraction > 1:
            raise ValueError('live_leaf_fraction must not exceed one')
        removed = unit['leaf_g_m2'] * fraction
        unit['leaf_g_m2'] -= removed
        unit['retained_leaf_fraction'] = unit.get('retained_leaf_fraction', 1.0) * (1 - fraction)
        if fraction == 1:
            unit['leaf_removed'] = True
        return removed

    def _prune_to_leaf_mass_limit(self, maximum_leaf_g_m2):
        """Export excess leaf dry mass, starting with the oldest live units.

        Dividing the maximum LAI by the specific leaf area gives the leaf
        dry mass limit. A pruning event may remove part of a vegetative unit.
        """
        excess = self.leaf_g_m2 - maximum_leaf_g_m2
        removed = 0.0
        for unit in self.vegetative_units:
            # Avoid zero-duration canopy restarts for roundoff-sized excess.
            if excess <= 1e-10:
                break
            mass = unit['leaf_g_m2']
            if unit['leaf_removed'] or mass <= 0:
                continue
            amount = self._remove_truss_leaves(
                unit['unit_id'], live_leaf_fraction=min(1.0, excess / mass))
            removed += amount
            excess -= amount
        return removed

    def _start_vegetative_units(self, timestamp):
        births = [(event['unit_id'], event['potential_scale'])
                  for event in self.preanthesis_vegetative_schedule if event['time'] <= timestamp]
        self.preanthesis_vegetative_schedule = [event for event in self.preanthesis_vegetative_schedule
                                               if event['time'] > timestamp]
        # Unit n+3 starts at truss n anthesis, even if all its fruit are pruned.
        for truss in self.trusses:
            if (truss['anthesis_time'] is None or truss['anthesis_time'] > timestamp
                    or truss['truss_id'] in self._vegetative_trusses_started):
                continue
            births.append((truss['truss_id'] + 3, 1.0))
            self._vegetative_trusses_started.add(truss['truss_id'])
        for unit_id, potential_scale in births:
            if not any(unit['unit_id'] == unit_id for unit in self.vegetative_units):
                self.vegetative_units.append(dict(unit_id=unit_id, development=0.0,
                    potential_scale=potential_scale, represented_shoots_per_m2=self.shoots_per_m2,
                    leaf_g_m2=0.0, leaf_removed=False))

    def maintenance_coefficients_s(self, mean_temperature_c=None):
        p = self.parameters
        t24 = self.mean_temperature_c if mean_temperature_c is None else mean_temperature_c
        factor = p.maintenance_q10 ** (0.1 * (t24 - 25.0)) * self.maintenance_rgr_factor()
        return {"leaf": factor * p.leaf_maintenance_s,
                "stem": factor * p.stem_maintenance_s,
                "root": factor * p.root_maintenance_s,
                "fruit": factor * p.fruit_maintenance_s}

    def maintenance_rgr_factor(self):
        return self.rgr_history.respiration_factor(33. * 86400.)

    def _respiring_stem_g_m2(self):
        """Return the stem dry mass available for TOMSIM maintenance respiration."""
        return self.stem_g_m2

    @staticmethod
    def _fruit_count(value):
        value = _finite(value, "n_fruits", minimum=0)
        if not value.is_integer():
            raise ValueError("n_fruits must be an integer")
        return int(value)

    def _materialize_fruit(self, truss):
        # Dry mass starts at zero and accumulates from anthesis.
        self.fruits.append(FruitState(represented_fruits_per_m2=self.shoots_per_m2))
        truss["n_set_fruits"] += 1
        truss["set_complete"] = truss["n_set_fruits"] >= truss["target_n_fruits"]

    def _ensure_phenology_clock(self, timestamp):
        if self.anthesis_clock is not None:
            return
        first = self.anthesis_schedule[0]
        if timestamp < first['time']:
            return
        self.anthesis_clock = DeKoningAnthesisClock(
            start_time=timestamp, target_n_fruits=first['target_n_fruits'],
            initial_temperature_c=self.mean_temperature_c,
            parameters=self.phenology_parameters, next_truss_ordinal=first['truss_id'] + 1)
        if self._pre_anthesis_temperature_history:
            self.anthesis_clock.temperature_history = self._pre_anthesis_temperature_history
            self.anthesis_clock.initial_temperature_c = self._initial_air_temperature_c
            self._pre_anthesis_temperature_history = []

    def _flowers_due(self, timestamp):
        for truss in self._anthesed_trusses(timestamp):
            while (not truss['set_complete']
                   and truss['flower_progress'] + 1e-10 >= truss['n_set_fruits']):
                self._materialize_fruit(truss)

    def _seconds_to_next_flower(self, timestamp):
        if self.anthesis_clock is None:
            return math.inf
        rate = (self.anthesis_clock.last_flowering_rate_trusses_per_day
                * self.phenology_parameters.flowers_per_truss_cycle / 86400)
        if rate <= 0:
            return math.inf
        waits = [(t['n_set_fruits'] - t['flower_progress']) / rate
                 for t in self._anthesed_trusses(timestamp)]
        return min(waits) if waits else math.inf

    def _register_anthesis(self, time, target_n_fruits, truss_id=None):
        """Register the anthesis of a predicted truss."""
        event = _normalize_anthesis_event(
            {"time": time, "target_n_fruits": target_n_fruits,
             "truss_id": truss_id})
        if self.current_time is not None and event["time"] < self.current_time:
            raise ValueError("anthesis cannot be declared before the current crop time")
        self._install_scheduled_truss(event)
        self.anthesis_schedule.append(event)
        self.anthesis_schedule.sort(key=lambda item: item["time"])

    def _anthesed_trusses(self, timestamp):
        """Open trusses whose declared anthesis has already occurred."""
        return [t for t in self.open_trusses
                if t["anthesis_time"] is not None and t["anthesis_time"] <= timestamp]

    def anthesed_truss_count(self, timestamp=None):
        """Count trusses that reached anthesis by the given time."""
        when = self.current_time if timestamp is None else timestamp
        if when is None:
            return 0
        return sum(t["anthesis_time"] is not None and t["anthesis_time"] <= when
                   for t in self.trusses)

    def _next_anthesis_after(self, timestamp):
        """Earliest declared anthesis strictly later than timestamp, or None."""
        if not self.anthesis_schedule:
            return None
        later = [e["time"] for e in self.anthesis_schedule if e["time"] > timestamp]
        return min(later) if later else None


    def advance(self, dt_seconds, canopy_temperature_c, gross_assimilation_umol_m2_s,
                end_time, *, greenhouse_air_temperature_c, maximum_leaf_g_m2=None):
        """Advance growth up to the requested time or the next leaf removal."""
        checkpoint = deepcopy(self.__dict__)
        try:
            return self._advance(dt_seconds, canopy_temperature_c, gross_assimilation_umol_m2_s,
                end_time, greenhouse_air_temperature_c, maximum_leaf_g_m2)
        except Exception:
            self.__dict__.clear()
            self.__dict__.update(checkpoint)
            raise

    def _advance(self, dt_seconds, canopy_temperature_c, gross_assimilation_umol_m2_s,
                 end_time, greenhouse_air_temperature_c, maximum_leaf_g_m2):
        """Advance anthesis-based fruit development and capped carbon delivery.

        All organ growth influxes below are g DW m-2 floor s-1. The
        substrate demand multiplies these by (1 + growth respiration) once.
        Gross assimilation already includes the loss to photorespiration.
        """
        dt = _finite(dt_seconds, 'dt_seconds', strictly_positive=True)
        if maximum_leaf_g_m2 is not None:
            maximum_leaf_g_m2 = _finite(maximum_leaf_g_m2, 'maximum_leaf_g_m2', strictly_positive=True)
        tc = _finite(canopy_temperature_c, 'canopy_temperature_c')
        if not -50 <= tc <= 100:
            raise ValueError('canopy_temperature_c outside supported -50..100 C')
        gross = _finite(gross_assimilation_umol_m2_s, 'gross_assimilation_umol_m2_s', minimum=0)
        air_temperature_c = _finite(greenhouse_air_temperature_c, 'greenhouse_air_temperature_c')
        if not hasattr(end_time, 'tzinfo'):
            raise ValueError('end_time must be a datetime')
        interval_start = end_time - timedelta(seconds=dt)
        if self.current_time is not None and abs((interval_start - self.current_time).total_seconds()) > 1e-6:
            raise ValueError('growth interval must continue the current crop time')
        if self.elapsed_seconds == 0 and any(event['time'] < interval_start
                                             for event in self.preanthesis_vegetative_schedule):
            raise ValueError('vegetative appearance predates simulation start; include that unit in the initial roster')
        if self.current_time is None and self.anthesis_schedule:
            if any(e['time'] < interval_start for e in self.anthesis_schedule):
                raise ValueError('first anthesis predates the first growth interval')
        p = self.parameters
        step = dict.fromkeys(
            ('photosynthesis_g_m2', 'growth_respiration_g_m2', 'maintenance_respiration_g_m2'),
            0.0,
        )

        def register_flowers(timestamp):
            self._start_vegetative_units(timestamp)
            self._flowers_due(timestamp)
            if maximum_leaf_g_m2 is not None:
                return self._prune_to_leaf_mass_limit(maximum_leaf_g_m2) > 0.0
            pruned = False
            for truss in self.trusses:
                number = truss['truss_id']
                if (number < 4 or number in self.anthesis_pruning_trusses
                        or truss['anthesis_time'] is None or truss['anthesis_time'] > timestamp):
                    continue
                # Trusses 4 and 5 remove the two halves of the basal unit.
                # Truss 6 onward removes one complete unit at each anthesis.
                target = 1 if number <= 5 else number - 4
                removed = self._remove_truss_leaves(
                    target, live_leaf_fraction=.5 if number == 4 else 1.0)
                pruned = pruned or removed is not None
                self.anthesis_pruning_trusses.add(number)
            return pruned

        done = 0.0
        while done < dt:
            substep_start = end_time - timedelta(seconds=dt - done)
            self._ensure_phenology_clock(substep_start)
            if register_flowers(substep_start):
                break
            h = min(p.max_internal_step_s, dt - done)
            if self.preanthesis_vegetative_schedule:
                h = min(h, (self.preanthesis_vegetative_schedule[0]['time'] - substep_start).total_seconds())
            t24 = self.mean_temperature_c
            clock = self.anthesis_clock
            development_temperature = clock.mean_temperature_c if clock else t24
            active = self.active_fruits
            development_rates = [self._organ_development_rate_per_day(f, development_temperature) / 86400
                for f in active]
            unit_rates = [(self._organ_development_rate_per_day(unit, development_temperature) / 86400
                if unit['development'] < 1 else 0.0) for unit in self.vegetative_units]
            for unit, rate in zip(self.vegetative_units, unit_rates):
                if rate > 0:
                    h = min(h, (1 - unit['development']) / rate)
            for fruit, rate in zip(active, development_rates):
                if rate > 0:
                    endpoint = self.phenology_parameters.harvest_development_stage
                    h = min(h, (endpoint - fruit.development) / rate)
            if clock is not None:
                h = min(h, clock.seconds_to_cycle_boundary(), clock.seconds_to_next_truss(),
                        self._seconds_to_next_flower(substep_start))
            next_anthesis = self._next_anthesis_after(substep_start)
            if next_anthesis is not None:
                h = min(h, (next_anthesis - substep_start).total_seconds())
            day_boundary = self.rgr_history.seconds_to_day_boundary()
            if day_boundary > 0:
                h = min(h, day_boundary)
            # datetime resolution; a crossing within one microsecond is due.
            h = max(min(h, dt - done), min(1e-6, dt - done))
            # Keep a sub-microsecond remainder within its 24 h growth period.
            if day_boundary > 0:
                h = min(h, day_boundary)
            standing_dm_before = self.leaf_g_m2 + self.stem_root_g_m2 + self.fruit_g_m2
            maximum_units = [unit['represented_shoots_per_m2']
                * self._maximum_potential_g_per_day(unit) / 86400
                for unit in self.vegetative_units]
            maximum_fruits = [f.represented_fruits_per_m2
                * self._maximum_potential_g_per_day(f) / 86400 for f in active]
            maximum_vegetative = math.fsum(maximum_units)
            maximum_leaf = 0.7 * math.fsum(value * unit.get('retained_leaf_fraction', 1.0)
                for unit, value in zip(self.vegetative_units, maximum_units))
            maximum_fruit = math.fsum(maximum_fruits)
            photo = gross * 0.03 / 1000
            kappa = 1 + p.fruit_growth_respiration
            requests = [kappa * value for value in maximum_fruits]
            q_fruit = math.fsum(requests)
            q_total = (maximum_leaf * (1 + p.leaf_growth_respiration)
                    + maximum_vegetative * (0.3 * (1 + p.stem_growth_respiration)
                    + 0.15 * (1 + p.root_growth_respiration)) + kappa * maximum_fruit)
            k = self.maintenance_coefficients_s(development_temperature)
            maintenance_demand = (k['leaf'] * self.leaf_g_m2
                + k['stem'] * self._respiring_stem_g_m2()
                + k['root'] * self.root_g_m2 + k['fruit'] * self.fruit_g_m2) * h
            available = self.buffer_g_m2 + photo * h
            maintenance = min(available, maintenance_demand)
            p_available = (available - maintenance) / h
            allocation_share = min(1.0, p_available / q_total) if q_total > 0 else 0.0
            u_fruit = q_fruit * allocation_share
            fruit_actual = u_fruit / kappa
            leaf_in = maximum_leaf * allocation_share
            stem_in = 0.3 * maximum_vegetative * allocation_share
            root_in = 0.15 * maximum_vegetative * allocation_share
            stem_root_in = stem_in + root_in
            growth_resp = (leaf_in * p.leaf_growth_respiration
                + stem_in * p.stem_growth_respiration
                + root_in * p.root_growth_respiration + fruit_actual * p.fruit_growth_respiration) * h
            used = (leaf_in + stem_root_in + fruit_actual) * h + growth_resp
            self.buffer_g_m2 = available - maintenance - used
            if self.buffer_g_m2 < -1e-12:
                raise ArithmeticError('negative reserve after maintenance and capped allocation')
            self.buffer_g_m2 = max(0.0, self.buffer_g_m2)
            for unit, request in zip(self.vegetative_units, maximum_units):
                leaf_growth = (0.7 * request * unit.get('retained_leaf_fraction', 1.0)
                               * allocation_share * h)
                unit['leaf_g_m2'] += leaf_growth
            self.stem_g_m2 += stem_in * h
            self.root_g_m2 += root_in * h
            timestamp = end_time - timedelta(seconds=dt - done - h)
            harvested_any = False
            for fruit, request, rate in zip(active, requests, development_rates):
                multiplicity = fruit.represented_fruits_per_m2
                growth_in = request * allocation_share / kappa / multiplicity
                fruit.dry_weight_g_per_fruit += growth_in * h
                fruit.development += rate * h
                if fruit.development >= self.phenology_parameters.harvest_development_stage - 1e-12:
                    fruit.status = 'harvested'
                    harvested = fruit.dry_weight_g_per_fruit * multiplicity
                    self.harvested_fruit_g_m2 += harvested
                    harvested_any = True
            if harvested_any:
                self.fruits = self.active_fruits
            for unit, rate in zip(self.vegetative_units, unit_rates):
                unit['development'] = min(1.0, unit['development'] + rate * h)
            self.rgr_history.record(h, (leaf_in + stem_root_in + fruit_actual) * h, standing_dm_before)
            step['photosynthesis_g_m2'] += photo * h
            step['growth_respiration_g_m2'] += growth_resp
            step['maintenance_respiration_g_m2'] += maintenance
            if clock is not None:
                flower_rate = (clock.last_flowering_rate_trusses_per_day
                               * self.phenology_parameters.flowers_per_truss_cycle / 86400)
                for truss in self._anthesed_trusses(substep_start):
                    truss['flower_progress'] += flower_rate * h
                events = clock.advance(air_temperature_c, substep_start, timestamp)
                self.mean_temperature_c = clock.mean_temperature_c
                for event in events:
                    self._register_anthesis(**event)
            if clock is None:
                cutoff = timestamp - timedelta(days=1)
                self._pre_anthesis_temperature_history = [
                    item for item in self._pre_anthesis_temperature_history if item[1] > cutoff]
                self._pre_anthesis_temperature_history.append((substep_start, timestamp, air_temperature_c))
                coverage = integral = 0.0
                for history_start, history_end, value in self._pre_anthesis_temperature_history:
                    duration = (history_end - max(history_start, cutoff)).total_seconds()
                    coverage += duration
                    integral += duration * value
                self.mean_temperature_c = (integral + max(0.0, 86400 - coverage)
                                          * self._initial_air_temperature_c) / 86400
            pruned = register_flowers(timestamp)
            done += h
            if pruned:
                break
        self.elapsed_seconds += done
        self.current_time = interval_start + timedelta(seconds=done)
        step['integrated_seconds'] = done
        return dict(step)


# Acock et al. (1978), printed p.817 Methods and p.820 Table 1:
# https://doi.org/10.1093/jxb/29.4.815
# Successive bottom-up removal left canopy LAI 8.6, 5.2 and 2.0, giving
# top/middle/bottom equal-height stratum LAI 2.0, 3.2 and 3.4. For top-down
# relative depth d, fit Beta(alpha,beta) to F(1/3)=2.0/8.6 and F(2/3)=5.2/8.6.
# Bin i=1..15 receives F(i/15)-F((i-1)/15). The upper FIVE bins together
# receive 23.2558% of total LAI; their individual fractions are unequal.
# Acock et al. (1978) measured the strata in a mature canopy 1.1 m tall
# with leaf area index 8.6. The model uses the same relative vertical
# distribution at other canopy heights and leaf area indices.
TOMATO_CANOPY_LAI_FRACTIONS = (
    0.0236904764830793, 0.039947457452790644, 0.049527266952969995,
    0.05676838901237935, 0.06262454963366426, 0.06750071672859684,
    0.07160349449647796, 0.07504258177208012, 0.07786749875478993,
    0.08007873150386924, 0.08162161146633395, 0.08235558284506672,
    0.08195926430798273, 0.0795667743282168, 0.06984560426170217,
)
# Anchor the first, middle and last layer centers at L1, L6 and L11.
# In top-down normalized height the centers are 1/30, 1/2 and 29/30.
# This mapping is separate from Acock's height thirds, which do not define
# a leaf-rank or leaf-count rule. L1 is measured below the flowering truss;
# The first height layer uses its reference photosynthesis parameters.
TOMATO_CANOPY_REFERENCE_RANKS = tuple(1.0 + 10.0 * i / 14.0 for i in range(15))

# --- Logging Setup ---
logger = logging.getLogger(__name__ + "_tomato.model")
if not logger.handlers:
    logger.addHandler(logging.NullHandler())


# Fraction of harvested fruit fresh mass that is dry matter.
TOMATO_FRUIT_DRY_MATTER_FRACTION = 0.062

CROP_OUTPUT_FIELDS = (
    "LAI",
    "T_canopy_C",
    "total_dry_weight_g_m2",
    "sensible_heat_W_m2",
    "latent_heat_W_m2",
    "transpiration_g_m2",
    "energy_balance_converged",
    "leaf_dry_weight_g_m2",
    "fruit_dry_weight_g_m2",
    "co2_flux_g_m2_s",
    "transpiration_rate_g_m2_s",
    "condensation_g_m2",
    "harvested_fruit_g_m2",
    "stem_dry_weight_g_m2",
    "root_dry_weight_g_m2",
    "net_radiation_W_m2",
    "truss_count",
    "harvested_fruit_fresh_weight_kg_m2",
)
ENERGY_BALANCE_CONFIG = build_tomato_energy_balance_config()


def _format_step_output(record):
    """Return the crop quantities in TRNSYS output order."""
    return {field: record[field] for field in CROP_OUTPUT_FIELDS}


def saturation_vapor_pressure_pa_from_t_a_c(t_a_c):
    """Tetens saturation vapor pressure from air temperature in Celsius."""
    return 610.78 * np.exp((17.2694 * t_a_c) / (t_a_c + 237.29))


def esat_Pa_from_T_C(T_C):
    return saturation_vapor_pressure_pa_from_t_a_c(T_C)


def _resolve_radiation_config(config):
    """Return a validated greenhouse radiation configuration."""
    if isinstance(config, RadiationConfig):
        return config
    if isinstance(config, dict):
        return RadiationConfig(**config)
    raise ValueError("radiation_config must specify the greenhouse site")


# --- Main Model Class ---

_TOMATO_PARAMETER_UNSET = object()


class TomatoModel:
    def __init__(self, *, growth_parameters=_TOMATO_PARAMETER_UNSET,
                 phenology_parameters=_TOMATO_PARAMETER_UNSET,
                 initial_growth_state=_TOMATO_PARAMETER_UNSET,
                 anthesis_schedule=_TOMATO_PARAMETER_UNSET,
                 radiation_config=_TOMATO_PARAMETER_UNSET, sla_model=_TOMATO_PARAMETER_UNSET,
                 leaf_pruning_lai_max=None):
        """Set crop parameters, or read them from the input table at the start of a run."""
        parameters = (growth_parameters, phenology_parameters, initial_growth_state,
                      anthesis_schedule, radiation_config, sla_model)
        if all(value is _TOMATO_PARAMETER_UNSET for value in parameters) and leaf_pruning_lai_max is None:
            return
        if any(value is _TOMATO_PARAMETER_UNSET for value in parameters):
            raise TypeError("a configured tomato model requires growth and phenology parameters, "
                            "initial growth and anthesis, radiation configuration and an SLA model")
        self.leaf_pruning_lai_max = (None if leaf_pruning_lai_max is None else
            _finite(leaf_pruning_lai_max, "leaf_pruning_lai_max", strictly_positive=True))
        self.growth_parameters = growth_parameters
        self.phenology_parameters = phenology_parameters
        self.sla_model = sla_model
        self.initial_growth_state = deepcopy(initial_growth_state)
        allowed = {
            "initial_mean_temperature_c", "initial_leaf_g_m2", "initial_stem_g_m2",
            "initial_root_g_m2", "initial_buffer_g_m2", "initial_vegetative_units",
            "preanthesis_vegetative_schedule",
        }
        unexpected = set(self.initial_growth_state) - allowed
        if unexpected:
            raise ValueError(f"unsupported initial growth fields: {sorted(unexpected)}")
        self.anthesis_schedule = _normalize_anthesis_schedule(anthesis_schedule)
        self.radiation_config = _resolve_radiation_config(radiation_config)

        # --- Energy Balance Constants ---
        self.sigma = 5.67e-8
        self.lambda_v = 2.45e6
        self.alpha_c = 0.15
        self.emissivity_c = 0.98
        self.emissivity_cover = 0.84  # Cover emissivity (single-layer clear glass typical)
        self.P_air = 101325.0
        # Canopy extinction coefficient (Heuvelink 1996, Table 1).
        self.k_ext = 0.72

        # Tomato leaf gas exchange, Protected Horticulture Lab,
        # Kyungpook National University.
        # Leuning g0 and g1 use a CO2 basis. The conductance calculation
        # expresses them on a water vapour basis. D0 is in kPa.
        self.fitted_leuning_g0_co2 = 0.07309665429559016
        self.fitted_leuning_g1_co2 = 62.50323892203688
        self.fitted_leuning_d0_kpa = 0.05000000219488242
        self.fcvb_params = {
            **C3_TEMPERATURE_RESPONSE,
            "O": 210.0,  # mmol O2 mol-1, matching Ko
        }
        # Leaf gas exchange at reference positions 1, 6 and 11 below the
        # highest flowering truss. Vcmax is referenced to PPFD 1500 and 25 C.
        # Jmax and Rd are referenced to 25 C. Vcmax and Rd use umol CO2
        # m-2 leaf s-1, and Jmax uses umol electrons m-2 leaf s-1.
        self.leaf_position_parameters = {
            1: {"Vcmax": 115.58226716583602, "Jmax": 173.89112529312243, "Rd": 0.5219185921284837},
            6: {"Vcmax": 109.18834617697638, "Jmax": 167.31319076670056, "Rd": 0.9765714189314366},
            11: {"Vcmax": 82.64662291823392, "Jmax": 139.83085898024336, "Rd": 1.4467894270392607},
        }
        for params in self.leaf_position_parameters.values():
            params.update(alpha=0.30885675064794404, theta=0.9)
        self.rubisco_activation = dict(TOMATO_LIGHT_RESPONSE)

    def load_input_data(self, csv_file_path):
        """Read the environment and transplant inputs, including optional T_rad_C (degC)."""
        frame = pd.read_csv(csv_file_path, float_precision="round_trip", converters={"T_rad_C": str})
        return _tomato_environment_frame(frame)

    def run_simulation(self, input_df, output_csv_path=None, *, simulation_start_time=None,
                       step_minutes=None):
        """Run one crop from a table whose timestamps end the forcing intervals.

        The first row gives crop inputs at transplanting. With an explicit
        earlier simulation_start_time it gives the forcing of the first
        interval. By default each row defines a step. A specified step in
        minutes uses the time-weighted forcing of that interval, truncated at
        the final timestamp. A blank T_rad_C uses T_air_C for that input row.
        Outputs use greenhouse floor area.
        """
        frame = _tomato_environment_frame(input_df)
        times = pd.DatetimeIndex(frame["datetime"])
        first_row = frame.iloc[0]
        first_time = times[0].to_pydatetime()
        start = first_time
        if simulation_start_time is not None:
            start = _tomato_local_datetime(simulation_start_time, "simulation_start_time")
            if start >= first_time:
                raise ValueError("simulation_start_time must precede the first interval end")

        settings = tomato_settings_from_row(first_row)
        if settings is not None:
            model = tomato_model_from_inputs(start, settings, first_row)
        else:
            model = self
            if getattr(model, "simulation_start_time", None) != start:
                raise ValueError("the first input row must supply transplant settings, or match "
                                 "the start time of a configured tomato model")
            model.reset_state()

        site = asdict(model.radiation_config)
        initial_canopy = deepcopy(model)
        initial_canopy.initialize_from_first_row(tomato_forcing_row(first_row, start, site), start)
        records = []
        if start == first_time:
            records.append(dict(datetime=start, dt_seconds=0.0, **initial_canopy.get_current_outputs()))

        columns = (*TOMATO_ENVIRONMENT_COLUMNS, "T_rad_C")
        values = frame.loc[:, list(columns)].to_numpy(dtype=float)
        previous = start
        for current, weather in _tomato_intervals(times, values, start, step_minutes):
            elapsed = current - previous
            dt_seconds = elapsed.total_seconds()
            inputs = dict(zip(columns, weather, strict=True))
            midpoint = previous + elapsed / 2
            row = tomato_forcing_row(inputs, midpoint, site)
            model.run_timestep_calculations(dt_seconds, current, input_row=row)
            records.append(dict(datetime=current, dt_seconds=dt_seconds, **model.get_current_outputs()))
            previous = current

        result = pd.DataFrame(records)
        if output_csv_path is not None:
            result.to_csv(output_csv_path, index=False)
        if previous == start:
            model = initial_canopy
        if model is not self:
            self.__dict__.update(model.__dict__)
        return result

    def reset_state(self):
        """Initialize the canopy and organ dry masses at transplanting."""
        self.growth = TomatoGrowth(
            self.growth_parameters, shoots_per_m2=self.shoots_per_m2,
            anthesis_schedule=deepcopy(self.anthesis_schedule),
            phenology_parameters=self.phenology_parameters,
            **self.initial_growth_state,
        )
        self.growth.current_time = self.simulation_start_time
        self.SLA = self.calculate_seasonal_sla(self.simulation_start_time.date(), self.sla_model)
        self.LAI = self.W_lv * self.SLA
        self.radiation_state = None

        self.T_c = 293.15
        self.T_a = 293.15
        self.T_rad_K = self.T_a
        self.SW_in_Wm2 = 0.0
        self.H = 0.0
        self.LE = 0.0
        self.LE_evap = 0.0
        self.LE_cond = 0.0
        self.f_c = 0.1
        self.convergence_status_Tc = False
        self.energy_balance_result = None
        self.co2_flux_g_m2_s = 0.0
        self.dt_seconds = 0.0
        self.interval_means = {}
        self.interval_energy_record = {}

    @property
    def W_lv(self):
        return self.growth.leaf_g_m2

    @property
    def W_st(self):
        """Stem dry mass; a separate live state carrying its own trajectory."""
        return self.growth.stem_g_m2

    @property
    def W_rt(self):
        """Root dry mass; a separate live state carrying its own trajectory."""
        return self.growth.root_g_m2

    @property
    def W_fr(self):
        return self.growth.fruit_g_m2

    @property
    def W_fr_harvested(self):
        return self.growth.harvested_fruit_g_m2

    @property
    def truss_count(self):
        """Number of trusses that have flowered."""
        return self.growth.anthesed_truss_count()

    def initialize_from_first_row(self, row, current_time):
        """Adopt the first timestamp as the start, restoring state on failure."""
        model_state = self._model_checkpoint()
        growth_checkpoint = self._growth_checkpoint()
        try:
            self._initialize_from_first_row(row, current_time)
        except Exception:
            self._restore_checkpoints(model_state, growth_checkpoint)
            raise

    def _initialize_from_first_row(self, row, current_time):
        """Solve the initial canopy exchange before the first growth interval."""
        self.update_inputs_from_row(row)
        self.dt_seconds = 0.0
        self.SLA = self.calculate_seasonal_sla(current_time.date(), self.sla_model)
        self.LAI = self.calculate_current_lai()
        self.f_c = self.calculate_vegetation_cover()
        self.solve_coupled_energy_balance()
        if not self.convergence_status_Tc:
            raise ArithmeticError("energy balance did not converge on the initialization row")
        self.co2_flux_g_m2_s = 0.0
        self.interval_means = {}
        self.interval_energy_record = {}

    def update_inputs_from_row(self, row):
        """Apply one forcing row and restore model inputs on failure."""
        snapshot = dict(self.__dict__)
        try:
            self._update_inputs_from_row(row)
        except Exception:
            self.__dict__.clear()
            self.__dict__.update(snapshot)
            raise

    def _update_inputs_from_row(self, row):
        temperature = _finite(row["T_air_C"], "T_air_C")
        if not -50 <= temperature <= 100:
            raise ValueError("T_air_C is outside the supported -50..100 C domain")
        radiative = row.get("T_rad_C")
        if _blank_csv_cell(radiative):
            radiative = temperature
        else:
            radiative = _finite(radiative, "T_rad_C")
            if not -50 <= radiative <= 100:
                raise ValueError("T_rad_C is outside the supported -50..100 C domain")
        humidity = _finite(row["RH_percent"], "RH_percent", minimum=0)
        if humidity > 100:
            raise ValueError("RH_percent must be <=100")
        self.T_a = temperature + 273.15
        self.T_rad_K = radiative + 273.15
        self.u_PAR = _finite(row["PAR_umol"], "PAR_umol", minimum=0)
        self.u_CO2 = _finite(row["CO2_ppm"], "CO2_ppm", strictly_positive=True)
        self.RH = humidity / 100.0
        self.u = _finite(row["wind_speed_ms"], "wind_speed_ms", minimum=0)
        self.SW_in_Wm2 = _finite(row["SW_in_Wm2"], "SW_in_Wm2", minimum=0)
        self.radiation_state = self._partition_row_radiation(row)

    def _partition_row_radiation(self, row):
        """Split above-canopy PAR and shortwave into direct and diffuse irradiance."""
        radiation_time = pd.Timestamp(row["radiation_timestamp"])
        if pd.isna(radiation_time):
            raise ValueError("radiation_timestamp must be a valid datetime")
        return partition_radiation(
            timestamp=radiation_time.to_pydatetime(),
            par_umol_m2_s=float(self.u_PAR),
            sw_inside_w_m2=float(self.SW_in_Wm2),
            config=self.radiation_config,
            indoor_diffuse_fraction=row["indoor_diffuse_fraction"],
        )

    def _canopy_interception(self):
        """Calculate the shortwave irradiance intercepted by the canopy."""
        return canopy_interception(
            leaf_area_index=max(0.0, float(self.LAI)),
            radiation=self.radiation_state,
            k_diffuse=self.k_ext,
        )

    def get_current_outputs(self):
        """Return canopy states, interval-mean rates and interval water amounts."""
        return self._build_current_outputs()

    def _build_current_outputs(self):
        evaporation_w = self._interval_value("LE_evap", self.LE_evap)
        condensation_w = self._interval_value("LE_cond", self.LE_cond)
        canopy_k = self._interval_value("T_c", self.T_c)
        transpiration_rate = evaporation_w / self.lambda_v * 1000.0
        condensation_rate = condensation_w / self.lambda_v * 1000.0
        harvested_dry_mass = self.W_fr_harvested
        energy_record = self.interval_energy_record or energy_result_to_output_record(
            self.energy_balance_result)

        return _format_step_output({
            "LAI": self.LAI,
            "T_canopy_C": canopy_k - 273.15,
            "total_dry_weight_g_m2": self.W_lv + self.W_st + self.W_rt + self.W_fr,
            "sensible_heat_W_m2": self._interval_value("H", self.H),
            "latent_heat_W_m2": self._interval_value("LE", self.LE),
            "transpiration_g_m2": transpiration_rate * self.dt_seconds,
            "energy_balance_converged": float(self.convergence_status_Tc),
            "leaf_dry_weight_g_m2": self.W_lv,
            "fruit_dry_weight_g_m2": self.W_fr,
            "co2_flux_g_m2_s": self.co2_flux_g_m2_s,
            "transpiration_rate_g_m2_s": transpiration_rate,
            "condensation_g_m2": condensation_rate * self.dt_seconds,
            "harvested_fruit_g_m2": harvested_dry_mass,
            "stem_dry_weight_g_m2": self.W_st,
            "root_dry_weight_g_m2": self.W_rt,
            **energy_record,
            "truss_count": float(self.truss_count),
            "harvested_fruit_fresh_weight_kg_m2": (
                harvested_dry_mass / (1000.0 * TOMATO_FRUIT_DRY_MATTER_FRACTION)
            ),
        })

    def _model_checkpoint(self):
        return dict(self.__dict__)

    def _growth_checkpoint(self):
        return deepcopy(self.growth.__dict__)

    def _restore_checkpoints(self, model_state, growth_checkpoint):
        self.growth.__dict__.clear()
        self.growth.__dict__.update(growth_checkpoint)
        self.__dict__.clear()
        self.__dict__.update(model_state)

    @staticmethod
    def _calendar_segments(start, end):
        """Split one outer interval at every calendar midnight it crosses."""
        segments = []
        cursor = start
        while cursor < end:
            midnight = cursor.replace(hour=0, minute=0, second=0, microsecond=0)
            midnight = midnight + timedelta(days=1)
            boundary = min(midnight, end)
            segments.append((cursor, boundary))
            cursor = boundary
        return segments

    def run_timestep_calculations(self, dt_seconds, current_time, *, input_row):
        """Integrate one outer interval, restoring everything if it fails.

        The interval is split at each calendar midnight and actual leaf removal.
        Canopy exchange is recalculated after pruning, using the same outer
        forcing row. A rejected input or failed energy solve restores the
        previous crop state.
        """
        model_state = self._model_checkpoint()
        growth_checkpoint = self._growth_checkpoint()
        try:
            self.update_inputs_from_row(input_row)
            self._run_timestep_calculations(dt_seconds, current_time)
        except Exception:
            self._restore_checkpoints(model_state, growth_checkpoint)
            raise

    def _run_timestep_calculations(self, dt_seconds, current_time):
        """Couple canopy exchange to De Koning growth with TOMSIM allocation."""
        dt_seconds = float(dt_seconds)
        if not math.isfinite(dt_seconds) or dt_seconds <= 0:
            raise ValueError("dt_seconds must be finite and positive")
        self.dt_seconds = dt_seconds
        segments = self._calendar_segments(
            current_time - timedelta(seconds=dt_seconds), current_time)
        amounts = {}
        intensive = {}
        energy = {}
        for segment_index, (segment_start, segment_end) in enumerate(segments):
            seconds = (segment_end - segment_start).total_seconds()
            if seconds <= 0:
                continue
            segment_date = segment_start.date()
            step, integrated_seconds = self._advance_segment(seconds, segment_end, segment_date)
            if integrated_seconds < seconds:
                resumed_start = segment_start + timedelta(seconds=integrated_seconds)
                segments.insert(segment_index + 1, (resumed_start, segment_end))
            seconds = integrated_seconds
            for key, value in step.items():
                amounts[key] = amounts.get(key, 0.0) + float(value)
            for key, value in self._segment_intensive_state().items():
                intensive[key] = intensive.get(key, 0.0) + value * seconds
            for key, value in self._segment_energy_record().items():
                energy[key] = energy.get(key, 0.0) + float(value) * seconds
        self.interval_means = {key: total / dt_seconds for key, total in intensive.items()}
        self.interval_energy_record = {key: total / dt_seconds for key, total in energy.items()}
        # Net CO2 exchange includes growth and maintenance respiration.
        self.co2_flux_g_m2_s = (
            amounts.get("photosynthesis_g_m2", 0.0)
            - amounts.get("growth_respiration_g_m2", 0.0)
            - amounts.get("maintenance_respiration_g_m2", 0.0)
        ) * (44.01 / 30.0) / dt_seconds
        self.LAI = self.calculate_current_lai()
        self.f_c = self.calculate_vegetation_cover()

    def _segment_energy_record(self):
        """Net radiation for one calculation segment."""
        return energy_result_to_output_record(self.energy_balance_result)

    def _interval_value(self, name, fallback):
        """Use the initial state until the first interval is integrated."""
        return float(self.interval_means.get(name, fallback))

    def _segment_intensive_state(self):
        """Canopy states and rates for duration weighting."""
        return {
            "T_c": float(self.T_c),
            "H": float(self.H),
            "LE": float(self.LE),
            "LE_evap": float(self.LE_evap),
            "LE_cond": float(self.LE_cond),
        }

    def _advance_segment(self, seconds, segment_end, segment_date):
        """Advance to the segment endpoint or to a leaf-removal event."""
        self.SLA = self.calculate_seasonal_sla(segment_date, self.sla_model)
        self.LAI = self.calculate_current_lai()
        self.f_c = self.calculate_vegetation_cover()
        self.solve_coupled_energy_balance()
        if not self.convergence_status_Tc:
            raise ArithmeticError("energy balance did not converge; growth interval not advanced")
        gross, _ = self.calculate_canopy_photosynthesis(self.T_c)
        step = self.growth.advance(
            seconds, self.T_c - 273.15, gross, segment_end,
            greenhouse_air_temperature_c=self.T_a - 273.15,
            maximum_leaf_g_m2=(None if self.leaf_pruning_lai_max is None
                              else self.leaf_pruning_lai_max / self.SLA),
        )
        seconds = step.pop("integrated_seconds")
        return step, seconds

    def solve_coupled_energy_balance(self):
        """Solve the coupled canopy energy balance and leaf gas exchange.

        Each candidate leaf temperature updates FvCB kinetics and leaf VPD,
        solves A/gsw/Ci together, and integrates gsw over LAI. This conductance
        drives latent heat in the outer SW + LW - H - LE temperature solve.
        """

        result = solve_coupled_energy_balance(
            forcing=self._energy_forcing(),
            config=self._stomatal_energy_config(),
            radiation_function=self._radiation_components,
            stomatal_conductance_function=self._stomatal_conductance_ground,
        )
        self.energy_balance_result = result
        self.T_c = result.leaf_temperature_k
        self.H = result.sensible_heat_w_m2
        self.LE = result.net_latent_heat_w_m2
        self.LE_evap = result.transpiration_latent_heat_w_m2
        self.LE_cond = result.condensation_latent_heat_w_m2
        self.convergence_status_Tc = result.converged
        if not result.converged:
            logger.warning(
                "Energy balance did not close: reason=%s residual=%s",
                result.termination_code,
                result.residual_w_m2,
            )

    def _stomatal_energy_config(self):
        """Return the energy-balance configuration for the Leuning model."""
        return ENERGY_BALANCE_CONFIG

    def _energy_forcing(self):
        return EnergyBalanceForcing(
            air_temperature_k=float(self.T_a),
            relative_humidity_fraction=float(self.RH),
            air_speed_m_s=float(self.u),
            active_lai=max(0.0, float(self.LAI)),
        )

    def _stomatal_conductance_ground(self, t_c_k):
        """Return canopy water-vapour conductance at the air reference temperature."""
        _, conductance = self.calculate_canopy_photosynthesis(float(t_c_k))
        return max(0.0, float(conductance)) * self.T_a / float(t_c_k)

    def _radiation_components(self, t_c_k):
        """Return absorbed shortwave and net longwave exchange with the surroundings (W m-2)."""
        intercepted = self._canopy_interception()
        r_sw_abs = intercepted.intercepted_sw_w_m2 * (1.0 - self.alpha_c)
        surroundings_temperature = float(self.T_rad_K)

        eps_cover = float(np.clip(self.emissivity_cover, 1e-6, 1.0))
        eps_leaf = float(np.clip(self.emissivity_c, 1e-6, 1.0))
        denom = (1.0 / eps_cover + 1.0 / eps_leaf - 1.0)
        eps_eff = 1.0 / max(1e-6, denom)
        eps_eff = float(np.clip(eps_eff, 0.0, 1.0))

        r_lw_net = eps_eff * self.sigma * (surroundings_temperature**4 - t_c_k**4) * self.f_c
        return RadiationComponents(
            absorbed_shortwave_w_m2=float(r_sw_abs),
            net_longwave_w_m2=float(r_lw_net),
        )

    @staticmethod
    def calculate_seasonal_sla(sim_date, sla_model):
        """Specific leaf area in m2 per g dry mass (Vanthoor et al. 2011)."""
        if sla_model != "vanthoor_2011":
            raise ValueError("sla_model must be 'vanthoor_2011'")
        # Equation 6 and Table 4, DOI 10.1016/j.biosystemseng.2011.08.005.
        return 266.0 * 1e-4

    def calculate_current_lai(self):
        """Leaf area index (m2 leaf per m2 greenhouse floor)."""
        return max(0.0, self.W_lv * self.SLA)

    def calculate_vegetation_cover(self):
        """Calculates fractional vegetation cover (f_c) from LAI."""
        lai = float(getattr(self, "LAI", 0.0))
        if (not np.isfinite(lai)) or lai <= 1e-6:
            return 0.0
        f_c = 1 - np.exp(-self.k_ext * lai)
        return float(np.clip(f_c, 0.0, 1.0))

    def calculate_canopy_photosynthesis(self, t_c_k):
        """Return canopy gross CO2 uptake and water-vapour conductance.

        The fifteen layers follow the leaf area distribution of Acock et al.
        (1978). Positions 1, 8 and 15 use the measured leaf parameter sets
        directly. Each layer weights sunlit and shaded leaves by their area.
        """
        if self.LAI <= 1e-9:
            return 0.0, 0.0

        total_gross_a = 0.0
        total_gsw = 0.0
        lai_above = 0.0
        for rank, area_fraction in zip(TOMATO_CANOPY_REFERENCE_RANKS,
                                       TOMATO_CANOPY_LAI_FRACTIONS):
            lai_layer = self.LAI * area_fraction
            layer = layer_irradiance(
                lai_above=lai_above, lai_layer=lai_layer,
                radiation=self.radiation_state, k_diffuse=self.k_ext)
            sunlit = min(1.0, max(0.0, float(layer.sunlit_fraction)))
            A_sun, Rd_sun, gsw_sun = self.calculate_leaf_fvcb(
                t_c_k, layer.sunlit_par_umol_m2_leaf_s, reference_rank=rank)
            A_sh, Rd_sh, gsw_sh = self.calculate_leaf_fvcb(
                t_c_k, layer.shaded_par_umol_m2_leaf_s, reference_rank=rank)
            gross_a = (sunlit * max(0.0, A_sun + Rd_sun)
                       + (1.0 - sunlit) * max(0.0, A_sh + Rd_sh))
            gsw = sunlit * gsw_sun + (1.0 - sunlit) * gsw_sh
            total_gross_a += gross_a * lai_layer
            total_gsw += gsw * lai_layer
            lai_above += lai_layer
        return total_gross_a, total_gsw

    def get_leaf_reference_params(self, reference_rank):
        """Interpolate measured 25 C L1/L6/L11 anchors for canopy positions.

        Ranks outside [1, 11] use the nearest reference position.
        """
        rank = float(reference_rank)
        if not math.isfinite(rank):
            raise ValueError("reference_rank must be finite")
        anchors = (1, 6, 11)
        return {key: float(np.interp(rank, anchors,
                    [self.leaf_position_parameters[i][key] for i in anchors]))
                for key in self.leaf_position_parameters[6]}

    def calculate_leaf_biochemistry(self, T_K, reference_rank):
        """Apply the common C3 response; O and Ko both use mmol mol-1.

        Temperature-shape coefficients in fcvb_params are prescribed, not
        fitted tomato traits. leaf_position_parameters supplies 25 C capacities
        and electron-transport initial slope/curvature.
        """
        p, f = self.get_leaf_reference_params(reference_rank), self.fcvb_params
        R = f["R"]
        return {
            "vcmax": p["Vcmax"] * peaked_arrhenius_factor(T_K, f["V_Ha"], f["V_Hd"], f["V_S"], R),
            "jmax": p["Jmax"] * peaked_arrhenius_factor(T_K, f["J_Ha"], f["J_Hd"], f["J_S"], R),
            "rd": p["Rd"] * q10_factor(T_K, f["Rd_Q10"]),
            "gamma_star": f["gamma_star_25"] * arrhenius_factor(T_K, f["gamma_star_Ha"], R),
            "kc": f["Kc_25"] * arrhenius_factor(T_K, f["Kc_Ha"], R),
            "ko": f["Ko_25"] * arrhenius_factor(T_K, f["Ko_Ha"], R),
            "oxygen": f["O"], "alpha": p["alpha"], "theta": p["theta"],
        }

    def calculate_vcmax_light_factor(self, par):
        """Apply the crop's stated PPFD reference without changing Jmax."""
        return light_activation_factor(par, self.rubisco_activation)

    def calculate_leaf_fvcb(self, T_K, PARi, *, reference_rank):
        """Return net CO2 uptake, respiration and stomatal conductance to water vapour."""
        b = self.calculate_leaf_biochemistry(T_K, reference_rank)
        par = max(0.0, float(PARi))
        b["vcmax"] *= self.calculate_vcmax_light_factor(par)
        vpd_kpa = (esat_Pa_from_T_C(T_K - 273.15)
                   - self.RH * esat_Pa_from_T_C(self.T_a - 273.15)) / 1000.0
        exchange = solve_leaf_exchange(
            ca=float(self.u_CO2), vcmax=b["vcmax"],
            j=electron_transport_rate(par, b["jmax"], b["alpha"], b["theta"]),
            rd=b["rd"], gamma_star=b["gamma_star"], kc=b["kc"], ko=b["ko"],
            oxygen=b["oxygen"], slope=1.6 * self.fitted_leuning_g1_co2,
            intercept=1.6 * self.fitted_leuning_g0_co2,
            vpd_kpa=max(0.0, vpd_kpa),
            leuning_d0_kpa=self.fitted_leuning_d0_kpa,
        )
        gsw_ms = exchange.gsw_mol * self.fcvb_params["R"] * T_K / self.P_air
        return exchange.net_assimilation, b["rd"], gsw_ms


    def set_plant_density(self, *, plants_per_m2, shoots_per_plant):
        """Set the number of shoots per square metre of greenhouse floor."""
        plants = _finite(plants_per_m2, "plants_per_m2", strictly_positive=True)
        per_plant = _finite(shoots_per_plant, "shoots_per_plant", strictly_positive=True)
        self.shoots_per_m2 = _finite(plants * per_plant, "shoots_per_m2", strictly_positive=True)


DEFAULT_TOMATO_PROFILE = "greenhouse_tomato"

_PROFILES = {
    DEFAULT_TOMATO_PROFILE: {
        "model_options": {
            "sla_model": "vanthoor_2011",
        },
        "growth_parameters": {
            "max_internal_step_s": 3600.0,
            "relative_potential_vegetative_growth": 3.25,
        },
        "phenology_parameters": {
            "relative_potential_fruit_weight": 3.0,
        },
        "forcing_convention": {
            "par_fraction_of_shortwave": 0.45,
            "par_umol_per_w": 4.6,
        },
        "glazing": {
            "glazing_transmission": 0.94,
            # Li et al. (2014), doi:10.1093/aob/mcu071, 45% glass haze.
            "glazing_haze": 0.45,
        },
    },
}


def profile(name=DEFAULT_TOMATO_PROFILE):
    """Return an independent copy of the tomato parameters."""
    if name not in _PROFILES:
        raise ValueError(f"unknown tomato parameter set {name!r}")
    return deepcopy(_PROFILES[name])


def forcing_convention(name=DEFAULT_TOMATO_PROFILE):
    """Return the shortwave-to-PAR conversion factors."""
    return profile(name)["forcing_convention"]


def glazing_properties(name=DEFAULT_TOMATO_PROFILE):
    """Return transmission and haze for the greenhouse glazing."""
    return profile(name)["glazing"]


def model_options(name=DEFAULT_TOMATO_PROFILE):
    """Build the parameters for tomato development and growth."""
    entry = profile(name)
    options = entry["model_options"]
    options["growth_parameters"] = TomatoGrowthParameters.for_model(**entry["growth_parameters"])
    options["phenology_parameters"] = DeKoningParameters(**entry["phenology_parameters"])
    return options


def build_transplant_model(*, start_time, first_anthesis_time, plants_per_m2,
                           initial_growth_state, initial_organ_dm_g_per_plant,
                           shoots_per_plant, fruits_per_truss, initial_buffer_g_m2,
                           leaf_pruning_lai_max, radiation_config):
    """Start at transplanting with specified initial stocks and flowering time.

    Plant density uses greenhouse floor area. Leaf, stem and root dry mass of
    a transplant are in g per plant. The first truss flowers at
    first_anthesis_time with fruits_per_truss fruits.
    The initial growth state gives mean air temperature in degC, the age of
    existing vegetative units, and any dated emergence of vegetative units
    before the first truss flowers. The carbohydrate reserve is in g m-2.
    """
    density = float(plants_per_m2)
    if not math.isfinite(density) or density <= 0:
        raise ValueError("plants_per_m2 must be finite and positive")
    if set(initial_organ_dm_g_per_plant) != {"leaf", "stem", "root"}:
        raise ValueError("transplant initialization requires exactly leaf, stem and root "
                         "dry mass per plant")
    stocks = {organ: float(value) * density
              for organ, value in initial_organ_dm_g_per_plant.items()}
    if first_anthesis_time < start_time:
        raise ValueError("first_anthesis_time must be at or after start_time")

    state = dict(initial_growth_state)
    declared_elsewhere = sorted({"initial_leaf_g_m2", "initial_stem_g_m2", "initial_root_g_m2",
                                 "initial_buffer_g_m2"} & set(state))
    if declared_elsewhere:
        raise ValueError(f"specify these organ stocks as separate arguments: {declared_elsewhere}")
    for required in ("initial_mean_temperature_c", "initial_vegetative_units"):
        if required not in state:
            raise ValueError(f"transplant initialization requires a declared {required}")
    state.update(initial_leaf_g_m2=stocks["leaf"], initial_stem_g_m2=stocks["stem"],
                 initial_root_g_m2=stocks["root"],
                 initial_buffer_g_m2=float(initial_buffer_g_m2))

    model = TomatoModel(
        anthesis_schedule=[dict(time=first_anthesis_time, target_n_fruits=fruits_per_truss)],
        initial_growth_state=state,
        radiation_config=radiation_config,
        leaf_pruning_lai_max=leaf_pruning_lai_max,
        **model_options(),
    )
    model.simulation_start_time = start_time
    model.set_plant_density(plants_per_m2=density, shoots_per_plant=shoots_per_plant)
    model.reset_state()
    return model


def indoor_radiation_row_fields(*, timestamp, inside_w_m2, outside_w_m2, site):
    """Derive indoor shortwave components and photosynthetic photon flux.

    Irradiance above the crop and outdoor horizontal irradiance use W m-2.
    The site and representative time determine solar elevation. The diffuse
    fraction from the glazing partitions the measured indoor total.
    The photon flux uses umol photons m-2 s-1.
    """
    optics = glazing_properties()
    convention = forcing_convention()
    diffuse_fraction = partition_measured_indoor(
        timestamp=timestamp, inside_w_m2=inside_w_m2, outside_w_m2=outside_w_m2,
        site=site, glazing_transmission=optics["glazing_transmission"],
        glazing_haze=optics["glazing_haze"])
    shortwave = float(inside_w_m2)
    return {
        "SW_in_Wm2": shortwave,
        "PAR_umol": shortwave * convention["par_fraction_of_shortwave"]
                    * convention["par_umol_per_w"],
        "indoor_diffuse_fraction": diffuse_fraction,
    }


TOMATO_ENVIRONMENT_COLUMNS = (
    "T_air_C", "SW_out_Wm2", "CO2_ppm", "RH_percent", "wind_speed_ms",
    "n_fruits_per_truss", "SW_in_Wm2", "first_anthesis_DAT", "plant_density_per_m2",
)
_TOMATO_ORGAN_FIELDS = {
    "leaf": "initial_leaf_dm_g_per_plant",
    "stem": "initial_stem_dm_g_per_plant",
    "root": "initial_root_dm_g_per_plant",
}
_TOMATO_SITE_FIELDS = ("latitude_deg", "longitude_deg", "utc_offset_hours")
_TOMATO_SETTING_FIELDS = (
    *_TOMATO_ORGAN_FIELDS.values(), "initial_mean_temperature_C", "initial_buffer_g_m2",
    "shoots_per_plant", "leaf_pruning_lai_max", *_TOMATO_SITE_FIELDS,
)
_TOMATO_VEGETATIVE_FIELD = re.compile(r"veg_unit_([1-9][0-9]*)_(initial_stage|start_datetime|potential_scale)")


def _tomato_local_datetime(value, field):
    timestamp = pd.Timestamp(value)
    if pd.isna(timestamp) or timestamp.tzinfo is not None:
        raise ValueError(f"{field} must be a date and time in local standard time")
    return timestamp.to_pydatetime()


def _blank_csv_cell(value):
    return pd.isna(value) or (isinstance(value, str) and not value.strip())


def tomato_settings_from_row(row):
    """Read transplant conditions and greenhouse coordinates from the first CSV row.

    Initial organ masses are g dry matter per plant. The carbohydrate reserve
    is g per square metre of greenhouse floor. For each vegetative unit, give
    its developmental stage at transplanting or the date and time of emergence,
    together with its potential-growth multiplier.
    """
    unit_ids = set()
    for name in row.keys():
        if isinstance(name, str) and name.startswith("veg_unit_"):
            field = _TOMATO_VEGETATIVE_FIELD.fullmatch(name)
            if field is None:
                raise ValueError(f"unknown tomato vegetative input column {name}")
            unit_ids.add(int(field[1]))
    if not unit_ids and not any(name in row for name in _TOMATO_SETTING_FIELDS):
        return None
    missing = [name for name in _TOMATO_SETTING_FIELDS if _blank_csv_cell(row.get(name))]
    if missing:
        raise ValueError("the first row is missing tomato settings " + ", ".join(missing))
    values = {name: _finite_value(row[name], name) for name in _TOMATO_SETTING_FIELDS}

    initial_units = []
    scheduled_units = []
    for unit_id in sorted(unit_ids):
        prefix = f"veg_unit_{unit_id}"
        stage_name = f"{prefix}_initial_stage"
        date_name = f"{prefix}_start_datetime"
        scale_name = f"{prefix}_potential_scale"
        stage, emergence, scale = (row.get(name) for name in (stage_name, date_name, scale_name))
        blanks = tuple(_blank_csv_cell(value) for value in (stage, emergence, scale))
        if all(blanks):
            continue
        if blanks[0] == blanks[1] or blanks[2]:
            raise ValueError(f"{prefix} requires one initial stage or emergence date and a potential scale")
        scale = _finite_value(scale, scale_name, minimum=0)
        if blanks[0]:
            scheduled_units.append(dict(unit_id=unit_id, potential_scale=scale,
                                        time=_tomato_local_datetime(emergence, date_name)))
        else:
            initial_units.append((unit_id, _finite_value(stage, stage_name, minimum=0), scale))
    return {
        "calendar_year": _tomato_local_datetime(row["datetime"], "datetime").year,
        "initial_organ_dm_g_per_plant": {
            organ: values[name] for organ, name in _TOMATO_ORGAN_FIELDS.items()},
        "initial_growth_state": {
            "initial_mean_temperature_c": values["initial_mean_temperature_C"],
            "initial_vegetative_units": initial_units,
            "preanthesis_vegetative_schedule": scheduled_units,
        },
        "initial_buffer_g_m2": values["initial_buffer_g_m2"],
        "shoots_per_plant": values["shoots_per_plant"],
        "leaf_pruning_lai_max": values["leaf_pruning_lai_max"],
        "radiation_config": {name: values[name] for name in _TOMATO_SITE_FIELDS},
    }


def tomato_model_from_inputs(start_time, settings, inputs):
    """Create the crop using first-interval crop inputs and transplant settings."""
    fruit_field = "fruits_per_truss" if "fruits_per_truss" in inputs else "n_fruits_per_truss"
    fruits = _count(inputs[fruit_field], fruit_field, minimum=1)
    days_to_anthesis = _finite_value(inputs["first_anthesis_DAT"], "first_anthesis_DAT", minimum=0)
    density = _finite_value(inputs["plant_density_per_m2"], "plant_density_per_m2")
    growth = deepcopy(settings["initial_growth_state"])
    for event in growth.get("preanthesis_vegetative_schedule", ()):
        event["time"] = _tomato_local_datetime(event["time"], "vegetative unit emergence")
    return build_transplant_model(
        start_time=start_time,
        first_anthesis_time=start_time + timedelta(days=days_to_anthesis),
        plants_per_m2=density,
        fruits_per_truss=fruits,
        initial_growth_state=growth,
        initial_organ_dm_g_per_plant=settings["initial_organ_dm_g_per_plant"],
        initial_buffer_g_m2=settings["initial_buffer_g_m2"],
        shoots_per_plant=settings["shoots_per_plant"],
        leaf_pruning_lai_max=settings["leaf_pruning_lai_max"],
        radiation_config=settings["radiation_config"],
    )


def tomato_forcing_row(inputs, midpoint, radiation_config):
    """Form one canopy forcing row from the measured greenhouse environment."""
    row = {name: inputs[name] for name in ("T_air_C", "CO2_ppm", "RH_percent", "wind_speed_ms")}
    if "T_rad_C" in inputs:
        row["T_rad_C"] = inputs["T_rad_C"]
    row["radiation_timestamp"] = midpoint
    row.update(indoor_radiation_row_fields(
        timestamp=midpoint, inside_w_m2=inputs["SW_in_Wm2"],
        outside_w_m2=inputs["SW_out_Wm2"], site=radiation_config,
    ))
    return row


def _tomato_environment_frame(input_df):
    columns = list(TOMATO_ENVIRONMENT_COLUMNS)
    missing = [name for name in ("datetime", *columns) if name not in input_df]
    if input_df.empty or missing:
        raise ValueError("input must contain rows with datetime and all greenhouse inputs"
                         + (f" (missing {', '.join(missing)})" if missing else ""))
    frame = input_df.copy()
    times = pd.to_datetime(frame["datetime"], format="ISO8601")
    if not pd.api.types.is_datetime64_dtype(times.dtype) or times.hasnans:
        raise ValueError("datetime must contain dates and times in local standard time")
    if not times.is_monotonic_increasing or times.duplicated().any():
        raise ValueError("datetime must be strictly increasing in the input order")
    frame["datetime"] = times
    values = frame[columns].astype(float)
    if not np.isfinite(values.to_numpy()).all():
        raise ValueError("the greenhouse input columns must contain finite values")
    frame[columns] = values
    radiative = values["T_air_C"]
    if "T_rad_C" in frame:
        raw = frame["T_rad_C"]
        supplied = ~raw.map(_blank_csv_cell)
        parsed = pd.to_numeric(raw.where(supplied), errors="raise")
        if not parsed.loc[supplied].between(-50, 100).all():
            raise ValueError("T_rad_C is outside the supported -50..100 C domain")
        radiative = parsed.fillna(radiative)
    frame["T_rad_C"] = radiative
    return frame


def _tomato_intervals(times, values, start, step_minutes):
    """Yield time and mean conditions at each crop calculation."""
    if step_minutes is None:
        yield from ((current, row) for current, row in zip(times.to_pydatetime(), values, strict=True)
                    if current > start)
        return

    step = timedelta(minutes=_finite_value(step_minutes, "step_minutes", _RESOLUTION_S / 60))
    last_time = times[-1].to_pydatetime()
    ends = times.to_numpy(dtype="datetime64[us]").astype(np.int64)
    start_us = np.datetime64(start, "us").astype(np.int64)
    starts = np.concatenate(([start_us], ends[:-1]))
    begin = start
    while begin < last_time:
        end = min(begin + step, last_time)
        end_us = np.datetime64(end, "us").astype(np.int64)
        first = np.searchsorted(ends, start_us, side="right")
        last = np.searchsorted(ends, end_us, side="left") + 1
        weights = (np.minimum(ends[first:last], end_us)
                   - np.maximum(starts[first:last], start_us)).tolist()
        elapsed = end_us - start_us
        weather = []
        for column in values[first:last].T:
            mean = (column[0] if (column == column[0]).all() else
                    math.fsum(weight * value for weight, value in zip(weights, column, strict=True)) / elapsed)
            weather.append(mean)
        yield end, weather
        begin, start_us = end, end_us


def main(argv=()):
    """Run the greenhouse tomato model using a CSV file."""
    import argparse

    parser = argparse.ArgumentParser(description=main.__doc__, allow_abbrev=False)
    parser.add_argument("--input", default="Tomato_Env.csv", metavar="PATH",
                        help="environment CSV with transplant inputs in its first row")
    parser.add_argument("--output", default="tomato_simulation_results.csv", metavar="PATH",
                        help="path for the simulation output CSV")
    parser.add_argument("--step-minutes", type=float,
                        help="calculation interval in minutes (default is the input interval)")
    arguments = parser.parse_args(list(argv))
    model = TomatoModel()
    try:
        frame = model.load_input_data(arguments.input)
        result = model.run_simulation(frame, arguments.output, step_minutes=arguments.step_minutes)
    except (OSError, ValueError, TypeError, ArithmeticError) as error:
        parser.exit(1, f"Tomato simulation: {error}\n")
    print(f"Results saved to {arguments.output} ({len(result)} rows)")


if __name__ == "__main__":
    import sys

    main(sys.argv[1:])
