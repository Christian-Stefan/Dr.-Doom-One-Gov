"""Stateless agent tool wrapping routing.py for Broker 1 (intra-federation) cost scoring.

Input:  one task dict + current site loads (from live gateways or simulation).
Output: pure JSON-ready dict with ranked federation candidates, score breakdown, and EUR charge.
No state is mutated between calls.
"""

from __future__ import annotations

from .model import World, load_world
from .routing import Round, SiteState, candidates, charge, load_rules, own_site
import copy
from .routing import SLOT_S, spare

_DEFAULT_WORLD: World | None = None
_DEFAULT_RULES: dict | None = None


def _get_defaults(world: World | None, rules: dict | None) -> tuple[World, dict]:
    global _DEFAULT_WORLD, _DEFAULT_RULES
    if world is None:
        if _DEFAULT_WORLD is None:
            _DEFAULT_WORLD = load_world()
        world = _DEFAULT_WORLD
    if rules is None:
        if _DEFAULT_RULES is None:
            _DEFAULT_RULES = load_rules()
        rules = _DEFAULT_RULES
    return world, rules


def _resolve_model_class(world: World, task: str, tokens_in: int | None = None) -> str | None:
    for rule in world.policy.task_models:
        if rule.task != task:
            continue
        if rule.max_tokens_in_per_request is not None and tokens_in is not None:
            if tokens_in > rule.max_tokens_in_per_request:
                continue
        return rule.model_class
    return None


