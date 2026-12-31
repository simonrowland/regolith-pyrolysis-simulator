"""Exercise the runner over real pipes with no engine installed."""

from concurrent.futures import ThreadPoolExecutor
import fcntl
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from openvapour.runner import process
from openvapour.runner.process import ProtocolError, Runner

IDENTITY = dict(engine_version="demo", datafile_fingerprint="abc")
DEMO = """
import os
from openvapour.runner.process import serve, ready

def bootstrap():
    print("engine import", flush=True)
    os.write(1, b"native import\\n")
    assert os.path.sameopenfile(0, os.open(os.devnull, os.O_RDONLY))
    def solve(request):
        print("engine call", flush=True)
        os.write(1, b"native call\\n")
        if "noise" in request:
            os.write(2, b"x" * 2_000_000 + b"last diagnostic")
        return request
    return ready("demo", "abc"), solve

serve(bootstrap)
"""
READY = """
import os, sys, signal, time
print('{"protocol_version":2,"engine_version":"demo","datafile_fingerprint":"abc"}', flush=True)
"""
READ = "sys.stdin.buffer.readline()\n"
HANG = "time.sleep(60)\n"


@pytest.fixture
def launch():
    runners = []

    def start(source=DEMO, *args, **options):
        runner = Runner([sys.executable, "-E", "-S", "-c", source, *args],
                        **(IDENTITY | options))
        runners.append(runner)
        return runner

    yield start
    for runner in runners:
        runner.close()


def test_warm_large_messages(launch):
    first = launch()
    payload = {"table": "x" * 1_000_000, "noise": 1}
    assert first.call(payload) == payload
    assert first.call({"k": 3}) == {"k": 3}
    first.close()
    assert len(first._stderr) <= 65536
    assert b"last diagnostic" in first._stderr


def test_package_alone(tmp_path):
    shutil.copytree(Path(__file__).parents[1] / "openvapour", tmp_path / "openvapour")
    script = f"""
import importlib.util, sys
assert importlib.util.find_spec("simulator") is None
from openvapour.runner.process import Runner
runner = Runner([sys.executable, "-E", "-S", "-c", {DEMO!r}], **{IDENTITY!r})
try:
    assert runner.call({{"k": 1}}) == {{"k": 1}}
finally:
    runner.close()
"""
    subprocess.run([sys.executable, "-E", "-S", "-c", script], cwd=tmp_path,
                   check=True, timeout=30)


@pytest.mark.parametrize("source", [
    READY.replace(":2", ":1"), READY.replace("demo", "other"), READY.replace("abc", "xyz"),
])
def test_reject_wrong_ready(launch, source):
    with pytest.raises(ProtocolError):
        launch(source)


@pytest.mark.parametrize("line", [
    b'{"id":2,"reply":{}}\n', b'{"id":1,"request":{}}\n', b"junk\n", b"x" * 8192,
])
def test_discard_bad_reply(launch, line):
    runner = launch(READY + READ + f"os.write(1, {line!r})\n" + HANG, max_line_bytes=8192)
    with pytest.raises(ProtocolError):
        runner.call({})
    assert runner._process.returncode is not None
    with pytest.raises(EOFError):
        runner.call({})


def expire_when_blocked(monkeypatch, marker):
    # Advance only once the peer confirmed its state AND the pipe is blocked.
    class Selector(process.selectors.DefaultSelector):
        def select(self, timeout=None):
            events = super().select(timeout)
            if not events and marker.exists():
                monkeypatch.setattr(process, "time", SimpleNamespace(
                    monotonic=lambda: time.monotonic() + 120,
                ))
            return events

    monkeypatch.setattr(process.selectors, "DefaultSelector", Selector)


MARK = "open(sys.argv[1], 'w').close()\n"


def test_startup_hang(launch, monkeypatch, tmp_path):
    marker = tmp_path / "starting"
    expire_when_blocked(monkeypatch, marker)
    with pytest.raises(TimeoutError):
        launch("import sys, time\n" + MARK + HANG, marker, startup_timeout_s=15)
    assert marker.exists()


