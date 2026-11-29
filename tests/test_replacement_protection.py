"""
Tests for Radarr/Sonarr replacement protection.
"""
import logging
from unittest.mock import Mock, patch

import pytest
import requests
import responses

import main as main_module
from arr_client import ArrError
from replacement_protection import LibraryProtection, ProtectionConfigError, ProtectionSettings
from replacement_protection.protection import external_ids

NOW = 1_800_000_000
HOUR = 3600


# -- fakes ---------------------------------------------------------------------

class FakeArr:
    """Stands in for ArrClient with canned data and call counting."""

    def __init__(self, name='radarr', kind='radarr', movies=None, series=None, episodes=None, queue=None, error=None):
        self.name, self.kind = name, kind
        self.movies = movies or []
        self.series = series or []
        self.episodes = episodes or {}
        self.queue = queue or []
        self.error = error
        self.calls = []

    def _call(self, name, *args):
        self.calls.append((name, args))
        if self.error:
            raise self.error

    def get_movies_by_tmdb(self, tmdb_id):
        self._call('movie', tmdb_id)
        return [m for m in self.movies if m.get('tmdbId') == tmdb_id]

    def get_all_movies(self):
        self._call('all')
        return self.movies

    def get_movie_queue(self, movie_id):
        self._call('movie_queue', movie_id)
        return [q for q in self.queue if q.get('movieId') == movie_id]

    def get_series_by_tvdb(self, tvdb_id):
        self._call('series', tvdb_id)
        return [s for s in self.series if s.get('tvdbId') == tvdb_id]

    def get_all_series(self):
        self._call('all_series')
        return self.series

    def get_episodes(self, series_id):
        self._call('episodes', series_id)
        return self.episodes.get(series_id, [])

    def get_episode_queue(self, episode_ids):
        self._call('episode_queue', tuple(episode_ids))
        return [q for q in self.queue if q.get('episodeId') in episode_ids]


class FakePlex:
    def __init__(self, section_type='movie', trash=None, shows=None):
        self.section = {'key': '1', 'type': section_type, 'refreshing': False, 'locations': ['/data']}
        self.trash = trash or []
        self.shows = shows or {}
        self.trash_calls = 0

    def get_library_section_details(self):
        return {'Movies': self.section, 'TV Shows': self.section}

    def get_trashed_items(self, key, section_type):
        self.trash_calls += 1
        return self.trash

    def get_metadata(self, rating_key):
        return self.shows.get(rating_key)


def movie_item(title='Tears of Steel', guids=('tmdb://133701', 'imdb://tt2285752'), versions=(True,),
               deleted_at=NOW - HOUR, rating_key='10'):
    """A Plex trash entry; versions lists whether each version is trashed."""
    item = {'ratingKey': rating_key, 'type': 'movie', 'title': title, 'year': 2012,
            'guid': 'plex://movie/abc', 'Guid': [{'id': g} for g in guids],
            'Media': [dict({'id': i, 'Part': [{'file': f'/data/{title}/{i}.mkv'}]},
                           **({'deletedAt': deleted_at} if trashed else {}))
                      for i, trashed in enumerate(versions)]}
    if all(versions):
        item['deletedAt'] = deleted_at
    return item


def episode_item(season=1, number=3, tvdb='349235', show_key='19', rating_key='23', aired=None):
    guids = [{'id': f'tvdb://{tvdb}'}] if tvdb else []
    return {'ratingKey': rating_key, 'type': 'episode', 'grandparentTitle': 'Breaking Bad', 'grandparentRatingKey': show_key,
            'parentIndex': season, 'index': number, 'Guid': guids, 'deletedAt': NOW - HOUR,
            **({'originallyAvailableAt': aired} if aired else {}),
            'Media': [{'id': 1, 'deletedAt': NOW - HOUR, 'Part': [{'file': '/data/tv/old.mkv'}]}]}


SHOW = {'ratingKey': '19', 'guid': 'plex://show/x', 'Guid': [{'id': 'tvdb://81189'}, {'id': 'tmdb://1396'}]}


def radarr_movie(monitored=True, has_file=False, movie_id=7, tmdb_id=133701):
    return {'id': movie_id, 'tmdbId': tmdb_id, 'imdbId': 'tt2285752', 'monitored': monitored,
            'hasFile': has_file, 'movieFileId': 3 if has_file else 0}


def sonarr_series(monitored=True, season_monitored=True, tmdb_id=1396, imdb_id='tt0903747'):
    return {'id': 5, 'tvdbId': 81189, 'tmdbId': tmdb_id, 'imdbId': imdb_id, 'monitored': monitored,
            'seasons': [{'seasonNumber': 1, 'monitored': season_monitored}]}


def sonarr_episode(monitored=True, has_file=False, episode_id=100, tvdb=349235, season=1, number=3, aired='2008-02-10'):
    return {'id': episode_id, 'seriesId': 5, 'tvdbId': tvdb, 'seasonNumber': season, 'episodeNumber': number,
            'airDate': aired,
            'monitored': monitored, 'hasFile': has_file, 'episodeFileId': 9 if has_file else 0}


