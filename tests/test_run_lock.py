"""
Tests for the cross-process run lock.
"""
import pytest

from run_lock import RunLock, RunLockTimeout


class TestRunLock:
    """RunLock serializes runs across processes and threads."""

    def test_acquire_and_release(self, tmp_path):
        path = tmp_path / 'lock'
        with RunLock(str(path)):
            assert path.exists()
        with RunLock(str(path), timeout=0.1):
            pass  # free again after release

    def test_second_holder_times_out(self, tmp_path):
        path = str(tmp_path / 'lock')
        with RunLock(path):
            with pytest.raises(RunLockTimeout, match='more than'):
                RunLock(path, timeout=0.2, poll_interval=0.05).acquire()

    def test_release_without_acquire_is_noop(self, tmp_path):
        RunLock(str(tmp_path / 'lock')).release()

    def test_lock_file_from_environment(self, tmp_path, monkeypatch):
        monkeypatch.setenv('DUMPSTERR_LOCK_FILE', str(tmp_path / 'custom.lock'))
        assert RunLock().path == tmp_path / 'custom.lock'
