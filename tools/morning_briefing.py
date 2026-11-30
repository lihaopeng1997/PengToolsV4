# -*- coding: utf-8 -*-
"""每日早晨项目进度盘点与内网 AI 分析服务。

- 本地零延迟生成：本月上线进度、未完成阶段分布、超期/临近/测试点卡点预警、优先推进清单。
- 内网 AI 增强：仅调用已启用的内网（intranet 私网）模型，按日 + 指纹缓存结果；未配置或不通时静默降级。
"""
from __future__ import annotations

import datetime
import hashlib
import json
import os
import re
from typing import Any

from config import ensure_config_dir, local_data_dir
from tools.dashboard_release_items import (
    effective_release_month,
    release_display_state,
    valid_iso_date,
)
from tools.requirement_stages import ACTIVE_GROUPS, STATUS_GROUP_LABELS, status_group
from tools.requirements import load_requirements, systems_display_text, test_points_progress

DEFAULT_BRIEFING_SETTINGS = {
    'enabled': True,
    'time': '09:00',
    'weekdays_only': True,
    'catchup_until': '12:00',
    'ai_enabled': True,
    'model_id': '',
    'last_shown_date': '',
    'muted_date': '',
    'snooze_until': '',
}

_PRIORITY_RANK = {'紧急': 0, '重要': 1, '普通': 2}
_STAGE_ORDER = {'release': 0, 'testing': 1, 'develop': 2, 'analysis': 3}


def _settings_path(path: str | None = None) -> str:
    return path or os.path.join(local_data_dir(), 'project_briefing_settings.json')


def _cache_path(path: str | None = None) -> str:
    return path or os.path.join(local_data_dir(), 'project_briefing_cache.json')


def _load_json(path: str, default: Any) -> Any:
    try:
        with open(path, 'r', encoding='utf-8') as stream:
            return json.load(stream)
    except (OSError, ValueError, TypeError):
        return default


def _atomic_write_json(target: str, payload: Any) -> None:
    directory = os.path.dirname(os.path.abspath(target)) or '.'
    os.makedirs(directory, exist_ok=True)
    tmp = target + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as stream:
        json.dump(payload, stream, ensure_ascii=False, indent=2)
        stream.flush()
        try:
            os.fsync(stream.fileno())
        except OSError:
            pass
    os.replace(tmp, target)


def _valid_hhmm(value: Any, default: str) -> str:
    text = str(value or '').strip()
    if re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d', text):
        return text
    return default


def _add_hours_hhmm(hhmm: str, hours: int = 3) -> str:
    try:
        h, m = [int(p) for p in hhmm.split(':', 1)]
        end_h = min(23, h + hours)
        end_m = 59 if h + hours > 23 else m
        return f'{end_h:02d}:{end_m:02d}'
    except Exception:
        return '12:00'


def normalize_briefing_settings(raw: dict | None) -> dict[str, Any]:
    result = dict(DEFAULT_BRIEFING_SETTINGS)
    if isinstance(raw, dict):
        result.update(raw)
    result['enabled'] = bool(result.get('enabled', True))
    result['time'] = _valid_hhmm(result.get('time'), DEFAULT_BRIEFING_SETTINGS['time'])
    result['weekdays_only'] = bool(result.get('weekdays_only', True))
    result['catchup_until'] = _valid_hhmm(result.get('catchup_until'), DEFAULT_BRIEFING_SETTINGS['catchup_until'])
    result['ai_enabled'] = bool(result.get('ai_enabled', True))
    result['model_id'] = str(result.get('model_id') or '').strip()
    last_shown = str(result.get('last_shown_date') or '').strip()[:10]
    result['last_shown_date'] = last_shown if re.fullmatch(r'20\d{2}-\d{2}-\d{2}', last_shown) else ''
    muted = str(result.get('muted_date') or '').strip()[:10]
    result['muted_date'] = muted if re.fullmatch(r'20\d{2}-\d{2}-\d{2}', muted) else ''
    snooze = str(result.get('snooze_until') or '').strip()[:16]
    result['snooze_until'] = snooze if re.fullmatch(r'20\d{2}-\d{2}-\d{2}T\d{2}:\d{2}', snooze) else ''
    return result


def load_briefing_settings(path: str | None = None) -> dict[str, Any]:
    return normalize_briefing_settings(_load_json(_settings_path(path), {}))


def save_briefing_settings(settings: dict | None, path: str | None = None) -> dict[str, Any]:
    if path is None:
        ensure_config_dir()
    normalized = normalize_briefing_settings(settings)
    _atomic_write_json(_settings_path(path), normalized)
    return normalized


