# Goal Feature

The goal subsystem provides a **persisted completion objective for the current session**. After the user sets a goal with `/goal`, the runtime automatically starts continuation turns at session idle boundaries and uses a dedicated completion verifier to decide whether the goal is achieved, until it completes, pauses, or runs out of budget.

## Core Design

- **Single goal per session**: a session holds at most one goal record (`GoalRecord`).
- **User-controlled**: create/edit/pause/resume/clear are triggered only by user commands (`/goal`) or UI actions (GoalBar / Ctrl+G). The model has only a read-only `get_goal` tool.
- **Runtime continuation**: at session idle the SessionDriver checks the active goal, verifies first, then continues. Continuation is deferred while background work is running.
- **Completion verification**: before each continuation turn the runtime sends a tool-less verification request to the current model and expects `{passed, reason, nextAction}`. When verification passes the runtime marks the goal `complete`; the model cannot declare completion itself.

## Goal States

```text
active → complete          verification passed
active → paused            user pause / user Stop / verifier failed without nextAction / continuation cap
active → budget_limited    tokens_used reaches token_budget
paused → active            /goal resume or UI resume (continuations reset to zero)
any → no goal              /goal clear
```

| State | Meaning |
| --- | --- |
| `active` | Automatically continues when the session becomes idle |
| `paused` | Stops automatic continuation until `/goal resume` |
| `complete` | Completion verification passed |
| `budget_limited` | Token budget exhausted; continuation stopped |

## Usage

### User Commands

```text
/goal [<objective>|replace <objective>|edit <objective>|pause|resume|clear]
```

- `/goal Fix the login crash`: create a goal and start verification/continuation when idle
- `/goal`: show current goal status
- `/goal replace <objective>`: replace the goal (new id)
- `/goal edit <objective>`: edit the objective text
- `/goal pause` / `/goal resume` / `/goal clear`
- All goal mutation commands are rejected in Plan mode

### Model Tool

| Tool | Purpose |
| --- | --- |
| `get_goal` | Read the current goal JSON (status, continuation count, token usage, last verification) |

## Continuation and Verification Flow

1. The session becomes idle and the SessionDriver finds an active goal.
2. Skip/defer in Plan mode or while background work is pending; if `continuations` reached `max_continuations`, pause with `round_limit`.
3. For a newly created or resumed goal with no goal-driven work yet, run the first work turn directly; verification starts after that turn. Before each later continuation, run the completion verifier (tool-less single model request):
   - Pass: mark the goal `complete` and stop.
   - Fail with `nextAction`: start the next continuation turn; the prompt carries the verifier `reason/nextAction`.
   - Fail without `nextAction`: pause the goal (`verification_failed`).
4. Continuation turns inject a `<goal_continuation>` user message (model-only, not shown as a real user message in the UI). The prompt includes the objective, budget, the previous verification feedback, and a short completion check, with an explicit instruction not to mark the goal complete.
5. Per-turn conversation usage accumulates toward the goal; elapsed time is wall-clock (including waiting for background work), while completion-verifier usage counts toward session cost but not the goal token budget. Exceeding `token_budget` marks the goal `budget_limited`.
6. User Stop during a running continuation turn pauses the goal with `reason=stopped`.

## Frontend

- **Web**: GoalBar above the composer shows status label, objective, continuation count, and actions (pause/resume/edit/clear).
- **Terminal**: `Ctrl+G` two-step mode (`Ctrl+P` pause, `Ctrl+R` resume, `Ctrl+E` edit, `Ctrl+D` clear, `Esc` exit); the status line shows the goal while active.
- `goal_status` events carry `kind` (`continued|completed|paused|budget_limited`), `iteration`, `reason`, and `message`.

## Configuration (`settings.json`)

```json
{
  "goal": {
    "enabled": true,
    "max_continuations": 256,
    "default_token_budget": null
  }
}
```

| Field | Default | Description |
| --- | --- | --- |
| `enabled` | `true` | Enable the goal subsystem |
| `max_continuations` | `256` | Maximum automatic continuations per goal; reaching it pauses the goal (`round_limit`) |
| `default_token_budget` | `null` | Default token budget for new goals (`null` = unlimited) |

## Persistence

The goal is stored as a `_goal` line (last-wins snapshot) in the session `context.jsonl`; rewind keeps line-truncation semantics (rewinding before the goal line means no goal). `/new` and full reset clear the goal.

Only the current record format is parsed; incompatible historical `_goal` payloads are treated as no goal.

## Module Layout

| File | Responsibility |
| --- | --- |
| `goal/model.py` | `GoalRecord` / `GoalStatus` / `GoalVerification` / `GoalSettings` |
| `goal/service.py` | State transitions, usage accounting, persisted payload |
| `goal/verifier.py` | Completion verification request and JSON parsing (fail-open) |
| `goal/prompts.py` | Continuation/verification prompts and pseudo-message detection |
| `commands/goal.py` | `/goal` command |
| `tools/goal_tools.py` | Read-only `get_goal` tool |
| `runtime/session_driver.py` | Idle scheduling: background completions first, then goal continuation |
