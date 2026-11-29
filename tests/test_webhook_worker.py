"""
Tests for the webhook cleanup worker: coalescing, readiness, retries and the service wiring.
"""
import logging
import threading

import pytest
import requests

from tests import webhook_payloads as payloads
from webhook import CleanupWorker, WebhookSettings, parse_payload, serve

MOVIES_ROOT = '/data/movies'
BBB = f'{MOVIES_ROOT}/Big Buck Bunny (2008)'


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class FakePlex:
    """Plex state for readiness checks: section details plus a mutable trash listing."""

    def __init__(self):
        self.sections = {
            'Movies': {'key': '1', 'type': 'movie', 'refreshing': False, 'locations': [MOVIES_ROOT]},
            'TV Shows': {'key': '2', 'type': 'show', 'refreshing': False, 'locations': ['/data/tv']},
            'Music': {'key': '3', 'type': 'artist', 'refreshing': False, 'locations': ['/data/music']},
        }
        self.trash = {'1': [], '2': []}
        self.fail = False

    def get_library_section_details(self):
        if self.fail:
            raise requests.exceptions.ConnectionError('Plex is down')
        return self.sections

    def get_trashed_items(self, key, section_type):
        if section_type not in ('movie', 'show'):
            raise ValueError(f"Trash listing is not supported for '{section_type}' libraries")
        return self.trash[key]


def trashed_movie(*media, title='Big Buck Bunny', guids=('tmdb://10378', 'imdb://tt1254207')):
    """Build a Plex trash entry; each media is (file, trashed)."""
    item = {'ratingKey': '1', 'title': title, 'guid': 'plex://movie/x', 'Guid': [{'id': g} for g in guids],
            'Media': [dict({'id': i, 'Part': [{'file': f}]}, **({'deletedAt': 1} if trashed else {}))
                      for i, (f, trashed) in enumerate(media)]}
    if all(trashed for _, trashed in media):
        item['deletedAt'] = 1
    return item


class Harness:
    def __init__(self, statuses=None, **settings):
        self.clock = FakeClock()
        self.plex = FakePlex()
        self.runs = []
        self.statuses = list(statuses or [])
        defaults = {'path_mappings': [{'from': '/movies', 'to': MOVIES_ROOT}, {'from': '/tv', 'to': '/data/tv'}]}
        self.settings = WebhookSettings(enabled=True, **{**defaults, **settings})
        self.worker = CleanupWorker(self.settings, self.plex, ['Movies', 'TV Shows', 'Music'], self._run, self.clock)

    def _run(self, libraries, details):
        self.runs.append((libraries, details))
        status = self.statuses.pop(0) if self.statuses else 'emptied'
        return {libraries[0]: {'status': status, 'reason': None if status == 'emptied' else 'protected'}}

    def submit(self, body):
        self.worker.submit(parse_payload(body))

    def step(self, seconds=0):
        self.clock.advance(seconds)
        return self.worker.process()


class TestCoalescing:
    def test_debounce_then_single_run(self):
        h = Harness()
        h.submit({'library': 'Movies'})
        h.step()
        assert h.runs == []  # within the debounce window
        h.step(2)
        h.submit({'library': 'Movies'})
        h.step(4)
        assert h.runs == []  # the second event postponed the attempt
        h.step(1)
        assert [r[0] for r in h.runs] == [['Movies']]
        assert h.runs[0][1]['webhook_events'] == 2
        assert h.worker.pending_libraries() == []

    def test_debounce_is_capped_by_fast_window(self):
        h = Harness(debounce_seconds=5, fast_retry_window_seconds=12)
        h.submit({'library': 'Movies'})
        for _ in range(4):  # a steady stream of events every 4 seconds
            h.step(4)
            h.submit({'library': 'Movies'})
        h.step(0)
        assert len(h.runs) == 1

    def test_latest_event_keeps_its_delay_after_debounce_cap(self):
        h = Harness(delay_seconds=10, fast_retry_window_seconds=7)
        h.submit({'library': 'Movies'})
        h.submit({'library': 'TV Shows'})
        h.step(8)
        h.submit({'library': 'Movies'})

        assert h.step(2) == 1018
        assert [r[0] for r in h.runs] == [['TV Shows']]
        h.step(7)
        assert len(h.runs) == 1
        h.step(1)
        assert h.runs[-1] == (['Movies'], {'webhook_events': 2, 'seconds_since_first_event': 18})

    def test_generic_request_targets_all_libraries(self):
        h = Harness()
        h.submit({})
        h.step(5)
        assert sorted(r[0][0] for r in h.runs) == ['Movies', 'Music', 'TV Shows']

    def test_libraries_are_independent(self):
        h = Harness(statuses=['deferred', 'emptied'])
        h.submit({'library': 'Movies'})
        h.submit({'library': 'TV Shows'})
        h.step(5)
        assert [r[0] for r in h.runs] == [['Movies'], ['TV Shows']]
        assert h.worker.pending_libraries() == ['Movies']

    def test_unmapped_path_is_dropped_with_warning(self, caplog):
        h = Harness(path_mappings=[])
        with caplog.at_level(logging.WARNING):
            h.submit(payloads.radarr_download())
            h.step(5)
        assert h.runs == []
        assert 'check webhook.path_mappings' in caplog.text


