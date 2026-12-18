#!/usr/bin/env python3
"""Tests for port-watch. Stdlib only: run with `python3 -m unittest -v`."""

import json
import os
import socket
import tempfile
import threading
import unittest

import port_watch


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class TempConfig:
    def __init__(self, body: str) -> None:
        self.dir = tempfile.mkdtemp()
        self.path = os.path.join(self.dir, "targets.toml")
        with open(self.path, "w", encoding="utf-8") as fh:
            fh.write(body)


class TestConfigParser(unittest.TestCase):
    def test_parses_targets_and_globals(self):
        cfg = TempConfig(
            'timeout = 5\nretries = 2\n\n[[target]]\nname = "a"\ntype = "tcp"\n'
            'host = "127.0.0.1"\nport = 80\n\n[[target]]\nname = "b"\ntype = "http"\n'
            'url = "http://x/"\n'
        )
        parsed = port_watch.load_config(cfg.path)
        self.assertEqual(parsed["timeout"], 5)
        self.assertEqual(parsed["retries"], 2)
        self.assertEqual(len(parsed["targets"]), 2)
        self.assertEqual(parsed["targets"][0]["name"], "a")
        self.assertEqual(parsed["targets"][1]["type"], "http")

    def test_rejects_config_without_targets(self):
        cfg = TempConfig("timeout = 1\n")
        with self.assertRaises(SystemExit):
            port_watch.load_config(cfg.path)

    def test_coerce_types(self):
        self.assertEqual(port_watch._coerce("3.5"), 3.5)
        self.assertEqual(port_watch._coerce("42"), 42)
        self.assertIs(port_watch._coerce("true"), True)
        self.assertEqual(port_watch._coerce('"abc"'), "abc")
        self.assertEqual(port_watch._coerce("[1, 2]"), [1, 2])


class TestProbes(unittest.TestCase):
    def test_tcp_up(self):
        port = free_port()
        server = socket.socket()
        server.bind(("127.0.0.1", port))
        server.listen(1)
        try:
            res = port_watch.probe_tcp({"name": "t", "host": "127.0.0.1", "port": port}, 1.0)
        finally:
            server.close()
        self.assertTrue(res.up, res.error)
        self.assertIsNotNone(res.latency_ms)

    def test_tcp_down(self):
        port = free_port()
        res = port_watch.probe_tcp({"name": "t", "host": "127.0.0.1", "port": port}, 0.5)
        self.assertFalse(res.up)
        self.assertTrue(res.error)

    def test_http_status_mismatch_fails(self):
        srv, port = _one_shot_http(b"HTTP/1.1 500 Oops\r\nContent-Length: 0\r\n\r\n")
        try:
            res = port_watch.probe_http(
                {"name": "h", "url": f"http://127.0.0.1:{port}/", "expect": 200}, 2.0
            )
        finally:
            srv.join(2)
        self.assertFalse(res.up)
        self.assertIn("500", res.error)

    def test_http_contains_check(self):
        srv, port = _one_shot_http(
            b"HTTP/1.1 200 OK\r\nContent-Length: 11\r\n\r\nhealthy-ok!"
        )
        try:
            res = port_watch.probe_http(
                {"name": "h", "url": f"http://127.0.0.1:{port}/", "contains": "healthy"}, 2.0
            )
        finally:
            srv.join(2)
        self.assertTrue(res.up, res.error)


def _one_shot_http(payload: bytes):
    port = free_port()
    sock = socket.socket()
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", port))
    sock.listen(1)

    def serve():
        try:
            conn, _ = sock.accept()
            conn.recv(4096)
            conn.sendall(payload)
            conn.close()
        finally:
            sock.close()

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    return thread, port


class TestDiff(unittest.TestCase):
    def test_first_run_reports_new_targets(self):
        res = [port_watch.Result(name="a", up=True, detail="x")]
        changes = port_watch.diff({}, res)
        self.assertEqual(len(changes), 1)
        self.assertIn("new target", changes[0])

    def test_up_to_down_reported(self):
        prev = {"targets": {"a": {"up": True}}}
        res = [port_watch.Result(name="a", up=False, error="refused")]
        changes = port_watch.diff(prev, res)
        self.assertEqual(len(changes), 1)
        self.assertIn("UP -> DOWN", changes[0])
        self.assertIn("refused", changes[0])

    def test_down_to_up_reported(self):
        prev = {"targets": {"a": {"up": False}}}
        res = [port_watch.Result(name="a", up=True, latency_ms=12.3)]
        changes = port_watch.diff(prev, res)
        self.assertIn("DOWN -> UP", changes[0])

    def test_steady_state_is_silent(self):
        prev = {"targets": {"a": {"up": True}, "b": {"up": False}}}
        res = [
            port_watch.Result(name="a", up=True),
            port_watch.Result(name="b", up=False),
        ]
        self.assertEqual(port_watch.diff(prev, res), [])

    def test_removed_target_reported(self):
        prev = {"targets": {"gone": {"up": True}}}
        changes = port_watch.diff(prev, [])
        self.assertIn("removed from config", changes[0])


class TestCheckCommand(unittest.TestCase):
    def test_exit_code_zero_when_nothing_changes(self):
        port = free_port()
        server = socket.socket()
        server.bind(("127.0.0.1", port))
        server.listen(1)
        cfg = TempConfig(
            f'[[target]]\nname = "t"\ntype = "tcp"\nhost = "127.0.0.1"\nport = {port}\n'
        )
        state = os.path.join(cfg.dir, "state.json")
        try:
            first = port_watch.main(["check", "-c", cfg.path, "-s", state])
            second = port_watch.main(["check", "-c", cfg.path, "-s", state])
        finally:
            server.close()
        self.assertEqual(first, 1)   # baseline: new target
        self.assertEqual(second, 0)  # steady state: silent

        with open(state, encoding="utf-8") as fh:
            saved = json.load(fh)
        self.assertTrue(saved["targets"]["t"]["up"])


if __name__ == "__main__":
    unittest.main()
