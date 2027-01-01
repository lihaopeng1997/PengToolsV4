# -*- coding: utf-8 -*-
import calendar
import datetime
import json
import os
import re
import threading
import uuid

from config import REQUIREMENTS_FILE, atomic_write_json, ensure_config_dir
from tools.svn_workspace import month_end_date


def valid_iso_date(value: object) -> str:
    """检验是否为有效 YYYY-MM-DD 日期字符串。"""
    if not value:
        return ''
    text = str(value).strip()[:10]
    try:
        datetime.date.fromisoformat(text)
    except ValueError:
        return ''
    return text


def valid_year_month(value: object) -> str:
    """检验并规范化年月字符串为 YYYY-MM；无效返回空串。"""
    if not value:
        return ''
    text = str(value).strip()
    m = re.fullmatch(r'(20\d{2})[-/.](0?[1-9]|1[0-2])(?:[-/.]\d{1,2})?', text)
    if m:
        return f'{int(m.group(1)):04d}-{int(m.group(2)):02d}'
    m = re.fullmatch(r'(20\d{2})年(0?[1-9]|1[0-2])月?', text)
    if m:
        return f'{int(m.group(1)):04d}-{int(m.group(2)):02d}'
    return ''


def update_release_date_month(current_date: str, target_month: str) -> str:
    """更新日期的年份和月份为 target_month (格式 'YYYY-MM')，保持日不变。
    如果目标月份的天数少于原日期的日 (例如 2026-01-31 拖到 2026-02)，
    则自动 clamp 到目标月份的最后一天 (2026-02-28，闰年 2026-02-29)。
    若 target_month 无效，则返回原 current_date。
    """
    if not target_month:
        return ''
    try:
        parts = str(target_month).strip().split('-')
        year = int(parts[0])
        month = int(parts[1])
    except (ValueError, IndexError):
        return str(current_date or '')

    orig_day = 1
    if current_date:
        try:
            date_parts = str(current_date).strip().split('-')
            if len(date_parts) >= 3:
                orig_day = int(date_parts[2][:2])
        except (ValueError, IndexError):
            orig_day = 1

    _, max_days = calendar.monthrange(year, month)
    day = max(1, min(orig_day, max_days))
    return f"{year:04d}-{month:02d}-{day:02d}"


def batch_update_release_schedule(
    requirements,
    requirement_ids,
    *,
    mode: str,
    release_date: str = '',
    online_month: str = '',
    now: str | None = None,
) -> tuple[list[dict], int]:
    """批量修改多条需求的上线日期或上线月份，返回 (新列表, 实际变更条数)。

    mode:
      - 'date' : 统一设置 actual_release_date / actual_online_date 为有效 YYYY-MM-DD，
                 online_month 同步为 YYYY-MM。
      - 'month': 统一调整到目标 YYYY-MM；已有具体上线日的需求保持原“日”顺延
                 (update_release_date_month)，无具体日期的仅设置 online_month。
      - 'clear': 清空上线日期与上线月份，归入未分月。
    """
    ids = {str(rid or '') for rid in (requirement_ids or ()) if str(rid or '')}
    updated_list = [dict(item) if isinstance(item, dict) else item for item in (requirements or ())]
    if not ids:
        return updated_list, 0

    clean_mode = str(mode or '').strip().lower()
    if clean_mode == 'date':
        target_date = valid_iso_date(release_date)
        if not target_date:
            raise ValueError('上线日期格式不正确，应为 YYYY-MM-DD')
        target_month = target_date[:7]
    elif clean_mode == 'month':
        target_month = valid_year_month(online_month)
        if not target_month:
            raise ValueError('上线月份格式不正确，应为 YYYY-MM')
        target_date = ''
    elif clean_mode == 'clear':
        target_date = ''
        target_month = ''
    else:
        raise ValueError(f'不支持的批量修改模式：{mode}')

    stamp = str(now or datetime.datetime.now().isoformat(timespec='seconds'))
    changed = 0
    for item in updated_list:
        if not isinstance(item, dict) or str(item.get('id') or '') not in ids:
            continue
        cur_date = valid_iso_date(item.get('actual_release_date')) or valid_iso_date(item.get('actual_online_date'))
        cur_month = cur_date[:7] if cur_date else valid_year_month(item.get('online_month'))
        if clean_mode == 'date':
            new_date = target_date
            new_month = target_month
        elif clean_mode == 'month':
            new_date = update_release_date_month(cur_date, target_month) if cur_date else ''
            new_month = new_date[:7] if new_date else target_month
        else:
            new_date = ''
            new_month = ''
        if new_date != cur_date or new_month != cur_month:
            item['actual_release_date'] = new_date
            item['actual_online_date'] = new_date
            item['online_month'] = new_month
            item['updated_at'] = stamp
            changed += 1
    return updated_list, changed


CATEGORIES = ('功能需求', '缺陷优化', '接口联动', '数据变更', '配置调整', '其他')
STATUSES = (
    '待分析', '待开发', '开发中', '待测试', '集成测试',
    '用户测试', '模拟测试', '待上线', '已上线', '暂停',
)
PRIORITIES = ('普通', '重要', '紧急')

# key, 树节点短名, 对话框全名（适用项名称，≠完成状态）
FLAG_DEFS = (
    ('has_sql', 'SQL', '涉及 SQL'),
    ('needs_peripheral_upgrade', '周边', '通知周边系统'),
    ('needs_interface_update', '接口', '更新接口文档'),
    ('temporary_upgrade', '临时', '临时/紧急升级'),
)

# 详情「完成标记」按钮展示名（与 FLAG_DEFS 的 key 对应）
FLAG_CHIP_LABELS = {
    'has_sql': 'SQL',
    'needs_peripheral_upgrade': '周边通知',
    'needs_interface_update': '接口文档',
    'temporary_upgrade': '临时升级',
}

CATEGORY_KEYWORDS = {
    '缺陷优化': ('bug', '缺陷', '修复', '异常', '报错', '优化'),
    '接口联动': ('接口', 'api', '联调', '报文', '周边系统', '服务调用'),
    '数据变更': ('sql', '数据库', '表结构', '字段', 'ddl', 'dml', '数据修复'),
    '配置调整': ('配置', '参数', '开关', '字典', '菜单', '权限'),
    '功能需求': ('需求', '功能', '新增', '改造', '支持', '实现'),
}

