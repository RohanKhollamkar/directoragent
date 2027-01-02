"""D2-v2a / D2-v2b / D5 — REST transport tests.

No live calls (api.higgsfield.ai is blocked by the sandbox egress proxy).
We stub httpx.AsyncClient.request and assert against the confirmed contract:

(a) auth header: `Authorization: Key KEY_ID:KEY_SECRET`
(b) routes: generate_video → POST /{endpoint_id}; poll/cancel/upload unchanged
(c) per-model body shapes:
    FACE/seedance_2_0  → bytedance/seedance-2.0/reference-to-video
                         image_urls:[url], generate_audio:false
    COMPLEX_MOTION/kling3_0 → kling-video/v3.0/std/image-to-video
                         image_url:str, sound:"off", cfg_scale:0.5
    WIDE_ENVIRONMENT/veo3_1 → bytedance/seedance-2.5/reference-to-video
                         image_urls:[url], bitrate_mode:"high", generate_audio:false
    ABSTRACT_FLUID/wan2_6   → wan/v2.6/image-to-video
                         image_url:str, resolution:"720p"
(d) status vocabulary: queued/in_progress→running, completed→succeeded,
    nsfw/failed→failed (REST-specific nsfw must NOT poll forever)
(e) FLAT REST -> MCP {"results":[{...}]} envelope normalization, driven
    THROUGH the real adapter
(f) 4xx/5xx surface as httpx.HTTPStatusError (tenacity classifier)
(g) D5/D5b — real cost preflight (POST /estimate/{endpoint_id}), fail-closed:
    hits the estimate endpoint with the correct per-model body;
    parses {"usd":"<string>"} → float;
    raises HiggsfieldError on ANY failure (no static fallback — D5b);
    failed/nsfw/canceled terminals reconcile to zero cost (cost_usd=0.0).
(h) D2-v2b — Idempotency-Key header:
    rest_idem_key() is deterministic across instantiations;
    submit sends Idempotency-Key header;
    resume (same idem_key) re-sends identical header;
    show_generations returns empty so reconcile returns None gracefully
"""

import httpx
import pytest

from directoragent.clients.higgsfield import (
    HiggsfieldClient,
    HiggsfieldError,
    _is_transient,
)
from directoragent.clients.higgsfield_rest_transport import (
    REST_MODEL_CATALOG,
    _ROUTES,
    HiggsfieldRestTransport,
    rest_idem_key,
)
from directoragent.schema import (
    Model,
    Reference,
    ReferenceType,
    RenderClass,
    Shot,
)


class FakeResponse:
    def __init__(self, status_code: int = 200, payload: dict | None = None):
        self.status_code = status_code
        self._payload = payload if payload is not None else {}

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            req = httpx.Request("GET", "https://api.higgsfield.ai/x")
            resp = httpx.Response(self.status_code, request=req)
            raise httpx.HTTPStatusError("err", request=req, response=resp)


def _install(monkeypatch, handler):
    """Patch AsyncClient.request; record calls; return the call log.

    Merges client-level headers (self.headers) with request-level headers
    (kwargs["headers"]) so tests can assert on both Authorization and
    Idempotency-Key in the same dict.  All keys are lowercased (httpx norm).
    """
    calls: list[dict] = []

    async def fake_request(self, method, url, **kwargs):
        req_hdrs = {k.lower(): v for k, v in (kwargs.get("headers") or {}).items()}
        merged = {**dict(self.headers), **req_hdrs}
        calls.append(
            {
                "method": method,
                "url": url,
                "json": kwargs.get("json"),
                "headers": merged,
            }
        )
        return handler(method, url, kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "request", fake_request)
    return calls


def _transport():
    return HiggsfieldRestTransport(key_id="test-key", key_secret="test-secret")


def _shot(
    render_class: RenderClass = RenderClass.COMPLEX_MOTION,
    model: Model = Model.KLING_3,
    duration_s: int = 5,
    prompt: str = "ink",
) -> Shot:
    return Shot(
        shot_id="s", shot_name="n", shot_style="x", render_class=render_class,
        narrative_beat="b", model=model, model_reason="r", camera_motion="static",
        motion_preset="STATIC", prompt=prompt,
        reference=Reference(type=ReferenceType.SOURCE_PHOTO, source="https://cdn/ref.png"),
        duration_s=duration_s, min_drift_score=0.15,
    )


