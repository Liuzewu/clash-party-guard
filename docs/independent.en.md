# Independent selection

[中文](independent.md) · [English](independent.en.md)

Each computer measures its own connections and can switch without contacting a peer. Identical rules may result in different selections. The guard rejects configurations that enable both `independent` and `coordination`. Omit `independent` to keep classic behavior.

## Preview first

1. Route each service to a separate Mihomo selector. The guard selects nodes within existing groups. It does not create groups or routing rules. Use one process and one configuration per group.
2. Copy [independent.json](../examples/independent.json) to a local file. Replace `group`, both HTTPS service targets on distinct hosts, and their expected statuses. Use a separate `health_url` returning HTTP 204. Keep credentials out of URLs.
3. Map exact node names to two uppercase letters in `regions`. Order preferences in `preferred_regions`. If `excluded_regions` is nonempty, only mapped and permitted candidates can be selected. Omit all three fields if you do not need regional preferences or exclusions.
4. Set the controller secret in the configured local environment variable. Run a preview, inspect the events, stop the preview and then enable switching.

```sh
python3 -m clash_guard --config config.local.json --dry-run
python3 -m clash_guard --config config.local.json --enable-switch
```

A preview performs probes. Only `--enable-switch` can change the selection. Use `--read-only` to inspect the current group without probes. A single `--once` step does not start background refresh. Give every instance its own state directory. For subscriptions that reuse names, point `independent.node_config_path` at a local JSON or YAML file containing `proxies`. YAML requires PyYAML. The guard can then detect changed node parameters and deduplicate equivalent aliases. Without a dynamic source, history follows names.

## How decisions work

- **Outage.** The two service checks run concurrently. If either fails, recheck the failed targets alongside up to three alternatives. In a mixed pool, try up to two same-region options first while checking a fallback from elsewhere. If just one endpoint still fails and a replacement is available, confirm that failure once more. Keep a recovered primary. A controller error cannot authorize a switch.
- **Verification.** A replacement needs a recent basic health result and both business checks. Missing card history after a reload triggers an explicit basic check for a candidate. The guard checks membership and current selection before writing, then reads the choice back. If no route qualifies, retry without changing the selection. The guard does not scan an entire subscription at once.
- **Elective changes.** Recheck two spares and sample one additional challenger at a time. Promising challengers receive repeated checks. Compare the slower of the two per-target median delays. Both the recent and sustained windows must show an improvement. Severe sustained slowdowns shorten the observation period. Emergency recovery bypasses elective cooldowns.
- **Region exclusions.** A known excluded primary skips service probes and triggers a search for a verified permitted replacement. With exclusions active, an unknown primary produces `region_unmapped` until the map is updated. If no permitted route is available, a guard cannot block other applications from using the current connection. Remove prohibited options from the selector itself for strict enforcement. The map does not verify egress geography.

| independent.profile | Normal preference | Minimum span / fresh rounds | Elective cooldown |
|---|---|---:|---:|
| gpt, claude | Separate quality evidence, stable routes, about 300 ms acceptable | 240 s / 6 | 20 min |
| google | Preferred regions, quality and latency | 180 s / 5 | 15 min |
| telegram | Continuity and fewer cross-region moves | 300 s / 6 | 30 min |
| social | Balanced social traffic | 240 s / 5 | 20 min |
| x, general | Prioritize speed, ignore small gains under 100 ms. The x profile avoids upgrades to known low scores | 60 s / 4 | 5 min |

Sensitive profiles require additional time for cross-region or unknown-region moves. In independent mode these rules replace classic failure timers, long holds and automatic failback. Recovered routes compete on fresh evidence. Defaults are 5 seconds between primary checks, 2 seconds for retries and 20 seconds between standby samples, plus probe time. The first cycle after a change records the selection. Optional `startup_grace` adds a delay after startup or a manual change and defaults to zero in independent mode.

## Scores and card refresh

Automatic scoring is off by default. If enabled, set `ip_quality.service_scope` to `chatgpt` for GPT, `claude` for Claude and `generic` for other groups. Generic scores refer to the egress observed by Cloudflare. A lookup shares that address with a third party. See [IP quality](ip-quality.en.md). Alternatively, keep separate manual `quality_file` data for each service. A transient latency win without reliable quality evidence cannot displace a comfortable AI route.

Enable `refresh_cards: true` on one selector covering the desired nodes. It fills missing or stale delay histories two at a time and preserves fresh timeouts. The worker checks elapsed time after sleep. Reloads and wake events can still leave short gaps while real measurements arrive.

Each cycle emits a JSON event. Count `switch` and `upgrade` as changes. Events starting with `would_` are proposals. A `current_recovered` event means the recheck succeeded. Inspect `selected` for the prior choice, `candidate` for the proposed route, `reason` for the decision and `standbys` for verified backups. Upgrade metrics are pre-change evidence. Measure subsequent performance separately. Keep logs with node names private.
