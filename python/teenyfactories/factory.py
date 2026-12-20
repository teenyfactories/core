"""Explicit data/work scope; never changes the running agent's identity."""
import re
from pathlib import Path
from . import config


def _shared_collections(path):
    import yaml
    manifest = yaml.safe_load(path.read_text(encoding='utf8'))
    shared = set()
    for name, options in manifest.get('collections', {}).items():
        if not isinstance(name, str) or not re.fullmatch(r'[a-z0-9][a-z0-9_]{0,39}', name):
            raise ValueError('Invalid collection declaration')
        if not isinstance(options, dict) or set(options) - {'shared'} or not isinstance(options.get('shared', False), bool):
            raise ValueError(f'Invalid sharing configuration for {name}')
        if options.get('shared'):
            shared.add(name)
    return frozenset(shared)


_manifest = Path('/app/factory.yml')
SHARED_COLLECTIONS = _shared_collections(_manifest) if config.AGENT_SLUG or _manifest.is_file() else frozenset()


def collection_source(name, factory_name=None):
    if factory_name is None and name in SHARED_COLLECTIONS:
        return 'shared'
    return factory_name


def validate_factory(name):
    if not isinstance(name, str) or not re.fullmatch(r'[a-z][a-z0-9_-]{0,29}', name):
        raise ValueError('Factory name must match [a-z][a-z0-9_-]{0,29}')
    if name in ('all', 'shared'):
        raise ValueError("Select one named factory; all and shared are reserved")
    return name


class Factory:
    """Select one owner for collection operations and claim-based subscriptions."""

    def __init__(self, name):
        self._name = validate_factory(name)

    def collection(self, name):
        from .collection import Collection
        return Collection(name, factory_name=self._name)

    def on_state(self, collection, state):
        from .message_queue.base import SubscriptionBuilder
        return SubscriptionBuilder(collection, state, factory_name=self._name)


def factory(name):
    """Return a named factory scope within this agent's configured installation."""
    return Factory(name)