class TestReadiness:
    def test_autopulse_delay_gives_plex_time_to_start_scanning(self):
        h = Harness(delay_seconds=10)
        h.submit(payloads.autopulse_batch(('processed', [f'{BBB}/new.mkv'])))

        assert h.step(5) == 1010
        assert not h.runs
        h.plex.sections['Movies']['refreshing'] = True
        assert h.step(5) == 1015
        assert not h.runs
        h.plex.sections['Movies']['refreshing'] = False
        h.step(5)
        assert [r[0] for r in h.runs] == [['Movies']]

    def test_upgrade_waits_for_plex_to_trash_old_file(self):
        h = Harness()
        h.submit(payloads.radarr_download())
        h.step(5)
        assert h.runs == []  # Plex has not scanned: old file not trashed yet
        h.plex.trash['1'] = [trashed_movie((f'{BBB}/Big Buck Bunny (2008) Bluray-1080p.mkv', False),
                                           (f'{BBB}/Big Buck Bunny (2008).mkv', True))]
        h.step(5)
        assert len(h.runs) == 1

    def test_same_path_upgrade_needs_no_wait(self):
        h = Harness()
        h.submit(payloads.radarr_download(new='Big Buck Bunny (2008).mkv', old=('Big Buck Bunny (2008).mkv',)))
        h.step(5)
        assert len(h.runs) == 1

    def test_import_waits_until_replacement_is_attached(self):
        h = Harness()
        h.plex.trash['1'] = [trashed_movie((f'{BBB}/Big Buck Bunny (2008).mkv', True))]  # fully trashed
        h.submit(payloads.radarr_download(old=()))
        h.step(5)
        h.step(5)
        assert h.runs == []
        h.plex.trash['1'] = [trashed_movie((f'{BBB}/Big Buck Bunny (2008) Bluray-1080p.mkv', False),
                                           (f'{BBB}/Big Buck Bunny (2008).mkv', True))]
        h.step(5)
        assert len(h.runs) == 1

    def test_import_of_untrashed_media_runs_promptly(self):
        h = Harness()
        h.plex.trash['1'] = [trashed_movie(('/data/movies/Other (2000)/Other.mkv', True), guids=('tmdb://1',))]
        h.submit(payloads.radarr_download(old=()))
        h.step(5)
        assert len(h.runs) == 1

    def test_delete_waits_for_trash(self):
        h = Harness()
        h.submit(payloads.radarr_file_delete())
        h.step(5)
        assert h.runs == []
        h.plex.trash['1'] = [trashed_movie((f'{BBB}/Big Buck Bunny (2008).mkv', True))]
        h.step(5)
        assert len(h.runs) == 1

    def test_movie_delete_waits_for_files_in_folder(self):
        h = Harness()
        h.submit(payloads.radarr_movie_delete())
        h.step(5)
        assert h.runs == []
        h.plex.trash['1'] = [trashed_movie((f'{BBB}/anything.mkv', True))]
        h.step(5)
        assert len(h.runs) == 1

    def test_sonarr_episode_identity(self):
        h = Harness()
        episode = {'title': 'S1E3', 'guid': 'plex://episode/x', 'Guid': [{'id': 'tvdb://349235'}], 'deletedAt': 1,
                   'Media': [{'deletedAt': 1, 'Part': [{'file': '/data/tv/Breaking Bad (2008)/Season 01/old.mkv'}]}]}
        h.plex.trash['2'] = [episode]
        h.submit(payloads.sonarr_download(old=()))
        h.step(5)
        assert h.runs == []
        episode.pop('deletedAt')
        episode['Media'].append({'Part': [{'file': '/data/tv/Breaking Bad (2008)/Season 01/new.mkv'}]})
        h.step(5)
        assert [r[0] for r in h.runs] == [['TV Shows']]

    def test_episode_without_tvdb_ids_matched_by_folder_and_numbers(self):
        """If Plex stops providing TVDB IDs, the series folder plus SxxEyy still identifies the episode."""
        h = Harness()
        episode = {'type': 'episode', 'title': 'x', 'parentIndex': 1, 'index': 3, 'Guid': [{'id': 'tmdb://62087'}],
                   'deletedAt': 1, 'Media': [{'deletedAt': 1, 'Part': [
                       {'file': '/data/tv/Breaking Bad (2008)/Season 01/Breaking Bad (2008) - S01E03 SDTV.mkv'}]}]}
        h.plex.trash['2'] = [episode]
        h.submit(payloads.sonarr_download(old=()))
        h.step(5)
        assert h.runs == []  # recognized as the imported episode, still fully trashed
        episode.pop('deletedAt')
        episode['Media'].append({'Part': [{'file': '/data/tv/Breaking Bad (2008)/Season 01/Breaking Bad (2008) - S01E03.mkv'}]})
        h.step(5)
        assert len(h.runs) == 1

    def test_other_episode_in_same_folder_does_not_match(self):
        h = Harness()
        h.plex.trash['2'] = [{'type': 'episode', 'title': 'x', 'parentIndex': 1, 'index': 7, 'Guid': [], 'deletedAt': 1,
                              'Media': [{'deletedAt': 1, 'Part': [{'file': '/data/tv/Breaking Bad (2008)/Season 01/e7.mkv'}]}]}]
        h.submit(payloads.sonarr_download(old=()))
        h.step(5)
        assert len(h.runs) == 1

    def test_movie_without_ids_matched_by_folder(self):
        h = Harness()
        h.plex.trash['1'] = [trashed_movie((f'{BBB}/Big Buck Bunny (2008).mkv', True), guids=('local://12',))]
        h.submit(payloads.radarr_download(old=()))
        h.step(5)
        assert h.runs == []

    def test_flat_library_root_is_not_a_movie_folder(self):
        h = Harness()
        h.plex.trash['1'] = [trashed_movie((f'{MOVIES_ROOT}/Other.mkv', True), guids=('local://12',))]
        body = payloads.radarr_download(old=())
        body['movie']['folderPath'] = '/movies'
        body['movieFile']['path'] = '/movies/Big Buck Bunny (2008) Bluray-1080p.mkv'
        h.submit(body)
        h.step(5)
        assert len(h.runs) == 1

    def test_waits_while_plex_is_scanning(self):
        h = Harness()
        h.plex.sections['Movies']['refreshing'] = True
        h.submit({'library': 'Movies'})
        h.step(5)
        assert h.runs == []
        h.plex.sections['Movies']['refreshing'] = False
        h.step(5)
        assert len(h.runs) == 1

    def test_library_without_trash_support(self):
        h = Harness(path_mappings=[])
        h.submit(payloads.autopulse_batch(('processed', ['/data/music/Artist/track.flac'])))
        h.step(5)
        assert [r[0] for r in h.runs] == [['Music']]


