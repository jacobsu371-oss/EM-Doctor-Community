"""崩溃恢复用独立进程测试，避免只验证 mock 的调用次数。"""
import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

from backend.engines.hfss_recovery import FileLease, recover_runs, write_runtime


class RecoveryTests(unittest.TestCase):
    def test_readonly_task_copy_can_be_cleaned_without_touching_siblings(self):
        import stat
        from backend.engines.hfss_recovery import cleanup_temp
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            run = root / str(uuid4())
            target = root / ('emdoctor-' + run.name)
            nested = target / 'restored_files'
            nested.mkdir(parents=True)
            (nested / 'geometry.blk').write_text('test')
            (nested / 'geometry.blk').chmod(stat.S_IREAD)
            nested.chmod(stat.S_IREAD)
            other = root / 'other'
            other.write_text('keep')
            with patch('backend.engines.hfss_recovery.temp_root', return_value=root):
                cleanup_temp(run)
            self.assertFalse(target.exists())
            self.assertEqual(other.read_text(), 'keep')

    def test_save_verification_checks_phase_and_all_ports(self):
        from backend.engines.hfss_native import verify_saved_network
        text = '# GHz S MA R 50\n' + ''.join('%s .1 0 .9 0 .9 0 .1 0\n' % f for f in (1, 2, 3))
        verify_saved_network(text, '! timestamp differs\n' + text, 'network.s2p')
        for changed in (text.replace('.1 0 .9', '.1 90 .9'), text.replace('.9 0 .1', '.8 0 .1')):
            with self.assertRaises(RuntimeError):
                verify_saved_network(text, changed, 'network.s2p')

    def test_complex_save_comparison_records_small_drift_and_rejects_larger_change(self):
        from backend.engines.hfss_native import verify_saved_network
        text = '# GHz S MA R 50\n' + ''.join('%s .1 180\n' % f for f in (1, 2, 3))
        compared = verify_saved_network(text, text.replace('.1 180', '.1000007 -180'), 'x.s1p')
        self.assertGreater(compared['max_abs_delta'], 0)
        self.assertEqual(compared['absolute_tolerance'], 1e-6)
        for changed in (text.replace('.1 180', '.10002 180'), text.replace('2 .1', '2.0001 .1')):
            with self.assertRaises(RuntimeError):
                verify_saved_network(text, changed, 'x.s1p')

    def test_recovery_keeps_diagnostics_and_only_removes_own_temp(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            artifacts, temp = root / 'artifacts', root / 'temp'
            run = artifacts / str(uuid4())
            run.mkdir(parents=True)
            working = temp / ('emdoctor-' + run.name)
            working.mkdir(parents=True)
            (working / 'run.log').write_text('partial solver log')
            other = temp / 'user-project'
            other.mkdir()
            write_runtime(run, dict(state='active', job_id='test', temp_root=str(temp)))
            with patch('backend.engines.hfss_recovery.temp_root', return_value=temp):
                with FileLease(run / 'runtime.lock'):
                    self.assertEqual(recover_runs(artifacts), {})
                    self.assertTrue(working.exists())
                self.assertEqual(recover_runs(artifacts), {'test': run})
                self.assertFalse(working.exists())
                self.assertTrue(other.exists())
                self.assertEqual((run / 'run.log').read_text(), 'partial solver log')
                self.assertEqual(recover_runs(artifacts), {'test': run})
                self.assertEqual(json.loads((run / 'runtime.json').read_text())['state'], 'cleaned')

    def test_changed_root_is_pending_until_original_config_restored(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            run = root / 'artifacts' / str(uuid4())
            run.mkdir(parents=True)
            original = root / 'original'
            working = original / ('emdoctor-' + run.name)
            working.mkdir(parents=True)
            write_runtime(run, dict(state='active', job_id='test', temp_root=str(original)))
            with patch('backend.engines.hfss_recovery.temp_root', return_value=root / 'other'):
                recover_runs(run.parent)
            self.assertTrue(working.exists())
            self.assertEqual(json.loads((run / 'runtime.json').read_text())['state'], 'cleanup_pending')
            with patch('backend.engines.hfss_recovery.temp_root', return_value=original):
                recover_runs(run.parent)
            self.assertFalse(working.exists())

    def test_recovery_survives_shutil_error_and_preserves_top_diagnostics(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            artifacts, temp = root / 'artifacts', root / 'temp'
            run = artifacts / str(uuid4())
            run.mkdir(parents=True)
            working = temp / ('emdoctor-' + run.name)
            working.mkdir(parents=True)
            (working / 'run.log').write_text('kept despite copytree failure')
            write_runtime(run, dict(state='active', job_id='job-err', temp_root=str(temp)))
            with patch('backend.engines.hfss_recovery.temp_root', return_value=temp), \
                 patch('backend.engines.hfss_recovery.shutil.copytree', side_effect=shutil.Error([('a', 'b', 'locked')])), \
                 patch('backend.engines.hfss_recovery.time.sleep'):
                recovered = recover_runs(artifacts)
            self.assertEqual(recovered, {'job-err': run})
            self.assertEqual((run / 'run.log').read_text(), 'kept despite copytree failure')
            runtime = json.loads((run / 'runtime.json').read_text())
            self.assertEqual(runtime['state'], 'cleanup_pending')
            self.assertTrue(working.exists())

    def test_archive_skips_aedt_temp_and_lock_files(self):
        from backend.engines.hfss_recovery import archive_working
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            working, folder = root / 'working', root / 'folder'
            (working / '_aedt_temp').mkdir(parents=True)
            (working / '_aedt_temp' / 'huge.tmp').write_text('scratch')
            (working / 'input.aedt.lock').write_text('lock')
            (working / 'input.aedt').write_text('project')
            (working / 'result.json').write_text('{"success": true}')
            folder.mkdir(parents=True)
            archive_working(working, folder, retries=1, delay=0)
            self.assertTrue((folder / 'result.json').is_file())
            self.assertTrue((folder / 'native' / 'input.aedt').is_file())
            self.assertFalse((folder / 'native' / '_aedt_temp').exists())
            self.assertFalse((folder / 'native' / 'input.aedt.lock').exists())

    @unittest.skipUnless(os.name == 'nt', 'Windows 内核进程保护')
    def test_force_killed_owner_reaps_child_and_grandchild(self):
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / 'pids.json'
            child_code = "import subprocess,sys,time,json; p=subprocess.Popen([sys.executable,'-c','import time;time.sleep(120)']); print(json.dumps([__import__('os').getpid(),p.pid]),flush=True);time.sleep(120)"
            owner_code = ("from backend.engines.process_guard import ProcessGuard; import sys,time; "
                          "g=ProcessGuard(); f=open(sys.argv[1],'w'); "
                          "p=g.launch([sys.executable,'-c',sys.argv[2]],stdout=f); time.sleep(120)")
            owner = subprocess.Popen([sys.executable, '-c', owner_code, str(output), child_code])
            handles = []
            kernel = ctypes.WinDLL('kernel32', use_last_error=True)
            kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            kernel.OpenProcess.restype = wintypes.HANDLE
            kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
            kernel.CloseHandle.argtypes = [wintypes.HANDLE]
            try:
                deadline = time.monotonic() + 15
                while time.monotonic() < deadline and (not output.exists() or not output.read_text().strip()):
                    if owner.poll() is not None:
                        self.fail('受保护进程启动失败')
                    time.sleep(.05)
                pids = json.loads(output.read_text())
                for pid in pids:
                    handle = kernel.OpenProcess(0x100000, False, pid)
                    self.assertTrue(handle)
                    handles.append(handle)
                owner.kill()  # 模拟服务被强制关闭，不执行 Python finally。
                owner.wait(timeout=10)
                for handle in handles:
                    self.assertEqual(kernel.WaitForSingleObject(handle, 10000), 0)
            finally:
                if owner.poll() is None:
                    owner.kill()
                    owner.wait(timeout=10)
                for handle in handles:
                    kernel.CloseHandle(handle)


if __name__ == '__main__':
    unittest.main()
