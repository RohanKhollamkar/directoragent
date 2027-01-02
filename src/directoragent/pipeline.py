"""Pipeline wiring (STEP 9).

The single composition root: it constructs the store, selects providers and
adapters (the ONE place mock vs real is decided — phases never branch on
mock_mode), then drives vision -> plan -> (cost gate) -> execute -> assemble.

Real adapters (HiggsfieldClient, ClipDriftScorer) are imported lazily inside
the non-mock branch so that mock mode — and therefore CI — never imports torch
or open_clip.  HiggsfieldError is imported at the top level (it only pulls in
httpx/tenacity, no torch) so CostPreviewUnavailableError can be raised from
either the mock or real path.
"""

from collections.abc import Callable
from datetime import datetime, timezone

from directoragent.clients.higgsfield import HiggsfieldError
from directoragent.config import Settings
from directoragent.phases import assembler, executor, planner
from directoragent.phases.arcs import ARC_LIBRARY
from directoragent.phases.mock_plan_provider import MockPlanProvider
from directoragent.phases.vision import VisionExtractor
from directoragent.clients.higgsfield_mock import MockHiggsfieldClient
from directoragent.drift.mock_scorer import MockDriftScorer
from directoragent.schema import RunState, RunStatus, Storyboard
from directoragent.state.sqlite_store import SqliteStateStore
from directoragent.vision_providers import MockVisionProvider, make_provider


class CostCeilingError(RuntimeError):
    """Projected plan cost exceeds the configured ceiling — raised before any
    job is submitted, so no spend occurs."""

    def __init__(self, projected: float, max_cost: float):
        self.projected = projected
        self.max_cost = max_cost
        super().__init__(
            f"projected plan cost ${projected:.2f} exceeds ceiling "
            f"${max_cost:.2f}; raise --max-cost or trim the plan"
        )


class CostPreviewUnavailableError(RuntimeError):
    """The cost estimate API failed — no spend without a real quote.

    Raised when HiggsfieldClient.preflight_cost() raises HiggsfieldError
    (either a network/5xx failure after tenacity retries, or an unexpected
    response shape from /estimate/).  A spend gate must not proceed on a
    fabricated cost.
    """


def _build_higgsfield_transport(settings: Settings):
    """Select the real-mode call_tool transport for HiggsfieldClient.

    REST (deployable) is used when key_id + key_secret are configured. The
    agent-mediated transport (in-session Claude connector calling
    mcp__Higgsfield__*) is NOT constructible from the CLI — it only exists
    inside a Claude session — so real mode without REST credentials is an error
    rather than a silent no-transport client that fails on first network call.
    """
    if settings.higgsfield_key_id and settings.higgsfield_key_secret:
        from directoragent.clients.higgsfield_rest_transport import (
            HiggsfieldRestTransport,
        )

        return HiggsfieldRestTransport(
            key_id=settings.higgsfield_key_id,
            key_secret=settings.higgsfield_key_secret,
            base_url=settings.higgsfield_base_url,
        )
    raise RuntimeError(
        "real mode needs a Higgsfield transport but none is configured.\n"
        "  - REST (deployable): set HIGGSFIELD_KEY_ID and HIGGSFIELD_KEY_SECRET "
        "(auth `Key KEY_ID:KEY_SECRET`).\n"
        "  - agent-mediated: only works inside a Claude session (the connector "
        "supplies call_tool); it cannot be built from the CLI.\n"
        "Or pass --mock to run with no credentials and no cost."
    )


def _infer_arc(shots) -> str | None:
    """Best-effort recovery of the arc name from the shots' narrative beats
    (RunState doesn't store the arc; the beat names usually identify it)."""
    beats = [s.narrative_beat for s in shots]
    for name, arc_beats in ARC_LIBRARY.items():
        if [b.name for b in arc_beats] == beats:
            return name
    return None


# Plan-review sink: called with (state, projected_total, per_shot_costs) when
# plan_only stops before spend. The CLI prints (print_plan, the default); the
# web layer (web.py) injects a collector to build the HTTP response instead.
PlanSink = Callable[["RunState", float, list[float]], None]


