"""Poll current states. Each logical job gets at most one attempt per state visit.

Notifications only wake the poller. Moving a row can preclude slower jobs.
Receipts survive handler errors, process death and restarts.
"""
import re
import time
import traceback

import schedule as _schedule

from teenyfactories.config import FACTORY_NAME
from teenyfactories.factory import collection_source
from teenyfactories.lifecycle import (
    exit_if_shutting_down as _exit_if_shutting_down,
    install_signal_handlers as _install_signal_handlers,
)
from teenyfactories.logging import log_debug, log_error

_provider_instance = None
_handlers = {}
_pending_registrations = []
_initialized = False
_last_poll_ts = 0.0
_SAFETY_POLL_INTERVAL_SEC = 10.0
_MCP_COLLECTION_PREFIX = "_mcp_"
_INF_PRIORITY = 1 << 30
_MAX_UNITS_PER_PASS = 10000


def _job_priority(self, n: int = 0):
    """Lower priorities run sooner, matching on_state.priority()."""
    self._tf_priority = int(n)
    return self


_schedule.Job.priority = _job_priority


def _get_provider():
    global _provider_instance
    if _provider_instance is None:
        from ..datastore import get_datastore
        _provider_instance = get_datastore()
    return _provider_instance


class SubscriptionBuilder:
    """Build a state job with optional delay, priority and stable claim ID."""

    def __init__(self, collection: str, state: str, factory_name=None):
        self._collection = collection
        self._state = state
        self._factory_name = collection_source(collection, factory_name)
        self._delay_seconds = 0.0
        self._priority = 0
        self._claim_id = ""

    def delay(self, seconds: float = 0, minutes: float = 0, hours: float = 0):
        """Defer until the row has stayed in this state for the given duration."""
        delta = float(seconds) + float(minutes) * 60.0 + float(hours) * 3600.0
        if delta < 0:
            raise ValueError(f"delay must be non-negative, got {delta}")
        self._delay_seconds = delta
        return self

    def claim_id(self, slug: str):
        """Set a stable identifier, required for sibling jobs on the same state."""
        if not isinstance(slug, str) or not re.fullmatch(r"[a-z][a-z0-9_-]{0,62}", slug):
            raise ValueError("claim_id must be a lowercase slug")
        self._claim_id = slug
        return self

    def priority(self, n: int = 0):
        """Lower numbers run sooner. MCP requests precede normal jobs."""
        self._priority = int(n)
        return self

    def do(self, handler):
        """Register the handler without opening a database connection."""
        _enqueue_registration(self._collection, self._state, handler, self._delay_seconds,
                              self._claim_id, self._priority, self._factory_name)
        return handler


def on_state(collection: str, state: str) -> SubscriptionBuilder:
    """React once per job to each current state visit the poller sees."""
    return SubscriptionBuilder(collection, state)


def _enqueue_registration(collection, state, handler, delay_seconds=0.0, claim_id="", priority=0, factory_name=None):
    key = (factory_name or FACTORY_NAME, collection, state)
    ids = set(_handlers.get(key, {}))
    ids.update(r["claim_id"] for r in _pending_registrations if r["key"] == key)
    if ids and (not claim_id or "" in ids or claim_id in ids):
        raise ValueError(f"Each job on {key} needs a distinct explicit claim_id")
    _pending_registrations.append(dict(key=key, handler=handler, delay_seconds=delay_seconds,
                                       priority=priority, claim_id=claim_id))


def _flush_registrations():
    if not _pending_registrations:
        return
    for job in _pending_registrations:
        _handlers.setdefault(job["key"], {})[job["claim_id"]] = job
    _pending_registrations.clear()
    from ..notifications import get_notifications
    try:
        get_notifications().update_subscriptions(list(_handlers))
    except Exception as exc:
        log_error(f"Wake subscription failed (polling continues): {exc}")


def _first_tick_init():
    global _initialized
    if _initialized:
        return
    _log_startup_banner()
    _flush_registrations()
    try:
        from teenyfactories.mcp import _maybe_publish_mcp
        _maybe_publish_mcp()
    except Exception as exc:
        log_error(f"MCP catalog publish failed (continuing): {exc}")
    _initialized = True


def _log_startup_banner():
    try:
        from teenyfactories.__version__ import __version__, __build_sha__, __build_date__
        from teenyfactories.config import AGENT_NAME
        log_debug(f"teenyfactories {__version__} (build {__build_sha__} {__build_date__}) "
                  f"— agent={AGENT_NAME!r} factory={FACTORY_NAME!r}")
    except Exception:
        pass


def _get_next_scheduled_job():
    due = [j for j in _schedule.jobs if j.should_run]
    if not due:
        return None
    job = min(due, key=lambda j: (getattr(j, "_tf_priority", 0), j.next_run))

    def run():
        try:
            job.run()
        except Exception as e:
            log_error(f"Scheduled job raised: {e}\n{traceback.format_exc()}")

    return getattr(job, "_tf_priority", 0), run


def run_pending():
    """Drain notifications and run due scheduled and state jobs in priority order."""
    global _last_poll_ts
    _install_signal_handlers()
    first = not _initialized
    if first:
        _first_tick_init()
    else:
        _flush_registrations()
    notify_hit = False
    try:
        notify_hit = _drain_notifications()
    except Exception as e:
        log_error(f"NOTIFY drain raised: {e}\n{traceback.format_exc()}")
    should_poll = first or notify_hit or time.monotonic() - _last_poll_ts >= _SAFETY_POLL_INTERVAL_SEC
    try:
        _poll_pass(do_db_poll=should_poll)
    except Exception as e:
        log_error(f"Poll pass raised: {e}\n{traceback.format_exc()}")
    if should_poll:
        _last_poll_ts = time.monotonic()
    _exit_if_shutting_down()


def _subscription_rows():
    return [(source, coll, state, 0 if coll.startswith(_MCP_COLLECTION_PREFIX) else 1,
             job["priority"], job["delay_seconds"], claim_id)
            for (source, coll, state), jobs in _handlers.items() for claim_id, job in jobs.items()]


def _dispatch(item):
    from ..breakpoint import _auto_halt
    key = item["factory_name"], item["collection"], item["state"]
    claim_id = item.pop("_claim_id")
    handler = _handlers[key][claim_id]["handler"]
    try:
        _auto_halt(key[1], key[2], item)
        handler(item)
    except Exception as exc:
        log_error(f"Handler {key} claim_id={claim_id!r} failed on key={item['key']!r}: {exc}. "
                  "Claim retained; no automatic retry.")


def _poll_pass(do_db_poll=True):
    """Recheck priority after each unit. Never reserve a job while another runs."""
    provider = _get_provider() if do_db_poll and _handlers else None
    subs = _subscription_rows() if provider else []
    for _ in range(_MAX_UNITS_PER_PASS):
        scheduled = _get_next_scheduled_job()
        bound = scheduled[0] if scheduled else _INF_PRIORITY
        row = provider.claim_next(subs, bound) if subs else None
        if row is not None:
            _dispatch(row)
        elif scheduled:
            scheduled[1]()
        else:
            return


def _drain_notifications() -> bool:
    from ..notifications import get_notifications
    return get_notifications().consume_wake()
