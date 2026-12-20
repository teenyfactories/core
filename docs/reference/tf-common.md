# tf-common — the agent runtime: primitives, pub/sub, main loop, errors, logging, debugging

## Import

```python
import teenyfactories as tf
```

## Choosing the right primitive

| Use case | Use |
|---|---|
| React when a row enters a state (pipeline step completes, item arrives) | `tf.on_state(collection, state).do(handler)` |
| React after a delay if the row is still in a state | `tf.on_state(collection, state).delay(seconds=N).do(handler)` |
| Insert a new row (auto-UUID key) | `tf.collection(name).add(state, data={...})` |
| Upsert / update an existing row by key | `tf.collection(name).set(key, state=..., data=...)` |
| Look up one row | `tf.collection(name).get(key)` |
| List rows in a state | `tf.collection(name).state('X').get_all()` |
| Count rows in a state | `tf.collection(name).state('X').count()` |
| Filter rows on a payload predicate | `tf.collection(name).where("field == 'x'").get_all()` |
| Vector similarity search | `tf.collection(name).state('X').vector_search(text_or_vec).limit(5).run()` |
| Run a periodic job | `tf.on_schedule.every(10).minutes.do(fn)` |
| Read/write a named factory's collection | `tf.factory(factory_name).collection(name)` with the existing collection methods |
| Process a named factory's state queue | `tf.factory(factory_name).on_state(collection, state).do(handler)` |

One pub/sub primitive: `tf.on_state`; no message bus (detail below). Collection read/write detail (filters, vector search, upsert semantics): see tf-data.

## Pub/Sub Model

All factory data lives in `factory_data`. Every row carries a **state**
column, and a subscribed `(collection, state)` is the queue (full contract
below). There is no separate message bus, no `_messages` collection
shorthand, no `send_message` / `on_message`. To chain stages, write the
next state; to signal an event, write a domain row at a state a consumer
subscribes to.

### Subscribe to a state on a collection (the only primitive)

Use `tf.factory(name).on_state(...)` to claim work from one named source. Use the same named scope for source writes. Unqualified calls use the running factory’s local or shared configuration.

```python
@tf.factory('billing').on_state('invoice', 'review_requested').do
def review_invoice(item):
    tf.factory(item['factory_name']).collection(item['collection']).set(
        item['key'], state='reviewed',
    )
```

The handler receives the source `factory_name`. For shared collections use `tf.on_state` and `tf.collection` directly. The names `shared` and `all` are reserved.

```python
@tf.on_state('documents', 'loaded').do
def handle_loaded(item):
    doc = item['data']
    # ... do work, then transition state to move the item forward
    tf.collection('documents').set(item['key'], state='chunked')
```

**Two independent jobs in one agent:**

```python
# Default — process every row in (collection, state).
@tf.on_state('orders', 'submitted').claim_id('process').do
def handle(item):
    process(item)
    tf.collection('orders').set(item['key'], state='approved', data=item['data'])

# Delayed — defer dispatch until N seconds after the row entered the state (its state_changed_at).
@tf.on_state('orders', 'submitted').claim_id('escalate').delay(seconds=30).do
def escalate_if_still_submitted(item):
    notify_ops(item)
```

**One attempt per job per current state visit.** The database commits a permanent receipt before invoking a handler. Replicas of the same job compete. Different agents and subscribing factories get independent attempts. A job can leave the row unchanged. If another job moves or deletes the row before pickup, a slower job may miss that visit. There is no historical delivery.

Explicitly setting a state, even the current state, starts a new visit for all jobs. Omit `state=` for data-only updates. An unconditional same-state write inside its own handler can loop. A crash or exception consumes the attempt. Check external effects before rearming. Restarting agents preserves receipts. Changing a job identifier makes it a new job.

No per-row "safety re-fire" for idempotent aggregators — use `tf.on_schedule` instead of relying on re-dispatch.

