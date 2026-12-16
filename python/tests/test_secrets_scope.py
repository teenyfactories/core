from importlib import import_module
from unittest.mock import Mock

import pytest
import requests

from teenyfactories import secrets


client = import_module('teenyfactories.secrets')


def test_exact_scope_returns_only_a_confirmed_managed_value(monkeypatch):
    response = Mock(status_code=200)
    response.json.return_value = {'scope': 'factory', 'value': 'managed'}
    get = Mock(return_value=response)
    monkeypatch.setattr(client.requests, 'get', get)

    assert secrets('INTEGRATION_KEY', scope='factory') == 'managed'
    assert get.call_args.kwargs['params'] == {'scope': 'factory'}


@pytest.mark.parametrize('status, payload', [
    (200, {'value': 'old-server-fallback'}),
    (200, {'scope': 'global', 'value': 'wrong-scope'}),
    (200, {'scope': 'factory', 'value': ''}),
    (403, {}),
    (404, {}),
    (503, {}),
])
def test_exact_scope_never_uses_environment_or_default(monkeypatch, status, payload):
    monkeypatch.setenv('INTEGRATION_KEY', 'container-fallback')
    monkeypatch.setattr(client, '_feature_disabled', False)
    response = Mock(status_code=status)
    response.json.return_value = payload
    monkeypatch.setattr(client.requests, 'get', Mock(return_value=response))

    with pytest.raises(LookupError):
        secrets('INTEGRATION_KEY', default='caller-fallback', scope='factory')
    if status in (403, 404, 503):
        assert secrets('INTEGRATION_KEY') == 'container-fallback'


def test_exact_scope_fails_on_timeout_even_if_legacy_fallback_is_latched(monkeypatch):
    get = Mock(side_effect=requests.exceptions.Timeout)
    monkeypatch.setattr(client, '_feature_disabled', True)
    monkeypatch.setattr(client.requests, 'get', get)

    with pytest.raises(LookupError):
        secrets('INTEGRATION_KEY', scope='global')
    get.assert_called_once()
