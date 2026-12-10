# -*- coding: utf-8 -*-
"""Out-of-process Windows native Explorer file/folder dialog helper (pure Win32 COM STA).

Why out-of-process:
PengToolsHub embeds QtWebEngine (Chromium) in its main process. Invoking Win32
IFileDialog in-process loads third-party Windows Shell extensions into the
Chromium process and causes RPC_E_WRONG_THREAD (0x8001010e) crashes or modal
deadlocks on confirmation. Running Win32 IFileOpenDialog / IFileSaveDialog in a
clean child process with ZERO PyQt6 / QtWebEngine loaded gives 100% genuine
Windows 10/11 Explorer dialogs (instant refresh, F5, Quick Access, search,
native Shell icons) with zero COM conflict.

Protocol (UTF-8 JSON over stdin/stdout):
  Request:  {"mode": "open"|"open_multi"|"save"|"dir",
             "title": "...", "start_dir": "...", "preselect": "...",
             "file_filter": "...", "confirm_overwrite": true,
             "owner_hwnd": 0}
  Response: {"ok": true, "accepted": true, "paths": [...], "selected_filter": "..."}
"""

from __future__ import annotations

import ctypes
import json
import os
import re
import sys
import uuid


_FILTER_GROUP_RE = re.compile(r'^(.*?)\(([^()]*)\)\s*$')
_SINGLE_EXT_RE = re.compile(r'^\*\.([A-Za-z0-9_]+)$')


def parse_qt_file_filters(file_filter: str) -> list[tuple[str, str, str]]:
    """Parse a Qt filter string into [(display_name, win32_spec, raw_qt_entry), ...]."""
    raw = str(file_filter or '').strip()
    if not raw:
        return []
    result: list[tuple[str, str, str]] = []
    for chunk in raw.split(';;'):
        entry = chunk.strip()
        if not entry:
            continue
        match = _FILTER_GROUP_RE.match(entry)
        if match:
            label = entry
            inner = match.group(2).strip()
        else:
            label = entry
            inner = entry
        tokens = [tok.strip() for tok in re.split(r'[\s;]+', inner) if tok.strip()]
        cleaned: list[str] = []
        for tok in tokens:
            if tok == '*':
                tok = '*.*'
            elif not tok.startswith('*') and '.' not in tok:
                tok = f'*.{tok}'
            if tok not in cleaned:
                cleaned.append(tok)
        spec = ';'.join(cleaned) if cleaned else '*.*'
        result.append((label, spec, entry))
    return result


def infer_default_extension(parsed_filters: list[tuple[str, str, str]]) -> str:
    """Return bare extension (without dot) if the first filter specifies a single extension."""
    if not parsed_filters:
        return ''
    specs = [s.strip() for s in parsed_filters[0][1].split(';') if s.strip()]
    if len(specs) != 1:
        return ''
    m = _SINGLE_EXT_RE.match(specs[0])
    return m.group(1) if m else ''


