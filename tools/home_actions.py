# -*- coding: utf-8 -*-
"""首页就地操作：查看详情、改状态、勾测试点、改字段、快速新建。

首页（Web）通过 HomeBridge.homeAction 传入 JSON 指令，这里只做校验与台账读写，
不依赖 Qt；写入一律走 tools.requirements 的原子保存，与需求管理共用同一份数据。
"""
from __future__ import annotations

import datetime
import os
import uuid
from collections.abc import Mapping
from typing import Any

from tools.requirement_stages import (
    GROUP_TARGET_STATUS,
    STATUS_GROUP_LABELS,
    next_action,
    stage_index,
    status_group,
)
from tools.requirement_workflow import configured_statuses, target_status
from tools.requirements import (
    ONLINE_STATUS,
    PRIORITIES,
    STATUSES,
    classify_requirement,
    load_requirements,
    mark_requirement_online,
    normalize_requirement,
    normalize_test_points,
    save_requirements,
    systems_display_text,
    requirement_systems,
    test_points_progress,
    update_requirement_by_id,
    valid_iso_date,
)

# 首页只允许改这些字段；其余（SVN、目录、SQL 等）仍在需求管理里维护。
EDITABLE_FIELDS = ('title', 'code', 'priority', 'actual_release_date')
_MAX_TITLE = 200
_MAX_CODE = 80
_MAX_POINT = 160


class HomeActionError(ValueError):
    pass


def requirement_detail(item: Mapping[str, Any]) -> dict[str, Any]:
    data = normalize_requirement(dict(item or {}))
    status = str(data.get('status') or '待分析')
    done, total = test_points_progress(data.get('test_points'))
    local_path = str(data.get('dev_local_path') or data.get('local_path') or '')
    return {
        'id': str(data.get('id') or ''),
        'code': str(data.get('code') or ''),
        'title': str(data.get('title') or ''),
        'status': status,
        'group': status_group(status),
        'group_label': STATUS_GROUP_LABELS.get(status_group(status), ''),
        'stage': stage_index(status),
        'priority': str(data.get('priority') or '普通'),
        'category': str(data.get('category') or ''),
        'kind': str(data.get('record_kind') or '需求'),
        'systems': list(requirement_systems(data)),
        'system': systems_display_text(data, empty=''),
        'actual_release_date': str(data.get('actual_release_date') or ''),
        'test_points': data.get('test_points') or [],
        'tp_done': done,
        'tp_total': total,
        'next_action': next_action(data),
        'has_local_dir': bool(local_path and os.path.isdir(local_path)),
        'svn_url': str(data.get('svn_url') or ''),
        'updated_at': str(data.get('updated_at') or data.get('source_modified_at') or ''),
        'description': str(data.get('description') or '')[:20000],
    }


def local_dir_for(requirement_id: str, path=None) -> str:
    item = _find(requirement_id, path)
    if item is None:
        return ''
    folder = str(item.get('dev_local_path') or item.get('local_path') or '')
    return folder if folder and os.path.isdir(folder) else ''


def _find(requirement_id: str, path=None) -> dict | None:
    wanted = str(requirement_id or '')
    if not wanted:
        return None
    return next((item for item in load_requirements(path) if str(item.get('id') or '') == wanted), None)


USERNAME_MAX_LENGTH = 20


def normalize_username(value: Any) -> str:
    """首页称呼：去掉控制字符、合并空白，1～20 个字符。"""
    text = ''.join(ch for ch in str(value or '') if ch.isprintable())
    text = ' '.join(text.split())
    if not text:
        raise HomeActionError('称呼不能为空')
    if len(text) > USERNAME_MAX_LENGTH:
        raise HomeActionError(f'称呼最多 {USERNAME_MAX_LENGTH} 个字')
    return text


def _require_id(action: Mapping[str, Any]) -> str:
    rid = str(action.get('id') or '').strip()
    if not rid or rid.startswith('demo-'):
        raise HomeActionError('示例数据不可修改')
    return rid


def _clean_text(value: Any, limit: int) -> str:
    return ' '.join(str(value or '').split())[:limit]


def _set_status(rid: str, status: str, path=None) -> dict | None:
    if status not in configured_statuses():
        raise HomeActionError('未知状态')
    if status == ONLINE_STATUS:
        return mark_requirement_online(rid, path=path)

    def _apply(item):
        item['status'] = status

    return update_requirement_by_id(rid, _apply, path=path)


def _move_group(rid: str, group: str, path=None) -> dict | None:
    if group not in GROUP_TARGET_STATUS:
        raise HomeActionError('未知阶段')
    current = _find(rid, path)
    if current is None:
        return None
    # 同组内保留更细的状态（例如“用户测试”拖到“测试”列不被改回“待测试”）
    if status_group(current.get('status')) == group:
        return normalize_requirement(current)
    return _set_status(rid, target_status(group, GROUP_TARGET_STATUS[group]), path)


