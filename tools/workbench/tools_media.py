# -*- coding: utf-8 -*-
"""Workspace media tools: zero-dependency image inspection/encoding and offline PPTX creation."""

from __future__ import annotations

import base64
import hashlib
import os
import struct

from .sandbox import (
    IMAGE_EXTENSIONS,
    MAX_IMAGE_FILE_SIZE,
    MAX_INLINE_IMAGE_DATA_URL_BYTES,
    MAX_VISION_ATTACHMENT_BYTES,
    MAX_VISION_TOTAL_BYTES,
    MAX_VISION_WIRE_RAW_BYTES,
    _file_fingerprint,
    _is_sensitive_credential_file,
    _is_within_workspace,
    _publish_staged_file,
    validate_path,
)


def has_valid_image_signature(raw: bytes) -> bool:
    """校验字节流头部是否匹配受支持的真实图片格式（PNG/JPEG/GIF/WebP/BMP）。"""
    if not raw or len(raw) < 2:
        return False
    if raw.startswith(b'\x89PNG\r\n\x1a\n'):
        return True
    if raw.startswith(b'\xff\xd8\xff'):
        return True
    if raw[:6] in (b'GIF87a', b'GIF89a'):
        return True
    if len(raw) >= 12 and raw[:4] == b'RIFF' and raw[8:12] == b'WEBP':
        return True
    if raw.startswith(b'BM'):
        return True
    return False


def resolve_vision_image_path(raw_path: str, workspace_dir: str = '') -> tuple[bool, str, bool, str]:
    """解析用户主动附带的视觉图片路径（允许工作区外本地图片，同时阻断敏感凭据与非法扩展名）。

    返回 ``(ok, resolved_path, inside_workspace, error)``。
    注意：Agent 自身工具 ``read_image`` 仍强制走 ``validate_path`` 工作区沙箱，不受此函数影响。
    """
    text = str(raw_path or '').strip()
    if not text:
        return False, '', False, '图片路径为空'
    ws = str(workspace_dir or '').strip()
    if not os.path.isabs(text):
        if not ws:
            return False, '', False, '相对路径图片缺少工作区根目录'
        ok, resolved, err = validate_path(text, ws)
        if not ok:
            return False, '', False, err
        if not os.path.isfile(resolved):
            return False, '', False, f'图片文件不存在: {text}'
        ext = os.path.splitext(resolved)[1].lower()
        if ext not in IMAGE_EXTENSIONS:
            return False, '', False, f'不支持的图片格式: {ext or "(无扩展名)"}'
        return True, resolved, True, ''

    resolved = os.path.realpath(text)
    if _is_sensitive_credential_file(text, resolved):
        return False, '', False, '禁止读取敏感凭据或密钥文件'
    if not os.path.isfile(resolved):
        return False, '', False, f'图片文件不存在: {os.path.basename(text)}'
    ext = os.path.splitext(resolved)[1].lower()
    if ext not in IMAGE_EXTENSIONS:
        return False, '', False, f'不支持的图片格式: {ext or "(无扩展名)"}'
    inside = bool(ws and os.path.isdir(ws) and _is_within_workspace(resolved, os.path.realpath(ws)))
    return True, resolved, inside, ''


def _detect_image_mime(ext: str, raw: bytes) -> str:
    if raw.startswith(b'\x89PNG\r\n\x1a\n'):
        return 'image/png'
    if raw.startswith(b'\xff\xd8\xff'):
        return 'image/jpeg'
    if raw[:6] in (b'GIF87a', b'GIF89a'):
        return 'image/gif'
    if len(raw) >= 12 and raw[:4] == b'RIFF' and raw[8:12] == b'WEBP':
        return 'image/webp'
    if raw.startswith(b'BM'):
        return 'image/bmp'
    ext_map = {
        '.png': 'image/png',
        '.jpg': 'image/jpeg',
        '.jpeg': 'image/jpeg',
        '.webp': 'image/webp',
        '.gif': 'image/gif',
        '.bmp': 'image/bmp',
    }
    return ext_map.get(str(ext or '').lower(), 'application/octet-stream')


