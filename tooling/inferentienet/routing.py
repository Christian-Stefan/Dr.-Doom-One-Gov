"""Routing algorithm for the government inference network: one 15-minute round.

Same rules as broker.py (rule codes in the comments), without the broker machinery:
no Broker class, no Broker 2 signing/checking, no logging, no CLI or example input.
"""

from __future__ import annotations

import copy
from dataclasses import asdict, dataclass, field
from pathlib import Path

import yaml

from . import catalog
from .model import Site, World, load_world

SLOT_S = 900.0
RULES_PATH = catalog.DATA_DIR / "team_rules.yaml"
OUTSIDE = ("onderzoek", "commercieel")
GROUP = {"must_stay": "must_stay", "gov_only": "movable", "outside_ok": "movable"}
LOCAL_PRIORITY = {
    ("must_stay", "kritiek"): 1,
    ("must_stay", "interactief"): 2,
    ("movable", "kritiek"): 3,
    ("movable", "interactief"): 4,
    ("must_stay", "batch"): 5,
    ("movable", "batch"): 6,
}
NETWORK_PRIORITY = {
    ("gov_only", "kritiek"): 1,
    ("gov_only", "interactief"): 2,
    ("outside_ok", "kritiek"): 3,
    ("outside_ok", "interactief"): 4,
    ("gov_only", "batch"): 5,
    ("outside_ok", "batch"): 6,
}


def load_rules(path: Path | None = None) -> dict:
    return yaml.safe_load(Path(path or RULES_PATH).read_text(encoding="utf-8"))


# ------------------------------------------------------------------------------------------ inputs
@dataclass
class Request:
    id: str
    org: str
    data_class: str
    task: str
    tokens_in: int
    max_tokens: int | None = None
    tier: str | None = None  # interactief or batch; critical only through use_case
    use_case: str | None = None
    deadline_s: float | None = None  # seconds after arrival; default the tier's limit
    arrival_time: float | None = None  # keep the ORIGINAL arrival when a request is carried over
    session_id: str | None = None  # R1.5


@dataclass
class SiteState:
    utilisation: float = 0.0
    accepting: bool = True  # A4 kill switch
    reported_at: float | None = None  # F4 stale after status_stale_s
    capacity_share: float = 1.0  # below 1 = outage
    wait_s: dict = field(default_factory=dict)  # S1 published wait per tier
    guest_s: float = 0.0
    guest_by_org: dict = field(default_factory=dict)  # F8
    critical_lane_s: float = 0.0


@dataclass
class Round:
    """Everything the algorithm knows and changes during one round."""

    world: World
    rules: dict
    now: float
    sites: dict[str, SiteState]
    budget: dict[str, float]
    queue: dict[str, dict]  # own queue per org: {priority: work s}
    network_up: bool = True  # G2: False = local only
    emergency: dict = field(default_factory=dict)  # E1
    history: dict = field(default_factory=dict)  # P3 gov-only overflow, last slots
    sessions: dict = field(default_factory=dict)  # R1.5 session -> site
    competing_orgs: set = field(default_factory=set)  # F8
    reports: list = field(default_factory=list)

    def __post_init__(self):
        self.hour = (self.now % 86400) / 3600
        self.sites = {sid: self.sites.get(sid, SiteState()) for sid in self.world.network.sites}
        self.queue = {org: {float(k): v for k, v in q.items()} for org, q in self.queue.items()}
        self.gov_used = {t: 0.0 for t in ("kritiek", "interactief", "batch")}
        self.gov_overflow = {t: 0.0 for t in ("kritiek", "interactief", "batch")}


# ----------------------------------------------------------------------------------------- helpers
def capacity(r: Round, site: Site) -> float:
    return site.rate(r.hour) * SLOT_S * r.sites[site.id].capacity_share


def own_site(r: Round, org: str) -> Site:
    return next(s for s in r.world.network.sites.values() if s.owner == org)


def work(r: Round, tokens_in: int, tokens_out: int, model_class: str) -> float:
    return r.world.network.default_model(model_class).ref_gpu_seconds(tokens_in, tokens_out)


def in_outage(r: Round, org: str) -> bool:  # C1
    return r.sites[own_site(r, org).id].capacity_share < r.rules["continuity_below"]


def budget_ok(r: Round, org: str) -> bool:  # B5, lifted by C1
    return r.budget.get(org, 0) > 0 or in_outage(r, org)