@pytest.mark.parametrize("before_hang", ["", READ, READ + "os.write(1, b'{}')\n"])
def test_deadline_through_last_byte(launch, before_hang, monkeypatch, tmp_path):
    marker = tmp_path / "blocked"
    runner = launch(READY + "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
                    + before_hang + MARK + HANG, marker, call_timeout_s=15)
    expire_when_blocked(monkeypatch, marker)
    with pytest.raises(TimeoutError):
        runner.call({"data": "a" * 2_000_000})
    assert marker.exists()
    assert runner._process.returncode is not None


def test_caller_budget(launch):
    with pytest.raises(TimeoutError):
        launch(deadline=time.monotonic() - 1)
    runner = launch()
    with pytest.raises(TimeoutError):
        runner.call({}, deadline=time.monotonic() - 1)


def test_close_during_call(launch, tmp_path):
    entered = tmp_path / "entered"
    runner = launch(READY + READ + MARK + HANG, entered)
    errors = []

    def call():
        try:
            runner.call({})
        except Exception as exc:
            errors.append(exc)

    thread = threading.Thread(target=call)
    thread.start()
    try:
        until = time.monotonic() + 10
        while not entered.exists():
            assert time.monotonic() < until
            time.sleep(0.02)
        with pytest.raises(RuntimeError, match="busy"):
            runner.call({})
    finally:
        runner.close()
        thread.join(timeout=10)
    assert not thread.is_alive()
    assert len(errors) == 1 and isinstance(errors[0], EOFError)
    assert runner._process.returncode is not None


def test_leader_dies_with_pipe_holding_descendant(launch, tmp_path, monkeypatch):
    # An inherited file lock proves that the grandchild stopped even on
    # machines whose init leaves orphan zombies in the process table.
    path = tmp_path / "lock"
    marker = tmp_path / "orphaned"
    runner = launch(READY + READ + """
import fcntl, subprocess
lock = open(sys.argv[1], "w")
fcntl.flock(lock, fcntl.LOCK_EX)
child = '''
import os, sys, time
while os.getppid() == int(sys.argv[1]):
    time.sleep(0.01)
open(sys.argv[2], "w").close()
time.sleep(60)
'''
subprocess.Popen([sys.executable, "-c", child, str(os.getpid()), sys.argv[2]],
                 pass_fds=(lock.fileno(),))
os._exit(7)
""", path, marker, call_timeout_s=15)
    expire_when_blocked(monkeypatch, marker)
    with pytest.raises(TimeoutError):
        runner.call({})
    assert marker.exists() and runner._process.returncode == 7
    with path.open() as lock:
        until = time.monotonic() + 10
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                assert time.monotonic() < until
                time.sleep(0.02)


def test_death_before_ready(launch):
    with pytest.raises(EOFError):
        launch("import os; os._exit(7)")


def test_death_between_calls(launch):
    runner = launch(READY + READ + """print('{"id":1,"reply":{}}', flush=True)""")
    assert runner.call({}) == {}
    runner._process.wait(timeout=10)
    with pytest.raises((EOFError, BrokenPipeError)):
        runner.call({})


def test_death_mid_reply(launch):
    runner = launch(READY + READ + "os.write(1, b'{'); os._exit(7)")
    with pytest.raises(EOFError):
        runner.call({})


def test_simultaneous_calls(launch, tmp_path):
    # Neither peer replies until both requests have crossed their pipes.
    source = READY + READ + MARK + """
while not os.path.exists(sys.argv[2]):
    time.sleep(0.01)
print('{"id":1,"reply":{}}', flush=True)
"""
    a, b = tmp_path / "a", tmp_path / "b"
    runners = [launch(source, a, b), launch(source, b, a)]
    with ThreadPoolExecutor(2) as executor:
        calls = [executor.submit(r.call, {}) for r in runners]
        try:
            assert [call.result(timeout=15) for call in calls] == [{}, {}]
        finally:
            for runner in runners:
                runner.close()


