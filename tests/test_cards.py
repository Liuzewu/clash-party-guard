"""Offline tests for the bounded card refresher."""
import datetime as dt
import threading
import time
import unittest
from unittest.mock import patch

from clash_guard.api import ControllerError
from clash_guard.cards import CardRefresh


HEALTH = 'https://health.example/204'


def node(name, delay=None, age=0):
    row = {'type': 'Vless', 'name': name, 'history': []}
    if delay is not None:
        stamp = dt.datetime.fromtimestamp(time.time() - age, dt.timezone.utc)
        row['history'] = [{'time': stamp.isoformat(), 'delay': delay}]
        row['extra'] = {HEALTH: {'history': list(row['history'])}}
    return row


class Fake:
    def __init__(self):
        self.nodes = {n: node(n) for n in ('a', 'b', 'c', 'outside', 'ignored')}
        self.nodes['group'] = {'type': 'Selector', 'now': 'c', 'all': ['a', 'b', 'c']}
        self.calls = []

    def proxies(self):
        return self.nodes

    def probe(self, name, target):
        self.calls.append((name, target))
        return 50


class CardTests(unittest.TestCase):
    def setUp(self):
        self.api = Fake()
        self.group = self.api.nodes['group']
        self.job = CardRefresh(self.api, {'group': 'group', 'health_url': HEALTH,
                                         'follow_parent_groups': ['parent'],
                                         'excluded_name_patterns': ['IGNORED']})
        self.addCleanup(self.job.close)

    def test_active_first_two_at_a_time_and_no_synthetic_history(self):
        self.assertEqual(self.job._batch(self.api.nodes, time.time()), ['c', 'a'])
        self.job._scan()
        self.assertCountEqual(self.api.calls, [(n, {'url': HEALTH, 'expected': '204'}) for n in ('c', 'a')])
        self.assertFalse(self.api.nodes['c']['history'])
        self.job._scan()
        self.job._scan()
        self.assertEqual([n for n, _ in self.api.calls[2:]], ['b'])

    def test_only_real_in_scope_nodes_once(self):
        self.group['all'] = ['ignored', 'virtual', 'direct', 'bad', 'c', 'c']
        self.api.nodes.update(virtual={'type': 'Fallback', 'name': 'virtual', 'all': ['a']},
                              direct={'type': 'DIRECT', 'name': 'direct'}, bad=node('different'))
        self.job._scan()
        self.assertEqual([n for n, _ in self.api.calls], ['c'])

    def test_missing_before_stale_and_recent_failures_are_not_repainted(self):
        self.api.nodes.update(c=node('c', age=200, delay=24), b=node('b', 0))
        self.assertEqual(self.job._batch(self.api.nodes, time.time()), ['a', 'c'])
        self.api.nodes['a'] = node('a', 20)
        self.api.nodes['c'] = node('c', 23)
        self.api.nodes['c']['extra'] = {}
        self.assertEqual(self.job._batch(self.api.nodes, time.time()), ['c'])

    def test_profile_reload_and_native_replenishment(self):
        for name in self.group['all']:
            self.api.nodes[name] = node(name, 20)
        self.job._scan()
        self.assertFalse(self.api.calls)
        for name in self.group['all']:
            self.api.nodes[name]['history'] = []
        self.job._scan()
        self.api.nodes['b'] = node('b', 25)
        self.job._scan()
        self.assertEqual(len(self.api.calls), 2)

    def test_removed_leaf_and_parent_selection_cancel_pending_work(self):
        self.job._scan()
        self.group['all'].remove('b')
        self.job._scan()
        self.group['all'] += ['b', 'parent']
        self.group['now'] = 'parent'
        self.api.nodes['parent'] = {'type': 'Selector', 'all': ['outside'], 'now': 'outside'}
        self.job._scan()
        self.assertEqual(len(self.api.calls), 2)

    def test_timeouts_and_controller_errors_slow_down_the_sweep(self):
        with patch.object(self.api, 'probe', return_value=None):
            self.assertGreaterEqual(self.job._scan(), 5)
        with patch.object(self.api, 'probe', side_effect=ControllerError('offline')):
            self.assertGreaterEqual(self.job._scan(), 10)
        self.job._scan()
        self.assertFalse(self.api.calls)

    def test_repeat_errors_cannot_starve_untried_cards(self):
        with patch.object(self.api, 'probe', side_effect=ControllerError('offline')):
            self.job._scan()
        self.assertEqual(self.job._batch(self.api.nodes, time.time() + 16)[0], 'b')
        self.api.nodes['c'] = node('c', 20)
        self.job._scan()
        self.assertNotIn('c', self.job._retry)

    def test_clock_gap_invalidates_pre_sleep_receipts(self):
        self.job._retry['a'] = 110
        with patch.object(self.job, '_scan', side_effect=[5, 5]), \
                patch.object(self.job._stop, 'wait', side_effect=[False, True]), \
                patch('clash_guard.cards.time.time', side_effect=[100, 124, 124]):
            self.job._run()
        self.assertEqual(self.job._since, 100)
        self.assertFalse(self.job._retry)

    def test_lifecycle_stops_without_waiting_for_stalled_controller(self):
        entered, release = threading.Event(), threading.Event()

        def blocked():
            entered.set()
            release.wait(5)
            return self.api.nodes

        self.api.proxies = blocked
        try:
            self.job.start()
            self.job.start()
            self.assertTrue(entered.wait(2))
            self.job.close()
            self.assertTrue(self.job._thread.is_alive())
        finally:
            release.set()
            self.job._thread.join(2)
        self.assertFalse(self.job._thread.is_alive())
        self.assertFalse(self.api.calls)
