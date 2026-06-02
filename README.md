# HULSS — Hybrid Urban Logistics Simulation System
## Full-Stack Setup Guide

---

### Project Structure

```
hulss_app/
├── app.py                  ← Flask backend (run this)
├── config.py               ← All simulation parameters
├── index.html              ← UI (served by Flask at http://localhost:5000)
├── requirements.txt
├── modules/
│   ├── __init__.py
│   ├── graph_builder.py    ← Module 1: OSMnx + matatu graph
│   ├── router.py           ← Module 2: Modified Dijkstra S(p) routing
│   ├── simulation.py       ← Module 3: SimPy DES engine
│   └── evaluator.py        ← Module 4: Metrics + CSV export
├── data/
│   ├── matatu_stops.json   ← 50 matatu stops across 5 Nairobi corridors
│   └── matatu_routes.json  ← 10 directional routes
└── outputs/                ← CSVs written here (auto-created)
    └── figures/
```

---

### Quick Start (3 steps)

**Step 1 — Install dependencies**
```bash
pip install -r requirements.txt
```

**Step 2 — Start the backend**
```bash
python app.py
```
You will see:
```
============================================================
 HULSS Backend  —  http://localhost:5000
 Press Ctrl+C to stop
============================================================
```

**Step 3 — Open the UI**

Navigate to **http://localhost:5000** in your browser.

---

### How It Works

```
Browser (index.html)
  │
  │  User selects scenario + adjusts sliders
  │  Clicks "Run Simulation"
  │
  ▼
POST /run_simulation  (JSON payload)
  │
  ├─ Scenario ID, replications, λ, duration
  ├─ Disruption start time, edge removal %
  └─ Routing weights w1, w2, w3, w4
  │
  ▼
Flask (app.py)
  ├─ Loads / caches Nairobi graph (GraphML)
  ├─ Builds MultiCriteriaRouter with user weights
  ├─ Runs SimulationEngine.run_batch() — real SimPy DES
  ├─ Evaluator.to_ui_payload() → JSON matching renderR() shape
  └─ Exports CSV to outputs/
  │
  ▼
Browser receives JSON → renderR() draws all charts
```

---

### API Reference

#### `POST /run_simulation`

**Request body (all fields optional — defaults from config.py):**

| Field             | Type   | Default | Description                          |
|-------------------|--------|---------|--------------------------------------|
| `scenario`        | string | `"S1"`  | `"S1"` `"S2"` `"S3"` `"S4"`         |
| `replications`    | int    | `15`    | Independent simulation runs (3–30)   |
| `lambda`          | float  | `5`     | Order arrival rate (orders/hr)       |
| `duration`        | int    | `480`   | Simulation length (minutes)          |
| `disruption_start`| int    | `120`   | When disruption fires (minutes)      |
| `removal_pct`     | float  | `20`    | Courier edges removed during disruption (%) |
| `w1`              | float  | `0.35`  | Cost weight in S(p)                  |
| `w2`              | float  | `0.35`  | Time weight in S(p)                  |
| `w3`              | float  | `0.20`  | Reliability weight in S(p)           |
| `w4`              | float  | `0.10`  | Handoff risk weight in S(p)          |

**Example request:**
```bash
curl -X POST http://localhost:5000/run_simulation \
  -H "Content-Type: application/json" \
  -d '{"scenario":"S4","replications":5,"lambda":10,"w1":0.5,"w2":0.3,"w3":0.1,"w4":0.1}'
```

**Response fields (subset):**

| Field          | Description                                      |
|----------------|--------------------------------------------------|
| `totalOrders`  | Total orders generated across all replications   |
| `meanRate`     | Delivery success rate (0–1)                      |
| `meanCost`     | Mean delivery cost (KES)                         |
| `meanTime`     | Mean delivery time (minutes)                     |
| `sdCost`       | Standard deviation of cost                       |
| `sdTime`       | Standard deviation of time                       |
| `resScore`     | Resilience score (this_rate / S1_baseline_rate)  |
| `matTotal`     | Count of deliveries using matatu edges            |
| `rerTotal`     | Count of orders rerouted mid-transit             |
| `perRun`       | Array of per-replication success rates           |
| `allDel`       | Array of delivered order records (cost/time/type)|
| `logs`         | Simulation log messages [{t, m}]                 |

#### `GET /health`
Returns `{"status": "ok", "graph_loaded": true/false}`

#### `GET /graph_info`
Returns node/edge counts of the loaded graph.

---

### Customising Parameters

Edit `config.py` to change defaults:

```python
# Scoring function weights (must sum to 1.0)
W1_COST        = 0.35
W2_TIME        = 0.35
W3_RELIABILITY = 0.20
W4_HANDOFF     = 0.10

# Disruption defaults
DISRUPTION_EDGE_FRACTION = 0.20   # 20% of courier edges removed
DISRUPTION_DURATION_MIN  = 90     # disruption lasts 90 simulated minutes
DISRUPTION_START_MIN     = 120    # fires 2 hours into simulation

# Fleet and demand
COURIER_FLEET_SIZE = 10
ARRIVAL_RATE_LOW   = 5    # orders/hr
```

---

### Scenarios

| ID | Name               | Mode           | Disruption              |
|----|--------------------|----------------|-------------------------|
| S1 | Courier Baseline   | Courier only   | None                    |
| S2 | Hybrid Calm        | Courier+Matatu | None                    |
| S3 | Courier Disrupted  | Courier only   | 20% edge removal @t=120 |
| S4 | Hybrid Disrupted   | Courier+Matatu | 20% edge removal @t=120 |

---

### Output Files

After each simulation run, results are written to `outputs/`:

```
outputs/
├── results_S1_Courier_Baseline.csv    ← 13-column per-order data
├── results_S2_Hybrid_Calm.csv
├── results_S3_Courier_Disrupted.csv
├── results_S4_Hybrid_Disrupted.csv
└── nairobi_graph.graphml              ← cached graph (auto-reused)
```

**CSV columns:** `run_id, seed, scenario, order_id, origin_node, dest_node, route_type, delivery_cost_kes, delivery_time_min, success, disruption_encountered, handoff_count, arrival_time_sim`

### WESLIY OBONYOS