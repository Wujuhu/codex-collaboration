"""Cross-platform bridge between coding agents and local OpenAI Codex Desktop or CLI.

Subcommands:
  doctor        Discover native Codex and probe queue and app-server capabilities.
  projects      List registered Codex Desktop projects and check match against a workspace path.
  open-project  Create (if needed) and request Codex Desktop to open/register a workspace project.
  new           Start a new local Codex thread (under a project or as a projectless Recent chat).
  rename        Rename a local Codex thread via official `thread/name/set` without acquiring its writer lock.
  list          List recent local Codex threads (filtering out internal subagents by default).
  find          Locate local rollout history and return a complete-line cursor for plain JSONL.
  sync          Incrementally read newly appended user/assistant messages with exact byte-cursor commits.
  queue         Send a message to an existing Codex thread via `codex queue` with optional turn correlation tag.
  send          Arm the native watcher, enqueue once, and wait for the matching turn.
  watch         Zero-polling, zero-sleep watcher for Codex turn completion:
                - Windows: Win32 ReadDirectoryChangesW (overlapped I/O + WaitForMultipleObjects + CancelIoEx)
                - macOS/BSD: native select.kqueue() (KQ_FILTER_VNODE)
                - Linux: native libc inotify (inotify_init1 + poll)
"""

from __future__ import annotations

import argparse
from collections import deque
from contextlib import ExitStack
import ctypes
from datetime import datetime
import errno
import hashlib
import json
import math
import os
from pathlib import Path
import queue as queue_mod
import re
import select
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
from typing import Callable
import uuid


BRIDGE_TAG_PREFIX = "[codex-bridge-turn:"
BRIDGE_TAG_SUFFIX = "]"
WIN32_COMMAND_LINE_LIMIT = 32767
_BRIDGE_TAG = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")
_THREAD_UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\Z", re.IGNORECASE)
_ROLLOUT_FILENAME = re.compile(
    r"rollout-(\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2})-"
    r"([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})\.jsonl(?:\.zst)?\Z",
    re.IGNORECASE,
)


def _configure_stdio_utf8() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            if hasattr(stream, "reconfigure"):
                stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def _emit_json(obj: dict) -> None:
    text = json.dumps(obj, ensure_ascii=False)
    try:
        sys.stdout.write(text + "\n")
        sys.stdout.flush()
    except UnicodeEncodeError:
        sys.stdout.write(json.dumps(obj, ensure_ascii=True) + "\n")
        sys.stdout.flush()


if sys.platform == "win32":
    from ctypes import wintypes

    # Win32 constants for ReadDirectoryChangesW
    FILE_LIST_DIRECTORY = 0x0001
    FILE_SHARE_READ = 0x00000001
    FILE_SHARE_WRITE = 0x00000002
    FILE_SHARE_DELETE = 0x00000004
    OPEN_EXISTING = 3
    FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
    FILE_FLAG_OVERLAPPED = 0x40000000

    FILE_NOTIFY_CHANGE_FILE_NAME = 0x00000001
    FILE_NOTIFY_CHANGE_DIR_NAME = 0x00000002
    FILE_NOTIFY_CHANGE_SIZE = 0x00000008
    FILE_NOTIFY_CHANGE_LAST_WRITE = 0x00000010

    INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
    ERROR_MORE_DATA = 234
    ERROR_IO_PENDING = 997
    ERROR_NOTIFY_ENUM_DIR = 1022
    WAIT_OBJECT_0 = 0x00000000
    WAIT_TIMEOUT = 0x00000102
    INFINITE = 0xFFFFFFFF

    class OVERLAPPED(ctypes.Structure):
        _fields_ = [
            ("Internal", ctypes.c_void_p),
            ("InternalHigh", ctypes.c_void_p),
            ("Offset", wintypes.DWORD),
            ("OffsetHigh", wintypes.DWORD),
            ("hEvent", wintypes.HANDLE),
        ]


def _load_kernel32():
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)

    k32.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    k32.CreateFileW.restype = wintypes.HANDLE

    k32.CreateEventW.argtypes = [
        ctypes.c_void_p,
        wintypes.BOOL,
        wintypes.BOOL,
        wintypes.LPCWSTR,
    ]
    k32.CreateEventW.restype = wintypes.HANDLE

    k32.ResetEvent.argtypes = [wintypes.HANDLE]
    k32.ResetEvent.restype = wintypes.BOOL

    k32.ReadDirectoryChangesW.argtypes = [
        wintypes.HANDLE,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.BOOL,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.POINTER(OVERLAPPED),
        ctypes.c_void_p,
    ]
    k32.ReadDirectoryChangesW.restype = wintypes.BOOL

    k32.WaitForMultipleObjects.argtypes = [
        wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE), wintypes.BOOL, wintypes.DWORD
    ]
    k32.WaitForMultipleObjects.restype = wintypes.DWORD

    k32.GetOverlappedResult.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(OVERLAPPED),
        ctypes.POINTER(wintypes.DWORD),
        wintypes.BOOL,
    ]
    k32.GetOverlappedResult.restype = wintypes.BOOL

    k32.CancelIoEx.argtypes = [wintypes.HANDLE, ctypes.POINTER(OVERLAPPED)]
    k32.CancelIoEx.restype = wintypes.BOOL

    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.CloseHandle.restype = wintypes.BOOL
    return k32


def _cancel_overlapped_and_wait(kernel32, dir_handle, overlapped) -> None:
    """Cancel pending overlapped I/O and wait until the kernel finishes referencing buffers."""
    try:
        kernel32.CancelIoEx(dir_handle, ctypes.byref(overlapped))
        transferred = wintypes.DWORD(0)
        kernel32.GetOverlappedResult(
            dir_handle, ctypes.byref(overlapped), ctypes.byref(transferred), True
        )
    except Exception:
        pass


def default_codex_home() -> Path:
    codex_home = os.environ.get("CODEX_HOME")
    if codex_home:
        return Path(_expand_and_clean_path(codex_home))
    return Path.home() / ".codex"


def default_sessions_dir(codex_home: Path | None = None) -> Path:
    base = codex_home if codex_home is not None else default_codex_home()
    return base / "sessions"


def _strip_win32_extended_prefix(raw: str) -> str:
    if sys.platform != "win32":
        return raw
    if raw[:8].replace("/", "\\").casefold() == "\\\\?\\unc\\":
        return "\\\\" + raw[8:]
    if raw[:4].replace("/", "\\") == "\\\\?\\" and re.match(r"[a-zA-Z]:[\\/]", raw[4:]):
        return raw[4:]
    return raw


def _expand_and_clean_path(path_str: str | Path) -> str:
    raw = os.path.expanduser(str(path_str))
    return os.path.normpath(os.path.abspath(raw))


def _norm_path(path_str: str | Path) -> str:
    return os.path.normcase(_strip_win32_extended_prefix(_expand_and_clean_path(path_str)))


def _safe_mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return -1.0