# 系统别名 → 配置名；匹配标题/描述/路径/SVN/SQL 时用
SYSTEM_HINTS = (
    ('车险承保中心', (
        '车险承保中心', '车险承保', '承保中心', 'prpcar', 'autocore', 'sitautocore',
        '出单', '保单', '随车', '车险部', '团车', '非车随车',
    )),
    ('客户信息平台（ECIF）', (
        '客户信息平台（ecif）', '客户信息平台', '客户信息', 'ecif', 'sitecif', '客户平台',
    )),
    ('数据字典', ('数据字典', 'permission', 'sitpermission', '字典管理')),
    ('统一监管接入平台', ('统一监管接入平台', '监管接入', '监管报送', 'relt', 'sitrelt', '统一监管')),
    ('共享中心', ('共享中心', 'sharingcenter', 'sharing', '共享平台')),
)

SQL_TOKEN_RE = re.compile(r'(?i)\b(select|insert|update|delete|merge|create|alter|drop|comment|grant|truncate)\b')
PERIPHERAL_RE = re.compile(r'周边|外围|同步升级|联动升级|通知.*系统|下游系统|上游系统')
TEMPORARY_RE = re.compile(r'临时升级|紧急上线|热修复|hotfix|临时方案|紧急修复', re.I)
INTERFACE_RE = re.compile(r'接口|api|报文|联调|接口文档|swagger|wsdl', re.I)


def flag_is_active(requirement, key):
    if key == 'has_sql':
        return bool(requirement.get('has_sql') or requirement.get('sql_parts'))
    return bool(requirement.get(key))


def active_flags(requirement):
    return [(key, short, full) for key, short, full in FLAG_DEFS if flag_is_active(requirement, key)]


def normalize_flag_done(requirement):
    done = requirement.get('flag_done')
    if not isinstance(done, dict):
        done = {}
    cleaned = {}
    for key, _short, _full in FLAG_DEFS:
        cleaned[key] = bool(done.get(key)) if flag_is_active(requirement, key) else False
    requirement['flag_done'] = cleaned
    return cleaned


def flag_status_text(requirement):
    """左侧树用：待完成 / 已完成文字，不依赖红绿点。"""
    parts = []
    done = normalize_flag_done(requirement)
    for key, short, _full in active_flags(requirement):
        state = '已完成' if done.get(key) else '待完成'
        parts.append(f'{short}·{state}')
    return '  '.join(parts) if parts else '○ 无上线事项'


def flag_chip_text(key, is_done: bool) -> str:
    label = FLAG_CHIP_LABELS.get(key) or key
    mark = '✓' if is_done else '○'
    state = '已完成' if is_done else '待完成'
    return f'{mark} {label} · {state}'


# 测试任务点：只认列表行，不把普通段落拆成条目
_TEST_POINT_MAX_LEN = 160
_TEST_POINT_LIST_RE = re.compile(
    r'^\s*(?:'
    r'(?:[-*•·□☐☑✓✔])\s+'
    r'|\[(?: |x|X|✓)\]\s+'
    r'|\d+[\.、\)]\s*'
    r')(.+?)\s*$'
)
_TEST_POINT_DONE_PREFIX_RE = re.compile(r'^\s*(?:☑|✓|✔|\[(?:x|X|✓)\])')


def normalize_test_points(value):
    """把任意输入收成 [{id, text, done}]；非法/空文案丢弃。"""
    items = []
    seen_ids = set()
    if not isinstance(value, list):
        return items
    for raw in value:
        existing_id = ''
        if isinstance(raw, str):
            text = raw.strip()
            done = False
        elif isinstance(raw, dict):
            text = str(raw.get('text') or '').strip()
            done = bool(raw.get('done'))
            existing_id = str(raw.get('id') or '').strip()
        else:
            continue
        if not text:
            continue
        point_id = existing_id or uuid.uuid4().hex
        if point_id in seen_ids:
            point_id = uuid.uuid4().hex
        seen_ids.add(point_id)
        items.append({'id': point_id, 'text': text, 'done': done})
    return items


def extract_test_points_from_text(text):
    """从需求说明中识别列表行。普通段落、过长行不提取。"""
    points = []
    seen = set()
    for raw in str(text or '').splitlines():
        match = _TEST_POINT_LIST_RE.match(raw)
        if not match:
            continue
        body = match.group(1).strip()
        if not body or len(body) > _TEST_POINT_MAX_LEN:
            continue
        key = body.casefold()
        if key in seen:
            continue
        seen.add(key)
        points.append({
            'id': uuid.uuid4().hex,
            'text': body,
            'done': bool(_TEST_POINT_DONE_PREFIX_RE.match(raw)),
        })
    return points


def test_points_progress(points):
    items = normalize_test_points(points)
    total = len(items)
    done = sum(1 for item in items if item.get('done'))
    return done, total


def test_points_button_text(points, zh=True):
    done, total = test_points_progress(points)
    if total <= 0:
        return '测试点' if zh else 'Tests'
    return f'{done}/{total}'


def save_requirement_test_points(requirement_id, points, path=None):
    """即时写回测试点，不改需求业务状态。"""
    normalized = normalize_test_points(points)

    def _apply(item):
        item['test_points'] = normalized

    return update_requirement_by_id(requirement_id, _apply, path=path)


def _clean_system_name(value):
    return str(value or '').strip()


def requirement_systems(item):
    """权威系统列表：优先 systems，否则回退旧字段 system。"""
    if not isinstance(item, dict):
        return []
    names = []
    raw = item.get('systems')
    if isinstance(raw, (list, tuple)):
        for value in raw:
            name = _clean_system_name(value)
            if name and name not in names:
                names.append(name)
    if not names:
        name = _clean_system_name(item.get('system'))
        if name:
            names.append(name)
    return names


def requirement_matches_system(item, name):
    wanted = _clean_system_name(name)
    if not wanted:
        return True
    return wanted in requirement_systems(item)


def systems_display_text(item, empty='未选系统'):
    names = requirement_systems(item)
    return '、'.join(names) if names else empty


def binding_for(item, name):
    name = _clean_system_name(name)
    bindings = item.get('system_bindings') if isinstance(item, dict) else None
    raw = bindings.get(name) if isinstance(bindings, dict) else None
    if not isinstance(raw, dict):
        raw = {}
    svn = str(raw.get('svn_url') or '').strip()
    dev = str(raw.get('dev_local_path') or '').strip()
    names = requirement_systems(item) if isinstance(item, dict) else []
    if name and names and name == names[0] and isinstance(item, dict):
        svn = svn or str(item.get('svn_url') or '').strip()
        dev = dev or str(item.get('dev_local_path') or '').strip()
    return {'svn_url': svn, 'dev_local_path': dev}


