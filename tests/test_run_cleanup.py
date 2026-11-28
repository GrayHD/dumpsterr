"""
Tests for per-library statuses, dry-run mode, run scoping and the run lock.
"""
import json
import logging
import os
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
import requests

import main as main_module
from observability.metrics import MetricsCollector
from run_lock import RunLock


def _library(path, **overrides):
    library = {'name': 'Movies', 'path': [path], 'file_count': 100, 'media_count': 100,
               'min_files': 0, 'min_threshold': 90, 'section_key': '1'}
    library.update(overrides)
    return library


def _mock_plex(sections=None, refreshing=False, emptied=True):
    plex = Mock()
    plex.get_library_sections.return_value = sections or {'Movies': '1'}
    plex.get_library_size.return_value = 5
    plex.is_library_section_refreshing.return_value = refreshing
    plex.empty_section_trash.return_value = emptied
    return plex


@pytest.fixture
def plex_env(monkeypatch):
    monkeypatch.setenv('PLEX_URL', 'http://localhost:32400')
    monkeypatch.setenv('PLEX_TOKEN', 'test_token')


class TestProcessLibraryStatus:
    """process_library records its outcome on the library dictionary."""

    def test_emptied(self, test_files_dir):
        library = _library(test_files_dir)
        assert main_module.process_library(_mock_plex(), library, logging.getLogger('test')) is True
        assert library['status'] == main_module.STATUS_EMPTIED
        assert library['reason'] is None

    def test_refreshing_is_deferred(self, test_files_dir):
        library = _library(test_files_dir)
        assert main_module.process_library(_mock_plex(refreshing=True), library, logging.getLogger('test')) is False
        assert library['status'] == main_module.STATUS_DEFERRED
        assert library['reason'] == 'Plex is scanning the library'

    @pytest.mark.parametrize('overrides, reason', [
        ({'min_files': 1000}, 'Minimum file count not met'),
        ({'file_count': 10}, 'File count threshold not met'),
        ({'section_key': None}, 'Section not found in Plex'),
    ])
    def test_validation_failures(self, test_files_dir, overrides, reason):
        library = _library(test_files_dir, **overrides)
        assert main_module.process_library(_mock_plex(), library, logging.getLogger('test')) is False
        assert library['status'] == main_module.STATUS_FAILED
        assert library['reason'] == reason

    def test_invalid_directory_fails(self, temp_dir):
        library = _library(os.path.join(temp_dir, 'missing'))
        assert main_module.process_library(_mock_plex(), library, logging.getLogger('test')) is False
        assert library['status'] == main_module.STATUS_FAILED

    def test_empty_trash_not_confirmed(self, test_files_dir):
        library = _library(test_files_dir)
        assert main_module.process_library(_mock_plex(emptied=False), library, logging.getLogger('test')) is False
        assert library['status'] == main_module.STATUS_FAILED

    def test_dry_run_never_empties_trash(self, test_files_dir, caplog):
        plex = _mock_plex()
        library = _library(test_files_dir)
        with caplog.at_level(logging.INFO):
            result = main_module.process_library(plex, library, logging.getLogger('test'), dry_run=True)
        assert result is True
        assert library['status'] == main_module.STATUS_DRY_RUN
        plex.empty_section_trash.assert_not_called()
        assert 'Trash would be emptied' in caplog.text

    def test_dry_run_still_runs_safety_checks(self, test_files_dir):
        plex = _mock_plex()
        library = _library(test_files_dir, file_count=10)
        assert main_module.process_library(plex, library, logging.getLogger('test'), dry_run=True) is False
        assert library['status'] == main_module.STATUS_FAILED