def inspect_image_metadata(raw: bytes, ext: str = '') -> dict:
    """零依赖解析常见位图格式（PNG/JPEG/GIF/BMP/WebP）的宽高与 MIME。"""
    mime = _detect_image_mime(ext, raw)
    width = 0
    height = 0
    try:
        if mime == 'image/png' and len(raw) >= 24:
            width, height = struct.unpack('>II', raw[16:24])
        elif mime == 'image/gif' and len(raw) >= 10:
            width, height = struct.unpack('<HH', raw[6:10])
        elif mime == 'image/bmp' and len(raw) >= 26:
            width, height = struct.unpack('<ii', raw[18:26])
            width, height = abs(width), abs(height)
        elif mime == 'image/webp' and len(raw) >= 30:
            chunk = raw[12:16]
            if chunk == b'VP8X':
                width = 1 + int.from_bytes(raw[24:27], 'little')
                height = 1 + int.from_bytes(raw[27:30], 'little')
            elif chunk == b'VP8 ' and len(raw) >= 30:
                w_raw, h_raw = struct.unpack('<HH', raw[26:30])
                width, height = w_raw & 0x3FFF, h_raw & 0x3FFF
            elif chunk == b'VP8L' and len(raw) >= 25:
                bits = struct.unpack('<I', raw[21:25])[0]
                width = (bits & 0x3FFF) + 1
                height = ((bits >> 14) & 0x3FFF) + 1
        elif mime == 'image/jpeg' and len(raw) >= 4:
            idx = 2
            n = len(raw)
            while idx + 4 <= n:
                if raw[idx] != 0xFF:
                    idx += 1
                    continue
                while idx < n and raw[idx] == 0xFF:
                    idx += 1
                if idx >= n:
                    break
                marker = raw[idx]
                idx += 1
                if marker in (0xD8, 0xD9, 0x01) or 0xD0 <= marker <= 0xD7:
                    continue
                if idx + 2 > n:
                    break
                seg_len = struct.unpack('>H', raw[idx:idx + 2])[0]
                if seg_len < 2 or idx + seg_len > n:
                    break
                if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                    if seg_len >= 7:
                        height, width = struct.unpack('>HH', raw[idx + 3:idx + 7])
                    break
                idx += seg_len
    except (struct.error, ValueError, IndexError):
        width, height = 0, 0
    return {
        'mime': mime,
        'width': int(width),
        'height': int(height),
        'size': len(raw),
    }


def _compress_image_bytes_pillow(raw: bytes, target_bytes: int, max_edge: int = 1600) -> tuple[bytes, str] | None:
    """Optional non-Qt Pillow fallback for headless/runtime callers when image exceeds wire budget."""
    try:
        import io
        from PIL import Image
    except Exception:
        return None
    try:
        with Image.open(io.BytesIO(raw)) as im:
            im.load()
            if im.mode in ('RGBA', 'LA') or (im.mode == 'P' and 'transparency' in im.info):
                bg = Image.new('RGB', im.size, (255, 255, 255))
                rgba = im.convert('RGBA')
                bg.paste(rgba, mask=rgba.split()[-1])
                base_rgb = bg
            else:
                base_rgb = im.convert('RGB')
            ladder = [
                (max_edge, 82),
                (max_edge, 72),
                (1280, 74),
                (1280, 62),
                (1024, 66),
                (1024, 54),
                (800, 58),
                (800, 46),
                (640, 48),
                (512, 42),
            ]
            for edge, quality in ladder:
                cand = base_rgb
                if max(cand.width, cand.height) > edge:
                    cand = base_rgb.copy()
                    cand.thumbnail((edge, edge))
                buf = io.BytesIO()
                cand.save(buf, format='JPEG', quality=quality, optimize=True)
                out = buf.getvalue()
                if out and len(out) <= target_bytes:
                    return out, 'image/jpeg'
    except Exception:
        return None
    return None


