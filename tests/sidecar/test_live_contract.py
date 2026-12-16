"""Opt-in contract test against a disposable, preinstalled MemPalace hub."""

import asyncio
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import asynccontextmanager, closing, contextmanager
from datetime import timedelta
from uuid import uuid4

from mempalace_tasks.palace import PalaceClient


def _windows_process_identity(handle):
    import ctypes
    import win32process

    get_pid = ctypes.WinDLL("kernel32", use_last_error=True).GetProcessId
    get_pid.argtypes = [ctypes.c_void_p]
    get_pid.restype = ctypes.c_ulong
    pid = get_pid(int(handle))
    if not pid:
        raise ctypes.WinError(ctypes.get_last_error())
    return pid, win32process.GetProcessTimes(handle)["CreationTime"]


def _windows_retain_job_members(job, retained):
    import ctypes
    import win32api
    import win32con
    import win32job

    class ProcessIds(ctypes.Structure):
        _fields_ = [
            ("assigned", ctypes.c_ulong), ("count", ctypes.c_ulong),
            ("ids", ctypes.c_size_t * 128),
        ]

    query = ctypes.WinDLL("kernel32", use_last_error=True).QueryInformationJobObject
    query.argtypes = [
        ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p,
        ctypes.c_ulong, ctypes.POINTER(ctypes.c_ulong),
    ]
    query.restype = ctypes.c_int

    def members():
        data = ProcessIds()
        if not query(int(job), 3, ctypes.byref(data), ctypes.sizeof(data), None):
            raise ctypes.WinError(ctypes.get_last_error())
        if data.count > 128 or data.assigned != data.count:
            raise RuntimeError("Incomplete native Job membership capture")
        ids = list(data.ids[:data.count])
        if len(set(ids)) != len(ids) or any(pid <= 0 for pid in ids):
            raise RuntimeError("Invalid native Job member identities")
        return ids

    before = win32job.QueryInformationJobObject(job, win32job.JobObjectBasicAccountingInformation)
    ids = members()
    # Departed members and births during capture are uncertainty, not proof
    # that omitted processes have completed native handle rundown.
    if before["TotalProcesses"] != len(ids):
        raise RuntimeError("Job membership history cannot be captured completely")
    for pid in ids:
        handle = win32api.OpenProcess(
            win32con.PROCESS_QUERY_INFORMATION | win32con.SYNCHRONIZE, False, pid,
        )
        try:
            actual_pid, created = _windows_process_identity(handle)
            if actual_pid != pid or not win32job.IsProcessInJob(handle, job):
                raise RuntimeError("Captured process is not a verified native Job member")
        except BaseException:
            handle.Close()
            raise
        retained.append((handle, pid, created))
    after = win32job.QueryInformationJobObject(job, win32job.JobObjectBasicAccountingInformation)
    if after["TotalProcesses"] != before["TotalProcesses"] or set(members()) != set(ids):
        raise RuntimeError("Job membership changed during native capture")
    for handle, pid, created in retained:
        if (_windows_process_identity(handle) != (pid, created)
                or not win32job.IsProcessInJob(handle, job)):
            raise RuntimeError("Job membership changed during native verification")
    return before["TotalProcesses"]


def _windows_confirm_job_completion(job, retained, total, deadline):
    import win32event
    import win32job

    accounting = win32job.QueryInformationJobObject(job, win32job.JobObjectBasicAccountingInformation)
    if total is not None and accounting["TotalProcesses"] != total:
        raise RuntimeError("Job membership changed after native capture")
    for handle, pid, created in retained:
        if _windows_process_identity(handle) != (pid, created):
            raise RuntimeError("Retained native process identity changed")
        milliseconds = max(0, int((deadline - time.monotonic()) * 1000))
        if win32event.WaitForSingleObject(handle, milliseconds) != win32event.WAIT_OBJECT_0:
            raise RuntimeError("Cannot confirm native process completion; preserving storage")
    for _ in range(200):
        accounting = win32job.QueryInformationJobObject(
            job, win32job.JobObjectBasicAccountingInformation,
        )
        if total is not None and accounting["TotalProcesses"] != total:
            raise RuntimeError("Job membership changed after native capture")
        if accounting["ActiveProcesses"] == 0:
            return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(0.05, remaining))
    raise RuntimeError("Owned Job still contains native descendants; preserving storage")


def _windows_stdio_gate(config_path, handles):
    """Contain only this fixture's launcher child before its first instruction."""
    import ctypes
    from unittest.mock import patch
    import win32api
    import win32con
    import win32job
    import runpy

    sys.stdin.buffer.peek(1)
    assert win32job.IsProcessInJob(win32api.GetCurrentProcess(), None)
    job = json.loads(
        (Path(handles) / str(os.getpid())).read_text(encoding="utf-8")
    )
    expected = [sys.executable, "-m", "mempalace_tasks", "--config", config_path,
                "serve", "--startup-ticket-stdin"]
    real_popen = subprocess.Popen
    resume = ctypes.WinDLL("ntdll").NtResumeProcess
    resume.argtypes = [ctypes.c_void_p]
    resume.restype = ctypes.c_long

    class OwnedPopen(real_popen):
        def __init__(self, args, *positional, **keywords):
            owned = args == expected
            if owned:
                flags = keywords["creationflags"]
                assert flags & subprocess.DETACHED_PROCESS
                assert flags & subprocess.CREATE_NEW_PROCESS_GROUP
                assert flags & subprocess.CREATE_BREAKAWAY_FROM_JOB
                keywords["creationflags"] = flags | win32con.CREATE_SUSPENDED
            super().__init__(args, *positional, **keywords)
            if owned:
                try:
                    win32job.AssignProcessToJobObject(job, int(self._handle))
                    assert win32job.IsProcessInJob(int(self._handle), job)
                    status = resume(int(self._handle))
                    if status < 0:
                        raise OSError(f"NtResumeProcess failed: NTSTATUS {status & 0xffffffff:#x}")
                except BaseException:
                    # Failed containment must never resume the suspended child.
                    self.terminate()
                    self.wait(timeout=5)
                    if self.stdin is not None:
                        self.stdin.close()
                    self._handle.Close()
                    raise

    try:
        with patch.object(subprocess, "Popen", OwnedPopen):
            sys.argv[0] = "mempalace_tasks"
            runpy.run_module("mempalace_tasks", run_name="__main__")
    finally:
        win32api.CloseHandle(job)


