"""后台触发任务定义解析、校验、登记与展示摘要 Mixin。

从 `xgent_app/sections/shell_triggers.py` 拆出，由 `SelfTriggerManager` 继承并通过 `cls._ns`
访问共享 section 命名空间符号。
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import re
import time
import uuid
from datetime import datetime, timedelta
from typing import Any, Dict, Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml
from apscheduler.triggers.cron import CronTrigger

from xgent_app.trigger_expr import TriggerConditionExpression

_fallback_logger = logging.getLogger(__name__)


class SelfTriggerDefinitionMixin:
    """YAML / CLI 触发器定义解析、参数校验、登记与摘要格式化。"""

    @staticmethod
    def _compact_task_summary(value: Any, max_chars: int = 600) -> str:
        text = str(value or '').strip()
        if not text:
            return ''
        text = re.sub(r'```.*?```', ' ', text, flags=re.S)
        text = re.sub(r'\s+', ' ', text).strip()
        if len(text) <= max_chars:
            return text
        return text[:max_chars - 1].rstrip() + '…'

    @classmethod
    def _build_task_summary(cls, task: Dict[str, Any]) -> str:
        stored_summary = cls._compact_task_summary(task.get('summary'))
        if stored_summary:
            return stored_summary

        for source in (task.get('origin_assistant_text'), task.get('origin_user_text')):
            source_text = str(source or '')
            match = re.search(
                r'(?im)^\s*(?:任务概述|任务说明)\s*[:：]\s*(.+?)\s*$',
                source_text,
            )
            if match:
                summary = cls._compact_task_summary(match.group(1))
                if summary:
                    return summary

        original_request = cls._compact_task_summary(task.get('origin_user_text'))
        if original_request:
            return original_request

        command = cls._compact_task_summary(task.get('command'))
        if command:
            return f'执行后台命令：{command}'
        return '未记录任务说明'

    @staticmethod
    def _repeat_result_signature(run: Dict[str, Any]) -> str:
        matched_conditions = run.get('matched_conditions') or []
        if isinstance(matched_conditions, str):
            with contextlib.suppress(Exception):
                matched_conditions = json.loads(matched_conditions)
        payload = {
            'status': run.get('status'),
            'trigger_reason': run.get('trigger_reason'),
            'matched_conditions': matched_conditions,
            'exit_code': run.get('exit_code'),
            'output': str(run.get('output') or '').strip(),
        }
        encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode('utf-8')
        return hashlib.sha256(encoded).hexdigest()

    @classmethod
    def _next_duplicate_backoff(cls, task: Dict[str, Any]) -> float:
        current = float(task.get('backoff_seconds') or 0)
        if current <= 0:
            return cls.REPEAT_DUPLICATE_BACKOFF_BASE_SECONDS
        return min(cls.REPEAT_DUPLICATE_BACKOFF_MAX_SECONDS, current * 2)

    @classmethod
    async def _new_task_id(cls) -> str:
        BotMemoryDB = cls._ns['BotMemoryDB']
        db = await BotMemoryDB.get_instance()
        while True:
            task_id = f"trg_{uuid.uuid4().hex[:6]}"
            if await db.get_trigger_task(task_id) is None:
                return task_id

    @classmethod
    def _parse_definition(cls, body: str) -> Dict[str, Any]:
        """解析 YAML 格式的 trigger 定义。

        YAML 格式示例：
            task: 监控日志错误
            schedule:
              after: 30s
              timezone: Asia/Shanghai
            condition:
              when: READY
              repeat: true
            command: |
              tail -f /var/log/app.log
        """
        body = (body or '').strip()
        if not body:
            raise ValueError('trigger 定义不能为空')

        # 解析 YAML
        try:
            config = yaml.safe_load(body)
        except yaml.YAMLError as e:
            raise ValueError(
                f'trigger 定义 YAML 格式错误: {str(e)}。'
                '常见原因：缩进要用 2 空格；或改用扁平写法（顶层直接写 after: 30s / when: READY，无需嵌套 schedule/condition）'
            ) from e

        if not isinstance(config, dict):
            raise ValueError('trigger 定义必须是 YAML 对象（键值对），不能是列表或纯文本')

        # 兼容扁平写法：顶层直接写 after/at/cron/timezone 归一进 schedule，
        # when/repeat 归一进 condition，免去嵌套缩进的手写摩擦。嵌套写法仍优先：
        # 若已显式给了 schedule/condition 对象，则忽略同名顶层键，不覆盖。
        flat_schedule = {
            key: config[key]
            for key in ('after', 'at', 'cron', 'timezone')
            if key in config
        }
        if flat_schedule and not config.get('schedule'):
            config['schedule'] = flat_schedule
        flat_condition = {
            key: config[key]
            for key in ('when', 'repeat')
            if key in config
        }
        if flat_condition and not config.get('condition'):
            config['condition'] = flat_condition

        return cls._compute_definition(config)

    @classmethod
    def _compute_definition(cls, config: Dict[str, Any]) -> Dict[str, Any]:
        """校验已归一的 config（含嵌套 schedule/condition）并算出调度/条件字段。

        _parse_definition（YAML 入口）与 register_from_fields（CLI 入口）都汇聚到
        这里，保证两条输入路径的校验与计算完全一致、不分叉。
        """
        logger = cls._ns.get('logger', _fallback_logger)
        AgentCommandBlacklist = cls._ns['AgentCommandBlacklist']

        # 必填字段：task 和 command
        task_summary = config.get('task', '').strip()
        if not task_summary:
            raise ValueError('trigger 定义缺少必填字段 "task"（任务概述）')
        if len(task_summary) > 600:
            raise ValueError(f'task 字段不能超过 600 字符，当前 {len(task_summary)} 字符')

        command = config.get('command', '').strip()
        if not command:
            raise ValueError('trigger 定义缺少必填字段 "command"（要执行的 Shell 命令）')

        # 解析 schedule（可选）
        schedule = config.get('schedule', {})
        if schedule and not isinstance(schedule, dict):
            raise ValueError('schedule 字段必须是对象，例如 {after: 30s}')

        timezone_name = schedule.get('timezone', cls.DEFAULT_TIMEZONE) if schedule else cls.DEFAULT_TIMEZONE
        try:
            timezone_value = ZoneInfo(timezone_name)
        except ZoneInfoNotFoundError as exc:
            raise ValueError(f'未知时区: {timezone_name}') from exc

        now = datetime.now(timezone_value)
        schedule_type = 'immediate'
        schedule_expr: Optional[str] = None
        next_run_at = now.timestamp()

        if schedule:
            schedule_keys = [k for k in ('after', 'at', 'cron') if k in schedule]
            if len(schedule_keys) > 1:
                raise ValueError(f'schedule 中只能使用一个时间字段（after/at/cron），当前有: {", ".join(schedule_keys)}')

            if 'after' in schedule:
                after_value = str(schedule['after']).strip()
                duration_match = re.fullmatch(r'(\d+(?:\.\d+)?)\s*([smhdw])', after_value, re.I)
                if not duration_match:
                    raise ValueError(f'schedule.after 格式错误，应为 30s/15m/2h/1d/1w，当前: {after_value}')
                duration_value = float(duration_match.group(1))
                unit = duration_match.group(2).lower()
                seconds = duration_value * {'s': 1, 'm': 60, 'h': 3600, 'd': 86400, 'w': 604800}[unit]
                if seconds <= 0:
                    raise ValueError('schedule.after 必须大于 0')
                schedule_type = 'once'
                schedule_expr = after_value
                next_run_at = (now + timedelta(seconds=seconds)).timestamp()

            elif 'at' in schedule:
                at_value = str(schedule['at']).strip()
                try:
                    run_at = datetime.fromisoformat(at_value)
                except ValueError as exc:
                    raise ValueError(f'schedule.at 格式错误，应为 YYYY-MM-DD HH:MM[:SS]，当前: {at_value}') from exc
                if run_at.tzinfo is None:
                    run_at = run_at.replace(tzinfo=timezone_value)
                else:
                    run_at = run_at.astimezone(timezone_value)
                schedule_type = 'once'
                schedule_expr = at_value
                next_run_at = run_at.timestamp()

            elif 'cron' in schedule:
                cron_value = str(schedule['cron']).strip()
                try:
                    cron_trigger = CronTrigger.from_crontab(cron_value, timezone=timezone_value)
                    next_fire = cron_trigger.get_next_fire_time(None, now)
                except Exception as exc:
                    raise ValueError(f'schedule.cron 格式错误: {cron_value}') from exc
                if next_fire is None:
                    raise ValueError(f'cron 表达式没有可执行的未来时间: {cron_value}')
                schedule_type = 'cron'
                schedule_expr = cron_value
                next_run_at = next_fire.timestamp()

        # 解析 condition（可选）
        condition_config = config.get('condition', {})
        if condition_config and not isinstance(condition_config, dict):
            raise ValueError('condition 字段必须是对象，例如 {when: "READY", repeat: true}')

        condition_expr = None
        repeat = False
        if condition_config:
            when_value = condition_config.get('when')
            if when_value:
                condition_expr = str(when_value).strip()
                if not condition_expr:
                    raise ValueError('condition.when 不能为空字符串')
                # 验证条件表达式语法
                try:
                    TriggerConditionExpression(condition_expr)
                except Exception as e:
                    raise ValueError(f'condition.when 语法错误: {e}') from e

            repeat_value = condition_config.get('repeat')
            if repeat_value is not None:
                if isinstance(repeat_value, bool):
                    repeat = repeat_value
                elif isinstance(repeat_value, str):
                    repeat_lower = repeat_value.lower()
                    if repeat_lower in {'true', 'yes', '1'}:
                        repeat = True
                    elif repeat_lower in {'false', 'no', '0'}:
                        repeat = False
                    else:
                        raise ValueError(f'condition.repeat 只能是 true/false，当前: {repeat_value}')
                else:
                    raise ValueError(f'condition.repeat 只能是布尔值（true/false），当前类型: {type(repeat_value).__name__}')

        # 验证组合约束
        if repeat and not condition_expr:
            raise ValueError('condition.repeat 为 true 时必须同时设置 condition.when')

        # 检查命令黑名单
        blocked, pattern = AgentCommandBlacklist.check(command)
        if blocked:
            logger.warning(f"trigger 命令被黑名单拦截，命中规则: {pattern} | 命令: {command[:200]}")
            raise ValueError(cls._ns['BLACKLIST_BLOCKED_NOTICE'])

        return {
            'command': command,
            'summary': task_summary,
            'schedule_type': schedule_type,
            'schedule_expr': schedule_expr,
            'timezone': timezone_name,
            'next_run_at': next_run_at,
            'condition_expr': condition_expr,
            'repeat': repeat,
        }

    @classmethod
    async def register(
        cls,
        body: str,
        bot: Any,
        chat_id: int,
        conversation_id: str,
        origin_user_text: str,
        origin_assistant_text: str,
    ) -> str:
        """注册一个新的 trigger 任务。"""
        BotMemoryDB = cls._ns['BotMemoryDB']
        get_conversations = cls._ns['get_conversations']
        definition = cls._parse_definition(body)
        task_id = await cls._new_task_id()
        now = time.time()
        task = {
            'id': task_id,
            'chat_id': chat_id,
            'conversation_id': conversation_id,
            **definition,
            'status': 'scheduled' if definition['schedule_type'] in {'once', 'cron'} else 'pending',
            'origin_user_text': origin_user_text,
            'origin_assistant_text': origin_assistant_text,
            'created_at': now,
            'updated_at': now,
        }
        db = await BotMemoryDB.get_instance()
        await get_conversations().resolve(conversation_id, allow_archived=True)
        await db.create_trigger_task(task)

        # 归属判断：只有持有自持调度器的进程（服务端：PTB / 纯 Web）才激活
        # 任务。CLI 是独立进程、没有调度器，这里只落库登记——服务端的拾取
        # 扫描（_pickup_scan）会在一个扫描周期内接手执行。若在这里激活，
        # 定时任务直接 RuntimeError，条件任务更阴险：命令会真的在 CLI 进程
        # 里跑，但结果投递拿不到 bot，静默烂在"未投递"状态。
        if cls._scheduler is None:
            schedule_text = cls._format_schedule(task)
            condition_text = f"，条件: {definition['condition_expr']}" if definition.get('condition_expr') else ''
            repeat_text = '，条件命中后自动重启监控' if definition.get('repeat') else ''
            return (
                f"✅ 已登记触发任务 {task_id}\n"
                f"📝 任务: {definition['summary']}\n"
                f"⏰ 计划: {schedule_text}{condition_text}{repeat_text}\n"
                f"🖥️ 由 CLI 进程登记，服务端将在 {int(cls.PICKUP_SCAN_SECONDS)} 秒内接管执行"
            )

        if cls._application is None:
            cls._application = getattr(bot, '_application', None)
        await cls._activate_task(task, recovery=False)

        schedule_text = cls._format_schedule(task)
        condition_text = f"，条件: {definition['condition_expr']}" if definition.get('condition_expr') else ''
        repeat_text = '，条件命中后自动重启监控' if definition.get('repeat') else ''
        return (
            f"✅ 已创建触发任务 {task_id}\n"
            f"📝 任务: {definition['summary']}\n"
            f"⏰ 计划: {schedule_text}{condition_text}{repeat_text}"
        )

    @classmethod
    async def register_from_fields(
        cls,
        *,
        command: str,
        chat_id: int,
        conversation_id: str,
        task: Optional[str] = None,
        after: Optional[str] = None,
        at: Optional[str] = None,
        cron: Optional[str] = None,
        when: Optional[str] = None,
        repeat: bool = False,
        timezone: Optional[str] = None,
        origin_user_text: str = '',
        origin_assistant_text: str = '',
    ) -> str:
        """CLI 入口：从结构化字段登记任务，零 YAML 往返。

        把 flag 组装成 _compute_definition 认识的 config（含嵌套 schedule/condition），
        复用同一套校验与落库逻辑。schedule 字段互斥由 _compute_definition 校验。
        """
        BotMemoryDB = cls._ns['BotMemoryDB']
        get_conversations = cls._ns['get_conversations']
        config: Dict[str, Any] = {
            'task': (task or '').strip() or (command.strip()[:80] if command else ''),
            'command': command,
        }
        schedule: Dict[str, Any] = {}
        if after is not None:
            schedule['after'] = after
        if at is not None:
            schedule['at'] = at
        if cron is not None:
            schedule['cron'] = cron
        if timezone is not None:
            schedule['timezone'] = timezone
        if schedule:
            config['schedule'] = schedule
        condition: Dict[str, Any] = {}
        if when is not None:
            condition['when'] = when
        if repeat:
            condition['repeat'] = True
        if condition:
            config['condition'] = condition

        definition = cls._compute_definition(config)
        task_id = await cls._new_task_id()
        now = time.time()
        task_row = {
            'id': task_id,
            'chat_id': chat_id,
            'conversation_id': conversation_id,
            **definition,
            'status': 'scheduled' if definition['schedule_type'] in {'once', 'cron'} else 'pending',
            'origin_user_text': origin_user_text,
            'origin_assistant_text': origin_assistant_text,
            'created_at': now,
            'updated_at': now,
        }
        db = await BotMemoryDB.get_instance()
        await get_conversations().resolve(conversation_id, allow_archived=True)
        await db.create_trigger_task(task_row)

        schedule_text = cls._format_schedule(task_row)
        condition_text = f"，条件: {definition['condition_expr']}" if definition.get('condition_expr') else ''
        repeat_text = '，条件命中后自动重启监控' if definition.get('repeat') else ''
        # CLI 是无调度器进程：只落库，服务端 _pickup_scan 接管执行。
        if cls._scheduler is None:
            return (
                f"✅ 已登记触发任务 {task_id}\n"
                f"📝 任务: {definition['summary']}\n"
                f"⏰ 计划: {schedule_text}{condition_text}{repeat_text}\n"
                f"🖥️ 服务端将在 {int(cls.PICKUP_SCAN_SECONDS)} 秒内接管执行"
            )
        await cls._activate_task(task_row, recovery=False)
        return (
            f"✅ 已创建触发任务 {task_id}\n"
            f"📝 任务: {definition['summary']}\n"
            f"⏰ 计划: {schedule_text}{condition_text}{repeat_text}"
        )