def check_due_morning_briefing(settings: dict | None, now: datetime.datetime | None = None) -> bool:
    """判断当前时刻是否应自动弹出早安项目进度简报。"""
    now = now or datetime.datetime.now()
    cfg = normalize_briefing_settings(settings)
    if not cfg['enabled']:
        return False
    today_iso = now.date().isoformat()
    if cfg['muted_date'] == today_iso:
        return False
    if cfg['weekdays_only'] and now.weekday() >= 5:
        return False
    now_stamp = now.strftime('%Y-%m-%dT%H:%M')
    if cfg['snooze_until']:
        if cfg['snooze_until'].startswith(today_iso):
            return now_stamp >= cfg['snooze_until']
        if now_stamp < cfg['snooze_until']:
            return False
    if cfg['last_shown_date'] == today_iso:
        return False
    hhmm = now.strftime('%H:%M')
    target_time = cfg['time']
    window_end = max(cfg['catchup_until'], _add_hours_hhmm(target_time, 3))
    return target_time <= hhmm <= window_end


def mark_morning_briefing_handled(
    settings: dict | None,
    *,
    action: str = 'done',
    snooze_minutes: int = 30,
    now: datetime.datetime | None = None,
) -> dict[str, Any]:
    now = now or datetime.datetime.now()
    updated = normalize_briefing_settings(settings)
    today_iso = now.date().isoformat()
    if action == 'mute_today':
        updated['muted_date'] = today_iso
        updated['last_shown_date'] = today_iso
        updated['snooze_until'] = ''
        return updated
    if action == 'snooze':
        minutes = max(5, min(240, int(snooze_minutes or 30)))
        wake = now + datetime.timedelta(minutes=minutes)
        updated['snooze_until'] = wake.strftime('%Y-%m-%dT%H:%M')
        return updated
    updated['snooze_until'] = ''
    updated['last_shown_date'] = today_iso
    return updated


def format_model_label(name: Any, model: Any) -> str:
    """规范拼接模型展示名与标识，避免 strip(' ()') 误删右括号。"""
    n = str(name or '').strip()
    m = str(model or '').strip()
    if n and m and n != m:
        return f'{n} ({m})'
    return n or m or '内网模型'


def list_intranet_briefing_models() -> list[dict[str, Any]]:
    """列出已启用的内网模型（严格过滤 provider == 'intranet'，排除公网模型）。"""
    try:
        from tools.intranet_llm import list_enabled_items, load_model_catalog, provider_for_config
        catalog = load_model_catalog()
        active_id = str(catalog.get('active_model_id') or '')
        out = []
        for item in list_enabled_items(catalog):
            try:
                if provider_for_config(item) != 'intranet':
                    continue
            except Exception:
                continue
            if not str(item.get('base_url') or '').strip():
                continue
            row = dict(item)
            row['is_active'] = str(row.get('id') or '') == active_id
            out.append(row)
        return out
    except Exception:
        return []


def resolve_intranet_briefing_model(preferred_id: str = '') -> dict[str, Any] | None:
    models = list_intranet_briefing_models()
    if not models:
        return None
    wanted = str(preferred_id or '').strip()
    if wanted:
        hit = next((m for m in models if str(m.get('id') or '') == wanted), None)
        if hit is not None:
            return hit
    active = next((m for m in models if m.get('is_active')), None)
    return active or models[0]


def _as_date(today) -> datetime.date:
    if isinstance(today, datetime.date):
        return today
    if today:
        parsed = valid_iso_date(str(today))
        if parsed:
            return datetime.date.fromisoformat(parsed)
    return datetime.date.today()


def _parse_iso_day(stamp: str) -> datetime.date | None:
    d_str = valid_iso_date(str(stamp or '')[:10])
    if not d_str:
        return None
    try:
        return datetime.date.fromisoformat(d_str)
    except ValueError:
        return None


