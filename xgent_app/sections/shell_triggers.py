# This file is executed by xgent_server.py in the shared application namespace.
# Keep cross-section names available through the loader until the next decoupling phase.

import asyncio
import codecs
import contextlib
import hashlib
import json
import logging
import os
import re
import subprocess
import threading
import time
import uuid
from collections import deque
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.date import DateTrigger
from telegram.ext import Application

from xgent_app.text_utils import clip_middle_text
from xgent_app.error_reporting import error_text
from xgent_app.agent_status import AgentTurnOrigin
from xgent_app.shell_heuristics import (
    _SELF_MATCH_KILL_RE,
    diagnose_signal_death,
    looks_like_interactive_prompt,
    looks_like_long_running_command,
    strip_terminal_control_sequences,
)
from xgent_app.shell_sessions import AgentShellSessionBase, AgentShellSessionManagerMixin
from xgent_app.trigger_definitions import SelfTriggerDefinitionMixin
from xgent_app.trigger_delivery import SelfTriggerDeliveryMixin
from xgent_app.trigger_expr import (
    TriggerConditionExpression,
    _SelfTriggerContext,
    _SelfTriggerMessage,
    _SelfTriggerUpdate,
)

# 以下这些符号需要从共享命名空间获取（由 xgent_server.py 注入）
# logger, BotMemoryDB, AgentExecutor, AgentCommandBlacklist, COMMAND_OUTPUT_DIR,
# to_display_path, BLACKLIST_BLOCKED_NOTICE, GlobalRecorder, MessageType,
# process_conversation

logger = logging.getLogger(__name__)


async def terminate_async_process(process: Any):
    from xgent_app.shell_heuristics import terminate_async_process as _terminate_async_process
    return await _terminate_async_process(process)


def save_command_output(command: str, output: str) -> Dict[str, Any]:
    now = datetime.now()
    dated_dir = os.path.join(COMMAND_OUTPUT_DIR, now.strftime("%Y-%m-%d"))
    os.makedirs(dated_dir, exist_ok=True)
    name = f"{now.strftime('%H%M%S')}_{uuid.uuid4().hex[:8]}.txt"
    path = os.path.join(dated_dir, name)
    content = (
        f"Command:\n{command}\n\n"
        f"Captured at: {now.isoformat(timespec='seconds')}\n\n"
        "Output:\n"
        f"{output}"
    )
    with open(path, 'w', encoding='utf-8', errors='replace') as f:
        f.write(content)
    return {
        'path': to_display_path(path),
        'bytes': len(content.encode('utf-8', errors='replace')),
    }


async def save_command_output_async(command: str, output: str) -> Dict[str, Any]:
    """把命令输出落盘丢到线程里。

    输出可能有好几 MB，在事件循环上同步写会阻塞整个 bot，而这条路径还持有
    全局对话锁。写失败也不能让整条命令的结果丢掉——命令本身已经跑完了，
    存档失败只是少一个文件。
    """
    try:
        return await asyncio.to_thread(save_command_output, command, output)
    except Exception as e:
        logger.error(f"命令输出存档失败: {e}")
        return {'path': None, 'bytes': 0}



# run-x 的内存摘要与单次存档分别有界；不能先 communicate() 再截断展示。
RUN_OUTPUT_PREVIEW_CHARS = 256 * 1024  # 每个流保留头尾，共最多约 512K 字符。
RUN_OUTPUT_ARCHIVE_BYTES = 64 * 1024 * 1024
RUN_OUTPUT_CHUNK_BYTES = 64 * 1024


