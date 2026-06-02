#!/usr/bin/env python3
import copy, json, logging, os, sqlite3, sys, threading, time, uuid
from datetime import datetime
from pathlib import Path

from flask import Flask, request, jsonify, send_from_directory, send_file
from flask_cors import CORS

BASE = Path(__file__).parent
sys.path.insert(0, str(BASE))
os.chdir(BASE)

# Import config reloader 
from config_reloader import get_config, start_config_watcher

# Import modules
from modules.graph_builder import NetworkGraphBuilder
from modules.router import MultiCriteriaRouter
from modules.simulation import SimulationEngine
from modules.evaluator import Evaluator

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(name)s — %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("hulss.server")

app = Flask(__name__, static_folder="static")
CORS(app)

# Scenario metadata (not config-dependent)
SCENARIO_META = {
    "S1": {"id": "S1", "name": "Courier Baseline",  "mode": "courier", "disrupted": False, "color": "#3d9bff"},
    "S2": {"id": "S2", "name": "Hybrid Calm",        "mode": "hybrid",  "disrupted": False, "color": "#00c896"},
    "S3": {"id": "S3", "name": "Courier Disrupted",  "mode": "courier", "disrupted": True,  "color": "#ffb347"},
    "S4": {"id": "S4", "name": "Hybrid Disrupted",   "mode": "hybrid",  "disrupted": True,  "color": "#ff5f7e"},
}
S1_BASELINE_RATE = 0.204
DB_PATH = "outputs/runs.db"

_master_graph      = None
_master_graph_lock = threading.Lock()

# GRAPH MANAGEMENT
def get_master_graph(force_rebuild: bool = False):   
    global _master_graph
    config = get_config()

    with _master_graph_lock:
        if force_rebuild:
            logger.info("Force-rebuilding master graph…")
            _master_graph = None

        if _master_graph is not None:
            return _master_graph

        builder = NetworkGraphBuilder()
        cache = config.GRAPH_CACHE_PATH
        os.makedirs(os.path.dirname(cache) or ".", exist_ok=True)

        use_cache = os.path.exists(cache) and not force_rebuild
        if use_cache:
            logger.info("Loading cached graph from %s", cache)
            try:
                _master_graph = builder.load_graph(cache)
                if _master_graph.number_of_edges() == 0:
                    logger.warning("Cached graph has no edges — rebuilding…")
                    use_cache = False
            except Exception as e:
                logger.warning("Failed to load cached graph: %s", e)
                use_cache = False

        if not use_cache:
            logger.info("Building graph (may take ~30 s)…")
            _master_graph = builder.build()
            try:
                builder.save_graph(cache)
                logger.info("Graph saved to cache")
            except Exception as e:
                logger.warning("Cache save failed: %s", e)

        c = sum(1 for _, _, d in _master_graph.edges(data=True) if d.get("mode") == "courier")
        m = sum(1 for _, _, d in _master_graph.edges(data=True) if d.get("mode") == "matatu")
        logger.info(
            "Master graph ready: %d nodes, %d edges (%d courier, %d matatu)",
            _master_graph.number_of_nodes(), _master_graph.number_of_edges(), c, m,
        )
        return _master_graph


def fresh_graph_copy():  
    G = copy.deepcopy(get_master_graph())    
    NetworkGraphBuilder.reapply_config(G)
    return G



# VALIDATION
def validate_simulation_params(body):
    config = get_config()
    errors = []

    scenario = body.get("scenario", "S1").upper()
    if scenario not in SCENARIO_META:
        errors.append(f"Invalid scenario: {scenario}. Must be S1, S2, S3, or S4")

    for field, lo, hi, default, typ in [
        ("lambda",          1,   50,  config.ARRIVAL_RATE_LOW,           float),
        ("replications",    3,   30,  config.N_RUNS,                     int),
        ("duration",        60,  960, config.SIM_DURATION_MIN,           int),
        ("disruption_start",10,  300, config.DISRUPTION_START_MIN,       int),
        ("removal_pct",     0,   60,  config.DISRUPTION_EDGE_FRACTION*100, float),
    ]:
        try:
            v = typ(body.get(field, default))
            if not (lo <= v <= hi):
                errors.append(f"{field} must be {lo}–{hi}, got {v}")
        except (ValueError, TypeError):
            errors.append(f"{field} must be a valid {typ.__name__}")

    try:
        w1 = float(body.get("w1", config.W1_COST))
        w2 = float(body.get("w2", config.W2_TIME))
        w3 = float(body.get("w3", config.W3_RELIABILITY))
        w4 = float(body.get("w4", config.W4_HANDOFF))
        for wn, wv in [("w1", w1), ("w2", w2), ("w3", w3), ("w4", w4)]:
            if not (0 <= wv <= 1):
                errors.append(f"{wn} must be 0–1, got {wv}")
        if abs(w1 + w2 + w3 + w4 - 1.0) > 0.05:
            errors.append(f"Weights sum to {w1+w2+w3+w4:.2f}, should be ≈ 1.0")
    except (ValueError, TypeError) as e:
        errors.append(f"Weights must be valid numbers: {e}")

    return errors