def test_exec_inherits_neither_channel(launch):
    check = """
import os, sys
assert os.path.sameopenfile(0, os.open(os.devnull, os.O_RDONLY))
for fd in os.listdir('/dev/fd'):
    try:
        info = os.fstat(int(fd))
    except OSError:
        continue
    assert str(info.st_ino) not in sys.argv[1:]
"""
    source = f"""
import os, subprocess, sys
from openvapour.runner.process import serve, ready
pipes = [str(os.fstat(fd).st_ino) for fd in (0, 1)]
def handler(request):
    subprocess.run([sys.executable, "-c", {check!r}, *pipes], close_fds=False, check=True)
    return request
serve(lambda: (ready("demo", "abc"), handler))
"""
    assert launch(source).call({"full": False}) == {"full": False}


def test_signal_before_interrupted_reap_and_never_again(launch, monkeypatch):
    runner = launch()
    seen = []
    killpg = os.killpg

    def record(pid, sig):
        seen.append((pid, runner._process.returncode))
        killpg(pid, sig)

    def interrupted_wait(timeout):
        # Simulate waitpid returning just before Popen caches returncode.
        os.waitpid(runner._process.pid, 0)
        raise KeyboardInterrupt

    monkeypatch.setattr(os, "killpg", record)
    with monkeypatch.context() as patch:
        patch.setattr(runner._process, "wait", interrupted_wait)
        with pytest.raises(KeyboardInterrupt):
            runner.close()
    assert runner.close()
    assert seen == [(runner._process.pid, None)]


def test_close_after_external_wait_does_not_signal_cached_pid(launch, monkeypatch):
    runner = launch(READY)
    runner._process.wait(timeout=10)
    monkeypatch.setattr(os, "killpg", lambda *_: pytest.fail("stale group"))
    assert runner.close()


def test_interrupted_close_resumes(launch, monkeypatch):
    runner = launch(READY + HANG)

    def interrupt(*args):
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(os, "killpg", interrupt)
        with pytest.raises(KeyboardInterrupt):
            runner.close()
    assert runner.close()
    assert runner._process.returncode is not None


def test_exit_hook_reaps_forgotten_runner():
    script = f"""
import sys
from openvapour.runner.process import Runner
for _ in range(4):
    runner = Runner([sys.executable, "-c", {READY + HANG!r}], **{IDENTITY!r})
    print(runner._process.pid)
"""
    pids = subprocess.check_output([sys.executable, "-E", "-S", "-c", script], timeout=15)
    assert len(pids.split()) == 4
    for pid in pids.split():
        with pytest.raises(ProcessLookupError):
            os.kill(int(pid), 0)


def test_zombie_group_permission_error(launch, monkeypatch):
    runner = launch(READY)

    def zombie_group(pid, sig):
        assert runner._process.returncode is None
        runner._process.wait(timeout=10)
        raise PermissionError

    monkeypatch.setattr(os, "killpg", zombie_group)
    assert runner.close()


def test_exit_signals_every_group_before_waiting(launch, monkeypatch):
    runners = [launch(READY + HANG) for _ in range(3)]
    signals = []
    killpg = os.killpg
    wait = subprocess.Popen.wait

    def record(pid, sig):
        signals.append(pid)
        killpg(pid, sig)

    def reap(child, timeout):
        assert set(signals) == {runner._process.pid for runner in runners}
        return wait(child, timeout=timeout)

    monkeypatch.setattr(os, "killpg", record)
    monkeypatch.setattr(subprocess.Popen, "wait", reap)
    process._close_all()
    assert all(runner._process.returncode is not None for runner in runners)


def test_cleanup_lock_uses_remaining_budget(launch):
    runner = launch()
    with ThreadPoolExecutor(1) as executor, runner._state:
        assert not executor.submit(runner._close, time.monotonic()).result(timeout=10)
    assert runner.close()


def test_minimum_runner_limit(launch):
    with pytest.raises(ValueError, match="8192"):
        launch(max_line_bytes=8191)
    with pytest.raises(ValueError, match="8192"):
        process.serve(None, max_line_bytes=8191)