def build_morning_project_briefing(
    *,
    today: datetime.date | str | None = None,
    requirements: list[dict] | None = None,
    include_demo: bool = False,
) -> dict[str, Any]:
    """构建当前月度与全量未完成项目的结构化早安盘点。"""
    day = _as_date(today)
    today_iso = day.isoformat()
    month = day.strftime('%Y-%m')
    raw_list = load_requirements() if requirements is None else list(requirements)
    items = [
        r for r in (raw_list or [])
        if isinstance(r, dict) and (include_demo or not r.get('is_demo'))
    ]

    month_total = 0
    month_done = 0
    month_open = 0
    stage_counts = {'release': 0, 'testing': 0, 'develop': 0, 'analysis': 0, 'paused': 0}
    month_stage_counts = {'release': 0, 'testing': 0, 'develop': 0, 'analysis': 0}

    overdue_items: list[dict[str, Any]] = []
    imminent_items: list[dict[str, Any]] = []
    tp_incomplete_items: list[dict[str, Any]] = []
    stale_items: list[dict[str, Any]] = []
    candidates: list[tuple[tuple, dict[str, Any]]] = []

    for item in items:
        group = status_group(item.get('status'))
        eff_month = effective_release_month(item)
        actual_date = valid_iso_date(item.get('actual_release_date')) or valid_iso_date(item.get('actual_online_date'))
        is_cur_month = (eff_month == month) or bool(actual_date and actual_date.startswith(month))
        rel_display = release_display_state(item, today=day)
        is_done = bool(rel_display.get('done')) or group == 'online'

        if eff_month == month:
            month_total += 1
            if is_done:
                month_done += 1
            else:
                month_open += 1

        if group in stage_counts:
            stage_counts[group] += 1
        if group not in ACTIVE_GROUPS:
            continue

        if is_cur_month and group in month_stage_counts:
            month_stage_counts[group] += 1

        tp_done, tp_total = test_points_progress(item.get('test_points'))
        title = str(item.get('title') or item.get('code') or '未命名需求').strip()
        code = str(item.get('code') or '').strip()
        system = systems_display_text(item, empty='未选系统')
        priority = str(item.get('priority') or '普通')
        status_text = str(item.get('status') or '待分析')
        group_label = STATUS_GROUP_LABELS.get(group, status_text)

        delta_days: int | None = None
        if actual_date:
            rel_day = _parse_iso_day(actual_date)
            if rel_day is not None:
                delta_days = (rel_day - day).days

        reason_tag = f'本月{group_label}' if is_cur_month else group_label
        reason_tone = 'primary'
        urgency_bucket = 4

        if delta_days is not None and delta_days < 0:
            reason_tag = f'已超期 {abs(delta_days)} 天'
            reason_tone = 'danger'
            urgency_bucket = 0
        elif delta_days == 0:
            reason_tag = '今日上线'
            reason_tone = 'warn'
            urgency_bucket = 1
        elif delta_days is not None and 0 < delta_days <= 3:
            reason_tag = f'{delta_days} 天后上线'
            reason_tone = 'warn'
            urgency_bucket = 1
        elif is_cur_month and group in ('release', 'testing'):
            if tp_total > 0 and tp_done < tp_total:
                reason_tag = f'{group_label} · 测试点 {tp_done}/{tp_total}'
                reason_tone = 'warn'
            else:
                reason_tag = f'本月{group_label}'
                reason_tone = 'info'
            urgency_bucket = 2
        elif is_cur_month:
            reason_tag = f'本月{group_label}' + (f' · {priority}' if priority != '普通' else '')
            reason_tone = 'primary'
            urgency_bucket = 3
        elif priority in ('紧急', '重要'):
            reason_tag = f'{priority} · {group_label}'
            reason_tone = 'warn' if priority == '紧急' else 'primary'
            urgency_bucket = 4
        else:
            urgency_bucket = 5

        entry = {
            'id': str(item.get('id') or ''),
            'code': code,
            'title': title,
            'system': system,
            'status': status_text,
            'group': group,
            'group_label': group_label,
            'priority': priority,
            'actual_release_date': actual_date,
            'online_month': eff_month,
            'is_current_month': is_cur_month,
            'tp_done': tp_done,
            'tp_total': tp_total,
            'delta_days': delta_days,
            'reason_tag': reason_tag,
            'reason_tone': reason_tone,
        }

        if delta_days is not None and delta_days < 0:
            overdue_items.append(entry)
        elif delta_days is not None and 0 <= delta_days <= 3:
            imminent_items.append(entry)

        if group in ('testing', 'release') and (tp_total == 0 or tp_done < tp_total):
            tp_incomplete_items.append(entry)

        upd_day = _parse_iso_day(str(item.get('updated_at') or item.get('source_modified_at') or ''))
        if upd_day is not None and (day - upd_day).days >= 7:
            stale_items.append(entry)

        sort_key = (
            urgency_bucket,
            _STAGE_ORDER.get(group, 9),
            _PRIORITY_RANK.get(priority, 2),
            actual_date or '9999-12-31',
            title,
        )
        candidates.append((sort_key, entry))

    candidates.sort(key=lambda pair: pair[0])
    focus_items = [pair[1] for pair in candidates[:25]]
    active_total = sum(stage_counts[k] for k in ACTIVE_GROUPS)
    month_percent = int(round(month_done * 100 / month_total)) if month_total else 0
    risk_count = len(overdue_items) + len(imminent_items)

    # 生成清晰简洁的本地智能盘点文案
    if active_total == 0 and month_total == 0:
        headline = '当前暂无在推进或本月排期的项目需求'
        local_summary = '目前台账中没有未完成的推进需求，可以在首页或需求管理中登记新任务。'
    else:
        parts = []
        if month_total:
            parts.append(f'本月排期 {month_total} 项（已上线 {month_done} 项，待完成 {month_open} 项）')
        stage_parts = []
        for k, lbl in (('release', '待上线'), ('testing', '测试中'), ('develop', '开发中'), ('analysis', '分析中')):
            if stage_counts[k]:
                stage_parts.append(f'{lbl} {stage_counts[k]}')
        if stage_parts:
            parts.append('全量在推进 ' + ' / '.join(stage_parts))
        local_summary = '；'.join(parts) + '。'
        if overdue_items:
            headline = f'注意：有 {len(overdue_items)} 项已超期未上线，本月剩余 {month_open} 项待收官'
        elif imminent_items:
            headline = f'近 3 天有 {len(imminent_items)} 项临近上线，本月进度 {month_done}/{month_total}'
        elif month_open > 0:
            headline = f'本月还有 {month_open} 项待上线（测试中 {month_stage_counts["testing"]} · 待上线 {month_stage_counts["release"]}）'
        else:
            headline = f'本月排期已全部完成，当前共有 {active_total} 项需求在推进'

    bullets: list[str] = []
    if overdue_items:
        names = '、'.join(x['title'][:18] for x in overdue_items[:2])
        bullets.append(f'超期提醒：{len(overdue_items)} 项已过计划上线日仍未完成（{names}），建议今日优先确认排期或推进上线。')
    if imminent_items:
        names = '、'.join(f"{x['title'][:16]}({x['reason_tag']})" for x in imminent_items[:2])
        bullets.append(f'临近上线：{len(imminent_items)} 项将在 3 天内上线（{names}），请核对 SQL 与升级提签准备。')
    if tp_incomplete_items:
        bullets.append(f'测试闭环：测试/待上线阶段中有 {len(tp_incomplete_items)} 项测试点尚未全部通过或未补充测试点。')
    if stale_items:
        bullets.append(f'节奏关注：有 {len(stale_items)} 项推进中需求超过 7 天未更新状态。')
    if not bullets and focus_items:
        top = focus_items[0]
        bullets.append(f"今日建议优先跟进「{top['title'][:24]}」（{top['reason_tag']}）。")

    fp_seed = json.dumps(
        {
            'd': today_iso,
            'mt': month_total,
            'md': month_done,
            'sc': stage_counts,
            'ov': [x['id'] for x in overdue_items],
            'im': [x['id'] for x in imminent_items],
            'top': [(x['id'], x['status'], x['tp_done'], x['tp_total']) for x in focus_items[:5]],
        },
        sort_keys=True,
        ensure_ascii=False,
    )
    fingerprint = hashlib.sha1(fp_seed.encode('utf-8')).hexdigest()[:16]

    return {
        'date': today_iso,
        'month': month,
        'month_total': month_total,
        'month_done': month_done,
        'month_open': month_open,
        'month_percent': month_percent,
        'active_total': active_total,
        'stage_counts': stage_counts,
        'month_stage_counts': month_stage_counts,
        'risk_count': risk_count,
        'overdue_count': len(overdue_items),
        'imminent_count': len(imminent_items),
        'tp_incomplete_count': len(tp_incomplete_items),
        'stale_count': len(stale_items),
        'overdue_items': overdue_items[:5],
        'imminent_items': imminent_items[:5],
        'focus_items': focus_items,
        'headline': headline,
        'local_summary': local_summary,
        'local_bullets': bullets,
        'fingerprint': fingerprint,
    }


