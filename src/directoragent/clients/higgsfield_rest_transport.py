"""REST transport for the Higgsfield adapter (D2-v2b / D5).

Revised against the expanded Higgsfield Cloud API: four real models on
api.higgsfield.ai, each mapped to a specific render_class with its own
request body shape. The DoP placeholder from D2 is retired.

Contract (D2-v2b — adds Idempotency-Key header support; D5 — real cost preflight):
  - base https://api.higgsfield.ai, auth `Authorization: Key KEY_ID:KEY_SECRET`
  - submit  POST /{endpoint_id} — the endpoint IS the path;
    Idempotency-Key header (1–255 visible ASCII, no whitespace; UUID recommended)
    causes the API to deduplicate: a re-submit with the same key returns the
    original request_id, no double charge.  Reusing the key with DIFFERENT body
    parameters returns 422.  No fixed expiry; request data retained 7 days
    (expires_after default 604800 s).  Intended for retrying on timeout/5xx.
  - poll   GET  /requests/{request_id}/status
  - cancel POST /requests/{request_id}/cancel
  - estimate POST /estimate/{endpoint_id} — same body as submit (sans image)
    → {"usd": "<string dollar amount>"}.  No-spend; primary cost preflight (D5).
    Cost unit is USD.  Falls back to REST_COST_PER_SECOND static rates with a
    WARNING if the call fails (network, unexpected shape).
  - completed FLAT response: {"status":"completed","request_id":..,
    "video":{"url":..}} — video asset at video.url (unchanged from D2)
  - status vocabulary: queued|in_progress (running), completed (succeeded),
    nsfw|failed (failed; BOTH refund credits — zero cost on these terminals).
  - upload POST /files/generate-upload-url {content_type}
    -> {upload_url, public_url}, PUT the bytes, then the public_url is the
    generation input.

COST RECONCILIATION (D5): The status endpoint is the authoritative per-request
cost figure.  nsfw / failed / canceled / cancelled terminals are auto-refunded
(zero actual cost); the normalized job entry carries cost_usd=0.0 for those.
Do NOT use /models/usage for reconciliation (docs warn it lags and is not a
billing record).  REST_COST_PER_SECOND is now FALLBACK ONLY (estimate fails).

FOUR REST MODELS — one per render_class (D2-v2a confirmed schemas):
  FACE           → Seedance 2.0  bytedance/seedance-2.0/reference-to-video
                   body: {image_urls:[url], prompt, duration(4-15), resolution,
                           aspect_ratio, generate_audio:false}
  COMPLEX_MOTION → Kling 3.0 Std kling-video/v3.0/std/image-to-video
                   body: {image_url:str, prompt, duration(3-15), sound:"off",
                           cfg_scale:0.5}
  WIDE_ENVIRONMENT→ Seedance 2.5 bytedance/seedance-2.5/reference-to-video
                   body: {image_urls:[url], prompt, duration(4-30), resolution,
                           aspect_ratio, bitrate_mode:"high", generate_audio:false}
                   NOTE: planner clamps duration to Veo's {4,6,8} — valid
                   subset of [4,30]; the REST model supports a wider range.
  ABSTRACT_FLUID → Wan 2.6       wan/v2.6/image-to-video
                   body: {image_url:str, prompt, duration:{5,10,15}, resolution}
                   NOTE: planner snaps duration to {5,10,15} via
                   clamp_duration(WAN_2_6), so it arrives already snapped.

TWO CATALOGS, one seam: the MCP connector still exposes a different set
(Seedance/Kling/Veo/Wan via the MCP plus-plan); the REST Cloud API exposes
the models above with a separate credit pool. The two catalogs overlap
(Seedance/Kling/Wan appear in both) but are reached through different
endpoints and have different credit pools.

The adapter (clients/higgsfield.py) was written against the MCP wire shapes
(P12.4). To keep it shape-stable across transports, ALL REST->MCP
normalization lives HERE — the adapter never learns it is talking to REST.

NO live call: api.higgsfield.ai is blocked by the sandbox egress proxy;
all tests stub httpx.AsyncClient.request against the recorded D2-v2a shapes.
"""

