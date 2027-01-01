# -*- coding: utf-8 -*-
import copy
import datetime
import os
import re
import shutil
import tempfile
from urllib.parse import unquote, urlsplit

from openpyxl import load_workbook
from openpyxl.cell.cell import MergedCell

from tools.requirements import requirement_codes_display


RELEASE_SVN_URL = 'svn://10.128.23.145:13690/YDPIC_SharingCenter/17.集成测试/02-生产环境发版任务清单'
RELEASE_WORKBOOK_NAME = '英大财险-共享中心-生产任务发版清单.xlsx'
RELEASE_HEADERS = (
    '系统名', '分支名称', '前端：全部', '任务编号', '任务内容', '升级公告', '编码人',
    '代码是否已合并', '负责人', '计划升级日期', '验证组测试是否通过', '备注',
    '系统操作改变', '岗位菜单', '历史数据', '定时任务', '开关新增', '数据质量校验',
    '平台/三方交互', '相关文档', '是否需要验证工号', '验证机构', '需要权限',
)


def branch_name_from_svn(url):
    value = str(url or '').strip().rstrip('/\\')
    if not value:
        return ''
    if '://' in value:
        value = urlsplit(value).path.rstrip('/').rsplit('/', 1)[-1]
    else:
        value = re.split(r'[/\\]', value)[-1]
    return unquote(value)


def requirement_date(requirement):
    return str(requirement.get('actual_release_date') or requirement.get('actual_online_date') or '').strip()[:10]


def rank_requirements(requirements, upgrade_date):
    target = upgrade_date.strftime('%Y-%m-%d') if hasattr(upgrade_date, 'strftime') else str(upgrade_date)
    month = target[:7]
    def score(item):
        date_value = requirement_date(item)
        if date_value == target:
            rank = 0
        elif date_value.startswith(month):
            rank = 1
        elif not date_value:
            rank = 3
        else:
            rank = 2
        # 置顶优先（0），再按上线日期匹配度
        pin_rank = 0 if item.get('pinned') else 1
        return pin_rank, rank, date_value or '9999-99-99', item.get('record_kind', '需求'), item.get('code', '')
    return sorted(requirements, key=score)


def release_row_from_requirement(requirement, upgrade_date, values=None):
    values = values or {}
    target_date = upgrade_date.date() if isinstance(upgrade_date, datetime.datetime) else upgrade_date
    if isinstance(target_date, str):
        target_date = datetime.datetime.strptime(target_date.replace('-', ''), '%Y%m%d').date()
    branch = values.get('分支名称') or branch_name_from_svn(requirement.get('svn_url'))
    task_code = values.get('任务编号') or requirement_codes_display(requirement, sep=' / ') or requirement.get('title', '')
    content = values.get('任务内容') or requirement.get('description') or requirement.get('title', '')
    announcement = values.get('升级公告') or requirement.get('title') or content
    result = {
        '系统名': values.get('系统名') or requirement.get('system') or '车险承保中心',
        '分支名称': branch,
        '前端：全部': values.get('前端：全部') or '后端：全部',
        '任务编号': task_code,
        '任务内容': content,
        '升级公告': announcement,
        '编码人': values.get('编码人') or requirement.get('owner') or '',
        '代码是否已合并': values.get('代码是否已合并') or '否',
        '负责人': values.get('负责人') or requirement.get('owner') or '',
        '计划升级日期': target_date,
        '验证组测试是否通过': values.get('验证组测试是否通过') or '否',
        '备注': values.get('备注') or '',
        '系统操作改变': values.get('系统操作改变') or '否',
        '岗位菜单': values.get('岗位菜单') or '否',
        '历史数据': values.get('历史数据') or '否',
        '定时任务': values.get('定时任务') or '否',
        '开关新增': values.get('开关新增') or '否',
        '数据质量校验': values.get('数据质量校验') or '否',
        '平台/三方交互': values.get('平台/三方交互') or ('是' if requirement.get('needs_peripheral_upgrade') else '否'),
        '相关文档': values.get('相关文档') or ('是' if requirement.get('needs_interface_update') else '否'),
        '是否需要验证工号': values.get('是否需要验证工号') or '否',
        '验证机构': values.get('验证机构') or '全辖',
        '需要权限': values.get('需要权限') or '',
    }
    return result