def get_cached_ai_analysis(
    today_iso: str,
    fingerprint: str = '',
    *,
    cache_path: str | None = None,
) -> dict[str, Any] | None:
    data = _load_json(_cache_path(cache_path), {})
    if not isinstance(data, dict):
        return None
    if str(data.get('date') or '') != str(today_iso or ''):
        return None
    text = str(data.get('text') or '').strip()
    if not text:
        return None
    if fingerprint and data.get('fingerprint') and str(data.get('fingerprint')) != fingerprint:
        # 当天若有缓存但项目数据已变动，标记 stale 但仍可供首页无阻塞预览
        copied = dict(data)
        copied['stale'] = True
        return copied
    copied = dict(data)
    copied['stale'] = False
    return copied


def _strip_reasoning_tags(text: str) -> str:
    cleaned = re.sub(r'<think\b[^>]*>.*?</think>', '', str(text or ''), flags=re.I | re.S)
    if '</think>' in cleaned.lower():
        cleaned = re.split(r'</think>', cleaned, flags=re.I)[-1]
    cleaned = re.sub(r'^<think\b[^>]*>.*$', '', cleaned, flags=re.I | re.S)
    return cleaned.strip()


def build_ai_briefing_messages(briefing: dict[str, Any]) -> list[dict[str, str]]:
    sc = briefing.get('stage_counts') or {}
    msc = briefing.get('month_stage_counts') or {}
    focus_lines = []
    for idx, item in enumerate((briefing.get('focus_items') or [])[:6], start=1):
        tp_str = f"，测试点 {item['tp_done']}/{item['tp_total']}" if item.get('tp_total') else '，无测试点'
        rel_str = f"，计划上线日 {item['actual_release_date']}" if item.get('actual_release_date') else ''
        code_part = f"[{item['code']}] " if item.get('code') else ''
        focus_lines.append(
            f"{idx}. {code_part}{item['title']}（系统：{item['system']}，阶段：{item['status']}，"
            f"优先级：{item['priority']}，标记：{item['reason_tag']}{tp_str}{rel_str}）"
        )

    facts = (
        f"当前日期：{briefing.get('date')}（所属月份：{briefing.get('month')}）\n"
        f"本月排期项目：{briefing.get('month_total')} 项，已上线 {briefing.get('month_done')} 项，"
        f"未完成 {briefing.get('month_open')} 项（完成率 {briefing.get('month_percent')}%）。\n"
        f"本月未完成分布：待上线 {msc.get('release', 0)}、测试中 {msc.get('testing', 0)}、"
        f"开发中 {msc.get('develop', 0)}、分析中 {msc.get('analysis', 0)}。\n"
        f"全量在推进共 {briefing.get('active_total')} 项：待上线 {sc.get('release', 0)}、"
        f"测试中 {sc.get('testing', 0)}、开发中 {sc.get('develop', 0)}、分析中 {sc.get('analysis', 0)}。\n"
        f"风险指标：已超期未上线 {briefing.get('overdue_count')} 项，3天内临近上线 {briefing.get('imminent_count')} 项，"
        f"测试/待上线阶段测试点未闭环 {briefing.get('tp_incomplete_count')} 项，超7天未更新 {briefing.get('stale_count')} 项。\n"
        f"重点待推进项目列表：\n" + ('\n'.join(focus_lines) if focus_lines else '暂无未完成项目')
    )

    system_prompt = (
        '你是研发效能与交付助手，负责生成精炼实用的「每日早晨项目进度简报」。\n'
        '请严格依据给定的真实项目统计作答，绝不编造不存在的需求或数字。\n'
        '输出控制在 180 字以内，使用简洁中文分 3 小点输出（不要输出多余寒暄和代码块）：\n'
        '1. 【整体态势】一句话评估本月上线进度与当前积压环节；\n'
        '2. 【今日重点】点名今天最应优先盯紧的 1~3 个具体项目及动作（如推进测试点闭环、准备上线等）；\n'
        '3. 【风险提示】指出超期、临近上线或长期未更新风险（若无风险则简短鼓励保持节奏）。'
    )
    return [
        {'role': 'system', 'content': system_prompt},
        {'role': 'user', 'content': facts},
    ]


