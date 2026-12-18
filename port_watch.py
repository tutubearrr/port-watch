#!/usr/bin/env python3
"""port-watch — dependency-free endpoint & port monitor with state diffing.

Checks a list of targets (TCP ports or HTTP URLs), records the result of each
probe, and only speaks when a target changes state. Designed to be run from
cron / systemd timers: exit code 0 means "nothing to report", 1 means "state
changed", 2 means "config error".

Usage:
    port-watch check  -c targets.toml [-s state.json] [-v]
    port-watch init   -c targets.toml          # write a starter config
    port-watch status -c targets.toml -s state.json

Config (TOML, parsed with the stdlib subset below — no tomli dependency):

    timeout = 3.0
    retries = 1

    [[target]]
    name   = "api"
    type   = "http"
    url    = "https://example.com/health"
    expect = 200              # optional: exact status code
    contains = "ok"           # optional: substring in body

    [[target]]
    name = "postgres"
    type = "tcp"
    host = "127.0.0.1"
    port = 5432
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import ssl
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, asdict, field
from typing import Any

VERSION = "1.0.0"
DEFAULT_STATE = os.path.expanduser("~/.port-watch.state.json")


# --------------------------------------------------------------------------- #
# minimal TOML reader
# --------------------------------------------------------------------------- #

def _coerce(raw: str) -> Any:
    raw = raw.strip()
    if raw.startswith(('"', "'")) and raw[-1:] == raw[:1]:
        return raw[1:-1]
    low = raw.lower()
    if low in ("true", "false"):
        return low == "true"
    for cast in (int, float):
        try:
            return cast(raw)
        except ValueError:
            pass
    if raw.startswith("[") and raw.endswith("]"):
        inner = raw[1:-1].strip()
        if not inner:
            return []
        return [_coerce(part) for part in inner.split(",")]
    return raw


def load_config(path: str) -> dict[str, Any]:
    """Parse the small TOML subset used by port-watch configs."""
    with open(path, "r", encoding="utf-8") as fh:
        lines = fh.readlines()

    cfg: dict[str, Any] = {"targets": []}
    current: dict[str, Any] | None = None

    for lineno, line in enumerate(lines, 1):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue

        if stripped == "[[target]]":
            current = {}
            cfg["targets"].append(current)
            continue

        if "=" not in stripped:
            raise SystemExit(f"{path}:{lineno}: cannot parse line: {stripped!r}")

        key, _, value = stripped.partition("=")
        key = key.strip()
        value = value.split("#", 1)[0] if '"' not in value and "'" not in value else value
        dest = current if current is not None else cfg
        dest[key] = _coerce(value)

    if not cfg["targets"]:
        raise SystemExit(f"{path}: no [[target]] blocks found")
    return cfg


# --------------------------------------------------------------------------- #
# probes
# --------------------------------------------------------------------------- #

@dataclass
class Result:
    name: str
    up: bool
    latency_ms: float | None = None
    detail: str = ""
    error: str = ""


def probe_tcp(target: dict[str, Any], timeout: float) -> Result:
    host = str(target["host"])
    port = int(target["port"])
    started = time.perf_counter()
    try:
        with socket.create_connection((host, port), timeout=timeout):
            pass
    except OSError as exc:
        return Result(name=str(target["name"]), up=False, error=str(exc))
    elapsed = (time.perf_counter() - started) * 1000
    return Result(
        name=str(target["name"]),
        up=True,
        latency_ms=round(elapsed, 1),
        detail=f"{host}:{port}",
    )


def probe_http(target: dict[str, Any], timeout: float) -> Result:
    url = str(target["url"])
    started = time.perf_counter()

    req = urllib.request.Request(url, method=str(target.get("method", "GET")))
    req.add_header("User-Agent", f"port-watch/{VERSION}")
    for key, value in dict(target.get("headers", {})).items():
        req.add_header(str(key), str(value))

    ctx = ssl.create_default_context()
    if not target.get("verify_tls", True):
        ctx = ssl._create_unverified_context()

    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
            body = resp.read(8192).decode("utf-8", "replace")
            code = resp.status
    except urllib.error.HTTPError as exc:
        body = exc.read(8192).decode("utf-8", "replace")
        code = exc.code
    except (urllib.error.URLError, OSError, ssl.SSLError) as exc:
        return Result(name=str(target["name"]), up=False, error=str(exc))
    finally:
        elapsed = (time.perf_counter() - started) * 1000

    expect = target.get("expect")
    contains = target.get("contains")

    problems: list[str] = []
    if expect is not None and code != int(expect):
        problems.append(f"status {code} != expected {expect}")
    if contains is not None and str(contains) not in body:
        problems.append(f"body missing {contains!r}")

    return Result(
        name=str(target["name"]),
        up=not problems,
        latency_ms=round(elapsed, 1),
        detail=f"HTTP {code}",
        error="; ".join(problems),
    )


def run_checks(cfg: dict[str, Any], verbose: bool = False) -> list[Result]:
    timeout = float(cfg.get("timeout", 3.0))
    retries = int(cfg.get("retries", 1))
    results: list[Result] = []

    for target in cfg["targets"]:
        kind = str(target.get("type", "")).lower()
        last: Result | None = None
        for attempt in range(retries + 1):
            if kind == "tcp":
                last = probe_tcp(target, timeout)
            elif kind == "http":
                last = probe_http(target, timeout)
            else:
                raise SystemExit(f"target {target.get('name')!r}: unknown type {kind!r}")
            if last.up:
                break
            if attempt < retries:
                time.sleep(0.5)
        assert last is not None
        if verbose:
            mark = "UP  " if last.up else "DOWN"
            extra = last.error or last.detail
            print(f"{mark} {last.name:<20} {extra}", file=sys.stderr)
        results.append(last)
    return results


# --------------------------------------------------------------------------- #
# state + diffing
# --------------------------------------------------------------------------- #

def load_state(path: str) -> dict[str, Any]:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_state(path: str, results: list[Result]) -> None:
    payload = {
        "updated_at": int(time.time()),
        "targets": {r.name: asdict(r) for r in results},
    }
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, indent=2, sort_keys=True)
    os.replace(tmp, path)


def diff(previous: dict[str, Any], results: list[Result]) -> list[str]:
    """Return human-readable change lines. Empty list == nothing to report."""
    old = previous.get("targets", {})
    changes: list[str] = []

    for res in results:
        before = old.get(res.name)
        if before is None:
            state = "up" if res.up else "down"
            changes.append(f"+ {res.name}: new target, currently {state}")
            continue

        was_up = bool(before.get("up"))
        if was_up and not res.up:
            changes.append(f"! {res.name}: UP -> DOWN ({res.error or 'probe failed'})")
        elif not was_up and res.up:
            lat = f" {res.latency_ms}ms" if res.latency_ms is not None else ""
            changes.append(f"! {res.name}: DOWN -> UP{lat}")

    known = {r.name for r in results}
    for name, before in old.items():
        if name not in known:
            changes.append(f"- {name}: removed from config (was "
                           f"{'up' if before.get('up') else 'down'})")
    return changes


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #

STARTER = '''timeout = 3.0
retries = 1

[[target]]
name = "dns"
type = "tcp"
host = "1.1.1.1"
port = 53

[[target]]
name = "example-web"
type = "http"
url = "https://example.com/"
expect = 200
'''


def cmd_init(args: argparse.Namespace) -> int:
    if os.path.exists(args.config):
        print(f"refusing to overwrite existing {args.config}", file=sys.stderr)
        return 2
    with open(args.config, "w", encoding="utf-8") as fh:
        fh.write(STARTER)
    print(f"wrote starter config to {args.config}")
    return 0


def cmd_check(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    results = run_checks(cfg, verbose=args.verbose)
    previous = load_state(args.state)
    changes = diff(previous, results)
    save_state(args.state, results)

    if not changes:
        return 0

    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{stamp}] {len(changes)} change(s):")
    for line in changes:
        print(f"  {line}")
    return 1


def cmd_status(args: argparse.Namespace) -> int:
    state = load_state(args.state)
    if not state:
        print(f"no state file at {args.state}")
        return 2
    age = int(time.time()) - int(state.get("updated_at", 0))
    print(f"last run: {age}s ago")
    for name, info in sorted(state.get("targets", {}).items()):
        mark = "UP  " if info.get("up") else "DOWN"
        detail = info.get("error") or info.get("detail") or ""
        print(f"  {mark} {name:<20} {detail}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="port-watch",
        description="Dependency-free endpoint/port monitor with change-only reporting.",
    )
    parser.add_argument("--version", action="version", version=f"port-watch {VERSION}")
    sub = parser.add_subparsers(dest="command", required=True)

    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("-c", "--config", default="targets.toml")
    common.add_argument("-s", "--state", default=DEFAULT_STATE)

    p_check = sub.add_parser("check", parents=[common], help="probe all targets, report changes only")
    p_check.add_argument("-v", "--verbose", action="store_true", help="print every probe result")
    p_check.set_defaults(func=cmd_check)

    p_status = sub.add_parser("status", parents=[common], help="print last recorded state")
    p_status.set_defaults(func=cmd_status)

    p_init = sub.add_parser("init", parents=[common], help="write a starter config")
    p_init.set_defaults(func=cmd_init)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