def _update_fields(rid: str, fields: Any, path=None) -> dict | None:
    if not isinstance(fields, Mapping):
        raise HomeActionError('字段格式不正确')
    changes: dict[str, str] = {}
    for key, value in fields.items():
        if key not in EDITABLE_FIELDS:
            raise HomeActionError(f'首页不能修改字段：{key}')
        if key == 'title':
            text = _clean_text(value, _MAX_TITLE)
            if not text:
                raise HomeActionError('标题不能为空')
            changes[key] = text
        elif key == 'code':
            changes[key] = _clean_text(value, _MAX_CODE)
        elif key == 'priority':
            if value not in PRIORITIES:
                raise HomeActionError('未知优先级')
            changes[key] = str(value)
        elif key == 'actual_release_date':
            text = str(value or '').strip()
            day = valid_iso_date(text)
            if text and not day:
                raise HomeActionError('日期格式应为 YYYY-MM-DD')
            changes[key] = day

    def _apply(item):
        for key, value in changes.items():
            item[key] = value
            if key == 'actual_release_date':
                item['actual_online_date'] = value

    return update_requirement_by_id(rid, _apply, path=path)


def _save_points(rid: str, points: Any, path=None, *, base_points=None) -> dict | None:
    if not isinstance(points, list):
        raise HomeActionError('测试点格式不正确')

    def _apply(item):
        current = item.get('test_points') or []
        if base_points is not None and current != base_points:
            raise HomeActionError('测试点已在其他页面更新，请重新打开需求后再操作')
        by_id = {p['id']: p for p in current}
        seen = set()
        cleaned = []
        for point in points:
            if not isinstance(point, Mapping) or not isinstance(point.get('text'), str):
                raise HomeActionError('测试点格式不正确')
            point_id = str(point.get('id') or '')
            text = point['text'].strip()
            done = point.get('done', False)
            if not text or not isinstance(done, bool):
                raise HomeActionError('请检查测试点内容和完成状态')
            if point_id:
                if point_id in seen or point_id not in by_id:
                    raise HomeActionError('测试点已变化，请刷新后重试')
                seen.add(point_id)
                if text != by_id[point_id]['text']:
                    raise HomeActionError('已有测试点正文已变化，请在需求管理中核对')
                cleaned.append({**by_id[point_id], 'done': done})
            else:
                if len(text) > _MAX_POINT:
                    raise HomeActionError(f'新增测试点最多 {_MAX_POINT} 字')
                cleaned.append({'text': text, 'done': done})
        if base_points is None and set(by_id) - seen:
            raise HomeActionError('删除测试点前请重新加载需求详情')
        item['test_points'] = normalize_test_points(cleaned)

    return update_requirement_by_id(rid, _apply, path=path)


def _create(action: Mapping[str, Any], path=None) -> dict:
    title = _clean_text(action.get('title'), _MAX_TITLE)
    if not title:
        raise HomeActionError('请填写需求标题')
    group = str(action.get('group') or 'develop')
    status = GROUP_TARGET_STATUS.get(group)
    if status is None:
        raise HomeActionError('未知阶段')
    status = target_status(group, status)
    now = datetime.datetime.now().isoformat(timespec='seconds')
    item = {
        'id': uuid.uuid4().hex,
        'code': _clean_text(action.get('code'), _MAX_CODE),
        'title': title,
        'status': status,
        'priority': '普通',
        'category': classify_requirement(title),
        'record_kind': '需求',
        'created_at': now,
        'updated_at': now,
    }
    day = valid_iso_date(str(action.get('actual_release_date') or ''))
    if day:
        item['actual_release_date'] = day
    if status == ONLINE_STATUS and not day:
        item['actual_release_date'] = datetime.date.today().isoformat()
    items = load_requirements(path, strict=True)
    created = normalize_requirement(item)
    items.insert(0, created)
    save_requirements(items, path)
    return created


def _add_day_note(
    date_value: Any,
    text_value: Any,
    field_value: Any = 'completed',
    *,
    with_timestamp: bool = False,
    reports_path=None,
    drafts_path=None,
) -> dict[str, Any]:
    """Append one quick work note to the given day's daily report record (plain + HTML + draft)."""
    text = ' '.join(str(text_value or '').splitlines()).strip()
    if not text:
        raise HomeActionError('记录内容不能为空')
    if with_timestamp and not text.startswith('['):
        stamp = datetime.datetime.now().strftime('%H:%M')
        text = f'[{stamp}] {text}'
    if len(text) > 500:
        text = text[:500]
    day = valid_iso_date(str(date_value or '').strip()) or datetime.date.today().isoformat()
    from tools.daily_reports import (
        REPORT_FIELDS,
        append_report_line,
        load_drafts,
        load_reports,
        save_drafts,
        save_reports,
    )
    target_field = str(field_value or 'completed').strip()
    if target_field not in REPORT_FIELDS:
        target_field = 'completed'
    reports = load_reports(reports_path, strict=True)
    drafts = load_drafts(drafts_path, strict=True)
    entry = append_report_line(reports.get(day), target_field, text)
    entry['updated_at'] = datetime.datetime.now().isoformat(timespec='seconds')
    reports[day] = entry
    save_reports(reports, reports_path)

    # 若当天已有未保存草稿，同步追加到草稿，防止切到日报页时旧草稿遮住刚记的内容
    if day in drafts:
        drafts[day] = append_report_line(drafts.get(day), target_field, text)
        save_drafts(drafts, drafts_path)

    return {
        'ok': True,
        'changed': True,
        'daily_changed': True,
        'date': day,
        'field': target_field,
        'text': text,
    }


