# -*- coding: utf-8 -*-
"""日报持久化、提醒、资源图、草稿与 Markdown 导出。

- 历史正文：兼容纯文字段；富文本写入 *_html
- 图片：落在 data/daily_assets/{date}/，JSON 只存相对路径
- 草稿：data/daily_report_drafts.json，防闪退丢字
"""
from __future__ import annotations

import calendar
import datetime
import html
import json
import os
import re
import shutil
import uuid
from typing import Any

from config import (
    DAILY_ASSETS_DIR,
    DAILY_REPORT_DRAFTS_FILE,
    DAILY_REPORT_SETTINGS_FILE,
    DAILY_REPORTS_FILE,
    ensure_config_dir,
    local_data_dir,
)

REPORT_FIELDS = ('completed', 'issues', 'tomorrow', 'notes')
REPORT_FIELD_LABELS = {
    'completed': '今日完成',
    'issues': '问题与风险',
    'tomorrow': '明日计划',
    'notes': '备注',
}
QUICK_JOT_HOTKEY_OPTIONS = (
    'Alt+Shift+D',
    'Ctrl+Alt+D',
    'Alt+Q',
    'Ctrl+Shift+J',
    '',
)
DEFAULT_REMINDER = {
    'enabled': True,
    'time': '17:30',
    'noon_enabled': False,
    'noon_time': '12:00',
    'last_reminder_date': '',
    'last_noon_reminder_date': '',
    'snooze_until': '',
    'muted_date': '',
    'quick_jot_hotkey': 'Alt+Shift+D',
    'quick_jot_timestamp': False,
    # 历史树折叠偏好
    'history_collapsed_months': [],   # 当前月被用户折叠
    'history_expanded_months': [],    # 非当前月被用户展开
    'history_expand_pinned': True,
}

MAX_IMAGE_BYTES = 5 * 1024 * 1024
MAX_DAY_ASSETS_BYTES = 30 * 1024 * 1024
_IMAGE_EXTS = {'.png', '.jpg', '.jpeg', '.gif', '.webp', '.bmp'}


def load_json(path, default):
    try:
        with open(path, 'r', encoding='utf-8') as stream:
            value = json.load(stream)
        return value
    except (OSError, ValueError, TypeError):
        return default


def _atomic_write_json(target: str, payload) -> None:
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


def _read_entries(target, *, strict):
    try:
        with open(target, 'r', encoding='utf-8') as stream:
            value = json.load(stream)
        if not isinstance(value, dict) or any(not k or not isinstance(v, dict) for k, v in value.items()):
            raise ValueError('Invalid daily entries')
        return {k: normalize_report(v) for k, v in value.items()}
    except FileNotFoundError:
        return {}
    except (OSError, TypeError, ValueError) as exc:
        if strict:
            raise OSError('日报或草稿无法读取，已停止写入，请检查原文件。') from exc
        return {}


def load_reports(path=None, *, strict=False):
    return _read_entries(path or DAILY_REPORTS_FILE, strict=strict)


def save_reports(reports, path=None):
    target = path or DAILY_REPORTS_FILE
    if path is None:
        ensure_config_dir()
    else:
        os.makedirs(os.path.dirname(os.path.abspath(target)), exist_ok=True)
    payload = {}
    for key, report in (reports or {}).items():
        if not str(key):
            continue
        payload[str(key)] = normalize_report(report)
    _read_entries(target, strict=True)
    _atomic_write_json(target, payload)


def load_drafts(path=None, *, strict=False):
    return _read_entries(path or DAILY_REPORT_DRAFTS_FILE, strict=strict)


def save_drafts(drafts, path=None):
    target = path or DAILY_REPORT_DRAFTS_FILE
    if path is None:
        ensure_config_dir()
    else:
        os.makedirs(os.path.dirname(os.path.abspath(target)), exist_ok=True)
    payload = {str(k): normalize_report(v) for k, v in (drafts or {}).items() if str(k)}
    _read_entries(target, strict=True)
    _atomic_write_json(target, payload)


def plain_from_html(html_text: str) -> str:
    """粗粒度去标签，供检索与兼容字段。"""
    text = str(html_text or '')
    if not text:
        return ''
    # QTextEdit 空文档也会导出带 CSS 的完整 HTML，必须先丢掉 head/style
    text = re.sub(r'<style\b[^>]*>.*?</style>', '', text, flags=re.I | re.S)
    text = re.sub(r'<script\b[^>]*>.*?</script>', '', text, flags=re.I | re.S)
    text = re.sub(r'<head\b[^>]*>.*?</head>', '', text, flags=re.I | re.S)
    # 图片用占位
    text = re.sub(r'<img\b[^>]*>', ' [图片] ', text, flags=re.I)
    text = re.sub(r'<\s*br\s*/?>', '\n', text, flags=re.I)
    text = re.sub(r'</\s*p\s*>', '\n', text, flags=re.I)
    text = re.sub(r'</\s*div\s*>', '\n', text, flags=re.I)
    text = re.sub(r'<[^>]+>', '', text)
    text = html.unescape(text)
    text = re.sub(r'[ \t]+\n', '\n', text)
    text = re.sub(r'\n{3,}', '\n\n', text)
    return text.strip()


