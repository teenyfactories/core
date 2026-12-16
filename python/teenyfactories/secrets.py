"""
tf.secrets() — read-only client for the orchestrator's in-built secrets store.

Calls the orchestrator's internal-only secrets endpoint at
`http://orchestrator:8998/secrets/<KEY>`. The endpoint is reachable only
from inside the private agent network — the orchestrator never publishes
8998 to the host, regardless of which deployment backend (compose,
kubernetes, ...) is provisioning the network. Managed agents authenticate
X-Factory-Name and stable X-Agent-Slug using X-Agent-Token. Standalone
single-factory mode trusts its private network and pins the factory scope.

Read-only. No `.set` / `.rotate` from agent code — admin UI handles writes.

Default lookup failure-mode policy:
    200 + {value}     → return value
    404               → silent fallthrough to os.getenv(KEY)
    503               → silent fallthrough + LATCH for the rest of the
                        process lifetime (feature-off signal; don't keep
                        round-tripping when it'll never return)
    5xx / network     → log_warn ONCE per (key,reason) per process,
                        fallthrough to os.getenv(KEY)
    timeout (2s)      → same as network error
    never raise

With scope='factory' or scope='global', only that managed scope is read.
LookupError signals an unavailable value; neither env nor default is used.

Usage:
    api_key = tf.secrets('ANTHROPIC_API_KEY')
    api_key = tf.secrets('ANTHROPIC_API_KEY', default='sk-test-fallback')
"""

import os
from urllib.parse import quote

import requests

from .logging import log_debug, log_warn, log_error

_TIMEOUT_SECONDS = 2.0

# Process-lifetime latch: once the orchestrator says 503 (feature off),
# every subsequent tf.secrets() call falls through to env without retrying.
# Restart the process to re-probe.
_feature_disabled = False

# Dedupe log_warn calls so a flapping orchestrator doesn't flood the log.
_warned = set()


def _base_url() -> str:
    from .config import INTERNAL_SERVICE_URL
    return INTERNAL_SERVICE_URL


def _exact_secret(key_name: str, scope: str):
    if scope not in ('factory', 'global'):
        raise ValueError("scope must be 'factory' or 'global'")
    if not key_name:
        raise ValueError("An exact-scope lookup requires a secret name")

    from .internal_client import headers as agent_headers

    url = f'{_base_url()}/secrets/{quote(key_name, safe="")}'
    message = f"Could not read secret {key_name!r} from the {scope} scope"
    try:
        resp = requests.get(url, headers=agent_headers(), params={'scope': scope}, timeout=_TIMEOUT_SECONDS)
        if resp.status_code != 200:
            raise LookupError(f"{message} (HTTP {resp.status_code})")
        payload = resp.json()
    except (requests.exceptions.RequestException, ValueError):
        raise LookupError(message) from None

    # Older orchestrators ignore the query parameter and return only a value.
    if not isinstance(payload, dict) or payload.get('scope') != scope:
        raise LookupError(f"{message}: the server did not confirm the scope")
    value = payload.get('value')
    if not isinstance(value, str) or not value:
        raise LookupError(message)
    return value


def secrets(key_name: str, default=None, *, scope: str | None = None):
    """Look up a secret by name; fall back to env var and `default` by default.

    Set `scope` to 'factory' or 'global' for a managed secret from only that
    scope. Exact-scope lookups raise LookupError on failure and never fall back.
    """
    global _feature_disabled

    if scope is not None:
        return _exact_secret(key_name, scope)

    if not key_name:
        return default

    # Process-lifetime feature-off latch.
    if _feature_disabled:
        return os.getenv(key_name) or default

    url = f'{_base_url()}/secrets/{quote(key_name, safe="")}'
    from .internal_client import headers as agent_headers
    headers = agent_headers()

    try:
        resp = requests.get(url, headers=headers, timeout=_TIMEOUT_SECONDS)
    except requests.exceptions.Timeout:
        _warn_once(key_name, 'timeout')
        return os.getenv(key_name) or default
    except requests.exceptions.RequestException as e:
        _warn_once(key_name, f'network:{type(e).__name__}')
        return os.getenv(key_name) or default

    if resp.status_code == 200:
        try:
            payload = resp.json()
        except ValueError:
            _warn_once(key_name, 'malformed_json')
            return os.getenv(key_name) or default
        value = payload.get('value')
        if isinstance(value, str) and value:
            return value
        return os.getenv(key_name) or default

    # 403 = orchestrator refused access. 404 = no secret stored. Both fall back
    # to env-or-default from the caller's POV, but 403 is operationally
    # significant — it means the agent failed to authenticate to the secrets
    # endpoint and is now running blind. Log at ERROR so operators see it.
    if resp.status_code == 403:
        log_error(
            f"tf.secrets({key_name!r}): orchestrator rejected (403). "
            f"Falling back to env var / default. Check internal agent credentials and scope."
        )
        return os.getenv(key_name) or default
    if resp.status_code == 404:
        return os.getenv(key_name) or default

    if resp.status_code == 503:
        _feature_disabled = True
        return os.getenv(key_name) or default

    # 5xx or other: log once, fall back.
    _warn_once(key_name, f'http_{resp.status_code}')
    return os.getenv(key_name) or default


def _warn_once(key_name: str, reason: str) -> None:
    # Transport/HTTP failures are DEBUG, not WARN — they're expected in
    # standalone (no-orchestrator) mode and harmless in orchestrator-managed
    # mode when env-var fallback covers it. The final WARN-and-raise lives
    # upstream in config.require_api_key, which fires only when EVERY cascade
    # step (factory secret → global secret → orchestrator env → agent env)
    # came back empty.
    sig = (key_name, reason)
    if sig in _warned:
        return
    _warned.add(sig)
    log_debug(f'tf.secrets({key_name!r}) HTTP cascade unreachable ({reason}); falling back to env var')