def protection(*clients, library='Movies', **settings):
    return LibraryProtection(library, list(clients), ProtectionSettings(**settings), clock=lambda: NOW)


# -- movies --------------------------------------------------------------------

class TestMovieDecisions:
    def test_monitored_and_missing_is_protected(self):
        """Search underway, nothing found yet, queue empty, or downloading: all protected."""
        check = protection(FakeArr(movies=[radarr_movie()])).check(FakePlex(trash=[movie_item()]))
        assert not check.safe
        assert 'monitored in radarr and awaiting a replacement' in check.reason
        assert '"Tears of Steel" (2012)' in check.reason

    def test_file_imported_but_not_attached_is_protected(self):
        check = protection(FakeArr(movies=[radarr_movie(has_file=True)])).check(FakePlex(trash=[movie_item()]))
        assert not check.safe
        assert 'has a file that Plex has not attached yet' in check.reason

    def test_replacement_recognized_on_existing_entry_is_allowed(self):
        """New version attached, old version trashed: only the stale version is removed."""
        arr = FakeArr(movies=[radarr_movie(has_file=True)])
        check = protection(arr).check(FakePlex(trash=[movie_item(versions=(False, True))]))
        assert check.safe
        assert arr.calls == []  # no Arr lookups for entries that keep a version

    def test_unmonitored_and_missing_is_allowed(self):
        assert protection(FakeArr(movies=[radarr_movie(monitored=False)])).check(
            FakePlex(trash=[movie_item()])).safe

    @pytest.mark.parametrize('monitoring_fields', [{}, {'monitored': None}, {'monitored': 0}])
    def test_incomplete_movie_monitoring_status_defers(self, monitoring_fields):
        movie = radarr_movie()
        del movie['monitored']
        movie.update(monitoring_fields)
        arr = FakeArr(movies=[movie])
        check = protection(arr, max_protection_hours=0.5).check(FakePlex(trash=[movie_item()]))
        assert not check.safe and check.retry
        assert 'movie has missing or invalid monitored status' in check.reason

    def test_removed_from_radarr_is_allowed_by_default(self):
        assert protection(FakeArr(movies=[])).check(FakePlex(trash=[movie_item()])).safe

    def test_unmanaged_policy_protect(self):
        check = protection(FakeArr(movies=[]), unmanaged_media='protect').check(FakePlex(trash=[movie_item()]))
        assert not check.safe
        assert 'unmanaged_media: protect' in check.reason

    def test_no_ids_in_plex_is_protected(self):
        check = protection(FakeArr()).check(FakePlex(trash=[movie_item(guids=('local://99',))]))
        assert not check.safe
        assert 'no TMDB or IMDb ID' in check.reason

    def test_imdb_only_uses_full_movie_list_once(self):
        arr = FakeArr(movies=[radarr_movie()])
        plex = FakePlex(trash=[movie_item(guids=('imdb://tt2285752',), rating_key='1'),
                               movie_item(guids=('imdb://tt2285752',), rating_key='2')])
        assert not protection(arr).check(plex).safe
        assert [c[0] for c in arr.calls] == ['all']

    def test_imdb_only_unconfirmed_is_protected(self):
        arr = FakeArr(movies=[{**radarr_movie(), 'imdbId': None}])
        check = protection(arr).check(FakePlex(trash=[movie_item(guids=('imdb://tt9999999',))]))
        assert not check.safe and 'not every Radarr movie has an IMDb ID' in check.reason

    def test_imdb_only_reliably_unmanaged(self):
        arr = FakeArr(movies=[radarr_movie()])
        assert protection(arr).check(FakePlex(trash=[movie_item(guids=('imdb://tt9999999',))])).safe

    def test_ambiguous_match_is_protected(self):
        arr = FakeArr(movies=[radarr_movie(movie_id=1), radarr_movie(movie_id=2)])
        check = protection(arr).check(FakePlex(trash=[movie_item()]))
        assert not check.safe and 'matches 2 movies' in check.reason

    def test_multiple_instances_union(self):
        """A 1080p instance has dropped the movie but a 4K instance still monitors it."""
        hd = FakeArr(name='radarr', movies=[radarr_movie(monitored=False)])
        uhd = FakeArr(name='radarr-4k', movies=[radarr_movie()])
        check = protection(hd, uhd).check(FakePlex(trash=[movie_item()]))
        assert not check.safe and 'radarr-4k' in check.reason

    def test_api_failure_defers(self):
        check = protection(FakeArr(error=ArrError('radarr: GET /api/v3/movie returned HTTP 401'))).check(
            FakePlex(trash=[movie_item()]))
        assert not check.safe
        assert 'could not be verified' in check.reason and 'HTTP 401' in check.reason

    def test_failure_of_second_instance_defers(self):
        ok = FakeArr(name='radarr', movies=[radarr_movie(monitored=False)])
        down = FakeArr(name='radarr-4k', error=ArrError('radarr-4k: GET /api/v3/movie failed (ConnectTimeout)'))
        assert not protection(ok, down).check(FakePlex(trash=[movie_item()])).safe

    def test_incomplete_plex_listing_defers(self):
        plex = FakePlex()
        plex.get_trashed_items = Mock(side_effect=ValueError('Incomplete trash listing'))
        check = protection(FakeArr()).check(plex)
        assert not check.safe and 'Incomplete' in check.reason

    def test_empty_trash_is_safe_without_api_calls(self):
        arr = FakeArr()
        assert protection(arr).check(FakePlex(trash=[])).safe
        assert arr.calls == []

    def test_summary_counts_protected_entries(self, caplog):
        plex = FakePlex(trash=[
            {**movie_item(rating_key='1'), 'editionTitle': 'Extended Edition'},
            movie_item(rating_key='2'),
            movie_item(rating_key='3'),
        ])
        with caplog.at_level(logging.INFO):
            check = protection(FakeArr(movies=[radarr_movie()])).check(plex)
        assert check.reason.startswith('3 entries awaiting replacement')
        assert check.reason.endswith('and 2 more')
        assert 'Protecting "Tears of Steel" (2012) [Extended Edition] (Plex ID 1)' in caplog.text
        assert 'Protecting "Tears of Steel" (2012) (Plex ID 2)' in caplog.text
        assert 'Protecting "Tears of Steel" (2012) (Plex ID 3)' in caplog.text


