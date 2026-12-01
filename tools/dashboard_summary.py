# -*- coding: utf-8 -*-
"""Web / Native Dashboard 共用业务 summary。"""

from __future__ import annotations

import datetime

from tools.daily_reports import _clean_note_line
from tools.dashboard_release_items import (
    collect_release_months,
    effective_release_month,
    load_release_board,
    release_display_state,
    valid_iso_date,
)
from tools.requirement_stages import (
    ACTIVE_GROUPS, STAGES, STATUS_GROUP_LABELS, next_action, stage_index, status_group,
)
from tools.requirements import load_requirements, systems_display_text, test_points_progress


_OPEN_STATUSES = frozenset({'已完成', 'done', 'closed', '已关闭', '已上线'})


def _as_date(today) -> datetime.date:
    if isinstance(today, datetime.date):
        return today
    if today:
        parsed = valid_iso_date(today)
        if parsed:
            return datetime.date.fromisoformat(parsed)
    return datetime.date.today()


def weekdays_mon_fri(today: datetime.date) -> list[datetime.date]:
    monday = today - datetime.timedelta(days=today.weekday())
    return [monday + datetime.timedelta(days=i) for i in range(5)]


def auto_release_target_date(requirements, today: datetime.date) -> str:
    month = today.strftime('%Y-%m')
    candidates = []
    for item in requirements or []:
        if not isinstance(item, dict):
            continue
        rel_date = valid_iso_date(item.get('actual_release_date')) or valid_iso_date(item.get('actual_online_date'))
        if not rel_date or not rel_date.startswith(month):
            continue
        if rel_date < today.isoformat():
            continue
        candidates.append(rel_date)
    return min(candidates) if candidates else ''


def resolve_release_countdown(requirements, board, today: datetime.date) -> dict:
    manual = valid_iso_date((board or {}).get('release_target_date'))
    auto = auto_release_target_date(requirements, today)
    target = manual or auto
    month = today.strftime('%Y-%m')
    if not target:
        return {
            'target_date': '',
            'days_left': None,
            'date_text': f'{month} 上线任务',
            'countdown_state': 'unset',
            'source': 'none',
        }
    target_day = datetime.date.fromisoformat(target)
    delta = (target_day - today).days
    source = 'manual' if manual else 'auto'
    if delta > 0:
        state = 'future'
        date_text = f'上线日 {target[5:]}'
        days_left = delta
    elif delta == 0:
        state = 'today'
        date_text = f'今日上线 ({target[5:]})'
        days_left = 0
    else:
        state = 'overdue'
        date_text = f'已超期 {abs(delta)} 天 ({target[5:]})'
        days_left = delta
    return {
        'target_date': target,
        'days_left': days_left,
        'date_text': date_text,
        'countdown_state': state,
        'source': source,
    }


def monthly_release_tasks(requirements, month: str, today: datetime.date) -> list[dict]:
    rows = []
    for item in requirements or []:
        if effective_release_month(item) != month:
            continue
        display = release_display_state(item, today=today)
        done_n, total_n = test_points_progress(item.get('test_points'))
        actual_date = valid_iso_date(item.get('actual_release_date')) or valid_iso_date(item.get('actual_online_date'))
        rows.append({
            'id': str(item.get('id') or ''),
            'code': str(item.get('code') or ''),
            'title': str(item.get('title') or item.get('code') or '未命名'),
            'system': systems_display_text(item, empty='未选系统'),
            'status': display['state'],
            'test_points': f'{done_n}/{total_n}',
            'actual_release_date': actual_date,
            'actual_online_date': actual_date,
            'done': bool(display['done']),
            'nav': 10,
            'is_demo': bool(item.get('is_demo')),
        })
    rows.sort(key=lambda row: (row.get('actual_release_date') or '9999-12-31', row.get('title') or ''))
    return rows


BOARD_LIMIT_PER_GROUP = 30