class TestRetries:
    def test_retry_window_starts_after_latest_configured_delay(self):
        h = Harness(delay_seconds=10, fast_retry_window_seconds=5, retry_window_seconds=8)
        h.submit(payloads.radarr_file_delete())
        assert h.step(10) == 1015
        assert not h.runs

        h.step(4)
        h.submit({'library': 'Movies'})
        assert h.step(10) == 1029
        assert not h.runs
        h.plex.trash['1'] = [trashed_movie((f'{BBB}/Big Buck Bunny (2008).mkv', True))]
        h.step(5)
        assert [r[0] for r in h.runs] == [['Movies']]

    def test_fast_then_slow_retries_then_final_run(self):
        h = Harness()
        h.submit(payloads.radarr_file_delete())  # Plex never trashes the file
        checks = 0
        h.step(5)
        while h.clock.now < 1000 + 900:
            next_time = h.step(0)
            if next_time is None:
                break
            h.clock.now = next_time
            checks += 1
        h.step(0)
        assert len(h.runs) == 1  # one final run after the retry window
        assert h.runs[0][1]['seconds_since_first_event'] >= 900
        assert h.worker.pending_libraries() == []
        # ~23 fast checks in the first 120s, then one per minute for the remaining 780s
        assert 30 <= checks <= 40

    def test_deferred_run_is_retried_then_succeeds(self):
        h = Harness(statuses=['deferred', 'deferred', 'emptied'])
        h.submit({'library': 'Movies'})
        h.step(5)
        h.step(5)
        h.step(5)
        assert len(h.runs) == 3
        assert h.worker.pending_libraries() == []

    def test_deferred_after_window_gives_up(self, caplog):
        h = Harness(statuses=['deferred'] * 100, retry_window_seconds=30, fast_retry_window_seconds=10)
        h.submit({'library': 'Movies'})
        with caplog.at_level(logging.WARNING):
            for _ in range(20):
                if h.step(5) is None:
                    break
        assert h.worker.pending_libraries() == []
        assert 'Scheduled runs will retry' in caplog.text

    def test_non_retryable_deferral_is_not_rerun(self, caplog):
        """A library held back until a download finishes is not re-run every few seconds."""
        h = Harness()

        def protected(libraries, details):
            h.runs.append(libraries)
            return {libraries[0]: {'status': 'deferred', 'reason': 'awaiting a download', 'retry': False}}
        h.worker.run_cleanup = protected
        h.submit({'library': 'Movies'})
        with caplog.at_level(logging.INFO):
            h.step(5)
        assert h.step(60) is None
        assert len(h.runs) == 1
        assert 'The next webhook or scheduled run will check again' in caplog.text

    def test_failed_run_is_not_retried(self):
        h = Harness(statuses=['failed'])
        h.submit({'library': 'Movies'})
        h.step(5)
        assert h.step(60) is None
        assert len(h.runs) == 1

    def test_event_during_run_is_kept(self):
        h = Harness()

        def run_and_receive(libraries, details):
            h.runs.append((libraries, details))
            h.submit({'library': 'Movies'})  # arrives while the first run is in progress
            return {libraries[0]: {'status': 'emptied', 'reason': None}}
        h.worker.run_cleanup = run_and_receive
        h.submit({'library': 'Movies'})
        h.step(5)
        assert len(h.runs) == 1
        assert h.worker.pending_libraries() == ['Movies']  # newer request not discarded
        h.worker.run_cleanup = h._run
        h.step(5)
        assert len(h.runs) == 2

    def test_plex_down_while_resolving_keeps_events(self):
        h = Harness()
        h.plex.fail = True
        h.submit(payloads.radarr_file_delete())
        h.step(0)
        assert h.worker.pending_libraries() == []
        h.plex.fail = False
        h.plex.trash['1'] = [trashed_movie((f'{BBB}/Big Buck Bunny (2008).mkv', True))]
        h.step(5)
        h.step(5)
        assert len(h.runs) == 1

    def test_run_exception_is_contained(self, caplog):
        h = Harness()
        h.worker.run_cleanup = lambda libraries, details: (_ for _ in ()).throw(RuntimeError('boom'))
        h.submit({'library': 'Movies'})
        with caplog.at_level(logging.ERROR):
            h.step(5)
        assert 'Webhook cleanup failed' in caplog.text
        assert h.worker.pending_libraries() == []