class TestMaxProtection:
    def test_not_expired_is_protected(self):
        arr = FakeArr(movies=[radarr_movie()])
        assert not protection(arr, max_protection_hours=72).check(FakePlex(trash=[movie_item()])).safe
        assert ('movie_queue', (7,)) not in arr.calls

    def test_expired_and_not_downloading_is_allowed(self, caplog):
        arr = FakeArr(movies=[radarr_movie()])
        with caplog.at_level(logging.WARNING):
            check = protection(arr, max_protection_hours=72).check(
                FakePlex(trash=[movie_item(deleted_at=NOW - 73 * HOUR)]))
        assert check.safe
        assert 'No longer protecting' in caplog.text

    def test_expired_but_downloading_is_protected(self):
        arr = FakeArr(movies=[radarr_movie()], queue=[{'movieId': 7, 'status': 'downloading'}])
        check = protection(arr, max_protection_hours=72).check(FakePlex(trash=[movie_item(deleted_at=NOW - 73 * HOUR)]))
        assert not check.safe and 'download in progress' in check.reason

    def test_expiry_never_overrides_api_failure(self):
        arr = FakeArr(error=ArrError('down'))
        assert not protection(arr, max_protection_hours=1).check(
            FakePlex(trash=[movie_item(deleted_at=NOW - 100 * HOUR)])).safe


# -- episodes ------------------------------------------------------------------

