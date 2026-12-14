from pathlib import Path
import tempfile
import unittest

from backend import agent
from backend.main import app
from backend.engines.hfss_native import profile_evidence
from backend.engines.adapters import HFSSParams


class HfssCoreTests(unittest.TestCase):
    def test_profile_distinguishes_machine_and_per_frequency_cores(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            folder = root / 'native/input.aedtresults/D.results'
            folder.mkdir(parents=True)
            profile = folder / 'run.profile'
            profile.write_text(r"""
ProfileItem('Machine', 0, 'I(5, 2, \'Cores\', 4, false)')
Name='Frequency Sweep'
I(0, 'Interpolating HFSS Frequency Sweep, Solving Distributed - up to 4 frequencies in parallel')
ProfileItem('Matrix Solve', 0, 'I(2, \'Cores\', 1, false)')
""")
            self.assertEqual(profile_evidence(root), dict(machine_cores=4, sweep_started=True,
                                                         parallel_frequency_limit=4))
            with profile.open('a') as f:
                f.write("ProfileItem('Frequency Sweep', 0, 'Elapsed Time')\n")
            self.assertTrue(profile_evidence(root)['sweep_summary_present'])
            (folder / 'other.profile').touch()
            self.assertEqual(profile_evidence(root), {})

    def test_core_count_is_explicit_and_not_selected_by_model(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'case.aedt'
            path.touch()
            params = dict(project=str(path), design='D', setup='S')
            for invalid in [True, 0, -1, 33, 1.5]:
                with self.assertRaises(ValueError):
                    HFSSParams(**params, cores=invalid)
            draft = agent.PlanDraft(solver='hfss', params=params | dict(cores=4), explanation='test')
            for n in [None, 1, 2]:
                request = agent.PlanRequest(prompt='run', context=params | dict(cores=n))
                self.assertEqual(agent.compile_draft(draft, request)['params']['cores'], n)