def requirement_progress(requirements, *, limit: int = 8, month: str = '') -> dict:
    """首页“项目进度”：各阶段数量 + 仍在推进的需求（最近更新在前）+ 看板卡片。

    ``board`` 按阶段列出卡片（推进中的全部 + 本月已上线），供首页就地查看/拖动改状态。
    """
    counts = {key: 0 for key in STATUS_GROUP_LABELS}
    active = []
    board = []
    for item in requirements or []:
        if not isinstance(item, dict):
            continue
        group = status_group(item.get('status'))
        counts[group] += 1
        done_n, total_n = test_points_progress(item.get('test_points'))
        actual = valid_iso_date(item.get('actual_release_date')) or valid_iso_date(item.get('actual_online_date'))
        eff_month = effective_release_month(item)
        is_cur_month = bool(month and (eff_month == month or actual[:7] == month))
        if group in ACTIVE_GROUPS or (group == 'online' and is_cur_month):
            board.append({
                'id': str(item.get('id') or ''),
                'code': str(item.get('code') or ''),
                'title': str(item.get('title') or item.get('code') or '未命名'),
                'system': systems_display_text(item, empty=''),
                'status': str(item.get('status') or '待分析'),
                'group': group,
                'priority': str(item.get('priority') or '普通'),
                'tp_done': done_n,
                'tp_total': total_n,
                'actual_release_date': actual,
                'online_month': eff_month,
                'is_current_month': is_cur_month,
                'next_action': next_action(item),
                'updated_at': str(item.get('updated_at') or item.get('source_modified_at') or ''),
                'is_demo': bool(item.get('is_demo')),
            })
        if group not in ACTIVE_GROUPS:
            continue
        active.append({
            'id': str(item.get('id') or ''),
            'code': str(item.get('code') or ''),
            'title': str(item.get('title') or item.get('code') or '未命名'),
            'system': systems_display_text(item, empty='未选系统'),
            'kind': str(item.get('record_kind') or '需求'),
            'status': str(item.get('status') or '待分析'),
            'group': group,
            'stage': stage_index(item.get('status')),
            'test_points': f'{done_n}/{total_n}' if total_n else '',
            'next_action': next_action(item),
            'updated_at': str(item.get('updated_at') or item.get('source_modified_at') or ''),
            'is_demo': bool(item.get('is_demo')),
        })
    order = {key: index for index, key in enumerate(ACTIVE_GROUPS)}
    active.sort(key=lambda row: row['updated_at'], reverse=True)
    active.sort(key=lambda row: order.get(row['group'], 99))
    stages = [
        {'key': key, 'label': STATUS_GROUP_LABELS.get(key, label), 'count': counts.get(key, 0)}
        for key, label, _members in STAGES
    ]
    prio_rank = {'紧急': 0, '重要': 1, '普通': 2}
    board.sort(key=lambda row: row['updated_at'], reverse=True)
    board.sort(key=lambda row: (
        0 if row.get('is_current_month') else 1,
        prio_rank.get(str(row.get('priority') or ''), 2),
        row.get('actual_release_date') or '9999-12-31',
    ))
    per_group: dict[str, int] = {}
    trimmed = []
    for row in board:
        seen = per_group.get(row['group'], 0)
        if seen < BOARD_LIMIT_PER_GROUP:
            trimmed.append(row)
        per_group[row['group']] = seen + 1
    return {
        'stages': stages,
        'paused': counts.get('paused', 0),
        'active_total': sum(counts[key] for key in ACTIVE_GROUPS),
        'active': active[:limit],
        'board': trimmed,
        'online_month': sum(1 for row in board if row['group'] == 'online'),
        'current_month': month,
    }


def monthly_work_logs(reports, month: str) -> list[dict]:
    """Extract current-month daily work logs across all 4 daily report categories."""
    if not isinstance(reports, dict) or not month:
        return []
    prefix = f'{month}-'
    tag_map = {
        'completed': '',
        'notes': '备注',
        'issues': '问题',
        'tomorrow': '明日计划',
    }
    entries: list[dict] = []
    for key, raw in sorted(reports.items()):
        day_str = str(key or '').strip()
        if not day_str.startswith(prefix) or len(day_str) < 10:
            continue
        if not isinstance(raw, dict):
            continue
        completed = str(raw.get('completed') or '').strip()
        notes = str(raw.get('notes') or '').strip()
        issues = str(raw.get('issues') or '').strip()
        tomorrow = str(raw.get('tomorrow') or '').strip()
        items: list[dict] = []
        for field_name, block in (
            ('completed', completed),
            ('issues', issues),
            ('tomorrow', tomorrow),
            ('notes', notes),
        ):
            if not block:
                continue
            field_idx = 0
            tag = tag_map.get(field_name, '')
            for line in block.splitlines():
                cleaned = _clean_note_line(line)
                if cleaned:
                    items.append({
                        'text': cleaned,
                        'field': field_name,
                        'tag': tag,
                        'index': field_idx,
                    })
                    field_idx += 1
        lines = [
            f"[{item['tag']}] {item['text']}" if item.get('tag') else item['text']
            for item in items
        ]
        if not lines:
            continue
        entries.append({
            'date': day_str[:10],
            'count': len(items),
            'summary': lines[0],
            'lines': lines[:50],
            'items': items[:50],
            'issues': '\n'.join(filter(None, map(_clean_note_line, issues.splitlines())))[:300],
            'tomorrow': '\n'.join(filter(None, map(_clean_note_line, tomorrow.splitlines())))[:300],
        })
    return entries