class TestEpisodeDecisions:
    def sonarr(self, episode=None, **kwargs):
        return FakeArr(name='sonarr', kind='sonarr', series=[kwargs.pop('series', sonarr_series())],
                       episodes={5: [episode or sonarr_episode()]}, **kwargs)

    def plex(self, *items):
        return FakePlex(section_type='show', trash=list(items) or [episode_item()], shows={'19': SHOW})

    def test_monitored_missing_episode_is_protected(self):
        check = protection(self.sonarr(), library='TV Shows').check(self.plex())
        assert not check.safe
        assert '"Breaking Bad" S01E03' in check.reason

    def test_monitored_episode_in_unmonitored_season_is_protected(self):
        arr = self.sonarr(series=sonarr_series(season_monitored=False))
        check = protection(arr, library='TV Shows').check(self.plex())
        assert not check.safe and 'monitored in sonarr' in check.reason

    def test_unmonitored_series_is_allowed(self):
        assert protection(self.sonarr(series=sonarr_series(monitored=False)), library='TV Shows').check(self.plex()).safe

    @pytest.mark.parametrize('missing_status', ['series', 'episode'])
    def test_incomplete_sonarr_monitoring_status_defers(self, missing_status):
        records = {'series': sonarr_series(), 'episode': sonarr_episode()}
        del records[missing_status]['monitored']
        check = protection(self.sonarr(**records), library='TV Shows').check(self.plex())
        assert not check.safe and check.retry
        assert f'{missing_status} has missing or invalid monitored status' in check.reason

    def test_imported_but_not_attached_is_protected(self):
        check = protection(self.sonarr(sonarr_episode(has_file=True)), library='TV Shows').check(self.plex())
        assert not check.safe and 'not attached yet' in check.reason

    def test_matching_uses_episode_tvdb_id_not_numbering(self):
        """Plex numbers the episode S01E03 but Sonarr (e.g. scene/anime numbering) has it as S02E01."""
        arr = self.sonarr(sonarr_episode(monitored=False, season=2, number=1))
        assert protection(arr, library='TV Shows').check(self.plex()).safe

    def test_unknown_episode_id_is_protected(self):
        arr = self.sonarr(sonarr_episode(tvdb=999))
        check = protection(arr, library='TV Shows').check(self.plex())
        assert not check.safe and 'cannot match' in check.reason

    def test_numbering_only_match_cannot_release_monitored_series(self):
        """Plex and Sonarr may order episodes differently; a number-only match may be another episode."""
        arr = self.sonarr(sonarr_episode(monitored=False, tvdb=0))
        check = protection(arr, library='TV Shows').check(self.plex(episode_item(tvdb=None)))
        assert not check.safe and 'only by season/episode number' in check.reason

    def test_numbering_only_match_in_unmonitored_season_is_still_weak(self):
        arr = self.sonarr(sonarr_episode(monitored=False, tvdb=0), series=sonarr_series(season_monitored=False))
        check = protection(arr, library='TV Shows').check(self.plex(episode_item(tvdb=None)))
        assert not check.safe and 'only by season/episode number' in check.reason

    def test_air_date_match_without_episode_id(self):
        """No TVDB episode ID: the air date identifies the episode even with different numbering."""
        arr = self.sonarr(sonarr_episode(monitored=False, tvdb=0, season=2, number=1, aired='2008-02-10'))
        assert protection(arr, library='TV Shows').check(self.plex(episode_item(tvdb=None, aired='2008-02-10'))).safe

    def test_same_air_date_narrowed_by_number(self):
        arr = FakeArr(name='sonarr', kind='sonarr', series=[sonarr_series()], episodes={5: [
            sonarr_episode(episode_id=1, tvdb=0, number=3, monitored=False),
            sonarr_episode(episode_id=2, tvdb=0, number=4, monitored=True)]})
        plex = self.plex(episode_item(tvdb=None, number=3, aired='2008-02-10'))
        assert protection(arr, library='TV Shows').check(plex).safe

    def test_show_without_tvdb_matched_by_tmdb(self):
        plex = FakePlex(section_type='show', trash=[episode_item()], shows={'19': {'Guid': [{'id': 'tmdb://1396'}]}})
        arr = self.sonarr()
        check = protection(arr, library='TV Shows').check(plex)
        assert not check.safe and 'monitored in sonarr' in check.reason
        assert [c[0] for c in arr.calls] == ['all_series', 'episodes']

    def test_show_without_tvdb_not_in_sonarr_is_unmanaged(self):
        """Every Sonarr series has a TMDB ID, so an empty result is reliable."""
        plex = FakePlex(section_type='show', trash=[episode_item()], shows={'19': {'Guid': [{'id': 'tmdb://999'}]}})
        assert protection(self.sonarr(), library='TV Shows').check(plex).safe

    def test_show_without_tvdb_unconfirmed_is_protected(self):
        """Some Sonarr series lack a TMDB ID, so an empty result might only be a missing ID."""
        plex = FakePlex(section_type='show', trash=[episode_item()], shows={'19': {'Guid': [{'id': 'tmdb://999'}]}})
        arr = self.sonarr(series=sonarr_series(tmdb_id=0))
        check = protection(arr, library='TV Shows').check(plex)
        assert not check.safe and 'could not be confirmed as managed or unmanaged' in check.reason

    def test_no_show_id_is_protected(self):
        plex = FakePlex(section_type='show', trash=[episode_item()], shows={'19': {'Guid': []}})
        check = protection(self.sonarr(), library='TV Shows').check(plex)
        assert not check.safe and 'no TVDB, TMDB or IMDb ID for the show' in check.reason

    def test_series_not_in_sonarr_is_unmanaged(self):
        arr = FakeArr(name='sonarr', kind='sonarr', series=[])
        assert protection(arr, library='TV Shows').check(self.plex()).safe

    def test_multi_episode_file_and_caching(self):
        """Two trashed episodes from one double-episode file: one series and one episode list lookup."""
        arr = FakeArr(name='sonarr', kind='sonarr', series=[sonarr_series()], episodes={5: [
            sonarr_episode(episode_id=100, tvdb=349236, number=4), sonarr_episode(episode_id=101, tvdb=349238, number=5)]})
        plex = self.plex(episode_item(number=4, tvdb='349236', rating_key='24'),
                         episode_item(number=5, tvdb='349238', rating_key='25'))
        check = protection(arr, library='TV Shows').check(plex)
        assert check.reason.startswith('2 entries awaiting replacement')
        assert [c[0] for c in arr.calls] == ['series', 'episodes']

    def test_expired_but_downloading_episode(self):
        arr = self.sonarr(queue=[{'episodeId': 100}])
        check = protection(arr, library='TV Shows', max_protection_hours=0.5).check(self.plex())
        assert not check.safe and 'download in progress' in check.reason


# -- configuration and final revalidation --------------------------------------