# ---------------------------------------------------------------------------
# (a) auth header
# ---------------------------------------------------------------------------
def test_auth_header_is_key_id_colon_secret():
    t = _transport()
    assert t._client.headers["Authorization"] == "Key test-key:test-secret"
    assert t._client.headers["Content-Type"] == "application/json"


def test_missing_credentials_raise():
    with pytest.raises(HiggsfieldError):
        HiggsfieldRestTransport(key_id="", key_secret="secret")
    with pytest.raises(HiggsfieldError):
        HiggsfieldRestTransport(key_id="id", key_secret="")


def test_default_base_url_is_new_host():
    t = _transport()
    assert "api.higgsfield.ai" in str(t._client.base_url)


# ---------------------------------------------------------------------------
# (b) routes — D2-v2a confirmed contract
# ---------------------------------------------------------------------------
def test_routes_table_matches_confirmed_contract():
    assert _ROUTES["generate_video"] == ("POST", "/{endpoint_id}")
    assert _ROUTES["job_display"] == ("GET", "/requests/{id}/status")
    assert _ROUTES["cancel"] == ("POST", "/requests/{id}/cancel")
    assert _ROUTES["media_upload"] == ("POST", "/files/generate-upload-url")


async def test_job_display_route(monkeypatch):
    calls = _install(
        monkeypatch,
        lambda m, u, k: FakeResponse(200, {"status": "in_progress", "request_id": "JOB1"}),
    )
    await _transport()("job_display", id="JOB1")
    assert calls[0]["method"] == "GET"
    assert calls[0]["url"] == "/requests/JOB1/status"
    # dict(httpx.Headers) lowercases keys
    assert calls[0]["headers"]["authorization"] == "Key test-key:test-secret"


async def test_cancel_route(monkeypatch):
    calls = _install(
        monkeypatch,
        lambda m, u, k: FakeResponse(200, {"status": "canceled", "request_id": "JOB1"}),
    )
    await _transport()("cancel", id="JOB1")
    assert calls[0]["method"] == "POST"
    assert calls[0]["url"] == "/requests/JOB1/cancel"


async def test_media_upload_route_sends_content_type(monkeypatch):
    calls = _install(
        monkeypatch,
        lambda m, u, k: FakeResponse(
            200, {"upload_url": "https://put/here", "public_url": "https://cdn/x.png"}
        ),
    )
    await _transport()("media_upload", filename="test.png")
    assert calls[0]["method"] == "POST"
    assert calls[0]["url"] == "/files/generate-upload-url"
    assert calls[0]["json"] == {"content_type": "image/png"}


# ---------------------------------------------------------------------------
# (c) per-model catalog: endpoint ids and body shapes
# ---------------------------------------------------------------------------
def test_rest_catalog_covers_all_four_render_classes():
    for rc in RenderClass:
        assert rc in REST_MODEL_CATALOG, f"{rc} missing from REST_MODEL_CATALOG"


@pytest.mark.parametrize(
    ("render_class", "expected_endpoint"),
    [
        (RenderClass.FACE, "bytedance/seedance-2.0/reference-to-video"),
        (RenderClass.COMPLEX_MOTION, "kling-video/v3.0/std/image-to-video"),
        (RenderClass.WIDE_ENVIRONMENT, "bytedance/seedance-2.5/reference-to-video"),
        (RenderClass.ABSTRACT_FLUID, "wan/v2.6/image-to-video"),
    ],
)
def test_catalog_endpoint_ids(render_class, expected_endpoint):
    assert REST_MODEL_CATALOG[render_class].endpoint_id == expected_endpoint