def sync_system_fields(item):
    """systems 与旧字段 system / 顶层 svn_url / dev_local_path 双写对齐。"""
    if not isinstance(item, dict):
        return item
    names = requirement_systems(item)
    item['systems'] = list(names)
    item['system'] = names[0] if names else ''
    previous = item.get('system_bindings')
    if not isinstance(previous, dict):
        previous = {}
    cleaned = {}
    for name in names:
        bound = binding_for({**item, 'system_bindings': previous}, name)
        cleaned[name] = {
            'svn_url': bound['svn_url'],
            'dev_local_path': bound['dev_local_path'],
        }
    item['system_bindings'] = cleaned
    if item['system']:
        primary = cleaned.get(item['system']) or {}
        item['svn_url'] = str(primary.get('svn_url') or '').strip()
        item['dev_local_path'] = str(primary.get('dev_local_path') or '').strip()
    return item


def explode_requirement_for_release(item):
    """一条需求按系统展开为发版行；无系统时仍返回一行（系统空）。"""
    source = dict(item or {})
    names = requirement_systems(source)
    if not names:
        row = dict(source)
        row['system'] = ''
        row['_release_system'] = ''
        return [row]
    rows = []
    for name in names:
        row = dict(source)
        bound = binding_for(source, name)
        row['system'] = name
        row['svn_url'] = bound['svn_url']
        row['dev_local_path'] = bound['dev_local_path']
        row['_release_system'] = name
        rows.append(row)
    return rows


def apply_release_system_writeback(source, system_name, *, svn_url=None, release_scope=None):
    """发版表改某一系统时，只回写该系统绑定，不覆盖整条 systems。"""
    if not isinstance(source, dict):
        return source
    name = _clean_system_name(system_name)
    sync_system_fields(source)
    if name:
        if name not in source['systems']:
            source['systems'].append(name)
        bindings = source.setdefault('system_bindings', {})
        current = dict(bindings.get(name) or {}) if isinstance(bindings.get(name), dict) else {}
        if svn_url is not None:
            current['svn_url'] = str(svn_url or '').strip()
        current.setdefault('dev_local_path', str(current.get('dev_local_path') or '').strip())
        bindings[name] = current
    if release_scope is not None:
        source['release_scope'] = str(release_scope or '').strip() or '后端：全部'
    return sync_system_fields(source)


def sql_part_system(part):
    if not isinstance(part, dict):
        return ''
    return _clean_system_name(part.get('system'))


def unassigned_sql_parts(item):
    return [
        part for part in ((item or {}).get('sql_parts') or [])
        if isinstance(part, dict) and not sql_part_system(part)
    ]


def has_unassigned_sql_when_multi_system(item):
    return len(requirement_systems(item)) > 1 and bool(unassigned_sql_parts(item))


def sql_parts_for_system(item, system_name):
    names = requirement_systems(item)
    wanted = _clean_system_name(system_name)
    allow_unassigned = len(names) <= 1
    result = []
    for part in ((item or {}).get('sql_parts') or []):
        if not isinstance(part, dict):
            continue
        assigned = sql_part_system(part)
        if assigned:
            if assigned == wanted:
                result.append(part)
        elif allow_unassigned:
            result.append(part)
    return result


def merged_sql_for_system(requirement, system_name):
    blocks = []
    for part in sql_parts_for_system(requirement, system_name):
        content = str(part.get('content', '')).strip()
        if content:
            blocks.append(f"-- 需求 SQL：{part.get('name', '未命名.sql')}\n{content}")
    return '\n\n'.join(blocks)


def clear_workspace_binding(item):
    """用户主动解绑资料目录：路径与目录衍生字段一并清空，避免保存后看起来仍已绑定。"""
    if not isinstance(item, dict):
        return item
    item['local_path'] = ''
    item['workspace_kind'] = ''
    item['file_count'] = 0
    item['svn_revision'] = ''
    item['svn_status'] = ''
    item['svn_locks'] = {}
    item['source_modified_at'] = ''
    return item


def normalize_requirement(requirement):
    raw = requirement if isinstance(requirement, dict) else {}
    item = dict(raw)
    # 保留 id，避免保存后无法回写同一条
    if not item.get('id'):
        item['id'] = uuid.uuid4().hex
    for key, _short, _full in FLAG_DEFS:
        if key == 'has_sql':
            item['has_sql'] = bool(item.get('has_sql') or item.get('sql_parts'))
        else:
            item[key] = bool(item.get(key))
    if not isinstance(item.get('sql_parts'), list):
        item['sql_parts'] = []
    cleaned_parts = []
    for part in item['sql_parts']:
        if not isinstance(part, dict):
            continue
        entry = dict(part)
        entry['system'] = sql_part_system(entry)
        cleaned_parts.append(entry)
    item['sql_parts'] = cleaned_parts
    if not isinstance(item.get('source_files'), list):
        item['source_files'] = []
    if item.get('title') is None:
        item['title'] = ''
    primary_code, extra_from_code = parse_code_input(item.get('code', ''))
    item['code'] = primary_code
    has_related_key = 'related_codes' in raw
    seed_related = list(extra_from_code)
    if has_related_key:
        seed_related.extend(normalize_related_codes('', raw.get('related_codes')))
    elif not raw.get('related_codes_manual'):
        # 兼容历史台账：未保存过 related_codes 时，从目录名/文档名/导入说明首行自动补全关联编号（不触发磁盘扫描）
        auto_sources = [item.get('title', '')]
        local_path = str(item.get('local_path') or '').strip()
        if local_path:
            auto_sources.append(os.path.basename(local_path.rstrip('/\\')))
        for part in item['source_files']:
            if isinstance(part, dict) and part.get('name'):
                auto_sources.append(str(part.get('name')))
        desc_first = str(item.get('description') or '').lstrip().splitlines()[:1]
        if desc_first and desc_first[0].startswith('从本地需求目录扫描导入：'):
            auto_sources.append(desc_first[0])
        seed_related.extend(extract_requirement_codes(*auto_sources))
    item['related_codes'] = normalize_related_codes(item['code'], seed_related)
    if item.get('related_codes_manual'):
        item['related_codes_manual'] = True
    else:
        item.pop('related_codes_manual', None)
    item['platform_pending'] = bool(item.get('platform_pending', False))
    item['platform_note'] = str(item.get('platform_note') or '').strip()[:120]
    item['platform_updated_at'] = str(item.get('platform_updated_at') or '').strip()[:19]
    item['pinned'] = bool(item.get('pinned'))
    if item['pinned']:
        item['pinned_at'] = str(item.get('pinned_at') or '')
    else:
        item.pop('pinned_at', None)
    actual_date = valid_iso_date(item.get('actual_release_date')) or valid_iso_date(item.get('actual_online_date'))
    # 旧数据平滑迁移：若无 actual date，从旧计划日期中恢复，绝不丢弃历史日期
    if not actual_date:
        actual_date = (
            valid_iso_date(item.get('planned_online_date'))
            or valid_iso_date(item.get('planned_release_date'))
            or valid_iso_date(item.get('plan_release_date'))
        )
    item['actual_release_date'] = actual_date
    item['actual_online_date'] = actual_date
    item['online_month'] = actual_date[:7] if actual_date else valid_year_month(item.get('online_month'))
    # 彻底永久移除 is_monthly_release 与计划上线日期，不得写入正式数据
    item.pop('is_monthly_release', None)
    item.pop('planned_release_date', None)
    item.pop('planned_online_date', None)
    item.pop('plan_release_date', None)
    item['svn_url'] = str(item.get('svn_url') or '').strip()
    item['local_path'] = str(item.get('local_path') or '').strip()
    item['dev_local_path'] = str(item.get('dev_local_path') or '').strip()
    if not item['local_path']:
        clear_workspace_binding(item)
    sync_system_fields(item)
    normalize_flag_done(item)
    item['test_points'] = normalize_test_points(item.get('test_points'))
    return item


