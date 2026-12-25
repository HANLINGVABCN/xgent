"""Actual queue/Agent/trigger flows against mock providers only."""
import asyncio
import json
from pathlib import Path

from tests.native_tool_probe import NativeHarness, call
from xgent_app.child_conversations import poll_conversation_jobs
from xgent_app.conversations import bind_conversation


async def queue_and_callback(bot, root, mode='toolcall', style='nonstream'):
    async with NativeHarness(bot, root, 'openai_compatible', style) as h:
        manager = bot.get_conversations()
        manager.job_admission_enabled = True
        manager.code_root = Path(root)
        queue = bot.get_text_queue()
        await bot.UserDataManager.save_config('agent_call_mode', mode)
        await h.db.record_global_message(1, 1, 'user_text', 'user', 'PARENT_CONTEXT_ONLY')
        command = 'MOCK_CHILD_COMMAND'
        first = ([call(command=command)], '') if mode == 'toolcall' else (
            [], '```run-x\n<<BEGIN_run_child\n' + command + '\n<<END_run_child\n```')
        h.responses = [first, ([], 'CHILD_FINAL_RESULT'), ([], 'PARENT_AFTER_CHILD')]
        task = {'id': 'trg_child', 'chat_id': 1, 'conversation_id': 'global_memory', 'command': 'echo mocked',
                'summary': '核对独立任务', 'schedule_type': 'once', 'timezone': 'UTC',
                'status': 'pending', 'created_at': 1, 'updated_at': 1}
        job = await h.db.submit_conversation_job('global_memory', 'CHILD_CONTEXT_ONLY', request_id='native-child', callback=task)
        await poll_conversation_jobs(vars(bot))
        await queue.poll()
        await asyncio.wait_for(asyncio.gather(*queue._tasks.values()), 45)
        result = await h.db.conversation_job_result(job['id'])
        assert result['status'] == 'completed' and result['reply'] == 'CHILD_FINAL_RESULT', result
        assert h.executed == [command], h.executed
        assert 'PARENT_CONTEXT_ONLY' not in json.dumps(h.requests[0]), h.requests[0]
        assert 'CHILD_CONTEXT_ONLY' in json.dumps(h.requests[0]), h.requests[0]
        assert (await h.db.get_conversation_state())['current_chat_id'] == 'global_memory'
        run, _ = await h.db.create_trigger_run(task['id'], 123, 'process_exit')
        await h.db.finish_trigger_run(run['run_id'], finished_at=124, status='completed', exit_code=0,
                                      output=json.dumps(result, ensure_ascii=False))
        await bot.SelfTriggerManager._deliver_run(run['run_id'])
        await bot.SelfTriggerManager._deliver_run(run['run_id'])
        assert len(h.requests) == 3, h.requests
        parent_request = json.dumps(h.requests[-1])
        assert 'CHILD_FINAL_RESULT' in parent_request and 'PARENT_CONTEXT_ONLY' in parent_request
        if mode == 'toolcall':
            from xgent_app.tool_calls import ALL_TOOLS, TOOLS
            child_tool_names = {t['function']['name'] for t in h.requests[0]['tools']}
            parent_tool_names = {t['function']['name'] for t in h.requests[-1]['tools']}
            assert len(h.requests[0]['tools']) == len(ALL_TOOLS) and 'report_to_parent' in child_tool_names
            assert len(h.requests[-1]['tools']) == len(TOOLS) and 'report_to_parent' not in parent_tool_names
        parent_rows = await h.db.get_display_history(100)
        assert any(row['content'] == 'PARENT_AFTER_CHILD' for row in parent_rows)
        assert not any(row['content'] == 'CHILD_FINAL_RESULT' for row in parent_rows)
        with bind_conversation(await manager.resolve(job['conversation_id'])):
            child_rows = await h.db.get_display_history(100)
            assert any(row['content'] == 'CHILD_FINAL_RESULT' for row in child_rows)
            assert not any(row['content'] == 'PARENT_AFTER_CHILD' for row in child_rows)
        await manager.close()
        return {'isolated': True, 'ordered_tools': True, 'callback_once': True, 'mode': mode, 'style': style}