def plain_to_html(plain: str) -> str:
    """将纯文本按行转为简洁 HTML 段落，保持与 QTextEdit 往返一致。"""
    text = str(plain or '').strip()
    if not text:
        return ''
    return ''.join(f'<p>{html.escape(line)}</p>' for line in text.splitlines())


def _non_empty_lines(text: str) -> list[str]:
    return [line.strip() for line in str(text or '').splitlines() if line.strip()]


REPORT_LINE_NUMBER = re.compile(r'^\s*(\d+)(?:[、)）]|\.(?!\d))\s*')
_IMAGE_TEXT = re.compile(r'\[图片\]|\ufffc')


def _clean_note_line(line: str) -> str:
    text = str(line or '').strip().lstrip('-•*· ')
    return REPORT_LINE_NUMBER.sub('', text, count=1).strip()


def _note_match_text(line: str) -> str:
    return ' '.join(_IMAGE_TEXT.sub(' ', _clean_note_line(line)).split())


def normalize_report(report) -> dict:
    """统一日报条目：plain + html + assets。"""
    src = dict(report) if isinstance(report, dict) else {}
    out: dict[str, Any] = {}
    assets = []
    for item in src.get('assets') or []:
        text = str(item or '').replace('\\', '/').strip()
        if text:
            assets.append(text)
    out['assets'] = assets
    for key in REPORT_FIELDS:
        plain = str(src.get(key) or '').strip()
        html_key = f'{key}_html'
        html_val = str(src.get(html_key) or '').strip()
        if not html_val and plain:
            html_val = plain_to_html(plain)
        elif not plain and html_val:
            plain = plain_from_html(html_val)
        elif plain and html_val and '<img' not in html_val.lower():
            # 自愈历史上仅改纯文本未同步 HTML 的记录，避免日报富文本区漏显示
            if _non_empty_lines(plain) != _non_empty_lines(plain_from_html(html_val)):
                html_val = plain_to_html(plain)
        out[key] = plain
        out[html_key] = html_val
    out['updated_at'] = str(src.get('updated_at') or '')
    return out


def append_report_line(report: dict | None, field: str, text: str) -> dict:
    """向指定字段追加一行记录，并同步维护 *_html（保留已有插图）。"""
    if field not in REPORT_FIELDS:
        raise ValueError(f'unsupported report field: {field}')
    line = str(text or '').strip()
    entry = normalize_report(report or {})
    if not line:
        return entry
    existing = str(entry.get(field) or '').strip()
    prior = [part for part in _non_empty_lines(existing) if _note_match_text(part)]
    number = max([len(prior)] + [
        int(match[1]) for part in prior if (match := REPORT_LINE_NUMBER.match(part))
    ])
    additions = []
    for part in _non_empty_lines(line):
        match = REPORT_LINE_NUMBER.match(part)
        if match:
            number = max(number, int(match[1]))
        else:
            number += 1
            part = f'{number}. {part}'
        additions.append(part)
    new_plain = '\n'.join(([existing] if existing else []) + additions)
    entry[field] = new_plain

    html_key = f'{field}_html'
    existing_html = str(entry.get(html_key) or '').strip()
    if existing_html and '<img' in existing_html.lower():
        para = plain_to_html('\n'.join(additions))
        if re.search(r'</\s*body\s*>', existing_html, flags=re.I):
            entry[html_key] = re.sub(r'</\s*body\s*>', lambda match: para + match[0],
                                     existing_html, count=1, flags=re.I)
        else:
            entry[html_key] = existing_html + para
    else:
        entry[html_key] = plain_to_html(new_plain)
    return entry


def _remove_line_from_rich_html(html_val: str, target: str, occurrence: int) -> str | None:
    """只修改对应的叶子段落，文本和图片同段时保留所有标签。"""
    block_re = re.compile(
        r'<(p|div)\b[^>]*>((?:(?!</?(?:p|div)\b).)*)(</\1\s*>)', flags=re.I | re.S,
    )
    removed = False

    def _repl(match):
        nonlocal removed, occurrence
        if removed:
            return match.group(0)
        inner = match.group(2)
        segments = re.split(r'(<br\s*/?>)', inner, flags=re.I)
        for index in range(0, len(segments), 2):
            if _note_match_text(plain_from_html(segments[index])) != target:
                continue
            if occurrence:
                occurrence -= 1
                continue
            removed = True
            if len(segments) == 1 and '<img' not in inner.lower():
                return ''
            segments[index] = ''.join(re.findall(r"""<(?:[^'"<>]|"[^"]*"|'[^']*')+>""", segments[index]))
            opening = match[0][:match.start(2) - match.start()]
            return opening + ''.join(segments) + match[3]
        return match[0]

    updated = block_re.sub(_repl, html_val)
    return updated if removed else None