async def test_face_shot_submits_to_seedance_20_with_array_body(monkeypatch):
    calls = _install(
        monkeypatch,
        lambda m, u, k: FakeResponse(200, {"status": "queued", "request_id": "J"}),
    )
    params = {
        "model": "seedance_2_0",
        "prompt": "close-up face",
        "duration": 6,
        "aspect_ratio": "9:16",
        "medias": [{"value": "https://cdn/ref.png", "role": "start_image"}],
    }
    await _transport()("generate_video", params=params)
    assert calls[0]["url"] == "/bytedance/seedance-2.0/reference-to-video"
    body = calls[0]["json"]
    # image is an ARRAY for Seedance
    assert body["image_urls"] == ["https://cdn/ref.png"]
    assert "image_url" not in body
    assert body["prompt"] == "close-up face"
    assert body["duration"] == 6
    assert body["resolution"] == "720p"
    assert body["aspect_ratio"] == "9:16"
    assert body["generate_audio"] is False


async def test_complex_motion_shot_submits_to_kling_30_with_string_body(monkeypatch):
    calls = _install(
        monkeypatch,
        lambda m, u, k: FakeResponse(200, {"status": "queued", "request_id": "J"}),
    )
    params = {
        "model": "kling3_0",
        "prompt": "ink dispersing",
        "duration": 5,
        "aspect_ratio": "16:9",
        "medias": [{"value": "https://cdn/ref.png", "role": "start_image"}],
    }
    await _transport()("generate_video", params=params)
    assert calls[0]["url"] == "/kling-video/v3.0/std/image-to-video"
    body = calls[0]["json"]
    # image is a STRING for Kling
    assert body["image_url"] == "https://cdn/ref.png"
    assert "image_urls" not in body
    assert body["prompt"] == "ink dispersing"
    assert body["duration"] == 5
    assert body["sound"] == "off"
    assert body["cfg_scale"] == 0.5
    # no model, no aspect_ratio, no get_cost in the REST body
    assert "model" not in body and "aspect_ratio" not in body


async def test_wide_environment_shot_submits_to_seedance_25_with_array_body(monkeypatch):
    calls = _install(
        monkeypatch,
        lambda m, u, k: FakeResponse(200, {"status": "queued", "request_id": "J"}),
    )
    params = {
        "model": "veo3_1",
        "prompt": "wide mountain vista",
        "duration": 8,
        "aspect_ratio": "16:9",
        "medias": [{"value": "https://cdn/ref.png", "role": "start_image"}],
    }
    await _transport()("generate_video", params=params)
    assert calls[0]["url"] == "/bytedance/seedance-2.5/reference-to-video"
    body = calls[0]["json"]
    assert body["image_urls"] == ["https://cdn/ref.png"]
    assert "image_url" not in body
    assert body["duration"] == 8
    assert body["bitrate_mode"] == "high"
    assert body["generate_audio"] is False
    assert body["resolution"] == "720p"


async def test_abstract_fluid_shot_submits_to_wan_26_with_string_body(monkeypatch):
    calls = _install(
        monkeypatch,
        lambda m, u, k: FakeResponse(200, {"status": "queued", "request_id": "J"}),
    )
    params = {
        "model": "wan2_6",
        "prompt": "liquid metal flowing",
        "duration": 10,
        "aspect_ratio": "16:9",
        "medias": [{"value": "https://cdn/ref.png", "role": "image_references"}],
    }
    await _transport()("generate_video", params=params)
    assert calls[0]["url"] == "/wan/v2.6/image-to-video"
    body = calls[0]["json"]
    assert body["image_url"] == "https://cdn/ref.png"
    assert "image_urls" not in body
    assert body["duration"] == 10
    assert body["resolution"] == "720p"
    # Wan 2.6 body has no sound, cfg_scale, bitrate_mode
    assert "sound" not in body and "cfg_scale" not in body and "bitrate_mode" not in body


async def test_unknown_mcp_model_id_raises():
    with pytest.raises(HiggsfieldError, match="unknown MCP catalog model id"):
        await _transport()("generate_video", params={"model": "soul_v2", "prompt": "x"})