def emergency_on(r: Round) -> bool:  # E1
    e = r.emergency
    return bool(e.get("active")) and r.now - e.get("since", r.now) <= r.rules["emergency"]["max_hours"] * 3600


def limit_for(r: Round, tier: str) -> float:  # F6 / E1
    if tier == "kritiek" and emergency_on(r):
        return r.rules["emergency"]["partner_limit"]
    return r.rules["partner_limit"]


def spare(r: Round, site: Site, tier: str = "interactief") -> float:
    st, cap = r.sites[site.id], capacity(r, site)
    return max(0.0, min((limit_for(r, tier) - st.utilisation) * cap, site.max_external_share * cap - st.guest_s))


def slack(r: Round, c: dict) -> float:
    return c["deadline_at"] - r.now - c["work"]


def protected(r: Round, site: Site, c: dict) -> float:
    """P3: spare capacity held back for government-only tiers that rank above this request."""
    p_rank, prot = network_priority(r, c), r.rules["protection"]
    held = 0.0
    for tier, rank in (("kritiek", 1), ("interactief", 2), ("batch", 5)):
        if rank >= p_rank:
            continue
        last = list(r.history.get(tier, []))[-prot["slots"] :]
        held += max(0.0, prot["factor"] * sum(last) / prot["slots"] - r.gov_used[tier])
    if held <= 0:
        return 0.0
    gov = [s for s in r.world.network.sites.values() if s.kind == "overheid"]
    total = sum(spare(r, s) for s in gov)
    return held * spare(r, site) / total if total else 0.0


def outside_open(r: Round, c: dict) -> bool:
    """P1: outside-capable only while it really has somewhere outside to go."""
    return (
        r.network_up
        and c["group"] == "outside_ok"
        and budget_ok(r, c["org"])
        and bool(candidates(r, c, outside=True))
    )


def network_priority(r: Round, c: dict) -> int:  # P2, P5
    g = "outside_ok" if outside_open(r, c) else "gov_only"
    if c["tier"] == "batch" and slack(r, c) < SLOT_S:
        return 2 if g == "gov_only" else 4
    return NETWORK_PRIORITY[(g, c["tier"])]


# ------------------------------------------------------------------------------- step 1: classify
def classify(r: Round, req: Request) -> dict:
    pol = r.world.policy
    dc = req.data_class if req.data_class in pol.data_classes else "bijzonder"  # R1.1
    if req.use_case in r.rules["critical_use_cases"]:  # R1.2
        tier = "kritiek"
    else:
        tier = req.tier if req.tier in ("interactief", "batch") else "interactief"
    allowed = set(pol.data_classes[dc].allowed_relations)
    if allowed == {"eigen"}:  # R1.3
        group = "must_stay"
    elif not allowed & set(OUTSIDE):
        group = "gov_only"
    else:
        group = "outside_ok"
    model_class = next(  # R1.4
        t.model_class
        for t in pol.task_models
        if t.task == req.task
        and (t.max_tokens_in_per_request is None or req.tokens_in <= t.max_tokens_in_per_request)
    )
    std = r.rules["standard_tokens_out"].get(req.task, 0)  # R1.6
    tokens_out = min(req.max_tokens or std, std)
    arrival = req.arrival_time if req.arrival_time is not None else r.now
    delay = req.deadline_s if req.deadline_s is not None else pol.tiers[tier].max_delay_s
    return {
        "id": req.id,
        "org": req.org,
        "data_class": dc,
        "task": req.task,
        "tier": tier,
        "group": group,
        "model_class": model_class,
        "tokens_in": req.tokens_in,
        "tokens_out": tokens_out,
        "work": work(r, req.tokens_in, tokens_out, model_class),
        "arrival": arrival,
        "deadline_at": arrival + delay,
        "smaller": False,
        "session": req.session_id,
    }


def downsize(r: Round, c: dict, smaller: str) -> None:
    c["model_class"], c["smaller"] = smaller, True
    c["work"] = work(r, c["tokens_in"], c["tokens_out"], smaller)