def remove_report_line(
    report: dict | None,
    *,
    text: str = '',
    field: str = '',
    line_index: int | None = None,
) -> tuple[dict, bool]:
    """从日报记录中删除指定一行，并同步更新 *_html。返回 (updated_entry, removed)。"""
    entry = normalize_report(report or {})
    target_raw = str(text or '').strip()
    target_visible = ' '.join(_IMAGE_TEXT.sub(' ', target_raw).split())
    target_texts = {target_visible}
    if line_index is None:
        target_texts.add(_note_match_text(target_raw))
    target_texts.discard('')

    if (field and field not in REPORT_FIELDS) or (line_index is not None and not field):
        return entry, False
    candidates = (field,) if field else REPORT_FIELDS

    if line_index is not None:
        if type(line_index) is not int and not (isinstance(line_index, str) and line_index.isdecimal()):
            return entry, False
        line_index = int(line_index)

    matches: list[tuple[str, list[str], int]] = []
    for candidate in candidates:
        raw_lines = str(entry.get(candidate) or '').splitlines()
        indexed = [i for i, line in enumerate(raw_lines) if _clean_note_line(line)]
        if line_index is not None:
            # 下标和文案任一过期，都不能改删另一行。
            indexed = [indexed[line_index]] if 0 <= line_index < len(indexed) else []
        for raw_i in indexed:
            raw_s = raw_lines[raw_i].strip()
            if _note_match_text(raw_s) in target_texts or (target_raw and raw_s == target_raw):
                matches.append((candidate, raw_lines, raw_i))
            elif not target_raw and line_index is not None:
                matches.append((candidate, raw_lines, raw_i))

    if len(matches) != 1:
        return entry, False
    candidate, raw_lines, drop_raw_idx = matches[0]
    html_key = f'{candidate}_html'
    existing_html = str(entry.get(html_key) or '').strip()
    kept = list(raw_lines)
    if existing_html and '<img' in existing_html.lower():
        clean_text = [_note_match_text(ln) for ln in raw_lines]
        target = clean_text[drop_raw_idx]
        if not target:
            return entry, False
        updated_html = _remove_line_from_rich_html(existing_html, target, clean_text[:drop_raw_idx].count(target))
        if updated_html is None:
            return entry, False
        kept[drop_raw_idx] = ' '.join(_IMAGE_TEXT.findall(kept[drop_raw_idx]))
        entry[html_key] = updated_html
    else:
        kept.pop(drop_raw_idx)
        if all(REPORT_LINE_NUMBER.match(ln) for ln in raw_lines if ln.strip()):
            index = 0
            for i, line in enumerate(kept):
                cleaned = _clean_note_line(line)
                if cleaned:
                    index += 1
                    kept[i] = f'{index}. {cleaned}'
                elif REPORT_LINE_NUMBER.match(line):
                    kept[i] = ''
        entry[html_key] = plain_to_html('\n'.join(kept))
    entry[candidate] = '\n'.join(kept).strip()
    return entry, True


def is_report_empty(report: dict | None) -> bool:
    """判断一条日报是否已无任何正文、计划、备注和插图。"""
    entry = normalize_report(report or {})
    if entry.get('assets'):
        return False
    for key in REPORT_FIELDS:
        if str(entry.get(key) or '').strip():
            return False
        if '<img' in str(entry.get(f'{key}_html') or '').lower():
            return False
    return True


def fields_snapshot(report: dict | None) -> dict:
    src = normalize_report(report or {})
    snap = {k: str(src.get(k) or '').strip() for k in REPORT_FIELDS}
    for k in REPORT_FIELDS:
        snap[f'{k}_html'] = str(src.get(f'{k}_html') or '').strip()
    return snap


_IMG_TAG_RE = re.compile(r'<img\b[^>]*>', re.I)
_IMG_ATTR_RE = re.compile(
    r'(src|width|height)\s*=\s*(?:"([^"]*)"|\'([^\']*)\'|([^\s>]+))',
    re.I,
)


def html_image_signature(html_text: str) -> tuple[tuple[str, str, str], ...]:
    """只比较插图路径和尺寸，忽略 Qt 导出的完整 HTML 外壳。"""
    sigs = []
    for tag in _IMG_TAG_RE.findall(str(html_text or '')):
        attrs = {}
        for match in _IMG_ATTR_RE.finditer(tag):
            key = match.group(1).lower()
            attrs[key] = match.group(2) or match.group(3) or match.group(4) or ''
        src = str(attrs.get('src') or '').replace('\\', '/')
        idx = src.lower().find('daily_assets/')
        if idx >= 0:
            src = src[idx:]
        sigs.append((src, str(attrs.get('width') or ''), str(attrs.get('height') or '')))
    return tuple(sigs)