| Method | Effect |
|---|---|
| `.do(handler)` | Register the handler. Required. |
| `.delay(seconds=N, minutes=N, hours=N)` | Defer dispatch until `state_changed_at + delta <= NOW()`. Strict cancellation — if the row leaves the watched state before the delay elapses, the handler is skipped. Re-arm — on transition out + back in, `state_changed_at` bumps and the delay restarts. Time units are additive within a single call: `.delay(seconds=30, minutes=2)` → 2m30s. |
| `.claim_id(slug)` | Required on every sibling job when one agent handles the same source, collection and state more than once. Use a stable unique lowercase slug starting with a letter, then letters, digits, underscores or hyphens (63 characters maximum). Omit for a single job. |
| `.priority(n)` | Order this handler against OTHER state handlers AND due scheduled jobs competing in the same poll — `nice` semantics: **LOWER `n` runs sooner**, default `0`. Negative jumps ahead of the default pack (`.priority(-1)`), positive drops behind it (`.priority(5)` for background sweeps). Scheduled jobs carry the same `.priority()` and compete in the same order; MCP requests (`_mcp_*`) are a higher tier and always run first. Does NOT reorder rows *within* a handler (still oldest-first). See *Pickup order* below. |

**Ordering within a state.** Eligible visits are ordered by `state_changed_at`, then key, then job ID. Each job has its own delay and priority.

**Pickup order — preemptive, priority-tiered.** Dispatch is a fully **preemptive** loop: each pass runs ONE unit of work then rechecks from the top, so a newly-ready higher-priority unit jumps the queue mid-drain (a big low-priority drain no longer starves higher-priority rows that arrive during it). Two tiers, highest first:

1. **MCP requests** (`_mcp_*` collections) — always first, FIFO.
2. **Scheduled jobs ⨝ state handlers** — unified by `.priority()` (lower `n` runs sooner; equal priority breaks by `state_changed_at`/soonest-run). A due `tf.on_schedule` job competes head-to-head with state rows: the job runs unless a state row with a *strictly lower* priority number is ready, in which case that row runs first. Scheduled jobs no longer "run as a block before state".

Dispatch stays **cooperative on one thread**: `.priority()` decides which unit *starts* next; a handler that itself blocks (e.g. a long per-row LLM call) still holds the thread until it returns — priority never preempts a *running* handler. Keep long per-row handlers short or chunked. (⚠️ a continuous stream of MCP requests, being tier 0, can starve scheduled + state work — that is the intended precedence.)

**Poll-based dispatch, NOTIFY-gated.** Dispatch is **always** poll-based — NOTIFY (see *NOTIFY channels* below) never delivers or routes work, only wakes the poll. Each `run_pending()` tick drains the NOTIFY buffer and runs a poll pass only when:

- a wake arrived for a local, shared or named source, **OR**
- 10 s (`_SAFETY_POLL_INTERVAL_SEC`) elapsed since the last poll (a hard floor — never more often absent a NOTIFY), **OR**
- it is the first tick.

Otherwise only due scheduled jobs run.

Observed dispatch latency is your own `tf.sleep(N)` loop cadence in the main loop (see *Main Loop* below), not a core concern; there is no per-second DB hammering.

### Row shape

Every `on_state` handler receives the same row dict:

```python
{
    'factory_name': 'my_factory',
    'collection':   'documents',
    'key':          'abc123',
    'user_id':      'system',
    'data':         {...},          # JSONB payload (the surface key is `data`)
    'state':        'loaded',
    'state_changed_at': datetime(...),
    'created_at':   datetime(...),
    'updated_at':   datetime(...),
}
```

`data` is always a dict (defaults to `{}` if the row was inserted with no payload). The DB column is named `value` for legacy reasons; the Python surface uses `data` everywhere.

### NOTIFY channels

There is **one** wake channel for agent dispatch: `tf_data_changed`. The `factory_data` NOTIFY trigger emits it on every write, with a JSON payload that includes `factory_name`. tf core issues a single global `LISTEN tf_data_changed` and treats any own-factory fire purely as an **advisory "poll now" wake** — it never delivers or routes work, and the only payload field core consults is `factory_name` (collection/state for the actual work come from the poll query, not the payload).