class RunOutputCapture:
    """分块读取 stdout/stderr，完整输出流式存档，内存只留有界头尾。"""

    def __init__(self, command: str):
        self.command = command
        self.preview_limit = RUN_OUTPUT_PREVIEW_CHARS
        self.archive_limit = RUN_OUTPUT_ARCHIVE_BYTES
        self._head = {'stdout': '', 'stderr': ''}
        self._tail = {'stdout': '', 'stderr': ''}
        self._chars = {'stdout': 0, 'stderr': 0}
        self._lock = threading.RLock()
        self._handle = None
        self._closed = False
        self._failed = False
        self._last_stream = 'stdout'
        self.path = None
        self.bytes = 0
        self.archive_truncated = False

    def _write_bytes(self, data: bytes) -> None:
        if self.archive_truncated:
            return
        marker = '\n[存档已达大小上限，后续输出已省略]\n'.encode('utf-8')
        available = max(0, self.archive_limit - self.bytes - len(marker))
        if len(data) > available:
            # 不截断 UTF-8 码点；预留位置保证告警也不突破存档上限。
            data = data[:available].decode('utf-8', errors='ignore').encode('utf-8')
            data += marker[:max(0, self.archive_limit - self.bytes - len(data))]
            self.archive_truncated = True
        self._handle.write(data)
        self.bytes += len(data)

    def _write_chunk(self, stream: str, text: str) -> None:
        # 两个读取协程的磁盘写入在线程池中执行，锁也保护取消时的 close。
        with self._lock:
            if self._closed or self._failed or self.archive_truncated:
                return
            try:
                if self._handle is None:
                    now = datetime.now()
                    dated_dir = os.path.join(COMMAND_OUTPUT_DIR, now.strftime('%Y-%m-%d'))
                    os.makedirs(dated_dir, exist_ok=True)
                    path = os.path.join(dated_dir, f"{now.strftime('%H%M%S')}_{uuid.uuid4().hex[:8]}.txt")
                    self._handle = open(path, 'xb')
                    self.path = to_display_path(path)
                    header = f"Command:\n{self.command}\n\nCaptured at: {now.isoformat(timespec='seconds')}\n\nOutput:\n"
                    self._write_bytes(header.encode('utf-8', errors='replace'))
                if stream and stream != self._last_stream and text:
                    self._write_bytes(f'\n--- {stream} ---\n'.encode('utf-8'))
                    self._last_stream = stream
                self._write_bytes(text.encode('utf-8', errors='replace'))
            except OSError as exc:
                self._failed = True
                self.path = None
                logger.error('run 命令输出存档失败: %s', exc)
                if self._handle is not None:
                    with contextlib.suppress(OSError):
                        self._handle.close()
                    self._handle = None

    async def read_stream(self, reader: asyncio.StreamReader, stream: str) -> None:
        decoder = codecs.getincrementaldecoder('utf-8')(errors='replace')
        while True:
            chunk = await reader.read(RUN_OUTPUT_CHUNK_BYTES)
            text = decoder.decode(chunk, final=not chunk)
            if text:
                self._chars[stream] += len(text)
                head_limit = self.preview_limit // 2
                take = max(0, head_limit - len(self._head[stream]))
                self._head[stream] += text[:take]
                self._tail[stream] = (self._tail[stream] + text[take:])[-(self.preview_limit - head_limit):]
                await asyncio.to_thread(self._write_chunk, stream, text)
            if not chunk:
                return

    def output(self) -> str:
        parts = {}
        for stream in ('stdout', 'stderr'):
            gap = '\n[中间输出已省略；请查看输出存档]\n' if self._chars[stream] > self.preview_limit else ''
            parts[stream] = self._head[stream] + gap + self._tail[stream]
        output = parts['stdout']
        if parts['stderr']:
            output += ('\n--- stderr ---\n' if output else '') + parts['stderr']
        if self.archive_truncated:
            output += f'\n[输出存档达到 {self.archive_limit} 字节上限，存档不完整]'
        if self._failed:
            output += '\n[输出存档失败，仅保留内存中的头尾摘要]'
        return output

    def finish(self, notice: str = '') -> None:
        with self._lock:
            try:
                if not self._closed:
                    self._write_chunk('', ('\n' + notice) if notice else '')
                    if self._handle is not None:
                        self._handle.close()
            except OSError as exc:
                self.path = None
                self._failed = True
                logger.error('关闭 run 输出存档失败: %s', exc)
            finally:
                self._closed = True


class AgentShellSession(AgentShellSessionBase):
    """绑定到当前共享命名空间的可持续读写 Shell 会话。"""

    _ns = globals()


class AgentShellSessionManager(AgentShellSessionManagerMixin):
    """绑定到当前共享命名空间的 Shell 会话管理器。"""

    _ns = globals()
    _sessions: Dict[str, AgentShellSession] = {}
    _lock = threading.RLock()