@patch('main.plex_client.PlexClient')
class TestRunCleanup:
    """run_cleanup orchestrates libraries, statuses and exit codes."""

    def test_returns_statuses(self, mock_plex_class, test_files_dir, plex_env):
        mock_plex_class.return_value = _mock_plex()
        config_data = {'libraries': [{'name': 'Movies', 'path': test_files_dir, 'min_threshold': 0}]}

        exit_code, statuses = main_module.run_cleanup(config_data, logging.getLogger('test'))

        assert exit_code == 0
        assert statuses == {'Movies': {'status': 'emptied', 'reason': None}}

    def test_only_selected_libraries(self, mock_plex_class, test_files_dir, plex_env):
        plex = _mock_plex(sections={'Movies': '1', 'TV Shows': '2'})
        mock_plex_class.return_value = plex
        config_data = {'libraries': [
            {'name': 'Movies', 'path': test_files_dir, 'min_threshold': 0},
            {'name': 'TV Shows', 'path': test_files_dir, 'min_threshold': 0},
        ]}

        _, statuses = main_module.run_cleanup(config_data, logging.getLogger('test'), library_names=['TV Shows'])

        assert list(statuses) == ['TV Shows']
        plex.empty_section_trash.assert_called_once_with('2')
        plex.get_library_size.assert_called_once_with('2')

    def test_only_configured_sections_are_counted(self, mock_plex_class, test_files_dir, plex_env):
        plex = _mock_plex(sections={'Movies': '1', 'Music': '3', 'Photos': '4'})
        mock_plex_class.return_value = plex
        config_data = {'libraries': [{'name': 'Movies', 'path': test_files_dir, 'min_threshold': 0}]}

        main_module.run_cleanup(config_data, logging.getLogger('test'))

        plex.get_library_size.assert_called_once_with('1')

    def test_deferred_and_failed_is_partial_failure(self, mock_plex_class, test_files_dir, temp_dir, plex_env):
        plex = _mock_plex(sections={'Movies': '1', 'TV Shows': '2'}, refreshing=True)
        mock_plex_class.return_value = plex
        config_data = {'libraries': [
            {'name': 'Movies', 'path': test_files_dir, 'min_threshold': 0},
            {'name': 'TV Shows', 'path': os.path.join(temp_dir, 'missing'), 'min_threshold': 0},
        ]}

        exit_code, statuses = main_module.run_cleanup(config_data, logging.getLogger('test'))

        assert exit_code == 1
        assert statuses['Movies']['status'] == 'deferred'
        assert statuses['TV Shows']['status'] == 'failed'

    def test_invalid_path_does_not_stop_other_libraries(self, mock_plex_class, test_files_dir, temp_dir, plex_env):
        plex = _mock_plex(sections={'Movies': '1', 'TV Shows': '2'})
        mock_plex_class.return_value = plex
        config_data = {'libraries': [
            {'name': 'Movies', 'path': os.path.join(temp_dir, 'missing'), 'min_threshold': 0},
            {'name': 'TV Shows', 'path': test_files_dir, 'min_threshold': 0},
        ]}

        exit_code, statuses = main_module.run_cleanup(config_data, logging.getLogger('test'))

        assert exit_code == 1
        assert statuses['Movies']['status'] == 'failed'
        assert statuses['TV Shows']['status'] == 'emptied'
        plex.empty_section_trash.assert_called_once_with('2')

    def test_plex_error_fails_only_that_library(self, mock_plex_class, test_files_dir, plex_env):
        plex = _mock_plex(sections={'Movies': '1', 'TV Shows': '2'})
        plex.is_library_section_refreshing.side_effect = [requests.exceptions.ConnectionError('boom'), False]
        mock_plex_class.return_value = plex
        config_data = {'libraries': [
            {'name': 'Movies', 'path': test_files_dir, 'min_threshold': 0},
            {'name': 'TV Shows', 'path': test_files_dir, 'min_threshold': 0},
        ]}

        exit_code, statuses = main_module.run_cleanup(config_data, logging.getLogger('test'))

        assert exit_code == 1
        assert statuses['Movies'] == {'status': 'failed', 'reason': 'boom'}
        assert statuses['TV Shows']['status'] == 'emptied'

    def test_dry_run_setting(self, mock_plex_class, test_files_dir, plex_env):
        plex = _mock_plex()
        mock_plex_class.return_value = plex
        config_data = {'libraries': [{'name': 'Movies', 'path': test_files_dir, 'min_threshold': 0}],
                       'settings': {'dry_run': True}}

        exit_code, statuses = main_module.run_cleanup(config_data, logging.getLogger('test'))

        assert exit_code == 0
        assert statuses['Movies']['status'] == 'dry_run'
        plex.empty_section_trash.assert_not_called()

    def test_per_run_state_not_written_to_config(self, mock_plex_class, test_files_dir, plex_env):
        mock_plex_class.return_value = _mock_plex()
        config_data = {'libraries': [{'name': 'Movies', 'path': test_files_dir, 'min_threshold': 0}]}

        main_module.run_cleanup(config_data, logging.getLogger('test'))

        assert set(config_data['libraries'][0]) == {'name', 'path', 'min_threshold'}

    def test_metrics_record_trigger_and_deferral(self, mock_plex_class, test_files_dir, temp_dir, plex_env):
        mock_plex_class.return_value = _mock_plex(refreshing=True)
        config_data = {'libraries': [{'name': 'Movies', 'path': test_files_dir, 'min_threshold': 0}]}
        collector = MetricsCollector(str(Path(temp_dir) / 'metrics.json'))

        main_module.run_cleanup(config_data, logging.getLogger('test'), collector,
                                trigger='webhook', run_details={'webhook_events': 2})

        run = collector.get_current_metrics()
        assert run['trigger'] == 'webhook'
        assert run['webhook_events'] == 2
        assert run['libraries_deferred'] == 1
        assert run['libraries_failed'] == 0
        assert run['library_details'][0]['status'] == 'deferred'
        assert run['library_details'][0]['error_message'] == 'Plex is scanning the library'

    def test_lock_timeout_skips_run(self, mock_plex_class, test_files_dir, plex_env, monkeypatch):
        mock_plex_class.return_value = _mock_plex()
        monkeypatch.setattr(main_module, 'RunLock', lambda: RunLock(timeout=0.2, poll_interval=0.05))
        config_data = {'libraries': [{'name': 'Movies', 'path': test_files_dir, 'min_threshold': 0}]}

        with RunLock():
            exit_code, statuses = main_module.run_cleanup(config_data, logging.getLogger('test'))

        assert exit_code == 1
        assert statuses == {}
        mock_plex_class.assert_not_called()


