"""Broker 2 (External Compute Control Plane) + Simulated Commercial & Research Compute Providers.

Matches the team architecture:
  - Broker 2 receives Command (C) from Broker 1 (metadata only — never prompts).
  - Broker 2 independently verifies contract boundaries (never allows vertrouwelijk/bijzonder outside,
    verifies EU/ZDR/no_training compliance and external budget).
  - Broker 2 reads live capacity/availability (I) from Commercial Compute (eu-cloud) and
    Research Compute (onderzoek-ai) and returns Answer A(b) to Broker 1.
  - Origin IG then sends prompts directly P2P to /external/v1/chat/completions (simulated).
"""

from __future__ import annotations

import itertools
import sys
import threading
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "tooling"))

from inferentienet.cost_tool import evaluate_outside_costs
from inferentienet.model import Site, World

SLOT_S = 900.0


class ExternalProviderState:
    """In-memory simulated load for one external site (eu-cloud or onderzoek-ai)."""

    def __init__(self, site: Site):
        self.site = site
        self.utilisation = 0.0
        self.external_load_s = 0.0
        self.accepting = True

    def status(self, hour: float) -> dict:
        share, window_reason = self.site.share_at(hour)
        cap = self.site.rate(hour) * SLOT_S
        available_now = self.accepting and cap > 0
        return {
            "site_id": self.site.id,
            "name": self.site.name,
            "kind": self.site.kind,
            "online": self.accepting,
            "available_now": available_now,
            "window_share": share,
            "window_reason": window_reason or ("available" if available_now else "outside availability window"),
            "capacity_s": round(cap, 3),
            "load_s": round(self.utilisation * cap, 3),
            "external_load_s": round(self.external_load_s, 3),
            "utilisation": round(self.utilisation, 4),
            "accepts_tiers": list(self.site.accepts_tiers),
            "accepts_data_classes": list(self.site.accepts_data_classes),
            "properties": sorted(self.site.properties),
            "tariff_eur_per_gpu_hour": self.site.tariff_eur_per_gpu_hour,
            "models": list(self.site.models),
        }

    def set_utilisation(self, util: float) -> None:
        self.utilisation = max(0.0, min(1.5, float(util)))

    def add_work(self, work_s: float, hour: float) -> None:
        cap = self.site.rate(hour) * SLOT_S
        self.external_load_s += work_s
        if cap > 0:
            self.utilisation = min(1.5, self.utilisation + work_s / cap)