# DATABASE
def init_db():
    os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
    con = sqlite3.connect(DB_PATH)
    con.execute("""
        CREATE TABLE IF NOT EXISTS runs (
            id            TEXT PRIMARY KEY,
            run_number    INTEGER,
            timestamp     TEXT,
            scenario_id   TEXT,
            scenario_name TEXT,
            lam           REAL, reps INTEGER, duration INTEGER,
            dis_start     INTEGER, removal_pct REAL,
            w1 REAL, w2 REAL, w3 REAL, w4 REAL,
            total_orders  INTEGER,
            success_rate  REAL,
            mean_cost     REAL, std_cost  REAL,
            mean_time     REAL, std_time  REAL,
            res_score     REAL,
            mat_total     INTEGER, rer_total INTEGER,
            payload_json  TEXT,
            csv_path      TEXT
        )
    """)
    con.execute("CREATE TABLE IF NOT EXISTS run_counter (id INTEGER PRIMARY KEY, val INTEGER)")
    con.execute("INSERT OR IGNORE INTO run_counter VALUES (1, 0)")
    con.commit()
    con.close()


def next_run_number() -> int:
    con = sqlite3.connect(DB_PATH)
    con.execute("UPDATE run_counter SET val = val + 1 WHERE id = 1")
    val = con.execute("SELECT val FROM run_counter WHERE id = 1").fetchone()[0]
    con.commit()
    con.close()
    return val


def save_run(run_id, run_number, scenario_id, params, payload, csv_path):
    con = sqlite3.connect(DB_PATH)
    con.execute(
        "INSERT INTO runs VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            run_id, run_number,
            datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            scenario_id, SCENARIO_META[scenario_id]["name"],
            params["lambda"], params["reps"], params["dur"],
            params["dt"], params["rf"] * 100,
            params["w1"], params["w2"], params["w3"], params["w4"],
            payload["totalOrders"],
            payload["meanRate"],
            payload["meanCost"], payload["sdCost"],
            payload["meanTime"], payload["sdTime"],
            payload["resScore"],
            payload["matTotal"], payload["rerTotal"],
            json.dumps(payload), csv_path,
        ),
    )
    con.commit()
    con.close()


def list_runs():
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    rows = con.execute("""
        SELECT id, run_number, timestamp, scenario_id, scenario_name,
               lam, reps, duration, dis_start, removal_pct,
               w1, w2, w3, w4, total_orders, success_rate,
               mean_cost, std_cost, mean_time, std_time,
               res_score, mat_total, rer_total, csv_path
        FROM runs ORDER BY run_number DESC
    """).fetchall()
    con.close()
    result = []
    for r in rows:
        d = dict(r)
        d["run_uuid"]      = d["id"]
        d["created_at"]    = d.get("timestamp", "")
        d["param_lambda"]  = d.get("lam", 0)
        d["param_reps"]    = d.get("reps", 0)
        d["param_duration"]= d.get("duration", 0)
        d["mean_rate"]     = d.get("success_rate", 0)
        result.append(d)
    return result


def get_run_payload(run_id):
    con = sqlite3.connect(DB_PATH)
    row = con.execute("SELECT payload_json FROM runs WHERE id=?", (run_id,)).fetchone()
    con.close()
    return json.loads(row[0]) if row else None


def get_run_meta(run_id):
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    row = con.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
    con.close()
    return dict(row) if row else None


def delete_run_record(run_id):
    con = sqlite3.connect(DB_PATH)
    cur = con.execute("DELETE FROM runs WHERE id=?", (run_id,))
    con.commit()
    con.close()
    return cur.rowcount > 0

# ROUTES
@app.route("/")
def index():
    return send_from_directory(BASE, "index.html")