def print_plan(state: RunState, projected: float, per_shot_costs: list[float]) -> None:
    print(f"=== PLAN  run_id={state.run_id} ===")
    print(f"arc: {_infer_arc(state.shots) or '(custom)'}")
    for shot, cost in zip(state.shots, per_shot_costs):
        print(
            f"\n{shot.shot_id}  beat={shot.narrative_beat}  "
            f"render_class={shot.render_class.value}  model={shot.model.value}  "
            f"dur={shot.duration_s:g}s  cost=${cost:.2f}"
        )
        print(f"  style : {shot.shot_style}")
        print(f"  motion: {shot.camera_motion} [{shot.motion_preset}]")
        print(f"  prompt: {shot.prompt}")
    print(f"\nprojected total cost: ${projected:.2f}")
    print(f"plan persisted. run `da resume {state.run_id}` to execute.")


async def run(
    photo_path: str,
    description: str,
    run_id: str,
    settings: Settings,
    arc_name: str | None = None,
    plan_only: bool = False,
    on_plan: "PlanSink" = print_plan,
) -> Storyboard | None:
    store = SqliteStateStore(settings.state_db_path)

    # --- Provider/adapter selection — the only mock-vs-real branch ----------
    if settings.mock_mode:
        vision_provider = MockVisionProvider()
        plan_provider = MockPlanProvider(num_shots=settings.num_shots)
        hf = MockHiggsfieldClient()
        scorer = MockDriftScorer()
    else:
        # Imported lazily so mock mode never drags in torch/open_clip.
        from directoragent.clients.higgsfield import HiggsfieldClient
        from directoragent.drift.clip_scorer import ClipDriftScorer

        shared = make_provider(settings.vision_provider, settings.vision_model)
        vision_provider = plan_provider = shared
        hf = HiggsfieldClient(
            settings.higgsfield_api_key,
            call_tool=_build_higgsfield_transport(settings),
            aspect_ratio=settings.aspect_ratio,
        )
        scorer = ClipDriftScorer()

    vision = VisionExtractor(vision_provider)

    try:
        state = await store.load_run(run_id)
        if state is None:
            scene = await vision.extract_scene(photo_path)
            shots = await planner.plan(
                scene, description, plan_provider, run_id,
                arc_name=arc_name, num_shots=settings.num_shots
            )
            try:
                per_shot_costs = [await hf.preflight_cost(s) for s in shots]
            except HiggsfieldError as exc:
                raise CostPreviewUnavailableError(str(exc)) from exc
            projected = sum(per_shot_costs)
            if projected > settings.max_cost_usd:
                raise CostCeilingError(projected, settings.max_cost_usd)

            status = RunStatus.PLANNING if plan_only else RunStatus.EXECUTING
            state = RunState(
                run_id=run_id,
                status=status,
                scene=scene,
                input_description=description,
                shots=shots,
                created_at=datetime.now(timezone.utc),
            )
            await store.create_run(state)
            for shot in shots:
                await store.save_shot(run_id, shot)

            if plan_only:
                on_plan(state, projected, per_shot_costs)
                return None  # stop before any spend; `da resume <run_id>` executes
        elif plan_only:
            # Plan-review is "stop before spend" in ALL cases: on an existing
            # run-id it re-prints the persisted plan (costs recomputed) and
            # returns — no status write, no executor, no spend.
            try:
                per_shot_costs = [await hf.preflight_cost(s) for s in state.shots]
            except HiggsfieldError as exc:
                raise CostPreviewUnavailableError(str(exc)) from exc
            on_plan(state, sum(per_shot_costs), per_shot_costs)
            return None

        # Resume from PLANNING or EXECUTING both fall through to execution.
        # Persist the EXECUTING transition (covers resuming a PLANNING run;
        # a no-op rewrite on fresh runs already created as EXECUTING). Skip it
        # when the run is already COMPLETE so an idempotent re-resume never
        # flips a finished run back to EXECUTING, even transiently.
        # ABORTED stays unwired: the cost-ceiling check raises BEFORE any
        # persistence on fresh runs, so there is no persisted run to mark —
        # it becomes reachable only if a post-persistence abort path is added.
        if state.status != RunStatus.COMPLETE:
            await store.update_run_status(run_id, RunStatus.EXECUTING)
        await executor.run_all(state, store, hf, scorer, settings.max_cost_usd)
        storyboard = assembler.assemble(await store.load_run(run_id))
        await store.update_run_status(run_id, RunStatus.COMPLETE)
        return storyboard
    finally:
        await store.close()
