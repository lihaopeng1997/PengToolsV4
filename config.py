# -*- coding: utf-8 -*-
import json
import os
import sys
import tempfile

def local_data_dir(executable=None, frozen=None):
    is_frozen = getattr(sys, 'frozen', False) if frozen is None else bool(frozen)
    if is_frozen:
        return os.path.join(os.path.dirname(executable or sys.executable), 'data')
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), 'data')


# 版本与构建日期（build_private_release.ps1 打包时会写入 resources/build_info.json）
APP_NAME = 'PengToolsHub'
APP_VERSION = '4.27'
APP_EDITION = 'Private'


def _load_build_info():
    candidates = []
    meipass = getattr(sys, '_MEIPASS', None)
    if meipass:
        candidates.append(os.path.join(meipass, 'resources', 'build_info.json'))
    here = os.path.dirname(os.path.abspath(__file__))
    candidates.append(os.path.join(here, 'resources', 'build_info.json'))
    for path in candidates:
        try:
            with open(path, 'r', encoding='utf-8') as stream:
                data = json.load(stream)
            if isinstance(data, dict):
                return data
        except (OSError, ValueError, TypeError):
            continue
    return {}


_BUILD_INFO = _load_build_info()
APP_BUILD_DATE = str(_BUILD_INFO.get('build_date') or '2026-07-17')
# 界面展示用简写：V4 Private（避免 V4.27 Private · 日期 · 日期 冗余）
_APP_MAJOR = str((_BUILD_INFO.get('version') or APP_VERSION) or '4').split('.')[0] or '4'
APP_VERSION_LABEL = f'V{_APP_MAJOR}'


def app_version_text(with_date=True):
    """界面版本文案：固定为「V4 Private」。构建日期仅在关于/tooltip 单独展示。"""
    return f'{APP_VERSION_LABEL} {APP_EDITION}'


CONFIG_DIR = local_data_dir()