@app.route("/health")
def health():
    config = get_config()
    try:
        total = sqlite3.connect(DB_PATH).execute("SELECT COUNT(*) FROM runs").fetchone()[0]
    except Exception:
        total = 0
    return jsonify({
        "status": "ok",
        "graph_loaded": _master_graph is not None,
        "total_runs": total,
        "config": {
            "courier_cost_per_km": config.COURIER_COST_PER_KM,
            "matatu_fare_per_seg": config.MATATU_FARE_PER_SEG,
            "courier_speed_kmh":   config.COURIER_SPEED_KMH,
            "matatu_speed_kmh":    config.MATATU_SPEED_KMH,
            "courier_fleet_size":  config.COURIER_FLEET_SIZE,
            "last_reload":         str(datetime.now()),
        },
    })


@app.route("/graph_info")
def graph_info():
    config = get_config()
    try:
        G = get_master_graph()
        c = sum(1 for _, _, d in G.edges(data=True) if d.get("mode") == "courier")
        m = sum(1 for _, _, d in G.edges(data=True) if d.get("mode") == "matatu")
        sample = next(
            ({"cost": d.get("cost", 0), "travel_time": d.get("travel_time", 0)}
             for _, _, d in G.edges(data=True) if d.get("mode") == "courier"),
            None,
        )
        return jsonify({
            "nodes": G.number_of_nodes(),
            "edges": G.number_of_edges(),
            "courier_edges": c,
            "matatu_edges": m,
            "sample_courier_edge": sample,
            "config": {
                "courier_cost_per_km": config.COURIER_COST_PER_KM,
                "matatu_fare_per_seg": config.MATATU_FARE_PER_SEG,
            },
        })
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/config_info")
def config_info():
    config = get_config()
    return jsonify({
        "courier_cost_per_km":       config.COURIER_COST_PER_KM,
        "matatu_fare_per_seg":        config.MATATU_FARE_PER_SEG,
        "courier_speed_kmh":          config.COURIER_SPEED_KMH,
        "matatu_speed_kmh":           config.MATATU_SPEED_KMH,
        "courier_reliability":        config.COURIER_RELIABILITY,
        "matatu_reliability_default": config.MATATU_RELIABILITY_DEFAULT,
        "matatu_handoff_risk_default":config.MATATU_HANDOFF_RISK_DEFAULT,
        "courier_handoff_risk":       config.COURIER_HANDOFF_RISK,
        "courier_fleet_size":         config.COURIER_FLEET_SIZE,
        "weights": {
            "w1_cost":        config.W1_COST,
            "w2_time":        config.W2_TIME,
            "w3_reliability": config.W3_RELIABILITY,
            "w4_handoff":     config.W4_HANDOFF,
        },
        "disruption": {
            "edge_fraction": config.DISRUPTION_EDGE_FRACTION,
            "duration_min":  config.DISRUPTION_DURATION_MIN,
            "start_min":     config.DISRUPTION_START_MIN,
        },
        "simulation": {
            "duration_min":     config.SIM_DURATION_MIN,
            "arrival_rate_low": config.ARRIVAL_RATE_LOW,
            "arrival_rate_high":config.ARRIVAL_RATE_HIGH,
            "n_runs":           config.N_RUNS,
        },
        "last_reload": str(datetime.now()),
    })


@app.route("/reload_config", methods=["POST"])
def reload_config_route():  
    try:
        config = get_config()
        return jsonify({
            "status": "success",
            "message": (
                "Configuration reloaded. Edge weights will be recalculated "
                "automatically on the next simulation run — no graph rebuild needed."
            ),
            "config": {
                "courier_cost_per_km": config.COURIER_COST_PER_KM,
                "matatu_fare_per_seg": config.MATATU_FARE_PER_SEG,
            },
        })
    except Exception as e:
        logger.exception("Failed to reload config")
        return jsonify({"error": str(e)}), 500


@app.route("/rebuild_graph", methods=["POST"])
def rebuild_graph():    
    try:
        get_master_graph(force_rebuild=True)
        config = get_config()
        return jsonify({
            "status": "success",
            "message": "Graph topology rebuilt. Edge weights will be recalculated on next run.",
            "config": {
                "courier_cost_per_km": config.COURIER_COST_PER_KM,
                "matatu_fare_per_seg": config.MATATU_FARE_PER_SEG,
            },
        })
    except Exception as e:
        logger.exception("Failed to rebuild graph")
        return jsonify({"error": str(e)}), 500

# HISTORY ENDPOINTS
@app.route("/runs")
def runs_list():
    return jsonify(list_runs())


@app.route("/runs/<run_id>")
def runs_get(run_id):
    data = get_run_payload(run_id)
    if data is None:
        return jsonify({"error": "Run not found"}), 404
    return jsonify(data)


@app.route("/runs/<run_id>", methods=["DELETE"])
def runs_delete(run_id):
    if delete_run_record(run_id):
        return jsonify({"status": "deleted", "id": run_id})
    return jsonify({"error": "Run not found"}), 404


