import pytest
from unittest.mock import Mock

from teenyfactories.message_queue import base


@pytest.fixture(autouse=True)
def registry(monkeypatch):
    monkeypatch.setattr(base, '_pending_registrations', [])
    monkeypatch.setattr(base, '_handlers', {})
    monkeypatch.setattr('teenyfactories.notifications.get_notifications', Mock())


@pytest.mark.parametrize('first,second', [('', ''), ('a', ''), ('', 'b'), ('a', 'a')])
def test_sibling_ids_required(first, second):
    base._enqueue_registration('a', 'b', Mock(), claim_id=first)
    with pytest.raises(ValueError, match='claim_id'):
        base._enqueue_registration('a', 'b', Mock(), claim_id=second)


def test_distinct_jobs_keep_independent_delay_priority_and_handler(monkeypatch):
    import importlib
    monkeypatch.setattr(importlib.import_module('teenyfactories.breakpoint'), '_auto_halt', Mock())
    one, two = Mock(), Mock()
    base.on_state('a', 'b').claim_id('first').delay(seconds=3).do(one)
    base.on_state('a', 'b').claim_id('second').priority(-1).do(two)
    base._flush_registrations()
    assert [s[4:] for s in base._subscription_rows()] == [(0, 3, 'first'), (-1, 0, 'second')]
    row = dict(factory_name=base.FACTORY_NAME, collection='a', state='b', key='test')
    base._dispatch(dict(row, _claim_id='second'))
    one.assert_not_called()
    two.assert_called_once_with(row)
    with pytest.raises(ValueError, match='claim_id'):
        base.on_state('a', 'b').claim_id('first').do(Mock())


def test_manifest_scope_and_reserved_names(monkeypatch, tmp_path):
    import importlib
    factory = importlib.import_module('teenyfactories.factory')
    manifest = tmp_path / 'factory.yml'
    manifest.write_text('collections: {people: {shared: true}, tasks: {shared: false}}')
    monkeypatch.setattr(factory, 'SHARED_COLLECTIONS', factory._shared_collections(manifest))
    assert factory.collection_source('people') == 'shared'
    assert factory.collection_source('people', 'other') == 'other'
    assert factory.collection_source('tasks') is None
    assert factory.collection_source('unknown') is None
    with pytest.raises(ValueError):
        factory.factory('shared')
    for invalid in ['{_debug: {shared: true}}', '{people: {shared: "false"}}']:
        manifest.write_text('collections: ' + invalid)
        with pytest.raises(ValueError):
            factory._shared_collections(manifest)