class TestConfiguration:
    CONFIG = {'arr': {'unmanaged_media': 'protect', 'max_protection_hours': 48, 'timeout_seconds': 5, 'instances': [
        {'name': 'radarr', 'type': 'radarr', 'url': 'http://radarr:7878', 'api_key_env': 'RADARR_API_KEY'}]}}

    def test_disabled_without_arr_list(self):
        assert LibraryProtection.for_library(self.CONFIG, {'name': 'Movies'}) is None

    def test_builds_clients_from_environment(self, monkeypatch):
        monkeypatch.setenv('RADARR_API_KEY', 'abc')
        prot = LibraryProtection.for_library(self.CONFIG, {'name': 'Movies', 'arr': ['radarr']})
        assert [c.name for c in prot.clients] == ['radarr']
        assert prot.clients[0].timeout == 5
        assert prot.settings.unmanaged_media == 'protect'
        assert prot.settings.max_protection_hours == 48

    def test_missing_api_key(self, monkeypatch):
        monkeypatch.delenv('RADARR_API_KEY', raising=False)
        with pytest.raises(ProtectionConfigError, match='RADARR_API_KEY'):
            LibraryProtection.for_library(self.CONFIG, {'name': 'Movies', 'arr': ['radarr']})

    def test_unknown_instance(self):
        with pytest.raises(ProtectionConfigError, match='unknown Arr instance'):
            LibraryProtection.for_library(self.CONFIG, {'name': 'Movies', 'arr': ['nope']})

    def test_instance_type_must_match_library_type(self):
        with pytest.raises(ProtectionConfigError, match='use sonarr instances'):
            protection(FakeArr(kind='radarr'), library='TV Shows').check(FakePlex(section_type='show'))

    def test_unsupported_library_type(self):
        with pytest.raises(ProtectionConfigError, match='movie and TV libraries'):
            protection(FakeArr()).check(FakePlex(section_type='artist'))


class TestFinalRevalidation:
    def test_unchanged(self):
        plex = FakePlex(trash=[movie_item(versions=(False, True))])
        prot = protection(FakeArr())
        check = prot.check(plex)
        assert prot.unchanged(plex, check.fingerprint)

    def test_new_trash_since_check(self):
        plex = FakePlex(trash=[])
        prot = protection(FakeArr())
        check = prot.check(plex)
        plex.trash = [movie_item()]  # Arr deleted a file and Plex scanned it during validation
        assert not prot.unchanged(plex, check.fingerprint)

    def test_scan_started_since_check(self):
        plex = FakePlex(trash=[])
        prot = protection(FakeArr())
        check = prot.check(plex)
        plex.section['refreshing'] = True
        assert not prot.unchanged(plex, check.fingerprint)


class TestExternalIds:
    def test_new_and_legacy_agents(self):
        assert external_ids({'Guid': [{'id': 'tmdb://1'}, {'id': 'imdb://tt2'}]}) == {'tmdb': '1', 'imdb': 'tt2'}
        assert external_ids({'guid': 'com.plexapp.agents.imdb://tt0133093?lang=en'}) == {'imdb': 'tt0133093'}
        assert external_ids({'guid': 'com.plexapp.agents.thetvdb://121361?lang=en'}) == {'tvdb': '121361'}
        # Legacy *episode* guids hold the show's ID plus season/episode: not the episode's ID
        assert external_ids({'guid': 'com.plexapp.agents.thetvdb://121361/1/2?lang=en'}) == {}
        assert external_ids(None) == {}


# -- pipeline integration --------------------------------------------------------