def is_report_dirty(saved: dict | None, current: dict | None) -> bool:
    """比较用户可见正文和插图，不把 QTextEdit 重写 HTML 当成未保存。"""
    a = normalize_report(saved or {})
    b = normalize_report(current or {})
    for key in REPORT_FIELDS:
        if str(a.get(key) or '').strip() != str(b.get(key) or '').strip():
            return True
        if html_image_signature(a.get(f'{key}_html')) != html_image_signature(b.get(f'{key}_html')):
            return True
    return False


def normalize_hotkey_spec(value: Any) -> str:
    raw = str(value if value is not None else DEFAULT_REMINDER['quick_jot_hotkey']).strip()
    if not raw or raw.lower() in {'none', 'off', 'disabled', '关闭'}:
        return ''
    parts = [p.strip() for p in raw.replace(' ', '').split('+') if p.strip()]
    if len(parts) < 2:
        return DEFAULT_REMINDER['quick_jot_hotkey']
    mods = []
    key_token = ''
    for part in parts:
        low = part.lower()
        if low in ('ctrl', 'control'):
            if 'Ctrl' not in mods:
                mods.append('Ctrl')
        elif low == 'alt':
            if 'Alt' not in mods:
                mods.append('Alt')
        elif low == 'shift':
            if 'Shift' not in mods:
                mods.append('Shift')
        elif len(part) == 1 and part.isalnum():
            key_token = part.upper()
        else:
            return DEFAULT_REMINDER['quick_jot_hotkey']
    if not mods or not key_token:
        return DEFAULT_REMINDER['quick_jot_hotkey']
    ordered = [m for m in ('Ctrl', 'Alt', 'Shift') if m in mods]
    spec = '+'.join([*ordered, key_token])
    if spec == 'Ctrl+Shift+P':
        return DEFAULT_REMINDER['quick_jot_hotkey']
    return spec


def normalize_reminder(settings):
    result = dict(DEFAULT_REMINDER)
    if isinstance(settings, dict):
        result.update(settings)
    result['enabled'] = bool(result['enabled'])
    if not re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d', str(result['time'])):
        result['time'] = DEFAULT_REMINDER['time']
    result['noon_enabled'] = bool(result.get('noon_enabled', False))
    if not re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d', str(result.get('noon_time') or '')):
        result['noon_time'] = DEFAULT_REMINDER['noon_time']
    result['last_reminder_date'] = str(result.get('last_reminder_date', ''))[:10]
    result['last_noon_reminder_date'] = str(result.get('last_noon_reminder_date', ''))[:10]
    snooze = str(result.get('snooze_until') or '').strip()[:16]
    result['snooze_until'] = snooze if re.fullmatch(r'20\d{2}-\d{2}-\d{2}T\d{2}:\d{2}', snooze) else ''
    muted = str(result.get('muted_date') or '').strip()[:10]
    result['muted_date'] = muted if re.fullmatch(r'20\d{2}-\d{2}-\d{2}', muted) else ''
    result['quick_jot_hotkey'] = normalize_hotkey_spec(result.get('quick_jot_hotkey'))
    result['quick_jot_timestamp'] = bool(result.get('quick_jot_timestamp', False))
    def _month_list(value):
        raw = value if isinstance(value, list) else []
        return [
            str(m)[:7] for m in raw
            if re.fullmatch(r'20\d{2}-(0[1-9]|1[0-2])', str(m)[:7] or '')
        ]
    result['history_collapsed_months'] = _month_list(result.get('history_collapsed_months'))
    result['history_expanded_months'] = _month_list(result.get('history_expanded_months'))
    result['history_expand_pinned'] = bool(result.get('history_expand_pinned', True))
    return result


def load_reminder_settings(path=None):
    return normalize_reminder(load_json(path or DAILY_REPORT_SETTINGS_FILE, {}))


def save_reminder_settings(settings, path=None):
    target = path or DAILY_REPORT_SETTINGS_FILE
    if path is None:
        ensure_config_dir()
    else:
        os.makedirs(os.path.dirname(os.path.abspath(target)), exist_ok=True)
    normalized = normalize_reminder(settings)
    _atomic_write_json(target, normalized)
    return normalized


def check_due_reminder_slot(settings, now=None) -> str:
    """Return 'noon' or 'evening' when a scheduled daily prompt is due, else ''."""
    now = now or datetime.datetime.now()
    normalized = normalize_reminder(settings)
    if not normalized['enabled']:
        return ''
    today_iso = now.date().isoformat()
    if normalized['muted_date'] == today_iso:
        return ''
    now_stamp = now.strftime('%Y-%m-%dT%H:%M')
    if normalized['snooze_until'] and now_stamp < normalized['snooze_until']:
        return ''
    hhmm = now.strftime('%H:%M')
    if (
        normalized['enabled']
        and hhmm >= normalized['time']
        and normalized['last_reminder_date'] != today_iso
    ):
        return 'evening'
    if (
        normalized['noon_enabled']
        and hhmm >= normalized['noon_time']
        and hhmm < normalized['time']
        and normalized['last_noon_reminder_date'] != today_iso
    ):
        return 'noon'
    return ''