SYSTEMS_FILE = os.path.join(CONFIG_DIR, 'systems.json')
CUSTOM_OPS_FILE = os.path.join(CONFIG_DIR, 'ops_custom_commands.json')
OPS_SERVERS_FILE = os.path.join(CONFIG_DIR, 'ops_servers.json')
OPS_SSH_KNOWN_HOSTS_FILE = os.path.join(CONFIG_DIR, 'ops_ssh_known_hosts.json')
OPS_LOG_SETTINGS_FILE = os.path.join(CONFIG_DIR, 'ops_log_settings.json')
SETTINGS_FILE = os.path.join(CONFIG_DIR, 'settings.json')
PRIVATE_KNOWLEDGE_FILE = os.path.join(CONFIG_DIR, 'private_knowledge.json')
DAILY_REPORTS_FILE = os.path.join(CONFIG_DIR, 'daily_reports.json')
DAILY_REPORT_SETTINGS_FILE = os.path.join(CONFIG_DIR, 'daily_report_settings.json')
DAILY_REPORT_DRAFTS_FILE = os.path.join(CONFIG_DIR, 'daily_report_drafts.json')
DAILY_ASSETS_DIR = os.path.join(CONFIG_DIR, 'daily_assets')
REQUIREMENTS_FILE = os.path.join(CONFIG_DIR, 'requirements.json')
REQUIREMENT_UI_FILE = os.path.join(CONFIG_DIR, 'requirement_ui.json')
LAYOUT_SPLITTERS_FILE = os.path.join(CONFIG_DIR, 'layout_splitters.json')
DATA_CENTER_WORKSPACE_FILE = os.path.join(CONFIG_DIR, 'data_center_workspace.sqlite3')
DATA_CENTER_SSH_KNOWN_HOSTS_FILE = os.path.join(CONFIG_DIR, 'data_center_ssh_known_hosts.json')
TICKET_SUBMIT_FILE = os.path.join(CONFIG_DIR, 'ticket_submit.json')
LAST_CHOICES_FILE = os.path.join(CONFIG_DIR, 'last_choices.json')
# 工作台待升级事项：手工条目与需求看板隐藏项，独立于需求台账。
DASHBOARD_RELEASE_ITEMS_FILE = os.path.join(CONFIG_DIR, 'dashboard_release_items.json')
SVN_WORKSPACE_DIR = os.path.join(CONFIG_DIR, 'svn_workspaces')
# 内网模型：仅 URL/模型名/超时；Token 经 DPAPI 写入此文件，禁止进 resources/
AI_LOCAL_FILE = os.path.join(CONFIG_DIR, 'ai_local.json')
# SQL 控制台结构快照（仅元数据）与模型对话明文会话
SCHEMA_SNAPSHOT_DIR = os.path.join(CONFIG_DIR, 'schema_snapshots')
MODEL_CHAT_DIR = os.path.join(CONFIG_DIR, 'model_chat')
SQL_DRAFTS_DIR = os.path.join(CONFIG_DIR, 'sql_drafts')
SQL_QUICK_CARDS_FILE = os.path.join(CONFIG_DIR, 'sql_quick_cards.json')
# PTools Harness：用户技能/项目包（不打进 EXE）；内置约定在 resources/harness/
HARNESS_DIR = os.path.join(CONFIG_DIR, 'harness')
HARNESS_SKILLS_DIR = os.path.join(HARNESS_DIR, 'skills')
HARNESS_PROJECTS_DIR = os.path.join(HARNESS_DIR, 'projects')
HARNESS_CONNECTIONS_FILE = os.path.join(HARNESS_DIR, 'connections.json')
# skill 注册清单（用户级覆盖内置默认，落 data/harness/，禁止写 resources/）
HARNESS_SKILLS_FILE = os.path.join(HARNESS_DIR, 'skills.json')
# Agent 工作台：工作台会话存储
AGENT_DIR = os.path.join(CONFIG_DIR, 'agent')
AGENT_WORKSPACES_DIR = os.path.join(AGENT_DIR, 'workspaces')
AGENT_INDEX_FILE = os.path.join(AGENT_DIR, 'index.json')
# AI 代码合并：项目合并规则配置与任务记录（存放于目标工作副本外）
CODE_MERGE_DIR = os.path.join(CONFIG_DIR, 'code_merge')
CODE_MERGE_PROJECTS_FILE = os.path.join(CODE_MERGE_DIR, 'projects.json')
CODE_MERGE_TASKS_DIR = os.path.join(CODE_MERGE_DIR, 'tasks')
DEFAULT_SETTINGS = {
    'font_size': 12,
    'ui_theme': 'calm',  # calm | black
    'ui_density': 'compact',  # compact | comfortable
    'sidebar_collapsed': False,
    # 侧栏两组可折叠子菜单（SQL 控制台 / 模型）的展开状态持久化
    'sidebar_expanded_sql': True,
    'sidebar_expanded_ai': True,
    'floating_opacity': 96,
    'floating_always_on_top': True,
    'floating_show_on_startup': True,
    # 悬浮快捷入口：需求管理、升级准备、日报、加解密（导航 index）
    'floating_shortcuts': [10, 2, 9, 5],
    'copy_feedback_ms': 1500,
    'default_language': 'zh',
    'close_ask_each_time': True,
    'close_default_action': 'minimize',
    'keep_awake_enabled': False,
    'keep_awake_interval_minutes': 3,
    # 自我学习默认展示。旧数据里的 false 不再隐藏入口。
    'private_unlocked': True,
    # 内网模式总开关。只读查询免确认；写操作、DDL 和执行全部仍需确认。
    # 外发模型默认脱敏；只有能确认是私网地址的模型才免同意。
    # 环境变量 PENGTOOLS_INTRANET=1 可临时强制开启，不落盘。
    'intranet_open': False,
    # ── 安测 / 安全基线（默认收紧）──
    # HTTPS 请求测试默认校验证书；内网自签可在设置或请求页临时关闭
    'security_ssl_verify': True,
    # 向非本机目标发请求前二次确认
    'security_confirm_remote_request': True,
    # 生产类主机名关键词提示（命中时确认文案更醒目）
    'security_prod_host_hints': ['prod', 'production', '生产', 'hxutf', 'prd'],
    # Oracle 客户端：auto/thin/thick；Thick 需本机 Instant Client，改完需重启
    'oracle_client_mode': 'auto',
    'oracle_client_lib_dir': '',
    'oracle_home': '',
    'oracle_oci_lib': '',
    # OceanBase Oracle 模式使用的 Windows ODBC 驱动名称。空值表示自动匹配。
    'oceanbase_odbc_driver': '',
    # DBX Java Agent。JAR 内已含 OceanBase JDBC；java 为空时使用 PATH 中的 java。
    'oceanbase_agent_jar': '',
    'oceanbase_java_bin': '',
    # 模型对话：明文风险提示关闭状态、上次会话/模型
    'model_chat_banner_dismissed': False,
    'model_chat_last_session_id': '',
    'model_chat_last_model_id': '',
    'model_chat_send_with_ctrl_enter': True,
    # ── V2 Web 壳（混合 UI）──
    # 首页问候语称呼；空值回退 'Lihp'
    'home_username': 'Lihp',
    # Web 铬层开关（侧栏/首页 Web 化）；False 或依赖缺失时回退原生侧栏
    'ui_web_shell': True,
    # 启动更新公告：已忽略的版本号（发布新版本后自动再提醒）与永久关闭开关
    'announcement_dismissed_version': '',
    'announcement_muted_all': False,
    # 配置架构版本（用于单次迁移识别）
    'settings_version': 2,
}
DELIVERY_TEMPLATE = '{日期}/{环境}/{分类}/{系统目录}/{SQL类型}'
VALIDATION_TEMPLATE = '{日期}/验证SQL/{系统目录}'