def encode_image_data_url(
    resolved_path: str,
    *,
    max_bytes: int = MAX_VISION_ATTACHMENT_BYTES,
    max_wire_raw_bytes: int | None = None,
    require_magic: bool = True,
) -> dict:
    """读取已校验路径的本地图片并编码为 OpenAI Vision 兼容 data URL。"""
    if not os.path.isfile(resolved_path):
        return {'ok': False, 'error': '图片文件不存在'}
    ext = os.path.splitext(resolved_path)[1].lower()
    if ext not in IMAGE_EXTENSIONS:
        return {'ok': False, 'error': f'不支持的图片格式: {ext or "(无扩展名)"}'}
    try:
        size = os.path.getsize(resolved_path)
    except OSError as exc:
        return {'ok': False, 'error': f'无法读取图片大小: {exc}'}
    if size <= 0:
        return {'ok': False, 'error': '图片文件为空'}
    if size > max_bytes:
        return {'ok': False, 'error': f'图片超过大小上限（{size // 1024}KB > {max_bytes // 1024}KB）'}
    try:
        with open(resolved_path, 'rb') as fh:
            raw = fh.read(max_bytes + 1)
    except OSError as exc:
        return {'ok': False, 'error': f'读取图片失败: {exc}'}
    if len(raw) > max_bytes:
        return {'ok': False, 'error': f'图片超过大小上限（{max_bytes // 1024}KB）'}
    if require_magic and not has_valid_image_signature(raw):
        return {'ok': False, 'error': '文件内容不是有效的 PNG/JPG/WebP/GIF/BMP 图片'}
    meta = inspect_image_metadata(raw, ext)
    wire_raw = raw
    wire_mime = meta['mime']
    compressed = False
    if max_wire_raw_bytes is not None and max_wire_raw_bytes > 0 and len(wire_raw) > max_wire_raw_bytes:
        comp = _compress_image_bytes_pillow(wire_raw, max_wire_raw_bytes)
        if comp is not None:
            wire_raw, wire_mime = comp
            compressed = True
    b64 = base64.b64encode(wire_raw).decode('ascii')
    return {
        'ok': True,
        'mime': wire_mime,
        'width': meta['width'],
        'height': meta['height'],
        'size': meta['size'],
        'wire_size': len(wire_raw),
        'compressed': compressed,
        'sha256': hashlib.sha256(raw).hexdigest(),
        'data_url': f'data:{wire_mime};base64,{b64}',
    }


def _read_image_impl(relative_path: str, workspace_dir: str, include_base64: bool = False) -> dict:
    ok, resolved, err = validate_path(relative_path, workspace_dir)
    if not ok:
        return {'ok': False, 'error': err}
    if not os.path.isfile(resolved):
        return {'ok': False, 'error': f'图片文件不存在: {relative_path}'}
    ext = os.path.splitext(resolved)[1].lower()
    if ext not in IMAGE_EXTENSIONS:
        return {'ok': False, 'error': f'不支持的图片扩展名: {ext or "(无)"}，仅支持 PNG/JPG/WEBP/GIF/BMP'}
    try:
        size = os.path.getsize(resolved)
    except OSError as exc:
        return {'ok': False, 'error': f'无法获取图片信息: {exc}'}
    if size > MAX_IMAGE_FILE_SIZE:
        return {'ok': False, 'error': f'图片过大（{size // 1024}KB），最大允许 {MAX_IMAGE_FILE_SIZE // (1024 * 1024)}MB'}
    try:
        with open(resolved, 'rb') as fh:
            raw = fh.read(MAX_IMAGE_FILE_SIZE + 1)
    except OSError as exc:
        return {'ok': False, 'error': f'无法读取图片: {exc}'}
    meta = inspect_image_metadata(raw, ext)
    sha256 = hashlib.sha256(raw).hexdigest()
    info = {
        'path': relative_path,
        'mime': meta['mime'],
        'width': meta['width'],
        'height': meta['height'],
        'size': meta['size'],
        'sha256': sha256,
    }
    if include_base64:
        if len(raw) <= MAX_INLINE_IMAGE_DATA_URL_BYTES:
            info['data_url'] = f"data:{meta['mime']};base64,{base64.b64encode(raw).decode('ascii')}"
        else:
            info['data_url_omitted'] = (
                f'图片体积 {len(raw) // 1024}KB 超过工具内联上限 {MAX_INLINE_IMAGE_DATA_URL_BYTES // 1024}KB；'
                '请通过输入框左下角「+ → 添加图片分析」附加给支持视觉的模型直接看图。'
            )
    return {
        'ok': True,
        'path': relative_path,
        'sha256': sha256,
        'data': info,
    }