def _dated_sheets(workbook):
    return [sheet for sheet in workbook.worksheets if re.fullmatch(r'20\d{6}', sheet.title)]


def _last_data_row(sheet):
    for row in range(sheet.max_row, 1, -1):
        if any(sheet.cell(row, column).value not in (None, '') for column in range(1, len(RELEASE_HEADERS) + 1)):
            return row
    return 1


def _copy_row_style(sheet, source_row, target_row):
    sheet.row_dimensions[target_row].height = sheet.row_dimensions[source_row].height
    for column in range(1, len(RELEASE_HEADERS) + 1):
        source = sheet.cell(source_row, column)
        target = sheet.cell(target_row, column)
        if source.has_style:
            target._style = copy.copy(source._style)
        if source.number_format:
            target.number_format = source.number_format
        target.alignment = copy.copy(source.alignment)
        target.protection = copy.copy(source.protection)


def _new_date_sheet(workbook, sheet_name):
    dated = _dated_sheets(workbook)
    if not dated:
        raise ValueError('发版清单中没有可复制的日期工作表')
    candidates = [sheet for sheet in dated if sheet.title < sheet_name]
    template = candidates[-1] if candidates else dated[-1]
    sheet = workbook.copy_worksheet(template)
    sheet.title = sheet_name
    for merged in list(sheet.merged_cells.ranges):
        if merged.min_row >= 2:
            sheet.unmerge_cells(str(merged))
    for row in range(2, max(sheet.max_row, 50) + 1):
        if row > sheet.max_row:
            _copy_row_style(sheet, max(2, sheet.max_row), row)
        for column in range(1, len(RELEASE_HEADERS) + 1):
            sheet.cell(row, column).value = None
    return sheet


def export_packaged_release_template(source_path, output_path):
    """写出只含表头和样式的发版清单，供安装包使用。

    源文件里的历史日期表和数据行是本机实例，不进入安装包。
    """
    source_path = os.path.abspath(source_path)
    output_path = os.path.abspath(output_path)
    if source_path == output_path:
        raise ValueError('打包用发版清单不能覆盖源文件')
    workbook = load_workbook(source_path)
    try:
        dated = _dated_sheets(workbook)
        if not dated:
            raise ValueError('发版清单中没有可复制的日期工作表')
        keep = max(dated, key=lambda sheet: sheet.title)
        last_column = max(keep.max_column or 0, len(RELEASE_HEADERS))
        for row in range(2, (keep.max_row or 1) + 1):
            for column in range(1, last_column + 1):
                cell = keep.cell(row, column)
                if isinstance(cell, MergedCell):
                    continue
                cell.value = None
                cell.hyperlink = None
                cell.comment = None
        for sheet in list(workbook.worksheets):
            if sheet is keep:
                continue
            title = sheet.title
            if re.fullmatch(r'20\d{6}', title) or title.startswith('20') or title == 'Sheet1':
                workbook.remove(sheet)
        headers = tuple(keep.cell(1, column).value for column in range(1, len(RELEASE_HEADERS) + 1))
        if headers != RELEASE_HEADERS:
            raise ValueError(f'{keep.title} 的 23 列表头与生产清单模板不一致')
        for row in range(2, (keep.max_row or 1) + 1):
            if any(keep.cell(row, column).value not in (None, '') for column in range(1, len(RELEASE_HEADERS) + 1)):
                raise ValueError('打包用发版清单仍含数据行')
        workbook.active = keep
        os.makedirs(os.path.dirname(output_path), exist_ok=True)
        workbook.save(output_path)
    finally:
        workbook.close()
    return output_path