def generate_morning_ai_analysis(
    briefing: dict[str, Any] | None = None,
    *,
    settings: dict | None = None,
    force: bool = False,
    cache_path: str | None = None,
) -> dict[str, Any]:
    """调用已启用内网模型生成早晨分析并写入当日缓存；无可用内网模型或请求失败时安全返回降级信息。"""
    data = briefing if isinstance(briefing, dict) else build_morning_project_briefing()
    today_iso = str(data.get('date') or datetime.date.today().isoformat())
    fingerprint = str(data.get('fingerprint') or '')
    cfg = normalize_briefing_settings(settings if settings is not None else load_briefing_settings())

    if not cfg.get('ai_enabled', True):
        return {'ok': False, 'skipped': True, 'reason': '已关闭内网 AI 分析，当前展示本地智能盘点'}

    if not force:
        cached = get_cached_ai_analysis(today_iso, fingerprint, cache_path=cache_path)
        if cached and not cached.get('stale'):
            return {
                'ok': True,
                'cached': True,
                'text': cached['text'],
                'model_name': str(cached.get('model_name') or ''),
                'generated_at': str(cached.get('generated_at') or ''),
            }

    if int(data.get('active_total') or 0) == 0 and int(data.get('month_total') or 0) == 0:
        return {'ok': False, 'skipped': True, 'reason': '当前暂无待分析的推进中项目'}

    model_cfg = resolve_intranet_briefing_model(str(cfg.get('model_id') or ''))
    if model_cfg is None:
        return {'ok': False, 'skipped': True, 'reason': '未检测到已启用的内网模型，当前展示本地智能盘点'}

    try:
        from tools.intranet_llm import chat_completions, scrub_chat_messages
        call_cfg = dict(model_cfg)
        call_cfg['timeout_seconds'] = max(45, min(int(call_cfg.get('timeout_seconds') or 60), 90))
        # 思考型内网模型（如 Qwen3 / DeepSeek-R1）会消耗推理 token，需预留充足输出上限避免正文被截断
        configured_tokens = int(call_cfg.get('max_tokens') or 2048)
        call_cfg['max_tokens'] = max(2048, min(configured_tokens, 4096))
        messages = scrub_chat_messages(build_ai_briefing_messages(data))
        raw_reply = chat_completions(messages, cfg=call_cfg)
        cleaned = _strip_reasoning_tags(raw_reply)
        if not cleaned:
            return {'ok': False, 'skipped': False, 'reason': '内网模型返回内容为空，已降级展示本地盘点'}
        stamp = datetime.datetime.now().strftime('%H:%M')
        model_label = format_model_label(model_cfg.get('name'), model_cfg.get('model'))
        cache_payload = {
            'date': today_iso,
            'fingerprint': fingerprint,
            'text': cleaned,
            'model_name': model_label,
            'generated_at': stamp,
        }
        if cache_path is None:
            ensure_config_dir()
        _atomic_write_json(_cache_path(cache_path), cache_payload)
        return {
            'ok': True,
            'cached': False,
            'text': cleaned,
            'model_name': model_label,
            'generated_at': stamp,
        }
    except Exception as exc:
        return {
            'ok': False,
            'skipped': False,
            'reason': f'内网模型暂不可达（{str(exc)[:60]}），已展示本地智能盘点',
        }