def _safe_size(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return -1


def _record_boundary(source, offset: int) -> int:
    """Move a byte position to the most recent complete record boundary."""
    while offset:
        start = max(0, offset - 8192)
        source.seek(start)
        newline = source.read(offset - start).rfind(b"\n")
        if newline >= 0:
            return start + newline + 1
        offset = start
    return 0


def _complete_line_offset(path: Path) -> int:
    """Return a byte position immediately after a complete JSONL record."""
    try:
        with path.open("rb") as source:
            return _record_boundary(source, source.seek(0, os.SEEK_END))
    except OSError:
        pass
    return 0


def _file_id(source) -> list[int]:
    stat = os.fstat(source.fileno())
    return [stat.st_dev, stat.st_ino]


def _cursor_anchor(source, offset: int) -> str:
    start = max(0, offset - 8192)
    source.seek(start)
    return hashlib.sha256(source.read(offset - start)).hexdigest()


def _source_cursor(source, path: Path, offset: int) -> dict:
    return {
        "path": str(path),
        "offset": offset,
        "file_id": _file_id(source),
        "anchor": _cursor_anchor(source, offset),
    }


def _make_rollout_cursor(path: Path, offset: int) -> dict | None:
    try:
        with path.open("rb") as source:
            return _source_cursor(source, path, offset)
    except OSError:
        return None


def _rollout_cursor_matches(source, cursor: dict) -> bool:
    return (
        _file_id(source) == cursor.get("file_id")
        and _cursor_anchor(source, cursor["offset"]) == cursor.get("anchor")
    )


def _is_subagent_source(source: object) -> bool:
    return isinstance(source, dict) and "subagent" in source


def _format_bridge_tag(tag: str) -> str:
    return f"{BRIDGE_TAG_PREFIX}{tag}{BRIDGE_TAG_SUFFIX}"


def load_global_state(codex_home: Path | None = None) -> tuple[dict | None, str, str | None]:
    """Read ~/.codex/.codex-global-state.json.

    Returns (data_or_none, state_status, error_message) where state_status is one of:
    'ok', 'missing', 'read_error', 'invalid_json', 'invalid_schema'.
    """
    home = codex_home or default_codex_home()
    state_path = home / ".codex-global-state.json"
    if not state_path.exists():
        return None, "missing", f"State file not found: {state_path}"
    if not state_path.is_file():
        return None, "read_error", f"State path is not a file: {state_path}"
    try:
        raw = state_path.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError as exc:
        return None, "invalid_json", f"Invalid UTF-8 in {state_path}: {exc}"
    except OSError as exc:
        return None, "read_error", f"Failed to read {state_path}: {exc}"
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        return None, "invalid_json", f"Invalid JSON in {state_path}: {exc}"
    if not isinstance(data, dict):
        return None, "invalid_json", f"Expected JSON object in {state_path}"
    if "local-projects" in data and not isinstance(data["local-projects"], dict):
        return None, "invalid_schema", f"Expected local-projects to be a JSON object in {state_path}"
    return data, "ok", None


def parse_codex_projects_from_state(data: dict) -> tuple[list[dict], dict[str, str]]:
    """Extract ordered project entries and normalized-root -> custom-label map."""
    raw_projects = data.get("local-projects")
    if not isinstance(raw_projects, dict):
        return [], {}

    order = data.get("project-order")
    if not isinstance(order, list):
        order = []

    labels: dict[str, str] = {}
    for k, v in data.items():
        if "workspace-root-labels" in k and isinstance(v, dict):
            for rk, rv in v.items():
                if isinstance(rk, str) and rk.strip() and isinstance(rv, str) and rv.strip():
                    labels[_norm_path(rk)] = rv.strip()

    ordered_ids: list[str] = []
    seen: set[str] = set()
    for pid in order:
        if isinstance(pid, str) and pid in raw_projects and pid not in seen:
            ordered_ids.append(pid)
            seen.add(pid)
    for pid in raw_projects:
        if isinstance(pid, str) and pid not in seen:
            ordered_ids.append(pid)
            seen.add(pid)

    result: list[dict] = []
    for pid in ordered_ids:
        info = raw_projects.get(pid)
        if not isinstance(info, dict):
            continue
        raw_roots = info.get("rootPaths")
        root_paths = (
            [rp for rp in raw_roots if isinstance(rp, str) and rp.strip()]
            if isinstance(raw_roots, list)
            else []
        )
        primary_root = root_paths[0] if root_paths else ""
        base_name = info.get("name") if isinstance(info.get("name"), str) else ""
        display_name = (
            (labels.get(_norm_path(primary_root)) if primary_root else None)
            or base_name
            or (Path(primary_root).name if primary_root else pid)
        )
        result.append(
            {
                "id": pid,
                "name": display_name,
                "base_name": base_name or display_name,
                "root_path": primary_root,
                "root_paths": root_paths,
            }
        )
    return result, labels


def load_codex_projects(codex_home: Path | None = None) -> list[dict]:
    data, status, _ = load_global_state(codex_home)
    if status != "ok" or data is None:
        return []
    projects, _ = parse_codex_projects_from_state(data)
    return projects


def _read_session_index(codex_home: Path | None = None) -> dict[str, dict]:
    home = codex_home or default_codex_home()
    idx_path = home / "session_index.jsonl"
    entries: dict[str, dict] = {}
    if not idx_path.is_file():
        return entries
    try:
        with idx_path.open("r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(obj, dict):
                    continue
                tid = obj.get("id")
                if isinstance(tid, str):
                    entries[tid.casefold()] = obj
    except OSError:
        pass
    return entries


def _project_membership(thread_id: str, assignments: dict, projectless_ids: set[str]) -> tuple[str, str | None]:
    assignment = assignments.get(thread_id)
    project_id = assignment.get("projectId") if isinstance(assignment, dict) else None
    if isinstance(project_id, str) and project_id:
        return ("unknown", None) if thread_id in projectless_ids else ("project", project_id)
    return ("projectless", None) if thread_id in projectless_ids else ("unknown", None)


def _project_thread_state(state: dict) -> tuple[dict, set[str]]:
    assignments = state.get("thread-project-assignments")
    projectless = state.get("projectless-thread-ids")
    return (
        assignments if isinstance(assignments, dict) else {},
        {tid for tid in projectless if isinstance(tid, str)} if isinstance(projectless, list) else set(),
    )


def _pick_projectless_cwd(codex_home: Path) -> Path:
    registered_roots: set[str] = set()
    for proj in load_codex_projects(codex_home):
        for rp in proj.get("root_paths") or []:
            registered_roots.add(_norm_path(rp))

    home_dir = Path.home()
    if _norm_path(home_dir) not in registered_roots:
        return home_dir

    return Path(tempfile.gettempdir())


def _codex_help(exe: Path, subcommand: str) -> str:
    try:
        proc = subprocess.run(
            [str(exe), subcommand, "--help"],
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return proc.stdout if proc.returncode == 0 else ""


def _queue_capabilities(exe: Path) -> tuple[bool, bool, bool]:
    help_text = _codex_help(exe, "queue")
    # Older binaries can exit 0 and print top-level help for "queue --help".
    if not re.search(r"^Usage:\s+codex(?:\.exe)?\s+queue(?:\s|$)", help_text, re.M | re.I):
        return False, False, False
    return True, bool(re.search(r"^\s*--resume(?:\s|$)", help_text, re.M)), bool(
        re.search(r"^\s*--remote(?:\s|$)", help_text, re.M)
    )


def _supports_app_server_stdio(exe: Path) -> bool:
    help_text = _codex_help(exe, "app-server")
    return bool(
        re.search(r"^Usage:[ \t]+codex(?:\.exe)?[ \t]+app-server(?:\s|$)", help_text, re.M | re.I)
        and re.search(r"^[ \t]*--listen(?:\s|$)", help_text, re.M)
    )


def _supports_app_command(exe: Path) -> bool:
    help_text = _codex_help(exe, "app")
    return bool(re.search(r"^Usage:\s+codex(?:\.exe)?\s+app(?:\s|$)", help_text, re.M | re.I))


def _watch_backend_name() -> str:
    if sys.platform == "win32":
        return "windows_rdcw"
    if sys.platform.startswith("linux"):
        return "linux_inotify"
    if hasattr(select, "kqueue"):
        return "macos_kqueue"
    return "unsupported"


def _find_windows_desktop_bins() -> list[Path]:
    local_app_data = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    bin_dir = local_app_data / "OpenAI" / "Codex" / "bin"
    # Desktop can retain an older top-level launcher beside its versioned native binaries.
    managed = sorted(bin_dir.glob("*/codex.exe"), key=_safe_mtime, reverse=True)
    return [*managed, bin_dir / "codex.exe"]


def _find_store_codex_exes() -> list[Path]:
    found: list[Path] = []
    if sys.platform != "win32":
        return found

    try:
        import winreg

        reg_path = (
            r"Software\Classes\Local Settings\Software\Microsoft\Windows"
            r"\CurrentVersion\AppModel\Repository\Packages"
        )
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, reg_path) as key:
            idx = 0
            while True:
                try:
                    sub_name = winreg.EnumKey(key, idx)
                    idx += 1
                except OSError:
                    break
                if not sub_name.lower().startswith("openai.codex_"):
                    continue
                try:
                    with winreg.OpenKey(key, sub_name) as sub_key:
                        root, _ = winreg.QueryValueEx(sub_key, "PackageRootFolder")
                    exe = Path(root) / "app" / "resources" / "codex.exe"
                    if exe.is_file():
                        found.append(exe)
                except OSError:
                    continue
    except Exception:
        pass

    if not found:
        try:
            proc = subprocess.run(
                [
                    "powershell",
                    "-NoProfile",
                    "-Command",
                    "(Get-AppxPackage -Name 'OpenAI.Codex' | Select-Object -ExpandProperty InstallLocation)",
                ],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            if proc.returncode == 0:
                for line in proc.stdout.splitlines():
                    loc = line.strip()
                    if loc:
                        exe = Path(loc) / "app" / "resources" / "codex.exe"
                        if exe.is_file():
                            found.append(exe)
        except Exception:
            pass

    found.sort(key=_safe_mtime, reverse=True)
    return found


def _find_macos_codex_bins() -> list[Path]:
    if sys.platform != "darwin":
        return []
    home = Path.home()
    managed_bin = home / "Library/Application Support/OpenAI/Codex/bin"
    managed = sorted(
        managed_bin.glob("*/codex"),
        key=lambda path: (_safe_mtime(path), path.parent.name),
        reverse=True,
    )
    application_dirs = (Path("/Applications"), home / "Applications")
    candidates = [
        *managed,
        managed_bin / "codex",
        *(
            directory / "ChatGPT.app/Contents/Resources" / binary
            for binary in ("codex-cli/bin/codex", "codex")
            for directory in application_dirs
        ),
        *(
            directory / "Codex.app/Contents/Resources" / binary
            for directory in application_dirs
            for binary in ("codex", "bin/codex")
        ),
    ]
    which_bin = shutil.which("codex")
    if which_bin:
        candidates.append(Path(which_bin))
    # Noninteractive shells may omit these directories from PATH.
    candidates.extend((
        Path("/opt/homebrew/bin/codex"),
        Path("/usr/local/bin/codex"),
        home / ".local/bin/codex",
        home / ".npm-global/bin/codex",
        home / ".cargo/bin/codex",
    ))
    return [p for p in candidates if p.is_file()]


def _find_linux_codex_bins() -> list[Path]:
    if not sys.platform.startswith("linux"):
        return []
    candidates = [
        Path.home() / ".local" / "bin" / "codex",
        Path.home() / ".npm-global" / "bin" / "codex",
        Path.home() / ".cargo" / "bin" / "codex",
        Path("/usr/local/bin/codex"),
        Path("/usr/bin/codex"),
    ]
    shim = shutil.which("codex")
    if shim:
        shim_path = Path(shim)
        candidates.append(shim_path)
        try:
            resolved = shim_path.resolve()
            vendor = resolved.parent.parent / "node_modules" / "@openai"
            candidates.extend(vendor.glob("codex-linux-*/vendor/*/codex/codex"))
            candidates.extend(vendor.glob("codex-linux-*/vendor/*/bin/codex"))
        except OSError:
            pass
    return [p for p in candidates if p.is_file()]


def find_codex_exe(
    explicit: str | None = None,
    verify_queue: bool = False,
    *,
    require_resume: bool = False,
    require_remote: bool = False,
) -> Path | None:
    candidates: list[Path] = []

    configured = explicit or os.environ.get("CODEX_BIN")
    if configured:
        candidates.append(Path(_expand_and_clean_path(configured)))
    else:
        if sys.platform == "win32":
            candidates.extend(_find_windows_desktop_bins())
            candidates.extend(_find_store_codex_exes())
            shim = shutil.which("codex")
            if shim:
                vendor = Path(shim).parent / "node_modules" / "@openai" / "codex" / "node_modules" / "@openai"
                candidates.extend(vendor.glob("codex-win32-*/vendor/*/bin/codex.exe"))
                candidates.extend(vendor.glob("codex-win32-*/vendor/*/codex/codex.exe"))
        elif sys.platform == "darwin":
            candidates.extend(_find_macos_codex_bins())
        elif sys.platform.startswith("linux"):
            candidates.extend(_find_linux_codex_bins())
        if sys.platform != "darwin":
            which_bin = shutil.which("codex.exe" if sys.platform == "win32" else "codex")
            if which_bin:
                candidates.append(Path(which_bin))

    seen: set[str] = set()
    unique: list[Path] = []
    for cand in candidates:
        if sys.platform == "win32" and cand.suffix.lower() != ".exe":
            continue
        key = str(cand).lower() if sys.platform == "win32" else str(cand)
        if key not in seen and cand.is_file() and os.access(cand, os.X_OK):
            seen.add(key)
            unique.append(cand)

    if not unique:
        return None

    if configured and not (verify_queue or require_resume or require_remote):
        return unique[0]

    for cand in unique:
        queue, resume, remote = _queue_capabilities(cand)
        if queue and (not require_resume or resume) and (not require_remote or remote):
            return cand
    return None if verify_queue or require_resume or require_remote else unique[0]


def cmd_doctor(args: argparse.Namespace) -> int:
    exe = find_codex_exe(args.codex_bin)
    queue, resume, remote = _queue_capabilities(exe) if exe else (False, False, False)
    app_server_supported = _supports_app_server_stdio(exe) if exe else False
    _emit_json(
        {
            "status": "ok" if queue else "unsupported",
            "platform": sys.platform,
            "watch_backend": _watch_backend_name(),
            "codex_exe": str(exe) if exe else None,
            "queue_supported": queue,
            "resume_supported": resume,
            "remote_supported": remote,
            "app_server_supported": app_server_supported,
        }
    )
    return 0 if queue else 2


def read_session_meta(path: Path) -> dict | None:
    try:
        with path.open("rb") as source:
            return _session_meta_from_line(source.readline())
    except OSError:
        return None


def _meta_matches_thread(meta: dict | None, thread_id: str) -> bool:
    if not isinstance(meta, dict):
        return False
    actual = meta.get("id") or meta.get("session_id")
    return isinstance(actual, str) and actual.casefold() == thread_id.casefold()


def _validate_rollout_thread(path: Path, thread_id: str) -> tuple[bool, str | None]:
    """Verify that an explicit rollout file belongs to thread_id."""
    meta = read_session_meta(path)
    if meta is None:
        return False, None
    actual = meta.get("id") or meta.get("session_id")
    if _meta_matches_thread(meta, thread_id):
        return True, actual
    return False, actual if isinstance(actual, str) else None


def find_compressed_rollout_for_thread(sessions_dir: Path, thread_id: str) -> Path | None:
    if not sessions_dir.exists():
        return None
    candidates = [
        p for p in sessions_dir.rglob("rollout-*.jsonl.zst")
        if (match := _ROLLOUT_FILENAME.fullmatch(p.name))
        and match[2].casefold() == thread_id.casefold() and p.is_file()
    ]
    if not candidates:
        return None
    candidates.sort(key=_safe_mtime, reverse=True)
    return candidates[0]


def find_rollout_for_thread(sessions_dir: Path, thread_id: str) -> Path | None:
    if not sessions_dir.exists():
        return None

    fast_candidates = [p for p in sessions_dir.rglob(f"rollout-*{thread_id}*.jsonl") if p.is_file()]
    fast_candidates.sort(key=_rollout_selection_key, reverse=True)
    for cand in fast_candidates:
        if _meta_matches_thread(read_session_meta(cand), thread_id):
            return cand

    all_files = [p for p in sessions_dir.rglob("rollout-*.jsonl") if p.is_file()]
    all_files.sort(key=_rollout_selection_key, reverse=True)
    for cand in all_files:
        if _meta_matches_thread(read_session_meta(cand), thread_id):
            return cand
    return None


def _indexed_timestamp(value: str) -> float:
    # Older fromisoformat versions require three or six fractional digits.
    value = re.sub(
        r"\.([0-9]+)(?=(?:Z|[+-][0-9]{2}:[0-9]{2})?$)",
        lambda match: "." + match[1][:6].ljust(6, "0"),
        value,
    )
    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


def list_recent_threads(
    sessions_dir: Path,
    limit: int,
    include_subagents: bool = False,
    cwd_filter: str | None = None,
    codex_home: Path | None = None,
) -> list[dict]:
    if limit <= 0 or not sessions_dir.exists():
        return []

    files = [
        p for p in sessions_dir.rglob("rollout-*.jsonl*")
        if p.name.endswith((".jsonl", ".jsonl.zst")) and p.is_file()
    ]
    plain_names = {p for p in files if p.name.endswith(".jsonl")}
    index = _read_session_index(codex_home)
    state_data, state_status, _ = load_global_state(codex_home)
    projects: list[dict] = []
    project_by_id: dict[str, str] = {}
    root_to_project: dict[str, str] = {}
    thread_assignments: dict = {}
    projectless_ids: set[str] = set()

    if state_status == "ok" and state_data is not None:
        projects, _ = parse_codex_projects_from_state(state_data)
        for proj in projects:
            project_by_id[proj["id"]] = proj["name"]
            for rp in proj.get("root_paths") or []:
                root_to_project[_norm_path(rp)] = proj["name"]
        thread_assignments, projectless_ids = _project_thread_state(state_data)

    norm_filter = _norm_path(cwd_filter) if cwd_filter else None

    ranked: list[tuple[tuple[float, bool, str], dict]] = []
    for path in files:
        try:
            st = path.stat()
        except OSError:
            continue

        compressed = path.name.endswith(".jsonl.zst")
        file_match = _ROLLOUT_FILENAME.fullmatch(path.name)
        if compressed:
            if not file_match:
                continue
            plain = path.with_suffix("")
            if plain in plain_names and _safe_size(plain) >= 0:
                continue
            tid = file_match[2].casefold()
            entry = index.get(tid, {})
            meta = entry
        else:
            meta = read_session_meta(path)
            if not meta:
                continue
            tid = meta.get("id") or meta.get("session_id")
            if not isinstance(tid, str) or not tid:
                continue
            entry = index.get(tid.casefold(), {})

        source = meta.get("source")
        if not include_subagents and _is_subagent_source(source):
            continue
        cwd = meta.get("cwd") if isinstance(meta.get("cwd"), str) else None
        if norm_filter and (not cwd or _norm_path(cwd) != norm_filter):
            continue

        proj_name = None
        proj_source = None
        membership, project_id = _project_membership(tid, thread_assignments, projectless_ids)
        if membership == "project":
            proj_name = project_by_id.get(project_id)
            proj_source = "explicit_assignment"
        elif membership == "projectless":
            proj_source = "projectless"
        elif cwd and tid not in thread_assignments and tid not in projectless_ids:
            matched_name = root_to_project.get(_norm_path(cwd))
            if matched_name:
                proj_name = matched_name
                proj_source = "cwd_match"

        recency = st.st_mtime
        updated_at = entry.get("updated_at")
        try:
            if compressed and file_match:
                recency = datetime.strptime(file_match[1], "%Y-%m-%dT%H-%M-%S").timestamp()
            if isinstance(updated_at, str) and updated_at:
                indexed_time = _indexed_timestamp(updated_at)
                recency = indexed_time if compressed else max(recency, indexed_time)
        except (ValueError, OverflowError, OSError):
            pass
        title = entry.get("thread_name")
        ranked.append((
            (recency, not compressed, path.name),
            {
                "thread_id": tid,
                "title": title.strip() or None if isinstance(title, str) else None,
                "project_name": proj_name,
                "project_id": project_id,
                "project_source": proj_source,
                "originator": meta.get("originator"),
                "source": source,
                "cwd": cwd,
                "rollout_path": str(path),
                "compressed": compressed,
                "resumable": not compressed,
                "updated_at": updated_at if isinstance(updated_at, str) else None,
                "size": st.st_size,
                "mtime": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(st.st_mtime)),
            },
        ))
    ranked.sort(key=lambda row: row[0], reverse=True)
    seen_ids: set[str] = set()
    items: list[dict] = []
    for _, item in ranked:
        key = item["thread_id"].casefold()
        if key in seen_ids:
            continue
        seen_ids.add(key)
        items.append(item)
        if len(items) >= limit:
            break
    return items


def extract_message_text(payload: dict) -> str | None:
    content = payload.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, dict):
                text = item.get("text") or item.get("output_text") or item.get("input_text")
                if isinstance(text, str):
                    parts.append(text)
        if parts:
            return "\n".join(parts)
    return None


def _is_system_wrapper_user_text(text: str) -> bool:
    stripped = text.lstrip()
    wrapper_prefixes = (
        "<environment_context>",
        "<INSTRUCTIONS>",
        "# AGENTS.md instructions",
        "<permissions instructions>",
        "<collaboration_mode>",
        "<turn_aborted>",
    )
    return any(stripped.startswith(prefix) for prefix in wrapper_prefixes)


def _strip_bridge_tag(text: str) -> tuple[str, str | None]:
    """Recognize only the exact first-line marker emitted by queue."""
    first, separator, body = text.partition("\n")
    first = first.removesuffix("\r")
    if first.startswith(BRIDGE_TAG_PREFIX) and first.endswith(BRIDGE_TAG_SUFFIX):
        tag = first[len(BRIDGE_TAG_PREFIX) : -len(BRIDGE_TAG_SUFFIX)]
        if _BRIDGE_TAG.fullmatch(tag):
            return body if separator else "", tag
    return text, None


class IncrementalParser:
    """Read complete rollout lines and correlate a marked input to a specific turn."""

    def __init__(
        self,
        thread_id: str,
        path: Path,
        offset: int,
        correlation_id: str | None = None,
        resume_state: dict | None = None,
    ) -> None:
        state = resume_state or {}
        self.thread_id = thread_id
        self.path = path
        self.committed_offset = max(0, offset)
        self.read_offset = self.committed_offset
        self.buffer = b""
        self.correlation_id = correlation_id
        self.active_turn_id: str | None = state.get("active_turn_id")
        self.target_turn_id: str | None = state.get("target_turn_id")
        self.last_final_answer: str | None = state.get("last_final_answer")
        self.skipped_unrelated_turns = state.get("skipped_unrelated_turns", 0)
        self.diagnostics: list[str] = list(state.get("diagnostics", []))
        self.source_truncated = False
        cursor = state.get("cursor")
        self._cursor = cursor if (
            isinstance(cursor, dict)
            and isinstance(cursor.get("path"), str)
            and _norm_path(cursor["path"]) == _norm_path(path)
            and cursor.get("offset") == self.offset
        ) else None

    @property
    def offset(self) -> int:
        return self.committed_offset

    @property
    def target_seen(self) -> bool:
        return self.correlation_id is None or self.target_turn_id is not None

    def resume_state(self) -> dict:
        return {
            "version": 1,
            "thread_id": self.thread_id,
            "correlation_id": self.correlation_id,
            "cursor": self._cursor or {
                "path": str(self.path), "offset": self.offset, "file_id": None, "anchor": None,
            },
            "active_turn_id": self.active_turn_id,
            "target_turn_id": self.target_turn_id,
            "last_final_answer": self.last_final_answer,
            "skipped_unrelated_turns": self.skipped_unrelated_turns,
            "diagnostics": self.diagnostics,
        }

    def switch_path(self, new_path: Path) -> None:
        self.path = new_path
        self.committed_offset = 0
        self.read_offset = 0
        self.buffer = b""
        self._cursor = None

    def _consume_event(self, event: dict) -> dict | None:
        event_type = event.get("type")
        payload = event.get("payload")
        if not isinstance(payload, dict):
            return None
        event_thread = payload.get("thread_id") or payload.get("threadId")
        if isinstance(event_thread, str) and event_thread.casefold() != self.thread_id.casefold():
            return None
        kind = payload.get("type")
        turn = payload.get("turn")
        turn = turn if isinstance(turn, dict) else {}
        turn_id = payload.get("turn_id") or payload.get("turnId") or turn.get("id")
        turn_id = turn_id if isinstance(turn_id, str) and turn_id else None

        if turn_id and event_type == "event_msg" and kind in ("task_started", "turn_started", "turn/started"):
            self.active_turn_id = turn_id
        elif turn_id and event_type == "turn_context" and self.active_turn_id is None:
            self.active_turn_id = turn_id

        user_text = None
        if event_type == "response_item" and kind == "message" and payload.get("role") == "user":
            user_text = extract_message_text(payload)
        elif event_type == "event_msg" and kind == "user_message" and isinstance(payload.get("message"), str):
            user_text = payload["message"]
        elif event_type == "event_msg" and kind == "item_completed":
            item = payload.get("item")
            if isinstance(item, dict) and item.get("type") in ("UserMessage", "userMessage", "user_message"):
                user_text = extract_message_text(item)
        if user_text and self.correlation_id and not self.target_seen:
            _, tag = _strip_bridge_tag(user_text)
            if tag == self.correlation_id:
                # Canonical user items carry the turn ID. Legacy text relies on an
                # observed start/context. The tag alone does not establish a turn.
                self.target_turn_id = turn_id or self.active_turn_id

        if (
            event_type == "response_item"
            and kind == "message"
            and payload.get("role") == "assistant"
            and payload.get("phase") == "final_answer"
            and (self.correlation_id is None or (
                self.target_seen and (turn_id or self.active_turn_id) == self.target_turn_id
            ))
        ):
            self.last_final_answer = extract_message_text(payload)

        if event_type != "event_msg":
            return None
        if kind in ("error", "stream_error"):
            if self.target_seen and (self.correlation_id is None or (
                turn_id or self.active_turn_id
            ) == self.target_turn_id):
                diagnostic = payload.get("message") or payload.get("error")
                if isinstance(diagnostic, dict):
                    diagnostic = diagnostic.get("message")
                if isinstance(diagnostic, str) and diagnostic:
                    self.diagnostics = [*self.diagnostics[-7:], diagnostic]
            return None

        if kind not in ("task_complete", "turn_complete", "turn/completed", "turn_aborted", "turn_failed"):
            return None
        if self.active_turn_id == turn_id:
            self.active_turn_id = None
        if self.correlation_id is not None and (not self.target_seen or turn_id != self.target_turn_id):
            self.skipped_unrelated_turns += 1
            return None

        final_status = turn.get("status") or payload.get("status")
        error = payload.get("error") or turn.get("error")
        if kind == "turn_aborted" or final_status in ("interrupted", "aborted"):
            status = "aborted"
        elif kind == "turn_failed" or final_status == "failed" or error:
            status = "failed"
        else:
            status = "completed"
        return {
            "status": status,
            "thread_id": self.thread_id,
            "rollout_path": str(self.path),
            "event": kind,
            "turn_id": turn_id,
            "correlation_id": self.correlation_id,
            "target_seen": self.target_seen,
            "skipped_unrelated_turns": self.skipped_unrelated_turns,
            "reply": payload.get("last_agent_message") or self.last_final_answer,
            "error": error or payload.get("message") or payload.get("reason"),
            "diagnostics": self.diagnostics,
            "duration_ms": payload.get("duration_ms"),
            "timestamp": event.get("timestamp"),
            "end_offset": self.offset,
        }

    def _consume_buffer(self) -> dict | None:
        start = 0
        while (newline := self.buffer.find(b"\n", start)) >= 0:
            next_start = newline + 1
            raw_line = self.buffer[start:newline]
            self.committed_offset += next_start - start
            start = next_start
            try:
                event = json.loads(raw_line.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                continue
            if isinstance(event, dict):
                result = self._consume_event(event)
                if result is not None:
                    self.buffer = self.buffer[start:]
                    return result
        self.buffer = self.buffer[start:]
        return None

    def consume_available(self) -> dict | None:
        try:
            with self.path.open("rb") as source:
                size = source.seek(0, os.SEEK_END)
                buffered_bytes_changed = False
                if self.buffer:
                    source.seek(self.offset)
                    buffered_bytes_changed = source.read(len(self.buffer)) != self.buffer
                if size < self.read_offset or (
                    self._cursor is not None and not _rollout_cursor_matches(source, self._cursor)
                ) or buffered_bytes_changed:
                    self.source_truncated = True
                    self.switch_path(self.path)
                    self.active_turn_id = None
                    self.last_final_answer = None
                source.seek(0)
                first_line = source.readline()
                if not first_line.endswith(b"\n"):
                    if self.offset == 0:
                        self.buffer = first_line
                        self.read_offset = len(first_line)
                    return None
                if not _meta_matches_thread(_session_meta_from_line(first_line), self.thread_id):
                    self.source_truncated = True
                    return None
                source.seek(self.read_offset)
                chunk = source.read(size - self.read_offset)
                self.read_offset += len(chunk)
                self.buffer += chunk
                result = self._consume_buffer()
                self._cursor = _source_cursor(source, self.path, self.offset)
                return result
        except OSError:
            return None


def _rollout_order(path: Path) -> tuple[str, str] | None:
    name = path.name.removesuffix(".zst")
    match = re.match(r"rollout-(\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2})(?:[-.]|$)", name)
    return (match[1], name) if match else None


def _rollout_selection_key(path: Path) -> tuple[str, str, float]:
    order = _rollout_order(path)
    return (*order, 0.0) if order else ("", "", _safe_mtime(path))


def _rollout_candidates(sessions_dir: Path, thread_id: str, current_path: Path) -> list[Path]:
    candidates: dict[str, Path] = {}
    for suffix in (".jsonl", ".jsonl.zst"):
        pattern = f"rollout-*{thread_id}*{suffix}"
        for path in sessions_dir.rglob(pattern):
            candidates[_norm_path(path)] = path
        for path in current_path.parent.glob(pattern):
            candidates[_norm_path(path)] = path
    return list(candidates.values())


def _rollout_gap(reason: str, path: Path) -> dict:
    return {"reason": reason, "rollout_path": str(path)}


def _session_meta_from_line(line: bytes) -> dict | None:
    try:
        header = json.loads(line.decode("utf-8"))
    except (ValueError, RecursionError):
        return None
    if isinstance(header, dict) and header.get("type") == "session_meta":
        return header["payload"] if isinstance(header.get("payload"), dict) else None
    return None


def _scan_rollout_successor(
    sessions_dir: Path,
    thread_id: str,
    current_path: Path,
    *,
    current_missing: bool = False,
) -> tuple[Path | None, list[dict], bool]:
    """Return the next readable shard, any gaps, and whether the next shard is blocked."""
    order = _rollout_order(current_path)
    current_key = _norm_path(current_path)
    ordered: dict[tuple[str, str], list[Path]] = {}
    for candidate in _rollout_candidates(sessions_dir, thread_id, current_path):
        if _norm_path(candidate) == current_key or not candidate.is_file():
            continue
        candidate_order = _rollout_order(candidate)
        if order is None or candidate_order is None:
            if _meta_matches_thread(read_session_meta(candidate), thread_id):
                return None, [_rollout_gap("unknown_rollout_order", candidate)], True
            continue
        if candidate_order >= order:
            ordered.setdefault(candidate_order, []).append(candidate)

    gaps = []
    for candidate_order in sorted(ordered):
        candidates = ordered[candidate_order]
        plain = [path for path in candidates if path.suffix == ".jsonl"]
        matching = []
        pending = False
        for path in plain:
            try:
                with path.open("rb") as source:
                    header = source.readline()
            except FileNotFoundError:
                gaps.append(_rollout_gap("rollout_missing", path))
                continue
            except OSError:
                gaps.append(_rollout_gap("rollout_unreadable", path))
                continue
            if not header.endswith(b"\n"):
                pending = True
                continue
            meta = _session_meta_from_line(header)
            if _meta_matches_thread(meta, thread_id):
                matching.append(path)
            elif meta is None:
                gaps.append(_rollout_gap("invalid_rollout_header", path))

        if len(matching) > 1 or (matching and candidate_order == order and not current_missing):
            gaps.append(_rollout_gap("ambiguous_rollout_order", matching[0]))
            return None, gaps, True
        if pending:
            # An empty shard may still be getting its first record. Preserve its place in the sequence.
            return None, gaps, True
        if matching:
            return matching[0], gaps, False
        compressed = next((path for path in candidates if path.suffix == ".zst"), None)
        if compressed is not None and (candidate_order > order or current_missing):
            gaps.append(_rollout_gap("compressed_rollout", compressed))
    return None, gaps, bool(gaps)


def parse_notify_filenames(buf: bytes, num_bytes: int) -> list[str]:
    names: list[str] = []
    pos = 0
    while pos + 12 <= num_bytes:
        next_offset, _action, name_len = struct.unpack_from("<III", buf, pos)
        name_start = pos + 12
        name_end = name_start + name_len
        if name_end <= num_bytes:
            names.append(buf[name_start:name_end].decode("utf-16-le", errors="replace"))
        if next_offset == 0:
            break
        pos += next_offset
    return names


def _advance_watch(parser, sessions_dir: Path, gaps: list[dict]) -> tuple[dict | None, bool]:
    """Consume each available shard in order, retaining an incomplete row in the current shard."""
    while True:
        result = parser.consume_available()
        if parser.source_truncated:
            gap = _rollout_gap("rollout_changed", parser.path)
            if gap not in gaps:
                gaps.append(gap)
            parser.source_truncated = False
        if result is not None:
            result.update(gap=bool(gaps), gaps=gaps, blocked=False)
            return result, False

        missing = not parser.path.is_file()
        if missing:
            gap = _rollout_gap("rollout_missing", parser.path)
            if gap not in gaps:
                gaps.append(gap)
        successor, found_gaps, blocked = _scan_rollout_successor(
            sessions_dir, parser.thread_id, parser.path, current_missing=missing
        )
        for gap in found_gaps:
            if gap not in gaps:
                gaps.append(gap)
        if successor is None or (parser.buffer and not missing):
            return None, blocked or missing or (successor is not None)
        parser.switch_path(successor)


def _watch_timeout(parser, gaps: list[dict], blocked: bool) -> dict:
    return {
        "status": "timeout",
        "thread_id": parser.thread_id,
        "rollout_path": str(parser.path),
        "correlation_id": parser.correlation_id,
        "target_seen": parser.target_seen,
        "skipped_unrelated_turns": parser.skipped_unrelated_turns,
        "end_offset": parser.offset,
        "resume_state": parser.resume_state(),
        "gap": bool(gaps),
        "gaps": gaps,
        "blocked": blocked,
    }


def _nearest_existing_directory(path: Path) -> Path:
    while not path.is_dir() and path.parent != path:
        path = path.parent
    return path


def _register_rollout_watch_paths(parser, sessions_dir: Path, register, gaps: list[dict]) -> None:
    roots = (sessions_dir, parser.path.parent)
    # Keep a watch outside each root so a concurrent removal cannot hide its replacement.
    for root in roots:
        ancestor = _nearest_existing_directory(root.parent)
        while not register(ancestor) and ancestor.parent != ancestor:
            ancestor = ancestor.parent
    register(parser.path)

    directories = list(roots)
    scanned: set[str] = set()
    while directories:
        directory = directories.pop()
        key = _norm_path(directory)
        if key in scanned or not register(directory):
            continue
        scanned.add(key)
        try:
            # Register the directory first to catch a child created after enumeration.
            for child in directory.iterdir():
                if child.is_dir() and not child.is_symlink() and directory.is_relative_to(sessions_dir):
                    directories.append(child)
                elif parser.thread_id in child.name and child.name.endswith(".jsonl") and not register(child):
                    current_order = _rollout_order(parser.path)
                    child_order = _rollout_order(child)
                    if current_order is not None and child_order is not None and child_order >= current_order:
                        gap = _rollout_gap("rollout_missing", child)
                        if gap not in gaps:
                            gaps.append(gap)
        except (FileNotFoundError, NotADirectoryError):
            continue


class _WindowsDirectoryWatch:
    def __init__(self, kernel32, path: Path, subtree: bool, resources: ExitStack) -> None:
        self.kernel32 = kernel32
        self.subtree = subtree
        self.dir_handle = kernel32.CreateFileW(
            str(path),
            FILE_LIST_DIRECTORY,
            FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
            None,
            OPEN_EXISTING,
            FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OVERLAPPED,
            None,
        )
        if self.dir_handle == INVALID_HANDLE_VALUE or not self.dir_handle:
            raise OSError(f"CreateFileW failed for {path}: WinError {ctypes.get_last_error()}")
        resources.callback(kernel32.CloseHandle, self.dir_handle)

        self.event_handle = kernel32.CreateEventW(None, True, False, None)
        if not self.event_handle:
            raise OSError(f"CreateEventW failed: WinError {ctypes.get_last_error()}")
        resources.callback(kernel32.CloseHandle, self.event_handle)
        self.overlapped = None
        self.buffer = ctypes.create_string_buffer(65536)
        resources.callback(self.cancel)

    def arm(self) -> None:
        if not self.kernel32.ResetEvent(self.event_handle):
            raise OSError(f"ResetEvent failed: WinError {ctypes.get_last_error()}")
        self.overlapped = OVERLAPPED()
        self.overlapped.hEvent = self.event_handle
        ok = self.kernel32.ReadDirectoryChangesW(
            self.dir_handle,
            ctypes.byref(self.buffer),
            len(self.buffer),
            self.subtree,
            FILE_NOTIFY_CHANGE_SIZE | FILE_NOTIFY_CHANGE_LAST_WRITE
            | FILE_NOTIFY_CHANGE_FILE_NAME | FILE_NOTIFY_CHANGE_DIR_NAME,
            None,
            ctypes.byref(self.overlapped),
            None,
        )
        if not ok:
            error = ctypes.get_last_error()
            if error != ERROR_IO_PENDING:
                self.overlapped = None
                raise OSError(f"ReadDirectoryChangesW failed: WinError {error}")

    def complete(self) -> None:
        transferred = wintypes.DWORD()
        if not self.kernel32.GetOverlappedResult(
            self.dir_handle, ctypes.byref(self.overlapped), ctypes.byref(transferred), False
        ):
            error = ctypes.get_last_error()
            if error not in (ERROR_NOTIFY_ENUM_DIR, ERROR_MORE_DATA):
                raise OSError(f"GetOverlappedResult failed: WinError {error}")
        self.overlapped = None

    def cancel(self) -> None:
        if self.overlapped is not None:
            _cancel_overlapped_and_wait(self.kernel32, self.dir_handle, self.overlapped)
            self.overlapped = None


def _windows_watch_roots(path: Path, sessions_dir: Path) -> list[tuple[Path, bool]]:
    root = _nearest_existing_directory(sessions_dir)
    path_dir = _nearest_existing_directory(path.parent)
    if Path(_norm_path(path_dir)).is_relative_to(Path(_norm_path(root))):
        return [(root, True)]
    return [(root, True), (path_dir, path_dir != path.parent)]


def watch_rollout_windows(
    thread_id: str,
    path: Path,
    offset: int,
    timeout_sec: float,
    sessions_dir: Path,
    correlation_id: str | None = None,
    resume_state: dict | None = None,
    on_ready: Callable[[IncrementalParser, float | None, bool], bool] | None = None,
) -> dict:
    deadline = time.monotonic() + timeout_sec if timeout_sec > 0 else None
    parser = IncrementalParser(thread_id, path, offset, correlation_id, resume_state=resume_state)
    gaps: list[dict] = []
    kernel32 = _load_kernel32()
    with ExitStack() as resources:
        watches = [
            _WindowsDirectoryWatch(kernel32, root, subtree, resources)
            for root, subtree in _windows_watch_roots(path, sessions_dir)
        ]
        handles = (wintypes.HANDLE * len(watches))(*(watch.event_handle for watch in watches))
        for watch in watches:
            watch.arm()

        while True:
            result, blocked = _advance_watch(parser, sessions_dir, gaps)
            if result is not None:
                return result
            if on_ready is not None:
                # All directory watches are armed; the kernel collects events during queue.
                if not on_ready(parser, deadline, blocked):
                    return {**_watch_timeout(parser, gaps, blocked), "status": "cancelled"}
                on_ready = None
                continue  # Read even if queue finished before the first native wait.
            wait_ms = INFINITE
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return _watch_timeout(parser, gaps, blocked)
                wait_ms = min(INFINITE - 1, max(1, int(remaining * 1000 + 0.999)))

            wait_result = kernel32.WaitForMultipleObjects(len(watches), handles, False, wait_ms)
            if wait_result == WAIT_TIMEOUT:
                result, blocked = _advance_watch(parser, sessions_dir, gaps)
                return result if result is not None else _watch_timeout(parser, gaps, blocked)
            index = wait_result - WAIT_OBJECT_0
            if not 0 <= index < len(watches):
                raise OSError(
                    f"WaitForMultipleObjects returned {wait_result}: WinError {ctypes.get_last_error()}"
                )
            watches[index].complete()
            watches[index].arm()


def watch_rollout_kqueue(
    thread_id: str,
    path: Path,
    offset: int,
    timeout_sec: float,
    sessions_dir: Path,
    correlation_id: str | None = None,
    resume_state: dict | None = None,
    on_ready: Callable[[IncrementalParser, float | None, bool], bool] | None = None,
) -> dict:
    deadline = time.monotonic() + timeout_sec if timeout_sec > 0 else None
    parser = IncrementalParser(thread_id, path, offset, correlation_id, resume_state=resume_state)
    gaps: list[dict] = []
    watched: dict[str, tuple[int, tuple[int, int]]] = {}
    open_flags = getattr(os, "O_EVTONLY", os.O_RDONLY)
    vnode_flags = select.KQ_NOTE_WRITE | select.KQ_NOTE_EXTEND | select.KQ_NOTE_RENAME | select.KQ_NOTE_DELETE
    kq = select.kqueue()

    def register(candidate: Path, needed: set[str]) -> bool:
        key = _norm_path(candidate)
        previous = watched.get(key)
        try:
            stat = candidate.stat()
            identity = (stat.st_dev, stat.st_ino)
            if previous is None or identity != previous[1]:
                fd = os.open(str(candidate), open_flags)
                try:
                    stat = os.fstat(fd)
                    kq.control(
                        [select.kevent(
                            fd,
                            filter=select.KQ_FILTER_VNODE,
                            flags=select.KQ_EV_ADD | select.KQ_EV_CLEAR,
                            fflags=vnode_flags,
                        )],
                        0,
                    )
                except BaseException:
                    os.close(fd)
                    raise
                watched[key] = (fd, (stat.st_dev, stat.st_ino))
                if previous is not None:
                    os.close(previous[0])
        except (FileNotFoundError, NotADirectoryError):
            return False
        needed.add(key)
        return True

    def register_watches() -> None:
        needed: set[str] = set()
        _register_rollout_watch_paths(parser, sessions_dir, lambda path: register(path, needed), gaps)
        for key in watched.keys() - needed:
            fd, _ = watched.pop(key)
            os.close(fd)

    try:
        while True:
            register_watches()
            result, blocked = _advance_watch(parser, sessions_dir, gaps)
            if result is not None:
                return result
            if on_ready is not None:
                if not watched:
                    raise OSError("Could not register a kqueue watch for the rollout.")
                if not on_ready(parser, deadline, blocked):
                    return {**_watch_timeout(parser, gaps, blocked), "status": "cancelled"}
                on_ready = None
                continue
            wait_sec = None if deadline is None else deadline - time.monotonic()
            if wait_sec is not None and wait_sec <= 0:
                return _watch_timeout(parser, gaps, blocked)
            try:
                events = kq.control(None, 16, wait_sec)
            except InterruptedError:
                continue
            if not events:
                result, blocked = _advance_watch(parser, sessions_dir, gaps)
                return result if result is not None else _watch_timeout(parser, gaps, blocked)
    finally:
        with ExitStack() as resources:
            for fd, _ in watched.values():
                resources.callback(os.close, fd)
            resources.callback(kq.close)


IN_MODIFY = 0x00000002
IN_ATTRIB = 0x00000004
IN_CLOSE_WRITE = 0x00000008
IN_MOVED_FROM = 0x00000040
IN_MOVED_TO = 0x00000080
IN_CREATE = 0x00000100
IN_DELETE = 0x00000200
IN_DELETE_SELF = 0x00000400
IN_MOVE_SELF = 0x00000800
_INOTIFY_WATCH_MASK = (
    IN_MODIFY
    | IN_ATTRIB
    | IN_CLOSE_WRITE
    | IN_MOVED_FROM
    | IN_MOVED_TO
    | IN_CREATE
    | IN_DELETE
    | IN_DELETE_SELF
    | IN_MOVE_SELF
)


def _load_linux_libc():
    # Resolve the process's libc symbols without searching for a glibc-specific soname.
    libc = ctypes.CDLL(None, use_errno=True)
    try:
        libc.inotify_init1.argtypes = [ctypes.c_int]
        libc.inotify_init1.restype = ctypes.c_int
        libc.inotify_add_watch.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32]
        libc.inotify_add_watch.restype = ctypes.c_int
        libc.inotify_rm_watch.argtypes = [ctypes.c_int, ctypes.c_int]
        libc.inotify_rm_watch.restype = ctypes.c_int
    except AttributeError as exc:
        raise OSError(errno.ENOSYS, "libc does not provide Linux inotify") from exc
    return libc


def watch_rollout_inotify(
    thread_id: str,
    path: Path,
    offset: int,
    timeout_sec: float,
    sessions_dir: Path,
    correlation_id: str | None = None,
    resume_state: dict | None = None,
    on_ready: Callable[[IncrementalParser, float | None, bool], bool] | None = None,
) -> dict:
    deadline = time.monotonic() + timeout_sec if timeout_sec > 0 else None
    parser = IncrementalParser(thread_id, path, offset, correlation_id, resume_state=resume_state)
    gaps: list[dict] = []
    watched: set[int] = set()
    libc = _load_linux_libc()

    in_fd = libc.inotify_init1(os.O_NONBLOCK | os.O_CLOEXEC)
    if in_fd < 0:
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err) if err else "inotify_init1 failed")

    def register_watches() -> None:
        needed: set[int] = set()
        paths: dict[str, bool] = {}

        def register(candidate: Path) -> bool:
            key = _norm_path(candidate)
            if key in paths:
                return paths[key]
            wd = libc.inotify_add_watch(in_fd, os.fsencode(candidate), _INOTIFY_WATCH_MASK)
            if wd < 0:
                error = ctypes.get_errno()
                if error not in (errno.ENOENT, errno.ENOTDIR, errno.ESTALE):
                    raise OSError(error, os.strerror(error), str(candidate))
            else:
                needed.add(wd)
            paths[key] = wd >= 0
            return paths[key]

        _register_rollout_watch_paths(parser, sessions_dir, register, gaps)
        # Watch descriptors identify inodes. A rename or alias can reuse a descriptor
        # under a new path, so remove it only if none of the current paths still use it.
        for wd in watched - needed:
            libc.inotify_rm_watch(in_fd, wd)
        watched.clear()
        watched.update(needed)

    try:
        poller = select.poll()
        poller.register(in_fd, select.POLLIN)
        while True:
            register_watches()
            result, blocked = _advance_watch(parser, sessions_dir, gaps)
            if result is not None:
                return result
            if on_ready is not None:
                if not watched:
                    raise OSError("Could not register an inotify watch for the rollout.")
                if not on_ready(parser, deadline, blocked):
                    return {**_watch_timeout(parser, gaps, blocked), "status": "cancelled"}
                on_ready = None
                continue
            wait_sec = None if deadline is None else deadline - time.monotonic()
            if wait_sec is not None and wait_sec <= 0:
                return _watch_timeout(parser, gaps, blocked)
            # poll(2) uses a signed integer timeout in milliseconds.
            wait_ms = -1 if wait_sec is None else min(2**31 - 1, math.ceil(min(wait_sec, 2147484) * 1000))
            try:
                ready = poller.poll(wait_ms)
            except InterruptedError:
                continue
            if not ready:
                if deadline is not None and time.monotonic() < deadline:
                    continue
                result, blocked = _advance_watch(parser, sessions_dir, gaps)
                return result if result is not None else _watch_timeout(parser, gaps, blocked)
            if any(events & (select.POLLERR | select.POLLHUP | select.POLLNVAL) for _, events in ready):
                raise OSError("inotify event descriptor became unavailable")
            # The bytes are only a wakeup signal. Leave excess events queued so
            # sustained filesystem traffic cannot starve parsing or the deadline.
            try:
                chunk = os.read(in_fd, 65536)
            except (BlockingIOError, InterruptedError):
                continue
            if not chunk:
                raise OSError("inotify event descriptor closed unexpectedly")
    finally:
        os.close(in_fd)


