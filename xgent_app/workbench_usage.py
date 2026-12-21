"""Token usage analytics, pricing, CSV export, and conversation telemetry mixin for Workbench."""
from __future__ import annotations

import csv
import io
import json
import math
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from xgent_app.conversations import current_scope

from .workbench_common import WorkbenchError


class WorkbenchUsageMixin:
    async def usage(self, data):
        start, end = await self.usage_range(data)
        db = await self.db(); conn = await db._get_conn()
        pricing = await self.usage_pricing(start, end)
        models, prices, merge, clusters, auto = pricing
        selected = str(data.get('model') or '')
        conditions, params = ['ts>=?', 'ts<=?'], [start,end]
        if selected: conditions.append('model=?'); params.append(selected)
        zone = ZoneInfo(self.ns['SelfTriggerManager'].DEFAULT_TIMEZONE)
        monthly = end-start > 366*86400
        await conn.create_function('wb_day', 1, lambda ts: datetime.fromtimestamp(ts,zone).strftime('%Y-%m' if monthly else '%Y-%m-%d'))
        sql = ('SELECT model,wb_day(ts) day,count(*) count,sum(input_tokens) input, '
               'sum(output_tokens) output,sum(cached_tokens) cached,sum(reasoning_tokens) reasoning, '
               'sum(total_tokens) total FROM token_usage_stats WHERE ' + ' AND '.join(conditions) + ' GROUP BY model,wb_day(ts)')
        cur = await conn.execute(sql, params)
        grouped = [dict(r) for r in await cur.fetchall()]; await cur.close()
        keys = ('count','input','output','cached','reasoning','total')
        grand = {k:0 for k in keys}
        per_model, days = {}, {}
        missing = set()
        for row in grouped:
            model = self.ns['_resolve_name'](row['model'],merge,clusters,auto)
            price = self.ns['_model_price'](model,prices) if model in prices or 'default' in prices else None
            pm = per_model.setdefault(model, {'model':model, **{k:0 for k in keys}, 'cost':0.0,'cache_saved':0.0,'price':price,'members':[]})
            if row['model'] not in pm['members']: pm['members'].append(row['model'])
            day = days.setdefault(row['day'], {'day':row['day'], **{k:0 for k in keys},'cost':0.0})
            for key in keys:
                value = int(row[key] or 0);pm[key]+=value;grand[key]+=value;day[key]+=value
            if price is None:
                missing.add(model);pm['cost']=pm['cache_saved']=day['cost']=None
            else:
                cost = self.ns['_compute_cost'](row,price)
                pm['cost'] += cost
                pm['cache_saved'] += int(row['cached'] or 0)/1e6*max(0,price['input']-price['cached'])
                if day['cost'] is not None: day['cost'] += cost
        grand['cost'] = None if missing else sum(m['cost'] for m in per_model.values())
        grand['known_cost'] = sum(m['cost'] or 0 for m in per_model.values())
        grand['cache_saved'] = None if missing else sum(m['cache_saved'] for m in per_model.values())
        grand['average_cost'] = None if grand['cost'] is None else grand['cost']/grand['count'] if grand['count'] else 0
        for model in per_model.values():
            model['share'] = model['total']/grand['total'] if grand['total'] else 0
            model['average_cost'] = None if model['cost'] is None else model['cost']/model['count'] if model['count'] else 0
        details = await self.usage_records({'start':start,'end':end,'model':selected}, pricing=pricing)
        records = [{**r,'input':r['input_tokens'],'output':r['output_tokens'],'cached':r['cached_tokens'],
                    'reasoning':r['reasoning_tokens'],'total':r['total_tokens']} for r in details['items']]
        return {'summary':grand,'models':models,'per_model':sorted(per_model.values(),key=lambda m:m['total'],reverse=True),
                'days':sorted(days.values(),key=lambda r:r['day']), 'bucket':'month' if monthly else 'day',
                'missing_prices':sorted(missing),'records':records,'records_limit':50,
                'next_records_cursor':details['next_cursor'],'start':start,'end':end,
                'auto_merge':auto, 'timezone':self.ns['SelfTriggerManager'].DEFAULT_TIMEZONE}

    async def usage_pricing(self, start, end):
        db = await self.db(); conn = await db._get_conn()
        cur = await conn.execute('SELECT DISTINCT model FROM token_usage_stats WHERE ts>=? AND ts<=?', (start,end))
        models = sorted(row['model'] for row in await cur.fetchall()); await cur.close()
        for key in ('model_price_table','model_merge_map','stats_auto_merge'):
            self.ns['UserDataManager'].set(key, await db.get_config_fresh(key,self.ns['UserDataManager'].get(key)))
        prices = self.ns['_get_price_table'](); merge = self.ns['_get_merge_map']()
        auto = self.ns['UserDataManager'].get('stats_auto_merge',True)
        return models, prices, merge, self.ns['_build_clusters'](models) if auto else {}, auto

    async def usage_records(self, data, *, pricing=None):
        start, end = await self.usage_range(data)
        db = await self.db(); conn = await db._get_conn()
        conditions = ['ts>=?', 'ts<=?']; params = [start,end]
        if data.get('model'): conditions.append('model=?'); params.append(str(data['model']))
        if data.get('before'):
            try:
                cursor = json.loads(data['before'])
                if (not isinstance(cursor,list) or len(cursor)!=2 or type(cursor[1]) is not int
                        or not math.isfinite(float(cursor[0]))): raise ValueError()
            except (ValueError,TypeError,OverflowError): raise WorkbenchError('无效用量游标') from None
            conditions.append('(ts,id)<(?,?)'); params.extend(cursor)
        cur = await conn.execute('SELECT * FROM token_usage_stats WHERE '+ ' AND '.join(conditions) + ' ORDER BY ts DESC,id DESC LIMIT 51', params)
        rows = [dict(r) for r in await cur.fetchall()]; await cur.close()
        _, prices, merge, clusters, auto = pricing or await self.usage_pricing(start,end)
        for row in rows:
            model = self.ns['_resolve_name'](row['model'],merge,clusters,auto)
            row['display_model'] = model
            rec = {'input':row['input_tokens'],'output':row['output_tokens'],'cached':row['cached_tokens']}
            row['cost'] = self.ns['_compute_cost'](rec,self.ns['_model_price'](model,prices)) if model in prices or 'default' in prices else None
        return {'items':rows[:50], 'next_cursor':json.dumps([rows[49]['ts'],rows[49]['id']]) if len(rows)>50 else None}

    async def export_usage_csv(self, data):
        from .conversation_export import ConversationDownload

        start, end = await self.usage_range(data)
        zone = ZoneInfo(self.ns['SelfTriggerManager'].DEFAULT_TIMEZONE)
        db = await self.db()
        conn = await db._get_conn()
        conditions = ['ts>=?', 'ts<=?']
        params = [start, end]
        if data.get('model'):
            conditions.append('model=?')
            params.append(str(data['model']))
        cur = await conn.execute(
            'SELECT * FROM token_usage_stats WHERE ' + ' AND '.join(conditions) + ' ORDER BY ts DESC, id DESC LIMIT 100000',
            params,
        )
        rows = [dict(r) for r in await cur.fetchall()]
        await cur.close()
        _, prices, merge, clusters, auto = await self.usage_pricing(start, end)

        buf = io.StringIO(newline='')
        writer = csv.writer(buf)
        writer.writerow(['时间', '原始模型', '合并模型', '输入Token', '输出Token', '缓存Token', '思考Token', '总计Token', '预估费用(USD)'])
        totals = {'input': 0, 'output': 0, 'cached': 0, 'reasoning': 0, 'total': 0}
        total_cost = 0.0
        any_missing_price = False
        for row in rows:
            ts_text = datetime.fromtimestamp(float(row['ts']), tz=zone).strftime('%Y-%m-%d %H:%M:%S')
            raw_model = str(row.get('model') or '')
            display_model = self.ns['_resolve_name'](raw_model, merge, clusters, auto)
            inp = int(row.get('input_tokens') or 0)
            out = int(row.get('output_tokens') or 0)
            cached = int(row.get('cached_tokens') or 0)
            reasoning = int(row.get('reasoning_tokens') or 0)
            tot = int(row.get('total_tokens') or 0)
            totals['input'] += inp
            totals['output'] += out
            totals['cached'] += cached
            totals['reasoning'] += reasoning
            totals['total'] += tot
            rec = {'input': inp, 'output': out, 'cached': cached}
            if display_model in prices or 'default' in prices:
                cost = float(self.ns['_compute_cost'](rec, self.ns['_model_price'](display_model, prices)))
                total_cost += cost
                cost_str = f'{cost:.6f}'
            else:
                any_missing_price = True
                cost_str = ''
            writer.writerow([ts_text, raw_model, display_model, inp, out, cached, reasoning, tot, cost_str])
        writer.writerow([
            f'合计（{len(rows)} 次调用）', '', '',
            totals['input'], totals['output'], totals['cached'], totals['reasoning'], totals['total'],
            '' if any_missing_price else f'{total_cost:.6f}',
        ])
        start_tag = datetime.fromtimestamp(start, tz=zone).strftime('%Y%m%d')
        end_tag = datetime.fromtimestamp(end, tz=zone).strftime('%Y%m%d')
        filename = f'xgent-usage-{start_tag}_{end_tag}.csv'
        return ConversationDownload(
            filename=filename,
            mime_type='text/csv; charset=utf-8',
            content=b'\xef\xbb\xbf' + buf.getvalue().encode('utf-8'),
        )

    async def usage_range(self, data):
        zone = ZoneInfo(self.ns['SelfTriggerManager'].DEFAULT_TIMEZONE)
        now = time.time(); period = str(data.get('range') or '')
        try:
            if period == 'all':
                db = await self.db(); conn = await db._get_conn()
                cur = await conn.execute('SELECT MIN(ts),MAX(ts) FROM token_usage_stats')
                first,last = await cur.fetchone(); await cur.close()
                return float(first if first is not None else now), max(now,float(last or now))
            if period == 'today':
                now_dt = datetime.fromtimestamp(now, tz=zone)
                start_day = now_dt.replace(hour=0, minute=0, second=0, microsecond=0)
                return start_day.timestamp(), now
            if period in ('7','30','90'):
                return now-int(period)*86400,now
            if period == 'custom':
                start_day = datetime.strptime(str(data.get('start_date') or ''),'%Y-%m-%d').replace(tzinfo=zone)
                end_day = datetime.strptime(str(data.get('end_date') or ''),'%Y-%m-%d').replace(tzinfo=zone)
                start,end = start_day.timestamp(),(end_day+timedelta(days=1)).timestamp()-0.000001
            elif period:
                raise ValueError()
            else:
                end = float(data['end']) if data.get('end') not in (None,'') else now
                start = float(data['start']) if data.get('start') not in (None,'') else end-7*86400
            if not all(math.isfinite(x) for x in (start,end)) or start<0 or start>end:
                raise ValueError()
        except (ValueError,TypeError,OverflowError):
            raise WorkbenchError('请选择有效的起止日期，开始日期不能晚于结束日期') from None
        return start,end

    # --- 单会话累计 Token 遥测 ---
    async def conversation_usage(self, data):
        cid = current_scope().conversation_id
        db = await self.db()
        conn = await db._get_conn()
        cur = await conn.execute(
            '''
            SELECT t.model, COUNT(*) AS calls,
                   COALESCE(SUM(t.input_tokens), 0) AS input,
                   COALESCE(SUM(t.output_tokens), 0) AS output,
                   COALESCE(SUM(t.cached_tokens), 0) AS cached,
                   COALESCE(SUM(t.reasoning_tokens), 0) AS reasoning,
                   COALESCE(SUM(t.total_tokens), 0) AS total
            FROM token_usage_stats t
            JOIN global_messages m ON m.id = t.source_rowid
            WHERE m.session_id = ? AND m.withdrawn = 0
            GROUP BY t.model
            ''',
            (cid,),
        )
        rows = [dict(r) for r in await cur.fetchall()]
        await cur.close()

        for key in ('model_price_table', 'model_merge_map', 'stats_auto_merge'):
            self.ns['UserDataManager'].set(key, await db.get_config_fresh(key, self.ns['UserDataManager'].get(key)))
        prices = self.ns['_get_price_table']()
        merge = self.ns['_get_merge_map']()
        auto = self.ns['UserDataManager'].get('stats_auto_merge', True)
        raw_models = sorted({row['model'] for row in rows if row.get('model')})
        clusters = self.ns['_build_clusters'](raw_models) if auto else {}

        totals = {'calls': 0, 'input': 0, 'output': 0, 'cached': 0, 'reasoning': 0, 'total': 0}
        per_model = {}
        missing = set()
        for row in rows:
            model = self.ns['_resolve_name'](row['model'], merge, clusters, auto)
            price = self.ns['_model_price'](model, prices) if model in prices or 'default' in prices else None
            pm = per_model.setdefault(model, {
                'model': model, 'calls': 0, 'input': 0, 'output': 0,
                'cached': 0, 'reasoning': 0, 'total': 0, 'cost': 0.0, 'cache_saved': 0.0,
            })
            for k in totals:
                val = int(row[k] or 0)
                pm[k] += val
                totals[k] += val
            if price is None:
                missing.add(model)
                pm['cost'] = pm['cache_saved'] = None
            else:
                cost = self.ns['_compute_cost'](row, price)
                pm['cost'] += cost
                pm['cache_saved'] += int(row['cached'] or 0) / 1e6 * max(0, price['input'] - price['cached'])

        grand_cost = None if missing else sum(m['cost'] for m in per_model.values())
        known_cost = sum(m['cost'] or 0 for m in per_model.values())
        cache_saved = None if missing else sum(m['cache_saved'] for m in per_model.values())
        cache_hit_rate = round(totals['cached'] / totals['input'] * 100, 1) if totals['input'] > 0 else None
        return {
            'conversation_id': cid,
            'calls': totals['calls'],
            'input_tokens': totals['input'],
            'output_tokens': totals['output'],
            'cached_tokens': totals['cached'],
            'reasoning_tokens': totals['reasoning'],
            'total_tokens': totals['total'],
            'cache_hit_rate': cache_hit_rate,
            'cost': grand_cost,
            'known_cost': known_cost,
            'cache_saved': cache_saved,
            'missing_prices': sorted(missing),
            'models': sorted(per_model.values(), key=lambda m: m['total'], reverse=True),
        }
