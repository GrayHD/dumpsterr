"""Minimal authenticated HTTP endpoint that accepts cleanup webhooks.

Built on the standard library so no web framework is needed. It is meant for a
private Docker network or LAN: do not expose it to the internet.

Endpoints:
- ``POST``/``PUT /api/v1/trigger``: queue cleanup (authentication required)
- ``GET /api/v1/health``: liveness check (no authentication)

Accepted credentials (the value must equal the configured token):
- ``Authorization: Bearer <token>``
- ``X-Api-Key: <token>``
- HTTP Basic authentication with the token as the password (any username),
  which matches the Username/Password fields of Radarr/Sonarr webhooks
- ``?token=<token>`` or ``?apikey=<token>`` for senders that cannot set headers
"""
import base64
import binascii
import hmac
import json
import logging
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable, Iterable
from urllib.parse import parse_qs, urlsplit

from .events import PayloadError, WebhookEvent, parse_payload

TRIGGER_PATH = '/api/v1/trigger'
HEALTH_PATH = '/api/v1/health'
MAX_BODY_BYTES = 1024 * 1024
REQUEST_TIMEOUT_SECONDS = 10

logger = logging.getLogger(__name__)


def is_authorized(headers, query: dict, token: str) -> bool:
    """Check the request credentials against ``token`` in constant time."""
    # Compare raw bytes. Header values arrive decoded as latin-1, so encoding them back
    # as latin-1 restores the bytes the client sent (UTF-8 for non-ASCII tokens).
    candidates = []
    auth = headers.get('Authorization', '')
    scheme, _, value = auth.partition(' ')
    if scheme.lower() == 'bearer':
        candidates.append(value.strip().encode('latin-1'))
    elif scheme.lower() == 'basic':
        try:
            candidates.append(base64.b64decode(value.strip(), validate=True).partition(b':')[2])
        except (binascii.Error, ValueError):
            pass
    if headers.get('X-Api-Key'):
        candidates.append(headers['X-Api-Key'].encode('latin-1'))
    for key in ('token', 'apikey'):
        candidates.extend(value.encode('utf-8') for value in query.get(key, []))
    expected = token.encode('utf-8')
    # Compare every candidate so the response time does not reveal which one matched
    results = [hmac.compare_digest(candidate, expected) for candidate in candidates]
    return any(results)


class _Handler(BaseHTTPRequestHandler):
    server_version = 'dumpsterr'
    sys_version = ''
    timeout = REQUEST_TIMEOUT_SECONDS

    # BaseHTTPRequestHandler logs the raw request line, which can contain a
    # ?token= query string. Log only the method and path instead.
    def log_message(self, format, *args):  # noqa: A002 - signature defined by the base class
        logger.debug('Webhook request %s %s from %s', self.command, self._route(), self.client_address[0])

    def log_error(self, format, *args):  # noqa: A002
        logger.warning('Rejected malformed webhook request from %s', self.client_address[0])

    def _route(self) -> str:
        return urlsplit(getattr(self, 'path', '') or '').path

    def _send_json(self, status: int, payload: dict, extra_headers: Iterable = ()) -> None:
        body = json.dumps(payload).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        for name, value in extra_headers:
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):  # noqa: N802 - name required by BaseHTTPRequestHandler
        if self._route() == HEALTH_PATH:
            self._send_json(200, {'status': 'ok'})
        else:
            self._send_json(404, {'status': 'error', 'message': 'Not found'})

    def do_POST(self):  # noqa: N802
        self._handle_trigger()

    def do_PUT(self):  # noqa: N802 - Radarr/Sonarr can be set to send PUT
        self._handle_trigger()

    def _handle_trigger(self) -> None:
        app: 'WebhookServer' = self.server.app
        if self._route() != TRIGGER_PATH:
            self._send_json(404, {'status': 'error', 'message': 'Not found'})
            return
        query = parse_qs(urlsplit(self.path).query)
        if not is_authorized(self.headers, query, app.token):
            logger.warning('Rejected webhook from %s: missing or invalid credentials', self.client_address[0])
            self._send_json(401, {'status': 'error', 'message': 'Unauthorized'},
                            [('WWW-Authenticate', 'Basic realm="dumpsterr"')])
            return
        length_header = self.headers.get('Content-Length')
        if length_header is None or not re.fullmatch(r'[0-9]{1,10}', length_header.strip()):
            self._send_json(411, {'status': 'error', 'message': 'Content-Length is required'})
            return
        length = int(length_header)
        if length > MAX_BODY_BYTES:
            logger.warning('Rejected webhook from %s: body of %d bytes is too large', self.client_address[0], length)
            self._send_json(413, {'status': 'error', 'message': f'Body larger than {MAX_BODY_BYTES} bytes'})
            return
        raw = self.rfile.read(length) if length else b''
        try:
            body = json.loads(raw) if raw.strip() else {}
            event = parse_payload(body)
        except (ValueError, RecursionError) as e:  # JSON, encoding and payload errors; RecursionError for absurd nesting
            message = str(e) if isinstance(e, PayloadError) else 'Body must be valid JSON'
            logger.warning('Rejected webhook from %s: %s', self.client_address[0], message)
            self._send_json(400, {'status': 'error', 'message': message})
            return
        unknown = [name for name in event.libraries if name not in app.library_names]
        if unknown:
            message = f'Unknown library: {", ".join(unknown)}'
            logger.warning('Rejected webhook from %s: %s', self.client_address[0], message)
            self._send_json(400, {'status': 'error', 'message': message})
            return
        if event.is_test:
            logger.info('Webhook connection test received from %s', event.source)
            self._send_json(200, {'status': 'ok', 'message': 'Test received'})
            return
        if event.ignored_reason:
            logger.debug('Ignoring webhook %s: %s', event.describe(), event.ignored_reason)
            self._send_json(200, {'status': 'ignored', 'message': event.ignored_reason})
            return
        logger.info('Webhook received: %s', event.describe())
        app.on_event(event)
        self._send_json(202, {'status': 'accepted'})


class WebhookServer:
    """HTTP server that validates webhooks and hands accepted events to a callback."""

    def __init__(self, host: str, port: int, token: str, library_names: Iterable[str],
                 on_event: Callable[[WebhookEvent], None]):
        """Create (and bind) the server.

        Args:
            host: Interface to listen on.
            port: TCP port (0 picks a free port, useful in tests).
            token: Shared secret callers must present.
            library_names: Configured library names that requests may target.
            on_event: Called with each accepted event; must return quickly.
        """
        if not token:
            raise ValueError('A webhook token is required')
        self.token = token
        self.library_names = set(library_names)
        self.on_event = on_event
        self._httpd = ThreadingHTTPServer((host, port), _Handler)
        self._httpd.daemon_threads = True
        self._httpd.app = self
        self._thread = None

    @property
    def port(self) -> int:
        """The bound TCP port."""
        return self._httpd.server_address[1]

    def start(self) -> None:
        """Serve requests on a background thread."""
        self._thread = threading.Thread(target=self._httpd.serve_forever, kwargs={'poll_interval': 0.1},
                                        name='webhook-http', daemon=True)
        self._thread.start()

    def stop(self) -> None:
        """Stop serving and release the port."""
        self._httpd.shutdown()
        self._httpd.server_close()
        if self._thread:
            self._thread.join(timeout=5)
