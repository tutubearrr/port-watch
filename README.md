# port-watch

Dependency-free endpoint and port monitor with **change-only reporting**.

Most uptime checkers talk constantly: they mail you a green report every hour
and train you to ignore them. `port-watch` stays silent until something moves.
Run it from cron or a systemd timer, exit code tells you whether to wake up.

```
0 * * * *  port-watch check -c /etc/port-watch/targets.toml -s /var/lib/port-watch.state.json
```

* exit `0` — nothing changed, stay quiet
* exit `1` — a target came up, went down, or was added/removed
* exit `2` — config problem

## Probes

* **tcp** — raw socket connect, measures handshake latency
* **http** — status code check and/or substring match in the body, optional
  TLS verification skip

## Usage

```bash
python3 port_watch.py init -c targets.toml     # starter config
python3 port_watch.py check -c targets.toml -v # probe, report changes
python3 port_watch.py status -c targets.toml   # last recorded state
```

## Config

Small TOML subset, parsed with the standard library only — no `tomli`, no
`pyyaml`, no `toml`.

```toml
timeout = 3.0
retries = 1

[[target]]
name = "postgres"
type = "tcp"
host = "127.0.0.1"
port = 5432

[[target]]
name = "api"
type = "http"
url = "https://example.com/health"
expect = 200
contains = "ok"
```

A target is `up` only when every configured assertion passes. An `expect = 200`
target answering `503` is down, not up-with-a-note.

## Change detection

State is a JSON file keyed by target name. On each run:

| previous | now | reported |
| --- | --- | --- |
| absent | up/down | `+ name: new target` |
| up | down | `! name: UP -> DOWN (reason)` |
| down | up | `! name: DOWN -> UP 12.3ms` |
| up | up | nothing |
| in state | gone from config | `- name: removed from config` |

First run reports every target once as a baseline, then goes quiet. That is
intentional: a monitor that never establishes a baseline cannot tell you what
changed.

## Why no dependencies

A monitor that needs a working package index to install is a monitor that is
down during an incident. This is one file, `urllib` and `socket`, Python 3.9+.

## Tests

```bash
python3 -m unittest discover -s tests -t . -v
```

13 tests covering the TOML subset parser, TCP and HTTP probes against a live
in-process socket server, diff semantics, and the exit-code contract.

## License

MIT
