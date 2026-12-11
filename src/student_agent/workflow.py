"""Multi-agent complaint investigation workflow for Day 24 Track 3."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from . import OUTPUT_SCHEMA_VERSION
from .resilience import ResilientGateway, ToolOutcome
from .trace import TraceWriter


def _parse_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    return dt.replace(tzinfo=None) if dt.tzinfo is not None else dt


def _round_brl(amount: float) -> float:
    return round(float(amount) + 1e-9, 2)


def _classify_claim(message: str) -> str:
    msg = message.lower()
    dup_keys = (
        "double charge",
        "charged twice",
        "same charge twice",
        "more than one charge",
        "several payments",
    )
    if any(k in msg for k in dup_keys):
        return "duplicate_or_split"
    if any(k in msg for k in ("charged more", "does not match")):
        return "payment_mismatch"
    if "something is wrong with the payment" in msg:
        return "payment_general"
    if any(k in msg for k in ("out of stock", "unavailable")):
        return "unavailable"
    if "canceled" in msg and "refund" in msg:
        return "canceled_refund"
    if "canceled" in msg:
        return "canceled"
    if any(k in msg for k in ("late", "promised date", "compensation")):
        return "late_delivery"
    if any(k in msg for k in ("never received", "never heard back")):
        return "non_delivery_or_status"
    return "general"


@dataclass
class CaseContext:
    case: dict[str, Any]
    gateway: ResilientGateway
    trace: TraceWriter
    case_id: str
    order_id: str | None
    evidence_refs: list[str] = field(default_factory=list)
    consumed_refs: set[str] = field(default_factory=set)
    valid_entities: dict[str, set[str]] = field(
        default_factory=lambda: {
            "order_ids": set(),
            "item_ids": set(),
            "seller_ids": set(),
            "payment_references": set(),
            "shipment_ids": set(),
        }
    )

    def assign(self, target: str, decision_code: str) -> None:
        self.trace.emit(
            case_id=self.case_id,
            event_type="task_assigned",
            actor="coordinator",
            target=target,
            decision_code=decision_code,
        )

    def handoff(self, actor: str, decision_code: str) -> None:
        self.trace.emit(
            case_id=self.case_id,
            event_type="handoff",
            actor=actor,
            target="coordinator",
            decision_code=decision_code,
        )

    def consume(self, actor: str, tool_name: str, evidence: dict[str, Any]) -> dict[str, Any]:
        ref = evidence["evidence_ref"]
        if ref not in self.evidence_refs:
            self.evidence_refs.append(ref)
        if ref not in self.consumed_refs:
            self.consumed_refs.add(ref)
            self.trace.emit(
                case_id=self.case_id,
                event_type="tool_result_consumed",
                actor=actor,
                tool_name=tool_name,
                evidence_refs=[ref],
            )
        return evidence["data"]

    async def try_tool(
        self, actor: str, tool_name: str, **kwargs: str
    ) -> tuple[ToolOutcome, dict[str, Any] | None]:
        outcome = await self.gateway.try_call(tool_name, case_id=self.case_id, **kwargs)
        if outcome.ok and outcome.evidence is not None:
            data = self.consume(actor, tool_name, outcome.evidence)
            return outcome, data
        return outcome, None


async def _run_order_agent(
    ctx: CaseContext,
) -> tuple[dict[str, Any] | None, list[dict[str, Any]] | None, str | None]:
    """Fetch order and order items; record valid entities."""
    ctx.assign("order-agent", "LOOKUP_ORDER")
    if not ctx.order_id:
        ctx.handoff("order-agent", "NO_ORDER_ID")
        return None, None, "NO_ORDER_ID"

    outcome, order_data = await ctx.try_tool("order-agent", "get_order", order_id=ctx.order_id)
    if not outcome.ok or order_data is None:
        ctx.handoff("order-agent", f"ORDER_TOOL_ERROR_{outcome.error_kind}")
        return None, None, f"TOOL_{outcome.error_kind}"

    if not order_data.get("found", True):
        ctx.handoff("order-agent", "ORDER_NOT_FOUND")
        return order_data, None, "ORDER_NOT_FOUND"

    ctx.valid_entities["order_ids"].add(order_data["order_id"])

    items_outcome, items_data = await ctx.try_tool(
        "order-agent", "get_order_items", order_id=ctx.order_id
    )
    items: list[dict[str, Any]] = []
    if items_outcome.ok and items_data is not None:
        items = items_data.get("items") or []
        for item in items:
            if item.get("item_id"):
                ctx.valid_entities["item_ids"].add(item["item_id"])
            if item.get("seller_id"):
                ctx.valid_entities["seller_ids"].add(item["seller_id"])
    ctx.handoff("order-agent", "ORDER_FOUND" if items else "ORDER_FOUND_NO_ITEMS")
    return order_data, items, None


async def _run_refund_agent(ctx: CaseContext) -> list[dict[str, Any]] | None:
    ctx.assign("refund-agent", "CHECK_REFUNDS")
    outcome, data = await ctx.try_tool("refund-agent", "get_refunds", order_id=ctx.order_id or "")
    if not outcome.ok or data is None:
        ctx.handoff("refund-agent", "REFUND_TOOL_ERROR")
        return None
    refunds = data.get("refunds") or []
    for rf in refunds:
        if rf.get("payment_reference"):
            ctx.valid_entities["payment_references"].add(rf["payment_reference"])
    ctx.handoff("refund-agent", "REFUND_FOUND" if refunds else "NO_REFUND_RECORD")
    return refunds


async def _run_payment_agent(ctx: CaseContext) -> list[dict[str, Any]] | None:
    ctx.assign("payment-agent", "CHECK_PAYMENTS")
    outcome, data = await ctx.try_tool("payment-agent", "get_payments", order_id=ctx.order_id or "")
    if not outcome.ok or data is None:
        ctx.handoff("payment-agent", "PAYMENT_TOOL_ERROR")
        return None
    payments = data.get("payments") or []
    for p in payments:
        if p.get("payment_reference"):
            ctx.valid_entities["payment_references"].add(p["payment_reference"])
    ctx.handoff("payment-agent", "PAYMENTS_FOUND" if payments else "NO_PAYMENTS")
    return payments


async def _run_shipment_agent(ctx: CaseContext) -> dict[str, Any] | None:
    ctx.assign("shipment-agent", "CHECK_SHIPMENT")
    outcome, data = await ctx.try_tool(
        "shipment-agent", "get_shipment", order_id=ctx.order_id or ""
    )
    if not outcome.ok or data is None:
        ctx.handoff("shipment-agent", "SHIPMENT_TOOL_ERROR")
        return None
    if not data.get("found", True):
        ctx.handoff("shipment-agent", "SHIPMENT_NOT_FOUND")
        return data
    if data.get("shipment_id"):
        ctx.valid_entities["shipment_ids"].add(data["shipment_id"])
    ctx.handoff("shipment-agent", "SHIPMENT_FOUND")
    return data


async def _run_policy_agent(ctx: CaseContext, topics: list[str]) -> dict[str, dict[str, Any]]:
    ctx.assign("policy-agent", "CONSULT_POLICY")
    policies: dict[str, dict[str, Any]] = {}
    for topic in dict.fromkeys(topics):
        outcome, data = await ctx.try_tool("policy-agent", "get_policy", topic=topic)
        if outcome.ok and data is not None and outcome.evidence is not None:
            policies[topic] = data
            ctx.trace.emit(
                case_id=ctx.case_id,
                event_type="policy_decided",
                actor="policy-agent",
                decision_code=f"POLICY_{topic.upper()}",
                evidence_refs=[outcome.evidence["evidence_ref"]],
            )
    ctx.handoff("policy-agent", "POLICY_CONSULTED")
    return policies


def _detect_shipment_conflicts(
    order_data: dict[str, Any], shipment_data: dict[str, Any] | None
) -> list[dict[str, Any]]:
    if not shipment_data or not shipment_data.get("found", True):
        return []
    conflicts: list[dict[str, Any]] = []
    ord_deliv = order_data.get("order_delivered_customer_date")
    shp_deliv = shipment_data.get("delivered_at")
    if ord_deliv and shp_deliv and ord_deliv != shp_deliv:
        conflicts.append(
            {
                "field": "delivered_at",
                "sources": ["order_record", "carrier_tracking"],
                "selected_source": "carrier_tracking",
                "resolution_code": "PREFER_CARRIER_TRACKING",
            }
        )
    ord_est = order_data.get("order_estimated_delivery_date")
    shp_est = shipment_data.get("estimated_delivery_date")
    if ord_est and shp_est and ord_est != shp_est:
        conflicts.append(
            {
                "field": "estimated_delivery_date",
                "sources": ["order_record", "carrier_tracking"],
                "selected_source": "carrier_tracking",
                "resolution_code": "PREFER_CARRIER_TRACKING",
            }
        )
    return conflicts


def _analyze_payments(
    payments: list[dict[str, Any]], items: list[dict[str, Any]]
) -> tuple[str | None, float, list[dict[str, Any]]]:
    """Return (issue, refund_amount, refund_lines)."""
    captured = [p for p in payments if p.get("status", "captured") == "captured"]
    total_captured = _round_brl(sum(float(p.get("payment_value", 0.0)) for p in captured))
    expected_total = _round_brl(
        sum(float(i.get("price", 0.0)) + float(i.get("freight_value", 0.0)) for i in items)
    )

    seen_auth_amt: dict[tuple[str | None, float], dict[str, Any]] = {}
    duplicates: list[dict[str, Any]] = []
    for p in captured:
        key = (p.get("authorization_id"), _round_brl(float(p.get("payment_value", 0.0))))
        if key[0] is not None and key in seen_auth_amt:
            duplicates.append(p)
        else:
            seen_auth_amt[key] = p

    if duplicates:
        lines = [
            {
                "reason_code": "DUPLICATE_CAPTURE",
                "amount_brl": _round_brl(float(d["payment_value"])),
                "entity_id": d["payment_reference"],
            }
            for d in duplicates
        ]
        total_dup = _round_brl(sum(line["amount_brl"] for line in lines))
        return "duplicate_charge", total_dup, lines

    if items and total_captured > expected_total + 0.01:
        diff = _round_brl(total_captured - expected_total)
        target_ref = captured[-1]["payment_reference"] if captured else None
        lines = [
            {
                "reason_code": "PAYMENT_OVERCHARGE",
                "amount_brl": diff,
                "entity_id": target_ref,
            }
        ]
        return "payment_mismatch", diff, lines

    if len(captured) > 1 and items and abs(total_captured - expected_total) <= 0.01:
        return "valid_split_payment", 0.0, []

    return None, 0.0, []


def _build_output(
    ctx: CaseContext,
    *,
    primary_issue: str,
    case_status: str,
    confidence: float,
    cause_code: str,
    party_type: str,
    party_id: str | None = None,
    items: list[dict[str, Any]] | None = None,
    payment_refs: list[str] | None = None,
    shipment_ids: list[str] | None = None,
    refund_brl: float = 0.0,
    refund_lines: list[dict[str, Any]] | None = None,
    actions: list[str] | None = None,
    conflicts: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    item_list = items or []
    clean_cause = re.sub(r"[^A-Z0-9_]+", "_", cause_code.upper()).strip("_") or "UNKNOWN"
    return {
        "schema_version": OUTPUT_SCHEMA_VERSION,
        "case_id": ctx.case_id,
        "assessment": {
            "primary_issue": primary_issue,
            "case_status": case_status,
            "confidence": confidence,
        },
        "affected_entities": {
            "order_ids": [ctx.order_id] if ctx.order_id else [],
            "item_ids": [i["item_id"] for i in item_list if i.get("item_id")],
            "seller_ids": [i["seller_id"] for i in item_list if i.get("seller_id")],
            "payment_references": payment_refs or [],
            "shipment_ids": shipment_ids or [],
        },
        "root_cause_analysis": {
            "ranked_causes": [{"cause_code": clean_cause[:80], "rank": 1}],
            "responsible_parties": [{"party_type": party_type, "party_id": party_id}],
        },
        "evidence_refs": list(ctx.evidence_refs),
        "data_conflicts": conflicts or [],
        "financial_resolution": {
            "currency": "BRL",
            "recommended_refund_brl": _round_brl(refund_brl),
            "refund_lines": refund_lines or [],
        },
        "resolution_actions": actions or [],
    }


def _verify_output(ctx: CaseContext, draft: dict[str, Any]) -> dict[str, Any]:
    """Verify invariants and emit verification_completed."""
    reasons: list[str] = []

    valid_refs = [
        r for r in dict.fromkeys(draft.get("evidence_refs", [])) if r in ctx.consumed_refs
    ]
    if not valid_refs and ctx.evidence_refs:
        valid_refs = [r for r in ctx.evidence_refs if r in ctx.consumed_refs]
    draft["evidence_refs"] = valid_refs[:30]

    entities = draft["affected_entities"]
    for k in ("order_ids", "item_ids", "seller_ids", "payment_references", "shipment_ids"):
        entities[k] = sorted(set(entities.get(k, [])) & ctx.valid_entities[k])[:20]

    fin = draft["financial_resolution"]
    lines = fin.get("refund_lines") or []
    line_sum = _round_brl(sum(float(line["amount_brl"]) for line in lines))
    rec_refund = _round_brl(float(fin.get("recommended_refund_brl", 0.0)))
    if abs(line_sum - rec_refund) > 0.01:
        reasons.append("REFUND_SUM_MISMATCH")
        fin["recommended_refund_brl"] = line_sum

    assess = draft["assessment"]
    if assess["primary_issue"] == "insufficient_evidence":
        assess["case_status"] = "needs_investigation"
        assess["confidence"] = min(float(assess["confidence"]), 0.25)
        fin["recommended_refund_brl"] = 0.0
        fin["refund_lines"] = []
        if not draft["resolution_actions"]:
            draft["resolution_actions"] = ["ESCALATE_TO_MANUAL_REVIEW"]

    if assess["case_status"] == "no_action" and (
        fin["recommended_refund_brl"] > 0 or fin["refund_lines"]
    ):
        reasons.append("NO_ACTION_WITH_REFUND")
        fin["recommended_refund_brl"] = 0.0
        fin["refund_lines"] = []

    if assess["case_status"] == "action_required" and not draft["resolution_actions"]:
        reasons.append("ACTION_REQUIRED_WITHOUT_ACTIONS")
        draft["resolution_actions"] = ["ISSUE_REFUND"]

    assess["confidence"] = round(max(0.0, min(1.0, float(assess["confidence"]))), 2)

    decision_code = "PASS" if not reasons else "DOWNGRADED_" + "_".join(reasons)
    ctx.trace.emit(
        case_id=ctx.case_id,
        event_type="verification_completed",
        actor="verifier",
        decision_code=decision_code[:80],
        evidence_refs=draft["evidence_refs"][:20],
    )
    return draft


def _insufficient(ctx: CaseContext, reason: str) -> dict[str, Any]:
    return _build_output(
        ctx,
        primary_issue="insufficient_evidence",
        case_status="needs_investigation",
        confidence=0.2,
        cause_code=reason,
        party_type="unknown",
        actions=["ESCALATE_TO_MANUAL_REVIEW"],
    )


async def solve_case(
    case: dict[str, Any], gateway: ResilientGateway, trace: TraceWriter
) -> dict[str, Any]:
    """Multi-agent coordinator + specialist agents + verifier."""
    cid = case["case_id"]
    order_id = case["referenced_order_ids"][0] if case.get("referenced_order_ids") else None
    claim_intent = _classify_claim(case.get("customer_message", ""))
    ctx = CaseContext(case=case, gateway=gateway, trace=trace, case_id=cid, order_id=order_id)

    # 1. Order/Item Agent
    order_data, items, order_err = await _run_order_agent(ctx)
    if order_err or order_data is None:
        return _verify_output(ctx, _insufficient(ctx, order_err or "ORDER_NOT_FOUND"))

    items = items or []
    order_status = str(order_data.get("order_status", "")).lower()

    # 2. Check refunds if order is canceled/unavailable or customer mentions refund/status
    refunds: list[dict[str, Any]] | None = None
    if order_status in {"canceled", "unavailable"} or claim_intent in {
        "canceled_refund",
        "canceled",
        "unavailable",
        "non_delivery_or_status",
    }:
        refunds = await _run_refund_agent(ctx)

    if refunds:
        rf = refunds[0]
        rf_status = str(rf.get("status", "")).lower()
        await _run_policy_agent(ctx, ["refund_sla"])
        pay_refs = [rf["payment_reference"]] if rf.get("payment_reference") else []
        if rf_status == "failed":
            amt = _round_brl(float(rf.get("amount", 0.0)))
            draft = _build_output(
                ctx,
                primary_issue="refund_failed",
                case_status="action_required",
                confidence=0.95,
                cause_code="REFUND_FAILED_AT_PROVIDER",
                party_type="payment_provider",
                items=items,
                payment_refs=pay_refs,
                refund_brl=amt,
                refund_lines=[
                    {
                        "reason_code": "REFUND_FAILED_REISSUE",
                        "amount_brl": amt,
                        "entity_id": rf.get("refund_id") or order_id,
                    }
                ],
                actions=["REISSUE_REFUND", "NOTIFY_CUSTOMER"],
            )
            return _verify_output(ctx, draft)

        if rf_status == "pending":
            draft = _build_output(
                ctx,
                primary_issue="refund_pending",
                case_status="no_action",
                confidence=0.94,
                cause_code="REFUND_PENDING_WITHIN_SLA",
                party_type="payment_provider",
                items=items,
                payment_refs=pay_refs,
                actions=["INFORM_CUSTOMER_EXPECTED_DATE"],
            )
            return _verify_output(ctx, draft)

    # 3. Canceled / Unavailable order with no refund record -> check payments
    if order_status in {"canceled", "unavailable"}:
        payments = await _run_payment_agent(ctx)
        await _run_policy_agent(ctx, ["refund"])
        if payments is None:
            return _verify_output(ctx, _insufficient(ctx, "PAYMENT_UNREACHABLE"))
        captured = [p for p in payments if p.get("status", "captured") == "captured"]
        total_captured = _round_brl(sum(float(p.get("payment_value", 0.0)) for p in captured))
        if total_captured > 0:
            issue = (
                "canceled_order_paid"
                if order_status == "canceled"
                else "unavailable_order_paid"
            )
            party_type = "platform" if (order_status == "canceled" or not items) else "seller"
            party_id = None if party_type == "platform" else items[0].get("seller_id")
            pay_refs = [p["payment_reference"] for p in captured if p.get("payment_reference")]
            draft = _build_output(
                ctx,
                primary_issue=issue,
                case_status="action_required",
                confidence=0.95,
                cause_code=issue.upper(),
                party_type=party_type,
                party_id=party_id,
                items=items,
                payment_refs=pay_refs,
                refund_brl=total_captured,
                refund_lines=[
                    {
                        "reason_code": issue.upper(),
                        "amount_brl": total_captured,
                        "entity_id": order_id,
                    }
                ],
                actions=["ISSUE_FULL_REFUND", "NOTIFY_CUSTOMER"],
            )
            return _verify_output(ctx, draft)

        draft = _build_output(
            ctx,
            primary_issue="unsupported_claim",
            case_status="no_action",
            confidence=0.9,
            cause_code="NO_CAPTURED_PAYMENT",
            party_type="customer",
            items=items,
            actions=["CLOSE_NO_ACTION"],
        )
        return _verify_output(ctx, draft)

    # 4. Payment-related claims
    if claim_intent in {"duplicate_or_split", "payment_mismatch", "payment_general"}:
        payments = await _run_payment_agent(ctx)
        await _run_policy_agent(ctx, ["payments"])
        if payments is None:
            return _verify_output(ctx, _insufficient(ctx, "PAYMENT_UNREACHABLE"))
        pay_issue, refund_amt, refund_lines = _analyze_payments(payments, items)
        captured_refs = [p["payment_reference"] for p in payments if p.get("payment_reference")]

        if pay_issue in {"duplicate_charge", "payment_mismatch"}:
            cause = (
                "DUPLICATE_CAPTURE"
                if pay_issue == "duplicate_charge"
                else "CAPTURED_EXCEEDS_ORDER_TOTAL"
            )
            action = (
                "REFUND_DUPLICATE_CAPTURE"
                if pay_issue == "duplicate_charge"
                else "REFUND_OVERCHARGE"
            )
            draft = _build_output(
                ctx,
                primary_issue=pay_issue,
                case_status="action_required",
                confidence=0.95,
                cause_code=cause,
                party_type="payment_provider",
                items=items,
                payment_refs=captured_refs,
                refund_brl=refund_amt,
                refund_lines=refund_lines,
                actions=[action, "NOTIFY_CUSTOMER"],
            )
            return _verify_output(ctx, draft)

        if pay_issue == "valid_split_payment":
            draft = _build_output(
                ctx,
                primary_issue="valid_split_payment",
                case_status="no_action",
                confidence=0.95,
                cause_code="VALID_SPLIT_PAYMENT",
                party_type="customer",
                items=items,
                payment_refs=captured_refs,
                actions=["EXPLAIN_SPLIT_PAYMENT"],
            )
            return _verify_output(ctx, draft)

        draft = _build_output(
            ctx,
            primary_issue="unsupported_claim",
            case_status="no_action",
            confidence=0.9,
            cause_code="PAYMENT_MATCHES_ORDER_TOTAL",
            party_type="customer",
            items=items,
            payment_refs=captured_refs,
            actions=["EXPLAIN_NO_OVERCHARGE"],
        )
        return _verify_output(ctx, draft)

    # 5. Shipment / Late Delivery / General status investigation
    shipment_data = await _run_shipment_agent(ctx)
    conflicts = _detect_shipment_conflicts(order_data, shipment_data)
    topics = ["late_delivery", "data_sources"] if conflicts else ["late_delivery"]
    await _run_policy_agent(ctx, topics)

    if shipment_data is None or not shipment_data.get("found", True):
        return _verify_output(ctx, _insufficient(ctx, "SHIPMENT_NOT_FOUND"))

    shp_id = shipment_data.get("shipment_id")
    shp_ids = [shp_id] if shp_id else []
    deliv_str = shipment_data.get("delivered_at") or order_data.get("order_delivered_customer_date")
    est_str = shipment_data.get("estimated_delivery_date") or order_data.get(
        "order_estimated_delivery_date"
    )
    deliv_dt = _parse_dt(deliv_str)
    est_dt = _parse_dt(est_str)

    if deliv_dt is None or est_dt is None:
        return _verify_output(ctx, _insufficient(ctx, "MISSING_DELIVERY_DATES"))

    if deliv_dt.date() <= est_dt.date():
        draft = _build_output(
            ctx,
            primary_issue="unsupported_claim",
            case_status="no_action",
            confidence=0.93,
            cause_code="DELIVERED_ON_OR_BEFORE_ESTIMATE",
            party_type="customer",
            items=items,
            shipment_ids=shp_ids,
            conflicts=conflicts,
            actions=["EXPLAIN_DELIVERED_ON_TIME"],
        )
        return _verify_output(ctx, draft)

    handed_dt = _parse_dt(
        shipment_data.get("handed_to_carrier_at") or order_data.get("order_delivered_carrier_date")
    )
    limit_dts = [
        _parse_dt(i.get("shipping_limit_date"))
        for i in items
        if i.get("shipping_limit_date")
    ]
    if not limit_dts and shipment_data.get("shipping_limit_date"):
        limit_dts = [_parse_dt(shipment_data.get("shipping_limit_date"))]
    valid_limits = [d for d in limit_dts if d is not None]
    max_limit = max(valid_limits) if valid_limits else None
    freight_total = _round_brl(sum(float(i.get("freight_value", 0.0)) for i in items))

    if handed_dt is not None and max_limit is not None and handed_dt > max_limit:
        issue = "late_delivery_seller"
        party_type = "seller"
        party_id = items[0]["seller_id"] if items else None
        cause_code = "SELLER_HANDED_OVER_LATE"
    else:
        issue = "late_delivery_logistics"
        party_type = "logistics_provider"
        party_id = shipment_data.get("carrier_id")
        cause_code = "CARRIER_TRANSIT_DELAY"

    draft = _build_output(
        ctx,
        primary_issue=issue,
        case_status="action_required" if freight_total > 0 else "no_action",
        confidence=0.9 if not conflicts else 0.85,
        cause_code=cause_code,
        party_type=party_type,
        party_id=party_id,
        items=items,
        shipment_ids=shp_ids,
        refund_brl=freight_total,
        refund_lines=(
            [
                {
                    "reason_code": "LATE_DELIVERY_FREIGHT_REFUND",
                    "amount_brl": freight_total,
                    "entity_id": order_id,
                }
            ]
            if freight_total > 0
            else []
        ),
        conflicts=conflicts,
        actions=["REFUND_FREIGHT", "NOTIFY_CUSTOMER"]
        if freight_total > 0
        else ["APOLOGIZE_TO_CUSTOMER"],
    )
    return _verify_output(ctx, draft)
