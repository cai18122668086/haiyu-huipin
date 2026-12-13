"""Select one deliverable per image page using a bounded set of orders."""

from collections.abc import Awaitable, Callable
from dataclasses import replace
from typing import Any

from .errors import ApiError
from .provider import ProviderArtifact, ProviderOutcome
from .provider_diagnostics import retained_request_count
from .xinghe_agent import ImageCallResult, ImageEditRequest

CORRECTION = (
    "\nCorrect material visual differences using the original product photos. "
    "Preserve the exact visible silhouette, attached parts, readable print and "
    "colors. Show only angles and product details supported by those photos. "
    "Keep the approved page purpose, copy, and canvas."
)


def _next_order(
    orders: list[dict[str, Any]], routes: list[str],
) -> tuple[str, str] | None:
    if not orders:
        return "initial", routes[0]
    last = orders[-1]
    used = {order["purpose"] for order in orders}
    if last.get("candidate"):
        if last["quality"] == "major" and "redraw" not in used:
            return "redraw", last["route"]
    elif last["can_rotate"] and "backup" not in used and len(routes) > 1:
        return "backup", routes[1]
    return None


def _cost(orders: list[dict[str, Any]], field: str) -> int | None:
    values = [order.get(field) for order in orders]
    if not all(type(value) is int for value in values):
        return None
    return sum(value for value in values if isinstance(value, int))


async def deliver_page(
    image: ImageEditRequest,
    delivery: dict[str, Any],
    fallback: ProviderArtifact,
    edit: Callable[[ImageEditRequest], Awaitable[ImageCallResult]],
    validate: Callable[[ProviderArtifact], ProviderArtifact],
    save: Callable[[ProviderArtifact], Awaitable[dict[str, Any]]],
    checkpoint: Callable[[dict[str, Any]], None],
) -> dict[str, Any]:
    orders: list[dict[str, Any]] = delivery["orders"]
    while True:
        resume = bool(orders and orders[-1]["state"] == "invoked")
        late_lookup = False
        if resume:
            order = orders[-1]
        else:
            next_order = _next_order(orders, delivery["routes"])
            if next_order is None:
                if any(row.get("candidate") for row in orders):
                    break
                # A timed-out poll is not an upstream rejection. An accepted
                # order may finish while the spare channel is running.
                late_order = next((
                    row for row in orders
                    if row.get("provider_request_id")
                    and "last_lookup" not in row
                    and row["error_code"] in {
                        "IMAGE_TASK_QUERY_UNCONFIRMED",
                        "IMAGE_RESULT_DOWNLOAD_UNCONFIRMED",
                    }
                ), None)
                if late_order is None:
                    break
                order = late_order
                late_lookup = True
            else:
                purpose, route = next_order
                order = {
                    "purpose": purpose,
                    "route": route,
                    "key": (
                        f"{image.idempotency_key}:replica-delivery:{len(orders) + 1}"
                    ),
                    "state": "invoked",
                    "correct": purpose == "redraw" or (
                        purpose == "backup"
                        and bool(orders and orders[-1]["correct"])
                    ),
                }
                orders.append(order)
                checkpoint({"delivery": delivery})
        child = replace(
            image,
            idempotency_key=order["key"],
            replica_image_route=order["route"],
            reconcile_only=resume or late_lookup,
            single_dispatch=True,
            replica_delivery_review=True,
            haiyu_native_canvas=(
                "auto" if order["route"] != delivery["routes"][0] else None
            ),
            prompt=image.prompt + (CORRECTION if order["correct"] else ""),
            backup_prompt=(
                image.backup_prompt + (CORRECTION if order["correct"] else "")
                if image.backup_prompt else None
            ),
        )
        try:
            result = await edit(child)
        except OSError:
            result = ImageCallResult(
                ProviderOutcome.OUTCOME_UNKNOWN, None, None, {}, 0, None,
                error_code="PROVIDER_TRANSPORT_FAILED",
            )
        raw = result.raw_usage or {}
        audit = raw.get("metrics", {}).get("image_fidelity", {})
        candidate = None
        format_deviation = False
        if result.artifact is not None:
            try:
                valid = validate(result.artifact)
            except ApiError:
                # Auto-sizing routes can produce a usable image off target.
                # Keep its native pixels as a reviewed candidate.
                format_deviation = True
                candidate = await save(result.artifact)
            except OSError:
                pass
            else:
                candidate = await save(valid)
        if late_lookup:
            order["last_lookup"] = "returned" if candidate else result.error_code
            if not candidate:
                order["network_requests"] += retained_request_count(raw)
                checkpoint({"delivery": delivery})
                continue
        similarity = audit.get("similarity")
        quality = (
            "major" if format_deviation
            else "accepted" if audit.get("accepted") is True
            else "major" if type(similarity) is int
            else "unverified"
        )
        order.update(
            state="completed", candidate=candidate, quality=quality,
            similarity=similarity if type(similarity) is int else 0,
            failed_checks=sorted(set(audit.get("failed_checks", ())) | (
                {"canvas"} if format_deviation else set()
            )),
            can_rotate=result.error_code != "IMAGE_CONTENT_REJECTED",
            error_code=result.error_code,
            provider_request_id=(
                result.provider_request_id or order.get("provider_request_id")
            ),
            actual_cost_micros=(
                _cost(
                    [order, {"actual_cost_micros": result.actual_cost_micros}],
                    "actual_cost_micros",
                )
                if late_lookup else result.actual_cost_micros
            ),
            estimated_cost_micros=(
                _cost(
                    [order, {"estimated_cost_micros": result.estimated_cost_micros}],
                    "estimated_cost_micros",
                )
                if late_lookup else result.estimated_cost_micros
            ),
            network_requests=retained_request_count(raw) + (
                order["network_requests"] if late_lookup else 0
            ),
            reported=result.normalized_usage.get("reported", False),
        )
        checkpoint({"delivery": delivery})
        if late_lookup:
            break

    candidates = [order for order in orders if order["candidate"]]
    grades = {"accepted": 2, "major": 1, "unverified": 0}
    best = max(
        candidates, key=lambda order: (
            grades[order["quality"]], order["similarity"], -len(order["failed_checks"]),
        ), default=None,
    )
    status = (
        "original_fallback" if best is None
        else "delivered" if best["quality"] == "accepted"
        else "fidelity_warning"
    )
    asset = best["candidate"] if best else await save(fallback)
    selected = {
        **asset,
        "state": "returned",
        "delivery_status": status,
        "provider_request_id": best["provider_request_id"] if best else None,
        "actual_cost_micros": _cost(orders, "actual_cost_micros"),
        "estimated_cost_micros": _cost(orders, "estimated_cost_micros"),
        "usage": {
            "reported": all(order["reported"] for order in orders),
            "network_requests": sum(order["network_requests"] for order in orders),
            "metrics": {
                "delivery_status": status,
                "image_fidelity": {
                    "accepted": bool(best and best["quality"] == "accepted"),
                    "similarity": best["similarity"] if best else None,
                    "failed_checks": best["failed_checks"] if best else [],
                },
            },
        },
    }
    checkpoint(selected)
    return selected
