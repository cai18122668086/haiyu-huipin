"""Native compiler prompts remain byte-exact and isolated from first fast A."""

import asyncio
import hashlib
from copy import deepcopy
from io import BytesIO

import pytest
from PIL import Image

from app.aurora_main_image_fast_provider import (
    NATIVE_SCHEMA_VERSION,
    NATIVE_SKILL_ID,
    NATIVE_VERSION,
    generation_hash,
    image_prompt,
)
from app.image_delivery import original_artifact
from app.image_fidelity import FidelityGateway
from app.models import AssetRecord
from app.provider import ProviderOutcome
from app.storage import ValidatedImage, validate_prepared_image
from app.xinghe_agent import ImageEditRequest, SourceImage

from .test_aurora_main_image_native_delivery import Gateway, persist, receipt, setup
from .test_image_fidelity import review
from .test_replica import upload


def native_setup(client, monkeypatch, gateway=None):
    provider, gateway, _, original = setup(client, monkeypatch, gateway)
    extra = upload(client, "blue")
    plan = deepcopy(original)
    plan.update(
        {
            "version": NATIVE_VERSION,
            "skill_id": NATIVE_SKILL_ID,
            "product_identity_lock": {"primary_product": "blue original package"},
            "style_lock": {"palette": "blue and white", "lighting": "soft side light"},
        }
    )
    with client.app.state.session_factory() as session:
        asset = session.get(AssetRecord, extra)
        plan["product_asset_ids"].append(extra)
        plan["source_bindings"].append(
            {
                "asset_id": extra,
                "sha256": asset.sha256,
                "width": asset.width,
                "height": asset.height,
            }
        )
    # The original compiler has selected its edit target first, independently
    # from upload order. These exact ordered IDs are frozen in each page.
    for page in plan["pages"]:
        page.pop("visual_plan", None)
        page.pop("visible_copy", None)
        page.pop("forbidden_elements", None)
        page["source_asset_ids"] = list(reversed(plan["product_asset_ids"]))
        page["prompt"] = (
            f"\n原生第 {page['page_index']} 页完整提示词。\n  保留中文和尾部空白。  \n"
        )
    request = native_persist(client, plan)
    return provider, gateway, request, plan


def native_persist(client, plan, **kwargs):
    return persist(
        client,
        plan,
        speed="native_fast",
        schema_version=NATIVE_SCHEMA_VERSION,
        **kwargs,
    )


def test_source_fallback_keeps_rotated_original_bytes_and_display_dimensions():
    data = BytesIO()
    original = Image.new("RGB", (90, 60), "blue")
    exif = original.getexif()
    exif[274] = 6
    original.save(data, format="JPEG", exif=exif)
    payload = data.getvalue()
    digest = hashlib.sha256(payload).hexdigest()
    source = SourceImage(
        "asset",
        "main",
        "source.jpg",
        "image/jpeg",
        digest,
        payload,
        source_role="product_reference",
    )
    request = ImageEditRequest(
        "workspace",
        "job",
        "item",
        "attempt",
        1,
        "main",
        (source,),
        "authorized prompt",
        "high",
        "parent-key",
        "1024x1024",
    )
    artifact = original_artifact(request)
    assert (artifact.width, artifact.height) == (60, 90)
    assert artifact.payload == payload
    validate_prepared_image(
        ValidatedImage(
            payload=artifact.payload,
            filename=artifact.filename,
            content_type=artifact.content_type,
            width=artifact.width,
            height=artifact.height,
            object_key="workspace/source.jpg",
            sha256=artifact.sha256,
        ),
        max_bytes=8192,
        max_pixels=10000,
    )


@pytest.mark.parametrize(
    ("outcome", "expected_routes", "status"),
    [
        (ProviderOutcome.FAILED, ["primary", "image-backup-1"], "original_fallback"),
        (ProviderOutcome.SUCCEEDED, ["primary", "primary"], "delivered"),
    ],
)
def test_native_main_complete_delivery(
    client, monkeypatch, outcome, expected_routes, status
):
    from app.xinghe_agent import PlannerCallResult

    class DeliveryGateway(Gateway):
        def fast_replica_routes(self):
            return ("primary", "image-backup-1")

        async def plan(self, request):
            assert request.planning_profile == "image_fidelity_review"
            verdict = review()
            verdict.update(major_checks=["protected_attributes"], similarity=80)
            return PlannerCallResult(verdict, None, {}, {}, 0.01, 0)

    wrapped = DeliveryGateway(outcome=outcome)
    provider, _, request, plan = native_setup(client, monkeypatch, wrapped)
    state = client.app.state
    provider.gateway = FidelityGateway(wrapped, state.session_factory, state.storage)
    plan["pages"][0]["prompt"] += "保留产品可见细节" * 900
    request = native_persist(client, plan)

    result = asyncio.run(provider.execute(request))
    assert result.outcome == ProviderOutcome.SUCCEEDED
    assert result.raw_usage["metrics"]["delivery_status"] == status
    assert [call.skip_fidelity_review for call in wrapped.requests] == [
        False, status == "delivered",
    ]
    assert [call.replica_image_route for call in wrapped.requests] == expected_routes
    assert len({call.idempotency_key for call in wrapped.requests}) == 2
    assert all(len(call.backup_prompt) <= 3800 for call in wrapped.requests)
    assert all(
        [source.asset_id for source in call.sources]
        == plan["pages"][0]["source_asset_ids"]
        for call in wrapped.requests
    )
    if status == "original_fallback":
        assert result.artifact.payload == wrapped.requests[0].sources[0].payload
    assert asyncio.run(provider.execute(request)).artifact == result.artifact
    assert len(wrapped.requests) == 2