async def cancel_form_job(bot, root):
    async with NativeHarness(bot, root, 'openai', 'nonstream') as h:
        manager = bot.get_conversations()
        manager.job_admission_enabled = True
        manager.code_root = Path(root)
        queue = bot.get_text_queue()
        h.responses = [([call('ask_user', 'ask-child', questions=[{'label': 'Q1', 'type': 'text', 'prompt': 'Value?'}]),
                         call(cid='after-child-ask', command='MUST_NOT_EXECUTE')], 'FORM_PREVIEW')]
        job = await h.db.submit_conversation_job('global_memory', '需要确认', request_id='form-child')
        await poll_conversation_jobs(vars(bot))
        await queue.poll()
        await asyncio.wait_for(asyncio.gather(*queue._tasks.values()), 45)
        pending = next(iter(bot.PENDING_ASKS.values()))
        result = await h.db.conversation_job_result(job['id'])
        assert result['status'] == 'waiting_form' and not result['complete'], result
        await h.db.cancel_conversation_job(job['id'])
        with bind_conversation(await manager.resolve(job['conversation_id'])):
            pending.ensure_entry('0')['custom'] = 'CONFIRMED'
            await bot.resume_from_ask(pending.ask_id)
        assert h.executed == [], h.executed
        assert len(h.requests) == 1, h.requests
        assert bot.PENDING_ASKS.get(pending.ask_id) is None
        assert pending.status == 'cancelled'
        await manager.close()
        return {'waiting_not_done': True, 'cancel_prevents_resume': True, 'no_extra_model': True}


async def delete_running_tree(bot, root):
    from unittest.mock import patch
    async with NativeHarness(bot, root, 'openai', 'nonstream') as h:
        manager = bot.get_conversations()
        manager.job_admission_enabled = True
        manager.code_root = Path(root)
        manager.maintenance = bot._conversation_maintenance
        queue = bot.get_text_queue()
        entered = asyncio.Event()
        async def slow_command(command, stop_event=None):
            entered.set()
            await stop_event.wait()
            return {'success': False, 'stopped': True, 'return_code': -1, 'output': 'STOPPED_ACTUAL_RUN'}
        h.responses = [([call(command='mocked-running-only')], ''), ([], 'MUST_NOT_GENERATE')]
        task = {'id': 'trg_deleted_child', 'chat_id': 1, 'conversation_id': 'global_memory', 'command': 'echo mocked',
                'summary': '删除中的助手', 'schedule_type': 'once', 'timezone': 'UTC',
                'status': 'pending', 'created_at': 1, 'updated_at': 1}
        job = await h.db.submit_conversation_job('global_memory', '运行中的任务', request_id='deleted-running', callback=task)
        grandchild = (await h.db.create_child_conversation(job['conversation_id'], '更下层'))['conversation_id']
        other = (await h.db.manage_conversation('create', name='保留的对话', select=False))['conversation_id']
        late, _ = await h.db.create_trigger_run(task['id'], 456, 'process_exit')
        with patch.object(bot.AgentExecutor, 'run_command', slow_command):
            await poll_conversation_jobs(vars(bot))
            await queue.poll()
            await asyncio.wait_for(entered.wait(), 45)
            result = await bot.delete_conversation('global_memory')
            assert set(result['deleted_conversation_ids']) == {'global_memory', job['conversation_id'], grandchild}
            async def drained():
                while await h.db.get_session('global_memory'):
                    await manager.poll_once()
                    await asyncio.sleep(.05)
            await asyncio.wait_for(drained(), 45)
        assert await h.db.get_session(job['conversation_id']) is None
        assert await h.db.get_session(grandchild) is None
        assert await h.db.get_session(other) is not None
        await bot.SelfTriggerManager._deliver_run(late['run_id'])
        assert len(h.requests) == 1, h.requests
        assert await h.db.get_trigger_task(task['id']) is None
        assert (await h.db.get_conversation_state())['current_chat_id'] == other
        await manager.close()
        return {'cascade': True, 'running_stopped': True, 'late_ignored': True, 'other_survives': True}


async def finish_without_prose(bot, root):
    async with NativeHarness(bot, root, 'openai', 'nonstream') as h:
        manager = bot.get_conversations()
        manager.job_admission_enabled = True
        manager.code_root = Path(root)
        queue = bot.get_text_queue()
        h.responses = [([call(command='mocked-only'),
                         call('finish_task', 'finish-child', message='结果在工具输出中')], '')]
        job = await h.db.submit_conversation_job('global_memory', '检查后直接结束', request_id='finish-only')
        await poll_conversation_jobs(vars(bot))
        await queue.poll()
        await asyncio.wait_for(asyncio.gather(*queue._tasks.values()), 45)
        result = await h.db.conversation_job_result(job['id'])
        assert result['status'] == 'completed' and result['ok'], result
        assert any('ACTUAL_RESULT' in item['text'] for item in result['tool_results']), result
        assert len(h.requests) == 1 and h.executed == ['mocked-only']
        await manager.close()
        return {'completed': True, 'real_tool_result': True, 'no_extra_generation': True}