import hashlib
import logging
import mimetypes
from collections.abc import Callable
from typing import Any, NamedTuple

import httpx

from directoragent.clients.higgsfield import MODEL_CATALOG_ID, HiggsfieldError
from directoragent.routing import ROUTING
from directoragent.schema import Model, RenderClass

log = logging.getLogger(__name__)


def rest_idem_key(run_id: str, shot_id: str, attempt_number: int) -> str:
    """Deterministic idempotency key for (run_id, shot_id, attempt_number).

    Derivation: SHA-256 of the canonical UTF-8 string
    "{run_id}:{shot_id}:{attempt_number}", formatted as a UUID-shaped hex
    string (8-4-4-4-12, 36 chars total).

    Key format rule (confirmed from Higgsfield docs): 1–255 visible ASCII
    characters, no whitespace; UUID recommended. The 36-char UUID-shaped hex
    produced here satisfies this constraint.

    IMPORTANT — reusing a key with DIFFERENT parameters returns HTTP 422.
    This is why the key is bound to (run_id, shot_id, attempt_number): every
    quality-retry attempt gets a different attempt_number → a different key →
    no cross-attempt deduplication conflict.

    Validity / expiry: the Higgsfield docs do NOT publish a fixed expiry for
    the idempotency key itself. The key is intended for retrying an ambiguous
    timeout, network failure, or 5xx — i.e., hold the key stable until the
    initial response is received. Request DATA is retained for 7 days
    (expires_after default 604800 s); the deduplication window is within that
    envelope. For crash-recovery the key is stored in the DB before submit, so
    it is always available on resume regardless of process restart.

    The same triple always produces the same key across process restarts,
    because the inputs are all persisted (run_id and shot_id are DB primary
    keys; attempt_number is the quality-retry counter stored on the Attempt
    row).
    """
    raw = f"{run_id}:{shot_id}:{attempt_number}".encode()
    h = hashlib.sha256(raw).hexdigest()  # 64 lowercase hex chars
    # UUID-shaped: 8-4-4-4-12 (first 32 hex chars of the digest used)
    return f"{h[:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:32]}"


# tool -> (method, path template). {endpoint_id}/{id} filled per call.
_ROUTES: dict[str, tuple[str, str]] = {
    "generate_video": ("POST", "/{endpoint_id}"),
    "estimate": ("POST", "/estimate/{endpoint_id}"),
    "job_display": ("GET", "/requests/{id}/status"),
    "cancel": ("POST", "/requests/{id}/cancel"),
    "media_upload": ("POST", "/files/generate-upload-url"),
}


def _image_url_from_params(params: dict) -> str | None:
    """Extract the reference image URL from MCP-shaped generate params.

    The adapter's _generate_params writes medias[0]["value"] as the media_id,
    which over REST is always a public URL (media_import_url passthrough or
    _upload_local's public_url).
    """
    medias = params.get("medias") or []
    return medias[0].get("value") if medias else None


def _seedance_20_body(params: dict) -> dict:
    """Seedance 2.0 (FACE) — bytedance/seedance-2.0/reference-to-video.

    image_urls is an ARRAY; duration clamp [4,15] applied by the planner.
    """
    return {
        "image_urls": [_image_url_from_params(params)],
        "prompt": params.get("prompt"),
        "duration": int(params.get("duration") or 5),
        "resolution": "720p",
        "aspect_ratio": params.get("aspect_ratio", "16:9"),
        "generate_audio": False,
    }