_ledger_write_lock = threading.Lock()


def _ledger_bytes(target):
    try:
        with open(target, 'rb') as stream:
            return stream.read()
    except FileNotFoundError:
        return None


class _RequirementLedger(list):
    """保留原始字节，只有磁盘内容变化时才重新解析旧版本作比对。"""

    def __init__(self, rows, target, source=None):
        super().__init__(rows)
        self.target = os.path.normcase(os.path.abspath(target))
        self.source = source


def load_requirements(path=None, *, strict=False):
    target = path or REQUIREMENTS_FILE
    try:
        source = _ledger_bytes(target)
        value = [] if source is None else json.loads(source.decode('utf-8'))
        if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
            raise ValueError('Invalid requirements ledger')
        return _RequirementLedger((normalize_requirement(item) for item in value), target, source)
    except (OSError, ValueError, TypeError, RecursionError) as exc:
        if strict:
            raise OSError('需求台账读取失败或格式异常，已停止写入，请检查原文件。') from exc
        return []
    finally:
        # 磁盘台账变化后，旧搜索语料不可靠
        if path is None or path == REQUIREMENTS_FILE:
            clear_requirement_search_cache()


def _merge_ledger_changes(base, candidate, latest):
    """仅合入本次修改的记录。同一需求被双方改动时保留磁盘版本并拒绝整批保存。"""
    def by_id(rows):
        index = {str(row.get('id') or ''): row for row in rows}
        if '' in index or len(index) != len(rows):
            raise OSError('台账已变化且需求 ID 缺失或重复，请重新加载后核对。')
        return index

    original = json.loads(base.source.decode('utf-8')) if base.source is not None else []
    before = {key: normalize_requirement(row) for key, row in by_id(original).items()}
    edits, disk = by_id(candidate), by_id(latest)
    changed = {key for key in before.keys() | edits.keys() if edits.get(key) != before.get(key)}
    for key in changed:
        if disk.get(key) != before.get(key) and disk.get(key) != edits.get(key):
            raise OSError('同一需求已在其他入口修改或删除，请重新加载台账后再保存。')
    merged = [edits[key] if key in changed else row for key, row in disk.items()
              if key not in changed or key in edits]
    merged.extend(row for key, row in edits.items() if key in changed and key not in disk)
    return merged


def save_requirements(requirements, path=None, *, baseline=None):
    """从读取快照保存时按 ID 检查冲突；新建的普通列表可显式传入原台账作为 baseline。"""
    target = path or REQUIREMENTS_FILE
    if path is None:
        ensure_config_dir()
    else:
        os.makedirs(os.path.dirname(os.path.abspath(target)), exist_ok=True)
    base = requirements if baseline is None else baseline
    with _ledger_write_lock:
        latest = load_requirements(target, strict=True)
        rows = [item for item in (requirements or []) if isinstance(item, dict)]
        if isinstance(base, _RequirementLedger) and base.target == latest.target and base.source != latest.source:
            rows = _merge_ledger_changes(base, rows, latest)
        payload = [normalize_requirement(item) for item in rows]
        saved = _RequirementLedger(rows, target)

        def check_version(staged):
            # 从待发布文件获取新版本，不把其他进程随后写入的数据误认为本次保存结果。
            saved.source = _ledger_bytes(staged)
            if _ledger_bytes(target) != latest.source:
                raise OSError('保存期间台账已变化，请重新加载后再试。')

        atomic_write_json(target, payload, prefix='.req-', before_replace=check_version)
        if baseline is None and isinstance(requirements, _RequirementLedger):
            requirements[:] = payload
            requirements.target = saved.target
            requirements.source = saved.source
            saved = requirements
    if path is None or path == REQUIREMENTS_FILE:
        clear_requirement_search_cache()
    return saved


# 工作台「标记上线 / 恢复待办」与需求状态对齐
ONLINE_STATUS = '已上线'
PENDING_ONLINE_STATUS = '待上线'


def is_online_status(requirement) -> bool:
    from tools.requirement_stages import status_group
    return status_group((requirement or {}).get('status')) == 'online'


def release_board_key(requirement_id, month: str) -> str:
    return f"{requirement_id or ''}@{str(month or '')[:7]}"


def is_release_item_completed(requirement, month: str, completed_keys) -> bool:
    """展示层完成：台账已上线 或 看板完成键命中。"""
    if is_online_status(requirement):
        return True
    keys = set(completed_keys or [])
    return release_board_key((requirement or {}).get('id'), month) in keys


def update_requirement_by_id(requirement_id, mutator, path=None):
    """加载台账 → 原地修改匹配 id 的条目 → 写回。返回更新后的 dict，未找到返回 None。"""
    req_id = str(requirement_id or '')
    if not req_id:
        return None
    items = load_requirements(path, strict=True)
    target = next((item for item in items if str(item.get('id') or '') == req_id), None)
    if target is None:
        return None
    mutator(target)
    target['updated_at'] = datetime.datetime.now().isoformat(timespec='seconds')
    save_requirements(items, path)
    return normalize_requirement(target)