def evaluate_task_costs(
    task: dict,
    site_loads: dict[str, dict],
    hour: float = 10.0,
    world: World | None = None,
    rules: dict | None = None,
) -> dict:
    """Evaluate intra-federation routing score and EUR settlement cost for a single task.

    task keys:
        workload_id, org, data_class, tier, task, ref_gpu_sec (or tokens_in/max_tokens),
        optional: use_case
    site_loads keys:
        {site_id: {"utilisation": 0.0-1.0, "external_load_s": float, "accepting": bool}}
    """
    world, rules = _get_defaults(world, rules)
    now = float(hour) * 3600.0

    wid = task.get("workload_id", "unknown")
    org = task["org"]
    dc_id = task.get("data_class")
    task_name = task["task"]
    use_case = task.get("use_case")

    # Resolve tier (mirrors routing.py R1.2: kritiek allowed via critical_use_cases or explicit tier)
    if use_case and use_case in rules.get("critical_use_cases", []):
        tier_id = "kritiek"
    else:
        asked = task.get("tier")
        tier_id = asked if asked in world.policy.tiers else "interactief"

    base = {
        "workload_id": wid,
        "org": org,
        "data_class": dc_id,
        "tier": tier_id,
        "task": task_name,
    }

    # Fail closed on missing/unknown data_class
    if dc_id not in world.policy.data_classes:
        return base | {
            "status": "BLOCKED_TO_COLUMN",
            "model_class": None,
            "work_ref_gpu_s": float(task.get("ref_gpu_sec", 0.0)),
            "best_site": None,
            "backup_sites": [],
            "ranked_candidates": [],
            "reason": f"Fail-closed: unknown data_class {dc_id!r} must stay in own Column.",
        }

    dc = world.policy.data_classes[dc_id]
    model_class = _resolve_model_class(world, task_name, task.get("tokens_in"))

    # Hard legal boundary: data that cannot enter federation
    if "federatie" not in dc.allowed_relations:
        return base | {
            "status": "BLOCKED_TO_COLUMN",
            "model_class": model_class,
            "work_ref_gpu_s": float(task.get("ref_gpu_sec", 0.0)),
            "best_site": None,
            "backup_sites": [],
            "ranked_candidates": [],
            "reason": f"Legal block: data_class '{dc_id}' may never leave own Column.",
        }

    if model_class is None:
        return base | {
            "status": "NO_ELIGIBLE_FEDERATION_PEER",
            "model_class": None,
            "work_ref_gpu_s": float(task.get("ref_gpu_sec", 0.0)),
            "best_site": None,
            "backup_sites": [],
            "ranked_candidates": [],
            "reason": f"No model_class mapping found for task '{task_name}'.",
        }

    # Work size in reference GPU-seconds (guard > 0 so routing.py never divides by zero)
    if "ref_gpu_sec" in task and task["ref_gpu_sec"] is not None:
        work_s = max(float(task["ref_gpu_sec"]), 1e-6)
    else:
        tokens_in = int(task.get("tokens_in", 1000))
        std_out = rules["standard_tokens_out"].get(task_name, 0)
        tokens_out = min(int(task.get("max_tokens") or std_out), std_out)
        work_s = max(world.network.default_model(model_class).ref_gpu_seconds(tokens_in, tokens_out), 1e-6)

    # Build a fresh, stateless Round directly from live site loads (preserves guest_s & accepting)
    site_states = {}
    for sid in world.network.sites:
        s = site_loads.get(sid)
        if s is None:
            site_states[sid] = SiteState(utilisation=0.0, accepting=False, reported_at=now)
        else:
            # --- 1. Inside evaluate_task_costs(), update the SiteState(...) block to include critical_lane_s ---
            site_states[sid] = SiteState(
                utilisation=float(s.get("utilisation", 0.0)),
                accepting=bool(s.get("accepting", True)),
                reported_at=now,
                guest_s=float(s.get("external_load_s", 0.0)),
                critical_lane_s=float(s.get("critical_lane_s", 0.0)),
                wait_s=dict(s.get("wait_s", {})),
            )

    # Empty budget keeps Broker 1 strictly intra-federation (no Broker 2 spill)
    rnd = Round(world=world, rules=rules, now=now, sites=site_states, budget={}, queue={})
    c = {
        "id": wid,
        "org": org,
        "data_class": dc_id,
        "task": task_name,
        "tier": tier_id,
        "group": "gov_only",
        "model_class": model_class,
        "work": work_s,
        "deadline_at": now + world.policy.tiers[tier_id].max_delay_s,
    }

    # Delegate filtering + deterministic scoring directly to routing.py
    scored = candidates(rnd, c, outside=False)
    if not scored:
        return base | {
            "status": "NO_ELIGIBLE_FEDERATION_PEER",
            "model_class": model_class,
            "work_ref_gpu_s": round(work_s, 3),
            "best_site": None,
            "backup_sites": [],
            "ranked_candidates": [],
            "reason": f"No online federation peer hosts '{model_class}' within receiving protection ({rules['partner_limit']:.0%}).",
        }

    own_util = rnd.sites[own_site(rnd, org).id].utilisation
    cheapest = min(o["price"] for o in scored)
    weights = rules["weights"][tier_id]

    ranked = []
    for o in scored:
        site = o["site"]
        model = world.network.model_for(site, model_class)
        eur = charge(world, rules, site, tier_id, work_s, rnd.hour, own_util)
        money_term = round(o["price"] / cheapest, 4) if cheapest > 0 else 1.0
        ranked.append({
            "site_id": site.id,
            "owner_org": site.owner,
            "model": model.id if model else model_class,
            "total_score": o["score"],
            "score_breakdown": {
                "time": round(o["t"], 4),
                "load": round(o["load"], 4),
                "money": money_term,
                "sovereignty": rules["sovereignty"][o["rel"]],
            },
            "weights_used": weights,
            "current_util": round(rnd.sites[site.id].utilisation, 4),
            "util_after": round(o["u_after"], 4),
            "estimated_charge_eur": round(eur, 6),
            "used_critical_reserve": bool(o["in_lane"]),
        })

    winner = ranked[0]
    return base | {
        "status": "RANKED",
        "model_class": model_class,
        "work_ref_gpu_s": round(work_s, 3),
        "best_site": winner["site_id"],
        "backup_sites": [r["site_id"] for r in ranked[1:]],
        "ranked_candidates": ranked,
        "reason": (
            f"Lowest deterministic cost score: {winner['site_id']} "
            f"(score={winner['total_score']}, est. charge=EUR {winner['estimated_charge_eur']:.4f})."
        ),
    }


def evaluate_batch(
    tasks: list[dict],
    site_loads: dict[str, dict],
    hour: float = 10.0,
) -> list[dict]:
    """Convenience entrypoint for agents submitting multiple tasks at once."""
    world, rules = _get_defaults(None, None)
    return [evaluate_task_costs(t, site_loads, hour=hour, world=world, rules=rules) for t in tasks]