class TestSettings:
    def test_defaults(self):
        settings = WebhookSettings.from_config({})
        assert (settings.enabled, settings.port, settings.debounce_seconds, settings.retry_window_seconds) == (
            False, 8080, 5, 900)
        assert settings.delay_seconds == 0

    @pytest.mark.parametrize('delay', [-1, float('inf'), float('nan')])
    def test_invalid_delay(self, delay):
        with pytest.raises(ValueError, match='delay_seconds'):
            WebhookSettings.from_config({'webhook': {'delay_seconds': delay}})

    def test_inconsistent_windows(self):
        with pytest.raises(ValueError, match='retry_window_seconds'):
            WebhookSettings.from_config({'webhook': {'fast_retry_window_seconds': 300, 'retry_window_seconds': 60}})


class TestServe:
    def test_validate_settings(self, monkeypatch):
        from webhook import validate_settings
        assert validate_settings({}) == []
        monkeypatch.delenv('WEBHOOK_TOKEN', raising=False)
        assert validate_settings({'webhook': {'enabled': True}}) == [
            'WEBHOOK_TOKEN must be set when webhook.enabled is true']
        monkeypatch.setenv('WEBHOOK_TOKEN', 'x' * 20)
        assert validate_settings({'webhook': {'enabled': True, 'bogus': 1}})[0].startswith('invalid webhook configuration')

    def test_requires_enabled_and_token(self, monkeypatch):
        logger = logging.getLogger('test')
        assert serve({'webhook': {'enabled': False}}, logger, lambda *a: {}) == 1
        monkeypatch.delenv('WEBHOOK_TOKEN', raising=False)
        assert serve({'webhook': {'enabled': True}}, logger, lambda *a: {}) == 1

    def test_end_to_end(self, monkeypatch):
        """A real HTTP request is acknowledged before the delay and then runs the callback."""
        monkeypatch.setenv('WEBHOOK_TOKEN', 'a-long-enough-test-token')
        monkeypatch.setenv('PLEX_URL', 'http://plex.invalid:32400')
        monkeypatch.setenv('PLEX_TOKEN', 'test')
        monkeypatch.setattr('webhook.service.plex_client.PlexClient', lambda **kw: FakePlex())
        runs = []
        done = threading.Event()

        def run_cleanup(libraries, details):
            runs.append(libraries)
            done.set()
            return {libraries[0]: {'status': 'emptied', 'reason': None}}

        # Bind to a free port first so the test knows where to send the request
        import socket
        with socket.socket() as s:
            s.bind(('127.0.0.1', 0))
            port = s.getsockname()[1]
        config_data = {'libraries': [{'name': 'Movies', 'path': '/x'}],
                       'webhook': {'enabled': True, 'host': '127.0.0.1', 'port': port,
                                   'delay_seconds': 2, 'debounce_seconds': 0}}
        stop = threading.Event()
        thread = threading.Thread(target=serve, args=(config_data, logging.getLogger('test'), run_cleanup, stop))
        thread.start()
        try:
            for _ in range(50):
                try:
                    response = requests.post(f'http://127.0.0.1:{port}/api/v1/trigger', json={'library': 'Movies'},
                                             headers={'X-Api-Key': 'a-long-enough-test-token'}, timeout=1)
                    break
                except requests.exceptions.ConnectionError:
                    threading.Event().wait(0.1)
            assert response.status_code == 202
            assert done.wait(5)
            assert runs == [['Movies']]
        finally:
            stop.set()
            thread.join(5)
        assert not thread.is_alive()


class TestReviewFixes:
    def test_identical_events_are_separate_requests(self):
        """Two identical events at the same instant must not be merged into one by equality."""
        h = Harness()
        h.submit({'library': 'Movies'})
        h.submit({'library': 'Movies'})
        h.step(0)
        pending = h.worker._pending['Movies']
        assert len(pending.expectations) == 2
        assert pending.expectations[0] != pending.expectations[1]

    def test_serve_reports_missing_plex_settings(self, monkeypatch, caplog):
        monkeypatch.setenv('WEBHOOK_TOKEN', 'a-long-enough-test-token')
        monkeypatch.delenv('PLEX_URL', raising=False)
        with caplog.at_level(logging.ERROR):
            assert serve({'webhook': {'enabled': True}}, logging.getLogger('test'), lambda *a: {}) == 1
        assert 'PLEX_URL and PLEX_TOKEN must be set' in caplog.text
