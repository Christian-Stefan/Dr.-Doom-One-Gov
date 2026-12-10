from __future__ import annotations

import argparse
import copy
import hashlib
import hmac
import json
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path

import yaml

from . import catalog
from .model import Site, World, load_world

SLOT_S = 900.0
RULES_PATH = catalog.DATA_DIR / "team_rules.yaml"
GROUP = {"must_stay": "must_stay", "gov_only": "movable", "outside_ok": "movable"}
LOCAL_PRIORITY = {
    ("must_stay", "kritiek"): 1,
    ("must_stay", "interactief"): 2,
    ("movable", "kritiek"): 3,
    ("movable", "interactief"): 4,
    ("must_stay", "batch"): 5,
    ("movable", "batch"): 6,
}
BROKER_PRIORITY = {
    ("gov_only", "kritiek"): 1,
    ("gov_only", "interactief"): 2,
    ("outside_ok", "kritiek"): 3,
    ("outside_ok", "interactief"): 4,
    ("gov_only", "batch"): 5,
    ("outside_ok", "batch"): 6,
}


def load_rules(path: Path | None = None) -> dict:
    return yaml.safe_load(Path(path or RULES_PATH).read_text(encoding="utf-8"))


# ----------------------------------------------------------------------------------------- data shapes
@dataclass
class BrokerRequest:
    id: str
    org: str
    data_class: str
    task: str
    tokens_in: int
    max_tokens: int | None = None
    tier: str | None = None  # interactief or batch; critical only through use_case
    use_case: str | None = None
    deadline_s: float | None = None  # seconds after arrival; default the tier's limit (batch: 8 h)
    arrival_time: float | None = None  # epoch s; keep the ORIGINAL arrival when a request is carried over
    session_id: str | None = None  # R1.5 a conversation stays at the site where it started


@dataclass
class Decision:
    id: str
    org: str
    data_class: str
    task: str
    tier: str
    outcome: str  # local | government | outside | wait | moved_to_batch | alert | refused
    site: str | None
    model: str | None
    model_class: str
    smaller_model: bool
    work_s: float
    cost_eur: float | None
    arrival_time: float = 0.0
    slack_s: float | None = None  # batch: time left before the deadline, minus the run time
    backup_sites: list[str] = field(default_factory=list)  # G1: try these in order if the site refuses
    steps: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class SiteState:
    """What the broker knows about a site right now (in live use: published every 30 s)."""

    utilisation: float = 0.0  # 0-1, share of this slot's capacity already in use
    accepting: bool = True  # kill switch (A4): False = takes no guest work
    reported_at: float | None = None  # status time (epoch s); stale after 2 minutes (F4)
    capacity_share: float = 1.0  # share of its normal capacity that works now (outage: below 1)
    wait_s: dict = field(default_factory=dict)  # published waiting time for guest work, per tier (S1)
    guest_s: float = 0.0  # guest work taken this slot (reference GPU-seconds)
    guest_by_org: dict = field(default_factory=dict)  # guest work taken this slot per consumer (F8)
    critical_lane_s: float = 0.0  # critical reserve used this slot