# --- 2. Add at the bottom of tooling/inferentienet/cost_tool.py ---
def allocate_batch(
    tasks: list[dict],
    site_loads: dict[str, dict],
    hour: float = 10.0,
    world: World | None = None,
    rules: dict | None = None,
) -> dict:
    """Stateless multi-task allocator: sorts by priority and updates a temporary load copy after each placement."""
    world, rules = _get_defaults(world, rules)
    working = copy.deepcopy(site_loads)

    def _prio(item: tuple[int, dict]) -> tuple[int, int]:
        idx, t = item
        use_case = t.get("use_case")
        tier = "kritiek" if use_case in rules.get("critical_use_cases", []) else (t.get("tier") or "interactief")
        rank = world.policy.tiers[tier].priority if tier in world.policy.tiers else 2
        return (rank, idx)

    ordered = [t for _, t in sorted(enumerate(tasks), key=_prio)]
    allocations = []

    for task in ordered:
        res = evaluate_task_costs(task, working, hour=hour, world=world, rules=rules)
        allocations.append(res)

        if res["status"] == "RANKED":
            winner = res["ranked_candidates"][0]
            sid = winner["site_id"]
            site = world.network.sites[sid]
            cap = site.rate(hour) * SLOT_S
            need = res["work_ref_gpu_s"] * rules["safety_factor"]

            st = working.setdefault(sid, {"utilisation": 0.0, "external_load_s": 0.0, "accepting": True})
            st.setdefault("critical_lane_s", 0.0)
            # Mirror routing.py place(): spill kritiek into solidarity lane if regular spare is exhausted
            spare_s = max(
                0.0,
                min(
                    (rules["partner_limit"] - st["utilisation"]) * cap,
                    site.max_external_share * cap - st.get("external_load_s", 0.0),
                ),
            )
            if winner["used_critical_reserve"] and need > spare_s:
                st["critical_lane_s"] += need
            else:
                st["utilisation"] = round(st["utilisation"] + need / cap, 4)
                st["external_load_s"] = round(st.get("external_load_s", 0.0) + need, 3)

    return {
        "processing_order": [t["workload_id"] for t in ordered],
        "allocations": allocations,
        "projected_loads_after": working,
    }

