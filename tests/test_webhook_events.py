"""
Tests for webhook payload parsing and path mapping.
"""
import pytest

from tests import webhook_payloads as payloads
from webhook import PayloadError, find_library, map_path, parse_payload
from webhook.paths import is_under, normalize


class TestRadarrPayloads:
    """Native Radarr webhook events."""

    def test_connection_test(self):
        event = parse_payload(payloads.radarr_test())
        assert event.is_test and event.source == 'radarr'
        assert event.all_paths == []

    def test_upgrade(self):
        event = parse_payload(payloads.radarr_download())
        assert event.source == 'radarr' and event.event_type == 'Download'
        assert event.added_paths == ['/movies/Big Buck Bunny (2008)/Big Buck Bunny (2008) Bluray-1080p.mkv']
        assert event.removed_paths == ['/movies/Big Buck Bunny (2008)/Big Buck Bunny (2008).mkv']
        assert event.guids == ['tmdb://10378', 'imdb://tt1254207']
        assert event.ignored_reason is None

    def test_import_carries_movie_folder(self):
        assert parse_payload(payloads.radarr_download()).media_folders == ['/movies/Big Buck Bunny (2008)']

    def test_fresh_import(self):
        event = parse_payload(payloads.radarr_download(old=()))
        assert len(event.added_paths) == 1
        assert event.removed_paths == []

    def test_delete_for_upgrade_is_only_a_library_hint(self):
        """The upgrade's Download event lists the replaced file; waiting on this one could stall."""
        event = parse_payload(payloads.radarr_file_delete(reason='upgrade'))
        assert event.removed_paths == []
        assert event.hint_paths == ['/movies/Big Buck Bunny (2008)/Big Buck Bunny (2008).mkv']
        assert parse_payload(payloads.sonarr_file_delete(reason='Upgrade')).removed_paths == []

    def test_file_delete(self):
        event = parse_payload(payloads.radarr_file_delete())
        assert event.removed_paths == ['/movies/Big Buck Bunny (2008)/Big Buck Bunny (2008).mkv']
        assert event.added_paths == []

    def test_movie_delete_with_files(self):
        event = parse_payload(payloads.radarr_movie_delete())
        assert event.removed_folders == ['/movies/Big Buck Bunny (2008)']
        assert event.ignored_reason is None

    def test_movie_delete_without_files_is_ignored(self):
        assert parse_payload(payloads.radarr_movie_delete(deleted_files=False)).ignored_reason

    def test_rename_is_a_library_hint_only(self):
        event = parse_payload(payloads.radarr_rename())
        assert event.removed_paths == [] and event.added_paths == []
        assert '/movies/Big Buck Bunny (2008)' in event.hint_paths

    def test_grab_is_ignored(self):
        assert 'do not change media files' in parse_payload(payloads.radarr_grab()).ignored_reason

    def test_unknown_event_is_ignored(self):
        assert parse_payload({'eventType': 'SomethingNew', 'movie': {}}).ignored_reason

    def test_invalid_ids_are_dropped(self):
        body = payloads.radarr_download()
        body['movie']['tmdbId'] = 'not-a-number'
        body['movie']['imdbId'] = 5
        assert parse_payload(body).guids == []


class TestSonarrPayloads:
    """Native Sonarr webhook events."""

    def test_connection_test(self):
        event = parse_payload(payloads.sonarr_test())
        assert event.is_test and event.source == 'sonarr'

    def test_upgrade(self):
        event = parse_payload(payloads.sonarr_download())
        assert event.added_paths == ['/tv/Breaking Bad (2008)/Season 01/Breaking Bad (2008) - S01E03.mkv']
        assert event.removed_paths == ['/tv/Breaking Bad (2008)/Season 01/Breaking Bad (2008) - S01E03 SDTV.mkv']
        assert event.guids == ['tvdb://349235']

    def test_tmdb_episode_ids_are_used_when_sonarr_sends_them(self):
        body = payloads.sonarr_download()
        body['episodes'][0]['tmdbId'] = 62087
        assert parse_payload(body).guids == ['tvdb://349235', 'tmdb://62087']

    def test_import_carries_folder_and_numbers(self):
        """Used to recognize the episode in Plex when Plex has no TVDB IDs."""
        event = parse_payload(payloads.sonarr_download())
        assert event.media_folders == ['/tv/Breaking Bad (2008)']
        assert event.episodes == [(1, 3)]

    def test_episode_numbers_are_validated(self):
        body = payloads.sonarr_download()
        body['episodes'] = [{'seasonNumber': False, 'episodeNumber': 3}, {'seasonNumber': 0, 'episodeNumber': 2},
                            {'seasonNumber': '1', 'episodeNumber': 4}]
        assert parse_payload(body).episodes == [(0, 2)]

    def test_import_complete_with_episode_files(self):
        event = parse_payload(payloads.sonarr_import_complete())
        assert [p.rsplit('/', 1)[1] for p in event.added_paths] == [
            'Breaking Bad (2008) - S01E04.mkv', 'Breaking Bad (2008) - S01E05.mkv']
        assert event.guids == ['tvdb://349236', 'tvdb://349238']

    def test_episode_file_delete(self):
        event = parse_payload(payloads.sonarr_file_delete())
        assert event.removed_paths == ['/tv/Breaking Bad (2008)/Season 01/Breaking Bad (2008) - S01E03.mkv']

    def test_series_delete(self):
        assert parse_payload(payloads.sonarr_series_delete()).removed_folders == ['/tv/Breaking Bad (2008)']
        assert parse_payload(payloads.sonarr_series_delete(deleted_files=False)).ignored_reason


