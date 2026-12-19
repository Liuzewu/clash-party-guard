"""The selector and all business probes in this suite are in memory."""
import copy
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch
from contextlib import redirect_stdout
import io

from clash_guard.__main__ import main
from clash_guard.api import ControllerError, parse_timestamp
from clash_guard.config import load
from clash_guard.core import Guard
from clash_guard.independent import improvement
from examples.independent_demo import DemoController

EXAMPLE = Path(__file__).resolve().parents[1] / 'examples' / 'independent.json'


class LocalTests(unittest.TestCase):
    def setUp(self):
        self.cfg = load(EXAMPLE)
        self.api = DemoController(self.cfg)
        self.api.delays = dict(self.api.delays)
        self.guard = Guard(self.api, self.cfg, switch=True, clock=lambda: self.api.now)
        self.first = self.cfg['targets'][0]['url']
        self.assertEqual(self.step()['event'], 'selection_grace')

    def step(self, seconds=5):
        self.api.now += seconds
        return self.guard.step(self.api.now)

    def target_failures(self, responses):
        original = self.api.probe

        def fail(node, target):
            if node == 'US A' and target['url'] == self.first and responses:
                value = responses.pop(0)
                if isinstance(value, Exception):
                    raise value
                return value
            return original(node, target)
        self.api.probe = fail

    def test_two_real_standbys(self):
        self.assertEqual(self.step()['standbys'], ['US B', 'JP A'])
        self.api.down.add('US B')
        self.assertEqual(self.step(20)['standbys'], ['JP A'])

    def test_one_endpoint_recovers_on_third_try(self):
        self.target_failures([None, None, 75])
        self.assertEqual(self.step()['event'], 'current_recovered')
        self.assertEqual(self.api.current, 'US A')

    def test_one_endpoint_repeated_outage(self):
        self.target_failures([None] * 3)
        result = self.step()
        self.assertEqual(result['reason'], 'service_failure')
        self.assertEqual(self.api.current, 'US B')

    def test_monitor_error_never_authorizes_move(self):
        self.target_failures([None, None, ControllerError('invalid')])
        self.assertEqual(self.step()['event'], 'monitor_error')
        self.assertEqual(self.api.current, 'US A')

    def test_rescue_is_parallel(self):
        barrier = threading.Barrier(6, timeout=3)
        original = self.api.probe
        self.api.down.add('US A')
        lock = threading.Lock()
        count = [0]

        def synchronize(n, t):
            with lock:
                count[0] += 1
                second_round = count[0] > 2
            if second_round:
                barrier.wait()
            return original(n, t)
        self.api.probe = synchronize
        self.assertEqual(self.step()['event'], 'switch')
        self.assertEqual(count[0], 8)

    def test_second_local_before_crossing(self):
        self.api.delays['US C'] = 240
        self.guard.local.regions['US C'] = 'US'
        self.api.down.update(['US A', 'US B'])
        self.assertEqual(self.step()['candidate'], 'US C')

    def test_error_on_one_spare_does_not_block_a_verified_spare(self):
        original = self.api.probe
        self.api.down.add('US A')

        def fail(n, t):
            if n == 'US B':
                raise ControllerError('no observation')
            return original(n, t)
        self.api.probe = fail
        self.assertEqual(self.step()['candidate'], 'JP A')

    def test_blocked_current_never_receives_business_requests(self):
        self.api.current = 'HK A'
        seen = []
        probe = self.api.probe
        def capture(name, target):
            seen.append(name)
            return probe(name, target)
        self.api.probe = capture
        self.assertEqual(self.step()['event'], 'selection_grace')
        self.assertEqual(self.step()['reason'], 'excluded_region')
        self.assertNotIn('HK A', seen)
        self.assertEqual(self.api.current, 'US A')

    def test_unknown_manual_region_no_traffic(self):
        self.api.delays['Unmapped'] = 5
        self.api.current = 'Unmapped'
        self.step()
        with patch.object(self.api, 'probe', side_effect=AssertionError('probe')):
            self.assertEqual(self.step()['event'], 'region_unmapped')
        self.assertEqual(self.api.current, 'Unmapped')

    def test_no_viable_spare(self):
        self.api.down.update(['US A', 'US B', 'JP A'])
        self.api.delays['Unmapped'] = 15
        self.assertEqual(self.step()['event'], 'no_candidate')
        self.assertEqual(self.api.current, 'US A')

    def test_dry_run(self):
        self.guard.switch = False
        self.api.down.add('US A')
        self.assertEqual(self.step()['event'], 'would_switch')
        self.assertEqual(self.api.current, 'US A')

    def test_manual_change_during_probes(self):
        self.api.down.add('US A')
        original = self.api.probe

        def change(n, t):
            if n == 'US B':
                self.api.current = 'JP A'
            return original(n, t)
        self.api.probe = change
        self.assertEqual(self.step()['event'], 'selection_changed')
        self.assertEqual(self.api.current, 'JP A')

    def test_reloaded_cards_require_fresh_evidence(self):
        self.api.down.add('US A')
        original = self.api.proxies
        seen = set()

        def proxies():
            px = original()
            for n in self.api.delays:
                if n not in seen:
                    px[n]['extra'] = {}
            return px
        probe = self.api.probe

        def observe(n, t):
            if t['url'] == self.cfg['health_url'] and n == 'JP A':
                seen.add(n)
            return probe(n, t)
        self.api.proxies, self.api.probe = proxies, observe
        self.assertEqual(self.step()['candidate'], 'JP A')

    def test_skip_aliases_and_handle_changed_identity(self):
        self.guard.node_identity_provider = lambda: {'US A': 'x', 'US B': 'x', 'JP A': 'j'}
        self.step()
        self.api.down.add('US A')
        self.assertEqual(self.step()['candidate'], 'JP A')

    def test_stale_approval_aborted(self):
        self.api.down.add('US A')
        original = self.api.probe

        def delayed(n, t):
            if n == 'US B':
                self.api.now += 30
            return original(n, t)
        self.api.probe = delayed
        self.assertEqual(self.step()['event'], 'stale_confirmation')
        self.assertEqual(self.api.current, 'US A')

    def test_replacement_during_switch_aborts(self):
        ids = {'US A': 'first', 'US B': 'original', 'JP A': 'other'}
        self.guard.node_identity_provider = lambda: dict(ids)
        self.step()
        self.api.down.add('US A')
        original = self.api.probe
        def replace(n, t):
            if n == 'US B':
                ids[n] = 'different'
            return original(n, t)
        self.api.probe = replace
        self.assertEqual(self.step()['event'], 'identity_changed')
        self.assertEqual(self.api.current, 'US A')

    def test_reload_clears_elective_evidence(self):
        self.guard.local.profile = 'general'
        for _ in range(3):
            self.step(20)
        original = self.api.proxies
        def reload():
            px = original()
            for name in self.api.delays:
                px[name]['history'] = []
            return px
        self.api.proxies = reload
        self.assertEqual(self.step(20)['event'], 'healthy')
        self.assertEqual(self.api.current, 'US A')

    def test_mihomo_timestamp_precision(self):
        base = '2026-01-01T00:00:00'
        for fraction in ('1', '12', '123', '1234', '12345', '123456', '123456789'):
            self.assertEqual(parse_timestamp(base + '.' + fraction + 'Z'),
                             parse_timestamp(base + '.' + fraction[:6].ljust(6, '0') + '+00:00'))
        with self.assertRaises(ValueError):
            parse_timestamp(base)

    def test_fast_upgrade_needs_new_samples_then_rescue_bypasses_hold(self):
        self.guard.local.profile = 'x'
        self.api.delays['US B'] = 70
        for _ in range(3):
            self.assertEqual(self.step(20)['event'], 'healthy')
        self.assertEqual(self.step(20)['event'], 'upgrade')
        self.assertEqual(self.api.current, 'US B')
        self.api.down.add('US B')
        self.assertEqual(self.step()['event'], 'switch')
        self.assertEqual(self.api.current, 'US A')

    def test_no_clock_only_wins(self):
        self.guard.local.profile = 'x'
        for _ in range(20):
            self.assertEqual(self.step(0)['event'], 'healthy')
        self.assertEqual(self.step(200)['event'], 'healthy')

    def test_large_pool_keeps_a_promising_visitor(self):
        self.guard.local.profile = 'general'
        for i in range(24):
            name = 'US extra ' + str(i)
            self.api.delays[name] = 185
            self.guard.local.regions[name] = 'US'
        for _ in range(8):
            if self.step(20)['event'] == 'upgrade':
                break
        self.assertEqual(self.api.current, 'JP A')

    def test_no_elective_ping_pong(self):
        self.guard.local.profile = 'general'
        self.api.delays['US B'] = 70
        for _ in range(4):
            self.step(20)
        self.api.delays.update({'US A': 55, 'US B': 180})
        for _ in range(9):
            self.assertEqual(self.step(20)['event'], 'healthy')

    def test_sixty_second_sampling_can_upgrade(self):
        self.guard.local.profile = 'x'
        self.guard.local.interval = 60
        for _ in range(3):
            self.assertEqual(self.step(60)['event'], 'healthy')
        self.assertEqual(self.step(60)['event'], 'upgrade')

    def test_stale_or_unavailable_ai_scores_cannot_trigger_healthy_move(self):
        self.guard.quality = {'JP A': {'score': 95, 'observed_at': self.api.now - 90000}}
        for _ in range(19):
            self.assertEqual(self.step(20)['event'], 'healthy')

    def test_service_specific_quality_upgrade(self):
        self.guard.quality = {n: {'score': s, 'observed_at': self.api.now}
                              for n, s in [('US A', 65), ('US B', 86)]}
        for _ in range(12):
            self.assertEqual(self.step(20)['event'], 'healthy')
        self.assertEqual(self.step(20)['reason'], 'higher_quality')
        self.assertEqual(self.api.current, 'US B')

    def test_quality_revoked_before_put(self):
        self.guard.quality = {n: {'score': s, 'observed_at': self.api.now}
                              for n, s in [('US A', 65), ('US B', 86)]}
        for _ in range(12):
            self.step(20)
        self.guard.quality_provider = lambda: {}
        self.assertEqual(self.step(20)['event'], 'upgrade_cancelled')
        self.assertEqual(self.api.current, 'US A')

    def test_service_tradeoffs(self):
        self.assertIsNone(improvement('general', 90, 40, (50, 75), True, False))
        self.assertIsNone(improvement('x', 230, 60, (80, 37), True, False))
        self.assertEqual(improvement('general', 230, 60, (80, 37), True, False), 'faster')
        self.assertIsNone(improvement('telegram', 210, 90, (80, 80), True, False))
        self.assertEqual(improvement('gpt', 190, 220, (80, 80), True, True), 'preferred_region')
        self.assertIsNone(improvement('claude', 140, 300, (80, 80), True, True))

    def test_reject_invalid_configuration(self):
        for change in [{'profile': 'wrong'}, {'regions': {}}, {'excluded_regions': ['US']},
                       {'preferred_regions': ['JP', 'JP']}, {'node_config_path': ''}]:
            cfg = copy.deepcopy(self.cfg)
            cfg['independent'].update(change)
            with self.assertRaises(ValueError):
                Guard(self.api, cfg)
        with self.assertRaises(ValueError):
            Guard(self.api, self.cfg, coordination=object())
        with self.assertRaises(ValueError):
            Guard(self.api, dict(self.cfg, ip_quality={'enabled': True, 'service_scope': 'claude'}))

    def test_card_refresh_not_started_on_once_or_read_only(self):
        with tempfile.TemporaryDirectory() as td, patch('clash_guard.__main__.Controller', return_value=self.api), \
                patch('clash_guard.cards.CardRefresh') as refresh, redirect_stdout(io.StringIO()):
            for flag in ('--once', '--read-only'):
                self.assertEqual(main(['--config', str(EXAMPLE), flag, '--state-dir', td]), 0)
            refresh.assert_not_called()

    def test_invalid_refresh_settings(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / 'cfg.json'
            for field, value in [('refresh_cards', 'true'), ('health_url','http://example.net/'),
                                 ('health_url', self.first), ('health_max_age', -5)]:
                path.write_text(json.dumps(dict(self.cfg, **{field: value})), 'utf-8')
                with self.assertRaises(ValueError):
                    load(path)

    def test_preview_starts_and_closes_refresh_without_reusing_main_client(self):
        with tempfile.TemporaryDirectory() as td, redirect_stdout(io.StringIO()), \
                patch('clash_guard.__main__.Controller', side_effect=[self.api, 'card-client']), \
                patch('clash_guard.cards.CardRefresh') as refresh, \
                patch('clash_guard.__main__.time.sleep', side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                main(['--config', str(EXAMPLE), '--dry-run', '--state-dir', td])
            self.assertEqual(refresh.call_args.args[0], 'card-client')
            refresh.return_value.start.assert_called_once()
            refresh.return_value.close.assert_called_once()
            self.assertEqual(self.api.current, 'US A')