# Calculation of outside costs
def evaluate_outside_costs(
    task: dict,
    site_loads: dict[str, dict],
    hour: float = 10.0,
    budget_eur: float = 50.0,
    world: World | None = None,
    rules: dict | None = None,
) -> dict:
    """Stateless Broker 2 tool: checks contract rules and scores outside sites (eu-cloud, onderzoek-ai)."""
    world, rules = _get_defaults(world, rules)
    now = float(hour) * 3600.0

    wid = task.get("workload_id", "unknown")
    org = task["org"]
    dc_id = task.get("data_class")
    task_name = task["task"]
    use_case = task.get("use_case")

    if use_case and use_case in rules.get("critical_use_cases", []):
        tier_id = "kritiek"
    else:
        asked = task.get("tier")
        tier_id = asked if asked in world.policy.tiers else "interactief"

    base = {
        "workload_id": wid,
        "org": org,
        "data_class": dc_id,
        "tier": tier_id,
        "task": task_name,
    }

    if dc_id not in world.policy.data_classes:
        return base | {
            "status": "CONTRACT_BREACH",
            "model_class": None,
            "work_ref_gpu_s": float(task.get("ref_gpu_sec", 0.0)),
            "best_site": None,
            "backup_sites": [],
            "ranked_candidates": [],
            "reason": f"Broker 2 contract block: unknown data_class {dc_id!r} cannot leave the federation.",
        }

    dc = world.policy.data_classes[dc_id]
    model_class = _resolve_model_class(world, task_name, task.get("tokens_in"))

    if not (set(dc.allowed_relations) & {"onderzoek", "commercieel"}):
        return base | {
            "status": "CONTRACT_BREACH",
            "model_class": model_class,
            "work_ref_gpu_s": float(task.get("ref_gpu_sec", 0.0)),
            "best_site": None,
            "backup_sites": [],
            "ranked_candidates": [],
            "reason": f"Broker 2 contract block: '{dc_id}' may NEVER leave the government federation.",
        }

    if budget_eur <= 0:
        return base | {
            "status": "BUDGET_EXHAUSTED",
            "model_class": model_class,
            "work_ref_gpu_s": float(task.get("ref_gpu_sec", 0.0)),
            "best_site": None,
            "backup_sites": [],
            "ranked_candidates": [],
            "reason": f"Broker 2 block: external compute budget exhausted for '{org}'.",
        }

    if model_class is None:
        return base | {
            "status": "NO_OUTSIDE_PROVIDER_AVAILABLE",
            "model_class": None,
            "work_ref_gpu_s": float(task.get("ref_gpu_sec", 0.0)),
            "best_site": None,
            "backup_sites": [],
            "ranked_candidates": [],
            "reason": f"No model_class mapping found for task '{task_name}'.",
        }

    if "ref_gpu_sec" in task and task["ref_gpu_sec"] is not None:
        work_s = max(float(task["ref_gpu_sec"]), 1e-6)
    else:
        tokens_in = int(task.get("tokens_in", 500))
        std_out = rules["standard_tokens_out"].get(task_name, 0)
        tokens_out = min(int(task.get("max_tokens") or std_out), std_out)
        work_s = max(world.network.default_model(model_class).ref_gpu_seconds(tokens_in, tokens_out), 1e-6)

    site_states = {}
    for sid in world.network.sites:
        s = site_loads.get(sid)
        if s is None:
            site_states[sid] = SiteState(utilisation=0.0, accepting=False, reported_at=now)
        else:
            site_states[sid] = SiteState(
                utilisation=float(s.get("utilisation", 0.0)),
                accepting=bool(s.get("accepting", True)),
                reported_at=now,
                guest_s=float(s.get("external_load_s", 0.0)),
                wait_s=dict(s.get("wait_s", {})),
            )

    rnd = Round(world=world, rules=rules, now=now, sites=site_states, budget={org: budget_eur}, queue={})
    c = {
        "id": wid,
        "org": org,
        "data_class": dc_id,
        "task": task_name,
        "tier": tier_id,
        "group": "outside_ok",
        "model_class": model_class,
        "work": work_s,
        "deadline_at": now + world.policy.tiers[tier_id].max_delay_s,
    }

    scored = candidates(rnd, c, outside=True)
    if not scored:
        return base | {
            "status": "NO_OUTSIDE_PROVIDER_AVAILABLE",
            "model_class": model_class,
            "work_ref_gpu_s": round(work_s, 3),
            "best_site": None,
            "backup_sites": [],
            "ranked_candidates": [],
            "reason": f"No outside provider available at {int(hour):02d}:00 for '{tier_id}/{dc_id}/{model_class}'.",
        }

    own_util = rnd.sites[own_site(rnd, org).id].utilisation
    cheapest = min(o["price"] for o in scored)
    weights = rules["weights"][tier_id]

    ranked = []
    for o in scored:
        site = o["site"]
        model = world.network.model_for(site, model_class)
        eur = charge(world, rules, site, tier_id, work_s, rnd.hour, own_util)
        money_term = round(o["price"] / cheapest, 4) if cheapest > 0 else 1.0
        ranked.append({
            "site_id": site.id,
            "owner_org": site.id,  # Outside sites have no government owner; use site_id
            "zone": "outside",
            "provider_kind": site.kind,
            "model": model.id if model else model_class,
            "total_score": o["score"],
            "score_breakdown": {
                "time": round(o["t"], 4),
                "load": round(o["load"], 4),
                "money": money_term,
                "sovereignty": rules["sovereignty"][o["rel"]],
            },
            "weights_used": weights,
            "current_util": round(rnd.sites[site.id].utilisation, 4),
            "util_after": round(o["u_after"], 4),
            "estimated_charge_eur": round(eur, 6),
            "used_critical_reserve": False,
        })

    winner = ranked[0]
    return base | {
        "status": "RANKED",
        "model_class": model_class,
        "work_ref_gpu_s": round(work_s, 3),
        "best_site": winner["site_id"],
        "backup_sites": [r["site_id"] for r in ranked[1:]],
        "ranked_candidates": ranked,
        "reason": (
            f"Broker 2 selected {winner['site_id']} ({winner['provider_kind']}) "
            f"(score={winner['total_score']}, est. charge=EUR {winner['estimated_charge_eur']:.4f})."
        ),
    }