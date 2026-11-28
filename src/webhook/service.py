"""Long-running webhook service: HTTP endpoint plus cleanup worker."""
import logging
import os
import signal
import threading
from typing import Callable

import plex_client

from .server import WebhookServer
from .worker import CleanupWorker, WebhookSettings

MIN_TOKEN_LENGTH = 16


def validate_settings(config_data: dict) -> list[str]:
    """Problems with the webhook configuration and environment (empty if valid or disabled)."""
    if not (config_data.get('webhook') or {}).get('enabled'):
        return []
    problems = []
    try:
        WebhookSettings.from_config(config_data)
    except (TypeError, ValueError) as e:
        problems.append(f'invalid webhook configuration: {e}')
    if not os.getenv('WEBHOOK_TOKEN'):
        problems.append('WEBHOOK_TOKEN must be set when webhook.enabled is true')
    return problems


def serve(config_data: dict, logger: logging.Logger, run_cleanup: Callable[[list, dict], dict],
          stop: threading.Event = None) -> int:
    """Run the webhook server until SIGTERM/SIGINT (or ``stop`` is set).

    Args:
        config_data: Loaded configuration.
        logger: Logger for service messages.
        run_cleanup: Runs the validation pipeline for ``([library], run_details)``
            and returns per-library statuses.
        stop: Optional event to stop the service (used by tests).

    Returns:
        Exit code: 0 after a clean shutdown, 1 for configuration errors.
    """
    if not (config_data.get('webhook') or {}).get('enabled'):
        logger.error('The webhook server was started but webhook.enabled is not true in the configuration.')
        return 1
    problems = validate_settings(config_data)
    for problem in problems:
        logger.error(f'Cannot start the webhook server: {problem}.')
    if problems:
        return 1
    settings = WebhookSettings.from_config(config_data)
    token = os.getenv('WEBHOOK_TOKEN', '')
    if len(token) < MIN_TOKEN_LENGTH:
        logger.warning(f'WEBHOOK_TOKEN is shorter than {MIN_TOKEN_LENGTH} characters; use a long random value.')

    library_names = [library['name'] for library in config_data.get('libraries', [])]
    try:
        plex = plex_client.PlexClient(base_url=os.getenv('PLEX_URL'), token=os.getenv('PLEX_TOKEN'))
    except ValueError as e:
        logger.error(f'PLEX_URL and PLEX_TOKEN must be set for the webhook server ({e}).')
        return 1
    worker = CleanupWorker(settings, plex, library_names, run_cleanup)
    try:
        server = WebhookServer(settings.host, settings.port, token, library_names, worker.submit)
    except OSError as e:
        logger.error(f'Could not listen on {settings.host}:{settings.port}: {e}')
        return 1

    stop = stop or threading.Event()
    if threading.current_thread() is threading.main_thread():
        for sig in (signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, lambda *_: stop.set())

    server.start()
    logger.info(f'Webhook server listening on {settings.host}:{server.port} (POST /api/v1/trigger)')
    try:
        worker.run(stop)
    finally:
        server.stop()
        pending = worker.pending_libraries()
        if pending:
            logger.warning(f'Stopping with unresolved webhook requests for: {", ".join(pending)}. '
                           f'The startup or scheduled run will process them.')
        logger.info('Webhook server stopped.')
    return 0
