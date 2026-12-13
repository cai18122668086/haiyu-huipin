"""Bounded parallel fast-suite images with durable pre-dispatch receipts."""

from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import replace
from io import BytesIO
from typing import Any, cast

from PIL import Image

from .errors import ApiError
from .models import (
    JobAttemptRecord,
    JobItemRecord,
    JobRecord,
    ReplicaDocumentRecord,
    utc_now,
)
from .new_detail_skill_provider import BundledSkillManifestValidator
from .provider import ProviderArtifact, ProviderOutcome, ProviderRequest, ProviderResult
from .provider_diagnostics import retained_metrics, retained_request_count, safe_text
from .replica_exact_contracts import canonical_hash
from .replica_fast import (
    SKILLS,
    VERSION,
    crop_source,
    image_prompt,
    selected,
    source_binding,
)
from .services import get_ready_assets
from .storage import ValidatedImage, _display_size
from .xinghe_agent import ImageCallResult, ImageEditRequest, SourceImage, XingheGateway

logger = logging.getLogger(__name__)


class FastReplicaProvider:
    def __init__(
        self, session_factory: Any, gateway: XingheGateway, storage: Any
    ) -> None:
        self.session_factory, self.gateway, self.storage = (
            session_factory,
            gateway,
            storage,
        )
        self.name = getattr(gateway, "provider_name", "fast-replica")
        self.model = getattr(gateway, "image_model", "none")
        self.pricing_version = getattr(gateway, "pricing_version", VERSION)

    def _load(
        self, request: ProviderRequest
    ) -> tuple[str, dict[str, Any], dict[str, Any], dict[str, Any]]:
        with self.session_factory() as session:
            job = session.get(JobRecord, request.job_id)
            item = session.get(JobItemRecord, request.job_item_id)
            attempt = session.get(JobAttemptRecord, request.attempt_id)
            if (
                job is None
                or item is None
                or attempt is None
                or request.operation != "reference_remix"
                or job.workspace_id != request.workspace_id
                or item.workspace_id != request.workspace_id
                or item.job_id != job.id
                or attempt.job_id != job.id
                or attempt.job_item_id != item.id
                or attempt.workspace_id != request.workspace_id
                or attempt.status != "running"
                or attempt.provider_idempotency_key != request.idempotency_key
                or job.status != "processing"
            ):
                raise ApiError(
                    409,
                    "FAST_REPLICA_SCOPE_INVALID",
                    "快速复刻任务归属或执行状态无效。",
                )
            document_id = job.configuration.get("replica_session_id")
            row = (
                session.get(ReplicaDocumentRecord, document_id) if document_id else None
            )
            settings = job.configuration.get("settings", {})
            if (
                row is None
                or row.workspace_id != request.workspace_id
                or job.id not in row.payload.get("job_ids", [])
                or not selected(row.payload)
                or settings.get("reference_skill") not in SKILLS.values()
            ):
                raise ApiError(
                    409, "FAST_REPLICA_SCOPE_INVALID", "快速方案不属于当前任务。"
                )
            plan = row.payload.get("_fast_plan", {})
            if (
                plan.get("version") != VERSION
                or plan.get("document_id") != row.id
                or plan.get("workspace_id") != request.workspace_id
                or canonical_hash(plan) != row.payload.get("plan_hash")
                or settings.get("replica_plan_hash") != row.payload.get("plan_hash")
                or settings.get("reference_skill") != plan.get("skill_id")
                or settings.get("replication_method") != plan.get("replication_method")
                or SKILLS.get(plan.get("replication_method")) != plan.get("skill_id")
                or settings.get("image_count") != len(plan.get("units", []))
            ):
                raise ApiError(
                    409,
                    "FAST_REPLICA_PLAN_CHANGED",
                    "快速方案绑定发生变化，请新建复刻。",
                )
            if (
                BundledSkillManifestValidator().validate(plan["skill_id"])
                != plan["skill_content_hash"]
            ):
                raise ApiError(
                    409, "REPLICA_SKILL_CHANGED", "快速 Skill 版本已变化，请重新分析。"
                )
            if not 0 <= item.ordinal < len(plan["units"]):
                raise ApiError(409, "FAST_REPLICA_SCOPE_INVALID", "快速方案屏号无效。")
            ids = list(plan["product_asset_ids"]) + [
                u["reference"]["asset_id"] for u in plan["units"]
            ]
            assets = get_ready_assets(
                session, request.workspace_id, list(dict.fromkeys(ids))
            )
            records = {
                key: (
                    a.original_filename,
                    a.content_type,
                    a.sha256,
                    a.object_key,
                    a.width,
                    a.height,
                )
                for key, a in assets.items()
            }
            values = {
                "product_asset_ids": plan["product_asset_ids"],
                "references": row.payload["references"],
            }
            if source_binding(values, records) != plan["source_bindings"]:
                raise ApiError(
                    409, "FAST_REPLICA_SOURCE_CHANGED", "快速方案的原始素材已变化。"
                )
            return row.id, plan, plan["units"][item.ordinal], records

    def _claim(
        self,
        document_id: str,
        plan: dict[str, Any],
        unit: dict[str, Any],
        request: ProviderRequest,
        *,
        skip_rejected_cache: bool = False,
        delivery_routes: tuple[str, ...] = (),
    ) -> dict[str, Any]:
        with self.session_factory() as session:
            job = session.get(JobRecord, request.job_id, with_for_update=True)
            attempt = session.get(JobAttemptRecord, request.attempt_id)
            if (
                job is None
                or job.status != "processing"
                or attempt is None
                or attempt.status != "running"
                or attempt.job_id != job.id
                or job.workspace_id != request.workspace_id
            ):
                raise ApiError(409, "FAST_REPLICA_SCOPE_INVALID", "任务已中止。")
            row = session.get(ReplicaDocumentRecord, document_id, with_for_update=True)
            if row.workspace_id != request.workspace_id or row.payload.get(
                "plan_hash"
            ) != canonical_hash(plan):
                raise ApiError(409, "FAST_REPLICA_PLAN_CHANGED", "快速方案已变化。")
            receipts = dict(row.payload.get("_fast_invocations", {}))
            old = receipts.get(unit["id"], {})
            if old and old.get("plan_hash") != canonical_hash(plan):
                raise ApiError(
                    409, "FAST_REPLICA_PLAN_CHANGED", "已有图片不属于当前方案。"
                )
            explicit_free_restart = (
                job.configuration.get("_free_replica_restart_from")
                == job.retry_of_job_id
                == old.get("job_id")
                and job.retry_of_job_id is not None
                and row.payload.get("use_welcome_trial") is True
            )
            restart_original = (
                explicit_free_restart
                and old.get("delivery_status") == "original_fallback"
            )
            if (old.get("state") == "returned" and not restart_original) or (
                old.get("state") == "rejected"
                and old.get("object_key")
                and not skip_rejected_cache
            ):
                prefix = (
                    f"{request.workspace_id}/replica-fast/{document_id}/{unit['id']}/"
                )
                if not old.get("object_key", "").startswith(prefix):
                    raise ApiError(
                        409, "FAST_REPLICA_SCOPE_INVALID", "已有图片归属无效。"
                    )
                return old
            original = None
            previous_id = old.get("attempt_id")
            origin_id = old.get("original_attempt_id") or previous_id
            if (
                old.get("state") in {"invoked", "unknown"}
                and old.get("job_id") == job.id
                and isinstance(previous_id, str)
                and isinstance(origin_id, str)
            ):
                previous = session.get(JobAttemptRecord, previous_id)
                original = session.get(JobAttemptRecord, origin_id)
                if (
                    previous is None or original is None
                    or previous.status != "outcome_unknown"
                    or original.status != "outcome_unknown"
                    or previous.attempt_no >= attempt.attempt_no
                    or original.attempt_no > previous.attempt_no
                    or any(
                        (row.workspace_id, row.job_id, row.job_item_id, row.operation)
                        != (
                            request.workspace_id, request.job_id,
                            request.job_item_id, request.operation,
                        )
                        for row in (previous, original)
                    )
                ):
                    original = None
            if (
                old
                and original is None
                and not explicit_free_restart
                and (
                    old.get("state") != "rejected"
                    or old.get("job_id") == request.job_id
                )
            ):
                raise ApiError(
                    409,
                    "PROVIDER_OUTCOME_UNKNOWN",
                    "原生图结果尚未核实，已停止重复提交。",
                )
            delivery = (
                old.get("delivery") if original is not None
                else {"routes": list(delivery_routes[:2]), "orders": []}
                if delivery_routes else None
            )
            receipts[unit["id"]] = {
                "state": "invoked",
                "job_id": request.job_id,
                "attempt_id": request.attempt_id,
                "plan_hash": canonical_hash(plan),
                **({"previous_invocation": old} if explicit_free_restart else {}),
                **(
                    {"original_attempt_id": original.id} if original is not None else {}
                ),
                **({"delivery": delivery} if delivery is not None else {}),
            }
            row.payload = {**row.payload, "_fast_invocations": receipts}
            row.updated_at = utc_now()
            session.commit()
            return {
                **(
                    {"recovery_idempotency_key": original.provider_idempotency_key}
                    if original is not None else {}
                ),
                **({"delivery": delivery} if delivery is not None else {}),
            }

    def _finish(
        self,
        document_id: str,
        unit: dict[str, Any],
        request: ProviderRequest,
        receipt: dict[str, Any],
    ) -> None:
        with self.session_factory() as session:
            row = session.get(ReplicaDocumentRecord, document_id, with_for_update=True)
            receipts = dict(row.payload.get("_fast_invocations", {}))
            old = receipts.get(unit["id"], {})
            if (
                old.get("attempt_id") != request.attempt_id
                or old.get("state") != "invoked"
            ):
                raise ApiError(409, "FAST_REPLICA_SCOPE_INVALID", "生图回执已被接续。")
            receipts[unit["id"]] = {**old, **receipt}
            row.payload = {**row.payload, "_fast_invocations": receipts}
            row.updated_at = utc_now()
            session.commit()

    @staticmethod
    def _artifact(data: bytes, canvas: list[int]) -> ProviderArtifact:
        with Image.open(BytesIO(data)) as image:
            image.load()
            w, h = _display_size(image)
            fmt = image.format
        if (
            fmt not in {"PNG", "JPEG", "WEBP"}
            or not (min(w, h) >= 1024 or (min(w, h) >= 768 and w * h >= 1_500_000))
            or abs((w / h) / (canvas[0] / canvas[1]) - 1) > 0.01
        ):
            raise ApiError(
                502,
                "FAST_REPLICA_CANVAS_INVALID",
                "原始图片画幅未达要求，已保留结果，可重试该屏。",
            )
        suffix, content_type = {
            "PNG": ("png", "image/png"),
            "JPEG": ("jpg", "image/jpeg"),
            "WEBP": ("webp", "image/webp"),
        }[fmt]
        return ProviderArtifact(
            payload=data,
            filename="replica-fast." + suffix,
            content_type=content_type,
            width=w,
            height=h,
            sha256=hashlib.sha256(data).hexdigest(),
        )

    async def execute(self, request: ProviderRequest) -> ProviderResult:
        result = await self._execute(request)
        # The shared router defaults to its mock delegate when identity is absent.
        # Carry this branch's identity so real artifacts are stored and linked.
        return replace(
            result,
            provider_name=self.name,
            model_name=self.model,
            pricing_version=self.pricing_version,
        )

    async def _save_delivery(
        self, artifact: ProviderArtifact, document_id: str, unit_id: str,
        workspace_id: str,
    ) -> dict[str, Any]:
        suffix = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp"}[
            artifact.content_type
        ]
        prefix = f"{workspace_id}/replica-fast/{document_id}/{unit_id}"
        key = f"{prefix}/{artifact.sha256}.{suffix}"
        await self.storage.save_validated(ValidatedImage(
            payload=artifact.payload, filename=artifact.filename,
            content_type=artifact.content_type, width=artifact.width,
            height=artifact.height, object_key=key, sha256=artifact.sha256,
        ))
        return {
            "filename": artifact.filename, "content_type": artifact.content_type,
            "width": artifact.width, "height": artifact.height, "object_key": key,
            "sha256": artifact.sha256,
        }

    async def _read_delivery(
        self, entry: dict[str, Any], *, reused: bool,
    ) -> ProviderResult:
        data = await self.storage.read_bytes(entry["object_key"])
        artifact = ProviderArtifact(
            data, entry["filename"], entry["content_type"], entry["width"],
            entry["height"], entry["sha256"],
        )
        usage = entry["usage"]
        return ProviderResult(
            outcome=ProviderOutcome.SUCCEEDED,
            artifact=artifact,
            provider_request_id=None if reused else entry.get("provider_request_id"),
            usage_reported=bool(usage.get("reported")),
            actual_cost_micros=0 if reused else entry["actual_cost_micros"],
            estimated_cost_micros=0 if reused else entry["estimated_cost_micros"],
            raw_usage={
                **usage, **({"reused": True, "network_requests": 0} if reused else {}),
            },
        )

    async def _deliver(
        self, request: ProviderRequest, image: ImageEditRequest, document_id: str,
        unit: dict[str, Any], delivery: dict[str, Any], fallback: ProviderArtifact,
    ) -> ProviderResult:
        from .replica_fast_delivery import deliver_page

        async def save(artifact: ProviderArtifact) -> dict[str, Any]:
            return await self._save_delivery(
                artifact, document_id, unit["id"], request.workspace_id,
            )

        def checkpoint(receipt: dict[str, Any]) -> None:
            self._finish(document_id, unit, request, receipt)

        def validate(artifact: ProviderArtifact) -> ProviderArtifact:
            return self._artifact(artifact.payload, unit["canvas"])

        async def edit(child: ImageEditRequest) -> ImageCallResult:
            result: ImageCallResult = await cast(
                Any, self.gateway
            ).edit_fast_replica_delivery(child, request.idempotency_key)
            return result

        from .image_delivery import backup_prompt

        alternate = backup_prompt(image, (
            f"Preserve the approved {unit['page_duty']} page purpose.",
            {"render_only": unit["visible_copy"]},
            {"product_evidence": unit.get("product_evidence", []),
             "sources": [source.asset_id for source in image.sources]},
            unit["visual_plan"],
            unit["forbidden_elements"],
        ))
        selected = await deliver_page(
            replace(image, backup_prompt=alternate), delivery, fallback,
            edit, validate, save, checkpoint,
        )
        return await self._read_delivery(selected, reused=False)

    async def _execute(self, request: ProviderRequest) -> ProviderResult:
        invoked = False
        result = None
        try:
            document_id, plan, unit, records = self._load(request)
            # Read and hash source bytes before fencing a potentially paid dispatch.
            sources: list[SourceImage] = []
            for key in [unit["reference"]["asset_id"], *plan["product_asset_ids"]]:
                record = records[key]
                data = await self.storage.read_bytes(record[3])
                if hashlib.sha256(data).hexdigest() != record[2]:
                    raise ApiError(
                        409, "FAST_REPLICA_SOURCE_CHANGED", "快速复刻原图校验不一致。"
                    )
                source = SourceImage(
                    asset_id=key,
                    group_key=unit["id"],
                    filename=record[0],
                    content_type=record[1],
                    sha256=record[2],
                    payload=data,
                    source_role="product_reference"
                    if key in plan["product_asset_ids"]
                    else "style_reference",
                )
                sources.append(
                    crop_source(source, unit["bbox"]) if not sources else source
                )
            canvas = unit["canvas"]
            if all(
                abs((canvas[0] / canvas[1]) / ratio - 1) > 0.01
                for ratio in (1, 2 / 3, 3 / 2)
            ):
                output = BytesIO()
                Image.new("RGB", tuple(canvas), "white").save(output, "PNG")
                data = output.getvalue()
                sources.append(
                    SourceImage(
                        asset_id="format-canvas",
                        group_key=unit["id"],
                        filename="format-canvas.png",
                        content_type="image/png",
                        sha256=hashlib.sha256(data).hexdigest(),
                        payload=data,
                        source_role="format_canvas",
                    )
                )
            route_list = getattr(self.gateway, "fast_replica_delivery_routes", None)
            cached = self._claim(
                document_id, plan, unit, request,
                delivery_routes=route_list() if callable(route_list) else (),
            )
            if cached.get("state") == "returned" and cached.get("delivery_status"):
                return await self._read_delivery(cached, reused=True)
            while (
                cached and "recovery_idempotency_key" not in cached
                and "delivery" not in cached
            ):
                data = await self.storage.read_bytes(cached["object_key"])
                if hashlib.sha256(data).hexdigest() != cached["sha256"]:
                    raise ApiError(
                        409, "FAST_REPLICA_RESULT_CHANGED", "已生成图片校验不一致。"
                    )
                try:
                    cached_artifact = self._artifact(data, unit["canvas"])
                except ApiError:
                    if cached.get("state") != "rejected":
                        raise
                    # Only a new explicit retry may regenerate a known bad canvas.
                    cached = self._claim(
                        document_id, plan, unit, request, skip_rejected_cache=True
                    )
                else:
                    reviewer = getattr(self.gateway, "review_existing", None)
                    if callable(reviewer):
                        return await reviewer(
                            request, sources=tuple(sources),
                            prompt=image_prompt(plan, unit),
                            size=f"{canvas[0]}x{canvas[1]}", artifact=cached_artifact,
                        )
                    return ProviderResult(
                        outcome=ProviderOutcome.SUCCEEDED,
                        artifact=cached_artifact,
                        usage_reported=True,
                        actual_cost_micros=0,
                        estimated_cost_micros=0,
                        raw_usage={
                            "network_requests": 0,
                            "reused": True,
                            "review_status": "NOT_REVIEWED",
                        },
                    )
            invoked = True
            image_request = ImageEditRequest(
                workspace_id=request.workspace_id,
                job_id=request.job_id,
                job_item_id=request.job_item_id,
                attempt_id=request.attempt_id,
                page_number=unit["screen_index"] + 1,
                group_key=unit["id"],
                sources=tuple(sources),
                prompt=image_prompt(plan, unit)
                + "\nIMAGE_BINDINGS="
                + json.dumps(
                    [
                        {
                            "image": i + 1,
                            "role": s.source_role,
                            **(
                                {"asset_id": s.asset_id}
                                if "product_evidence" in unit else {}
                            ),
                        }
                        for i, s in enumerate(sources)
                    ]
                ),
                quality="high",
                idempotency_key=request.idempotency_key,
                size=f"{unit['canvas'][0]}x{unit['canvas'][1]}",
                output_format="png",
                preserve_provider_artifact=True,
                single_dispatch=True,
            )
            if "delivery" in cached:
                approved = {
                    row["asset_id"] for row in unit.get("product_evidence", [])
                }
                products = tuple(
                    source for source in sources
                    if source.source_role == "product_reference"
                )
                source = next(
                    (source for source in products if source.asset_id in approved),
                    products[0],
                )
                record = records[source.asset_id]
                return await self._deliver(
                    request, image_request, document_id, unit, cached["delivery"],
                    ProviderArtifact(
                        source.payload, source.filename, source.content_type,
                        record[4], record[5], source.sha256,
                    ),
                )
            recovery_key = cached.get("recovery_idempotency_key")
            if recovery_key:
                recover = getattr(self.gateway, "reconcile_fast_replica", None)
                result = (
                    await recover(image_request, recovery_key)
                    if callable(recover)
                    else await self.gateway.edit(replace(
                        image_request, idempotency_key=recovery_key, reconcile_only=True
                    ))
                )
            else:
                result = await self.gateway.edit(image_request)
            usage = {
                **(result.normalized_usage or {}),
                "network_requests": retained_request_count(result.raw_usage),
                "review_status": "NOT_REVIEWED",
                "replica_speed": "fast",
                "planning_rounds": 1,
                "metrics": {
                    **retained_metrics(result.raw_usage),
                    "api_latency_seconds": result.api_latency_seconds,
                    "skill_id": plan["skill_id"],
                    "skill_content_hash": plan["skill_content_hash"],
                },
            }
            if result.outcome != ProviderOutcome.SUCCEEDED or result.artifact is None:
                recovery = usage["metrics"].get("image_recovery", {})
                resumable = (
                    recovery.get("can_resume_original") is True
                    and bool(result.provider_request_id)
                )
                unknown = (
                    bool(recovery_key)
                    or result.outcome == ProviderOutcome.OUTCOME_UNKNOWN
                    or result.outcome == ProviderOutcome.SUCCEEDED
                    or result.error_code
                    in {"PROVIDER_OUTCOME_UNKNOWN", "IMAGE_RESULT_DOWNLOAD_UNCONFIRMED"}
                )
                self._finish(
                    document_id,
                    unit,
                    request,
                    {
                        "state": "unknown"
                        if unknown
                        else (
                            "failed"
                            if result.error_code == "IMAGE_ASYNC_TASK_FAILED"
                            else "rejected"
                        ),
                        "provider_request_id": result.provider_request_id,
                        "usage": usage,
                        "actual_cost_micros": result.actual_cost_micros,
                    },
                )
                return ProviderResult(
                    outcome=ProviderOutcome.OUTCOME_UNKNOWN
                    if unknown
                    else ProviderOutcome.FAILED,
                    error_code="PROVIDER_OUTCOME_UNKNOWN"
                    if unknown
                    else result.error_code or "FAST_REPLICA_IMAGE_FAILED",
                    error_message="原生图结果尚未核实，请先核查原任务。"
                    if unknown
                    else safe_text(result.error_message or "本屏生成未完成，可重试。"),
                    provider_request_id=result.provider_request_id,
                    raw_usage=usage,
                    retryable=unknown and resumable,
                    usage_reported=bool(usage.get("reported")),
                    actual_cost_micros=result.actual_cost_micros,
                    estimated_cost_micros=result.estimated_cost_micros,
                    http_status=result.http_status,
                )
            data = result.artifact.payload
            # Preserve raw bytes even when the supplier returned a wrong canvas.
            with Image.open(BytesIO(data)) as image:
                image.load()
                w, h = image.size
                fmt = image.format or ""
                content_type = Image.MIME[fmt]
                suffix = {"PNG": ".png", "JPEG": ".jpg", "WEBP": ".webp"}[fmt]
            sha = hashlib.sha256(data).hexdigest()
            key = (
                f"{request.workspace_id}/replica-fast/{document_id}/"
                f"{unit['id']}/{sha}{suffix}"
            )
            await self.storage.save_validated(
                ValidatedImage(
                    payload=data,
                    filename="generated-image" + suffix,
                    content_type=content_type,
                    width=w,
                    height=h,
                    object_key=key,
                    sha256=sha,
                )
            )
            valid = True
            try:
                artifact = self._artifact(data, unit["canvas"])
            except ApiError:
                valid = False
            self._finish(
                document_id,
                unit,
                request,
                {
                    "state": "returned" if valid else "rejected",
                    "object_key": key,
                    "sha256": sha,
                    "provider_request_id": result.provider_request_id,
                    "usage": usage,
                    "actual_cost_micros": result.actual_cost_micros,
                },
            )
            return ProviderResult(
                outcome=ProviderOutcome.SUCCEEDED if valid else ProviderOutcome.FAILED,
                artifact=artifact if valid else None,
                error_code=None if valid else "FAST_REPLICA_CANVAS_INVALID",
                error_message=None
                if valid
                else "本屏原始图片画幅未达要求，结果已保留，可重试。",
                provider_request_id=result.provider_request_id,
                raw_usage=usage,
                usage_reported=bool(usage.get("reported")),
                actual_cost_micros=result.actual_cost_micros,
                estimated_cost_micros=result.estimated_cost_micros,
                http_status=result.http_status,
            )
        except Exception as error:
            logger.warning(
                "Fast replica interrupted: job=%s type=%s code=%s",
                request.job_id,
                type(error).__name__,
                getattr(error, "code", None),
                exc_info=True,
            )
            unknown = invoked and (
                result is None or result.outcome != ProviderOutcome.FAILED
            )
            return ProviderResult(
                outcome=ProviderOutcome.OUTCOME_UNKNOWN
                if unknown
                else ProviderOutcome.FAILED,
                error_code="PROVIDER_OUTCOME_UNKNOWN"
                if unknown
                else getattr(error, "code", "FAST_REPLICA_EXECUTION_FAILED"),
                error_message="原生图结果尚未核实，已停止重复提交。"
                if unknown
                else "快速复刻未完成，请核对任务后重试。",
                actual_cost_micros=getattr(result, "actual_cost_micros", None)
                if invoked
                else 0,
                estimated_cost_micros=getattr(result, "estimated_cost_micros", None)
                if invoked
                else 0,
                raw_usage={
                    "network_requests": 1 if invoked else 0,
                    **(getattr(result, "normalized_usage", None) or {}),
                },
            )
