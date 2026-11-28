"""
Tests for the read-only Radarr/Sonarr client.
"""
import pytest
import requests
import responses

from arr_client import ArrClient, ArrError


class TestArrClient:
    @responses.activate
    def test_requests_and_auth_header(self):
        responses.add(responses.GET, 'http://radarr:7878/api/v3/movie', json=[{'id': 1}], status=200,
                      match=[responses.matchers.query_param_matcher({'tmdbId': '603'}),
                             responses.matchers.header_matcher({'X-Api-Key': 'secret'})])
        client = ArrClient('radarr', 'radarr', 'http://radarr:7878/', 'secret')
        assert client.get_movies_by_tmdb(603) == [{'id': 1}]

    @responses.activate
    def test_sonarr_endpoints(self):
        responses.add(responses.GET, 'http://sonarr:8989/api/v3/series', json=[], status=200,
                      match=[responses.matchers.query_param_matcher({'tvdbId': '81189'})])
        responses.add(responses.GET, 'http://sonarr:8989/api/v3/episode', json=[], status=200,
                      match=[responses.matchers.query_param_matcher({'seriesId': '5'})])
        responses.add(responses.GET, 'http://sonarr:8989/api/v3/queue/details', json=[], status=200,
                      match=[responses.matchers.query_param_matcher({'episodeIds': ['1', '2']})])
        client = ArrClient('sonarr', 'sonarr', 'http://sonarr:8989', 'secret')
        assert client.get_series_by_tvdb(81189) == []
        responses.add(responses.GET, 'http://sonarr:8989/api/v3/series', json=[{'id': 5}], status=200,
                      match=[responses.matchers.query_param_matcher({})])
        assert client.get_all_series() == [{'id': 5}]
        assert client.get_episodes(5) == []
        assert client.get_episode_queue([1, 2]) == []

    @responses.activate
    def test_auth_failure_message_has_no_key(self):
        responses.add(responses.GET, 'http://radarr:7878/api/v3/movie', status=401)
        client = ArrClient('radarr', 'radarr', 'http://radarr:7878', 'super-secret-key', max_retries=0)
        with pytest.raises(ArrError) as e:
            client.get_all_movies()
        assert 'HTTP 401' in str(e.value)
        assert 'super-secret-key' not in str(e.value)

    @responses.activate
    def test_timeout(self):
        responses.add(responses.GET, 'http://radarr:7878/api/v3/movie',
                      body=requests.exceptions.ConnectTimeout('timed out'))
        client = ArrClient('radarr', 'radarr', 'http://radarr:7878', 'k', max_retries=0)
        with pytest.raises(ArrError, match='ConnectTimeout'):
            client.get_all_movies()

    @responses.activate
    @pytest.mark.parametrize('body', ['not json', '{"page": 1}'])
    def test_unexpected_response(self, body):
        responses.add(responses.GET, 'http://radarr:7878/api/v3/movie', body=body, status=200)
        with pytest.raises(ArrError):
            ArrClient('radarr', 'radarr', 'http://radarr:7878', 'k').get_all_movies()

    @pytest.mark.parametrize('kwargs, message', [
        ({'kind': 'lidarr'}, 'unknown type'), ({'base_url': ''}, 'needs a url'), ({'api_key': ''}, 'no API key')])
    def test_invalid_arguments(self, kwargs, message):
        args = {'name': 'x', 'kind': 'radarr', 'base_url': 'http://x', 'api_key': 'k', **kwargs}
        with pytest.raises(ValueError, match=message):
            ArrClient(**args)
