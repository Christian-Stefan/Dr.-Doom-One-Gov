"""Live Broker 1 + Broker 2 Control-Plane HTTP Service (port 8300).

Control Plane (Metadata ONLY — prompts are rejected):
  POST /broker/plan         Broker 1 builds Routing Map A(i); escalates C -> Broker 2 -> A(b) if needed
  POST /broker/queue        Enqueues metadata Q
  POST /broker/flush        Computes batch Routing Map A(i) (with Broker 2 escalation if needed)
  POST /broker2/command     Direct Command (C) test endpoint on Broker 2
  POST /broker/settle       Records anonymized completion receipt (tokens + EUR) from Origin IG
  GET  /broker/state        Live state for all 4 IGs, Broker 1, Broker 2, Commercial & Research Compute
  POST /broker/admin/load   Load slider proxy for both federation gateways and external providers
  POST /broker/admin/hour   Switch simulated clock (10:00 Day vs 02:00 Night for Research Compute)

Simulated Data-Plane Endpoints (used directly P2P by Origin IG):
  POST /external/v1/chat/completions   Simulated Commercial (eu-cloud) & Research (onderzoek-ai) inference
  GET  /external/v1/status             Live capacity & availability of external providers
  POST /ig/execute & /ig/execute_map   Origin-IG demo helpers calling ig_executor.py
"""

from __future__ import annotations

import argparse
import itertools
import sys
import threading
import time
from collections import defaultdict
from http.server import ThreadingHTTPServer
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "tooling"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from broker2 import Broker2Service
from ig_datastore import get_ig_store
from explainer import explain_decision, is_configured as greenpt_ready
from inferentienet.cost_tool import allocate_batch
from inferentienet.httpjson import JSONHandler, request_json
from inferentienet.model import World, load_world

DASHBOARD_FILE = Path(__file__).resolve().parent / "dashboard.html"
DEFAULT_EXTERNAL_BUDGET_EUR = 50.0


def _err(message: str, kind: str = "invalid_request_error") -> dict:
    return {"error": {"message": message, "type": kind}}