def dashboard_briefing_snapshot(
    *,
    today: datetime.date | str | None = None,
    requirements: list[dict] | None = None,
    include_demo: bool = False,
) -> dict[str, Any]:
    """供首页主卡右侧「今日晨间简报舱」同步读取的零阻塞快照（只读本地统计与当日缓存）。"""
    settings = load_briefing_settings()
    briefing = build_morning_project_briefing(
        today=today,
        requirements=requirements,
        include_demo=include_demo,
    )
    cached = None if include_demo else get_cached_ai_analysis(briefing['date'], briefing['fingerprint'])
    ai_text = str(cached.get('text') or '').strip() if cached else ''
    return {
        'enabled': bool(settings['enabled']),
        'time': str(settings['time']),
        'weekdays_only': bool(settings['weekdays_only']),
        'ai_enabled': bool(settings['ai_enabled']),
        'headline': briefing['headline'],
        'local_summary': briefing['local_summary'],
        'local_bullets': briefing['local_bullets'][:3],
        'month_total': briefing['month_total'],
        'month_done': briefing['month_done'],
        'month_open': briefing['month_open'],
        'month_percent': briefing['month_percent'],
        'active_total': briefing['active_total'],
        'overdue_count': briefing['overdue_count'],
        'imminent_count': briefing['imminent_count'],
        'tp_incomplete_count': briefing['tp_incomplete_count'],
        'risk_count': briefing['risk_count'],
        'ai_text': ai_text,
        'ai_model': str(cached.get('model_name') or '') if cached else '',
        'ai_time': str(cached.get('generated_at') or '') if cached else '',
        'top_focus': [
            {
                'id': x['id'],
                'title': x['title'],
                'reason_tag': x['reason_tag'],
                'reason_tone': x['reason_tone'],
            }
            for x in (briefing.get('focus_items') or [])[:2]
        ],
    }
