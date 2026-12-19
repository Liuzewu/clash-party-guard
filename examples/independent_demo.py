"""Replay a brief timeout, a single outage and a regional outage in memory."""
import datetime as dt
import json
from pathlib import Path
import sys

if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from clash_guard.config import load
from clash_guard.core import Guard


class DemoController:
    # Japan is faster than either US node. The fastest node is excluded.
    delays = {'US A': 190, 'US B': 210, 'JP A': 95, 'HK A': 45}

    def __init__(self, cfg):
        self.cfg = cfg
        self.now = 1700000000
        self.current = 'US A'
        self.timeout_once = None
        self.down = set()

    def proxies(self):
        stamp = dt.datetime.fromtimestamp(self.now, dt.timezone.utc).isoformat()
        nodes = {}
        for name, delay in self.delays.items():
            # Basic health can stay green while a particular service fails.
            history = [{'time': stamp, 'delay': delay}]
            nodes[name] = {'name': name, 'type': 'Vless', 'history': history,
                           'extra': {self.cfg['health_url']: {'alive': True, 'history': history}}}
        nodes[self.cfg['group']] = {'type': 'Selector', 'now': self.current, 'all': list(self.delays)}
        return nodes

    def probe(self, name, target):
        if self.timeout_once == (name, target['url']):
            self.timeout_once = None
            return None
        return None if name in self.down else self.delays[name]

    def select(self, group, node):
        if group != self.cfg['group'] or node not in self.delays:
            raise ValueError('unexpected demo selection')
        self.current = node


def main():
    cfg = load(Path(__file__).with_name('independent.json'))
    api = DemoController(cfg)
    # Only the in-memory selector above can be changed.
    guard = Guard(api, cfg, switch=True, clock=lambda: api.now)

    def show(scenario):
        result = guard.step(api.now)
        print(json.dumps({'scenario': scenario, **result, 'active': api.current}))
        api.now += result['wait']

    show('startup')
    show('healthy')
    api.timeout_once = (api.current, cfg['targets'][0]['url'])
    show('one_timeout')
    api.down.add('US A')
    show('one_node_down')
    api.down.add('US B')
    show('region_down')


if __name__ == '__main__':
    main()
