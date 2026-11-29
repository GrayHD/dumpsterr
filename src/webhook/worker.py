"""Coalesce webhook events per library and run cleanup once Plex reflects them.

Plex gives no reliable "scan finished" signal (partial scans don't update the
section's scannedAt and are often too short to observe ``refreshing``), so the
worker checks the outcome instead, using the library's trash listing:

- a deleted or replaced file must show up as trashed media, and
- an imported movie or episode (matched by its TMDB/IMDb/TVDB ID) must no
  longer be fully trashed, i.e. Plex has attached the new file to it.

Readiness only decides *when* to run. Every run goes through the normal
validation pipeline, so safety never depends on these heuristics. If Plex
never reflects an event, the worker runs once more when the retry window ends
and then leaves the rest to scheduled runs.
"""
import logging
import threading
import time
from dataclasses import dataclass, field
from math import isfinite
from typing import Callable, Optional

from plex_client import is_fully_trashed

from .events import WebhookEvent
from .paths import find_library, is_under, map_path, normalize

logger = logging.getLogger(__name__)

PROCESSED_STATUSES = ('emptied', 'dry_run')


@dataclass
class WebhookSettings:
    """The ``webhook`` section of the configuration, with defaults."""
    enabled: bool = False
    host: str = '0.0.0.0'
    port: int = 8080
    debounce_seconds: float = 5
    fast_retry_interval_seconds: float = 5
    fast_retry_window_seconds: float = 120
    retry_interval_seconds: float = 60
    retry_window_seconds: float = 900
    path_mappings: list = field(default_factory=list)
    delay_seconds: float = 0

    @classmethod
    def from_config(cls, config_data: dict) -> 'WebhookSettings':
        """Build settings from the loaded configuration.

        Raises:
            ValueError: If the delay is invalid or the retry windows are inconsistent.
        """
        settings = cls(**(config_data.get('webhook') or {}))
        if not isfinite(settings.delay_seconds) or settings.delay_seconds < 0:
            raise ValueError('webhook.delay_seconds must be a finite, non-negative number')
        if settings.retry_window_seconds < settings.fast_retry_window_seconds:
            raise ValueError('webhook.retry_window_seconds must be at least webhook.fast_retry_window_seconds')
        return settings


@dataclass(eq=False)  # compared by identity: two identical events are still two requests
class _Expectation:
    """What one event should look like in one library's Plex trash, in Plex paths."""
    event: WebhookEvent
    received: float  # monotonic
    removed: list = field(default_factory=list)
    removed_folders: list = field(default_factory=list)
    guids: set = field(default_factory=set)
    folders: list = field(default_factory=list)  # movie/series folders of imports, in Plex paths
    episodes: set = field(default_factory=set)   # (season, episode) of imported episodes
    has_imports: bool = False

    def matches_import(self, item: dict, library_roots: list) -> bool:
        """True if a Plex trash entry is the movie/episode this event imported.

        External IDs are tried first. Without them (for example if Plex stops providing
        TVDB IDs), the entry must be in the import's movie/series folder and, for TV, have
        the same season and episode numbers. A folder that is a library root folder (flat
        layouts) is too broad to identify anything and is ignored.
        """
        if _item_guids(item) & self.guids:
            return True
        folders = [f for f in self.folders if not any(normalize(f) == normalize(root) for root in library_roots)]
        files = [part.get('file', '') for media in item.get('Media', []) for part in media.get('Part', [])]
        if not any(is_under(file, folder) for file in files if file for folder in folders):
            return False
        if self.episodes:
            return (item.get('parentIndex'), item.get('index')) in self.episodes
        return item.get('type') != 'episode'



@dataclass
class _Pending:
    expectations: list = field(default_factory=list)
    next_attempt: float = 0.0
    waiting_logged: bool = False

    @property
    def first_received(self) -> float:
        return min(e.received for e in self.expectations)


def _item_guids(item: dict) -> set:
    return {g.get('id') for g in item.get('Guid', []) if g.get('id')} | {item.get('guid')}