class Broker1Service:
    def __init__(self, world: World, gateway_host: str = "127.0.0.1", port: int = 8300, hour: float = 10.0):
        self.world = world
        self.gateway_host = gateway_host
        self.base_url = f"http://{gateway_host}:{port}"
        self.hour = hour

        self.lock = threading.Lock()
        self.job_counter = itertools.count(1)
        self.map_counter = itertools.count(1)
        self.cycle_num = 0

        # Broker 2 + External Compute (Commercial & Research)
        self.broker2 = Broker2Service(world, base_url=self.base_url)
        self.external_budget: dict[str, float] = {
            org: DEFAULT_EXTERNAL_BUDGET_EUR for org in world.network.organisations
        }

        # Pure control-plane state
        self.pending_queue: list[dict] = []
        self.plans: list[dict] = []
        self.decisions: list[dict] = []
        self.blocked_at_intake: list[dict] = []
        self.ledger: dict[str, dict] = defaultdict(lambda: {"jobs": 0, "tokens": 0, "eur": 0.0, "zone": "federation"})

    # ------------------------------------------------------------------
    # 1. Poll live /federation/v1/status on all 4 gateways (I)
    # ------------------------------------------------------------------
    def poll_federation(self) -> tuple[dict, dict]:
        org_view, site_loads = {}, {}
        for org_id, org in self.world.network.organisations.items():
            url = f"http://{self.gateway_host}:{org.gateway_port}"
            try:
                code, body, _ = request_json(f"{url}/federation/v1/status", timeout=1.5)
                if code == 200 and isinstance(body, dict):
                    sites = body.get("sites", {})
                    org_view[org_id] = {"online": True, "url": url, "sites": sites}
                    for sid, st in sites.items():
                        site_loads[sid] = {
                            "utilisation": float(st.get("utilisation") or 0.0),
                            "external_load_s": float(st.get("external_load_s") or 0.0),
                            "accepting": True,
                        }
                    continue
            except OSError:
                pass

            org_view[org_id] = {"online": False, "url": url, "sites": {}}
            for site in self.world.network.sites.values():
                if site.owner == org_id:
                    site_loads[site.id] = {"utilisation": 1.0, "external_load_s": 0.0, "accepting": False}
        return org_view, site_loads

    # ------------------------------------------------------------------
    # 2. Metadata-Only + Legal Gate (strictly rejects prompts/messages)
    # ------------------------------------------------------------------
    def _validate_metadata(self, item: dict, headers=None) -> tuple[dict | None, tuple[int, dict] | None]:
        headers = headers or {}
        if "messages" in item or "prompt" in item:
            return None, (
                400,
                _err("Control-plane violation: Broker 1 accepts job metadata only — keep prompts/messages inside your Column."),
            )

        org = item.get("org") or headers.get("X-Origin-Org")
        if org not in self.world.network.organisations:
            known = ", ".join(self.world.network.organisations)
            return None, (400, _err(f"'org' (or X-Origin-Org) is required (known: {known})."))

        data_class = item.get("data_class") or headers.get("X-Data-Class")
        if not data_class:
            rec = {"org": org, "data_class": None, "reason": "Missing data_class (fail closed)."}
            with self.lock:
                self.blocked_at_intake.append(rec)
            return None, (400, _err(rec["reason"]))

        if data_class not in self.world.policy.data_classes:
            rec = {"org": org, "data_class": data_class, "reason": f"Unknown data_class {data_class!r} (fail closed to Column)."}
            with self.lock:
                self.blocked_at_intake.append(rec)
            print(f"[GATE BLOCKED] org={org} | data_class={data_class!r} -> 403 Fail-closed to own Column")
            return None, (403, _err(rec["reason"], "permission_error"))

        dc = self.world.policy.data_classes[data_class]
        if "federatie" not in dc.allowed_relations:
            rec = {"org": org, "data_class": data_class, "reason": f"Legal block: '{data_class}' may never leave own Column."}
            with self.lock:
                self.blocked_at_intake.append(rec)
            print(f"[GATE BLOCKED] org={org} | data_class={data_class} -> 403 Legal block (own Column only)")
            return None, (403, _err(rec["reason"], "permission_error"))

        task = item.get("task") or headers.get("X-Task") or "chat"
        if task not in self.world.policy.tasks:
            return None, (400, _err(f"Unknown task {task!r} (known: {', '.join(self.world.policy.tasks)})."))

        tier = item.get("tier") or headers.get("X-Tier") or "interactief"
        if tier not in self.world.policy.tiers:
            return None, (400, _err(f"Unknown tier {tier!r} (known: {', '.join(self.world.policy.tiers)})."))

        wid = item.get("workload_id") or f"Q-{next(self.job_counter)}"
        meta = {
            "workload_id": wid,
            "org": org,
            "data_class": data_class,
            "tier": tier,
            "task": task,
            "use_case": item.get("use_case") or headers.get("X-Use-Case"),
            "tokens_in": int(item.get("tokens_in") or 500),
            "max_tokens": int(item.get("max_tokens") or 400),
            "submitted_at": round(time.time(), 2),
        }
        if item.get("ref_gpu_sec") is not None:
            meta["ref_gpu_sec"] = float(item["ref_gpu_sec"])
        return meta, None

    # ------------------------------------------------------------------
    # 3. Build Routing & Cost Map A(i) — with C -> Broker 2 -> A(b) Escalation
    # ------------------------------------------------------------------
    def _build_routing_map(self, jobs: list[dict], blocked: list[dict], source: str) -> dict:
        org_view, site_loads = self.poll_federation()
        plan_id = f"MAP-{next(self.map_counter)}"
        job_by_id = {j["workload_id"]: j for j in jobs}

        if jobs:
            batch = allocate_batch(jobs, site_loads, hour=self.hour, world=self.world)
            processing_order = batch["processing_order"]
            allocations = batch["allocations"]
        else:
            processing_order, allocations = [], []

        for alloc in allocations:
            alloc["via_broker2"] = False
            alloc["zone"] = "federation"

            if alloc["status"] == "RANKED":
                for cand in alloc.get("ranked_candidates", []):
                    peer_url = org_view[cand["owner_org"]]["url"]
                    cand["zone"] = "federation"
                    cand["federation_endpoint"] = f"{peer_url}/federation/v1/chat/completions"
                    cand["status_endpoint"] = f"{peer_url}/federation/v1/status"
                continue

            # Federation had no eligible peer -> check whether Broker 1 may issue Command C to Broker 2
            dc = self.world.policy.data_classes.get(alloc["data_class"])
            outside_permitted = dc is not None and bool(set(dc.allowed_relations) & {"onderzoek", "commercieel"})

            if alloc["status"] == "NO_ELIGIBLE_FEDERATION_PEER" and outside_permitted:
                meta = job_by_id[alloc["workload_id"]]
                with self.lock:
                    budget_left = self.external_budget.get(meta["org"], 0.0)

                # Broker 1 -> Command C -> Broker 2 -> Answer A(b)
                ab = self.broker2.handle_command(meta, hour=self.hour, budget_eur=budget_left)
                alloc["via_broker2"] = True
                alloc["command_id"] = ab["command_id"]

                if ab["status"] == "RANKED":
                    alloc["status"] = "RANKED"
                    alloc["zone"] = "outside"
                    alloc["best_site"] = ab["best_site"]
                    alloc["backup_sites"] = ab["backup_sites"]
                    alloc["ranked_candidates"] = ab["ranked_candidates"]
                    alloc["reason"] = f"Federation full -> Broker 1 sent {ab['command_id']} -> {ab['reason']}"
                else:
                    alloc["status"] = ab["status"]
                    alloc["reason"] = f"Federation full -> Broker 1 sent {ab['command_id']} -> {ab['reason']}"
            elif alloc["status"] == "NO_ELIGIBLE_FEDERATION_PEER":
                alloc["reason"] += f" ('{alloc['data_class']}' cannot escalate to Broker 2)."

        routing_map = {
            "plan_id": plan_id,
            "source": source,
            "hour": self.hour,
            "control_plane_only": True,
            "simulated": True,
            "processing_order": processing_order,
            "routing_map": allocations,
            "blocked": blocked,
        }
        with self.lock:
            self.plans.append(routing_map)
            self.plans = self.plans[-30:]

        print(f"\n[A(i) MAP {plan_id}] source={source} | hour={int(self.hour):02d}:00 | order={processing_order}")
        for a in allocations:
            top = a["ranked_candidates"][0] if a["ranked_candidates"] else None
            if top:
                via = f"via Broker 2 ({a.get('command_id')})" if a.get("via_broker2") else "intra-federation"
                print(
                    f"  [{a['workload_id']}] {a['org']} -> A(i): {top['site_id']} ({via}) "
                    f"| score={top['total_score']} | est=EUR {top['estimated_charge_eur']:.4f}"
                )
            else:
                print(f"  [{a['workload_id']}] {a['org']} -> {a['status']} ({a['reason']})")
        return routing_map

    # ------------------------------------------------------------------
    # 4. Control-Plane Endpoints
    # ------------------------------------------------------------------
    def handle_plan(self, body: dict, headers) -> tuple[int, dict, dict]:
        raw_items = body.get("requests") if isinstance(body.get("requests"), list) else [body]
        if not raw_items:
            return 400, _err("'requests' list cannot be empty."), {}

        valid_jobs, blocked = [], []
        for idx, item in enumerate(raw_items):
            if not isinstance(item, dict):
                return 400, _err(f"Item #{idx} must be a JSON object."), {}
            meta, err = self._validate_metadata(item, headers if len(raw_items) == 1 else {})
            if err:
                code, err_body = err
                if code == 400 or len(raw_items) == 1:
                    return code, err_body, {}
                blocked.append({
                    "workload_id": item.get("workload_id") or f"BLOCKED-{idx + 1}",
                    "org": item.get("org"),
                    "data_class": item.get("data_class"),
                    "status": "BLOCKED_TO_COLUMN",
                    "reason": err_body["error"]["message"],
                })
            else:
                valid_jobs.append(meta)

        routing_map = self._build_routing_map(valid_jobs, blocked, source="plan")
        return 200, routing_map, {"X-Control-Plane-Only": "true", "X-Simulated": "true"}

    def enqueue(self, body: dict, headers) -> tuple[int, dict, dict]:
        meta, err = self._validate_metadata(body, headers)
        if err:
            return err[0], err[1], {}
        with self.lock:
            self.pending_queue.append(meta)
            q_len = len(self.pending_queue)
        print(f"[QUEUED Q] {meta['workload_id']} | {meta['org']} | {meta['tier']}/{meta['data_class']}/{meta['task']} (queue={q_len})")
        return 202, {
            "status": "queued",
            "workload_id": meta["workload_id"],
            "tier": meta["tier"],
            "data_class": meta["data_class"],
            "task": meta["task"],
            "queue_size": q_len,
        }, {}

    def flush_queue(self) -> dict:
        with self.lock:
            if not self.pending_queue:
                return {"cycle": self.cycle_num, "processed": 0, "routing_map": []}
            jobs = list(self.pending_queue)
            self.pending_queue.clear()
            self.cycle_num += 1
            cycle = self.cycle_num

        routing_map = self._build_routing_map(jobs, [], source=f"cycle-{cycle}")
        routing_map["cycle"] = cycle
        routing_map["processed"] = len(jobs)
        return routing_map

    # ------------------------------------------------------------------
    # 5. Settlement Receipt from Origin IG (Federation or External)
    # ------------------------------------------------------------------
    def record_settlement(self, body: dict) -> tuple[int, dict, dict]:
        if "messages" in body or "prompt" in body:
            return 400, _err("Settlement receipts must not contain prompts or messages."), {}
        required = ("workload_id", "origin_org", "target_org", "target_site", "model", "tokens", "charge_eur")
        missing = [k for k in required if k not in body]
        if missing:
            return 400, _err(f"Missing settlement fields: {', '.join(missing)}"), {}

        origin = body["origin_org"]
        target_org = body["target_org"]
        target_site = body["target_site"]
        tokens = int(body["tokens"])
        eur = float(body["charge_eur"])
        is_outside = target_site in self.broker2.sites or body.get("zone") == "outside"
        via_b2 = bool(body.get("via_broker2", is_outside))

        with self.lock:
            if is_outside:
                self.external_budget[origin] = round(max(0.0, self.external_budget.get(origin, 0.0) - eur), 6)
            route_key = f"{origin} -> {target_site}" if is_outside else f"{origin} -> {target_org} ({target_site})"
            self.ledger[route_key]["jobs"] += 1
            self.ledger[route_key]["tokens"] += tokens
            self.ledger[route_key]["eur"] = round(self.ledger[route_key]["eur"] + eur, 6)
            self.ledger[route_key]["zone"] = "outside" if is_outside else "federation"
            self.decisions.append({
                "mode": "p2p_outside" if is_outside else "p2p_federation",
                "allocation": {
                    "workload_id": body["workload_id"],
                    "org": origin,
                    "tier": body.get("tier", "interactief"),
                    "data_class": body.get("data_class", "vertrouwelijk"),
                    "task": body.get("task", "chat"),
                    "backup_sites": body.get("backup_sites", []),
                    "via_broker2": via_b2,
                    "zone": "outside" if is_outside else "federation",
                },
                "dispatch": {
                    "dispatch_status": "DISPATCHED_EXTERNAL" if is_outside else "DISPATCHED_P2P",
                    "site": target_site,
                    "owner_org": target_org,
                    "model": body["model"],
                    "score": body.get("score"),
                    "score_breakdown": body.get("score_breakdown", {}),
                    "estimated_charge_eur": eur,
                    "tokens": tokens,
                    "via_broker2": via_b2,
                    "receiver_external_load_after_s": body.get("receiver_external_load_after_s"),
                },
            })

        tag_label = "SETTLED EXTERNAL (via B2)" if is_outside else "SETTLED P2P"
        print(f"[{tag_label}] {body['workload_id']} | {origin} -> {target_site} | {tokens} tok | EUR {eur:.4f}")
        return 200, {"status": "settled", "route": route_key, "total_eur": round(sum(v["eur"] for v in self.ledger.values()), 6)}, {}

    # ------------------------------------------------------------------
    # 6. Admin Controls (Load Sliders, Day/Night Clock), State & Reset
    # ------------------------------------------------------------------
    def set_gateway_load(self, body: dict) -> tuple[int, dict, dict]:
        org = body.get("org")
        site_id = body.get("site_id")
        try:
            util = max(0.0, min(1.5, float(body.get("utilisation", 0.0))))
        except (TypeError, ValueError):
            return 400, _err("'utilisation' must be a number."), {}

        if site_id in self.broker2.sites:
            return 200, self.broker2.set_load(site_id, util, self.hour), {}

        if org not in self.world.network.organisations or not site_id:
            return 400, _err("Valid 'org' and 'site_id' are required."), {}
        port = self.world.network.organisations[org].gateway_port
        try:
            code, resp, _ = request_json(
                f"http://{self.gateway_host}:{port}/admin/load",
                payload={site_id: util},
                timeout=2.0,
            )
            return code, resp, {}
        except OSError as exc:
            return 503, _err(f"Gateway '{org}' unreachable: {exc}", "api_error"), {}

    def set_hour(self, body: dict) -> tuple[int, dict, dict]:
        try:
            hour = float(body.get("hour", 10.0)) % 24.0
        except (TypeError, ValueError):
            return 400, _err("'hour' must be a number (0-23)."), {}
        with self.lock:
            self.hour = hour
        print(f"[CLOCK] Simulated hour set to {int(hour):02d}:00")
        return 200, {"hour": self.hour, "external_sites": self.broker2.external_status(self.hour)}, {}

    def state(self) -> dict:
        org_view, _ = self.poll_federation()
        ext_sites = self.broker2.external_status(self.hour)
        with self.lock:
            return {
                "simulated": True,
                "control_plane_only": True,
                "hour": self.hour,
                "cycle_num": self.cycle_num,
                "gateways": org_view,
                "ig_db_counts": get_ig_store().counts(),
                "external_sites": ext_sites,
                "external_budget_eur": dict(self.external_budget),
                "broker2_commands": list(self.broker2.command_log[-15:]),
                "pending_queue": [
                    {k: j[k] for k in ("workload_id", "org", "tier", "data_class", "task")}
                    for j in self.pending_queue
                ],
                "ledger": dict(self.ledger),
                "total_eur": round(sum(v["eur"] for v in self.ledger.values()), 6),
                "blocked_at_intake_count": len(self.blocked_at_intake),
                "blocked_at_intake": self.blocked_at_intake[-20:],
                "recent_decisions": self.decisions[-20:],
                "recent_plans": self.plans[-5:],
            }

    def reset(self) -> dict:
        self.broker2.reset()
        get_ig_store().clear_all()
        with self.lock:
            self.hour = 10.0
            self.pending_queue.clear()
            self.plans.clear()
            self.decisions.clear()
            self.blocked_at_intake.clear()
            self.ledger.clear()
            self.external_budget = {org: DEFAULT_EXTERNAL_BUDGET_EUR for org in self.world.network.organisations}
            self.cycle_num = 0
        print("[RESET] Broker 1, Broker 2, external providers, queue, and ledger cleared.")
        return {"status": "reset"}