def build_dashboard_summary(
    *,
    today=None,
    language: str = 'zh',
    username: str = 'Lihp',
    requirements=None,
    board=None,
    reports=None,
    tools: list[dict] | None = None,
) -> dict:
    day = _as_date(today)
    zh = language == 'zh'
    month = day.strftime('%Y-%m')
    is_demo = False
    if requirements is None:
        loaded = load_requirements()
        if not loaded:
            is_demo = True
            mock_seeds = [
                {
                    'id': 'demo-req-0912',
                    'code': 'DEMO-0912',
                    'title': '【示例】车险承保规则调整',
                    'system': '车险承保',
                    'status': '已完成',
                    'actual_release_date': f'{month}-12',
                    'actual_online_date': f'{month}-12',
                    'test_points': [{'id': str(i), 'text': f'规则测试点{i}', 'done': True} for i in range(1, 9)],
                    'updated_at': f'{month}-06T15:30:00',
                    'is_demo': True,
                },
                {
                    'id': 'demo-req-0918',
                    'code': 'DEMO-0918',
                    'title': '【示例】ECIF 客户查询优化',
                    'system': '客户中心',
                    'status': '测试中',
                    'actual_release_date': f'{month}-18',
                    'actual_online_date': f'{month}-18',
                    'test_points': [{'id': str(i), 'text': f'查询测试点{i}', 'done': i <= 5} for i in range(1, 8)],
                    'updated_at': f'{month}-05T14:20:00',
                    'is_demo': True,
                },
                {
                    'id': 'demo-req-0926',
                    'code': 'DEMO-0926',
                    'title': '【示例】监管接口字段升级',
                    'system': '监管报送',
                    'status': '开发中',
                    'actual_release_date': f'{month}-26',
                    'actual_online_date': f'{month}-26',
                    'test_points': [{'id': str(i), 'text': f'接口测试点{i}', 'done': i <= 2} for i in range(1, 7)],
                    'updated_at': f'{month}-04T11:10:00',
                    'is_demo': True,
                },
            ]
            demo_items = mock_seeds
            requirements = []
        else:
            requirements = list(loaded)
            demo_items = []
    else:
        demo_items = []

    if board is None:
        board = load_release_board()
    from tools.daily_reports import extract_day_items, is_report_empty, load_reports
    if reports is None:
        reports = load_reports()

    hour = datetime.datetime.now().hour if today is None else 15
    if zh:
        greeting = '上午好' if hour < 12 else ('下午好' if hour < 18 else '晚上好')
        weekday = '一二三四五六日'[day.weekday()]
        date_line = f'今天是 {day.month} 月 {day.day} 日 星期{weekday} · 本地数据已同步'
    else:
        greeting = 'Good afternoon' if hour < 18 else 'Good evening'
        date_line = f'{day.isoformat()} · Local data synced'

    display_items = demo_items if is_demo else requirements
    open_reqs = [
        item for item in requirements
        if str(item.get('status') or '') not in _OPEN_STATUSES
    ]
    def _report_has_content(raw_entry) -> bool:
        if raw_entry is None:
            return False
        if isinstance(raw_entry, dict):
            return not is_report_empty(raw_entry)
        return bool(str(raw_entry).strip())

    week = weekdays_mon_fri(day)
    report_map = reports if isinstance(reports, dict) else {}
    weekday_short_zh = ('一', '二', '三', '四', '五')
    weekday_short_en = ('Mon', 'Tue', 'Wed', 'Thu', 'Fri')
    daily_week = []
    for idx, d in enumerate(week):
        iso = d.isoformat()
        raw_entry = report_map.get(iso)
        has_entry = _report_has_content(raw_entry)
        day_items = extract_day_items(raw_entry) if (has_entry and isinstance(raw_entry, dict)) else []
        if has_entry:
            day_state = 'done'
        elif d < day:
            day_state = 'missed'
        elif d == day:
            day_state = 'today'
        else:
            day_state = 'upcoming'
        short = weekday_short_zh[idx] if zh else weekday_short_en[idx]
        daily_week.append({
            'date': iso,
            'md': f'{d.month:02d}/{d.day:02d}',
            'label': f'周{short}' if zh else short,
            'short': short,
            'done': has_entry,
            'is_today': d == day,
            'state': day_state,
            'count': len(day_items),
            'summary': day_items[0]['text'] if day_items else '',
        })

    daily_done = sum(1 for item in daily_week if item['done'])
    daily_missed = sum(1 for item in daily_week if item['state'] == 'missed')
    today_key = day.isoformat()
    today_raw = report_map.get(today_key)
    today_done = _report_has_content(today_raw)
    today_items = extract_day_items(today_raw) if (today_done and isinstance(today_raw, dict)) else []
    today_count = len(today_items)
    today_summary = today_items[0]['text'] if today_items else ''
    daily_pending = (day.weekday() < 5) and (not today_done)

    if zh:
        if today_done:
            daily_note = f'今日已记 {today_count} 条' if today_count > 0 else '今日日报已记'
        elif day.weekday() < 5:
            daily_note = '今日日报待写'
        else:
            daily_note = '周末休息'
    else:
        if today_done:
            daily_note = f'Logged today ({today_count})' if today_count > 0 else 'Logged today'
        elif day.weekday() < 5:
            daily_note = 'Due today'
        else:
            daily_note = 'Weekend'

    real_month_tasks = monthly_release_tasks(requirements, month, day)
    display_month_tasks = monthly_release_tasks(display_items, month, day)
    total = len(real_month_tasks)
    done = sum(1 for row in real_month_tasks if row.get('done'))
    countdown = resolve_release_countdown(display_items, None, day)

    recent = []
    ordered = sorted(
        display_items,
        key=lambda item: str(item.get('updated_at') or item.get('created_at') or ''),
        reverse=True,
    )
    for item in ordered[:8]:
        status = str(item.get('status') or '进行中')
        cls = 'ok' if status in ('已完成', '已上线') else ('rev' if '评审' in status else 'run')
        done_n, total_n = test_points_progress(item.get('test_points'))
        actual_date = valid_iso_date(item.get('actual_release_date')) or valid_iso_date(item.get('actual_online_date'))
        recent.append({
            'id': str(item.get('id') or ''),
            'code': str(item.get('code') or item.get('id') or ''),
            'title': str(item.get('title') or item.get('name') or '未命名需求'),
            'system': systems_display_text(item, empty='未选系统'),
            'actual_release_date': actual_date,
            'actual_online_date': actual_date,
            'test_points': f'{done_n}/{total_n}' if total_n else '',
            'status': cls,
            'status_label': status,
            'color': {'run': '#F59E0B', 'rev': '#3B82F6', 'ok': '#10B981'}.get(cls, '#C9CCDD'),
            'done': status in ('已完成', '已上线'),
            'nav': 10,
            'is_demo': bool(item.get('is_demo')),
        })

    # Navigation is presentation data, injected by MainWindow/native panel.
    # The headless summary builder must not import ui or invent a second catalog.
    if tools is None:
        tools = []
    demo_month_total = len(display_month_tasks)
    demo_month_done = sum(1 for row in display_month_tasks if row.get('done'))
    try:
        from tools.morning_briefing import dashboard_briefing_snapshot
        briefing_snap = dashboard_briefing_snapshot(
            today=day,
            requirements=display_items,
            include_demo=is_demo,
        )
    except Exception:
        briefing_snap = None
    return {
        'username': username or 'Lihp',
        'greeting': greeting,
        'date_line': date_line,
        'is_demo': is_demo,
        'stats': {
            'req_open': len(open_reqs) if not is_demo else 2,
            'req_trend': '示例数据' if is_demo else f'共 {len(requirements)} 条',
            'daily_done': daily_done,
            'daily_total': 5,
            'daily_note': daily_note,
            'daily_missed': daily_missed,
            'daily_today_done': today_done,
            'daily_today_count': today_count,
            'daily_today_summary': today_summary,
            'daily_today_date': today_key,
            'daily_pending': daily_pending,
            'daily_week': daily_week,
            'monthly_release_total': total if not is_demo else demo_month_total,
            'monthly_release_done': done if not is_demo else demo_month_done,
            'display_monthly_release_total': demo_month_total,
            'display_monthly_release_done': demo_month_done,
            'real_monthly_release_total': total,
            'real_monthly_release_done': done,
            'completed_total': sum(1 for item in requirements if str(item.get('status') or '') in _OPEN_STATUSES) if not is_demo else 1,
            'is_demo': is_demo,
        },
        'release': {
            'version': 'RELEASE',
            'total': total if not is_demo else demo_month_total,
            'done': done if not is_demo else demo_month_done,
            'percent': int(done * 100 / total) if (not is_demo and total) else (
                int(demo_month_done * 100 / demo_month_total) if (is_demo and demo_month_total) else 0
            ),
            'days_left': countdown['days_left'],
            'date_text': countdown['date_text'],
            'countdown_state': countdown['countdown_state'],
            'target_date': countdown['target_date'],
            'is_demo': is_demo,
        },
        'recent': recent,
        'checklist': [
            {
                't': '本月上线任务',
                'color': '#10B981' if ((done == total and total) or (is_demo and demo_month_done == demo_month_total and demo_month_total)) else '#E4E1EC',
                'mini': f'{done}/{total} 项' if not is_demo else f'{demo_month_done}/{demo_month_total} 项',
            },
        ],
        'tools': tools,
        'monthly_release_tasks': display_month_tasks,
        'monthly_logs': monthly_work_logs(reports, month),
        'progress': requirement_progress(display_items, month=month),
        'release_months': collect_release_months(display_items),
        'briefing': briefing_snap,
    }