def mark_reminder_handled(
    settings,
    *,
    slot: str = 'evening',
    action: str = 'done',
    snooze_minutes: int = 30,
    now=None,
) -> dict:
    """Update reminder state after firing, snoozing, or muting for today."""
    now = now or datetime.datetime.now()
    updated = normalize_reminder(settings)
    today_iso = now.date().isoformat()
    if action == 'mute_today':
        updated['muted_date'] = today_iso
        updated['snooze_until'] = ''
        return updated
    if action == 'snooze':
        minutes = max(5, min(240, int(snooze_minutes or 30)))
        wake = now + datetime.timedelta(minutes=minutes)
        updated['snooze_until'] = wake.strftime('%Y-%m-%dT%H:%M')
        return updated
    updated['snooze_until'] = ''
    if slot == 'noon':
        updated['last_noon_reminder_date'] = today_iso
    else:
        updated['last_reminder_date'] = today_iso
    return updated


def is_reminder_due(settings, now=None):
    return bool(check_due_reminder_slot(settings, now=now))


def extract_day_items(report: dict | None) -> list[dict[str, Any]]:
    """Return all non-empty logged lines across all 4 daily report fields."""
    entry = normalize_report(report or {})
    tag_map = {
        'completed': '',
        'issues': '问题',
        'tomorrow': '明日计划',
        'notes': '备注',
    }
    items: list[dict[str, Any]] = []
    for field_name in ('completed', 'issues', 'tomorrow', 'notes'):
        block = str(entry.get(field_name) or '').strip()
        if not block:
            continue
        field_idx = 0
        for raw_line in block.splitlines():
            cleaned = _clean_note_line(raw_line)
            if not cleaned:
                continue
            items.append({
                'text': cleaned,
                'field': field_name,
                'field_label': REPORT_FIELD_LABELS.get(field_name, field_name),
                'tag': tag_map.get(field_name, ''),
                'index': field_idx,
            })
            field_idx += 1
    return items


def quick_jot_context(
    *,
    today: datetime.date | str | None = None,
    reports_path=None,
    drafts_path=None,
    requirements_path=None,
    settings_path=None,
) -> dict[str, Any]:
    """Assemble lightweight context for Quick Jot (active requirements, yesterday's plan, today's items)."""
    if isinstance(today, datetime.date):
        day_obj = today
    elif isinstance(today, str) and re.fullmatch(r'20\d{2}-\d{2}-\d{2}', today.strip()):
        day_obj = datetime.date.fromisoformat(today.strip())
    else:
        day_obj = datetime.date.today()
    today_key = day_obj.isoformat()
    yesterday_key = (day_obj - datetime.timedelta(days=1)).isoformat()

    reports = load_reports(reports_path)
    drafts = load_drafts(drafts_path)
    today_source = drafts.get(today_key) if today_key in drafts else reports.get(today_key)
    today_items = [
        {**item, 'source': 'draft' if today_key in drafts else 'report'}
        for item in extract_day_items(today_source)
    ]
    existing_texts = {item['text'] for item in today_items}

    yesterday_source = drafts.get(yesterday_key) if yesterday_key in drafts else reports.get(yesterday_key)
    yesterday_entry = normalize_report(yesterday_source or {})
    yesterday_plans: list[str] = []
    for line in str(yesterday_entry.get('tomorrow') or '').splitlines():
        cleaned = _clean_note_line(line)
        if cleaned and cleaned not in existing_texts and cleaned not in yesterday_plans:
            yesterday_plans.append(cleaned)
            if len(yesterday_plans) >= 6:
                break

    active_reqs: list[dict[str, str]] = []
    try:
        from tools.requirement_stages import ACTIVE_GROUPS, status_group
        from tools.requirements import load_requirements
        loaded_reqs = load_requirements(requirements_path)
        candidates = [
            item for item in (loaded_reqs or [])
            if isinstance(item, dict)
            and not item.get('is_demo')
            and status_group(item.get('status')) in ACTIVE_GROUPS
        ]
        candidates.sort(
            key=lambda r: str(r.get('updated_at') or r.get('created_at') or ''),
            reverse=True,
        )
        for req in candidates[:8]:
            title = str(req.get('title') or '').strip()
            code = str(req.get('code') or '').strip()
            display = title or code
            if not display:
                continue
            short = display if len(display) <= 14 else (display[:13] + '…')
            prefix_tag = f'【{title or code}】'
            active_reqs.append({
                'id': str(req.get('id') or ''),
                'code': code,
                'title': title,
                'short': short,
                'prefix': prefix_tag,
                'status': str(req.get('status') or ''),
            })
    except Exception:
        active_reqs = []

    reminder = load_reminder_settings(settings_path)
    return {
        'date': today_key,
        'today_items': today_items,
        'yesterday_plans': yesterday_plans,
        'active_requirements': active_reqs,
        'with_timestamp': bool(reminder.get('quick_jot_timestamp', False)),
        'hotkey': str(reminder.get('quick_jot_hotkey') or ''),
    }