def update_release_workbook(template_path, output_path, upgrade_date, rows):
    sheet_name = upgrade_date.strftime('%Y%m%d') if hasattr(upgrade_date, 'strftime') else str(upgrade_date).replace('-', '')
    if not re.fullmatch(r'20\d{6}', sheet_name):
        raise ValueError('升级日期必须为 yyyyMMdd')
    if not rows:
        raise ValueError('请至少选择一个需求或 BUG')
    workbook = load_workbook(template_path)
    try:
        sheet = workbook[sheet_name] if sheet_name in workbook.sheetnames else _new_date_sheet(workbook, sheet_name)
        headers = [sheet.cell(1, column).value for column in range(1, len(RELEASE_HEADERS) + 1)]
        if tuple(headers) != RELEASE_HEADERS:
            raise ValueError(f'{sheet.title} 的 23 列表头与生产清单模板不一致')
        start_row = _last_data_row(sheet) + 1
        for offset, row_values in enumerate(rows):
            target_row = start_row + offset
            if target_row > sheet.max_row:
                _copy_row_style(sheet, max(2, target_row - 1), target_row)
            for column, header in enumerate(RELEASE_HEADERS, 1):
                cell = sheet.cell(target_row, column)
                cell.value = row_values.get(header)
                if header == '计划升级日期':
                    cell.number_format = 'yyyy-mm-dd'
            if not sheet.row_dimensions[target_row].height:
                sheet.row_dimensions[target_row].height = 27
        os.makedirs(os.path.dirname(os.path.abspath(output_path)), exist_ok=True)
        workbook.save(output_path)
    finally:
        workbook.close()
    return {'path': output_path, 'sheet_name': sheet_name, 'start_row': start_row, 'end_row': start_row + len(rows) - 1}


def publish_release_materials(source, workbook, date_key, rows, packages, commit_ledger):
    """Stage the whole batch before publishing. Restore replaced files on a failed save."""
    root = os.path.dirname(os.path.abspath(workbook))
    sql_root = os.path.realpath(os.path.join(root, '升级SQL'))
    sql_paths = []
    seen = set()
    for artifact in packages:
        path = os.path.realpath(os.path.join(sql_root, artifact['relative_path']))
        if os.path.commonpath([sql_root, path]) != sql_root or os.path.normcase(path) in seen:
            raise ValueError('SQL 输出路径重复或超出升级目录，请检查系统目录配置。')
        sql_paths.append(path)
        seen.add(os.path.normcase(path))

    stage = tempfile.mkdtemp(prefix='.release-', dir=root)
    published = []
    keep_backups = False
    try:
        staged_book = os.path.join(stage, 'book.xlsx')
        result = update_release_workbook(source, staged_book, date_key, rows)
        ready = []
        for i, (path, artifact) in enumerate(zip(sql_paths, packages)):
            tmp = os.path.join(stage, f'{i}.sql')
            with open(tmp, 'w', encoding='utf-8-sig', newline='\n') as stream:
                stream.write(artifact['content'])
            ready.append((tmp, path))
        ready.append((staged_book, workbook))
        for i, (tmp, dest) in enumerate(ready):
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            backup = None
            if os.path.exists(dest):
                backup = os.path.join(stage, f'{i}.previous')
                shutil.copy2(dest, backup)
            os.replace(tmp, dest)
            published.append((dest, backup))
        commit_ledger()
        result['path'] = workbook
        return result, sql_paths
    except Exception as exc:
        failed = []
        for dest, backup in reversed(published):
            try:
                if backup is None:
                    os.unlink(dest)
                else:
                    os.replace(backup, dest)
            except OSError:
                failed.append(os.path.basename(dest))
        if failed:
            keep_backups = True
            raise OSError(f'以下文件未能恢复，请先核对再重试：{"、".join(failed)}。备份保留在 {stage}') from exc
        if isinstance(exc, (ValueError, OSError)):
            raise
        raise OSError('发版材料生成失败，请检查工作簿格式及输出目录。') from exc
    finally:
        if not keep_backups:
            shutil.rmtree(stage, ignore_errors=True)
