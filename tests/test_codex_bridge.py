"""Regression tests for the Codex Desktop bridge."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import select
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

_ADJACENT_BRIDGE = Path(__file__).with_name("codex_bridge.py")
_REPOSITORY_BRIDGE = Path(__file__).resolve().parents[1] / "skills/codex-collaboration/scripts/codex_bridge.py"
BRIDGE_PATH = Path(os.environ.get(
    "CODEX_BRIDGE_SCRIPT", _REPOSITORY_BRIDGE if _REPOSITORY_BRIDGE.is_file() else _ADJACENT_BRIDGE,
))
spec = importlib.util.spec_from_file_location("codex_bridge", BRIDGE_PATH)
assert spec and spec.loader
cb = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = cb
spec.loader.exec_module(cb)


_WATCH_SUPPORTED = sys.platform in ("win32", "linux") or hasattr(select, "kqueue")
_ASYNC_WRITER = """
import json
from pathlib import Path
import sys
import time

for delay, destination, data in json.loads(sys.argv[1]):
    time.sleep(delay)
    path = Path(destination)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("ab") as stream:
        stream.write(bytes.fromhex(data))
"""
_APP_SERVER_STUB = """
import json
from pathlib import Path
import sys
import time

scenario, marker, thread_id = sys.argv[1:]

def reply(request, **fields):
    print(json.dumps({"id": request["id"], **fields}), flush=True)

for raw in sys.stdin.buffer:
    request = json.loads(raw)
    method = request["method"]
    if method == "initialize":
        reply(request, result={})
    elif method == "thread/start":
        if scenario == "unsupported":
            reply(request, error={"code": -32601, "message": "Method not found"})
        else:
            Path(marker).write_text("received", encoding="utf-8")
            if scenario == "disconnected":
                sys.exit(0)
            reply(request, result={"thread": {"id": thread_id, "source": "vscode"}})
            # Leave the pipe open but stop reading so a large request fills it.
            time.sleep(8)
            sys.exit(0)