async def active_report_short_circuit(bot, root):
    """Verify child calling report_to_parent(stage='final') finishes immediately without extra LLM turn."""
    async with NativeHarness(bot, root, 'openai_compatible', 'nonstream') as h:
        manager = bot.get_conversations()
        manager.job_admission_enabled = True
        manager.code_root = Path(root)
        queue = bot.get_text_queue()
        await bot.UserDataManager.save_config('agent_call_mode', 'toolcall')
        h.responses = [
            ([call('report_to_parent', 'rep-final', stage='final', status='completed',
                   summary='主动报告已提交', details='内存可用 2.1 GiB', artifacts=['/tmp/mem.log'])], ''),
            ([], 'PARENT_RECEIVED_FORMAL_REPORT'),
        ]
        task = {'id': 'trg_active_rep', 'chat_id': 1, 'conversation_id': 'global_memory', 'command': 'echo mocked',
                'summary': '主动报告测试', 'schedule_type': 'once', 'timezone': 'UTC',
                'status': 'pending', 'created_at': 1, 'updated_at': 1}
        job = await h.db.submit_conversation_job(
            'global_memory', '检查并主动报告', request_id='active-rep-job', callback=task, require_report=True,
        )
        await poll_conversation_jobs(vars(bot))
        await queue.poll()
        await asyncio.wait_for(asyncio.gather(*queue._tasks.values()), 45)
        result = await h.db.conversation_job_result(job['id'])
        assert result['status'] == 'completed' and result['ok'] and result['report_protocol'] == 'tool', result
        assert len(h.requests) == 1, f'Expected 1 child LLM round (short-circuit), got {len(h.requests)}'
        run, _ = await h.db.create_trigger_run(task['id'], 789, 'process_exit')
        await h.db.finish_trigger_run(run['run_id'], finished_at=790, status='completed', exit_code=0,
                                      output=json.dumps(result, ensure_ascii=False))
        await bot.SelfTriggerManager._deliver_run(run['run_id'])
        assert len(h.requests) == 2
        parent_req = json.dumps(h.requests[-1], ensure_ascii=False)
        assert '主动报告已提交' in parent_req and '/tmp/mem.log' in parent_req
        await manager.close()
        return {'short_circuit': True, 'formal_delivered': True}


async def delete_subagent_inside_own_callback(bot, root):
    """Deleting a finished child during its own callback delivery must NOT cancel the parent turn."""
    async with NativeHarness(bot, root, 'openai_compatible', 'nonstream') as h:
        manager = bot.get_conversations()
        manager.job_admission_enabled = True
        manager.code_root = Path(root)
        manager.maintenance = bot._conversation_maintenance
        queue = bot.get_text_queue()
        await bot.UserDataManager.save_config('agent_call_mode', 'toolcall')

        # 1. Child finishes via report_to_parent; 2. Callback wakes parent -> Round 1 deletes all completed children -> Round 2 replies cleanly!
        h.responses = [
            ([call('report_to_parent', 'rep-child-1', stage='final', status='completed',
                   summary='子任务1完成')], ''),
            ([call('delete_subagent', 'del-all-1', completed_only=True)], ''),
            ([], 'PARENT_SURVIVED_SELF_DELETE'),
        ]
        task = {'id': 'trg_self_del', 'chat_id': 1, 'conversation_id': 'global_memory', 'command': 'echo mocked',
                'summary': '自删回归测试', 'schedule_type': 'once', 'timezone': 'UTC',
                'status': 'pending', 'created_at': 1, 'updated_at': 1}
        job1 = await h.db.submit_conversation_job(
            'global_memory', '子任务1', request_id='self-del-job-1', name='child_one', callback=task, require_report=True,
        )
        # Also create a second idle child so bulk delete must clean BOTH without getting killed on the first!
        child2 = (await h.db.create_child_conversation('global_memory', 'child_two'))['conversation_id']
        await poll_conversation_jobs(vars(bot))
        await queue.poll()
        await asyncio.wait_for(asyncio.gather(*queue._tasks.values()), 45)
        result = await h.db.conversation_job_result(job1['id'])
        assert result['status'] == 'completed' and result['ok'], result

        run, _ = await h.db.create_trigger_run(task['id'], 900, 'process_exit')
        await h.db.finish_trigger_run(run['run_id'], finished_at=901, status='completed', exit_code=0,
                                      output=json.dumps(result, ensure_ascii=False))
        # Deliver via _schedule_delivery so _delivery_tasks_by_task[task['id']] is actively populated just like production!
        bot.SelfTriggerManager._stopping = False
        bot.SelfTriggerManager._schedule_delivery(run['run_id'], task['id'])
        delivery_tasks = list(bot.SelfTriggerManager._delivery_tasks_by_task.get(task['id'], set()))
        assert len(delivery_tasks) == 1
        await asyncio.wait_for(delivery_tasks[0], 45)

        parent_rows = await h.db.get_display_history(100)
        assert any(row['content'] == 'PARENT_SURVIVED_SELF_DELETE' for row in parent_rows), parent_rows
        assert await h.db.get_session(job1['conversation_id']) is None
        assert await h.db.get_session(child2) is None
        await manager.close()
        return {'survived': True, 'both_deleted': True}