def test_native_prompt_exact_bytes_ordered_sources_and_high_quality(
    client, monkeypatch
):
    provider, gateway, request, plan = native_setup(client, monkeypatch)
    validations = []

    def validate(self, skill_id):
        validations.append(skill_id)
        return "a" * 64

    monkeypatch.setattr(
        "app.aurora_main_image_fast_provider.BundledSkillManifestValidator.validate",
        validate,
    )
    result = asyncio.run(provider.execute(request))
    assert result.outcome == ProviderOutcome.SUCCEEDED
    assert validations == [NATIVE_SKILL_ID]
    assert result.provider_name == gateway.provider_name
    assert result.model_name == gateway.image_model
    assert result.raw_usage["main_image_speed"] == "native_fast"
    assert result.raw_usage["metrics"]["skill_id"] == NATIVE_SKILL_ID
    submitted = gateway.requests[0]
    assert submitted.prompt.encode() == plan["pages"][0]["prompt"].encode()
    assert submitted.prompt == image_prompt(plan, plan["pages"][0])
    assert [s.asset_id for s in submitted.sources] == plan["pages"][0][
        "source_asset_ids"
    ]
    assert submitted.quality == submitted.input_fidelity == "high"
    assert submitted.single_dispatch and submitted.preserve_provider_artifact
    assert (
        receipt(client, request)["0"]["prompt_hash"]
        == hashlib.sha256(submitted.prompt.encode()).hexdigest()
    )


@pytest.mark.parametrize("part", ["speed", "schema", "version", "skill"])
def test_variants_cannot_mix_plan_or_selection_bindings(client, monkeypatch, part):
    provider, gateway, _, plan = native_setup(client, monkeypatch)
    if part == "version":
        plan["version"] = "retired-main-image-version"
    elif part == "skill":
        plan["skill_id"] = "retired-main-image-skill"
    request = persist(
        client,
        plan,
        speed="fast" if part == "speed" else "native_fast",
        schema_version="retired-schema" if part == "schema" else NATIVE_SCHEMA_VERSION,
    )
    assert asyncio.run(provider.execute(request)).outcome == ProviderOutcome.FAILED
    assert not gateway.requests


@pytest.mark.parametrize(
    "bad_ids", [[], ["foreign-asset"], ["duplicate", "duplicate"], [None], "not-a-list"]
)
def test_native_sources_must_be_nonempty_unique_authorized_ids(
    client, monkeypatch, bad_ids
):
    provider, gateway, _, plan = native_setup(client, monkeypatch)
    plan["pages"][0]["source_asset_ids"] = bad_ids
    request = native_persist(client, plan)
    result = asyncio.run(provider.execute(request))
    assert result.error_code == "FAST_MAIN_IMAGE_SOURCE_CHANGED"
    assert not gateway.requests


@pytest.mark.parametrize(
    "field,value",
    [
        ("prompt", " \n"),
        ("prompt", None),
        ("product_identity_lock", "wrong-type"),
        ("style_lock", {}),
    ],
)
def test_native_prompt_and_structured_locks_are_required(
    client, monkeypatch, field, value
):
    provider, gateway, _, plan = native_setup(client, monkeypatch)
    if field == "prompt":
        plan["pages"][0][field] = value
    else:
        plan[field] = value
    result = asyncio.run(provider.execute(native_persist(client, plan)))
    assert result.outcome == ProviderOutcome.FAILED
    assert not gateway.requests


def test_native_output_reused_after_delivery_failure_and_prompt_tamper_blocked(
    client, monkeypatch
):
    provider, gateway, request, plan = native_setup(client, monkeypatch)
    first = asyncio.run(provider.execute(request))
    retry = native_persist(
        client,
        {**plan, "metrics": {"planning_reused": True}},
        retry_of=request.job_id,
        receipts=receipt(client, request),
    )
    second = asyncio.run(provider.execute(retry))
    assert second.artifact.payload == first.artifact.payload
    assert second.actual_cost_micros == second.raw_usage["network_requests"] == 0
    assert len(gateway.requests) == 1
    changed = deepcopy(plan)
    changed["pages"][0]["prompt"] += " changed"
    assert generation_hash(changed) != generation_hash(plan)
    tampered = native_persist(
        client, changed, retry_of=request.job_id, receipts=receipt(client, request)
    )
    assert (
        asyncio.run(provider.execute(tampered)).error_code
        == "FAST_MAIN_IMAGE_PLAN_CHANGED"
    )
    assert len(gateway.requests) == 1


def test_native_unknown_submission_refuses_new_retry_dispatch(client, monkeypatch):
    provider, gateway, request, plan = native_setup(
        client, monkeypatch, Gateway(outcome="timeout")
    )
    assert (
        asyncio.run(provider.execute(request)).outcome
        == ProviderOutcome.OUTCOME_UNKNOWN
    )
    retry = native_persist(
        client, plan, retry_of=request.job_id, receipts=receipt(client, request)
    )
    assert asyncio.run(provider.execute(retry)).error_code == "PROVIDER_OUTCOME_UNKNOWN"
    assert len(gateway.requests) == 1