class Broker2Service:
    def __init__(self, world: World, base_url: str = "http://127.0.0.1:8300"):
        self.world = world
        self.base_url = base_url
        self.lock = threading.Lock()
        self.cmd_counter = itertools.count(1)
        self.sites: dict[str, ExternalProviderState] = {
            s.id: ExternalProviderState(s)
            for s in world.network.sites.values()
            if s.kind != "overheid"
        }
        self.command_log: list[dict] = []

    def external_status(self, hour: float) -> dict[str, dict]:
        with self.lock:
            return {sid: st.status(hour) for sid, st in self.sites.items()}

    def set_load(self, site_id: str, util: float, hour: float) -> dict:
        with self.lock:
            if site_id not in self.sites:
                raise KeyError(f"Unknown external site {site_id!r}")
            self.sites[site_id].set_utilisation(util)
            return self.sites[site_id].status(hour)

    def reset(self) -> None:
        with self.lock:
            for st in self.sites.values():
                st.utilisation = 0.0
                st.external_load_s = 0.0
                st.accepting = True
            self.command_log.clear()

    # ------------------------------------------------------------------
    # Command (C) from Broker 1 -> Contract Check + Scoring -> Answer A(b)
    # ------------------------------------------------------------------
    def handle_command(self, meta: dict, hour: float, budget_eur: float) -> dict:
        cmd_id = f"C-{next(self.cmd_counter)}"

        if "messages" in meta or "prompt" in meta:
            return {
                "command_id": cmd_id,
                "status": "CONTRACT_BREACH",
                "reason": "Broker 2 control-plane violation: Command C must carry metadata only, never prompts.",
                "ranked_candidates": [],
                "best_site": None,
                "backup_sites": [],
            }

        with self.lock:
            ext_loads = {
                sid: {
                    "utilisation": st.utilisation,
                    "external_load_s": st.external_load_s,
                    "accepting": st.accepting,
                }
                for sid, st in self.sites.items()
            }

        ab = evaluate_outside_costs(
            meta, ext_loads, hour=hour, budget_eur=budget_eur, world=self.world
        )
        ab["command_id"] = cmd_id
        ab["via_broker2"] = True

        for cand in ab.get("ranked_candidates", []):
            cand["federation_endpoint"] = f"{self.base_url}/external/v1/chat/completions"
            cand["status_endpoint"] = f"{self.base_url}/external/v1/status"

        with self.lock:
            self.command_log.append({
                "command_id": cmd_id,
                "workload_id": meta.get("workload_id"),
                "org": meta.get("org"),
                "data_class": meta.get("data_class"),
                "tier": meta.get("tier"),
                "task": meta.get("task"),
                "hour": hour,
                "status": ab["status"],
                "best_site": ab["best_site"],
                "reason": ab["reason"],
            })
            self.command_log = self.command_log[-25:]

        print(
            f"  [BROKER 2 {cmd_id}] C({meta.get('workload_id')}: {meta.get('org')} "
            f"{meta.get('tier')}/{meta.get('data_class')}/{meta.get('task')}) "
            f"-> A(b): {ab['status']} | target={ab['best_site']} | {ab['reason']}"
        )
        return ab

    # ------------------------------------------------------------------
    # Direct P2P External Execution Endpoint (Origin IG -> eu-cloud / onderzoek-ai)
    # ------------------------------------------------------------------
    def handle_external_completion(self, body: dict, headers, hour: float) -> tuple[int, dict, dict]:
        origin = headers.get("X-Origin-Org")
        target = headers.get("X-Target-Site")
        dc_id = headers.get("X-Data-Class")
        tier_id = headers.get("X-Tier") or "interactief"
        decision_id = headers.get("X-Decision-Id") or "ext"

        if target not in self.sites:
            return 404, {"error": {"message": f"Unknown external site {target!r}"}}, {}
        if dc_id not in self.world.policy.data_classes:
            return 403, {"error": {"message": f"Unknown data_class {dc_id!r} refused by external provider."}}, {}

        site = self.sites[target].site
        dc = self.world.policy.data_classes[dc_id]

        # Independent provider-edge contract check
        if site.kind not in dc.allowed_relations or dc_id not in site.accepts_data_classes:
            return 403, {"error": {"message": f"Contract breach: {target} cannot accept '{dc_id}' data."}}, {}
        if tier_id not in site.accepts_tiers:
            return 403, {"error": {"message": f"{target} does not accept tier '{tier_id}'."}}, {}
        if site.kind == "commercieel" and not set(dc.commercial_requires) <= set(site.properties):
            return 403, {"error": {"message": f"{target} lacks required commercial compliance properties."}}, {}

        messages = body.get("messages") or []
        text = "".join(str(m.get("content", "")) for m in messages if isinstance(m, dict))
        tokens_in = max(1, len(text) // 4)
        tokens_out = int(body.get("max_tokens") or 400)
        model_id = body.get("model") or site.models[0]
        model = self.world.network.models.get(model_id)
        if model is None or model.id not in site.models:
            return 400, {"error": {"message": f"{target} does not host model {model_id!r}."}}, {}

        with self.lock:
            st = self.sites[target]
            cap = site.rate(hour) * SLOT_S
            if not st.accepting or cap <= 0:
                return 429, {"error": {"message": f"{target} is unavailable at {int(hour):02d}:00."}}, {}
            if st.utilisation >= self.world.policy.coordination.max_utilisation:
                return 429, {"error": {"message": f"{target} is at capacity ({st.utilisation:.0%})."}}, {}
            work_s = model.ref_gpu_seconds(tokens_in, tokens_out)
            st.add_work(work_s, hour)

        resp = {
            "id": f"chatcmpl-ext-sim-{decision_id}",
            "object": "chat.completion",
            "created": int(time.time()),
            "model": model.id,
            "choices": [
                {
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": (
                            f"[gesimuleerd - EXTERN] Antwoord van {site.name} ({site.id}, {model.id}) "
                            f"voor {origin}. Buiten de overheidsfederatie via Broker 2."
                        ),
                    },
                    "finish_reason": "stop",
                }
            ],
            "usage": {
                "prompt_tokens": tokens_in,
                "completion_tokens": tokens_out,
                "total_tokens": tokens_in + tokens_out,
            },
            "simulated": True,
            "zone": "outside",
        }
        return 200, resp, {"X-Simulated": "true", "X-Route-Zone": "outside"}