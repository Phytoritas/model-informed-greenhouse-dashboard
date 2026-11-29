# PhytoSync: Model-Informed Greenhouse Dashboard

PhytoSync uses measured greenhouse climate to model how tomato and cucumber crops grow. Replay a season, follow canopy photosynthesis and transpiration, and compare a change in temperature or CO₂ with your current settings.

<p align="center">
  <img src="docs/images/dashboard-overview.png" alt="Metrics tab of the PhytoSync Overview, with greenhouse climate tiles and time series of air and canopy temperature, vapor pressure deficit, stomatal conductance, photosynthesis and transpiration" width="100%">
  <br>
  <sub>Metrics tab replaying the tomato greenhouse sample at 13:00 KST on 24 June 2024, with three days plotted.</sub>
</p>

## Crop models

The tomato and cucumber crop model implementations below are Copyright © 2026 Yu Hyun Moon.

| Crop | Model file | What the model calculates |
|---|---|---|
| Tomato | [tomato_v2.py](src/model_informed_greenhouse_dashboard/backend/app/services/crop_models/tomato_v2.py) | Truss and fruit development, light interception by 15 canopy layers, photosynthesis, stomatal conductance and the canopy energy balance, and leaf, stem, root and fruit dry mass |
| Cucumber | [cucumber_v2.py](src/model_informed_greenhouse_dashboard/backend/app/services/crop_models/cucumber_v2.py) | Node appearance, leaf expansion and pruning, photosynthesis, stomatal conductance and the canopy energy balance, and vegetative and fruit dry mass |

The cucumber model follows the semi-forcing cucumber crop described by [Shin et al. (2025)](https://doi.org/10.1093/hr/uhaf124). [docs/setup.md](docs/setup.md#crop-model-details) lists the processes and sources of both models.

## From climate records to plant responses

The backend replays time-stamped climate records for a tomato greenhouse and a cucumber greenhouse. Each record gives air temperature, light, CO₂ concentration, relative humidity and air speed at the canopy. One-minute sample records cover a tomato house in summer 2024 and a cucumber house from February to July 2021. They record indoor photosynthetic photon flux density only, which the tomato model treats as fully diffuse, and the tomato sample starts from illustrative crop conditions to show how the model responds to the recorded climate. CSV files uploaded on the **Settings** screen can add outdoor shortwave irradiance and first-row transplant settings, as [docs/setup.md](docs/setup.md#light-and-starting-conditions) describes.

At each time step the crop model calculates canopy temperature, stomatal conductance, CO₂ assimilation, transpiration, leaf area index and dry matter growth. The **Metrics** tab above plots these calculated responses beside the recorded climate, with sensible and latent heat flux, the temperature–radiation ratio (RTR) trend and a moist-air chart. The seven-day outlook on the **Crop Work** screen runs a copy of the current crop model through the next week of records and reports fruit dry matter growth in kg, canopy transpiration in mm and, for tomato, fresh harvested fruit in kg.

## Comparing operating options

The **Scenario Lab** compares a candidate change in day or night temperature, daytime CO₂ setpoint, relative humidity target or screen closure with the current setting. Its bounded response estimate starts from a snapshot of the calculated crop state, including fruit load, source–sink balance, canopy assimilation and transpiration. For horizons from 24 hours to 14 days it shows the production index (a relative yield index) of the baseline and the candidate, the relative change in percent, and the changes in an energy index and the source–sink balance. Control limits check each change, and local sensitivities rank the settings by effect.

<p align="center">
  <img src="docs/images/dashboard-scenario-lab.png" alt="Fourteen-day tomato scenario with warmer day and night temperatures, higher daytime CO₂ and lower humidity. The modeled production index rises from 75.60 to 77.34 and the energy index rises by 3.38 points relative to the baseline." width="100%">
  <br>
  <sub>In this 14-day tomato scenario, the model estimates a 2.3% higher production index than under the current settings and flags a risk of heat stress at the higher daytime temperature.</sub>
</p>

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

The replay starts automatically with the bundled records. Local replay and scenario comparison need no service keys. [docs/setup.md](docs/setup.md) covers the optional language model, knowledge database and data-service keys, the one-command launchers, the CSV format, development checks and troubleshooting.