@app.route("/runs/<run_id>/csv")
def runs_csv(run_id):
    meta = get_run_meta(run_id)
    if meta is None:
        return jsonify({"error": "Run not found"}), 404
    csv_path = meta.get("csv_path", "")
    if not csv_path or not os.path.exists(csv_path):
        return jsonify({"error": "CSV not found on disk"}), 404
    abs_csv = os.path.abspath(csv_path)
    abs_out = os.path.abspath("outputs")
    if not abs_csv.startswith(abs_out):
        return jsonify({"error": "Invalid file path"}), 403
    return send_file(
        abs_csv, mimetype="text/csv",
        as_attachment=True, download_name=os.path.basename(csv_path),
    )


@app.route("/compare")
def compare():
    ids = [x.strip() for x in request.args.get("ids", "").split(",") if x.strip()]
    if not ids:
        return jsonify({"error": "Provide ?ids=id1,id2,…"}), 400
    return jsonify([m for rid in ids if (m := get_run_meta(rid))])

# MAIN SIMULATION ENDPOINT
@app.route("/run_simulation", methods=["POST"])
def run_simulation():
    config = get_config()

    body = request.get_json(force=True) or {}

    errors = validate_simulation_params(body)
    if errors:
        return jsonify({"error": "Validation failed", "details": errors}), 400

    scenario_id = str(body.get("scenario", "S1")).upper()
    if scenario_id not in SCENARIO_META:
        return jsonify({"error": f"Unknown scenario '{scenario_id}'. Use S1–S4."}), 400

    try:
        reps        = max(3, min(30, int(body.get("replications", config.N_RUNS))))
        lam         = max(1, min(50, float(body.get("lambda", config.ARRIVAL_RATE_LOW))))
        duration    = max(60, min(960, int(body.get("duration", config.SIM_DURATION_MIN))))
        dis_start   = max(10, min(300, int(body.get("disruption_start", config.DISRUPTION_START_MIN))))
        removal_pct = max(0, min(60, float(body.get("removal_pct", config.DISRUPTION_EDGE_FRACTION * 100))))
        w1 = float(body.get("w1", config.W1_COST))
        w2 = float(body.get("w2", config.W2_TIME))
        w3 = float(body.get("w3", config.W3_RELIABILITY))
        w4 = float(body.get("w4", config.W4_HANDOFF))
    except (ValueError, TypeError) as e:
        return jsonify({"error": f"Invalid parameter: {e}"}), 400

    weight_sum = w1 + w2 + w3 + w4
    if abs(weight_sum - 1.0) > 0.01:
        logger.warning("Weights sum to %.3f, not 1.0.", weight_sum)

    sc_meta = SCENARIO_META[scenario_id]
    params = {
        "lambda": lam, "reps": reps, "dur": duration,
        "dt": dis_start, "rf": removal_pct / 100,
        "w1": w1, "w2": w2, "w3": w3, "w4": w4,
    }

    logs = []

    def log_cb(lvl, msg):
        logs.append({"t": lvl, "m": msg})

    run_id     = str(uuid.uuid4())[:8]
    run_number = next_run_number()
    t0         = time.time()

    try:
        logs.append({"t": "i", "m": f"[HULSS] Run #{run_number} · {scenario_id} — {sc_meta['name']}"})
        logs.append({"t": "i", "m": (
            f"[CONFIG] λ={lam}/hr  reps={reps}  dur={duration}min  "
            f"disruption={'YES (@t=' + str(dis_start) + 'min)' if sc_meta['disrupted'] else 'NO'}"
        )})
        logs.append({"t": "i", "m": (
            f"[ECONOMICS] Courier: KES {config.COURIER_COST_PER_KM}/km @ {config.COURIER_SPEED_KMH} km/h | "
            f"Matatu: KES {config.MATATU_FARE_PER_SEG}/seg @ {config.MATATU_SPEED_KMH} km/h | "
            f"Fleet: {config.COURIER_FLEET_SIZE} couriers"
        )})

        if abs(weight_sum - 1.0) > 0.01:
            logs.append({"t": "w", "m": f"[WEIGHTS] Sum = {weight_sum:.3f} (not 1.0) — results may be skewed"})

        G = fresh_graph_copy()

        n_courier = sum(1 for _, _, d in G.edges(data=True) if d.get("mode") == "courier")
        n_mat     = sum(1 for _, _, d in G.edges(data=True) if d.get("mode") == "matatu")
        logs.append({"t": "i", "m": (
            f"[GRAPH] {G.number_of_nodes()} nodes, {G.number_of_edges()} edges "
            f"({n_courier} courier, {n_mat} matatu) — "
            f"overlay: {'ACTIVE' if sc_meta['mode'] == 'hybrid' else 'DISABLED'}"
        )})
        for _, _, d in G.edges(data=True):
            if d.get("mode") == "courier":
                logs.append({"t": "i", "m": f"[SAMPLE] Courier edge → cost KES {d['cost']:.2f}, time {d['travel_time']:.2f} min"})
                break

        router = MultiCriteriaRouter(
            G,
            weights={"w1": w1, "w2": w2, "w3": w3, "w4": w4},
            mode=sc_meta["mode"],
        )
        logs.append({"t": "i", "m": (
            f"[ROUTER] Mode: {sc_meta['mode'].upper()} | "
            f"S(p): w₁={w1:.2f} w₂={w2:.2f} w₃={w3:.2f} w₄={w4:.2f}"
        )})

        engine = SimulationEngine(
            router=router,
            scenario=f"{scenario_id} {sc_meta['name']}",
            disrupted=sc_meta["disrupted"],
            log_callback=log_cb,
        )

        if sc_meta["disrupted"]:
            results = engine.run_batch(
                n_runs=reps,
                arrival_rate_per_hour=lam,
                disruption_start=dis_start,
                disruption_fraction=removal_pct / 100,
            )
        else:
            results = engine.run_batch(n_runs=reps, arrival_rate_per_hour=lam)

        logs.append({"t": "ok", "m": f"[SIM] {reps} reps — {len(results)} orders ({time.time()-t0:.1f}s)"})

        baseline = S1_BASELINE_RATE if scenario_id != "S1" else None
        ev = Evaluator()
        payload = ev.to_ui_payload(results, sc_meta, params, baseline, logs)
        payload.update(
            run_id=run_id,
            run_number=run_number,
            timestamp=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        )

        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        csv_path = f"outputs/run{run_number:04d}_{scenario_id}_{ts}.csv"
        try:
            ev.export_csv(results, csv_path)
            payload["csv_path"] = csv_path
            logs.append({"t": "ok", "m": f"[CSV] {len(results)} rows → {csv_path}"})
        except Exception as e:
            payload["csv_path"] = ""
            logs.append({"t": "w", "m": f"[CSV] Export failed: {e}"})

        logs.append({"t": "ok", "m": (
            f"[RESULTS] Success: {payload['meanRate']*100:.1f}%  "
            f"Cost: KES {payload['meanCost']:.0f}  "
            f"Time: {payload['meanTime']:.1f} min  "
            f"Resilience: {payload['resScore']:.3f}"
        )})
        payload["logs"] = logs

        save_run(run_id, run_number, scenario_id, params, payload, csv_path)
        logger.info("Run #%d (%s) id=%s saved.", run_number, scenario_id, run_id)

        return jsonify(payload)

    except Exception as e:
        logger.exception("Simulation error run #%d", run_number)
        logs.append({"t": "e", "m": f"[ERROR] {e}"})
        return jsonify({"error": str(e), "logs": logs}), 500