def month_key(date_value: str) -> str:
    text = str(date_value or '')[:7]
    return text if re.fullmatch(r'20\d{2}-(0[1-9]|1[0-2])', text) else ''


def month_label(month: str, language: str = 'zh') -> str:
    key = month_key(month)
    if not key:
        return '未分组' if language == 'zh' else 'Ungrouped'
    if language == 'zh':
        y, m = key.split('-')
        return f'{y}年{int(m)}月'
    return key


def days_in_month(month: str) -> int:
    key = month_key(month)
    if not key:
        return 0
    y, m = key.split('-')
    return calendar.monthrange(int(y), int(m))[1]


def group_dates_by_month(dates) -> dict[str, list[str]]:
    groups: dict[str, list[str]] = {}
    for d in dates or []:
        key = str(d or '')[:10]
        if not re.fullmatch(r'20\d{2}-\d{2}-\d{2}', key):
            continue
        mk = month_key(key)
        groups.setdefault(mk, []).append(key)
    for mk in groups:
        groups[mk] = sorted(set(groups[mk]), reverse=True)
    return groups


def asset_dir_for(date_value: str, *, root=None) -> str:
    day = str(date_value or '')[:10]
    base = root or DAILY_ASSETS_DIR
    path = os.path.join(base, day)
    return path


def relative_asset_path(date_value: str, filename: str) -> str:
    day = str(date_value or '')[:10]
    name = os.path.basename(filename)
    return f'daily_assets/{day}/{name}'.replace('\\', '/')


def absolute_asset_path(rel: str, *, data_root=None) -> str:
    text = str(rel or '').replace('\\', '/').lstrip('/')
    root = data_root or local_data_dir()
    return os.path.normpath(os.path.join(root, text))


def day_assets_size(date_value: str, *, root=None) -> int:
    folder = asset_dir_for(date_value, root=root)
    total = 0
    if not os.path.isdir(folder):
        return 0
    for name in os.listdir(folder):
        path = os.path.join(folder, name)
        if os.path.isfile(path):
            try:
                total += os.path.getsize(path)
            except OSError:
                pass
    return total


def save_image_bytes(
    date_value: str,
    data: bytes,
    *,
    ext: str = '.png',
    root=None,
) -> str:
    """保存图片字节，返回相对 data 根的路径。超限抛 ValueError。"""
    raw = data or b''
    if not raw:
        raise ValueError('空图片')
    if len(raw) > MAX_IMAGE_BYTES:
        raise ValueError(f'单张图片不能超过 {MAX_IMAGE_BYTES // (1024 * 1024)}MB')
    if day_assets_size(date_value, root=root) + len(raw) > MAX_DAY_ASSETS_BYTES:
        raise ValueError(f'当日图片总量不能超过 {MAX_DAY_ASSETS_BYTES // (1024 * 1024)}MB')
    suffix = ext if str(ext).startswith('.') else f'.{ext}'
    suffix = suffix.lower()
    if suffix not in _IMAGE_EXTS:
        suffix = '.png'
    folder = asset_dir_for(date_value, root=root)
    os.makedirs(folder, exist_ok=True)
    name = f'{uuid.uuid4().hex}{suffix}'
    path = os.path.join(folder, name)
    with open(path, 'wb') as stream:
        stream.write(raw)
    return relative_asset_path(date_value, name)


def save_image_file(date_value: str, source_path: str, *, root=None) -> str:
    if not source_path or not os.path.isfile(source_path):
        raise ValueError('图片文件不存在')
    ext = os.path.splitext(source_path)[1].lower() or '.png'
    with open(source_path, 'rb') as stream:
        data = stream.read()
    return save_image_bytes(date_value, data, ext=ext, root=root)


def cleanup_day_assets(date_value: str, *, root=None) -> None:
    folder = asset_dir_for(date_value, root=root)
    if os.path.isdir(folder):
        shutil.rmtree(folder, ignore_errors=True)


def collect_asset_refs_from_html(html_text: str) -> list[str]:
    """从 HTML 中提取 daily_assets/ 相对路径。"""
    text = str(html_text or '')
    found = re.findall(r'daily_assets/[0-9]{4}-[0-9]{2}-[0-9]{2}/[^"\'\s>]+', text, flags=re.I)
    # file:/// 绝对路径也尝试归一
    for match in re.findall(r'src=["\']([^"\']+)["\']', text, flags=re.I):
        norm = match.replace('\\', '/')
        idx = norm.lower().find('daily_assets/')
        if idx >= 0:
            found.append(norm[idx:])
    # 去重保序
    out = []
    seen = set()
    for item in found:
        key = item.replace('\\', '/')
        if key not in seen:
            seen.add(key)
            out.append(key)
    return out