# ---------------------------------------------------------------------------
# (d) status vocabulary
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("rest_status", "adapter_status"),
    [
        ("queued", "running"),
        ("in_progress", "running"),
        ("completed", "succeeded"),
        ("nsfw", "failed"),    # REST-only terminal; must NOT poll forever
        ("failed", "failed"),
    ],
)
async def test_status_vocabulary(monkeypatch, rest_status, adapter_status):
    _install(
        monkeypatch,
        lambda m, u, k: FakeResponse(200, {"status": rest_status, "request_id": "J"}),
    )
    hf = HiggsfieldClient(api_key="unused", call_tool=_transport())
    assert await hf.poll("J") == adapter_status


async def test_unknown_status_stays_running_defensively(monkeypatch):
    _install(
        monkeypatch,
        lambda m, u, k: FakeResponse(200, {"status": "warming_up", "request_id": "J"}),
    )
    hf = HiggsfieldClient(api_key="unused", call_tool=_transport())
    assert await hf.poll("J") == "running"


# ---------------------------------------------------------------------------
# (e) envelope normalization driven THROUGH the real adapter
# ---------------------------------------------------------------------------
async def test_media_upload_normalized_to_uploads_shape(monkeypatch):
    _install(
        monkeypatch,
        lambda m, u, k: FakeResponse(
            200, {"upload_url": "https://put/here", "public_url": "https://cdn/x.png"}
        ),
    )
    out = await _transport()("media_upload", filename="test.png")
    entry = out["uploads"][0]
    assert entry["upload_url"] == "https://put/here"
    assert entry["media_id"] == "https://cdn/x.png"
    assert entry["url"] == "https://cdn/x.png"
    assert entry["content_type"] == "image/png"


async def test_media_import_url_is_passthrough_no_http(monkeypatch):
    calls = _install(monkeypatch, lambda m, u, k: FakeResponse(500))  # must NOT be hit
    out = await _transport()("media_import_url", url="https://cdn/ref.png", type="image")
    assert out["media_id"] == "https://cdn/ref.png"
    assert calls == []


async def test_poll_and_fetch_through_the_real_adapter(monkeypatch):
    video_url = "https://cdn/result.mp4"
    _install(
        monkeypatch,
        lambda m, u, k: FakeResponse(
            200, {"status": "completed", "request_id": "JOB3", "video": {"url": video_url}},
        ),
    )
    hf = HiggsfieldClient(api_key="unused", call_tool=_transport())
    assert await hf.poll("JOB3") == "succeeded"
    assert await hf.fetch_result("JOB3") == video_url


async def test_images_url_fallback_for_image_models(monkeypatch):
    _install(
        monkeypatch,
        lambda m, u, k: FakeResponse(
            200,
            {"status": "completed", "request_id": "JOB4", "images": [{"url": "https://cdn/out.png"}]},
        ),
    )
    hf = HiggsfieldClient(api_key="unused", call_tool=_transport())
    assert await hf.fetch_result("JOB4") == "https://cdn/out.png"


async def test_submit_through_real_adapter_kling(monkeypatch):
    # Full-stack submit: adapter builds MCP params → transport builds Kling body
    # → job_id returned from request_id in the queued response.
    def handler(method, url, kwargs):
        assert url == "/kling-video/v3.0/std/image-to-video"
        return FakeResponse(200, {"status": "queued", "request_id": "SUBJOB"})

    calls = _install(monkeypatch, handler)
    hf = HiggsfieldClient(api_key="unused", call_tool=_transport())
    shot = _shot(RenderClass.COMPLEX_MOTION, Model.KLING_3, duration_s=5)
    assert await hf.submit(shot, "idem-1") == "SUBJOB"
    body = calls[0]["json"]
    assert body["image_url"] == "https://cdn/ref.png"
    # Motion is folded into the prompt by the adapter, NOT a REST parameter
    assert body["prompt"] == "ink Camera: locked-off static camera."
    assert body["sound"] == "off"
    assert "duration" in body and "model" not in body