@patch('main.plex_client.PlexClient')
class TestPipelineIntegration:
    def config(self, path, **library):
        return {'libraries': [dict({'name': 'Movies', 'path': path, 'min_threshold': 0, 'arr': ['radarr']}, **library)],
                'arr': {'instances': [{'name': 'radarr', 'type': 'radarr', 'url': 'http://radarr:7878',
                                       'api_key_env': 'RADARR_API_KEY'}]}}

    @pytest.fixture(autouse=True)
    def env(self, monkeypatch):
        monkeypatch.setenv('PLEX_URL', 'http://localhost:32400')
        monkeypatch.setenv('PLEX_TOKEN', 'test')
        monkeypatch.setenv('RADARR_API_KEY', 'abc')

    def plex(self, trash):
        plex = Mock()
        plex.get_library_sections.return_value = {'Movies': '1', 'TV Shows': '2'}
        plex.get_library_size.return_value = 5
        plex.is_library_section_refreshing.return_value = False
        plex.empty_section_trash.return_value = True
        plex.get_library_section_details.return_value = {
            'Movies': {'key': '1', 'type': 'movie', 'refreshing': False, 'locations': []},
            'TV Shows': {'key': '2', 'type': 'show', 'refreshing': False, 'locations': []}}
        plex.get_trashed_items.side_effect = lambda key, kind: trash.get(key, [])
        return plex

    @responses.activate
    def test_protected_entry_defers_library(self, mock_plex_class, test_files_dir):
        plex = self.plex({'1': [movie_item()]})
        mock_plex_class.return_value = plex
        responses.add(responses.GET, 'http://radarr:7878/api/v3/movie', json=[radarr_movie()], status=200)

        exit_code, statuses = main_module.run_cleanup(self.config(test_files_dir), logging.getLogger('test'))

        assert exit_code == 0
        assert statuses['Movies']['status'] == 'deferred'
        assert 'awaiting replacement' in statuses['Movies']['reason']
        plex.empty_section_trash.assert_not_called()
        assert responses.calls[0].request.headers['X-Api-Key'] == 'abc'

    @responses.activate
    def test_protected_library_does_not_block_others(self, mock_plex_class, test_files_dir):
        plex = self.plex({'1': [movie_item()], '2': [movie_item()]})
        mock_plex_class.return_value = plex
        responses.add(responses.GET, 'http://radarr:7878/api/v3/movie', json=[radarr_movie()], status=200)
        config_data = self.config(test_files_dir)
        config_data['libraries'].append({'name': 'TV Shows', 'path': test_files_dir, 'min_threshold': 0})

        _, statuses = main_module.run_cleanup(config_data, logging.getLogger('test'))

        assert statuses['Movies']['status'] == 'deferred'
        assert statuses['TV Shows']['status'] == 'emptied'
        plex.empty_section_trash.assert_called_once_with('2')

    def test_safe_library_is_emptied_after_revalidation(self, mock_plex_class, test_files_dir):
        plex = self.plex({'1': [movie_item(versions=(False, True))]})
        mock_plex_class.return_value = plex

        _, statuses = main_module.run_cleanup(self.config(test_files_dir), logging.getLogger('test'))

        assert statuses['Movies']['status'] == 'emptied'
        assert plex.get_trashed_items.call_count == 2  # check + final revalidation
        plex.empty_section_trash.assert_called_once_with('1')

    def test_trash_changed_before_emptying(self, mock_plex_class, test_files_dir):
        plex = self.plex({})
        listings = iter([[], [movie_item()]])
        plex.get_trashed_items.side_effect = lambda key, kind: next(listings)
        mock_plex_class.return_value = plex

        _, statuses = main_module.run_cleanup(self.config(test_files_dir), logging.getLogger('test'))

        assert statuses['Movies'] == {'status': 'deferred', 'reason': 'Plex trash changed during validation'}
        plex.empty_section_trash.assert_not_called()

    @responses.activate
    def test_dry_run_reports_protection(self, mock_plex_class, test_files_dir):
        plex = self.plex({'1': [movie_item()]})
        mock_plex_class.return_value = plex
        responses.add(responses.GET, 'http://radarr:7878/api/v3/movie', json=[radarr_movie()], status=200)
        config_data = self.config(test_files_dir)
        config_data['settings'] = {'dry_run': True}

        _, statuses = main_module.run_cleanup(config_data, logging.getLogger('test'))

        assert statuses['Movies']['status'] == 'deferred'
        plex.empty_section_trash.assert_not_called()

    def test_existing_checks_still_run_first(self, mock_plex_class, temp_dir):
        plex = self.plex({'1': [movie_item()]})
        mock_plex_class.return_value = plex

        _, statuses = main_module.run_cleanup(self.config(f'{temp_dir}/missing'), logging.getLogger('test'))

        assert statuses['Movies']['status'] == 'failed'
        plex.get_trashed_items.assert_not_called()
        plex.empty_section_trash.assert_not_called()

    def test_missing_api_key_fails_library(self, mock_plex_class, test_files_dir, monkeypatch):
        monkeypatch.delenv('RADARR_API_KEY')
        plex = self.plex({})
        mock_plex_class.return_value = plex

        _, statuses = main_module.run_cleanup(self.config(test_files_dir), logging.getLogger('test'))

        assert statuses['Movies']['status'] == 'failed'
        assert 'RADARR_API_KEY' in statuses['Movies']['reason']
        plex.empty_section_trash.assert_not_called()


class TestConfigValidation:
    """Schema and cross-reference validation of the arr section (uses the real schema)."""

    def write(self, temp_dir, data):
        import yaml
        from pathlib import Path
        path = Path(temp_dir) / 'config.yml'
        path.write_text(yaml.safe_dump(data))
        return str(path)

    def base(self, **arr):
        return {'libraries': [{'name': 'Movies', 'path': '/m', 'arr': ['radarr']}],
                'arr': dict({'instances': [{'name': 'radarr', 'type': 'radarr', 'url': 'http://radarr:7878',
                                            'api_key_env': 'RADARR_API_KEY'}]}, **arr)}

    def test_valid(self, temp_dir):
        import config
        data = config.get_config(self.write(temp_dir, self.base(unmanaged_media='protect', max_protection_hours=72)))
        assert data['libraries'][0]['arr'] == ['radarr']

    def test_unknown_reference(self, temp_dir):
        import config
        data = self.base()
        data['libraries'][0]['arr'] = ['radarr-4k']
        with pytest.raises(ValueError, match='unknown Arr instance'):
            config.get_config(self.write(temp_dir, data))

    def test_duplicate_names(self, temp_dir):
        import config
        data = self.base()
        data['arr']['instances'].append(dict(data['arr']['instances'][0]))
        with pytest.raises(ValueError, match='Duplicate'):
            config.get_config(self.write(temp_dir, data))

    @pytest.mark.parametrize('change', [
        {'unmanaged_media': 'delete'},
        {'max_protection_hours': 0},
        {'instances': [{'name': 'radarr', 'type': 'radarr', 'url': 'radarr:7878', 'api_key_env': 'K'}]},
        {'instances': [{'name': 'radarr', 'type': 'radarr', 'url': 'http://r', 'api_key': 'inline-secret'}]},
        {'instances': [{'name': 'radarr', 'type': 'lidarr', 'url': 'http://r', 'api_key_env': 'K'}]},
    ])
    def test_schema_rejects(self, temp_dir, change):
        import config
        import jsonschema
        with pytest.raises(jsonschema.ValidationError):
            config.get_config(self.write(temp_dir, self.base(**change)))

    @patch('main.config.get_config', side_effect=ValueError('Library "Movies" refers to unknown Arr instance(s) x'))
    def test_cli_reports_reference_errors(self, mock_get_config, capsys):
        assert main_module.cli_main([]) == 1
        assert 'Failed to load configuration' in capsys.readouterr().out