No per-state channel that tf core subscribes to. Plaintext `{factory}.{collection}.{state}` channels are not emitted at all. The hashed `tf_collection_<md5>` / `tf_state_<md5(...)>` channels ARE still emitted by the `factory_data` trigger, but tf core does not subscribe to them — dispatch is poll-based off the single `tf_data_changed` wake, so those hashed emissions are legacy (safe to drop once confirmed no consumer remains).

| Channel | Length | Fires when | Consumer |
|---|---|---|---|
| `tf_data_changed` | 15 | every `factory_data` INSERT/UPDATE/DELETE | tf core (advisory poll wake, `factory_name`-filtered); orchestrator `eventBus` → SSE → UI (`useBoundData`) |
| `tf_logs_changed` | 15 | every `factory_logs` INSERT | orchestrator `eventBus` → SSE → log streams |

**Payload shape (metadata only, never carries `value`):**

```json
{
  "factory_name":  "my_factory",
  "collection":    "documents",
  "key":           "doc-123",
  "op":            "insert",          // "insert" | "update" | "delete"
  "state_before":  null,
  "state_after":   "loaded",
  "state_changed": true,
  "user_id":       null,
  "ts":            "2026-05-09T05:36:00Z",
  "_size_hint":    "small"            // "small" | "large"
}
```

`_size_hint` is `'large'` when `octet_length(NEW.value::text) > 6000`. Consumers seeing `'large'` should NOT expect the row body inline — fetch via `GET /api/factories/:factory/data/:collection?since=<ts>` and reconcile; `'small'` deprioritises that fetch.

Both channels share the same payload shape. Factory authors never deal with channels directly — `tf.on_state` handles the `LISTEN`/poll wiring for you.

**Naming hygiene**: factory and collection names are validated `^[a-z][a-z0-9_-]{0,29}$` at create time (URL/dataRef/log-line/chat-tool sanity). **At runtime, tf also validates every collection AND state identifier** — the args to `tf.collection(name)` / `tf.on_state(collection, state)` and every `state=` / `.state(...)` value — against `^[a-z0-9_]+$` (≤40 chars), raising `ValueError` on the first offending call (note: a **hyphen** passes the create-time check but fails here, as do capitals and spaces). factory.yml carries the Title-Case `"Collection: State"` **display label**; agent code and UI bindings use the lowercase **runtime slug** (`"Email: Sent"` → `tf.on_state('email', 'sent')`, `tf.collection('email')`, `state='sent'`). Mapping rule + worked example: see factory-yaml. `check_python` flags Title-Case/spaced string literals in these positions before deploy.

Use `tf.on_schedule` when a summary needs periodic recomputation.

## Scheduling

```python
tf.on_schedule.every(10).minutes.do(job_function)
tf.on_schedule.every().hour.do(job_function)
tf.on_schedule.every().day.at("10:30").do(job_function)
tf.on_schedule.every().monday.do(job_function)

# .priority(n) orders a scheduled job against state handlers + other due jobs
# (lower runs sooner, default 0 — same nice semantics as on_state.priority):
tf.on_schedule.every(5).minutes.priority(-1).do(urgent_recompute)
```

A due scheduled job competes with ready state rows by `.priority()`: it runs unless a state row with a strictly lower priority number is ready. It no longer runs unconditionally before state — see *Pickup order* above.

## Main Loop

Every agent script must end with:
```python
while True:
    tf.run_pending()
    tf.sleep(1)
```

`tf.run_pending()` takes no arguments. Each tick it: flushes any subscriptions registered since the last tick, drains the NOTIFY buffer, and runs ONE unified preemptive dispatch pass (MCP requests → scheduled jobs ⨝ state by `.priority()`; see *Pickup order* above). The DB side of that pass runs **only if due** (subscribed-source NOTIFY drained, OR 10 s elapsed since the last poll, OR first tick) — otherwise the pass touches no DB and just drains due scheduled jobs (zero queries when idle). The first call also bootstraps the lifecycle (opens the connection, `LISTEN tf_data_changed`, installs SIGTERM/SIGINT handlers, publishes the MCP catalog, forces a first poll).

