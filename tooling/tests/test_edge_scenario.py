"""Edge-case stress test: all federation peers near capacity (60%) + 5 heavy multi-model overflow tasks."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from inferentienet.cost_tool import allocate_batch
from inferentienet.httpjson import request_json
from inferentienet.model import load_world
from inferentienet.routing import SLOT_S, load_rules

# Intentionally unsorted arrival order to verify priority sorting (kritiek -> interactief -> batch)
EDGE_TASKS = [
    {"workload_id": "E-1", "org": "uitvoering", "data_class": "openbaar",      "tier": "batch",       "task": "zoeken",        "ref_gpu_sec": 200.0},
    {"workload_id": "E-2", "org": "uitvoering", "data_class": "vertrouwelijk", "tier": "interactief", "task": "vertalen",      "ref_gpu_sec": 480.0},
    {"workload_id": "E-3", "org": "uitvoering", "data_class": "intern",        "tier": "interactief", "task": "classificeren", "ref_gpu_sec": 200.0},
    {"workload_id": "E-4", "org": "uitvoering", "data_class": "vertrouwelijk", "tier": "kritiek",     "task": "chat",          "ref_gpu_sec": 480.0, "use_case": "handhaving-chat"},
    {"workload_id": "E-5", "org": "uitvoering", "data_class": "vertrouwelijk", "tier": "interactief", "task": "analyse",       "ref_gpu_sec": 400.0},
]

TARGET_LOADS = {
    "ministerie": {"min-rc1": 0.60},
    "uitvoering": {"uvo-rc1": 0.95},
    "provincie":  {"prov-dc1": 0.60},
    "gemeenten":  {"gem-shared": 0.60},
}


def setup_loads(world) -> tuple[dict, bool]:
    """Push target loads onto live gateways if running; otherwise use local simulated loads."""
    site_loads = {}
    live = True
    for org_id, org in world.network.organisations.items():
        url = f"http://127.0.0.1:{org.gateway_port}"
        try:
            request_json(f"{url}/admin/load", payload=TARGET_LOADS[org_id], timeout=1.5)
            code, body, _ = request_json(f"{url}/federation/v1/status", timeout=1.5)
            if code == 200:
                for sid, st in body["sites"].items():
                    site_loads[sid] = {
                        "utilisation": float(st["utilisation"]),
                        "external_load_s": float(st["external_load_s"]),
                        "accepting": True,
                    }
                continue
        except OSError:
            live = False
            break

    if not live:
        site_loads = {
            sid: {"utilisation": util, "external_load_s": 0.0, "accepting": True}
            for per_org in TARGET_LOADS.values()
            for sid, util in per_org.items()
        }
    return site_loads, live


if __name__ == "__main__":
    world = load_world()
    rules = load_rules()
    loads, is_live = setup_loads(world)

    print(f"=== Edge Stress Test ({'LIVE gateways' if is_live else 'OFFLINE fallback'}) ===")
    print(f"Rules: partner_limit={rules['partner_limit']:.0%}, soft_limit={rules['soft_limit']:.0%}, safety_factor={rules['safety_factor']}x\n")
    print("Initial site capacities & constraints (from network.yaml):")
    for sid, st in loads.items():
        s = world.network.sites[sid]
        cap = s.rate(10.0) * SLOT_S
        classes = sorted({world.network.models[m].model_class for m in s.models})
        print(f"  {sid:11} | start={st['utilisation']:.0%} | cap={cap:6.0f}s | max_ext={s.max_external_share:.0%} | models={classes}")

    plan = allocate_batch(EDGE_TASKS, loads, hour=10.0, world=world, rules=rules)

    print(f"\nPriority execution order: {plan['processing_order']}\n")
    for d in plan["allocations"]:
        print(f"  [{d['workload_id']}] tier={d['tier']:11} | task={d['task']:13} -> model={str(d['model_class']):9} | work={d['work_ref_gpu_s']}s")
        print(f"        -> {d['status']} | winner={d['best_site']} | backups={d['backup_sites']}")
        for c in d["ranked_candidates"]:
            b = c["score_breakdown"]
            print(
                f"           * {c['site_id']:10} score={c['total_score']} "
                f"[time={b['time']}, load={b['load']}, money={b['money']}, sov={b['sovereignty']}] "
                f"util: {c['current_util']:.0%} -> {c['util_after']:.0%} | EUR {c['estimated_charge_eur']:.4f}"
            )
        if not d["ranked_candidates"]:
            print(f"           * reason: {d['reason']}")

    print("\nProjected loads AFTER all 5 tasks allocated (zero double-booking):")
    for sid, st in plan["projected_loads_after"].items():
        print(f"  {sid:11} | util={st['utilisation']:.1%} | external_load_s={st['external_load_s']:.1f}s")