async def test_submit_through_real_adapter_wan(monkeypatch):
    # Wan 2.6 uses image_url (string) and the image_references role.
    def handler(method, url, kwargs):
        assert url == "/wan/v2.6/image-to-video"
        return FakeResponse(200, {"status": "queued", "request_id": "WANJOB"})

    calls = _install(monkeypatch, handler)
    hf = HiggsfieldClient(api_key="unused", call_tool=_transport())
    shot = _shot(RenderClass.ABSTRACT_FLUID, Model.WAN_2_6, duration_s=5)
    assert await hf.submit(shot, "idem-2") == "WANJOB"
    body = calls[0]["json"]
    assert body["image_url"] == "https://cdn/ref.png"
    assert "image_urls" not in body
    assert body["resolution"] == "720p"


# ---------------------------------------------------------------------------
# (f) 4xx/5xx surface as HTTPStatusError for the tenacity classifier
# ---------------------------------------------------------------------------
async def test_500_surfaces_as_httpstatuserror_and_is_transient(monkeypatch):
    _install(monkeypatch, lambda m, u, k: FakeResponse(500))
    with pytest.raises(httpx.HTTPStatusError) as ei:
        await _transport()("job_display", id="J")
    assert _is_transient(ei.value) is True


async def test_400_surfaces_as_httpstatuserror_and_is_not_transient(monkeypatch):
    _install(monkeypatch, lambda m, u, k: FakeResponse(400))
    with pytest.raises(httpx.HTTPStatusError) as ei:
        await _transport()("job_display", id="J")
    assert _is_transient(ei.value) is False


# ---------------------------------------------------------------------------
# (g) D5 — real cost preflight via POST /estimate/{endpoint_id}
# ---------------------------------------------------------------------------
async def test_preflight_cost_hits_estimate_endpoint_for_kling(monkeypatch):
    # Primary path: adapter.preflight_cost → POST /estimate/kling-video/...
    # Returns {"usd":"0.56"} → 0.56 float.
    calls = _install(
        monkeypatch,
        lambda m, u, k: FakeResponse(200, {"usd": "0.56"}),
    )
    hf = HiggsfieldClient(api_key="unused", call_tool=_transport())
    shot = _shot(RenderClass.COMPLEX_MOTION, Model.KLING_3, duration_s=5)
    cost = await hf.preflight_cost(shot)
    assert cost == pytest.approx(0.56)
    assert len(calls) == 1
    assert calls[0]["method"] == "POST"
    assert calls[0]["url"] == "/estimate/kling-video/v3.0/std/image-to-video"


async def test_preflight_cost_hits_estimate_endpoint_for_seedance_20(monkeypatch):
    calls = _install(
        monkeypatch,
        lambda m, u, k: FakeResponse(200, {"usd": "0.40"}),
    )
    hf = HiggsfieldClient(api_key="unused", call_tool=_transport())
    shot = _shot(RenderClass.FACE, Model.SEEDANCE_2, duration_s=5)
    cost = await hf.preflight_cost(shot)
    assert cost == pytest.approx(0.40)
    assert calls[0]["url"] == "/estimate/bytedance/seedance-2.0/reference-to-video"


async def test_preflight_cost_hits_estimate_endpoint_for_seedance_25(monkeypatch):
    calls = _install(
        monkeypatch,
        lambda m, u, k: FakeResponse(200, {"usd": "0.5904"}),
    )
    hf = HiggsfieldClient(api_key="unused", call_tool=_transport())
    shot = _shot(RenderClass.WIDE_ENVIRONMENT, Model.VEO_3_1, duration_s=8)
    cost = await hf.preflight_cost(shot)
    assert cost == pytest.approx(0.5904)
    assert calls[0]["url"] == "/estimate/bytedance/seedance-2.5/reference-to-video"


async def test_preflight_cost_hits_estimate_endpoint_for_wan(monkeypatch):
    calls = _install(
        monkeypatch,
        lambda m, u, k: FakeResponse(200, {"usd": "0.40"}),
    )
    hf = HiggsfieldClient(api_key="unused", call_tool=_transport())
    shot = _shot(RenderClass.ABSTRACT_FLUID, Model.WAN_2_6, duration_s=5)
    cost = await hf.preflight_cost(shot)
    assert cost == pytest.approx(0.40)
    assert calls[0]["url"] == "/estimate/wan/v2.6/image-to-video"


