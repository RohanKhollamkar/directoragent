# DirectorAgent

One photo + one scene description → an N-shot cinematic storyboard (default 16), generated
via Higgsfield. DirectorAgent runs a deterministic five-phase DAG — **Vision →
Planner → Executor + Drift → Assembler** — where an LLM proposes *what* each
shot is (style, prompt, narrative beat) but never *how* it is rendered: model
routing, drift thresholds, and cost gates come from closed tables. The
creativity is in the shot content; the process is auditable end to end (every
attempt, retry, score, and credit is an immutable row in SQLite).

## Quickstart (mock mode — zero credentials)

```bash
pip install -e ".[dev]"
da run assets/test.png "a lone figure on a neon street" --mock
# → prints the shot plan and stops (review is the default)
da resume <run_id> --mock
# → executes the plan: fan-out, drift scoring, quality-retry, assembly
da status <run_id>   # per-shot status, drift scores, cost
da list              # all runs
```

`da run` **always pauses after planning** so you can review prompts, models,
and projected cost before any credits are spent.  Pass `--execute` to skip the
confirmation step and run end-to-end in one command. CI uses `--execute`.
Mock and real mode share every line of phase code; only the injected clients
differ.

## Try the full demo

```bash
bash scripts/demo.sh
```

One mock-mode script (no credentials, no cost) walks every path in order:

| Step | What it shows |
|---|---|
| A.4 | A full 16-shot run via `--execute` (skips plan review): shot grid, first-try yield, total cost |
| B.1–B.2 | Default plan-only: plan printed, run is `planning`, every shot `pending`, $0 spent |
| B.3–B.4 | `da resume` executes the reviewed plan: run is `complete` |
| B.5 | A second `resume` resubmits nothing: same job ids, same cost |
| C.1 | The quality-retry path, via `scripts/retry_demo.py` |

Run ids are timestamped, so the script can be re-run freely. In a Claude Code
session, the `/demo` slash command (`.claude/commands/demo.md`) runs the same
script and summarises the result.

`scripts/retry_demo.py` drives one FACE shot through the executor with
`MockDriftScorer(fail_first=1)`, so attempt 1 is forced below the 0.78
threshold and attempt 2 passes. Each attempt is a new job, a new attempt row,
and a new charge:

```
$ python scripts/retry_demo.py
retry-path demo: attempt 1 is forced to fail drift (MockDriftScorer fail_first=1, threshold 0.78)
att  idem_key             status        drift   cost  job_id
------------------------------------------------------------------------
  1  retry-demo:shot_01:1 failed_drift  0.500   1.00  mock-job-retry-demo:shot_01:1
  2  retry-demo:shot_01:2 passed        0.820   1.00  mock-job-retry-demo:shot_01:2

run total_cost: 2.00
1 shot, 2 attempts, first-try yield 0%, cost = 2 submissions
```

## Plan review before spend

`da run` **always stops after planning** by default — it persists the run as
`PLANNING`, prints every shot's prompt / model / cost, and waits.  Pass
`--execute` to skip confirmation and execute in one step.  `da resume <run_id>`
executes a planned run:

```
$ da run assets/test.png "a lone figure on a neon street" --mock --run-id demo-review
run_id: demo-review
=== PLAN  run_id=demo-review ===
arc: dramatic

shot_01  beat=establish  render_class=wide_environment  model=veo_3_1  dur=8s  cost=$1.44
  style : anamorphic wide, neon-soaked
  motion: slow push toward the street [PUSH_IN]
  prompt: Wide establishing shot of a rain-slicked neon street at night; ...
...
projected total cost: $8.08

Plan ready — review the shots above, then run:
  da resume demo-review --mock

$ da resume demo-review --mock
...
first-try yield: 100% | mean drift: 0.820 | total cost: $8.08 | failures: none
```

## Shot count and arcs

By default DirectorAgent plans **16 shots** using free-form N-beat planning
(override: `--shots N` or `NUM_SHOTS` env var). For exactly 6 shots the
planner instead selects a named arc: **`dramatic`**, **`observational`**,
**`reveal`**, or **`mood-piece`**. Pick one explicitly with `--arc <name>`;
when unset the planner chooses and announces its choice. `--arc` is silently
ignored for `--shots != 6`.

Each arc beat carries a *soft* `render_lean` the planner may override — with
the deviation explained in the shot's `model_reason`. Free-form beats follow
a cycling lean pattern (opening: WIDE_ENVIRONMENT → COMPLEX_MOTION / FACE /
ABSTRACT_FLUID cycle → closing: WIDE_ENVIRONMENT).

## Model routing (deterministic)

The LLM proposes a `render_class` per shot; a closed table picks the model and
drift threshold. The LLM **never** chooses the model — that is what keeps every
routing decision auditable and reproducible.

| `render_class` | Model | Drift threshold |
|---|---|---|
| `face` | Seedance 2.0 | 0.78 |
| `complex_motion` | Kling 3.0 | 0.72 |
| `abstract_fluid` | Wan 2.6 | 0.65 |
| `wide_environment` | Veo 3.1 | 0.70 |

(Thresholds are tighter where fidelity matters most — identity for faces —
and looser where variance is acceptable, e.g. abstract fluids.)

## Real mode — two transports, one adapter

The Higgsfield adapter is transport-agnostic: it emits tool calls through an
injectable async `call_tool` seam, and two transports satisfy it.

