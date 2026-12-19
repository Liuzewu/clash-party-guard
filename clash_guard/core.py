"""Selector monitoring, fallback, recovery and evidence-based review."""
import math
import re
import statistics
from .api import ControllerError, parse_timestamp as _stamp

VIRTUAL = {'selector', 'urltest', 'fallback', 'loadbalance', 'relay', 'smart', 'direct', 'reject', 'rejectdrop', 'compatible', 'pass', 'dns'}


def selectable(name, proxies, excluded):
    node = proxies.get(name, {})
    if not isinstance(node, dict) or not isinstance(name, str):
        return False
    if not isinstance(node.get('type'), str):
        return False
    kind = re.sub(r'[-_ ]', '', node['type']).lower()
    if not kind or kind in VIRTUAL or 'all' in node or node.get('name') != name:
        return False
    return not any(re.search(pattern, name, re.I) for pattern in excluded)


def eligible(name, proxies, now, health_url, excluded, max_age=300):
    if not selectable(name, proxies, excluded):
        return False
    node = proxies[name]
    try:
        evidence = node['extra'][health_url]
        last = evidence['history'][-1]
        delay, age = last['delay'], now - _stamp(last['time'])
        return (evidence.get('alive') is True and type(delay) in (int, float)
                and math.isfinite(delay) and delay > 0 and 0 <= age <= max_age)
    except (KeyError, TypeError, IndexError, ValueError):
        return False


def metrics(samples, now, window=30 * 86400):
    """Aggregate request counts and latency sums from bounded half-hour buckets."""
    valid = []
    for row in samples:
        if len(row) == 4:
            stamp, count, successes, total_ms = row
        elif len(row) == 2:  # legacy example fixtures
            stamp, value = row
            count, successes, total_ms = 1, int(isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0), value or 0
        else:
            continue
        if 0 <= now - stamp <= window:
            valid.append((stamp, count, successes, total_ms))
    if not valid:
        return {'count': 0, 'success_rate': None, 'mean_ms': None, 'span': 0}
    count = sum(row[1] for row in valid)
    successes = sum(row[2] for row in valid)
    return {'count': count, 'success_rate': successes / count if count else None,
            'mean_ms': sum(row[3] for row in valid) / successes if successes else None,
            'span': max(row[0] for row in valid) - min(row[0] for row in valid)}


def quality_score(name, reports, now, max_age=86400):
    """Accept a user-provided 0-100 score while it is fresh; missing is neutral."""
    item = reports.get(name, {}) if isinstance(reports, dict) else {}
    try:
        score, observed = item['score'], item['observed_at']
        if isinstance(observed, str):
            observed = _stamp(observed)
        if (isinstance(score, bool) or not isinstance(score, (int, float)) or
                not 0 <= score <= 100 or isinstance(observed, bool) or
                not isinstance(observed, (int, float)) or not 0 <= now - observed <= max_age):
            return None
        return float(score)
    except (KeyError, TypeError, ValueError, OverflowError):
        return None


def rank(names, history, now, quality=None, quality_max_age=86400):
    """Sort by success rate, comparable fresh quality, then mean delay."""
    tiers = {}
    for index, name in enumerate(names):
        m = metrics(history.get(name, []), now)
        tier = (m['success_rate'] is None, -(m['success_rate'] or 0))
        tiers.setdefault(tier, []).append((index, name, m, quality_score(name, quality or {}, now, quality_max_age)))
    result = []
    for tier in sorted(tiers):
        items = tiers[tier]
        comparable = all(item[3] is not None for item in items)
        def key(item):
            index, name, m, score = item
            delay = m['mean_ms'] if m['mean_ms'] is not None else float('inf')
            return ((-score,) if comparable else ()) + (delay, index)
        result.extend(item[1] for item in sorted(items, key=key))
    return result