def _system(name, title, folder, sim_user, prod_user):
    return {
        'name': name,
        'sql_title': title,
        'system_folder': folder,
        'script_author': '李浩鹏',
        'sim_addr': '10.128.23.211', 'sim_sid': 'simutfdb', 'sim_user': sim_user,
        'prod_addr': '10.0.129.207', 'prod_sid': 'hxutf', 'prod_user': prod_user,
        'sim_env_name': '模拟环境', 'prod_env_name': '生产环境',
        'delivery_template': DELIVERY_TEMPLATE,
        'validation_template': VALIDATION_TEMPLATE,
    }


DEFAULT_SYSTEMS = [
    _system('车险承保中心', '车险承保中心', '车险承保-张小龙', 'sitautocore', 'autocore'),
    _system('客户信息平台（ECIF）', 'ECIF', '客户信息平台-张小龙', 'sitecif', 'ecif'),
    _system('数据字典', '数据字典', '数据字典-张小龙', 'sitpermission', 'permission'),
    _system('统一监管接入平台', '统一监管接入平台', '统一监管接入平台-张小龙', 'sitrelt', 'relt'),
    _system('共享中心', '共享中心', '共享中心-张小龙', 'sitautocore', 'autocore'),
]

NAME_ALIASES = {
    'Auto Insurance Center': '车险承保中心',
    'ECIF': '客户信息平台（ECIF）',
    'Data Dictionary': '数据字典',
    'Regulatory Platform': '统一监管接入平台',
    'Shared Center': '共享中心',
}


def ensure_config_dir():
    os.makedirs(CONFIG_DIR, exist_ok=True)


def _normalize_system(system):
    item = dict(system)
    item['name'] = NAME_ALIASES.get(item.get('name'), item.get('name', '新系统'))
    default = next((entry for entry in DEFAULT_SYSTEMS if entry['name'] == item['name']), None)
    if default:
        for key, value in default.items():
            item.setdefault(key, value)
    item.setdefault('sql_title', item['name'])
    item.setdefault('system_folder', item['name'] + '-张小龙')
    item.setdefault('script_author', '李浩鹏')
    item.setdefault('sim_env_name', '模拟环境')
    item.setdefault('prod_env_name', '生产环境')
    item.setdefault('delivery_template', DELIVERY_TEMPLATE)
    item.setdefault('validation_template', VALIDATION_TEMPLATE)
    return item


