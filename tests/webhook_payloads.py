"""Sanitized webhook payloads shaped like the Radarr, Sonarr and Autopulse source classes.

Radarr/Sonarr: src/NzbDrone.Core/Notifications/Webhook/*Payload.cs (camelCase JSON).
Autopulse: crates/service/src/settings/webhooks/json.rs.
"""

RADARR_MOVIE = {'id': 1, 'title': 'Big Buck Bunny', 'year': 2008, 'folderPath': '/movies/Big Buck Bunny (2008)',
                'tmdbId': 10378, 'imdbId': 'tt1254207', 'tags': []}


def radarr_movie_file(name, file_id=1):
    return {'id': file_id, 'relativePath': name, 'path': f'/movies/Big Buck Bunny (2008)/{name}',
            'quality': 'Bluray-1080p', 'qualityVersion': 1, 'size': 1000, 'dateAdded': '2026-11-28T12:00:00Z'}


def radarr_test():
    return {'eventType': 'Test', 'instanceName': 'Radarr', 'applicationUrl': '',
            'movie': {'id': 1, 'title': 'Test Title', 'year': 1970, 'folderPath': 'C:\\testpath'},
            'remoteMovie': {'tmdbId': 1234, 'imdbId': '5678', 'title': 'Test title', 'year': 1970}}


def radarr_download(new='Big Buck Bunny (2008) Bluray-1080p.mkv', old=('Big Buck Bunny (2008).mkv',)):
    return {'eventType': 'Download', 'instanceName': 'Radarr', 'movie': dict(RADARR_MOVIE),
            'movieFile': radarr_movie_file(new, 2), 'isUpgrade': bool(old),
            'deletedFiles': [radarr_movie_file(name, 1) for name in old], 'downloadClient': 'client'}


def radarr_file_delete(name='Big Buck Bunny (2008).mkv', reason='manual'):
    return {'eventType': 'MovieFileDelete', 'instanceName': 'Radarr', 'movie': dict(RADARR_MOVIE),
            'movieFile': radarr_movie_file(name), 'deleteReason': reason}


def radarr_movie_delete(deleted_files=True):
    return {'eventType': 'MovieDelete', 'instanceName': 'Radarr', 'movie': dict(RADARR_MOVIE),
            'deletedFiles': deleted_files, 'movieFolderSize': 1000}


def radarr_rename():
    renamed = radarr_movie_file('Big Buck Bunny (2008) {tmdb-10378}.mkv')
    renamed['previousPath'] = '/movies/Big Buck Bunny (2008)/Big Buck Bunny (2008).mkv'
    return {'eventType': 'Rename', 'movie': dict(RADARR_MOVIE), 'renamedMovieFiles': [renamed]}


def radarr_grab():
    return {'eventType': 'Grab', 'movie': dict(RADARR_MOVIE), 'release': {'quality': 'Bluray-1080p'}}


SONARR_SERIES = {'id': 5, 'title': 'Breaking Bad', 'path': '/tv/Breaking Bad (2008)', 'tvdbId': 81189,
                 'tvMazeId': 169, 'tmdbId': 1396, 'imdbId': 'tt0903747', 'type': 'standard', 'year': 2008}


def sonarr_episode_file(name, file_id=1):
    return {'id': file_id, 'relativePath': f'Season 01/{name}', 'path': f'/tv/Breaking Bad (2008)/Season 01/{name}',
            'quality': 'WEBDL-1080p', 'qualityVersion': 1, 'size': 1000}


def sonarr_episodes(*tvdb_ids):
    return [{'id': 100 + i, 'episodeNumber': 3 + i, 'seasonNumber': 1, 'title': f'Episode {i}',
             'seriesId': 5, 'tvdbId': tvdb_id} for i, tvdb_id in enumerate(tvdb_ids)]


def sonarr_test():
    return {'eventType': 'Test', 'instanceName': 'Sonarr',
            'series': {'id': 1, 'title': 'Test Title', 'path': 'C:\\testpath', 'tvdbId': 1234},
            'episodes': [{'id': 123, 'episodeNumber': 1, 'seasonNumber': 1, 'title': 'Test title'}]}


def sonarr_download(new='Breaking Bad (2008) - S01E03.mkv', old=('Breaking Bad (2008) - S01E03 SDTV.mkv',)):
    return {'eventType': 'Download', 'instanceName': 'Sonarr', 'series': dict(SONARR_SERIES),
            'episodes': sonarr_episodes(349235), 'episodeFile': sonarr_episode_file(new, 2),
            'isUpgrade': bool(old), 'deletedFiles': [sonarr_episode_file(name, 1) for name in old]}


def sonarr_import_complete():
    return {'eventType': 'Download', 'instanceName': 'Sonarr', 'series': dict(SONARR_SERIES),
            'episodes': sonarr_episodes(349236, 349238),
            'episodeFiles': [sonarr_episode_file('Breaking Bad (2008) - S01E04.mkv', 7),
                             sonarr_episode_file('Breaking Bad (2008) - S01E05.mkv', 8)],
            'sourcePath': '/downloads/pack', 'destinationPath': '/tv/Breaking Bad (2008)'}


def sonarr_file_delete(name='Breaking Bad (2008) - S01E03.mkv', reason='missingFromDisk'):
    return {'eventType': 'EpisodeFileDelete', 'series': dict(SONARR_SERIES), 'episodes': sonarr_episodes(349235),
            'episodeFile': sonarr_episode_file(name), 'deleteReason': reason}


def sonarr_series_delete(deleted_files=True):
    return {'eventType': 'SeriesDelete', 'series': dict(SONARR_SERIES), 'deletedFiles': deleted_files}


def autopulse_batch(*events):
    return {'events': [{'event': event, 'action': 'processed', 'trigger': 'sonarr', 'files': files,
                        'file_count': len(files), 'timestamp': '2026-11-28T12:00:00+00:00'}
                       for event, files in events]}