# ENTRY POINT
if __name__ == "__main__":
    os.makedirs("outputs/figures", exist_ok=True)
    init_db()
    start_config_watcher(interval_seconds=2)

    config = get_config()
    logger.info("=" * 62)
    logger.info("  HULSS Backend  —  http://localhost:5000")
    logger.info("  History DB     —  %s", DB_PATH)
    logger.info("-" * 62)
    logger.info("  Current Configuration:")
    logger.info("    Courier : KES %s/km  %s km/h", config.COURIER_COST_PER_KM, config.COURIER_SPEED_KMH)
    logger.info("    Matatu  : KES %s/seg  %s km/h", config.MATATU_FARE_PER_SEG, config.MATATU_SPEED_KMH)
    logger.info("    Fleet   : %s couriers", config.COURIER_FLEET_SIZE)
    logger.info("    Weights : w1=%s w2=%s w3=%s w4=%s",
                config.W1_COST, config.W2_TIME, config.W3_RELIABILITY, config.W4_HANDOFF)
    logger.info("-" * 62)
    logger.info("  Config auto-reloads every 2 s (no restart needed).")
    logger.info("  Edge weights recalculated automatically on every run.")
    logger.info("  POST /rebuild_graph  — only needed for topology changes.")
    logger.info("  Press Ctrl+C to stop")
    logger.info("=" * 62)

    threading.Thread(target=get_master_graph, daemon=True).start()
    app.run(host="0.0.0.0", port=5000, debug=False, threaded=True)
