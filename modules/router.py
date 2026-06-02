from __future__ import annotations
import logging
from dataclasses import dataclass
from typing import Optional
import networkx as nx
import numpy as np

logger = logging.getLogger(__name__)


def _cfg():
    from config_reloader import get_config
    return get_config()


@dataclass
class DeliveryPath:
    nodes: list
    edges: list
    total_cost: float
    total_time: float
    min_reliability: float
    handoff_count: int
    route_type: str


class MultiCriteriaRouter:
    WK = "composite_weight"

    def __init__(
        self,
        graph: nx.DiGraph,
        weights: Optional[dict] = None,
        mode: str = "hybrid",
    ):
        cfg = _cfg()
        self.graph = graph
        self.mode = mode
        self.weights = weights or {
            "w1": cfg.W1_COST,
            "w2": cfg.W2_TIME,
            "w3": cfg.W3_RELIABILITY,
            "w4": cfg.W4_HANDOFF,
        }
        self._nc: dict = {}
        self._wg: Optional[nx.DiGraph] = None
        self._build()

    def find_path(self, o, d) -> Optional[DeliveryPath]:
        if self._wg is None:
            self._build()
        if o not in self._wg or d not in self._wg:
            return None
        try:
            nodes = nx.shortest_path(self._wg, source=o, target=d, weight=self.WK)
        except (nx.NetworkXNoPath, nx.NodeNotFound):
            return None
        return self._make_path(nodes)

    def invalidate_cache(self):
        self._nc.clear()
        self._wg = None
        self._build()

    def _build(self):
        G = self.graph
        if self.mode == "courier":
            keep = [
                (u, v)
                for u, v, d in G.edges(data=True)
                if d.get("mode") == "courier"
            ]
            Gw = G.edge_subgraph(keep).copy()
        else:
            Gw = G.copy()
        self._precompute(Gw)
        for _, _, d in Gw.edges(data=True):
            d[self.WK] = self._score(d)
        self._wg = Gw

    def _precompute(self, G):
        a = {
            "cost": [],
            "travel_time": [],
            "unreliability": [],
            "handoff_risk": [],
        }
        for _, _, d in G.edges(data=True):
            a["cost"].append(float(d.get("cost", 0)))
            a["travel_time"].append(float(d.get("travel_time", 0)))
            a["unreliability"].append(1 - float(d.get("reliability", 1)))
            a["handoff_risk"].append(float(d.get("handoff_risk", 0)))
        self._nc = {
            k: (float(np.min(v)), float(np.max(v))) if v else (0, 1)
            for k, v in a.items()
        }

    def _norm(self, v, k):
        lo, hi = self._nc.get(k, (0, 1))
        return 0 if hi == lo else (v - lo) / (hi - lo)

    def _score(self, d):
        w = self.weights
        return (
            w["w1"] * self._norm(float(d.get("cost", 0)), "cost")
            + w["w2"] * self._norm(float(d.get("travel_time", 0)), "travel_time")
            + w["w3"] * self._norm(1 - float(d.get("reliability", 1)), "unreliability")
            + w["w4"] * self._norm(float(d.get("handoff_risk", 0)), "handoff_risk")
        )

    def _make_path(self, nodes):
        G = self._wg
        edges = []
        tc = tt = hc = 0
        rels = []
        for i in range(len(nodes) - 1):
            u, v = nodes[i], nodes[i + 1]
            d = dict(G[u][v]) if not isinstance(G[u][v], dict) else G[u][v]
            if any(isinstance(x, dict) for x in d.values()):
                d = list(d.values())[0]
            tc += float(d.get("cost", 0))
            tt += float(d.get("travel_time", 0))
            rels.append(float(d.get("reliability", 1)))
            if d.get("mode") != "courier":
                hc += 1
            edges.append((u, v, d))
        return DeliveryPath(
            nodes=nodes,
            edges=edges,
            total_cost=tc,
            total_time=tt,
            min_reliability=min(rels) if rels else 1,
            handoff_count=hc,
            route_type="courier_only" if hc == 0 else "hybrid",
        )