if sys.platform == 'win32':
    from ctypes import POINTER, Structure, byref, c_long, c_uint, c_ulong, c_void_p, c_wchar_p, cast

    _COINIT_APARTMENTTHREADED = 0x2
    _COINIT_DISABLE_OLE1DDE = 0x4
    _CLSCTX_INPROC_SERVER = 0x1
    _SIGDN_FILESYSPATH = 0x80058000
    _HR_CANCELLED = -2147023673  # 0x800704C7 (HRESULT_FROM_WIN32(ERROR_CANCELLED))

    _FOS_OVERWRITEPROMPT = 0x00000002
    _FOS_NOCHANGEDIR = 0x00000008
    _FOS_PICKFOLDERS = 0x00000020
    _FOS_FORCEFILESYSTEM = 0x00000040
    _FOS_ALLOWMULTISELECT = 0x00000200
    _FOS_PATHMUSTEXIST = 0x00000800
    _FOS_FILEMUSTEXIST = 0x00001000

    class _GUID(Structure):
        _fields_ = [
            ('Data1', c_ulong),
            ('Data2', ctypes.c_ushort),
            ('Data3', ctypes.c_ushort),
            ('Data4', ctypes.c_ubyte * 8),
        ]

        @classmethod
        def from_str(cls, text: str) -> '_GUID':
            u = uuid.UUID(text)
            d4 = (ctypes.c_ubyte * 8)(*u.bytes[8:16])
            return cls(u.time_low, u.time_mid, u.time_hi_version, d4)

    class _COMDLG_FILTERSPEC(Structure):
        _fields_ = [
            ('pszName', c_wchar_p),
            ('pszSpec', c_wchar_p),
        ]

    _CLSID_FileOpenDialog = _GUID.from_str('{DC1C5A9C-E88A-4DDE-A5A1-60F82A20AEF7}')
    _CLSID_FileSaveDialog = _GUID.from_str('{C0B4E2F3-BA21-4773-8DBA-335EC946EB8B}')
    _IID_IFileOpenDialog = _GUID.from_str('{D57C7288-D4AD-4768-BE02-9D969532D960}')
    _IID_IFileSaveDialog = _GUID.from_str('{84BCCD23-5FDE-4CDB-AEA4-AF64B83D78AB}')
    _IID_IShellItem = _GUID.from_str('{43826D1E-E718-42EE-BC55-A1E261C37BFE}')

    def _enable_per_monitor_dpi() -> None:
        try:
            user32 = ctypes.windll.user32
            user32.SetProcessDpiAwarenessContext.argtypes = [c_void_p]
            user32.SetProcessDpiAwarenessContext.restype = ctypes.c_int
            # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = (DPI_AWARENESS_CONTEXT)-4
            if user32.SetProcessDpiAwarenessContext(c_void_p(-4)):
                return
        except Exception:
            pass
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
            return
        except Exception:
            pass
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass

    def _vtable(ptr: c_void_p):
        vtbl_ptr = cast(ptr, POINTER(c_void_p)).contents
        return cast(vtbl_ptr, POINTER(c_void_p))

    def _com_call(ptr: c_void_p, index: int, restype, argtypes, *args):
        fn_type = ctypes.WINFUNCTYPE(restype, c_void_p, *argtypes)
        fn = fn_type(_vtable(ptr)[index])
        return fn(ptr, *args)

    def _com_release(ptr: c_void_p | None) -> None:
        if ptr and ptr.value:
            try:
                _com_call(ptr, 2, c_ulong, ())
            except Exception:
                pass

    def _shell_item_path(item_ptr: c_void_p, ole32) -> str:
        raw_ptr = c_void_p()
        hr = _com_call(item_ptr, 5, c_long, (c_ulong, POINTER(c_void_p)), _SIGDN_FILESYSPATH, byref(raw_ptr))
        if hr < 0 or not raw_ptr.value:
            return ''
        try:
            return ctypes.wstring_at(raw_ptr.value)
        finally:
            ole32.CoTaskMemFree(raw_ptr)

    def _create_shell_item(path: str, shell32) -> c_void_p | None:
        if not path or not os.path.isdir(path):
            return None
        item_ptr = c_void_p()
        hr = shell32.SHCreateItemFromParsingName(
            os.path.normpath(path),
            None,
            byref(_IID_IShellItem),
            byref(item_ptr),
        )
        if hr >= 0 and item_ptr.value:
            return item_ptr
        return None

    def show_win_native_dialog(request: dict) -> dict:
        """Show a real Windows Vista+ IFileOpenDialog / IFileSaveDialog in COM STA."""
        _enable_per_monitor_dpi()
        mode = str(request.get('mode') or 'open').strip().lower()
        title = str(request.get('title') or '').strip()
        start_dir = str(request.get('start_dir') or '').strip()
        preselect = str(request.get('preselect') or '').strip()
        file_filter = str(request.get('file_filter') or '').strip()
        confirm_overwrite = bool(request.get('confirm_overwrite', True))
        try:
            owner_hwnd = int(request.get('owner_hwnd') or 0)
        except (TypeError, ValueError):
            owner_hwnd = 0

        ole32 = ctypes.windll.ole32
        shell32 = ctypes.windll.shell32

        ole32.CoInitializeEx.argtypes = [c_void_p, c_ulong]
        ole32.CoInitializeEx.restype = c_long
        ole32.CoUninitialize.argtypes = []
        ole32.CoUninitialize.restype = None
        ole32.CoCreateInstance.argtypes = [POINTER(_GUID), c_void_p, c_ulong, POINTER(_GUID), POINTER(c_void_p)]
        ole32.CoCreateInstance.restype = c_long
        ole32.CoTaskMemFree.argtypes = [c_void_p]
        ole32.CoTaskMemFree.restype = None

        shell32.SHCreateItemFromParsingName.argtypes = [c_wchar_p, c_void_p, POINTER(_GUID), POINTER(c_void_p)]
        shell32.SHCreateItemFromParsingName.restype = c_long

        hr_init = ole32.CoInitializeEx(None, _COINIT_APARTMENTTHREADED | _COINIT_DISABLE_OLE1DDE)
        # S_OK (0) or S_FALSE (1) means COM is initialized on this STA thread and must be uninitialized.
        need_uninit = hr_init in (0, 1)
        if hr_init < 0:
            return {'ok': False, 'error': f'CoInitializeEx failed: 0x{hr_init & 0xFFFFFFFF:08X}'}

        dlg_ptr = c_void_p()
        folder_item = None
        try:
            is_save = mode == 'save'
            clsid = _CLSID_FileSaveDialog if is_save else _CLSID_FileOpenDialog
            iid = _IID_IFileSaveDialog if is_save else _IID_IFileOpenDialog
            hr = ole32.CoCreateInstance(byref(clsid), None, _CLSCTX_INPROC_SERVER, byref(iid), byref(dlg_ptr))
            if hr < 0 or not dlg_ptr.value:
                return {'ok': False, 'error': f'CoCreateInstance failed: 0x{hr & 0xFFFFFFFF:08X}'}

            # Options (read existing options and OR required flags)
            opts = c_ulong(0)
            _com_call(dlg_ptr, 10, c_long, (POINTER(c_ulong),), byref(opts))
            flags = opts.value | _FOS_FORCEFILESYSTEM | _FOS_NOCHANGEDIR | _FOS_PATHMUSTEXIST
            if mode == 'dir':
                flags |= _FOS_PICKFOLDERS
            elif mode == 'open':
                flags |= _FOS_FILEMUSTEXIST
            elif mode == 'open_multi':
                flags |= _FOS_FILEMUSTEXIST | _FOS_ALLOWMULTISELECT
            elif mode == 'save':
                if confirm_overwrite:
                    flags |= _FOS_OVERWRITEPROMPT
                else:
                    flags &= ~_FOS_OVERWRITEPROMPT
            _com_call(dlg_ptr, 9, c_long, (c_ulong,), flags)

            if title:
                _com_call(dlg_ptr, 17, c_long, (c_wchar_p,), title)

            if start_dir:
                folder_item = _create_shell_item(start_dir, shell32)
                if folder_item is not None:
                    _com_call(dlg_ptr, 12, c_long, (c_void_p,), folder_item)

            parsed_filters: list[tuple[str, str, str]] = []
            if mode != 'dir':
                parsed_filters = parse_qt_file_filters(file_filter)
                if parsed_filters:
                    spec_array = (_COMDLG_FILTERSPEC * len(parsed_filters))(
                        *(_COMDLG_FILTERSPEC(name, spec) for name, spec, _raw in parsed_filters)
                    )
                    _com_call(dlg_ptr, 4, c_long, (c_uint, POINTER(_COMDLG_FILTERSPEC)), len(parsed_filters), spec_array)
                    _com_call(dlg_ptr, 5, c_long, (c_uint,), 1)
                if preselect:
                    _com_call(dlg_ptr, 15, c_long, (c_wchar_p,), preselect)
                if is_save:
                    default_ext = infer_default_extension(parsed_filters)
                    if default_ext:
                        _com_call(dlg_ptr, 22, c_long, (c_wchar_p,), default_ext)

            # Show(hwndOwner)
            hwnd_arg = c_void_p(owner_hwnd) if owner_hwnd else c_void_p(0)
            hr_show = _com_call(dlg_ptr, 3, c_long, (c_void_p,), hwnd_arg)
            if hr_show == _HR_CANCELLED:
                return {'ok': True, 'accepted': False, 'paths': [], 'selected_filter': ''}
            if hr_show < 0:
                return {'ok': False, 'error': f'IFileDialog.Show failed: 0x{hr_show & 0xFFFFFFFF:08X}'}

            selected_filter = ''
            if parsed_filters:
                ftype_idx = c_uint(0)
                if _com_call(dlg_ptr, 6, c_long, (POINTER(c_uint),), byref(ftype_idx)) >= 0:
                    idx0 = int(ftype_idx.value) - 1
                    if 0 <= idx0 < len(parsed_filters):
                        selected_filter = parsed_filters[idx0][2]

            paths: list[str] = []
            if mode == 'open_multi':
                arr_ptr = c_void_p()
                hr_res = _com_call(dlg_ptr, 27, c_long, (POINTER(c_void_p),), byref(arr_ptr))
                if hr_res >= 0 and arr_ptr.value:
                    try:
                        count = c_ulong(0)
                        if _com_call(arr_ptr, 7, c_long, (POINTER(c_ulong),), byref(count)) >= 0:
                            for idx in range(int(count.value)):
                                item_ptr = c_void_p()
                                if _com_call(arr_ptr, 8, c_long, (c_ulong, POINTER(c_void_p)), idx, byref(item_ptr)) >= 0 and item_ptr.value:
                                    try:
                                        p = _shell_item_path(item_ptr, ole32)
                                        if p:
                                            paths.append(p)
                                    finally:
                                        _com_release(item_ptr)
                    finally:
                        _com_release(arr_ptr)
            else:
                item_ptr = c_void_p()
                hr_res = _com_call(dlg_ptr, 20, c_long, (POINTER(c_void_p),), byref(item_ptr))
                if hr_res >= 0 and item_ptr.value:
                    try:
                        p = _shell_item_path(item_ptr, ole32)
                        if p:
                            paths.append(p)
                    finally:
                        _com_release(item_ptr)

            return {
                'ok': True,
                'accepted': bool(paths),
                'paths': paths,
                'selected_filter': selected_filter,
            }
        except Exception as exc:
            return {'ok': False, 'error': f'{type(exc).__name__}: {exc}'}
        finally:
            _com_release(folder_item)
            _com_release(dlg_ptr)
            if need_uninit:
                ole32.CoUninitialize()
else:
    def show_win_native_dialog(request: dict) -> dict:
        return {'ok': False, 'error': 'Windows native dialog is only supported on win32'}


def main() -> int:
    try:
        raw = sys.stdin.buffer.read().decode('utf-8')
        request = json.loads(raw) if raw.strip() else {}
    except Exception as exc:
        out = {'ok': False, 'error': f'Invalid request JSON: {exc}'}
    else:
        out = show_win_native_dialog(request if isinstance(request, dict) else {})
    payload = json.dumps(out, ensure_ascii=False).encode('utf-8')
    sys.stdout.buffer.write(payload)
    sys.stdout.buffer.flush()
    return 0


if __name__ == '__main__':
    sys.exit(main())
