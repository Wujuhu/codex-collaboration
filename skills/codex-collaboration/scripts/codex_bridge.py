"""Cross-platform bridge between coding agents and local OpenAI Codex Desktop or CLI.

Subcommands:
  doctor        Discover native Codex and probe queue and app-server capabilities.
  projects      List registered Codex Desktop projects and check match against a workspace path.
  open-project  Create (if needed) and request Codex Desktop to open/register a workspace project.
  resolve-model Match a model and reasoning effort before starting or continuing a thread.
  new           Start a new local Codex thread (under a project or as a projectless Recent chat).
  rename        Rename a local Codex thread via official `thread/name/set` without acquiring its writer lock.
  status        Diagnose a single delivery/turn status without mutating Codex state or taking a writer lock.
  recover       Check one tagged delivery after a restart, optionally resume waiting without resending.
  history       Read recent turns and metadata for an existing thread by ID (with multi-shard fallback).
  recent        Find threads a host created or participated in using existing Codex records.
  pending       Find tagged requests without an observed completion, including visible queued requests.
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


AGENT_PREFIXES = {
    "antigravity": "AG", "claude-code": "CC", "pi": "Pi", "opencode": "OC", "codex": "Codex",
}
_AGENT_BY_CODE = {code.lower(): host for host, code in AGENT_PREFIXES.items()}
_AGENT_ID = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")


def _normalize_agent(agent: str) -> str:
    host = "-".join(agent.casefold().split())
    if not _AGENT_ID.fullmatch(host):
        raise ValueError("Use a 1-64 character agent ID with letters, digits, underscores or hyphens.")
    return _AGENT_BY_CODE.get(host, host)


def _agent_from_tag(tag: str | None) -> str | None:
    """Only interpret reserved prefixes. Ordinary legacy tags have no known sender."""
    if not tag or not _BRIDGE_TAG.fullmatch(tag):
        return None
    prefix, _, rest = tag.partition(".")
    if prefix == "agent":
        host, _, suffix = rest.partition(".")
        return _normalize_agent(host) if suffix and _AGENT_ID.fullmatch(host) else None
    return _AGENT_BY_CODE.get(prefix) if rest else None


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


def _project_names_by_root(projects: list[dict]) -> dict[str, str | None]:
    """A shared root cannot identify a project without an explicit assignment."""
    names: dict[str, str | None] = {}
    for project in projects:
        for root in {_norm_path(path) for path in project["root_paths"]}:
            names[root] = project["name"] if root not in names else None
    return names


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

    fallback_match: Path | None = None
    for cand in unique:
        queue, resume, remote = _queue_capabilities(cand)
        if queue and (not require_resume or resume) and (not require_remote or remote):
            if configured or _supports_app_server_stdio(cand):
                return cand
            if fallback_match is None:
                fallback_match = cand
    if fallback_match is not None:
        return fallback_match
    return None if verify_queue or require_resume or require_remote else unique[0]


def cmd_doctor(args: argparse.Namespace) -> int:
    exe = find_codex_exe(args.codex_bin)
    queue, resume, remote = _queue_capabilities(exe) if exe else (False, False, False)
    app_server_supported = _supports_app_server_stdio(exe) if exe else False
    missing_capabilities: list[str] = []
    if not queue:
        missing_capabilities.append("queue")
    if not resume:
        missing_capabilities.append("resume")
    if not remote:
        missing_capabilities.append("remote")
    if not app_server_supported:
        missing_capabilities.append("app_server_stdio")
    warning = None
    if exe is None:
        warning = "No codex executable found. Set --codex-bin or CODEX_BIN, or install Codex Desktop/CLI."
    elif missing_capabilities:
        warning = (
            f"Selected Codex binary ({exe}) lacks capabilities: {', '.join(missing_capabilities)}. "
            "Pass --codex-bin or set CODEX_BIN if another newer Codex binary is installed."
        )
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
            "missing_capabilities": missing_capabilities,
            "warning": warning,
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


def _extract_first_user_message(path: Path) -> str | None:
    try:
        with path.open("rb") as f:
            for raw in f:
                msg = _sync_message(raw)
                if msg and msg.get("role") == "user":
                    text = (msg.get("text") or "").strip()
                    if text:
                        return " ".join(text.split())
    except OSError:
        return None
    return None


def _extract_first_user_preview(path: Path) -> str | None:
    full = _extract_first_user_message(path)
    return full[:160] if full else None


def list_recent_threads(
    sessions_dir: Path,
    limit: int,
    include_subagents: bool = False,
    cwd_filter: str | None = None,
    codex_home: Path | None = None,
    search: str | None = None,
    skip: int = 0,
    return_has_more: bool = False,
    include_shards: bool = False,
):
    if limit <= 0 or not sessions_dir.exists():
        return ([], False) if return_has_more else []
    skip = max(0, skip)
    search_needle = " ".join(search.split()).casefold() if isinstance(search, str) and search.strip() else None

    files = [
        p for p in sessions_dir.rglob("rollout-*.jsonl*")
        if p.name.endswith((".jsonl", ".jsonl.zst")) and p.is_file()
    ]
    plain_names = {p for p in files if p.name.endswith(".jsonl")}
    index = _read_session_index(codex_home)
    state_data, state_status, _ = load_global_state(codex_home)
    project_by_id: dict[str, str] = {}
    root_to_project: dict[str, str | None] = {}
    thread_assignments: dict = {}
    projectless_ids: set[str] = set()

    if state_status == "ok" and state_data is not None:
        projects, _ = parse_codex_projects_from_state(state_data)
        project_by_id = {p["id"]: p["name"] for p in projects}
        root_to_project = _project_names_by_root(projects)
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
    plain_shards_by_thread: dict[str, list[Path]] = {}
    compressed_threads: set[str] = set()
    for _, item in ranked:
        if not item["compressed"]:
            plain_shards_by_thread.setdefault(item["thread_id"].casefold(), []).append(Path(item["rollout_path"]))
        elif include_shards:
            compressed_threads.add(item["thread_id"].casefold())
    for shard_list in plain_shards_by_thread.values():
        shard_list.sort(key=_rollout_selection_key)

    seen_ids: set[str] = set()
    matched: list[dict] = []
    for _, item in ranked:
        key = item["thread_id"].casefold()
        if key in seen_ids:
            continue
        seen_ids.add(key)
        if search_needle:
            haystack = " ".join(
                str(part)
                for part in (
                    item.get("title") or "",
                    item.get("project_name") or "",
                    item.get("cwd") or "",
                    item.get("thread_id") or "",
                )
            ).casefold()
            if search_needle not in haystack:
                first_msg = None
                for shard in plain_shards_by_thread.get(key, []):
                    first_msg = _extract_first_user_message(shard)
                    if first_msg:
                        break
                if not first_msg or search_needle not in first_msg.casefold():
                    continue
                item["preview"] = first_msg[:160]
        if include_shards:
            item["_shards"] = plain_shards_by_thread.get(key, [])
            item["_has_compressed"] = key in compressed_threads
        matched.append(item)
        if len(matched) > skip + limit:
            break
    has_more = len(matched) > skip + limit
    items = matched[skip : skip + limit]
    return (items, has_more) if return_has_more else items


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
    """Recognize only the exact first-line marker emitted by the bridge."""
    first, separator, body = text.partition("\n")
    first = first.removesuffix("\r")
    if first.startswith(BRIDGE_TAG_PREFIX) and first.endswith(BRIDGE_TAG_SUFFIX):
        tag = first[len(BRIDGE_TAG_PREFIX) : -len(BRIDGE_TAG_SUFFIX)]
        if _BRIDGE_TAG.fullmatch(tag):
            return body if separator else "", tag
    return text, None


def _tagged_message(message: str, agent: str | None, tag: str | None) -> tuple[str, str | None]:
    """Use one identical correlation ID on the wire and in the watcher."""
    body, embedded = _strip_bridge_tag(message)
    if agent is None:
        if tag and tag != embedded:
            message = f"{_format_bridge_tag(tag)}\n{message}"
        return message, tag

    host = _normalize_agent(agent)
    prefix = AGENT_PREFIXES.get(host, f"agent.{host}").lower()

    def qualify(value: str) -> str:
        owner = _agent_from_tag(value)
        if owner and owner != host:
            raise ValueError(f"Tag belongs to {owner}, not the selected agent {host}.")
        qualified = value if owner else f"{prefix}.{value}"
        if not _BRIDGE_TAG.fullmatch(qualified):
            raise ValueError("Tag exceeds 128 characters including its agent prefix.")
        return qualified

    tag = qualify(tag or embedded or uuid.uuid4().hex)
    if embedded and qualify(embedded) != tag:
        raise ValueError("The message already contains a different correlation tag.")
    return f"{_format_bridge_tag(tag)}\n{body}", tag


_TURN_STARTS = ("task_started", "turn_started", "turn/started")
_TURN_ENDS = ("task_complete", "turn_complete", "turn/completed", "turn_aborted", "turn_failed")


def _event_turn_id(payload: dict) -> str | None:
    turn = payload.get("turn")
    value = payload.get("turn_id") or payload.get("turnId") or (turn.get("id") if isinstance(turn, dict) else None)
    return value if isinstance(value, str) and value else None


def _event_user_text(event_type: str, payload: dict) -> str | None:
    kind = payload.get("type")
    if event_type == "response_item" and kind == "message" and payload.get("role") == "user":
        return extract_message_text(payload)
    if event_type == "event_msg" and kind == "user_message" and isinstance(payload.get("message"), str):
        return payload["message"]
    if event_type == "event_msg" and kind == "item_completed":
        item = payload.get("item")
        if isinstance(item, dict) and item.get("type") in ("UserMessage", "userMessage", "user_message"):
            return extract_message_text(item) or (item.get("text") if isinstance(item.get("text"), str) else None)
    return None


def _turn_fields(data: dict) -> dict:
    """Only observed settings belong in the footer. Both RPC and local rollouts can supply them."""
    sandbox = data.get("sandbox") or data.get("sandboxPolicy") or data.get("sandbox_policy")
    if isinstance(sandbox, dict):
        sandbox = sandbox.get("type")
    if isinstance(sandbox, str):
        sandbox = re.sub(r"([a-z])([A-Z])", r"\1-\2", sandbox).lower().replace("_", "-")
    fields = {
        "effective_model": data.get("model"),
        "effective_reasoning_effort": data.get("reasoningEffort") or data.get("reasoning_effort") or data.get("effort"),
        "effective_sandbox": sandbox,
        "effective_approval_policy": data.get("approvalPolicy") or data.get("approval_policy"),
    }
    observed = {key: value for key, value in fields.items() if isinstance(value, str) and value}
    duration = data.get("duration_ms", data.get("durationMs"))
    if type(duration) in (float, int) and duration >= 0:
        observed["duration_ms"] = duration
    return observed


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
        self.initial_path = path
        self.committed_offset = max(0, offset)
        self.initial_offset = self.committed_offset
        self.read_offset = self.committed_offset
        self.buffer = b""
        self.correlation_id = correlation_id
        self.active_turn_id: str | None = state.get("active_turn_id")
        self.target_turn_id: str | None = state.get("target_turn_id")
        self.target_queue_id: str | None = state.get("target_queue_id")
        self.context_turn_id: str | None = state.get("context_turn_id")
        saved_fields = state.get("turn_fields")
        self.turn_fields = {
            k: v for k, v in saved_fields.items() if k in (
                "effective_model", "effective_reasoning_effort", "effective_sandbox", "effective_approval_policy"
            ) and isinstance(v, str)
        } if isinstance(saved_fields, dict) else {}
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
            "target_queue_id": self.target_queue_id,
            "context_turn_id": self.context_turn_id,
            "turn_fields": self.turn_fields,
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
        turn_id = _event_turn_id(payload)

        if turn_id and event_type == "event_msg" and kind in _TURN_STARTS:
            self.active_turn_id = turn_id
        elif turn_id and event_type == "turn_context":
            if self.active_turn_id is None:
                self.active_turn_id = turn_id
            if self.target_turn_id is None or self.target_turn_id == turn_id:
                self.context_turn_id = turn_id
                self.turn_fields = _turn_fields(payload)

        user_text = _event_user_text(event_type, payload)
        if user_text and self.correlation_id:
            _, tag = _strip_bridge_tag(user_text)
            if tag == self.correlation_id:
                # Canonical user items carry the turn ID. Legacy text relies on an
                # observed start/context. The tag alone does not establish a turn.
                candidate = turn_id or self.active_turn_id
                if self.target_seen and candidate and candidate != self.target_turn_id:
                    return {
                        "status": "ambiguous", "thread_id": self.thread_id,
                        "correlation_id": tag, "target_seen": True,
                        "error": "Multiple turns share the same marker. Check the thread history.",
                    }
                if candidate:
                    self.target_turn_id = candidate
                    receipt = payload.get("queue_id") or payload.get("queueId")
                    if isinstance(receipt, str) and receipt:
                        self.target_queue_id = receipt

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

        if kind not in _TURN_ENDS:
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
            **({"queue_id": self.target_queue_id} if self.target_queue_id else {}),
            "correlation_id": self.correlation_id,
            "target_seen": self.target_seen,
            "skipped_unrelated_turns": self.skipped_unrelated_turns,
            "reply": payload.get("last_agent_message") or self.last_final_answer,
            "error": error or payload.get("message") or payload.get("reason"),
            "diagnostics": self.diagnostics,
            **(self.turn_fields if turn_id and self.context_turn_id == turn_id else {}),
            **(_turn_fields(payload) if turn_id else {}),
            **(_turn_fields(turn) if turn_id and turn.get("id") == turn_id else {}),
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
                    self.context_turn_id = None
                    self.turn_fields = {}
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
                "auto_select": False,
                "match_count": 0,
                "suggested_name": Path(match_clean).name if match_clean else None,
                "projects": [],
            }
        )
        return 2

    projects, labels = parse_codex_projects_from_state(state_data)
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
        enriched.append(entry)

    matches = [entry for entry in enriched if entry["matched"]]
    matched_project = matches[0] if len(matches) == 1 else None
    suggested_name = Path(match_clean).name if match_clean and not matches else None

    _emit_json(
        {
            "status": "ok",
            "state_status": "ok",
            "codex_home": str(codex_home),
            "match_path": match_clean,
            "matched_project": matched_project,
            "match_count": len(matches),
            "auto_select": matched_project is not None,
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


def _new_thread_details(
    sessions_dir: Path, codex_home: Path, thread_id: str | None,
    turn_id: str | None = None, rollout_hint: str | None = None,
) -> dict:
    state, _, _ = load_global_state(codex_home) if thread_id else (None, None, None)
    membership, project_id = (
        _project_membership(thread_id, *_project_thread_state(state))
        if thread_id and state is not None else ("unknown", None)
    )
    project_name = None
    if project_id and state:
        projects, _ = parse_codex_projects_from_state(state)
        project_name = next((p["name"] for p in projects if p["id"] == project_id), None)
    # Desktop may already have appended a follow-up while the server shut down.
    # Without a confirmed first-turn boundary, replay from the earliest readable shard.
    hint = Path(rollout_hint) if rollout_hint and Path(rollout_hint).is_absolute() else None
    info = (
        _inspect_last_turn_state(sessions_dir, thread_id, hint, details_for_turn=turn_id)
        if thread_id and turn_id else {}
    )
    cursor = info.get("turn_cursor")
    rollout = Path(cursor["path"]) if cursor else None
    if thread_id and not cursor:
        shards = _all_plain_rollouts_for_thread(sessions_dir, thread_id)
        rollout = shards[0] if shards else find_rollout_for_thread(sessions_dir, thread_id)
        if not rollout and hint and _validate_rollout_thread(hint, thread_id)[0]:
            rollout = hint
        if rollout:
            cursor = _make_rollout_cursor(rollout, 0)
    return {
        **info.get("turn_details", {}),
        "queue_likely_paused": info.get("queue_likely_paused"),
        "thread_id": thread_id,
        "rollout_path": str(rollout) if rollout else None,
        "resumable": rollout is not None and rollout.is_file(),
        "end_offset": cursor["offset"] if cursor else 0,
        "cursor": cursor,
        "project_membership": membership,
        "project_id": project_id,
        "project_name": project_name,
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


def _parse_strict_rpc_result(msg: dict, method: str) -> dict:
    has_result = "result" in msg
    has_error = "error" in msg
    if has_result and has_error:
        raise ValueError(f"{method} returned malformed JSON-RPC response containing both result and error")
    if has_error:
        if msg["error"] is None:
            raise ValueError(f"{method} returned malformed JSON-RPC error: null")
        raise _AppServerRpcError(method, msg["error"])
    if not has_result or not isinstance(msg["result"], dict):
        raise ValueError(f"{method} returned no valid JSON-RPC result")
    return msg["result"]


MAX_THREAD_TITLE_LENGTH = 200
_REASONING_EFFORT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_INIT_ONLY_PROMPT = "Session initialized for follow-up collaboration. Reply with OK only."


def _normalize_thread_title(raw: str) -> str:
    cleaned = " ".join(raw.split())
    if not cleaned:
        raise ValueError("Thread title must not be empty.")
    if len(cleaned) > MAX_THREAD_TITLE_LENGTH:
        raise ValueError(f"Thread title exceeds {MAX_THREAD_TITLE_LENGTH} characters.")
    return cleaned


def _new_thread_title(raw: str, agent: str | None, prefix: str | None, no_prefix: bool) -> str:
    title = _normalize_thread_title(raw)
    if no_prefix:
        return title
    host = _normalize_agent(agent) if agent is not None else None
    if prefix is None:
        label = AGENT_PREFIXES.get(host)
        if not label:
            return title
    else:
        label = prefix.strip()
        if label.startswith("[") and label.endswith("]"):
            label = label[1:-1].strip()
        if not label or not label.isprintable() or "[" in label or "]" in label:
            raise ValueError("Use a nonempty, single-line prefix like CC or [Claude].")
    if title.casefold().startswith(f"[{label}]".casefold()):
        return title
    return _normalize_thread_title(f"[{label}] {title}")


def _normalize_reasoning_effort(raw: str) -> str:
    cleaned = raw.strip()
    if not cleaned or not _REASONING_EFFORT_RE.fullmatch(cleaned):
        raise ValueError(
            "Reasoning effort must be 1-64 safe identifier characters (e.g. low, medium, high, xhigh, max, ultra)."
        )
    return cleaned


def _thread_settings(result: dict) -> dict:
    """Codex versions may report settings on the response, the thread, or both."""
    thread = result.get("thread")
    return {**(_turn_fields(thread) if isinstance(thread, dict) else {}), **_turn_fields(result)}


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
    effort: str | None = None,
    init_only: bool = False,
) -> tuple[int, dict]:
    env = os.environ.copy()
    env["CODEX_HOME"] = str(codex_home)
    base = {
        "backend": "app-server",
        "mode": mode,
        "cwd": str(work_dir),
        "codex_exe": str(codex_exe),
        "init_only": init_only,
        "requested_model": model,
        "requested_effort": effort,
    }
    deadline = time.monotonic() + timeout_sec if timeout_sec > 0 else None
    app_server_cmd = [str(codex_exe), "app-server"]
    if effort:
        app_server_cmd.extend(["-c", f'model_reasoning_effort="{effort}"'])
    app_server_cmd.extend(["--listen", "stdio://"])
    try:
        proc = subprocess.Popen(
            app_server_cmd,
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
    observed = {}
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
    title_attempted = False
    title_error: str | None = None
    turn_error: str | None = None

    def _try_apply_title(until: float | None) -> None:
        nonlocal title_applied, title_attempted, title_error
        if not title or not thread_id or title_attempted or title_applied is not None:
            return
        if proc.poll() is not None or stream_closed:
            return
        has_rollout = bool(rollout_hint and Path(rollout_hint).is_file()) or (
            find_rollout_for_thread(sessions_dir, thread_id) is not None
        )
        if not has_rollout and terminal != "completed":
            return
        title_attempted = True
        try:
            _request(6, "thread/name/set", {"threadId": thread_id, "name": title}, until)
            title_applied = True
        except _AppServerRpcError as exc:
            title_applied = False
            title_error = str(exc)
            diagnostics.append(title_error)
        except (TimeoutError, EOFError, ValueError) as exc:
            title_applied = None
            title_error = str(exc)
            diagnostics.append(title_error)
        except (OSError, RuntimeError) as exc:
            title_applied = None
            title_error = str(exc)
            diagnostics.append(title_error)

    def _agent_reply(item: object) -> str | None:
        if isinstance(item, dict) and item.get("type") in ("agentMessage", "agent_message"):
            text = item.get("text")
            if isinstance(text, str) and text.strip():
                return text
        return None

    def _record_notification(msg: dict) -> None:
        nonlocal last_agent_message, terminal, turn_error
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
                msg_text = error["message"][:2048]
                diagnostics.append(msg_text)
                turn_error = msg_text
        elif isinstance(turn, dict):
            status = turn.get("status")
            if status not in ("completed", "failed", "interrupted", "aborted"):
                raise ValueError(f"Unexpected terminal App Server status: {status!r}")
            terminal = status
            observed.update(_turn_fields(turn))
            items = turn.get("items")
            if isinstance(items, list):
                for item in reversed(items):
                    reply = _agent_reply(item)
                    if reply is not None:
                        last_agent_message = reply
                        break
            error = turn.get("error")
            if isinstance(error, dict) and isinstance(error.get("message"), str):
                msg_text = error["message"][:2048]
                diagnostics.append(msg_text)
                turn_error = msg_text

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
                return _parse_strict_rpc_result(msg, method)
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
        result = _request(2, "thread/start", start_params, deadline)
        _remember_thread(result)
        # Thread defaults can reject an incompatible request, but do not describe the turn.
        thread_model = _thread_settings(result).get("effective_model")
        if model and thread_model and thread_model.casefold() != model.casefold():
            raise ValueError(f"Codex selected {thread_model} instead of {model}. No prompt was sent.")
        turn_params: dict = {
            "threadId": thread_id,
            "input": [{"type": "text", "text": prompt}],
        }
        if effort:
            turn_params["effort"] = effort
        turn_started = time.monotonic()
        result = _request(3, "turn/start", turn_params, deadline)
        turn = result.get("turn")
        turn_id = turn.get("id") if isinstance(turn, dict) else None
        if not isinstance(turn_id, str) or not turn_id:
            raise ValueError("turn/start returned no valid turn ID")
        observed.update(_turn_fields(turn))
        for msg in early_notifications:
            _record_notification(msg)
        early_notifications.clear()
        while terminal is None:
            _accept_notification(_receive(deadline), deadline)
        if "duration_ms" not in observed:
            observed["elapsed_ms"] = round((time.monotonic() - turn_started) * 1000)
        if title and thread_id and terminal == "completed":
            now = time.monotonic()
            name_until = now + 5.0 if deadline is None else max(min(deadline, now + 3.0), now + 2.0)
            _try_apply_title(name_until)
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
            if title and not title_attempted and title_applied is None:
                _try_apply_title(time.monotonic() + 1.5)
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
    details = _new_thread_details(sessions_dir, codex_home, thread_id, turn_id, rollout_hint)
    queue_likely_paused = bool(
        terminal in ("interrupted", "aborted")
        or interrupt_status in ("requested", "timeout", "unconfirmed")
        or details["queue_likely_paused"]
    )

    warnings = []
    if thread_id and not details["resumable"]:
        warnings.append("Thread created but its plain-text rollout was not verified.")
    if thread_id and lock_released is not True:
        warnings.append("Writer lock release could not be verified. A remaining pathname may be stale.")
    if unsubscribe_status not in ("unsubscribed", "notSubscribed", "notLoaded", "not_attempted"):
        warnings.append(f"App Server unsubscribe status: {unsubscribe_status}.")
    if queue_likely_paused:
        warnings.append(
            "The previous turn was interrupted. The queue may be paused. Check Codex App for a Continue option."
        )
    if title and title_applied is False:
        warnings.append(f"Thread title could not be applied: {title_error or 'unknown error'}.")
    elif title and thread_id and title_applied is None and title_error:
        warnings.append(f"Thread title confirmation was not received: {title_error}.")
    stderr_text = bytes(stderr_tail).decode("utf-8", errors="replace")
    error = protocol_error
    if timed_out:
        status = "timeout"
        error = f"Codex App Server timed out after {timeout_sec}s"
    elif error is not None or not process_exited or proc.returncode != 0 or terminal not in (None, "completed"):
        status = "error"
        if not error:
            non_title_diags = [d for d in diagnostics if d != title_error]
            error = (turn_error or (non_title_diags[-1] if non_title_diags else None) or stderr_text.strip()) or (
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
        "turn_id": turn_id,
        **observed,
        "queue_likely_paused": queue_likely_paused,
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
            title = _new_thread_title(args.title, args.agent, args.prefix, args.no_prefix)
        except ValueError as exc:
            _emit_json({"status": "error", "error": str(exc)})
            return 2

    effort: str | None = None
    if getattr(args, "effort", None) is not None:
        try:
            effort = _normalize_reasoning_effort(args.effort)
        except ValueError as exc:
            _emit_json({"status": "error", "error": str(exc)})
            return 2

    init_only = bool(getattr(args, "init_only", False))
    if init_only and (args.message_file is not None or args.prompt is not None):
        _emit_json({"status": "error", "error": "--init-only cannot be combined with --prompt or --message-file."})
        return 2
    if init_only:
        prompt = _INIT_ONLY_PROMPT
    elif args.message_file:
        try:
            prompt = Path(_expand_and_clean_path(args.message_file)).read_text(encoding="utf-8-sig")
        except (OSError, UnicodeDecodeError) as exc:
            _emit_json({"status": "error", "error": f"Failed to read message file: {exc}"})
            return 2
    elif args.prompt is not None:
        prompt = args.prompt
    else:
        _emit_json({"status": "error", "error": "Provide --prompt, --message-file, or --init-only."})
        return 2

    try:
        prompt, tag = _tagged_message(prompt, args.agent, args.tag)
    except ValueError as exc:
        _emit_json({"status": "error", "error": str(exc)})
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
    fallback_fields = {"correlation_id": tag} if tag else {}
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
                effort=effort,
                init_only=init_only,
            )
            fallback_eligible = payload.pop("_fallback_eligible", False)
            if backend_choice != "auto" or not fallback_eligible:
                _emit_json({**payload, **fallback_fields})
                return rc
            fallback_fields["backend_fallback_reason"] = payload["error"]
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
            fallback_fields["backend_fallback_reason"] = "Codex App Server stdio is unavailable."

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
    if effort:
        cmd.extend(["-c", f'model_reasoning_effort="{effort}"'])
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
                "init_only": init_only,
                "requested_model": args.model,
                "requested_effort": effort,
                **_new_thread_details(sessions_dir, codex_home, tid),
                "turn_completed": terminal == "completed",
                "queue_likely_paused": terminal in ("interrupted", "aborted") or True,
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
            "init_only": init_only,
            "requested_model": args.model,
            "requested_effort": effort,
            **details,
            "turn_completed": terminal == "completed",
            "queue_likely_paused": terminal in ("interrupted", "aborted"),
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
            if type(msg.get("id")) is not int or msg["id"] != request_id:
                continue
            return _parse_strict_rpc_result(msg, method)

    renamed: bool | None = False
    rename_sent = False
    timed_out = False
    uncertain_after_send = False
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
        rename_sent = True
        _request(2, "thread/name/set", {"threadId": thread_id, "name": title}, deadline)
        renamed = True
    except TimeoutError:
        timed_out = True
        renamed = None if rename_sent else False
    except _AppServerRpcError as exc:
        error = str(exc)
        renamed = False
    except (EOFError, ValueError) as exc:
        error = str(exc)
        if rename_sent:
            uncertain_after_send = True
            renamed = None
        else:
            renamed = False
    except (OSError, RuntimeError) as exc:
        error = str(exc)
        if rename_sent:
            uncertain_after_send = True
            renamed = None
        else:
            renamed = False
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
            "renamed": renamed,
            "process_exited": process_exited,
            "error": f"Codex App Server timed out after {timeout_sec}s while renaming thread.",
            "stderr_tail": stderr_text[-1000:],
            "returncode": proc.returncode,
        }
    if uncertain_after_send:
        return 1, {
            **base,
            "status": "uncertain",
            "renamed": None,
            "process_exited": process_exited,
            "error": error or "Codex App Server did not confirm thread/name/set.",
            "stderr_tail": stderr_text[-1000:],
            "returncode": proc.returncode,
        }
    if error is not None or renamed is not True:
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


def _duplicate_user_input(state: dict, payload: dict, text: str) -> bool:
    """Pair different representations one-to-one within a turn. A turn can have many inputs."""
    item = payload.get("item")
    item = item if isinstance(item, dict) else {}
    message_id = (item.get("id") or payload.get("item_id") or payload.get("itemId")
                  or payload.get("message_id") or payload.get("messageId") or payload.get("id"))
    kind = payload["type"]
    copies = state.setdefault("copies", deque(maxlen=16))
    for previous in copies:
        if previous["text"] != text:
            continue
        if message_id and previous["id"]:
            if message_id != previous["id"]:
                continue
        elif kind in previous["kinds"]:
            continue
        previous["id"] = previous["id"] or message_id
        previous["kinds"].add(kind)
        return True
    copies.append({"text": text, "id": message_id, "kinds": {kind}})
    return False


def _sync_message(raw_line: bytes, input_state: dict | None = None) -> dict | None:
    try:
        event = json.loads(raw_line.decode("utf-8", errors="replace"))
    except (ValueError, RecursionError):
        return None
    payload = event.get("payload") if isinstance(event, dict) else None
    if not isinstance(payload, dict):
        return None
    event_type = event.get("type")
    kind = payload.get("type")
    turn_id = _event_turn_id(payload)
    if input_state is not None:
        active = input_state.get("turn_id")
        if event_type == "event_msg" and kind in _TURN_ENDS:
            if not active or not turn_id or turn_id == active:
                input_state.clear()
            return None
        # A sync may start mid-turn, before the first copy carrying an explicit turn ID.
        if (event_type == "event_msg" and kind in _TURN_STARTS) or (active and turn_id and active != turn_id):
            input_state.clear()
        if turn_id:
            input_state["turn_id"] = turn_id
        else:
            turn_id = input_state.get("turn_id")
    text = _event_user_text(event_type, payload)
    if text and text.strip() and not _is_system_wrapper_user_text(text):
        if input_state is not None and _duplicate_user_input(input_state, payload, text):
            return None
        cleaned, tag = _strip_bridge_tag(text)
        return {
            "role": "user",
            "origin": "bridge" if tag else "desktop_or_human",
            **({"turn_id": turn_id} if turn_id else {}),
            "agent": _agent_from_tag(tag),
            "correlation_id": tag,
            "text": cleaned.strip(),
            "timestamp": event.get("timestamp"),
        }
    if (event_type == "response_item" and kind == "message" and payload.get("role") == "assistant"
            and payload.get("phase") in (None, "final_answer")):
        text = extract_message_text(payload)
        if not text or not text.strip():
            return None
        return {
            "role": "assistant",
            "origin": "codex",
            **({"turn_id": turn_id} if turn_id else {}),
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
    input_state: dict | None = None,
) -> tuple[int, bool, bool, bool, dict | None, str | None]:
    if input_state is None:
        input_state = {}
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
                message = _sync_message(line, input_state)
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
    input_state = {}

    while True:
        cur_offset, has_more, truncated, partial, cur_cursor, read_error = _sync_single_file(
            cur_path, cur_offset, args.max_messages, messages, thread_id=args.thread, cursor=cur_cursor,
            input_state=input_state,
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


def _call_app_server_readonly(
    codex_exe: Path,
    codex_home: Path,
    calls: list[tuple[str, dict]],
    timeout_sec: float = 10.0,
    *,
    experimental_api: bool = False,
    cwd: Path | None = None,
    result_keys: list[str] | None = None,
) -> dict[str, dict | None]:
    """Run short-lived read-only JSON-RPC queries without thread/resume or writer locks."""
    keys = result_keys if result_keys is not None else [method for method, _ in calls]
    results: dict[str, dict | None] = dict.fromkeys(keys)
    if not calls or not _supports_app_server_stdio(codex_exe):
        return results
    env = os.environ.copy()
    env["CODEX_HOME"] = str(codex_home)
    deadline = time.monotonic() + timeout_sec if timeout_sec > 0 else None
    try:
        proc = subprocess.Popen(
            [str(codex_exe), "app-server", "--listen", "stdio://"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            cwd=str(cwd) if cwd else None,
        )
    except OSError:
        return results

    incoming = queue_mod.Queue(maxsize=64)
    outgoing = queue_mod.Queue()
    stop_reading = threading.Event()

    def _close_pipe(pipe) -> None:
        if pipe is not None:
            try:
                pipe.close()
            except (OSError, ValueError, AttributeError):
                pass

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
                    while not stop_reading.is_set():
                        try:
                            incoming.put(msg, timeout=0.1)
                            break
                        except queue_mod.Full:
                            continue
        except (OSError, ValueError):
            pass
        finally:
            _close_pipe(proc.stdout)
            try:
                incoming.put(None, timeout=0.1)
            except queue_mod.Full:
                pass

    def _drain_stderr() -> None:
        try:
            for _ in iter(lambda: proc.stderr.read(4096), b""):
                pass
        except (OSError, ValueError):
            pass
        finally:
            _close_pipe(proc.stderr)

    def _write_stdin() -> None:
        try:
            while True:
                req = outgoing.get()
                if req is None:
                    break
                data, sent = req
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
        raise TimeoutError("deadline expired")

    def _send(payload: dict, until: float | None) -> None:
        sent = queue_mod.Queue(maxsize=1)
        outgoing.put(((json.dumps(payload, ensure_ascii=True) + "\n").encode("utf-8"), sent))
        fail = _get(sent, until)
        if fail is not None:
            raise RuntimeError(str(fail))

    def _req(req_id: int, method: str, params: dict, until: float | None) -> dict:
        _send({"id": req_id, "method": method, "params": params}, until)
        while True:
            msg = _get(incoming, until)
            if msg is None:
                raise EOFError("stdout closed")
            if "method" in msg:
                if "id" in msg:
                    _send({"id": msg["id"], "error": {"code": -32601, "message": "unsupported"}}, until)
                continue
            if type(msg.get("id")) is not int or msg["id"] != req_id:
                continue
            return _parse_strict_rpc_result(msg, method)

    workers = [
        threading.Thread(target=fn, daemon=True)
        for fn in (_read_stdout, _drain_stderr, _write_stdin)
    ]
    started = []
    try:
        for w in workers:
            w.start()
            started.append(w)
        init_params: dict = {
            "clientInfo": {"name": "codex-bridge", "title": "Codex Bridge", "version": "1.0.0"},
        }
        if experimental_api:
            init_params["capabilities"] = {"experimentalApi": True}
        _req(1, "initialize", init_params, deadline)
        _send({"method": "initialized", "params": {}}, deadline)
        next_id = 2
        for key, (method, params) in zip(keys, calls):
            try:
                results[key] = _req(next_id, method, params, deadline)
            except (_AppServerRpcError, ValueError):
                results[key] = None
            next_id += 1
    except (TimeoutError, EOFError, OSError, RuntimeError, ValueError):
        pass
    finally:
        if workers[-1] in started:
            outgoing.put(None)
        else:
            _close_pipe(proc.stdin)
        for action, wait in ((None, 0.8), (proc.terminate, 0.5), (proc.kill, 0.8)):
            if action and proc.poll() is not None:
                break
            try:
                if action:
                    action()
                proc.wait(timeout=wait)
                break
            except (subprocess.TimeoutExpired, OSError):
                continue
        stop_reading.set()
        for w in started:
            w.join(0.2)
    return results


def _read_model_catalog(exe: Path, home: Path, cwd: Path, page: dict | None) -> dict[str, dict] | None:
    """A partial catalog could turn an ambiguous version into a false unique match."""
    catalog: dict[str, dict] = {}
    seen: set[str] = set()
    while page and isinstance(page.get("data"), list):
        for item in page["data"]:
            if not isinstance(item, dict) or not isinstance(item.get("model"), str) or not item["model"]:
                return None
            if not item.get("hidden"):
                catalog[item["model"]] = item
        cursor = page.get("nextCursor")
        if not cursor:
            return catalog
        if not isinstance(cursor, str) or cursor in seen or len(seen) >= 20:
            return None
        seen.add(cursor)
        calls = [("model/list", {"cursor": cursor, "includeHidden": False})]
        page = _call_app_server_readonly(exe, home, calls, cwd=cwd).get("model/list")
    return None


def _model_matches(query: str, catalog: dict[str, dict]) -> list[str]:
    """Prefer an exact slug, then a normalized name, then a complete GPT version."""
    exact = [slug for slug in catalog if slug.casefold() == query]
    if exact:
        return exact

    def compact(name: object) -> str:
        return re.sub(r"[\s_-]+", "", name.casefold()) if isinstance(name, str) else ""

    key = compact(query)
    if key[:1].isdigit():
        key = "gpt" + key
    matches = [
        slug for slug, item in catalog.items()
        if key and key in (compact(slug), compact(item.get("displayName")))
    ]
    if matches or not re.fullmatch(r"gpt\d+(?:\.\d+)*", key):
        return matches
    # A version alone can name a family. Never treat 6.20 as a variant of 6.2.
    return [slug for slug in catalog if re.fullmatch(re.escape(key) + r"[a-z].*", compact(slug))]


def _resolve_model(
    query: str, effort: str | None, catalog: dict[str, dict], config: dict,
    current_model: str | None = None,
) -> dict:
    query = query.strip().casefold()
    default = config.get("model") or next((s for s, m in catalog.items() if m.get("isDefault")), None)
    generic = query in ("gpt", "codex")
    if generic and current_model and (query == "codex" or current_model.casefold().startswith("gpt-")):
        if current_model not in catalog:
            return {"status": "unknown", "model": current_model,
                    "error": "Thread model is missing from the visible catalog."}
        choices = [current_model]
    elif generic:
        choices = [s for s in catalog if query == "codex" or s.casefold().startswith("gpt-")]
        if default in choices:
            choices = [default]
        elif query == "codex":
            choices = []
    else:
        choices = _model_matches(query, catalog)
    if not choices:
        return {"status": "not_found", "candidates": list(catalog)}
    if len(choices) != 1:
        return {"status": "ambiguous", "candidates": choices}

    slug = choices[0]
    model = catalog[slug]
    levels = model.get("supportedReasoningEfforts")
    supported = [
        level["reasoningEffort"] for level in levels
        if isinstance(level, dict) and isinstance(level.get("reasoningEffort"), str)
    ] if isinstance(levels, list) else []
    recommended = model.get("defaultReasoningEffort")
    inherited = config.get("model_reasoning_effort")
    new_args = [] if generic and slug == default and not current_model else ["--model", slug]
    result = {"status": "ok", "model": slug, "new_args": new_args}
    if effort is not None:
        effort = effort.strip().casefold()
        if current_model == slug and not supported:
            return {"status": "unknown", "model": slug, "error": "Could not verify supported effort levels."}
        if effort not in supported:
            return {"status": "unsupported_effort", "model": slug, "supported_efforts": supported}
        new_args.extend(["--effort", effort])
    elif inherited and supported and inherited not in supported:
        if recommended not in supported:
            return {"status": "unsupported_effort", "model": slug, "supported_efforts": supported}
        effort = recommended
        new_args.extend(["--effort", effort])
        result["warning"] = f"{slug} does not support inherited effort {inherited}. Using {effort} for new threads."
    else:
        effort = inherited or recommended
    result["effort"] = effort
    return result


def cmd_resolve_model(args: argparse.Namespace) -> int:
    home = Path(_expand_and_clean_path(args.codex_home))
    cwd = Path(_expand_and_clean_path(args.cwd)) if args.cwd else _pick_projectless_cwd(home)
    exe = find_codex_exe(args.codex_bin)
    if not exe:
        _emit_json({"status": "unavailable", "error": "No local Codex executable found."})
        return 2
    thread = {}
    provider = None
    if args.thread:
        lookup = [("thread/read", {"threadId": args.thread, "includeTurns": False})]
        response = _call_app_server_readonly(exe, home, lookup, cwd=cwd).get("thread/read") or {}
        meta = response.get("thread", response)
        if _meta_matches_thread(meta, args.thread):
            thread = response
            provider = meta.get("modelProvider") or response.get("modelProvider")
            path = meta.get("cwd") or response.get("cwd")
            if isinstance(path, str) and Path(path).is_absolute():
                cwd = Path(path)
    calls = [
        ("config/read", {"cwd": str(cwd), "includeLayers": False}),
        ("model/list", {"includeHidden": False}),
    ]
    rpc = _call_app_server_readonly(exe, home, calls, cwd=cwd)
    config = (rpc.get("config/read") or {}).get("config")
    catalog = _read_model_catalog(exe, home, cwd, rpc.get("model/list"))
    if not isinstance(config, dict) or catalog is None:
        _emit_json({"status": "unavailable", "error": "Could not read Codex configuration and the complete model list."})
        return 2

    observed = _thread_settings(thread)
    current = observed.get("effective_model")
    current_effort = observed.get("effective_reasoning_effort")
    configured_provider = config.get("model_provider") or config.get("modelProvider")
    if provider and configured_provider and provider != configured_provider:
        result = {"status": "unknown", "error": "The thread and project use different model providers."}
    elif args.thread and args.model.strip().casefold() == "codex" and not current:
        result = {"status": "unknown", "error": "Could not verify the current thread model."}
    else:
        result = _resolve_model(args.model, args.effort, catalog, config, current)
    if args.thread and result["status"] == "unknown":
        result.update(action="unknown", thread_model=current, thread_effort=current_effort)
    elif args.thread and result["status"] == "ok":
        # Queued messages use the thread settings. Only compare effort when explicitly requested.
        if not current:
            action = "unknown"
        elif current != result["model"]:
            action = "switch"
        elif args.effort and not current_effort:
            action = "unknown"
        elif args.effort and current_effort != result["effort"]:
            action = "switch"
        else:
            action = "reuse"
            result["effort"] = current_effort
            result.pop("warning", None)
        result.update(action=action, thread_model=current, thread_effort=current_effort)
    _emit_json(result)
    return 0 if result["status"] == "ok" else 2


def _thread_metadata_summary(codex_home: Path, thread_id: str, cwd: str | None = None) -> dict:
    index = _read_session_index(codex_home)
    entry = index.get(thread_id.casefold(), {})
    title = entry.get("thread_name")
    title = title.strip() or None if isinstance(title, str) else None
    updated_at = entry.get("updated_at") if isinstance(entry.get("updated_at"), str) else None

    state_data, state_status, _ = load_global_state(codex_home)
    proj_name = None
    proj_id = None
    membership = "unknown"
    if state_status == "ok" and state_data is not None:
        projects, _ = parse_codex_projects_from_state(state_data)
        tpa, pl = _project_thread_state(state_data)
        membership, proj_id = _project_membership(thread_id, tpa, pl)
        if membership == "project":
            proj_name = next((p["name"] for p in projects if p["id"] == proj_id), None)
        elif cwd and thread_id not in tpa and thread_id not in pl:
            proj_name = _project_names_by_root(projects).get(_norm_path(cwd))
    return {
        "title": title,
        "updated_at": updated_at,
        "project_name": proj_name,
        "project_id": proj_id,
        "project_membership": membership,
    }


def _turn_sort_key(turn: dict) -> tuple[int, str] | None:
    for field in ("createdAt", "created_at", "timestamp", "startedAt", "started_at"):
        val = turn.get(field)
        if isinstance(val, (int, float)):
            return (0, f"{val:020.6f}")
        if isinstance(val, str) and val.strip():
            return (1, val.strip())
    tid = turn.get("id")
    if isinstance(tid, str) and tid.strip():
        return (2, tid.strip())
    return None


def _normalize_turns_chronological(turns: list[dict], *, default_descending: bool = False) -> list[dict]:
    valid = [t for t in turns if isinstance(t, dict)]
    if len(valid) < 2:
        return valid
    first_key = _turn_sort_key(valid[0])
    last_key = _turn_sort_key(valid[-1])
    if first_key is not None and last_key is not None and first_key[0] == last_key[0]:
        if first_key[1] > last_key[1]:
            return list(reversed(valid))
        if first_key[1] < last_key[1]:
            return valid
    return list(reversed(valid)) if default_descending else valid


def _extract_app_server_turns_messages(
    turns_payload: dict | list | None,
    *,
    default_descending: bool = False,
) -> list[dict]:
    if isinstance(turns_payload, list):
        turns = turns_payload
    elif isinstance(turns_payload, dict):
        turns = turns_payload.get("turns") or turns_payload.get("data") or []
    else:
        return []
    if not isinstance(turns, list):
        return []
    ordered_turns = _normalize_turns_chronological(turns, default_descending=default_descending)
    out: list[dict] = []
    for turn in ordered_turns:
        items = turn.get("items") or []
        if not isinstance(items, list):
            continue
        turn_id = turn.get("id")
        final_agents: list[dict] = []
        commentary_agents: list[dict] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            itype = item.get("type")
            if itype in ("userMessage", "user_message"):
                content = item.get("content")
                if isinstance(content, list):
                    parts = [c.get("text", "") for c in content if isinstance(c, dict) and isinstance(c.get("text"), str)]
                    raw_text = "\n".join(p for p in parts if p).strip()
                else:
                    raw_text = (item.get("text") or "").strip() if isinstance(item.get("text"), str) else ""
                if not raw_text or _is_system_wrapper_user_text(raw_text):
                    continue
                clean, tag = _strip_bridge_tag(raw_text)
                out.append({
                    "role": "user",
                    "origin": "bridge" if tag else "desktop_or_human",
                    "agent": _agent_from_tag(tag),
                    "correlation_id": tag,
                    "text": clean.strip() if tag else raw_text,
                    "turn_id": turn_id,
                })
            elif itype in ("agentMessage", "agent_message"):
                text = (item.get("text") or "").strip() if isinstance(item.get("text"), str) else ""
                if not text:
                    continue
                entry = {
                    "role": "assistant",
                    "origin": "codex",
                    "tag": None,
                    "text": text,
                    "turn_id": turn_id,
                }
                phase = item.get("phase")
                if phase in (None, "final_answer"):
                    final_agents.append(entry)
                else:
                    commentary_agents.append(entry)
        if final_agents:
            out.extend(final_agents)
        elif commentary_agents:
            out.append(commentary_agents[-1])
    return out


def _trim_messages_by_turns(messages: list[dict], max_turns: int, max_messages: int) -> list[dict]:
    selected = messages
    if max_turns > 0:
        turn_order: list[str] = []
        seen_turns: set[str] = set()
        for m in selected:
            tid = m.get("turn_id")
            if isinstance(tid, str) and tid and tid not in seen_turns:
                seen_turns.add(tid)
                turn_order.append(tid)
        if turn_order:
            if len(turn_order) > max_turns:
                keep = set(turn_order[-max_turns:])
                first_idx = next(
                    (idx for idx, m in enumerate(selected) if m.get("turn_id") in keep),
                    0,
                )
                selected = [m for m in selected[first_idx:] if (m.get("turn_id") in keep or m.get("turn_id") is None)]
        else:
            user_indices = [idx for idx, m in enumerate(selected) if m.get("role") == "user"]
            if len(user_indices) > max_turns:
                selected = selected[user_indices[-max_turns]:]
    if max_messages > 0 and len(selected) > max_messages:
        selected = selected[-max_messages:]
    return selected


def _all_plain_rollouts_for_thread(sessions_dir: Path, thread_id: str) -> list[Path]:
    if not sessions_dir.exists():
        return []
    found: list[Path] = []
    for p in sessions_dir.rglob(f"*{thread_id}*.jsonl"):
        if not p.is_file():
            continue
        ok, _ = _validate_rollout_thread(p, thread_id)
        if ok:
            found.append(p)
    found.sort(key=_rollout_selection_key)
    return found


def _extract_queue_entry_text(entry: dict) -> str:
    parts: list[str] = []

    def _collect(val: object) -> None:
        if isinstance(val, str):
            if val:
                parts.append(val)
        elif isinstance(val, dict):
            for key in ("text", "input_text", "message", "value"):
                item_val = val.get(key)
                if isinstance(item_val, str) and item_val:
                    parts.append(item_val)
            nested = val.get("content") or val.get("items")
            if isinstance(nested, (list, dict)):
                _collect(nested)
        elif isinstance(val, list):
            for elem in val:
                _collect(elem)

    if "input" in entry:
        _collect(entry.get("input"))
    for key in ("message", "text"):
        if key in entry:
            _collect(entry.get(key))
    return "\n".join(parts)


def _queue_snapshots(
    exe: Path | None, home: Path, threads: list[str], timeout_sec: float,
) -> dict[str, tuple[str, list[dict]]]:
    """One read-only server per page across all threads. Never load a thread to inspect its queue."""
    snapshots = {tid: ("not_checked", []) for tid in threads}
    if not exe:
        return snapshots
    deadline = time.monotonic() + timeout_sec if timeout_sec > 0 else None
    waiting = {tid: {"threadId": tid} for tid in threads}
    seen: set[tuple[str, str]] = set()
    method = "thread/queue/list"
    for _ in range(10):
        if not waiting:
            break
        remaining = timeout_sec if deadline is None else deadline - time.monotonic()
        if deadline is not None and remaining <= 0:
            break
        ids = list(waiting)
        calls = [(method, waiting[tid]) for tid in ids]
        pages = _call_app_server_readonly(
            exe, home, calls, timeout_sec=remaining, experimental_api=True,
            **({"result_keys": ids} if len(ids) > 1 else {}),
        )
        waiting = {}
        for tid in ids:
            page = pages.get(tid if len(ids) > 1 else method)
            previous, rows = snapshots[tid]
            if not isinstance(page, dict):
                snapshots[tid] = ("unsupported" if previous == "not_checked" else "partial", rows)
                continue
            data = next((page[k] for k in ("data", "items", "entries", "queue") if isinstance(page.get(k), list)), None)
            if data is None or page.get("threadId", tid) != tid:
                snapshots[tid] = ("partial", rows)
                continue
            rows.extend(e for e in data if isinstance(e, dict) and e.get("threadId", e.get("thread_id", tid)) == tid)
            cursor = page.get("nextCursor") or page.get("next_cursor")
            snapshots[tid] = ("partial" if cursor else "checked", rows)
            if isinstance(cursor, str) and cursor and (tid, cursor) not in seen:
                seen.add((tid, cursor))
                waiting[tid] = {"threadId": tid, "cursor": cursor}
    for tid in waiting:
        snapshots[tid] = ("partial" if snapshots[tid][1] else "timeout", snapshots[tid][1])
    return snapshots


def _queue_receipt(entry: dict) -> str | None:
    receipt = entry.get("id") or entry.get("queueId") or entry.get("queue_id")
    return receipt if isinstance(receipt, str) else None


def _probe_queue_list(
    codex_exe: Path | None,
    codex_home: Path,
    thread_id: str,
    *,
    queue_id: str | None,
    tag: str | None,
    timeout_sec: float = 10.0,
    exclude_queue_id: str | None = None,
) -> tuple[str, dict | None]:
    if codex_exe is None or not (queue_id or tag):
        return "not_checked", None
    probe, rows = _queue_snapshots(codex_exe, codex_home, [thread_id], timeout_sec)[thread_id]
    for entry in rows:
        receipt = _queue_receipt(entry)
        if exclude_queue_id and receipt == exclude_queue_id:
            continue
        _, found = _strip_bridge_tag(_extract_queue_entry_text(entry))
        if (not queue_id or receipt == queue_id) and (not tag or found == tag):
            return probe, entry
    return probe, None


def _read_history_rpc(
    exe: Path, home: Path, thread_id: str, *, metadata_only: bool,
    max_turns: int, max_messages: int, timeout: float,
) -> tuple[dict | None, list[dict], bool]:
    deadline = time.monotonic() + timeout if timeout > 0 else None
    calls: list[tuple[str, dict]] = [("thread/read", {"threadId": thread_id, "includeTurns": False})]
    params: dict = {"threadId": thread_id}
    if not metadata_only:
        if max_turns > 0:
            params["limit"] = min(max_turns, 100)
        calls.append(("thread/turns/list", params))
    rpc = _call_app_server_readonly(exe, home, calls, timeout_sec=timeout)
    meta = rpc.get("thread/read")
    if isinstance(meta, dict) and isinstance(meta.get("thread"), dict):
        meta = meta["thread"]
    if metadata_only:
        return meta, [], True

    page = rpc.get("thread/turns/list")
    if not isinstance(page, dict):
        # Older servers may support thread/read but lack thread/turns/list.
        turns = (meta or {}).get("turns")
        remaining = deadline - time.monotonic() if deadline is not None else 0
        if meta and not turns and (deadline is None or remaining > 0):
            fallback = _call_app_server_readonly(
                exe, home, [("thread/read", {"threadId": thread_id, "includeTurns": True})], timeout_sec=remaining,
            ).get("thread/read") or {}
            turns = (fallback.get("thread") or fallback).get("turns")
        return meta, _extract_app_server_turns_messages(turns), isinstance(turns, list)

    # Pages arrive newest first. Count turns with visible messages only.
    pages: list[list[dict]] = []
    seen_cursors: set[str] = set()
    turn_ids: set[str] = set()
    message_count = 0
    complete = False
    while isinstance(page, dict):
        messages = _extract_app_server_turns_messages(page, default_descending=True)
        pages.append(messages)
        turn_ids.update(m["turn_id"] for m in messages if isinstance(m.get("turn_id"), str))
        message_count += len(messages)
        cursor = page.get("nextCursor") or page.get("next_cursor")
        if not cursor:
            complete = True
            break
        if (max_turns > 0 and len(turn_ids) >= max_turns) or (max_messages > 0 and message_count >= max_messages):
            break
        if not isinstance(cursor, str) or cursor in seen_cursors or len(pages) >= 20:
            break
        remaining = deadline - time.monotonic() if deadline is not None else 0
        if deadline is not None and remaining <= 0:
            break
        seen_cursors.add(cursor)
        rpc = _call_app_server_readonly(
            exe, home, [("thread/turns/list", {**params, "cursor": cursor})], timeout_sec=remaining,
        )
        page = rpc.get("thread/turns/list")
    return meta, [msg for batch in reversed(pages) for msg in batch], complete


def cmd_history(args: argparse.Namespace) -> int:
    codex_home = Path(_expand_and_clean_path(args.codex_home))
    sessions_dir = (
        Path(_expand_and_clean_path(args.sessions_dir))
        if args.sessions_dir
        else default_sessions_dir(codex_home)
    )
    thread_id = args.thread.strip()
    if not thread_id:
        _emit_json({"status": "error", "error": "Thread ID must not be empty."})
        return 2

    plain_shards = _all_plain_rollouts_for_thread(sessions_dir, thread_id)
    compressed_path = find_compressed_rollout_for_thread(sessions_dir, thread_id)
    has_compressed = compressed_path is not None

    rollout_messages: list[dict] = []
    input_state: dict = {}
    rollout_cwd: str | None = None
    rollout_source = None
    local_cursor = None
    local_read_error = False
    partial_before_rotation = False
    latest_rollout = plain_shards[-1] if plain_shards else None
    for shard in plain_shards:
        meta = read_session_meta(shard)
        if meta:
            if isinstance(meta.get("cwd"), str) and meta["cwd"]:
                rollout_cwd = meta["cwd"]
            if meta.get("source") is not None:
                rollout_source = meta.get("source")
        _, _, _, partial, shard_cursor, read_err = _sync_single_file(
            shard, 0, 0, rollout_messages, thread_id=thread_id, input_state=input_state
        )
        if read_err is not None:
            local_read_error = True
        elif shard_cursor is not None:
            local_cursor = shard_cursor
        if partial and shard != latest_rollout:
            # Keep sync on this shard until the pending record is complete.
            partial_before_rotation = True
            latest_rollout = shard
            break

    # The local messages and cursor must come from the same snapshot.
    meta_sum = _thread_metadata_summary(codex_home, thread_id, rollout_cwd) if rollout_cwd else None
    need_rpc = local_cursor is None or not meta_sum or not meta_sum["title"]
    codex_exe = find_codex_exe(args.codex_bin) if need_rpc and not args.rollout_only else None
    rpc_meta = None
    rpc_messages: list[dict] = []
    rpc_complete = True
    if codex_exe is not None:
        rpc_meta, rpc_messages, rpc_complete = _read_history_rpc(
            codex_exe, codex_home, thread_id, metadata_only=local_cursor is not None,
            max_turns=args.turns, max_messages=args.max_messages, timeout=args.timeout,
        )
    cwd = rollout_cwd or (rpc_meta or {}).get("cwd")
    if not isinstance(cwd, str):
        cwd = None
    if meta_sum is None:
        meta_sum = _thread_metadata_summary(codex_home, thread_id, cwd)

    if not plain_shards and not rpc_messages and rpc_meta is None:
        if has_compressed:
            _emit_json({
                "status": "compressed",
                "thread_id": thread_id,
                **meta_sum,
                "compressed_path": str(compressed_path),
                "complete": False,
                "messages": [],
                "cursor": None,
                "hint": "Thread history is compressed (.jsonl.zst). Open it in Codex App or run `codex resume` to materialize plain text.",
            })
            return 2
        _emit_json({
            "status": "not_found",
            "thread_id": thread_id,
            "sessions_dir": str(sessions_dir),
            "complete": False,
            "messages": [],
            "cursor": None,
        })
        return 2

    warnings: list[str] = []
    if plain_shards and local_cursor is not None:
        all_messages = rollout_messages
        source_backend = "rollout_files"
        latest_cursor = local_cursor
        complete = not (has_compressed or local_read_error or partial_before_rotation)
    else:
        all_messages = rpc_messages
        source_backend = "app-server" if (rpc_messages or rpc_meta is not None) else "rollout_files"
        latest_cursor = None
        complete = (not has_compressed) and rpc_complete and (not local_read_error)
        warnings.append(
            "No readable local rollout cursor is available; history is read-only preview and cannot be passed directly to sync or send."
        )
    trimmed = _trim_messages_by_turns(all_messages, max_turns=args.turns, max_messages=args.max_messages)

    rpc_title = (
        rpc_meta.get("name") or rpc_meta.get("title")
        if isinstance(rpc_meta, dict) else None
    )
    if isinstance(rpc_title, str) and rpc_title.strip() and not meta_sum["title"]:
        meta_sum["title"] = rpc_title.strip()

    if has_compressed:
        warnings.append("Older compressed (.jsonl.zst) history exists; returned messages cover readable records only.")
    if source_backend == "app-server" and not rpc_complete:
        warnings.append("App Server history may omit older turns.")
    if partial_before_rotation:
        warnings.append("An earlier shard ends in a partial record. Sync from the returned cursor once it is complete.")
    if local_read_error:
        warnings.append("One or more local rollout shards could not be read cleanly.")
    warning = " ".join(warnings) if warnings else None

    _emit_json({
        "status": "ok",
        "thread_id": thread_id,
        "source_backend": source_backend,
        "complete": complete,
        "warning": warning,
        **meta_sum,
        "cwd": cwd,
        "source": rollout_source if rollout_source is not None else (rpc_meta or {}).get("source"),
        "shard_count": len(plain_shards),
        "rollout_path": str(latest_rollout) if latest_rollout else None,
        "total_messages": len(all_messages),
        "returned_messages": len(trimmed),
        "messages": trimmed,
        "cursor": latest_cursor,
        "codex_exe": str(codex_exe) if codex_exe else None,
    })
    return 0


def _last_turn_info(active_id: str | None, terminal: dict | None) -> dict:
    status = "in_progress" if active_id else (terminal or {}).get("status")
    if status == "aborted":
        status = "interrupted"
    return {
        "last_turn_id": active_id or (terminal or {}).get("turn_id"),
        "last_turn_status": status,
        "queue_likely_paused": status == "interrupted" if status else None,
    }


def _inspect_last_turn_state(
    sessions_dir: Path,
    thread_id: str,
    fallback_path: Path | None = None,
    *,
    details_for_turn: str | None = None,
) -> dict:
    """Scan complete records once. The latest turn and the requested turn can differ."""
    shards = _all_plain_rollouts_for_thread(sessions_dir, thread_id)
    if fallback_path is not None and fallback_path.is_file():
        norm_fb = _norm_path(fallback_path)
        if all(_norm_path(p) != norm_fb for p in shards) and _validate_rollout_thread(fallback_path, thread_id)[0]:
            shards.append(fallback_path)
            shards.sort(key=_rollout_selection_key)
    if not shards:
        return _last_turn_info(None, None)

    parser = IncrementalParser(thread_id, shards[0], 0)
    last_terminal = None
    result = {}
    for path in shards:
        try:
            with path.open("rb") as src:
                if not _meta_matches_thread(_session_meta_from_line(src.readline()), thread_id):
                    continue
                for raw in src:
                    if not raw.endswith(b"\n") or (b'"event_msg"' not in raw and b'"turn_context"' not in raw):
                        continue
                    try:
                        event = json.loads(raw.decode("utf-8"))
                    except (ValueError, RecursionError):
                        continue
                    payload = event.get("payload") if isinstance(event, dict) else None
                    if not isinstance(payload, dict):
                        continue
                    owner = payload.get("thread_id") or payload.get("threadId")
                    if owner and (not isinstance(owner, str) or owner.casefold() != thread_id.casefold()):
                        continue
                    if event.get("type") == "turn_context":
                        fields = _turn_fields(payload)
                        result["last_sandbox"] = fields.get("effective_sandbox")
                        if details_for_turn and _event_turn_id(payload) == details_for_turn:
                            result["turn_details"] = fields
                    terminal = parser._consume_event(event)
                    if terminal is None:
                        continue
                    last_terminal = terminal
                    if details_for_turn and terminal["turn_id"] == details_for_turn and "turn_cursor" not in result:
                        result.setdefault("turn_details", {}).update({
                            k: v for k, v in terminal.items()
                            if (k.startswith("effective_") or k == "duration_ms") and v is not None
                        })
                        result["turn_cursor"] = _source_cursor(src, path, src.tell())
        except OSError:
            continue
    return {**_last_turn_info(parser.active_turn_id, last_terminal), **result}


def _queue_pause_diagnosis(delivery_state: str, last_turn_info: dict) -> str | None:
    if last_turn_info.get("queue_likely_paused"):
        return "The previous turn was interrupted. The queue may be paused. Check Codex App for a Continue option."
    if delivery_state == "queued":
        return (
            "Message is queued and has not started yet. Confirm the thread is open/loaded in Codex App "
            "(or wait for any active turn to finish)."
        )
    return None


def _run_status(args: argparse.Namespace) -> tuple[int, dict]:
    codex_home = Path(_expand_and_clean_path(args.codex_home))
    sessions_dir = (
        Path(_expand_and_clean_path(args.sessions_dir))
        if args.sessions_dir
        else default_sessions_dir(codex_home)
    )
    thread_id = args.thread.strip()
    if not thread_id:
        return 2, {"status": "error", "error": "Thread ID must not be empty."}

    try:
        sync_cursor = _load_sync_cursor_arg(args)
    except (OSError, ValueError) as exc:
        return 2, {"status": "error", "thread_id": thread_id, "error": str(exc)}

    has_tag = args.tag is not None
    queue_only = (not has_tag) and bool(args.queue_id)

    if queue_only:
        queue_probe_state, matched_queue_entry = _probe_queue_list(
            find_codex_exe(args.codex_bin),
            codex_home,
            thread_id,
            queue_id=args.queue_id,
            tag=None,
            timeout_sec=args.timeout,
        )
        delivery_state = "queued" if matched_queue_entry is not None else "pending_or_unknown"
        last_turn_info = _inspect_last_turn_state(sessions_dir, thread_id)
        return 0, {
            "status": delivery_state,
            "delivery_state": delivery_state,
            "thread_id": thread_id,
            "correlation_id": None,
            "queue_id": args.queue_id,
            "queue_probe": queue_probe_state,
            "queue_entry_found": matched_queue_entry is not None,
            "target_seen": False,
            **last_turn_info,
            "diagnosis": _queue_pause_diagnosis(delivery_state, last_turn_info),
            "rollout_path": None,
            "end_offset": None,
            "resume_state": None,
            "gap": False,
            "gaps": [],
            "blocked": False,
            "relocated": False,
            "note": "Queue-ID-only check does not scan unrelated rollout turns; supply --tag to match a specific rollout turn.",
        }

    explicit_offset = args.offset
    path_arg = sync_cursor["path"] if sync_cursor is not None else args.path
    initial_gaps: list[dict] = []
    relocated = False
    blocked = False
    if path_arg:
        cand = Path(_expand_and_clean_path(path_arg))
        if cand.is_file():
            rollout_path = cand
        else:
            rollout_path, gaps, blocked = _scan_rollout_successor(
                sessions_dir, thread_id, cand, current_missing=True
            )
            initial_gaps = [_rollout_gap("rollout_missing", cand), *gaps]
            relocated = rollout_path is not None
    else:
        shards = _all_plain_rollouts_for_thread(sessions_dir, thread_id)
        use_earliest = shards and (explicit_offset is None or explicit_offset == 0)
        rollout_path = shards[0] if use_earliest else find_rollout_for_thread(sessions_dir, thread_id)

    if rollout_path is None or not rollout_path.exists():
        if has_tag and not initial_gaps:
            queue_probe_state, matched_queue_entry = _probe_queue_list(
                find_codex_exe(args.codex_bin),
                codex_home,
                thread_id,
                queue_id=args.queue_id,
                tag=args.tag,
                timeout_sec=args.timeout,
            )
            if matched_queue_entry is not None:
                last_turn_info = _inspect_last_turn_state(sessions_dir, thread_id)
                return 0, {
                    "status": "queued",
                    "delivery_state": "queued",
                    "thread_id": thread_id,
                    "correlation_id": args.tag,
                    "queue_id": _queue_receipt(matched_queue_entry),
                    "queue_probe": queue_probe_state,
                    "queue_entry_found": True,
                    "target_seen": False,
                    **last_turn_info,
                    "diagnosis": _queue_pause_diagnosis("queued", last_turn_info),
                    "rollout_path": None,
                    "end_offset": None,
                    "resume_state": None,
                    "gap": False,
                    "gaps": [],
                    "blocked": False,
                    "relocated": False,
                }
        compressed = find_compressed_rollout_for_thread(sessions_dir, thread_id)
        return 2, {
            "status": "compressed" if compressed else ("gap" if initial_gaps else "not_found"),
            "thread_id": thread_id,
            "correlation_id": args.tag,
            "queue_id": args.queue_id,
            "gap": bool(initial_gaps),
            "gaps": initial_gaps,
            "blocked": blocked,
            **({"compressed_path": str(compressed)} if compressed else {}),
        }

    try:
        with rollout_path.open("rb") as source:
            meta = _session_meta_from_line(source.readline())
            if not _meta_matches_thread(meta, thread_id):
                actual_tid = (meta.get("id") or meta.get("session_id")) if meta else None
                return 2, {
                    "status": "thread_mismatch",
                    "thread_id": thread_id,
                    "actual_thread_id": actual_tid,
                    "rollout_path": str(rollout_path),
                    "error": f"Rollout belongs to thread {actual_tid!r}, not {thread_id!r}.",
                }
            size = source.seek(0, os.SEEK_END)
            if relocated:
                start_offset = 0
            elif sync_cursor is not None:
                start_offset = sync_cursor["offset"]
                if (
                    start_offset > size
                    or (start_offset > 0 and sync_cursor.get("file_id") is None)
                    or (sync_cursor.get("file_id") is not None and not _rollout_cursor_matches(source, sync_cursor))
                    or _record_boundary(source, start_offset) != start_offset
                ):
                    return 2, {
                        "status": "gap",
                        "thread_id": thread_id,
                        "correlation_id": args.tag,
                        "queue_id": args.queue_id,
                        "rollout_path": str(rollout_path),
                        "gap": True,
                        "gaps": [_rollout_gap("rollout_changed", rollout_path)],
                        "blocked": True,
                    }
            else:
                eff_offset = 0 if explicit_offset is None else explicit_offset
                requested = size if eff_offset < 0 else min(eff_offset, size)
                start_offset = _record_boundary(source, requested)
                if eff_offset > size:
                    initial_gaps.append(_rollout_gap("offset_past_eof", rollout_path))
    except OSError as exc:
        return 2, {"status": "error", "thread_id": thread_id, "rollout_path": str(rollout_path), "error": str(exc)}

    parser = IncrementalParser(thread_id, rollout_path, start_offset, args.tag)
    gaps = list(initial_gaps)

    if not has_tag:
        # Unfiltered status reports the latest observed turn across all readable shards.
        last_terminal: dict | None = None
        scan_blocked = False
        while True:
            term, scan_blocked = _advance_watch(parser, sessions_dir, gaps)
            if term is None:
                break
            last_terminal = term
            parser.last_final_answer = None
            parser.diagnostics = []
        if parser.active_turn_id is not None:
            return 0, {
                "status": "in_progress",
                "delivery_state": "in_progress",
                "thread_id": thread_id,
                "correlation_id": None,
                "queue_id": None,
                "target_seen": True,
                "turn_id": parser.active_turn_id,
                "rollout_path": str(parser.path),
                "end_offset": parser.offset,
                "resume_state": parser.resume_state(),
                "gap": bool(gaps),
                "gaps": gaps,
                "blocked": bool(blocked or scan_blocked),
                "relocated": relocated,
            }
        if last_terminal is not None:
            last_terminal["queue_id"] = None
            last_terminal["delivery_state"] = last_terminal.get("status")
            last_terminal["gap"] = bool(gaps)
            last_terminal["gaps"] = gaps
            last_terminal["blocked"] = bool(blocked or scan_blocked)
            if last_terminal.get("status") in ("aborted", "interrupted"):
                last_terminal["last_turn_status"] = "interrupted"
                last_terminal["queue_likely_paused"] = True
                last_terminal["diagnosis"] = _queue_pause_diagnosis(
                    "interrupted", {"queue_likely_paused": True}
                )
            else:
                last_terminal["last_turn_status"] = last_terminal.get("status")
                last_terminal["queue_likely_paused"] = False
            if relocated:
                last_terminal["relocated"] = True
            return (0 if last_terminal.get("status") == "completed" else 1), last_terminal
        return 0, {
            "status": "pending_or_unknown",
            "delivery_state": "pending_or_unknown",
            "thread_id": thread_id,
            "correlation_id": None,
            "queue_id": None,
            "target_seen": False,
            "rollout_path": str(parser.path),
            "end_offset": parser.offset,
            "resume_state": parser.resume_state(),
            "gap": bool(gaps),
            "gaps": gaps,
            "blocked": bool(blocked or scan_blocked),
            "relocated": relocated,
        }

    terminal_result, scan_blocked = _advance_watch(parser, sessions_dir, gaps)
    if terminal_result is not None:
        terminal_result.setdefault("queue_id", None)
        terminal_result["delivery_state"] = terminal_result.get("status")
        if relocated:
            terminal_result["relocated"] = True
        return (0 if terminal_result.get("status") == "completed" else 1), terminal_result

    if parser.target_seen:
        return 0, {
            "status": "in_progress",
            "delivery_state": "in_progress",
            "thread_id": thread_id,
            "correlation_id": args.tag,
            "queue_id": parser.target_queue_id,
            "target_seen": True,
            "turn_id": parser.target_turn_id or parser.active_turn_id,
            "rollout_path": str(parser.path),
            "end_offset": parser.offset,
            "resume_state": parser.resume_state(),
            "gap": bool(gaps),
            "gaps": gaps,
            "blocked": bool(blocked or scan_blocked),
            "relocated": relocated,
        }

    queue_probe_state, matched_queue_entry = _probe_queue_list(
        find_codex_exe(args.codex_bin),
        codex_home,
        thread_id,
        queue_id=args.queue_id,
        tag=args.tag,
        timeout_sec=args.timeout,
    )
    delivery_state = "queued" if matched_queue_entry is not None else "pending_or_unknown"
    last_turn_info = _inspect_last_turn_state(sessions_dir, thread_id, fallback_path=parser.path)
    return 0, {
        "status": delivery_state,
        "delivery_state": delivery_state,
        "thread_id": thread_id,
        "correlation_id": args.tag,
        "queue_id": _queue_receipt(matched_queue_entry) if matched_queue_entry is not None else args.queue_id,
        "queue_probe": queue_probe_state,
        "queue_entry_found": matched_queue_entry is not None,
        "target_seen": False,
        **last_turn_info,
        "diagnosis": _queue_pause_diagnosis(delivery_state, last_turn_info),
        "rollout_path": str(parser.path),
        "end_offset": parser.offset,
        "resume_state": parser.resume_state(),
        "gap": bool(gaps),
        "gaps": gaps,
        "blocked": bool(blocked or scan_blocked),
        "relocated": relocated,
    }


def cmd_status(args: argparse.Namespace) -> int:
    rc, result = _run_status(args)
    _emit_json(result)
    return rc


def _check_recovered_turn(args: argparse.Namespace, result: dict, queued_receipt: str | None) -> dict:
    """Check the unread tail after either an immediate or a watched terminal event."""
    home = Path(_expand_and_clean_path(args.codex_home))
    sessions = Path(_expand_and_clean_path(args.sessions_dir)) if args.sessions_dir else default_sessions_dir(home)
    parser = IncrementalParser(args.thread.strip(), Path(result["rollout_path"]), result["end_offset"], args.tag)
    parser.target_turn_id = result["turn_id"]
    gaps = result.get("gaps", [])
    while True:
        later, blocked = _advance_watch(parser, sessions, gaps)
        if gaps or blocked:
            return {"status": "gap", "gap": bool(gaps), "gaps": gaps, "blocked": blocked}
        if later is None:
            break
        if later["status"] == "ambiguous":
            return later

    # A receipt supplied on the command line is not evidence for a past turn.
    receipt = result.get("queue_id") or queued_receipt
    if args.queue_id and receipt != args.queue_id:
        return {"status": "ambiguous", "error": "Cannot link the supplied queue receipt to this turn."}
    if not args.queue_id:
        _, queued = _probe_queue_list(
            find_codex_exe(args.codex_bin), home, parser.thread_id,
            queue_id=None, tag=args.tag, timeout_sec=args.timeout, exclude_queue_id=receipt,
        )
        if queued is not None:
            return {"status": "ambiguous", "error": "This marker also appears in the queue."}
    result["queue_id"] = receipt
    return result


def cmd_recover(args: argparse.Namespace) -> int:
    """Observe one original delivery. No send callback, state file, or unfiltered fallback."""
    rc, result = _run_status(args)
    queued_receipt = result.get("queue_id") if result.get("queue_entry_found") else None
    if (result["status"] == "in_progress" and args.queue_id and result.get("queue_id")
            and result["queue_id"] != args.queue_id and not (result.get("gap") or result.get("blocked"))):
        result = {"status": "ambiguous", "error": "The running turn has a different queue receipt."}
    state = result.get("resume_state")
    if result["status"] == "in_progress" and state and state.get("active_turn_id") != state.get("target_turn_id"):
        # An old start can outlive a missing terminal event while a newer turn proceeds.
        result.update(status="pending_or_unknown", delivery_state="pending_or_unknown",
                      diagnosis="No terminal event for this tag, and it is not the active turn.")
    if (
        args.wait > 0 and rc == 0 and state
        and result.get("status") in ("in_progress", "queued")
        and not (result.get("gap") or result.get("blocked") or result.get("queue_likely_paused"))
    ):
        watch_args = argparse.Namespace(
            thread=args.thread.strip(), tag=args.tag, timeout=args.wait,
            codex_home=args.codex_home, sessions_dir=args.sessions_dir, path=None, offset=-1,
            resume_state=json.dumps(state), resume_state_file=None,
        )
        rc, result = _run_watch(watch_args, abort_on_gap=True)

    if result["status"] in ("completed", "failed", "aborted") and not (result.get("gap") or result.get("blocked")):
        result = _check_recovered_turn(args, result, queued_receipt)
    if result["status"] == "ambiguous":
        rc = 2
    if result.get("gap") or result.get("blocked"):
        # A terminal event after a missing shard does not prove uninterrupted history.
        rc, result = 2, {
            "status": "gap", "gap": True, "blocked": True, "gaps": result.get("gaps", []),
            "error": "Incomplete rollout history. Verify the original turn before continuing.",
        }
    state = result.get("resume_state")
    if state and state.get("context_turn_id") != state.get("target_turn_id"):
        # While looking for the tag, the parser may have observed an unrelated context.
        state.update(context_turn_id=None, turn_fields={})
    result.update(thread_id=args.thread.strip(), correlation_id=args.tag)
    result.setdefault("queue_id", queued_receipt)
    result.setdefault("delivery_state", result["status"])
    _emit_json(result)
    return rc


def cmd_list(args: argparse.Namespace) -> int:
    codex_home = Path(_expand_and_clean_path(args.codex_home))
    sessions_dir = (
        Path(_expand_and_clean_path(args.sessions_dir))
        if args.sessions_dir
        else default_sessions_dir(codex_home)
    )
    items, has_more = list_recent_threads(
        sessions_dir,
        args.limit,
        include_subagents=args.include_subagents,
        cwd_filter=args.cwd,
        codex_home=codex_home,
        search=getattr(args, "search", None),
        skip=getattr(args, "skip", 0),
        return_has_more=True,
    )
    _emit_json(
        {
            "status": "ok",
            "sessions_dir": str(sessions_dir),
            "codex_exe": str(find_codex_exe(args.codex_bin) or ""),
            "has_more": has_more,
            "threads": items,
        }
    )
    return 0


_DISCOVERY_TAIL_BYTES = 512 * 1024


def _thread_activity(
    item: dict, deep: bool, keyword: str, *, include_receipts: bool = False,
) -> tuple[dict, dict[str, dict], dict]:
    """Summarize one thread without retaining any messages or guessing a turn from its position."""
    tid = item["thread_id"]
    title = item.get("title") or ""
    label = re.match(r"^\[([^\]]+)\]", title)
    creator = _AGENT_BY_CODE.get(label[1].casefold()) if label else None
    creator_source = "title" if creator else None
    issues = {"compressed"} if item["_has_compressed"] else set()
    budget = _DISCOVERY_TAIL_BYTES
    spans = []
    for path in reversed(item["_shards"]):
        size = _safe_size(path)
        if size < 0:
            issues.add("unreadable")
            continue
        start = 0 if deep else max(0, size - budget)
        if start:
            issues.add("tail_only")
        if start < size:
            spans.append((path, start, size))
        budget = max(0, budget - size)

    parser = IncrementalParser(tid, Path(item["rollout_path"]), 0)
    tasks: dict[str, dict] = {}
    terminals: dict[str, str] = {}
    last_terminal = None
    first_user = True
    for path, start, size in reversed(spans):
        try:
            with path.open("rb") as src:
                if not _meta_matches_thread(_session_meta_from_line(src.readline()), tid):
                    issues.add("thread_mismatch")
                    continue
                if start:
                    src.seek(start - 1)
                    src.readline(size - start + 1)  # discard only a record cut at the leading edge
                while src.tell() < size:
                    raw = src.readline(size - src.tell())
                    if not raw.endswith(b"\n"):
                        issues.add("partial_line")
                        break
                    if not any(key in raw for key in (b'"event_msg"', b'"turn_context"', b'codex-bridge-turn', b'"user"')):
                        continue
                    try:
                        event = json.loads(raw.decode("utf-8"))
                    except (ValueError, RecursionError):
                        issues.add("invalid_record")
                        continue
                    payload = event.get("payload") if isinstance(event, dict) else None
                    if not isinstance(payload, dict):
                        continue
                    owner = payload.get("thread_id") or payload.get("threadId")
                    if owner and (not isinstance(owner, str) or owner.casefold() != tid.casefold()):
                        continue
                    terminal = parser._consume_event(event)
                    if terminal and terminal["turn_id"]:
                        last_terminal = terminal
                        terminals[terminal["turn_id"]] = terminal["status"]
                    text = _event_user_text(event.get("type"), payload)
                    if not text or _is_system_wrapper_user_text(text):
                        continue
                    body, tag = _strip_bridge_tag(text)
                    agent = _agent_from_tag(tag)
                    if first_user and not issues and agent:
                        creator, creator_source = agent, "first_message"
                    first_user = False
                    if not tag:
                        continue
                    turn_id = _event_turn_id(payload) or parser.active_turn_id
                    task = tasks.setdefault(tag, {"tag": tag, "agent": agent, "turn_id": None,
                                                  "timestamp": event.get("timestamp")})
                    if include_receipts:
                        receipt = payload.get("queue_id") or payload.get("queueId")
                        if isinstance(receipt, str) and receipt:
                            task["queue_id"] = receipt
                    if body.strip() == _INIT_ONLY_PROMPT:
                        task["init_only"] = True
                    if keyword and keyword in " ".join(body.split()).casefold():
                        task["matched"] = True
                    if isinstance(turn_id, str) and turn_id:
                        if task["turn_id"] and task["turn_id"] != turn_id:
                            issues.add("duplicate_tag")
                            task["ambiguous"] = True
                        task["turn_id"] = turn_id
        except OSError:
            issues.add("unreadable")

    for task in tasks.values():
        turn_id = task["turn_id"]
        if task.get("ambiguous"):
            task["status"] = "unknown"
        elif turn_id in terminals:
            task["status"] = terminals[turn_id]
        elif turn_id and turn_id == parser.active_turn_id and not (issues - {"tail_only"}):
            task["status"] = "in_progress"
        else:
            task["status"] = "unknown"
    latest = next((t for t in reversed(tasks.values()) if not t.get("init_only")), {})
    summary = {
        "creator": creator, "creator_source": creator_source,
        "participants": sorted({t["agent"] for t in tasks.values() if t["agent"]}),
        "last_participant": latest.get("agent"), "last_status": latest.get("status"),
        "history_issues": sorted(issues),
    }
    last_info = _last_turn_info(parser.active_turn_id, last_terminal)
    if issues - {"tail_only", "duplicate_tag"}:
        last_info = _last_turn_info(None, None)
    return summary, tasks, last_info


def cmd_discover(args: argparse.Namespace) -> int:
    home = Path(_expand_and_clean_path(args.codex_home))
    sessions = Path(_expand_and_clean_path(args.sessions_dir)) if args.sessions_dir else default_sessions_dir(home)
    if args.limit < 1 or args.skip < 0:
        _emit_json({"status": "error", "error": "Use a positive --limit and a non-negative --skip."})
        return 2
    items, more = list_recent_threads(
        sessions, args.limit, cwd_filter=args.cwd, codex_home=home,
        skip=args.skip, return_has_more=True, include_shards=True,
    )
    keyword = " ".join((args.search or "").split()).casefold()
    pending = args.command == "pending"
    queues = {}
    if pending and not args.no_queue and items:
        queues = _queue_snapshots(find_codex_exe(args.codex_bin), home, [i["thread_id"] for i in items], args.timeout)
    rows = []
    incomplete = []
    for item in items:
        tid = item["thread_id"]
        meta = {key: item.get(key) for key in ("thread_id", "title", "project_name", "cwd", "updated_at", "mtime")}
        summary, tasks, last_info = _thread_activity(item, args.deep, keyword, include_receipts=pending)
        if summary["history_issues"]:
            incomplete.append({"thread_id": tid, "issues": summary["history_issues"]})
        if not pending:
            if args.agent and args.agent != summary["creator"] and args.agent not in summary["participants"]:
                continue
            if not tasks and not summary["creator"]:
                continue
            matches = [t for t in tasks.values() if not t.get("init_only") and (
                not args.agent or t["agent"] == args.agent
            ) and (not keyword or t.get("matched"))]
            if keyword and not matches and keyword not in " ".join((item.get("title") or "").split()).casefold():
                continue
            row = {**meta, **summary, "last_task": matches[-1] if matches else None}
            if keyword:
                row["matching_tasks"] = list(reversed(matches))
            rows.append(row)
            continue

        probe, entries = queues.get(tid, ("disabled", []))
        queued = {}
        for entry in entries:
            body, tag = _strip_bridge_tag(_extract_queue_entry_text(entry))
            if not tag or body.strip() == _INIT_ONLY_PROMPT:
                continue
            receipt = _queue_receipt(entry)
            if receipt and tasks.get(tag, {}).get("queue_id") == receipt:
                continue
            queued[tag, receipt] = {
                "tag": tag, "agent": _agent_from_tag(tag), "queue_id": receipt, "status": "queued",
                "last_turn_status": last_info["last_turn_status"],
                "queue_likely_paused": last_info["queue_likely_paused"],
            }
        for task in reversed([*tasks.values(), *queued.values()]):
            if task.get("init_only") or (args.agent and task["agent"] != args.agent):
                continue
            if task["status"] in ("in_progress", "unknown", "queued"):
                rows.append({**meta, **task, "queue_probe": probe})

    result = {
        "status": "ok", "tasks" if pending else "threads": rows, "scanned": len(items),
        "has_more": more, "next_skip": args.skip + len(items) if more else None, "incomplete": incomplete,
    }
    if pending:
        result["queue_checks"] = {tid: status for tid, (status, _) in queues.items()}
        result["note"] = "Historical starts without a completion do not confirm a live process. Verify the exact tag with recover."
    _emit_json(result)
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
    if args.message_file:
        try:
            message = Path(_expand_and_clean_path(args.message_file)).read_text(encoding="utf-8-sig")
        except (OSError, UnicodeDecodeError) as exc:
            raise ValueError(f"Failed to read message file: {exc}") from exc
    elif args.message is not None:
        message = args.message
    else:
        raise ValueError("Provide --message or --message-file.")

    message, args.tag = _tagged_message(message, args.agent, args.tag)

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


def _load_sync_cursor_arg(args: argparse.Namespace) -> dict | None:
    raw = getattr(args, "cursor", None)
    cursor_file = getattr(args, "cursor_file", None)
    if raw is None and cursor_file is None:
        return None
    if cursor_file is not None:
        raw = Path(_expand_and_clean_path(cursor_file)).read_text(encoding="utf-8-sig")
    parsed = json.loads(raw)
    if not _valid_rollout_cursor(parsed):
        raise ValueError("Invalid rollout cursor JSON.")
    if getattr(args, "path", None) is not None and _norm_path(args.path) != _norm_path(parsed["path"]):
        raise ValueError("path conflicts with cursor")
    offset_val = getattr(args, "offset", None)
    if offset_val is not None and offset_val >= 0 and offset_val != parsed["offset"]:
        raise ValueError("offset conflicts with cursor")
    return parsed


def _run_watch(
    args: argparse.Namespace,
    on_ready: Callable[[IncrementalParser, float | None, bool], bool] | None = None,
    *,
    sync_cursor: dict | None = None,
    abort_on_gap: bool = False,
) -> tuple[int, dict]:
    codex_home = Path(_expand_and_clean_path(args.codex_home))
    sessions_dir = (
        Path(_expand_and_clean_path(args.sessions_dir))
        if args.sessions_dir
        else default_sessions_dir(codex_home)
    )

    state = None
    saved_cursor = sync_cursor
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
            for key in ("active_turn_id", "target_turn_id", "target_queue_id", "last_final_answer"):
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
            if abort_on_gap:
                return 2, {
                    "status": "resync_required",
                    "thread_id": args.thread,
                    "correlation_id": correlation_id,
                    "rollout_path": str(rollout_path) if rollout_path else str(cand),
                    "gap": True,
                    "gaps": initial_gaps,
                    "blocked": True,
                    "reason": "rollout_gap",
                    "error": "Rollout changed or rotated since the supplied cursor. Run sync before sending.",
                }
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
                        "status": "resync_required" if abort_on_gap else "gap",
                        "gap": True,
                        "blocked": True,
                        "gaps": [_rollout_gap("rollout_changed", rollout_path)],
                        "thread_id": args.thread,
                        "correlation_id": correlation_id,
                        **({
                            "reason": "rollout_gap",
                            "error": "Rollout changed or was truncated since the supplied cursor. Run sync before sending.",
                        } if abort_on_gap else {}),
                    }
            else:
                requested_offset = size if args.offset < 0 else min(args.offset, size)
                start_offset = _record_boundary(source, requested_offset)
                if args.offset > size:
                    initial_gaps.append(_rollout_gap("offset_past_eof", rollout_path))
                    if abort_on_gap:
                        return 2, {
                            "status": "resync_required",
                            "gap": True,
                            "blocked": True,
                            "gaps": initial_gaps,
                            "thread_id": args.thread,
                            "correlation_id": correlation_id,
                            "rollout_path": str(rollout_path),
                            "reason": "rollout_gap",
                            "error": "Supplied offset is past end-of-file. Run sync before sending.",
                        }
            if relocated or saved_cursor is None or saved_cursor.get("file_id") is None:
                state = {**(state or {}), "cursor": _source_cursor(source, rollout_path, start_offset)}
            else:
                state = {**(state or {}), "cursor": saved_cursor}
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


def _inspect_rollout_since_cursor(
    sessions_dir: Path,
    thread_id: str,
    start_path: Path,
    start_offset: int,
    start_cursor: dict | None = None,
) -> tuple[bool, list[dict], int, set[str]]:
    """Check for gaps and new human or bridge input across all shards since the cursor."""
    cur_path = start_path
    cur_offset = max(0, start_offset)
    cur_cursor = start_cursor
    gaps: list[dict] = []
    blocked = False
    unseen_human = 0
    bridge_tags: set[str] = set()
    input_state = {}
    seen_paths: set[str] = set()

    while True:
        key = _norm_path(cur_path)
        if key in seen_paths:
            break
        seen_paths.add(key)

        messages: list[dict] = []
        _, _, truncated, partial, _, read_error = _sync_single_file(
            cur_path,
            cur_offset,
            0,
            messages,
            thread_id=thread_id,
            cursor=cur_cursor,
            input_state=input_state,
        )
        if truncated:
            gap = _rollout_gap("rollout_changed", cur_path)
            if gap not in gaps:
                gaps.append(gap)
            blocked = True
        unseen_human += sum(1 for m in messages if m.get("origin") == "desktop_or_human")
        bridge_tags.update(m["correlation_id"] for m in messages if m.get("origin") == "bridge")

        missing = not cur_path.is_file()
        if read_error:
            gap = _rollout_gap("rollout_missing" if missing else read_error, cur_path)
            if gap not in gaps:
                gaps.append(gap)
            if not missing:
                blocked = True
                break

        successor, found_gaps, succ_blocked = _scan_rollout_successor(
            sessions_dir, thread_id, cur_path, current_missing=missing
        )
        for gap in found_gaps:
            if gap not in gaps:
                gaps.append(gap)
        if succ_blocked:
            blocked = True
        if partial and not missing:
            if successor is not None:
                blocked = True
            break
        if successor is None:
            if missing:
                blocked = True
            break
        cur_path = successor
        cur_offset = 0
        cur_cursor = None

    has_gap = blocked or bool(gaps)
    return has_gap, gaps, unseen_human, bridge_tags


def cmd_send(args: argparse.Namespace) -> int:
    if args.agent is None:
        args.tag = args.tag or uuid.uuid4().hex
    codex_home = Path(_expand_and_clean_path(args.codex_home))
    sessions_dir = (
        Path(_expand_and_clean_path(args.sessions_dir))
        if args.sessions_dir
        else default_sessions_dir(codex_home)
    )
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
        sync_cursor = _load_sync_cursor_arg(args)
        cmd = _prepare_queue(args)
    except (OSError, ValueError) as exc:
        _emit_json({**response, "status": "error", "error": str(exc)})
        return 2

    check_inputs = sync_cursor is not None or args.offset >= 0
    allow_interrupted = bool(getattr(args, "allow_interrupted", False))
    queue_result = None
    queue_rc = 1
    ready_parser = None
    resync_reason = None
    refusal = {}
    unseen_human_count = 0
    inspect_gaps: list[dict] = []

    def dispatch(parser: IncrementalParser, deadline: float | None, blocked: bool) -> bool:
        nonlocal queue_result, queue_rc, ready_parser, resync_reason, unseen_human_count, inspect_gaps
        ready_parser = parser
        if parser.target_seen:
            queue_result = {
                "status": "not_attempted",
                "enqueued": False,
                "error": "The tag is already in this rollout. Continue it with watch.",
            }
            return False
        if blocked or parser.source_truncated:
            resync_reason = "rollout_gap"
            queue_result = {
                "status": "not_attempted",
                "enqueued": False,
                "error": "The rollout changed or is blocked. Resolve the gap before sending.",
            }
            return False
        if not allow_interrupted or args.require_sandbox:
            last_info = _inspect_last_turn_state(sessions_dir, args.thread, fallback_path=parser.path)
            sandbox = last_info.get("last_sandbox")
            if args.require_sandbox:
                response.update(required_sandbox=args.require_sandbox, observed_sandbox=sandbox)
                if sandbox != args.require_sandbox:
                    refusal.update(
                        status="sandbox_mismatch" if sandbox else "sandbox_unknown",
                        error="The observed sandbox does not match the requirement." if sandbox else
                              "Could not verify the thread's sandbox. Check Codex App before sending.",
                    )
            if not refusal and not allow_interrupted and last_info.get("queue_likely_paused"):
                diagnosis = _queue_pause_diagnosis("queued", last_info)
                refusal.update(status="queue_paused_likely", reason="last_turn_interrupted",
                               diagnosis=diagnosis, error=diagnosis, **last_info)
            if refusal:
                queue_result = {"status": "not_attempted", "enqueued": False, "error": refusal["error"]}
                return False

        # Read the unsynced tail last, after the potentially long turn-state scan.
        if check_inputs:
            origin_path = Path(sync_cursor["path"]) if sync_cursor is not None else parser.initial_path
            origin_offset = sync_cursor["offset"] if sync_cursor is not None else parser.initial_offset
            has_gap, found_gaps, unseen, bridge_tags = _inspect_rollout_since_cursor(
                sessions_dir,
                args.thread,
                origin_path,
                origin_offset,
                start_cursor=sync_cursor,
            )
            inspect_gaps = found_gaps
            if has_gap:
                resync_reason = "rollout_gap"
                queue_result = {
                    "status": "not_attempted",
                    "enqueued": False,
                    "error": "Rollout changed, rotated across a compressed shard, or has a gap since the supplied cursor. Run sync before sending.",
                }
                return False
            if unseen > 0:
                unseen_human_count = unseen
                resync_reason = "unseen_human_messages"
                queue_result = {
                    "status": "not_attempted",
                    "enqueued": False,
                    "error": f"Detected {unseen} new desktop/human message(s) since last sync. Run sync before sending.",
                }
                return False
            if bridge_tags:
                if args.tag in bridge_tags:
                    error = "This tag already appears in the rollout. Inspect its status before sending."
                else:
                    resync_reason = "unseen_agent_messages"
                    response["unseen_agent_messages"] = len(bridge_tags)
                    error = "Another bridge message arrived after sync. Run sync before sending."
                queue_result = {"status": "not_attempted", "enqueued": False, "error": error}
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

    rc, watched = _run_watch(
        args,
        on_ready=dispatch,
        sync_cursor=sync_cursor,
        abort_on_gap=True,
    )
    response.update(watched)
    response["correlation_id"] = args.tag
    response["queue"] = queue_result
    if inspect_gaps:
        merged_gaps = list(response.get("gaps") or [])
        for g in inspect_gaps:
            if g not in merged_gaps:
                merged_gaps.append(g)
        response["gaps"] = merged_gaps
        response["gap"] = True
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
        if refusal:
            response.update(refusal)
            rc = 2
        elif resync_reason is not None:
            response.update(
                status="resync_required",
                reason=resync_reason,
                unseen_human_messages=unseen_human_count,
                error=queue_result.get("error"),
            )
            if resync_reason == "rollout_gap":
                response["gap"] = True
                response["blocked"] = True
            rc = 2
        elif queue_result["enqueued"] is False:
            response.update(status="error", error=queue_result.get("error"))
            rc = queue_rc or 1
        elif response["resume_state"] is None and response["status"] == "error" and ready_parser is not None:
            # If the native wait fails after dispatch, preserve the last parsed position.
            response["resume_state"] = ready_parser.resume_state()
            response["end_offset"] = ready_parser.offset
            response["rollout_path"] = str(ready_parser.path)
    if response["enqueued"] is False:
        response["resume_state"] = None
    elif response.get("status") == "timeout" and not response.get("target_seen"):
        if response["enqueued"] is True:
            fallback_p = Path(response["rollout_path"]) if response.get("rollout_path") else None
            timeout_last = _inspect_last_turn_state(sessions_dir, args.thread, fallback_path=fallback_p)
            response.update(timeout_last)
            response["diagnosis"] = _queue_pause_diagnosis("queued", timeout_last)
        else:
            response["diagnosis"] = "Delivery is uncertain. Check the original tag before retrying."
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

    p_resolve = sub.add_parser("resolve-model", help="Check a model and effort without creating or resuming a thread")
    p_resolve.add_argument("--model", required=True, help="GPT, a model name or slug, or Codex for the current default")
    p_resolve.add_argument("--effort", help="Explicit reasoning level")
    p_resolve.add_argument("--cwd", help="Target project path (omit for Recent)")
    p_resolve.add_argument("--thread", help="Check whether this existing thread can be reused")
    p_resolve.add_argument("--codex-home", default=str(default_codex_home()))
    p_resolve.add_argument("--codex-bin", default=None)
    p_resolve.set_defaults(func=cmd_resolve_model)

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
    p_new.add_argument("--agent", help="Sending host for the message marker and default title prefix")
    p_new.add_argument("--tag", type=_tag_argument, help="First-turn correlation tag (generated with --agent)")
    prefix = p_new.add_mutually_exclusive_group()
    prefix.add_argument("--prefix", help="Custom label for this new thread, e.g. Claude")
    prefix.add_argument("--no-prefix", action="store_true", help="Use the title exactly as supplied without a host label")
    p_new.add_argument("--prompt", default=None)
    p_new.add_argument("--message-file", default=None)
    p_new.add_argument(
        "--init-only",
        action="store_true",
        help="Initialize a clean desktop-eligible thread with a minimal confirmation turn so heavy prompts can be sent via send + watch",
    )
    p_new.add_argument(
        "--sandbox",
        default="read-only",
        choices=["read-only", "workspace-write", "danger-full-access"],
    )
    p_new.add_argument("--model", default=None)
    p_new.add_argument(
        "--effort",
        "--reasoning-effort",
        dest="effort",
        default=None,
        help="Reasoning effort override (e.g. low, medium, high, xhigh, max, ultra)",
    )
    p_new.add_argument(
        "--backend",
        default="auto",
        choices=["auto", "app-server", "exec"],
        help="Creation backend: auto prefers the short-lived stdio App Server and can fall back to exec",
    )
    p_new.add_argument(
        "--timeout",
        type=_finite_duration,
        default=600.0,
        help="First-turn deadline in seconds (default: 600; 0: unlimited without mid-turn interrupt)",
    )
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

    for name, description in (("recent", "Find Codex threads by creating or participating host"),
                              ("pending", "Check unfinished tagged turns and available queues without sending")):
        discovery = sub.add_parser(name, help=description)
        discovery.add_argument("--agent", type=_normalize_agent, help="Host ID, e.g. claude-code or pi")
        discovery.add_argument("--cwd", help="Require this exact workspace path")
        if name == "recent":
            discovery.add_argument("--search", help="Match a title or tagged request on this page")
        else:
            discovery.set_defaults(search=None)
        discovery.add_argument("--limit", type=int, default=5 if name == "recent" else 20, help="Threads to inspect")
        discovery.add_argument("--skip", type=int, default=0, help="Candidate threads to skip")
        discovery.add_argument("--deep", action="store_true", help="Inspect all readable records in this page instead of the last 512 KiB per thread")
        discovery.add_argument("--codex-home", default=str(default_codex_home()))
        discovery.add_argument("--sessions-dir")
        if name == "pending":
            discovery.add_argument("--codex-bin")
            discovery.add_argument("--no-queue", action="store_true", help="Use local history only")
            discovery.add_argument("--timeout", type=_finite_duration, default=10.0, help="Queue lookup budget in seconds")
        discovery.set_defaults(func=cmd_discover)

    p_list = sub.add_parser("list", help="List recent local Codex threads")
    p_list.add_argument("--codex-home", default=str(default_codex_home()))
    p_list.add_argument("--sessions-dir", default=None)
    p_list.add_argument("--codex-bin", default=None)
    p_list.add_argument("--cwd", default=None, help="Filter threads by exact workspace path")
    p_list.add_argument("--search", default=None, help="Case-insensitive substring filter across title, project, path, ID, or first message")
    p_list.add_argument("--skip", type=int, default=0, help="Number of matched threads to skip for pagination")
    p_list.add_argument("--include-subagents", action="store_true")
    p_list.add_argument("--limit", type=int, default=8)
    p_list.set_defaults(func=cmd_list)

    p_history = sub.add_parser("history", help="Read recent turns and metadata for an existing Codex thread")
    p_history.add_argument("--thread", required=True)
    p_history.add_argument("--turns", type=int, default=5, help="Maximum recent user turns to return (0: unlimited)")
    p_history.add_argument("--max-messages", type=int, default=20, help="Maximum messages to return (0: unlimited)")
    p_history.add_argument("--rollout-only", action="store_true", help="Skip app-server read and inspect local rollout files only")
    p_history.add_argument("--timeout", type=_finite_duration, default=15.0)
    p_history.add_argument("--codex-home", default=str(default_codex_home()))
    p_history.add_argument("--sessions-dir", default=None)
    p_history.add_argument("--codex-bin", default=None)
    p_history.set_defaults(func=cmd_history)

    p_status = sub.add_parser("status", help="Diagnose a single delivery or tagged turn without blocking or taking a writer lock")
    p_status.add_argument("--thread", required=True)
    p_status.add_argument("--tag", type=_tag_argument, default=None, help="Correlation tag to inspect")
    p_status.add_argument("--queue-id", default=None, help="Optional queue receipt ID returned by queue or send")
    p_status.add_argument("--path", default=None)
    p_status.add_argument("--offset", type=int, default=None)
    status_cursor = p_status.add_mutually_exclusive_group()
    status_cursor.add_argument("--cursor", help="Cursor JSON returned by find or sync")
    status_cursor.add_argument("--cursor-file", help="UTF-8 file containing cursor JSON from find or sync")
    p_status.add_argument("--timeout", type=_finite_duration, default=10.0)
    p_status.add_argument("--codex-home", default=str(default_codex_home()))
    p_status.add_argument("--sessions-dir", default=None)
    p_status.add_argument("--codex-bin", default=None)
    p_status.set_defaults(func=cmd_status)

    p_recover = sub.add_parser("recover", help="Check or wait for an existing tagged delivery without resending")
    p_recover.add_argument("--thread", required=True)
    p_recover.add_argument("--tag", type=_tag_argument, required=True)
    p_recover.add_argument("--queue-id", help="Optional original queue receipt ID")
    p_recover.add_argument("--wait", type=_finite_duration, default=0.0, help="Seconds to listen after checking (0: check only)")
    p_recover.add_argument("--codex-home", default=str(default_codex_home()))
    p_recover.add_argument("--sessions-dir")
    p_recover.add_argument("--codex-bin")
    p_recover.set_defaults(func=cmd_recover, timeout=10.0, path=None, offset=None)

    p_find = sub.add_parser("find", help="Find rollout history and a complete-line cursor")
    p_find.add_argument("--thread", required=True)
    p_find.add_argument("--codex-home", default=str(default_codex_home()))
    p_find.add_argument("--sessions-dir", default=None)
    p_find.add_argument("--codex-bin", default=None)
    p_find.set_defaults(func=cmd_find)

    p_queue = sub.add_parser("queue", help="Enqueue a message to a Codex thread")
    p_queue.add_argument("--thread", required=True)
    p_queue.add_argument("--agent", help="Sending host for the queued message marker")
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
    p_send.add_argument("--agent", help="Sending host for the queued message marker")
    message = p_send.add_mutually_exclusive_group(required=True)
    message.add_argument("--message")
    message.add_argument("--message-file", help="UTF-8 prompt file")
    p_send.add_argument("--tag", type=_tag_argument, help="Unique correlation tag (generated when omitted)")
    p_send.add_argument("--path", help="Explicit rollout path for the thread")
    p_send.add_argument("--offset", type=int, default=-1, help="Start byte offset; default uses the last complete line")
    send_cursor = p_send.add_mutually_exclusive_group()
    send_cursor.add_argument("--cursor", help="Cursor JSON returned by find or sync for pre-send integrity verification")
    send_cursor.add_argument("--cursor-file", help="UTF-8 file containing cursor JSON from find or sync")
    p_send.add_argument("--remote", help="Codex app-server endpoint")
    p_send.add_argument("--resume", action="store_true", help="Ask Codex to resume an unloaded thread")
    p_send.add_argument(
        "--require-sandbox", choices=["read-only", "workspace-write", "danger-full-access"],
        help="Only enqueue if the last observed sandbox matches this mode",
    )
    p_send.add_argument(
        "--allow-interrupted",
        action="store_true",
        help="Allow enqueuing after an interrupted turn even though the queue may be paused",
    )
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