def _kling_30_body(params: dict) -> dict:
    """Kling 3.0 Std (COMPLEX_MOTION) — kling-video/v3.0/std/image-to-video.

    image_url is a STRING; duration clamp [3,15] applied by the planner.
    """
    return {
        "image_url": _image_url_from_params(params),
        "prompt": params.get("prompt"),
        "duration": int(params.get("duration") or 5),
        "sound": "off",
        "cfg_scale": 0.5,
    }


def _seedance_25_body(params: dict) -> dict:
    """Seedance 2.5 (WIDE_ENVIRONMENT) — bytedance/seedance-2.5/reference-to-video.

    image_urls is an ARRAY; duration range [4,30]. The planner uses Veo 3.1's
    allowed set {4,6,8} for WIDE_ENVIRONMENT shots — a valid subset of [4,30].
    """
    return {
        "image_urls": [_image_url_from_params(params)],
        "prompt": params.get("prompt"),
        "duration": int(params.get("duration") or 6),
        "resolution": "720p",
        "aspect_ratio": params.get("aspect_ratio", "16:9"),
        "bitrate_mode": "high",
        "generate_audio": False,
    }


def _wan_26_body(params: dict) -> dict:
    """Wan 2.6 (ABSTRACT_FLUID) — wan/v2.6/image-to-video.

    image_url is a STRING; duration must be one of {5,10,15}. The planner
    snaps it via clamp_duration(WAN_2_6), so it arrives already snapped.
    """
    return {
        "image_url": _image_url_from_params(params),
        "prompt": params.get("prompt"),
        "duration": int(params.get("duration") or 5),
        "resolution": "720p",
    }


class RestModel(NamedTuple):
    endpoint_id: str                        # the submit path, POST /{endpoint_id}
    build_body: Callable[[dict], dict]      # MCP params -> REST request body


REST_MODEL_CATALOG: dict[RenderClass, RestModel] = {
    RenderClass.FACE: RestModel(
        endpoint_id="bytedance/seedance-2.0/reference-to-video",
        build_body=_seedance_20_body,
    ),
    RenderClass.COMPLEX_MOTION: RestModel(
        endpoint_id="kling-video/v3.0/std/image-to-video",
        build_body=_kling_30_body,
    ),
    RenderClass.WIDE_ENVIRONMENT: RestModel(
        endpoint_id="bytedance/seedance-2.5/reference-to-video",
        build_body=_seedance_25_body,
    ),
    RenderClass.ABSTRACT_FLUID: RestModel(
        endpoint_id="wan/v2.6/image-to-video",
        build_body=_wan_26_body,
    ),
}

# REST-specific cost projection (USD per second of generated video).
# CONFIRMED from published pricing (D2-v2a):
#   Kling 3.0 Std: $0.112/s
#   Seedance 2.5:  $0.0738/s
# UNCONFIRMED — routing.py placeholder used; calibrate before trusting --max-cost:
#   Seedance 2.0:  $0.10/s  (routing.py Model.SEEDANCE_2 placeholder)
#   Wan 2.6:       $0.08/s  (routing.py Model.WAN_2_6 placeholder)
REST_COST_PER_SECOND: dict[RenderClass, float] = {
    RenderClass.FACE: 0.10,               # Seedance 2.0 — UNCONFIRMED placeholder
    RenderClass.COMPLEX_MOTION: 0.112,    # Kling 3.0 Std — confirmed published rate
    RenderClass.WIDE_ENVIRONMENT: 0.0738, # Seedance 2.5 — confirmed published rate
    RenderClass.ABSTRACT_FLUID: 0.08,    # Wan 2.6 — UNCONFIRMED placeholder
}

# MCP catalog id -> render_class / Model: pure data reads of frozen tables
# so the routing FUNCTION is never called (invariant #3).
_MCP_ID_TO_RENDER_CLASS: dict[str, RenderClass] = {
    MODEL_CATALOG_ID[model]: rc for rc, (model, _reason) in ROUTING.items()
}
_MCP_ID_TO_MODEL: dict[str, Model] = {v: k for k, v in MODEL_CATALOG_ID.items()}