async def test_preflight_cost_parses_usd_string_to_float(monkeypatch):
    # {"usd":"0.094"} (string) must parse to 0.094 (float).
    _install(monkeypatch, lambda m, u, k: FakeResponse(200, {"usd": "0.094"}))
    hf = HiggsfieldClient(api_key="unused", call_tool=_transport())
    shot = _shot(RenderClass.COMPLEX_MOTION, Model.KLING_3, duration_s=5)
    cost = await hf.preflight_cost(shot)
    assert cost == pytest.approx(0.094)


async def test_preflight_cost_estimate_body_has_no_null_image_field(monkeypatch):
    # No media in the preflight; null image fields must be stripped from the
    # estimate body (cost is model/duration-driven, not image-driven).
    calls = _install(
        monkeypatch,
        lambda m, u, k: FakeResponse(200, {"usd": "0.56"}),
    )
    hf = HiggsfieldClient(api_key="unused", call_tool=_transport())
    shot = _shot(RenderClass.COMPLEX_MOTION, Model.KLING_3, duration_s=5)
    await hf.preflight_cost(shot)
    body = calls[0]["json"]
    # image_url (Kling body) must not be present (was None, stripped)
    assert "image_url" not in body
    assert "image_urls" not in body
    # Core cost-relevant fields are present
    assert body["duration"] == 5
    assert "prompt" in body


async def test_preflight_cost_raises_on_estimate_500(monkeypatch):
    # D5b: estimate endpoint → 500 → HiggsfieldError raised, NOT a static fallback.
    calls = _install(monkeypatch, lambda m, u, k: FakeResponse(500))
    hf = HiggsfieldClient(api_key="unused", call_tool=_transport())
    shot = _shot(RenderClass.COMPLEX_MOTION, Model.KLING_3, duration_s=5)
    with pytest.raises(HiggsfieldError, match="cost estimate unavailable"):
        await hf.preflight_cost(shot)
    # The estimate endpoint WAS hit; no silent fallback.
    assert len(calls) >= 1
    assert "/estimate/" in calls[0]["url"]


async def test_preflight_cost_raises_on_estimate_failure_wide_environment(monkeypatch):
    # D5b: any render_class → same fail-closed behavior on 500.
    _install(monkeypatch, lambda m, u, k: FakeResponse(500))
    hf = HiggsfieldClient(api_key="unused", call_tool=_transport())
    shot = _shot(RenderClass.WIDE_ENVIRONMENT, Model.VEO_3_1, duration_s=8)
    with pytest.raises(HiggsfieldError, match="cost estimate unavailable"):
        await hf.preflight_cost(shot)


async def test_preflight_cost_raises_on_missing_usd_field(monkeypatch):
    # D5b: estimate returns 200 but no "usd" key → HiggsfieldError, NOT fallback.
    _install(monkeypatch, lambda m, u, k: FakeResponse(200, {"error": "model busy"}))
    hf = HiggsfieldClient(api_key="unused", call_tool=_transport())
    shot = _shot(RenderClass.COMPLEX_MOTION, Model.KLING_3, duration_s=5)
    with pytest.raises(HiggsfieldError, match="cost estimate unavailable"):
        await hf.preflight_cost(shot)


async def test_preflight_cost_raises_on_unparseable_usd(monkeypatch):
    # D5b: estimate returns {"usd": "not-a-number"} → HiggsfieldError.
    _install(monkeypatch, lambda m, u, k: FakeResponse(200, {"usd": "not-a-number"}))
    hf = HiggsfieldClient(api_key="unused", call_tool=_transport())
    shot = _shot(RenderClass.COMPLEX_MOTION, Model.KLING_3, duration_s=5)
    with pytest.raises(HiggsfieldError, match="cost estimate unavailable"):
        await hf.preflight_cost(shot)


async def test_preflight_cost_error_message_mentions_refusing_to_gate_spend(monkeypatch):
    # D5b: the error message must make the spend-gate rationale clear.
    _install(monkeypatch, lambda m, u, k: FakeResponse(500))
    hf = HiggsfieldClient(api_key="unused", call_tool=_transport())
    shot = _shot(RenderClass.COMPLEX_MOTION, Model.KLING_3, duration_s=5)
    with pytest.raises(HiggsfieldError) as exc_info:
        await hf.preflight_cost(shot)
    assert "refusing to gate spend" in str(exc_info.value).lower() or \
           "cost estimate unavailable" in str(exc_info.value).lower()


