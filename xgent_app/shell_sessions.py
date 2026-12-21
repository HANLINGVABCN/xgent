"""可等待、可交互的 Agent Shell 会话与会话管理器基类。

从 `xgent_app/sections/shell_triggers.py` 拆出，由 `AgentShellSession` 与
`AgentShellSessionManager` 继承并通过 `_ns = globals()` 动态读取共享 section 命名空间符号。
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import subprocess
import threading
import time
import uuid
from collections import deque
from typing import Any, Deque, Dict, List, Optional, Tuple

from xgent_app.conversations import current_scope
from xgent_app.shell_heuristics import (
    diagnose_signal_death,
    looks_like_interactive_prompt,
    looks_like_long_running_command,
)
from xgent_app.text_utils import clip_middle_text

_fallback_logger = logging.getLogger(__name__)


class AgentShellSessionBase:
    """一个可持续读写的 shell 进程；Linux/macOS 使用 PTY，Windows 使用管道降级。"""

    MAX_BUFFER = 50000
    _ns: Dict[str, Any] = {}

    def __init__(self, session_id: str, command: str):
        AgentExecutor = self._ns['AgentExecutor']
        conversation_secret_environment = self._ns['conversation_secret_environment']
        self.session_id = session_id
        scope = current_scope(required=False)
        self.conversation_id = scope.conversation_id if scope else None
        self.generation = scope.generation if scope else None
        self.work_dir = AgentExecutor.current_work_dir()
        self.environment = {
            **os.environ,
            **conversation_secret_environment(),
            'LANG': 'en_US.UTF-8',
            'TERM': os.environ.get('TERM') or 'xterm-256color',
            'XGENT_WORK_DIR': self.work_dir,
        }
        route = AgentExecutor._execution_context.get() or {}
        if route.get('chat_id') is not None:
            self.environment['XGENT_CHAT_ID'] = str(route['chat_id'])
        if scope:
            self.environment['XGENT_CONVERSATION_ID'] = scope.conversation_id
            self.environment['XGENT_CONVERSATION_GENERATION'] = str(scope.generation)
        self.command = AgentExecutor.map_command_paths(command)
        self.started_at = time.time()
        self.started_monotonic = time.monotonic()
        self.last_output_at = self.started_at
        self.last_output_monotonic = self.started_monotonic
        self.first_output_at: Optional[float] = None
        self.first_output_monotonic: Optional[float] = None
        self.lock = threading.RLock()
        self.input_lock = threading.Lock()
        self.output = ""
        self.output_start_offset = 0
        self.read_index = 0
        self.output_chunks = 0
        self.output_events: Deque[Tuple[float, int]] = deque(maxlen=300)
        self.process: Optional[subprocess.Popen] = None
        self.controller_fd: Optional[int] = None
        self.reader_thread: Optional[threading.Thread] = None
        self.pty_enabled = os.name != 'nt'

    def start(self):
        env = self.environment
        if self.pty_enabled:
            import pty

            controller_fd, terminal_fd = pty.openpty()
            self.controller_fd = controller_fd
            try:
                self.process = subprocess.Popen(
                    self.command,
                    shell=True,
                    executable='/bin/bash',
                    stdin=terminal_fd,
                    stdout=terminal_fd,
                    stderr=terminal_fd,
                    cwd=self.work_dir,
                    env=env,
                    close_fds=True,
                    start_new_session=True,
                )
            except BaseException:
                self.controller_fd = None
                with contextlib.suppress(OSError):
                    os.close(controller_fd)
                raise
            finally:
                with contextlib.suppress(OSError):
                    os.close(terminal_fd)
            self.reader_thread = threading.Thread(target=self._read_pty_loop, daemon=True)
        else:
            self.process = subprocess.Popen(
                self.command,
                shell=True,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                cwd=self.work_dir,
                env=env,
            )
            self.reader_thread = threading.Thread(target=self._read_pipe_loop, daemon=True)
        self.reader_thread.start()

    def _append_output(self, text: str):
        if not text:
            return
        now_wall = time.time()
        now_monotonic = time.monotonic()
        with self.lock:
            if self.first_output_at is None:
                self.first_output_at = now_wall
            if self.first_output_monotonic is None:
                self.first_output_monotonic = now_monotonic
            self.output_chunks += 1
            self.output_events.append((now_monotonic, len(text)))
            self.output += text
            self.last_output_at = now_wall
            self.last_output_monotonic = now_monotonic
            overflow = len(self.output) - self.MAX_BUFFER
            if overflow > 0:
                self.output = self.output[overflow:]
                self.output_start_offset += overflow
                self.read_index = max(0, self.read_index - overflow)

    def _read_pty_loop(self):
        # fd 只抓一次。原先每轮循环都重新读 self.controller_fd，而 close() 在
        # 另一个线程上是"先 os.close、再把属性置 None"——只要 close() 插在
        # "上一轮 read 返回数据"与"下一轮取属性"之间，这里就会拿到 None，
        # os.read(None, 4096) 抛 TypeError，而它不是 OSError、接不住，异常直接
        # 逃出守护线程，在 pm2 日志里留下一段假警报的 traceback。
        # 更实际的隐患是 fd 复用：属性每轮重取，一旦 close() 关掉 fd N、内核随后
        # 把 N 分给别的文件，下一轮就会去读一个毫不相干的 fd。抓成局部量之后，
        # 关闭的失败模式固定成 os.read 抛 EBADF → break。
        fd = self.controller_fd
        if fd is None:
            raise RuntimeError("PTY 读取线程启动时 controller_fd 为空")
        while True:
            try:
                chunk = os.read(fd, 4096)
            except (OSError, ValueError):
                break
            if not chunk:
                break
            self._append_output(chunk.decode('utf-8', errors='replace'))

    def _read_pipe_loop(self):
        if not self.process or not self.process.stdout:
            return
        fd = self.process.stdout.fileno()
        while True:
            try:
                chunk = os.read(fd, 4096)
            except (OSError, ValueError):
                break
            if not chunk:
                break
            self._append_output(chunk.decode('utf-8', errors='replace'))

    def is_running(self) -> bool:
        return bool(self.process and self.process.poll() is None)

    def return_code(self) -> Optional[int]:
        if not self.process:
            return None
        return self.process.poll()

    def write_bytes(self, payload: bytes):
        if not payload:
            return
        with self.input_lock:
            if self.pty_enabled:
                if self.controller_fd is None:
                    raise RuntimeError("shell session has no PTY")
                view = memoryview(payload)
                offset = 0
                while offset < len(view):
                    written = os.write(self.controller_fd, view[offset:])
                    if written <= 0:
                        raise RuntimeError("shell session PTY write returned no bytes")
                    offset += written
                return
            if not self.process or not self.process.stdin:
                raise RuntimeError("shell session stdin is closed")
            self.process.stdin.write(payload)
            self.process.stdin.flush()

    def read_delta(self, max_chars: int = 4000) -> str:
        with self.lock:
            delta = self.output[self.read_index:]
            self.read_index = len(self.output)
        if len(delta) > max_chars:
            # read_index 已经推进过整段，被裁掉的部分再也读不回来了。
            # 以前这里直接返回尾部 max_chars，中间内容静默消失，模型据此
            # 推理时完全不知道自己少看了东西（滚过去的报错就此隐形）。
            # 和 read_snapshot 保持一致：保留首尾并标注省略量。
            return clip_middle_text(delta, max_chars, "shell 增量输出")
        return delta

    def read_recent(self, max_chars: int = 4000) -> str:
        with self.lock:
            return self.output[-max_chars:]

    def read_from_offset(self, offset: int) -> Tuple[str, int]:
        """按绝对字符偏移读取新增输出，不修改 read() 使用的 read_index。"""
        with self.lock:
            absolute_start = self.output_start_offset
            absolute_end = absolute_start + len(self.output)
            relative_start = max(0, min(len(self.output), int(offset) - absolute_start))
            return self.output[relative_start:], absolute_end

    def read_snapshot(self, max_chars: int = 4000) -> str:
        with self.lock:
            snapshot = self.output
            self.read_index = len(self.output)
        return clip_middle_text(snapshot, max_chars, "shell 输出")

    def output_activity(self) -> Tuple[int, float, int, float]:
        with self.lock:
            output_chars = len(self.output)
            idle_seconds = max(0.0, time.monotonic() - self.last_output_monotonic)
            output_chunks = self.output_chunks
            if self.first_output_monotonic is None:
                active_seconds = 0.0
            else:
                active_seconds = max(0.0, time.monotonic() - self.first_output_monotonic)
        return output_chars, idle_seconds, output_chunks, active_seconds

    def output_activity_snapshot(self, recent_window_seconds: float = 15.0) -> Dict[str, Any]:
        now = time.monotonic()
        with self.lock:
            output_chars = len(self.output)
            idle_seconds = max(0.0, now - self.last_output_monotonic)
            output_chunks = self.output_chunks
            if self.first_output_monotonic is None:
                active_seconds = 0.0
            else:
                active_seconds = max(0.0, now - self.first_output_monotonic)
            events = list(self.output_events)

        window = max(0.5, float(recent_window_seconds or 0.5))
        recent_events = [(ts, size) for ts, size in events if now - ts <= window]
        recent_chunks = len(recent_events)
        recent_chars = sum(size for _, size in recent_events)
        recent_span = 0.0
        if recent_chunks >= 2:
            recent_span = max(0.0, recent_events[-1][0] - recent_events[0][0])
        return {
            'output_chars': output_chars,
            'output_idle_seconds': idle_seconds,
            'output_chunks': output_chunks,
            'output_active_seconds': active_seconds,
            'recent_output_window_seconds': window,
            'recent_output_chunks': recent_chunks,
            'recent_output_chars': recent_chars,
            'recent_output_span_seconds': recent_span,
        }

    def wait_reader_drain(self, timeout: float = 0.5):
        if self.reader_thread and self.reader_thread.is_alive():
            self.reader_thread.join(timeout=timeout)

    def terminate(self):
        logger = self._ns.get('logger', _fallback_logger)
        try:
            if self.process and self.process.poll() is None:
                if self.pty_enabled:
                    import signal

                    os.killpg(os.getpgid(self.process.pid), signal.SIGTERM)
                else:
                    self.process.terminate()
                try:
                    self.process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    if self.pty_enabled:
                        import signal

                        os.killpg(os.getpgid(self.process.pid), signal.SIGKILL)
                    else:
                        self.process.kill()
                    with contextlib.suppress(Exception):
                        self.process.wait(timeout=1)
        except ProcessLookupError:
            pass
        except Exception as e:
            logger.warning(f"关闭 shell 会话失败 {self.session_id}: {e}")
        finally:
            with self.input_lock:
                fd = self.controller_fd
                self.controller_fd = None
            if fd is not None:
                with contextlib.suppress(OSError):
                    os.close(fd)
            if self.process is not None:
                for pipe in (self.process.stdin, self.process.stdout):
                    if pipe is not None:
                        with contextlib.suppress(Exception):
                            pipe.close()


class AgentShellSessionManagerMixin:
    """Codex/Claude Code 风格的可等待、可交互 shell 会话层。"""

    MAX_SESSIONS = 4
    CONTEXT_OUTPUT_LIMIT = 12000
    START_CAPTURE_SECONDS = 1.0
    AFTER_INPUT_CAPTURE_SECONDS = 0.6
    WAIT_POLL_SECONDS = 0.25
    QUIET_AFTER_OUTPUT_SECONDS = 2.5
    QUIET_AFTER_OUTPUT_LONGRUN_SECONDS = 5.0
    STALLED_AFTER_OUTPUT_SECONDS = 5.0
    STALLED_AFTER_OUTPUT_LONGRUN_SECONDS = 10.0
    SILENT_RUNNING_SECONDS = 4.0
    SILENT_RUNNING_LONGRUN_SECONDS = 8.0
    ACTIVE_OUTPUT_SECONDS = 8.0
    ACTIVE_OUTPUT_LONGRUN_SECONDS = 12.0
    ACTIVE_OUTPUT_MIN_CHUNKS = 3
    ACTIVE_OUTPUT_MIN_LONGRUN_CHUNKS = 4
    RECENT_OUTPUT_WINDOW_SECONDS = 10.0
    ACTIVE_OUTPUT_RECENT_CHUNKS = 3
    ACTIVE_OUTPUT_RECENT_LONGRUN_CHUNKS = 4
    ACTIVE_OUTPUT_RECENT_MIN_CHARS = 80
    _ns: Dict[str, Any] = {}

    STATE_DESCRIPTIONS = {
        'completed': '进程已经退出，输出已尽量收尾。',
        'interactive_prompt': '最近输出看起来像菜单、确认、密码、REPL 或 shell 提示符，可能在等待输入。',
        'active_output': '最近仍有多次输出且空闲时间很短，进程大概率还在持续产生日志或进度。',
        'output_quiet': '已经有输出，但最近一段时间没有新输出；进程还活着，可能在后台继续或等待某个步骤。',
        'output_stalled': '曾经有多次输出，但已超过停滞阈值没有新输出；进程可能卡住、等待资源或进入长步骤。',
        'silent_running': '进程仍在运行但还没有可见输出，可能是静默任务、阻塞或启动阶段。',
        'long_running_command': '命令形态像长驻/交互/服务/日志任务，进程仍在运行。',
        'still_running': '进程仍在运行，但还没有达到更明确的判定阈值。',
        'read_capture': '这是一次快速读取，不代表命令已结束。',
        'timeout': '已达到等待窗口，进程仍在运行。',
        'stopped': '用户停止事件已经触发。',
    }

    @classmethod
    def _shell_state_thresholds(cls, long_running_hint: bool, wait_timeout: float) -> Dict[str, float]:
        return {
            'quiet_after_output': min(
                cls.QUIET_AFTER_OUTPUT_LONGRUN_SECONDS if long_running_hint else cls.QUIET_AFTER_OUTPUT_SECONDS,
                max(1.0, wait_timeout * (0.20 if long_running_hint else 0.12))
            ),
            'stalled_after_output': min(
                cls.STALLED_AFTER_OUTPUT_LONGRUN_SECONDS if long_running_hint else cls.STALLED_AFTER_OUTPUT_SECONDS,
                max(2.0, wait_timeout * (0.45 if long_running_hint else 0.20))
            ),
            'silent_running_after': min(
                cls.SILENT_RUNNING_LONGRUN_SECONDS if long_running_hint else cls.SILENT_RUNNING_SECONDS,
                max(1.5, wait_timeout * (0.35 if long_running_hint else 0.15))
            ),
            'active_output_after': min(
                cls.ACTIVE_OUTPUT_LONGRUN_SECONDS if long_running_hint else cls.ACTIVE_OUTPUT_SECONDS,
                max(3.0, wait_timeout * (0.45 if long_running_hint else 0.35))
            ),
            'active_min_chunks': cls.ACTIVE_OUTPUT_MIN_LONGRUN_CHUNKS if long_running_hint else cls.ACTIVE_OUTPUT_MIN_CHUNKS,
            'active_recent_min_chunks': cls.ACTIVE_OUTPUT_RECENT_LONGRUN_CHUNKS if long_running_hint else cls.ACTIVE_OUTPUT_RECENT_CHUNKS,
            'active_recent_min_chars': cls.ACTIVE_OUTPUT_RECENT_MIN_CHARS,
            'recent_window': min(
                cls.RECENT_OUTPUT_WINDOW_SECONDS,
                max(3.0, wait_timeout * (0.50 if long_running_hint else 0.35))
            ),
        }

    @classmethod
    def _state_description(cls, state: str) -> str:
        return cls.STATE_DESCRIPTIONS.get(state, cls.STATE_DESCRIPTIONS['still_running'])

    @classmethod
    def _state_confidence(cls, state: str) -> str:
        if state in {'completed', 'stopped'}:
            return 'high'
        if state in {'interactive_prompt', 'active_output', 'output_stalled', 'timeout'}:
            return 'medium'
        return 'low'

    @classmethod
    def _evaluate_running_state(
        cls,
        session: AgentShellSessionBase,
        output: str,
        wait_timeout: float,
        elapsed_total: float = 0.0,
        long_running_hint: bool = False,
    ) -> Dict[str, Any]:
        if not session.is_running():
            return {
                'state': 'completed',
                'reason': 'process exited',
                'confidence': cls._state_confidence('completed'),
            }

        thresholds = cls._shell_state_thresholds(long_running_hint, wait_timeout)
        activity = session.output_activity_snapshot(thresholds['recent_window'])
        output_chars = int(activity['output_chars'])
        output_idle_seconds = float(activity['output_idle_seconds'])
        output_chunks = int(activity['output_chunks'])
        output_active_seconds = float(activity['output_active_seconds'])
        recent_chunks = int(activity['recent_output_chunks'])
        recent_chars = int(activity['recent_output_chars'])
        recent_span = float(activity['recent_output_span_seconds'])

        inspected_output = output or session.read_recent(3000)
        if inspected_output and looks_like_interactive_prompt(inspected_output):
            state = 'interactive_prompt'
            return {
                'state': state,
                'reason': 'recent output matches an interactive prompt pattern',
                'confidence': cls._state_confidence(state),
                **activity,
            }

        if output_chars > 0:
            recent_active = (
                recent_chunks >= thresholds['active_recent_min_chunks']
                and recent_chars >= thresholds['active_recent_min_chars']
                and output_idle_seconds < thresholds['quiet_after_output']
            )
            sustained_active = (
                output_chunks >= thresholds['active_min_chunks']
                and output_active_seconds >= thresholds['active_output_after']
                and output_idle_seconds < thresholds['quiet_after_output']
            )
            if recent_active or sustained_active:
                state = 'active_output'
                return {
                    'state': state,
                    'reason': (
                        f"recent_chunks={recent_chunks}, recent_chars={recent_chars}, "
                        f"recent_span={recent_span:.1f}s, idle={output_idle_seconds:.1f}s"
                    ),
                    'confidence': cls._state_confidence(state),
                    **activity,
                }
            if (
                output_chunks >= 2
                and output_idle_seconds >= thresholds['stalled_after_output']
            ):
                state = 'output_stalled'
                return {
                    'state': state,
                    'reason': (
                        f"output_chunks={output_chunks}, idle={output_idle_seconds:.1f}s "
                        f">= stalled_threshold={thresholds['stalled_after_output']:.1f}s"
                    ),
                    'confidence': cls._state_confidence(state),
                    **activity,
                }
            if output_idle_seconds >= thresholds['quiet_after_output']:
                state = 'output_quiet'
                return {
                    'state': state,
                    'reason': (
                        f"idle={output_idle_seconds:.1f}s "
                        f">= quiet_threshold={thresholds['quiet_after_output']:.1f}s"
                    ),
                    'confidence': cls._state_confidence(state),
                    **activity,
                }

        if elapsed_total >= thresholds['silent_running_after']:
            state = 'long_running_command' if long_running_hint else 'silent_running'
            return {
                'state': state,
                'reason': (
                    f"elapsed={elapsed_total:.1f}s >= "
                    f"silent_threshold={thresholds['silent_running_after']:.1f}s; "
                    f"long_running_hint={long_running_hint}"
                ),
                'confidence': cls._state_confidence(state),
                **activity,
            }

        if long_running_hint and elapsed_total >= thresholds['active_output_after']:
            state = 'long_running_command'
            return {
                'state': state,
                'reason': (
                    f"command matches long-running patterns and elapsed={elapsed_total:.1f}s "
                    f">= handoff_threshold={thresholds['active_output_after']:.1f}s"
                ),
                'confidence': cls._state_confidence(state),
                **activity,
            }

        state = 'still_running'
        return {
            'state': state,
            'reason': 'no terminal or useful intermediate state reached yet',
            'confidence': cls._state_confidence(state),
            **activity,
        }

    @classmethod
    def _classify_running_state(
        cls,
        session: AgentShellSessionBase,
        output: str,
        wait_timeout: float,
        elapsed_total: float = 0.0,
        long_running_hint: bool = False,
    ) -> str:
        return str(cls._evaluate_running_state(
            session, output, wait_timeout, elapsed_total, long_running_hint
        ).get('state') or 'still_running')

    @classmethod
    def _format_result(cls, session: AgentShellSessionBase, output: str, action: str) -> Dict[str, Any]:
        running = session.is_running()
        rc = session.return_code()
        status = "running" if running else f"exited:{rc}"
        activity = session.output_activity_snapshot()
        # action='kill' 是 shellkill-x 自身发的 SIGTERM/SIGKILL，属正常终止，不诊断
        death_hint = ''
        if action != 'kill' and not running and rc in (-15, -9):
            death_hint = diagnose_signal_death(session.command, rc)
        if death_hint:
            output = (output + "\n" if output else "") + death_hint
        return {
            'success': True,
            'session_id': session.session_id,
            'action': action,
            'command': session.command,
            'command_hint_long_running': looks_like_long_running_command(session.command),
            'running': running,
            'return_code': rc,
            'output': output or '(暂无新输出)',
            'status': status,
            'pty': session.pty_enabled,
            'output_chars': activity['output_chars'],
            'output_idle_seconds': round(float(activity['output_idle_seconds']), 1),
            'output_chunks': activity['output_chunks'],
            'output_active_seconds': round(float(activity['output_active_seconds']), 1),
            'recent_output_chunks': activity['recent_output_chunks'],
            'recent_output_chars': activity['recent_output_chars'],
            'recent_output_span_seconds': round(float(activity['recent_output_span_seconds']), 1),
            'interactive_prompt': running and looks_like_interactive_prompt(output),
        }

    @classmethod
    def _get(cls, session_id: str) -> AgentShellSessionBase:
        with cls._lock:
            session = cls._sessions.get(session_id)
        if not session:
            raise KeyError(f"shell 会话不存在: {session_id}")
        scope = current_scope(required=False)
        if session.conversation_id is not None and (
            scope is None or scope.conversation_id != session.conversation_id or scope.generation != session.generation
        ):
            raise KeyError(f"shell 会话不属于当前对话: {session_id}")
        return session

    @classmethod
    def _cleanup_exited(cls):
        with cls._lock:
            stale = [
                sid for sid, session in cls._sessions.items()
                if not session.is_running() and time.time() - session.last_output_at > 300
            ]
            for sid in stale:
                session = cls._sessions.pop(sid, None)
                if session:
                    session.terminate()

    @classmethod
    async def _wait_for_useful_state(
        cls,
        session: AgentShellSessionBase,
        already_waited: float = 0.0,
        stop_event: Optional[asyncio.Event] = None,
        long_running_hint: bool = False,
    ) -> Tuple[bool, float, float, Dict[str, Any]]:
        AgentExecutor = cls._ns['AgentExecutor']
        wait_timeout = float(AgentExecutor.get_timeout())
        started = time.monotonic()
        remaining = max(0.0, wait_timeout - max(0.0, already_waited))
        state_info: Dict[str, Any] = {
            'state': 'timeout',
            'reason': cls._state_description('timeout'),
            'confidence': cls._state_confidence('timeout'),
        }

        while session.is_running() and remaining > 0:
            if stop_event and stop_event.is_set():
                state_info = {
                    'state': 'stopped',
                    'reason': 'stop event was set while waiting',
                    'confidence': cls._state_confidence('stopped'),
                }
                break
            now = time.monotonic()
            elapsed_total = max(0.0, already_waited) + (now - started)
            state_info = cls._evaluate_running_state(
                session,
                session.read_recent(3000),
                wait_timeout,
                elapsed_total,
                long_running_hint,
            )
            if state_info.get('state') != 'still_running':
                break

            sleep_for = min(cls.WAIT_POLL_SECONDS, remaining)
            if stop_event:
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=sleep_for)
                    state_info = {
                        'state': 'stopped',
                        'reason': 'stop event was set during poll sleep',
                        'confidence': cls._state_confidence('stopped'),
                    }
                    break
                except asyncio.TimeoutError:
                    pass
            else:
                await asyncio.sleep(sleep_for)
            remaining = max(0.0, wait_timeout - max(0.0, already_waited) - (time.monotonic() - started))

        waited = min(wait_timeout, max(0.0, already_waited) + (time.monotonic() - started))
        completed = not session.is_running()
        if completed:
            state_info = {
                'state': 'completed',
                'reason': 'process exited during wait',
                'confidence': cls._state_confidence('completed'),
            }
            await asyncio.sleep(0.1)
            loop = asyncio.get_running_loop()
            await loop.run_in_executor(None, lambda: session.wait_reader_drain(0.5))
        elif remaining <= 0 and state_info.get('state') == 'still_running':
            state_info = cls._evaluate_running_state(
                session,
                session.read_recent(3000),
                wait_timeout,
                waited,
                long_running_hint,
            )
            if state_info.get('state') == 'still_running':
                state_info = {
                    **state_info,
                    'state': 'timeout',
                    'reason': f"waited {waited:.1f}s and reached wait_timeout={wait_timeout:.1f}s",
                    'confidence': cls._state_confidence('timeout'),
                }
        return completed, waited, wait_timeout, state_info

    @classmethod
    def _attach_wait_info(
        cls,
        result: Dict[str, Any],
        completed: bool,
        waited: float,
        wait_timeout: float,
        wait_state: Any = "",
    ):
        if isinstance(wait_state, dict):
            state_info = wait_state
            wait_state_name = str(state_info.get('state') or '')
        else:
            wait_state_name = str(wait_state or "")
            state_info = {
                'state': wait_state_name,
                'reason': cls._state_description(wait_state_name),
                'confidence': cls._state_confidence(wait_state_name),
            }
        result['completed_during_wait'] = completed
        result['waited_seconds'] = round(waited, 1)
        result['wait_state'] = wait_state_name
        result['wait_state_description'] = cls._state_description(wait_state_name)
        result['wait_state_reason'] = state_info.get('reason') or result['wait_state_description']
        result['wait_state_confidence'] = state_info.get('confidence') or cls._state_confidence(wait_state_name)
        for key in (
            'recent_output_chunks',
            'recent_output_chars',
            'recent_output_span_seconds',
            'recent_output_window_seconds',
        ):
            if key in state_info:
                value = state_info[key]
                if isinstance(value, float):
                    value = round(value, 1)
                result[key] = value
        if result.get('running'):
            result['paused_for_running'] = True
            if result.get('interactive_prompt') or wait_state_name == 'interactive_prompt':
                result['pause_reason'] = 'interactive_prompt'
            elif wait_state_name == 'long_running_command':
                result['pause_reason'] = 'long_running_command'
            elif wait_state_name == 'active_output':
                result['pause_reason'] = 'active_output'
            elif wait_state_name == 'output_quiet':
                result['pause_reason'] = 'output_quiet'
            elif wait_state_name == 'output_stalled':
                result['pause_reason'] = 'output_stalled'
            elif wait_state_name == 'silent_running':
                result['pause_reason'] = 'silent_running'
            elif wait_state_name == 'timeout':
                result['pause_reason'] = 'wait_timeout'
            elif wait_state_name == 'read_capture':
                result['pause_reason'] = 'read_capture'
            elif wait_state_name == 'stopped':
                result['pause_reason'] = 'stopped'
            else:
                result['pause_reason'] = 'still_running'

    @classmethod
    async def start(
        cls,
        command: str,
        stop_event: Optional[asyncio.Event] = None,
    ) -> Dict[str, Any]:
        logger = cls._ns.get('logger', _fallback_logger)
        AgentCommandBlacklist = cls._ns['AgentCommandBlacklist']
        session_cls = cls._ns['AgentShellSession']
        command = command.strip()
        if not command:
            return {'success': False, 'output': 'shell 命令为空', 'return_code': -1}

        blocked, pattern = AgentCommandBlacklist.check(command)
        if blocked:
            # 命中的规则只写日志，不回灌给模型。
            logger.warning(f"shell 命令被黑名单拦截，命中规则: {pattern} | 命令: {command[:200]}")
            return {
                'success': False,
                'output': cls._ns['BLACKLIST_BLOCKED_NOTICE'],
                'return_code': -1,
            }

        cls._cleanup_exited()
        with cls._lock:
            scope = current_scope(required=False)
            cid = scope.conversation_id if scope else None
            running_count = sum(1 for s in cls._sessions.values() if s.is_running() and s.conversation_id == cid)
            if running_count >= cls.MAX_SESSIONS:
                return {
                    'success': False,
                    'output': f'已达到 shell 会话上限 ({cls.MAX_SESSIONS})，请先 shellkill 一个旧会话。',
                    'return_code': -1,
                }
            session_id = uuid.uuid4().hex[:8]
            session = session_cls(session_id, command)
            cls._sessions[session_id] = session

        try:
            loop = asyncio.get_running_loop()
            await loop.run_in_executor(None, session.start)
            await asyncio.sleep(cls.START_CAPTURE_SECONDS)
            long_running_hint = looks_like_long_running_command(command)
            completed, waited, wait_timeout, wait_state = await cls._wait_for_useful_state(
                session,
                cls.START_CAPTURE_SECONDS,
                stop_event,
                long_running_hint=long_running_hint,
            )
            if completed:
                output = session.read_snapshot(cls.CONTEXT_OUTPUT_LIMIT)
            else:
                output = session.read_delta(cls.CONTEXT_OUTPUT_LIMIT)
            result = cls._format_result(session, output, 'start')
            cls._attach_wait_info(result, completed, waited, wait_timeout, wait_state)
            return result
        except Exception as e:
            with cls._lock:
                cls._sessions.pop(session_id, None)
            with contextlib.suppress(Exception):
                session.terminate()
            logger.error(f"启动 shell 会话失败: {e}")
            return {'success': False, 'output': f'启动 shell 会话失败: {str(e)[:200]}', 'return_code': -1}

    @classmethod
    async def send_input(
        cls,
        session_id: str,
        steps: List[Dict[str, Any]],
        stop_event: Optional[asyncio.Event] = None,
    ) -> Dict[str, Any]:
        logger = cls._ns.get('logger', _fallback_logger)
        AgentExecutor = cls._ns['AgentExecutor']
        try:
            AgentExecutor._validate_stdin_steps(steps)
            session = cls._get(session_id)
            if not session.is_running():
                return cls._format_result(session, session.read_delta(), 'stdin')
            loop = asyncio.get_running_loop()
            input_bytes = 0
            for step in steps:
                if stop_event and stop_event.is_set():
                    break
                step_type = step.get('type')
                if step_type == 'bytes':
                    payload = step.get('payload') or b''
                    if not isinstance(payload, (bytes, bytearray)):
                        raise ValueError("stdin bytes step payload must be bytes")
                    if not session.pty_enabled:
                        pipe_payload = step.get('pipe_payload')
                        if pipe_payload is not None:
                            if not isinstance(pipe_payload, (bytes, bytearray)):
                                raise ValueError("stdin pipe payload must be bytes")
                            payload = pipe_payload
                    if payload:
                        await loop.run_in_executor(None, lambda data=payload: session.write_bytes(data))
                        input_bytes += len(payload)
                elif step_type == 'wait':
                    seconds = float(step.get('seconds') or 0)
                    if stop_event:
                        try:
                            await asyncio.wait_for(stop_event.wait(), timeout=seconds)
                        except asyncio.TimeoutError:
                            pass
                    else:
                        await asyncio.sleep(seconds)
                else:
                    raise ValueError(f"unknown stdin macro step: {step_type}")
            await asyncio.sleep(cls.AFTER_INPUT_CAPTURE_SECONDS)
            long_running_hint = looks_like_long_running_command(session.command)
            completed, waited, wait_timeout, wait_state = await cls._wait_for_useful_state(
                session,
                cls.AFTER_INPUT_CAPTURE_SECONDS,
                stop_event,
                long_running_hint=long_running_hint,
            )
            if completed:
                output = session.read_snapshot(cls.CONTEXT_OUTPUT_LIMIT)
            else:
                output = session.read_delta(cls.CONTEXT_OUTPUT_LIMIT)
                if not output:
                    output = session.read_recent(cls.CONTEXT_OUTPUT_LIMIT)
            result = cls._format_result(session, output, 'stdin')
            cls._attach_wait_info(result, completed, waited, wait_timeout, wait_state)
            result['input_bytes'] = input_bytes
            return result
        except Exception as e:
            logger.error(f"写入 shell 会话失败: {e}")
            return {'success': False, 'session_id': session_id, 'output': f'写入 shell 会话失败: {str(e)[:200]}', 'return_code': -1}

    @classmethod
    async def read(
        cls,
        session_id: str,
        stop_event: Optional[asyncio.Event] = None,
    ) -> Dict[str, Any]:
        AgentExecutor = cls._ns['AgentExecutor']
        try:
            session = cls._get(session_id)
            capture_seconds = min(1.0, cls.AFTER_INPUT_CAPTURE_SECONDS)
            if stop_event:
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=capture_seconds)
                except asyncio.TimeoutError:
                    pass
            else:
                await asyncio.sleep(capture_seconds)
            completed = not session.is_running()
            waited = capture_seconds
            wait_timeout = capture_seconds
            long_running_hint = looks_like_long_running_command(session.command)
            if completed:
                loop = asyncio.get_running_loop()
                await loop.run_in_executor(None, lambda: session.wait_reader_drain(0.2))
            if completed:
                output = session.read_snapshot(cls.CONTEXT_OUTPUT_LIMIT)
            else:
                output = session.read_delta(cls.CONTEXT_OUTPUT_LIMIT)
                if not output:
                    output = session.read_recent(cls.CONTEXT_OUTPUT_LIMIT)
            if completed:
                wait_state = {
                    'state': 'completed',
                    'reason': 'process exited before or during read capture',
                    'confidence': cls._state_confidence('completed'),
                }
            else:
                wait_state = cls._evaluate_running_state(
                    session,
                    output,
                    float(AgentExecutor.get_timeout()),
                    time.monotonic() - session.started_monotonic,
                    long_running_hint=long_running_hint,
                )
            result = cls._format_result(session, output, 'read')
            cls._attach_wait_info(result, completed, waited, wait_timeout, wait_state)
            return result
        except Exception as e:
            return {'success': False, 'session_id': session_id, 'output': f'读取 shell 会话失败: {str(e)[:200]}', 'return_code': -1}

    @classmethod
    async def kill(cls, session_id: str) -> Dict[str, Any]:
        try:
            session = cls._get(session_id)
            loop = asyncio.get_running_loop()
            await loop.run_in_executor(None, session.terminate)
            output = session.read_delta()
            with cls._lock:
                cls._sessions.pop(session_id, None)
            return cls._format_result(session, output, 'kill')
        except Exception as e:
            return {'success': False, 'session_id': session_id, 'output': f'关闭 shell 会话失败: {str(e)[:200]}', 'return_code': -1}

    @classmethod
    def kill_all(cls):
        with cls._lock:
            sessions = list(cls._sessions.values())
            cls._sessions.clear()
        for session in sessions:
            session.terminate()