`tf.sleep(N)` is the documented sleep primitive — externally a blocking N-second sleep, internally polling a shutdown flag at 1 s granularity so SIGTERM/SIGINT preempts it. NOTIFYs that arrive while sleeping buffer on the connection and are observed on the next tick. Your `tf.sleep(N)` cadence is the floor on dispatch latency.

### Shutdown semantics

Agent containers terminate cleanly when the orchestrator sends SIGTERM (and when the operator hits Ctrl-C in dev). `tf.run_pending()` installs SIGTERM + SIGINT handlers on its first call — **agent code does NOT install signal handlers itself**.

When a signal arrives:

1. The handler flips an internal flag and logs one line (`SIGTERM received, shutting down after current tick`); repeated signals don't re-log.
2. At the end of the current `tf.run_pending()` tick — OR at the next 1 s slice inside `tf.sleep(N)` — the flag is observed and `sys.exit(0)` raises `SystemExit` out of your `while True`. Python then runs normal cleanup (atexit hooks, generator finalisers, context-manager `__exit__`).

The loop shown above needs no code change to get clean shutdown.

Trade-offs:

- **In-flight LLM calls are not interrupted** — a handler mid-`tf.call_llm(...)` finishes (or gets SIGKILL'd by Docker after the grace period); poll `tf.shutting_down()` at safe checkpoints to bail early.
- **No `tf.run_forever()` primitive** — loop shape preserved, wiring is internal.
- **No `stop_grace_period` config change** — standard Docker/Kubernetes defaults apply.

Optional surface — `tf.shutting_down() -> bool` — for handlers that want to cooperate with shutdown:

```python
@tf.on_state('docs', 'loaded').do
def handle(item):
    for chunk in big_iter(item):
        if tf.shutting_down():
            return                          # row stays in 'loaded'; re-tried on restart
        process(chunk)
    tf.collection('docs').set(item['key'], state='processed', ...)
```

Off-main-thread: `signal.signal` only works on the main thread — if `run_pending` runs on a worker thread, handler installation is silently skipped, so the main loop should always live on the main thread.

## Error Handling Policy

One policy, applied everywhere in `tf.*` and in factory code.

### 1. Let exceptions propagate by default

Don't `except Exception: return None` to hide failures. The worker event loop (`run_pending`) catches per-handler exceptions so one bad message doesn't kill the agent — that's the ONLY silent-catch boundary.

Anywhere else: raise. If Postgres is down, callers need to know, not silently see `[]` and skip work.

### 2. Reads return `Optional[T]` only for "not found"

```python
row = tf.collection('documents').get('missing_key')   # → None (not found)
```

`None` / `[]` from a read means "the row(s) don't exist" — never "the query failed." If you see a read returning empty and you're not sure whether data exists, check with `state(…).get_all()` or `state(…).count()`.

### 3. Writes return the identifying key

```python
key = tf.collection('chunks').add(state='new', data=value)   # auto-uuid key returned
tf.collection('chunks').set('known_key', data=value)         # returns 'known_key'
```

No booleans. If the write fails, it raises.

### 4. Failed attempts retain their claims

Failures are logged. Record an explicit business error state if a person needs to resolve the issue. A retry policy is outside this contract.

**Slow/hung handlers stall EVERYTHING.** Dispatch is cooperative on one thread: priority picks the next unit but never preempts a handler already running (see *Pickup order* above). So a handler that hangs — or does slow blocking network/file I/O — holds the thread and stalls ALL other work (other state rows, MCP requests, scheduled jobs) until it returns; `tf.sleep`'s shutdown-polling does NOT interrupt blocking work inside a handler. Handlers that do I/O **must set their own timeouts** — core imposes none. (Separately: a handler that keeps returning *without transitioning* its row re-fires and parks after 5 attempts — that's the strike system, not blocking.)

### 5. Handlers should log and re-raise on unexpected errors

Log useful context and re-raise unexpected errors:

```python
@tf.on_state('documents', 'loaded').do
def handle_loaded(item):
    try:
        process(item)
        tf.collection('documents').set(item['key'], state='processed')  # consume the row
    except FileNotFoundError:
        # Known condition: record the business outcome.
        tf.collection('documents').set(item['key'], state='missing_file')
    except Exception as e:
        tf.log_error(f"Unexpected failure on {item['key']}: {e}")
        raise
```