def cmd_projects(args: argparse.Namespace) -> int:
    codex_home = Path(_expand_and_clean_path(args.codex_home))
    state_data, state_status, state_error = load_global_state(codex_home)

    match_raw = args.match
    match_clean = _expand_and_clean_path(match_raw) if match_raw else None
    norm_match = _norm_path(match_clean) if match_clean else None

    if state_status != "ok" or state_data is None:
        _emit_json(
            {
                "status": "error",
                "state_status": state_status,
                "error": state_error,
                "codex_home": str(codex_home),
                "match_path": match_clean,
                "matched_project": None,
                "suggested_name": Path(match_clean).name if match_clean else None,
                "projects": [],
            }
        )
        return 2

    projects, labels = parse_codex_projects_from_state(state_data)
    matched_project = None
    enriched: list[dict] = []

    for proj in projects:
        matched_root: str | None = None
        if norm_match:
            for rp in proj.get("root_paths") or []:
                if _norm_path(rp) == norm_match:
                    matched_root = rp
                    break
        is_match = matched_root is not None
        effective_root = matched_root if matched_root is not None else proj["root_path"]
        effective_name = (
            (labels.get(_norm_path(effective_root)) if effective_root else None)
            or proj["name"]
        )
        entry = {
            "id": proj["id"],
            "name": effective_name,
            "root_path": effective_root,
            "root_paths": proj["root_paths"],
            "matched": is_match,
        }
        if is_match and matched_project is None:
            matched_project = entry
        enriched.append(entry)

    suggested_name = Path(match_clean).name if (match_clean and matched_project is None) else None

    _emit_json(
        {
            "status": "ok",
            "state_status": "ok",
            "codex_home": str(codex_home),
            "match_path": match_clean,
            "matched_project": matched_project,
            "suggested_name": suggested_name,
            "projects": enriched,
        }
    )
    return 0


