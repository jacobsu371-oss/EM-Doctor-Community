import io
import unittest
from unittest.mock import Mock, patch
from backend.engines.hfss_native import terminate_process


class TerminationFallback(unittest.TestCase):
    def test_pid_denied_falls_back_to_owned_job_and_waits(self):
        process, guard = Mock(), Mock()
        process.wait.return_value = 1
        with patch('backend.engines.hfss_native._terminate_process', side_effect=PermissionError('denied')):
            log=io.StringIO()
            terminate_process(process,log,guard)
            guard.close.assert_called_once()
            process.wait.assert_called_once_with(timeout=30)
            self.assertIn('Job Object',log.getvalue())

    def test_failure_without_owned_job_is_not_silently_ignored(self):
        with patch('backend.engines.hfss_native._terminate_process', side_effect=PermissionError('denied')):
            with self.assertRaises(PermissionError):
                terminate_process(Mock(),io.BytesIO())