### 6. No "first call auto-connects" guards in hot paths

Provider objects connect once at module init. Per-call `if not self.connection: self.connect()` patterns hide connection-state bugs and add branching to every call.

## Logging

All five logging functions share the same signature: `(message: str)`. No `level=` kwarg, no `metadata=` kwarg.

```python
tf.log_debug("Detailed debug info")
tf.log_info("General status message")
tf.log_warn("Warning condition")
tf.log_error("Error occurred")
tf.log_persona("First-person message for UI speech bubbles")
```

`log_persona` writes a separate `level='persona'` row to `factory_logs` so the UI can render it as a chat bubble; otherwise it behaves like `log_info`.

## Stepped debugging

```python
tf.breakpoint("about to do the risky thing")   # halt this agent until the operator clicks Continue
```

`tf.breakpoint(message)` is a single-call halt — **a cheap no-op when the factory's debug mode is off**, safe to leave in production code. When on, it writes a `level='breakpoint'` row to `factory_logs` and blocks this agent until the operator clicks **Continue** in the logs panel, disables debug mode (which auto-releases every halted breakpoint), or sends SIGTERM/SIGINT (which releases the halt within ~1 s of the next poll).

Per-factory debug mode is toggled from the UI (factory header → **Debug**). There are two scopes:

- **All jobs** — agents halt before *every* `(collection, state)` handler dispatch, every `tf.on_schedule` job invocation, *and* every `tf.breakpoint()` call — step through queue + scheduled work one job at a time.
- **`tf.breakpoint()` only** — auto pre-dispatch halts are skipped; only explicit `tf.breakpoint()` calls fire — for stepping inside one handler without halting on every job.

Mode lives in `factory_data._debug.mode` (state column = the scope: `'all'` | `'explicit'` | `'disabled'`). The `_debug` collection is reserved — never write rows in it from agent code; only `tf.breakpoint()` and the orchestrator's debug endpoints touch it.

Halt state lives on each `factory_logs` breakpoint row: `log_data._debug.state` is `'waiting'` until the orchestrator flips it to `'continued'`. The agent polls its own row every second.

```python
@tf.on_state('orders', 'received').do
def handle(item):
    order_id = item['key']
    tf.log_info(f"validating {order_id}")
    tf.breakpoint(f"about to charge card for {order_id}")  # halts here when scope is 'all' or 'explicit'
    charge_card(item['data'])
```

Don't include secrets in the message — it's written to `factory_logs` and visible to anyone with logs-read access.

## Time and IDs

```python
tf.get_timestamp()      # local-time ISO-8601 string honouring $TZ ($TZ defaults to UTC)
tf.get_timestamp_utc()  # UTC ISO-8601 string
tf.generate_unique_id() # UUID hex string
```

Both timestamp functions return tz-aware ISO-8601 strings. The orchestrator forwards `TZ` to every agent container so timestamps match the deployment locale without per-factory config.

## Public API surface

The complete list of names exported from `import teenyfactories as tf`:

| Group | Names |
|---|---|
| Versioning | `__version__` |
| Logging | `log_debug`, `log_info`, `log_warn`, `log_error`, `log_persona` |
| Time / IDs | `get_timestamp`, `get_timestamp_utc`, `generate_unique_id` |
| LLM | `llm` (fluent builder — `.ask` / `.ask_with_meta` / `.run_agent_loop` / `.run_agent_loop_with_meta`), `call_llm` (LEGACY) |
| Secrets | `secrets` |
| Bucket store (file volumes) | `bucket_store`, `BucketStoreError`, `BucketNotFoundError`, `BucketPermissionError`, `BucketConflictError` |
| Pub/sub | `on_state`, `run_pending` |
| MCP | `add_mcp_server`, `add_mcp_tool` |
| Data | `collection`, `embed` |
| Scheduling | `on_schedule` |
| Lifecycle | `sleep`, `shutting_down` |
| Debugging | `breakpoint` |
| Config | `FACTORY_NAME`, `AGENT_NAME`, `AGENT_SLUG`, `AGENT_ID` |

