"""
Tests for the webhook HTTP endpoint (real HTTP on 127.0.0.1).
"""
import base64
import logging

import pytest
import requests

from tests import webhook_payloads as payloads
from webhook import WebhookServer
from webhook.server import MAX_BODY_BYTES

TOKEN = 's3cret-token'


@pytest.fixture
def server():
    received = []
    srv = WebhookServer('127.0.0.1', 0, TOKEN, ['Movies', 'TV Shows'], received.append)
    srv.start()
    srv.received = received
    srv.url = f'http://127.0.0.1:{srv.port}'
    yield srv
    srv.stop()


def _post(server, body=None, headers=None, path='/api/v1/trigger', **kwargs):
    headers = {'X-Api-Key': TOKEN} if headers is None else headers
    return requests.post(server.url + path, json=body if body is not None else {}, headers=headers, timeout=5, **kwargs)


class TestAuthentication:
    """Every supported credential style, and rejection of bad ones."""

    @pytest.mark.parametrize('headers, params', [
        ({'X-Api-Key': TOKEN}, None),
        ({'Authorization': f'Bearer {TOKEN}'}, None),
        ({'Authorization': 'Basic ' + base64.b64encode(f'radarr:{TOKEN}'.encode()).decode()}, None),
        ({}, {'token': TOKEN}),
        ({}, {'apikey': TOKEN}),
    ])
    def test_accepted_credentials(self, server, headers, params):
        response = _post(server, headers=headers, params=params)
        assert response.status_code == 202
        assert len(server.received) == 1

    @pytest.mark.parametrize('headers', [
        {},
        {'X-Api-Key': 'wrong'},
        {'Authorization': 'Bearer wrong'},
        {'Authorization': 'Basic not-base64!'},
        {'Authorization': 'Basic ' + base64.b64encode(f'{TOKEN}:'.encode()).decode()},  # token as username
    ])
    def test_rejected_credentials(self, server, headers):
        response = _post(server, headers=headers)
        assert response.status_code == 401
        assert 'WWW-Authenticate' in response.headers
        assert server.received == []

    def test_token_is_never_logged(self, server, caplog):
        with caplog.at_level(logging.DEBUG):
            _post(server, headers={}, params={'token': TOKEN})
            _post(server, headers={}, params={'token': 'wrong-guess'})
        server_logs = '\n'.join(r.getMessage() for r in caplog.records if r.name.startswith('webhook'))
        assert 'Rejected webhook' in server_logs
        assert TOKEN not in server_logs
        assert 'wrong-guess' not in server_logs

    def test_token_required(self):
        with pytest.raises(ValueError, match='token'):
            WebhookServer('127.0.0.1', 0, '', [], lambda e: None)


class TestEndpoint:
    """Routing, payload validation and responses."""

    def test_health_needs_no_auth(self, server):
        response = requests.get(server.url + '/api/v1/health', timeout=5)
        assert response.status_code == 200
        assert response.json() == {'status': 'ok'}

    def test_unknown_path(self, server):
        assert _post(server, path='/api/v1/other').status_code == 404
        assert requests.get(server.url + '/', timeout=5).status_code == 404

    def test_put_is_accepted(self, server):
        response = requests.put(server.url + '/api/v1/trigger', json={}, headers={'X-Api-Key': TOKEN}, timeout=5)
        assert response.status_code == 202

    def test_arr_connection_test_does_not_queue(self, server):
        for body in (payloads.radarr_test(), payloads.sonarr_test()):
            response = _post(server, body)
            assert response.status_code == 200
            assert response.json()['status'] == 'ok'
        assert server.received == []

    def test_ignored_event(self, server):
        response = _post(server, payloads.radarr_grab())
        assert response.status_code == 200
        assert response.json()['status'] == 'ignored'
        assert server.received == []

    def test_radarr_import_is_queued(self, server):
        response = _post(server, payloads.radarr_download())
        assert response.status_code == 202
        assert server.received[0].source == 'radarr'
        assert server.received[0].added_paths

    def test_unknown_library(self, server):
        response = _post(server, {'library': 'Music'})
        assert response.status_code == 400
        assert 'Unknown library: Music' in response.json()['message']
        assert server.received == []

    def test_known_library(self, server):
        assert _post(server, {'library': 'TV Shows'}).status_code == 202
        assert server.received[0].libraries == ['TV Shows']

    def test_empty_body_targets_all_libraries(self, server):
        response = requests.post(server.url + '/api/v1/trigger', data=b'', headers={'X-Api-Key': TOKEN}, timeout=5)
        assert response.status_code == 202
        assert server.received[0].libraries == []

    @pytest.mark.parametrize('data', [b'{not json', b'\xff\xfe', b'[1, 2]', b'{"path": "/etc/passwd"}',
                                      b'[' * 100000 + b']' * 100000],
                             ids=['invalid-json', 'invalid-utf8', 'not-an-object', 'unknown-fields', 'deep-nesting'])
    def test_malformed_body(self, server, data):
        response = requests.post(server.url + '/api/v1/trigger', data=data,
                                 headers={'X-Api-Key': TOKEN, 'Content-Type': 'application/json'}, timeout=5)
        assert response.status_code == 400
        assert server.received == []

    def test_oversized_body(self, server):
        data = b'{"library": "' + b'x' * MAX_BODY_BYTES + b'"}'
        response = requests.post(server.url + '/api/v1/trigger', data=data, headers={'X-Api-Key': TOKEN}, timeout=5)
        assert response.status_code == 413

    def test_missing_content_length(self, server):
        def chunks():
            yield b'{}'
        response = requests.post(server.url + '/api/v1/trigger', data=chunks(), headers={'X-Api-Key': TOKEN}, timeout=5)
        assert response.status_code == 411