# ------------------------------------------------------------------------------- step 3: own site
def try_own_site(r: Round, c: dict) -> str:
    """Returns 'local', 'wait', 'refused' or 'network'."""
    site = own_site(r, c["org"])
    if r.world.network.model_for(site, c["model_class"]) is None:
        if c["group"] == "must_stay":  # R2.6
            smaller = r.rules["smaller_model"].get(c["model_class"])
            if smaller and r.world.network.model_for(site, smaller):
                downsize(r, c, smaller)
                return try_own_site(r, c)
            return "refused"
        return "network"  # R2.2
    prio = LOCAL_PRIORITY[(GROUP[c["group"]], c["tier"])]
    if c["tier"] == "batch" and slack(r, c) < SLOT_S:
        prio = 2 if c["group"] == "must_stay" else 4  # R2.4
    if c["group"] == "outside_ok" and budget_ok(r, c["org"]):
        prio += 0.25  # R2.1b
    queue = r.queue.get(c["org"], {})
    cap = capacity(r, site)
    if not queue and r.sites[site.id].utilisation >= 1.0:
        queue = {1.0: cap}
    ahead = sum(v for p, v in queue.items() if p <= prio)
    delay = (ahead + c["work"]) / (cap / SLOT_S) if cap else float("inf")
    if delay <= r.world.policy.tiers[c["tier"]].max_delay_s:  # R2.3
        r.queue.setdefault(c["org"], {})[prio] = queue.get(prio, 0.0) + c["work"]
        c["site"] = site.id
        return "local"
    if c["group"] == "must_stay":  # R2.5
        if c["tier"] == "interactief":
            return "wait"
        c["site"] = site.id
        return "local"
    return "network"


# ------------------------------------------------------------------- step 4/6: filter and score
def candidates(r: Round, c: dict, outside: bool) -> list[dict]:
    """Sites that pass the filters, best score first. outside=False: government; True: research/commercial."""
    net, pol, tier = r.world.network, r.world.policy, c["tier"]
    need = c["work"] * r.rules["safety_factor"]
    dc = pol.data_classes[c["data_class"]]
    out = []
    for site in net.sites.values():
        rel = net.relation(c["org"], site)
        if rel == "eigen" or outside != (rel in OUTSIDE):
            continue
        st, cap = r.sites[site.id], capacity(r, site)
        stale = st.reported_at is not None and r.now - st.reported_at > r.rules["status_stale_s"]
        if (
            rel not in dc.allowed_relations  # F1
            or c["data_class"] not in site.accepts_data_classes  # F2
            or tier not in site.accepts_tiers  # F2
            or net.model_for(site, c["model_class"]) is None  # F3
            or not st.accepting  # F4
            or stale  # F4
            or cap <= 0  # F5
            or (rel == "commercieel" and not set(dc.commercial_requires) <= set(site.properties))  # B2
        ):
            continue
        in_lane = (
            tier == "kritiek"
            and need <= pol.tiers["kritiek"].receiving_reserve_share * cap - st.critical_lane_s
        )
        if need > spare(r, site, tier) and not in_lane:  # F6
            continue
        if (  # F8 fair share per consumer
            not outside
            and len(r.competing_orgs | {c["org"]}) > 1
            and not in_outage(r, c["org"])
            and st.guest_by_org.get(c["org"], 0.0) + need
            > r.rules["per_guest_cap"] * site.max_external_share * cap
        ):
            continue
        if (  # F9 protected part for government-only work
            not outside
            and not in_lane
            and outside_open(r, c)
            and need > spare(r, site, tier) - protected(r, site, c)
        ):
            continue
        runtime = c["work"] / site.speed_factor
        # S1 time
        t = (st.wait_s.get(tier, 0.0) + runtime + r.rules["switching_toll_s"] + 0.1 * runtime) / pol.tiers[
            tier
        ].max_delay_s
        t += r.rules["late_penalty"] * max(0.0, t - 1)
        # S2 load above the soft limit, scaled so the partner limit = 1
        u_after = st.utilisation + need / cap
        load = max(0.0, u_after - r.rules["soft_limit"]) / (r.rules["partner_limit"] - r.rules["soft_limit"])
        # S3 money
        price = site.gpu_hours(c["work"]) * site.tariff_eur_per_gpu_hour * pol.tiers[tier].price_multiplier
        out.append(
            {"site": site, "rel": rel, "in_lane": in_lane, "t": t, "load": load, "price": price, "u_after": u_after}
        )
    if out:
        w = r.rules["weights"][tier]  # S6 weights per tier
        cheapest = min(o["price"] for o in out)
        for o in out:
            o["score"] = round(
                w["time"] * o["t"]
                + w["load"] * o["load"]
                + w["money"] * o["price"] / cheapest
                + w["sovereignty"] * r.rules["sovereignty"][o["rel"]],  # S4
                3,
            )
        out.sort(key=lambda o: (o["score"], o["u_after"], o["site"].id))  # S5 ties
    return out


