"""Durable, source-grounded delivery for ordinary image pages."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Iterable
from dataclasses import replace
from io import BytesIO
from typing import TYPE_CHECKING, Any

from PIL import Image

from .errors import ApiError
from .models import JobAttemptRecord, JobItemRecord, JobRecord, utc_now
from .provider import ProviderArtifact, ProviderOutcome, ProviderResult
from .replica_fast_delivery import deliver_page
from .services import canonical_hash
from .storage import ValidatedImage

if TYPE_CHECKING:
    from .xinghe_agent import ImageEditRequest


RECEIPT_KEY = "_complete_image_delivery"
FORMATS = {
    "PNG": ("image/png", "png"),
    "JPEG": ("image/jpeg", "jpg"),
    "WEBP": ("image/webp", "webp"),
}


def backup_prompt(image: ImageEditRequest, instructions: Iterable[object]) -> str:
    """Fit a valid, source-grounded contract inside Jitu's 4,000-character limit."""
    limit = 3400  # Leave space for the correction and native-canvas instructions.
    if len(image.prompt) <= limit:
        return image.prompt
    roles = ", ".join(
        f"{i}: {source.source_role}" for i, source in enumerate(image.sources, 1)
    )
    lines = [
        f"Generate one finished ecommerce image. Target canvas: {image.size}. "
        f"Input roles: {roles}.",
        "Use original product photos for identity, silhouette, parts, colors and "
        "readable marks. Show only visible, supported features. Keep unreadable "
        "marks visual without guessing text. Style references guide layout and "
        "lighting only. Use only supplied copy or claims supported by the original "
        "photos. A format_canvas is only a frame guide.",
    ]
    remaining = limit - sum(len(line) + 1 for line in lines)
    for instruction in instructions:
        if not instruction:
            continue
        value = (
            instruction
            if isinstance(instruction, str)
            else json.dumps(instruction, ensure_ascii=False, separators=(",", ":"))
        )
        if len(value) < remaining:
            lines.append(value)
            remaining -= len(value) + 1
    return "\n".join(lines)


def original_artifact(image: ImageEditRequest) -> ProviderArtifact:
    source = next(
        (s for s in image.sources if s.source_role == "product_reference"), None
    )
    if source is None:
        raise ValueError("No authorized original product image")
    with Image.open(BytesIO(source.payload)) as raster:
        raster.load()
        width, height = raster.size
        mime, suffix = FORMATS[raster.format or ""]
    return ProviderArtifact(
        payload=source.payload,
        filename=f"original.{suffix}",
        content_type=mime,
        width=width,
        height=height,
        sha256=source.sha256,
    )


