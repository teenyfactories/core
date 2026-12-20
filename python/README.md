# teenyfactories

Agent runtime for [TeenyFactories](https://github.com/teenyfactories/core). Postgres-backed pub/sub, multi-provider LLM calls, vector search.

📖 **Documentation: [teenyfactories.github.io/core](https://teenyfactories.github.io/core/)**

```bash
pip install teenyfactories
```

```python
import teenyfactories as tf

@tf.on_state('documents', 'loaded').do
def analyse(item):
    tf.collection('documents').set(item['key'], state='analysed')

while True:
    tf.run_pending()
    tf.sleep(1)
```

Writing a row into a `(collection, state)` makes every subscriber to that pair pick it up: `(collection, state)` is a FIFO queue, and the handler consumes a row by transitioning its state (or deleting it). That's the framework.

## Public API

| Group | Names |
|---|---|
| Pub/sub | `on_state`, `run_pending` (the only pub/sub primitive — no message bus) |
| Data | `collection` (`.set`, `.add`, `.get`, `.get_all`, `.remove`, `.count`, `.exists`, `.first`, `.state`, `.where`, `.limit`, `.vector_search`, `.set_vectors`), `factory`, `embed`, `chunk` |
| LLM | `llm` (fluent builder — `.ask` / `.run_agent_loop`), `call_llm` (LEGACY) |
| MCP | `add_mcp_server`, `add_mcp_tool`, `add_mcp_readme` (tool `name` must match `^[a-z0-9_]{1,35}$` — it becomes a `_mcp_<name>` collection + NOTIFY channel; a bad name is logged as an ERROR and skipped) |
| Schedule | `on_schedule.every(N).<unit>.do(handler)` |
| Secrets / files | `secrets`, `bucket_store` (+ `BucketStoreError` family) |
| Logging | `log_debug`, `log_info`, `log_warn`, `log_error`, `log_persona` |
| Time / IDs | `get_timestamp`, `get_timestamp_utc`, `generate_unique_id` |
| Debug | `breakpoint` |
| Lifecycle / config | `sleep`, `shutting_down`, `FACTORY_NAME`, `AGENT_NAME`, `AGENT_SLUG`, `AGENT_ID`, `__version__` |

Anything not in this list is not part of the supported surface — don't reach into submodules.

## Named factory access

`tf.factory('relationships').collection('person')` selects a named owner. `tf.factory('billing').on_state('invoice', 'issued').do(handler)` claims work from billing. Use that same named scope for subsequent writes. Scope selection leaves the agent's identity, secrets and settings unchanged.

Unqualified collections and subscriptions use the local namespace unless `collections.<name>.shared` is true in the agent’s read-only `/app/factory.yml`. Restart agents after flag changes. `shared` is reserved.

Each state job gets one attempt per current state visit. Sibling jobs within one agent on the same collection and state each require a distinct `.claim_id('slug')` before `.do(...)`. Failure or restart retains the claim. Explicit state writes rearm all jobs; data-only edits preserve the visit. A job can miss a state if another job moves the record first.

Named-factory agent data access is initially open within the configured installation, subject to existing database restrictions. This is not an isolation boundary between agents. `all` is unsupported and rejected. Schema governance, passive subscriptions and cross-installation access are not supplied by this API.

## How it plugs in

A factory is a directory:

```
my_factory/
├── factory.yml
└── agents/
    ├── poller.py
    └── enricher.py
```

Each `agents/*.py` runs in its own container based on `ghcr.io/teenyfactories/agent:dev` — which has this library pre-installed. Single-factory mode runs each file as a `docker compose` service; multi-factory mode runs them under the orchestrator. Either way, agent code is `import teenyfactories as tf` + handlers + main loop.

Full setup, compose templates, environment variable reference: see the [core repo](https://github.com/teenyfactories/core).

## Versioning

Semantic versioning; current release **1.0.0** (`pip install teenyfactories`). The version is declared in `pyproject.toml` and `teenyfactories/__version__.py` (kept in lockstep); CI publishes it to PyPI on push to `main`, idempotent per version.

## License

MIT.