**(a) Agent-mediated** — inside a Claude session, the Higgsfield MCP connector
*is* the transport. This is how the first real generation was proven: one
Wan 2.6 / 5s shot, quoted 13 credits by `get_cost` preflight, billed exactly
13 credits, with the live response shapes captured and folded back into the
adapter. Only works inside a Claude session.

**(b) REST** — authenticated httpx against `platform.higgsfield.ai`
(`Authorization: Key KEY_ID:KEY_SECRET`; set `HIGGSFIELD_KEY_ID` +
`HIGGSFIELD_KEY_SECRET`). Runs anywhere — this is the deployable path. The
transport normalizes REST's flat response envelope to the MCP shapes so the
adapter never knows which transport it is on.

> **Current status:** REST is wired to the **confirmed Cloud API contract**
> (D2): submit is `POST /{model_id}`, e.g. `higgsfield-ai/dop/standard`. Note
> the REST Cloud API is a **different Higgsfield product** than the MCP
> connector — it exposes the DoP/Soul catalog (separate credit pool), not
> Seedance/Kling/Veo/Wan; one render_class (COMPLEX_MOTION → DoP Standard) is
> mapped as the demonstration and the rest are a documented config step. The
> REST API has **no cost endpoint**, so REST-mode plan-review shows **static
> estimates, not live credits** (actual credits reconcile post-submit;
> `nsfw`/`failed` refund). Stub-tested against the recorded contract shapes;
> the first paid REST submit is deploy-time. See the deploy-gated table in
> [docs/TECHNICAL_DOCUMENTATION.md](docs/TECHNICAL_DOCUMENTATION.md) §11.

## Drift scoring

Every generated shot is scored against the *source photo*: CLIP (ViT-B-32)
cosine similarity on a single mid-point frame of the generated video. Each
shot must clear its render_class threshold (table above); a failing score
triggers a quality-retry — a fresh job, fresh attempt row, fresh cost — up to
**3 attempts per shot**. Scorer failures (dead URL, undecodable video, …)
return 0.0 and land in the same retry path; the scorer never crashes the
fan-out. Real scoring needs the heavy extra:

```bash
pip install -e ".[clip]"   # torch, open-clip-torch, av, pillow
```

Mock mode never imports torch.

## Cost safety

- `--max-cost` sets a ceiling checked **before** the fan-out: if the projected
  plan cost exceeds it, the run aborts before a single job is submitted.
- In agent-mediated real mode the projection uses Higgsfield's `get_cost`
  no-spend preflight — real credits, not guesses. (REST mode degrades to
  static estimates — the Cloud API has no cost endpoint; see above.)
- Attempts are immutable rows: retries, first-try yield, and per-attempt cost
  are all visible after the fact, not averaged away.

## Architecture notes

- **State:** SQLite behind a `StateStore` protocol (Postgres is a config-time
  swap, not a rewrite). Never a JSON file — concurrency safety.
- **Resumable runs:** a crash-safe job ledger (`open_attempt` → submit →
  `record_job_id`); on resume, in-flight jobs re-poll and orphaned submissions
  are reconciled by content fingerprint — the Higgsfield API has no
  idempotency key, so reconcile matches `{model, prompt}` against recent
  generations.
- **Two retry mechanisms, never conflated:** transient (5xx/timeout —
  tenacity inside the client, same attempt row) vs quality (drift failure —
  new attempt, new job, new cost, in the executor).
- **Torch stays out of the import graph** unless real scoring actually runs:
  `import directoragent` never loads it (enforced by an invariant test).

## Environment variables

| Variable | Meaning |
|---|---|
| `VISION_PROVIDER` | Vision/planning LLM: `openai` \| `anthropic` \| `gemini` \| `mock` |
| `VISION_MODEL` | Provider model override; blank = provider default |
| `ANTHROPIC_API_KEY` / `OPENAI_API_KEY` / `GOOGLE_API_KEY` | Key for whichever vision provider you use (read by the provider SDKs) |
| `HIGGSFIELD_KEY_ID` | REST transport key id (`Authorization: Key KEY_ID:KEY_SECRET`) |
| `HIGGSFIELD_KEY_SECRET` | REST transport key secret |
| `HIGGSFIELD_BASE_URL` | REST base URL (default `https://platform.higgsfield.ai`) |
| `HIGGSFIELD_API_KEY` | Legacy/dead — auth is the OAuth connector in agent mode, `KEY_ID:KEY_SECRET` in REST mode |
| `MOCK_MODE` | `true` = full offline pipeline (same as `--mock`) |
| `MAX_COST_USD` | Budget ceiling checked before fan-out (credits in real mode; the name is a known misnomer) |
| `NUM_SHOTS` | Shots per plan (default `16`); `6` enables named-arc selection, any other value uses free-form beats |
| `ASPECT_RATIO` | Output aspect ratio (default `16:9`); use `9:16` for vertical Reels/Shorts |
| `STATE_DB_PATH` | SQLite state DB path (default `.directoragent/state.db`) |
| `LOG_LEVEL` | Python log level (default `INFO`) |

Copy `.env.example` to `.env` and fill in what you need.

## Project docs

- [`CLAUDE.md`](CLAUDE.md) — the agent anchor: locked decisions, invariants,
  build order. The single source of truth for contributors (human or agent).
- [`docs/TECHNICAL_DOCUMENTATION.md`](docs/TECHNICAL_DOCUMENTATION.md) —
  architecture, phase-by-phase design, decision log, and the deploy-gated
  verification table (§11).