def load_systems():
    ensure_config_dir()
    if os.path.exists(SYSTEMS_FILE):
        try:
            with open(SYSTEMS_FILE, 'r', encoding='utf-8') as stream:
                loaded = json.load(stream)
            if isinstance(loaded, list) and loaded:
                return [_normalize_system(item) for item in loaded]
        except (OSError, ValueError, TypeError):
            pass
    return [dict(item) for item in DEFAULT_SYSTEMS]


def save_systems(systems):
    ensure_config_dir()
    with open(SYSTEMS_FILE, 'w', encoding='utf-8') as stream:
        json.dump([_normalize_system(item) for item in systems], stream, indent=2, ensure_ascii=False)


def _plain_path(value) -> str:
    text = str(value or '').strip()
    if len(text) > 500 or any(char in text for char in '\r\n'):
        return ''
    return text


def _coerce_settings_version(value) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError, OverflowError):
        return 0


def normalize_settings(settings):
    result = dict(DEFAULT_SETTINGS)
    if isinstance(settings, dict):
        result.update(settings)
    result['font_size'] = max(10, min(18, int(result['font_size'])))
    result['floating_opacity'] = max(45, min(100, int(result['floating_opacity'])))
    result['copy_feedback_ms'] = max(500, min(5000, int(result['copy_feedback_ms'])))
    result['floating_always_on_top'] = bool(result['floating_always_on_top'])
    result['floating_show_on_startup'] = bool(result['floating_show_on_startup'])
    result['default_language'] = 'en' if result['default_language'] == 'en' else 'zh'
    result['intranet_open'] = bool(result.get('intranet_open'))
    result['home_username'] = str(result.get('home_username') or '').strip() or 'Lihp'
    web_shell = result.get('ui_web_shell', True)
    if isinstance(web_shell, str):
        result['ui_web_shell'] = web_shell.strip().lower() in ('1', 'true', 'yes', 'on')
    else:
        result['ui_web_shell'] = bool(web_shell)
    result['settings_version'] = max(2, _coerce_settings_version(result.get('settings_version')))
    # 权威单一晴空棱镜指令 SINGLE_THEME_ONLY：统一收口为 calm
    result['ui_theme'] = 'calm'
    density = str(result.get('ui_density') or 'compact').strip().lower()
    result['ui_density'] = density if density in ('compact', 'comfortable') else 'compact'
    sidebar_value = result.get('sidebar_collapsed', False)
    if isinstance(sidebar_value, str):
        result['sidebar_collapsed'] = sidebar_value.strip().lower() in ('1', 'true', 'yes', 'on')
    else:
        result['sidebar_collapsed'] = bool(sidebar_value)
    result['sidebar_expanded_sql'] = bool(result.get('sidebar_expanded_sql', True))
    result['sidebar_expanded_ai'] = bool(result.get('sidebar_expanded_ai', True))
    result['close_ask_each_time'] = bool(result['close_ask_each_time'])
    result['close_default_action'] = (
        'exit' if result['close_default_action'] == 'exit' else 'minimize'
    )
    result['keep_awake_enabled'] = bool(result['keep_awake_enabled'])
    result['keep_awake_interval_minutes'] = max(
        1, min(60, int(result['keep_awake_interval_minutes']))
    )
    result['private_unlocked'] = bool(result.get('private_unlocked', False))
    result['oracle_client_mode'] = (
        result.get('oracle_client_mode')
        if str(result.get('oracle_client_mode') or '') in ('auto', 'thin', 'thick')
        else 'auto'
    )
    result['oracle_client_lib_dir'] = str(result.get('oracle_client_lib_dir') or '')
    result['oracle_home'] = str(result.get('oracle_home') or result['oracle_client_lib_dir'] or '')
    result['oracle_oci_lib'] = str(result.get('oracle_oci_lib') or '')
    driver_name = str(result.get('oceanbase_odbc_driver') or '').strip()
    if len(driver_name) > 128 or any(char in driver_name for char in '\r\n;{}='):
        driver_name = ''
    result['oceanbase_odbc_driver'] = driver_name
    result['oceanbase_agent_jar'] = _plain_path(result.get('oceanbase_agent_jar'))
    result['oceanbase_java_bin'] = _plain_path(result.get('oceanbase_java_bin'))
    if result['oracle_home'] and not result['oracle_client_lib_dir']:
        result['oracle_client_lib_dir'] = result['oracle_home']
    result['model_chat_banner_dismissed'] = bool(result.get('model_chat_banner_dismissed', False))
    result['model_chat_last_session_id'] = str(result.get('model_chat_last_session_id') or '')
    result['model_chat_last_model_id'] = str(result.get('model_chat_last_model_id') or '')
    result['model_chat_send_with_ctrl_enter'] = bool(result.get('model_chat_send_with_ctrl_enter', True))
    result['announcement_dismissed_version'] = str(result.get('announcement_dismissed_version') or '').strip()
    result['announcement_muted_all'] = bool(result.get('announcement_muted_all', False))
    result['security_ssl_verify'] = bool(result.get('security_ssl_verify', True))
    result['security_confirm_remote_request'] = bool(
        result.get('security_confirm_remote_request', True)
    )
    hints = result.get('security_prod_host_hints')
    if not isinstance(hints, list):
        hints = list(DEFAULT_SETTINGS.get('security_prod_host_hints') or [])
    cleaned = []
    for item in hints:
        text = str(item or '').strip()
        if text and text not in cleaned:
            cleaned.append(text)
    result['security_prod_host_hints'] = cleaned or list(
        DEFAULT_SETTINGS.get('security_prod_host_hints') or []
    )
    # 悬浮快捷：去重/过滤非法 index；彩蛋模块在 UI 层按解锁状态再过滤
    from ui.navigation_model import normalize_floating_shortcuts
    result['floating_shortcuts'] = normalize_floating_shortcuts(
        result.get('floating_shortcuts'),
        private_unlocked=True,
    )
    return result