def make_server(service: Broker1Service, host: str = "127.0.0.1", port: int = 8300) -> ThreadingHTTPServer:
    broker_url = f"http://{host}:{port}"

    class Handler(JSONHandler):
        def send_json(self, status, payload, headers=None):
            merged = {"Access-Control-Allow-Origin": "*", "Access-Control-Allow-Headers": "*"}
            if headers:
                merged.update(headers)
            super().send_json(status, payload, merged)

        def do_OPTIONS(self):  # noqa: N802
            self.send_response(204)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "*")
            self.end_headers()

        def do_GET(self):  # noqa: N802
            if self.path in ("/", "/dashboard", "/index.html") and DASHBOARD_FILE.exists():
                html = DASHBOARD_FILE.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(html)))
                self.end_headers()
                self.wfile.write(html)
                return
            super().do_GET()

        def route(self, method, path, query, body, headers):
            if method == "GET" and path == "/health":
                return 200, {"status": "ok", "service": "broker1+broker2-control-plane", "simulated": True}, {}
            if method == "GET" and path == "/broker/state":
                return 200, service.state(), {}
            if method == "POST" and path == "/broker/plan":
                return service.handle_plan(body, headers)
            if method == "POST" and path == "/broker/queue":
                return service.enqueue(body, headers)
            if method == "POST" and path == "/broker/flush":
                return 200, service.flush_queue(), {}
            if method == "POST" and path == "/broker/settle":
                return service.record_settlement(body)
            if method == "POST" and path == "/broker/reset":
                return 200, service.reset(), {}
            if method == "POST" and path == "/broker/admin/load":
                return service.set_gateway_load(body)
            if method == "POST" and path == "/broker/admin/hour":
                return service.set_hour(body)
            if method == "POST" and path == "/broker2/command":
                org = body.get("org", "gemeenten")
                budget = service.external_budget.get(org, DEFAULT_EXTERNAL_BUDGET_EUR)
                ab = service.broker2.handle_command(body, hour=service.hour, budget_eur=budget)
                code = 403 if ab["status"] == "CONTRACT_BREACH" else 200
                return code, ab, {"X-Control-Plane-Only": "true", "X-Simulated": "true"}
            if method == "GET" and path == "/external/v1/status":
                return 200, {"simulated": True, "sites": service.broker2.external_status(service.hour)}, {}
            if method == "POST" and path == "/external/v1/chat/completions":
                return service.broker2.handle_external_completion(body, headers, hour=service.hour)
            if method == "POST" and path == "/broker/explain":
             target = body.get("decision") if isinstance(body, dict) else None
             if not target:
                 if service.decisions:
                     target = service.decisions[-1]
                 elif service.blocked_at_intake:
                     target = service.blocked_at_intake[-1]
                 else:
                     return 400, _err("Run any scenario first so there is a decision to explain."), {}
             code, resp = explain_decision(target)
             return code, resp, {}
            if method == "GET" and path.startswith("/ig/db/"):
             org = path.split("/ig/db/", 1)[1].strip("/")
             return 200, {"org": org, "records": get_ig_store().get_records(org)}, {}
            if method == "POST" and path == "/ig/execute":
                from ig_executor import execute_jobs_as_origin_ig

                raw_jobs = body.get("jobs") if isinstance(body.get("jobs"), list) else [body]
                result = execute_jobs_as_origin_ig(raw_jobs, broker_url=broker_url, hour=service.hour)
                return result["http_status"], result, {"X-Simulated": "true"}
            if method == "POST" and path == "/ig/execute_map":
                from ig_executor import execute_routing_map

                result = execute_routing_map(
                    body.get("plan") or {}, body.get("local_payloads") or {}, broker_url=broker_url, hour=service.hour
                )
                return 200, result, {"X-Simulated": "true"}
            return 404, _err(f"No route for {method} {path}", "not_found_error"), {}

    return ThreadingHTTPServer((host, port), Handler)


def main() -> int:
    ap = argparse.ArgumentParser(description="Run Live Broker 1 + Broker 2 Control-Plane Service.")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8300)
    ap.add_argument("--hour", type=float, default=10.0)
    args = ap.parse_args()

    service = Broker1Service(load_world(), gateway_host=args.host, port=args.port, hour=args.hour)
    server = make_server(service, args.host, args.port)

    print(f"Broker 1 + Broker 2 (Pure Control Plane) listening on http://{args.host}:{args.port}")
    print("  Broker 1 Plan A(i) : POST /broker/plan   (escalates C -> Broker 2 -> A(b) when fed is full)")
    print("  Broker 2 Direct C  : POST /broker2/command")
    print("  External Compute   : POST /external/v1/chat/completions (eu-cloud & onderzoek-ai)")
    print("  Dashboard UI       : http://127.0.0.1:8300/")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nBroker 1 + Broker 2 stopped.")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())