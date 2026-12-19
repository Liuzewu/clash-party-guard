"""Refresh a selector's missing Mihomo delay records without changing routes."""
import math
import re
import threading
import time

from .api import ControllerError
from .core import VIRTUAL, _stamp


def _leaf(name, node):
    if not isinstance(node, dict) or 'all' in node or node.get('name') != name:
        return False
    kind = node.get('type')
    kind = re.sub('[-_ ]', '', kind).lower() if isinstance(kind, str) else ''
    return bool(kind and kind not in VIRTUAL)


def _recent(node, now, floor):
    """A zero delay is a real timeout. Never paint over a fresh red card."""
    try:
        last = node['history'][-1]
        delay = last['delay']
        if (type(delay) in (float, int) and math.isfinite(delay) and delay >= 0
                and floor <= _stamp(last['time']) <= now + 1):
            return delay
    except (IndexError, KeyError, OSError, OverflowError, TypeError, ValueError):
        pass
    return None


class CardRefresh:
    """Own a separate controller client. Only read snapshots and request delays."""

    def __init__(self, api, cfg):
        self.api = api
        self.group = cfg['group']
        self.excluded = [re.compile(p, re.I) for p in cfg.get('excluded_name_patterns', [])]
        self.parents = set(cfg.get('follow_parent_groups', []))
        self.target = {'url': cfg.get('health_url', 'https://www.gstatic.com/generate_204'),
                       'expected': '204'}
        self.max_age = min(135, cfg.get('health_max_age', 300))
        self._since = 0
        self._retry = {}
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name='card-refresh', daemon=True)

    def start(self):
        if not self._stop.is_set() and self._thread.ident is None:
            self._thread.start()

    def close(self):
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join(timeout=1)

    def _batch(self, nodes, now):
        group = nodes.get(self.group, {})
        names, selected = group.get('all'), group.get('now')
        if (group.get('type') != 'Selector' or not isinstance(names, list)
                or not isinstance(selected, str) or selected not in names
                or selected in self.parents or not _leaf(selected, nodes.get(selected))):
            return []
        floor = max(self._since, now - self.max_age)
        pending = {}
        for name in names:
            if not isinstance(name, str) or not name:
                continue
            node = nodes.get(name)
            if not _leaf(name, node) or any(p.search(name) for p in self.excluded):
                continue
            # Party shows top-level history. Service checks may update it even
            # when the canonical health check required for fallback is stale.
            delay = _recent(node, now, floor)
            if not node.get('history'):
                priority = 0
            elif delay is None:
                priority = 1
            elif delay and _recent(node.get('extra', {}).get(self.target['url']), now, floor) is None:
                priority = 2
            else:
                self._retry.pop(name, None)
                continue
            # A broken entry may never acquire history. Even after its retry
            # delay expires, give the rest of the group a turn first.
            retry = self._retry.get(name, 0)
            if now >= retry:
                pending[name] = (bool(retry), priority, retry, name != selected)
        return sorted(pending, key=pending.get)[:2]

    def _scan(self):
        # Re-read membership and native check results before *each* pair.
        nodes = self.api.proxies()
        now = time.time()
        self._retry = {n: t for n, t in self._retry.items() if n in nodes}
        names = self._batch(nodes, now)
        if not names:
            return 5
        results = [None] * len(names)

        def probe(i):
            if self._stop.is_set():
                return
            try:
                results[i] = self.api.probe(names[i], self.target) is not None
            except (ControllerError, OSError, LookupError, TypeError, ValueError, AttributeError):
                # A controller error supplies no evidence about the route.
                return

        # Daemon workers let close() return even if an HTTP request stalls.
        workers = [threading.Thread(target=probe, args=(i,), daemon=True) for i in range(len(names))]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join()
        now = time.time()
        for name, result in zip(names, results):
            self._retry[name] = now + (60 if result is False else 12)
        if None in results:
            return 15
        return 0.1 if any(results) else 5

    def _run(self):
        while not self._stop.is_set():
            try:
                interval = self._scan()
            except (ControllerError, OSError, LookupError, TypeError, ValueError, AttributeError):
                interval = 15
            # Check for sleep or a wall clock jump without polling Mihomo
            # every second. Do not count an ordinary slow probe as a wake.
            last = time.time()
            until = last + interval
            while last < until:
                if self._stop.wait(min(1, until - last)):
                    return
                now = time.time()
                if now < last or now - last > 3:
                    self._retry.clear()
                    self._since = min(last, now)
                    break
                last = now