def report_markdown(date_value, report, *, data_root=None):
    labels = (
        ('completed', '今日完成'),
        ('issues', '问题与风险'),
        ('tomorrow', '明日计划'),
        ('notes', '备注'),
    )
    normalized = normalize_report(report)
    root = data_root or local_data_dir()
    lines = [f'# 工作日报 · {date_value}']
    for key, label in labels:
        html_val = normalized.get(f'{key}_html') or ''
        plain = normalized.get(key) or ''
        lines.extend(('', f'## {label}'))
        if html_val and '<img' in html_val.lower():
            # 简易：段落文本 + 图片链接
            body = plain or plain_from_html(html_val) or '无'
            lines.append(body)
            for rel in collect_asset_refs_from_html(html_val):
                abs_path = absolute_asset_path(rel, data_root=root)
                lines.append(f'![图片]({abs_path})')
        else:
            lines.append(plain or '无')
    return '\n'.join(lines).strip() + '\n'


_LEADING_JOT_TIME_RE = re.compile(r'^\[(?:[01]\d|2[0-3]):[0-5]\d\]\s*')
_REQ_TAG_PREFIX_RE = re.compile(r'^【([^】]{1,80})】\s*(.*)$')


def _coerce_date(value: datetime.date | str | None, fallback: datetime.date | None = None) -> datetime.date:
    if isinstance(value, datetime.datetime):
        return value.date()
    if isinstance(value, datetime.date):
        return value
    raw = str(value or '').strip()[:10]
    if re.fullmatch(r'20\d{2}-\d{2}-\d{2}', raw):
        try:
            return datetime.date.fromisoformat(raw)
        except ValueError:
            pass
    return fallback or datetime.date.today()


def period_date_range(
    preset: str = 'this_week',
    reference_date: datetime.date | str | None = None,
) -> tuple[datetime.date, datetime.date]:
    """Return (start_date, end_date) for common weekly/monthly report presets."""
    ref = _coerce_date(reference_date)
    mode = str(preset or 'this_week').strip().lower()
    if mode == 'last_week':
        this_monday = ref - datetime.timedelta(days=ref.weekday())
        start = this_monday - datetime.timedelta(days=7)
        return start, start + datetime.timedelta(days=6)
    if mode == 'this_month':
        start = ref.replace(day=1)
        last_day = calendar.monthrange(ref.year, ref.month)[1]
        return start, ref.replace(day=last_day)
    if mode == 'last_month':
        first_this = ref.replace(day=1)
        last_prev = first_this - datetime.timedelta(days=1)
        return last_prev.replace(day=1), last_prev
    # default: this_week (Monday ~ Sunday)
    start = ref - datetime.timedelta(days=ref.weekday())
    return start, start + datetime.timedelta(days=6)


def _strip_jot_timestamp(line: str) -> str:
    cleaned = _clean_note_line(line)
    return _LEADING_JOT_TIME_RE.sub('', cleaned).strip()