def load_settings():
    ensure_config_dir()
    data = None
    try:
        with open(SETTINGS_FILE, 'r', encoding='utf-8') as stream:
            data = json.load(stream)
    except (OSError, ValueError, TypeError, RecursionError):
        return dict(DEFAULT_SETTINGS)

    if isinstance(data, dict):
        current_ver = _coerce_settings_version(data.get('settings_version'))
        migrated = False
        if current_ver < 1:
            # Versioned one-time migration:
            # 仅在无 settings_version 的历史旧配置上执行一次性修复，消除旧测试阶段遗留的 ui_web_shell: false
            if data.get('ui_web_shell') is False:
                if (os.environ.get('PENGTOOLS_DISABLE_WEB_SHELL') != '1'
                        and os.environ.get('PENGTOOLS_FORCE_NATIVE_SHELL') != '1'):
                    data['ui_web_shell'] = True
            data['settings_version'] = 1
            migrated = True

        if current_ver < 2:
            # Versioned migration v2: 收口为唯一生产主题 calm
            data['ui_theme'] = 'calm'
            data['settings_version'] = 2
            migrated = True

        # 权威指令 SINGLE_THEME_ONLY：所有历史别名及旧主题统一 migrate -> calm
        old_theme = str(data.get('ui_theme') or '').strip().lower()
        if old_theme != 'calm':
            data['ui_theme'] = 'calm'
            migrated = True

        if migrated:
            try:
                save_settings(data)
            except Exception:
                pass
        return normalize_settings(data)

    return dict(DEFAULT_SETTINGS)


