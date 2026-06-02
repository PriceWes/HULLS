from __future__ import annotations
import logging
import os
import sys
from dataclasses import dataclass
from typing import Generator, List, Optional, Callable
import numpy as np

try:
    import simpy
except ImportError:
    _v = os.path.join(os.path.dirname(__file__), "..", "vendor")
    if _v not in sys.path:
        sys.path.insert(0, _v)
    import simpy

logger = logging.getLogger(__name__)


def _cfg():
    from config_reloader import get_config
    return get_config()


@dataclass
class Order:
    order_id: int
    origin: object
    destination: object
    arrival_time: float
    priority: str = "standard"


@dataclass
class OrderResult:
    order_id: int
    scenario: str
    route_type: str
    delivery_cost_kes: float
    delivery_time_min: float
    success: bool
    disruption_encountered: bool
    handoff_count: int
    arrival_time_sim: float
    origin_node: object
    dest_node: object
    run_id: int
    seed: int


class SimulationEngine:
    def __init__(
        self,
        router,
        scenario: str,
        disrupted: bool = False,
        log_callback: Optional[Callable] = None,
    ):
        self.router = router
        self.scenario = scenario
        self.disrupted = disrupted
        self._log_cb = log_callback

    def _emit(self, level, msg):
        logger.info(msg)
        if self._log_cb:
            self._log_cb(level, msg)

    def _is_courier_only_mode(self) -> bool:
        """True when the router is operating in courier-only mode (S1 / S3)."""
        return getattr(self.router, "mode", "hybrid") == "courier"

    # Public API  
    def run(
        self,
        seed: int,
        run_id: int,
        duration_min: float = None,
        arrival_rate_per_hour: float = None,
        disruption_start: int = None,
        disruption_fraction: float = None,
    ) -> List[OrderResult]:
        cfg = _cfg()

        duration = duration_min if duration_min is not None else cfg.SIM_DURATION_MIN
        rpm = (
            arrival_rate_per_hour if arrival_rate_per_hour is not None
            else cfg.ARRIVAL_RATE_LOW
        ) / 60.0

        self._cfg_snapshot = cfg
        self.rng = np.random.default_rng(seed)
        self.results: List[OrderResult] = []
        self._oseq = 0
        self._run_id = run_id
        self._seed = seed
        self._disrupted_edges: set = set()
        self._disrupt_start = (
            disruption_start if disruption_start is not None
            else cfg.DISRUPTION_START_MIN
        )
        self._disrupt_fraction = (
            disruption_fraction if disruption_fraction is not None
            else cfg.DISRUPTION_EDGE_FRACTION
        )

        env = simpy.Environment()
        courier_resource = simpy.Resource(env, capacity=cfg.COURIER_FLEET_SIZE)
        nodes = list(self.router.graph.nodes())
        if len(nodes) < 2:
            raise RuntimeError("Graph has fewer than 2 nodes.")

        env.process(self._order_generator(env, courier_resource, nodes, rpm))
        if self.disrupted:
            env.process(self._disruptor(env))
        env.run(until=duration)
        return self.results

    def run_batch(
        self,
        n_runs: int = None,
        arrival_rate_per_hour: float = None,
        disruption_start: int = None,
        disruption_fraction: float = None,
    ) -> List[OrderResult]:
        cfg = _cfg()
        n = n_runs if n_runs is not None else cfg.N_RUNS
        out = []
        for i in range(1, n + 1):
            out.extend(
                self.run(
                    seed=i,
                    run_id=i,
                    arrival_rate_per_hour=arrival_rate_per_hour,
                    disruption_start=disruption_start,
                    disruption_fraction=disruption_fraction,
                )
            )
        return out

    # SimPy processes
    def _order_generator(self, env, courier_resource, nodes, rate_per_minute) -> Generator:
        while True:
            yield env.timeout(self.rng.exponential(1.0 / rate_per_minute))
            order = self._create_random_order(env.now, nodes)
            env.process(self._deliver_order(env, courier_resource, order))

    def _deliver_order(self, env, courier_resource, order) -> Generator:
        cfg = self._cfg_snapshot
        t0 = env.now
        disruption_hit = False
       
        if self._is_courier_only_mode():
            dispatch_fail_rate = getattr(cfg, "COURIER_DISPATCH_FAILURE_RATE", 0.30)
            if self.rng.random() < dispatch_fail_rate:
                self._log_result(
                    order, t0, env.now, False, 0,
                    disruption_hit, 0, "courier_only",
                )
                return  # Order rejected before reaching the queue

        path = self.router.find_path(order.origin, order.destination)
        if path is None:
            self._log_result(order, t0, env.now, False, 0, False, 0, "failed")
            return
     
        if self._is_courier_only_mode():
            timeout_min = getattr(cfg, "COURIER_DISPATCH_TIMEOUT_MIN", 0.1)
            req = courier_resource.request()
            result = yield req | env.timeout(timeout_min)
            if req not in result:
                # fleet was full, order abandoned
                req.cancel()
                self._log_result(
                    order, t0, env.now, False, 0,
                    disruption_hit, 0, "courier_only",
                )
                return            
            try:
                yield from self._traverse_path(
                    env, cfg, order, t0, path,
                    disruption_hit,
                )
            finally:
                courier_resource.release(req)
        else:            
            with courier_resource.request() as request:
                yield request
                yield from self._traverse_path(
                    env, cfg, order, t0, path,
                    disruption_hit,
                )

    def _traverse_path(
        self, env, cfg, order, t0, initial_path, disruption_hit
    ) -> Generator:
        courier_only = self._is_courier_only_mode()
        courier_edge_rel = getattr(cfg, "COURIER_EDGE_RELIABILITY", 0.75)

        total_cost = 0.0
        current_path = initial_path
        edge_index = 0

        while edge_index < len(current_path.edges):
            u, v, edge_data = current_path.edges[edge_index]
            edge_key = (u, v)
            
            if not self.router.graph.has_edge(u, v) or edge_key in self._disrupted_edges:
                disruption_hit = True
                new_path = self.router.find_path(v, order.destination)
                if new_path is None:
                    self._log_result(
                        order, t0, env.now, False, total_cost,
                        disruption_hit, current_path.handoff_count,
                        current_path.route_type,
                    )
                    return
                current_path = new_path
                edge_index = 0
                continue

            mode = edge_data.get("mode", "courier")

            # Per-edge reliability checks
            if mode != "courier":                
                reliability = float(
                    edge_data.get("reliability", cfg.MATATU_RELIABILITY_DEFAULT)
                )
                if not self.rng.random() < reliability:
                    new_path = self.router.find_path(v, order.destination)
                    if new_path is None:
                        self._log_result(
                            order, t0, env.now, False, total_cost,
                            disruption_hit, current_path.handoff_count,
                            current_path.route_type,
                        )
                        return
                    current_path = new_path
                    edge_index = 0
                    continue
            else:                
                if courier_only and not self.rng.random() < courier_edge_rel:                    
                    new_path = self.router.find_path(v, order.destination)
                    if new_path is None:
                        # No alternative path — order fails 
                        self._log_result(
                            order, t0, env.now, False, total_cost,
                            disruption_hit, current_path.handoff_count,
                            current_path.route_type,
                        )
                        return
                    current_path = new_path
                    edge_index = 0
                    continue
           
            travel_time = float(edge_data.get("travel_time", 1))
            yield env.timeout(travel_time)

            if edge_key in self._disrupted_edges:
                disruption_hit = True

            total_cost += float(edge_data.get("cost", 0))
            edge_index += 1
        
        self._log_result(
            order, t0, env.now, True, total_cost,
            disruption_hit, current_path.handoff_count,
            current_path.route_type,
        )

    def _disruptor(self, env) -> Generator:
        cfg = self._cfg_snapshot
        yield env.timeout(self._disrupt_start)
        G = self.router.graph
        courier_edges = [
            (u, v, dict(d))
            for u, v, d in G.edges(data=True)
            if d.get("mode") == "courier"
        ]
        num_to_remove = max(1, int(len(courier_edges) * self._disrupt_fraction))
        removed_indices = self.rng.choice(len(courier_edges), size=num_to_remove, replace=False)
        removed_edges = [courier_edges[i] for i in removed_indices]

        self._emit(
            "warn",
            f"[DISRUPTION] t={env.now:.0f}min — removing {len(removed_edges)} "
            f"courier edges ({self._disrupt_fraction * 100:.0f}%)",
        )

        for u, v, edge_data in removed_edges:
            if G.has_edge(u, v):
                G.remove_edge(u, v)
            self._disrupted_edges.add((u, v))

        self.router.invalidate_cache()
        yield env.timeout(cfg.DISRUPTION_DURATION_MIN)

        for u, v, edge_data in removed_edges:
            if not G.has_edge(u, v):
                G.add_edge(u, v, **edge_data)
            self._disrupted_edges.discard((u, v))

        self.router.invalidate_cache()
        self._emit(
            "ok",
            f"[DISRUPTION] t={env.now:.0f}min — {len(removed_edges)} edges restored",
        )   

    def _create_random_order(self, current_time, nodes):
        self._oseq += 1
        while True:
            origin, destination = self.rng.choice(nodes, size=2, replace=False)
            if origin != destination:
                break
        priority = "express" if self.rng.random() < 0.2 else "standard"
        return Order(
            order_id=self._oseq,
            origin=origin,
            destination=destination,
            arrival_time=current_time,
            priority=priority,
        )

    def _log_result(
        self, order, start_time, end_time, success, cost,
        disruption_encountered, handoff_count, route_type,
    ):
        self.results.append(
            OrderResult(
                order_id=order.order_id,
                scenario=self.scenario,
                route_type=route_type,
                delivery_cost_kes=round(cost, 2),
                delivery_time_min=round(end_time - start_time, 2),
                success=success,
                disruption_encountered=disruption_encountered,
                handoff_count=handoff_count,
                arrival_time_sim=round(order.arrival_time, 2),
                origin_node=order.origin,
                dest_node=order.destination,
                run_id=self._run_id,
                seed=self._seed,
            )
        )