"""Origin Institution Gateway (IG) Client — Local-First Gate + Direct P2P Execution + Origin-Only DB."""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "tooling"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from ig_datastore import get_ig_store
from inferentienet.httpjson import request_json
from inferentienet.model import World, load_world

_WORLD: World | None = None


def _get_world() -> World:
    global _WORLD
    if _WORLD is None:
        _WORLD = load_world()
    return _WORLD


def _resolve_model_class(world: World, task: str, tokens_in: int) -> str | None:
    for rule in world.policy.task_models:
        if rule.task != task:
            continue
        if rule.max_tokens_in_per_request is not None and tokens_in > rule.max_tokens_in_per_request:
            continue
        return rule.model_class
    return None


def _extract_metadata(job: dict, idx: int) -> tuple[dict, list[dict]]:
    """Separate sensitive prompt messages (kept inside Origin Column) from metadata Q (sent to Broker 1)."""
    messages = job.get("messages")
    if not messages:
        messages = [{"role": "user", "content": job.get("prompt", "Gesimuleerde taak.")}]
    text = "".join(str(m.get("content", "")) for m in messages if isinstance(m, dict))
    tokens_in = int(job.get("tokens_in") or max(1, len(text) // 4))

    meta = {
        "workload_id": job.get("workload_id") or f"IG-{idx + 1}",
        "org": job["org"],
        "data_class": job.get("data_class"),
        "tier": job.get("tier") or "interactief",
        "task": job.get("task") or "chat",
        "tokens_in": tokens_in,
        "max_tokens": int(job.get("max_tokens") or 400),
    }
    if job.get("use_case"):
        meta["use_case"] = job["use_case"]
    if job.get("ref_gpu_sec") is not None:
        meta["ref_gpu_sec"] = float(job["ref_gpu_sec"])
    return meta, messages


def _try_execute_local(
    meta: dict,
    messages: list[dict],
    hour: float = 10.0,
    gateway_host: str = "127.0.0.1",
    timeout: float = 3.0,
) -> dict | None:
    """Run locally on Origin IG if own site is online, hosts the required model, and stays < 85% load."""
    world = _get_world()
    org_id = meta.get("org")
    dc_id = meta.get("data_class")
    task = meta.get("task")
    tier = meta.get("tier")

    if (
        org_id not in world.network.organisations
        or dc_id not in world.policy.data_classes
        or task not in world.policy.tasks
        or tier not in world.policy.tiers
    ):
        return None

    model_class = _resolve_model_class(world, task, meta["tokens_in"])
    own_site = next((s for s in world.network.sites.values() if s.owner == org_id), None)
    if not model_class or own_site is None:
        return None

    local_model = world.network.model_for(own_site, model_class)
    if local_model is None:
        return None

    port = world.network.organisations[org_id].gateway_port
    own_url = f"http://{gateway_host}:{port}"
    threshold = world.policy.coordination.max_utilisation

    try:
        st_code, st_body, _ = request_json(f"{own_url}/federation/v1/status", timeout=1.5)
    except OSError:
        return None

    if st_code != 200 or not isinstance(st_body, dict):
        return None

    site_st = st_body.get("sites", {}).get(own_site.id)
    if not site_st:
        return None

    cap = float(site_st.get("capacity_s") or 0.0)
    load_s = float(site_st.get("load_s") or 0.0)
    util = float(site_st.get("utilisation") or 0.0)
    work_s = float(meta.get("ref_gpu_sec") or local_model.ref_gpu_seconds(meta["tokens_in"], meta["max_tokens"]))
    util_after = (load_s + work_s) / cap if cap > 0 else 1.0

    if util >= threshold or util_after >= threshold:
        return None

    headers = {"X-Data-Class": dc_id, "X-Tier": tier, "X-Task": task}
    payload = {"model": local_model.id, "messages": messages, "max_tokens": meta["max_tokens"]}

    t0 = time.perf_counter()
    try:
        code, body, resp_headers = request_json(
            f"{own_url}/v1/chat/completions", payload=payload, headers=headers, timeout=timeout
        )
    except OSError:
        return None
    wall_s = time.perf_counter() - t0

    if code != 200 or not isinstance(body, dict) or resp_headers.get("X-Route-Outcome") != "lokaal":
        return None

    _, post_st, _ = request_json(f"{own_url}/federation/v1/status", timeout=1.5)
    site_after = (post_st or {}).get("sites", {}).get(own_site.id, {})
    duration_s = round(max(wall_s, work_s), 3)
    reason = f"Stayed local at {own_site.id} (load {util:.0%} < {threshold:.0%}). Broker 1 idle."

    # Record strictly in Origin IG's own local DB
    get_ig_store().record_origin_event(
        request_id=meta["workload_id"],
        origin_org=org_id,
        priority=tier,
        job_type=task,
        data_class=dc_id,
        outcome="LOCAL",
        executed_at=own_site.id,
        duration_s=duration_s,
        gpu_s=work_s,
        cost_eur=0.0,
        rule_applied=reason,
        sim_hour=hour,
    )

    print(f"[LOCAL ONLY] {meta['workload_id']} | {org_id} ({own_site.id}) | {tier}/{dc_id}/{task} | Broker 1 NOT called")
    return {
        "workload_id": meta["workload_id"],
        "origin_org": org_id,
        "target_org": org_id,
        "target_site": own_site.id,
        "tier": tier,
        "data_class": dc_id,
        "task": task,
        "model_class": model_class,
        "status": "EXECUTED_LOCAL",
        "broker1_contacted": False,
        "model": body.get("model", local_model.id),
        "own_util_before": round(util, 4),
        "own_util_after": site_after.get("utilisation"),
        "charge_eur": 0.0,
        "tokens": int(body.get("usage", {}).get("total_tokens", 0)),
        "reply": body["choices"][0]["message"]["content"],
        "reason": reason,
    }


def execute_routing_map(
    plan: dict,
    local_payloads: dict[str, dict],
    broker_url: str = "http://127.0.0.1:8300",
    hour: float = 10.0,
    timeout: float = 3.0,
) -> dict:
    """Execute Broker 1/2 Routing Map A(i) direct P2P and log actuals ONLY in Origin IG's DB."""
    store = get_ig_store()
    plan_hour = float(plan.get("hour", hour))
    executions = []

    # Record any batch-blocked jobs in their originating IG's DB
    for blk in plan.get("blocked", []):
        store.record_origin_event(
            request_id=blk.get("workload_id", "BLOCKED"),
            origin_org=blk.get("org", ""),
            priority=blk.get("tier", "interactief"),
            job_type=blk.get("task", "chat"),
            data_class=blk.get("data_class"),
            outcome="BLOCKED_TO_COLUMN",
            executed_at="NONE",
            duration_s=0.0,
            gpu_s=0.0,
            cost_eur=0.0,
            rule_applied=blk.get("reason", "Legal boundary refusal"),
            sim_hour=plan_hour,
        )

    for alloc in plan.get("routing_map", []):
        wid = alloc["workload_id"]
        local_data = local_payloads.get(wid) or {
            "messages": [{"role": "user", "content": "Gesimuleerde taak."}],
            "max_tokens": 400,
        }

        if alloc["status"] != "RANKED":
            store.record_origin_event(
                request_id=wid,
                origin_org=alloc["org"],
                priority=alloc.get("tier", "interactief"),
                job_type=alloc.get("task", "chat"),
                data_class=alloc.get("data_class"),
                outcome=alloc["status"],
                executed_at="NONE",
                duration_s=0.0,
                gpu_s=0.0,
                cost_eur=0.0,
                rule_applied=alloc.get("reason", "No eligible provider"),
                sim_hour=plan_hour,
            )
            executions.append({
                "workload_id": wid,
                "origin_org": alloc["org"],
                "status": alloc["status"],
                "reason": alloc["reason"],
            })
            continue

        attempts = []
        executed = None

        for rank, cand in enumerate(alloc["ranked_candidates"], start=1):
            headers = {
                "X-Origin-Org": alloc["org"],
                "X-Target-Site": cand["site_id"],
                "X-Data-Class": alloc["data_class"],
                "X-Tier": alloc["tier"],
                "X-Task": alloc["task"],
                "X-Decision-Id": wid,
            }
            payload = {
                "model": cand["model"],
                "messages": local_data["messages"],
                "max_tokens": int(local_data.get("max_tokens", 400)),
            }

            t0 = time.perf_counter()
            try:
                p_status, p_body, _ = request_json(
                    cand["federation_endpoint"], payload=payload, headers=headers, timeout=timeout
                )
            except OSError as exc:
                attempts.append({"rank": rank, "site_id": cand["site_id"], "http_status": 503, "error": str(exc)})
                continue
            wall_s = time.perf_counter() - t0

            if p_status == 200 and isinstance(p_body, dict):
                _, st_body, _ = request_json(cand["status_endpoint"], timeout=timeout)
                site_after = (st_body or {}).get("sites", {}).get(cand["site_id"], {})
                tokens = int(p_body.get("usage", {}).get("total_tokens", 0))
                zone = cand.get("zone", "federation")
                via_b2 = bool(alloc.get("via_broker2", zone == "outside"))
                gpu_s = float(alloc.get("work_ref_gpu_s") or 0.0)
                duration_s = round(max(wall_s, gpu_s), 3)

                # Record actuals STRICTLY in Origin IG's DB (processor retains nothing)
                store.record_origin_event(
                    request_id=wid,
                    origin_org=alloc["org"],
                    priority=alloc["tier"],
                    job_type=alloc["task"],
                    data_class=alloc["data_class"],
                    outcome="REROUTED_EXTERNAL" if zone == "outside" else "REROUTED_FEDERATION",
                    executed_at=cand["site_id"],
                    duration_s=duration_s,
                    gpu_s=gpu_s,
                    cost_eur=cand["estimated_charge_eur"],
                    rule_applied=alloc.get("reason", ""),
                    sim_hour=plan_hour,
                )

                receipt = {
                    "workload_id": wid,
                    "origin_org": alloc["org"],
                    "target_org": cand["owner_org"],
                    "target_site": cand["site_id"],
                    "tier": alloc["tier"],
                    "data_class": alloc["data_class"],
                    "task": alloc["task"],
                    "model": p_body.get("model"),
                    "tokens": tokens,
                    "charge_eur": cand["estimated_charge_eur"],
                    "score": cand["total_score"],
                    "score_breakdown": cand["score_breakdown"],
                    "backup_sites": alloc.get("backup_sites", []),
                    "zone": zone,
                    "via_broker2": via_b2,
                    "receiver_external_load_after_s": site_after.get("external_load_s"),
                }
                request_json(f"{broker_url}/broker/settle", payload=receipt, timeout=timeout)

                executed = {
                    "workload_id": wid,
                    "origin_org": alloc["org"],
                    "target_org": cand["owner_org"],
                    "target_site": cand["site_id"],
                    "zone": zone,
                    "via_broker2": via_b2,
                    "command_id": alloc.get("command_id"),
                    "direct_endpoint": cand["federation_endpoint"],
                    "status": "EXECUTED_EXTERNAL" if zone == "outside" else "EXECUTED_P2P",
                    "broker1_contacted": True,
                    "model": p_body.get("model"),
                    "score": cand["total_score"],
                    "score_breakdown": cand["score_breakdown"],
                    "charge_eur": cand["estimated_charge_eur"],
                    "tokens": tokens,
                    "reply": p_body["choices"][0]["message"]["content"],
                    "attempts": attempts + [{"rank": rank, "site_id": cand["site_id"], "http_status": 200}],
                }
                break

            err_msg = (p_body or {}).get("error", {}).get("message", f"HTTP {p_status}")
            attempts.append({"rank": rank, "site_id": cand["site_id"], "http_status": p_status, "error": err_msg})

        executions.append(
            executed or {"workload_id": wid, "origin_org": alloc["org"], "status": "ALL_PEERS_REFUSED", "attempts": attempts}
        )

    return {
        "http_status": 200,
        "broker1_contacted": True,
        "plan_id": plan.get("plan_id"),
        "processing_order": plan.get("processing_order", []),
        "blocked": plan.get("blocked", []),
        "routing_map": plan.get("routing_map", []),
        "executions": executions,
    }


def execute_jobs_as_origin_ig(
    jobs: list[dict],
    broker_url: str = "http://127.0.0.1:8300",
    hour: float = 10.0,
    timeout: float = 3.0,
) -> dict:
    """Run Local-First check first; escalate only overflow / missing-model jobs to Broker 1."""
    local_executions = []
    federation_meta = []
    local_payloads: dict[str, dict] = {}

    for idx, job in enumerate(jobs):
        meta, messages = _extract_metadata(job, idx)
        local_res = _try_execute_local(meta, messages, hour=hour, timeout=timeout)
        if local_res is not None:
            local_executions.append(local_res)
            continue
        federation_meta.append(meta)
        local_payloads[meta["workload_id"]] = {"messages": messages, "max_tokens": meta["max_tokens"]}

    if not federation_meta:
        return {
            "http_status": 200,
            "broker1_contacted": False,
            "plan_id": None,
            "processing_order": [e["workload_id"] for e in local_executions],
            "blocked": [],
            "routing_map": [],
            "executions": local_executions,
        }

    plan_payload = federation_meta[0] if len(federation_meta) == 1 else {"requests": federation_meta}
    status, plan, _ = request_json(f"{broker_url}/broker/plan", payload=plan_payload, timeout=timeout)
    if status != 200:
        err_msg = (plan or {}).get("error", {}).get("message", f"Broker 1 returned HTTP {status}")
        # Record refusal strictly in originating IG's DB (GDPR Art. 5(2) accountability)
        for m in federation_meta:
            get_ig_store().record_origin_event(
                request_id=m["workload_id"],
                origin_org=m["org"],
                priority=m["tier"],
                job_type=m["task"],
                data_class=m.get("data_class"),
                outcome="BLOCKED_TO_COLUMN",
                executed_at="NONE",
                duration_s=0.0,
                gpu_s=0.0,
                cost_eur=0.0,
                rule_applied=err_msg,
                sim_hour=hour,
            )
        return {
            "http_status": status,
            "broker1_contacted": True,
            "stage": "broker1_plan_rejected",
            "error": (plan or {}).get("error", {"message": err_msg}),
            "routing_map": None,
            "executions": local_executions,
        }

    p2p = execute_routing_map(plan, local_payloads, broker_url=broker_url, hour=hour, timeout=timeout)
    p2p["executions"] = local_executions + p2p["executions"]
    return p2p