def mark_requirement_online(requirement_id, path=None, online_date=None):
    """工作台标记上线：status=已上线；实际上线日期为空时写入今天。"""
    day = str(online_date or datetime.date.today().isoformat())[:10]

    def _apply(item):
        from tools.requirement_workflow import target_status
        new_status = target_status('online', ONLINE_STATUS)
        if item.get('status') != new_status:
            item['platform_pending'] = True
        item['status'] = new_status
        if not str(item.get('actual_release_date') or item.get('actual_online_date') or '').strip():
            item['actual_release_date'] = day
            item['actual_online_date'] = day

    return update_requirement_by_id(requirement_id, _apply, path=path)


def restore_requirement_from_online(requirement_id, path=None, clear_actual_date=True):
    """恢复待办：仅当当前为已上线时改回待上线；可选清空实际上线日期。

    若台账已是其它状态，不覆盖业务状态，返回 (item, status_changed)。
    """
    items = load_requirements(path, strict=True)
    req_id = str(requirement_id or '')
    target = next((item for item in items if str(item.get('id') or '') == req_id), None)
    if target is None:
        return None, False
    changed = False
    if is_online_status(target):
        from tools.requirement_workflow import target_status
        target['status'] = target_status('release', PENDING_ONLINE_STATUS)
        if clear_actual_date:
            target['actual_release_date'] = ''
            target['actual_online_date'] = ''
        changed = True
        target['updated_at'] = datetime.datetime.now().isoformat(timespec='seconds')
        save_requirements(items, path)
    return normalize_requirement(target), changed


def classify_requirement(text):
    lowered = str(text or '').casefold()
    scores = {
        category: sum(lowered.count(keyword.casefold()) for keyword in keywords)
        for category, keywords in CATEGORY_KEYWORDS.items()
    }
    return max(scores, key=scores.get) if any(scores.values()) else '其他'


def _requirement_corpus(requirement):
    """汇总可用于推断的文本（标题/描述/路径/SVN/SQL/附件名）。"""
    if not isinstance(requirement, dict):
        return str(requirement or '')
    chunks = [
        requirement.get('code', ''),
        ' '.join(requirement.get('related_codes') or ()),
        requirement.get('title', ''),
        requirement.get('description', ''),
        requirement.get('svn_url', ''),
        requirement.get('local_path', ''),
        requirement.get('dev_local_path', ''),
        requirement.get('system', ''),
        ' '.join(requirement_systems(requirement)),
    ]
    bindings = requirement.get('system_bindings')
    if isinstance(bindings, dict):
        for name, bound in bindings.items():
            chunks.append(name)
            if isinstance(bound, dict):
                chunks.append(bound.get('svn_url', ''))
                chunks.append(bound.get('dev_local_path', ''))
    for part in requirement.get('sql_parts') or []:
        chunks.append(part.get('name', ''))
        chunks.append(part.get('content', ''))
    for part in requirement.get('source_files') or []:
        chunks.append(part.get('name', ''))
        chunks.append(part.get('content', ''))
    return '\n'.join(str(value or '') for value in chunks)


def infer_system_names(text, systems=None):
    """从文本推断全部命中的系统；无法确定返回空列表。"""
    corpus = str(text or '')
    if not corpus.strip():
        return []
    lowered = corpus.casefold()
    configured = []
    if systems:
        for item in systems:
            name = str(item.get('name', '') if isinstance(item, dict) else item or '').strip()
            if name:
                configured.append(name)
    hits = []
    for name in configured:
        if name and name.casefold() in lowered and name not in hits:
            hits.append(name)
    for name, keywords in SYSTEM_HINTS:
        score = sum(lowered.count(keyword.casefold()) for keyword in keywords)
        for keyword in keywords:
            if re.search(r'(?i)(?:^|[/_\-\s])' + re.escape(keyword) + r'(?:[/_\-\s.]|$)', corpus):
                score += 2
        if score <= 0:
            continue
        resolved = name
        if configured and name not in configured:
            resolved = next((item for item in configured if name in item or item in name), name)
        if resolved and resolved not in hits:
            hits.append(resolved)
    return hits


def infer_system_name(text, systems=None):
    """从文本推断所属系统；无法确定返回空串。systems 为 load_systems() 列表时优先匹配配置名。"""
    names = infer_system_names(text, systems=systems)
    return names[0] if names else ''


def infer_online_month_from_text(text, default_year=None):
    """从标题/描述/路径推断上线月份 yyyy-MM。"""
    corpus = str(text or '')
    if not corpus.strip():
        return ''
    # REQ-20260715 / 2026-07 / 2026年7月
    match = re.search(r'(?i)(?:REQ|BUG|DEF)[-_]?((20\d{2})(0[1-9]|1[0-2])\d{2})', corpus)
    if match:
        return f'{match.group(2)}-{match.group(3)}'
    match = re.search(r'(20\d{2})[-/.年](0?[1-9]|1[0-2])(?:月|-|/|\.|$)', corpus)
    if match:
        return f'{int(match.group(1)):04d}-{int(match.group(2)):02d}'
    match = re.search(r'(20\d{2})(0[1-9]|1[0-2])\d{0,2}', corpus)
    if match and re.search(r'(?i)req|bug|def|上线|升级', corpus):
        return f'{match.group(1)}-{match.group(2)}'
    year = default_year or datetime.date.today().year
    match = re.search(r'(?<!\d)(0?[1-9]|1[0-2])月', corpus)
    if match:
        return f'{int(year):04d}-{int(match.group(1)):02d}'
    return ''


def infer_upgrade_flags(text, has_sql_parts=False):
    """推断 has_sql / 周边 / 接口 / 临时 标记。"""
    corpus = str(text or '')
    return {
        'has_sql': bool(has_sql_parts or SQL_TOKEN_RE.search(corpus)),
        'needs_peripheral_upgrade': bool(PERIPHERAL_RE.search(corpus)),
        'temporary_upgrade': bool(TEMPORARY_RE.search(corpus)),
        'needs_interface_update': bool(INTERFACE_RE.search(corpus)),
    }