class CleanupWorker:
    """Queue of pending cleanup requests, processed on one thread.

    ``submit`` may be called from any thread (the HTTP handlers). ``run`` loops
    on the calling thread until the stop event is set; ``process`` performs one
    iteration and is used directly by tests with a fake clock.
    """

    def __init__(self, settings: WebhookSettings, plex, library_names: list,
                 run_cleanup: Callable[[list, dict], dict], clock: Callable[[], float] = time.monotonic):
        """Create the worker.

        Args:
            settings: Webhook timing and path mapping settings.
            plex: PlexClient used for readiness checks.
            library_names: Configured library names.
            run_cleanup: Called with ``([library], run_details)``; runs the normal
                pipeline for that library and returns ``{name: {'status', 'reason'}}``.
            clock: Monotonic clock (injectable for tests).
        """
        self.settings = settings
        self.plex = plex
        self.library_names = list(library_names)
        self.run_cleanup = run_cleanup
        self.clock = clock
        self._inbox = []
        self._inbox_retry_at = 0.0  # set when Plex could not be reached to resolve libraries
        self._pending: dict[str, _Pending] = {}
        self._cond = threading.Condition()

    # -- intake -----------------------------------------------------------

    def submit(self, event: WebhookEvent) -> None:
        """Queue an accepted event (thread-safe, returns immediately)."""
        with self._cond:
            self._inbox.append((event, self.clock()))
            self._cond.notify()

    def pending_libraries(self) -> list:
        """Libraries with unresolved requests (for logging and tests)."""
        return sorted(self._pending)

    def _resolve(self, event: WebhookEvent, received: float, sections: dict) -> dict:
        """Split an event into per-library expectations."""
        if event.source == 'generic':
            names = event.libraries or self.library_names
            return {name: _Expectation(event, received) for name in names}
        mappings = self.settings.path_mappings
        by_library = {}
        unmatched = []

        def library_for(path):
            plex_path = map_path(path, mappings)
            name = find_library(plex_path, sections)
            if name not in self.library_names:
                unmatched.append(plex_path)
                return None, plex_path
            by_library.setdefault(name, _Expectation(event, received, guids=set(event.guids)))
            return by_library[name], plex_path

        added = {normalize(map_path(p, mappings)) for p in event.added_paths}
        for path in event.removed_paths:
            expectation, plex_path = library_for(path)
            if expectation and normalize(plex_path) not in added:  # same-path upgrades are never trashed
                expectation.removed.append(plex_path)
        for path in event.removed_folders:
            expectation, plex_path = library_for(path)
            if expectation:
                expectation.removed_folders.append(plex_path)
        for path in event.added_paths:
            expectation, _ = library_for(path)
            if expectation:
                expectation.has_imports = True
                expectation.episodes.update(event.episodes)
        for path in event.media_folders:
            expectation, plex_path = library_for(path)
            if expectation:
                expectation.folders.append(plex_path)
        for path in event.hint_paths:
            library_for(path)
        if unmatched:
            logger.warning('Webhook %s: no configured Plex library contains %s; check webhook.path_mappings',
                           event.describe(), ', '.join(sorted(set(unmatched))[:3]))
        return by_library

    def _drain_inbox(self, now: float) -> None:
        with self._cond:
            inbox, self._inbox = self._inbox, []
        if not inbox:
            return
        try:
            sections = self.plex.get_library_section_details()
        except Exception as e:  # Plex unreachable: keep the events and try again shortly
            logger.warning('Could not read Plex libraries for %d webhook event(s): %s', len(inbox), e)
            with self._cond:
                self._inbox = inbox + self._inbox
            self._inbox_retry_at = now + self.settings.fast_retry_interval_seconds
            return
        for event, received in inbox:
            for library, expectation in self._resolve(event, received, sections).items():
                pending = self._pending.setdefault(library, _Pending())
                pending.expectations.append(expectation)
                # Trailing debounce: each new event postpones the attempt, but never past the
                # fast window, so a stream of imports cannot delay cleanup indefinitely. An event
                # arriving after the fast window triggers a prompt check.
                cap = pending.first_received + max(self.settings.debounce_seconds,
                                                   self.settings.fast_retry_window_seconds)
                pending.next_attempt = min(received + self.settings.debounce_seconds, max(cap, now))
                if self.settings.delay_seconds:
                    pending.next_attempt = max(pending.next_attempt, self._retry_window_start(pending))
                logger.info('[%s] Cleanup queued: %s', library, event.describe())

    # -- readiness ----------------------------------------------------------

    def _waiting_for(self, library: str, expectations: list) -> Optional[str]:
        """Return why the library is not ready yet, or None when Plex reflects every event."""
        section = self.plex.get_library_section_details().get(library)
        if section is None:
            return None  # let the pipeline report the missing library
        if section.get('refreshing'):
            return 'Plex is scanning the library'
        needs_trash = any(e.removed or e.removed_folders or (e.has_imports and (e.guids or e.folders))
                          for e in expectations)
        if not needs_trash:
            return None
        try:
            items = self.plex.get_trashed_items(section['key'], section.get('type'))
        except ValueError as e:
            if 'not supported' in str(e):
                return None  # no trash listing for this library type: nothing to wait for
            raise
        trashed_files = {normalize(part['file'])
                         for item in items for media in item.get('Media', []) if 'deletedAt' in media
                         for part in media.get('Part', []) if part.get('file')}
        for expectation in expectations:
            for path in expectation.removed:
                if normalize(path) not in trashed_files:
                    return f'waiting for Plex to mark {path} as removed'
            for folder in expectation.removed_folders:
                if not any(is_under(f, folder) for f in trashed_files):
                    return f'waiting for Plex to mark files in {folder} as removed'
            if expectation.has_imports:
                for item in items:
                    if is_fully_trashed(item) and expectation.matches_import(item, section.get('locations', [])):
                        return f'replacement for "{item.get("title")}" not yet recognized by Plex'
        return None

    # -- processing ----------------------------------------------------------

    def _retry_window_start(self, pending: _Pending) -> float:
        if self.settings.delay_seconds:
            # Expectations are appended in receipt order. Give the newest event time to settle
            # and a full readiness window even if it joined a batch that was already retrying.
            return pending.expectations[-1].received + self.settings.delay_seconds
        return pending.first_received

    def _schedule_retry(self, pending: _Pending, now: float) -> None:
        elapsed = now - self._retry_window_start(pending)
        interval = (self.settings.fast_retry_interval_seconds
                    if elapsed < self.settings.fast_retry_window_seconds
                    else self.settings.retry_interval_seconds)
        pending.next_attempt = now + interval

    def _attempt(self, library: str, pending: _Pending, now: float) -> None:
        elapsed = now - pending.first_received
        final = now - self._retry_window_start(pending) >= self.settings.retry_window_seconds
        if not final:
            try:
                waiting = self._waiting_for(library, pending.expectations)
            except Exception as e:  # Plex unreachable or incomplete data: wait and retry
                waiting = f'could not check Plex ({e})'
            if waiting:
                log = logger.debug if pending.waiting_logged else logger.info
                log('[%s] Cleanup deferred: %s', library, waiting)
                pending.waiting_logged = True
                self._schedule_retry(pending, now)
                return
        details = {'webhook_events': len(pending.expectations), 'seconds_since_first_event': round(elapsed, 1)}
        if final:
            logger.warning('[%s] Plex did not reflect the webhook changes within %ss; running cleanup anyway',
                           library, self.settings.retry_window_seconds)
        try:
            result = self.run_cleanup([library], details).get(library) or {}
        except Exception as e:
            logger.exception('[%s] Cleanup run failed: %s', library, e)
            result = {'status': 'failed', 'reason': str(e)}
        status, reason = result.get('status'), result.get('reason')
        retire = True
        if status in PROCESSED_STATUSES:
            logger.info('[%s] Webhook cleanup finished (%s) %.1fs after the first event', library, status, elapsed)
        elif status == 'failed':
            logger.error('[%s] Webhook cleanup failed: %s. Scheduled runs will retry.', library, reason)
        elif result.get('retry') is False:
            # e.g. an entry waiting for a download: re-running every few seconds cannot help
            logger.info('[%s] Cleanup deferred: %s. The next webhook or scheduled run will check again.',
                        library, reason)
        elif final:
            logger.warning('[%s] Cleanup still deferred after %ss (%s). Scheduled runs will retry.',
                           library, self.settings.retry_window_seconds, reason)
        else:
            logger.info('[%s] Cleanup deferred: %s', library, reason or 'run did not complete')
            retire = False
            self._schedule_retry(pending, self.clock())
        if retire:
            # Events that arrived during the run are still in the inbox; they start a new request.
            del self._pending[library]

    def process(self, now: Optional[float] = None) -> Optional[float]:
        """Run one iteration: take new events, attempt due libraries.

        Returns:
            The monotonic time of the next scheduled attempt, or None if idle.
        """
        now = self.clock() if now is None else now
        if now >= self._inbox_retry_at:
            self._drain_inbox(now)
        for library in list(self._pending):
            pending = self._pending.get(library)
            if pending and pending.next_attempt <= now:
                self._attempt(library, pending, now)
                # pick up events that arrived during the run before the next library
                self._drain_inbox(self.clock())
        times = [p.next_attempt for p in self._pending.values()]
        if self._inbox:
            times.append(self._inbox_retry_at)
        return min(times) if times else None

    def run(self, stop: threading.Event) -> None:
        """Process events until ``stop`` is set."""
        while not stop.is_set():
            next_time = self.process()
            with self._cond:
                if self._inbox and self.clock() >= self._inbox_retry_at:
                    continue
                timeout = None if next_time is None else max(0.0, next_time - self.clock())
                self._cond.wait(timeout=min(timeout, 1.0) if timeout is not None else 1.0)