"""


def _run_cli(argv: list[str]) -> tuple[int, dict]:
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        parser = cb.build_parser()
        args = parser.parse_args(argv)
        rc = args.func(args)
    out = buf.getvalue().strip()
    return rc, json.loads(out)


def _jsonl(*objs) -> bytes:
    return ("\n".join(json.dumps(o, ensure_ascii=False) for o in objs) + "\n").encode("utf-8")


def _event(kind: str, **fields: object) -> dict:
    return {"type": "event_msg", "payload": {"type": kind, **fields}}


def _message(role: str, text: str) -> dict:
    payload = {"type": "message", "role": role, "content": text}
    if role == "assistant":
        payload["phase"] = "final_answer"
    return {"type": "response_item", "payload": payload}


def _append(rollout: Path, *events: dict) -> None:
    with rollout.open("ab") as stream:
        stream.write(_jsonl(*events))


class CodexBridgeRegressionTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()
        self.codex_home = self.root / "codex_home"
        self.sessions = self.codex_home / "sessions" / "2026" / "12" / "06"
        self.sessions.mkdir(parents=True, exist_ok=True)
        self.real_executable_lookup = cb.find_codex_exe
        executable_lookup = mock.patch.object(cb, "find_codex_exe", return_value=None)
        executable_lookup.start()
        self.addCleanup(executable_lookup.stop)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def run_bridge(self, command: str, *args: str) -> tuple[int, dict]:
        return _run_cli([command, "--codex-home", str(self.codex_home), *args])

    @contextlib.contextmanager
    def observe_native_watch(self):
        # Wrap only OS calls. Registration, delivery and resource ownership remain native.
        registered = []
        if sys.platform == "win32":
            kernel = cb._load_kernel32()
            create_file = kernel.CreateFileW
            create_event = kernel.CreateEventW
            watch_dir = kernel.ReadDirectoryChangesW
            closed = kernel.CloseHandle
            handles = []

            def opened(create, *args):
                handle = create(*args)
                handles.append(handle)
                return handle

            def arm(*args):
                result = watch_dir(*args)
                if result or cb.ctypes.get_last_error() == cb.ERROR_IO_PENDING:
                    registered.append(args[0])
                return result

            with mock.patch.object(cb, "_load_kernel32", return_value=kernel), \
                 mock.patch.object(kernel, "CreateFileW", side_effect=lambda *args: opened(create_file, *args)), \
                 mock.patch.object(kernel, "CreateEventW", side_effect=lambda *args: opened(create_event, *args)), \
                 mock.patch.object(kernel, "ReadDirectoryChangesW", side_effect=arm), \
                 mock.patch.object(kernel, "CloseHandle", wraps=closed) as close:
                yield registered
            self.assertTrue(handles)
            self.assertCountEqual([call.args[0] for call in close.call_args_list], handles)
        elif sys.platform == "linux":
            libc = cb._load_linux_libc()
            with mock.patch.object(cb, "_load_linux_libc", return_value=libc), \
                 mock.patch.object(libc, "inotify_init1", wraps=libc.inotify_init1) as init:
                arm = libc.inotify_add_watch

                def add_watch(fd, *args):
                    descriptor = arm(fd, *args)
                    if descriptor >= 0:
                        registered.append(fd)
                    return descriptor

                with mock.patch.object(libc, "inotify_add_watch", side_effect=add_watch):
                    yield registered
            init.assert_called_once()
            self.assertTrue(registered)
            with self.assertRaises(OSError):
                os.fstat(registered[0])
        else:
            kernel = select.kqueue()
            observed = mock.Mock(wraps=kernel)

            def control(changes, *args):
                result = kernel.control(changes, *args)
                if changes:
                    registered.extend(change.ident for change in changes)
                return result

            observed.control.side_effect = control
            try:
                with mock.patch.object(select, "kqueue", return_value=observed):
                    yield registered
                observed.close.assert_called_once()
                self.assertTrue(kernel.closed)
                for fd in set(registered):
                    with self.assertRaises(OSError):
                        os.fstat(fd)
            finally:
                if not kernel.closed:
                    kernel.close()

    @contextlib.contextmanager
    def macos_codex_layout(self, *executables: Path, path_exe: Path | None = None):
        available = set(executables)
        with mock.patch.object(cb.sys, "platform", "darwin"), \
             mock.patch.object(cb.Path, "home", return_value=self.root), \
             mock.patch.object(cb.Path, "is_file", autospec=True, side_effect=available.__contains__), \
             mock.patch.object(cb.os, "access", side_effect=lambda path, mode: mode == os.X_OK and path in available), \
             mock.patch.object(cb.shutil, "which", return_value=str(path_exe) if path_exe else None), \
             mock.patch.object(cb, "find_codex_exe", self.real_executable_lookup), \
             mock.patch.dict(cb.os.environ):
            cb.os.environ.pop("CODEX_BIN", None)
            yield

    def write_rollout(self, thread_id: str, *events: dict) -> Path:
        rollout = self.sessions / f"rollout-2026-12-06T11-00-00-{thread_id}.jsonl"
        rollout.write_bytes(_jsonl(
            {"type": "session_meta", "payload": {"id": thread_id, "cwd": str(self.root)}},
            *events,
        ))
        return rollout

    @contextlib.contextmanager
    def async_writes(self, *writes: tuple[float, Path, bytes]):
        schedule = json.dumps([(delay, str(path), data.hex()) for delay, path, data in writes])
        writer = subprocess.Popen(
            [sys.executable, "-B", "-c", _ASYNC_WRITER, schedule],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        try:
            yield
            _, stderr = writer.communicate(timeout=5)
            self.assertEqual(writer.returncode, 0, stderr.decode("utf-8", errors="replace"))
        finally:
            if writer.poll() is None:
                writer.kill()
                writer.communicate(timeout=5)

    @staticmethod
    def reap_child(child: subprocess.Popen) -> None:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=5)
        for stream in (child.stdin, child.stdout, child.stderr):
            if stream is not None and not stream.closed:
                stream.close()

    def test_p1_1_correlation_prevents_turn_mixup_and_path_validation(self) -> None:
        tid_a = "01a20000-0000-7000-8000-00000000000a"
        tid_b = "01a20000-0000-7000-8000-00000000000b"
        rollout_a = self.sessions / f"rollout-2026-12-06T10-00-00-{tid_a}.jsonl"
        rollout_b = self.sessions / f"rollout-2026-12-06T10-00-01-{tid_b}.jsonl"

        rollout_b.write_bytes(_jsonl({"type": "session_meta", "payload": {"id": tid_b, "cwd": str(self.root)}}))

        # Explicit --path mismatch rejected by both sync and watch
        rc, res = _run_cli(["sync", "--thread", tid_a, "--path", str(rollout_b), "--offset", "0", "--codex-home", str(self.codex_home)])
        self.assertEqual(rc, 2)
        self.assertEqual(res["status"], "thread_mismatch")
        self.assertEqual(res["actual_thread_id"], tid_b)

        rc, res = _run_cli(["watch", "--thread", tid_a, "--path", str(rollout_b), "--offset", "0", "--timeout", "1", "--codex-home", str(self.codex_home)])
        self.assertEqual(rc, 2)
        self.assertEqual(res["status"], "thread_mismatch")

        # Turn correlation skips unrelated desktop turn and captures exact bridge turn
        meta_line = _jsonl({"type": "session_meta", "payload": {"id": tid_a, "cwd": str(self.root)}})
        desktop_turn = _jsonl(
            _event("task_started", turn_id="t-desktop"),
            {"type": "response_item", "payload": {"type": "message", "role": "user", "content": "desktop question"}},
            {"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "t-desktop", "last_agent_message": "desktop answer"}},
        )
        bridge_turn = _jsonl(
            _event("task_started", turn_id="t-bridge"),
            {"type": "response_item", "payload": {"type": "message", "role": "user", "content": "[codex-bridge-turn:tag-42]\nbridge question"}},
            {"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "t-bridge", "last_agent_message": "bridge answer"}},
        )
        after_human = _jsonl(
            {"type": "response_item", "payload": {"type": "message", "role": "user", "content": "human follow-up right after"}},
        )
        rollout_a.write_bytes(meta_line + desktop_turn + bridge_turn + after_human)

        parser = cb.IncrementalParser(tid_a, rollout_a, len(meta_line), correlation_id="tag-42")
        res = parser.consume_available()
        self.assertIsNotNone(res)
        assert res is not None
        self.assertEqual(res["status"], "completed")
        self.assertEqual(res["reply"], "bridge answer")
        self.assertEqual(res["skipped_unrelated_turns"], 1)
        # P1-2: Exact byte cursor stops BEFORE `after_human`!
        expected_end = len(meta_line) + len(desktop_turn) + len(bridge_turn)
        self.assertEqual(res["end_offset"], expected_end)

        # Verify sync from end_offset captures `after_human` without loss
        rc, sres = _run_cli([
            "sync", "--thread", tid_a, "--path", str(rollout_a),
            "--offset", str(res["end_offset"]), "--codex-home", str(self.codex_home)
        ])
        self.assertEqual(rc, 0)
        self.assertEqual(sres["message_count"], 1)
        self.assertEqual(sres["messages"][0]["text"], "human follow-up right after")
        self.assertEqual(sres["messages"][0]["origin"], "desktop_or_human")

    def test_sync_collapses_input_copies_but_keeps_distinct_interjections(self) -> None:
        tid = "01a20000-0000-7000-8000-000000000191"
        tagged = "[codex-bridge-turn:pi.one]\nreview"

        def item(identifier, text):
            return _event("item_completed", item={"type": "UserMessage", "id": identifier,
                                                  "content": [{"type": "Text", "text": text}]})

        self.write_rollout(
            tid, _event("task_started", turn_id="a"),
            _message("user", tagged), _event("user_message", message=tagged), item("one", tagged),
            _event("user_message", message="keep this", message_id="two"), item("two", "keep this"),
            item("three", "keep this"), _event("user_message", message="also this"),
            _event("task_complete", turn_id="a"), _event("task_started", turn_id="b"), item("two", "keep this"),
        )
        _, synced = self.run_bridge("sync", "--thread", tid, "--offset", "0")
        self.assertEqual([m["text"] for m in synced["messages"]],
                         ["review", "keep this", "keep this", "also this", "keep this"])
        self.assertEqual(synced["messages"][0]["agent"], "pi")
        _, history = self.run_bridge("history", "--thread", tid, "--turns", "1")
        self.assertEqual([m["turn_id"] for m in history["messages"]], ["b"])

    def test_p1_2_sync_partial_line_and_pagination_and_null_json(self) -> None:
        tid = "01a20000-0000-7000-8000-00000000000c"
        rollout = self.sessions / f"rollout-2026-12-06T10-01-00-{tid}.jsonl"

        part1 = _jsonl(
            {"type": "session_meta", "payload": {"id": tid, "cwd": str(self.root)}},
            None,  # P2-2: valid JSON `null` line must not crash
            {"type": "response_item", "payload": {"type": "message", "role": "user", "content": "msg-1"}},
            {"type": "response_item", "payload": {"type": "message", "role": "assistant", "phase": "final_answer", "content": "msg-2"}},
            {"type": "response_item", "payload": {"type": "message", "role": "user", "content": "msg-3"}},
        )
        partial_tail = b'{"type":"response_item","payload":{"type":"message","role":"user","content":"msg-4'
        rollout.write_bytes(part1 + partial_tail)

        # Page 1: max 2 messages
        rc, r1 = _run_cli(["sync", "--thread", tid, "--path", str(rollout), "--offset", "0", "--max-messages", "2", "--codex-home", str(self.codex_home)])
        self.assertEqual(rc, 0)
        self.assertTrue(r1["has_more"])
        self.assertEqual([m["text"] for m in r1["messages"]], ["msg-1", "msg-2"])

        # Page 2: picks up msg-3 and stops BEFORE incomplete partial_tail
        rc, r2 = _run_cli(["sync", "--thread", tid, "--path", str(rollout), "--offset", str(r1["end_offset"]), "--max-messages", "2", "--codex-home", str(self.codex_home)])
        self.assertEqual(rc, 0)
        self.assertFalse(r2["has_more"])
        self.assertEqual([m["text"] for m in r2["messages"]], ["msg-3"])
        self.assertEqual(r2["end_offset"], len(part1))

        # Complete partial_tail and sync again -> msg-4 arrives intact
        with rollout.open("ab") as f:
            f.write(b'"}}\n')
        rc, r3 = _run_cli(["sync", "--thread", tid, "--path", str(rollout), "--offset", str(r2["end_offset"]), "--max-messages", "5", "--codex-home", str(self.codex_home)])
        self.assertEqual(rc, 0)
        self.assertEqual([m["text"] for m in r3["messages"]], ["msg-4"])

    def test_p1_3_shard_rotation_drains_old_shard_first_and_relocates(self) -> None:
        tid = "01a20000-0000-7000-8000-00000000000d"
        old_shard = self.sessions / f"rollout-2026-12-06T10-00-00-{tid}.jsonl"
        new_shard = self.sessions / f"rollout-2026-12-06T10-05-00-{tid}.jsonl"

        old_shard.write_bytes(_jsonl(
            {"type": "session_meta", "payload": {"id": tid, "cwd": str(self.root)}},
            {"type": "response_item", "payload": {"type": "message", "role": "user", "content": "old-tail-msg"}},
        ))
        new_shard.write_bytes(_jsonl(
            {"type": "session_meta", "payload": {"id": tid, "cwd": str(self.root)}},
            {"type": "response_item", "payload": {"type": "message", "role": "assistant", "phase": "final_answer", "content": "new-shard-msg"}},
        ))
        now = time.time()
        os.utime(old_shard, (now - 10, now - 10))
        os.utime(new_shard, (now, now))

        rc, res = _run_cli(["sync", "--thread", tid, "--path", str(old_shard), "--offset", "0", "--codex-home", str(self.codex_home)])
        self.assertEqual(rc, 0)
        self.assertTrue(res["rotated"])
        self.assertEqual([m["text"] for m in res["messages"]], ["old-tail-msg", "new-shard-msg"])
        self.assertEqual(Path(res["rollout_path"]).resolve(), new_shard.resolve())

        # Relocate when explicit --path vanishes
        missing = self.sessions / f"rollout-2026-12-06T09-00-00-{tid}.jsonl"
        rc, r_rel = _run_cli(["sync", "--thread", tid, "--path", str(missing), "--offset", "123", "--codex-home", str(self.codex_home)])
        self.assertEqual(rc, 0)
        self.assertTrue(r_rel["relocated"])
        self.assertEqual(Path(r_rel["rollout_path"]).resolve(), new_shard.resolve())

    def test_p1_5_multi_root_project_match_and_p2_1_bad_json_and_win_prefix(self) -> None:
        state_file = self.codex_home / ".codex-global-state.json"
        secondary_root = self.root / "secondary"
        state_file.write_text("{broken json", encoding="utf-8")
        rc, err_res = self.run_bridge("projects", "--match", str(secondary_root))
        self.assertEqual(rc, 2)
        self.assertEqual(err_res["status"], "error")
        self.assertEqual(err_res["state_status"], "invalid_json")

        state_file.write_text(json.dumps({
            "local-projects": {
                "p1": {"id": "p1", "name": "双根项目", "rootPaths": [
                    str(self.root / "primary"), str(secondary_root),
                ]}
            },
            "project-order": ["p1"]
        }, ensure_ascii=False), encoding="utf-8")
        match_path = str(secondary_root)
        if os.name == "nt":
            match_path = "\\\\?\\" + match_path
        rc, ok_res = self.run_bridge("projects", "--match", match_path)
        self.assertEqual(rc, 0)
        self.assertEqual(ok_res["match_count"], 1)
        self.assertTrue(ok_res["auto_select"])
        self.assertIsNotNone(ok_res["matched_project"])
        self.assertEqual(Path(ok_res["matched_project"]["root_path"]), secondary_root)

    def test_projects_does_not_auto_select_ambiguous_root(self) -> None:
        projects = {key: {"id": key, "name": key, "rootPaths": [str(self.root)]} for key in ("p1", "p2")}
        (self.codex_home / ".codex-global-state.json").write_text(
            json.dumps({"local-projects": projects, "project-order": list(projects)}), encoding="utf-8"
        )
        rc, result = self.run_bridge("projects", "--match", str(self.root))
        self.assertEqual(rc, 0)
        self.assertEqual(result["match_count"], 2)
        self.assertFalse(result["auto_select"])
        self.assertIsNone(result["matched_project"])

    def test_p1_6_open_project_timeout_is_honest(self) -> None:
        fake_dir = self.root / "new_proj"
        with mock.patch.object(cb, "find_codex_exe", return_value=Path("codex.exe")), \
             mock.patch.object(cb, "_supports_app_command", return_value=True), \
             mock.patch.dict(os.environ, {"DISPLAY": ":0"}), \
             mock.patch.object(cb.subprocess, "run", side_effect=subprocess.TimeoutExpired(cmd=["codex"], timeout=5)):
            rc, res = _run_cli(["open-project", "--path", str(fake_dir), "--codex-home", str(self.codex_home), "--timeout", "5"])
        self.assertEqual(rc, 1)
        self.assertEqual(res["status"], "timeout")
        self.assertFalse(res["registered"])
        self.assertIsNone(res["returncode"])

    def test_open_project_rejects_unbounded_verify_wait_before_creating_directory(self) -> None:
        for value in ("inf", "nan"):
            with self.subTest(value=value):
                target = self.root / f"new-project-{value}"
                with mock.patch.object(cb.subprocess, "run") as process, \
                     contextlib.redirect_stderr(io.StringIO()) as stderr:
                    with self.assertRaises(SystemExit) as rejected:
                        self.run_bridge("open-project", "--path", str(target), "--verify-wait", value)
                self.assertEqual(rejected.exception.code, 2)
                self.assertIn("duration must be finite", stderr.getvalue())
                self.assertFalse(target.exists())
                process.assert_not_called()

    def test_git_init_timeout_reports_that_desktop_was_not_launched(self) -> None:
        target = self.root / "project"
        timed_out = subprocess.TimeoutExpired(cmd=["git", "init"], timeout=0.5)
        with mock.patch.object(cb.subprocess, "run", side_effect=timed_out) as process:
            rc, result = self.run_bridge(
                "open-project", "--path", str(target), "--git-init", "--timeout", "0.5",
            )
        self.assertEqual(rc, 2)
        self.assertEqual(result["status"], "error")
        self.assertEqual(result["stage"], "git_init")
        self.assertTrue(result["created_dir"])
        self.assertFalse(result["git_initialized"])
        self.assertFalse(result["registered"])
        process.assert_called_once()
        self.assertEqual(process.call_args.args[0], ["git", "init"])
        self.assertEqual(process.call_args.kwargs["cwd"], str(target))
        self.assertEqual(process.call_args.kwargs["timeout"], 0.5)

    def test_p1_7_compressed_rollout_detection(self) -> None:
        tid = "01a20000-0000-7000-8000-00000000000e"
        zst = self.sessions / f"rollout-2026-12-06T10-00-00-{tid}.jsonl.zst"
        zst.write_bytes(b"fake-zst")
        rc, res = _run_cli(["find", "--thread", tid, "--codex-home", str(self.codex_home)])
        self.assertEqual(rc, 2)
        self.assertEqual(res["status"], "compressed")
        self.assertTrue(res["compressed_path"].endswith(".jsonl.zst"))

    def test_new_timeout_preserves_thread_id_from_byte_output(self) -> None:
        tid = "01a20000-0000-7000-8000-00000000000f"
        timeout_exc = subprocess.TimeoutExpired(
            cmd=["codex", "exec"],
            timeout=10,
            output=f'{{"type":"thread.started","thread_id":"{tid}"}}\n'.encode("utf-8"),
            stderr=b"",
        )
        with mock.patch.object(cb, "find_codex_exe", return_value=Path("codex.exe")), \
             mock.patch.object(cb.subprocess, "run", side_effect=timeout_exc):
            rc, res = _run_cli(["new", "--cwd", str(self.root), "--prompt", "hi", "--codex-home", str(self.codex_home), "--timeout", "10"])
        self.assertEqual(rc, 1)
        self.assertEqual(res["status"], "timeout")
        self.assertEqual(res["thread_id"], tid)

    def test_list_limit_zero_with_an_available_thread(self) -> None:
        tid = "01a20000-0000-7000-8000-00000000000f"
        self.write_rollout(tid)
        rc, available = self.run_bridge("list", "--limit", "1")
        self.assertEqual(rc, 0)
        self.assertEqual([entry["thread_id"] for entry in available["threads"]], [tid])
        rc, limited = self.run_bridge("list", "--limit", "0")
        self.assertEqual(rc, 0)
        self.assertEqual(limited["threads"], [])

    @unittest.skipUnless(_WATCH_SUPPORTED, "send requires a native file-event backend")
    def test_send_arms_native_listener_before_queue_and_keeps_an_immediate_reply(self) -> None:
        tid = "01a20000-0000-7000-8000-000000000101"
        queue_id = "01a20000-0000-7000-8000-000000000102"
        rollout = self.write_rollout(tid)
        executable = self.root / ("codex.exe" if os.name == "nt" else "codex")
        tag = "send-immediate"
        with self.observe_native_watch() as registered:
            def queue_with_immediate_reply(command, **_options):
                self.assertTrue(registered, "the native listener must be armed when the CLI is called")
                self.assertEqual(command[1:4], ["queue", "--thread", tid])
                recorded_input = command[command.index("--message") + 1]
                self.assertEqual(recorded_input, f"[codex-bridge-turn:{tag}]\nfast request")
                _append(
                    rollout,
                    _event("task_started", turn_id="fast"),
                    {"type": "turn_context", "payload": {
                        "turn_id": "fast", "model": "gpt-5", "effort": "low",
                        "sandbox_policy": {"type": "workspace-write"}, "approval_policy": "on-request",
                    }},
                    _message("user", recorded_input),
                    {"type": "turn_context", "payload": {
                        "turn_id": "other", "model": "gpt-other", "effort": "high",
                        "sandbox_policy": {"type": "read-only"}, "approval_policy": "never",
                    }},
                    _event("task_complete", turn_id="fast", last_agent_message="immediate reply", duration_ms=431),
                )
                return subprocess.CompletedProcess(
                    command, 0, f"Queued message {queue_id} for thread {tid}.\n", ""
                )

            with mock.patch.object(cb, "find_codex_exe", return_value=executable), \
                 mock.patch.object(cb.subprocess, "run", side_effect=queue_with_immediate_reply) as queue:
                rc, result = self.run_bridge(
                    "send", "--thread", tid, "--message", "fast request", "--tag", tag, "--timeout", "5"
                )
        queue.assert_called_once()
        self.assertEqual(rc, 0, result)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["reply"], "immediate reply")
        self.assertEqual(result["effective_model"], "gpt-5")
        self.assertEqual(result["effective_reasoning_effort"], "low")
        self.assertEqual(result["effective_sandbox"], "workspace-write")
        self.assertEqual(result["effective_approval_policy"], "on-request")
        self.assertEqual(result["duration_ms"], 431)
        self.assertEqual(result["correlation_id"], tag)
        self.assertTrue(result["enqueued"])
        self.assertEqual(result["queue_id"], queue_id)
        self.assertEqual(result["queue"]["queue_id"], queue_id)
        self.assertEqual(result["end_offset"], rollout.stat().st_size)

    @unittest.skipUnless(_WATCH_SUPPORTED, "send requires a native file-event backend")
    def test_send_cancels_native_watch_when_queue_launch_is_rejected(self) -> None:
        tid = "01a20000-0000-7000-8000-000000000103"
        self.write_rollout(tid)
        executable = self.root / ("codex.exe" if os.name == "nt" else "codex")
        with self.observe_native_watch() as registered:
            def reject_after_arm(*_args, **_options):
                self.assertTrue(registered)
                raise OSError("could not start queue executable")

            with mock.patch.object(cb, "find_codex_exe", return_value=executable), \
                 mock.patch.object(cb.subprocess, "run", side_effect=reject_after_arm) as queue:
                started = time.monotonic()
                rc, result = self.run_bridge("send", "--thread", tid, "--message", "rejected", "--timeout", "10")
                elapsed = time.monotonic() - started
        queue.assert_called_once()
        self.assertNotEqual(rc, 0, result)
        self.assertLess(elapsed, 3, result)
        self.assertFalse(result["enqueued"])
        self.assertFalse(result["queue"]["enqueued"])
        self.assertIsNone(result["resume_state"])
        self.assertIn("could not start queue executable", result["queue"]["error"])

    @unittest.skipUnless(_WATCH_SUPPORTED, "send requires a native file-event backend")
    def test_send_waits_for_a_native_event_and_does_not_consume_sync_cursor(self) -> None:
        tid = "01a20000-0000-7000-8000-000000000104"
        rollout = self.write_rollout(tid, _message("user", "before send"))
        cursor_file = self.root / "cursor.json"
        rc, pre_send = self.run_bridge("sync", "--thread", tid, "--path", str(rollout), "--offset", "0")
        self.assertEqual(rc, 0, pre_send)
        cursor_file.write_text(json.dumps(pre_send["cursor"]), encoding="utf-8")
        baseline = cursor_file.read_bytes()
        message_file = self.root / "message.txt"
        message_file.write_text("检查同步", encoding="utf-8")
        executable = self.root / ("codex.exe" if os.name == "nt" else "codex")
        tag = "send-native"
        remote = "ws://127.0.0.1:8765"

        with contextlib.ExitStack() as writer:
            def queue_and_start_writer(command, **options):
                self.assertEqual(command[command.index("--remote") + 1], remote)
                self.assertIn("--resume", command)
                self.assertGreater(options["timeout"], 0)
                self.assertLessEqual(options["timeout"], 2)
                recorded_input = command[command.index("--message") + 1]
                self.assertEqual(recorded_input, f"[codex-bridge-turn:{tag}]\n检查同步")
                writer.enter_context(self.async_writes(
                    (0.25, rollout, _jsonl(
                        _event("task_started", turn_id="async"),
                        _message("user", recorded_input),
                        _message("user", "等待时我补充了一条约束"),
                        _message("assistant", "已应用约束"),
                        _event("task_complete", turn_id="async"),
                    )),
                ))
                return subprocess.CompletedProcess(command, 0, "", "warning: resume reported a warning")

            with mock.patch.object(cb, "find_codex_exe", return_value=executable), \
                 mock.patch.object(cb.subprocess, "run", side_effect=queue_and_start_writer) as queue:
                rc, result = self.run_bridge(
                    "send", "--thread", tid, "--path", str(rollout), "--offset", str(pre_send["end_offset"]),
                    "--message-file", str(message_file), "--tag", tag, "--remote", remote, "--resume",
                    "--queue-timeout", "2", "--timeout", "5",
                )
        queue.assert_called_once()
        self.assertEqual(rc, 0, result)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["reply"], "已应用约束")
        self.assertIn("resume reported a warning", result["resume_warning"])
        self.assertEqual(result["resume_warning"], result["queue"]["resume_warning"])
        self.assertEqual(cursor_file.read_bytes(), baseline)
        rc, synced = self.run_bridge("sync", "--thread", tid, "--cursor-file", str(cursor_file))
        self.assertEqual(rc, 0, synced)
        self.assertEqual([m["text"] for m in synced["messages"] if m["origin"] == "desktop_or_human"],
                         ["等待时我补充了一条约束"])
        self.assertEqual(synced["messages"][-1]["text"], "已应用约束")

    @unittest.skipUnless(_WATCH_SUPPORTED, "send requires a native file-event backend")
    def test_send_timeout_exposes_correlated_resume_state_after_uncertain_delivery(self) -> None:
        tid = "01a20000-0000-7000-8000-000000000105"
        rollout = self.write_rollout(tid)
        executable = self.root / ("codex.exe" if os.name == "nt" else "codex")
        tag = None

        def queue_with_lost_ack(command, **_options):
            nonlocal tag
            message = command[command.index("--message") + 1]
            marker, _, body = message.partition("\n")
            self.assertEqual(body, "continue when ready")
            self.assertRegex(marker, r"^\[codex-bridge-turn:[A-Za-z0-9._-]+\]$")
            tag = marker[len("[codex-bridge-turn:"):-1]
            _append(rollout, _event("task_started", turn_id="slow"), _message("user", message),
                    {"type": "turn_context", "payload": {"turn_id": "slow", "model": "gpt-5", "effort": "high"}})
            raise subprocess.TimeoutExpired(command, 0.05)

        with mock.patch.object(cb, "find_codex_exe", return_value=executable), \
             mock.patch.object(cb.subprocess, "run", side_effect=queue_with_lost_ack) as queue:
            rc, result = self.run_bridge(
                "send", "--thread", tid, "--message", "continue when ready",
                "--queue-timeout", "0.05", "--timeout", "0.3",
            )
        queue.assert_called_once()
        self.assertNotEqual(rc, 0, result)
        self.assertEqual(result["status"], "timeout")
        self.assertIsNone(result["enqueued"])
        self.assertIsNone(result["queue"]["enqueued"])
        self.assertEqual(result["correlation_id"], tag)
        self.assertTrue(result["target_seen"])
        resume_file = self.root / "resume-send.json"
        resume_file.write_text(json.dumps(result["resume_state"]), encoding="utf-8")
        final = _jsonl(_event("task_complete", turn_id="slow", last_agent_message="reply after resume"))
        with self.async_writes((0.25, rollout, final)):
            rc, completed = self.run_bridge(
                "watch", "--thread", tid, "--resume-state-file", str(resume_file), "--timeout", "5",
            )
        self.assertEqual(rc, 0, completed)
        self.assertEqual(completed["correlation_id"], tag)
        self.assertEqual(completed["reply"], "reply after resume")
        self.assertEqual(completed["effective_model"], "gpt-5")
        self.assertEqual(completed["effective_reasoning_effort"], "high")
        self.assertEqual(completed["end_offset"], result["end_offset"] + len(final))

    @unittest.skipUnless(_WATCH_SUPPORTED, "send requires a native file-event backend")
    def test_send_preflight_rejects_invalid_target_and_message_before_listening(self) -> None:
        tid = "01a20000-0000-7000-8000-000000000106"
        other = "01a20000-0000-7000-8000-000000000107"
        rollout = self.write_rollout(tid)
        mismatched = self.write_rollout(other)
        invalid = self.root / "invalid-utf8.txt"
        invalid.write_bytes(b"\xff")
        executable = self.root / ("codex.exe" if os.name == "nt" else "codex")
        with mock.patch.object(cb, "find_codex_exe", return_value=executable), \
             mock.patch.multiple(cb, watch_rollout_windows=mock.DEFAULT, watch_rollout_kqueue=mock.DEFAULT,
                                 watch_rollout_inotify=mock.DEFAULT) as watchers, \
             mock.patch.object(cb.subprocess, "run") as queue:
            rc, result = self.run_bridge("send", "--thread", tid, "--path", str(mismatched), "--message", "send")
            self.assertNotEqual(rc, 0)
            self.assertEqual(result["status"], "thread_mismatch")
            rc, result = self.run_bridge("send", "--thread", tid, "--path", str(rollout), "--message-file", str(invalid))
            self.assertNotEqual(rc, 0)
            self.assertIn("message file", result["error"])
            with mock.patch.object(cb.sys, "platform", "win32"):
                rc, result = self.run_bridge(
                    "send", "--thread", tid, "--path", str(rollout), "--message", "\U0001f642" * 17_000,
                )
            self.assertNotEqual(rc, 0)
            self.assertIn("UTF-16", result["error"])
        queue.assert_not_called()
        for watch in watchers.values():
            watch.assert_not_called()

    @unittest.skipUnless(_WATCH_SUPPORTED, "watch requires a native file-event backend")
    def test_sync_queue_watch_and_sync_keep_human_messages(self) -> None:
        for suffix, resume in (("1", False), ("2", True)):
            with self.subTest(resume=resume):
                tid = "01a20000-0000-7000-8000-00000000001" + suffix
                tag = "question-" + suffix
                rollout = self.write_rollout(tid, _message("user", "before queue"))
                rc, pre_queue = self.run_bridge(
                    "sync", "--thread", tid, "--path", str(rollout), "--offset", "0"
                )
                self.assertEqual(rc, 0)
                self.assertEqual([m["text"] for m in pre_queue["messages"]], ["before queue"])
                sync_offset = pre_queue["end_offset"]
                cursor_file = self.root / "sync-cursor.json"
                cursor_file.write_text(json.dumps(pre_queue["cursor"]), encoding="utf-8-sig")

                executable = self.root / ("codex.exe" if os.name == "nt" else "codex")
                acknowledgement = f"Queued message 01a20000-0000-7000-8000-0000000000a{suffix} for thread {tid}.\n"
                with mock.patch.object(cb, "find_codex_exe", return_value=executable), \
                     mock.patch.object(cb.subprocess, "run", return_value=subprocess.CompletedProcess(
                         [str(executable), "queue"], 0, stdout=acknowledgement, stderr=""
                     )) as process:
                    rc, queued = self.run_bridge(
                        "queue", "--thread", tid, "--tag", tag, "--message", "桥接请求"
                    )
                self.assertEqual(rc, 0)
                self.assertTrue(queued["enqueued"])
                self.assertFalse(queued["execution_confirmed"])
                command = process.call_args.args[0]
                recorded_input = command[command.index("--message") + 1]
                self.assertEqual(recorded_input, f"[codex-bridge-turn:{tag}]\n桥接请求")

                human_input = "  [codex-bridge-turn:example]\n等待期间人工插话"
                _append(
                    rollout,
                    _event("task_started", turn_id="bridge"),
                    _message("user", recorded_input),
                    _message("user", human_input),
                    _message("assistant", "桥接答复"),
                )
                watch_args = [
                    "--thread", tid, "--path", str(rollout), "--offset", str(sync_offset),
                    "--tag", tag, "--timeout", "0.05",
                ]
                if resume:
                    rc, timed_out = self.run_bridge("watch", *watch_args)
                    self.assertEqual(rc, 1)
                    self.assertEqual(timed_out["status"], "timeout")
                    self.assertTrue(timed_out["target_seen"])
                    self.assertEqual(timed_out["end_offset"], rollout.stat().st_size)
                    resume_file = self.root / "watch-resume.json"
                    resume_file.write_text(json.dumps(timed_out["resume_state"]), encoding="utf-8-sig")
                    watch_args = ["--thread", tid, "--resume-state-file", str(resume_file), "--timeout", "1"]

                _append(
                    rollout,
                    _event("task_complete", turn_id="bridge"),
                )
                expected_watch_end = rollout.stat().st_size
                _append(rollout, _message("user", "完成后的人工消息"))

                rc, completed = self.run_bridge("watch", *watch_args)
                self.assertEqual(rc, 0)
                self.assertEqual(completed["status"], "completed")
                self.assertEqual(completed["reply"], "桥接答复")
                self.assertEqual(completed["turn_id"], "bridge")
                self.assertEqual(completed["end_offset"], expected_watch_end)

                rc, after_watch = self.run_bridge(
                    "sync", "--thread", tid, "--cursor-file", str(cursor_file)
                )
                self.assertEqual(rc, 0)
                self.assertEqual(
                    [(m["origin"], m["text"]) for m in after_watch["messages"]],
                    [
                        ("bridge", "桥接请求"),
                        ("desktop_or_human", human_input.strip()),
                        ("codex", "桥接答复"),
                        ("desktop_or_human", "完成后的人工消息"),
                    ],
                )

    @unittest.skipUnless(_WATCH_SUPPORTED, "watch requires a native file-event backend")
    def test_watch_requires_the_exact_marker_and_matching_turn_id(self) -> None:
        tid = "01a20000-0000-7000-8000-000000000020"
        rollout = self.write_rollout(
            tid,
            _event("task_started", turn_id="previous"),
            _message("user", "This mentions tag-42 with no bridge marker"),
            _event("task_complete", turn_id="previous", last_agent_message="wrong bare-tag answer"),
            _event("task_started", turn_id="other"),
            _message("user", "[codex-bridge-turn:tag-420]\nother request"),
            _event("task_complete", turn_id="other", last_agent_message="wrong prefix-match answer"),
            _event("task_started", turn_id="target"),
            _event("item_completed", turn_id="target", item={
                "type": "UserMessage",
                "id": "user-item",
                "content": [{"type": "text", "text": "[codex-bridge-turn:tag-42]\nactual request"}],
            }),
            _event("task_complete", turn_id="unrelated-delayed", last_agent_message="late wrong answer"),
            _event("task_complete", turn_id="target", last_agent_message="right answer"),
        )
        rc, result = self.run_bridge(
            "watch", "--thread", tid, "--path", str(rollout), "--offset", "0",
            "--tag", "tag-42", "--timeout", "0.05",
        )
        self.assertEqual(rc, 0)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["turn_id"], "target")
        self.assertEqual(result["reply"], "right answer")

    def test_find_and_sync_do_not_commit_partial_line_before_three_shard_rotation(self) -> None:
        tid = "01a20000-0000-7000-8000-000000000030"
        first = self.write_rollout(tid, _message("user", "first complete"))
        initial_offset = first.stat().st_size
        last_first_line = _jsonl(_message("user", "first after half line"))
        with first.open("ab") as stream:
            stream.write(last_first_line[:30])
        rc, found = self.run_bridge("find", "--thread", tid)
        self.assertEqual(rc, 0)
        self.assertEqual(found["size"], initial_offset + 30)
        self.assertEqual(found["sync_offset"], initial_offset)

        meta = {"type": "session_meta", "payload": {"id": tid, "cwd": str(self.root)}}
        second = self.sessions / f"rollout-2026-12-06T23-59-00-{tid}.jsonl"
        next_day = self.sessions.with_name("07")
        next_day.mkdir()
        third = next_day / f"rollout-2026-12-07T00-00-00-{tid}.jsonl"
        second.write_bytes(_jsonl(meta, _message("user", "second")))
        third.write_bytes(_jsonl(meta, _message("assistant", "third")))
        os.utime(first, (1_700_000_030, 1_700_000_030))
        os.utime(second, (1_700_000_020, 1_700_000_020))
        os.utime(third, (1_700_000_010, 1_700_000_010))

        rc, blocked = self.run_bridge(
            "sync", "--thread", tid, "--path", str(first), "--offset", str(initial_offset)
        )
        self.assertEqual(rc, 0)
        self.assertTrue(blocked["blocked"])
        self.assertEqual(blocked["messages"], [])
        self.assertEqual(Path(blocked["rollout_path"]), first)
        self.assertEqual(blocked["end_offset"], initial_offset)
        with first.open("ab") as stream:
            stream.write(last_first_line[30:])

        rc, read = self.run_bridge("sync", "--thread", tid, "--cursor", json.dumps(blocked["cursor"]))
        self.assertEqual(rc, 0)
        self.assertFalse(read["blocked"])
        self.assertEqual([m["text"] for m in read["messages"]], ["first after half line", "second", "third"])
        self.assertEqual(Path(read["rollout_path"]), third)
        self.assertEqual(read["end_offset"], third.stat().st_size)

    @unittest.skipUnless(_WATCH_SUPPORTED, "watch requires a native file-event backend")
    def test_watch_discovers_existing_shards_across_date_directories_without_new_writes(self) -> None:
        tid = "01a20000-0000-7000-8000-000000000031"
        tag = "rotate-1"
        first = self.write_rollout(tid, _event("task_started", turn_id="target"))
        second = self.sessions / f"rollout-2026-12-06T23-59-00-{tid}.jsonl"
        next_day = self.sessions.with_name("07")
        next_day.mkdir()
        third = next_day / f"rollout-2026-12-07T00-00-00-{tid}.jsonl"
        meta = {"type": "session_meta", "payload": {"id": tid, "cwd": str(self.root)}}
        second.write_bytes(_jsonl(meta, _message("user", f"[codex-bridge-turn:{tag}]\nrequest")))
        third.write_bytes(_jsonl(meta, _event("task_complete", turn_id="target", last_agent_message="done")))

        rc, result = self.run_bridge(
            "watch", "--thread", tid, "--path", str(first), "--offset", "0",
            "--tag", tag, "--timeout", "0.25",
        )
        self.assertEqual(rc, 0)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(Path(result["rollout_path"]), third)
        self.assertEqual(result["reply"], "done")


    @unittest.skipUnless(hasattr(select, "kqueue"), "uses native macOS/BSD kqueue")
    def test_native_kqueue_receives_single_file_append(self) -> None:
        tid = "01a20000-0000-7000-8000-000000000064"
        first = self.write_rollout(tid)
        initial_offset = first.stat().st_size
        turn = _jsonl(
            _event("task_started", turn_id="native-single"),
            _message("user", "[codex-bridge-turn:kqueue-single]\nnative request"),
            _event("task_complete", turn_id="native-single", last_agent_message="native answer"),
        )
        with self.async_writes((0.3, first, turn)):
            rc, result = self.run_bridge(
                "watch", "--thread", tid, "--path", str(first), "--offset", str(initial_offset),
                "--tag", "kqueue-single", "--timeout", "5",
            )
        self.assertEqual(rc, 0, result)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["reply"], "native answer")
        self.assertEqual(result["end_offset"], initial_offset + len(turn))

    @unittest.skipUnless(hasattr(select, "kqueue"), "uses native macOS/BSD kqueue")
    def test_native_kqueue_drains_split_old_shard_before_cross_day_successor(self) -> None:
        tid = "01a20000-0000-7000-8000-000000000065"
        first = self.write_rollout(tid, _event("task_started", turn_id="native-cross-day"))
        second = self.sessions.with_name("07") / f"rollout-2026-12-07T00-00-01-{tid}.jsonl"
        tail = _jsonl(_message("user", "[codex-bridge-turn:kqueue-rotate]\nold shard tail"))
        middle = len(tail) // 2
        with first.open("ab") as stream:
            stream.write(tail[:middle])
        successor = _jsonl(
            {"type": "session_meta", "payload": {"id": tid, "cwd": str(self.root)}},
            _event("task_complete", turn_id="native-cross-day", last_agent_message="new shard answer"),
        )
        with self.async_writes((0.3, second, successor), (0.2, first, tail[middle:])):
            rc, result = self.run_bridge(
                "watch", "--thread", tid, "--path", str(first), "--offset", "0",
                "--tag", "kqueue-rotate", "--timeout", "5",
            )
        self.assertEqual(rc, 0, result)
        self.assertEqual(result["reply"], "new shard answer")
        self.assertEqual(Path(result["rollout_path"]), second)
        self.assertFalse(result["gap"])
        rc, synced = self.run_bridge("sync", "--thread", tid, "--path", str(first), "--offset", "0")
        self.assertEqual(rc, 0, synced)
        self.assertEqual([entry["text"] for entry in synced["messages"]], ["old shard tail"])
        self.assertTrue(synced["rotated"])

    @unittest.skipUnless(hasattr(select, "kqueue"), "uses native macOS/BSD kqueue")
    def test_native_kqueue_resumes_with_read_reply_and_keeps_sync_cursor(self) -> None:
        tid = "01a20000-0000-7000-8000-000000000066"
        first = self.write_rollout(tid)
        rc, baseline = self.run_bridge("sync", "--thread", tid, "--path", str(first), "--offset", "0")
        self.assertEqual(rc, 0, baseline)
        head = _jsonl(
            _event("task_started", turn_id="native-resume"),
            _message("user", "[codex-bridge-turn:kqueue-resume]\nnative request"),
            _message("assistant", "saved reply"),
        )
        with self.async_writes((0.3, first, head)):
            rc, timed_out = self.run_bridge(
                "watch", "--thread", tid, "--path", str(first), "--offset", str(baseline["end_offset"]),
                "--tag", "kqueue-resume", "--timeout", "1.5",
            )
        self.assertEqual(rc, 1, timed_out)
        self.assertEqual(timed_out["status"], "timeout")
        self.assertTrue(timed_out["target_seen"])
        tail = _jsonl(
            _message("user", "插话"),
            _event("task_complete", turn_id="native-resume"),
        )
        with self.async_writes((0.3, first, tail)):
            rc, completed = self.run_bridge(
                "watch", "--thread", tid, "--resume-state", json.dumps(timed_out["resume_state"]),
                "--timeout", "5",
            )
        self.assertEqual(rc, 0, completed)
        self.assertEqual(completed["reply"], "saved reply")
        self.assertEqual(completed["end_offset"], timed_out["end_offset"] + len(tail))
        rc, after_watch = self.run_bridge("sync", "--thread", tid, "--cursor", json.dumps(baseline["cursor"]))
        self.assertEqual(rc, 0, after_watch)
        self.assertEqual([m["text"] for m in after_watch["messages"] if m["origin"] == "desktop_or_human"], ["插话"])

    @unittest.skipUnless(_WATCH_SUPPORTED, "watch requires a native file-event backend")
    def test_watch_restarts_at_zero_if_rollout_is_replaced_before_registration(self) -> None:
        tid = "01a20000-0000-7000-8000-00000000006b"
        first = self.write_rollout(tid, _message("user", "old text " * 100))
        old_size = first.stat().st_size
        replacement = first.with_suffix(".tmp")
        early_turn = _jsonl(
            {"type": "session_meta", "payload": {"id": tid, "cwd": str(self.root)}},
            _event("task_started", turn_id="replaced"),
            _message("user", "[codex-bridge-turn:replacement]\nreplacement input"),
            _event("task_complete", turn_id="replaced", last_agent_message="replacement answer"),
        )
        self.assertLess(len(early_turn), old_size)
        replacement.write_bytes(early_turn + b" " * (old_size - len(early_turn)) + b"\n")
        if sys.platform == "win32":
            backend = "watch_rollout_windows"
        elif sys.platform == "linux":
            backend = "watch_rollout_inotify"
        else:
            backend = "watch_rollout_kqueue"
        native_watch = getattr(cb, backend)

        def replace_before_watch(*args, **kwargs):
            replacement.replace(first)
            return native_watch(*args, **kwargs)

        with mock.patch.object(cb, backend, side_effect=replace_before_watch):
            rc, result = self.run_bridge(
                "watch", "--thread", tid, "--path", str(first), "--tag", "replacement", "--timeout", "1",
            )
        self.assertEqual(rc, 0, result)
        self.assertEqual(result["reply"], "replacement answer")
        self.assertIn("rollout_changed", [entry["reason"] for entry in result["gaps"]])

    def test_kqueue_receives_rotation_in_an_existing_sibling_directory(self) -> None:
        tid = "01a20000-0000-7000-8000-000000000032"
        tag = "sibling"
        first = self.write_rollout(tid, _event("task_started", turn_id="target"))
        sibling = self.sessions.with_name("07")
        sibling.mkdir()
        second = sibling / f"rollout-2026-12-07T00-00-00-{tid}.jsonl"
        meta = {"type": "session_meta", "payload": {"id": tid, "cwd": str(self.root)}}
        descriptors = {}
        registered = set()
        wrote_new_shard = False

        def open_for_events(path: str, _flags: int) -> int:
            fd = max(descriptors, default=0) + 1
            descriptors[fd] = Path(path)
            return fd

        def control(changes, _max_events: int, _timeout: float | None = None) -> list:
            nonlocal wrote_new_shard
            if changes is not None:
                registered.update(descriptors[fd] for fd in changes)
                return []
            if sibling in registered and not wrote_new_shard:
                wrote_new_shard = True
                second.write_bytes(_jsonl(
                    meta,
                    _message("user", f"[codex-bridge-turn:{tag}]\nrequest"),
                    _event("task_complete", turn_id="target", last_agent_message="rotated"),
                ))
                return [sibling]
            return []

        kqueue = mock.Mock()
        kqueue.control.side_effect = control
        event_api = {
            "kqueue": lambda: kqueue,
            "kevent": lambda fd, **_kwargs: fd,
            "KQ_FILTER_VNODE": 1,
            "KQ_EV_ADD": 1,
            "KQ_EV_CLEAR": 2,
            "KQ_NOTE_WRITE": 1,
            "KQ_NOTE_EXTEND": 2,
            "KQ_NOTE_RENAME": 4,
            "KQ_NOTE_DELETE": 8,
        }
        with mock.patch.multiple(cb.select, create=True, **event_api), \
             mock.patch.object(cb.os, "open", side_effect=open_for_events), \
             mock.patch.object(cb.os, "fstat", side_effect=lambda fd: descriptors[fd].stat()), \
             mock.patch.object(cb.os, "close", side_effect=descriptors.pop):
            result = cb.watch_rollout_kqueue(
                tid, first, 0, 1, self.codex_home / "sessions", correlation_id=tag
            )

        self.assertTrue(wrote_new_shard)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["reply"], "rotated")
        self.assertEqual(Path(result["rollout_path"]), second)
        self.assertEqual(descriptors, {})
        kqueue.close.assert_called_once()

    @unittest.skipUnless(sys.platform == "win32", "uses native Windows file notifications")
    def test_windows_watch_receives_updates_to_an_explicit_path_outside_sessions(self) -> None:
        tid = "01a20000-0000-7000-8000-000000000033"
        tag = "outside"
        external = self.root / "other-directory"
        external.mkdir()
        rollout = external / f"rollout-2026-12-06T11-00-00-{tid}.jsonl"
        rollout.write_bytes(_jsonl(
            {"type": "session_meta", "payload": {"id": tid, "cwd": str(self.root)}}
        ))
        offset = rollout.stat().st_size
        kernel = cb._load_kernel32()
        wrote_update = False

        class WriteBeforeNativeWait:
            def __getattr__(self, name):
                return getattr(kernel, name)

            def WaitForMultipleObjects(self, *args):
                nonlocal wrote_update
                if not wrote_update:
                    wrote_update = True
                    _append(
                        rollout,
                        _event("task_started", turn_id="target"),
                        _message("user", f"[codex-bridge-turn:{tag}]\nexternal request"),
                        _event("task_complete", turn_id="target", last_agent_message="outside reply"),
                    )
                return kernel.WaitForMultipleObjects(*args)

        with mock.patch.object(cb, "_load_kernel32", return_value=WriteBeforeNativeWait()):
            rc, result = self.run_bridge(
                "watch", "--thread", tid, "--path", str(rollout), "--offset", str(offset),
                "--tag", tag, "--timeout", "2",
            )

        self.assertTrue(wrote_update)
        self.assertEqual(rc, 0)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["reply"], "outside reply")
        self.assertEqual(Path(result["rollout_path"]), rollout)

    def test_projects_rejects_wrong_type_state_and_invalid_utf8(self) -> None:
        state_path = self.codex_home / ".codex-global-state.json"
        for label, raw in (
            ("non-object", b"[]"),
            ("non-object local-projects", b'{"local-projects": []}'),
            ("malformed UTF-8", b'{"local-projects": {}, "label": "\xff"}'),
        ):
            with self.subTest(state=label):
                state_path.write_bytes(raw)
                rc, result = self.run_bridge("projects", "--match", str(self.root))
                self.assertEqual(rc, 2)
                self.assertEqual(result["status"], "error")
                if label == "non-object local-projects":
                    self.assertEqual(result["state_status"], "invalid_schema")

    def test_new_keeps_success_after_an_intermediate_error(self) -> None:
        tid = "01a20000-0000-7000-8000-000000000040"
        self.write_rollout(tid)
        stream = _jsonl(
            {"type": "thread.started", "thread_id": tid},
            {"type": "turn.started"},
            {"type": "error", "message": "temporary stream error"},
            {"type": "item.completed", "item": {"type": "agent_message", "text": "done"}},
            {"type": "turn.completed"},
        ).decode("utf-8")
        with mock.patch.object(cb, "find_codex_exe", return_value=self.root / "codex"), \
             mock.patch.object(cb.subprocess, "run", return_value=subprocess.CompletedProcess(
                 ["codex", "exec"], 0, stdout=stream, stderr=""
             )):
            rc, result = self.run_bridge("new", "--cwd", str(self.root), "--prompt", "start")
        self.assertEqual(rc, 0)
        self.assertEqual(result["status"], "completed")
        self.assertTrue(result["turn_completed"])
        self.assertTrue(result["resumable"])
        self.assertEqual(result["thread_id"], tid)
        self.assertEqual(result["reply"], "done")
        self.assertIn("temporary stream error", result["diagnostics"])

    def test_new_jsonl_preserves_unicode_line_separator_in_reply(self) -> None:
        tid = "01a20000-0000-7000-8000-000000000041"
        self.write_rollout(tid)
        answer = "first section\u2028second section"
        stream = _jsonl(
            {"type": "thread.started", "thread_id": tid},
            {"type": "item.completed", "item": {"type": "agent_message", "text": answer}},
            {"type": "turn.completed"},
        ).decode("utf-8")
        self.assertIn("\u2028", stream)
        with mock.patch.object(cb, "find_codex_exe", return_value=self.root / "codex"), \
             mock.patch.object(cb.subprocess, "run", return_value=subprocess.CompletedProcess(
                 ["codex", "exec"], 0, stdout=stream, stderr=""
             )):
            rc, result = self.run_bridge("new", "--cwd", str(self.root), "--prompt", "start")
        self.assertEqual(rc, 0)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["reply"], answer)

    def test_new_reports_only_explicit_project_membership_and_uses_selected_codex_home(self) -> None:
        tid = "01a20000-0000-7000-8000-000000000046"
        self.write_rollout(tid)
        state_file = self.codex_home / ".codex-global-state.json"
        stream = _jsonl(
            {"type": "thread.started", "thread_id": tid},
            {"type": "turn.completed"},
        ).decode("utf-8")
        for membership in ("unknown", "project", "projectless"):
            with self.subTest(membership=membership):
                state_file.write_text(json.dumps({
                    "local-projects": {"p1": {"name": "current", "rootPaths": [str(self.root)]}},
                    "thread-project-assignments": {tid: {"projectId": "p1"}} if membership == "project" else {},
                    "projectless-thread-ids": [tid] if membership == "projectless" else [],
                }), encoding="utf-8")
                with mock.patch.object(cb, "find_codex_exe", return_value=self.root / "codex"), \
                     mock.patch.object(cb.subprocess, "run", return_value=subprocess.CompletedProcess(
                         ["codex", "exec"], 0, stdout=stream, stderr=""
                     )) as process:
                    rc, result = self.run_bridge("new", "--cwd", str(self.root), "--prompt", "start")
                self.assertEqual(rc, 0)
                self.assertEqual(result["status"], "completed")
                self.assertEqual(result["project_membership"], membership)
                self.assertEqual(result["project_id"], "p1" if membership == "project" else None)
                self.assertEqual(result["project_name"], "current" if membership == "project" else None)
                self.assertEqual(process.call_args.kwargs["env"]["CODEX_HOME"], str(self.codex_home))

    def test_new_and_queue_reject_invalid_utf8_message_files_before_launch(self) -> None:
        bad_prompt = self.root / "malformed.txt"
        bad_prompt.write_bytes(b"invalid \xff prompt")
        tid = "01a20000-0000-7000-8000-000000000042"
        for command, args in (("new", ("--cwd", str(self.root))), ("queue", ("--thread", tid))):
            with self.subTest(command=command):
                with mock.patch.object(cb, "find_codex_exe", return_value=self.root / "codex"), \
                     mock.patch.object(cb.subprocess, "run") as process:
                    rc, result = self.run_bridge(command, *args, "--message-file", str(bad_prompt))
                self.assertEqual(rc, 2)
                self.assertEqual(result["status"], "error")
                process.assert_not_called()
                if command == "queue":
                    self.assertFalse(result["enqueued"])

    def test_windows_queue_counts_serialized_command_length_in_utf16_units(self) -> None:
        tid = "01a20000-0000-7000-8000-000000000043"
        executable = self.root / "codex.exe"
        for message, allowed in (("\U0001f642" * 16_000, True), ("\U0001f642" * 18_000, False)):
            with self.subTest(allowed=allowed):
                with mock.patch.object(cb.sys, "platform", "win32"), \
                     mock.patch.object(cb, "find_codex_exe", return_value=executable), \
                     mock.patch.object(cb.subprocess, "run", return_value=subprocess.CompletedProcess(
                         [str(executable), "queue"], 0, stdout=(
                             f"Queued message 01a20000-0000-7000-8000-000000000044 for thread {tid}.\n"
                         ), stderr=""
                     )) as process:
                    rc, result = self.run_bridge("queue", "--thread", tid, "--message", message)
                if allowed:
                    self.assertEqual(rc, 0)
                    self.assertTrue(result["enqueued"])
                    process.assert_called_once()
                else:
                    self.assertEqual(rc, 2)
                    self.assertFalse(result["enqueued"])
                    process.assert_not_called()

    def test_macos_discovers_chatgpt_bundled_cli_without_path(self) -> None:
        relative_exe = "Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex"
        for executable in (Path("/") / relative_exe, self.root / relative_exe):
            with self.subTest(executable=executable), self.macos_codex_layout(executable), \
                 mock.patch.object(cb.subprocess, "run", return_value=subprocess.CompletedProcess(
                     [str(executable), "queue", "--help"], 0,
                     stdout="Usage: codex queue [OPTIONS]\n", stderr="",
                 )):
                found = cb.find_codex_exe()
                self.assertEqual(found, executable)

    def test_macos_managed_mtime_order_precedes_bundles_and_fallbacks(self) -> None:
        managed = self.root / "Library/Application Support/OpenAI/Codex/bin"
        newer = managed / "0.100.0/codex"
        older = managed / "0.200.0/codex"
        stable = managed / "codex"
        path_exe = self.root / "custom/bin/codex"
        for executable, timestamp in ((older, 1700000000), (newer, 1700000010), (stable, 1700000020)):
            executable.parent.mkdir(parents=True, exist_ok=True)
            executable.touch()
            os.utime(executable, (timestamp, timestamp))

        expected = [
            newer,
            older,
            stable,
            Path("/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex"),
            self.root / "Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex",
            Path("/Applications/ChatGPT.app/Contents/Resources/codex"),
            self.root / "Applications/ChatGPT.app/Contents/Resources/codex",
            Path("/Applications/Codex.app/Contents/Resources/codex"),
            Path("/Applications/Codex.app/Contents/Resources/bin/codex"),
            self.root / "Applications/Codex.app/Contents/Resources/codex",
            self.root / "Applications/Codex.app/Contents/Resources/bin/codex",
            path_exe,
            Path("/opt/homebrew/bin/codex"),
            Path("/usr/local/bin/codex"),
            self.root / ".local/bin/codex",
            self.root / ".npm-global/bin/codex",
            self.root / ".cargo/bin/codex",
        ]
        with self.macos_codex_layout(*expected, path_exe=path_exe):
            self.assertEqual(cb._find_macos_codex_bins(), expected)

    def test_macos_doctor_chooses_queue_capable_chatgpt_cli(self) -> None:
        stale = self.root / "Library/Application Support/OpenAI/Codex/bin/codex"
        bundled = Path("/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex")
        help_text = {
            (str(stale), "queue", "--help"): "Usage: codex [OPTIONS] [COMMAND]\n  queue\n  --resume\n  --remote\n",
            (str(bundled), "queue", "--help"): "Usage: codex queue [OPTIONS]\n  --resume\n  --remote\n",
            (str(bundled), "app-server", "--help"): "Usage: codex app-server [OPTIONS]\n  --listen <URI>\n",
        }

        def run_probe(command, **_kwargs):
            return subprocess.CompletedProcess(command, 0, stdout=help_text[tuple(command)], stderr="")

        with self.macos_codex_layout(stale, bundled), \
             mock.patch.object(cb.subprocess, "run", side_effect=run_probe) as probe:
            rc, result = _run_cli(["doctor"])

        self.assertEqual(probe.call_args_list[0].args[0], [str(stale), "queue", "--help"])
        self.assertEqual(rc, 0, result)
        self.assertEqual(
            Path(result["codex_exe"]).as_posix(),
            "/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex",
        )
        for capability in ("queue_supported", "resume_supported", "remote_supported", "app_server_supported"):
            self.assertTrue(result[capability], capability)

    def test_queue_capability_probe_rejects_legacy_cli_for_headless_dispatch(self) -> None:
        tid = "01a20000-0000-7000-8000-000000000045"
        executable = self.root / ("codex.exe" if os.name == "nt" else "codex")
        executable.touch()
        executable.chmod(0o700)
        help_text = (
            "Usage: codex queue [OPTIONS] --thread <THREAD> --message <TEXT>\n"
            "  --thread <THREAD>\n"
            "  --message <TEXT>\n"
        )

        def run_probe(command, **_kwargs):
            self.assertEqual(command[0], str(executable))
            self.assertEqual(command[2:], ["--help"])
            text = help_text if command[1] == "queue" else ""
            return subprocess.CompletedProcess(command, 0, stdout=text, stderr="")

        with mock.patch.object(cb, "find_codex_exe", self.real_executable_lookup), \
             mock.patch.object(cb.subprocess, "run", side_effect=run_probe):
            rc, probe = _run_cli(["doctor", "--codex-bin", str(executable)])
            self.assertEqual(rc, 0)
            self.assertTrue(probe["queue_supported"])
            self.assertFalse(probe["resume_supported"])
            self.assertFalse(probe["remote_supported"])
            rc, queued = self.run_bridge(
                "queue", "--thread", tid, "--message", "request", "--codex-bin", str(executable),
                "--remote", "ws://127.0.0.1:5687", "--resume",
            )
            self.assertEqual(rc, 2)
            self.assertFalse(queued["enqueued"])

    def test_doctor_probes_stdio_independently_of_queue_and_checks_command_usage(self) -> None:
        executable = self.root / ("codex.exe" if os.name == "nt" else "codex")
        executable.touch()
        for usage, supported in (
            ("Usage: codex [OPTIONS]", False),
            ("Usage: codex app-server [OPTIONS]", True),
        ):
            with self.subTest(usage=usage):
                def run_probe(command, **_kwargs):
                    text = "Usage: codex [OPTIONS]\n" if command[1] == "queue" else f"{usage}\n  --listen <URL>\n"
                    return subprocess.CompletedProcess(command, 0, stdout=text, stderr="")

                with mock.patch.object(cb, "find_codex_exe", return_value=executable), \
                     mock.patch.object(cb.subprocess, "run", side_effect=run_probe):
                    rc, result = _run_cli(["doctor", "--codex-bin", str(executable)])
                self.assertEqual(rc, 2)
                self.assertFalse(result["queue_supported"])
                self.assertEqual(result["app_server_supported"], supported)

    def test_list_includes_compressed_history_with_known_and_unknown_metadata(self) -> None:
        indexed = "01a20000-0000-7000-8000-000000000050"
        unindexed = "01a20000-0000-7000-8000-000000000051"
        indexed_path = self.sessions / f"rollout-2026-12-06T13-00-00-{indexed}.jsonl.zst"
        unindexed_path = self.sessions / f"rollout-2026-12-06T14-00-00-{unindexed}.jsonl.zst"
        indexed_path.write_bytes(b"opaque compressed data")
        unindexed_path.write_bytes(b"opaque compressed data")
        (self.codex_home / "session_index.jsonl").write_bytes(
            _jsonl({"id": indexed, "thread_name": "旧会话标题"})
        )
        (self.codex_home / ".codex-global-state.json").write_text(json.dumps({
            "local-projects": {"p1": {"name": "保留项目", "rootPaths": [str(self.root)]}},
            "thread-project-assignments": {indexed: {"projectId": "p1"}},
        }), encoding="utf-8")

        rc, result = self.run_bridge("list", "--limit", "5")
        self.assertEqual(rc, 0)
        records = {entry["thread_id"]: entry for entry in result["threads"]}
        self.assertEqual(set(records), {indexed, unindexed})
        self.assertTrue(records[indexed]["compressed"])
        self.assertEqual(Path(records[indexed]["rollout_path"]), indexed_path)
        self.assertEqual(records[indexed]["title"], "旧会话标题")
        self.assertEqual(records[indexed]["project_name"], "保留项目")
        self.assertTrue(records[unindexed]["compressed"])
        self.assertEqual(Path(records[unindexed]["rollout_path"]), unindexed_path)
        self.assertEqual(records[unindexed]["project_name"], None)
        self.assertIsNone(records[unindexed]["title"])
        self.assertIsNone(records[unindexed]["cwd"])

    def test_list_honors_fractional_index_timestamp_when_ranking_compressed_history(self) -> None:
        updated = "01a20000-0000-7000-8000-000000000069"
        later_filename = "01a20000-0000-7000-8000-00000000006a"
        for tid, file_time in ((updated, "01-00-00"), (later_filename, "02-00-00")):
            (self.sessions / f"rollout-2026-12-06T{file_time}-{tid}.jsonl.zst").write_bytes(b"archive")
        (self.codex_home / "session_index.jsonl").write_bytes(_jsonl(
            {"id": updated, "updated_at": "2026-12-08T03:00:00.123456789Z"},
            {"id": later_filename, "updated_at": "2026-12-07T03:00:00.123456789Z"},
        ))
        rc, result = self.run_bridge("list", "--limit", "2")
        self.assertEqual(rc, 0, result)
        self.assertEqual([entry["thread_id"] for entry in result["threads"]], [updated, later_filename])

    def test_new_via_app_server_creates_desktop_visible_thread_and_releases_lock(self) -> None:
        tid = "01a20000-0000-7000-8000-000000000060"
        rollout = self.write_rollout(
            tid, _event("task_started", turn_id="requested-turn"),
            {"type": "turn_context", "payload": {
                "turn_id": "requested-turn", "model": "gpt-5", "effort": "low",
                "sandbox_policy": {"type": "read-only"},
            }},
            _event("task_complete", turn_id="requested-turn"),
        )
        first_end = rollout.stat().st_size
        _append(rollout, _event("task_started", turn_id="next"), _message("user", "follow-up"),
                {"type": "turn_context", "payload": {"turn_id": "next", "model": "later-model"}},
                _event("task_complete", turn_id="next", duration_ms=9999))
        lock_file = self.codex_home / "thread-writer-locks" / f"{tid}.lock"
        lock_file.parent.mkdir(parents=True, exist_ok=True)
        lock_file.write_text("locked", encoding="utf-8")
        answer = "line1\u2028line2"

        sent_requests: list[dict] = []
        responses = io.BytesIO()

        class FakeStdin:
            def __init__(self, out_queue) -> None:
                self.out_queue = out_queue
                self.closed = False

            def write(self, data: bytes) -> int:
                msg = json.loads(data.decode("utf-8"))
                sent_requests.append(msg)
                method = msg.get("method")
                req_id = msg.get("id")
                if method == "initialize":
                    self.out_queue.append(json.dumps({"id": req_id, "result": {}}).encode("utf-8") + b"\n")
                elif method == "thread/start":
                    self.out_queue.append(json.dumps({
                        "id": req_id,
                        "result": {
                            "model": "gpt-5", "reasoningEffort": "high",
                            "sandbox": {"type": "readOnly"}, "approvalPolicy": "never",
                            "thread": {"id": tid, "source": "vscode", "path": str(rollout)},
                        },
                    }).encode("utf-8") + b"\n")
                elif method == "turn/start":
                    self.out_queue.append(_jsonl({"id": req_id, "result": {"turn": {"id": "requested-turn"}}}))
                    self.out_queue.append(json.dumps({
                        "method": "error", "params": {
                            "threadId": tid, "turnId": "requested-turn", "error": {"message": "transient warning"},
                        },
                    }).encode("utf-8") + b"\n")
                    self.out_queue.append(_jsonl({
                        "method": "turn/completed",
                        "params": {"threadId": tid, "turn": {"id": "unrelated-turn", "status": "failed"}},
                    }))
                    self.out_queue.append(json.dumps({
                        "method": "item/completed",
                        "params": {
                            "threadId": tid, "turnId": "requested-turn",
                            "item": {"type": "agentMessage", "text": answer},
                        },
                    }, ensure_ascii=False).encode("utf-8") + b"\n")
                    self.out_queue.append(json.dumps({
                        "method": "turn/completed",
                        "params": {"threadId": tid, "turn": {"id": "requested-turn", "status": "completed", "durationMs": 1729}},
                    }).encode("utf-8") + b"\n")
                elif method == "thread/unsubscribe":
                    if lock_file.exists():
                        lock_file.unlink()
                    self.out_queue.append(json.dumps({
                        "id": req_id, "result": {"status": "unsubscribed"}
                    }).encode("utf-8") + b"\n")
                return len(data)

            def flush(self) -> None:
                pass

            def close(self) -> None:
                self.closed = True
                self.out_queue.append(b"")

        class FakeStdout:
            def __init__(self, out_queue) -> None:
                self.out_queue = out_queue

            def readline(self) -> bytes:
                deadline = cb.time.monotonic() + 2.0
                while not self.out_queue and cb.time.monotonic() < deadline:
                    cb.time.sleep(0.01)
                if not self.out_queue:
                    return b""
                return self.out_queue.pop(0)

        class FakeProc:
            def __init__(self, cmd, **kwargs) -> None:
                self.cmd = cmd
                self.kwargs = kwargs
                self.out_queue: list[bytes] = []
                self.stdin = FakeStdin(self.out_queue)
                self.stdout = FakeStdout(self.out_queue)
                self.stderr = io.BytesIO(b"")
                self.returncode: int | None = None

            def poll(self) -> int | None:
                return self.returncode

            def wait(self, timeout: float | None = None) -> int:
                self.returncode = 0
                return 0

            def terminate(self) -> None:
                self.returncode = 0

            def kill(self) -> None:
                self.returncode = -9

        created_procs: list[FakeProc] = []

        def fake_popen(cmd, **kwargs):
            p = FakeProc(cmd, **kwargs)
            created_procs.append(p)
            return p

        with mock.patch.object(cb, "find_codex_exe", return_value=self.root / "codex"), \
             mock.patch.object(cb, "_supports_app_server_stdio", return_value=True), \
             mock.patch.object(cb.subprocess, "Popen", side_effect=fake_popen):
            rc, result = self.run_bridge(
                "new", "--cwd", str(self.root), "--prompt", "hello", "--model", "gpt-5"
            )

        self.assertEqual(rc, 0)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["backend"], "app-server")
        self.assertEqual(result["thread_source"], "vscode")
        self.assertIsNone(result["desktop_visible"])
        self.assertTrue(result["desktop_source_eligible"])
        self.assertTrue(result["process_exited"])
        self.assertTrue(result["writer_lock_released"])
        self.assertEqual(result["thread_id"], tid)
        self.assertEqual(result["reply"], answer)
        self.assertIn("transient warning", result["diagnostics"])
        methods = [m.get("method") for m in sent_requests]
        self.assertEqual(methods, ["initialize", "initialized", "thread/start", "turn/start", "thread/unsubscribe"])
        self.assertEqual(sent_requests[2]["params"]["model"], "gpt-5")
        self.assertEqual(sent_requests[2]["params"]["sandbox"], "read-only")
        self.assertEqual(sent_requests[2]["params"]["approvalPolicy"], "never")
        self.assertNotIn("effort", sent_requests[3]["params"])
        self.assertEqual(result["cursor"], cb._make_rollout_cursor(rollout, first_end))
        self.assertEqual(result["effective_model"], "gpt-5")
        self.assertEqual(result["effective_reasoning_effort"], "low")
        self.assertEqual(result["effective_sandbox"], "read-only")
        self.assertNotIn("effective_approval_policy", result)
        self.assertEqual(result["duration_ms"], 1729)
        self.assertEqual(created_procs[0].kwargs["env"]["CODEX_HOME"], str(self.codex_home))

        # A different model confirmed by thread/start must never receive the task.
        sent_requests.clear()
        with mock.patch.object(cb, "find_codex_exe", return_value=self.root / "codex"), \
             mock.patch.object(cb, "_supports_app_server_stdio", return_value=True), \
             mock.patch.object(cb.subprocess, "Popen", side_effect=fake_popen):
            rc, result = self.run_bridge(
                "new", "--cwd", str(self.root), "--prompt", "edit", "--model", "gpt-5-mini",
                "--sandbox", "workspace-write",
            )
        self.assertNotEqual(rc, 0)
        self.assertNotIn("effective_model", result)
        self.assertIn("Codex selected gpt-5", result["error"])
        self.assertEqual(result["cursor"]["offset"], 0)
        self.assertEqual(sent_requests[2]["params"]["sandbox"], "workspace-write")
        self.assertNotIn("turn/start", [r.get("method") for r in sent_requests])
        self.assertEqual(sent_requests[-1]["method"], "thread/unsubscribe")

    def test_new_via_app_server_timeout_preserves_thread_id_and_terminates_process(self) -> None:
        tid = "01a20000-0000-7000-8000-000000000061"
        rollout = self.write_rollout(tid)
        sent_methods: list[str] = []
        terminated = False

        class FakeStdin:
            def __init__(self, out_queue) -> None:
                self.out_queue = out_queue

            def write(self, data: bytes) -> int:
                msg = json.loads(data.decode("utf-8"))
                method = msg.get("method")
                sent_methods.append(method)
                req_id = msg.get("id")
                if method == "initialize":
                    self.out_queue.append(json.dumps({"id": req_id, "result": {}}).encode("utf-8") + b"\n")
                elif method == "thread/start":
                    self.out_queue.append(json.dumps({
                        "id": req_id,
                        "result": {"thread": {"id": tid, "source": "vscode", "path": str(rollout)}},
                    }).encode("utf-8") + b"\n")
                elif method == "thread/unsubscribe":
                    self.out_queue.append(json.dumps({"id": req_id, "result": {}}).encode("utf-8") + b"\n")
                return len(data)

            def flush(self) -> None:
                pass

            def close(self) -> None:
                self.out_queue.append(b"")

        class FakeStdout:
            def __init__(self, out_queue) -> None:
                self.out_queue = out_queue

            def readline(self) -> bytes:
                deadline = cb.time.monotonic() + 2.0
                while not self.out_queue and cb.time.monotonic() < deadline:
                    cb.time.sleep(0.01)
                return self.out_queue.pop(0) if self.out_queue else b""

        class FakeProc:
            def __init__(self, *_a, **_kw) -> None:
                self.out_queue: list[bytes] = []
                self.stdin = FakeStdin(self.out_queue)
                self.stdout = FakeStdout(self.out_queue)
                self.stderr = io.BytesIO(b"")
                self.returncode: int | None = None

            def poll(self) -> int | None:
                return self.returncode

            def wait(self, timeout: float | None = None) -> int:
                nonlocal terminated
                if not terminated:
                    raise subprocess.TimeoutExpired(["codex"], timeout or 1.0)
                self.returncode = -15
                return -15

            def terminate(self) -> None:
                nonlocal terminated
                terminated = True

            def kill(self) -> None:
                nonlocal terminated
                terminated = True

        with mock.patch.object(cb, "find_codex_exe", return_value=self.root / "codex"), \
             mock.patch.object(cb, "_supports_app_server_stdio", return_value=True), \
             mock.patch.object(cb.subprocess, "Popen", side_effect=FakeProc):
            rc, result = self.run_bridge("new", "--cwd", str(self.root), "--prompt", "slow", "--timeout", "0.2")

        self.assertEqual(rc, 1)
        self.assertEqual(result["status"], "timeout")
        self.assertEqual(result["backend"], "app-server")
        self.assertEqual(result["thread_id"], tid)
        self.assertIsNone(result["desktop_visible"])
        self.assertTrue(result["desktop_source_eligible"])
        self.assertTrue(result["process_exited"])
        self.assertTrue(terminated)
        self.assertIn("thread/unsubscribe", sent_methods)

    def test_new_backend_auto_falls_back_to_exec_and_explicit_app_server_errors(self) -> None:
        tid = "01a20000-0000-7000-8000-000000000062"
        self.write_rollout(tid)
        stream = _jsonl(
            {"type": "thread.started", "thread_id": tid},
            {"type": "item.completed", "item": {"type": "agent_message", "text": "fallback ok"}},
            {"type": "turn.completed"},
        ).decode("utf-8")

        with mock.patch.object(cb, "find_codex_exe", return_value=self.root / "codex"), \
             mock.patch.object(cb, "_supports_app_server_stdio", return_value=False), \
             mock.patch.object(cb.subprocess, "run", return_value=subprocess.CompletedProcess(
                 ["codex", "exec"], 0, stdout=stream, stderr=""
             )):
            rc_auto, res_auto = self.run_bridge("new", "--cwd", str(self.root), "--prompt", "hi")
            rc_strict, res_strict = self.run_bridge(
                "new", "--cwd", str(self.root), "--prompt", "hi", "--backend", "app-server"
            )

        self.assertEqual(rc_auto, 0)
        self.assertEqual(res_auto["backend"], "exec")
        self.assertFalse(res_auto["desktop_visible"])
        self.assertEqual(res_auto["reply"], "fallback ok")
        self.assertEqual(rc_strict, 2)
        self.assertEqual(res_strict["status"], "error")

    def test_new_app_server_only_falls_back_after_definite_creation_rejection(self) -> None:
        tid = "01a20000-0000-7000-8000-000000000067"
        self.write_rollout(tid)
        marker = self.root / "request-received"
        real_popen = subprocess.Popen
        exec_stdout = _jsonl(
            {"type": "thread.started", "thread_id": tid},
            {"type": "turn.completed"},
        ).decode("utf-8")

        for scenario in ("unsupported", "disconnected"):
            with self.subTest(scenario=scenario):
                children = []

                def launch_stub(_cmd, **kwargs):
                    child = real_popen(
                        [sys.executable, "-B", "-c", _APP_SERVER_STUB, scenario, str(marker), tid],
                        **kwargs,
                    )
                    children.append(child)
                    self.addCleanup(self.reap_child, child)
                    return child

                with mock.patch.object(cb, "find_codex_exe", return_value=self.root / "codex"), \
                     mock.patch.object(cb, "_supports_app_server_stdio", return_value=True), \
                     mock.patch.object(cb.subprocess, "Popen", side_effect=launch_stub), \
                     mock.patch.object(cb.subprocess, "run", return_value=subprocess.CompletedProcess(
                         ["codex", "exec"], 0, stdout=exec_stdout, stderr="",
                     )) as run_exec:
                    rc, result = self.run_bridge(
                        "new", "--cwd", str(self.root), "--prompt", "hello", "--timeout", "2",
                    )
                self.assertEqual(len(children), 1)
                self.assertIsNotNone(children[0].poll())
                if scenario == "unsupported":
                    self.assertEqual(rc, 0, result)
                    self.assertEqual(result["backend"], "exec")
                    run_exec.assert_called_once()
                    self.assertFalse(marker.exists())
                else:
                    self.assertEqual(rc, 1, result)
                    self.assertEqual(result["backend"], "app-server")
                    self.assertTrue(result["thread_creation_uncertain"])
                    self.assertTrue(result["process_exited"])
                    self.assertTrue(marker.is_file())
                    run_exec.assert_not_called()

    def test_new_app_server_deadline_covers_a_blocked_stdin_write(self) -> None:
        tid = "01a20000-0000-7000-8000-000000000068"
        self.write_rollout(tid)
        marker = self.root / "blocked-pipe-ready"
        real_popen = subprocess.Popen
        children = []

        def launch_stub(_cmd, **kwargs):
            child = real_popen(
                [sys.executable, "-B", "-c", _APP_SERVER_STUB, "blocked", str(marker), tid],
                **kwargs,
            )
            children.append(child)
            self.addCleanup(self.reap_child, child)
            return child

        started_at = time.monotonic()
        with mock.patch.object(cb, "find_codex_exe", return_value=self.root / "codex"), \
             mock.patch.object(cb, "_supports_app_server_stdio", return_value=True), \
             mock.patch.object(cb.subprocess, "Popen", side_effect=launch_stub):
            rc, result = self.run_bridge(
                "new", "--cwd", str(self.root), "--prompt", "x" * 262144, "--timeout", "1",
            )
        self.assertLess(time.monotonic() - started_at, 7)
        self.assertTrue(marker.is_file())
        self.assertEqual(rc, 1, result)
        self.assertEqual(result["status"], "timeout")
        self.assertEqual(result["thread_id"], tid)
        self.assertTrue(result["process_exited"])
        self.assertEqual(len(children), 1)
        self.assertIsNotNone(children[0].poll())

    def test_linux_inotify_handles_shared_descriptors_and_continuous_events(self) -> None:
        tid = "01a20000-0000-7000-8000-000000000063"
        tag = "linux-rot"
        first = self.write_rollout(tid, _event("task_started", turn_id="target"))
        sibling = self.sessions.with_name("07")
        sibling.mkdir()
        alias = self.sessions.with_name("08")
        alias.mkdir()
        second = sibling / f"rollout-2026-12-07T00-00-01-{tid}.jsonl"
        meta = {"type": "session_meta", "payload": {"id": tid, "cwd": str(self.root)}}

        watches: dict[Path, int] = {}
        removed_wds: list[int] = []
        closed_fds: list[int] = []
        poll_count = 0
        read_count = 0
        shared_wd = 90

        class FakeLibc:
            def inotify_init1(self, _flags: int) -> int:
                return 77

            def inotify_add_watch(self, _fd: int, path_bytes: bytes, _mask: int) -> int:
                path = Path(os.fsdecode(path_bytes))
                if path in (sibling, alias):
                    return watches.setdefault(path, shared_wd)
                return watches.setdefault(path, len(watches) + 1)

            def inotify_rm_watch(self, _fd: int, wd: int) -> int:
                removed_wds.append(wd)
                return 0

        class FakePoll:
            def register(_self, fd: int, events: int) -> None:
                self.assertEqual((fd, events), (77, 1))

            def poll(_self, _timeout: int) -> list[tuple[int, int]]:
                nonlocal poll_count
                poll_count += 1
                if poll_count == 1:
                    self.assertEqual(watches[alias], watches[sibling])
                    alias.rmdir()
                elif poll_count == 2:
                    self.assertNotIn(shared_wd, removed_wds)
                    second.write_bytes(_jsonl(
                        meta,
                        _message("user", f"[codex-bridge-turn:{tag}]\nlinux request"),
                        _event("task_complete", turn_id="target", last_agent_message="linux rotated"),
                    ))
                else:
                    self.fail("watch did not process the new shard before the next poll")
                return [(77, 1)]

        def fake_read(_fd: int, _size: int) -> bytes:
            nonlocal read_count
            read_count += 1
            self.assertEqual(read_count, poll_count, "queued events must not prevent parsing before the next poll")
            return struct.pack("=iIII", shared_wd, cb.IN_CREATE, 0, 0)

        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(cb, "_load_linux_libc", return_value=FakeLibc()))
            stack.enter_context(mock.patch.object(cb.select, "poll", FakePoll, create=True))
            for flag, value in (("POLLIN", 1), ("POLLERR", 8), ("POLLHUP", 16), ("POLLNVAL", 32)):
                stack.enter_context(mock.patch.object(cb.select, flag, value, create=True))
            for flag, value in (("O_NONBLOCK", 0o4000), ("O_CLOEXEC", 0o2000000)):
                stack.enter_context(mock.patch.object(cb.os, flag, value, create=True))
            stack.enter_context(mock.patch.object(cb.os, "read", side_effect=fake_read))
            stack.enter_context(mock.patch.object(cb.os, "close", side_effect=closed_fds.append))
            result = cb.watch_rollout_inotify(
                tid, first, 0, 1.0, self.codex_home / "sessions", correlation_id=tag
            )

        self.assertEqual(read_count, 2)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["reply"], "linux rotated")
        self.assertEqual(Path(result["rollout_path"]), second)
        self.assertEqual(closed_fds, [77])

    def test_linux_doctor_backend_and_open_project_desktop_unavailable(self) -> None:
        fake_bin = self.root / "codex"
        fake_bin.write_text("#!/bin/sh\n", encoding="utf-8")
        new_proj = self.root / "linux-proj"

        with mock.patch.object(cb.sys, "platform", "linux"), \
             mock.patch.object(cb, "find_codex_exe", return_value=fake_bin), \
             mock.patch.object(cb, "_queue_capabilities", return_value=(True, True, True)), \
             mock.patch.object(cb, "_supports_app_server_stdio", return_value=True), \
             mock.patch.object(cb, "_supports_app_command", return_value=False):
            rc_doc, doc = _run_cli(["doctor"])
            rc_open, opened = self.run_bridge("open-project", "--path", str(new_proj))

        self.assertEqual(rc_doc, 0)
        self.assertEqual(doc["platform"], "linux")
        self.assertEqual(doc["watch_backend"], "linux_inotify")
        self.assertTrue(doc["app_server_supported"])
        self.assertEqual(rc_open, 0)
        self.assertEqual(opened["status"], "desktop_unavailable")
        self.assertFalse(opened["desktop_supported"])
        self.assertTrue(opened["created_dir"])
        self.assertTrue(new_proj.is_dir())

    def test_agent_markers_are_independent_of_title_prefix_and_survive_exec_fallback(self) -> None:
        tid = "01a20000-0000-7000-8000-000000000131"
        stream = _jsonl({"type": "thread.started", "thread_id": tid}, {"type": "turn.completed"}).decode("utf-8")
        with mock.patch.object(cb, "find_codex_exe", return_value=self.root / "codex"), \
             mock.patch.object(cb, "_supports_app_server_stdio", return_value=True), \
             mock.patch.object(cb, "_run_new_via_app_server", return_value=(0, {"status": "completed"})) as start, \
             mock.patch.object(cb.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, stream, "")) as run:
            rc, result = self.run_bridge(
                "new", "--cwd", str(self.root), "--title", "Task", "--no-prefix", "--agent", "claude-code", "--init-only"
            )
            self.assertEqual(rc, 0, result)
            tag = result["correlation_id"]
            self.assertRegex(tag, r"^cc\.[0-9a-f]{32}$")
            self.assertEqual(start.call_args.kwargs["title"], "Task")
            self.assertEqual(start.call_args.kwargs["prompt"], f"[codex-bridge-turn:{tag}]\n{cb._INIT_ONLY_PROMPT}")
            start.return_value = (1, {"_fallback_eligible": True, "error": "unsupported"})
            rc, result = self.run_bridge(
                "new", "--cwd", str(self.root), "--agent", "ag", "--tag", "request",
                "--title", "Task", "--prefix", "Team", "--prompt", "inspect",
            )
            self.assertEqual(rc, 0, result)
            self.assertEqual(result["correlation_id"], "ag.request")
            self.assertEqual(start.call_args.kwargs["title"], "[Team] Task")
            self.assertEqual(start.call_args.kwargs["prompt"], "[codex-bridge-turn:ag.request]\ninspect")
            self.assertEqual(run.call_args.kwargs["input"], start.call_args.kwargs["prompt"])

    def test_agent_tags_preserve_markers_and_reject_conflicts_before_dispatch(self) -> None:
        tid = "01a20000-0000-7000-8000-000000000132"
        with mock.patch.object(cb, "find_codex_exe", return_value=self.root / "codex"), \
             mock.patch.object(cb.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "", "")) as run:
            for agent, prefix, host in [
                ("CC", "cc", "claude-code"), ("antigravity", "ag", "antigravity"),
                ("pi", "pi", "pi"), ("opencode", "oc", "opencode"),
                ("codex", "codex", "codex"), ("My Tool", "agent.my-tool", "my-tool"),
            ]:
                with self.subTest(agent=agent):
                    tag = f"{prefix}.abc"
                    text = f"[codex-bridge-turn:{tag}]\noriginal"
                    rc, result = self.run_bridge("queue", "--thread", tid, "--message", text, "--agent", agent, "--tag", tag)
                    self.assertEqual(rc, 0, result)
                    self.assertEqual(result["correlation_id"], tag)
                    self.assertEqual(cb._agent_from_tag(tag), host)
                    self.assertEqual(run.call_args.args[0][-1], text)
            run.reset_mock()
            for flags in (["--tag", "oc.xyz"], ["--tag", "x" * 128], ["--tag", "cc.different"]):
                rc, result = self.run_bridge(
                    "queue", "--thread", tid, "--agent", "cc", *flags, "--message", "[codex-bridge-turn:cc.abc]\nbody"
                )
                self.assertEqual(rc, 2, result)
                self.assertFalse(result["enqueued"])
            run.assert_not_called()

    @unittest.skipUnless(_WATCH_SUPPORTED, "send requires a native file-event backend")
    def test_agent_changes_since_sync_require_resync_and_both_history_sources_identify_sender(self) -> None:
        tid = "01a20000-0000-7000-8000-000000000133"
        rollout = self.write_rollout(tid)
        _, found = self.run_bridge("find", "--thread", tid)
        cursor = json.dumps(found["cursor"])
        tagged = "[codex-bridge-turn:oc.a1]\nnew input"
        _append(rollout, _message("user", tagged))
        with mock.patch.object(cb, "find_codex_exe", return_value=self.root / "codex"), \
             mock.patch.object(cb, "_run_queue") as enqueue:
            rc, result = self.run_bridge(
                "send", "--thread", tid, "--agent", "pi", "--tag", "b2", "--cursor", cursor, "--message", "follow up"
            )
            self.assertEqual((rc, result["status"], result["reason"]), (2, "resync_required", "unseen_agent_messages"))
            self.assertEqual(result["correlation_id"], "pi.b2")
            self.assertEqual(result["unseen_agent_messages"], 1)
            self.assertFalse(result["enqueued"])
            enqueue.assert_not_called()
        _, synced = self.run_bridge("sync", "--thread", tid, "--cursor", cursor)
        _, local = self.run_bridge("history", "--thread", tid, "--rollout-only")
        rpc = cb._extract_app_server_turns_messages([{"id": "t", "items": [{"type": "userMessage", "text": tagged}]}])
        for message in (synced["messages"][0], local["messages"][0], rpc[0]):
            self.assertEqual((message["origin"], message["agent"], message["text"]), ("bridge", "opencode", "new input"))
        legacy = cb._sync_message(_jsonl(_message("user", "[codex-bridge-turn:legacy.abc]\nrequest")))
        self.assertEqual(legacy["correlation_id"], "legacy.abc")
        self.assertIsNone(legacy["agent"])

    def test_new_title_uses_host_prefix_unless_overridden(self) -> None:
        with mock.patch.object(cb, "find_codex_exe", return_value=self.root / "codex"), \
             mock.patch.object(cb, "_supports_app_server_stdio", return_value=True), \
             mock.patch.object(cb, "_run_new_via_app_server", return_value=(0, {"status": "completed"})) as start:
            for agent, title, flags, expected in [
                ("claude-code", "Task", [], "[CC] Task"),
                ("antigravity", "Task", [], "[AG] Task"),
                ("pi", "Task", [], "[Pi] Task"),
                ("opencode", "Task", [], "[OC] Task"),
                ("codex", "Task", [], "[Codex] Task"),
                ("unknown", "Task", [], "Task"),
                ("claude-code", "[CC] Task", [], "[CC] Task"),
                ("claude-code", "Task", ["--prefix", "Team"], "[Team] Task"),
                ("claude-code", "Task", ["--prefix", "[Team]"], "[Team] Task"),
                ("claude-code", "Task", ["--no-prefix"], "Task"),
            ]:
                with self.subTest(agent=agent, title=title, flags=flags):
                    rc, result = self.run_bridge(
                        "new", "--cwd", str(self.root), "--agent", agent, "--title", title, "--init-only", *flags
                    )
                    self.assertEqual(rc, 0, result)
                    self.assertEqual(start.call_args.kwargs["title"], expected)

    def test_new_with_title_sets_thread_name_before_unsubscribe(self) -> None:
        tid = "01a20000-0000-7000-8000-000000000070"
        rollout = self.write_rollout(tid)
        sent_requests: list[dict] = []

        class FakeStdin:
            def __init__(self, out_queue: list[bytes]) -> None:
                self.out_queue = out_queue

            def write(self, data: bytes) -> int:
                msg = json.loads(data.decode("utf-8"))
                sent_requests.append(msg)
                method = msg.get("method")
                req_id = msg.get("id")
                if method == "initialize":
                    self.out_queue.append(json.dumps({"id": req_id, "result": {}}).encode("utf-8") + b"\n")
                elif method == "thread/start":
                    self.out_queue.append(json.dumps({
                        "id": req_id,
                        "result": {"thread": {"id": tid, "source": "vscode", "path": str(rollout)}},
                    }).encode("utf-8") + b"\n")
                elif method == "turn/start":
                    self.out_queue.append(json.dumps({"id": req_id, "result": {"turn": {"id": "turn-1"}}}).encode("utf-8") + b"\n")
                    self.out_queue.append(json.dumps({
                        "method": "item/completed",
                        "params": {"threadId": tid, "turnId": "turn-1", "item": {"type": "agentMessage", "text": "ok"}},
                    }).encode("utf-8") + b"\n")
                    self.out_queue.append(json.dumps({
                        "method": "turn/completed",
                        "params": {"threadId": tid, "turn": {"id": "turn-1", "status": "completed"}},
                    }).encode("utf-8") + b"\n")
                elif method == "thread/name/set":
                    self.out_queue.append(json.dumps({"id": req_id, "result": {}}).encode("utf-8") + b"\n")
                elif method == "thread/unsubscribe":
                    self.out_queue.append(json.dumps({"id": req_id, "result": {"status": "unsubscribed"}}).encode("utf-8") + b"\n")
                return len(data)

            def flush(self) -> None:
                pass

            def close(self) -> None:
                self.out_queue.append(b"")

        class FakeStdout:
            def __init__(self, out_queue: list[bytes]) -> None:
                self.out_queue = out_queue

            def readline(self) -> bytes:
                deadline = cb.time.monotonic() + 2.0
                while not self.out_queue and cb.time.monotonic() < deadline:
                    cb.time.sleep(0.01)
                return self.out_queue.pop(0) if self.out_queue else b""

            def close(self) -> None:
                pass

        class FakeProc:
            def __init__(self, *_a, **_kw) -> None:
                self.out_queue: list[bytes] = []
                self.stdin = FakeStdin(self.out_queue)
                self.stdout = FakeStdout(self.out_queue)
                self.stderr = io.BytesIO(b"")
                self.returncode: int | None = None

            def poll(self) -> int | None:
                return self.returncode

            def wait(self, timeout: float | None = None) -> int:
                self.returncode = 0
                return 0

            def terminate(self) -> None:
                self.returncode = 0

            def kill(self) -> None:
                self.returncode = -9

        title_waits = []
        original_get = cb.queue_mod.Queue.get

        def record_deadline(channel, *args, **kwargs):
            item = original_get(channel, *args, **kwargs)
            if isinstance(item, dict) and item.get("id") == 6:
                title_waits.append(kwargs.get("timeout"))
            return item

        with mock.patch.object(cb, "find_codex_exe", return_value=self.root / "codex"), \
             mock.patch.object(cb, "_supports_app_server_stdio", return_value=True), \
             mock.patch.object(cb.queue_mod.Queue, "get", record_deadline), \
             mock.patch.object(cb.subprocess, "Popen", side_effect=FakeProc):
            rc, result = self.run_bridge(
                "new", "--cwd", str(self.root), "--title", "  修复  登录超时\n重连 ",
                "--prompt", "check", "--timeout", "0",
            )
        self.assertEqual(len(title_waits), 1)
        self.assertTrue(0 < title_waits[0] <= 5)

        self.assertEqual(rc, 0)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["title"], "修复 登录超时 重连")
        self.assertTrue(result["title_applied"])
        self.assertIsNone(result["title_error"])
        methods = [m.get("method") for m in sent_requests]
        self.assertEqual(
            methods,
            ["initialize", "initialized", "thread/start", "turn/start", "thread/name/set", "thread/unsubscribe"],
        )
        self.assertEqual(sent_requests[4]["params"], {"threadId": tid, "name": "修复 登录超时 重连"})

    def test_new_with_title_keeps_completed_status_if_rename_fails(self) -> None:
        tid = "01a20000-0000-7000-8000-000000000071"
        rollout = self.write_rollout(tid)

        class FakeStdin:
            def __init__(self, out_queue: list[bytes]) -> None:
                self.out_queue = out_queue

            def write(self, data: bytes) -> int:
                msg = json.loads(data.decode("utf-8"))
                method = msg.get("method")
                req_id = msg.get("id")
                if method == "initialize":
                    self.out_queue.append(json.dumps({"id": req_id, "result": {}}).encode("utf-8") + b"\n")
                elif method == "thread/start":
                    self.out_queue.append(json.dumps({
                        "id": req_id,
                        "result": {"thread": {"id": tid, "source": "vscode", "path": str(rollout)}},
                    }).encode("utf-8") + b"\n")
                elif method == "turn/start":
                    self.out_queue.append(json.dumps({"id": req_id, "result": {"turn": {"id": "turn-1"}}}).encode("utf-8") + b"\n")
                    self.out_queue.append(json.dumps({
                        "method": "item/completed",
                        "params": {"threadId": tid, "turnId": "turn-1", "item": {"type": "agentMessage", "text": "done"}},
                    }).encode("utf-8") + b"\n")
                    self.out_queue.append(json.dumps({
                        "method": "turn/completed",
                        "params": {"threadId": tid, "turn": {"id": "turn-1", "status": "completed"}},
                    }).encode("utf-8") + b"\n")
                elif method == "thread/name/set":
                    self.out_queue.append(json.dumps({
                        "id": req_id, "error": {"code": -32600, "message": "rename rejected"}
                    }).encode("utf-8") + b"\n")
                elif method == "thread/unsubscribe":
                    self.out_queue.append(json.dumps({"id": req_id, "result": {"status": "unsubscribed"}}).encode("utf-8") + b"\n")
                return len(data)

            def flush(self) -> None:
                pass

            def close(self) -> None:
                self.out_queue.append(b"")

        class FakeStdout:
            def __init__(self, out_queue: list[bytes]) -> None:
                self.out_queue = out_queue

            def readline(self) -> bytes:
                deadline = cb.time.monotonic() + 2.0
                while not self.out_queue and cb.time.monotonic() < deadline:
                    cb.time.sleep(0.01)
                return self.out_queue.pop(0) if self.out_queue else b""

            def close(self) -> None:
                pass

        class FakeProc:
            def __init__(self, *_a, **_kw) -> None:
                self.out_queue: list[bytes] = []
                self.stdin = FakeStdin(self.out_queue)
                self.stdout = FakeStdout(self.out_queue)
                self.stderr = io.BytesIO(b"")
                self.returncode: int | None = None

            def poll(self) -> int | None:
                return self.returncode

            def wait(self, timeout: float | None = None) -> int:
                self.returncode = 0
                return 0

            def terminate(self) -> None:
                self.returncode = 0

            def kill(self) -> None:
                self.returncode = -9

        with mock.patch.object(cb, "find_codex_exe", return_value=self.root / "codex"), \
             mock.patch.object(cb, "_supports_app_server_stdio", return_value=True), \
             mock.patch.object(cb.subprocess, "Popen", side_effect=FakeProc):
            rc, result = self.run_bridge("new", "--cwd", str(self.root), "--title", "迁移方案评审", "--prompt", "check")

        self.assertEqual(rc, 0)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["reply"], "done")
        self.assertEqual(result["title"], "迁移方案评审")
        self.assertFalse(result["title_applied"])
        self.assertIn("rename rejected", result["title_error"])
        self.assertIn("Thread title could not be applied", result["warning"])

    def test_new_rejects_blank_or_oversized_title_before_launching_process(self) -> None:
        for bad_title in ("   \n\t ", "a" * (cb.MAX_THREAD_TITLE_LENGTH + 1)):
            with self.subTest(title_len=len(bad_title)):
                with mock.patch.object(cb, "find_codex_exe", return_value=self.root / "codex"), \
                     mock.patch.object(cb.subprocess, "Popen") as popen, \
                     mock.patch.object(cb.subprocess, "run") as proc_run:
                    rc, result = self.run_bridge("new", "--cwd", str(self.root), "--title", bad_title, "--prompt", "hi")
                self.assertEqual(rc, 2)
                self.assertEqual(result["status"], "error")
                popen.assert_not_called()
                proc_run.assert_not_called()

    def test_rename_sets_thread_name_without_thread_resume_and_handles_errors(self) -> None:
        tid = "01a20000-0000-7000-8000-000000000072"
        sent_requests: list[dict] = []
        fail_rpc = False

        class FakeStdin:
            def __init__(self, out_queue: list[bytes]) -> None:
                self.out_queue = out_queue

            def write(self, data: bytes) -> int:
                msg = json.loads(data.decode("utf-8"))
                sent_requests.append(msg)
                method = msg.get("method")
                req_id = msg.get("id")
                if method == "initialize":
                    self.out_queue.append(json.dumps({"id": req_id, "result": {}}).encode("utf-8") + b"\n")
                elif method == "thread/name/set":
                    if fail_rpc:
                        self.out_queue.append(json.dumps({
                            "id": req_id, "error": {"code": -32600, "message": f"no rollout found for thread id {tid}"}
                        }).encode("utf-8") + b"\n")
                    else:
                        self.out_queue.append(json.dumps({"id": req_id, "result": {}}).encode("utf-8") + b"\n")
                return len(data)

            def flush(self) -> None:
                pass

            def close(self) -> None:
                self.out_queue.append(b"")

        class FakeStdout:
            def __init__(self, out_queue: list[bytes]) -> None:
                self.out_queue = out_queue

            def readline(self) -> bytes:
                deadline = cb.time.monotonic() + 2.0
                while not self.out_queue and cb.time.monotonic() < deadline:
                    cb.time.sleep(0.01)
                return self.out_queue.pop(0) if self.out_queue else b""

            def close(self) -> None:
                pass

        class FakeProc:
            def __init__(self, *_a, **_kw) -> None:
                self.out_queue: list[bytes] = []
                self.stdin = FakeStdin(self.out_queue)
                self.stdout = FakeStdout(self.out_queue)
                self.stderr = io.BytesIO(b"")
                self.returncode: int | None = None

            def poll(self) -> int | None:
                return self.returncode

            def wait(self, timeout: float | None = None) -> int:
                self.returncode = 0
                return 0

            def terminate(self) -> None:
                self.returncode = 0

            def kill(self) -> None:
                self.returncode = -9

        with mock.patch.object(cb, "find_codex_exe", return_value=self.root / "codex"), \
             mock.patch.object(cb, "_supports_app_server_stdio", return_value=True), \
             mock.patch.object(cb.subprocess, "Popen", side_effect=FakeProc):
            rc_blank, res_blank = self.run_bridge("rename", "--thread", tid, "--title", "   ")
            self.assertEqual(rc_blank, 2)
            self.assertFalse(res_blank["renamed"])

            rc_ok, res_ok = self.run_bridge("rename", "--thread", tid, "--title", "排查 Redis 连接池泄漏")
            self.assertEqual(rc_ok, 0)
            self.assertEqual(res_ok["status"], "renamed")
            self.assertTrue(res_ok["renamed"])
            self.assertEqual(res_ok["title"], "排查 Redis 连接池泄漏")
            methods = [m.get("method") for m in sent_requests]
            self.assertEqual(methods, ["initialize", "initialized", "thread/name/set"])
            self.assertEqual(sent_requests[-1]["params"]["name"], res_ok["title"])
            self.assertNotIn("thread/resume", methods)

            fail_rpc = True
            rc_err, res_err = self.run_bridge("rename", "--thread", tid, "--title", "无效线程")
            self.assertEqual(rc_err, 1)
            self.assertEqual(res_err["status"], "error")
            self.assertFalse(res_err["renamed"])
            self.assertIn("no rollout found", res_err["error"])

    def test_send_aborts_enqueue_on_rollout_truncation_or_gap(self) -> None:
        tid = "01a20000-0000-7000-8000-000000000073"
        rollout = self.write_rollout(tid, _message("user", "initial message"), _message("assistant", "reply"))
        rc, found = self.run_bridge("find", "--thread", tid)
        self.assertEqual(rc, 0)
        cursor_file = self.root / "send_cursor.json"
        cursor_file.write_text(json.dumps(found["cursor"]), encoding="utf-8")

        # Truncate the rollout so the saved cursor points past EOF / altered bytes.
        meta_only = rollout.read_bytes().splitlines(keepends=True)[0]
        rollout.write_bytes(meta_only)

        with mock.patch.object(cb, "find_codex_exe", return_value=self.root / "codex"), \
             mock.patch.object(cb.subprocess, "run") as queue_proc:
            rc_cur, res_cur = self.run_bridge(
                "send", "--thread", tid, "--cursor-file", str(cursor_file), "--message", "stale request"
            )
            rc_off, res_off = self.run_bridge(
                "send", "--thread", tid, "--path", str(rollout), "--offset", str(found["sync_offset"]),
                "--message", "stale offset request"
            )

        self.assertEqual(rc_cur, 2)
        self.assertEqual(res_cur["status"], "resync_required")
        self.assertTrue(res_cur["gap"])
        self.assertFalse(res_cur["enqueued"])
        self.assertEqual(rc_off, 2)
        self.assertEqual(res_off["status"], "resync_required")
        self.assertTrue(res_off["gap"])
        self.assertFalse(res_off["enqueued"])
        queue_proc.assert_not_called()

    @unittest.skipUnless(_WATCH_SUPPORTED, "send requires a native file-event backend")
    def test_send_aborts_enqueue_when_unseen_human_message_arrives_after_cursor(self) -> None:
        tid = "01a20000-0000-7000-8000-000000000074"
        rollout = self.write_rollout(tid, _message("user", "first"))
        rc, found = self.run_bridge("find", "--thread", tid)
        self.assertEqual(rc, 0)
        cursor_file = self.root / "sync_cursor.json"
        cursor_file.write_text(json.dumps(found["cursor"]), encoding="utf-8")

        # Simulate a human stepping in on Codex App right after sync and before send.
        _append(rollout, _message("user", "keep API signatures unchanged"))

        with mock.patch.object(cb, "find_codex_exe", return_value=self.root / "codex"), \
             mock.patch.object(cb.subprocess, "run") as queue_proc:
            rc, result = self.run_bridge(
                "send", "--thread", tid, "--cursor-file", str(cursor_file),
                "--message", "follow-up based on old context", "--timeout", "5"
            )

        self.assertEqual(rc, 2)
        self.assertEqual(result["status"], "resync_required")
        self.assertEqual(result["reason"], "unseen_human_messages")
        self.assertEqual(result["unseen_human_messages"], 1)
        self.assertIsNone(result["resume_state"])
        self.assertFalse(result["enqueued"])
        queue_proc.assert_not_called()

    @unittest.skipUnless(_WATCH_SUPPORTED, "native file events unavailable")
    def test_send_reads_both_event_inputs_after_the_pause_check(self) -> None:
        tid = "01a20000-0000-7000-8000-000000000192"
        for event, reason in [
            (_event("user_message", message="new constraint"), "unseen_human_messages"),
            (_event("item_completed", item={"type": "userMessage", "text": "[codex-bridge-turn:pi.x]\nhi"}),
             "unseen_agent_messages"),
        ]:
            path = self.write_rollout(tid)
            cursor = self.run_bridge("find", "--thread", tid)[1]["cursor"]

            def inspect(*args, **kwargs):
                _append(path, event)
                return {}

            with mock.patch.object(cb, "_prepare_queue", return_value=["codex", "queue"]), \
                 mock.patch.object(cb, "_inspect_last_turn_state", side_effect=inspect), \
                 mock.patch.object(cb, "_run_queue") as queue:
                rc, result = self.run_bridge("send", "--thread", tid, "--message", "next",
                                             "--cursor", json.dumps(cursor), "--timeout", "1")
            self.assertEqual((rc, result["status"], result["reason"]), (2, "resync_required", reason))
            self.assertIsNone(result["resume_state"])
            queue.assert_not_called()

    @unittest.skipUnless(_WATCH_SUPPORTED, "native file events unavailable")
    def test_send_requires_observed_sandbox_and_does_not_misreport_lost_receipts(self) -> None:
        tid = "01a20000-0000-7000-8000-000000000193"
        path = self.write_rollout(tid)
        args = ("send", "--thread", tid, "--message", "edit", "--require-sandbox", "workspace-write",
                "--timeout", "0.2")
        with mock.patch.object(cb, "_prepare_queue", return_value=["codex", "queue"]), \
             mock.patch.object(cb, "_run_queue", return_value=(1, {"enqueued": None})) as queue:
            for mode, status in [(None, "sandbox_unknown"), ("readOnly", "sandbox_mismatch")]:
                if mode:
                    _append(path, {"type": "turn_context", "payload": {"turn_id": "old", "sandboxPolicy": {"type": mode}}})
                rc, result = self.run_bridge(*args)
                self.assertEqual((rc, result["status"]), (2, status))
                self.assertIs(result["enqueued"], False)
                self.assertIsNone(result["resume_state"])
                self.assertNotIn("effective_sandbox", result)
            queue.assert_not_called()
            _append(path, {"type": "turn_context", "payload": {"turn_id": "new", "sandbox": "workspace-write"}})
            rc, result = self.run_bridge(*args)
            queue.assert_called_once()
        self.assertEqual((rc, result["status"], result["target_seen"]), (1, "timeout", False))
        self.assertIsNone(result["enqueued"])
        self.assertNotIn("queue_likely_paused", result)
        self.assertIn("uncertain", result["diagnosis"])
        self.assertIsNotNone(result["resume_state"])

    def test_new_with_title_attempts_rename_even_when_first_turn_times_out(self) -> None:
        tid = "01a20000-0000-7000-8000-000000000075"
        rollout = self.write_rollout(tid)
        sent_methods: list[str] = []

        class FakeStdin:
            def __init__(self, out_queue: list[bytes]) -> None:
                self.out_queue = out_queue

            def write(self, data: bytes) -> int:
                msg = json.loads(data.decode("utf-8"))
                method = msg.get("method")
                sent_methods.append(method)
                req_id = msg.get("id")
                if method == "initialize":
                    self.out_queue.append(json.dumps({"id": req_id, "result": {}}).encode("utf-8") + b"\n")
                elif method == "thread/start":
                    self.out_queue.append(json.dumps({
                        "id": req_id,
                        "result": {"thread": {"id": tid, "source": "vscode", "path": str(rollout)}},
                    }).encode("utf-8") + b"\n")
                elif method == "turn/start":
                    self.out_queue.append(json.dumps({"id": req_id, "result": {"turn": {"id": "turn-slow"}}}).encode("utf-8") + b"\n")
                elif method == "turn/interrupt":
                    self.out_queue.append(json.dumps({"id": req_id, "result": {}}).encode("utf-8") + b"\n")
                elif method == "thread/name/set":
                    self.out_queue.append(json.dumps({"id": req_id, "result": {}}).encode("utf-8") + b"\n")
                elif method == "thread/unsubscribe":
                    self.out_queue.append(json.dumps({"id": req_id, "result": {"status": "unsubscribed"}}).encode("utf-8") + b"\n")
                return len(data)

            def flush(self) -> None:
                pass

            def close(self) -> None:
                self.out_queue.append(b"")

        class FakeStdout:
            def __init__(self, out_queue: list[bytes]) -> None:
                self.out_queue = out_queue

            def readline(self) -> bytes:
                deadline = cb.time.monotonic() + 2.0
                while not self.out_queue and cb.time.monotonic() < deadline:
                    cb.time.sleep(0.01)
                return self.out_queue.pop(0) if self.out_queue else b""

            def close(self) -> None:
                pass

        class FakeProc:
            def __init__(self, *_a, **_kw) -> None:
                self.out_queue: list[bytes] = []
                self.stdin = FakeStdin(self.out_queue)
                self.stdout = FakeStdout(self.out_queue)
                self.stderr = io.BytesIO(b"")
                self.returncode: int | None = None

            def poll(self) -> int | None:
                return self.returncode

            def wait(self, timeout: float | None = None) -> int:
                self.returncode = 0
                return 0

            def terminate(self) -> None:
                self.returncode = 0

            def kill(self) -> None:
                self.returncode = -9

        with mock.patch.object(cb, "find_codex_exe", return_value=self.root / "codex"), \
             mock.patch.object(cb, "_supports_app_server_stdio", return_value=True), \
             mock.patch.object(cb.subprocess, "Popen", side_effect=FakeProc):
            rc, result = self.run_bridge(
                "new", "--cwd", str(self.root), "--title", "慢任务中断补标题", "--prompt", "slow", "--timeout", "0.2"
            )

        self.assertEqual(rc, 1)
        self.assertEqual(result["status"], "timeout")
        self.assertEqual(result["thread_id"], tid)
        self.assertEqual(result["title"], "慢任务中断补标题")
        self.assertTrue(result["title_applied"])
        self.assertIn("thread/name/set", sent_methods)
        self.assertLess(sent_methods.index("thread/name/set"), sent_methods.index("thread/unsubscribe"))

    def test_rename_rejects_malformed_rpc_response_and_reports_uncertain_on_eof(self) -> None:
        tid = "01a20000-0000-7000-8000-000000000076"
        mode = "malformed"

        class FakeStdin:
            def __init__(self, out_queue: list[bytes]) -> None:
                self.out_queue = out_queue

            def write(self, data: bytes) -> int:
                msg = json.loads(data.decode("utf-8"))
                method = msg.get("method")
                req_id = msg.get("id")
                if method == "initialize":
                    self.out_queue.append(json.dumps({"id": req_id, "result": {}}).encode("utf-8") + b"\n")
                elif method == "thread/name/set":
                    if mode == "malformed":
                        self.out_queue.append(json.dumps({"id": req_id}).encode("utf-8") + b"\n")
                    elif mode == "both_result_and_null_error":
                        self.out_queue.append(
                            json.dumps({"id": req_id, "result": {}, "error": None}).encode("utf-8") + b"\n"
                        )
                    elif mode == "float_id_then_eof":
                        self.out_queue.append(
                            json.dumps({"id": float(req_id), "result": {}}).encode("utf-8") + b"\n"
                        )
                        self.out_queue.append(b"")
                    elif mode == "rpc_error":
                        self.out_queue.append(
                            json.dumps({"id": req_id, "error": {"code": -32000, "message": "rejected"}}).encode("utf-8") + b"\n"
                        )
                    else:
                        self.out_queue.append(b"")
                return len(data)

            def flush(self) -> None:
                pass

            def close(self) -> None:
                self.out_queue.append(b"")

        class FakeStdout:
            def __init__(self, out_queue: list[bytes]) -> None:
                self.out_queue = out_queue

            def readline(self) -> bytes:
                deadline = cb.time.monotonic() + 2.0
                while not self.out_queue and cb.time.monotonic() < deadline:
                    cb.time.sleep(0.01)
                return self.out_queue.pop(0) if self.out_queue else b""

            def close(self) -> None:
                pass

        class FakeProc:
            def __init__(self, *_a, **_kw) -> None:
                self.out_queue: list[bytes] = []
                self.stdin = FakeStdin(self.out_queue)
                self.stdout = FakeStdout(self.out_queue)
                self.stderr = io.BytesIO(b"")
                self.returncode: int | None = None

            def poll(self) -> int | None:
                return self.returncode

            def wait(self, timeout: float | None = None) -> int:
                self.returncode = 0
                return 0

            def terminate(self) -> None:
                self.returncode = 0

            def kill(self) -> None:
                self.returncode = -9

        with mock.patch.object(cb, "find_codex_exe", return_value=self.root / "codex"), \
             mock.patch.object(cb, "_supports_app_server_stdio", return_value=True), \
             mock.patch.object(cb.subprocess, "Popen", side_effect=FakeProc):
            for uncertain_mode in ("malformed", "both_result_and_null_error", "float_id_then_eof", "eof"):
                mode = uncertain_mode
                rc_u, res_u = self.run_bridge("rename", "--thread", tid, "--title", "写入后未确认")
                self.assertEqual(rc_u, 1, uncertain_mode)
                self.assertEqual(res_u["status"], "uncertain", uncertain_mode)
                self.assertIsNone(res_u["renamed"], uncertain_mode)

            mode = "rpc_error"
            rc_err, res_err = self.run_bridge("rename", "--thread", tid, "--title", "明确拒绝")
            self.assertEqual(rc_err, 1)
            self.assertEqual(res_err["status"], "error")
            self.assertFalse(res_err["renamed"])

    def test_status_diagnoses_completed_in_progress_queued_and_unknown_deliveries(self) -> None:
        tid = "01a20000-0000-7000-8000-000000000077"
        tag = "diag-turn"
        rollout = self.write_rollout(tid)

        # 1. Queued (detected via official thread/queue/list data[].input with experimentalApi)
        seen_experimental: list[bool] = []

        def fake_queue_probe(_exe, _home, calls, timeout_sec=10.0, *, experimental_api=False):
            seen_experimental.append(experimental_api)
            params = calls[0][1]
            if params.get("cursor") is None:
                return {
                    "thread/queue/list": {
                        "data": [{"id": "q-other", "input": [{"type": "text", "text": "unrelated"}]}],
                        "nextCursor": "page-2",
                    }
                }
            return {
                "thread/queue/list": {
                    "data": [{
                        "id": "q-123",
                        "input": [{"type": "text", "text": f"[codex-bridge-turn:{tag}]\nhi"}],
                    }],
                    "nextCursor": None,
                }
            }

        with mock.patch.object(cb, "find_codex_exe", return_value=self.root / "codex"), \
             mock.patch.object(cb, "_call_app_server_readonly", side_effect=fake_queue_probe):
            rc_q, res_q = self.run_bridge("status", "--thread", tid, "--tag", tag, "--queue-id", "q-123")
        self.assertEqual(rc_q, 0)
        self.assertEqual(res_q["status"], "queued")
        self.assertTrue(res_q["queue_entry_found"])
        self.assertEqual(seen_experimental, [True, True])

        # 2. Pending or unknown when queue probe is unsupported
        with mock.patch.object(cb, "find_codex_exe", return_value=self.root / "codex"), \
             mock.patch.object(cb, "_call_app_server_readonly", return_value={"thread/queue/list": None}):
            rc_u, res_u = self.run_bridge("status", "--thread", tid, "--tag", tag, "--queue-id", "q-123")
        self.assertEqual(rc_u, 0)
        self.assertEqual(res_u["status"], "pending_or_unknown")
        self.assertEqual(res_u["queue_probe"], "unsupported")

        # 3. In progress once the tagged turn starts (also verify non-zero --cursor-file works without offset conflict)
        _, found = self.run_bridge("find", "--thread", tid)
        cursor_file = self.root / "status_cursor.json"
        cursor_file.write_text(json.dumps(found["cursor"]), encoding="utf-8")
        _append(rollout, _event("task_started", turn_id="t-diag"), _message("user", f"[codex-bridge-turn:{tag}]\ncheck"))
        rc_p, res_p = self.run_bridge("status", "--thread", tid, "--tag", tag, "--cursor-file", str(cursor_file))
        self.assertEqual(rc_p, 0)
        self.assertEqual(res_p["status"], "in_progress")
        self.assertTrue(res_p["target_seen"])
        self.assertIsNotNone(res_p["resume_state"])

        # 4. Completed once task_complete arrives
        _append(rollout, _event("task_complete", turn_id="t-diag", last_agent_message="all clear"))
        rc_c, res_c = self.run_bridge("status", "--thread", tid, "--tag", tag, "--cursor-file", str(cursor_file))
        self.assertEqual(rc_c, 0)
        self.assertEqual(res_c["status"], "completed")
        self.assertEqual(res_c["reply"], "all clear")

    def test_recover_checks_only_the_original_tag_without_writing_or_resending(self) -> None:
        tid = "01a20000-0000-7000-8000-000000000181"
        rollout = self.write_rollout(
            tid,
            {"type": "turn_context", "payload": {"turn_id": "other", "model": "unrelated"}},
            _message("assistant", "unrelated answer"),
            _event("task_complete", turn_id="other"),
            _event("task_started", turn_id="target"),
            _event("user_message", message="[codex-bridge-turn:old-tag]\ncheck", queue_id="q-old"),
        )
        args = ("recover", "--thread", tid, "--tag", "old-tag", "--queue-id", "q-old")
        before = {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()}
        with mock.patch.object(cb, "_run_watch") as watch, mock.patch.object(cb, "_run_queue") as queue:
            rc, result = self.run_bridge(*args)
            self.assertEqual((rc, result["status"], result["turn_id"]), (0, "in_progress", "target"))
            self.assertEqual(result["resume_state"]["turn_fields"], {})
            self.assertIsNone(result["resume_state"]["last_final_answer"])
            self.assertEqual(before, {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()})
            _append(rollout, _event("task_complete", turn_id="target", last_agent_message="right"),
                    _event("task_started", turn_id="later"), _event("task_complete", turn_id="later", last_agent_message="wrong"))
            rc, result = self.run_bridge(*args, "--wait", "2")
            self.assertEqual((rc, result["status"], result["reply"]), (0, "completed", "right"))
            self.assertEqual(result["queue_id"], "q-old")
            self.assertNotIn("effective_model", result)
            watch.assert_not_called()
            queue.assert_not_called()

    def test_recover_rejects_conflicting_running_receipt_before_wait(self) -> None:
        tid = "01a20000-0000-7000-8000-000000000196"
        self.write_rollout(tid, _event("task_started", turn_id="running"),
                           _event("user_message", message="[codex-bridge-turn:cc.run]\nwork", queue_id="actual"))
        with mock.patch.object(cb, "_run_watch", return_value=(1, {"status": "timeout"})) as watch:
            for wait in ("0", "1"):
                with self.subTest(wait=wait):
                    rc, result = self.run_bridge("recover", "--thread", tid, "--tag", "cc.run",
                                                 "--queue-id", "wrong", "--wait", wait)
                    self.assertEqual((rc, result["status"]), (2, "ambiguous"))
                    self.assertIsNone(result.get("resume_state"))
            watch.assert_not_called()

    def test_pending_and_recover_distinguish_receipts_for_a_reused_tag(self) -> None:
        tid = "01a20000-0000-7000-8000-000000000197"
        marker = "[codex-bridge-turn:cc.same]\nwork"
        path = self.write_rollout(tid, _event("task_started", turn_id="first"),
                                  _event("user_message", message=marker, queueId="old"))
        entries = [{"id": "old", "input": marker}, {"id": "new", "input": marker}]
        args = ("recover", "--thread", tid, "--tag", "cc.same")
        with mock.patch.object(cb, "find_codex_exe", return_value=self.root / "codex"), \
             mock.patch.object(cb, "_queue_snapshots", return_value={tid: ("checked", entries)}):
            active = self.run_bridge("pending")[1]["tasks"]
            self.assertCountEqual([(t["status"], t["queue_id"]) for t in active],
                                  [("in_progress", "old"), ("queued", "new")])
            _append(path, _event("task_complete", turn_id="first", last_agent_message="old answer"))
            task, = self.run_bridge("pending")[1]["tasks"]
            self.assertEqual((task["status"], task["queue_id"]), ("queued", "new"))
            for receipt in ("new", None):
                entries[-1]["id"] = receipt
                rc, result = self.run_bridge(*args)
                self.assertEqual((rc, result["status"]), (2, "ambiguous"))
                self.assertNotIn("reply", result)
            self.assertEqual(self.run_bridge(*args, "--queue-id", "old")[1]["reply"], "old answer")
            entries.pop()
            self.assertEqual(self.run_bridge(*args)[1]["reply"], "old answer")

    def test_recover_never_attaches_an_unverified_receipt_to_an_old_answer(self) -> None:
        tid = "01a20000-0000-7000-8000-000000000188"
        self.write_rollout(tid, _event("task_started", turn_id="old"),
                           _message("user", "[codex-bridge-turn:cc.old]\noriginal"),
                           _event("task_complete", turn_id="old", last_agent_message="old result"))
        args = ("recover", "--thread", tid, "--tag", "cc.old")
        rc, result = self.run_bridge(*args, "--queue-id", "unverified")
        self.assertEqual((rc, result["status"]), (2, "ambiguous"))
        self.assertIsNone(result.get("queue_id"))
        self.assertNotIn("reply", result)
        with mock.patch.object(cb, "_probe_queue_list", return_value=("checked", {"id": "new"})):
            self.assertEqual(self.run_bridge(*args)[1]["status"], "ambiguous")
        self.assertEqual(self.run_bridge(*args)[1]["reply"], "old result")

    @unittest.skipUnless(_WATCH_SUPPORTED, "native file events unavailable")
    def test_recover_wait_checks_the_tail_for_reused_tags_and_blocked_shards(self) -> None:
        tid = "01a20000-0000-7000-8000-000000000189"
        marker = _message("user", "[codex-bridge-turn:same]\nwork")
        watch = cb._run_watch
        for status in ("ambiguous", "gap"):
            path = self.write_rollout(tid, _event("task_started", turn_id="first"), marker)

            def finish(*args, **kwargs):
                _append(path, _event("task_complete", turn_id="first", last_agent_message="first answer"))
                if status == "ambiguous":
                    _append(path, _event("task_started", turn_id="second"), marker)
                else:
                    path.with_name(path.name.replace("T11-00", "T11-01") + ".zst").write_bytes(b"compressed")
                return watch(*args, **kwargs)

            with mock.patch.object(cb, "_run_watch", side_effect=finish) as wait:
                rc, result = self.run_bridge("recover", "--thread", tid, "--tag", "same", "--wait", "1")
            wait.assert_called_once()
            self.assertEqual((rc, result["status"]), (2, status))
            self.assertNotIn("reply", result)
            if status == "gap":
                self.assertTrue(result["gap"] and result["blocked"] and result["gaps"])

    def test_recover_never_waits_on_failed_aborted_unknown_paused_or_missing_rollouts(self) -> None:
        tid = "01a20000-0000-7000-8000-000000000182"
        rollout = self.write_rollout(tid)
        with mock.patch.object(cb, "_run_watch") as watch:
            for tag, kind in (("failed", "turn_failed"), ("aborted", "turn_aborted")):
                _append(rollout, _event("task_started", turn_id=tag),
                        _message("user", f"[codex-bridge-turn:{tag}]\ntask"), _event(kind, turn_id=tag))
                rc, result = self.run_bridge("recover", "--thread", tid, "--tag", tag, "--wait", "1")
                self.assertEqual((rc, result["status"]), (1, tag))
            _, result = self.run_bridge("recover", "--thread", tid, "--tag", "unknown", "--wait", "1")
            self.assertEqual(result["status"], "pending_or_unknown")
            with mock.patch.object(cb, "_probe_queue_list", return_value=("checked", {"id": "q"})):
                _, result = self.run_bridge("recover", "--thread", tid, "--tag", "next", "--wait", "1")
                self.assertEqual(result["status"], "queued")
                self.assertTrue(result["queue_likely_paused"])
                self.assertFalse(result["target_seen"])
                self.assertNotIn("turn_id", result)
                _, missing = self.run_bridge("recover", "--thread", tid[:-1] + "3", "--tag", "other", "--wait", "1")
                self.assertEqual(missing["status"], "queued")
                self.assertIsNone(missing["resume_state"])
            watch.assert_not_called()

    @unittest.skipUnless(_WATCH_SUPPORTED, "native file events unavailable")
    def test_recover_waits_in_memory_for_queued_or_running_turn(self) -> None:
        tid = "01a20000-0000-7000-8000-000000000184"
        run_watch = cb._run_watch
        for queued in (True, False):
            with self.subTest(queued=queued):
                rollout = self.write_rollout(tid)
                start = (
                    _event("task_started", turn_id="target"),
                    {"type": "turn_context", "payload": {"turn_id": "target", "model": "requested"}},
                    _event("user_message", message="[codex-bridge-turn:agent.pi.abc]\ncheck",
                           queue_id=None if queued else "q"),
                )
                if not queued:
                    _append(rollout, *start)

                def complete_after_check(args, **kwargs):
                    self.assertIsNone(args.resume_state_file)
                    self.assertEqual(json.loads(args.resume_state)["correlation_id"], "agent.pi.abc")
                    self.assertNotIn("on_ready", kwargs)
                    if queued:
                        _append(rollout, _event("task_started", turn_id="unrelated"),
                                _event("task_complete", turn_id="unrelated", last_agent_message="wrong"), *start)
                    _append(rollout, _event("task_complete", turn_id="target", last_agent_message="ok"))
                    return run_watch(args, **kwargs)

                with mock.patch.object(cb, "_probe_queue_list", return_value=("checked", {"id": "q"})), \
                     mock.patch.object(cb, "_run_watch", side_effect=complete_after_check) as watch:
                    rc, result = self.run_bridge(
                        "recover", "--thread", tid, "--tag", "agent.pi.abc", "--queue-id", "q", "--wait", "1"
                    )
                watch.assert_called_once()
                self.assertEqual((rc, result["status"], result["reply"]), (0, "completed", "ok"))
                self.assertEqual((result["queue_id"], result["effective_model"]), ("q", "requested"))

    def test_recover_does_not_wait_or_claim_completion_across_missing_history(self) -> None:
        tid = "01a20000-0000-7000-8000-000000000185"
        self.write_rollout(tid, _event("task_started", turn_id="t"), _message("user", "[codex-bridge-turn:old]\nhi"))
        (self.sessions / f"rollout-2026-12-06T11-01-00-{tid}.jsonl.zst").write_bytes(b"compressed")
        with mock.patch.object(cb, "_run_watch") as watch:
            for complete in (False, True):
                if complete:
                    (self.sessions / f"rollout-2026-12-06T11-02-00-{tid}.jsonl").write_bytes(_jsonl(
                        {"type": "session_meta", "payload": {"id": tid}},
                        _event("task_complete", turn_id="t", last_agent_message="unverified"),
                    ))
                rc, result = self.run_bridge("recover", "--thread", tid, "--tag", "old", "--wait", "1")
                self.assertEqual((rc, result["status"]), (2, "gap"))
                self.assertTrue(result["gap"])
                self.assertNotIn("reply", result)
            watch.assert_not_called()

    def test_recover_does_not_mix_queue_receipt_and_tag_from_different_entries(self) -> None:
        tid = "01a20000-0000-7000-8000-000000000186"
        self.write_rollout(tid)
        rows = [
            {"id": "receipt", "input": "[codex-bridge-turn:wrong]\none"},
            {"id": "other", "input": "[codex-bridge-turn:target]\ntwo"},
        ]
        with mock.patch.object(cb, "find_codex_exe", return_value=self.root / "codex"), \
             mock.patch.object(cb, "_call_app_server_readonly", return_value={"thread/queue/list": {"data": rows}}), \
             mock.patch.object(cb, "_run_watch") as watch:
            _, result = self.run_bridge(
                "recover", "--thread", tid, "--tag", "target", "--queue-id", "receipt", "--wait", "1"
            )
        self.assertEqual(result["status"], "pending_or_unknown")
        self.assertFalse(result["queue_entry_found"])
        watch.assert_not_called()

    @unittest.skipUnless(_WATCH_SUPPORTED, "native file events unavailable")
    def test_recover_timeout_allows_checking_same_tag_again_without_resending(self) -> None:
        tid = "01a20000-0000-7000-8000-000000000187"
        rollout = self.write_rollout(tid, _event("task_started", turn_id="t"), _message("user", "[codex-bridge-turn:pi.abc]\nhi"))
        args = ("recover", "--thread", tid, "--tag", "pi.abc")
        with mock.patch.object(cb, "_run_queue") as queue:
            rc, result = self.run_bridge(*args, "--wait", "0.1")
            self.assertEqual((rc, result["status"], result["target_seen"]), (1, "timeout", True))
            _append(rollout, _event("task_complete", turn_id="t", last_agent_message="done"))
            rc, result = self.run_bridge(*args)
            self.assertEqual((rc, result["status"], result["reply"]), (0, "completed", "done"))
            queue.assert_not_called()

    def test_status_unfiltered_reports_latest_turn_and_queue_id_only_checks_queue(self) -> None:
        tid = "01a20000-0000-7000-8000-000000000081"
        rollout = self.write_rollout(
            tid,
            _event("task_started", turn_id="t-1"),
            _message("user", "first"),
            _event("turn_aborted", turn_id="t-1", reason="interrupted"),
            _event("task_started", turn_id="t-2"),
            _message("user", "second"),
            _event("task_complete", turn_id="t-2", last_agent_message="done turn 2"),
        )
        rc_latest, latest = self.run_bridge("status", "--thread", tid)
        self.assertEqual(rc_latest, 0)
        self.assertEqual(latest["status"], "completed")
        self.assertEqual(latest["turn_id"], "t-2")
        self.assertEqual(latest["reply"], "done turn 2")

        # Queue-id-only lookup must not misread an unrelated rollout turn and works without plain rollout too.
        with mock.patch.object(cb, "find_codex_exe", return_value=self.root / "codex"), \
             mock.patch.object(cb, "_call_app_server_readonly", return_value={
                 "thread/queue/list": {"data": [{"id": "q-only-9", "input": "queued prompt"}]}
             }):
            rc_qonly, qonly = self.run_bridge("status", "--thread", "01a20000-0000-7000-8000-000000000099", "--queue-id", "q-only-9")
        self.assertEqual(rc_qonly, 0)
        self.assertEqual(qonly["status"], "queued")
        self.assertTrue(qonly["queue_entry_found"])

        # A third started turn after t-2 switches unfiltered status to in_progress.
        _append(rollout, _event("task_started", turn_id="t-3"), _message("user", "third"))
        rc_prog, prog = self.run_bridge("status", "--thread", tid)
        self.assertEqual(rc_prog, 0)
        self.assertEqual(prog["status"], "in_progress")
        self.assertEqual(prog["turn_id"], "t-3")

    def test_send_blocks_same_length_replace_compressed_gap_middle_shard_and_over_64_human(self) -> None:
        # Case A: Same-length replacement between initial check and watcher ready callback
        tid_a = "01a20000-0000-7000-8000-000000000082"
        rollout_a = self.write_rollout(tid_a, _message("user", "AAAA"), _message("assistant", "BBBB"))
        _, found_a = self.run_bridge("find", "--thread", tid_a)
        cursor_a = self.root / "cursor_a.json"
        cursor_a.write_text(json.dumps(found_a["cursor"]), encoding="utf-8")

        def fake_watch_replace(*, thread_id, path, offset, timeout_sec, sessions_dir, correlation_id=None, resume_state=None, on_ready=None):
            # Replace rollout with identical byte length before on_ready runs
            orig = path.read_bytes()
            replaced = orig.replace(b"AAAA", b"ZZZZ")
            self.assertEqual(len(orig), len(replaced))
            path.write_bytes(replaced)
            parser = cb.IncrementalParser(thread_id, path, offset, correlation_id, resume_state=resume_state)
            gaps: list[dict] = []
            _, blocked = cb._advance_watch(parser, sessions_dir, gaps)
            assert on_ready is not None
            self.assertFalse(on_ready(parser, None, blocked))
            return {**cb._watch_timeout(parser, gaps, blocked), "status": "cancelled"}

        with mock.patch.object(cb, "_prepare_queue", return_value=["codex", "queue"]), \
             mock.patch.object(cb, "_run_queue") as run_queue_a, \
             mock.patch.object(cb, "watch_rollout_windows", side_effect=fake_watch_replace), \
             mock.patch.object(cb, "watch_rollout_kqueue", side_effect=fake_watch_replace), \
             mock.patch.object(cb, "watch_rollout_inotify", side_effect=fake_watch_replace):
            rc_a, res_a = self.run_bridge("send", "--thread", tid_a, "--cursor-file", str(cursor_a), "--message", "next")
        self.assertEqual(rc_a, 2)
        self.assertEqual(res_a["status"], "resync_required")
        self.assertEqual(res_a["reason"], "rollout_gap")
        self.assertFalse(res_a["enqueued"])
        run_queue_a.assert_not_called()

        # Case B: Compressed shard between cursor shard and newer readable shard
        tid_b = "01a20000-0000-7000-8000-000000000083"
        meta_b = {"type": "session_meta", "payload": {"id": tid_b, "cwd": str(self.root), "source": "vscode"}}
        s1 = self.sessions / f"rollout-2026-12-06T10-00-00-{tid_b}.jsonl"
        s2_zst = self.sessions / f"rollout-2026-12-06T11-00-00-{tid_b}.jsonl.zst"
        s3 = self.sessions / f"rollout-2026-12-06T12-00-00-{tid_b}.jsonl"
        s1.write_bytes(_jsonl(meta_b, _message("user", "start")))
        _, found_b = self.run_bridge("find", "--thread", tid_b)
        cursor_b = self.root / "cursor_b.json"
        cursor_b.write_text(json.dumps(found_b["cursor"]), encoding="utf-8")
        s2_zst.write_bytes(b"zstd-gap")
        s3.write_bytes(_jsonl(meta_b, _message("assistant", "later")))

        with mock.patch.object(cb, "_prepare_queue", return_value=["codex", "queue"]), \
             mock.patch.object(cb, "_run_queue") as run_queue_b:
            rc_b, res_b = self.run_bridge("send", "--thread", tid_b, "--cursor-file", str(cursor_b), "--message", "next", "--timeout", "1")
        self.assertEqual(rc_b, 2)
        self.assertEqual(res_b["status"], "resync_required")
        self.assertEqual(res_b["reason"], "rollout_gap")
        self.assertFalse(res_b["enqueued"])
        run_queue_b.assert_not_called()

        # Case C: Unseen human message only in the middle shard of a 3-shard chain
        tid_c = "01a20000-0000-7000-8000-000000000084"
        meta_c = {"type": "session_meta", "payload": {"id": tid_c, "cwd": str(self.root), "source": "vscode"}}
        c1 = self.sessions / f"rollout-2026-12-06T10-00-00-{tid_c}.jsonl"
        c2 = self.sessions / f"rollout-2026-12-06T11-00-00-{tid_c}.jsonl"
        c3 = self.sessions / f"rollout-2026-12-06T12-00-00-{tid_c}.jsonl"
        c1.write_bytes(_jsonl(meta_c, _message("user", "init")))
        _, found_c = self.run_bridge("find", "--thread", tid_c)
        cursor_c = self.root / "cursor_c.json"
        cursor_c.write_text(json.dumps(found_c["cursor"]), encoding="utf-8")
        c2.write_bytes(_jsonl(meta_c, _message("user", "human note in middle shard")))
        c3.write_bytes(_jsonl(meta_c, _message("assistant", "codex reply in third shard")))

        with mock.patch.object(cb, "_prepare_queue", return_value=["codex", "queue"]), \
             mock.patch.object(cb, "_run_queue") as run_queue_c:
            rc_c, res_c = self.run_bridge("send", "--thread", tid_c, "--cursor-file", str(cursor_c), "--message", "next", "--timeout", "1")
        self.assertEqual(rc_c, 2)
        self.assertEqual(res_c["status"], "resync_required")
        self.assertEqual(res_c["reason"], "unseen_human_messages")
        self.assertEqual(res_c["unseen_human_messages"], 1)
        self.assertFalse(res_c["enqueued"])
        run_queue_c.assert_not_called()

        # Case D: Unseen human message after more than 64 bridge/assistant messages
        tid_d = "01a20000-0000-7000-8000-000000000085"
        rollout_d = self.write_rollout(tid_d, _message("user", "seed"))
        _, found_d = self.run_bridge("find", "--thread", tid_d)
        cursor_d = self.root / "cursor_d.json"
        cursor_d.write_text(json.dumps(found_d["cursor"]), encoding="utf-8")
        many = []
        for idx in range(35):
            many.append(_message("user", f"[codex-bridge-turn:t-{idx}]\nauto {idx}"))
            many.append(_message("assistant", f"reply {idx}"))
        many.append(_message("user", "human constraint at message 71"))
        _append(rollout_d, *many)

        with mock.patch.object(cb, "_prepare_queue", return_value=["codex", "queue"]), \
             mock.patch.object(cb, "_run_queue") as run_queue_d:
            rc_d, res_d = self.run_bridge("send", "--thread", tid_d, "--cursor-file", str(cursor_d), "--message", "next", "--timeout", "1")
        self.assertEqual(rc_d, 2)
        self.assertEqual(res_d["status"], "resync_required")
        self.assertEqual(res_d["reason"], "unseen_human_messages")
        self.assertEqual(res_d["unseen_human_messages"], 1)
        self.assertFalse(res_d["enqueued"])
        run_queue_d.assert_not_called()

    def test_history_and_list_require_unique_project_root_or_assignment(self) -> None:
        tid = "01a20000-0000-7000-8000-000000000085"
        self.write_rollout(tid, _message("user", "question"))
        (self.codex_home / "session_index.jsonl").write_bytes(_jsonl({"id": tid, "thread_name": "local"}))
        projects = {key: {"name": key, "rootPaths": [str(self.root)]} for key in ("p1", "p2")}
        for assignments, expected in (({}, None), ({tid: {"projectId": "p1"}}, "p1")):
            (self.codex_home / ".codex-global-state.json").write_text(json.dumps({
                "local-projects": projects, "thread-project-assignments": assignments,
            }), encoding="utf-8")
            _, listing = self.run_bridge("list")
            with mock.patch.object(cb, "find_codex_exe", return_value=self.root / "codex"), \
                 mock.patch.object(cb, "_call_app_server_readonly") as rpc:
                _, history = self.run_bridge("history", "--thread", tid)
            rpc.assert_not_called()
            self.assertEqual(listing["threads"][0]["project_name"], expected)
            self.assertEqual(history["project_name"], expected)
            self.assertEqual(history["project_membership"], "project" if expected else "unknown")

    def test_history_falls_back_to_read_when_pagination_is_unavailable(self) -> None:
        tid = "01a20000-0000-7000-8000-000000000088"
        turns = [{"id": "t1", "items": [{"type": "userMessage", "text": "question"}]}]
        with mock.patch.object(cb, "find_codex_exe", return_value=self.root / "codex"), \
             mock.patch.object(cb, "_call_app_server_readonly", side_effect=[
                 {"thread/read": {"thread": {"id": tid}}, "thread/turns/list": None},
                 {"thread/read": {"thread": {"id": tid, "turns": turns}}},
             ]) as rpc:
            _, history = self.run_bridge("history", "--thread", tid)
        self.assertTrue(dict(rpc.call_args.args[2])["thread/read"]["includeTurns"])
        self.assertEqual(history["messages"][0]["text"], "question")
        self.assertIsNone(history["cursor"])

    def test_history_stops_at_partial_record_before_next_shard(self) -> None:
        tid = "01a20000-0000-7000-8000-000000000195"
        first = self.write_rollout(tid, _message("user", "seen"))
        offset = first.stat().st_size
        line = _jsonl(_message("user", "old shard"))
        with first.open("ab") as stream:
            stream.write(line[:-8])
        second = first.with_name(first.name.replace("T11-00", "T12-00"))
        second.write_bytes(_jsonl({"type": "session_meta", "payload": {"id": tid}}, _message("user", "new shard")))

        _, history = self.run_bridge("history", "--thread", tid, "--rollout-only")
        self.assertFalse(history["complete"])
        self.assertEqual(history["cursor"], cb._make_rollout_cursor(first, offset))
        self.assertEqual([m["text"] for m in history["messages"]], ["seen"])
        with first.open("ab") as stream:
            stream.write(line[-8:])
        _, synced = self.run_bridge("sync", "--thread", tid, "--cursor", json.dumps(history["cursor"]))
        self.assertEqual([m["text"] for m in synced["messages"]], ["old shard", "new shard"])

    def test_history_cursor_matches_consumed_snapshot_and_handles_descending_rpc_pages(self) -> None:
        # 1. Local snapshot + commentary-heavy stale RPC: local messages and exact consumed cursor must win.
        tid = "01a20000-0000-7000-8000-000000000086"
        rollout = self.write_rollout(tid, _message("user", "q1"), _message("assistant", "a1"))
        initial_size = rollout.stat().st_size

        orig_sync_single = cb._sync_single_file

        def sync_and_append_after(*args, **kwargs):
            res = orig_sync_single(*args, **kwargs)
            # Simulate a concurrent human message written right after _sync_single_file finishes.
            _append(rollout, _message("user", "late human message"))
            return res

        stale_rpc = {
            "thread/read": {
                "thread": {
                    "id": tid,
                    "name": "RPC标题",
                    "turns": [{
                        "id": "t-1",
                        "items": [
                            {"type": "userMessage", "content": [{"type": "text", "text": "q1"}]},
                            {"type": "agentMessage", "phase": "commentary", "text": "step 1"},
                            {"type": "agentMessage", "phase": "commentary", "text": "step 2"},
                            {"type": "agentMessage", "phase": "final_answer", "text": "stale a1"},
                        ],
                    }],
                }
            },
            "thread/turns/list": None,
        }
        with mock.patch.object(cb, "find_codex_exe", return_value=self.root / "codex"), \
             mock.patch.object(cb, "_call_app_server_readonly", return_value=stale_rpc) as rpc, \
             mock.patch.object(cb, "_sync_single_file", side_effect=sync_and_append_after):
            rc_h, hist = self.run_bridge("history", "--thread", tid, "--turns", "5")
        self.assertEqual(rpc.call_args.args[2], [("thread/read", {"threadId": tid, "includeTurns": False})])
        self.assertEqual(rc_h, 0)
        self.assertEqual(hist["source_backend"], "rollout_files")
        self.assertEqual(hist["title"], "RPC标题")
        self.assertEqual(hist["cursor"]["offset"], initial_size)
        self.assertEqual([m["text"] for m in hist["messages"]], ["q1", "a1"])

        # Subsequent sync from history's cursor must observe the late human message (not skip it!).
        cf = self.root / "hist_cursor.json"
        cf.write_text(json.dumps(hist["cursor"]), encoding="utf-8")
        rc_s, synced = self.run_bridge("sync", "--thread", tid, "--cursor-file", str(cf))
        self.assertEqual(rc_s, 0)
        self.assertEqual([m["text"] for m in synced["messages"]], ["late human message"])

        # 2. RPC-only descending paginated thread/turns/list -> chronological order, latest turn, cursor=None
        tid_rpc = "01a20000-0000-7000-8000-000000000087"

        def fake_paged_turns(_exe, _home, calls, timeout_sec=15.0, *, experimental_api=False):
            if any(m == "thread/read" for m, _ in calls):
                return {
                    "thread/read": {"thread": {"id": tid_rpc, "name": "仅RPC历史"}},
                    "thread/turns/list": {
                        "data": [
                            {"id": "turn-09", "items": [
                                {"type": "userMessage", "text": "q9"},
                                {"type": "agentMessage", "phase": "final_answer", "text": "a9"},
                            ]},
                            {"id": "turn-08", "items": [
                                {"type": "userMessage", "text": "q8"},
                                {"type": "agentMessage", "phase": "final_answer", "text": "a8"},
                            ]},
                        ],
                        "nextCursor": "p2",
                    },
                }
            return {
                "thread/turns/list": {
                    "data": [
                        {"id": "turn-07", "items": [
                            {"type": "userMessage", "text": "q7"},
                            {"type": "agentMessage", "phase": "final_answer", "text": "a7"},
                        ]}
                    ],
                    "nextCursor": None,
                }
            }

        with mock.patch.object(cb, "find_codex_exe", return_value=self.root / "codex"), \
             mock.patch.object(cb, "_call_app_server_readonly", side_effect=fake_paged_turns) as rpc:
            rc_r, hist_r = self.run_bridge("history", "--thread", tid_rpc, "--turns", "1")
            rpc.assert_called_once()
            self.assertFalse(dict(rpc.call_args.args[2])["thread/read"]["includeTurns"])
            self.assertFalse(hist_r["complete"])
            _, older = self.run_bridge("history", "--thread", tid_rpc, "--turns", "3")
            self.assertEqual(rpc.call_count, 3)
            self.assertTrue(older["complete"])
            self.assertEqual([m["text"] for m in older["messages"]], ["q7", "a7", "q8", "a8", "q9", "a9"])
        self.assertEqual(rc_r, 0)
        self.assertEqual(hist_r["source_backend"], "app-server")
        self.assertIsNone(hist_r["cursor"])
        self.assertEqual([m["text"] for m in hist_r["messages"]], ["q9", "a9"])
        self.assertIn("read-only preview", hist_r["warning"])

    def test_new_title_sends_once_and_does_not_overwrite_first_turn_error(self) -> None:
        tid = "01a20000-0000-7000-8000-000000000088"
        rollout = self.sessions / f"rollout-2026-12-07T10-00-00-{tid}.jsonl"
        rollout.write_bytes(_jsonl({"type": "session_meta", "payload": {"id": tid, "cwd": str(self.root), "source": "vscode"}}))

        # Scenario 1: Turn fails AND title RPC also fails -> top-level error preserves first-turn failure.
        name_calls: list[dict] = []
        scenario = "turn_fail"

        class FakeStdin:
            def __init__(self, out_queue: list[bytes]) -> None:
                self.out_queue = out_queue

            def write(self, data: bytes) -> int:
                msg = json.loads(data.decode("utf-8"))
                method = msg.get("method")
                req_id = msg.get("id")
                if method == "initialize":
                    self.out_queue.append(json.dumps({"id": req_id, "result": {}}).encode("utf-8") + b"\n")
                elif method == "thread/start":
                    self.out_queue.append(json.dumps({
                        "id": req_id,
                        "result": {"thread": {"id": tid, "source": "vscode", "path": str(rollout)}},
                    }).encode("utf-8") + b"\n")
                elif method == "turn/start":
                    self.out_queue.append(json.dumps({"id": req_id, "result": {"turn": {"id": "turn-1"}}}).encode("utf-8") + b"\n")
                    if scenario == "turn_fail":
                        self.out_queue.append(json.dumps({
                            "method": "turn/completed",
                            "params": {"threadId": tid, "turn": {"id": "turn-1", "status": "failed", "error": {"message": "first-turn boom"}}},
                        }).encode("utf-8") + b"\n")
                    else:
                        self.out_queue.append(json.dumps({
                            "method": "turn/completed",
                            "params": {"threadId": tid, "turn": {"id": "turn-1", "status": "completed", "items": [{"type": "agentMessage", "text": "ok"}]}},
                        }).encode("utf-8") + b"\n")
                elif method == "thread/name/set":
                    name_calls.append(msg)
                    if scenario == "turn_fail":
                        self.out_queue.append(json.dumps({"id": req_id, "error": {"code": -32000, "message": "title failed"}}).encode("utf-8") + b"\n")
                    else:
                        # Simulate malformed response after write: must NOT retry in finally and must keep title_applied=None.
                        self.out_queue.append(json.dumps({"id": req_id, "result": {}, "error": None}).encode("utf-8") + b"\n")
                elif method == "thread/unsubscribe":
                    self.out_queue.append(json.dumps({"id": req_id, "result": {"status": "unsubscribed"}}).encode("utf-8") + b"\n")
                return len(data)

            def flush(self) -> None:
                pass

            def close(self) -> None:
                self.out_queue.append(b"")

        class FakeStdout:
            def __init__(self, out_queue: list[bytes]) -> None:
                self.out_queue = out_queue

            def readline(self) -> bytes:
                deadline = cb.time.monotonic() + 2.0
                while not self.out_queue and cb.time.monotonic() < deadline:
                    cb.time.sleep(0.01)
                return self.out_queue.pop(0) if self.out_queue else b""

            def close(self) -> None:
                pass

        class FakeProc:
            def __init__(self, *_a, **_kw) -> None:
                self.out_queue: list[bytes] = []
                self.stdin = FakeStdin(self.out_queue)
                self.stdout = FakeStdout(self.out_queue)
                self.stderr = io.BytesIO(b"")
                self.returncode: int | None = None

            def poll(self) -> int | None:
                return self.returncode

            def wait(self, timeout: float | None = None) -> int:
                self.returncode = 0
                return 0

            def terminate(self) -> None:
                self.returncode = 0

            def kill(self) -> None:
                self.returncode = -9

        with mock.patch.object(cb, "find_codex_exe", return_value=self.root / "codex"), \
             mock.patch.object(cb, "_supports_app_server_stdio", return_value=True), \
             mock.patch.object(cb.subprocess, "Popen", side_effect=FakeProc):
            rc_f, res_f = self.run_bridge("new", "--cwd", str(self.root), "--title", "首轮失败保留主错", "--prompt", "hi")
            self.assertEqual(rc_f, 1)
            self.assertEqual(res_f["error"], "first-turn boom")
            self.assertFalse(res_f["title_applied"])
            self.assertEqual(len(name_calls), 1)

            name_calls.clear()
            scenario = "malformed_title_ack"
            rc_m, res_m = self.run_bridge("new", "--cwd", str(self.root), "--title", "只发一次命名", "--prompt", "hi")
            self.assertEqual(rc_m, 0)
            self.assertIsNone(res_m["title_applied"])
            self.assertEqual(len(name_calls), 1)

    def test_list_search_matches_full_first_message_from_earliest_shard_only(self) -> None:
        tid = "01a20000-0000-7000-8000-000000000089"
        meta = {"type": "session_meta", "payload": {"id": tid, "cwd": str(self.root), "source": "vscode"}}
        s1 = self.sessions / f"rollout-2026-12-06T10-00-00-{tid}.jsonl"
        s2 = self.sessions / f"rollout-2026-12-06T11-00-00-{tid}.jsonl"
        long_first = ("padding " * 30) + "deep-needle-token"
        s1.write_bytes(_jsonl(meta, _message("user", long_first), _message("assistant", "a1")))
        s2.write_bytes(_jsonl(meta, _message("user", "followup-only-token"), _message("assistant", "a2")))

        with mock.patch.object(cb, "find_codex_exe", return_value=None):
            rc_hit, hit = self.run_bridge("list", "--cwd", str(self.root), "--search", "deep-needle-token")
            rc_miss, miss = self.run_bridge("list", "--cwd", str(self.root), "--search", "followup-only-token")
        self.assertEqual(rc_hit, 0)
        self.assertEqual([t["thread_id"] for t in hit["threads"]], [tid])
        self.assertLessEqual(len(hit["threads"][0]["preview"]), 160)
        self.assertEqual(rc_miss, 0)
        self.assertEqual(miss["threads"], [])

    def test_doctor_and_discovery_prefer_binary_with_both_queue_and_app_server(self) -> None:
        old_bin = self.root / ("codex_old.exe" if cb.sys.platform == "win32" else "codex_old")
        new_bin = self.root / ("codex_new.exe" if cb.sys.platform == "win32" else "codex_new")
        for b in (old_bin, new_bin):
            b.write_text("#!/bin/sh\n", encoding="utf-8")
            b.chmod(0o755)

        def fake_queue_caps(exe: Path):
            return (True, True, True)

        def fake_app_server(exe: Path):
            return exe == new_bin

        with mock.patch.dict(cb.os.environ, {}, clear=False), \
             mock.patch.object(cb, "find_codex_exe", self.real_executable_lookup), \
             mock.patch.object(cb, "_find_windows_desktop_bins", return_value=[old_bin, new_bin]), \
             mock.patch.object(cb, "_find_store_codex_exes", return_value=[]), \
             mock.patch.object(cb, "_find_macos_codex_bins", return_value=[old_bin, new_bin]), \
             mock.patch.object(cb, "_find_linux_codex_bins", return_value=[old_bin, new_bin]), \
             mock.patch.object(cb.shutil, "which", return_value=None), \
             mock.patch.object(cb, "_queue_capabilities", side_effect=fake_queue_caps), \
             mock.patch.object(cb, "_supports_app_server_stdio", side_effect=fake_app_server):
            cb.os.environ.pop("CODEX_BIN", None)
            chosen = cb.find_codex_exe()
            self.assertEqual(chosen, new_bin)

            # Explicit --codex-bin keeps precedence and doctor reports missing app_server_stdio warning.
            rc_doc, doc = _run_cli(["doctor", "--codex-bin", str(old_bin)])
            self.assertEqual(rc_doc, 0)
            self.assertEqual(Path(doc["codex_exe"]), old_bin)
            self.assertFalse(doc["app_server_supported"])
            self.assertIn("app_server_stdio", doc["missing_capabilities"])
            self.assertIsNotNone(doc["warning"])

    def test_recent_separates_creator_from_participants_and_pending_uses_exact_turn(self) -> None:
        tid = "01a20000-0000-7000-8000-0000000000b1"
        first = self.write_rollout(
            tid, _event("task_started", turn_id="a"),
            _message("user", "[codex-bridge-turn:cc.one]\nprivate first message"),
            _event("task_complete", turn_id="a", last_agent_message="original answer"),
            _event("task_started", turn_id="b"),
            _message("user", "[codex-bridge-turn:pi.two]\nprivate follow up"),
        )
        second = first.with_name(first.name.replace("T11-00", "T12-00"))
        second.write_bytes(_jsonl(
            {"type": "session_meta", "payload": {"id": tid, "cwd": str(self.root)}},
            _event("task_complete", turn_id="b", last_agent_message="second answer"),
            _event("task_started", turn_id="c"),
            _event("user_message", message="[codex-bridge-turn:ag.three]\nprivate third message"),
            _event("task_complete", turn_id="a", last_agent_message="unrelated"),
        ))
        index = self.codex_home / "session_index.jsonl"
        index.write_bytes(_jsonl({"id": tid, "thread_name": "用户手动改过的标题"}))
        before = {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()}
        for agent, tag, status in [
            ("claude-code", "cc.one", "completed"), ("pi", "pi.two", "completed"),
            ("antigravity", "ag.three", "in_progress"),
        ]:
            rc, result = self.run_bridge("recent", "--cwd", str(self.root), "--agent", agent)
            self.assertEqual(rc, 0)
            thread, = result["threads"]
            self.assertEqual(thread["creator"], "claude-code")
            self.assertEqual(thread["last_participant"], "antigravity")
            self.assertEqual(thread["title"], "用户手动改过的标题")
            self.assertEqual((thread["last_task"]["tag"], thread["last_task"]["status"]), (tag, status))
            self.assertNotIn("private", json.dumps(result))
        _, wrong = self.run_bridge("recent", "--cwd", str(self.root / "another"), "--agent", "pi")
        self.assertFalse(wrong["threads"])
        _, pending = self.run_bridge("pending", "--no-queue")
        self.assertEqual([t["tag"] for t in pending["tasks"]], ["ag.three"])
        self.assertEqual(self.run_bridge("pending", "--no-queue", "--agent", "pi")[1]["tasks"], [])
        rc, old = self.run_bridge("recover", "--thread", tid, "--tag", "pi.two")
        self.assertEqual((rc, old["reply"]), (0, "second answer"))
        self.assertEqual(before, {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()})

    def test_discovery_handles_old_tags_renames_pagination_and_partial_history(self) -> None:
        one = "01a20000-0000-7000-8000-0000000000b2"
        two = "01a20000-0000-7000-8000-0000000000b3"
        path = self.write_rollout(
            one, _event("task_started", turn_id="first"), _message("user", "[codex-bridge-turn:cc.older]\ntext"),
            _event("turn_failed", turn_id="first"), _message("assistant", "x" * 1024),
            _event("task_started", turn_id="next"), _message("user", "[codex-bridge-turn:legacy]\nlegacy text"),
            _event("turn_aborted", turn_id="next"),
        )
        self.write_rollout(two, _message("user", "A human mentions [codex-bridge-turn:pi.bad]"))
        (self.codex_home / "session_index.jsonl").write_bytes(_jsonl(
            {"id": one, "thread_name": "renamed", "updated_at": "2090-01-02T12:00:00Z"},
            {"id": two, "thread_name": "[Pi] old conversation", "updated_at": "2090-01-01T12:00:00Z"},
        ))
        with mock.patch.object(cb, "_DISCOVERY_TAIL_BYTES", 480):
            _, short = self.run_bridge("recent", "--agent", "cc", "--limit", "1")
            self.assertTrue(short["has_more"])
            self.assertEqual(short["next_skip"], 1)
            self.assertFalse(short["threads"])
            self.assertIn("tail_only", short["incomplete"][0]["issues"])
            _, full = self.run_bridge("recent", "--agent", "cc", "--limit", "1", "--deep")
            self.assertEqual(full["threads"][0]["last_task"]["status"], "failed")
        _, other = self.run_bridge("recent", "--agent", "pi", "--skip", "1")
        self.assertEqual(other["threads"][0]["creator_source"], "title")
        self.assertIsNone(other["threads"][0]["last_task"])
        self.assertEqual(self.run_bridge("pending", "--no-queue")[1]["tasks"], [])
        with path.open("ab") as f:
            f.write(_jsonl(_event("task_started", turn_id="partial"),
                           _message("user", "[codex-bridge-turn:pi.partial]\ntext"))[:-1])
        _, pending = self.run_bridge("pending", "--no-queue")
        self.assertEqual(pending["tasks"], [])
        self.assertIn("partial_line", pending["incomplete"][0]["issues"])

    def test_recent_finds_the_matching_task_instead_of_the_latest_or_init(self) -> None:
        tid = "01a20000-0000-7000-8000-0000000000b6"
        rollout = self.write_rollout(tid,
            _event("task_started", turn_id="init"),
            _message("user", "[codex-bridge-turn:cc.start]\n" + cb._INIT_ONLY_PROMPT),
            _event("task_complete", turn_id="init", last_agent_message="OK"),
        )
        _, result = self.run_bridge("recent", "--agent", "cc")
        self.assertEqual(result["threads"][0]["creator"], "claude-code")
        self.assertIsNone(result["threads"][0]["last_task"])
        for topic in ("migration", "README"):
            _append(rollout, _event("task_started", turn_id=topic),
                    _message("user", f"[codex-bridge-turn:cc.{topic}]\nReview {topic}"),
                    _event("task_complete", turn_id=topic))
        for topic in ("migration", "README"):
            _, result = self.run_bridge("recent", "--search", topic.lower(), "--agent", "cc", "--deep")
            thread, = result["threads"]
            self.assertEqual(thread["last_task"]["tag"], f"cc.{topic}")
            self.assertEqual(len(thread["matching_tasks"]), 1)
        _, both = self.run_bridge("recent", "--search", "review")
        self.assertEqual(len(both["threads"][0]["matching_tasks"]), 2)

    def test_recover_rejects_reused_tags_even_when_the_first_turn_completed(self) -> None:
        tid = "01a20000-0000-7000-8000-0000000000b7"
        rollout = self.write_rollout(tid)
        for turn in ("one", "two"):
            _append(rollout, _event("task_started", turn_id=turn),
                    _message("user", "[codex-bridge-turn:cc.duplicate]\nrequest"),
                    _event("task_complete", turn_id=turn, last_agent_message=turn))
        with mock.patch.object(cb, "_run_watch", side_effect=AssertionError("cannot guess")):
            rc, result = self.run_bridge("recover", "--thread", tid, "--tag", "cc.duplicate", "--wait", "1")
        self.assertEqual((rc, result["status"]), (2, "ambiguous"))
        self.assertNotIn("reply", result)

    def test_turn_scan_keeps_exact_settings_and_pending_reuses_its_own_scan(self) -> None:
        tid = "01a20000-0000-7000-8000-000000000194"
        init = "[codex-bridge-turn:cc.init]\n" + cb._INIT_ONLY_PROMPT
        self.write_rollout(
            tid, _event("task_started", turn_id="init"), _event("user_message", message=init),
            *(_event("task_complete", turn_id=str(i)) for i in range(100)),
            _event("task_started", turn_id="a"),
            {"type": "turn_context", "payload": {"turn_id": "a", "model": "actual", "effort": "max"}},
            _event("task_complete", turn_id="a", duration_ms=42),
            _event("task_started", turn_id="b"),
            {"type": "turn_context", "payload": {"turn_id": "b", "model": "later", "sandbox": "read-only"}},
            _event("turn_aborted", turn_id="b"),
        )
        with mock.patch.object(cb.IncrementalParser, "consume_available", side_effect=AssertionError("reread")):
            info = cb._inspect_last_turn_state(self.sessions, tid, details_for_turn="a")
        self.assertEqual(info["turn_details"], {"effective_model": "actual", "effective_reasoning_effort": "max",
                                                "duration_ms": 42})
        entries = [{"id": "1", "input": init.replace("cc.init", "cc.handshake")},
                   {"id": "2", "input": "[codex-bridge-turn:cc.real]\nwork"}]
        with mock.patch.object(cb, "_queue_snapshots", return_value={tid: ("checked", entries)}), \
             mock.patch.object(cb, "_inspect_last_turn_state", side_effect=AssertionError("second scan")):
            _, result = self.run_bridge("pending")
        task, = result["tasks"]
        self.assertEqual((task["tag"], task["last_turn_status"], task["queue_likely_paused"]),
                         ("cc.real", "interrupted", True))

    def test_pending_batches_queue_reads_filters_sources_and_omits_message_contents(self) -> None:
        tids = ["01a20000-0000-7000-8000-0000000000b4", "01a20000-0000-7000-8000-0000000000b5"]
        for tid in tids:
            self.write_rollout(tid)

        def read(exe, home, calls, *, timeout_sec, experimental_api, result_keys=None):
            self.assertTrue(experimental_api)
            self.assertTrue(all(method == "thread/queue/list" for method, _ in calls))
            if result_keys is not None:
                self.assertCountEqual(result_keys, tids)
                self.assertEqual([params["threadId"] for _, params in calls], result_keys)
                return {tids[0]: {"data": [], "nextCursor": "p2"}, tids[1]: None}
            self.assertEqual(calls[0][1], {"threadId": tids[0], "cursor": "p2"})
            return {"thread/queue/list": {"data": [
                {"id": "q1", "input": [{"type": "text", "text": "[codex-bridge-turn:cc.run]\nSECRET"}]},
                {"id": "q2", "input": "a quote\n[codex-bridge-turn:cc.wrong]"},
                {"id": "q3", "input": "[codex-bridge-turn:pi.ignore]\ntext"},
            ]}}

        with mock.patch.object(cb, "find_codex_exe", return_value=self.root / "codex"), \
             mock.patch.object(cb, "_call_app_server_readonly", side_effect=read) as rpc, \
             mock.patch.object(cb, "_run_queue", side_effect=AssertionError("must never send")):
            rc, result = self.run_bridge("pending", "--agent", "claude-code")
        self.assertEqual(rc, 0)
        self.assertEqual(rpc.call_count, 2)
        self.assertEqual(result["queue_checks"][tids[1]], "unsupported")
        task, = result["tasks"]
        self.assertEqual((task["tag"], task["queue_id"], task["status"]), ("cc.run", "q1", "queued"))
        self.assertIsNone(task["last_turn_status"])
        self.assertIsNone(task["queue_likely_paused"])
        self.assertNotIn("SECRET", json.dumps(result))

    def test_queue_probe_requires_exact_first_line_and_matching_receipt(self) -> None:
        entries = [{"id": "q1", "text": "[codex-bridge-turn:ag.123]\nhello"},
                   {"id": "q2", "text": "quote\n[codex-bridge-turn:cc.123]"},
                   {"id": "q3", "text": "[codex-bridge-turn:cc.123]\nhello"}]
        with mock.patch.object(cb, "_call_app_server_readonly", return_value={"thread/queue/list": {"data": entries}}):
            for receipt, match in [("q1", False), ("q2", False), ("q3", True)]:
                _, found = cb._probe_queue_list(self.root / "codex", self.codex_home, "thread",
                                               queue_id=receipt, tag="cc.123")
                self.assertEqual(found is not None, match)

    def test_history_reads_multi_shard_turns_and_list_search_filters_and_paginates(self) -> None:
        tid = "01a20000-0000-7000-8000-000000000078"
        other = "01a20000-0000-7000-8000-000000000079"
        meta = {"type": "session_meta", "payload": {"id": tid, "cwd": str(self.root), "source": "vscode"}}
        first = self.sessions / f"rollout-2026-12-06T10-00-00-{tid}.jsonl"
        second = self.sessions / f"rollout-2026-12-06T11-00-00-{tid}.jsonl"
        old_zst = self.sessions / f"rollout-2026-12-05T09-00-00-{tid}.jsonl.zst"
        first.write_bytes(_jsonl(meta, _message("user", "turn 1 payment callback"), _message("assistant", "reply 1")))
        second.write_bytes(_jsonl(meta, _message("user", "turn 2 idempotency key"), _message("assistant", "reply 2")))
        old_zst.write_bytes(b"compressed-older-shard")

        self.write_rollout(other, _message("user", "unrelated css layout question"))
        (self.codex_home / "session_index.jsonl").write_bytes(_jsonl(
            {"id": tid, "thread_name": "排查支付回调幂等", "updated_at": "2026-12-06T11:05:00Z"},
            {"id": other, "thread_name": "调整首页样式", "updated_at": "2026-12-06T10:05:00Z"},
        ))

        with mock.patch.object(cb, "find_codex_exe", return_value=None):
            rc_h, hist = self.run_bridge("history", "--thread", tid, "--turns", "2", "--rollout-only")
            rc_s, searched = self.run_bridge("list", "--cwd", str(self.root), "--search", "支付回调", "--limit", "5")
            rc_p1, page1 = self.run_bridge("list", "--cwd", str(self.root), "--limit", "1", "--skip", "0")
            rc_p2, page2 = self.run_bridge("list", "--cwd", str(self.root), "--limit", "1", "--skip", "1")

        self.assertEqual(rc_h, 0)
        self.assertEqual(hist["status"], "ok")
        self.assertEqual(hist["title"], "排查支付回调幂等")
        self.assertEqual(hist["shard_count"], 2)
        self.assertFalse(hist["complete"])
        self.assertEqual([m["text"] for m in hist["messages"]], [
            "turn 1 payment callback", "reply 1", "turn 2 idempotency key", "reply 2"
        ])
        self.assertEqual(Path(hist["cursor"]["path"]), second)

        self.assertEqual(rc_s, 0)
        self.assertEqual([t["thread_id"] for t in searched["threads"]], [tid])
        self.assertEqual(rc_p1, 0)
        self.assertTrue(page1["has_more"])
        self.assertEqual(len(page1["threads"]), 1)
        self.assertEqual(rc_p2, 0)
        self.assertFalse(page2["has_more"])
        self.assertEqual(len(page2["threads"]), 1)
        self.assertNotEqual(page1["threads"][0]["thread_id"], page2["threads"][0]["thread_id"])

    def test_new_cursor_uses_verified_hint_and_replays_when_end_is_unconfirmed(self) -> None:
        tid = "01a20000-0000-7000-8000-000000000094"
        hint = self.root / "hint.jsonl"
        hint.write_bytes(_jsonl({"type": "session_meta", "payload": {"id": tid}},
                                _event("task_complete", turn_id="first")))
        first_end = hint.stat().st_size
        _append(hint, _message("user", "late edit"))
        for turn_id, offset in [("first", first_end), ("unconfirmed", 0), (None, 0)]:
            with self.subTest(turn_id=turn_id):
                details = cb._new_thread_details(self.sessions, self.codex_home, tid, turn_id, str(hint))
                self.assertEqual(details["cursor"], cb._make_rollout_cursor(hint, offset))

    def test_resolve_effort_preserves_thread_model_and_checks_project_provider(self) -> None:
        tid = "01a20000-0000-7000-8000-000000000095"
        thread = {"id": tid, "cwd": str(self.root), "modelProvider": "local", "reasoningEffort": "low"}
        levels = [{"reasoningEffort": "max"}]
        replies = {
            "thread/read": {"thread": thread},
            "config/read": {"config": {"model": "default", "model_provider": "local"}},
            "model/list": {"data": [
                {"model": "default", "supportedReasoningEfforts": levels},
                {"model": "original", "supportedReasoningEfforts": levels},
                {"model": "unverified"},
            ]},
        }
        with mock.patch.object(cb, "find_codex_exe", return_value=self.root / "codex"), \
             mock.patch.object(cb, "_call_app_server_readonly", return_value=replies) as read:
            for current, provider in [("original", "local"), ("default", "local"), ("hidden", "local"),
                                      ("unverified", "local"), (None, "local"), ("original", "other")]:
                with self.subTest(current=current, provider=provider):
                    thread.update(model=current, modelProvider=provider)
                    rc, res = self.run_bridge("resolve-model", "--thread", tid, "--model", "Codex", "--effort", "max")
                    self.assertEqual(read.call_args.kwargs["cwd"], self.root)
                    self.assertEqual(dict(read.call_args.args[2])["config/read"]["cwd"], str(self.root))
                    if current in ("original", "default") and provider == "local":
                        self.assertEqual((rc, res["action"]), (0, "switch"))
                        self.assertEqual(res["new_args"], ["--model", current, "--effort", "max"])
                    else:
                        self.assertEqual((rc, res["action"]), (2, "unknown"))
                        self.assertNotIn("new_args", res)

    def test_resolve_model_matches_catalog_without_starting_or_resuming_threads(self) -> None:
        tid = "01A20000-0000-7000-8000-000000000090"
        default, astra, mini = "gpt-6.3-astra", "gpt-6.2-astra", "gpt-6.2-mini"

        def model(slug, *levels):
            return {
                "model": slug, "displayName": slug.replace("-", " ").upper(),
                "supportedReasoningEfforts": [{"reasoningEffort": level} for level in levels],
                "defaultReasoningEffort": levels[0], "isDefault": slug == default,
            }

        thread = {"id": tid.lower(), "model": astra, "reasoningEffort": "ultra"}
        replies = {
            "config/read": {"config": {"model": default, "model_reasoning_effort": "ultra"}},
            "model/list": {"data": [
                model(default, "high", "ultra"), model(astra, "high", "max", "ultra"),
                model(mini, "medium", "low"), model("gpt-6.20-astra", "high"),
            ]},
            "thread/read": {"thread": thread},
        }

        def read_only(_exe, _home, calls, *args, **kwargs):
            for method, params in calls:
                self.assertIn(method, replies)
                if method == "thread/read":
                    self.assertEqual(params["threadId"], tid)
            return {method: replies[method] for method, _ in calls}

        with mock.patch.object(cb, "find_codex_exe", return_value=self.root / "codex"), \
             mock.patch.object(cb, "_call_app_server_readonly", side_effect=read_only), \
             mock.patch.object(cb.subprocess, "Popen", side_effect=AssertionError("unexpected launch")):
            for query, extra, slug, effort, expected_args in [
                ("GPT", [], default, "ultra", []),
                ("gPt 6.2 AsTrA", [], astra, "ultra", ["--model", astra]),
                (astra, ["--effort", "max"], astra, "max", ["--model", astra, "--effort", "max"]),
                (mini, [], mini, "medium", ["--model", mini, "--effort", "medium"]),
            ]:
                with self.subTest(query=query, extra=extra):
                    rc, result = self.run_bridge("resolve-model", "--model", query, *extra)
                    self.assertEqual((rc, result["status"]), (0, "ok"))
                    self.assertEqual((result["model"], result["effort"]), (slug, effort))
                    self.assertEqual(result["new_args"], expected_args)

            for query, extra, status in [
                ("GPT-6.2", [], "ambiguous"),
                ("GPT-8.9", [], "not_found"),
                (mini, ["--effort", "ultra"], "unsupported_effort"),
            ]:
                with self.subTest(query=query, status=status):
                    rc, result = self.run_bridge("resolve-model", "--model", query, *extra)
                    self.assertEqual((rc, result["status"]), (2, status))
                    if status == "ambiguous":
                        self.assertCountEqual(result["candidates"], [astra, mini])

            for current, query, extra, action in [
                (astra, astra, [], "reuse"), (default, astra, [], "switch"), (None, astra, [], "unknown"),
                (astra, "GPT", [], "reuse"), (astra, "GPT", ["--effort", "max"], "switch"),
                (astra, astra, ["--effort", "ultra"], "reuse"),
            ]:
                with self.subTest(current=current, query=query, extra=extra):
                    thread["model"] = current
                    rc, result = self.run_bridge("resolve-model", "--model", query, "--thread", tid, *extra)
                    self.assertEqual((rc, result["status"], result["action"]), (0, "ok", action))
                    self.assertEqual(result["model"], astra)

            thread["id"] = "01a20000-0000-7000-8000-000000000099"
            rc, result = self.run_bridge("resolve-model", "--model", astra, "--thread", tid)
            self.assertEqual((rc, result["action"]), (0, "unknown"))

    def test_resolve_model_requires_complete_visible_catalog(self) -> None:
        first = {
            "config/read": {"config": {"model": "custom"}},
            "model/list": {"data": [{"model": "gpt-6.2-astra"}], "nextCursor": "more"},
        }
        second = {"model/list": {"data": [
            {"model": "gpt-6.2-sol"}, {"model": "gpt-6.2-internal", "hidden": True},
        ]}}
        for page, expected in [(second, "ambiguous"), (first, "unavailable"), ({}, "unavailable")]:
            with self.subTest(expected=expected), \
                 mock.patch.object(cb, "find_codex_exe", return_value=self.root / "codex"), \
                 mock.patch.object(cb, "_call_app_server_readonly", side_effect=[first, page]) as query:
                rc, result = self.run_bridge("resolve-model", "--model", "GPT", "--cwd", str(self.root))
                self.assertEqual((rc, result["status"]), (2, expected))
                self.assertEqual(query.call_args.args[2][0][1]["cursor"], "more")
                if expected == "ambiguous":
                    self.assertCountEqual(result["candidates"], ["gpt-6.2-astra", "gpt-6.2-sol"])

    def test_new_init_only_and_effort_forwarding_for_app_server_and_exec(self) -> None:
        tid = "01a20000-0000-7000-8000-000000000091"
        rollout = self.sessions / f"rollout-2026-12-08T10-00-00-{tid}.jsonl"
        rollout.write_bytes(_jsonl({"type": "session_meta", "payload": {"id": tid, "cwd": str(self.root), "source": "vscode"}}))

        seen_cmd: list[str] = []
        seen_turn_params: list[dict] = []

        class FakeStdin:
            def __init__(self, out_queue: list[bytes]) -> None:
                self.out_queue = out_queue

            def write(self, data: bytes) -> int:
                msg = json.loads(data.decode("utf-8"))
                method = msg.get("method")
                req_id = msg.get("id")
                if method == "initialize":
                    self.out_queue.append(json.dumps({"id": req_id, "result": {}}).encode("utf-8") + b"\n")
                elif method == "thread/start":
                    self.out_queue.append(json.dumps({
                        "id": req_id,
                        "result": {
                            "thread": {
                                "id": tid,
                                "source": "vscode",
                                "path": str(rollout),
                                "model": "gpt-6.2-astra",
                                "reasoningEffort": "max",
                            }
                        },
                    }).encode("utf-8") + b"\n")
                elif method == "turn/start":
                    seen_turn_params.append(msg.get("params") or {})
                    self.out_queue.append(_jsonl({"id": req_id, "result": {"turn": {
                        "id": "t-init", "model": "gpt-6.2-astra", "reasoningEffort": "max",
                    }}}))
                    self.out_queue.append(json.dumps({
                        "method": "turn/completed",
                        "params": {
                            "threadId": tid,
                            "turn": {"id": "t-init", "status": "completed", "items": [{"type": "agentMessage", "text": "OK"}]},
                        },
                    }).encode("utf-8") + b"\n")
                elif method == "thread/name/set":
                    self.out_queue.append(json.dumps({"id": req_id, "result": {}}).encode("utf-8") + b"\n")
                elif method == "thread/unsubscribe":
                    self.out_queue.append(json.dumps({"id": req_id, "result": {"status": "unsubscribed"}}).encode("utf-8") + b"\n")
                return len(data)

            def flush(self) -> None:
                pass

            def close(self) -> None:
                self.out_queue.append(b"")

        class FakeStdout:
            def __init__(self, out_queue: list[bytes]) -> None:
                self.out_queue = out_queue

            def readline(self) -> bytes:
                deadline = cb.time.monotonic() + 2.0
                while not self.out_queue and cb.time.monotonic() < deadline:
                    cb.time.sleep(0.01)
                return self.out_queue.pop(0) if self.out_queue else b""

            def close(self) -> None:
                pass

        class FakeProc:
            def __init__(self, cmd, *_a, **_kw) -> None:
                seen_cmd.extend(cmd)
                self.out_queue: list[bytes] = []
                self.stdin = FakeStdin(self.out_queue)
                self.stdout = FakeStdout(self.out_queue)
                self.stderr = io.BytesIO(b"")
                self.returncode: int | None = None

            def poll(self) -> int | None:
                return self.returncode

            def wait(self, timeout: float | None = None) -> int:
                self.returncode = 0
                return 0

            def terminate(self) -> None:
                self.returncode = 0

            def kill(self) -> None:
                self.returncode = -9

        with mock.patch.object(cb, "find_codex_exe", return_value=self.root / "codex"), \
             mock.patch.object(cb, "_supports_app_server_stdio", return_value=True), \
             mock.patch.object(cb.subprocess, "Popen", side_effect=FakeProc):
            rc, res = self.run_bridge(
                "new", "--cwd", str(self.root), "--title", "重任务初始化线程",
                "--model", "gpt-6.2-astra", "--effort", "max", "--init-only",
            )
        self.assertEqual(rc, 0)
        self.assertEqual(res["status"], "completed")
        self.assertTrue(res["init_only"])
        self.assertEqual(res["effective_model"], "gpt-6.2-astra")
        self.assertEqual(res["effective_reasoning_effort"], "max")
        self.assertFalse(res["queue_likely_paused"])
        self.assertIsNotNone(res["cursor"])
        self.assertIn('-c', seen_cmd)
        self.assertIn('model_reasoning_effort="max"', seen_cmd)
        self.assertEqual(seen_turn_params[0]["effort"], "max")

        # Reject invalid effort and conflicting --init-only + --prompt before launching process.
        with mock.patch.object(cb, "find_codex_exe", return_value=self.root / "codex"), \
             mock.patch.object(cb.subprocess, "Popen") as popen_mock:
            rc_bad, _ = self.run_bridge("new", "--cwd", str(self.root), "--effort", 'bad"value', "--init-only")
            rc_conflict, _ = self.run_bridge("new", "--cwd", str(self.root), "--init-only", "--prompt", "hi")
        self.assertEqual(rc_bad, 2)
        self.assertEqual(rc_conflict, 2)
        popen_mock.assert_not_called()

        # Verify exec fallback forwards -c model_reasoning_effort="high".
        exec_stdout = json.dumps({"type": "thread.started", "thread_id": tid}) + "\n" + json.dumps({"type": "turn.completed"}) + "\n"
        exec_proc = mock.Mock(returncode=0, stdout=exec_stdout, stderr="")
        with mock.patch.object(cb, "find_codex_exe", return_value=self.root / "codex"), \
             mock.patch.object(cb.subprocess, "run", return_value=exec_proc) as run_mock:
            rc_exec, res_exec = self.run_bridge(
                "new", "--backend", "exec", "--cwd", str(self.root), "--effort", "high", "--prompt", "hi",
            )
        self.assertEqual(rc_exec, 0)
        self.assertEqual(res_exec["requested_effort"], "high")
        exec_cmd = run_mock.call_args.args[0]
        self.assertIn('model_reasoning_effort="high"', exec_cmd)

    def test_new_timeout_interrupt_marks_queue_likely_paused(self) -> None:
        tid = "01a20000-0000-7000-8000-000000000092"
        rollout = self.sessions / f"rollout-2026-12-08T10-05-00-{tid}.jsonl"
        rollout.write_bytes(_jsonl({"type": "session_meta", "payload": {"id": tid, "cwd": str(self.root), "source": "vscode"}}))

        class FakeStdin:
            def __init__(self, out_queue: list[bytes]) -> None:
                self.out_queue = out_queue

            def write(self, data: bytes) -> int:
                msg = json.loads(data.decode("utf-8"))
                method = msg.get("method")
                req_id = msg.get("id")
                if method == "initialize":
                    self.out_queue.append(json.dumps({"id": req_id, "result": {}}).encode("utf-8") + b"\n")
                elif method == "thread/start":
                    self.out_queue.append(json.dumps({
                        "id": req_id,
                        "result": {"thread": {"id": tid, "source": "vscode", "path": str(rollout)}},
                    }).encode("utf-8") + b"\n")
                elif method == "turn/start":
                    self.out_queue.append(json.dumps({"id": req_id, "result": {"turn": {"id": "t-slow"}}}).encode("utf-8") + b"\n")
                elif method == "turn/interrupt":
                    self.out_queue.append(json.dumps({"id": req_id, "result": {}}).encode("utf-8") + b"\n")
                elif method == "thread/unsubscribe":
                    self.out_queue.append(json.dumps({"id": req_id, "result": {"status": "unsubscribed"}}).encode("utf-8") + b"\n")
                return len(data)

            def flush(self) -> None:
                pass

            def close(self) -> None:
                self.out_queue.append(b"")

        class FakeStdout:
            def __init__(self, out_queue: list[bytes]) -> None:
                self.out_queue = out_queue

            def readline(self) -> bytes:
                deadline = cb.time.monotonic() + 2.0
                while not self.out_queue and cb.time.monotonic() < deadline:
                    cb.time.sleep(0.01)
                return self.out_queue.pop(0) if self.out_queue else b""

            def close(self) -> None:
                pass

        class FakeProc:
            def __init__(self, *_a, **_kw) -> None:
                self.out_queue: list[bytes] = []
                self.stdin = FakeStdin(self.out_queue)
                self.stdout = FakeStdout(self.out_queue)
                self.stderr = io.BytesIO(b"")
                self.returncode: int | None = None

            def poll(self) -> int | None:
                return self.returncode

            def wait(self, timeout: float | None = None) -> int:
                self.returncode = 0
                return 0

            def terminate(self) -> None:
                self.returncode = 0

            def kill(self) -> None:
                self.returncode = -9

        with mock.patch.object(cb, "find_codex_exe", return_value=self.root / "codex"), \
             mock.patch.object(cb, "_supports_app_server_stdio", return_value=True), \
             mock.patch.object(cb.subprocess, "Popen", side_effect=FakeProc):
            rc, res = self.run_bridge("new", "--cwd", str(self.root), "--prompt", "slow", "--timeout", "0.15")
        self.assertEqual(rc, 1)
        self.assertEqual(res["status"], "timeout")
        self.assertTrue(res["queue_likely_paused"])
        self.assertIn("Continue", res["warning"])

    def test_status_and_send_detect_interrupted_last_turn_and_guard_paused_queue(self) -> None:
        tid = "01a20000-0000-7000-8000-000000000093"
        rollout = self.write_rollout(
            tid,
            _event("task_started", turn_id="t-int"),
            _message("user", "heavy task"),
            _event("turn_aborted", turn_id="t-int", reason="interrupted"),
        )
        _, found = self.run_bridge("find", "--thread", tid)
        cf = self.root / "interrupted_cursor.json"
        cf.write_text(json.dumps(found["cursor"]), encoding="utf-8")

        # 1. status reports queued + last_turn_status=interrupted + queue_likely_paused=True
        with mock.patch.object(cb, "find_codex_exe", return_value=self.root / "codex"), \
             mock.patch.object(cb, "_call_app_server_readonly", return_value={
                 "thread/queue/list": {"data": [{"id": "q-paused", "input": "[codex-bridge-turn:paused-tag]\nnext"}]}
             }):
            rc_s, res_s = self.run_bridge(
                "status", "--thread", tid, "--tag", "paused-tag", "--queue-id", "q-paused", "--cursor-file", str(cf)
            )
            rc_qo, res_qo = self.run_bridge("status", "--thread", tid, "--queue-id", "q-paused")
        self.assertEqual(rc_s, 0)
        self.assertEqual(res_s["status"], "queued")
        self.assertEqual(res_s["last_turn_status"], "interrupted")
        self.assertTrue(res_s["queue_likely_paused"])
        self.assertIn("Continue", res_s["diagnosis"])
        self.assertEqual(rc_qo, 0)
        self.assertTrue(res_qo["queue_likely_paused"])

        # 2. send blocks enqueue by default when previous turn ended as interrupted
        with mock.patch.object(cb, "_prepare_queue", return_value=["codex", "queue"]), \
             mock.patch.object(cb, "_run_queue") as run_queue_blocked:
            rc_blk, res_blk = self.run_bridge(
                "send", "--thread", tid, "--cursor-file", str(cf), "--message", "next", "--timeout", "1"
            )
        self.assertEqual(rc_blk, 2)
        self.assertEqual(res_blk["status"], "queue_paused_likely")
        self.assertEqual(res_blk["reason"], "last_turn_interrupted")
        self.assertEqual(res_blk["last_turn_status"], "interrupted")
        self.assertTrue(res_blk["queue_likely_paused"])
        self.assertFalse(res_blk["enqueued"])
        self.assertIsNone(res_blk["resume_state"])
        run_queue_blocked.assert_not_called()

        # 3. send --allow-interrupted permits enqueue and annotates timeout with interrupted diagnosis
        with mock.patch.object(cb, "_prepare_queue", return_value=["codex", "queue"]), \
             mock.patch.object(cb, "_run_queue", return_value=(0, {
                 "status": "queued", "enqueued": True, "queue_id": "q-forced", "resume_warning": None
             })) as run_queue_forced:
            rc_to, res_to = self.run_bridge(
                "send", "--thread", tid, "--cursor-file", str(cf), "--message", "next",
                "--allow-interrupted", "--timeout", "0.15",
            )
        self.assertEqual(rc_to, 1)
        self.assertEqual(res_to["status"], "timeout")
        self.assertTrue(res_to["enqueued"])
        self.assertEqual(res_to["last_turn_status"], "interrupted")
        self.assertTrue(res_to["queue_likely_paused"])
        self.assertIn("Continue", res_to["diagnosis"])
        run_queue_forced.assert_called_once()

        # 4. Once a subsequent turn completes, status shows queue_likely_paused=False
        _append(rollout, _event("task_started", turn_id="t-ok"), _event("task_complete", turn_id="t-ok", last_agent_message="ok"))
        with mock.patch.object(cb, "find_codex_exe", return_value=self.root / "codex"), \
             mock.patch.object(cb, "_call_app_server_readonly", return_value={
                 "thread/queue/list": {"data": [{"id": "q-ok", "input": "[codex-bridge-turn:clean-tag]\nnext"}]}
             }):
            rc_clean, res_clean = self.run_bridge("status", "--thread", tid, "--tag", "clean-tag", "--queue-id", "q-ok")
        self.assertEqual(rc_clean, 0)
        self.assertEqual(res_clean["status"], "queued")
        self.assertEqual(res_clean["last_turn_status"], "completed")
        self.assertFalse(res_clean["queue_likely_paused"])
        self.assertIn("open/loaded", res_clean["diagnosis"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
