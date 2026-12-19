"""Opt-in local failover. No remote coordination or external score requests."""
import math
import re
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from statistics import median

from .api import ControllerError
from .core import rank, selectable


# Minimum evidence span, distinct rounds, elective cooldown, comfort ceiling.
PROFILES = {
    'gpt': (240, 6, 1200, 300), 'claude': (240, 6, 1200, 300),
    'telegram': (300, 6, 1800, 300), 'google': (180, 5, 900, 200),
    'social': (240, 5, 1200, 250), 'x': (60, 4, 300, 150),
    'general': (60, 4, 300, 150),
}
FAST = ('general', 'x')
AI = ('gpt', 'claude')


def validate(cfg):
    opts = cfg['independent']
    fields = {'profile', 'regions', 'preferred_regions', 'excluded_regions', 'node_config_path'}
    if not isinstance(opts, dict) or set(opts) - fields:
        raise ValueError('invalid independent policy')
    path = opts.get('node_config_path', '')
    if 'node_config_path' in opts and (not isinstance(path, str) or not path.strip()):
        raise ValueError('independent.node_config_path must be a path')
    profile = opts.get('profile')
    if not isinstance(profile, str) or profile not in PROFILES:
        raise ValueError('unknown independent profile')
    if 'coordination' in cfg and cfg['coordination'].get('enabled', True):
        raise ValueError('independent selection cannot wait for coordination')
    def code(s):
        return isinstance(s, str) and re.fullmatch('[A-Z]{2}', s)
    regions = opts.get('regions', {})
    if not isinstance(regions, dict) or not all(k and code(v) for k, v in regions.items()):
        raise ValueError('regions must map node names to two-letter region codes')
    for key in ('excluded_regions', 'preferred_regions'):
        values = opts.get(key, [])
        if not isinstance(values, list) or not all(code(v) for v in values) or len(set(values)) != len(values):
            raise ValueError('invalid ' + key)
        if values and not regions:
            raise ValueError(key + ' requires regions')
    if set(opts.get('preferred_regions', [])) & set(opts.get('excluded_regions', [])):
        raise ValueError('cannot prefer an excluded region')
    quality = cfg.get('ip_quality', {})
    if quality.get('enabled'):
        scope = {'gpt': 'chatgpt', 'claude': 'claude'}.get(profile, 'generic')
        if quality.get('service_scope') != scope:
            raise ValueError('set ip_quality.service_scope to ' + scope + ' for this profile')


def region_allowed(config, name):
    opts = config.get('independent', {})
    denied = opts.get('excluded_regions', [])
    region = opts.get('regions', {}).get(name)
    return not denied or bool(region and region not in denied)


def improvement(profile, old, new, scores, cross, preferred):
    """A quality signal may justify a modest delay increase, not a slow exit."""
    a, b = scores
    gain = old - new
    delta = b - a if None not in scores else None
    high = PROFILES[profile][3]
    if profile in FAST:
        if profile == 'x' and b is not None and b < 50:
            return None
        return 'faster' if old > 100 and gain >= max(35, old * .2) else None
    if b is not None and b < 60:
        return None
    if new <= high and new <= old + 60 and delta is not None and delta >= 15:
        return 'higher_quality'
    if preferred and profile in AI + ('google',) and b is not None and b >= 70:
        if new <= min(high, old + (60 if profile in AI else 35)) and (a is None or delta >= -4):
            return 'preferred_region'
    if old <= high:
        if profile == 'telegram' and cross:
            return None
        if a is not None and (b is None or delta < -5):
            return None
        if profile in AI:
            if b is None or (cross and not preferred and (delta is None or delta < 8)):
                return None
            return 'faster' if gain >= max(80, old * .35) else None
    return 'faster' if gain >= max(60, old * .25) else None