def apply_auto_inference(requirement, systems=None, only_empty=True):
    """填充空字段：系统、标记、上线月份；不覆盖已有明确值（only_empty=True）。

    旧数据兼容：已有字段保持不变；仅补全「键缺失」或文本空值。
    注意：布尔 False 是用户显式选择，不能当空再推断勾回。
    """
    raw = dict(requirement or {}) if isinstance(requirement, dict) else {}
    item = normalize_requirement(requirement)
    corpus = _requirement_corpus(item)
    flags = infer_upgrade_flags(corpus, has_sql_parts=bool(item.get('sql_parts')))

    if not only_empty or not requirement_systems(item):
        inferred = infer_system_names(corpus, systems=systems)
        if inferred:
            item['systems'] = list(inferred)
            sync_system_fields(item)

    # 有实际上线日期时以日期派生月份；未定具体日期时保留用户选定或目录识别的 online_month（绝不伪造 actual_release_date / planned_*）
    actual_date = valid_iso_date(item.get('actual_release_date')) or valid_iso_date(item.get('actual_online_date'))
    item['actual_release_date'] = actual_date
    item['actual_online_date'] = actual_date
    item['online_month'] = actual_date[:7] if actual_date else valid_year_month(item.get('online_month'))

    flag_keys = (
        'has_sql',
        'needs_peripheral_upgrade',
        'temporary_upgrade',
        'needs_interface_update',
    )
    if only_empty:
        # 仅当原始记录缺少该键时才补全；已存在的 True/False 一律保留
        for key in flag_keys:
            if key not in raw:
                if key == 'has_sql' and item.get('sql_parts'):
                    item['has_sql'] = True
                else:
                    item[key] = flags[key]
            elif key == 'has_sql' and item.get('sql_parts'):
                item['has_sql'] = True
    else:
        item.update(flags)
        if item.get('sql_parts'):
            item['has_sql'] = True

    # 分类：only_empty 时不覆盖用户已选「其他」；强制模式才可重分类
    category = str(item.get('category') or '').strip()
    if not only_empty:
        classified = classify_requirement(corpus)
        if classified != '其他' or not category:
            item['category'] = classified
    elif not category:
        classified = classify_requirement(corpus)
        if classified:
            item['category'] = classified

    if not str(item.get('record_kind') or '').strip():
        item['record_kind'] = 'BUG' if re.search(r'(?i)(?:\bBUG\b|\bDEF[-_]|缺陷|问题单)', corpus) else '需求'

    normalize_flag_done(item)
    return item


def requirement_from_text(text, source_name='直接粘贴', systems=None):
    from tools.requirement_workflow import initial_status
    normalized = str(text or '').strip()
    lines = [re.sub(r'^\s*[#>*\-]+\s*', '', line).strip() for line in normalized.splitlines()]
    lines = [line for line in lines if line]
    codes = extract_requirement_codes(source_name)
    if not codes:
        codes = extract_requirement_codes('\n'.join(lines[:12])) or extract_requirement_codes(normalized)
    primary_code = codes[0] if codes else ''
    related_codes = codes[1:] if len(codes) > 1 else []
    title = next((line for line in lines[:12] if len(line) <= 80), os.path.splitext(source_name)[0])
    if primary_code and title.casefold() == primary_code.casefold() and len(lines) > 1:
        title = lines[1]
    now = datetime.datetime.now().isoformat(timespec='seconds')
    flags = infer_upgrade_flags(normalized)
    seed = normalize_requirement({
        'id': uuid.uuid4().hex,
        'code': primary_code,
        'related_codes': related_codes,
        'title': title or '未命名需求',
        'record_kind': 'BUG' if re.search(r'(?i)(?:\bBUG\b|\bDEF[-_]|缺陷|问题单)', normalized) else '需求',
        'description': normalized,
        'category': classify_requirement(normalized),
        'status': initial_status(),
        'priority': '普通',
        'system': '',
        'owner': '',
        'actual_release_date': '',
        'actual_online_date': '',
        'online_month': '',
        'has_sql': flags['has_sql'],
        'needs_peripheral_upgrade': flags['needs_peripheral_upgrade'],
        'temporary_upgrade': flags['temporary_upgrade'],
        'needs_interface_update': flags['needs_interface_update'],
        'flag_done': {
            'has_sql': False,
            'needs_peripheral_upgrade': False,
            'needs_interface_update': False,
            'temporary_upgrade': False,
        },
        'sql_parts': [],
        'source_files': [{'name': source_name, 'content': normalized}] if source_name else [],
        'svn_url': '',
        'local_path': '',
        'dev_local_path': '',
        'svn_revision': '',
        'svn_status': '',
        'created_at': now,
        'updated_at': now,
    })
    return apply_auto_inference(seed, systems=systems, only_empty=True)


def merged_sql(requirement):
    blocks = []
    for part in requirement.get('sql_parts', []):
        content = str(part.get('content', '')).strip()
        if content:
            blocks.append(f"-- 需求 SQL：{part.get('name', '未命名.sql')}\n{content}")
    return '\n\n'.join(blocks)


def requirement_identity(item) -> str:
    """发版勾选/看板定位用的稳定键：id > code > path > title。"""
    if not isinstance(item, dict):
        return ''
    return str(item.get('id') or item.get('code') or item.get('path') or item.get('title') or '').strip()


# 需求搜索语料缓存：避免每次树刷新对全表重算拼音 blob
_REQUIREMENT_SEARCH_CACHE: dict[str, tuple[str, str]] = {}
_REQUIREMENT_SEARCH_SPLIT_CACHE: dict[str, tuple[str, tuple[str, str]]] = {}


def clear_requirement_search_cache():
    """台账重载/保存后清空，避免脏缓存。"""
    _REQUIREMENT_SEARCH_CACHE.clear()
    _REQUIREMENT_SEARCH_SPLIT_CACHE.clear()


def _requirement_search_cache_key(requirement) -> str:
    """用 id + 更新时间 + 几个常搜字段拼缓存键。"""
    if not isinstance(requirement, dict):
        return ''
    return '|'.join((
        str(requirement.get('id') or ''),
        str(requirement.get('updated_at') or ''),
        str(requirement.get('source_modified_at') or ''),
        str(requirement.get('title') or ''),
        str(requirement.get('code') or ''),
        ','.join(requirement.get('related_codes') or ()),
        str(requirement.get('status') or ''),
        str(requirement.get('platform_note') or ''),
        str(requirement.get('system') or ''),
        str(requirement.get('online_month') or ''),
        str(len(str(requirement.get('description') or ''))),
        str(len(requirement.get('sql_parts') or [])),
        str(len(requirement.get('test_points') or [])),
        str(requirement.get('file_count') or 0),
    ))


