# Automatic IP quality checks

IP quality checks are off by default. When enabled, the guard samples candidates in the background using a separate Mihomo process. It reads the exit IP seen by each configured service through that candidate, then queries a third-party `trust_score` for each address.

## Score each service separately

Give each service its own selector and guard configuration. Choose one `service_scope` in each selector's `ip_quality` settings.

| Value | Default trace provider | What the score represents |
|---|---|---|
| `chatgpt` | ChatGPT | The ChatGPT exit IP for a GPT / Codex group |
| `claude` | Claude | The Claude exit IP for a Claude group |
| `generic` | Cloudflare | A general reference. Other apps may see different exit IPs. |

GPT and Claude scores remain independent even if both selectors use the same node. If the selected service cannot be assessed, its score stays unknown. Changing the scope invalidates the cached score until the next successful sample. If you set `--state-dir`, use a separate directory for each selector.

Existing configurations can omit `service_scope` to keep the previous behavior. By default, the guard checks ChatGPT and Claude and uses the lower score. With custom `trace_urls` it takes the lowest score among the listed services.

## Prepare the node file

You need a working Mihomo binary, `curl`, and a local node configuration containing a `proxies` array. JSON and YAML are supported; reading YAML additionally requires PyYAML. Node fields match Mihomo's `proxies` configuration. This example shows the JSON shape only; it is not a usable proxy:

```json
{
  "proxies": [
    {
      "name": "Node A",
      "type": "ss",
      "server": "proxy.example.net",
      "port": 443,
      "cipher": "aes-128-gcm",
      "password": "YOUR_PASSWORD"
    }
  ]
}
```

Names must match the nodes in the Mihomo selector. For nodes from a separate provider, `identity_command` can invoke a local loader that emits JSON containing a `proxies` array; use either `identity_command` or `node_config_path`, not both. The source is read before sampling and again before saving a result. Nodes that depend on `dialer-proxy` or external plugins cannot be reproduced independently and are skipped.

Keep the node file local because it can contain credentials. Checks disclose the candidate's exit IP to the requested services. The default lookup provider is Net.Coffee, which receives each resulting IP. Sampling uses a separate process and temporary loopback listening port. The cache stores hashes of the node configuration and exit addresses, service names, timestamps and scores. Raw IP addresses and node parameters stay out of the cache.

## Enable the sampler

This example enables checks for a GPT selector. Add `ip_quality` to your guard configuration and use paths on the device.

```json
"ip_quality": {
  "enabled": true,
  "service_scope": "chatgpt",
  "node_config_path": "/absolute/path/to/private-nodes.json",
  "core_path": "/absolute/path/to/mihomo",
  "interval_seconds": 21600,
  "quality_max_age": 86400,
  "request_timeout_seconds": 8
}
```

To use a local loader, replace `node_config_path` with `"identity_command": ["python3", "/absolute/path/to/node-loader.py"]`. The command must print JSON containing a `proxies` array to standard output.

When automatic checks are enabled, only scores bound to node configuration are used. Even if `quality_file` is set, the guard does not fall back to that file when an automatic score is missing or expired.

Escape backslashes as required by JSON for Windows paths. Configure the controller, selector and service checks as described in the [README](../README.en.md), then run:

```sh
python3 -m clash_guard --config config.json --dry-run
```

Preview mode probes services and collects scores but does not switch nodes. Once the output matches your configuration, use `--enable-switch`; the two modes use separate state directories by default, so scores are collected again during switching. `--read-only` reads the controller without probing services. Automatic sampling considers only healthy, non-excluded individual nodes, at most one at a time. `--once` uses available scores but does not start a new sample; nodes are sampled progressively during continuous operation.

## Results and settings

The cache is `ip-quality.json` in the state directory. By default, a node may be sampled again after six hours, and a score is valid for 24 hours. Transient network failures back off for 15 minutes, one hour, then six hours; other failures typically wait six hours. Timeouts, HTTP 403, missing fields and expired data remain unknown. When changing the lifetime, set both `ip_quality.quality_max_age` and the top-level `quality_max_age`; the shorter value applies, in seconds.

If you override `trace_urls` with a `service_scope` selected, provide exactly one entry with the same name, for example `"trace_urls": {"generic": "https://trace.example/exit"}`. Without a scope you can supply 1–4 entries. Each HTTPS URL must return text containing an `ip=...` line. `lookup_base` can point to a compatible HTTPS endpoint that accepts an IP appended to its path and returns JSON containing a numeric `trust_score` from 0 to 100. Set `curl_path` if necessary.

These scores come from a third party, not from an OpenAI or Anthropic account assessment. A changed node configuration invalidates the old score. A changed exit IP is detected on the next sample; once detected, the old score is withdrawn until a new score is obtained. Account login and real application performance require their own checks.