class IndependentPolicy:
    def __init__(self, guard):
        self.guard = guard
        self.cfg = guard.config
        opts = self.cfg['independent']
        self.profile = opts['profile']
        self.regions = opts.get('regions', {})
        self.preferred = opts.get('preferred_regions', [])
        self.targets = tuple(self.cfg['targets'])
        self.health = {'url': self.cfg.get('health_url', 'https://www.gstatic.com/generate_204'), 'expected': '204'}
        self.interval = self.cfg['sampling_interval']
        self.reset()

    def reset(self):
        # An observation cannot survive a manual choice, wake, core reset or
        # endpoint replacement. Only the time of a committed move persists.
        self.samples = {}
        self.retry = {}
        self.ready = {}
        self.next_sample = 0
        self.visited = {}
        self.pool = None
        self.focus = None
        self.had_history = False

    def _region_rank(self, node):
        code = self.regions.get(node)
        return self.preferred.index(code) if code in self.preferred else len(self.preferred)

    def _candidates(self, current, group, proxies, now):
        g = self.guard
        allowed = []
        for n in group['all']:
            if n == current or not selectable(n, proxies, self.cfg['excluded_name_patterns']):
                continue
            if not region_allowed(self.cfg, n):
                continue
            allowed.append(n)
        ordered = rank(allowed, g.state['samples'] if g.identity_available else {},
                       now, g.quality, self.cfg.get('quality_max_age', 86400))
        ordered.sort(key=lambda n: (self.retry.get(n, 0) > now, n not in self.ready,
                                    not g._allowed(n, proxies, now), self._region_rank(n)))
        seen = set()
        unique = []
        ids = g.state.get('node_identity', {}) if g.node_identity_provider and g.identity_available else {}
        if current in ids:
            seen.add(ids[current])
        for n in ordered:
            key = ids.get(n) or ('name', n)
            if key not in seen:
                unique.append(n)
                seen.add(key)
        return unique

    def _local(self, current, other):
        region = self.regions.get(current)
        return bool(region and region == self.regions.get(other))

    def _rescue_order(self, current, candidates):
        local = [n for n in candidates if self._local(current, n)]
        away = [n for n in candidates if not self._local(current, n)]
        if not local or not away:
            return candidates[:3]
        return local[:2] + away[:3 - min(2, len(local))]

    def _batch(self, requests, primary=None):
        # Workers only perform I/O. A controller error must never be
        # interpreted as a failed business probe on the current route.
        out = {}
        with ThreadPoolExecutor(max_workers=11) as pool:
            jobs = {n: [pool.submit(self.guard.api.probe, n, target) for target in targets]
                    for n, targets in requests.items()}
            for n, futures in jobs.items():
                try:
                    delays = [f.result() for f in futures]
                    if any(v is not None and (type(v) not in (float, int) or not math.isfinite(v) or v <= 0)
                           for v in delays):
                        raise ControllerError('invalid service delay')
                    out[n] = delays
                except (ControllerError, OSError, ValueError, TypeError, KeyError, IndexError):
                    if n == primary:
                        raise
        return out

    def _record(self, name, pair, now):
        ok = self.guard.record_probes(name, now, pair)
        if not ok:
            self.samples.pop(name, None)
            self.ready.pop(name, None)
            return False
        stream = self.samples.setdefault(name, deque(maxlen=240))
        if stream and (now < stream[-1][0] or now - stream[-1][0] > max(120, self.interval * 3)):
            stream.clear()
        if not stream or now - stream[-1][0] >= 5:
            stream.append((now, tuple(pair)))
        return True

    def _check(self, current, names, proxies, now, failed=()):
        g = self.guard
        jobs = {current: failed} if failed else {}
        for n in names:
            jobs[n] = self.targets if g._allowed(n, proxies, now) else self.targets + (self.health,)
        results = self._batch(jobs, current)
        latest = g.api.proxies()
        group = g._group(latest)
        if group['now'] != current or group['all'] != self.pool:
            self.reset()
            return None, []
        at = g._now(now)
        good = []
        for n in names:
            values = results.get(n)
            if (values and self._record(n, values[:2], at) and None not in values
                    and g._allowed(n, latest, at)):
                self.ready[n] = at
                good.append(n)
                self.retry.pop(n, None)
            else:
                self.ready.pop(n, None)
                self.samples.pop(n, None)
                self.retry[n] = at + 60
        return results.get(current, ()), good

    def _result(self, event, current, wait=None, **kw):
        return dict(event=event, selected=current, wait=wait or self.cfg['normal_interval'],
                    standbys=list(self.ready)[:2], **kw)

    def _rescue(self, current, candidates, proxies, now, first):
        g = self.guard
        failed = tuple(t for t, ms in zip(self.targets, first) if ms is None)
        choices = self._rescue_order(current, candidates)
        confirmed, good = self._check(current, choices, proxies, now, failed)
        if confirmed is None:
            return self._result('selection_changed', current)
        remaining = tuple(t for t, ms in zip(failed, confirmed) if ms is None)
        if len(remaining) == 1 and good:
            remaining = () if self._batch({current: remaining}, current)[current][0] else remaining
        if not remaining:
            return self._result('current_recovered', current, self.cfg['failure_interval'])
        if not good:
            return self._result('no_candidate', current, self.cfg['failure_interval'])
        # Without a reliable dynamic binding require a second clean pair.
        for n in good:
            if not (g._known_identity(current) and g._known_identity(n)):
                pair = self._batch({n: self.targets}).get(n)
                if not pair or None in pair:
                    continue
            return self._move(current, n, now, 'switch', 'service_failure')
        return self._result('no_candidate', current, self.cfg['failure_interval'])

    def _review(self, current, candidate, now):
        g = self.guard
        if not g._known_identity(current) or not g._known_identity(candidate):
            return None
        a, b = (self.samples.get(n) for n in (current, candidate))
        if not a or not b:
            return None
        span, rounds, cooldown, high = PROFILES[self.profile]
        cross = not self._local(current, candidate)
        if cross and self.profile not in FAST:
            span += 180 if self.profile == 'telegram' else 60
        if now - a[-1][0] > 30 or now - b[-1][0] > 30:
            return None
        if len(a) >= 3 and all(max(pair) > high + 100 for _, pair in list(a)[-3:]):
            span, rounds, cooldown = 45, 3, 90
        if now - g.state.get('last_local_move', -1e12) < cooldown:
            return None
        scores = g._quality_snapshot(current, candidate, now)
        preferred = self._region_rank(candidate) < self._region_rank(current)
        # Check both requested services over the sustained and recent windows.
        windows = (max(span * 2, self.interval * rounds * 2), max(120, self.interval * 2))
        for index, window in enumerate(windows):
            groups = [[(t, pair) for t, pair in seq if 0 <= now - t <= window] for seq in (a, b)]
            if any(len(rows) < 2 for rows in groups):
                return None
            if index == 0 and any(len(rows) < rounds or rows[-1][0] - rows[0][0] < span for rows in groups):
                return None
            old, new = [[median(pair[i] for t, pair in rows) for i in (0, 1)] for rows in groups]
            if any(y > max(high, x * 1.25, x + 50) for x, y in zip(old, new)):
                return None
            why = improvement(self.profile, max(old), max(new), scores, cross, preferred)
            if not why:
                return None
        return dict(reason=why, before_ms=old, candidate_ms=new, scores=scores)

    def approved(self, current, candidate, now):
        return self._review(current, candidate, now) is not None

    def _move(self, current, candidate, now, event, reason, **evidence):
        g = self.guard
        if not 0 <= g._now(now) - now <= 20:
            self.reset()
            return self._result('stale_confirmation', current, self.cfg['failure_interval'])
        baseline = g._quality_snapshot(current, candidate, now)
        outcome = g._switch_local(current, candidate, now, event, baseline)
        if outcome == event:
            g.state['last_local_move'] = g._now(now)
            spare = {n: t for n, t in self.ready.items() if n != candidate}
            members = self.pool
            self.reset()
            self.ready, self.pool = spare, members
            self.retry[current] = now + 60
        return self._result(outcome, current, candidate=candidate, reason=reason, **evidence)

    def step(self, current, group, proxies, now):
        g = self.guard
        history = any(proxies.get(n, {}).get('history') for n in group['all'])
        if self.pool != group['all'] or (self.had_history and not history):
            self.reset()
            self.pool = list(group['all'])
        self.had_history = history
        self.ready = {n: t for n, t in self.ready.items() if 0 <= now-t <= 90 and g._allowed(n, proxies, now)}
        if not region_allowed(self.cfg, current):
            if current not in self.regions:
                return self._result('region_unmapped', current)
            choices = self._candidates(current, group, proxies, now)
            checked, good = self._check(current, choices[:3], proxies, now)
            if checked is None:
                return self._result('selection_changed', current)
            if not good:
                return self._result('no_candidate', current, self.cfg['failure_interval'])
            return self._move(current, good[0], now, 'switch', 'excluded_region')
        first = self._batch({current: self.targets}, current)[current]
        ok = self._record(current, first, now)
        candidates = self._candidates(current, group, proxies, now)
        if not ok:
            return self._rescue(current, candidates, proxies, now, first)
        if not candidates:
            return self._result('healthy', current)
        if now < self.next_sample and len(self.ready) >= min(2, len(candidates)):
            return self._result('healthy', current)
        # Maintain two verified reserves and rotate one challenger. A standby
        # never gains permission to switch without new business evidence.
        preferred = [n for n in candidates if self._local(current, n) and self.retry.get(n, 0) <= now]
        ordered = list(dict.fromkeys(preferred + candidates))
        names = [n for n in ordered if self.retry.get(n, 0) <= now][:2]
        outside = [n for n in candidates if n not in names and self.retry.get(n, 0) <= now]
        if outside and now >= self.next_sample:
            # A promising outsider needs enough observations to compete even
            # in large pools. Limit its turn so discovery always resumes.
            if self.focus and self.focus[0] in outside and now <= self.focus[1]:
                names.append(self.focus[0])
            else:
                self.focus = None
                # Use a card only to prioritize discovery. A card alone
                # cannot approve a change, regardless of how fast it looks.
                def priority(n):
                    delay = float('inf')
                    if g._allowed(n, proxies, now):
                        delay = proxies[n]['extra'][self.health['url']]['history'][-1]['delay']
                    return self.visited.get(n, -1), delay
                names.append(min(outside, key=priority))
            self.visited[names[-1]] = now
        self.next_sample = now + self.interval
        if not names:
            return self._result('healthy', current)
        checked, good = self._check(current, names, proxies, now)
        if checked is None:
            return self._result('selection_changed', current)
        self.ready = {n: self.ready[n] for n in good[:2]}
        if len(names) == 3:
            other = names[-1]
            if other in good:
                scores = g._quality_snapshot(current, other, now)
                preferred = self._region_rank(other) < self._region_rank(current)
                if improvement(self.profile, max(first), max(self.samples[other][-1][1]), scores,
                               not self._local(current, other), preferred):
                    span, rounds, _, _ = PROFILES[self.profile]
                    if not self.focus:
                        self.focus = other, now + span + 180 + rounds * self.interval
                else:
                    self.focus = None
            else:
                self.focus = None
        for n in good:
            review = self._review(current, n, g._now(now))
            if review:
                return self._move(current, n, now, 'upgrade', **review)
        return self._result('healthy', current)