# ------------------------------------------------------------------------------------------ the broker
class Broker:
    def __init__(
        self,
        world: World,
        rules: dict,
        now: float,
        sites: dict[str, SiteState],
        budget_left_eur: dict[str, float],
        own_queue_s: dict[str, dict] | None = None,
        secret: bytes = b"change-me",
        broker1_up: bool = True,
        emergency: dict | None = None,
        gov_only_history_s: dict[str, list] | None = None,
        sessions: dict[str, str] | None = None,
    ):
        self.w, self.r, self.now = world, rules, now
        self.hour = (now % 86400) / 3600
        self.sites = {sid: sites.get(sid, SiteState()) for sid in world.network.sites}
        self.budget = dict(budget_left_eur)
        self.queue = {org: {float(k): v for k, v in q.items()} for org, q in (own_queue_s or {}).items()}
        self.secret = secret
        self.broker1_up = broker1_up  # G2: False = Broker 1 does not answer, gateways work local-only
        self.emergency = emergency or {}  # E1: {"active": true, "since": epoch s}
        self.history = gov_only_history_s or {}  # P3: government-only overflow of the last slots, per tier
        self.sessions = dict(sessions or {})  # R1.5: session id -> site where the conversation runs
        self.gov_used = {t: 0.0 for t in ("kritiek", "interactief", "batch")}  # P3: protection used
        self.gov_overflow = {t: 0.0 for t in ("kritiek", "interactief", "batch")}  # P3: for the next slot
        self.waiting_orgs: set[str] = set()  # F8: consumers with work for Broker 1 this round
        self.b2_log: list[dict] = []  # B7
        self.reports: list[str] = []  # C1 budget overruns, E1 use: for the steering group

    # ---------------------------------------------------------------- helpers
    def capacity(self, site: Site) -> float:
        """This slot's capacity: opening hours from the network file, times the share that works now."""
        return site.rate(self.hour) * SLOT_S * self.sites[site.id].capacity_share

    def own_site(self, org: str) -> Site:
        return next(s for s in self.w.network.sites.values() if s.owner == org)

    def work(self, tokens_in: int, tokens_out: int, model_class: str) -> float:
        return self.w.network.default_model(model_class).ref_gpu_seconds(tokens_in, tokens_out)

    def in_outage(self, org: str) -> bool:
        """C1: own site below half its normal capacity (an outage, not a planned closing)."""
        return self.sites[self.own_site(org).id].capacity_share < self.r["continuity_below"]

    def budget_ok(self, org: str) -> bool:
        """B5: external budget left. C1 lifts it for a member in an outage (overrun is reported)."""
        return self.budget.get(org, 0) > 0 or self.in_outage(org)

    def emergency_on(self) -> bool:
        """E1: declared by the steering-group chair, for at most 4 hours."""
        e = self.emergency
        return (
            bool(e.get("active"))
            and self.now - e.get("since", self.now) <= self.r["emergency"]["max_hours"] * 3600
        )

    def limit_for(self, tier: str) -> float:
        """F6 partner limit: 85%; in emergency mode 95% for critical work (E1)."""
        if tier == "kritiek" and self.emergency_on():
            return self.r["emergency"]["partner_limit"]
        return self.r["partner_limit"]

    def spare(self, site: Site, tier: str = "interactief") -> float:
        """Guest work a site can still take: under the partner limit and inside its guest allowance."""
        st, cap = self.sites[site.id], self.capacity(site)
        return max(
            0.0,
            min((self.limit_for(tier) - st.utilisation) * cap, site.max_external_share * cap - st.guest_s),
        )

    def protected(self, site: Site, c: dict) -> float:
        """P3: the part of this site's spare capacity held back for government-only work (filter F9).

        P per tier = 1.2 x the average government-only overflow of the last 4 slots, minus what
        government-only work already used this slot. An outside-capable request only has to leave room for
        government-only tiers that rank above it (P2), and P is shared over the government sites in
        proportion to their spare capacity.
        """
        p_rank = self.broker_priority(c)
        held = 0.0
        for tier, rank in (("kritiek", 1), ("interactief", 2), ("batch", 5)):
            if rank >= p_rank:
                continue
            last = list(self.history.get(tier, []))[-self.r["protection"]["slots"] :]
            p = self.r["protection"]["factor"] * (sum(last) / self.r["protection"]["slots"])
            held += max(0.0, p - self.gov_used[tier])
        if held <= 0:
            return 0.0
        gov = [s for s in self.w.network.sites.values() if s.kind == "overheid"]
        total = sum(self.spare(s) for s in gov)
        return held * self.spare(site) / total if total else 0.0

    # ---------------------------------------------------------------- layer 1
    def classify(self, req: BrokerRequest) -> dict:
        pol, steps = self.w.policy, []
        dc = req.data_class
        if dc not in pol.data_classes:
            dc = "bijzonder"
            steps.append("R1.1 missing or unknown data class: treated as bijzonder (stays home)")
        if req.use_case in self.r["critical_use_cases"]:
            tier = "kritiek"
            steps.append(f"R1.2 use case '{req.use_case}' is registered as critical")
        else:
            tier = req.tier if req.tier in ("interactief", "batch") else "interactief"
            if req.tier == "kritiek":
                steps.append("R1.2 critical only through a registered use case: set to interactief")
        allowed = set(pol.data_classes[dc].allowed_relations)
        group = (  # R1.3 must-stay / government-only / outside-capable
            "must_stay"
            if allowed == {"eigen"}
            else "gov_only"
            if not allowed & {"onderzoek", "commercieel"}
            else "outside_ok"
        )
        model_class = next(  # R1.4 the task decides the model class
            t.model_class
            for t in pol.task_models
            if t.task == req.task
            and (t.max_tokens_in_per_request is None or req.tokens_in <= t.max_tokens_in_per_request)
        )
        std = self.r["standard_tokens_out"].get(req.task, 0)  # R1.6 size estimate
        tokens_out = min(req.max_tokens or std, std)
        arrival = req.arrival_time if req.arrival_time is not None else self.now
        if req.session_id:
            steps.append(f"R1.5 part of session {req.session_id}")
        deadline_at = arrival + (
            req.deadline_s if req.deadline_s is not None else pol.tiers[tier].max_delay_s
        )
        steps.append(
            f"R1 {dc} / {tier} / {req.task}: model class {model_class}, about {tokens_out} output tokens"
        )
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
            "work": self.work(req.tokens_in, tokens_out, model_class),
            "arrival": arrival,
            "deadline_at": deadline_at,
            "smaller": False,
            "session": req.session_id,
            "steps": steps,
        }

    # ---------------------------------------------------------------- layer 2
    def try_own_site(self, c: dict) -> str:
        """Returns 'local', 'wait', 'refused' or 'to_broker'."""
        site = self.own_site(c["org"])
        if self.w.network.model_for(site, c["model_class"]) is None:
            if c["group"] == "must_stay":
                smaller = self.r["smaller_model"].get(c["model_class"])
                if smaller and self.w.network.model_for(site, smaller):
                    self.downsize(c, smaller, "R2.6 must-stay work, own site lacks the model")
                    return self.try_own_site(c)
                c["steps"].append("R2.6 must-stay work and the own site lacks the model: refused")
                return "refused"
            c["steps"].append(f"R2.2 own site {site.id} lacks model class {c['model_class']}: to Broker 1")
            return "to_broker"
        prio = LOCAL_PRIORITY[(GROUP[c["group"]], c["tier"])]
        if c["tier"] == "batch" and self.slack(c) < SLOT_S:
            prio = 2 if c["group"] == "must_stay" else 4  # R2.4 deadline close: moves up
        if c["group"] == "outside_ok" and self.budget_ok(c["org"]):
            prio += 0.25  # R2.1b least flexible first: it can still go outside
        queue = self.queue.get(c["org"], {})
        cap = self.capacity(site)
        if not queue and self.sites[site.id].utilisation >= 1.0:
            queue = {1.0: cap}  # own site reported 100% busy: nothing ahead fits
        ahead = sum(v for p, v in queue.items() if p <= prio)
        delay = (ahead + c["work"]) / (cap / SLOT_S) if cap else float("inf")
        limit = self.w.policy.tiers[c["tier"]].max_delay_s
        if delay <= limit:
            self.queue.setdefault(c["org"], {})[prio] = queue.get(prio, 0.0) + c["work"]
            c["steps"].append(
                f"R2.3 own site {site.id} finishes it in about {delay:.1f} s "
                f"(limit {limit:.0f} s): stays local"
            )
            c["site"] = site.id
            return "local"
        if c["group"] == "must_stay":
            if c["tier"] == "interactief":
                c["steps"].append(
                    f"R2.5 must-stay work may not leave and the own site needs {delay:.0f} s: "
                    "waits for the next 15-minute round, first in its class"
                )
                return "wait"
            c["steps"].append("R2.5 must-stay work may not leave: waits in the own queue")
            c["site"] = site.id
            return "local"
        c["steps"].append(f"R2.5 own site would need {delay:.0f} s (limit {limit:.0f} s): to Broker 1")
        return "to_broker"

    # ---------------------------------------------------------------- Broker 1
    def candidates(self, c: dict, outside: bool) -> list[dict]:
        """F filters, then S score. outside=False: government sites only; True: research and commercial."""
        net, pol, tier = self.w.network, self.w.policy, c["tier"]
        need = c["work"] * self.r["safety_factor"]
        dc = pol.data_classes[c["data_class"]]
        out, excluded = [], []
        for site in net.sites.values():
            rel = net.relation(c["org"], site)
            if rel == "eigen" or outside != (rel in ("onderzoek", "commercieel")):
                continue
            st, cap = self.sites[site.id], self.capacity(site)
            why = None
            if rel not in dc.allowed_relations:
                why = f"F1 {c['data_class']} may not go to {rel}"
            elif c["data_class"] not in site.accepts_data_classes or tier not in site.accepts_tiers:
                why = "F2 site does not take this data class or tier from others"
            elif net.model_for(site, c["model_class"]) is None:
                why = f"F3 site lacks model class {c['model_class']}"
            elif not st.accepting:
                why = "F4 site is not accepting guest work"
            elif st.reported_at is not None and self.now - st.reported_at > self.r["status_stale_s"]:
                why = "F4 site status is stale"
            elif cap <= 0:
                why = "F5 site closed at this hour"
            elif rel == "commercieel" and not set(dc.commercial_requires) <= set(site.properties):
                why = "B2 provider lacks the guarantees this data class requires"
            in_lane = (
                tier == "kritiek"
                and need <= pol.tiers["kritiek"].receiving_reserve_share * cap - st.critical_lane_s
            )
            if why is None and need > self.spare(site, tier) and not in_lane:
                why = f"F6 would pass the {self.limit_for(tier):.0%} partner limit or its guest allowance"
            if (
                why is None
                and not outside
                and len(self.waiting_orgs | {c["org"]}) > 1
                and not self.in_outage(c["org"])
                and st.guest_by_org.get(c["org"], 0.0) + need
                > self.r["per_guest_cap"] * site.max_external_share * cap
            ):
                why = (
                    f"F8 {c['org']} already has {self.r['per_guest_cap']:.0%} of this site's guest allowance"
                )
            if (
                why is None
                and not outside
                and not in_lane
                and self.outside_open(c)
                and need > self.spare(site, tier) - self.protected(site, c)
            ):
                why = "F9 only the protected part is left, held back for government-only work"
            if why:
                excluded.append(f"{site.id}: {why}")
                continue
            runtime = c["work"] / site.speed_factor
            d_wait = st.wait_s.get(tier, 0.0)
            # S1 time: (published wait + run time + switching toll) / the tier's limit
            t = (d_wait + runtime + self.r["switching_toll_s"] + 0.1 * runtime) / pol.tiers[tier].max_delay_s
            t += self.r["late_penalty"] * max(0.0, t - 1)
            u_after = st.utilisation + need / cap
            # S2 load above the 60% soft limit, scaled so the 85% limit equals 1
            load = max(0.0, u_after - self.r["soft_limit"]) / (self.r["partner_limit"] - self.r["soft_limit"])
            price = (  # S3
                site.gpu_hours(c["work"]) * site.tariff_eur_per_gpu_hour * pol.tiers[tier].price_multiplier
            )
            out.append(
                {
                    "site": site,
                    "rel": rel,
                    "in_lane": in_lane,
                    "t": t,
                    "load": load,
                    "price": price,
                    "u_after": u_after,
                }
            )
        if excluded:
            c["steps"].append(("X3 " if outside else "F ") + "excluded: " + "; ".join(excluded))
        if out:
            w = self.r["weights"][tier]
            cheapest = min(o["price"] for o in out)
            for o in out:
                o["score"] = round(
                    w["time"] * o["t"]
                    + w["load"] * o["load"]
                    + w["money"] * o["price"] / cheapest
                    + w["sovereignty"] * self.r["sovereignty"][o["rel"]],  # S4; S6 weights per tier
                    3,
                )
            out.sort(key=lambda o: (o["score"], o["u_after"], o["site"].id))  # S5 ties: less busy, name
            c["steps"].append(
                "S scores (lowest wins; T/L/M/S terms): "
                + ", ".join(
                    f"{o['site'].id} {o['score']} ({o['t']:.2f}/{o['load']:.2f}/"
                    f"{o['price'] / cheapest:.2f}/{self.r['sovereignty'][o['rel']]})"
                    for o in out
                )
            )
        return out

    def outside_open(self, c: dict) -> bool:
        """P1: work counts as outside-capable only while it really has somewhere outside to go."""
        return (
            self.broker1_up
            and c["group"] == "outside_ok"
            and self.budget_ok(c["org"])
            and bool(self.candidates(dict(c, steps=[]), outside=True))
        )

    def broker_priority(self, c: dict) -> int:
        """P2: order for government capacity when several requests compete (sort by this, then arrival)."""
        g = "outside_ok" if self.outside_open(c) else "gov_only"
        p = BROKER_PRIORITY[(g, c["tier"])]
        if c["tier"] == "batch" and self.slack(c) < SLOT_S:
            p = 2 if g == "gov_only" else 4  # P5 deadline close: moves up
        return p

    def slack(self, c: dict) -> float:
        """Batch: seconds left before the deadline, minus the expected run time."""
        return c["deadline_at"] - self.now - c["work"]

    # ---------------------------------------------------------------- signed decision + Broker 2
    def sign(self, c: dict, site_id: str) -> dict:
        body = {
            "id": c["id"],
            "org": c["org"],
            "data_class": c["data_class"],
            "tier": c["tier"],
            "site": site_id,
            "rules": self.r["version"],
            "expires_at": self.now + self.r["decision_valid_s"],
        }
        sig = hmac.new(self.secret, json.dumps(body, sort_keys=True).encode(), hashlib.sha256).hexdigest()
        return body | {"signature": sig}

    def broker2(self, c: dict, signed: dict | None) -> str | None:
        """B checks on the labels and the decision. Returns the reason to block, or None to pass."""
        if not signed:
            return "B0 no decision from Broker 1"
        body = {k: v for k, v in signed.items() if k != "signature"}
        good = hmac.new(self.secret, json.dumps(body, sort_keys=True).encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(good, signed.get("signature", "")):
            return "B0 decision is not signed by Broker 1"
        if signed["expires_at"] < self.now:
            return "B0 decision expired"
        if any(signed[k] != c[k] for k in ("id", "org", "data_class", "tier")):
            return "B0 decision does not match the request"
        site = self.w.network.sites.get(signed["site"])
        dc = self.w.policy.data_classes[c["data_class"]]
        if site is None or site.kind not in ("onderzoek", "commercieel"):
            return "B6 decision names a site that is not outside government"
        if site.kind not in dc.allowed_relations:
            return f"B1 data class {c['data_class']} may not leave government"
        if site.kind == "commercieel" and not set(dc.commercial_requires) <= set(site.properties):
            return "B2 provider lacks the guarantees this data class requires"
        if c["tier"] not in site.accepts_tiers or self.capacity(site) <= 0:
            return "B4 site does not take this tier now"
        if not self.budget_ok(c["org"]):
            return "B5 external budget for this month is used up"
        return None

    def log_b2(self, c: dict, site_id: str | None, blocked: str | None) -> None:
        """B7: every pass and block, metadata only (never the prompt or the answer)."""
        self.b2_log.append(
            {
                "time": self.now,
                "id": c["id"],
                "org": c["org"],
                "data_class": c["data_class"],
                "tier": c["tier"],
                "site": site_id,
                "rules": self.r["version"],
                "result": "block" if blocked else "pass",
                "reason": blocked,
            }
        )

    # ---------------------------------------------------------------- placing work and its price
    def take(self, c: dict, o: dict) -> None:
        st, need = self.sites[o["site"].id], c["work"] * self.r["safety_factor"]
        if o["in_lane"] and need > self.spare(o["site"], c["tier"]):
            st.critical_lane_s += need
        else:
            st.guest_s += need
            st.utilisation += need / self.capacity(o["site"])
        st.guest_by_org[c["org"]] = st.guest_by_org.get(c["org"], 0.0) + need
        if c["session"]:
            self.sessions[c["session"]] = o["site"].id

    def price(self, c: dict, site: Site) -> float:
        """$2 estimate on the expected work; the final bill (bill()) uses the work the provider measures."""
        own_util = self.sites[self.own_site(c["org"]).id].utilisation
        return charge(self.w, self.r, site, c["tier"], c["work"], self.hour, own_util)

    def downsize(self, c: dict, smaller: str, why: str) -> None:
        c["steps"].append(f"{why}: model class {c['model_class']} -> {smaller}")
        c["model_class"], c["smaller"] = smaller, True
        c["work"] = self.work(c["tokens_in"], c["tokens_out"], smaller)

    # ---------------------------------------------------------------- one request, start to finish
    def session_site(self, c: dict) -> Decision | None:
        """R1.5: a conversation stays where it started, if that site still passes the hard filters."""
        sid = self.sessions.get(c["session"]) if c["session"] else None
        if not sid or not self.broker1_up or sid == self.own_site(c["org"]).id:
            return None  # own site: layer 2 decides as usual
        site = self.w.network.sites[sid]
        outside = site.kind in ("onderzoek", "commercieel")
        o = next((o for o in self.candidates(dict(c, steps=[]), outside) if o["site"].id == sid), None)
        if o is None:
            c["steps"].append(f"R1.5 session site {sid} no longer passes the filters: routed as new")
            return None
        if outside:
            signed = self.sign(c, sid)
            blocked = self.broker2(c, signed)
            self.log_b2(c, sid, blocked)
            if blocked:
                c["steps"].append(f"R1.5 session site {sid}: Broker 2 blocks ({blocked}), routed as new")
                return None
        self.take(c, o)
        c["steps"].append(f"R1.5 session continues at {sid}, without scoring")
        return self.decision(c, "outside" if outside else "government", sid, site, self.price(c, site))

    def route(self, req: BrokerRequest) -> Decision:
        c = self.classify(req)
        sticky = self.session_site(c)
        if sticky:
            return sticky
        while True:
            own = self.try_own_site(c)
            if own != "to_broker":
                if own == "local" and c["session"]:
                    self.sessions[c["session"]] = c["site"]
                return self.decision(c, own, c.get("site"))
            if not self.broker1_up:
                c["steps"].append(
                    "G2 Broker 1 does not answer: local only, nothing leaves government; ladder for the rest"
                )
            else:
                gov_only = not self.outside_open(c)
                if gov_only and not c.get("counted"):
                    self.gov_overflow[c["tier"]] += c["work"]  # P3 history for the next slots
                    c["counted"] = True
                if c["tier"] == "kritiek" and self.emergency_on():
                    c["steps"].append("E1 emergency mode: partner limit 95% for critical work")
                gov = self.candidates(c, outside=False)
                if gov:
                    o = gov[0]
                    self.take(c, o)
                    if gov_only:
                        self.gov_used[c["tier"]] += c["work"]
                    c["steps"].append(f"Broker 1 -> {o['site'].id} (score {o['score']})")
                    if c["tier"] == "kritiek" and self.emergency_on():
                        self.reports.append(f"{c['id']}: placed under emergency mode (E1) at {o['site'].id}")
                    d = self.decision(c, "government", o["site"].id, o["site"], self.price(c, o["site"]))
                    d.backup_sites = [x["site"].id for x in gov[1:3]]  # G1: gateway tries these next
                    return d
                c["steps"].append("X1 government full: no government site passes the filters")
                if c["tier"] == "batch" and self.slack(c) > self.r["batch_margin_s"]:
                    c["steps"].append(
                        "X1/L4 batch with more than 1 hour of slack waits for government capacity"
                    )
                    return self.decision(c, "wait", None)
                if self.outside_open(c):
                    outs = self.candidates(c, outside=True)
                    o = outs[0]
                    signed = self.sign(c, o["site"].id)
                    c["steps"].append(
                        f"X4 Broker 1 signs a decision for {o['site'].id} "
                        f"(valid {self.r['decision_valid_s']} s)"
                    )
                    blocked = self.broker2(c, signed)
                    self.log_b2(c, o["site"].id, blocked)
                    if blocked:
                        c["steps"].append(f"Broker 2 blocks: {blocked}; back to the scarcity ladder (B7)")
                    else:
                        self.take(c, o)
                        cost = self.price(c, o["site"])
                        self.budget[c["org"]] = self.budget.get(c["org"], 0) - cost
                        if self.budget[c["org"]] < 0:
                            msg = f"C1 {c['org']} is over its external budget during an outage"
                            c["steps"].append(msg + ": reported to the steering group")
                            self.reports.append(f"{c['id']}: {msg}")
                        c["steps"].append(f"Broker 2 passes: sent outside government to {o['site'].id}")
                        d = self.decision(c, "outside", o["site"].id, o["site"], cost)
                        d.backup_sites = [x["site"].id for x in outs[1:3]]
                        return d
                elif c["group"] != "outside_ok":
                    c["steps"].append(f"X2 data class {c['data_class']} may not leave government")
                else:
                    c["steps"].append("X no outside option: budget used up or no outside site takes it")
            if c["tier"] == "kritiek":
                c["steps"].append("L5/Q4 critical work is never made smaller or deferred: alert a person")
                self.reports.append(f"{c['id']}: critical work could not be placed (chair may declare E1)")
                return self.decision(c, "alert", None)
            smaller = self.r["smaller_model"].get(c["model_class"])
            if smaller and c["task"] in self.r["downsize_tasks"] and not c["smaller"]:
                self.downsize(c, smaller, "L2 try a smaller model")
                continue
            if c["tier"] == "interactief" and c["task"] in self.r["defer_tasks"]:
                c["tier"], c["deadline_at"] = "batch", self.now + self.r["defer_deadline_s"]
                c["steps"].append("L3/Q3 moved to batch; the user is told when to expect it")
                return self.decision(c, "moved_to_batch", None)
            c["steps"].append(
                "L4/Q1/Q2 no capacity this round: waits for the next 15-minute round, first in its class"
            )
            return self.decision(c, "wait", None)

    def decision(
        self, c: dict, outcome: str, site_id: str | None, site: Site | None = None, cost: float | None = None
    ) -> Decision:
        model = None
        if site_id:
            m = self.w.network.model_for(site or self.w.network.sites[site_id], c["model_class"])
            model = m.id if m else None
        return Decision(
            c["id"],
            c["org"],
            c["data_class"],
            c["task"],
            c["tier"],
            outcome,
            site_id,
            model,
            c["model_class"],
            c["smaller"],
            round(c["work"], 4),
            cost,
            arrival_time=c["arrival"],
            slack_s=round(self.slack(c), 1) if c["tier"] == "batch" else None,
            steps=c["steps"],
        )


# ------------------------------------------------------------------------------------------- settlement
def charge(
    world: World, rules: dict, site: Site, tier: str, work_s: float, hour: float, own_util: float
) -> float:
    """$2: W / (v x 3600) x tariff x tier factor x time of day x k, +25% peak surcharge ($3) when the
    consumer's own site was at least 85% busy. $1 own use is free (not charged). Outside government:
    the contract price, passed on to the requester."""
    cost = site.gpu_hours(work_s) * site.tariff_eur_per_gpu_hour
    if site.kind != "overheid":
        return round(cost, 8)
    tou = rules["time_of_use"]
    cost *= world.policy.tiers[tier].price_multiplier * rules["calibration_k"]
    cost *= tou["peak"] if tou["peak_from"] <= hour < tou["peak_to"] else tou["off_peak"]
    if own_util >= rules["peak_surcharge"]["at_or_above"]:
        cost *= 1 + rules["peak_surcharge"]["rate"]
    return round(cost, 8)


def bill(
    world: World, rules: dict, decision: dict, measured_work_s: float, at: float, own_util: float
) -> dict:
    """The final bill for one placed request, on the work the provider actually measured."""
    site = world.network.sites[decision["site"]]
    provider = site.owner or site.id
    if provider == decision["org"]:
        amount = 0.0  # $1 own use is free
    else:
        amount = charge(world, rules, site, decision["tier"], measured_work_s, (at % 86400) / 3600, own_util)
    return {
        "id": decision["id"],
        "consumer": decision["org"],
        "provider": provider,
        "outside": site.kind != "overheid",
        "tier": decision["tier"],
        "gpu_h": round(site.gpu_hours(measured_work_s), 8),
        "amount_eur": amount,
    }


def settle_month(bills: list[dict], members: list[str], rules: dict) -> dict:
    """$4 monthly netting between members, in euros: net = supplied - used. Within +/-10% of what a member
    supplied rolls over to next month; the rest is paid in cash at cost price. $5: a member whose critical
    use is above 5% of the GPU-hours it supplied is reported. Outside-government bills are passed on to the
    requester and are not netted."""
    st = rules["settlement"]
    out = {
        m: {"supplied_eur": 0.0, "used_eur": 0.0, "supplied_gpu_h": 0.0, "critical_gpu_h": 0.0}
        for m in members
    }
    for b in bills:
        if b["outside"] or b["consumer"] == b["provider"]:
            continue
        out[b["provider"]]["supplied_eur"] += b["amount_eur"]
        out[b["provider"]]["supplied_gpu_h"] += b["gpu_h"]
        out[b["consumer"]]["used_eur"] += b["amount_eur"]
        if b["tier"] == "kritiek":
            out[b["consumer"]]["critical_gpu_h"] += b["gpu_h"]
    for v in out.values():
        net = v["supplied_eur"] - v["used_eur"]
        band = st["rollover_share"] * v["supplied_eur"]
        v["net_eur"] = round(net, 6)
        v["rolls_over_eur"] = round(max(-band, min(band, net)), 6)
        v["cash_eur"] = round(net - max(-band, min(band, net)), 6)
        v["critical_quota_report"] = v["critical_gpu_h"] > st["critical_quota"] * v["supplied_gpu_h"]
    return out


# ---------------------------------------------------------------------- the receiving site (provider side)
def final_say(
    world: World, rules: dict, site_id: str, decision: dict, live: SiteState, decided_at: float, now: float
) -> str | None:
    """A1: the receiving site checks the request again against its own live situation and may refuse.

    Returns the reason to refuse, or None to accept. Its decision is final; the gateway then tries the
    decision's backup_sites in order (G1).
    """
    site = world.network.sites[site_id]
    if not live.accepting:
        return "A1 not accepting guest work (A4 kill switch)"
    if world.network.model_for(site, decision["model_class"]) is None:
        return f"A1 does not host model class {decision['model_class']}"
    if now - decided_at > rules["decision_valid_s"]:
        return "A1 the broker's decision is too old"
    cap = site.rate((now % 86400) / 3600) * SLOT_S * live.capacity_share
    need = decision["work_s"] * rules["safety_factor"]
    limit = rules["partner_limit"]
    if decision["tier"] == "kritiek":
        lane = world.policy.tiers["kritiek"].receiving_reserve_share * cap - live.critical_lane_s
        if need <= lane:
            return None  # critical reserve lane
    if not cap or live.utilisation + need / cap > limit:
        return f"A1 would pass the {limit:.0%} partner limit"
    return None


def queue_order(tier: str, host: bool) -> int:
    """A2: on a provider's GPUs: host critical, guest critical (reserve lane), host interactive,
    guest interactive, host batch, guest batch (lower runs first)."""
    return {"kritiek": 0, "interactief": 2, "batch": 4}[tier] + (0 if host else 1)


# -------------------------------------------------------------------------------------- input / output
EXAMPLE_INPUT = {
    "now": 1796897700,
    "_now": "2026-12-10 10:15 UTC (epoch seconds)",
    "sites": {
        "min-rc1": {"utilisation": 0.85},
        "uvo-rc1": {"utilisation": 1.0},
        "prov-dc1": {"utilisation": 0.85},
        "gem-shared": {"utilisation": 0.40},
        "onderzoek-ai": {"utilisation": 0.0},
        "eu-cloud": {"utilisation": 0.20},
    },
    "budget_left_eur": {"ministerie": 400, "uitvoering": 900, "provincie": 250, "gemeenten": 400},
    "own_queue_s": {"uitvoering": {"2": 13000, "4": 2000}},
    "requests": [
        {
            "id": "r1",
            "org": "gemeenten",
            "data_class": "vertrouwelijk",
            "task": "chat",
            "tokens_in": 4000,
            "max_tokens": 1000,
        },
        {
            "id": "r2",
            "org": "uitvoering",
            "data_class": "intern",
            "task": "chat",
            "tokens_in": 4000,
            "max_tokens": 1000,
        },
        {
            "id": "r3",
            "org": "uitvoering",
            "data_class": "vertrouwelijk",
            "task": "classificeren",
            "tokens_in": 1500,
            "max_tokens": 50,
        },
        {
            "id": "r4",
            "org": "uitvoering",
            "data_class": "bijzonder",
            "task": "chat",
            "tokens_in": 4000,
            "max_tokens": 1000,
        },
        {
            "id": "r5",
            "org": "provincie",
            "data_class": "vertrouwelijk",
            "task": "analyse",
            "tokens_in": 8000,
            "max_tokens": 1500,
            "use_case": "handhaving-analyse",
        },
        {
            "id": "r6",
            "org": "ministerie",
            "data_class": "openbaar",
            "task": "samenvatten",
            "tokens_in": 6000,
            "max_tokens": 600,
        },
        {
            "id": "r7",
            "org": "ministerie",
            "data_class": "intern",
            "task": "classificeren",
            "tokens_in": 1500,
            "max_tokens": 50,
            "tier": "batch",
        },
    ],
}


def run(inp: dict, world: World | None = None, rules: dict | None = None) -> dict:
    world, rules = world or load_world(), rules or load_rules()
    keys = ("utilisation", "accepting", "capacity_share", "wait_s", "guest_by_org")
    sites = {sid: SiteState(**{k: v for k, v in s.items() if k in keys}) for sid, s in inp["sites"].items()}
    broker = Broker(
        world,
        rules,
        float(inp["now"]),
        sites,
        inp.get("budget_left_eur", {}),
        inp.get("own_queue_s"),
        broker1_up=inp.get("broker1_up", True),
        emergency=inp.get("emergency_mode"),
        gov_only_history_s=inp.get("gov_only_history_s"),
        sessions=inp.get("sessions"),
    )
    now = float(inp["now"])
    reqs = [BrokerRequest(**{k: v for k, v in r.items() if not k.startswith("_")}) for r in inp["requests"]]
    for r in reqs:
        if r.arrival_time is None:
            r.arrival_time = now  # new this round; carried-over requests keep their first arrival
    # Order (R2.1, P2, P5): priority class first, then the OLDEST arrival first. So a request carried over
    # from an earlier round goes ahead of newer requests of its own class, not ahead of higher classes.
    classified = [
        (broker.broker_priority(broker.classify(r)), r.arrival_time, n, r) for n, r in enumerate(reqs)
    ]
    order = [r for *_, r in sorted(classified, key=lambda x: x[:3])]
    # F8 needs to know which consumers have work for Broker 1 this round: a dry run of layer 2 on a copy.
    dry = copy.deepcopy(broker)
    for r in order:
        c = dry.classify(r)
        if not dry.session_site(c) and dry.try_own_site(c) == "to_broker":
            broker.waiting_orgs.add(r.org)
    decisions = {r.id: broker.route(r).to_dict() for r in order}
    # Requests that did not run this round go into the next round's input, with their first arrival time.
    carry_over = []
    for r in reqs:
        d = decisions[r.id]
        if d["outcome"] in ("wait", "moved_to_batch"):
            nxt = {k: v for k, v in asdict(r).items() if v is not None}
            if d["outcome"] == "moved_to_batch":
                nxt["tier"], nxt["deadline_s"] = "batch", now + rules["defer_deadline_s"] - r.arrival_time
            carry_over.append(nxt)
    history = {
        t: (list(inp.get("gov_only_history_s", {}).get(t, [])) + [round(v, 3)])[
            -rules["protection"]["slots"] :
        ]
        for t, v in broker.gov_overflow.items()
    }
    return {
        "rules": rules["version"],
        "now": inp["now"],
        "processing_order": [r.id for r in order],
        "decisions": [decisions[r.id] for r in reqs],
        "carry_over": carry_over,
        "sessions": broker.sessions,  # R1.5: feed into the next round
        "gov_only_history_s": history,  # P3: feed into the next round
        "broker2_log": broker.b2_log,  # B7
        "reports": broker.reports,  # C1 overruns, critical alerts: for the steering group
        "sites_after": {sid: asdict(st) for sid, st in broker.sites.items()},
        "budget_left_eur": broker.budget,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Route requests with the three-layer broker.")
    ap.add_argument("--input", default="broker_input.json")
    ap.add_argument("--output", default="broker_output.json")
    ap.add_argument("--example", action="store_true", help="write an example input file and stop")
    a, _ = ap.parse_known_args(argv)
    if a.example:
        Path(a.input).write_text(json.dumps(EXAMPLE_INPUT, indent=2), encoding="utf-8")
        print(f"Example written to {a.input}. Run again without --example.")
        return 0
    if not Path(a.input).exists():
        print(f"No {a.input}. Run: python -m inferentienet.broker --example")
        return 1
    out = run(json.loads(Path(a.input).read_text(encoding="utf-8")))
    Path(a.output).write_text(json.dumps(out, indent=2), encoding="utf-8")
    for d in out["decisions"]:
        print(
            f"{d['id']:4} {d['org']:11} {d['data_class']:13} {d['task']:13} {d['tier']:11} -> "
            f"{d['outcome']:14} {d['site'] or '-':12} {d['model'] or d['model_class']}"
            + (" (smaller)" if d["smaller_model"] else "")
        )
        print(f"     {d['steps'][-1]}")
    if out["carry_over"]:
        print(
            f"\n{len(out['carry_over'])} request(s) did not run this round: put 'carry_over' from the output"
        )
        print("into the next round's 'requests'. They keep their first arrival: first in their class.")
    print(f"\nWritten to {a.output}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