@unittest.skipUnless(
    os.environ.get("MPTASK_LIVE_HUB") == "1",
    "set MPTASK_LIVE_HUB=1 to exercise a disposable real MemPalace hub",
)
class LiveContractTests(unittest.TestCase):
    def setUp(self):
        self.executable = shutil.which("mempalace-mcp")
        if self.executable is None:
            self.fail("The live contract requires preinstalled mempalace-mcp")
        self.directory = tempfile.TemporaryDirectory(
            prefix="mptask-live-", dir=os.environ.get("MPTASK_TEST_TMPDIR")
        )
        self.owned_jobs = []
        self.owned_processes = {}
        self.addCleanup(self.cleanup_storage)
        self.root = Path(self.directory.name)
        self.palace = self.root / "palace"
        self.palace.mkdir()
        self.authority = str(uuid4())
        self.transport_epoch = str(uuid4())
        self.stream = f"mptask/{self.authority}"
        self.process = None
        self.log = None
        self.addCleanup(self.stop_hub)

    def cleanup_storage(self):
        if self.owned_jobs or self.owned_processes:
            self.directory._finalizer.detach()
            self.fail("Unconfirmed native children; preserving storage")
        self.directory.cleanup()

    def start_hub(self):
        home = self.root / "home"
        home.mkdir(exist_ok=True)
        palace_path = os.path.normcase(os.path.realpath(self.palace))
        key = hashlib.sha256(palace_path.encode("utf-8")).hexdigest()[:24]
        registry = home / ".mempalace" / "server" / key / "serverinfo.json"
        environment = dict(os.environ)
        environment.update(
            HOME=str(home),
            USERPROFILE=str(home),
            XDG_CONFIG_HOME=str(home / ".config"),
            XDG_STATE_HOME=str(home / ".local" / "state"),
            HF_HUB_OFFLINE="1",
            TRANSFORMERS_OFFLINE="1",
            MEMPALACE_MCP_IDLE_HOURS="0",
            MEMPALACE_MCP_HTTP_TOKEN="isolated-contract-test",
            MEMPALACE_MCP_READ_ONLY="0",
        )
        self.log = (self.root / "hub.log").open("ab")
        command = [self.executable]
        if os.name == "nt":
            interpreter = Path(self.executable).parent / "python.exe"
            self.assertTrue(interpreter.is_file(), "Native hub requires its installed interpreter")
            base = subprocess.run(
                [str(interpreter), "-I", "-B", "-c",
                 "import sys; print(sys._base_executable)"],
                capture_output=True, text=True, timeout=10, check=True,
            ).stdout.strip()
            self.assertTrue(Path(base).is_file(), "Native hub requires its base interpreter")
            # Match the venv redirector's environment without adding a launcher
            # process between Popen and the PID published by the real hub.
            environment["__PYVENV_LAUNCHER__"] = str(interpreter)
            command = [base, "-I", "-B", "-m", "mempalace.mcp_server"]
        self.process = subprocess.Popen(
            command + [
                "--palace", str(self.palace),
                "--backend", "sqlite_exact",
                "--transport", "http",
                "--host", "127.0.0.1",
                "--port", "0",
            ],
            stdin=subprocess.DEVNULL,
            stdout=self.log,
            stderr=self.log,
            env=environment,
        )
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            if self.process.poll() is not None:
                self.fail(
                    "Disposable hub exited during startup:\n"
                    + (self.root / "hub.log").read_text(errors="replace")[-6000:]
                )
            try:
                info = json.loads(registry.read_text(encoding="utf-8"))
            except (FileNotFoundError, json.JSONDecodeError):
                info = None
            if isinstance(info, dict) and info.get("pid") == self.process.pid:
                self.assertEqual(palace_path, os.path.normcase(info["palace_path"]))
                self.assertEqual("127.0.0.1", info["host"])
                self.assertEqual("http", info["scheme"])
                self.assertIs(info["read_only"], False)
                self.assertIs(type(info["port"]), int)
                self.assertGreater(info["port"], 0)
                self.assertLessEqual(info["port"], 65535)
                self.hub_url = f"http://127.0.0.1:{info['port']}/mcp"
                return PalaceClient(
                    self.hub_url,
                    self.stream,
                    token="isolated-contract-test",
                    timeout=10,
                )
            time.sleep(0.05)
        self.fail("Disposable hub did not become responsive within 60 seconds")

    def stop_hub(self):
        if self.process is not None:
            if self.process.poll() is None:
                self.process.terminate()
                try:
                    self.process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    self.process.kill()
                    self.process.wait(timeout=5)
            self.process = None
        if self.log is not None:
            self.log.close()
            self.log = None

    def test_journal_only_restore_over_real_hub_discards_future_local_state(self):
        from authority_fixture import command, create, genesis
        from mempalace_tasks.authority import AuthorityError
        from mempalace_tasks.authority import TaskAuthority

        client = self.start_hub()
        runtime = self.root / "runtime"
        owner = TaskAuthority(self.authority, client, runtime, initialize=True).start()
        self.addCleanup(owner.close)
        owner.execute_current(genesis())
        created = owner.execute(create(), expected_epoch=owner.epoch_id)["tasks"][0]
        task_id = created["id"]
        claimed = owner.execute(command(
            3, "claim", "worker", task_id=task_id, expected_version=1,
            supervisor_id="supervisor"), expected_epoch=owner.epoch_id)["tasks"][0]
        owner.execute(command(
            4, "attempt_report", "supervisor", task_id=task_id,
            expected_version=claimed["version"], attempt_id=claimed["attempt"]["id"],
            claim_generation=claimed["claim_generation"], report_kind="started",
            evidence={"references": ["fixture:prepared"], "prepared": True}),
            expected_epoch=owner.epoch_id)
        self.assertTrue(owner.get(task_id)["authorization"]["authorized"])
        original_epoch = owner.epoch_id
        owner.close()
        self.stop_hub()

        frozen = self.root / "snapshot.sqlite3"
        source = self.palace / "logstream.sqlite3"
        with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as reader:
            with closing(sqlite3.connect(frozen)) as writer:
                reader.backup(writer)
                self.assertEqual(writer.execute("PRAGMA journal_mode=DELETE").fetchone()[0],
                                 "delete")
        replica = (self.palace / "replica.json").read_bytes()

        client = self.start_hub()
        future = TaskAuthority(self.authority, client, runtime).start()
        self.addCleanup(future.close)
        current = future.get(task_id)["task"]
        note = command(5, "note", task_id=task_id, expected_version=current["version"],
                       tag="future", text="This event is after the chosen snapshot.")
        future.execute(note, expected_epoch=future.epoch_id)
        future_proposal = json.loads(future.log.proposals[note["command_id"]])
        future_epoch = future.epoch_id
        future.close()
        self.stop_hub()

        shutil.copyfile(frozen, source)
        for suffix in ("-wal", "-shm"):
            source.with_name(source.name + suffix).unlink(missing_ok=True)
        (self.palace / "replica.json").write_bytes(replica)
        for name in ("pending.json", "verified_head.json", "clock.json", "projection.json"):
            (runtime / name).write_bytes(b"discarded future; deliberately invalid JSON")

        client = self.start_hub()
        restored = TaskAuthority(self.authority, client, runtime).start()
        self.addCleanup(restored.close)
        self.assertNotIn(restored.epoch_id, (original_epoch, future_epoch))
        self.assertEqual(set(restored.state.tasks), {task_id})
        self.assertFalse(restored.get(task_id)["authorization"]["authorized"])
        self.assertEqual(restored.state.tasks[task_id]["automatic_retries_used"], 0)
        with self.assertRaises(AuthorityError) as stale:
            restored.execute(note, expected_epoch=future_epoch)
        self.assertEqual(stale.exception.code, "stale_epoch")
        self.assertIsNone(restored.outcome(future_epoch, note["command_id"])["receipt"])

        client.append_event(future_proposal)
        restored.refresh()
        self.assertTrue(restored.health()["fresh"])
        self.assertIsNone(restored.outcome(future_epoch, note["command_id"])["receipt"])
        self.assertEqual(restored.log.history[-1]["disposition"], "stale")
        restored.close()

        fresh_runtime = self.root / "fresh-runtime"
        fresh = TaskAuthority(self.authority, client, fresh_runtime).start()
        self.addCleanup(fresh.close)
        self.assertEqual(set(fresh.state.tasks), {task_id})
        self.assertFalse(fresh.get(task_id)["authorization"]["authorized"])
        self.assertEqual({path.name for path in fresh_runtime.iterdir()}, {"authority.lock"})
        self.assertTrue(all(
            (runtime / name).read_bytes() == b"discarded future; deliberately invalid JSON"
            for name in ("pending.json", "verified_head.json", "clock.json", "projection.json")
        ))

    def payload(self, label):
        return {
            "record_type": "mptask.command",
            "schema_version": 2,
            "epoch_id": self.transport_epoch,
            "authority_id": self.authority,
            "command_id": str(uuid4()),
            "event": {"kind": "ContractFixture", "value": label},
        }

    def run_cli(self, config, *arguments):
        repository = Path(__file__).resolve().parents[2]
        environment = dict(os.environ, PYTHONPATH=str(repository / "sidecar" / "src"))
        return subprocess.run(
            [sys.executable, "-W", "error", "-m", "mempalace_tasks",
             *arguments, "--config", str(config)],
            cwd=repository, env=environment, capture_output=True, text=True,
            timeout=30, check=False,
        )

    @contextmanager
    def task_service(self, config_path):
        from mempalace_tasks.cli import owned_authority
        from mempalace_tasks.client import TaskServiceClient
        from mempalace_tasks.config import load_config
        from mempalace_tasks.lifecycle import HttpLifecycle
        from mempalace_tasks.maintenance import LeaseMaintenance
        from mempalace_tasks.server import create_app
        from mempalace_tasks.server_identity import InstanceIdentity
        from service_fixture import SocketRunner

        runner = SocketRunner()
        data = json.loads(config_path.read_text(encoding="utf-8"))
        data["port"] = runner.port
        config_path.write_text(json.dumps(data), encoding="utf-8")
        configuration = load_config(str(config_path))
        try:
            with owned_authority(configuration) as authority:
                maintenance = LeaseMaintenance(
                    authority.bound_current(), authority.clock_source,
                    system_actor="system", recovery_actor="operator",
                )
                lifecycle = HttpLifecycle(
                    configuration,
                    InstanceIdentity(self.authority, authority.epoch_id,
                                     f"http://127.0.0.1:{runner.port}/mcp"),
                    shutdown=runner.stop,
                )
                app = create_app(
                    authority, maintenance, token=configuration.service_token,
                    port=runner.port, lifecycle=lifecycle,
                )
                thread = threading.Thread(target=runner.run, args=(app,))
                thread.start()
                try:
                    self.assertTrue(runner.ready.wait(8), "Task service did not start")
                    self.assertEqual([], runner.errors)
                    deadline = time.monotonic() + 3
                    while not runner.server.started and time.monotonic() < deadline:
                        time.sleep(0.01)
                    self.assertTrue(runner.server.started, "Task listener did not start")
                    lifecycle.publish()
                    client = TaskServiceClient(
                        f"http://127.0.0.1:{runner.port}/mcp",
                        token=configuration.service_token,
                    )
                    self.assertTrue(client.call_tool("mptask_health", {})["fresh"])
                    yield client
                finally:
                    runner.stop()
                    thread.join(10)
                    self.assertFalse(thread.is_alive(), "Task service did not stop")
                    self.assertEqual([], runner.errors)
                    lifecycle.clear()
        finally:
            runner.socket.close()

    def task_config(self, *, lifecycle="external", port=8766):
        from mempalace_tasks.platform_support import create_private

        hub_token = self.root / "hub.token"
        create_private(hub_token, b"isolated-contract-test")
        config_path = self.root / "tasks.json"
        configuration = {
            "schema_version": 2,
            "authority_id": self.authority,
            "hub_url": self.hub_url,
            "hub_token_file": str(hub_token),
            "service_token_file": str(self.root / "service.token"),
            "runtime_dir": str(self.root / "task-runtime"),
            "host": "127.0.0.1",
            "port": port,
            "lifecycle": lifecycle,
            "genesis": {
                "actor": "operator",
                "actors": {
                    "operator": "operator", "coordinator": "coordinator",
                    "worker": "worker", "supervisor": "supervisor", "system": "system",
                },
                "execution_profiles": {"local": {"execution_class": "isolated"}},
                "supervisors": {"supervisor": {"profiles": ["local"], "workers": ["worker"]}},
                "policy": {"sweep_seconds": 1},
            },
            "maintenance_actor": "system",
            "recovery_actor": "operator",
        }
        create_private(config_path, json.dumps(configuration).encode("utf-8"))
        initialized = self.run_cli(config_path, "init", "--generate-token")
        self.assertEqual(0, initialized.returncode, initialized.stderr)
        self.assertTrue(json.loads(initialized.stdout)["ok"])
        return config_path

    @contextmanager
    def stdio_host(self, config_path, *, breakaway, expected_instance=None):
        from mcp import StdioServerParameters

        repository = Path(__file__).resolve().parents[2]
        environment = dict(os.environ, PYTHONPATH=str(repository / "sidecar" / "src"))
        arguments = ["mcp", "--config", str(config_path), "--timeout", "5s"]
        if os.name != "nt":
            yield StdioServerParameters(
                command=sys.executable, args=["-W", "error", "-m", "mempalace_tasks", *arguments],
                env=environment,
            )
            return

        from unittest.mock import patch
        import win32api
        import win32con
        import win32job
        from mcp.os.win32 import utilities
        from mempalace_tasks.config import load_config

        diagnostic_config = load_config(str(config_path))

        create = utilities._create_job_object
        assign = utilities._maybe_assign_process_to_job
        owned_job = win32job.CreateJobObject(None, "")
        try:
            information = win32job.QueryInformationJobObject(
                owned_job, win32job.JobObjectExtendedLimitInformation,
            )
            information["BasicLimitInformation"]["LimitFlags"] = (
                win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            )
            win32job.SetInformationJobObject(
                owned_job, win32job.JobObjectExtendedLimitInformation, information,
            )
            handles = self.root / f"frontend-handles-{uuid4()}"
            handles.mkdir()
        except BaseException:
            owned_job.Close()
            raise
        self.owned_jobs.append(owned_job)

        def create_job():
            job = create()
            self.assertIsNotNone(job, "Native stdio requires a real Job")
            information = win32job.QueryInformationJobObject(
                job, win32job.JobObjectExtendedLimitInformation,
            )
            flags = information["BasicLimitInformation"]["LimitFlags"]
            self.assertTrue(flags & win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE)
            if breakaway:
                information["BasicLimitInformation"]["LimitFlags"] |= (
                    win32job.JOB_OBJECT_LIMIT_BREAKAWAY_OK
                )
                win32job.SetInformationJobObject(
                    job, win32job.JobObjectExtendedLimitInformation, information,
                )
            return job

        def assign_job(process, job):
            assign(process, job)
            self.assertEqual(job, getattr(process, "_job_object", None))
            handle = win32api.OpenProcess(
                win32con.PROCESS_QUERY_INFORMATION | win32con.PROCESS_DUP_HANDLE,
                False, process.pid,
            )
            try:
                self.assertTrue(win32job.IsProcessInJob(handle, job))
                duplicate = win32api.DuplicateHandle(
                    win32api.GetCurrentProcess(), owned_job, handle, 0, False,
                    win32con.DUPLICATE_SAME_ACCESS,
                ).Detach()
                from mempalace_tasks.platform_support import create_private
                try:
                    create_private(handles / str(process.pid), json.dumps(duplicate).encode())
                except BaseException as publication_error:
                    # Reclaim the remote duplicate if publishing its handle fails.
                    try:
                        reclaimed = win32api.DuplicateHandle(
                            handle, duplicate, win32api.GetCurrentProcess(), 0, False,
                            win32con.DUPLICATE_SAME_ACCESS | win32con.DUPLICATE_CLOSE_SOURCE,
                        )
                        reclaimed.Close()
                    except BaseException as reclamation_error:
                        publication_error.add_note(f"Remote handle reclamation: {reclamation_error!r}")
                    raise
            finally:
                handle.Close()

        environment["__PYVENV_LAUNCHER__"] = sys.executable
        # Initialization is sent only after SDK assignment; peeking leaves it
        # available to the real server while preventing an autostart race.
        gate = (
            "import runpy;"
            f"runpy.run_path({str(Path(__file__).resolve())!r})"
            f"['_windows_stdio_gate']({str(config_path)!r},{str(handles)!r})"
        )
        parameters = StdioServerParameters(
            command=sys._base_executable,
            args=["-W", "error", "-c", gate, *arguments], env=environment,
        )
        original_error = None
        try:
            with patch.object(utilities, "_create_job_object", create_job), patch.object(
                utilities, "_maybe_assign_process_to_job", assign_job,
            ):
                yield parameters
        except BaseException as error:
            original_error = error
            try:
                for path in (*self.root.glob("*frontend*.log"),
                             *diagnostic_config.runtime_dir.glob("launch-*.log")):
                    try:
                        text = path.read_text(encoding="utf-8", errors="replace")
                    except OSError as diagnostic_error:
                        error.add_note(f"{path.name}: diagnostic capture failed: {diagnostic_error!r}")
                        continue
                    for secret in (diagnostic_config.service_token, "isolated-contract-test"):
                        text = text.replace(secret, "<redacted>")
                    error.add_note(f"{path.name}:\n{text[-6000:]}")
            except BaseException as diagnostic_error:
                error.add_note(f"Native fixture diagnostics: {diagnostic_error!r}")
            raise
        finally:
            cleanup_errors = []
            native_errors = []
            job_key = int(owned_job)
            retained = self.owned_processes.setdefault(job_key, [])
            capture_started = time.monotonic()
            total = None
            try:
                total = _windows_retain_job_members(owned_job, retained)
            except BaseException as error:
                native_errors.append(error)
            native_remaining = max(0, 10 - (time.monotonic() - capture_started))
            try:
                from mempalace_tasks.discovery import connect, DiscoveryError
                from mempalace_tasks.launcher import stop
                config = load_config(str(config_path))
                try:
                    info = connect(config, timeout=5)
                except DiscoveryError as error:
                    if error.code not in {"registry_missing", "endpoint_unavailable", "not_ready"}:
                        raise
                else:
                    expected = expected_instance() if expected_instance is not None else None
                    if expected is not None:
                        self.assertEqual(expected, info.instance_id)
                    stop(config, expected_instance_id=info.instance_id, timeout=10)
            except BaseException as error:
                cleanup_errors.append(error)
            # Authentication keeps its original deadlines. Capture, termination,
            # native waits and emptiness share the existing ten-second budget.
            native_deadline = time.monotonic() + native_remaining
            try:
                win32job.TerminateJobObject(owned_job, 1)
            except BaseException as error:
                native_errors.append(error)
            try:
                _windows_confirm_job_completion(owned_job, retained, total, native_deadline)
            except BaseException as error:
                native_errors.append(error)
            if not native_errors:
                for handle, _, _ in retained:
                    try:
                        handle.Close()
                    except BaseException as error:
                        native_errors.append(error)
                if not native_errors:
                    try:
                        owned_job.Close()
                        self.owned_jobs.remove(owned_job)
                        del self.owned_processes[job_key]
                    except BaseException as error:
                        native_errors.append(error)
            cleanup_errors.extend(native_errors)
            if cleanup_errors:
                if original_error is not None:
                    for error in cleanup_errors:
                        original_error.add_note(f"Native fixture cleanup: {error!r}")
                else:
                    raise BaseExceptionGroup("Native fixture cleanup failed", cleanup_errors)

    @unittest.skipUnless(os.name == "nt", "Requires a native restricted Windows Job")
    def test_stdio_failure_before_owner_readiness_releases_launch_storage(self):
        self.exercise_stdio_preowner_failure()

    @unittest.skipUnless(os.name == "nt", "Requires native process completion handles")
    def test_native_cleanup_waits_for_signal_after_empty_accounting(self):
        self.exercise_native_cleanup_window(failure_kind=None)

    @unittest.skipUnless(os.name == "nt", "Requires native process completion handles")
    def test_native_cleanup_capture_failure_terminates_and_preserves_ownership(self):
        self.exercise_native_cleanup_window(failure_kind="capture")

    @unittest.skipUnless(os.name == "nt", "Requires native process completion handles")
    def test_native_cleanup_wait_failure_preserves_ownership(self):
        self.exercise_native_cleanup_window(failure_kind="wait")

    @unittest.skipUnless(os.name == "nt", "Requires native process completion handles")
    def test_native_cleanup_membership_change_preserves_ownership(self):
        self.exercise_native_cleanup_window(failure_kind="membership")

    @unittest.skipUnless(os.name == "nt", "Requires an exact native child handle")
    def test_native_cleanup_assignment_failure_stops_exact_child(self):
        from unittest.mock import patch
        import pywintypes
        import win32api
        import win32con
        import win32event
        import win32file
        import win32job

        create = subprocess.Popen
        assign = win32job.AssignProcessToJobObject
        failure = RuntimeError("controlled child assignment denied")
        child = None
        retained = None
        identity = None
        real_wait = None
        deadline = None
        stop_calls = 0
        assign_calls = 0
        command = [sys._base_executable, "-I", "-B", "-c", "pass"]
        case = self

        class ObservedChild(create):
            def __init__(self, args, *positional, **keywords):
                nonlocal child, retained, identity, real_wait
                super().__init__(args, *positional, **keywords)
                if args == command:
                    child = self
                    identity = _windows_process_identity(child._handle)
                    retained = win32api.DuplicateHandle(
                        win32api.GetCurrentProcess(), int(child._handle),
                        win32api.GetCurrentProcess(), 0, False, win32con.DUPLICATE_SAME_ACCESS,
                    )
                    real_stop = child.terminate
                    real_wait = child.wait

                    def exact_stop():
                        nonlocal stop_calls
                        case.assertEqual(identity, _windows_process_identity(child._handle))
                        stop_calls += 1
                        case.assertEqual(1, stop_calls)
                        real_stop()

                    def checked_wait(timeout=None):
                        nonlocal deadline
                        deadline = time.monotonic() + timeout
                        if not stop_calls:
                            case.assertEqual(win32event.WAIT_TIMEOUT,
                                             win32event.WaitForSingleObject(retained, 0))
                            raise subprocess.TimeoutExpired(command, timeout)
                        return real_wait(timeout=timeout)

                    child.terminate = exact_stop
                    child.wait = checked_wait

        def deny_assignment(job, handle):
            nonlocal assign_calls
            if child is not None and int(handle) == int(child._handle):
                assign_calls += 1
                self.assertFalse(win32job.IsProcessInJob(handle, job))
                self.assertEqual(identity, _windows_process_identity(retained))
                self.assertEqual(win32event.WAIT_TIMEOUT,
                                 win32event.WaitForSingleObject(retained, 0))
                with self.assertRaises(pywintypes.error) as denied:
                    log = win32file.CreateFile(
                        str(self.root / "task-runtime" / "launch-controlled.log"),
                        0x00010000, 7, None, win32con.OPEN_EXISTING, 0x00200000, None,
                    )
                    log.Close()
                self.assertEqual(32, denied.exception.winerror)
                raise failure
            return assign(job, handle)

        try:
            with self.assertRaises(RuntimeError) as caught:
                with patch.object(subprocess, "Popen", ObservedChild), patch.object(
                    win32job, "AssignProcessToJobObject", deny_assignment,
                ):
                    self.exercise_native_cleanup_window(failure_kind="assignment")
            self.assertIs(failure, caught.exception)
            self.assertEqual(1, assign_calls)
            self.assertEqual(1, stop_calls)
            self.assertEqual(win32event.WAIT_OBJECT_0,
                             win32event.WaitForSingleObject(retained, 0))
            self.assertEqual({}, self.owned_processes)
            self.assertEqual([], self.owned_jobs)
            shutil.rmtree(self.root / "task-runtime")
        finally:
            if retained is not None:
                # The red helper never stopped this unassigned child. Recover
                # through its genuine retained handle, without another Job kill.
                if win32event.WaitForSingleObject(retained, 0) == win32event.WAIT_TIMEOUT:
                    self.assertEqual(0, stop_calls, "Exact process stop must not be retried")
                    win32api.TerminateProcess(retained, 1)
                remaining = max(0, deadline - time.monotonic())
                self.assertEqual(win32event.WAIT_OBJECT_0,
                                 win32event.WaitForSingleObject(retained, int(remaining * 1000)))
                if child.returncode is None:
                    real_wait(timeout=remaining)
                    child._handle.Close()
                retained.Close()

    def exercise_native_cleanup_window(self, *, failure_kind):
        from unittest.mock import patch
        import pywintypes
        import win32api
        import win32con
        import win32event
        import win32file
        import win32job

        self.start_hub()
        config_path = self.task_config(lifecycle="launcher", port=0)
        runtime = self.root / "task-runtime"
        log_path = runtime / "launch-controlled.log"
        original_error = RuntimeError("fixture failed with an owned child")
        terminate = win32job.TerminateJobObject
        query = win32job.QueryInformationJobObject
        open_process = win32api.OpenProcess
        wait = win32event.WaitForSingleObject
        confirm = _windows_confirm_job_completion
        child = None
        child_assigned = False
        child_key = None
        assignment_error = None
        job = None
        terminate_calls = 0
        termination_deadline = None
        physical_attempted = False
        physical_termination = False
        capture_calls = 0
        captured_handles = set()
        wait_entered = False
        accounting_window = False

        def assert_log_held():
            with self.assertRaises(pywintypes.error) as denied:
                handle = win32file.CreateFile(
                    str(log_path), 0x00010000, 7, None, win32con.OPEN_EXISTING,
                    0x00200000, None,
                )
                handle.Close()
            self.assertEqual(32, denied.exception.winerror)

        def terminate_owned(target, code):
            nonlocal terminate_calls, termination_deadline, physical_attempted, physical_termination
            self.assertIs(job, target)
            terminate_calls += 1
            self.assertEqual(1, terminate_calls)
            termination_deadline = time.monotonic() + 10
            if failure_kind is not None:
                physical_attempted = True
                terminate(target, code)
                physical_termination = True
            # Hold the native child in the demonstrated accounting/signal
            # window until the fixture actually enters a completion wait.

        def accounting(target, information):
            nonlocal accounting_window
            result = query(target, information)
            if (target is job and terminate_calls and failure_kind == "membership"
                    and information == win32job.JobObjectBasicAccountingInformation):
                result["TotalProcesses"] += 1
            if (target is job and terminate_calls and not physical_termination
                    and information == win32job.JobObjectBasicAccountingInformation):
                self.assertEqual(win32event.WAIT_TIMEOUT, wait(int(child._handle), 0))
                assert_log_held()
                result["ActiveProcesses"] = 0
                accounting_window = True
            return result

        def capture(access, inherit, pid):
            nonlocal capture_calls
            if child is not None and pid == child.pid:
                capture_calls += 1
                self.assertTrue(win32job.IsProcessInJob(int(child._handle), job))
                if failure_kind == "capture":
                    raise PermissionError("verified member capture unavailable")
            handle = open_process(access, inherit, pid)
            if child is not None and pid == child.pid:
                self.assertTrue(win32job.IsProcessInJob(handle, job))
                captured_handles.add(int(handle))
            return handle

        def completion(handle, milliseconds):
            nonlocal wait_entered, termination_deadline, physical_attempted, physical_termination
            if int(handle) in captured_handles:
                termination_deadline = min(
                    termination_deadline, time.monotonic() + milliseconds / 1000,
                )
                if failure_kind == "wait":
                    wait_entered = True
                    return win32event.WAIT_FAILED
                self.assertIsNone(failure_kind)
                self.assertEqual(win32event.WAIT_TIMEOUT, wait(handle, 0))
                assert_log_held()
                wait_entered = True
                physical_attempted = True
                terminate(job, 1)
                physical_termination = True
            return wait(handle, milliseconds)

        def confirm_owned(target, retained, total, deadline):
            nonlocal termination_deadline
            termination_deadline = min(termination_deadline, deadline)
            return confirm(target, retained, total, deadline)

        try:
            with self.assertRaises(RuntimeError) as caught:
                with patch.object(win32job, "TerminateJobObject", terminate_owned), patch.object(
                    win32job, "QueryInformationJobObject", accounting,
                ), patch.object(win32api, "OpenProcess", capture), patch.object(
                    win32event, "WaitForSingleObject", completion,
                ), patch(f"{__name__}._windows_confirm_job_completion", confirm_owned):
                    with self.stdio_host(config_path, breakaway=True):
                        job = self.owned_jobs[0]
                        # Suspension makes the real inherited log and native
                        # process remain live independently of interpreter speed.
                        with log_path.open("ab") as log:
                            child = subprocess.Popen(
                                [sys._base_executable, "-I", "-B", "-c", "pass"],
                                stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                                creationflags=win32con.CREATE_SUSPENDED,
                            )
                        child_key = ("unassigned-child", int(child._handle))
                        self.owned_processes[child_key] = [(child._handle, child.pid, None)]
                        try:
                            identity = _windows_process_identity(child._handle)
                            self.assertEqual(child.pid, identity[0])
                            self.owned_processes[child_key] = [(child._handle, *identity)]
                            win32job.AssignProcessToJobObject(job, int(child._handle))
                            self.assertTrue(win32job.IsProcessInJob(int(child._handle), job))
                        except BaseException as error:
                            assignment_error = error
                            raise
                        child_assigned = True
                        del self.owned_processes[child_key]
                        assert_log_held()
                        raise original_error
            if assignment_error is not None:
                raise assignment_error
            self.assertIs(original_error, caught.exception)
            self.assertEqual(1, terminate_calls)
            if failure_kind is not None:
                self.assertEqual(1, capture_calls)
                self.assertEqual([job], self.owned_jobs)
                self.assertTrue(runtime.exists())
                text = "\n".join(caught.exception.__notes__)
                self.assertIn({
                    "capture": "verified member capture unavailable",
                    "wait": "native process completion",
                    "membership": "Job membership changed",
                }[failure_kind], text)
                if failure_kind == "wait":
                    self.assertTrue(wait_entered)
            else:
                self.assertTrue(wait_entered, "Accounting zero bypassed native completion")
                self.assertTrue(accounting_window)
                self.assertTrue(physical_termination)
                self.assertEqual([], self.owned_jobs)
                shutil.rmtree(runtime)
                self.assertFalse(runtime.exists())
        finally:
            if child is not None and not child_assigned:
                cleanup_errors = []
                try:
                    child.terminate()
                except BaseException as error:
                    cleanup_errors.append(error)
                try:
                    child.wait(timeout=max(0, termination_deadline - time.monotonic()))
                    self.assertEqual(win32event.WAIT_OBJECT_0, wait(int(child._handle), 0))
                except BaseException as error:
                    cleanup_errors.append(error)
                if not cleanup_errors:
                    try:
                        child._handle.Close()
                        del self.owned_processes[child_key]
                    except BaseException as error:
                        cleanup_errors.append(error)
                if cleanup_errors:
                    if assignment_error is not None:
                        for error in cleanup_errors:
                            assignment_error.add_note(f"Unassigned child cleanup: {error!r}")
                    else:
                        raise BaseExceptionGroup("Unassigned child cleanup failed", cleanup_errors)
            elif child is not None:
                if job in self.owned_jobs and not physical_attempted:
                    physical_attempted = True
                    terminate(job, 1)
                child.wait(timeout=max(0, termination_deadline - time.monotonic()))
                if job in self.owned_jobs:
                    self.assertEqual(0, query(
                        job, win32job.JobObjectBasicAccountingInformation,
                    )["ActiveProcesses"])
                    for handle, _, _ in getattr(self, "owned_processes", {}).pop(int(job), []):
                        handle.Close()
                    job.Close()
                    self.owned_jobs.remove(job)
                child._handle.Close()

    @unittest.skipUnless(os.name == "nt", "Requires native remote handle duplication")
    def test_stdio_handle_publication_failure_detaches_remote_wrapper(self):
        from unittest.mock import patch
        import win32api
        from mcp.client.stdio import stdio_client
        from mcp.os.win32 import utilities
        from mempalace_tasks import platform_support

        self.start_hub()
        config_path = self.task_config(lifecycle="launcher", port=0)
        failure = RuntimeError("fixture handle publication failed")
        duplicates = []
        frontends = []
        duplicate_handle = win32api.DuplicateHandle
        create_private = platform_support.create_private

        def observe_duplicate(source, handle, target, access, inherit, options):
            result = duplicate_handle(source, handle, target, access, inherit, options)
            if source == win32api.GetCurrentProcess() and target != source:
                self.assertFalse(inherit)
                duplicates.append(result)
            return result

        def fail_publication(path, data):
            if Path(path).parent.name.startswith("frontend-handles-"):
                raise failure
            return create_private(path, data)

        async def scenario():
            assign = utilities._maybe_assign_process_to_job

            def observe_assignment(process, job):
                frontends.append((process, job))
                assign(process, job)

            try:
                with patch.object(utilities, "_maybe_assign_process_to_job", observe_assignment):
                    with (self.root / "publication-frontend.log").open("w") as errors:
                        async with stdio_client(parameters, errlog=errors):
                            self.fail("Handle publication unexpectedly succeeded")
            finally:
                for process, job in frontends:
                    process.kill()
                    await process.wait()
                    job.Close()

        try:
            with self.assertRaises(RuntimeError) as caught:
                with patch.object(win32api, "DuplicateHandle", observe_duplicate), patch.object(
                    platform_support, "create_private", fail_publication,
                ):
                    with self.stdio_host(config_path, breakaway=True) as parameters:
                        asyncio.run(asyncio.wait_for(scenario(), timeout=20))
            self.assertIs(failure, caught.exception)
            self.assertEqual(1, len(duplicates))
            self.assertEqual(0, int(duplicates[0]), "Remote wrapper must be detached before publication")
            self.assertEqual([], self.owned_jobs)
        finally:
            # A red run retains the remote wrapper so its destructor cannot
            # accidentally close an unrelated same-number local handle.
            for duplicate in duplicates:
                duplicate.Detach()

    @unittest.skipUnless(os.name == "nt", "Requires a native retained Windows Job")
    def test_stdio_teardown_config_read_failure_preserves_error_and_cleans_job(self):
        self.exercise_stdio_preowner_failure(config_read_failure=True)

    def exercise_stdio_preowner_failure(self, *, config_read_failure=False):
        from mcp import ClientSession
        from mcp.client.stdio import stdio_client
        from mempalace_tasks.config import load_config
        from mempalace_tasks.launcher import _owner_busy

        self.start_hub()
        config_path = self.task_config(lifecycle="launcher", port=0)
        config = load_config(str(config_path))
        failure = RuntimeError("fixture failed before owner readiness")
        log = self.root / "failed-frontend.log"

        async def scenario():
            with log.open("w", encoding="utf-8") as errors:
                async with stdio_client(parameters, errlog=errors) as (reader, writer):
                    async with ClientSession(reader, writer) as session:
                        initialize = asyncio.create_task(session.initialize())
                        try:
                            for _ in range(200):
                                if list(config.runtime_dir.glob("launch-*.log")):
                                    if getattr(self, "owned_jobs", []):
                                        import win32job
                                        accounting = win32job.QueryInformationJobObject(
                                            self.owned_jobs[0],
                                            win32job.JobObjectBasicAccountingInformation,
                                        )
                                        if accounting["ActiveProcesses"] < 2:
                                            await asyncio.sleep(0.05)
                                            continue
                                    self.assertFalse(_owner_busy(config))
                                    if config_read_failure:
                                        config_path.unlink()
                                    raise failure
                                if initialize.done():
                                    await initialize
                                    self.fail("Owner became ready before failure injection")
                                await asyncio.sleep(0.05)
                            self.fail("No real detached launch was observed")
                        finally:
                            initialize.cancel()
                            await asyncio.gather(initialize, return_exceptions=True)

        try:
            with self.stdio_host(config_path, breakaway=True) as parameters:
                asyncio.run(asyncio.wait_for(scenario(), timeout=20))
        except BaseExceptionGroup as error:
            def contains_failure(group):
                return any(
                    item is failure or (
                        isinstance(item, BaseExceptionGroup) and contains_failure(item)
                    ) for item in group.exceptions
                )
            self.assertTrue(contains_failure(error), repr(error))
            captured_error = error
        else:
            self.fail("Injected failure was lost")
        if self.owned_jobs or self.owned_processes:
            captured_error.add_note("Native ownership remains; preserving launch storage")
            raise captured_error
        self.assertFalse(_owner_busy(config))
        self.assertEqual([], self.owned_jobs)
        notes = "\n".join(captured_error.__notes__)
        self.assertIn("launch-", notes)
        self.assertNotIn(config.service_token, notes)
        self.assertNotIn("isolated-contract-test", notes)
        shutil.rmtree(config.runtime_dir)
        self.assertFalse(config.runtime_dir.exists())
        if config_read_failure:
            self.assertIn("Native fixture cleanup:", notes)

    @unittest.skipUnless(os.name == "nt", "Requires a native restricted Windows Job")
    def test_stdio_restricted_job_refuses_autostart_without_attached_owner(self):
        from mcp import ClientSession
        from mcp.client.stdio import stdio_client
        from mempalace_tasks.config import load_config
        from mempalace_tasks.launcher import _owner_busy

        self.start_hub()
        config_path = self.task_config(lifecycle="launcher", port=0)
        config = load_config(str(config_path))
        log = self.root / "restricted-frontend.log"

        async def scenario():
            with log.open("w", encoding="utf-8") as errors:
                async with stdio_client(parameters, errlog=errors) as (reader, writer):
                    async with ClientSession(reader, writer) as session:
                        await session.initialize()

        with self.stdio_host(config_path, breakaway=False) as parameters:
            with self.assertRaises(BaseExceptionGroup):
                asyncio.run(asyncio.wait_for(scenario(), timeout=20))
        text = log.read_text(encoding="utf-8")
        self.assertIn("spawn_failed", text)
        self.assertNotIn(config.service_token, text)
        self.assertNotIn("isolated-contract-test", text)
        self.assertFalse(_owner_busy(config), "Restricted host must not leave an attached owner")

    def test_stdio_frontends_autostart_share_owner_and_leave_it_running(self):
        from mcp import ClientSession
        from mcp.client.stdio import stdio_client
        from mempalace_tasks.config import load_config
        from mempalace_tasks.discovery import connect
        from mempalace_tasks.launcher import _owner_busy

        self.start_hub()
        config_path = self.task_config(lifecycle="launcher", port=0)
        config = load_config(str(config_path))
        expected_owner = None
        self.assertFalse(_owner_busy(config))
        logs = []

        @asynccontextmanager
        async def frontend():
            path = self.root / f"frontend-{len(logs)}.log"
            logs.append(path)
            with path.open("w", encoding="utf-8") as errors:
                async with stdio_client(params, errlog=errors) as (reader, writer):
                    async with ClientSession(
                        reader, writer, read_timeout_seconds=timedelta(seconds=12),
                    ) as session:
                        await session.initialize()
                        yield session

        async def scenario():
            nonlocal expected_owner
            async with frontend() as first:
                health = await first.call_tool("mptask_health", {})
                self.assertFalse(health.isError)
                epoch = health.structuredContent["epoch_id"]
                expected_owner = epoch
                first_tools = await first.list_tools()
                descriptors = {tool.name: tool.model_dump() for tool in first_tools.tools}
                self.assertIn("mptask_outcome", descriptors)
                self.assertIn("expected_epoch",
                              descriptors["mptask_create"]["inputSchema"]["required"])
                async with frontend() as second:
                    second_health = await second.call_tool("mptask_health", {})
                    self.assertEqual(epoch, second_health.structuredContent["epoch_id"])
                    self.assertEqual(
                        descriptors,
                        {tool.name: tool.model_dump() for tool in (await second.list_tools()).tools},
                    )
                    fields = {
                        "actor": "operator", "command_id": str(uuid4()),
                        "expected_epoch": epoch,
                        "project": "frontend-test", "kind": "task",
                        "title": "Created through stdio", "description": "", "acceptance": "",
                        "execution_class": "isolated", "execution_profile": "local",
                    }
                    created = await second.call_tool("mptask_create", fields)
                    self.assertFalse(created.isError)
                    result = created.structuredContent
                    self.assertEqual(result, json.loads(created.content[0].text))
                    self.assertEqual(fields["command_id"], result["command_id"])
                    task_id = result["tasks"][0]["id"]
                    fetched = await first.call_tool("mptask_get", {"task_id": task_id})
                    self.assertEqual(fields["title"], fetched.structuredContent["task"]["title"])
                    rejected = await second.call_tool(
                        "mptask_create", {**fields, "command_id": str(uuid4()),
                                          "expected_epoch": str(uuid4())},
                    )
                    self.assertTrue(rejected.isError)
                    self.assertEqual("stale_epoch", rejected.structuredContent["error"]["code"])
                    self.assertIs(rejected.structuredContent["error"]["ambiguous"], False)
                    missing_epoch = dict(fields)
                    del missing_epoch["expected_epoch"]
                    rejected = await second.call_tool("mptask_create", missing_epoch)
                    self.assertTrue(rejected.isError)
                remaining = await first.call_tool("mptask_health", {})
                self.assertEqual(epoch, remaining.structuredContent["epoch_id"])
                listed = await first.call_tool(
                    "mptask_snapshot", {"filters": {"project": "frontend-test"}},
                )
                self.assertEqual(1, listed.structuredContent["summary"]["total"])
            discovered = await asyncio.to_thread(connect, config, timeout=5)
            self.assertEqual(epoch, discovered.instance_id)
            self.assertTrue(discovered.ready)

        try:
            with self.stdio_host(
                config_path, breakaway=True, expected_instance=lambda: expected_owner,
            ) as params:
                asyncio.run(asyncio.wait_for(scenario(), timeout=45))
            for path in logs:
                text = path.read_text(encoding="utf-8")
                self.assertNotIn(config.service_token, text)
                self.assertNotIn("isolated-contract-test", text)
                self.assertNotIn("Traceback (most recent call last)", text)
        except BaseException as error:
            for path in logs:
                text = path.read_text(encoding="utf-8", errors="replace")
                text = text.replace(config.service_token, "<redacted>")
                text = text.replace("isolated-contract-test", "<redacted>")
                error.add_note(f"{path.name}:\n{text[-6000:]}")
            raise
        finally:
            if os.name != "nt" and _owner_busy(config):
                from mempalace_tasks.launcher import stop
                info = connect(config, timeout=5)
                if expected_owner is not None:
                    self.assertEqual(expected_owner, info.instance_id)
                stop(config, expected_instance_id=info.instance_id, timeout=10)
            self.assertFalse(_owner_busy(config))

    def test_goal_discovery_inspection_and_service_replay_over_real_hub(self):
        from mempalace_tasks.client import TaskClientError

        self.start_hub()
        config_path = self.task_config()

        with self.task_service(config_path) as client:
            epoch = client.call_tool("mptask_health", {})["epoch_id"]

            def send(operation, actor="worker", **fields):
                return client.call_tool(f"mptask_{operation}", {
                    "actor": actor, "command_id": str(uuid4()),
                    "expected_epoch": epoch, **fields,
                })

            def task(task_id):
                return client.call_tool("mptask_get", {"task_id": task_id})["task"]

            def tokens(task_id):
                value = task(task_id)
                return {
                    "task_id": task_id, "expected_version": value["version"],
                    "attempt_id": value["attempt"]["id"],
                    "claim_generation": value["claim_generation"],
                }

            def start(task_id):
                send("claim", task_id=task_id, expected_version=task(task_id)["version"],
                     supervisor_id="supervisor")
                send("attempt_report", actor="supervisor", report_kind="started",
                     evidence={"references": ["fixture:prepared"], "prepared": True},
                     **tokens(task_id))

            created = send(
                "bootstrap", actor="coordinator", project="live-test",
                title="End-to-end goal", description="Exercise task discovery",
                acceptance="Both tasks verified and intake sealed",
                planning_task={
                    "title": "Plan and integrate", "description": "Discover a prerequisite",
                    "acceptance": "Validate prerequisite and integration",
                    "execution_class": "isolated", "execution_profile": "local",
                },
                goal_policy={"scope": "owned integration fixture", "max_tasks": 5},
            )
            goal_id, planner_id = created["goal_id"], created["planning_task_id"]
            start(planner_id)
            source = tokens(planner_id)
            expanded = send(
                "expand", goal_id=goal_id,
                expected_graph_revision=task(goal_id)["graph_revision"],
                source_task_id=planner_id,
                expected_version=source["expected_version"],
                attempt_id=source["attempt_id"],
                claim_generation=source["claim_generation"],
                tasks=[{
                    "intent_key": "prerequisite", "title": "Verify prerequisite",
                    "description": "Independent prerequisite", "acceptance": "Verified",
                    "execution_class": "isolated", "execution_profile": "local",
                }],
                edges=[
                    {"source": "prerequisite", "target": "$source", "edge_type": "blocks"},
                    {"source": "prerequisite", "target": "$source", "edge_type": "discovered_from"},
                ],
                source_disposition="yield",
                checkpoint={"sequence": 1, "reference": "fixture:checkpoint"},
                reason="Prerequisite must finish first",
            )
            prerequisite_id = expanded["admitted_task_ids"][0]
            ready = client.call_tool("mptask_ready", {"filters": {"goal_id": goal_id}})
            self.assertEqual([prerequisite_id], [item["id"] for item in ready["tasks"]])
            start(prerequisite_id)
            send("transition", target="closed", summary="Prerequisite verified",
                 evidence=["fixture:prerequisite-result"], **tokens(prerequisite_id))
            ready = client.call_tool("mptask_ready", {"filters": {"goal_id": goal_id}})
            deadline = time.monotonic() + 3
            while not ready["tasks"] and time.monotonic() < deadline:
                time.sleep(0.05)
                ready = client.call_tool("mptask_ready", {"filters": {"goal_id": goal_id}})
            self.assertEqual([planner_id], [item["id"] for item in ready["tasks"]])
            start(planner_id)
            self.assertEqual(2, task(planner_id)["claim_generation"])
            send("transition", target="closed", summary="Integration verified",
                 evidence=["fixture:integration-result"], **tokens(planner_id))
            goal = task(goal_id)
            send("goal_close", actor="coordinator", goal_id=goal_id,
                 expected_version=goal["version"], expected_graph_revision=goal["graph_revision"],
                 summary="Goal accepted", evidence=["fixture:goal-acceptance"])
            status = self.run_cli(config_path, "status", "--project", "live-test", "--json")
            self.assertEqual(0, status.returncode, status.stderr)
            inspected = json.loads(status.stdout)
            self.assertEqual("CURRENT", inspected["display"]["state"])
            self.assertEqual(3, inspected["data"]["summary"]["total"])
            self.assertEqual({"closed": 3}, inspected["data"]["summary"]["statuses"])

        self.stop_hub()
        self.start_hub()
        updated = json.loads(config_path.read_text(encoding="utf-8"))
        updated["hub_url"] = self.hub_url
        config_path.write_text(json.dumps(updated), encoding="utf-8")
        with self.task_service(config_path) as client:
            goal = client.call_tool("mptask_get", {"task_id": goal_id})["task"]
            self.assertEqual("closed", goal["status"])
            self.assertTrue(goal["sealed"])
            with self.assertRaises(TaskClientError) as rejected:
                client.call_tool("mptask_expand", {
                    "command_id": str(uuid4()), "actor": "coordinator",
                    "expected_epoch": client.call_tool("mptask_health", {})["epoch_id"],
                    "goal_id": goal_id, "expected_graph_revision": goal["graph_revision"],
                    "tasks": [], "source_disposition": "continue",
                })
            self.assertFalse(rejected.exception.ambiguous)
            self.assertEqual("invalid_transition", rejected.exception.code)

    def test_append_order_cursor_and_exact_body_survive_hub_restart(self):
        client = self.start_hub()
        profile = client.discover()
        self.assertIn(
            profile["profile"],
            ("mempalace-ordered-v1", "mempalace-ordered-writer-v1",
             "mempalace-legacy-append-order-v1"),
        )
        self.assertEqual([], list(client.replay_events()))
        first_payload = self.payload("first exact caf\u00e9\n")
        second_payload = self.payload("second")
        first = client.append_event(first_payload)
        second = client.append_event(second_payload)
        self.assertEqual(first_payload, json.loads(first["body"]))
        self.assertEqual(second_payload, json.loads(second["body"]))
        self.assertEqual(
            [first["id"], second["id"]],
            [event["id"] for event in client.replay_events()],
        )
        self.assertEqual(
            [second["id"]],
            [event["id"] for event in client.replay_events(first["id"])],
        )

        self.stop_hub()
        reopened = self.start_hub()
        reopened.discover()
        events = list(reopened.replay_events())
        self.assertEqual([first["id"], second["id"]], [event["id"] for event in events])
        self.assertEqual(first_payload, json.loads(events[0]["body"]))
        third = reopened.append_event(self.payload("after restart"))
        self.assertEqual(
            [third["id"]],
            [event["id"] for event in reopened.replay_events(second["id"])],
        )

    def test_real_negotiated_identity_and_explicit_order_contract(self):
        client = self.start_hub()
        descriptor = client.discover()
        properties = descriptor["tools"]["mempalace_event_list"]["inputSchema"]["properties"]
        payloads = [self.payload(label) for label in ("first", "second")]
        events = [client.append_event(payload) for payload in payloads]
        identities = [event["id"] for event in events]
        replayed = list(client.replay_events())
        self.assertEqual(identities, [event["id"] for event in replayed])
        self.assertEqual(payloads, [json.loads(event["body"]) for event in replayed])
        self.assertEqual([identities[1]],
                         [event["id"] for event in client.replay_events(identities[0])])
        if "writer" in properties:
            listed = client.call_tool("mempalace_event_list", {
                "stream": self.stream, "from_agent": "different-observer",
                "order": "asc", "limit": 10, "preview": False,
            })
            self.assertEqual(identities, [event["id"] for event in listed["events"]])
            filtered = client.call_tool("mempalace_event_list", {
                "stream": self.stream, "writer": "different-observer",
                "order": "asc", "limit": 10, "preview": False,
            })
            self.assertEqual([], filtered["events"])
        if "order" in properties:
            descending = client.call_tool("mempalace_event_list", {
                "stream": self.stream, "order": "desc", "limit": 10, "preview": False,
            })
            self.assertEqual(list(reversed(identities)),
                             [event["id"] for event in descending["events"]])


if __name__ == "__main__":
    unittest.main()
