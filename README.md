# PhytoSync: Model-Informed Greenhouse Dashboard

PhytoSync uses measured greenhouse climate to model how tomato and cucumber crops grow. Replay a season, follow canopy photosynthesis and transpiration, and compare a change in temperature or CO₂ with your current settings.

<table>
  <tr>
    <td width="50%" valign="top">
      <strong>Today</strong><br>
      <a href="assets/dashboard/dashboard-today.png"><img src="assets/dashboard/dashboard-today.png" alt="Today view of the greenhouse during a crop simulation" width="100%"></a><br>
      See current conditions and what to check next.
    </td>
    <td width="50%" valign="top">
      <strong>Crop metrics</strong><br>
      <a href="assets/dashboard/dashboard-metrics-detail.png"><img src="assets/dashboard/dashboard-metrics-detail.png" alt="Three days of tomato air and canopy temperatures and vapor pressure deficit, with current air temperature, humidity and CO₂ above the charts" width="100%"></a><br>
      Follow air and canopy temperature side by side.
    </td>
  </tr>
  <tr>
    <td width="50%" valign="top">
      <strong>LLM chat</strong><br>
      <a href="assets/dashboard/dashboard-assistant.png"><img src="assets/dashboard/dashboard-assistant.png" alt="Cucumber chat in which the grower asks about a warm canopy and the assistant compares modeled canopy temperature with recorded air temperature" width="100%"></a><br>
      Ask what to check when the canopy warms above the air.
    </td>
    <td width="50%" valign="top">
      <strong>3D greenhouse</strong><br>
      <a href="assets/dashboard/dashboard-greenhouse-3d.png"><img src="assets/dashboard/dashboard-greenhouse-3d.png" alt="Three-dimensional greenhouse with cucumber rows, three example sensor positions and arrows illustrating airflow" width="100%"></a><br>
      Locate crop rows and see example sensor positions and airflow patterns.
    </td>
  </tr>
</table>

## Crop models

The tomato and cucumber crop model implementations below are Copyright © 2026 Yu Hyun Moon.

| Crop | Model file | What the model calculates |
|---|---|---|
| Tomato | [tomato_v2.py](src/model_informed_greenhouse_dashboard/backend/app/services/crop_models/tomato_v2.py) | Truss and fruit development, light interception by 15 canopy layers, photosynthesis, stomatal conductance and the canopy energy balance, and leaf, stem, root and fruit dry mass |
| Cucumber | [cucumber_v2.py](src/model_informed_greenhouse_dashboard/backend/app/services/crop_models/cucumber_v2.py) | Node appearance, leaf expansion and pruning, photosynthesis, stomatal conductance and the canopy energy balance, and vegetative and fruit dry mass |

The cucumber model follows the semi-forcing cucumber crop described by [Shin et al. (2025)](https://doi.org/10.1093/hr/uhaf124).

## From climate records to plant responses

The backend replays time-stamped climate records for a tomato greenhouse and a cucumber greenhouse. Each record gives air temperature, light, CO₂ concentration, relative humidity and air speed at the canopy. One-minute sample records cover a tomato house in summer 2024 and a cucumber house from February to July 2021. They record indoor photosynthetic photon flux density only, which the tomato model treats as fully diffuse, and the tomato sample starts from illustrative crop conditions to show how the model responds to the recorded climate. CSV files uploaded on the **Settings** screen can add outdoor shortwave irradiance and first-row transplant settings.

At each time step the crop model calculates canopy temperature, stomatal conductance, CO₂ assimilation, transpiration, leaf area index and dry matter growth. The **Metrics** tab above plots these calculated responses beside the recorded climate, with sensible and latent heat flux, the temperature–radiation ratio (RTR) trend and a moist-air chart. The seven-day outlook on the **Crop Work** screen runs a copy of the current crop model through the next week of records and reports fruit dry matter growth in kg, canopy transpiration in mm and, for tomato, fresh harvested fruit in kg.

## Comparing operating options

The **Scenario Lab** compares a candidate change in day or night temperature, daytime CO₂ setpoint, relative humidity target or screen closure with the current setting. Its bounded response estimate starts from a snapshot of the calculated crop state, including fruit load, source–sink balance, canopy assimilation and transpiration. For horizons from 24 hours to 14 days it shows the production index (a relative yield index) of the baseline and the candidate, the relative change in percent, and the changes in an energy index and the source–sink balance. Control limits check each change, and local sensitivities rank the settings by effect.

In the 14-day tomato example, warmer days and nights, higher daytime CO₂ and a lower humidity target raise the estimated production index from 75.60 to 77.34 (+2.3%) and the energy index by 3.38 points. The model also flags a risk of heat stress at the higher daytime temperature.

The **RTR Optimizer** starts from an RTR line fitted to days of good production and searches day and night heating and cooling setpoints. It evaluates each candidate on a copy of the current crop model and weighs crop growth against humidity and disease risk, energy and labor.

The **Assistant** answers grower questions from these model values after admission rules check each number's age and consistency. Other screens cover energy, nutrient recipes, weather and produce prices.

## Run it

You need Python 3.12.3 with [Poetry](https://python-poetry.org/) and Node.js 20.19+ or 22.12+. From the repository root, install the dependencies and start the backend.

```bash
poetry install
npm install --prefix frontend
poetry run python -m model_informed_greenhouse_dashboard.backend.app.main
```

In a second terminal, start the frontend and open <http://localhost:5173>.

```bash
npm run dev --prefix frontend
```

The replay starts automatically with the bundled records. Local replay and scenario comparison need no service keys. To enable chat, configure a language model using the settings in [.env.example](.env.example).
