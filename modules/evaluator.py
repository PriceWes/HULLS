# evaluator.py
from __future__ import annotations
import logging
import os
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional

import numpy as np
import pandas as pd
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt  

from .simulation import OrderResult

logger = logging.getLogger(__name__)


def _cfg():
    from config_reloader import get_config
    return get_config()


@dataclass
class MetricsSummary:
    scenario: str
    n_runs: int
    n_orders: int
    mean_cost: float
    std_cost: float
    mean_time: float
    std_time: float
    delivery_success_rate: float
    resilience_score: float


class Evaluator:
    def __init__(self, figures_dir: str = "outputs/figures"):
        self.figures_dir = Path(figures_dir)
        self.figures_dir.mkdir(parents=True, exist_ok=True)

    def compute_metrics(
        self,
        results: List[OrderResult],
        baseline: Optional[float] = None,
    ) -> MetricsSummary:
        if not results:
            return MetricsSummary("unknown", 0, 0, 0, 0, 0, 0, 0, 1)
        completed = [r for r in results if r.success]
        costs = [r.delivery_cost_kes for r in completed]
        times = [r.delivery_time_min for r in completed]
        rate = len(completed) / len(results)
        return MetricsSummary(
            scenario=results[0].scenario,
            n_runs=len({r.run_id for r in results}),
            n_orders=len(results),
            mean_cost=float(np.mean(costs)) if costs else 0.0,
            std_cost=float(np.std(costs)) if costs else 0.0,
            mean_time=float(np.mean(times)) if times else 0.0,
            std_time=float(np.std(times)) if times else 0.0,
            delivery_success_rate=rate,
            resilience_score=(
                rate / baseline if baseline and baseline > 0 else 1.0
            ),
        )

    def export_csv(self, results: List[OrderResult], filepath: str):
        os.makedirs(os.path.dirname(filepath) or ".", exist_ok=True)
        cols = [
            "run_id", "seed", "scenario", "order_id", "origin_node", "dest_node",
            "route_type", "delivery_cost_kes", "delivery_time_min", "success",
            "disruption_encountered", "handoff_count", "arrival_time_sim",
        ]
        pd.DataFrame(
            [{c: getattr(r, c) for c in cols} for r in results], columns=cols
        ).to_csv(filepath, index=False)

    def to_ui_payload(
        self,
        results: List[OrderResult],
        sc_meta: dict,
        params: dict,
        baseline: Optional[float] = None,
        logs: List[dict] = None,
    ) -> dict:
        cfg = _cfg()

        m = self.compute_metrics(results, baseline)
        completed = [r for r in results if r.success]

        per_run_rates = []
        for rid in sorted({r.run_id for r in results}):
            batch = [r for r in results if r.run_id == rid]
            per_run_rates.append(
                sum(r.success for r in batch) / len(batch) if batch else 0.0
            )

        mat_total = sum(1 for r in completed if r.route_type == "hybrid")
        rer_total = sum(1 for r in completed if r.disruption_encountered)

        sample_del = completed[:500]
        all_del_formatted = [
            {
                "cost": r.delivery_cost_kes,
                "time": r.delivery_time_min,
                "type": r.route_type,
                "d": r.disruption_encountered,
                "h": r.handoff_count,
            }
            for r in sample_del
        ]

        return {
            "scenario_id":    sc_meta["id"],
            "scenario_name":  sc_meta["name"],
            "scenario_color": sc_meta["color"],
            "mode":           sc_meta["mode"],
            "disrupted":      sc_meta["disrupted"],

            "params": params,

            "totalOrders": m.n_orders,
            "meanRate":    m.delivery_success_rate,
            "meanCost":    m.mean_cost,
            "meanTime":    m.mean_time,
            "sdCost":      m.std_cost,
            "sdTime":      m.std_time,
            "rerTotal":    rer_total,
            "matTotal":    mat_total,
            "resScore":    m.resilience_score,
            "reps":        m.n_runs,

            "perRun": per_run_rates,

            # Detailed delivery data
            "allDel": all_del_formatted,

            "config_snapshot": {
                "courier_cost_per_km":       cfg.COURIER_COST_PER_KM,
                "matatu_fare_per_seg":        cfg.MATATU_FARE_PER_SEG,
                "courier_speed_kmh":          cfg.COURIER_SPEED_KMH,
                "matatu_speed_kmh":           cfg.MATATU_SPEED_KMH,
                "courier_reliability":        cfg.COURIER_RELIABILITY,
                "matatu_reliability_default": cfg.MATATU_RELIABILITY_DEFAULT,
                "courier_fleet_size":         cfg.COURIER_FLEET_SIZE,
            },

            "logs": logs or [],
        }