class TestBulkLookups:
    def test_many_trashed_movies_use_one_list_request(self):
        """A mount outage can make Plex trash a whole library; don't query Radarr once per movie."""
        movies = [radarr_movie(movie_id=i, tmdb_id=1000 + i, has_file=True) for i in range(30)]
        arr = FakeArr(movies=movies)
        trash = [movie_item(guids=(f'tmdb://{1000 + i}',), rating_key=str(i)) for i in range(30)]
        check = protection(arr).check(FakePlex(trash=trash))
        assert check.reason.startswith('30 entries awaiting replacement')
        assert [c[0] for c in arr.calls] == ['all']

    def test_many_trashed_episodes_use_one_series_list(self):
        arr = FakeArr(name='sonarr', kind='sonarr', series=[sonarr_series()],
                      episodes={5: [sonarr_episode(episode_id=i, tvdb=500 + i, number=i) for i in range(1, 26)]})
        trash = [episode_item(number=i, tvdb=str(500 + i), rating_key=str(i)) for i in range(1, 26)]
        plex = FakePlex(section_type='show', trash=trash, shows={'19': SHOW})
        assert not protection(arr, library='TV Shows').check(plex).safe
        assert [c[0] for c in arr.calls] == ['all_series', 'episodes']


class TestReviewFixes:
    """Findings from the independent review."""

    def test_uncertain_instance_protects_even_if_another_matched(self):
        """radarr has the movie unmonitored; radarr-4k can't confirm (a movie without IMDb ID)."""
        hd = FakeArr(name='radarr', movies=[radarr_movie(monitored=False)])
        uhd = FakeArr(name='radarr-4k', movies=[{**radarr_movie(movie_id=9, tmdb_id=1), 'imdbId': None}])
        check = protection(hd, uhd).check(FakePlex(trash=[movie_item(guids=('imdb://tt2285752',))]))
        assert not check.safe and 'confirm whether it is managed' in check.reason

    def test_uncertain_sonarr_instance_protects_even_if_another_matched(self):
        show = {'Guid': [{'id': 'tmdb://1396'}]}
        plex = FakePlex(section_type='show', trash=[episode_item()], shows={'19': show})
        unmonitored = FakeArr(name='sonarr', kind='sonarr', series=[sonarr_series(monitored=False)],
                              episodes={5: [sonarr_episode()]})
        unconfirmed = FakeArr(name='sonarr-4k', kind='sonarr', series=[{**sonarr_series(tmdb_id=0), 'id': 8}])
        assert not protection(unmonitored, unconfirmed, library='TV Shows').check(plex).safe

    def test_legacy_episode_guid_falls_back_to_number_and_date(self):
        """Previously the show ID was read as the episode ID and the entry was protected forever."""
        item = episode_item(tvdb=None, aired='2008-02-10')
        item['guid'] = 'com.plexapp.agents.thetvdb://81189/1/3?lang=en'
        arr = FakeArr(name='sonarr', kind='sonarr', series=[sonarr_series(season_monitored=False)],
                      episodes={5: [sonarr_episode(monitored=False, tvdb=0)]})
        assert protection(arr, library='TV Shows').check(FakePlex(section_type='show', trash=[item], shows={'19': SHOW})).safe

    def test_arr_results_with_other_ids_are_ignored(self):
        """If an Arr version ignored the ?tmdbId= filter, its single movie must not be taken as a match."""
        arr = FakeArr(movies=[radarr_movie(tmdb_id=999)])
        arr.get_movies_by_tmdb = lambda tmdb_id: arr.movies  # filter ignored
        assert protection(arr).check(FakePlex(trash=[movie_item()])).safe  # not managed -> allow (default)
        arr2 = FakeArr(movies=[radarr_movie(tmdb_id=999)])
        arr2.get_movies_by_tmdb = lambda tmdb_id: arr2.movies
        check = protection(arr2, unmanaged_media='protect').check(FakePlex(trash=[movie_item()]))
        assert 'unmanaged_media: protect' in check.reason


class TestRetryFlag:
    def test_waiting_for_download_is_not_retryable(self):
        check = protection(FakeArr(movies=[radarr_movie()])).check(FakePlex(trash=[movie_item()]))
        assert not check.safe and check.retry is False

    def test_imported_file_waiting_for_plex_is_retryable(self):
        check = protection(FakeArr(movies=[radarr_movie(has_file=True)])).check(FakePlex(trash=[movie_item()]))
        assert not check.safe and check.retry is True

    def test_api_error_is_retryable(self):
        check = protection(FakeArr(error=ArrError('down'))).check(FakePlex(trash=[movie_item()]))
        assert not check.safe and check.retry is True