def atomic_write_json(target, payload, *, prefix='.json-', before_replace=None):
    """写完临时文件后调用 before_replace(临时路径)，校验或备份失败则保留原文件。"""
    directory = os.path.dirname(os.path.abspath(target))
    fd, temp_path = tempfile.mkstemp(prefix=prefix, suffix='.tmp', dir=directory, text=True)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            json.dump(payload, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        if before_replace is not None:
            before_replace(temp_path)
        os.replace(temp_path, target)
    except Exception:
        try:
            os.unlink(temp_path)
        except OSError:
            pass
        raise


def _preserve_invalid_settings(_staged):
    """损坏的旧设置在首次回写前留存原始字节，备份失败则不替换。"""
    try:
        with open(SETTINGS_FILE, 'rb') as stream:
            raw = stream.read()
    except FileNotFoundError:
        return
    try:
        if isinstance(json.loads(raw.decode('utf-8')), dict):
            return
    except (ValueError, RecursionError):
        pass
    directory = os.path.dirname(os.path.abspath(SETTINGS_FILE))
    fd, backup = tempfile.mkstemp(prefix='settings.corrupt-', suffix='.bak', dir=directory)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
    except OSError:
        os.unlink(backup)
        raise


def save_settings(settings):
    """原子写入界面设置，避免主题切换期间半写入导致下次启动配置损坏。"""
    ensure_config_dir()
    normalized = normalize_settings(settings)
    atomic_write_json(SETTINGS_FILE, normalized, prefix='.settings-', before_replace=_preserve_invalid_settings)
    return normalized


def load_requirement_ui():
    ensure_config_dir()
    # 右侧以文件浏览为主：文件区默认远大于 SQL 预览区
    # content：上摘要紧凑高度 + 下文件库剩余（仅兼容字段，布局按内容）
    result = {'splitter_sizes': [320, 780], 'content_splitter_sizes': [160, 640]}
    try:
        with open(REQUIREMENT_UI_FILE, 'r', encoding='utf-8') as stream:
            loaded = json.load(stream)
        if isinstance(loaded, dict):
            for key in result:
                sizes = loaded.get(key)
                if isinstance(sizes, list) and len(sizes) == 2 and all(isinstance(size, int) and size > 0 for size in sizes):
                    result[key] = sizes
    except (OSError, ValueError, TypeError):
        pass
    return result


def load_last_choices():
    ensure_config_dir()
    try:
        with open(LAST_CHOICES_FILE, 'r', encoding='utf-8') as stream:
            loaded = json.load(stream)
        if isinstance(loaded, dict):
            return loaded
    except (OSError, ValueError, TypeError):
        pass
    return {}


def update_last_choices(**sections):
    """合并写入上次选择；传入的 section 为 dict 时与旧值合并。"""
    ensure_config_dir()
    data = load_last_choices()
    for key, value in sections.items():
        if isinstance(value, dict) and isinstance(data.get(key), dict):
            merged = dict(data[key])
            merged.update(value)
            data[key] = merged
        else:
            data[key] = value
    with open(LAST_CHOICES_FILE, 'w', encoding='utf-8') as stream:
        json.dump(data, stream, ensure_ascii=False, indent=2)
    return data


def save_requirement_ui(settings):
    ensure_config_dir()
    result = {}
    for key, default in (('splitter_sizes', [320, 780]), ('content_splitter_sizes', [240, 560])):
        sizes = settings.get(key, default)
        result[key] = sizes if isinstance(sizes, list) and len(sizes) == 2 and all(isinstance(size, int) and size > 0 for size in sizes) else default
    with open(REQUIREMENT_UI_FILE, 'w', encoding='utf-8') as stream:
        json.dump(result, stream, ensure_ascii=False, indent=2)


def load_layout_splitters() -> dict:
    ensure_config_dir()
    try:
        with open(LAYOUT_SPLITTERS_FILE, 'r', encoding='utf-8') as stream:
            data = json.load(stream)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def load_layout_splitter(key: str) -> list | None:
    data = load_layout_splitters()
    sizes = data.get(str(key or ''))
    if isinstance(sizes, list) and len(sizes) >= 2 and all(isinstance(item, int) and item > 0 for item in sizes):
        return sizes
    return None


def save_layout_splitter(key: str, sizes: list) -> None:
    ensure_config_dir()
    text = str(key or '').strip()
    if not text:
        return
    if not (isinstance(sizes, list) and len(sizes) >= 2 and all(isinstance(item, int) and item > 0 for item in sizes)):
        return
    data = load_layout_splitters()
    data[text] = [int(item) for item in sizes]
    with open(LAYOUT_SPLITTERS_FILE, 'w', encoding='utf-8') as stream:
        json.dump(data, stream, ensure_ascii=False, indent=2)