If a symbol is not in this list, it is not part of the supported surface. Don't reach into submodules. Detail: LLM → tf-llm; bucket store/volumes → tf-volumes; MCP tools → tf-mcp; env vars → tf-environment.

## Agent file conventions

Every agent `.py` file MUST start with a docstring of this exact shape:

```python
"""
Agent: {Name}

Purpose: {brief}
Triggers: {what wakes this up — states, schedules}
Outputs: {what it produces — states it transitions}
"""
```

This is non-optional — the orchestrator surfaces it in the agent listing and the chat agent reads it to understand factory topology.

There is no agents-vs-workers distinction. Every factory component is an "agent". Some call LLMs (`tf.call_llm`), some don't — that's a property of what the code does, not a structural category. The folder layout is `factory.yml` + `agents/*.py`. No `workers/`, no `common/`.

## Debugging

Tail logs, inspect state, or listen on a NOTIFY channel against the orchestrator's Postgres. The queries below matter; reaching the `psql` prompt depends on your deployment backend:

- Compose: `docker exec -it teenyfactories-postgres psql -U teenyfactories -d teenyfactories`
- Kubernetes: `kubectl exec -it <postgres-pod> -- psql -U teenyfactories -d teenyfactories`
- Managed Postgres / port-forward: any local `psql` pointed at the orchestrator's DB URL.

In the `psql` session:

```sql
-- Tail a factory's logs (filter by agent slug, not display name —
-- service_name stores AGENT_SLUG, which is stable across renames):
SELECT created_at, service_name, level, left(message, 160) FROM factory_logs
 WHERE factory_name='my_factory' ORDER BY id DESC LIMIT 50;

-- Tail one agent's logs:
SELECT created_at, level, left(message, 160) FROM factory_logs
 WHERE factory_name='my_factory' AND service_name='my_agent_slug'
 ORDER BY id DESC LIMIT 50;

-- Inspect factory_data state (DB column is still `value` — read it as `data` in Python):
SELECT collection, state, key FROM factory_data
 WHERE factory_name='my_factory' ORDER BY updated_at DESC LIMIT 20;

-- Inspect a (collection, state) FIFO queue directly — these are the rows
-- tf.on_state would dispatch, in the same order (oldest first):
SELECT key, left(value::text, 80), state_changed_at FROM factory_data
 WHERE factory_name='my_factory' AND collection='documents' AND state='loaded'
 ORDER BY state_changed_at ASC, key ASC;

-- LISTEN on the single wake channel tf.on_state uses (advisory poll wake;
-- payload carries factory_name, not the row body):
LISTEN tf_data_changed;

-- LISTEN on the logs firehose:
LISTEN tf_logs_changed;
```

## Agent Script Template

```python
"""
Agent: {Name}

Purpose: {What this agent does}
Triggers: {What states/schedules trigger it}
Outputs: {What collections/states it writes}
"""

import teenyfactories as tf
from pydantic import BaseModel, Field
from langchain_core.prompts import PromptTemplate


class MyResponse(BaseModel):
    result: str = Field(description="Description")


PROMPT = "Analyze: {input}\n{format_instructions}"


@tf.on_state('inputs', 'loaded').do
def handle_input(item):
    tf.log_persona("Processing...")

    prompt = PromptTemplate.from_template(PROMPT)
    response = tf.call_llm(prompt, {"input": item['data']}, response_model=MyResponse)

    # Move the input forward and emit a result row.
    tf.collection('inputs').set(item['key'], state='processed')
    tf.collection('results').add(state='ready', data={'result': response.result})


tf.log_info("Starting {Name}")

while True:
    tf.run_pending()
    tf.sleep(1)
```

## Key Patterns

- `tf.on_state(collection, state).do(handler)` is the state subscription primitive. A transition is optional. See tf-data for write semantics.
- Each agent runs as a separate container instance scheduled by the orchestrator's deployment backend. The agent script is made available inside the container at `/app/script.py` (the exact mechanism — bind mount, ConfigMap, baked layer — is backend-specific and not something agent code should depend on).
