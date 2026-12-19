import contextlib
import io
import json
from pathlib import Path
import runpy
import sys
import unittest
from unittest.mock import patch


class IndependentDemoTests(unittest.TestCase):
    def test_offline_replay(self):
        demo = Path(__file__).resolve().parents[1] / 'examples' / 'independent_demo.py'
        output = io.StringIO()
        with patch.object(sys, 'path', list(sys.path)), contextlib.redirect_stdout(output), \
                patch('clash_guard.api.Controller.__init__', side_effect=AssertionError('live controller')):
            runpy.run_path(str(demo), run_name='__main__')
        steps = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual([(s['scenario'], s['event'], s['active']) for s in steps], [
            ('startup', 'selection_grace', 'US A'),
            ('healthy', 'healthy', 'US A'),
            ('one_timeout', 'current_recovered', 'US A'),
            ('one_node_down', 'switch', 'US B'),
            ('region_down', 'switch', 'JP A'),
        ])
