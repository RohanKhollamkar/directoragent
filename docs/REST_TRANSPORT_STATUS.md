# REST Transport Status

`HiggsfieldRestTransport` (`clients/higgsfield_rest_transport.py`) — living
reference for the Cloud REST API contract and implementation status.

---

## Base URL and auth

| Item | Value |
|---|---|
| Host | `https://api.higgsfield.ai` |
| Auth header | `Authorization: Key KEY_ID:KEY_SECRET` |
| Config vars | `HIGGSFIELD_KEY_ID`, `HIGGSFIELD_KEY_SECRET`, `HIGGSFIELD_BASE_URL` |

Selected in pipeline real-mode when both `HIGGSFIELD_KEY_ID` and
`HIGGSFIELD_KEY_SECRET` are set. Additive — the agent-mediated MCP path is
untouched.

---

## Routes (confirmed D2-v2a/D2-v2b/D5)

| Tool | Method | Path |
|---|---|---|
| `generate_video` | POST | `/{endpoint_id}` |
| `estimate` | POST | `/estimate/{endpoint_id}` |
| `job_display` | GET | `/requests/{request_id}/status` |
| `cancel` | POST | `/requests/{request_id}/cancel` |
| `media_upload` | POST | `/files/generate-upload-url` |
| `media_import_url` | — | no-op passthrough (public URL → body direct) |
| `show_generations` | — | returns `{"results":[]}` (no REST endpoint exists) |

---

## Model catalog (D2-v2a — all four render_classes mapped)

| RenderClass | Endpoint | Image field | Key body fields |
|---|---|---|---|
| `FACE` | `bytedance/seedance-2.0/reference-to-video` | `image_urls: [url]` | `generate_audio:false`, duration 4–15 |
| `COMPLEX_MOTION` | `kling-video/v3.0/std/image-to-video` | `image_url: str` | `sound:"off"`, `cfg_scale:0.5`, duration 3–15 |
| `WIDE_ENVIRONMENT` | `bytedance/seedance-2.5/reference-to-video` | `image_urls: [url]` | `bitrate_mode:"high"`, `generate_audio:false`, duration 4–30 |
| `ABSTRACT_FLUID` | `wan/v2.6/image-to-video` | `image_url: str` | `resolution:"720p"`, duration {5,10,15} |

Motion is folded into the prompt text — never sent as a REST parameter.

---

## Cost preflight (D5/D5b — real estimate endpoint, fail-closed)

**Only source**: `POST /estimate/{endpoint_id}` with the same body the real
submit would send (null image fields stripped — cost is model/duration-driven).
Response: `{"usd": "<string dollar amount>"}`. Cost unit is **USD**.

**Fail-closed (D5b)**: there is **no static fallback**. If `/estimate/` fails
(network/5xx after tenacity retries, missing or unparseable `usd` field), the
transport raises `HiggsfieldError("cost estimate unavailable; refusing to gate
spend on an approximation")`. The pipeline converts this to
`CostPreviewUnavailableError` which the CLI and web layer catch as a clean named
error — not a silent approximation and not an opaque 500.

**Rationale**: a spend gate must not proceed on a fabricated cost. The two
unconfirmed static rates from D5 (`FACE` Seedance 2.0 / `ABSTRACT_FLUID` Wan 2.6)
were arbitrary placeholders — presenting them as a fallback on a spend gate
risked a budget decision on a fabricated number. The `REST_COST_PER_SECOND`
table and `_static_cost()` method have been deleted.

**Cost reconciliation**: `nsfw` / `failed` / `canceled` / `cancelled` terminals
are auto-refunded by Higgsfield (zero actual cost). The normalized job entry
carries `cost_usd=0.0` for those statuses so the executor can reconcile after
polling. The status endpoint is the authoritative per-request cost figure.
Do NOT use `/models/usage` for reconciliation (docs warn it lags and is not a
billing record).

---

## Idempotency (D2-v2b)

`Idempotency-Key: <key>` sent on every `POST /{endpoint_id}`.

**Key format** (confirmed from Higgsfield docs): 1–255 visible ASCII characters,
no whitespace. UUID recommended. Our derivation produces a 36-char UUID-shaped
hex string — satisfies the constraint.

**Key derivation** (`rest_idem_key(run_id, shot_id, attempt_number)`):
SHA-256 of `"{run_id}:{shot_id}:{attempt_number}"` formatted as 8-4-4-4-12
UUID-shaped hex. Deterministic across process restarts; attempt_number
differentiates quality-retry attempts.

**Expiry / validity**: the Higgsfield docs do NOT publish a fixed key expiry.
The key is intended for retrying on timeout, network failure, or 5xx — hold it
stable until the initial response is received. Request data is retained for 7
days (`expires_after` default 604800 s); the deduplication window is within
that envelope.

**Reuse with different params → 422.** Keys are scoped per attempt (the
attempt_number in the derivation ensures uniqueness across quality retries).

---

## Crash-recovery (D2-v2b — limitation retired)

| Path | Mechanism |
|---|---|
| MCP transport | Fingerprint reconcile via `show_generations` — matches on `{model, prompt}` |
| REST transport | Idempotent re-submit — `show_generations` returns `{}` (no endpoint), reconcile returns `None`, executor re-submits with same `idem_key`, API deduplicates |

The "loud failure on REST resume" limitation from D2-v2a is **retired**.

Both paths sit behind the same `reconcile(idem_key, shot) → str | None` Protocol
signature. The executor's resume logic is transport-agnostic.

---

## Response envelope

REST responses are **flat** (`{status, request_id, video:{url}}`), not the MCP
`{"results":[…]}` wrapper. The transport normalizes all REST responses to the
MCP envelope shape before returning to the adapter.

**Status vocabulary:**

| REST status | Adapter vocab |
|---|---|
| `queued`, `in_progress` | `running` |
| `completed` | `succeeded` |
| `nsfw`, `failed`, `canceled`, `cancelled` | `failed` |
| anything else | `running` (defensive) |

`nsfw` and `failed` both refund credits.

---

## Known limitations

| Item | Status |
|---|---|
| `reconcile()` history lookup over REST | Not available — no generations-list endpoint. Recovery via idempotent re-submit (see above). |
| `models_explore` over REST | Raises `HiggsfieldError` — use the MCP transport for catalog discovery. |
| `_upload_local` presigned PUT | Shape-verified; blocked in Claude sandbox by egress proxy (CONNECT 403). Verify in a deployed container. |
| First live paid REST submit | ⬜ OPEN (spend) — needs funded `api.higgsfield.ai` credits. |
| "No REST cost endpoint" limitation | ✅ **RETIRED (D5)** — `POST /estimate/{endpoint_id}` is the primary preflight. |
| "Static cost fallback" limitation | ✅ **RETIRED (D5b)** — fail-closed; `REST_COST_PER_SECOND` and `_static_cost()` deleted. |