class TestOtherPayloads:
    """Autopulse, generic and malformed payloads."""

    def test_autopulse_processed_files(self):
        event = parse_payload(payloads.autopulse_batch(('processed', ['/tv/a.mkv', '/tv/b.mkv']),
                                                       ('retrying', ['/tv/c.mkv'])))
        assert event.source == 'autopulse'
        assert event.hint_paths == ['/tv/a.mkv', '/tv/b.mkv']

    def test_autopulse_without_processed_files_is_ignored(self):
        assert parse_payload(payloads.autopulse_batch(('new', ['/tv/a.mkv']))).ignored_reason

    def test_generic_all_libraries(self):
        event = parse_payload({})
        assert event.source == 'generic' and event.libraries == []

    def test_generic_named_libraries(self):
        event = parse_payload({'library': 'Movies', 'libraries': ['TV Shows', 'Movies']})
        assert event.libraries == ['Movies', 'TV Shows']

    @pytest.mark.parametrize('body, message', [
        ([], 'JSON object'),
        ({'eventType': 5, 'movie': {}}, 'eventType'),
        ({'eventType': 'Download'}, 'Radarr or Sonarr'),
        ({'path': '/etc/passwd'}, 'Unrecognized payload fields'),
        ({'library': ''}, 'non-empty strings'),
        ({'libraries': 'Movies'}, 'must be a list'),
        ({'libraries': []}, 'must not be empty'),
        ({'eventType': 'Download', 'movie': {}, 'movieFile': {'path': 7}}, 'File paths'),
        ({'eventType': 'Download', 'movie': {}, 'deletedFiles': {'path': '/x'}}, 'must be a list'),
        ({'events': [{'event': 'processed', 'files': ['/x\x00y']}]}, 'File paths'),
    ])
    def test_malformed(self, body, message):
        with pytest.raises(PayloadError, match=message):
            parse_payload(body)

    def test_too_many_paths(self):
        files = [f'/tv/{i}.mkv' for i in range(1001)]
        with pytest.raises(PayloadError, match='Too many'):
            parse_payload(payloads.autopulse_batch(('processed', files)))

    def test_describe(self):
        assert parse_payload(payloads.radarr_download()).describe() == 'radarr Download (1 imported, 1 removed)'


class TestPaths:
    """Path normalization, mapping and library lookup."""

    def test_normalize(self):
        assert normalize('C:\\media\\Movies\\') == 'C:/media/Movies'
        assert normalize('/') == '/'

    def test_is_under_respects_path_components(self):
        assert is_under('/data/movies/A/a.mkv', '/data/movies')
        assert is_under('/data/movies', '/data/movies/')
        assert not is_under('/data/movies-4k/a.mkv', '/data/movies')

    def test_map_path(self):
        mappings = [{'from': '/movies', 'to': '/data/media/movies'}, {'from': '/', 'to': '/mnt'}]
        assert map_path('/movies/A/a.mkv', mappings) == '/data/media/movies/A/a.mkv'
        assert map_path('/tv/b.mkv', mappings) == '/mnt/tv/b.mkv'
        assert map_path('/movies-4k/c.mkv', [mappings[0]]) == '/movies-4k/c.mkv'
        assert map_path('\\\\nas\\movies\\x.mkv', [{'from': '//nas/movies', 'to': '/movies'}]) == '/movies/x.mkv'

    def test_find_library_prefers_deepest_root(self):
        sections = {'Movies': {'locations': ['/data/media']}, 'Movies 4K': {'locations': ['/data/media/4k']},
                    'TV': {'locations': ['/data/tv', '/more/tv']}}
        assert find_library('/data/media/4k/A/a.mkv', sections) == 'Movies 4K'
        assert find_library('/data/media/A/a.mkv', sections) == 'Movies'
        assert find_library('/more/tv/Show/s.mkv', sections) == 'TV'
        assert find_library('/elsewhere/a.mkv', sections) is None