def place(r: Round, c: dict, o: dict) -> None:
    st, need = r.sites[o["site"].id], c["work"] * r.rules["safety_factor"]
    if o["in_lane"] and need > spare(r, o["site"], c["tier"]):
        st.critical_lane_s += need
    else:
        st.guest_s += need
        st.utilisation += need / capacity(r, o["site"])
    st.guest_by_org[c["org"]] = st.guest_by_org.get(c["org"], 0.0) + need
    if c["session"]:
        r.sessions[c["session"]] = o["site"].id


# ------------------------------------------------------------------------------------------- cost
def charge(world: World, rules: dict, site: Site, tier: str, work_s: float, hour: float, own_util: float) -> float:
    """$2: W / (v x 3600) x tariff x tier factor x time of day x k, +25% ($3) when the consumer's own
    site is at least 85% busy. Outside government: the contract price."""
    cost = site.gpu_hours(work_s) * site.tariff_eur_per_gpu_hour
    if site.kind != "overheid":
        return round(cost, 8)
    tou = rules["time_of_use"]
    cost *= world.policy.tiers[tier].price_multiplier * rules["calibration_k"]
    cost *= tou["peak"] if tou["peak_from"] <= hour < tou["peak_to"] else tou["off_peak"]
    if own_util >= rules["peak_surcharge"]["at_or_above"]:
        cost *= 1 + rules["peak_surcharge"]["rate"]
    return round(cost, 8)


def cost(r: Round, c: dict, site: Site) -> float:
    own_util = r.sites[own_site(r, c["org"]).id].utilisation
    return charge(r.world, r.rules, site, c["tier"], c["work"], r.hour, own_util)


# ----------------------------------------------------------------------- one request, start to end
def decision(r: Round, c: dict, outcome: str, site_id: str | None, price=None, backups=()) -> dict:
    model = None
    if site_id:
        m = r.world.network.model_for(r.world.network.sites[site_id], c["model_class"])
        model = m.id if m else None
    return {
        "id": c["id"],
        "org": c["org"],
        "data_class": c["data_class"],
        "task": c["task"],
        "tier": c["tier"],
        "outcome": outcome,  # local | government | outside | wait | moved_to_batch | alert | refused
        "site": site_id,
        "model": model,
        "model_class": c["model_class"],
        "smaller_model": c["smaller"],
        "work_s": round(c["work"], 4),
        "cost_eur": price,
        "arrival_time": c["arrival"],
        "slack_s": round(slack(r, c), 1) if c["tier"] == "batch" else None,
        "backup_sites": list(backups),  # G1
    }


def session_site(r: Round, c: dict) -> dict | None:
    """R1.5: a conversation stays where it started, if that site still passes the filters."""
    sid = r.sessions.get(c["session"]) if c["session"] else None
    if not sid or not r.network_up or sid == own_site(r, c["org"]).id:
        return None
    site = r.world.network.sites[sid]
    outside = site.kind in OUTSIDE
    if outside and not budget_ok(r, c["org"]):  # B5
        return None
    o = next((o for o in candidates(r, c, outside) if o["site"].id == sid), None)
    if o is None:
        return None
    place(r, c, o)
    return decision(r, c, "outside" if outside else "government", sid, cost(r, c, site))