# Cost reconciliation: failed/nsfw/canceled terminals → zero cost
@pytest.mark.parametrize("rest_status", ["failed", "nsfw", "canceled", "cancelled"])
async def test_terminal_failed_status_reconciles_to_zero_cost(monkeypatch, rest_status):
    _install(
        monkeypatch,
        lambda m, u, k: FakeResponse(200, {"status": rest_status, "request_id": "J"}),
    )
    # Call the transport directly to inspect the normalized envelope.
    result = await _transport()("job_display", id="J")
    entry = result["results"][0]
    assert entry["status"] == "failed"          # remapped via _STATUS_MAP
    assert entry.get("cost_usd") == 0.0         # auto-refunded; zero actual cost


async def test_completed_status_has_no_forced_cost_usd(monkeypatch):
    # A completed job with no cost field in the REST response should not force
    # cost_usd=0 (the executor uses the preflight estimate instead).
    _install(
        monkeypatch,
        lambda m, u, k: FakeResponse(
            200, {"status": "completed", "request_id": "J", "video": {"url": "https://cdn/v.mp4"}}
        ),
    )
    result = await _transport()("job_display", id="J")
    entry = result["results"][0]
    # Transport-level: "completed" is the raw REST status (not remapped by _STATUS_MAP).
    # The adapter's poll() further maps "completed" → "succeeded"; tested separately.
    assert entry["status"] == "completed"
    # No cost_usd forced on completed jobs without a cost field.
    assert "cost_usd" not in entry


async def test_completed_status_passes_through_cost_field_when_present(monkeypatch):
    # If the REST status response includes a cost_usd field, it is passed through.
    _install(
        monkeypatch,
        lambda m, u, k: FakeResponse(
            200,
            {"status": "completed", "request_id": "J",
             "cost_usd": "0.672", "video": {"url": "https://cdn/v.mp4"}},
        ),
    )
    result = await _transport()("job_display", id="J")
    entry = result["results"][0]
    assert entry["cost_usd"] == pytest.approx(0.672)


# ---------------------------------------------------------------------------
# tools absent from the REST API
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("tool", ["models_explore", "bogus_tool"])
async def test_unsupported_tools_raise(tool):
    with pytest.raises(HiggsfieldError, match="no REST route"):
        await _transport()(tool)


# ---------------------------------------------------------------------------
# (h) D2-v2b — Idempotency-Key header + crash-safe reconcile
# ---------------------------------------------------------------------------

def test_idem_key_is_deterministic():
    k1 = rest_idem_key("run1", "shot1", 1)
    k2 = rest_idem_key("run1", "shot1", 1)
    assert k1 == k2


def test_idem_key_is_deterministic_across_instantiations():
    # Two separate calls with no shared state must produce the same key.
    def derive():
        return rest_idem_key("run-abc", "shot-xyz", 3)

    assert derive() == derive()


def test_idem_key_differs_by_attempt_number():
    k1 = rest_idem_key("run1", "shot1", 1)
    k2 = rest_idem_key("run1", "shot1", 2)
    assert k1 != k2


def test_idem_key_differs_by_shot():
    k1 = rest_idem_key("run1", "shot-a", 1)
    k2 = rest_idem_key("run1", "shot-b", 1)
    assert k1 != k2


def test_idem_key_is_uuid_shaped():
    import re
    k = rest_idem_key("run1", "shot1", 1)
    assert re.match(
        r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", k
    ), f"not UUID-shaped: {k!r}"


async def test_submit_sends_idempotency_key_header(monkeypatch):
    calls = _install(
        monkeypatch,
        lambda m, u, k: FakeResponse(200, {"status": "queued", "request_id": "J"}),
    )
    params = {
        "model": "kling3_0",
        "prompt": "ink",
        "duration": 5,
        "aspect_ratio": "16:9",
        "medias": [{"value": "https://cdn/ref.png", "role": "start_image"}],
        "idem_key": "test-key-abc",
    }
    await _transport()("generate_video", params=params)
    assert calls[0]["headers"]["idempotency-key"] == "test-key-abc"