async def deliver_image(
    gateway: Any,
    image: ImageEditRequest,
    validate: Callable[[ProviderArtifact], ProviderArtifact],
    instructions: Iterable[object],
) -> ProviderResult:
    """Checkpoint each order and keep its selected native artifact under the page."""
    routes = list(gateway.fast_replica_delivery_routes()[:2])
    fallback = original_artifact(image)
    image = gateway.prepare_original_delivery(image, backup_prompt(image, instructions))
    prefix = f"{image.workspace_id}/image-delivery/{image.job_id}/{image.job_item_id}/"
    binding = canonical_hash(
        {
            "job": image.job_id,
            "item": image.job_item_id,
            "size": image.size,
            "sources": [(s.asset_id, s.sha256, s.source_role) for s in image.sources],
        }
    )

    def locked_item(session: Any) -> Any:
        job = session.get(JobRecord, image.job_id, with_for_update=True)
        item = session.get(JobItemRecord, image.job_item_id, with_for_update=True)
        attempt = session.get(JobAttemptRecord, image.attempt_id, with_for_update=True)
        now = utc_now()
        if (
            job is None
            or job.workspace_id != image.workspace_id
            or job.status != "processing"
            or job.cancel_requested_at is not None
            or item is None
            or item.workspace_id != image.workspace_id
            or item.job_id != job.id
            or item.status != "running"
            or attempt is None
            or attempt.workspace_id != image.workspace_id
            or attempt.job_id != job.id
            or attempt.job_item_id != item.id
            or attempt.status != "running"
            or attempt.provider_idempotency_key != image.idempotency_key
            or attempt.lease_expires_at is None
            or attempt.lease_expires_at.replace(tzinfo=now.tzinfo) <= now
        ):
            raise ApiError(
                409, "IMAGE_DELIVERY_SCOPE_INVALID", "生图任务已中止或被接续。"
            )
        return item

    with gateway.sessions() as session:
        item = locked_item(session)
        receipt = item.configuration.get(RECEIPT_KEY)
        # Explicit retry jobs copy some item settings. A different job or item
        # starts a new receipt and never reads another page's candidate.
        if not receipt or receipt.get("scope") != [image.job_id, image.job_item_id]:
            receipt = {
                "scope": [image.job_id, image.job_item_id],
                "binding": binding,
                "delivery": {"routes": routes, "orders": []},
                "prompt": image.prompt,
                "backup_prompt": image.backup_prompt,
            }
            item.configuration = {**item.configuration, RECEIPT_KEY: receipt}
            session.commit()
        elif receipt["binding"] != binding:
            raise ApiError(
                409, "IMAGE_DELIVERY_INPUT_CHANGED", "生图原素材或尺寸已变化。"
            )
        reused = receipt.get("state") == "returned"
        selected = receipt if reused else None

    async def save(artifact: ProviderArtifact) -> dict[str, Any]:
        data = artifact.payload
        with Image.open(BytesIO(data)) as raster:
            raster.load()
            mime, suffix = FORMATS[raster.format or ""]
            width, height = raster.size
        if (width, height, mime) != (
            artifact.width,
            artifact.height,
            artifact.content_type,
        ):
            raise ValueError("Image metadata changed before delivery")
        key = f"{prefix}{artifact.sha256}.{suffix}"
        await gateway.storage.save_validated(
            ValidatedImage(
                payload=data,
                filename=artifact.filename,
                content_type=mime,
                width=width,
                height=height,
                object_key=key,
                sha256=artifact.sha256,
            )
        )
        return {
            "object_key": key,
            "filename": artifact.filename,
            "content_type": mime,
            "width": width,
            "height": height,
            "sha256": artifact.sha256,
        }

    def checkpoint(patch: dict[str, Any]) -> None:
        with gateway.sessions() as session:
            item = locked_item(session)
            current = item.configuration[RECEIPT_KEY]
            if current["binding"] != binding or current.get("state") == "returned":
                raise ApiError(
                    409, "IMAGE_DELIVERY_SCOPE_INVALID", "生图回执已被接续。"
                )
            item.configuration = {
                **item.configuration,
                RECEIPT_KEY: {**current, **patch},
            }
            session.commit()

    if selected is None:
        image = replace(
            image, prompt=receipt["prompt"], backup_prompt=receipt["backup_prompt"]
        )
        selected = await deliver_page(
            image,
            receipt["delivery"],
            fallback,
            gateway.review_original_delivery,
            validate,
            save,
            checkpoint,
        )
    key = selected["object_key"]
    if not key.startswith(prefix):
        raise ValueError("Selected delivery is outside its authorized page")
    data = await gateway.storage.read_bytes(key)
    if hashlib.sha256(data).hexdigest() != selected["sha256"]:
        raise ValueError("Selected delivery has changed")
    usage = selected["usage"]
    return ProviderResult(
        outcome=ProviderOutcome.SUCCEEDED,
        artifact=ProviderArtifact(
            data,
            selected["filename"],
            selected["content_type"],
            selected["width"],
            selected["height"],
            selected["sha256"],
        ),
        provider_request_id=None if reused else selected["provider_request_id"],
        usage_reported=bool(usage.get("reported")),
        actual_cost_micros=0 if reused else selected["actual_cost_micros"],
        estimated_cost_micros=0 if reused else selected["estimated_cost_micros"],
        raw_usage={
            **usage,
            **({"network_requests": 0, "reused": True} if reused else {}),
        },
    )