def route(r: Round, req: Request) -> dict:
    c = classify(r, req)  # step 1
    sticky = session_site(r, c)  # step 2
    if sticky:
        return sticky
    while True:
        own = try_own_site(r, c)  # step 3
        if own != "network":
            if own == "local" and c["session"]:
                r.sessions[c["session"]] = c["site"]
            return decision(r, c, own, c.get("site"))
        if r.network_up:
            gov_only = not outside_open(r, c)
            if gov_only and not c.get("counted"):
                r.gov_overflow[c["tier"]] += c["work"]  # P3 history
                c["counted"] = True
            gov = candidates(r, c, outside=False)  # step 4
            if gov:
                o = gov[0]
                place(r, c, o)
                if gov_only:
                    r.gov_used[c["tier"]] += c["work"]
                if c["tier"] == "kritiek" and emergency_on(r):
                    r.reports.append(f"{c['id']}: placed under emergency mode (E1) at {o['site'].id}")
                backups = [x["site"].id for x in gov[1:3]]
                return decision(r, c, "government", o["site"].id, cost(r, c, o["site"]), backups)
            if c["tier"] == "batch" and slack(r, c) > r.rules["batch_margin_s"]:  # step 5
                return decision(r, c, "wait", None)
            if outside_open(r, c):  # step 6
                outs = candidates(r, c, outside=True)
                o = outs[0]
                place(r, c, o)
                price = cost(r, c, o["site"])
                r.budget[c["org"]] = r.budget.get(c["org"], 0) - price
                if r.budget[c["org"]] < 0:
                    r.reports.append(f"{c['id']}: C1 {c['org']} is over its external budget during an outage")
                backups = [x["site"].id for x in outs[1:3]]
                return decision(r, c, "outside", o["site"].id, price, backups)
        # step 7: scarcity ladder
        if c["tier"] == "kritiek":  # L5/Q4
            r.reports.append(f"{c['id']}: critical work could not be placed (chair may declare E1)")
            return decision(r, c, "alert", None)
        smaller = r.rules["smaller_model"].get(c["model_class"])
        if smaller and c["task"] in r.rules["downsize_tasks"] and not c["smaller"]:  # L2
            downsize(r, c, smaller)
            continue
        if c["tier"] == "interactief" and c["task"] in r.rules["defer_tasks"]:  # L3/Q3
            c["tier"], c["deadline_at"] = "batch", r.now + r.rules["defer_deadline_s"]
            return decision(r, c, "moved_to_batch", None)
        return decision(r, c, "wait", None)  # L4/Q1/Q2


# ------------------------------------------------------------------------------------ one round
def run_round(inp: dict, world: World | None = None, rules: dict | None = None) -> dict:
    world, rules = world or load_world(), rules or load_rules()
    keys = ("utilisation", "accepting", "capacity_share", "wait_s", "guest_by_org")
    now = float(inp["now"])
    r = Round(
        world,
        rules,
        now,
        {sid: SiteState(**{k: v for k, v in s.items() if k in keys}) for sid, s in inp["sites"].items()},
        dict(inp.get("budget_left_eur", {})),
        inp.get("own_queue_s") or {},
        network_up=inp.get("network_up", inp.get("broker1_up", True)),
        emergency=inp.get("emergency_mode") or {},
        history=inp.get("gov_only_history_s") or {},
        sessions=dict(inp.get("sessions") or {}),
    )
    reqs = [Request(**{k: v for k, v in q.items() if not k.startswith("_")}) for q in inp["requests"]]
    for q in reqs:
        if q.arrival_time is None:
            q.arrival_time = now
    # step 0: priority class first, then the oldest arrival
    ranked = [(network_priority(r, classify(r, q)), q.arrival_time, n, q) for n, q in enumerate(reqs)]
    order = [q for *_, q in sorted(ranked, key=lambda x: x[:3])]
    # F8: which consumers have work for the network this round (dry run of step 3 on a copy)
    dry = copy.deepcopy(r)
    for q in order:
        c = classify(dry, q)
        if not session_site(dry, c) and try_own_site(dry, c) == "network":
            r.competing_orgs.add(q.org)
    decisions = {q.id: route(r, q) for q in order}
    carry_over = []
    for q in reqs:
        d = decisions[q.id]
        if d["outcome"] in ("wait", "moved_to_batch"):
            nxt = {k: v for k, v in asdict(q).items() if v is not None}
            if d["outcome"] == "moved_to_batch":
                nxt["tier"], nxt["deadline_s"] = "batch", now + rules["defer_deadline_s"] - q.arrival_time
            carry_over.append(nxt)
    history = {
        t: (list((inp.get("gov_only_history_s") or {}).get(t, [])) + [round(v, 3)])[-rules["protection"]["slots"] :]
        for t, v in r.gov_overflow.items()
    }
    return {
        "processing_order": [q.id for q in order],
        "decisions": [decisions[q.id] for q in reqs],
        "carry_over": carry_over,
        "sessions": r.sessions,
        "gov_only_history_s": history,
        "reports": r.reports,
        "sites_after": {sid: asdict(st) for sid, st in r.sites.items()},
        "budget_left_eur": r.budget,
    }