def aggregate_period_report(
    reports: dict | None,
    start_date: datetime.date | str,
    end_date: datetime.date | str,
    *,
    drafts: dict | None = None,
    title: str = '',
) -> dict[str, Any]:
    """Aggregate daily reports & drafts across a date range, grouped by 【需求名】."""
    start = _coerce_date(start_date)
    end = _coerce_date(end_date, fallback=start)
    if start > end:
        start, end = end, start

    reports_map = reports if isinstance(reports, dict) else {}
    drafts_map = drafts if isinstance(drafts, dict) else {}

    group_order: list[str] = []
    grouped_completed: dict[str, list[str]] = {}
    general_items: list[str] = []
    issues: list[str] = []
    notes: list[str] = []
    latest_tomorrow: list[str] = []
    days_logged: list[str] = []

    def _append_unique(bucket: list[str], item: str) -> None:
        norm = re.sub(r'\s+', ' ', item).strip()
        if not norm:
            return
        if not any(re.sub(r'\s+', ' ', existing).strip() == norm for existing in bucket):
            bucket.append(item.strip())

    span_days = min(370, (end - start).days + 1)
    for offset in range(span_days):
        day_key = (start + datetime.timedelta(days=offset)).isoformat()
        raw_entry = drafts_map.get(day_key) if day_key in drafts_map else reports_map.get(day_key)
        if not raw_entry:
            continue
        entry = normalize_report(raw_entry)
        if is_report_empty(entry):
            continue
        days_logged.append(day_key)

        for raw_line in str(entry.get('completed') or '').splitlines():
            text = _strip_jot_timestamp(raw_line)
            if not text:
                continue
            tag_match = _REQ_TAG_PREFIX_RE.match(text)
            if tag_match:
                req_tag = tag_match.group(1).strip()
                rest = _clean_note_line(tag_match.group(2))
                if not rest:
                    rest = f'推进【{req_tag}】相关工作'
                if req_tag not in grouped_completed:
                    grouped_completed[req_tag] = []
                    group_order.append(req_tag)
                _append_unique(grouped_completed[req_tag], rest)
            else:
                _append_unique(general_items, text)

        for raw_line in str(entry.get('issues') or '').splitlines():
            text = _strip_jot_timestamp(raw_line)
            if text and text != '无':
                _append_unique(issues, text)

        day_plans: list[str] = []
        for raw_line in str(entry.get('tomorrow') or '').splitlines():
            text = _strip_jot_timestamp(raw_line)
            if text and text != '无':
                _append_unique(day_plans, text)
        if day_plans:
            latest_tomorrow = day_plans

        for raw_line in str(entry.get('notes') or '').splitlines():
            text = _strip_jot_timestamp(raw_line)
            if text and text != '无':
                _append_unique(notes, text)

    requirement_groups = [
        {'tag': tag, 'items': grouped_completed[tag]}
        for tag in group_order
        if grouped_completed.get(tag)
    ]
    total_completed = sum(len(g['items']) for g in requirement_groups) + len(general_items)

    range_label = f'{start.isoformat()} ~ {end.isoformat()}'
    heading = str(title or '').strip() or (
        '工作周报' if (end - start).days <= 7 else '阶段工作汇总'
    )

    # 1. Markdown 格式
    md_lines = [f'# {heading}（{range_label}）', '']
    md_lines.append('## 一、重点工作产出')
    if not requirement_groups and not general_items:
        md_lines.append('- 暂无记录')
    else:
        for group in requirement_groups:
            md_lines.append(f"### 【{group['tag']}】")
            for idx, item in enumerate(group['items'], 1):
                md_lines.append(f'{idx}. {item}')
            md_lines.append('')
        if general_items:
            if requirement_groups:
                md_lines.append('### 日常推进与排查支撑')
            for idx, item in enumerate(general_items, 1):
                md_lines.append(f'{idx}. {item}')
            md_lines.append('')

    md_lines.append('## 二、问题与风险')
    if issues:
        for idx, item in enumerate(issues, 1):
            md_lines.append(f'{idx}. {item}')
    else:
        md_lines.append('- 无阻塞风险')
    md_lines.append('')

    md_lines.append('## 三、下阶段计划')
    if latest_tomorrow:
        for idx, item in enumerate(latest_tomorrow, 1):
            md_lines.append(f'{idx}. {item}')
    else:
        md_lines.append('- 按计划持续推进在途需求与联调验证')

    if notes:
        md_lines.extend(['', '## 四、补充备注'])
        for item in notes:
            md_lines.append(f'- {item}')

    markdown_text = '\n'.join(md_lines).strip() + '\n'

    # 2. 纯文本格式（适合直接粘贴到内网 OA / 企业微信 / 邮件）
    txt_lines = [f'【{heading}】{range_label}', '']
    txt_lines.append('一、重点工作产出')
    if not requirement_groups and not general_items:
        txt_lines.append('  暂无记录')
    else:
        sec_idx = 1
        for group in requirement_groups:
            txt_lines.append(f"{sec_idx}. 【{group['tag']}】")
            for sub_idx, item in enumerate(group['items'], 1):
                txt_lines.append(f'   ({sub_idx}) {item}')
            sec_idx += 1
        if general_items:
            if requirement_groups:
                txt_lines.append(f'{sec_idx}. 日常推进与排查支撑')
                for sub_idx, item in enumerate(general_items, 1):
                    txt_lines.append(f'   ({sub_idx}) {item}')
            else:
                for sub_idx, item in enumerate(general_items, 1):
                    txt_lines.append(f'{sub_idx}. {item}')
    txt_lines.append('')
    txt_lines.append('二、问题与风险')
    if issues:
        for idx, item in enumerate(issues, 1):
            txt_lines.append(f'{idx}. {item}')
    else:
        txt_lines.append('无')
    txt_lines.append('')
    txt_lines.append('三、下阶段计划')
    if latest_tomorrow:
        for idx, item in enumerate(latest_tomorrow, 1):
            txt_lines.append(f'{idx}. {item}')
    else:
        txt_lines.append('按计划推进在途需求与日常支撑')
    if notes:
        txt_lines.extend(['', '四、补充备注'])
        for idx, item in enumerate(notes, 1):
            txt_lines.append(f'{idx}. {item}')

    plain_text = '\n'.join(txt_lines).strip() + '\n'

    return {
        'start_date': start.isoformat(),
        'end_date': end.isoformat(),
        'days_logged': days_logged,
        'days_count': len(days_logged),
        'total_completed': total_completed,
        'requirement_groups': requirement_groups,
        'general_items': general_items,
        'issues': issues,
        'next_plans': latest_tomorrow,
        'notes': notes,
        'markdown': markdown_text,
        'plain_text': plain_text,
    }
