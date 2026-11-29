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
        library = _library(test_files_dir, name='TV Shows', file_count=783, media_count=782)
        with caplog.at_level(logging.INFO):
            result = main_module.process_library(plex, library, logging.getLogger('test'), dry_run=True)
        assert result is True
        assert library['status'] == main_module.STATUS_DRY_RUN
        plex.empty_section_trash.assert_not_called()
        assert '783 filesystem entries / 782 Plex library items, 100.13%' in caplog.text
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

    @pytest.mark.parametrize('method, second_result', [
        ('get_library_size', 5),
        ('is_library_section_refreshing', False),
    ])
    def test_plex_error_fails_only_that_library(self, mock_plex_class, test_files_dir, plex_env, method, second_result):
        plex = _mock_plex(sections={'Movies': '1', 'TV Shows': '2'})
        getattr(plex, method).side_effect = [requests.exceptions.ConnectionError('boom'), second_result]
        mock_plex_class.return_value = plex
        config_data = {'libraries': [
            {'name': 'Movies', 'path': test_files_dir, 'min_threshold': 0},
            {'name': 'TV Shows', 'path': test_files_dir, 'min_threshold': 0},
        ]}

        exit_code, statuses = main_module.run_cleanup(config_data, logging.getLogger('test'))

        assert exit_code == 1
        assert statuses['Movies'] == {'status': 'failed', 'reason': 'boom'}
        assert statuses['TV Shows']['status'] == 'emptied'
        plex.empty_section_trash.assert_called_once_with('2')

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

    @patch('main.config.get_config')
    @patch('main.run_cleanup', return_value=(0, {'Movies': {'status': 'emptied', 'reason': None}}))
    def test_webhook_cleanup_callback(self, mock_run_cleanup, mock_get_config):
        mock_get_config.return_value = {'libraries': [{'name': 'Movies', 'path': '/m'}]}
        run = main_module._webhook_cleanup(logging.getLogger('test'))
        assert run(['Movies'], {'webhook_events': 1}) == {'Movies': {'status': 'emptied', 'reason': None}}
        kwargs = mock_run_cleanup.call_args.kwargs
        assert kwargs['library_names'] == ['Movies']
        assert kwargs['trigger'] == 'webhook'
        assert kwargs['run_details'] == {'webhook_events': 1}

    @patch('main.config.get_config')
    @patch('main.run_cleanup', return_value=(0, {}))
    def test_webhook_run_uses_current_config(self, mock_run_cleanup, mock_get_config):
        """Turning on dry_run without a restart applies to the next webhook run."""
        run = main_module._webhook_cleanup(logging.getLogger('test'))
        mock_get_config.return_value = {'libraries': [{'name': 'Movies', 'path': '/m'}], 'settings': {'dry_run': True}}
        run(['Movies'], {})
        assert mock_run_cleanup.call_args.args[0]['settings']['dry_run'] is True

    @patch('main.config.get_config', side_effect=ValueError('bad reference'))
    @patch('main.run_cleanup')
    def test_webhook_run_skipped_when_config_breaks(self, mock_run_cleanup, mock_get_config):
        run = main_module._webhook_cleanup(logging.getLogger('test'))
        result = run(['Movies'], {})
        assert result['Movies']['status'] == 'failed'
        assert result['Movies']['retry'] is False
        assert 'could not be reloaded' in result['Movies']['reason']
        mock_run_cleanup.assert_not_called()

    @patch('main.config.get_config', return_value={'libraries': []})
    @patch('main.run_cleanup', return_value=(0, {}))
    def test_webhook_run_for_removed_library(self, mock_run_cleanup, mock_get_config):
        result = main_module._webhook_cleanup(logging.getLogger('test'))(['Movies'], {})
        assert result['Movies'] == {'status': 'failed', 'reason': 'library is no longer configured', 'retry': False}

    @patch('main.config.get_config')
    def test_check_config(self, mock_get_config, monkeypatch, capsys):
        mock_get_config.return_value = {'libraries': []}
        assert main_module.cli_main(['--check-config']) == 0
        mock_get_config.return_value = {'libraries': [], 'webhook': {'enabled': True}}
        monkeypatch.delenv('WEBHOOK_TOKEN', raising=False)
        assert main_module.cli_main(['--check-config']) == 1
        assert 'WEBHOOK_TOKEN must be set' in capsys.readouterr().out
        monkeypatch.setenv('WEBHOOK_TOKEN', 'x' * 20)
        mock_get_config.return_value = {'libraries': [], 'webhook': {
            'enabled': True, 'fast_retry_window_seconds': 300, 'retry_window_seconds': 60}}
        assert main_module.cli_main(['--check-config']) == 1

    @patch('main.config.get_config', side_effect=FileNotFoundError('no config'))
    def test_check_config_load_failure(self, mock_get_config):
        assert main_module.cli_main(['--check-config']) == 1


@patch('main.plex_client.PlexClient')
class TestRetryFlag:
    def test_retry_flag_only_reported_when_false(self, mock_plex_class, test_files_dir, plex_env, monkeypatch):
        mock_plex_class.return_value = _mock_plex(refreshing=True)
        config_data = {'libraries': [{'name': 'Movies', 'path': test_files_dir, 'min_threshold': 0}]}
        _, statuses = main_module.run_cleanup(config_data, logging.getLogger('test'))
        assert 'retry' not in statuses['Movies']  # scanning is temporary: retry

        original = main_module.process_library

        def not_retryable(plex, library, logger, **kwargs):
            return main_module._set_status(library, main_module.STATUS_DEFERRED, 'waiting for a download', retry=False)
        monkeypatch.setattr(main_module, 'process_library', not_retryable)
        _, statuses = main_module.run_cleanup(config_data, logging.getLogger('test'))
        assert statuses['Movies'] == {'status': 'deferred', 'reason': 'waiting for a download', 'retry': False}
        monkeypatch.setattr(main_module, 'process_library', original)

    def test_other_timeouts_are_not_lock_contention(self, mock_plex_class, test_files_dir, plex_env):
        """A TimeoutError from inside a run is a failure of the run, not 'another run holds the lock'."""
        plex = _mock_plex()
        plex.get_library_sections.side_effect = TimeoutError('NFS stalled')
        mock_plex_class.return_value = plex
        config_data = {'libraries': [{'name': 'Movies', 'path': test_files_dir, 'min_threshold': 0}]}
        with pytest.raises(TimeoutError, match='NFS stalled'):
            main_module.run_cleanup(config_data, logging.getLogger('test'))