class SelfTriggerManager(SelfTriggerDefinitionMixin, SelfTriggerDeliveryMixin):
    """持久化执行后台命令，并把完成结果作为内部系统结果唤醒 AI。"""

    _ns = globals()
    WAIT_NOTICE_SECONDS = 60.0
    REPEAT_RESTART_DELAY_SECONDS = 5.0
    REPEAT_DUPLICATE_BACKOFF_BASE_SECONDS = 5.0
    REPEAT_DUPLICATE_BACKOFF_MAX_SECONDS = 300.0
    DEFAULT_TIMEZONE = os.getenv('TRIGGER_TIMEZONE', 'Asia/Shanghai')
    MAX_CAPTURE_CHARS = 200000
    MAX_OUTPUT_FILE_BYTES = 50 * 1024 * 1024  # 50 MiB 单次触发器落盘上限，防失控日志撑爆磁盘
    # 触发器命令没有时间上限：tail -f、长时数据迁移等可以真·长跑，不设死线、
    # 不因耗时杀任务。同一任务由 _task_lock 单飞守卫（_launch_runtime 保证上次
    # 没跑完就跳过本次调度），不同任务之间目前不设并发上限——个人 bot 场景任务
    # 数有限，够用。之前有个 _run_semaphore 从不 acquire，是营造"有闸门"假象的
    # 死代码，已删除；真要限并发需另立会主动 acquire/release 的机制。
    # 跨进程拾取扫描周期：CLI/其他进程登记的任务由持有调度器的进程在此
    # 周期内接手执行。对照 cli_relay_ops 的 0.3s 轮询，这里不需要亚秒级
    # ——任务本身是分钟级的定时/监控语义。
    PICKUP_SCAN_SECONDS = float(os.getenv('TRIGGER_PICKUP_SCAN_SECONDS', '20'))
    _application: Optional[Application] = None
    # 自持调度器：不再寄生在 PTB 的 job_queue 上，纯 Web 模式（无 PTB
    # Application）也能调度。PTB 的 job_queue 本来就是 AsyncIOScheduler 的
    # 壳，直接持有等价对象。
    _scheduler: Optional[AsyncIOScheduler] = None
    _runtime_tasks: Dict[str, asyncio.Task] = {}
    _processes: Dict[str, Any] = {}
    _process_output_paths: Dict[str, str] = {}
    _task_locks: Dict[str, asyncio.Lock] = {}
    _lock = asyncio.Lock()
    _execution_tasks: set = set()
    _delivery_run_ids: set = set()
    _delivery_tasks_by_task: Dict[str, set] = {}
    _stopping = False
    _started = False

    @classmethod
    async def cancel(cls, task_id: str, *, cancel_delivery: bool = True) -> str:
        """取消一个触发任务。

        ``cancel_delivery=False`` 用于删除子对话时清理其父对话回调：
        仍会中止仍在等待的后台子进程并取消调度，但不会杀死正在存活父对话内
        执行回执处理的 delivery 协程（避免父对话在同一轮删除该子对话时自杀）。
        """
        db = await BotMemoryDB.get_instance()
        task = await db.get_trigger_task(task_id)
        if task is None:
            return f"❌ 未找到活跃的触发任务: {task_id}"
        await db.cancel_trigger_tasks(task_id)
        cls._remove_scheduler_job(task_id)
        runtime_task = cls._runtime_tasks.get(task_id)
        if runtime_task and not runtime_task.done():
            runtime_task.cancel()
        if cancel_delivery:
            current = asyncio.current_task()
            for delivery_task in list(cls._delivery_tasks_by_task.get(task_id, set())):
                if not delivery_task.done() and delivery_task is not current:
                    delivery_task.cancel()
        process = cls._processes.get(task_id)
        if process is not None:
            await terminate_async_process(process)
        return f"✅ 已取消触发任务: {task_id}"

    @classmethod
    async def pause(cls, task_id: str) -> str:
        """暂停一个活跃触发任务，保留规则以便后续恢复。"""
        db = await BotMemoryDB.get_instance()
        task = await db.get_trigger_task(task_id)
        if task is None:
            raise ValueError(f"未找到触发任务: {task_id}")
        if task['status'] in {'completed', 'cancelled', 'failed'}:
            raise ValueError("已结束的任务无法暂停")
        if task['status'] == 'paused':
            return f"⏸️ 触发任务已是暂停状态: {task_id}"
        keep_next = task.get('next_run_at') if task.get('schedule_type') == 'once' else None
        await db.update_trigger_task(task_id, status='paused', next_run_at=keep_next)
        cls._remove_scheduler_job(task_id)
        runtime_task = cls._runtime_tasks.get(task_id)
        if runtime_task and not runtime_task.done():
            runtime_task.cancel()
        process = cls._processes.get(task_id)
        if process is not None:
            await terminate_async_process(process)
        return f"⏸️ 已暂停触发任务: {task_id}"

    @classmethod
    async def resume(cls, task_id: str) -> str:
        """恢复已暂停的触发任务并重新注册调度。"""
        db = await BotMemoryDB.get_instance()
        task = await db.get_trigger_task(task_id)
        if task is None:
            raise ValueError(f"未找到触发任务: {task_id}")
        if task['status'] != 'paused':
            raise ValueError("仅已暂停的任务可以恢复")
        schedule_type = task.get('schedule_type')
        if schedule_type == 'cron':
            new_status = 'scheduled'
            next_run_at: Optional[float] = cls._next_cron_timestamp(task)
        elif schedule_type == 'once':
            new_status = 'scheduled'
            next_run_at = task.get('next_run_at') or time.time()
        else:
            new_status = 'pending'
            next_run_at = None
        await db.update_trigger_task(task_id, status=new_status, next_run_at=next_run_at, last_error=None)
        updated = await db.get_trigger_task(task_id)
        if updated and cls._scheduler is not None:
            await cls._activate_task(updated, recovery=False)
        return f"▶️ 已恢复触发任务: {task_id}"

    @classmethod
    async def run_now(cls, task_id: str) -> str:
        """立即手动试跑一次任务，不影响原有周期或暂停状态。"""
        db = await BotMemoryDB.get_instance()
        task = await db.get_trigger_task(task_id)
        if task is None:
            raise ValueError(f"未找到触发任务: {task_id}")
        if task['status'] == 'cancelled':
            raise ValueError("已取消的任务不能试跑，可复制后新建")
        existing = cls._runtime_tasks.get(task_id)
        if existing and not existing.done():
            raise ValueError("该任务当前正在运行中")
        cls._launch_runtime(task_id, time.time(), 'manual_test')
        return f"🚀 已触发立即试跑: {task_id}"

    @classmethod
    async def cancel_all(cls) -> int:
        db = await BotMemoryDB.get_instance()
        tasks = await db.list_trigger_tasks(active_only=True)
        count = await db.cancel_trigger_tasks()
        for task in tasks:
            cls._remove_scheduler_job(task['id'])
            runtime_task = cls._runtime_tasks.get(task['id'])
            if runtime_task and not runtime_task.done():
                runtime_task.cancel()
            current = asyncio.current_task()
            for delivery_task in list(cls._delivery_tasks_by_task.get(task['id'], set())):
                if not delivery_task.done() and delivery_task is not current:
                    delivery_task.cancel()
            process = cls._processes.get(task['id'])
            if process is not None:
                await terminate_async_process(process)
        return count

    @classmethod
    async def shutdown(cls):
        cls._stopping = True
        runtime_tasks = [task for task in cls._runtime_tasks.values() if not task.done()]
        for runtime_task in runtime_tasks:
            runtime_task.cancel()
        for process in list(cls._processes.values()):
            await terminate_async_process(process)
        if runtime_tasks:
            await asyncio.gather(*runtime_tasks, return_exceptions=True)
        delivery_tasks = [task for task in cls._execution_tasks if not task.done()]
        for delivery_task in delivery_tasks:
            delivery_task.cancel()
        if delivery_tasks:
            await asyncio.gather(*delivery_tasks, return_exceptions=True)
        if cls._scheduler is not None:
            with contextlib.suppress(Exception):
                cls._scheduler.shutdown(wait=False)
            cls._scheduler = None
        cls._started = False
        cls._runtime_tasks.clear()
        cls._processes.clear()
        cls._delivery_run_ids.clear()
        cls._delivery_tasks_by_task.clear()
        owner = getattr(cls, '_owner_lock', None)
        if owner is not None:
            owner.release()

    @classmethod
    async def format_active_tasks(cls) -> str:
        """格式化输出所有活跃任务。"""
        db = await BotMemoryDB.get_instance()
        tasks = await db.list_trigger_tasks(active_only=True)
        cursor = await (await db._get_conn()).execute('''
            SELECT r.run_id, r.task_id, r.delivery_state, r.delivery_retry_at, r.delivery_error
            FROM trigger_runs r JOIN trigger_tasks t ON t.id=r.task_id
            WHERE r.finished_at IS NOT NULL AND r.delivered_at IS NULL AND t.status!='cancelled'
              AND r.status IN ('completed','condition_matched','condition_unmatched','failed','interrupted')
            ORDER BY r.finished_at DESC LIMIT 20''')
        pending = [dict(row) for row in await cursor.fetchall()]
        await cursor.close()
        if not tasks and not pending:
            return "📋 当前没有活跃的触发任务"

        lines = [f"📋 活跃触发任务: {len(tasks)} 个\n"]
        now = time.time()
        for index, task in enumerate(tasks, start=1):
            elapsed = cls._format_elapsed(now - float(task['created_at']))
            repeat_text = '是' if task['repeat'] else '否'
            condition_text = task.get('condition_expr') or '(命令退出即触发)'
            duplicate_count = int(task.get('duplicate_count') or 0)
            backoff_until = float(task.get('backoff_until') or 0)
            backoff_text = (
                f'{max(0, int(backoff_until - now))} 秒后重试'
                if backoff_until > now else '无'
            )
            lines.append(
                f"━━━━━━━━━━━━━━━━━━━━\n"
                f"#{index} 【{task['id']}】\n"
                f"📝 任务: {cls._build_task_summary(task)}\n"
                f"📊 状态: {task['status']}\n"
                f"⏰ 计划: {cls._format_schedule(task)}\n"
                f"🎯 条件: {condition_text}\n"
                f"💻 命令: {task['command']}\n"
                f"⏱️  已存在: {elapsed}\n"
                f"🔄 重复监控: {repeat_text}\n"
                f"📈 已触发: {task['fire_count']} 次，恢复: {task['recovery_count']} 次\n"
                f"🔕 连续静默去重: {duplicate_count} 次\n"
                f"⏳ 当前退避: {backoff_text}"
            )
        if pending:
            lines.append(f'\n📨 尚未完成的 AI 回执：{len(pending)} 个（后台执行结果已保留）')
            for run in pending:
                state = {'paused': '已暂停，可在原对话继续处理', 'retry': '等待重试',
                         'generating': '生成中'}.get(run.get('delivery_state'), '等待当前对话空闲')
                delay = max(0, int(float(run.get('delivery_retry_at') or 0) - now))
                lines.append(f"• {run['task_id']} / {run['run_id']}：{state}"
                             + (f'，{delay} 秒后重试' if delay else '')
                             + (f"\n  原因：{run['delivery_error']}" if run.get('delivery_error') else ''))
        return "\n".join(lines)

    @classmethod
    def _format_schedule(cls, task: Dict[str, Any]) -> str:
        schedule_type = task['schedule_type']
        next_run_at = task.get('next_run_at')
        if task.get('repeat') and next_run_at and float(next_run_at) > time.time():
            timezone_value = ZoneInfo(task['timezone'])
            local_time = datetime.fromtimestamp(float(next_run_at), timezone_value)
            return f"重复监控退避至 {local_time.isoformat(sep=' ', timespec='seconds')}"
        if schedule_type == 'immediate':
            return '立即执行'
        if schedule_type == 'cron':
            return f"cron {task['schedule_expr']} ({task['timezone']})"
        if next_run_at is None:
            return '单次任务'
        timezone_value = ZoneInfo(task['timezone'])
        local_time = datetime.fromtimestamp(float(next_run_at), timezone_value)
        return f"单次 {local_time.isoformat(sep=' ', timespec='seconds')}"

    @classmethod
    def _remove_scheduler_job(cls, task_id: str):
        if cls._scheduler is None:
            return
        job_id = f'self-trigger:{task_id}'
        with contextlib.suppress(Exception):
            cls._scheduler.remove_job(job_id)

    @staticmethod
    def _format_elapsed(seconds: float) -> str:
        seconds = max(0, int(seconds))
        if seconds < 60:
            return f"{seconds}秒"
        if seconds < 3600:
            return f"{seconds // 60}分钟"
        return f"{seconds // 3600}小时{(seconds % 3600) // 60}分钟"

    @classmethod
    async def startup(cls, application: Optional[Application] = None):
        """启动 trigger 管理器。调度走自持 AsyncIOScheduler，与 PTB 解耦。

        application 仅用于投递时拿真实 Telegram bot（可见提醒 + MirrorBot 的
        TG 通道）；纯 Web 模式没有 PTB，传 None，投递退化为纯网页通道
        （MirrorBot real_bot=None 的原生行为）。重复调用只刷新引用——
        原先按 `_application is application` 判重会让同一进程里先 None 后
        有 bot 的第二次 startup 重复跑整个恢复流程。
        """
        if cls._started and not cls._stopping:
            if application is not None:
                cls._application = application
            return
        from xgent_app.conversations import ExecutionFileLock
        db = await BotMemoryDB.get_instance()
        cls._owner_lock = ExecutionFileLock(str(db.db_path) + '.scheduler')
        if not cls._owner_lock.acquire():
            return
        cls._application = application
        cls._stopping = False
        cls._started = True
        if cls._scheduler is None:
            cls._scheduler = AsyncIOScheduler(
                timezone=ZoneInfo(cls.DEFAULT_TIMEZONE))
            cls._scheduler.start()
            cls._scheduler.add_job(
                cls._pickup_scan,
                trigger='interval',
                seconds=cls.PICKUP_SCAN_SECONDS,
                # 内部巡检 job 必须用 internal: 前缀，绝不能用 self-trigger:。
                # _pickup_scan 的对账循环会把所有 self-trigger:* 的 job 剥前缀当 task_id
                # 去 DB 对账，不在活跃任务里就摘除；若巡检 job 自己也叫 self-trigger:*，
                # 首次扫描就会把自己删掉，此后再不扫描、CLI 任务永远无人拾取。
                id='internal:pickup-scan',
                max_instances=1,
                coalesce=True,
                misfire_grace_time=30,
            )
            logger.info(
                f'✅ trigger 自持调度器已启动（拾取扫描间隔 {cls.PICKUP_SCAN_SECONDS:g} 秒）')
        db = await BotMemoryDB.get_instance()
        interrupted_count = await db.interrupt_running_trigger_runs()
        if interrupted_count:
            logger.warning(f'检测到 {interrupted_count} 个因进程重启中断的 trigger run，将恢复任务')
        resumed_legacy_count = await db.resume_legacy_auto_paused_repeat_tasks()
        if resumed_legacy_count:
            logger.warning(f'已恢复 {resumed_legacy_count} 个被旧版消息风暴熔断暂停的 repeat 任务')
        interrupted_deliveries = await db.finalize_interrupted_trigger_deliveries()
        if interrupted_deliveries:
            logger.warning(
                f'检测到 {len(interrupted_deliveries)} 个已开始但未确认完成的 trigger 投递，'
                '未产生回复的稍后重试；已有回复或工具操作的保留结果并暂停自动重放'
            )

        active_tasks = await db.list_trigger_tasks(active_only=True)
        active_task_map = {task['id']: task for task in active_tasks}
        for task in active_tasks:
            if not task.get('repeat') or task.get('last_result_hash'):
                continue
            latest_delivered = await db.get_latest_delivered_trigger_run(task['id'])
            if latest_delivered is None:
                continue
            result_hash = cls._repeat_result_signature(latest_delivered)
            await db.update_trigger_task(
                task['id'], last_result_hash=result_hash,
            )
            task['last_result_hash'] = result_hash

        undelivered_runs = await db.list_undelivered_trigger_runs()

        repeat_backlogs: Dict[str, List[Dict[str, Any]]] = {}
        for run in undelivered_runs:
            if run.get('repeat'):
                repeat_backlogs.setdefault(run['task_id'], []).append(run)
        suppressed_backlog_ids = set()
        for task_id, runs in repeat_backlogs.items():
            if len(runs) <= 1:
                continue
            runs.sort(key=lambda item: float(item.get('finished_at') or 0), reverse=True)
            stale_ids = [run['run_id'] for run in runs[1:]]
            suppressed = await db.suppress_trigger_runs(
                stale_ids, '旧版 repeat 调度产生积压，启动时仅保留最新结果',
            )
            suppressed_backlog_ids.update(stale_ids)
            logger.warning(
                f'repeat 任务 {task_id} 有 {len(runs)} 个未投递结果，'
                f'已合并 {suppressed} 个旧结果，仅保留最新结果'
            )
        if suppressed_backlog_ids:
            undelivered_runs = [
                run for run in undelivered_runs if run['run_id'] not in suppressed_backlog_ids
            ]

        retained_runs = []
        for run in undelivered_runs:
            if not run.get('repeat'):
                retained_runs.append(run)
                continue
            task = active_task_map.get(run['task_id']) or await db.get_trigger_task(run['task_id'])
            if task is None or not task.get('last_result_hash'):
                retained_runs.append(run)
                continue
            if cls._repeat_result_signature(run) != task['last_result_hash']:
                retained_runs.append(run)
                continue

            await db.suppress_trigger_runs(
                [run['run_id']], '与上次已投递结果完全相同，启动时静默去重',
            )
            backoff_seconds = cls._next_duplicate_backoff(task)
            backoff_until = time.time() + backoff_seconds
            duplicate_count = int(task.get('duplicate_count') or 0) + 1
            await db.update_trigger_task(
                task['id'],
                status='pending',
                next_run_at=backoff_until,
                backoff_until=backoff_until,
                backoff_seconds=backoff_seconds,
                duplicate_count=duplicate_count,
                last_error=None,
            )
            task.update({
                'status': 'pending',
                'next_run_at': backoff_until,
                'backoff_until': backoff_until,
                'backoff_seconds': backoff_seconds,
                'duplicate_count': duplicate_count,
            })
            logger.info(
                f"repeat 任务 {task['id']} 的积压结果与上次相同，启动时静默去重，"
                f'{backoff_seconds:g} 秒后继续监控'
            )
        undelivered_runs = retained_runs

        repeat_tasks_waiting_delivery = set()
        for run in undelivered_runs:
            await cls._reconcile_finished_run_task(run)
            if run.get('repeat'):
                repeat_tasks_waiting_delivery.add(run['task_id'])
                await db.update_trigger_task(
                    run['task_id'], status='waiting_delivery', next_run_at=None,
                )
            cls._schedule_delivery(run['run_id'], run['task_id'])

        tasks = await db.list_trigger_tasks(active_only=True)
        for task in tasks:
            try:
                if task.get('repeat') and task['id'] in repeat_tasks_waiting_delivery:
                    logger.info(f"repeat 任务 {task['id']} 等待上次结果投递完成后再恢复")
                    continue
                await cls._activate_task(task, recovery=task['status'] == 'recovering')
            except Exception as exc:
                logger.error(f"恢复 trigger 任务 {task['id']} 失败: {exc}", exc_info=True)
                await db.update_trigger_task(
                    task['id'], status='failed', last_error=str(exc)[:1000],
                    failure_count=int(task['failure_count']) + 1,
                )
        logger.info(f'✅ trigger 持久化任务恢复完成，活跃任务 {len(tasks)} 个')

    @classmethod
    async def _reconcile_finished_run_task(cls, run: Dict[str, Any]):
        db = await BotMemoryDB.get_instance()
        task = await db.get_trigger_task(run['task_id'])
        if task is None or task['status'] != 'running':
            return
        counters = {
            'fire_count': int(task['fire_count']) + 1,
            'failure_count': int(task['failure_count']) + int(run['status'] in {'failed', 'condition_unmatched'}),
            'last_error': run.get('error'),
        }
        if task['schedule_type'] == 'cron':
            await db.update_trigger_task(
                task['id'], status='scheduled', next_run_at=cls._next_cron_timestamp(task),
                last_finished_at=run['finished_at'], **counters,
            )
        elif task['repeat'] and run['status'] == 'condition_matched':
            await db.update_trigger_task(
                task['id'], status='waiting_delivery', next_run_at=None,
                last_finished_at=run['finished_at'], **counters,
            )
        else:
            await db.update_trigger_task(
                task['id'], status='completed', next_run_at=None,
                last_finished_at=run['finished_at'], **counters,
            )

    @classmethod
    async def _pickup_scan(cls):
        """跨进程对账扫描（cli_relay_ops 回放模式的同款思路）。

        持有调度器的进程是唯一执行者。每个扫描周期把 DB 与调度器对一遍账：
        - DB 活跃、本进程尚未接手的任务 → 激活（CLI 登记的任务在这里被拾取）
        - DB 已取消/完成、调度器里还挂着的 job → 摘除（CLI 里 kill 的场景）

        跳过 running/waiting_delivery：running 说明本进程（或重启前）正在跑，
        waiting_delivery 说明结果还没投递完，两者都轮不到调度器插手。
        """
        if cls._stopping or cls._scheduler is None:
            return
        db = await BotMemoryDB.get_instance()
        for run in await db.list_undelivered_trigger_runs():
            cls._schedule_delivery(run['run_id'], run['task_id'])
        try:
            tasks = await db.list_trigger_tasks(active_only=True)
        except Exception:
            logger.debug('trigger 拾取扫描读取任务失败', exc_info=True)
            return

        active_ids = set()
        for task in tasks:
            active_ids.add(task['id'])

        for job in list(cls._scheduler.get_jobs()):
            job_id = str(getattr(job, 'id', '') or '')
            if not job_id.startswith('self-trigger:'):
                continue
            task_id = job_id[len('self-trigger:'):]
            if task_id not in active_ids:
                cls._remove_scheduler_job(task_id)
                logger.info(f'trigger 任务 {task_id} 已在数据库中失效，移除调度 job')

        scheduled_job_ids = {
            str(getattr(job, 'id', '') or '')
            for job in cls._scheduler.get_jobs()
        }
        for task in tasks:
            if task['status'] in {'running', 'waiting_delivery'}:
                continue
            runtime_task = cls._runtime_tasks.get(task['id'])
            if runtime_task and not runtime_task.done():
                continue
            if f"self-trigger:{task['id']}" in scheduled_job_ids:
                continue
            try:
                logger.info(f'拾取外部进程登记的 trigger 任务 {task["id"]}')
                await cls._activate_task(task, recovery=task['status'] == 'recovering')
            except Exception as exc:
                logger.error(f'拾取 trigger 任务 {task["id"]} 失败: {exc}', exc_info=True)
                with contextlib.suppress(Exception):
                    await db.update_trigger_task(
                        task['id'], status='failed', last_error=str(exc)[:1000],
                        failure_count=int(task['failure_count']) + 1,
                    )

    @classmethod
    async def _activate_task(cls, task: Dict[str, Any], recovery: bool):
        if cls._stopping or task['status'] in {'completed', 'cancelled', 'failed', 'paused'}:
            return
        schedule_type = task['schedule_type']
        now = time.time()
        next_run_at = float(task.get('next_run_at') or now)

        if task.get('repeat') and next_run_at > now:
            cls._add_date_job(task['id'], next_run_at, 'repeat_backoff')
            return

        if schedule_type == 'cron':
            if next_run_at <= now:
                cls._launch_runtime(task['id'], next_run_at, 'cron_misfire')
            cls._add_cron_job(task)
            return

        if schedule_type == 'once' and next_run_at > now:
            cls._add_date_job(task['id'], next_run_at, 'scheduled')
            return

        reason = 'recovery' if recovery else ('overdue' if schedule_type == 'once' else 'immediate')
        scheduled_at = now if recovery or schedule_type == 'immediate' else next_run_at
        cls._launch_runtime(task['id'], scheduled_at, reason)

    @classmethod
    def _add_date_job(cls, task_id: str, scheduled_at: float, reason: str):
        if cls._scheduler is None:
            raise RuntimeError('trigger 调度器尚未初始化')
        cls._scheduler.add_job(
            cls._scheduled_job,
            trigger=DateTrigger(run_date=datetime.fromtimestamp(scheduled_at).astimezone()),
            args=[task_id, scheduled_at, reason],
            id=f'self-trigger:{task_id}',
            replace_existing=True,
            misfire_grace_time=None,
        )

    @classmethod
    def _add_cron_job(cls, task: Dict[str, Any]):
        if cls._scheduler is None:
            raise RuntimeError('trigger 调度器尚未初始化')
        cron_trigger = CronTrigger.from_crontab(
            task['schedule_expr'],
            timezone=ZoneInfo(task['timezone']),
        )
        cls._scheduler.add_job(
            cls._cron_job,
            trigger=cron_trigger,
            args=[task['id']],
            id=f"self-trigger:{task['id']}",
            replace_existing=True,
            coalesce=True,
            max_instances=1,
            misfire_grace_time=None,
        )

    @classmethod
    async def _scheduled_job(cls, task_id: str, scheduled_at: float, reason: str):
        cls._launch_runtime(task_id, scheduled_at, reason)

    @classmethod
    async def _cron_job(cls, task_id: str):
        scheduled_at = float(int(time.time() // 60) * 60)
        cls._launch_runtime(task_id, scheduled_at, 'cron')

    @classmethod
    def _launch_runtime(cls, task_id: str, scheduled_at: float, reason: str):
        if cls._stopping:
            return
        existing = cls._runtime_tasks.get(task_id)
        if existing and not existing.done():
            logger.warning(f'trigger 任务 {task_id} 上一次仍在运行，跳过本次 {reason}')
            return
        runtime_task = asyncio.create_task(cls._execute_task(task_id, scheduled_at, reason))
        cls._runtime_tasks[task_id] = runtime_task

        def cleanup(done_task: asyncio.Task):
            if cls._runtime_tasks.get(task_id) is done_task:
                cls._runtime_tasks.pop(task_id, None)

        runtime_task.add_done_callback(cleanup)

    @classmethod
    async def _execute_task(cls, task_id: str, scheduled_at: float, reason: str):
        task_lock = cls._task_locks.setdefault(task_id, asyncio.Lock())
        async with task_lock:
            db = await BotMemoryDB.get_instance()
            task = await db.get_trigger_task(task_id)
            if task is None:
                return
            prev_status = task['status']
            prev_next_run_at = task.get('next_run_at')
            if reason == 'manual_test':
                if prev_status == 'cancelled':
                    return
            elif prev_status in {'completed', 'cancelled', 'failed', 'paused'}:
                return

            run, created = await db.create_trigger_run(task_id, scheduled_at, reason)
            if not created:
                return
            run_id = run['run_id']
            await db.update_trigger_task(
                task_id, status='running', last_started_at=time.time(), last_error=None,
            )

            command_started_at = time.monotonic()
            try:
                result = await cls._run_trigger_command(task, run_id)
            except asyncio.CancelledError:
                process = cls._processes.get(task_id)
                if process is not None:
                    await terminate_async_process(process)
                await db.finish_trigger_run(
                    run_id, status='interrupted', finished_at=time.time(),
                    delivered_at=time.time(),
                    error='Bot 正在关闭，后台进程已终止' if cls._stopping else '任务已取消',
                )
                latest = await db.get_trigger_task(task_id)
                if latest and latest['status'] not in {'cancelled', 'paused'}:
                    await db.update_trigger_task(task_id, status='recovering')
                raise
            except Exception as exc:
                process = cls._processes.get(task_id)
                if process is not None:
                    await terminate_async_process(process)
                logger.error(f'trigger 任务 {task_id} 执行失败: {exc}', exc_info=True)
                result = {
                    'status': 'failed', 'trigger_reason': 'execution_error',
                    'matched_conditions': [], 'exit_code': -1, 'output': '',
                    'output_path': None, 'error': error_text(redact_sensitive_text(str(exc))),
                }
            finally:
                output_path = cls._process_output_paths.pop(task_id, None)
                output_bytes = 0
                if output_path:
                    with contextlib.suppress(OSError):
                        output_bytes = os.path.getsize(output_path)
                elapsed_seconds = max(0.0, time.monotonic() - command_started_at)
                await memory_maintenance.trim_after_large_command(
                    elapsed_seconds, output_bytes
                )
                cls._processes.pop(task_id, None)

            finished_at = time.time()
            await db.finish_trigger_run(
                run_id,
                finished_at=finished_at,
                status=result['status'],
                trigger_reason=result['trigger_reason'],
                matched_conditions=json.dumps(result['matched_conditions'], ensure_ascii=False),
                exit_code=result['exit_code'],
                output=result['output'],
                output_path=result['output_path'],
                error=result['error'],
            )

            latest = await db.get_trigger_task(task_id)
            if latest is None or latest['status'] == 'cancelled':
                return

            if latest['repeat'] and result['status'] == 'condition_matched':
                result_hash = cls._repeat_result_signature(result)
                duplicate_result = bool(
                    latest.get('last_result_hash') and latest['last_result_hash'] == result_hash
                )
                if duplicate_result:
                    backoff_seconds = cls._next_duplicate_backoff(latest)
                    backoff_until = time.time() + backoff_seconds
                    result['status'] = 'suppressed'
                    result['trigger_reason'] = 'duplicate_suppressed'
                    result['error'] = None
                    await db.finish_trigger_run(
                        run_id,
                        status=result['status'],
                        trigger_reason=result['trigger_reason'],
                        delivered_at=time.time(),
                        error=result['error'],
                    )

                    fire_count = int(latest['fire_count']) + 1
                    duplicate_count = int(latest.get('duplicate_count') or 0) + 1
                    await db.update_trigger_task(
                        task_id,
                        status='pending',
                        next_run_at=backoff_until,
                        backoff_until=backoff_until,
                        backoff_seconds=backoff_seconds,
                        duplicate_count=duplicate_count,
                        last_finished_at=finished_at,
                        fire_count=fire_count,
                        last_error=None,
                    )
                    logger.info(
                        f'repeat 任务 {task_id} 结果与上次相同，静默抑制第 {duplicate_count} 次，'
                        f'{backoff_seconds:g} 秒后重试'
                    )
                    if not cls._stopping:
                        try:
                            cls._add_date_job(task_id, backoff_until, 'repeat_backoff')
                        except Exception as exc:
                            logger.error(f'repeat 任务 {task_id} 安排退避重试失败: {exc}', exc_info=True)
                    return

            fire_count = int(latest['fire_count']) + 1
            failure_count = int(latest['failure_count']) + int(result['status'] in {'failed', 'condition_unmatched'})
            task_status = 'completed'
            next_run_at: Optional[float] = None

            if (reason == 'manual_test' and prev_status == 'paused') or latest['status'] == 'paused':
                task_status = 'paused'
                next_run_at = prev_next_run_at if reason == 'manual_test' else latest.get('next_run_at')
            elif (
                reason == 'manual_test'
                and prev_status == 'scheduled'
                and latest['schedule_type'] == 'once'
                and prev_next_run_at
                and float(prev_next_run_at) > time.time()
            ):
                task_status = 'scheduled'
                next_run_at = float(prev_next_run_at)
            elif latest['schedule_type'] == 'cron':
                task_status = 'scheduled'
                next_run_at = cls._next_cron_timestamp(latest)
            elif latest['repeat'] and result['status'] == 'condition_matched' and not cls._stopping:
                task_status = 'waiting_delivery'

            await db.update_trigger_task(
                task_id,
                status=task_status,
                next_run_at=next_run_at,
                last_finished_at=finished_at,
                fire_count=fire_count,
                failure_count=failure_count,
                last_error=result['error'],
            )
            cls._schedule_delivery(run_id, task_id)

    @classmethod
    def _next_cron_timestamp(cls, task: Dict[str, Any]) -> Optional[float]:
        timezone_value = ZoneInfo(task['timezone'])
        now = datetime.now(timezone_value)
        trigger = CronTrigger.from_crontab(task['schedule_expr'], timezone=timezone_value)
        next_fire = trigger.get_next_fire_time(None, now)
        return next_fire.timestamp() if next_fire else None


# --- ☆ 模型调用逻辑 ☆ ---
