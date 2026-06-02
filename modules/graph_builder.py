from __future__ import annotations
import json
import logging
import os
from pathlib import Path
from typing import Optional, Dict, List, Tuple, Any
import networkx as nx
import numpy as np

logger = logging.getLogger(__name__)


def _cfg():
    from config_reloader import get_config
    return get_config()


class NetworkGraphBuilder:
    _current_file = Path(__file__).resolve()
    _project_root = _current_file.parent.parent
    DATA_DIR = _project_root / "data"
    STOPS_FILE = DATA_DIR / "matatu_stops.json"
    ROUTES_FILE = DATA_DIR / "matatu_routes.json"

    def __init__(self):
        self.graph: Optional[nx.DiGraph] = None
        self._stops: List[dict] = []
        self._routes: List[dict] = []
        self._verify_data_files()

    @staticmethod
    def reapply_config(G: nx.DiGraph) -> nx.DiGraph:
        cfg = _cfg()

        for u, v, data in G.edges(data=True):
            mode = data.get("mode", "courier")
            distance = float(data.get("distance", 0.0))

            if mode == "courier":
                data["cost"] = (distance / 1000.0) * cfg.COURIER_COST_PER_KM
                data["travel_time"] = (
                    (distance / 1000.0) / cfg.COURIER_SPEED_KMH
                ) * 60.0
                data["reliability"] = cfg.COURIER_RELIABILITY
                data["handoff_risk"] = cfg.COURIER_HANDOFF_RISK
            else:
                stored_fare = data.get("_base_fare")
                if stored_fare is not None:
                    data["cost"] = float(stored_fare)
                else:
                    data["cost"] = cfg.MATATU_FARE_PER_SEG

                if distance > 0:
                    data["travel_time"] = (
                        (distance / 1000.0) / cfg.MATATU_SPEED_KMH
                    ) * 60.0
                if "reliability" not in data or data["reliability"] == 0:
                    data["reliability"] = cfg.MATATU_RELIABILITY_DEFAULT
                if "handoff_risk" not in data or data["handoff_risk"] == 0:
                    data["handoff_risk"] = cfg.MATATU_HANDOFF_RISK_DEFAULT

        return G

    # Build

    def build(self) -> nx.DiGraph:
        logger.info("Building composite graph for Nairobi...")
        G = self._build_synthetic_graph()
        self._load_matatu_data()
        if self._stops and self._routes:
            self._add_matatu_layer(G)
            logger.info(
                "Added matatu overlay: %d routes, %d stops",
                len(self._routes), len(self._stops),
            )
        else:
            logger.info("No matatu data available – using courier-only graph")
        self._validate_graph(G)
        self.graph = G
        logger.info(
            "Graph build complete: %d nodes, %d edges",
            G.number_of_nodes(), G.number_of_edges(),
        )
        return G

    def _build_synthetic_graph(self) -> nx.DiGraph:
        cfg = _cfg()
        G = nx.DiGraph()
        rng = np.random.default_rng(42)

        origins: Dict[str, Tuple[float, float]] = {
            "Thika Road":   (-1.2197, 36.8877),
            "Mombasa Road": (-1.2833, 36.8200),
            "Ngong Road":   (-1.3580, 36.6580),
            "Waiyaki Way":  (-1.2450, 36.6550),
            "Jogoo Road":   (-1.2680, 36.9050),
        }

        nid = 1000
        corridor_nodes: Dict[str, List[str]] = {}

        for corridor, (lat0, lng0) in origins.items():
            nodes = []
            for i in range(20):
                node_id = str(nid)
                lat = lat0 + i * 0.002 + rng.uniform(-0.0005, 0.0005)
                lng = lng0 + i * 0.002 + rng.uniform(-0.0005, 0.0005)
                G.add_node(node_id, y=lat, x=lng, corridor=corridor,
                           is_matatu_stop=False)
                nodes.append(node_id)
                nid += 1

            for i in range(len(nodes) - 1):
                distance = rng.uniform(300, 800)
                travel_time = self._calculate_travel_time(distance, "courier", cfg)
                cost = self._calculate_cost(distance, "courier", cfg)
                for u, v in [(nodes[i], nodes[i + 1]), (nodes[i + 1], nodes[i])]:
                    G.add_edge(
                        u, v,
                        distance=distance,
                        travel_time=travel_time,
                        cost=cost,
                        reliability=cfg.COURIER_RELIABILITY,
                        handoff_risk=cfg.COURIER_HANDOFF_RISK,
                        mode="courier",
                        corridor=corridor,
                        composite_weight=0.0,
                    )
            corridor_nodes[corridor] = nodes

        self._add_cross_corridor_connections(G, corridor_nodes, rng, cfg)
        return G

    def _add_cross_corridor_connections(
        self,
        G: nx.DiGraph,
        corridor_nodes: Dict[str, List[str]],
        rng: np.random.Generator,
        cfg,
    ) -> None:
        cbd_nodes = []
        for nodes in corridor_nodes.values():
            if len(nodes) >= 3:
                cbd_nodes.extend(nodes[-3:])

        for i in range(len(cbd_nodes)):
            for j in range(i + 1, len(cbd_nodes)):
                distance = rng.uniform(500, 1500)
                travel_time = self._calculate_travel_time(distance, "courier", cfg)
                cost = self._calculate_cost(distance, "courier", cfg)
                for u, v in [(cbd_nodes[i], cbd_nodes[j]),
                             (cbd_nodes[j], cbd_nodes[i])]:
                    G.add_edge(
                        u, v,
                        distance=distance,
                        travel_time=travel_time,
                        cost=cost,
                        reliability=cfg.COURIER_RELIABILITY,
                        handoff_risk=cfg.COURIER_HANDOFF_RISK,
                        mode="courier",
                        corridor="CBD",
                        composite_weight=0.0,
                    )

    # Matatu layer
    def _load_matatu_data(self) -> None:
        try:
            if self.STOPS_FILE.exists():
                with open(self.STOPS_FILE, "r", encoding="utf-8") as f:
                    self._stops = json.load(f).get("stops", [])
                logger.info("Loaded %d matatu stops", len(self._stops))
        except (json.JSONDecodeError, IOError) as e:
            logger.error("Failed to load matatu stops: %s", e)
            self._stops = []

        try:
            if self.ROUTES_FILE.exists():
                with open(self.ROUTES_FILE, "r", encoding="utf-8") as f:
                    self._routes = json.load(f).get("routes", [])
                logger.info("Loaded %d matatu routes", len(self._routes))
        except (json.JSONDecodeError, IOError) as e:
            logger.error("Failed to load matatu routes: %s", e)
            self._routes = []

    def _add_matatu_layer(self, G: nx.DiGraph) -> None:
        if not self._stops or not self._routes:
            return
        nodes_coords = self._build_node_coordinate_index(G)
        if not nodes_coords:
            return
        stop_to_node = self._map_stops_to_nodes(G, nodes_coords)
        total = 0
        for route in self._routes:
            total += self._add_matatu_route(G, route, stop_to_node)
        logger.info("Added %d matatu edges to graph", total)

    def _build_node_coordinate_index(
        self, G: nx.DiGraph
    ) -> Dict[str, Tuple[float, float]]:
        return {
            nid: (data["y"], data["x"])
            for nid, data in G.nodes(data=True)
            if "y" in data and "x" in data
        }

    def _map_stops_to_nodes(
        self,
        G: nx.DiGraph,
        nodes_coords: Dict[str, Tuple[float, float]],
    ) -> Dict[str, str]:
        if not nodes_coords:
            return {}
        node_ids = list(nodes_coords.keys())
        node_lats = np.array([nodes_coords[n][0] for n in node_ids])
        node_lngs = np.array([nodes_coords[n][1] for n in node_ids])

        stop_to_node = {}
        for stop in self._stops:
            lat, lng, sid = stop.get("lat"), stop.get("lng"), stop.get("stop_id")
            if None in (lat, lng, sid):
                continue
            dists = np.sqrt((node_lats - lat) ** 2 + (node_lngs - lng) ** 2)
            nearest = node_ids[int(np.argmin(dists))]
            stop_to_node[sid] = nearest
            G.nodes[nearest]["is_matatu_stop"] = True
            G.nodes[nearest]["stop_id"] = sid
            G.nodes[nearest]["stop_name"] = stop.get("name", sid)
        logger.info("Mapped %d stops to graph nodes", len(stop_to_node))
        return stop_to_node

    def _add_matatu_route(
        self,
        G: nx.DiGraph,
        route: dict,
        stop_to_node: Dict[str, str],
    ) -> int:
        cfg = _cfg()
        stops = route.get("stops", [])
        if len(stops) < 2:
            return 0

        base_fare = float(route.get("fare_kes", cfg.MATATU_FARE_PER_SEG))
        segment_time = float(route.get("avg_segment_time_min", 8))
        route_id = route.get("route_id", "unknown")
        corridor = route.get("corridor", "unknown")

        edges_added = 0
        for i in range(len(stops) - 1):
            sa, sb = stops[i], stops[i + 1]
            if sa not in stop_to_node or sb not in stop_to_node:
                continue
            na, nb = stop_to_node[sa], stop_to_node[sb]

            stop_a_data = self._get_stop_by_id(sa) or {}
            reliability = float(
                stop_a_data.get("reliability", cfg.MATATU_RELIABILITY_DEFAULT)
            )
            handoff_risk = float(
                stop_a_data.get("handoff_risk", cfg.MATATU_HANDOFF_RISK_DEFAULT)
            )

            distance = segment_time * (cfg.MATATU_SPEED_KMH * 1000.0 / 60.0)

            G.add_edge(
                na, nb,
                distance=distance,
                travel_time=segment_time,
                cost=base_fare,
                _base_fare=base_fare,   
                reliability=reliability,
                handoff_risk=handoff_risk,
                mode="matatu",
                corridor=corridor,
                route_id=route_id,
                composite_weight=0.0,
            )
            edges_added += 1
        return edges_added

    def _get_stop_by_id(self, stop_id: str) -> Optional[dict]:
        for s in self._stops:
            if s.get("stop_id") == stop_id:
                return s
        return None

    # Helpers
    @staticmethod
    def _calculate_travel_time(distance_m: float, mode: str, cfg) -> float:
        speed = cfg.COURIER_SPEED_KMH if mode == "courier" else cfg.MATATU_SPEED_KMH
        return (distance_m / 1000.0 / speed) * 60.0

    @staticmethod
    def _calculate_cost(distance_m: float, mode: str, cfg) -> float:
        if mode == "courier":
            return (distance_m / 1000.0) * cfg.COURIER_COST_PER_KM
        return cfg.MATATU_FARE_PER_SEG

    def _validate_graph(self, G: nx.DiGraph) -> None:
        isolated = list(nx.isolates(G))
        if isolated:
            logger.warning("Graph has %d isolated nodes", len(isolated))
        missing_attrs: set = set()
        required = {"distance", "travel_time", "cost", "reliability", "handoff_risk", "mode"}
        for _, _, data in G.edges(data=True):
            missing_attrs.update(required - set(data.keys()))
        if missing_attrs:
            logger.warning("Edges missing attributes: %s", missing_attrs)
        c = sum(1 for _, _, d in G.edges(data=True) if d.get("mode") == "courier")
        m = sum(1 for _, _, d in G.edges(data=True) if d.get("mode") == "matatu")
        logger.info("Graph validation: %d courier edges, %d matatu edges", c, m)

    def save_graph(self, filepath: str) -> None:
        if self.graph is None:
            raise ValueError("No graph to save.")
        os.makedirs(os.path.dirname(filepath) or ".", exist_ok=True)
        nx.write_graphml(self.graph, filepath)
        logger.info("Graph saved to %s", filepath)

    def load_graph(self, filepath: str) -> nx.DiGraph:
        if not os.path.exists(filepath):
            raise FileNotFoundError(f"Graph file not found: {filepath}")
        G = nx.read_graphml(filepath)
        float_attrs = [
            "distance", "travel_time", "cost", "reliability",
            "handoff_risk", "composite_weight", "_base_fare",
        ]
        for _, _, data in G.edges(data=True):
            for attr in float_attrs:
                if attr in data:
                    try:
                        data[attr] = float(data[attr])
                    except (ValueError, TypeError):
                        pass
        self.graph = G
        logger.info(
            "Graph loaded from %s: %d nodes, %d edges",
            filepath, G.number_of_nodes(), G.number_of_edges(),
        )
        return G

    def get_graph_stats(self) -> Dict[str, Any]:
        if self.graph is None:
            return {"error": "No graph loaded"}
        c = sum(1 for _, _, d in self.graph.edges(data=True) if d.get("mode") == "courier")
        m = sum(1 for _, _, d in self.graph.edges(data=True) if d.get("mode") == "matatu")
        return {
            "nodes": self.graph.number_of_nodes(),
            "edges": self.graph.number_of_edges(),
            "courier_edges": c,
            "matatu_edges": m,
            "is_directed": self.graph.is_directed(),
            "has_matatu_layer": m > 0,
        }

    def _verify_data_files(self) -> None:
        if not self.STOPS_FILE.exists():
            logger.warning("Matatu stops file not found: %s", self.STOPS_FILE)
        if not self.ROUTES_FILE.exists():
            logger.warning("Matatu routes file not found: %s", self.ROUTES_FILE)
