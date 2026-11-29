"""NVIDIA vision and plan providers via integrate.api.nvidia.com.

Best-split configuration (both free, pre-authenticated via the session proxy):
  Phase 1 — vision extraction : NvidiaVisionProvider
              model            : nemotron-3.5-super-vl-120b-a12b  (multimodal, 120B)
  Phase 2 — planning          : NvidiaPlanProvider
              model            : nemotron-3-ultra-550b-a55b        (text-only, 550B MoE)

The 550B MoE is the highest-quality creative/reasoning model available free on
the NVIDIA API; handing it the structured SceneModel text (already extracted by
the vision model) gives stronger shot prompts than a single multimodal call.
"""

from directoragent.vision_providers import _encode_image

NVIDIA_BASE_URL = "https://integrate.api.nvidia.com/v1"
NVIDIA_VISION_MODEL = "nvidia/nemotron-3.5-super-vl-120b-a12b"
NVIDIA_PLAN_MODEL = "nvidia/nemotron-3-ultra-550b-a55b"


def _make_client():
    from openai import AsyncOpenAI
    return AsyncOpenAI(base_url=NVIDIA_BASE_URL, api_key="dummy")


class NvidiaVisionProvider:
    """Phase 1: multimodal — sends the image to the 120B VL model."""

    def __init__(self, model: str = NVIDIA_VISION_MODEL):
        self._model = model
        self._client = _make_client()

    async def complete(self, image_path: str, prompt: str) -> str:
        data, media_type = _encode_image(image_path)
        resp = await self._client.chat.completions.create(
            model=self._model,
            max_tokens=1024,
            messages=[{
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {"type": "image_url",
                     "image_url": {"url": f"data:{media_type};base64,{data}"}},
                ],
            }],
        )
        return resp.choices[0].message.content or ""


class NvidiaPlanProvider:
    """Phase 2: text-only 550B MoE — SceneModel already embedded in the prompt."""

    def __init__(self, model: str = NVIDIA_PLAN_MODEL):
        self._model = model
        self._client = _make_client()

    async def complete(self, image_path: str, prompt: str) -> str:
        # image_path intentionally unused — the scene description is in the prompt text
        resp = await self._client.chat.completions.create(
            model=self._model,
            max_tokens=4096,
            messages=[{"role": "user", "content": prompt}],
        )
        return resp.choices[0].message.content or ""