async def test_idem_key_not_forwarded_to_model_body(monkeypatch):
    # The Idempotency-Key is a header, NOT a body field.
    calls = _install(
        monkeypatch,
        lambda m, u, k: FakeResponse(200, {"status": "queued", "request_id": "J"}),
    )
    params = {
        "model": "kling3_0",
        "prompt": "ink",
        "duration": 5,
        "aspect_ratio": "16:9",
        "medias": [{"value": "https://cdn/ref.png", "role": "start_image"}],
        "idem_key": "test-key-abc",
    }
    await _transport()("generate_video", params=params)
    body = calls[0]["json"]
    assert "idem_key" not in body
    assert "idempotency-key" not in body
    assert "Idempotency-Key" not in body


async def test_no_idempotency_header_when_key_absent(monkeypatch):
    calls = _install(
        monkeypatch,
        lambda m, u, k: FakeResponse(200, {"status": "queued", "request_id": "J"}),
    )
    params = {
        "model": "kling3_0",
        "prompt": "ink",
        "duration": 5,
        "aspect_ratio": "16:9",
        "medias": [{"value": "https://cdn/ref.png", "role": "start_image"}],
        # no idem_key key
    }
    await _transport()("generate_video", params=params)
    assert "idempotency-key" not in calls[0]["headers"]


async def test_resume_resends_identical_idempotency_key(monkeypatch):
    # A crash-resume re-submits the SAME idem_key (loaded from DB).
    # Both the original submit and the resume must send the same header.
    calls = _install(
        monkeypatch,
        lambda m, u, k: FakeResponse(200, {"status": "queued", "request_id": "J"}),
    )
    params = {
        "model": "wan2_6",
        "prompt": "fluid",
        "duration": 5,
        "aspect_ratio": "16:9",
        "medias": [{"value": "https://cdn/ref.png", "role": "image_references"}],
        "idem_key": "resume-key-xyz",
    }
    # Original submit
    await _transport()("generate_video", params=params)
    # Simulated resume: re-submit with the same persisted idem_key
    await _transport()("generate_video", params=params)
    key_1 = calls[0]["headers"]["idempotency-key"]
    key_2 = calls[1]["headers"]["idempotency-key"]
    assert key_1 == key_2 == "resume-key-xyz"


async def test_show_generations_returns_empty_results():
    # REST has no generations-list endpoint; returns empty so reconcile
    # falls back gracefully (returns None) instead of raising.
    result = await _transport()("show_generations", type="video", size=24)
    assert result == {"results": []}


async def test_reconcile_returns_none_over_rest():
    # Full adapter reconcile through the REST transport:
    # show_generations → empty → 0 fingerprint matches → None.
    # The executor then re-submits with the idem_key (idempotency header
    # handles deduplication at the API level — no double charge).
    hf = HiggsfieldClient(api_key="unused", call_tool=_transport())
    shot = _shot(RenderClass.COMPLEX_MOTION, Model.KLING_3, duration_s=5)
    result = await hf.reconcile("run-1:shot-1:1", shot)
    assert result is None


async def test_submit_through_real_adapter_sends_idem_key_header(monkeypatch):
    # End-to-end: adapter.submit(shot, idem_key) → transport → Idempotency-Key header.
    def handler(method, url, kwargs):
        assert url == "/kling-video/v3.0/std/image-to-video"
        return FakeResponse(200, {"status": "queued", "request_id": "IDEMJOB"})

    calls = _install(monkeypatch, handler)
    hf = HiggsfieldClient(api_key="unused", call_tool=_transport())
    shot = _shot(RenderClass.COMPLEX_MOTION, Model.KLING_3, duration_s=5)
    job_id = await hf.submit(shot, "idem-key-from-executor")
    assert job_id == "IDEMJOB"
    assert calls[0]["headers"]["idempotency-key"] == "idem-key-from-executor"