def _create_ppt_impl(
    relative_path: str,
    title: str,
    subtitle: str,
    slides: list,
    theme: str,
    workspace_dir: str,
    *,
    confirm_cb=None,
    cancel_cb=None,
    checkpoint=None,
) -> dict:
    from tools.pptx_builder import MAX_PPT_SLIDES, PPT_THEMES, build_pptx

    path = str(relative_path or '').strip()
    if not path.lower().endswith('.pptx'):
        return {'ok': False, 'error': '输出路径必须以 .pptx 结尾'}
    if confirm_cb is None:
        return {'ok': False, 'error': '生成 PPT 文件需要用户确认'}
    ok, resolved, err = validate_path(path, workspace_dir)
    if not ok:
        return {'ok': False, 'error': err}
    if not isinstance(slides, list):
        return {'ok': False, 'error': 'slides 必须是数组'}
    normalized_slides: list[dict] = []
    for idx, item in enumerate(slides[:MAX_PPT_SLIDES - 1], start=1):
        if not isinstance(item, dict):
            return {'ok': False, 'error': f'第 {idx} 页幻灯片参数格式无效，应为对象'}
        st = str(item.get('title') or '').strip()
        if not st:
            return {'ok': False, 'error': f'第 {idx} 页缺少 title'}
        sub = str(item.get('subtitle') or item.get('note') or '').strip()
        raw_bullets = item.get('bullets') or []
        if isinstance(raw_bullets, str):
            bullets = [line.strip() for line in raw_bullets.splitlines() if line.strip()]
        elif isinstance(raw_bullets, list):
            bullets = [str(b).strip() for b in raw_bullets if str(b).strip()]
        else:
            return {'ok': False, 'error': f'第 {idx} 页 bullets 应为字符串数组'}
        normalized_slides.append({'title': st, 'subtitle': sub, 'bullets': bullets})

    clean_title = str(title or '').strip() or '演示文稿'
    clean_sub = str(subtitle or '').strip()
    clean_theme = str(theme or 'prism').strip().lower()
    if clean_theme not in PPT_THEMES:
        clean_theme = 'prism'
    try:
        fingerprint = _file_fingerprint(resolved)
    except OSError:
        return {'ok': False, 'error': '无法核对当前 PPT 文件'}
    existed = fingerprint[0]
    outline_lines = [
        f'目标文件：{path}' + ('（将覆盖现有文件）' if existed else '（新建文件）'),
        f'配色主题：{clean_theme} · 共 {1 + len(normalized_slides)} 页（含封面）',
        f'封面：{clean_title}' + (f' — {clean_sub}' if clean_sub else ''),
        '',
    ]
    for page_no, spec in enumerate(normalized_slides, start=2):
        outline_lines.append(f'P{page_no}. {spec["title"]}' + (f'（{spec["subtitle"]}）' if spec['subtitle'] else ''))
        for bullet in spec['bullets'][:6]:
            outline_lines.append(f'   • {bullet}')
        if len(spec['bullets']) > 6:
            outline_lines.append(f'   • … 共 {len(spec["bullets"])} 条要点')

    if cancel_cb and cancel_cb():
        return {'ok': False, 'error': '任务已取消，未生成 PPT'}
    try:
        confirmed = bool(confirm_cb(f'确认生成 PPT: {path}', '\n'.join(outline_lines)))
    except Exception:
        confirmed = False
    if not confirmed:
        return {'ok': False, 'code': 'USER_DECLINED_FILE_CHANGE', 'error': '用户取消生成 PPT'}
    if cancel_cb and cancel_cb():
        return {'ok': False, 'error': '任务已取消，未生成 PPT'}
    ok, confirmed_path, err = validate_path(path, workspace_dir)
    if not ok or confirmed_path != resolved:
        return {'ok': False, 'error': err or '确认后目标路径已变化，拒绝写入'}

    def publish(staged, target):
        nonlocal fingerprint
        staged_sha = ''
        try:
            _ok_s, staged_sha = _file_fingerprint(staged)
        except OSError:
            staged_sha = ''
        for attempt in range(2):
            ok_inner, current_path, _ = validate_path(path, workspace_dir)
            if not ok_inner or current_path != target:
                raise ValueError('确认后目标路径已变化，拒绝写入')
            try:
                if checkpoint is not None:
                    receipt = checkpoint.prepare_before_mutation(
                        path,
                        target,
                        planned_after_sha256=staged_sha,
                        operation='modify' if fingerprint[0] else 'create',
                    )
                    if not receipt.ok:
                        raise RuntimeError(f'{receipt.code}:{receipt.error}')
                _publish_staged_file(staged, target, fingerprint, cancel_cb)
                return
            except FileExistsError:
                if checkpoint is not None and hasattr(checkpoint, 'abort_pending_mutation'):
                    checkpoint.abort_pending_mutation(path)
                if attempt or (cancel_cb and cancel_cb()):
                    raise
                fingerprint = _file_fingerprint(target)
                state = '将覆盖最新文件' if fingerprint[0] else '将新建文件'
                preview = '\n'.join([f'目标文件：{path}（{state}）', *outline_lines[1:]])
                if not confirm_cb(f'目标文件已变化，请重新确认生成 PPT: {path}', preview):
                    raise PermissionError('USER_DECLINED_FILE_CHANGE')
            except Exception:
                if checkpoint is not None and hasattr(checkpoint, 'abort_pending_mutation'):
                    checkpoint.abort_pending_mutation(path)
                raise

    try:
        built = build_pptx(
            resolved,
            title=clean_title,
            subtitle=clean_sub,
            slides=normalized_slides,
            theme=clean_theme,
            publish=publish,
        )
    except FileExistsError:
        return {'ok': False, 'error': '目标文件再次变化，已保留磁盘文件，请重新预览'}
    except PermissionError as exc:
        if exc.args == ('USER_DECLINED_FILE_CHANGE',):
            return {'ok': False, 'code': 'USER_DECLINED_FILE_CHANGE', 'error': '用户取消生成 PPT'}
        return {'ok': False, 'error': '目标 PPT 不可写'}
    except InterruptedError:
        return {'ok': False, 'error': '任务已取消，未生成 PPT'}
    except RuntimeError as exc:
        msg = str(exc)
        if msg.startswith((
            'CHECKPOINT_QUOTA_EXCEEDED:',
            'CHECKPOINT_GLOBAL_QUOTA_EXCEEDED:',
            'CHECKPOINT_WRITE_FAILED:',
            'CHECKPOINT_BACKUP_MISSING:',
            'CHECKPOINT_BACKUP_CORRUPTED:',
        )):
            code, detail = msg.split(':', 1)
            return {'ok': False, 'code': code, 'error': detail}
        return {'ok': False, 'error': f'生成 PPT 失败: {exc}'}
    except Exception as exc:
        return {'ok': False, 'error': f'生成 PPT 失败: {exc}'}

    after_sha = None
    try:
        _, after_sha = _file_fingerprint(resolved)
    except OSError:
        after_sha = None
    recovery_degraded = False
    recovery_warning = ''
    if checkpoint is not None and after_sha:
        ok_after, after_err = checkpoint.record_after_mutation(path, after_sha256=after_sha)
        if not ok_after:
            recovery_degraded = True
            recovery_warning = f'PPT 已生成，但撤回清单更新失败（{after_err}），恢复能力受损，请勿重试。'

    res_payload = {
        'ok': True,
        'path': path,
        'existed': fingerprint[0],
        'before_sha256': fingerprint[1] if fingerprint[0] else None,
        'after_sha256': after_sha,
        'action': 'create_ppt',
        'data': {
            'path': path,
            'title': built['title'],
            'slide_count': built['slide_count'],
            'theme': built['theme'],
            'size': built['size'],
        },
    }
    if recovery_degraded:
        res_payload['recovery_degraded'] = True
        res_payload['recovery_warning'] = recovery_warning
    return res_payload