class TestMetricsCompatibility:
    """Metrics files written by older versions keep working."""

    def test_old_metrics_file_without_deferred_counter(self, temp_dir):
        metrics_file = Path(temp_dir) / 'metrics.json'
        metrics_file.write_text(json.dumps({'last_updated': None, 'runs': [], 'summary': {
            'total_runs': 1, 'successful_runs': 1, 'partial_runs': 0, 'failed_runs': 0,
            'total_libraries_processed': 1, 'total_libraries_succeeded': 1, 'total_libraries_failed': 0}}))
        collector = MetricsCollector(str(metrics_file))
        collector.start_run()
        collector.add_library_result('Movies', False, 1, 1, 100.0, 'Plex is scanning the library', status='deferred')
        collector.end_run(0)
        collector.save_metrics()

        summary = json.loads(metrics_file.read_text())['summary']
        assert summary['total_libraries_deferred'] == 1
        assert summary['total_libraries_failed'] == 0


class TestCliModes:
    """cli_main flags used by the container entrypoint."""

    @patch('main.config.get_config')
    def test_webhook_enabled_flag(self, mock_get_config):
        mock_get_config.return_value = {'libraries': [], 'webhook': {'enabled': True}}
        assert main_module.cli_main(['--webhook-enabled']) == 0
        mock_get_config.return_value = {'libraries': []}
        assert main_module.cli_main(['--webhook-enabled']) == 1

    @patch('main.webhook.serve', return_value=0)
    @patch('main.setup_logging')
    @patch('main.config.get_config')
    def test_serve_flag_starts_webhook_server(self, mock_get_config, mock_setup_logging, mock_serve):
        mock_get_config.return_value = {'libraries': [], 'webhook': {'enabled': True}}
        assert main_module.cli_main(['--serve']) == 0
        mock_serve.assert_called_once()

    @patch('main.run_cleanup', return_value=(0, {'Movies': {'status': 'emptied', 'reason': None}}))
    def test_webhook_cleanup_callback(self, mock_run_cleanup):
        run = main_module._webhook_cleanup({'libraries': []}, logging.getLogger('test'))
        assert run(['Movies'], {'webhook_events': 1}) == {'Movies': {'status': 'emptied', 'reason': None}}
        kwargs = mock_run_cleanup.call_args.kwargs
        assert kwargs['library_names'] == ['Movies']
        assert kwargs['trigger'] == 'webhook'
        assert kwargs['run_details'] == {'webhook_events': 1}