# REST status -> adapter vocabulary.
# nsfw/canceled/cancelled are REST-specific terminals not in the MCP _FAILED set;
# without this remapping they'd hit the defensive unknown->running branch and poll
# forever. `canceled` (cancel endpoint terminal) also folds to failed.
_STATUS_MAP: dict[str, str] = {
    "nsfw": "failed",
    "canceled": "failed",
    "cancelled": "failed",
}


class HiggsfieldRestTransport:
    """Async `call_tool` callable backed by the Higgsfield Cloud REST API.

    Inject as HiggsfieldClient(api_key, call_tool=HiggsfieldRestTransport(...)).
    Raises httpx.HTTPStatusError UNSWALLOWED on 4xx/5xx so the adapter's
    tenacity classifier keeps working (5xx/timeout retried, 4xx immediate).
    """

    def __init__(
        self,
        key_id: str,
        key_secret: str,
        base_url: str = "https://api.higgsfield.ai",
    ):
        if not key_id or not key_secret:
            raise HiggsfieldError(
                "HiggsfieldRestTransport needs both key_id and key_secret "
                "(REST auth is `Authorization: Key KEY_ID:KEY_SECRET`)"
            )
        # One shared client; 120s timeout matches the SDK default.
        # raise_for_status is called per-request so transport errors reach the
        # adapter's tenacity seam.
        self._client = httpx.AsyncClient(
            base_url=base_url,
            timeout=120.0,
            headers={
                "Authorization": f"Key {key_id}:{key_secret}",
                "Content-Type": "application/json",
            },
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    # --- the call_tool seam -------------------------------------------------
    async def __call__(self, tool: str, **params: Any) -> dict:
        if tool == "generate_video":
            return await self._generate_video(params)
        if tool == "job_display":
            return await self._job_display(params)
        if tool == "cancel":
            return await self._cancel(params)
        if tool == "media_upload":
            return await self._media_upload(params)
        if tool == "media_import_url":
            return self._media_import_url(params)
        if tool == "media_confirm":
            return self._media_confirm(params)
        if tool == "show_generations":
            # The REST API has no generations-list endpoint; return empty so
            # the adapter's fingerprint reconcile finds zero matches and
            # returns None.  This is intentional: REST crash-recovery does NOT
            # use history lookup.  The executor receives None, re-submits with
            # the same persisted idem_key, and the Idempotency-Key header causes
            # the API to deduplicate — returning the original request_id with no
            # double charge.  MCP transport still uses fingerprint reconcile;
            # both paths recover correctly behind the same Protocol signature.
            return {"results": []}
        if tool == "models_explore":
            raise HiggsfieldError(
                f"no REST route for tool {tool!r} — catalog discovery needs the "
                "agent-mediated MCP transport"
            )
        raise HiggsfieldError(f"no REST route for tool {tool!r}")

    # --- HTTP boundary ------------------------------------------------------
    async def _request(
        self, method: str, path: str, *, json: Any = None, extra_headers: dict | None = None
    ) -> Any:
        resp = await self._client.request(method, path, json=json, headers=extra_headers)
        resp.raise_for_status()  # 4xx/5xx -> httpx.HTTPStatusError, unswallowed
        return resp.json()

    # --- per-tool handlers + normalization ----------------------------------
    async def _generate_video(self, params: dict) -> dict:
        body = dict(params.get("params") or {})
        mcp_model_id = body.get("model")
        # idem_key is threaded through by the adapter's submit(); REST reads it
        # as the Idempotency-Key header; MCP tools ignore the unknown field.
        idem_key: str | None = body.pop("idem_key", None)
        if body.pop("get_cost", False):
            return await self._estimate_cost(mcp_model_id, body)
        rest_model = self._rest_model_for(mcp_model_id)
        method, tmpl = _ROUTES["generate_video"]
        path = tmpl.format(endpoint_id=rest_model.endpoint_id)
        extra_headers = {"Idempotency-Key": idem_key} if idem_key else None
        rest = await self._request(method, path, json=rest_model.build_body(body), extra_headers=extra_headers)
        return self._normalize_job(rest)

    def _rest_model_for(self, mcp_model_id: str | None) -> RestModel:
        render_class = _MCP_ID_TO_RENDER_CLASS.get(mcp_model_id or "")
        if render_class is None:
            raise HiggsfieldError(
                f"unknown MCP catalog model id {mcp_model_id!r} — cannot map "
                "to a REST model"
            )
        return REST_MODEL_CATALOG[render_class]

    async def _estimate_cost(self, mcp_model_id: str | None, mcp_params: dict) -> dict:
        """Real cost preflight via POST /estimate/{endpoint_id} (D5).

        Sends the same model body the real submit would use (minus null image
        fields — cost is model/duration-driven, not image-driven).  Parses
        {"usd": "<string>"} → float.  Cost unit is USD.

        On any failure (network error, non-200, missing/malformed usd field),
        logs a WARNING and falls back to _static_cost() so plan-review never
        hard-fails on a cost lookup.
        """
        render_class = _MCP_ID_TO_RENDER_CLASS.get(mcp_model_id or "")
        if render_class is None:
            raise HiggsfieldError(
                f"unknown MCP catalog model id {mcp_model_id!r} — cannot "
                "estimate REST cost"
            )
        rest_model = REST_MODEL_CATALOG[render_class]
        # Build the model body and strip null image fields; cost is not
        # image-dependent (confirmed: MCP get_cost works without media).
        raw_body = rest_model.build_body(mcp_params)
        estimate_body = {
            k: v for k, v in raw_body.items()
            if v is not None and v != [None]
        }
        method, tmpl = _ROUTES["estimate"]
        path = tmpl.format(endpoint_id=rest_model.endpoint_id)
        try:
            resp = await self._request(method, path, json=estimate_body)
            usd_str = resp.get("usd")
            if usd_str is None:
                raise ValueError(f"estimate response missing 'usd' field: {resp!r}")
            usd = float(usd_str)
        except Exception as exc:
            log.warning(
                "REST /estimate/%s failed (%s); falling back to static rate",
                rest_model.endpoint_id, exc,
            )
            return self._static_cost(mcp_model_id, mcp_params)
        # Return in the same {"cost":{"credits":N,...}} shape the adapter reads,
        # with the USD value stored there (REST cost unit is USD, not credits).
        return {"cost": {"credits": usd, "credits_exact": usd}}

    def _static_cost(self, mcp_model_id: str | None, body: dict) -> dict:
        """FALLBACK ONLY (D5) — real preflight is _estimate_cost().

        Used when POST /estimate/{endpoint_id} fails.  Uses REST_COST_PER_SECOND
        (confirmed rates for Kling 3.0 / Seedance 2.5; routing.py placeholders
        for Seedance 2.0 / Wan 2.6 — calibrate those before trusting --max-cost
        in REST mode).  Cost unit is USD (stored in the "credits" field because
        that is what the adapter's preflight_cost() reads).
        """
        render_class = _MCP_ID_TO_RENDER_CLASS.get(mcp_model_id or "")
        if render_class is None:
            raise HiggsfieldError(
                f"unknown MCP catalog model id {mcp_model_id!r} — cannot "
                "estimate REST cost"
            )
        rate = REST_COST_PER_SECOND[render_class]
        est = rate * float(body.get("duration") or 0)
        return {"cost": {"credits": est, "credits_exact": est}}

    async def _job_display(self, params: dict) -> dict:
        job_id = params["id"]
        method, tmpl = _ROUTES["job_display"]
        rest = await self._request(method, tmpl.format(id=job_id))
        return self._normalize_job(rest, fallback_id=job_id)

    async def _cancel(self, params: dict) -> dict:
        job_id = params["id"]
        method, tmpl = _ROUTES["cancel"]
        return await self._request(method, tmpl.format(id=job_id))

    async def _media_upload(self, params: dict) -> dict:
        # Adapter calls media_upload(filename=...) only; REST needs a
        # content_type, so derive it from the extension.
        filename = params.get("filename", "upload.bin")
        content_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"
        method, path = _ROUTES["media_upload"]
        rest = await self._request(method, path, json={"content_type": content_type})
        # REST returns {upload_url, public_url} — no media_id and no confirm
        # step. After the adapter PUTs the bytes, the public_url IS the
        # generation input (it flows through medias[].value into the REST body
        # as image_url/image_urls), so it stands in for the adapter's media_id.
        # Normalize to the MCP "uploads" shape the adapter's _upload_local
        # parses (CLAUDE.md P12.4).
        upload_url = rest.get("upload_url")
        public_url = rest.get("public_url")
        if not upload_url or not public_url:
            raise HiggsfieldError(
                f"generate-upload-url response missing url(s): {rest!r}"
            )
        return {
            "uploads": [
                {
                    "upload_url": upload_url,
                    "media_id": public_url,
                    "url": public_url,
                    "content_type": content_type,
                }
            ]
        }

    def _media_import_url(self, params: dict) -> dict:
        # REST has no import step: a public URL goes straight into the request
        # body's image_url / image_urls. Normalize to the MCP media_import_url
        # shape (media_id key) with the URL as the reference id — no network call.
        url = params["url"]
        return {"media_id": url, "type": params.get("type", "image"), "source_url": url}

    def _media_confirm(self, params: dict) -> dict:
        # REST upload (PUT to the presigned url) needs no confirm step.
        # No-op that echoes the id for shape stability.
        return {"media_id": params.get("media_id"), "status": "confirmed"}

    # --- envelope normalization (the heart of transport-shape-stability) ----
    def _normalize_job(self, rest: Any, fallback_id: str | None = None) -> dict:
        """Flat REST response -> the {"results":[{...}]} envelope the adapter
        expects (via _job_entry()). Status remapped via _STATUS_MAP; asset URL
        from video.url (falling back to images[0].url) goes to
        results[0].results.rawUrl (the shape adapter.fetch_result reads).

        Cost reconciliation (D5): terminal failed/nsfw/canceled statuses are
        auto-refunded by Higgsfield — zero actual cost.  The normalized entry
        carries cost_usd=0.0 for those terminals so the executor can reconcile
        after polling.  The status endpoint is the authoritative cost source.
        """
        if not isinstance(rest, dict):
            raise HiggsfieldError(f"unexpected REST job response: {rest!r}")
        raw_status = str(rest.get("status", "") or "").strip().lower()
        status = _STATUS_MAP.get(raw_status, raw_status)
        job_id = rest.get("request_id") or fallback_id
        entry: dict[str, Any] = {"id": job_id, "status": status}

        url = None
        video = rest.get("video")
        images = rest.get("images")
        if isinstance(video, dict) and video.get("url"):
            url = video["url"]
        elif isinstance(images, list) and images and isinstance(images[0], dict):
            url = images[0].get("url")
        if url:
            entry["results"] = {"rawUrl": url}

        # Cost reconciliation: failed/nsfw/canceled terminals are auto-refunded
        # (zero actual cost).  Pass through cost from the status response when
        # present (field name TBD by the live API; included when the response
        # carries it).  Completed with no cost field: executor uses preflight.
        _terminal_zero_cost = {"failed", "nsfw", "canceled", "cancelled"}
        if status in _terminal_zero_cost:
            entry["cost_usd"] = 0.0
        else:
            raw_cost = rest.get("cost_usd") or rest.get("credits")
            if raw_cost is not None:
                try:
                    entry["cost_usd"] = float(raw_cost)
                except (TypeError, ValueError):
                    pass

        return {"results": [entry]}
