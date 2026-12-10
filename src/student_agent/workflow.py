"""L3A multi-agent workflow: coordinator, specialist agents and a verifier.

Every fact used for a conclusion comes from the MCP Evidence Gateway. The customer message is
only a *claim*: it decides which question we ask, never the answer.

Agents (all inside ``solve_case``; each one only calls the tools of its own domain):

- coordinator      reads the claim, assigns tasks, merges the findings into the output
- order-agent      get_order, get_order_items, get_seller
- payment-agent    get_payments
- shipment-agent   get_shipment
- refund-agent     get_refunds
- policy-agent     get_policy(topic)
- verifier         no tool; checks the draft output before it is returned
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from .resilience import ResilientGateway
from .trace import TraceWriter

SCHEMA_VERSION = "day24-l3a-output-v2"
MONEY_EPS = 0.005  # half a centavo: amounts are compared after rounding to 2 decimals

# Claim topics: only used to pick which question to verify, never as a fact.
CLAIM_PATTERNS = (
    ("refund", re.compile(r"refund for canceled|haven't received my refund|where is the refund",
                          re.I)),
    ("canceled", re.compile(r"cancel", re.I)),
    ("unavailable", re.compile(r"out of stock|unavailable", re.I)),
    ("payment", re.compile(r"charged|charge|payment|amount taken", re.I)),
    ("delivery", re.compile(r"late|promised date|never received|arrived", re.I)),
)

POLICY_TOPIC = {
    "canceled_order_paid": "refund",
    "unavailable_order_paid": "refund",
    "late_delivery_seller": "late_delivery",
    "late_delivery_logistics": "late_delivery",
    "valid_split_payment": "payments",
    "payment_mismatch": "payments",
    "duplicate_charge": "payments",
    "refund_pending": "refund_sla",
    "refund_failed": "refund_sla",
}


def _money(value: float) -> float:
    return round(float(value) + 0.0, 2)


def _day(timestamp: str | None) -> str | None:
    return timestamp[:10] if timestamp else None


def _parse(timestamp: str) -> datetime:
    """Accept both 'YYYY-MM-DD HH:MM:SS' (sources) and ISO 'YYYY-MM-DDTHH:MM:SSZ' (case)."""
    return datetime.fromisoformat(timestamp.replace("Z", "").replace("T", " "))


def classify_claim(message: str) -> str:
    for topic, pattern in CLAIM_PATTERNS:
        if pattern.search(message or ""):
            return topic
    return "unknown"


@dataclass
class Investigation:
    """Shared working memory of one case: evidence received and refs actually consumed."""

    case_id: str
    trace: TraceWriter
    gateway: ResilientGateway
    received: dict[str, dict[str, Any]] = field(default_factory=dict)  # ref -> evidence
    consumed: list[str] = field(default_factory=list)

    def assign(self, agent: str, code: str) -> None:
        self.trace.emit(case_id=self.case_id, event_type="task_assigned", actor="coordinator",
                        target=agent, decision_code=code)

    def handoff(self, agent: str, code: str, refs: list[str] | None = None) -> None:
        self.trace.emit(case_id=self.case_id, event_type="handoff", actor=agent,
                        target="coordinator", decision_code=code, evidence_refs=refs or None)

    async def fetch(self, agent: str, tool: str, **arguments: str) -> dict[str, Any]:
        """One tool call on behalf of ``agent``; records the ref as consumed evidence."""
        evidence = await self.gateway.call(tool, case_id=self.case_id, **arguments)
        ref = evidence["evidence_ref"]
        self.received[ref] = evidence
        if ref not in self.consumed:
            self.consumed.append(ref)
        self.trace.emit(case_id=self.case_id, event_type="tool_result_consumed", actor=agent,
                        tool_name=tool, evidence_refs=[ref])
        return evidence


# --------------------------------------------------------------------------------------------
# Specialist agents. Each returns a small dict of findings plus the refs that support them.
# --------------------------------------------------------------------------------------------
async def order_agent(inv: Investigation, order_id: str) -> dict[str, Any]:
    inv.assign("order-agent", "LOOKUP_ORDER")
    order_ev = await inv.fetch("order-agent", "get_order", order_id=order_id)
    order = order_ev["data"]
    found = order.get("found", True) is not False
    result: dict[str, Any] = {"found": found, "order": order, "order_ref": order_ev["evidence_ref"],
                              "items": [], "items_ref": None, "seller_refs": {}}
    if not found:
        inv.handoff("order-agent", "ORDER_NOT_FOUND", [order_ev["evidence_ref"]])
        return result
    items_ev = await inv.fetch("order-agent", "get_order_items", order_id=order_id)
    result["items"] = items_ev["data"].get("items", [])
    result["items_ref"] = items_ev["evidence_ref"]
    result["goods_total"] = _money(
        sum(i["price"] + i["freight_value"] for i in result["items"]))
    result["freight_total"] = _money(sum(i["freight_value"] for i in result["items"]))
    limits = [i["shipping_limit_date"] for i in result["items"] if i.get("shipping_limit_date")]
    result["latest_shipping_limit"] = max(limits) if limits else None
    inv.handoff("order-agent", "ORDER_FOUND",
                [order_ev["evidence_ref"], items_ev["evidence_ref"]])
    return result


async def seller_lookup(inv: Investigation, seller_ids: list[str]) -> dict[str, str]:
    """Order-agent follow-up: seller profile, only for sellers held responsible."""
    inv.assign("order-agent", "LOOKUP_SELLER")
    refs = {}
    for seller_id in seller_ids:
        ev = await inv.fetch("order-agent", "get_seller", seller_id=seller_id)
        refs[seller_id] = ev["evidence_ref"]
    inv.handoff("order-agent", "SELLER_FOUND", list(refs.values()))
    return refs


async def payment_agent(inv: Investigation, order_id: str, goods_total: float | None
                        ) -> dict[str, Any]:
    inv.assign("payment-agent", "CHECK_PAYMENTS")
    ev = await inv.fetch("payment-agent", "get_payments", order_id=order_id)
    captures = [p for p in ev["data"].get("payments", []) if p.get("status") == "captured"]
    captured_total = _money(sum(p["payment_value"] for p in captures))

    # Duplicate capture: same authorization_id AND same amount. Keep the first capture
    # (lowest payment_sequential), the later ones are the duplicates.
    seen: dict[tuple[str, float], dict[str, Any]] = {}
    duplicates = []
    for capture in sorted(captures, key=lambda p: p.get("payment_sequential", 0)):
        key = (capture.get("authorization_id"), _money(capture["payment_value"]))
        if key in seen:
            duplicates.append(capture)
        else:
            seen[key] = capture

    finding = "NO_CAPTURE" if not captures else "CAPTURES_MATCH_ORDER"
    overcharge = 0.0
    if duplicates:
        finding = "DUPLICATE_CAPTURE"
    elif goods_total is not None and goods_total > 0:
        overcharge = _money(captured_total - goods_total)
        if overcharge > MONEY_EPS:
            finding = "OVERCHARGE"
        elif abs(overcharge) <= MONEY_EPS and len(captures) > 1:
            finding = "VALID_SPLIT_PAYMENT"
    inv.handoff("payment-agent", finding, [ev["evidence_ref"]])
    return {"ref": ev["evidence_ref"], "captures": captures, "captured_total": captured_total,
            "duplicates": duplicates, "overcharge": max(overcharge, 0.0), "finding": finding}


async def shipment_agent(inv: Investigation, order_id: str, order: dict[str, Any],
                         latest_limit: str | None) -> dict[str, Any]:
    inv.assign("shipment-agent", "CHECK_SHIPMENT")
    ev = await inv.fetch("shipment-agent", "get_shipment", order_id=order_id)
    shipment = ev["data"]
    result: dict[str, Any] = {"ref": ev["evidence_ref"], "found": shipment.get("found", True)
                              is not False, "shipment": shipment, "conflicts": []}
    if not result["found"]:
        inv.handoff("shipment-agent", "SHIPMENT_NOT_FOUND", [ev["evidence_ref"]])
        return result

    # Source conflicts between the order record and carrier tracking.
    pairs = (
        ("delivered_at", "order_delivered_customer_date", "delivered_at"),
        ("handed_to_carrier_at", "order_delivered_carrier_date", "handed_to_carrier_at"),
        ("estimated_delivery_date", "order_estimated_delivery_date", "estimated_delivery_date"),
    )
    for name, order_field, ship_field in pairs:
        a, b = order.get(order_field), shipment.get(ship_field)
        if a and b and a != b:
            result["conflicts"].append(name)

    delivered = shipment.get("delivered_at")
    estimated = shipment.get("estimated_delivery_date") or order.get(
        "order_estimated_delivery_date")
    handed = shipment.get("handed_to_carrier_at")
    result["delivered"] = bool(delivered)
    # Late = calendar day of delivery after calendar day of the estimate (policy late_delivery).
    result["late"] = bool(delivered and estimated and _day(delivered) > _day(estimated))
    result["late_days"] = ((_parse(_day(delivered)) - _parse(_day(estimated))).days
                           if result["late"] else 0)
    # Responsibility compares full timestamps (date AND time), not calendar days.
    limit = latest_limit or shipment.get("shipping_limit_date")
    result["seller_handed_late"] = bool(handed and limit and handed > limit)
    if not delivered:
        code = "NOT_DELIVERED"
    elif result["late"]:
        code = "LATE_SELLER_HANDOVER" if result["seller_handed_late"] else "LATE_IN_TRANSIT"
    else:
        code = "DELIVERED_ON_TIME"
    inv.handoff("shipment-agent", code, [ev["evidence_ref"]])
    return result


async def refund_agent(inv: Investigation, order_id: str, received_at: str) -> dict[str, Any]:
    inv.assign("refund-agent", "CHECK_REFUNDS")
    ev = await inv.fetch("refund-agent", "get_refunds", order_id=order_id)
    refunds = ev["data"].get("refunds", [])
    failed = [r for r in refunds if r.get("status") == "failed"]
    pending = [r for r in refunds if r.get("status") == "pending"]
    claim_time = _parse(received_at)
    pending_in_sla = [r for r in pending
                      if r.get("expected_by") and claim_time <= _parse(r["expected_by"])]
    if failed:
        code = "REFUND_FAILED"
    elif pending and len(pending_in_sla) == len(pending):
        code = "REFUND_PENDING_WITHIN_SLA"
    elif pending:
        code = "REFUND_PENDING_PAST_SLA"
    elif refunds:
        code = "REFUND_COMPLETED"
    else:
        code = "NO_REFUND"
    inv.handoff("refund-agent", code, [ev["evidence_ref"]])
    return {"ref": ev["evidence_ref"], "refunds": refunds, "failed": failed, "pending": pending,
            "code": code}


async def policy_agent(inv: Investigation, topic: str, decision: str) -> dict[str, Any]:
    inv.assign("policy-agent", f"POLICY_{topic.upper()}")
    ev = await inv.fetch("policy-agent", "get_policy", topic=topic)
    inv.trace.emit(case_id=inv.case_id, event_type="policy_decided", actor="policy-agent",
                   decision_code=decision, evidence_refs=[ev["evidence_ref"]])
    inv.handoff("policy-agent", decision, [ev["evidence_ref"]])
    return {"ref": ev["evidence_ref"], "policy": ev["data"]}


# --------------------------------------------------------------------------------------------
# Coordinator
# --------------------------------------------------------------------------------------------
def _empty_output(case_id: str) -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "case_id": case_id,
        "assessment": {"primary_issue": "insufficient_evidence",
                       "case_status": "needs_investigation", "confidence": 0.2},
        "affected_entities": {"order_ids": [], "item_ids": [], "seller_ids": [],
                              "payment_references": [], "shipment_ids": []},
        "claim_assessments": [],
        "root_cause_analysis": {"ranked_causes": [], "responsible_parties": []},
        "evidence_refs": [],
        "data_conflicts": [],
        "financial_resolution": {"currency": "BRL", "recommended_refund_brl": 0.0,
                                 "refund_lines": []},
        "resolution_actions": [],
    }


async def solve_case(
    case: dict[str, Any], gateway: ResilientGateway, trace: TraceWriter
) -> dict[str, Any]:
    cid = case["case_id"]
    inv = Investigation(cid, trace, gateway)
    out = _empty_output(cid)
    claim = classify_claim(case.get("customer_message", ""))
    order_ids = case.get("referenced_order_ids") or []

    def finish(issue: str, status: str, confidence: float, cited: list[str], *,
               causes: list[str], parties: list[tuple[str, str | None]],
               lines: list[tuple[str, float, str | None]] = (), actions: list[str] = (),
               verdict: str = "supported") -> dict[str, Any]:
        out["assessment"] = {"primary_issue": issue, "case_status": status,
                             "confidence": confidence}
        out["evidence_refs"] = list(dict.fromkeys(r for r in cited if r))
        out["root_cause_analysis"] = {
            "ranked_causes": [{"cause_code": c, "rank": i + 1} for i, c in enumerate(causes)],
            "responsible_parties": [{"party_type": t, "party_id": p} for t, p in parties],
        }
        refund_lines = [{"reason_code": r, "amount_brl": _money(a), "entity_id": e}
                        for r, a, e in lines]
        out["financial_resolution"]["refund_lines"] = refund_lines
        out["financial_resolution"]["recommended_refund_brl"] = _money(
            sum(line["amount_brl"] for line in refund_lines))
        out["resolution_actions"] = list(dict.fromkeys(actions))
        out["claim_assessments"] = [{"claim_id": f"CLAIM_{claim.upper()}", "verdict": verdict,
                                     "confidence": confidence,
                                     "evidence_refs": out["evidence_refs"][:30]}]
        return verifier(inv, out)

    # No order referenced: nothing can be checked.
    if not order_ids:
        return finish("insufficient_evidence", "needs_investigation", 0.2, [],
                      causes=["NO_ORDER_REFERENCED"], parties=[("unknown", None)],
                      actions=["REQUEST_ORDER_ID_FROM_CUSTOMER"], verdict="insufficient_evidence")
    order_id = order_ids[0]

    # 1. Order/Item agent ------------------------------------------------------------------
    o = await order_agent(inv, order_id)
    if not o["found"]:
        # Absence is evidence: the order does not exist in the source system.
        out["affected_entities"]["order_ids"] = []
        return finish("insufficient_evidence", "needs_investigation", 0.2, [o["order_ref"]],
                      causes=["ORDER_NOT_FOUND"], parties=[("unknown", None)],
                      actions=["REQUEST_PROOF_OF_PURCHASE", "ESCALATE_TO_MANUAL_REVIEW"],
                      verdict="insufficient_evidence")
    order = o["order"]
    status = order.get("order_status")
    ents = out["affected_entities"]
    ents["order_ids"] = [order_id]
    ents["item_ids"] = [i["item_id"] for i in o["items"]][:20]
    goods_total = o["goods_total"] if o["items"] else None

    # 2. Payment agent ---------------------------------------------------------------------
    p = await payment_agent(inv, order_id, goods_total)

    # 3. Refund agent (only meaningful for orders that should be refunded) ------------------
    r = None
    if status in ("canceled", "unavailable") or claim in ("refund", "canceled"):
        r = await refund_agent(inv, order_id, case["received_at"])

    # 4. Shipment agent (delivery questions, or delivered orders) ---------------------------
    s = None
    if status not in ("canceled", "unavailable") or claim == "delivery":
        s = await shipment_agent(inv, order_id, order, o["latest_shipping_limit"])
        if s["found"] and s["shipment"].get("shipment_id"):
            ents["shipment_ids"] = [s["shipment"]["shipment_id"]]

    base_refs = [o["order_ref"], o["items_ref"]]
    pay_refs = [p["ref"]]
    all_pay_refs = [c["payment_reference"] for c in p["captures"]][:20]

    # 5. Coordinator decision ----------------------------------------------------------------
    # 5a. Refund already in progress / failed.
    if r and r["failed"]:
        pol = await policy_agent(inv, "refund_sla", "REISSUE_FAILED_REFUND")
        ents["payment_references"] = list(dict.fromkeys(
            x["payment_reference"] for x in r["failed"] if x.get("payment_reference")))[:20]
        lines = [("REISSUE_FAILED_REFUND", x["amount"], x["refund_id"]) for x in r["failed"]]
        return finish("refund_failed", "action_required", 0.9,
                      base_refs + [r["ref"], pol["ref"]],
                      causes=["REFUND_REJECTED_BY_PAYMENT_PROVIDER"],
                      parties=[("payment_provider", None)], lines=lines,
                      actions=["REISSUE_REFUND", "NOTIFY_CUSTOMER"])
    if r and r["code"] == "REFUND_PENDING_WITHIN_SLA":
        pol = await policy_agent(inv, "refund_sla", "PENDING_WITHIN_SLA_NO_NEW_REFUND")
        ents["payment_references"] = list(dict.fromkeys(
            x["payment_reference"] for x in r["pending"] if x.get("payment_reference")))[:20]
        return finish("refund_pending", "no_action", 0.9, base_refs + [r["ref"], pol["ref"]],
                      causes=["REFUND_WITHIN_PROCESSING_SLA"], parties=[],
                      actions=["INFORM_CUSTOMER_EXPECTED_REFUND_DATE"])
    if r and r["code"] == "REFUND_PENDING_PAST_SLA":
        pol = await policy_agent(inv, "refund_sla", "PENDING_PAST_SLA_ESCALATE")
        return finish("refund_pending", "needs_investigation", 0.5,
                      base_refs + [r["ref"], pol["ref"]],
                      causes=["REFUND_PAST_PROCESSING_SLA"], parties=[("payment_provider", None)],
                      actions=["ESCALATE_TO_PAYMENT_PROVIDER"])

    # 5b. Canceled / unavailable order but money captured, no refund yet.
    if status in ("canceled", "unavailable") and p["captured_total"] > 0:
        issue = "canceled_order_paid" if status == "canceled" else "unavailable_order_paid"
        pol = await policy_agent(inv, "refund", "REFUND_FULL_CAPTURED_AMOUNT")
        ents["payment_references"] = all_pay_refs
        ents["seller_ids"] = sorted({i["seller_id"] for i in o["items"]})[:20]
        refs = base_refs + pay_refs + ([r["ref"]] if r else []) + [pol["ref"]]
        if issue == "canceled_order_paid":
            causes, parties = ["ORDER_CANCELED_AFTER_CAPTURE"], [("platform", None)]
        else:
            causes = ["ITEM_UNAVAILABLE_AFTER_CAPTURE"]
            sellers = ents["seller_ids"]
            parties = [("seller", sid) for sid in sellers] or [("seller", None)]
        return finish(issue, "action_required", 0.9, refs, causes=causes, parties=parties,
                      lines=[("FULL_REFUND_" + status.upper(), p["captured_total"], order_id)],
                      actions=["REFUND_FULL_CAPTURED_AMOUNT", "NOTIFY_CUSTOMER"])

    # 5c. Payment problems found in the captures.
    if p["finding"] == "DUPLICATE_CAPTURE":
        pol = await policy_agent(inv, "payments", "REFUND_DUPLICATE_CAPTURE")
        ents["payment_references"] = all_pay_refs
        lines = [("DUPLICATE_CAPTURE", d["payment_value"], d["payment_reference"])
                 for d in p["duplicates"]]
        return finish("duplicate_charge", "action_required", 0.92,
                      base_refs + pay_refs + [pol["ref"]],
                      causes=["DUPLICATE_CAPTURE_SAME_AUTHORIZATION"],
                      parties=[("payment_provider", None)], lines=lines,
                      actions=["REFUND_DUPLICATE_CAPTURE", "NOTIFY_CUSTOMER"])
    if p["finding"] == "OVERCHARGE":
        pol = await policy_agent(inv, "payments", "REFUND_OVERCHARGE_DIFFERENCE")
        ents["payment_references"] = all_pay_refs
        entity = all_pay_refs[0] if len(all_pay_refs) == 1 else order_id
        return finish("payment_mismatch", "action_required", 0.9,
                      base_refs + pay_refs + [pol["ref"]],
                      causes=["CAPTURED_ABOVE_ITEMS_PLUS_FREIGHT"],
                      parties=[("payment_provider", None)],
                      lines=[("OVERCHARGE_DIFFERENCE", p["overcharge"], entity)],
                      actions=["REFUND_OVERCHARGE", "NOTIFY_CUSTOMER"])

    # 5d. Delivery: late or not, judged on carrier tracking (authoritative source).
    if s and s["found"] and s["delivered"] and s["late"]:
        conflicts_out, ds_ref = [], None
        if s["conflicts"]:
            ds = await policy_agent(inv, "data_sources", "CARRIER_TRACKING_AUTHORITATIVE")
            ds_ref = ds["ref"]
            conflicts_out = [{"field": f, "sources": ["order", "shipment"],
                              "selected_source": "shipment",
                              "resolution_code": "CARRIER_TRACKING_AUTHORITATIVE"}
                             for f in s["conflicts"]][:5]
        if s["seller_handed_late"]:
            issue, cause = "late_delivery_seller", "SELLER_LATE_HANDOVER_TO_CARRIER"
            limit = o["latest_shipping_limit"] or ""
            # Sellers whose own items had a limit before the handover are responsible.
            handed = s["shipment"].get("handed_to_carrier_at") or ""
            sellers = sorted({i["seller_id"] for i in o["items"]
                              if (i.get("shipping_limit_date") or limit) < handed})
            seller_refs = await seller_lookup(inv, sellers)
            parties = [("seller", sid) for sid in sellers]
            extra = list(seller_refs.values())
            ents["seller_ids"] = sellers[:20]
        else:
            issue, cause = "late_delivery_logistics", "CARRIER_DELAY_AFTER_ONTIME_HANDOVER"
            parties = [("logistics_provider", s["shipment"].get("carrier_id"))]
            extra = []
            ents["seller_ids"] = sorted({i["seller_id"] for i in o["items"]})[:20]
        pol = await policy_agent(inv, "late_delivery", "REFUND_FREIGHT_FOR_LATE_DELIVERY")
        out["data_conflicts"] = conflicts_out
        confidence = 0.85 if conflicts_out else 0.9
        return finish(issue, "action_required", confidence,
                      base_refs + [s["ref"]] + extra + [pol["ref"]] + ([ds_ref] if ds_ref else []),
                      causes=[cause], parties=parties,
                      lines=[("LATE_DELIVERY_FREIGHT_REFUND", o["freight_total"], order_id)],
                      actions=["REFUND_FREIGHT", "NOTIFY_CUSTOMER"])

    # 5e. Several captures that add up exactly: valid split payment (payment claims only).
    if p["finding"] == "VALID_SPLIT_PAYMENT" and claim in ("payment", "unknown"):
        pol = await policy_agent(inv, "payments", "SPLIT_PAYMENT_VALID")
        ents["payment_references"] = all_pay_refs
        return finish("valid_split_payment", "no_action", 0.9,
                      base_refs + pay_refs + [pol["ref"]],
                      causes=["SPLIT_PAYMENT_SUM_MATCHES_ORDER"], parties=[],
                      actions=["EXPLAIN_SPLIT_PAYMENT_TO_CUSTOMER"], verdict="unsupported")

    # 5f. Evidence exists and contradicts the claim.
    if claim == "delivery" and s and s["found"] and s["delivered"] and not s["late"]:
        conflicts_out, extra = [], []
        if s["conflicts"]:
            ds = await policy_agent(inv, "data_sources", "CARRIER_TRACKING_AUTHORITATIVE")
            extra.append(ds["ref"])
            conflicts_out = [{"field": f, "sources": ["order", "shipment"],
                              "selected_source": "shipment",
                              "resolution_code": "CARRIER_TRACKING_AUTHORITATIVE"}
                             for f in s["conflicts"]][:5]
        pol = await policy_agent(inv, "late_delivery", "DELIVERED_ON_TIME_NO_COMPENSATION")
        out["data_conflicts"] = conflicts_out
        return finish("unsupported_claim", "no_action", 0.88,
                      base_refs + [s["ref"], pol["ref"]] + extra,
                      causes=["DELIVERED_BY_ESTIMATED_DATE"], parties=[],
                      actions=["SHARE_DELIVERY_EVIDENCE_WITH_CUSTOMER"], verdict="unsupported")
    if claim == "payment" and p["finding"] == "CAPTURES_MATCH_ORDER":
        pol = await policy_agent(inv, "payments", "CAPTURE_MATCHES_ORDER_TOTAL")
        ents["payment_references"] = all_pay_refs
        return finish("unsupported_claim", "no_action", 0.85,
                      base_refs + pay_refs + [pol["ref"]],
                      causes=["CAPTURE_MATCHES_ORDER_TOTAL"], parties=[],
                      actions=["SHARE_PAYMENT_EVIDENCE_WITH_CUSTOMER"], verdict="unsupported")

    # 5g. Nothing conclusive: do not guess.
    cited = base_refs + pay_refs + ([s["ref"]] if s else []) + ([r["ref"]] if r else [])
    return finish("insufficient_evidence", "needs_investigation", 0.3, cited,
                  causes=["EVIDENCE_INCONCLUSIVE"], parties=[("unknown", None)],
                  actions=["ESCALATE_TO_MANUAL_REVIEW"], verdict="insufficient_evidence")


# --------------------------------------------------------------------------------------------
# Verifier: no tool calls, only invariants on the draft. A failed check downgrades.
# --------------------------------------------------------------------------------------------
def verifier(inv: Investigation, out: dict[str, Any]) -> dict[str, Any]:
    problems: list[str] = []
    fin = out["financial_resolution"]
    status = out["assessment"]["case_status"]
    issue = out["assessment"]["primary_issue"]
    total = _money(sum(line["amount_brl"] for line in fin["refund_lines"]))

    if abs(total - fin["recommended_refund_brl"]) > MONEY_EPS:
        problems.append("REFUND_LINES_SUM_MISMATCH")
    if any(ref not in inv.received for ref in out["evidence_refs"]):
        problems.append("UNKNOWN_EVIDENCE_REF")
    if any(ref not in inv.consumed for ref in out["evidence_refs"]):
        problems.append("REF_NOT_CONSUMED")
    if status == "no_action" and fin["recommended_refund_brl"] > 0:
        problems.append("NO_ACTION_WITH_REFUND")
    if status == "action_required" and not out["resolution_actions"]:
        problems.append("ACTION_REQUIRED_WITHOUT_ACTION")
    if issue == "insufficient_evidence" and (fin["recommended_refund_brl"] > 0
                                             or out["assessment"]["confidence"] > 0.4):
        problems.append("INSUFFICIENT_EVIDENCE_TOO_CONFIDENT")
    if not 0 <= out["assessment"]["confidence"] <= 1:
        problems.append("CONFIDENCE_OUT_OF_RANGE")
    # A refund can never exceed what the payment source says was captured.
    captured = sum(
        p["payment_value"] for ev in inv.received.values() if ev.get("domain") == "payment"
        for p in ev["data"].get("payments", []) if p.get("status") == "captured")
    if fin["recommended_refund_brl"] > _money(captured) + MONEY_EPS:
        problems.append("REFUND_ABOVE_CAPTURED")
    if issue != "insufficient_evidence" and not out["evidence_refs"]:
        problems.append("CONCLUSION_WITHOUT_EVIDENCE")

    if problems:
        # Downgrade instead of "fixing": keep only real refs, refund nothing.
        out["assessment"] = {"primary_issue": "insufficient_evidence",
                             "case_status": "needs_investigation", "confidence": 0.2}
        out["evidence_refs"] = [r for r in out["evidence_refs"] if r in inv.consumed]
        fin["refund_lines"] = []
        fin["recommended_refund_brl"] = 0.0
        out["resolution_actions"] = ["ESCALATE_TO_MANUAL_REVIEW"]
        out["root_cause_analysis"] = {
            "ranked_causes": [{"cause_code": "VERIFIER_DOWNGRADE", "rank": 1}],
            "responsible_parties": [{"party_type": "unknown", "party_id": None}],
        }
        for claim_row in out.get("claim_assessments", []):
            claim_row.update(verdict="insufficient_evidence", confidence=0.2,
                             evidence_refs=out["evidence_refs"][:30])
    decision = "PASS" if not problems else ("DOWNGRADE_" + problems[0])[:80]
    inv.trace.emit(case_id=inv.case_id, event_type="verification_completed", actor="verifier",
                   decision_code=decision, evidence_refs=out["evidence_refs"] or None,
                   attributes={"checks_failed": len(problems)})
    return out