def _requirement_search_parts(requirement) -> tuple[list, list]:
    """拆分短元信息（允许拼音首字母）与长内容/SQL/路径/附件（禁用首字母乱撞）。"""
    meta_values = [requirement.get(key, '') for key in (
        'code', 'title', 'record_kind', 'category', 'status', 'priority',
        'system', 'owner', 'online_month', 'svn_status',
    )]
    meta_values.extend(requirement.get('related_codes') or ())
    meta_values.extend(requirement_systems(requirement))
    body_values = [requirement.get(key, '') for key in (
        'description', 'platform_note', 'svn_url', 'local_path', 'dev_local_path', 'svn_revision',
    )]
    bindings = requirement.get('system_bindings')
    if isinstance(bindings, dict):
        for name, bound in bindings.items():
            meta_values.append(name)
            if isinstance(bound, dict):
                body_values.append(bound.get('svn_url', ''))
                body_values.append(bound.get('dev_local_path', ''))
    for part in requirement.get('sql_parts', []) or []:
        body_values.append(part.get('name', ''))
        # 正文过长时只索引前 2k，避免把大报文永久驻留在搜索串
        content = str(part.get('content', '') or '')
        if content:
            body_values.append(content[:2000])
    for part in requirement.get('source_files', []) or []:
        body_values.append(part.get('name', ''))
        body_values.append(part.get('file_type', ''))
        for row in (part.get('rows', []) or [])[:40]:
            body_values.extend(str(value) for value in row[:12])
    for point in requirement.get('test_points') or []:
        if isinstance(point, dict):
            body_values.append(point.get('text', ''))
        else:
            body_values.append(str(point or ''))
    return meta_values, body_values


def _requirement_search_blobs(requirement) -> tuple[str, str]:
    from tools.pinyin_search import build_search_blob
    cache_key = _requirement_search_cache_key(requirement)
    if cache_key:
        cached = _REQUIREMENT_SEARCH_SPLIT_CACHE.get(cache_key)
        if cached is not None:
            return cached[1]
    meta_values, body_values = _requirement_search_parts(requirement)
    meta_blob = build_search_blob(*meta_values)
    body_blob = build_search_blob(*body_values) if any(str(v or '').strip() for v in body_values) else ''
    blobs = (meta_blob, body_blob)
    if cache_key:
        if len(_REQUIREMENT_SEARCH_SPLIT_CACHE) >= 4000:
            _REQUIREMENT_SEARCH_SPLIT_CACHE.clear()
        _REQUIREMENT_SEARCH_SPLIT_CACHE[cache_key] = (str(requirement.get('id') or ''), blobs)
    return blobs


def requirement_matches_query(requirement, query: str) -> bool:
    """分层检索：短元信息支持拼音/首字母；长描述/SQL/附件禁用首字母乱撞，多词跨字段 AND。"""
    from tools.pinyin_search import match_query, normalize_query
    raw_q = str(query or '').strip()
    if not raw_q:
        return True
    q = normalize_query(raw_q)
    if not q:
        return False
    terms = [t for t in q.split() if t]
    if not terms:
        return False
    meta_blob, body_blob = _requirement_search_blobs(requirement)
    for term in terms:
        if match_query(meta_blob, term, allow_initials=True):
            continue
        if body_blob and match_query(body_blob, term, allow_initials=False):
            continue
        return False
    return True


def requirement_search_text(requirement):
    """搜索语料：元数据 + 拼音；不含密钥。SQL/附件正文仅取名称与有限摘要。"""
    from tools.pinyin_search import build_search_blob
    cache_key = _requirement_search_cache_key(requirement)
    if cache_key:
        cached = _REQUIREMENT_SEARCH_CACHE.get(cache_key)
        if cached is not None:
            return cached[1]
    meta_values, body_values = _requirement_search_parts(requirement)
    blob = build_search_blob(*meta_values, *body_values)
    if cache_key:
        # 简单 LRU：超上限时整表清空，避免无限涨
        if len(_REQUIREMENT_SEARCH_CACHE) >= 4000:
            _REQUIREMENT_SEARCH_CACHE.clear()
        _REQUIREMENT_SEARCH_CACHE[cache_key] = (str(requirement.get('id') or ''), blob)
    return blob


def daily_template(requirement):
    code_text = requirement_codes_display(requirement, sep=' / ')
    name = ' '.join(part for part in (code_text, requirement.get('title')) if part)
    flags = []
    if requirement.get('has_sql') or requirement.get('sql_parts'):
        flags.append('含 SQL')
    if requirement.get('needs_interface_update'):
        flags.append('需整理接口文档')
    if requirement.get('needs_peripheral_upgrade'):
        flags.append('需通知周边系统升级')
    if requirement.get('temporary_upgrade'):
        flags.append('临时升级')
    detail = '、'.join(flags) if flags else '暂无特殊升级项'
    kind = requirement.get('record_kind', '需求')
    system_text = systems_display_text(requirement, empty='未选系统')
    return {
        'completed': f'- [{kind}] {name}：已接收并完成资料归档',
        'tomorrow': f'- [{kind}] {name}：继续推进分析、开发或验证',
        'notes': (
            f'- 分类：{requirement.get("category", "其他")}；状态：{requirement.get("status", "待分析")}；'
            f'系统：{system_text}；{detail}'
        ),
    }


def requirement_from_working_copy(copy_info, systems=None):
    path = copy_info.get('local_path', '')
    title = os.path.basename(path.rstrip(os.sep)) or copy_info.get('relative_path') or '未命名需求'
    seed = requirement_from_text(title, title, systems=systems)
    codes = extract_folder_doc_codes(
        path,
        doc_names=copy_info.get('doc_names'),
        extra_texts=(title, copy_info.get('relative_path', '')),
    )
    if codes:
        seed['code'] = codes[0]
        seed['related_codes'] = codes[1:]
    seed.update({
        'title': title,
        'record_kind': copy_info.get('record_kind', '需求'),
        'category': '缺陷优化' if copy_info.get('record_kind') == 'BUG' else classify_requirement(title),
        'online_month': valid_year_month(copy_info.get('online_month')),
        'actual_release_date': '',
        'actual_online_date': '',
        'svn_url': copy_info.get('svn_url', ''),
        'local_path': path,
        'svn_revision': copy_info.get('svn_revision', ''),
        'svn_status': copy_info.get('svn_status', ''),
        'workspace_kind': copy_info.get('workspace_kind', 'svn'),
        'file_count': copy_info.get('file_count', 0),
        'source_modified_at': copy_info.get('source_modified_at', ''),
        'description': f"从本地需求目录扫描导入：{copy_info.get('relative_path', title)}",
        'source_files': [],
    })
    return apply_auto_inference(seed, systems=systems, only_empty=True)