class Guard:
    def __init__(self, controller, config, state=None, *, switch=False, sleep=None, clock=None, coordination=None):
        self.api, self.config, self.switch = controller, config, switch
        self.state = state if isinstance(state, dict) else {}
        self.sleep = sleep or (lambda _: None)
        self.clock = clock
        self.coordination = coordination
        self.quality_provider = None
        self.node_identity_provider = None
        self.identity_available = True
        self.identity_changed = False
        self.local = None
        if 'independent' in config:
            from .independent import IndependentPolicy, validate
            validate(config)
            if coordination is not None:
                raise ValueError('independent selection cannot use a coordinator')
            self.local = IndependentPolicy(self)
        self.quality = {}
        self.state.setdefault('samples', {})
        self.state.setdefault('wins', {})
        self.state.setdefault('failures', 0)

    def _sync_identity(self, now):
        if self.node_identity_provider is None:
            self.identity_available = True
            self.identity_changed = False
            return set()
        try:
            current = self.node_identity_provider()
            if not isinstance(current, dict) or any(not isinstance(k, str) or not isinstance(v, str) or not v for k, v in current.items()):
                raise ValueError('node identity unavailable')
        except Exception:
            self.identity_available = False
            self.identity_changed = False
            self.quality = {}
            return set()
        self.identity_available = True
        previous = self.state.get('node_identity')
        if not isinstance(previous, dict):
            previous = {}
        affected = {name for name in set(previous) | set(current) if previous.get(name) != current.get(name)}
        # History created before an identity source was enabled is unbound.
        affected.update(name for name in self.state['samples'] if name not in previous)
        affected.update(name for name in self.state['wins'] if name not in previous)
        if self.state.get('primary') and self.state['primary'] not in previous:
            affected.add(self.state['primary'])
        self.identity_changed = bool(affected)
        if affected:
            if self.local:
                self.local.reset()
            self.quality = {}
            archive = self.state.setdefault('retired_node_history', [])
            since = self.state.setdefault('node_identity_since', {})
            for name in sorted(affected):
                samples = self.state['samples'].pop(name, [])
                wins = self.state['wins'].get(name, [])
                if samples or wins or name == self.state.get('primary'):
                    archive.append({'name': name, 'identity': previous.get(name), 'samples': samples,
                                    'wins': wins, 'retired_at': now})
                if name in current:
                    since[name] = now
                else:
                    since.pop(name, None)
            del archive[:-64]
            self.state['wins'] = {}
            self.state['recovery_since'] = None
            if self.state.get('selected') in affected:
                self.state.pop('selected', None)
            if self.state.get('primary') in affected:
                self.state['primary'] = self.state.get('selected')
            coordinator = self.coordination
            if coordinator is not None and coordinator.pending:
                if coordinator._home() is True:
                    coordinator._abort(self, coordinator.pending.get('id'))
                coordinator.pending = None
        self.state['node_identity'] = dict(current)
        return affected

    def _known_identity(self, name):
        return self.node_identity_provider is None or (self.identity_available and name in self.state.get('node_identity', {}))

    def _now(self, fallback):
        return self.clock() if self.clock is not None else fallback

    def _group(self, proxies):
        group = proxies.get(self.config['group'], {})
        if group.get('type') != 'Selector' or not isinstance(group.get('all'), list) or not isinstance(group.get('now'), str):
            raise ControllerError('selector unavailable')
        return group

    def _probe(self, name, now):
        delays = [self.api.probe(name, target) for target in self.config['targets']]
        return self.record_probes(name, now, delays)

    def record_probes(self, name, now, delays):
        ok = all(isinstance(d, (int, float)) and not isinstance(d, bool) and d > 0 for d in delays)
        value = sum(delays) / len(delays) if ok else None
        if not self._known_identity(name):
            return ok
        samples = self.state['samples'].setdefault(name, [])
        bucket = int(now // 1800) * 1800
        if samples and len(samples[-1]) == 4 and samples[-1][0] == bucket:
            row = samples[-1]
            row[1] += 1
            row[2] += int(ok)
            row[3] += value if ok else 0
        else:
            samples.append([bucket, 1, int(ok), value if ok else 0])
        self.state['samples'][name] = [s for s in samples if 0 <= now - s[0] <= 30 * 86400][-1441:]
        return ok

    def _allowed(self, name, proxies, now):
        return eligible(name, proxies, now, self.config.get('health_url', 'https://www.gstatic.com/generate_204'), self.config['excluded_name_patterns'], self.config.get('health_max_age', 300))

    def _candidate_better(self, current, candidate, now):
        """Apply the same sample, stability, latency and IP-quality gates everywhere."""
        if not self._known_identity(current) or not self._known_identity(candidate):
            return False
        old = metrics(self.state['samples'].get(current, []), now)
        new = metrics(self.state['samples'].get(candidate, []), now)
        ready = all(m['count'] >= self.config['min_sample_count'] and
                    m['span'] >= self.config['min_sample_span_hours'] * 3600 and
                    m['mean_ms'] is not None for m in (old, new))
        old_quality = quality_score(current, self.quality, now, self.config.get('quality_max_age', 86400))
        new_quality = quality_score(candidate, self.quality, now, self.config.get('quality_max_age', 86400))
        quality_ok = old_quality is None or new_quality is None or new_quality >= old_quality
        return bool(ready and quality_ok and new['success_rate'] >= old['success_rate'] and
                    new['mean_ms'] <= old['mean_ms'] * 0.8)

    def _upgrade_ready(self, current, candidate, now):
        wins = self.state['wins'].get(candidate, [])
        return bool(self.state.get('selected') == current and
                    now - self.state.get('selected_since', now) >= self.config['hold_days'] * 86400 and
                    self._candidate_better(current, candidate, now) and
                    len(wins) >= self.config['review_wins'] and wins and
                    wins[-1] - wins[0] >= self.config['review_span_hours'] * 3600)

    def _refresh_quality(self):
        if self.node_identity_provider is not None and not self.identity_available:
            self.quality = {}
            return
        if self.quality_provider is not None:
            try:
                current = self.quality_provider()
                self.quality = current if isinstance(current, dict) else {}
            except Exception:
                # A failed or revoked evidence source is unknown, never stale.
                self.quality = {}
        if self.node_identity_provider is not None:
            filtered = {}
            for name, row in self.quality.items():
                if not self._known_identity(name) or not isinstance(row, dict):
                    continue
                observed = row.get('observed_at')
                try:
                    observed = _stamp(observed) if isinstance(observed, str) else observed
                    if isinstance(observed, (int, float)) and not isinstance(observed, bool) and observed >= self.state.get('node_identity_since', {}).get(name, 0):
                        filtered[name] = row
                except (ValueError, TypeError, OverflowError):
                    continue
            self.quality = filtered

    def _quality_snapshot(self, current, candidate, now):
        age = self.config.get('quality_max_age', 86400)
        return (quality_score(current, self.quality, now, age),
                quality_score(candidate, self.quality, now, age))

    @staticmethod
    def _quality_not_worse(previous, current):
        if previous is None: return True
        old_before, new_before = previous
        old_now, new_now = current
        return not ((old_before is not None and (old_now is None or old_now > old_before)) or
                    (new_before is not None and (new_now is None or new_now < new_before)))

    def _verified(self, candidate, current, now):
        for attempt in range(2):
            proxies = self.api.proxies(); group = self._group(proxies)
            if group['now'] != current or candidate not in group['all'] or not self._allowed(candidate, proxies, self._now(now)):
                return False
            if not self._probe(candidate, now):
                return False
            if attempt == 0:
                self.sleep(3)
        return True

    def _switch_local(self, current, candidate, now, event, quality_baseline=None):
        affected = self._sync_identity(self._now(now))
        if current in affected or candidate in affected:
            return 'identity_changed'
        if event != 'switch' and (not self._known_identity(current) or not self._known_identity(candidate)):
            return 'identity_unknown'
        proxies = self.api.proxies()
        group = self._group(proxies)
        if group['now'] != current or candidate not in group['all'] or not self._allowed(candidate, proxies, self._now(now)):
            return 'selection_changed'
        if event == 'upgrade':
            self._refresh_quality()
            if self.local:
                ready = self.local.approved(current, candidate, self._now(now))
            else:
                ready = self._upgrade_ready(current, candidate, self._now(now))
            if (not self._quality_not_worse(quality_baseline, self._quality_snapshot(current, candidate, self._now(now))) or
                    not ready):
                self.state['wins'].pop(candidate, None)
                return 'upgrade_cancelled'
        if not self.switch:
            return 'would_' + event
        self.api.select(self.config['group'], candidate)
        if self._group(self.api.proxies())['now'] != candidate:
            raise ControllerError('selection not confirmed')
        self.state.update(selected=candidate, selected_since=self._now(now), failures=0, failure_since=None, recovery_since=None)
        self.state['wins'] = {}
        if event == 'upgrade':
            self.state['primary'] = candidate
        return event

    def _switch(self, current, candidate, now, event, quality_baseline=None):
        if self.switch and self.coordination is not None:
            outcome = self.coordination.propose(self, current, candidate, now, event, quality_baseline=quality_baseline)
            if outcome is not None:
                return outcome
        return self._switch_local(current, candidate, now, event, quality_baseline=quality_baseline)

    def step(self, now):
        try:
            self._sync_identity(now)
            if self.node_identity_provider is not None:
                self._refresh_quality()
            # A deliberate parent selection takes precedence over a pending plan.
            # Check it before coordination can probe or change this selector.
            if self.config.get('follow_parent_groups') or self.state.get('following_parent'):
                proxies = self.api.proxies()
                group = self._group(proxies)
                current = group['now']
                if current in self.config.get('follow_parent_groups', []) and current in group['all']:
                    if self.local:
                        self.local.reset()
                    parent = proxies.get(current, {})
                    valid = parent.get('type') == 'Selector'
                    seen = {self.config['group']}
                    name = current
                    while valid:
                        if name in seen or name not in proxies:
                            valid = False
                            break
                        seen.add(name)
                        item = proxies[name]
                        if 'all' not in item:
                            kind = re.sub(r'[-_ ]', '', str(item.get('type', ''))).lower()
                            valid = bool(kind and kind not in VIRTUAL)
                            break
                        members, selected = item.get('all'), item.get('now')
                        if not isinstance(members, list) or not isinstance(selected, str) or selected not in members:
                            valid = False
                            break
                        name = selected
                    self.state.update(following_parent=current, failures=0, failure_since=None,
                                      recovery_since=None, wins={}, last_step=now)
                    if self.switch and self.coordination is not None:
                        self.coordination.follow(self)
                    return {'event': 'following_parent' if valid else 'follow_parent_unavailable',
                            'selected': current, 'wait': self.config['normal_interval']}
                if self.state.pop('following_parent', None) is not None:
                    # Even returning to the same leaf starts a fresh manual grace.
                    self.state.pop('selected', None)
            if self.switch and self.coordination is not None:
                result = self.coordination.tick(self, now)
                if result is not None:
                    return result
            return self._step(now)
        except (ControllerError, OSError, ValueError, KeyError, TypeError, IndexError):
            if self.local:
                self.local.reset()
            self.state['failures'] = 0
            self.state['failure_since'] = None
            self.state['recovery_since'] = None
            return {'event': 'monitor_error', 'wait': self.config['normal_interval']}

    def _step(self, now):
        proxies = self.api.proxies(); group = self._group(proxies); current = group['now']
        last = self.state.get('last_step')
        self.state['last_step'] = now
        if isinstance(last, (int, float)) and (now < last or now - last > max(120, self.config['normal_interval'] * 2)):
            if self.local:
                self.local.reset()
            self.state.update(failures=0, failure_since=None, recovery_since=None, grace_until=now + self.config['startup_grace'])
        if current not in group['all'] or current not in proxies or 'all' in proxies[current]:
            raise ControllerError('selected item is not a node')
        if not self.state.get('selected') or self.state['selected'] != current:
            if self.local:
                self.local.reset()
            self.state.update(selected=current, primary=current, selected_since=now, failures=0, failure_since=None, recovery_since=None, grace_until=now + self.config['startup_grace'], wins={})
            return {'event': 'selection_grace', 'wait': self.config['normal_interval'], 'selected': current}
        if now < self.state.get('grace_until', 0):
            return {'event': 'selection_grace', 'wait': self.config['normal_interval'], 'selected': current}
        if self.local:
            return self.local.step(current, group, proxies, now)
        if not self._probe(current, now):
            if not self.state.get('failures'):
                self.state['failure_since'] = now
            self.state['failures'] += 1
            if self.state['failures'] < 3 or now - self.state['failure_since'] < self.config['minimum_failure_duration']:
                return {'event': 'node_failed', 'wait': self.config['failure_interval'], 'selected': current}
            names = [name for name in group['all'] if name != current and self._allowed(name, proxies, now)]
            history = self.state['samples'] if self.identity_available else {}
            ordered = rank(names, history, now, self.quality, self.config.get('quality_max_age', 86400))
            start = self.state.get('candidate_cursor', 0) % len(ordered) if ordered else 0
            ordered = ordered[start:] + ordered[:start]
            for candidate in ordered[:4]:
                self.state['candidate_cursor'] = (self.state.get('candidate_cursor', 0) + 1) % len(ordered)
                if not self._verified(candidate, current, now):
                    continue
                if self._probe(current, now):
                    self.state.update(failures=0, failure_since=None)
                    return {'event': 'current_recovered', 'wait': self.config['normal_interval'], 'selected': current}
                latest = self.api.proxies()
                if not self._allowed(candidate, latest, self._now(now)):
                    continue
                event = self._switch(current, candidate, now, 'switch')
                return {'event': event, 'wait': self.config['normal_interval'], 'selected': current, 'candidate': candidate}
            return {'event': 'no_candidate', 'wait': self.config['failure_interval'], 'selected': current}
        self.state.update(failures=0, failure_since=None)
        primary = self.state.get('primary', current)
        if primary != current and self._known_identity(primary) and self._known_identity(current) and primary in group['all'] and self._allowed(primary, proxies, now):
            if self._probe(primary, now):
                if self.state.get('recovery_since') is None:
                    self.state['recovery_since'] = now
                if now - self.state['recovery_since'] >= self.config['recovery_seconds'] and self._verified(primary, current, now):
                    event = self._switch(current, primary, now, 'recover')
                    return {'event': event, 'wait': self.config['normal_interval'], 'selected': current, 'candidate': primary}
            else:
                self.state['recovery_since'] = None
        elif primary != current:
            self.state['recovery_since'] = None
        names = [name for name in group['all'] if name != current and self._allowed(name, proxies, now)]
        if not self._known_identity(current):
            return {'event': 'healthy', 'wait': self.config['normal_interval'], 'selected': current}
        if names and now - self.state.get('last_sample', 0) >= self.config['sampling_interval']:
            index = self.state.get('sample_index', 0) % len(names); candidate = names[index]
            if not self._known_identity(candidate):
                self.state['sample_index'] = index + 1
                self.state['last_sample'] = now
                return {'event': 'healthy', 'wait': self.config['normal_interval'], 'selected': current}
            self._probe(candidate, now)
            self.state['sample_index'] = index + 1; self.state['last_sample'] = now
            wins = self.state['wins'].setdefault(candidate, [])
            self._refresh_quality()
            better = self._candidate_better(current, candidate, now)
            if better:
                # Count durable wins across the review window, not every rapid sample.
                window = self.config['review_span_hours'] * 3600
                wins[:] = [value for value in wins if 0 <= now - value <= max(window * 2, 3600)]
                spacing = max(self.config['sampling_interval'], window / max(1, self.config['review_wins'] - 1))
                if not wins or now - wins[-1] >= spacing:
                    wins.append(now)
                self.state['wins'][candidate] = wins[-100:]
            else:
                self.state['wins'].pop(candidate, None)
            if self._upgrade_ready(current, candidate, now):
                baseline = self._quality_snapshot(current, candidate, self._now(now))
                if self._verified(candidate, current, now):
                    self._refresh_quality()
                    if (self._quality_not_worse(baseline, self._quality_snapshot(current, candidate, self._now(now))) and
                            self._upgrade_ready(current, candidate, self._now(now))):
                        event = self._switch(current, candidate, now, 'upgrade', quality_baseline=baseline)
                        return {'event': event, 'wait': self.config['normal_interval'], 'selected': current, 'candidate': candidate}
        return {'event': 'healthy', 'wait': self.config['normal_interval'], 'selected': current}