class TestEpisodeBackupMatching:
    """When Plex has no TVDB episode ID (for example if Plex drops TheTVDB)."""

    def run(self, plex_item, *episodes, series=None):
        arr = FakeArr(name='sonarr', kind='sonarr', series=[series or sonarr_series()], episodes={5: list(episodes)})
        return protection(arr, library='TV Shows').check(
            FakePlex(section_type='show', trash=[plex_item], shows={'19': SHOW}))

    def test_tmdb_episode_id_when_sonarr_provides_it(self):
        """Ready for when Sonarr reports TMDB episode IDs: matches regardless of numbering."""
        item = episode_item(tvdb=None, season=1, number=3)
        item['Guid'] = [{'id': 'tmdb://62087'}]
        episode = {**sonarr_episode(monitored=False, tvdb=0, season=2, number=7, aired='2001-01-01'), 'tmdbId': 62087}
        assert self.run(item, episode).safe

    def test_number_and_date_agree(self):
        assert self.run(episode_item(tvdb=None, aired='2008-02-10'), sonarr_episode(monitored=False, tvdb=0)).safe

    def test_number_and_date_one_day_apart_still_agree(self):
        """TMDB and TVDB often list air dates a day apart."""
        assert self.run(episode_item(tvdb=None, aired='2008-02-11'),
                        sonarr_episode(monitored=False, tvdb=0, aired='2008-02-10')).safe

    @pytest.mark.parametrize('number_match_air_date', ['2008-02-11', '2008-02-17'])
    def test_number_and_date_disagree_is_protected(self, number_match_air_date):
        check = self.run(episode_item(tvdb=None, aired='2008-02-10'),
                         sonarr_episode(episode_id=1, tvdb=0, number=3, monitored=False, aired=number_match_air_date),
                         sonarr_episode(episode_id=2, tvdb=0, number=2, monitored=True, aired='2008-02-10'))
        assert not check.safe and 'exactly one episode' in check.reason

    def test_date_only_when_numbering_differs(self):
        """Plex S01E03 does not exist in Sonarr's numbering; the air date identifies the episode."""
        assert self.run(episode_item(tvdb=None, aired='2008-02-10'),
                        sonarr_episode(monitored=False, tvdb=0, season=2, number=1, aired='2008-02-10')).safe

    def test_number_only_is_weak(self):
        check = self.run(episode_item(tvdb=None, aired='2008-03-30'),
                         sonarr_episode(monitored=False, tvdb=0, aired='2008-02-10'))
        assert not check.safe and 'only by season/episode number' in check.reason

    def test_nothing_matches_is_protected(self):
        check = self.run(episode_item(tvdb=None, aired='1999-01-01', number=9),
                         sonarr_episode(monitored=False, tvdb=0))
        assert not check.safe and 'found 0' in check.reason


class TestConfigProblems:
    def test_missing_api_key_variable_is_a_config_problem(self, monkeypatch):
        from replacement_protection import config_problems
        config_data = {'libraries': [{'name': 'Movies', 'path': '/m', 'arr': ['radarr']}],
                       'arr': {'instances': [
                           {'name': 'radarr', 'type': 'radarr', 'url': 'http://r', 'api_key_env': 'RADARR_API_KEY'},
                           {'name': 'unused', 'type': 'radarr', 'url': 'http://u', 'api_key_env': 'UNUSED_KEY'}]}}
        monkeypatch.delenv('RADARR_API_KEY', raising=False)
        monkeypatch.delenv('UNUSED_KEY', raising=False)
        assert config_problems(config_data) == [
            'environment variable RADARR_API_KEY (API key for Arr instance "radarr") is not set']
        monkeypatch.setenv('RADARR_API_KEY', 'k')
        assert config_problems(config_data) == []

    @patch('main.config.get_config')
    def test_check_config_reports_it(self, mock_get_config, monkeypatch, capsys):
        mock_get_config.return_value = {'libraries': [{'name': 'Movies', 'path': '/m', 'arr': ['radarr']}],
                                        'arr': {'instances': [{'name': 'radarr', 'type': 'radarr', 'url': 'http://r',
                                                               'api_key_env': 'RADARR_API_KEY'}]}}
        monkeypatch.delenv('RADARR_API_KEY', raising=False)
        assert main_module.cli_main(['--check-config']) == 1
        assert 'RADARR_API_KEY' in capsys.readouterr().out


@patch('main.plex_client.PlexClient')
class TestRetryFlagInPipeline:
    @responses.activate
    def test_protected_library_reports_non_retryable(self, mock_plex_class, test_files_dir, monkeypatch):
        monkeypatch.setenv('PLEX_URL', 'http://localhost:32400')
        monkeypatch.setenv('PLEX_TOKEN', 'test')
        monkeypatch.setenv('RADARR_API_KEY', 'abc')
        integration = TestPipelineIntegration()
        mock_plex_class.return_value = integration.plex({'1': [movie_item()]})
        responses.add(responses.GET, 'http://radarr:7878/api/v3/movie', json=[radarr_movie()], status=200)
        _, statuses = main_module.run_cleanup(integration.config(test_files_dir), logging.getLogger('test'))
        assert statuses['Movies']['status'] == 'deferred'
        assert statuses['Movies']['retry'] is False