def merge_working_copies(requirements, copies):
    result = list(requirements)
    by_path = {os.path.normcase(os.path.abspath(item.get('local_path'))): item
               for item in result if item.get('local_path')}
    by_url = {item.get('svn_url'): item for item in result if item.get('svn_url')}
    added = 0
    updated = 0
    for copy_info in copies:
        path = copy_info.get('local_path', '')
        url = copy_info.get('svn_url', '')
        existing = by_path.get(os.path.normcase(os.path.abspath(path))) if path else None
        existing = existing or by_url.get(url)
        if existing:
            existing.update({
                'svn_url': url or existing.get('svn_url', ''),
                'local_path': path or existing.get('local_path', ''),
                'svn_revision': copy_info.get('svn_revision', ''),
                'svn_status': copy_info.get('svn_status', ''),
                'workspace_kind': copy_info.get('workspace_kind', existing.get('workspace_kind', 'svn')),
                'file_count': copy_info.get('file_count', existing.get('file_count', 0)),
                'source_modified_at': copy_info.get('source_modified_at', existing.get('source_modified_at', '')),
            })
            if not existing.get('related_codes_manual'):
                discovered = extract_folder_doc_codes(
                    path,
                    doc_names=copy_info.get('doc_names'),
                    extra_texts=(copy_info.get('relative_path', ''),),
                )
                if discovered:
                    if not str(existing.get('code') or '').strip():
                        existing['code'] = discovered[0]
                    merged_related = list(existing.get('related_codes') or []) + discovered
                    existing['related_codes'] = normalize_related_codes(existing.get('code', ''), merged_related)
            actual = valid_iso_date(existing.get('actual_release_date')) or valid_iso_date(existing.get('actual_online_date'))
            existing['online_month'] = (
                actual[:7]
                if actual else
                (valid_year_month(existing.get('online_month')) or valid_year_month(copy_info.get('online_month')))
            )
            existing['updated_at'] = datetime.datetime.now().isoformat(timespec='seconds')
            updated += 1
            continue
        item = requirement_from_working_copy(copy_info)
        result.append(item)
        by_path[os.path.normcase(os.path.abspath(path))] = item
        if url:
            by_url[url] = item
        added += 1
    return result, added, updated


# 匹配 REQ / DEF / BUG 编号：兼容紧跟中文（如 REQ-20261015-0007-SP宁波...）与 & 连接，避免误匹配 REQUEST / DEFAULT 等英文词
_REQ_CODE_RE = re.compile(
    r'(?i)(?<![A-Za-z0-9])(?:REQ|DEF|BUG)(?:[-_][A-Za-z0-9]+|[0-9][A-Za-z0-9]*)(?:[-_][A-Za-z0-9]+)*(?![A-Za-z0-9])'
)
_CODE_SPLIT_RE = re.compile(r'[&/,，、;；\s]+')


def extract_requirement_codes(*texts) -> list[str]:
    """从目录名、需求文档名或文本中按出现顺序提取去重后的 REQ/DEF/BUG 编号列表。"""
    found: list[str] = []
    seen: set[str] = set()
    for raw in texts:
        text = str(raw or '').strip()
        if not text:
            continue
        # 跳过 Office 临时锁文件名（~$...）
        if os.path.basename(text).startswith('~$'):
            continue
        for match in _REQ_CODE_RE.finditer(text):
            token = match.group(0).strip('-_')
            if len(token) < 7 or not any(ch.isdigit() for ch in token):
                continue
            key = token.casefold()
            if key not in seen:
                seen.add(key)
                found.append(token)
    return found


def parse_code_input(raw_text) -> tuple[str, list[str]]:
    """解析用户输入的编号串：支持单个自定义编号，也支持 A&B / A,B / 含中文的需求文档名自动拆分。"""
    text = str(raw_text or '').strip()
    if not text:
        return '', []
    extracted = extract_requirement_codes(text)
    if extracted and (len(extracted) > 1 or re.search(r'[\u4e00-\u9fff]', text)):
        return extracted[0], extracted[1:]
    parts: list[str] = []
    seen: set[str] = set()
    for part in _CODE_SPLIT_RE.split(text):
        token = part.strip()
        if not token:
            continue
        key = token.casefold()
        if key not in seen:
            seen.add(key)
            parts.append(token)
    if not parts:
        return '', []
    return parts[0], parts[1:]


def normalize_related_codes(primary_code, related_codes) -> list[str]:
    """规范化关联编号列表：去重、保序并排除主编号本身。"""
    primary_key = str(primary_code or '').strip().casefold()
    raw_items = []
    if isinstance(related_codes, str):
        first, rest = parse_code_input(related_codes)
        if first:
            raw_items.append(first)
        raw_items.extend(rest)
    elif isinstance(related_codes, (list, tuple, set)):
        for entry in related_codes:
            first, rest = parse_code_input(entry)
            if first:
                raw_items.append(first)
            raw_items.extend(rest)
    result: list[str] = []
    seen: set[str] = set()
    for token in raw_items:
        clean = str(token or '').strip()
        if not clean:
            continue
        key = clean.casefold()
        if key == primary_key or key in seen:
            continue
        seen.add(key)
        result.append(clean)
    return result


def requirement_codes(requirement) -> list[str]:
    """返回需求的全部编号（主编号在前，关联编号依次在后，去重保序）。"""
    if not isinstance(requirement, dict):
        return []
    primary, extra = parse_code_input(requirement.get('code', ''))
    related = normalize_related_codes(primary, extra + list(requirement.get('related_codes') or []))
    return ([primary] if primary else []) + related


def requirement_codes_display(requirement, sep=' / ', empty='') -> str:
    """格式化完整编号串（用于详情头部、发版清单、提签、日报与悬停提示）。"""
    codes = requirement_codes(requirement)
    return sep.join(codes) if codes else empty


def requirement_code_badge(requirement, empty='未编号') -> str:
    """格式化紧凑编号徽标（用于左侧窄列表，多编号显示为 `主编号 +N`）。"""
    codes = requirement_codes(requirement)
    if not codes:
        return empty
    if len(codes) == 1:
        return codes[0]
    return f'{codes[0]} +{len(codes) - 1}'


def extract_folder_doc_codes(folder_path='', doc_names=None, extra_texts=()) -> list[str]:
    """按目录名 → 目录顶层非临时文档名 → 补充文本顺序提取全部需求编号。"""
    sources: list[str] = []
    path = str(folder_path or '').strip()
    if path:
        sources.append(os.path.basename(path.rstrip('/\\')))
    names = list(doc_names) if doc_names is not None else None
    if names is None and path and os.path.isdir(path):
        names = []
        try:
            with os.scandir(path) as it:
                for entry in it:
                    if entry.is_file() and not entry.name.startswith('~$'):
                        names.append(entry.name)
        except OSError:
            names = []
        names.sort()
    if names:
        sources.extend(str(name) for name in names if not os.path.basename(str(name or '')).startswith('~$'))
    sources.extend(str(t) for t in (extra_texts or ()) if t)
    return extract_requirement_codes(*sources)