def cmd_open_project(args: argparse.Namespace) -> int:
    codex_home = Path(_expand_and_clean_path(args.codex_home))
    target_path = Path(_expand_and_clean_path(args.path))

    if target_path.exists() and not target_path.is_dir():
        _emit_json(
            {
                "status": "error",
                "error": f"Target path exists and is not a directory: {target_path}",
                "path": str(target_path),
            }
        )
        return 2

    created_dir = False
    if not target_path.exists():
        try:
            target_path.mkdir(parents=True, exist_ok=True)
            created_dir = True
        except OSError as exc:
            _emit_json(
                {
                    "status": "error",
                    "error": f"Failed to create directory {target_path}: {exc}",
                    "path": str(target_path),
                }
            )
            return 2

    git_initialized = False
    if args.git_init and not (target_path / ".git").exists():
        git_error = None
        try:
            git_proc = subprocess.run(
                ["git", "init"],
                cwd=str(target_path),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=args.timeout,
                check=False,
            )
            git_initialized = git_proc.returncode == 0
            if not git_initialized:
                git_error = git_proc.stderr.strip() or f"git init exited with code {git_proc.returncode}"
        except subprocess.TimeoutExpired:
            git_error = f"git init timed out after {args.timeout}s"
        except OSError as exc:
            git_error = str(exc)
        if git_error:
            _emit_json({
                "status": "error", "registered": False, "path": str(target_path),
                "created_dir": created_dir, "git_initialized": False, "stage": "git_init",
                "error": git_error,
            })
            return 2

    codex_exe = find_codex_exe(args.codex_bin)
    if codex_exe is None:
        _emit_json(
            {
                "status": "error",
                "error": "No codex executable found. Set CODEX_BIN or install Codex Desktop/CLI.",
                "path": str(target_path),
                "registered": False,
                "created_dir": created_dir,
                "git_initialized": git_initialized,
            }
        )
        return 2

    if sys.platform.startswith("linux") and (
        (not os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY"))
        or not _supports_app_command(codex_exe)
    ):
        _emit_json(
            {
                "status": "desktop_unavailable",
                "desktop_supported": False,
                "registered": False,
                "path": str(target_path),
                "project_name": target_path.name,
                "created_dir": created_dir,
                "git_initialized": git_initialized,
                "codex_exe": str(codex_exe),
                "hint": "Codex Desktop is unavailable on this Linux session; continue directly with `new --cwd <path>`.",
            }
        )
        return 0

    env = os.environ.copy()
    env["CODEX_HOME"] = str(codex_home)
    cmd = [str(codex_exe), "app", str(target_path)]

    try:
        proc = subprocess.run(
            cmd,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=args.timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        _emit_json(
            {
                "status": "timeout",
                "registered": False,
                "path": str(target_path),
                "project_name": target_path.name,
                "created_dir": created_dir,
                "git_initialized": git_initialized,
                "codex_exe": str(codex_exe),
                "returncode": None,
                "error": f"`codex app` timed out after {args.timeout}s; registration unconfirmed.",
            }
        )
        return 1
    except OSError as exc:
        _emit_json(
            {
                "status": "error",
                "registered": False,
                "path": str(target_path),
                "error": f"Failed to launch codex app: {exc}",
            }
        )
        return 2

    if proc.returncode != 0:
        _emit_json(
            {
                "status": "error",
                "registered": False,
                "path": str(target_path),
                "project_name": target_path.name,
                "created_dir": created_dir,
                "git_initialized": git_initialized,
                "codex_exe": str(codex_exe),
                "returncode": proc.returncode,
                "stdout": proc.stdout.strip(),
                "stderr": proc.stderr.strip(),
            }
        )
        return proc.returncode

    # Re-read global state briefly to verify whether Desktop persisted registration
    norm_target = _norm_path(target_path)
    registered = False
    verify_deadline = time.monotonic() + max(0.0, args.verify_wait)
    while True:
        for proj in load_codex_projects(codex_home):
            if any(_norm_path(rp) == norm_target for rp in proj.get("root_paths") or []):
                registered = True
                break
        if registered or time.monotonic() >= verify_deadline:
            break
        time.sleep(0.25)

    _emit_json(
        {
            "status": "registered" if registered else "launch_submitted",
            "registered": registered,
            "path": str(target_path),
            "project_name": target_path.name,
            "created_dir": created_dir,
            "git_initialized": git_initialized,
            "codex_exe": str(codex_exe),
            "returncode": proc.returncode,
            "stdout": proc.stdout.strip(),
            "stderr": proc.stderr.strip(),
        }
    )
    return 0


def _parse_exec_jsonl(stdout_text: str) -> tuple[str | None, str | None, str | None, list[str]]:
    thread_id: str | None = None
    last_agent_message: str | None = None
    terminal: str | None = None
    diagnostics: list[str] = []

    for raw_line in stdout_text.split("\n"):
        line = raw_line.strip()
        if not line:
            continue
        try:
            evt = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(evt, dict):
            continue
        etype = evt.get("type")
        if etype == "thread.started":
            tid = evt.get("thread_id")
            if isinstance(tid, str) and tid:
                thread_id = tid
        elif etype == "item.completed":
            item = evt.get("item")
            if isinstance(item, dict) and item.get("type") == "agent_message":
                text = item.get("text")
                if isinstance(text, str) and text.strip():
                    last_agent_message = text
        elif etype == "turn.completed":
            terminal = "completed"
        elif etype in ("error", "turn.failed"):
            msg = evt.get("message") or (
                evt.get("error", {}).get("message") if isinstance(evt.get("error"), dict) else None
            )
            if isinstance(msg, str) and msg:
                diagnostics.append(msg)
            if etype == "turn.failed":
                terminal = "failed"
    return thread_id, last_agent_message, terminal, diagnostics


def _decode_possible_bytes(data: str | bytes | None) -> str:
    if data is None:
        return ""
    if isinstance(data, bytes):
        return data.decode("utf-8", errors="replace")
    return str(data)


def _new_thread_details(sessions_dir: Path, codex_home: Path, thread_id: str | None) -> dict:
    rollout = find_rollout_for_thread(sessions_dir, thread_id) if thread_id else None
    state, _, _ = load_global_state(codex_home) if thread_id else (None, None, None)
    membership, project_id = (
        _project_membership(thread_id, *_project_thread_state(state))
        if thread_id and state is not None else ("unknown", None)
    )
    return {
        "thread_id": thread_id,
        "rollout_path": str(rollout) if rollout else None,
        "resumable": rollout is not None and rollout.is_file(),
        "end_offset": _complete_line_offset(rollout) if rollout else 0,
        "project_membership": membership,
        "project_id": project_id,
    }


def _writer_lock_file_present(codex_home: Path, thread_id: str) -> bool | None:
    """Inspect the writer lock pathname without opening, taking, or removing the lock."""
    path = codex_home / "thread-writer-locks" / f"{thread_id}.lock"
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    except OSError:
        return None
    return True


class _AppServerRpcError(Exception):
    def __init__(self, method: str, value: object) -> None:
        info = value if isinstance(value, dict) else {}
        self.method = method
        self.code = info.get("code")
        super().__init__(f"{method} failed: {info.get('message') or value}")


MAX_THREAD_TITLE_LENGTH = 200


def _normalize_thread_title(raw: str) -> str:
    cleaned = " ".join(raw.split())
    if not cleaned:
        raise ValueError("Thread title must not be empty.")
    if len(cleaned) > MAX_THREAD_TITLE_LENGTH:
        raise ValueError(f"Thread title exceeds {MAX_THREAD_TITLE_LENGTH} characters.")
    return cleaned


def _run_new_via_app_server(
    codex_exe: Path,
    codex_home: Path,
    sessions_dir: Path,
    work_dir: Path,
    mode: str,
    prompt: str,
    sandbox: str,
    model: str | None,
    timeout_sec: float,
    title: str | None = None,
) -> tuple[int, dict]:
    env = os.environ.copy()
    env["CODEX_HOME"] = str(codex_home)
    base = {
        "backend": "app-server",
        "mode": mode,
        "cwd": str(work_dir),
        "codex_exe": str(codex_exe),
    }
    deadline = time.monotonic() + timeout_sec if timeout_sec > 0 else None
    try:
        proc = subprocess.Popen(
            [str(codex_exe), "app-server", "--listen", "stdio://"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            cwd=str(work_dir),
        )
    except OSError as exc:
        return 2, {
            **base,
            "status": "error",
            "process_exited": None,
            "thread_creation_uncertain": False,
            "error": str(exc),
        }

    incoming = queue_mod.Queue(maxsize=128)
    outgoing = queue_mod.Queue()
    stop_reading = threading.Event()
    stderr_tail = bytearray()
    diagnostics = deque(maxlen=32)
    early_notifications = deque(maxlen=64)
    turn_events = {"item/completed", "turn/completed", "error"}

    def _close_pipe(pipe) -> None:
        if pipe is not None:
            try:
                pipe.close()
            except (OSError, ValueError, AttributeError):
                pass

    def _enqueue_frame(frame) -> None:
        while not stop_reading.is_set():
            try:
                incoming.put(frame, timeout=0.1)
                break
            except queue_mod.Full:
                continue

    def _read_stdout() -> None:
        try:
            for raw in iter(proc.stdout.readline, b""):
                if stop_reading.is_set():
                    break
                try:
                    msg = json.loads(raw.decode("utf-8"))
                except (ValueError, RecursionError):
                    continue
                if isinstance(msg, dict) and ("id" in msg or msg.get("method") in turn_events):
                    _enqueue_frame(msg)
        except (OSError, ValueError):
            pass
        finally:
            _close_pipe(proc.stdout)
            _enqueue_frame(None)

    def _read_stderr() -> None:
        try:
            for chunk in iter(lambda: proc.stderr.read(4096), b""):
                stderr_tail.extend(chunk)
                del stderr_tail[:-4096]
        except (OSError, ValueError):
            pass
        finally:
            _close_pipe(proc.stderr)

    def _write_stdin() -> None:
        try:
            while True:
                request = outgoing.get()
                if request is None:
                    break
                data, sent = request
                try:
                    proc.stdin.write(data)
                    proc.stdin.flush()
                except (OSError, ValueError) as exc:
                    sent.put(exc)
                    break
                sent.put(None)
        finally:
            _close_pipe(proc.stdin)

    def _get(channel, until):
        if until is None:
            return channel.get()
        remaining = until - time.monotonic()
        while remaining > 0:
            try:
                return channel.get(timeout=min(remaining, threading.TIMEOUT_MAX))
            except queue_mod.Empty:
                remaining = until - time.monotonic()
        raise TimeoutError("App Server deadline expired")

    def _send_rpc(payload: dict, until: float | None) -> None:
        if until is not None and time.monotonic() >= until:
            raise TimeoutError("App Server deadline expired")
        sent = queue_mod.Queue(maxsize=1)
        outgoing.put(((json.dumps(payload, ensure_ascii=True) + "\n").encode("utf-8"), sent))
        failure = _get(sent, until)
        if failure is not None:
            raise RuntimeError(f"App Server stdin failed: {failure}") from failure

    stream_closed = False
    thread_id: str | None = None
    thread_source: str | None = None
    rollout_hint: str | None = None
    turn_id: str | None = None
    last_agent_message: str | None = None
    terminal: str | None = None
    thread_create_requested = False
    fallback_eligible = False
    timed_out = False
    protocol_error: str | None = None
    interrupt_status = "not_attempted"
    unsubscribe_status = "not_attempted"
    title_applied: bool | None = None
    title_error: str | None = None

    def _agent_reply(item: object) -> str | None:
        if isinstance(item, dict) and item.get("type") in ("agentMessage", "agent_message"):
            text = item.get("text")
            if isinstance(text, str) and text.strip():
                return text
        return None

    def _record_notification(msg: dict) -> None:
        nonlocal last_agent_message, terminal
        params = msg.get("params")
        method = msg.get("method")
        if (
            terminal is not None or method not in turn_events or not isinstance(params, dict)
            or not thread_id or params.get("threadId") != thread_id
        ):
            return
        if turn_id is None:
            early_notifications.append(msg)
            return
        turn = params.get("turn") if method == "turn/completed" else None
        event_turn_id = turn.get("id") if isinstance(turn, dict) else params.get("turnId")
        if event_turn_id != turn_id:
            return
        if method == "item/completed":
            reply = _agent_reply(params.get("item"))
            if reply is not None:
                last_agent_message = reply
        elif method == "error":
            error = params.get("error")
            if isinstance(error, dict) and isinstance(error.get("message"), str):
                diagnostics.append(error["message"][:2048])
        elif isinstance(turn, dict):
            status = turn.get("status")
            if status not in ("completed", "failed", "interrupted", "aborted"):
                raise ValueError(f"Unexpected terminal App Server status: {status!r}")
            terminal = status
            items = turn.get("items")
            if isinstance(items, list):
                for item in reversed(items):
                    reply = _agent_reply(item)
                    if reply is not None:
                        last_agent_message = reply
                        break
            error = turn.get("error")
            if isinstance(error, dict) and isinstance(error.get("message"), str):
                diagnostics.append(error["message"][:2048])

    def _receive(until: float | None) -> dict:
        nonlocal stream_closed
        if not stream_closed:
            msg = _get(incoming, until)
            if msg is not None:
                return msg
            stream_closed = True
        raise EOFError("Codex App Server stdout closed")

    def _accept_notification(msg: dict, until: float | None) -> None:
        method = msg.get("method")
        if not isinstance(method, str):
            return
        if "id" in msg:
            # A short-lived bridge has no UI to resolve server-initiated requests.
            _send_rpc({
                "id": msg["id"],
                "error": {"code": -32601, "message": f"The bridge cannot handle {method}"},
            }, until)
        else:
            _record_notification(msg)

    def _request(request_id: int, method: str, params: dict, until: float | None) -> dict:
        _send_rpc({"id": request_id, "method": method, "params": params}, until)
        while True:
            msg = _receive(until)
            if type(msg.get("id")) is int and msg["id"] == request_id and "method" not in msg:
                if "error" in msg:
                    raise _AppServerRpcError(method, msg["error"])
                result = msg.get("result")
                if not isinstance(result, dict):
                    raise ValueError(f"{method} returned no valid result")
                return result
            _accept_notification(msg, until)

    def _remember_thread(result: dict) -> None:
        nonlocal thread_id, thread_source, rollout_hint
        thread = result.get("thread")
        tid = thread.get("id") if isinstance(thread, dict) else None
        if not isinstance(tid, str) or not _THREAD_UUID.fullmatch(tid):
            raise ValueError("thread/start returned no valid thread UUID")
        thread_id = tid
        source = thread.get("source")
        hint = thread.get("path")
        thread_source = source if isinstance(source, str) and source else None
        rollout_hint = hint if isinstance(hint, str) and hint else None

    def _recover_thread_reply() -> None:
        # A response already queued at the deadline or while the child exits still identifies
        # the created thread. No second thread/start is issued to resolve an uncertain result.
        while thread_create_requested and thread_id is None:
            try:
                msg = incoming.get_nowait()
            except queue_mod.Empty:
                break
            if msg is not None and msg.get("id") == 2 and "method" not in msg:
                try:
                    if isinstance(msg.get("result"), dict):
                        _remember_thread(msg["result"])
                except ValueError as exc:
                    diagnostics.append(str(exc))
                break

    workers = [
        threading.Thread(target=reader, daemon=True)
        for reader in (_read_stdout, _read_stderr, _write_stdin)
    ]
    started = []
    try:
        for worker in workers:
            worker.start()
            started.append(worker)
        _request(1, "initialize", {
            "clientInfo": {"name": "codex-bridge", "title": "Codex Bridge", "version": "1.0.0"},
        }, deadline)
        _send_rpc({"method": "initialized", "params": {}}, deadline)
        start_params = {"cwd": str(work_dir), "sandbox": sandbox, "approvalPolicy": "never"}
        if model:
            start_params["model"] = model
        thread_create_requested = True
        _remember_thread(_request(2, "thread/start", start_params, deadline))
        result = _request(3, "turn/start", {
            "threadId": thread_id,
            "input": [{"type": "text", "text": prompt}],
        }, deadline)
        turn = result.get("turn")
        turn_id = turn.get("id") if isinstance(turn, dict) else None
        if not isinstance(turn_id, str) or not turn_id:
            raise ValueError("turn/start returned no valid turn ID")
        for msg in early_notifications:
            _record_notification(msg)
        early_notifications.clear()
        while terminal is None:
            _accept_notification(_receive(deadline), deadline)
        if title and thread_id and terminal == "completed" and proc.poll() is None and not stream_closed:
            name_until = (
                None if deadline is None
                else max(min(deadline, time.monotonic() + 3.0), time.monotonic() + 2.0)
            )
            try:
                _request(6, "thread/name/set", {"threadId": thread_id, "name": title}, name_until)
                title_applied = True
            except (TimeoutError, _AppServerRpcError, EOFError, OSError, RuntimeError, ValueError) as exc:
                title_applied = False
                title_error = str(exc)
                diagnostics.append(title_error)
    except TimeoutError:
        timed_out = True
    except _AppServerRpcError as exc:
        protocol_error = str(exc)
        # Explicit "method not found" is an old protocol, never an ambiguous creation.
        if exc.code == -32601 and exc.method in ("initialize", "thread/start"):
            fallback_eligible = True
            thread_create_requested = False
    except EOFError as exc:
        if not thread_id or not turn_id:
            protocol_error = str(exc)
    except (OSError, RuntimeError, ValueError) as exc:
        protocol_error = str(exc)
    finally:
        _recover_thread_reply()
        if thread_id and proc.poll() is None and not stream_closed:
            if timed_out and turn_id and terminal is None:
                try:
                    _request(4, "turn/interrupt", {"threadId": thread_id, "turnId": turn_id}, time.monotonic() + 0.5)
                    interrupt_status = "requested"
                except TimeoutError:
                    interrupt_status = "timeout"
                except (_AppServerRpcError, EOFError, OSError, RuntimeError, ValueError) as exc:
                    interrupt_status = "unconfirmed"
                    diagnostics.append(str(exc))
            try:
                result = _request(5, "thread/unsubscribe", {"threadId": thread_id}, time.monotonic() + 1.0)
                status = result.get("status")
                unsubscribe_status = status if status in ("unsubscribed", "notSubscribed", "notLoaded") else "unknown"
            except TimeoutError:
                unsubscribe_status = "timeout"
            except _AppServerRpcError as exc:
                unsubscribe_status = "unsupported" if exc.code == -32601 else "rejected"
                diagnostics.append(str(exc))
            except (EOFError, OSError, RuntimeError, ValueError) as exc:
                unsubscribe_status = "communication_error"
                diagnostics.append(str(exc))

        if workers[-1] in started:
            outgoing.put(None)
        else:
            _close_pipe(proc.stdin)
        # Bound graceful shutdown independently of the work deadline and reap the child.
        for action, wait in ((None, 1.0), (proc.terminate, 0.5), (proc.kill, 1.0)):
            if action and proc.poll() is not None:
                break
            try:
                if action:
                    action()
                proc.wait(timeout=wait)
                break
            except subprocess.TimeoutExpired:
                continue
            except OSError as exc:
                if proc.poll() is None:
                    diagnostics.append(f"App Server cleanup failed: {exc}")
        if thread_create_requested and thread_id is None and not stream_closed and workers[0] in started:
            # A final reader pass may retain an acknowledgement sent as the process exited.
            workers[0].join(0.2)
            _recover_thread_reply()
        stop_reading.set()
        for worker in started:
            worker.join(0.2)
        for worker, pipe in zip(workers[:2], (proc.stdout, proc.stderr)):
            if worker not in started:
                _close_pipe(pipe)
        if any(worker.is_alive() for worker in started):
            diagnostics.append("App Server stdio did not finish draining during cleanup.")

    process_exited = proc.poll() is not None
    lock_present = _writer_lock_file_present(codex_home, thread_id) if thread_id else None
    lock_released = True if process_exited and lock_present is False else None
    details = _new_thread_details(sessions_dir, codex_home, thread_id)
    if thread_id and not details["rollout_path"] and rollout_hint:
        hint = Path(rollout_hint)
        if hint.is_absolute() and _validate_rollout_thread(hint, thread_id)[0]:
            details["rollout_path"] = str(hint)
            details["resumable"] = True
            details["end_offset"] = _complete_line_offset(hint)

    warnings = []
    if thread_id and not details["resumable"]:
        warnings.append("Thread created but its plain-text rollout was not verified.")
    if thread_id and lock_released is not True:
        warnings.append("Writer lock release could not be verified. A remaining pathname may be stale.")
    if unsubscribe_status not in ("unsubscribed", "notSubscribed", "notLoaded", "not_attempted"):
        warnings.append(f"App Server unsubscribe status: {unsubscribe_status}.")
    if title and title_applied is False:
        warnings.append(f"Thread title could not be applied: {title_error or 'unknown error'}.")
    stderr_text = bytes(stderr_tail).decode("utf-8", errors="replace")
    error = protocol_error
    if timed_out:
        status = "timeout"
        error = f"Codex App Server timed out after {timeout_sec}s"
    elif error is not None or not process_exited or proc.returncode != 0 or terminal not in (None, "completed"):
        status = "error"
        if not error:
            error = (diagnostics[-1] if diagnostics else stderr_text.strip()) or (
                f"Codex App Server turn status: {terminal or 'unknown'} (process code: {proc.returncode})"
            )
    elif thread_id and terminal == "completed":
        status = "completed"
    else:
        status = "incomplete"
        error = "Codex App Server exited before a matching turn/completed notification."

    return (0 if status == "completed" else 1), {
        **base,
        **details,
        "status": status,
        "thread_source": thread_source,
        "desktop_visible": None,
        "desktop_source_eligible": thread_source in ("vscode", "cli") if thread_source else None,
        "writer_lock_released": lock_released,
        "writer_lock_file_present": lock_present,
        "process_exited": process_exited,
        "interrupt_status": interrupt_status,
        "unsubscribe_status": unsubscribe_status,
        "thread_creation_uncertain": thread_create_requested and thread_id is None,
        "_fallback_eligible": fallback_eligible and process_exited,
        "turn_completed": terminal == "completed",
        "turn_status": terminal,
        "title": title,
        "title_applied": title_applied,
        "title_error": title_error,
        "reply": last_agent_message,
        "diagnostics": list(diagnostics),
        "warning": " ".join(warnings) or None,
        "error": error,
        "stderr_tail": stderr_text[-1000:],
        "returncode": proc.returncode,
    }


def cmd_new(args: argparse.Namespace) -> int:
    codex_home = Path(_expand_and_clean_path(args.codex_home))
    sessions_dir = (
        Path(_expand_and_clean_path(args.sessions_dir))
        if args.sessions_dir
        else default_sessions_dir(codex_home)
    )
    codex_exe = find_codex_exe(args.codex_bin)
    if codex_exe is None:
        _emit_json(
            {
                "status": "error",
                "error": "No codex executable found. Set CODEX_BIN or install Codex Desktop/CLI.",
            }
        )
        return 2

    title: str | None = None
    if getattr(args, "title", None) is not None:
        try:
            title = _normalize_thread_title(args.title)
        except ValueError as exc:
            _emit_json({"status": "error", "error": str(exc)})
            return 2

    if args.message_file:
        try:
            prompt = Path(_expand_and_clean_path(args.message_file)).read_text(encoding="utf-8-sig")
        except (OSError, UnicodeDecodeError) as exc:
            _emit_json({"status": "error", "error": f"Failed to read message file: {exc}"})
            return 2
    elif args.prompt is not None:
        prompt = args.prompt
    else:
        _emit_json({"status": "error", "error": "Provide --prompt or --message-file."})
        return 2

    if args.cwd:
        mode = "project"
        work_dir = Path(_expand_and_clean_path(args.cwd))
        if work_dir.exists() and not work_dir.is_dir():
            _emit_json({"status": "error", "error": f"--cwd is not a directory: {work_dir}"})
            return 2
        try:
            work_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            _emit_json({"status": "error", "error": f"Failed to prepare cwd {work_dir}: {exc}"})
            return 2
    else:
        mode = "recent"
        try:
            work_dir = _pick_projectless_cwd(codex_home)
        except OSError as exc:
            _emit_json({"status": "error", "mode": mode, "error": str(exc)})
            return 2

    backend_choice = getattr(args, "backend", "auto")
    fallback_fields = {}
    if backend_choice in ("auto", "app-server"):
        supports_app_server = _supports_app_server_stdio(codex_exe)
        if supports_app_server:
            rc, payload = _run_new_via_app_server(
                codex_exe=codex_exe,
                codex_home=codex_home,
                sessions_dir=sessions_dir,
                work_dir=work_dir,
                mode=mode,
                prompt=prompt,
                sandbox=args.sandbox,
                model=args.model,
                timeout_sec=args.timeout,
                title=title,
            )
            fallback_eligible = payload.pop("_fallback_eligible", False)
            if backend_choice != "auto" or not fallback_eligible:
                _emit_json(payload)
                return rc
            fallback_fields = {"backend_fallback_reason": payload["error"]}
        elif backend_choice == "app-server":
            _emit_json(
                {
                    "status": "error",
                    "backend": "app-server",
                    "mode": mode,
                    "cwd": str(work_dir),
                    "error": f"Codex executable does not support `app-server --listen`: {codex_exe}",
                    "codex_exe": str(codex_exe),
                }
            )
            return 2
        else:
            fallback_fields = {"backend_fallback_reason": "Codex App Server stdio is unavailable."}

    cmd = [
        str(codex_exe),
        "exec",
        "--json",
        "--skip-git-repo-check",
        "-s",
        args.sandbox,
        "-C",
        str(work_dir),
    ]
    if args.model:
        cmd.extend(["-m", args.model])
    cmd.append("-")

    env = os.environ.copy()
    env["CODEX_HOME"] = str(codex_home)

    try:
        proc = subprocess.run(
            cmd,
            input=prompt,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=args.timeout or None,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        partial_stdout = _decode_possible_bytes(exc.stdout)
        partial_stderr = _decode_possible_bytes(exc.stderr)
        tid, partial_reply, terminal, diagnostics = _parse_exec_jsonl(partial_stdout)
        lock_present = _writer_lock_file_present(codex_home, tid) if tid and _THREAD_UUID.fullmatch(tid) else None
        _emit_json(
            {
                **fallback_fields,
                "status": "timeout",
                "backend": "exec",
                "thread_source": "exec",
                "desktop_visible": False,
                "desktop_source_eligible": False,
                "writer_lock_file_present": lock_present,
                "writer_lock_released": True if lock_present is False else None,
                "mode": mode,
                "cwd": str(work_dir),
                **_new_thread_details(sessions_dir, codex_home, tid),
                "turn_completed": terminal == "completed",
                "title": title,
                "title_applied": False if title else None,
                "title_error": "Thread renaming requires the app-server backend." if title else None,
                "reply": partial_reply,
                "diagnostics": diagnostics,
                "error": f"codex exec timed out after {args.timeout}s",
                "stderr_tail": partial_stderr[-1000:],
                "stdout_tail": partial_stdout[-1500:],
                "codex_exe": str(codex_exe),
            }
        )
        return 1
    except OSError as exc:
        _emit_json({**fallback_fields, "status": "error", "backend": "exec", "mode": mode, "cwd": str(work_dir), "error": str(exc)})
        return 2

    thread_id, last_agent_message, terminal, diagnostics = _parse_exec_jsonl(proc.stdout)
    details = _new_thread_details(sessions_dir, codex_home, thread_id)
    lock_present = (
        _writer_lock_file_present(codex_home, thread_id)
        if thread_id and _THREAD_UUID.fullmatch(thread_id) else None
    )
    err_msg = None

    if proc.returncode == 0 and thread_id and terminal == "completed":
        status = "completed"
    elif proc.returncode == 0 and thread_id and terminal is None:
        status = "incomplete"
        err_msg = "codex exec ended without a terminal turn event."
    else:
        status = "error"
        err_msg = diagnostics[-1] if diagnostics else (
            proc.stderr.strip() or f"codex exec exited with code {proc.returncode} ({terminal or 'no terminal event'})"
        )

    warning = None
    if thread_id and not details["resumable"]:
        warning = "Thread created but plain-text rollout JSONL was not found under sessions_dir."

    _emit_json(
        {
            **fallback_fields,
            "status": status,
            "backend": "exec",
            "thread_source": "exec",
            "desktop_visible": False,
            "desktop_source_eligible": False,
            "writer_lock_file_present": lock_present,
            "writer_lock_released": True if lock_present is False else None,
            "mode": mode,
            "cwd": str(work_dir),
            **details,
            "turn_completed": terminal == "completed",
            "title": title,
            "title_applied": False if title else None,
            "title_error": "Thread renaming requires the app-server backend." if title else None,
            "reply": last_agent_message,
            "diagnostics": diagnostics,
            "warning": warning,
            "error": err_msg,
            "returncode": proc.returncode,
            "codex_exe": str(codex_exe),
        }
    )
    return 0 if status == "completed" else (proc.returncode or 1)


def _run_rename_via_app_server(
    codex_exe: Path,
    codex_home: Path,
    thread_id: str,
    title: str,
    timeout_sec: float,
) -> tuple[int, dict]:
    env = os.environ.copy()
    env["CODEX_HOME"] = str(codex_home)
    base = {
        "thread_id": thread_id,
        "title": title,
        "codex_exe": str(codex_exe),
        "codex_home": str(codex_home),
    }
    deadline = time.monotonic() + timeout_sec if timeout_sec > 0 else None
    try:
        proc = subprocess.Popen(
            [str(codex_exe), "app-server", "--listen", "stdio://"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
        )
    except OSError as exc:
        return 2, {
            **base,
            "status": "error",
            "renamed": False,
            "process_exited": None,
            "error": str(exc),
        }

    incoming = queue_mod.Queue(maxsize=64)
    outgoing = queue_mod.Queue()
    stop_reading = threading.Event()
    stderr_tail = bytearray()

    def _close_pipe(pipe) -> None:
        if pipe is not None:
            try:
                pipe.close()
            except (OSError, ValueError, AttributeError):
                pass

    def _enqueue_frame(frame) -> None:
        while not stop_reading.is_set():
            try:
                incoming.put(frame, timeout=0.1)
                break
            except queue_mod.Full:
                continue

    def _read_stdout() -> None:
        try:
            for raw in iter(proc.stdout.readline, b""):
                if stop_reading.is_set():
                    break
                try:
                    msg = json.loads(raw.decode("utf-8"))
                except (ValueError, RecursionError):
                    continue
                if isinstance(msg, dict) and "id" in msg:
                    _enqueue_frame(msg)
        except (OSError, ValueError):
            pass
        finally:
            _close_pipe(proc.stdout)
            _enqueue_frame(None)

    def _read_stderr() -> None:
        try:
            for chunk in iter(lambda: proc.stderr.read(4096), b""):
                stderr_tail.extend(chunk)
                del stderr_tail[:-4096]
        except (OSError, ValueError):
            pass
        finally:
            _close_pipe(proc.stderr)

    def _write_stdin() -> None:
        try:
            while True:
                request = outgoing.get()
                if request is None:
                    break
                data, sent = request
                try:
                    proc.stdin.write(data)
                    proc.stdin.flush()
                except (OSError, ValueError) as exc:
                    sent.put(exc)
                    break
                sent.put(None)
        finally:
            _close_pipe(proc.stdin)

    def _get(channel, until):
        if until is None:
            return channel.get()
        remaining = until - time.monotonic()
        while remaining > 0:
            try:
                return channel.get(timeout=min(remaining, threading.TIMEOUT_MAX))
            except queue_mod.Empty:
                remaining = until - time.monotonic()
        raise TimeoutError("App Server deadline expired")

    def _send_rpc(payload: dict, until: float | None) -> None:
        if until is not None and time.monotonic() >= until:
            raise TimeoutError("App Server deadline expired")
        sent = queue_mod.Queue(maxsize=1)
        outgoing.put(((json.dumps(payload, ensure_ascii=True) + "\n").encode("utf-8"), sent))
        failure = _get(sent, until)
        if failure is not None:
            raise RuntimeError(f"App Server stdin failed: {failure}") from failure

    def _request(request_id: int, method: str, params: dict, until: float | None) -> dict:
        _send_rpc({"id": request_id, "method": method, "params": params}, until)
        while True:
            msg = _get(incoming, until)
            if msg is None:
                raise EOFError(f"Codex App Server closed stdout while waiting for {method}")
            if "method" in msg:
                # Decline unexpected server requests without blocking rename.
                if "id" in msg:
                    _send_rpc({
                        "id": msg["id"],
                        "error": {"code": -32601, "message": f"Unsupported server request: {msg.get('method')}"},
                    }, until)
                continue
            if msg.get("id") != request_id:
                continue
            if "error" in msg and msg["error"] is not None:
                raise _AppServerRpcError(method, msg["error"])
            result = msg.get("result")
            return result if isinstance(result, dict) else {}

    renamed = False
    timed_out = False
    error: str | None = None
    workers = [
        threading.Thread(target=reader, daemon=True)
        for reader in (_read_stdout, _read_stderr, _write_stdin)
    ]
    started = []
    try:
        for worker in workers:
            worker.start()
            started.append(worker)
        _request(1, "initialize", {
            "clientInfo": {"name": "codex-bridge", "title": "Codex Bridge", "version": "1.0.0"},
        }, deadline)
        _send_rpc({"method": "initialized", "params": {}}, deadline)
        # Call thread/name/set directly without thread/resume so we never acquire the thread writer lock.
        _request(2, "thread/name/set", {"threadId": thread_id, "name": title}, deadline)
        renamed = True
    except TimeoutError:
        timed_out = True
    except (_AppServerRpcError, EOFError, OSError, RuntimeError, ValueError) as exc:
        error = str(exc)
    finally:
        if workers[-1] in started:
            outgoing.put(None)
        else:
            _close_pipe(proc.stdin)
        for action, wait in ((None, 1.0), (proc.terminate, 0.5), (proc.kill, 1.0)):
            if action and proc.poll() is not None:
                break
            try:
                if action:
                    action()
                proc.wait(timeout=wait)
                break
            except subprocess.TimeoutExpired:
                continue
            except OSError:
                break
        stop_reading.set()
        for worker in started:
            worker.join(0.2)
        for worker, pipe in zip(workers[:2], (proc.stdout, proc.stderr)):
            if worker not in started:
                _close_pipe(pipe)

    process_exited = proc.poll() is not None
    stderr_text = bytes(stderr_tail).decode("utf-8", errors="replace")
    if timed_out:
        return 1, {
            **base,
            "status": "timeout",
            "renamed": False,
            "process_exited": process_exited,
            "error": f"Codex App Server timed out after {timeout_sec}s while renaming thread.",
            "stderr_tail": stderr_text[-1000:],
            "returncode": proc.returncode,
        }
    if error is not None or not renamed:
        return 1, {
            **base,
            "status": "error",
            "renamed": False,
            "process_exited": process_exited,
            "error": error or stderr_text.strip() or f"thread/name/set failed (process code: {proc.returncode})",
            "stderr_tail": stderr_text[-1000:],
            "returncode": proc.returncode,
        }
    return 0, {
        **base,
        "status": "renamed",
        "renamed": True,
        "process_exited": process_exited,
        "error": None,
        "stderr_tail": stderr_text[-1000:],
        "returncode": proc.returncode,
    }


def cmd_rename(args: argparse.Namespace) -> int:
    codex_home = Path(_expand_and_clean_path(args.codex_home))
    thread_id = args.thread.strip()
    if not thread_id:
        _emit_json({"status": "error", "renamed": False, "error": "Thread ID must not be empty."})
        return 2
    try:
        title = _normalize_thread_title(args.title)
    except ValueError as exc:
        _emit_json({"status": "error", "thread_id": thread_id, "renamed": False, "error": str(exc)})
        return 2

    codex_exe = find_codex_exe(args.codex_bin)
    if codex_exe is None:
        _emit_json({
            "status": "error",
            "thread_id": thread_id,
            "title": title,
            "renamed": False,
            "error": "No codex executable found. Set CODEX_BIN or install Codex Desktop/CLI.",
        })
        return 2
    if not _supports_app_server_stdio(codex_exe):
        _emit_json({
            "status": "error",
            "thread_id": thread_id,
            "title": title,
            "renamed": False,
            "codex_exe": str(codex_exe),
            "error": f"Codex executable does not support `app-server --listen`: {codex_exe}",
        })
        return 2

    rc, payload = _run_rename_via_app_server(
        codex_exe=codex_exe,
        codex_home=codex_home,
        thread_id=thread_id,
        title=title,
        timeout_sec=args.timeout,
    )
    _emit_json(payload)
    return rc


def _sync_message(raw_line: bytes) -> dict | None:
    try:
        event = json.loads(raw_line.decode("utf-8", errors="replace"))
    except (ValueError, RecursionError):
        return None
    if not isinstance(event, dict) or event.get("type") != "response_item":
        return None
    payload = event.get("payload")
    if not isinstance(payload, dict) or payload.get("type") != "message":
        return None
    text = extract_message_text(payload)
    if not text or not text.strip():
        return None

    role = payload.get("role")
    if role == "user" and not _is_system_wrapper_user_text(text):
        cleaned, tag = _strip_bridge_tag(text)
        return {
            "role": "user",
            "origin": "bridge" if tag else "desktop_or_human",
            "correlation_id": tag,
            "text": cleaned.strip(),
            "timestamp": event.get("timestamp"),
        }
    if role == "assistant" and payload.get("phase") in (None, "final_answer"):
        return {
            "role": "assistant",
            "origin": "codex",
            "correlation_id": None,
            "text": text.strip(),
            "timestamp": event.get("timestamp"),
        }
    return None


def _sync_single_file(
    path: Path,
    start_offset: int,
    max_messages: int,
    collected: list[dict],
    *,
    thread_id: str,
    cursor: dict | None = None,
) -> tuple[int, bool, bool, bool, dict | None, str | None]:
    committed = start_offset
    partial = False
    truncated = False
    hit_limit = False
    try:
        with path.open("rb") as source:
            if not _meta_matches_thread(_session_meta_from_line(source.readline()), thread_id):
                return committed, False, False, False, cursor, "rollout_changed"

            end = source.seek(0, os.SEEK_END)
            truncated = end < start_offset or (cursor is not None and not _rollout_cursor_matches(source, cursor))
            committed = 0 if truncated else _record_boundary(source, start_offset)
            source.seek(committed)
            while committed < end:
                line = source.readline(end - committed)
                if not line.endswith(b"\n"):
                    partial = True
                    break
                message = _sync_message(line)
                if message is not None:
                    if max_messages > 0 and len(collected) >= max_messages:
                        hit_limit = True
                        break
                    collected.append(message)
                committed += len(line)
            return committed, hit_limit, truncated, partial, _source_cursor(source, path, committed), None
    except OSError:
        return committed, False, truncated, partial, None, "rollout_unreadable"


def _valid_rollout_cursor(cursor: object) -> bool:
    if not isinstance(cursor, dict):
        return False
    file_id = cursor.get("file_id")
    return (
        isinstance(cursor.get("path"), str)
        and bool(cursor["path"])
        and type(cursor.get("offset")) is int
        and cursor["offset"] >= 0
        and isinstance(file_id, list)
        and len(file_id) == 2
        and all(type(part) is int and part >= 0 for part in file_id)
        and isinstance(cursor.get("anchor"), str)
        and re.fullmatch(r"[a-f0-9]{64}", cursor["anchor"]) is not None
    )


def cmd_sync(args: argparse.Namespace) -> int:
    codex_home = Path(_expand_and_clean_path(args.codex_home))
    sessions_dir = (
        Path(_expand_and_clean_path(args.sessions_dir))
        if args.sessions_dir
        else default_sessions_dir(codex_home)
    )

    cursor = None
    if args.cursor is not None or args.cursor_file is not None:
        try:
            raw_cursor = args.cursor if args.cursor is not None else Path(
                _expand_and_clean_path(args.cursor_file)
            ).read_text(encoding="utf-8-sig")
            cursor = json.loads(raw_cursor)
        except (OSError, ValueError, RecursionError) as exc:
            _emit_json({"status": "invalid_cursor", "thread_id": args.thread, "error": str(exc)})
            return 2
        if not _valid_rollout_cursor(cursor) or (
            args.path is not None and _norm_path(args.path) != _norm_path(cursor["path"])
        ) or (args.offset is not None and args.offset != cursor["offset"]):
            _emit_json({
                "status": "invalid_cursor",
                "thread_id": args.thread,
                "error": "Use the cursor as returned by find or sync, with a matching path and offset if supplied.",
            })
            return 2
    elif args.offset is None:
        _emit_json({"status": "invalid_cursor", "thread_id": args.thread, "error": "Provide --offset or a cursor."})
        return 2

    rollout_path = None
    relocated = False
    gaps: list[dict] = []
    blocked = False
    requested_path = cursor["path"] if cursor is not None else args.path
    if requested_path:
        candidate = Path(_expand_and_clean_path(requested_path))
        if candidate.is_file():
            ok, actual_tid = _validate_rollout_thread(candidate, args.thread)
            if not ok:
                _emit_json({
                    "status": "thread_mismatch",
                    "thread_id": args.thread,
                    "actual_thread_id": actual_tid,
                    "rollout_path": str(candidate),
                    "error": f"Explicit rollout belongs to thread {actual_tid!r}, expected {args.thread!r}.",
                })
                return 2
            rollout_path = candidate
        else:
            rollout_path, gaps, blocked = _scan_rollout_successor(
                sessions_dir, args.thread, candidate, current_missing=True
            )
            gaps.insert(0, _rollout_gap("rollout_missing", candidate))
            relocated = rollout_path is not None
    else:
        rollout_path = find_rollout_for_thread(sessions_dir, args.thread)

    if rollout_path is None:
        compressed = find_compressed_rollout_for_thread(sessions_dir, args.thread)
        result = {
            "status": "compressed" if compressed else "gap" if gaps else "not_found",
            "thread_id": args.thread,
            "sessions_dir": str(sessions_dir),
            "gap": bool(gaps),
            "gaps": gaps,
            "blocked": blocked or bool(gaps),
        }
        if compressed:
            result["compressed_path"] = str(compressed)
            result["hint"] = "Open the thread in Codex Desktop or run codex resume to materialize the plain-text rollout."
        _emit_json(result)
        return 2

    start_offset = 0 if relocated else cursor["offset"] if cursor is not None else max(0, args.offset)
    cur_path = rollout_path
    cur_offset = start_offset
    cur_cursor = None if relocated else cursor
    messages: list[dict] = []
    rotated = False
    has_more = False
    source_truncated = False

    while True:
        cur_offset, has_more, truncated, partial, cur_cursor, read_error = _sync_single_file(
            cur_path, cur_offset, args.max_messages, messages, thread_id=args.thread, cursor=cur_cursor
        )
        if truncated:
            source_truncated = True
            gaps.append(_rollout_gap("rollout_changed", cur_path))
        if has_more:
            break
        missing = not cur_path.is_file()
        if read_error:
            gaps.append(_rollout_gap("rollout_missing" if missing else read_error, cur_path))
            if not missing:
                blocked = True
                break
        successor, found_gaps, blocked = _scan_rollout_successor(
            sessions_dir, args.thread, cur_path, current_missing=missing
        )
        gaps.extend(found_gaps)
        if partial and not missing:
            blocked = blocked or successor is not None
            break
        if successor is None:
            blocked = blocked or missing
            break
        cur_path = successor
        cur_offset = 0
        cur_cursor = None
        rotated = True

    _emit_json({
        "status": "ok",
        "thread_id": args.thread,
        "rollout_path": str(cur_path),
        "relocated": relocated,
        "rotated": rotated,
        "source_truncated": source_truncated,
        "start_offset": start_offset,
        "end_offset": cur_offset,
        "cursor": cur_cursor,
        "gap": bool(gaps),
        "gaps": gaps,
        "blocked": blocked,
        "has_more": has_more,
        "has_updates": len(messages) > 0 or cur_offset != start_offset or rotated or relocated,
        "message_count": len(messages),
        "messages": messages,
    })
    return 0


def cmd_list(args: argparse.Namespace) -> int:
    codex_home = Path(_expand_and_clean_path(args.codex_home))
    sessions_dir = (
        Path(_expand_and_clean_path(args.sessions_dir))
        if args.sessions_dir
        else default_sessions_dir(codex_home)
    )
    items = list_recent_threads(
        sessions_dir,
        args.limit,
        include_subagents=args.include_subagents,
        cwd_filter=args.cwd,
        codex_home=codex_home,
    )
    _emit_json(
        {
            "status": "ok",
            "sessions_dir": str(sessions_dir),
            "codex_exe": str(find_codex_exe(args.codex_bin) or ""),
            "threads": items,
        }
    )
    return 0


def cmd_find(args: argparse.Namespace) -> int:
    codex_home = Path(_expand_and_clean_path(args.codex_home))
    sessions_dir = (
        Path(_expand_and_clean_path(args.sessions_dir))
        if args.sessions_dir
        else default_sessions_dir(codex_home)
    )
    rollout_path = find_rollout_for_thread(sessions_dir, args.thread)
    codex_exe = find_codex_exe(args.codex_bin)
    if rollout_path is None or not rollout_path.exists():
        compressed = find_compressed_rollout_for_thread(sessions_dir, args.thread)
        if compressed is not None:
            _emit_json(
                {
                    "status": "compressed",
                    "thread_id": args.thread,
                    "compressed_path": str(compressed),
                    "sessions_dir": str(sessions_dir),
                    "codex_exe": str(codex_exe) if codex_exe else None,
                    "hint": (
                        "Found compressed .jsonl.zst history for this thread. "
                        "Open it in Codex Desktop or run `codex resume` before attaching live watch."
                    ),
                }
            )
            return 2

        hint = (
            "No plain-text rollout JSONL found under sessions_dir. "
            "Verify the thread exists locally (not Cloud mode) and is not archived/compressed."
        )
        _emit_json(
            {
                "status": "not_found",
                "thread_id": args.thread,
                "sessions_dir": str(sessions_dir),
                "codex_exe": str(codex_exe) if codex_exe else None,
                "hint": hint,
            }
        )
        return 2

    try:
        with rollout_path.open("rb") as source:
            if not _meta_matches_thread(_session_meta_from_line(source.readline()), args.thread):
                _emit_json({
                    "status": "error",
                    "thread_id": args.thread,
                    "rollout_path": str(rollout_path),
                    "error": "Rollout changed before a cursor could be verified.",
                })
                return 2
            size = source.seek(0, os.SEEK_END)
            sync_offset = _record_boundary(source, size)
            cursor = _source_cursor(source, rollout_path, sync_offset)
    except OSError as exc:
        _emit_json({
            "status": "error",
            "thread_id": args.thread,
            "rollout_path": str(rollout_path),
            "error": str(exc),
        })
        return 2
    _emit_json(
        {
            "status": "found",
            "thread_id": args.thread,
            "rollout_path": str(rollout_path),
            "size": size,
            "sync_offset": sync_offset,
            "cursor": cursor,
            "codex_exe": str(codex_exe) if codex_exe else None,
        }
    )
    return 0


def _prepare_queue(args: argparse.Namespace) -> list[str]:
    title: str | None = None
    if getattr(args, "title", None) is not None:
        try:
            title = _normalize_thread_title(args.title)
        except ValueError as exc:
            _emit_json({"status": "error", "error": str(exc)})
            return 2

    if args.message_file:
        try:
            message = Path(_expand_and_clean_path(args.message_file)).read_text(encoding="utf-8-sig")
        except (OSError, UnicodeDecodeError) as exc:
            raise ValueError(f"Failed to read message file: {exc}") from exc
    elif args.message is not None:
        message = args.message
    else:
        raise ValueError("Provide --message or --message-file.")

    correlation_id = args.tag
    if correlation_id and _strip_bridge_tag(message)[1] != correlation_id:
        message = f"{_format_bridge_tag(correlation_id)}\n{message}"

    codex_exe = find_codex_exe(
        args.codex_bin, verify_queue=True,
        require_resume=args.resume, require_remote=bool(args.remote),
    )
    if codex_exe is None:
        raise ValueError("No Codex CLI supports the requested queue options. Run doctor or set --codex-bin.")
    cmd = [str(codex_exe), "queue", "--thread", args.thread, "--message", message]
    if args.remote:
        cmd.extend(["--remote", args.remote])
    if args.resume:
        cmd.append("--resume")

    if any("\0" in part for part in cmd):
        raise ValueError("Codex arguments cannot contain a NUL character.")
    if sys.platform == "win32":
        units = len(subprocess.list2cmdline(cmd).encode("utf-16-le", errors="surrogatepass")) // 2 + 1
        if units > WIN32_COMMAND_LINE_LIMIT:
            raise ValueError(
                f"Windows command line is {units} UTF-16 code units, including its terminator; "
                f"maximum is {WIN32_COMMAND_LINE_LIMIT}. Pass a short reference to the specification."
            )
    return cmd


def _run_queue(args: argparse.Namespace, cmd: list[str], timeout: float) -> tuple[int, dict]:
    env = os.environ.copy()
    if args.codex_home:
        env["CODEX_HOME"] = _expand_and_clean_path(args.codex_home)

    returncode = None
    timed_out = False
    try:
        proc = subprocess.run(
            cmd,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
        returncode = proc.returncode
        stdout_text = proc.stdout.strip()
        stderr_text = proc.stderr.strip()
    except subprocess.TimeoutExpired as exc:
        timed_out = True
        stdout_text = _decode_possible_bytes(exc.stdout).strip()
        stderr_text = _decode_possible_bytes(exc.stderr).strip()
    except (OSError, ValueError) as exc:
        return 2, {"status": "error", "enqueued": False, "thread_id": args.thread, "error": str(exc)}

    receipt = re.search(r"^Queued message (\S+) for thread ", stdout_text, re.M)
    enqueued = None
    error = None
    if receipt or returncode == 0:
        enqueued = True
    elif not timed_out and any(rejection in stderr_text for rejection in (
        "does not support thread/queue/add",
        "No active session found matching",
        "cannot queue through an embedded app server",
        "--no-daemon cannot be used with codex queue",
    )):
        enqueued = False

    if timed_out:
        error = f"codex queue timed out after {timeout:g}s."
    elif returncode != 0:
        error = stderr_text or f"codex queue exited with code {returncode}."
    if enqueued is None:
        error = f"{error} Delivery is uncertain. Check the thread before retrying."

    resume_warning = None
    if enqueued and args.resume and stderr_text:
        if any(w in stderr_text.lower() for w in ("warn", "fail", "could not", "unable")):
            resume_warning = stderr_text

    return 1 if timed_out else returncode, {
        "status": "timeout" if timed_out else ("queued" if enqueued else "error"),
        "enqueued": enqueued,
        "execution_confirmed": False,
        "resume_warning": resume_warning,
        "returncode": returncode,
        "codex_exe": cmd[0],
        "thread_id": args.thread,
        "correlation_id": args.tag,
        "queue_id": receipt[1] if receipt else None,
        "stdout": stdout_text,
        "stderr": stderr_text,
        "error": error,
    }


def cmd_queue(args: argparse.Namespace) -> int:
    try:
        cmd = _prepare_queue(args)
    except ValueError as exc:
        _emit_json({"status": "error", "enqueued": False, "thread_id": args.thread, "error": str(exc)})
        return 2
    rc, result = _run_queue(args, cmd, args.timeout)
    _emit_json(result)
    return rc


def _run_watch(
    args: argparse.Namespace,
    on_ready: Callable[[IncrementalParser, float | None, bool], bool] | None = None,
) -> tuple[int, dict]:
    codex_home = Path(_expand_and_clean_path(args.codex_home))
    sessions_dir = (
        Path(_expand_and_clean_path(args.sessions_dir))
        if args.sessions_dir
        else default_sessions_dir(codex_home)
    )

    state = None
    saved_cursor = None
    correlation_id = args.tag
    if args.resume_state is not None or args.resume_state_file is not None:
        try:
            raw = args.resume_state
            if args.resume_state_file is not None:
                raw = Path(_expand_and_clean_path(args.resume_state_file)).read_text(encoding="utf-8-sig")
            state = json.loads(raw)
            if not isinstance(state, dict) or state.get("version") != 1 or state.get("thread_id") != args.thread:
                raise ValueError("resume state must belong to the requested thread")
            saved_cursor = state.get("cursor")
            if not (
                isinstance(saved_cursor, dict) and isinstance(saved_cursor.get("path"), str)
                and saved_cursor["path"] and type(saved_cursor.get("offset")) is int
                and saved_cursor["offset"] >= 0
            ):
                raise ValueError("resume state has no valid rollout cursor")
            saved_tag = state.get("correlation_id")
            if saved_tag is not None and (not isinstance(saved_tag, str) or not _BRIDGE_TAG.fullmatch(saved_tag)):
                raise ValueError("resume state has an invalid correlation tag")
            if correlation_id is not None and correlation_id != saved_tag:
                raise ValueError("tag conflicts with resume state")
            if args.path is not None and _norm_path(args.path) != _norm_path(saved_cursor["path"]):
                raise ValueError("path conflicts with resume state")
            if args.offset >= 0 and args.offset != saved_cursor["offset"]:
                raise ValueError("offset conflicts with resume state")
            for key in ("active_turn_id", "target_turn_id", "last_final_answer"):
                if state.get(key) is not None and not isinstance(state[key], str):
                    raise ValueError(f"resume state has an invalid {key}")
            diagnostics = state.get("diagnostics", [])
            if not isinstance(diagnostics, list) or any(not isinstance(msg, str) for msg in diagnostics):
                raise ValueError("resume state has invalid diagnostics")
            skipped = state.get("skipped_unrelated_turns", 0)
            if type(skipped) is not int or skipped < 0:
                raise ValueError("resume state has an invalid skipped turn count")
            correlation_id = saved_tag
        except (OSError, ValueError) as exc:
            return 2, {"status": "error", "thread_id": args.thread, "error": str(exc)}

    rollout_path: Path | None = None
    relocated = False
    initial_gaps: list[dict] = []
    path_arg = saved_cursor["path"] if saved_cursor is not None else args.path
    blocked = False
    if path_arg:
        cand = Path(_expand_and_clean_path(path_arg))
        if cand.is_file():
            rollout_path = cand
        else:
            rollout_path, gaps, blocked = _scan_rollout_successor(
                sessions_dir, args.thread, cand, current_missing=True
            )
            initial_gaps = [_rollout_gap("rollout_missing", cand), *gaps]
            relocated = rollout_path is not None
    else:
        rollout_path = find_rollout_for_thread(sessions_dir, args.thread)

    if rollout_path is None or not rollout_path.exists():
        compressed = find_compressed_rollout_for_thread(sessions_dir, args.thread)
        missing = {
            "status": "compressed" if compressed else ("gap" if initial_gaps else "not_found"),
            "thread_id": args.thread,
            "sessions_dir": str(sessions_dir),
            "gap": bool(initial_gaps),
            "gaps": initial_gaps,
            "blocked": blocked,
        }
        if compressed:
            missing["compressed_path"] = str(compressed)
        return 2, missing

    try:
        with rollout_path.open("rb") as source:
            meta = _session_meta_from_line(source.readline())
            if not _meta_matches_thread(meta, args.thread):
                actual_tid = (meta.get("id") or meta.get("session_id")) if meta else None
                return 2, {
                    "status": "thread_mismatch",
                    "thread_id": args.thread,
                    "actual_thread_id": actual_tid,
                    "rollout_path": str(rollout_path),
                    "error": f"Rollout belongs to thread {actual_tid!r}, not {args.thread!r}.",
                }
            size = source.seek(0, os.SEEK_END)
            if relocated:
                start_offset = 0
            elif saved_cursor is not None:
                start_offset = saved_cursor["offset"]
                if (
                    start_offset > size
                    or (start_offset > 0 and saved_cursor.get("file_id") is None)
                    or (saved_cursor.get("file_id") is not None and not _rollout_cursor_matches(source, saved_cursor))
                    or _record_boundary(source, start_offset) != start_offset
                ):
                    return 2, {
                        "status": "gap", "gap": True, "blocked": True,
                        "gaps": [_rollout_gap("rollout_changed", rollout_path)],
                        "thread_id": args.thread, "correlation_id": correlation_id,
                    }
            else:
                requested_offset = size if args.offset < 0 else min(args.offset, size)
                start_offset = _record_boundary(source, requested_offset)
                if args.offset > size:
                    initial_gaps.append(_rollout_gap("offset_past_eof", rollout_path))
            if relocated or saved_cursor is None or saved_cursor.get("file_id") is None:
                state = {**(state or {}), "cursor": _source_cursor(source, rollout_path, start_offset)}
        if sys.platform == "win32":
            watch = watch_rollout_windows
        elif sys.platform.startswith("linux"):
            watch = watch_rollout_inotify
        elif hasattr(select, "kqueue"):
            watch = watch_rollout_kqueue
        else:
            return 2, {"status": "error", "error": f"No native file event backend on {sys.platform}."}
        result = watch(
            thread_id=args.thread,
            path=rollout_path,
            offset=start_offset,
            timeout_sec=args.timeout,
            sessions_dir=sessions_dir,
            correlation_id=correlation_id,
            resume_state=state,
            **({"on_ready": on_ready} if on_ready is not None else {}),
        )
    except (OSError, OverflowError, ValueError) as exc:
        return 2, {
            "status": "error",
            "thread_id": args.thread,
            "rollout_path": str(rollout_path),
            "error": str(exc),
        }

    if relocated:
        result["relocated"] = True
    result["start_offset"] = start_offset
    if initial_gaps:
        result["gap"] = True
        result["gaps"] = [*initial_gaps, *(g for g in result.get("gaps", []) if g not in initial_gaps)]
    return (0 if result.get("status") == "completed" else 1), result


def cmd_watch(args: argparse.Namespace) -> int:
    rc, result = _run_watch(args)
    _emit_json(result)
    return rc


def cmd_send(args: argparse.Namespace) -> int:
    args.tag = args.tag or uuid.uuid4().hex
    response = {
        "thread_id": args.thread,
        "correlation_id": args.tag,
        "queue": None,
        "enqueued": False,
        "queue_id": None,
        "resume_warning": None,
        "reply": None,
        "end_offset": None,
        "resume_state": None,
    }
    try:
        cmd = _prepare_queue(args)
    except (OSError, ValueError) as exc:
        _emit_json({**response, "status": "error", "error": str(exc)})
        return 2

    queue_result = None
    queue_rc = 1
    ready_parser = None

    def dispatch(parser: IncrementalParser, deadline: float | None, blocked: bool) -> bool:
        nonlocal queue_result, queue_rc, ready_parser
        ready_parser = parser
        if parser.target_seen:
            queue_result = {
                "status": "not_attempted",
                "enqueued": False,
                "error": "The tag is already in this rollout. Continue it with watch.",
            }
            return False
        if blocked:
            queue_result = {
                "status": "not_attempted",
                "enqueued": False,
                "error": "The rollout is blocked. Resolve the gap before sending.",
            }
            return False
        wait = args.queue_timeout
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                queue_result = {
                    "status": "not_attempted",
                    "enqueued": False,
                    "error": "The watcher deadline expired before the queue command started.",
                }
                return False
            wait = min(wait, remaining)
        queue_rc, queue_result = _run_queue(args, cmd, wait)
        return queue_result["enqueued"] is not False

    rc, watched = _run_watch(args, on_ready=dispatch)
    response.update(watched)
    response["correlation_id"] = args.tag
    response["queue"] = queue_result
    if queue_result is None:
        if watched.get("target_seen"):
            response.update(
                status="error", reply=None,
                error="The tag is already in this rollout. Inspect the original result with watch.",
            )
            rc = 1
    else:
        for field in ("enqueued", "queue_id", "resume_warning"):
            response[field] = queue_result.get(field)
        if queue_result["enqueued"] is False:
            response.update(status="error", error=queue_result.get("error"))
            rc = queue_rc or 1
        elif response["resume_state"] is None and response["status"] == "error" and ready_parser is not None:
            # If the native wait fails after dispatch, preserve the last parsed position.
            response["resume_state"] = ready_parser.resume_state()
            response["end_offset"] = ready_parser.offset
            response["rollout_path"] = str(ready_parser.path)
    _emit_json(response)
    return rc


def _finite_duration(value: str) -> float:
    duration = float(value)
    if not math.isfinite(duration) or duration < 0:
        raise argparse.ArgumentTypeError("duration must be finite and non-negative")
    return duration


def _tag_argument(value: str) -> str:
    if not _BRIDGE_TAG.fullmatch(value):
        raise argparse.ArgumentTypeError("tag must have 1–128 letters, digits, dots, underscores or hyphens")
    return value


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description="Bridge coding agents to local OpenAI Codex Desktop or CLI on Windows, macOS and Linux."
    )
    sub = ap.add_subparsers(dest="command", required=True)

    p_doctor = sub.add_parser("doctor", help="Find Codex and report queue, App Server and watcher capabilities")
    p_doctor.add_argument("--codex-bin", default=None)
    p_doctor.set_defaults(func=cmd_doctor)

    p_projects = sub.add_parser(
        "projects", help="List registered Codex Desktop projects and check workspace match"
    )
    p_projects.add_argument("--codex-home", default=str(default_codex_home()))
    p_projects.add_argument("--match", default=None, help="Workspace path to match against projects")
    p_projects.set_defaults(func=cmd_projects)

    p_open = sub.add_parser(
        "open-project", help="Create (if needed) and request Codex Desktop to open/register a project"
    )
    p_open.add_argument("--path", required=True, help="Target workspace directory path")
    p_open.add_argument("--git-init", action="store_true", help="Initialize git repo if missing")
    p_open.add_argument("--timeout", type=_finite_duration, default=20.0)
    p_open.add_argument("--verify-wait", type=_finite_duration, default=2.0)
    p_open.add_argument("--codex-home", default=str(default_codex_home()))
    p_open.add_argument("--codex-bin", default=None)
    p_open.set_defaults(func=cmd_open_project)

    p_new = sub.add_parser(
        "new", help="Start a new local Codex thread (under a project or as a Recent chat)"
    )
    p_new.add_argument("--cwd", default=None, help="Project path (omit for Recent projectless chat)")
    p_new.add_argument("--title", default=None, help="Concise thread title to set via thread/name/set")
    p_new.add_argument("--prompt", default=None)
    p_new.add_argument("--message-file", default=None)
    p_new.add_argument(
        "--sandbox",
        default="read-only",
        choices=["read-only", "workspace-write", "danger-full-access"],
    )
    p_new.add_argument("--model", default=None)
    p_new.add_argument(
        "--backend",
        default="auto",
        choices=["auto", "app-server", "exec"],
        help="Creation backend: auto prefers the short-lived stdio App Server and can fall back to exec",
    )
    p_new.add_argument("--timeout", type=_finite_duration, default=600.0)
    p_new.add_argument("--codex-home", default=str(default_codex_home()))
    p_new.add_argument("--sessions-dir", default=None)
    p_new.add_argument("--codex-bin", default=None)
    p_new.set_defaults(func=cmd_new)

    p_rename = sub.add_parser(
        "rename", help="Rename an existing local Codex thread via thread/name/set without taking a writer lock"
    )
    p_rename.add_argument("--thread", required=True, help="Target thread UUID")
    p_rename.add_argument("--title", required=True, help="Concise thread title (1-200 characters)")
    p_rename.add_argument("--timeout", type=_finite_duration, default=15.0)
    p_rename.add_argument("--codex-home", default=str(default_codex_home()))
    p_rename.add_argument("--codex-bin", default=None)
    p_rename.set_defaults(func=cmd_rename)

    p_sync = sub.add_parser(
        "sync", help="Read newly appended user/assistant messages with exact byte-cursor commits"
    )
    p_sync.add_argument("--thread", required=True)
    p_sync.add_argument("--offset", type=int)
    p_sync.add_argument("--path", default=None)
    sync_cursor = p_sync.add_mutually_exclusive_group()
    sync_cursor.add_argument("--cursor", help="Cursor JSON returned by find or sync")
    sync_cursor.add_argument("--cursor-file", help="UTF-8 file containing cursor JSON from find or sync")
    p_sync.add_argument("--codex-home", default=str(default_codex_home()))
    p_sync.add_argument("--sessions-dir", default=None)
    p_sync.add_argument("--max-messages", type=int, default=20)
    p_sync.set_defaults(func=cmd_sync)

    p_list = sub.add_parser("list", help="List recent local Codex threads")
    p_list.add_argument("--codex-home", default=str(default_codex_home()))
    p_list.add_argument("--sessions-dir", default=None)
    p_list.add_argument("--codex-bin", default=None)
    p_list.add_argument("--cwd", default=None, help="Filter threads by exact workspace path")
    p_list.add_argument("--include-subagents", action="store_true")
    p_list.add_argument("--limit", type=int, default=8)
    p_list.set_defaults(func=cmd_list)

    p_find = sub.add_parser("find", help="Find rollout history and a complete-line cursor")
    p_find.add_argument("--thread", required=True)
    p_find.add_argument("--codex-home", default=str(default_codex_home()))
    p_find.add_argument("--sessions-dir", default=None)
    p_find.add_argument("--codex-bin", default=None)
    p_find.set_defaults(func=cmd_find)

    p_queue = sub.add_parser("queue", help="Enqueue a message to a Codex thread")
    p_queue.add_argument("--thread", required=True)
    p_queue.add_argument("--message", default=None)
    p_queue.add_argument("--message-file", default=None)
    p_queue.add_argument("--tag", type=_tag_argument, default=None, help="Optional turn correlation id")
    p_queue.add_argument("--remote", default=None)
    p_queue.add_argument("--resume", action="store_true")
    p_queue.add_argument("--timeout", type=_finite_duration, default=30.0)
    p_queue.add_argument("--codex-home", default=str(default_codex_home()))
    p_queue.add_argument("--codex-bin", default=None)
    p_queue.set_defaults(func=cmd_queue)

    p_watch = sub.add_parser("watch", help="Watch rollout JSONL for turn completion")
    p_watch.add_argument("--thread", required=True)
    p_watch.add_argument("--codex-home", default=str(default_codex_home()))
    p_watch.add_argument("--sessions-dir", default=None)
    p_watch.add_argument("--path", default=None)
    p_watch.add_argument("--offset", type=int, default=-1)
    p_watch.add_argument("--tag", type=_tag_argument, default=None, help="Only resolve the turn associated with this tag")
    p_watch.add_argument("--timeout", type=_finite_duration, default=300.0)
    resume = p_watch.add_mutually_exclusive_group()
    resume.add_argument("--resume-state", help="JSON resume_state returned by a timed-out watch")
    resume.add_argument("--resume-state-file", help="UTF-8 file containing just the resume_state object")
    p_watch.set_defaults(func=cmd_watch)

    p_send = sub.add_parser("send", help="Arm the native watcher, enqueue once and await the tagged turn")
    p_send.add_argument("--thread", required=True)
    message = p_send.add_mutually_exclusive_group(required=True)
    message.add_argument("--message")
    message.add_argument("--message-file", help="UTF-8 prompt file")
    p_send.add_argument("--tag", type=_tag_argument, help="Unique correlation tag (generated when omitted)")
    p_send.add_argument("--path", help="Explicit rollout path for the thread")
    p_send.add_argument("--offset", type=int, default=-1, help="Start byte offset; default uses the last complete line")
    p_send.add_argument("--remote", help="Codex app-server endpoint")
    p_send.add_argument("--resume", action="store_true", help="Ask Codex to resume an unloaded thread")
    p_send.add_argument("--timeout", type=_finite_duration, default=150.0, help="Total watcher budget in seconds (default: 150; 0: unlimited)")
    p_send.add_argument("--queue-timeout", type=_finite_duration, default=30.0, help="Maximum queue command time in seconds (default: 30)")
    p_send.add_argument("--codex-home", default=str(default_codex_home()))
    p_send.add_argument("--sessions-dir")
    p_send.add_argument("--codex-bin")
    p_send.set_defaults(func=cmd_send, resume_state=None, resume_state_file=None)

    return ap


def main() -> int:
    _configure_stdio_utf8()
    parser = build_parser()
    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