def _delete_day_note(
    date_value: Any,
    text_value: Any = '',
    field_value: Any = '',
    line_index: Any = None,
    *,
    source: str = 'report',
    reports_path=None,
    drafts_path=None,
) -> dict[str, Any]:
    """Delete one work-log line from the given day's daily report and sync drafts."""
    day = valid_iso_date(str(date_value or '').strip())
    if not day:
        raise HomeActionError('日期格式不正确')
    text = str(text_value or '').strip()
    field = str(field_value or '').strip()
    draft_source = source == 'draft'
    exact_item = bool(text and field and line_index is not None)
    if draft_source and not exact_item:
        raise HomeActionError('草稿记录缺少定位信息，请刷新后重试')
    from tools.daily_reports import (
        is_report_dirty,
        is_report_empty,
        load_drafts,
        load_reports,
        remove_report_line,
        save_drafts,
        save_reports,
    )
    reports = load_reports(reports_path, strict=True)
    if day not in reports and not draft_source:
        raise HomeActionError('当天暂无可删除的记录')
    updated, removed = remove_report_line(
        reports.get(day),
        text=text,
        field=field,
        line_index=line_index,
    )
    if not removed and not draft_source:
        raise HomeActionError('未找到对应的记录，可能已被修改')

    drafts = load_drafts(drafts_path, strict=True) if exact_item else {}
    updated_draft, draft_removed = {}, False
    if exact_item and day in drafts:
        updated_draft, draft_removed = remove_report_line(
            drafts.get(day),
            text=text,
            field=field,
            line_index=line_index,
        )
    if draft_source and not draft_removed:
        raise HomeActionError('未找到对应的草稿记录，可能已被修改')

    day_removed = removed and is_report_empty(updated)
    if removed:
        if day_removed:
            reports.pop(day, None)
        else:
            updated['updated_at'] = datetime.datetime.now().isoformat(timespec='seconds')
            reports[day] = updated
        save_reports(reports, reports_path)

    if draft_removed:
        if is_report_dirty(reports.get(day) or {}, updated_draft):
            drafts[day] = updated_draft
        else:
            drafts.pop(day, None)
        save_drafts(drafts, drafts_path)

    return {
        'ok': True,
        'changed': True,
        'daily_changed': True,
        'date': day,
        'deleted': True,
        'day_removed': day_removed,
    }


def handle(action: Any, path=None) -> dict[str, Any]:
    """执行一条首页指令，返回 ``{ok, item?, error?}``；不抛异常给桥。"""
    try:
        if not isinstance(action, Mapping):
            raise HomeActionError('指令格式不正确')
        kind = str(action.get('action') or '')
        if kind == 'add_day_note':
            return _add_day_note(
                action.get('date'),
                action.get('text'),
                action.get('field') or 'completed',
                with_timestamp=bool(action.get('with_timestamp', False)),
            )
        if kind == 'delete_day_note':
            return _delete_day_note(
                action.get('date'),
                action.get('text') or '',
                action.get('field') or '',
                action.get('index'),
                source=str(action.get('source') or 'report'),
            )
        if kind == 'detail':
            item = _find(str(action.get('id') or ''), path)
            if item is None:
                raise HomeActionError('需求不存在或已删除')
            return {'ok': True, 'item': requirement_detail(item), 'statuses': list(configured_statuses()),
                    'priorities': list(PRIORITIES)}
        if kind == 'create':
            created = _create(action, path)
            return {'ok': True, 'changed': True, 'item': requirement_detail(created)}
        rid = _require_id(action)
        if kind == 'set_status':
            updated = _set_status(rid, str(action.get('status') or ''), path)
        elif kind == 'move_group':
            updated = _move_group(rid, str(action.get('group') or ''), path)
        elif kind == 'update_fields':
            updated = _update_fields(rid, action.get('fields'), path)
        elif kind == 'save_test_points':
            updated = _save_points(rid, action.get('points'), path, base_points=action.get('base_points'))
        else:
            raise HomeActionError('不支持的操作')
        if updated is None:
            raise HomeActionError('需求不存在或已删除')
        return {'ok': True, 'changed': True, 'item': requirement_detail(updated),
                'statuses': list(configured_statuses()), 'priorities': list(PRIORITIES)}
    except HomeActionError as exc:
        return {'ok': False, 'error': str(exc)}
    except OSError:
        return {'ok': False, 'error': '保存失败：台账文件无法写入'}


__all__ = ['EDITABLE_FIELDS', 'HomeActionError', 'handle', 'local_dir_for', 'requirement_detail']
