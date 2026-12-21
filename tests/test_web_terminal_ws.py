"""End-to-end tests for Starlette ASGI server and native /api/term/ws WebSocket terminal."""
from __future__ import annotations

import asyncio
import base64
import http.client
import json
import threading
import unittest
from unittest.mock import patch

import websockets
from starlette.applications import Starlette

from xgent_app import web_auth, web_server, web_terminal


async def _empty(*_args, **_kwargs):
    return {}


class _FakePtyManager:
    """Platform-independent fake TerminalManager with real async wakeup for Windows & Linux WS tests."""

    def __init__(self):
        self.sessions: dict[str, web_terminal.TerminalSession] = {}
        self.writes: list[tuple[str, bytes]] = []
        self.resizes: list[tuple[str, int, int]] = []
        self.max_sessions = 3
        self.idle_timeout = 1800

    def add_session(self, sid: str = "sid-ws-test", pid: int = 12345) -> web_terminal.TerminalSession:
        sess = web_terminal.TerminalSession(sid, pid, -1, 80, 24)
        self.sessions[sid] = sess
        return sess

    def get(self, session_id: str):
        return self.sessions.get(session_id)

    def push_output(self, session_id: str, data: bytes) -> None:
        sess = self.sessions[session_id]
        with sess.condition:
            sess.sequence += 1
            sess.chunks.append((sess.sequence, data))
            sess.condition.notify_all()
            web_terminal.TerminalManager._notify_async_listeners(sess)

    def mark_closed(self, session_id: str) -> None:
        sess = self.sessions[session_id]
        with sess.condition:
            sess.closed = True
            sess.condition.notify_all()
            web_terminal.TerminalManager._notify_async_listeners(sess)

    async def read_frames_async(self, session_id: str, after: int = 0, timeout: float = 1.0):
        sess = self.get(session_id)
        if sess is None:
            return {"closed": True, "frames": [], "gap": False, "sequence": 0}
        loop = asyncio.get_running_loop()
        event = asyncio.Event()
        listener = (loop, event)
        with sess.condition:
            if sess.closed or sess.sequence > after:
                return web_terminal.TerminalManager._snapshot_frames_locked(sess, after)
            sess.listeners.add(listener)
        try:
            try:
                await asyncio.wait_for(event.wait(), timeout=timeout)
            except asyncio.TimeoutError:
                pass
        finally:
            with sess.condition:
                sess.listeners.discard(listener)
                snap = web_terminal.TerminalManager._snapshot_frames_locked(sess, after)
        return snap

    def write(self, session_id: str, data: bytes) -> bool:
        sess = self.get(session_id)
        if sess is None or sess.closed:
            return False
        self.writes.append((session_id, bytes(data)))
        return True

    def resize(self, session_id: str, cols: int, rows: int) -> bool:
        sess = self.get(session_id)
        if sess is None or sess.closed:
            return False
        self.resizes.append((session_id, int(cols), int(rows)))
        sess.cols, sess.rows = int(cols), int(rows)
        return True

    def close_all(self) -> None:
        for sid in list(self.sessions):
            self.mark_closed(sid)


class WebTerminalWebSocketTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.bot_loop = asyncio.new_event_loop()
        self.bot_thread = threading.Thread(target=self.bot_loop.run_forever, daemon=True)
        self.bot_thread.start()
        self.terminal_enabled = True
        self.config = web_server.WebChatConfig(
            host="127.0.0.1",
            port=0,
            password_hash=web_auth.hash_password("ws-secret"),
            bot_token="",
            authorized_user_id=1,
            loop=self.bot_loop,
            submit_message=lambda *a: None,
            read_history=_empty,
            read_settings=_empty,
            write_setting=_empty,
            request_stop=lambda: None,
            is_busy=lambda: False,
            is_terminal_enabled=lambda: self.terminal_enabled,
        )
        self.server = web_server.WebChatServer(self.config)
        self.server.start()
        self.port = self.server._httpd.server_address[1]
        self.origin = f"http://127.0.0.1:{self.port}"
        self.ws_base = f"ws://127.0.0.1:{self.port}"
        self.cookie = self._login()

    async def asyncTearDown(self):
        self.server.stop()
        self.bot_loop.call_soon_threadsafe(self.bot_loop.stop)
        self.bot_thread.join(timeout=5)
        self.bot_loop.close()

    def _login(self) -> str:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.request(
                "POST",
                "/api/login",
                body=json.dumps({"password": "ws-secret"}),
                headers={"Content-Type": "application/json", "Origin": self.origin},
            )
            resp = conn.getresponse()
            self.assertEqual(200, resp.status)
            set_cookie = resp.getheader("Set-Cookie") or ""
            resp.read()
            return set_cookie.split(";", 1)[0]
        finally:
            conn.close()

    async def test_asgi_app_instance_and_security_gates(self):
        self.assertIsInstance(self.server.app, Starlette)

        # 1. Unauthenticated WS handshake rejected before accept (HTTP 403)
        with self.assertRaises(Exception):
            async with websockets.connect(
                f"{self.ws_base}/api/term/ws?session_id=abc",
                origin=self.origin,
                open_timeout=3,
            ):
                pass

        # 2. Cross-origin WS handshake with valid cookie rejected (CSWSH protection)
        with self.assertRaises(Exception):
            async with websockets.connect(
                f"{self.ws_base}/api/term/ws?session_id=abc",
                additional_headers={"Cookie": self.cookie},
                origin="https://evil.example",
                open_timeout=3,
            ):
                pass

        # 3. Terminal disabled -> rejected before accept
        self.terminal_enabled = False
        try:
            with self.assertRaises(Exception):
                async with websockets.connect(
                    f"{self.ws_base}/api/term/ws?session_id=abc",
                    additional_headers={"Cookie": self.cookie},
                    origin=self.origin,
                    open_timeout=3,
                ):
                    pass
        finally:
            self.terminal_enabled = True

    async def test_unknown_session_sends_close_and_4404(self):
        fake_mgr = _FakePtyManager()
        with patch("xgent_app.web_server.web_terminal.get_terminal_manager", return_value=fake_mgr):
            async with websockets.connect(
                f"{self.ws_base}/api/term/ws?session_id=missing-sid",
                additional_headers={"Cookie": self.cookie},
                origin=self.origin,
                open_timeout=5,
            ) as ws:
                msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=3))
                self.assertEqual(msg["type"], "close")
                with self.assertRaises(websockets.exceptions.ConnectionClosed) as ctx:
                    await asyncio.wait_for(ws.recv(), timeout=3)
                self.assertEqual(ctx.exception.rcvd.code, 4404)

    async def test_full_duplex_binary_input_resize_ping_and_pty_stream(self):
        fake_mgr = _FakePtyManager()
        fake_mgr.add_session("sid-live", pid=4242)

        with patch("xgent_app.web_server.web_terminal.get_terminal_manager", return_value=fake_mgr):
            async with websockets.connect(
                f"{self.ws_base}/api/term/ws?session_id=sid-live&after=0",
                additional_headers={"Cookie": self.cookie},
                origin=self.origin,
                open_timeout=5,
            ) as ws:
                ready = json.loads(await asyncio.wait_for(ws.recv(), timeout=3))
                self.assertEqual(ready, {"type": "ready", "session_id": "sid-live", "sequence": 0})

                # Binary keystrokes + JSON input + base64 input + resize + ping
                await ws.send(b"echo raw\r")
                await ws.send(json.dumps({"type": "input", "data": "pwd\n"}))
                await ws.send(json.dumps({"type": "input_b64", "data": base64.b64encode(b"\x03").decode("ascii")}))
                await ws.send(json.dumps({"type": "resize", "cols": 132, "rows": 40}))
                await ws.send(json.dumps({"type": "ping"}))

                pong = json.loads(await asyncio.wait_for(ws.recv(), timeout=3))
                self.assertEqual(pong, {"type": "pong"})

                # PTY emits output asynchronously -> immediate WS push
                fake_mgr.push_output("sid-live", b"hello from pty\r\n")
                out1 = json.loads(await asyncio.wait_for(ws.recv(), timeout=3))
                self.assertEqual(out1["type"], "output")
                self.assertEqual(out1["seq"], 1)
                self.assertEqual(base64.b64decode(out1["data"]), b"hello from pty\r\n")

                # Verify all inputs & resize arrived in order
                self.assertEqual(
                    fake_mgr.writes,
                    [("sid-live", b"echo raw\r"), ("sid-live", b"pwd\n"), ("sid-live", b"\x03")],
                )
                self.assertEqual(fake_mgr.resizes, [("sid-live", 132, 40)])

                # PTY exits -> server notifies close and ends cleanly with code 1000
                fake_mgr.mark_closed("sid-live")
                closed_msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=3))
                self.assertEqual(closed_msg["type"], "close")

    async def test_head_requests_and_async_long_poll_events(self):
        import time

        # 1. HEAD requests succeed with headers and empty body
        for path in ("/healthz", "/", "/assets/chat.js", "/vendor/marked.umd.js"):
            conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
            try:
                conn.request("HEAD", path)
                resp = conn.getresponse()
                body = resp.read()
                self.assertEqual(200, resp.status, path)
                self.assertEqual(b"", body, path)
                self.assertGreater(int(resp.getheader("Content-Length") or "0"), 0, path)
            finally:
                conn.close()

        # 2. /api/events?wait=15 wakes up immediately on outbox.put without holding threads
        snap = self.server.outbox.snapshot()

        def _long_poll():
            c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
            try:
                c.request(
                    "GET",
                    f"/api/events?after={snap['cursor']}&epoch={snap['epoch']}&wait=15",
                    headers={"Cookie": self.cookie},
                )
                r = c.getresponse()
                return r.status, json.loads(r.read())
            finally:
                c.close()

        t0 = time.monotonic()
        poll_task = asyncio.create_task(asyncio.to_thread(_long_poll))
        await asyncio.sleep(0.15)
        self.server.outbox.put({"type": "message", "message_id": 999, "text": "async-wake"})
        status, data = await asyncio.wait_for(poll_task, timeout=3)
        elapsed = time.monotonic() - t0
        self.assertEqual(200, status)
        self.assertLess(elapsed, 2.5)
        self.assertEqual(len(data["events"]), 1)
        self.assertEqual(data["events"][0]["frame"]["text"], "async-wake")


if __name__ == "__main__":
    unittest.main()
