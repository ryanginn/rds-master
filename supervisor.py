"""
    RDS Master - the supervisor: keeps the encoder on air.

    Copyright (C) 2026 Rían Mac Guinneál (FMDX.ie)

    This program is free software: you can redistribute it and/or modify
    it under the terms of the GNU General Public License as published by
    the Free Software Foundation, either version 3 of the License, or
    (at your option) any later version.

    This program is distributed in the hope that it will be useful,
    but WITHOUT ANY WARRANTY; without even the implied warranty of
    MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
    GNU General Public License for more details.

    You should have received a copy of the GNU General Public License
    along with this program.  If not, see <https://www.gnu.org/licenses/>.


An encoder in a rack has nobody watching it. If it stops - a crash in the
audio driver, a soundcard unplugged at the wrong moment, anything - it has to
come back on its own, and the people responsible have to be able to find out
afterwards that it happened and why.

This is a small program that runs the encoder as a child process and:

* starts it again whenever it exits, with a short back-off so a broken
  configuration does not spin;
* asks it every few seconds whether it is still answering, and if it has
  stopped answering for a minute - hung rather than dead, which looks the
  same from outside - ends it and starts it again;
* writes every unexpected stop to the audit log the web interface shows,
  with the exit code and how long it had been up;
* on Windows, puts the encoder in a job object, so ending the supervisor
  ends the encoder with it and never leaves an orphan holding the port.

It deliberately does almost nothing else, and imports nothing heavy: the part
that keeps things running must be the part least likely to stop.
"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
import time
import urllib.request

# Back-off between restarts, in seconds. It resets once the encoder has stayed
# up for STABLE_AFTER, so one crash a week always restarts within seconds.
BACKOFF = (2, 5, 10, 20, 30)
STABLE_AFTER = 300.0

# Hang detection. The first check waits for a cold start - a built
# application unpacks itself and loads numpy before it can answer. After that,
# FAILURES_TO_RESTART checks in a row without an answer is a minute of silence.
STARTUP_GRACE = 120.0
CHECK_EVERY = 15.0
# Kept short on purpose: on Windows a probe of a closed loopback port does not
# fail at once, it waits out the whole timeout.
CHECK_TIMEOUT = 5.0
FAILURES_TO_RESTART = 4

LOG_LIMIT = 2 * 1024 * 1024          # each log is rotated past this size

PID_NAME = "supervisor.pid"
LOCK_NAME = "supervisor.lock"


# ---------------------------------------------------------------------------
# Where things are
# ---------------------------------------------------------------------------

def running_built() -> bool:
    return getattr(sys, "frozen", False)


def default_data_directory() -> str:
    try:
        import instances
        return instances.default_data_directory()
    except Exception:
        return os.environ.get("RDS_DATA_DIR") or os.path.dirname(os.path.abspath(__file__))


def encoder_command(data_dir: str) -> list:
    """How to start the encoder itself for this data directory."""
    if running_built():
        here = os.path.dirname(os.path.abspath(sys.executable))
        name = "rds-master.exe" if sys.platform == "win32" else "rds-master"
        return [os.path.join(here, name), "--data-dir", data_dir]
    here = os.path.dirname(os.path.abspath(__file__))
    return [sys.executable, os.path.join(here, "app.py"), "--data-dir", data_dir]


def read_port(data_dir: str):
    """The port and address the encoder answers on, from its configuration."""
    try:
        with open(os.path.join(data_dir, "datasets.json"), encoding="utf-8") as fh:
            data = json.load(fh)
        port = int(data.get("http_port", 5000) or 5000)
        host = str(data.get("http_host", "0.0.0.0") or "0.0.0.0")
    except (OSError, ValueError, TypeError):
        return "127.0.0.1", 5000
    if host in ("0.0.0.0", "::", ""):
        host = "127.0.0.1"
    return host, port


def answering(data_dir: str, timeout: float = CHECK_TIMEOUT) -> bool:
    """Whether an encoder is answering for this data directory."""
    host, port = read_port(data_dir)
    try:
        with urllib.request.urlopen(f"http://{host}:{port}/healthz",
                                    timeout=timeout) as response:
            return response.status == 200
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Logs
# ---------------------------------------------------------------------------

def _rotate(path: str) -> None:
    try:
        if os.path.getsize(path) > LOG_LIMIT:
            os.replace(path, path + ".1")
    except OSError:
        pass


class Log:
    """supervisor.log, plus the audit trail for anything an operator should see."""

    def __init__(self, data_dir: str):
        self.path = os.path.join(data_dir, "supervisor.log")
        self.audit = None
        try:
            import audit
            audit.configure(data_dir)
            self.audit = audit
        except Exception:
            pass

    def __call__(self, text: str, audit_action: str = "") -> None:
        line = f"{time.strftime('%Y-%m-%d %H:%M:%S')}  {text}"
        try:
            _rotate(self.path)
            with open(self.path, "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        except OSError:
            pass
        if not running_built() or sys.stdout is not None:
            try:
                print("[Supervisor] " + text, flush=True)
            except Exception:
                pass
        if audit_action and self.audit is not None:
            try:
                self.audit.record("system", audit_action, detail=text, user="supervisor")
            except Exception:
                pass


# ---------------------------------------------------------------------------
# One supervisor per data directory
# ---------------------------------------------------------------------------

class SingleInstance:
    """Held for the supervisor's whole life; the OS frees it if we die.

    Two supervisors for the same encoder would start two encoders fighting for
    one port. The logon task, the tray and a person can all try to start one,
    so this is checked with a real lock rather than a pid file that a crash
    would leave behind.
    """

    def __init__(self, data_dir: str):
        self.path = os.path.join(data_dir, LOCK_NAME)
        self.handle = None

    def acquire(self) -> bool:
        try:
            self.handle = open(self.path, "a+")
        except OSError:
            return False
        try:
            if sys.platform == "win32":
                import msvcrt
                self.handle.seek(0)
                msvcrt.locking(self.handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError:
            self.handle.close()
            self.handle = None
            return False

    def release(self) -> None:
        if self.handle is None:
            return
        try:
            if sys.platform == "win32":
                import msvcrt
                self.handle.seek(0)
                msvcrt.locking(self.handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.handle.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        self.handle.close()
        self.handle = None


# ---------------------------------------------------------------------------
# Windows: the encoder dies with the supervisor
# ---------------------------------------------------------------------------

class KillOnCloseJob:
    """A Windows job object that ends every process in it when we end.

    Without it, stopping the supervisor with Task Manager or taskkill leaves the
    encoder running on its own - still holding the port, so the next
    supervisor's encoder cannot start. Elsewhere this does nothing: systemd and
    launchd already stop the whole group.
    """

    def __init__(self):
        self.handle = None
        if sys.platform != "win32":
            return
        try:
            import ctypes
            from ctypes import wintypes

            kernel = ctypes.WinDLL("kernel32", use_last_error=True)

            class BASIC(ctypes.Structure):
                _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64),
                            ("PerJobUserTimeLimit", ctypes.c_int64),
                            ("LimitFlags", wintypes.DWORD),
                            ("MinimumWorkingSetSize", ctypes.c_size_t),
                            ("MaximumWorkingSetSize", ctypes.c_size_t),
                            ("ActiveProcessLimit", wintypes.DWORD),
                            ("Affinity", ctypes.c_size_t),
                            ("PriorityClass", wintypes.DWORD),
                            ("SchedulingClass", wintypes.DWORD)]

            class IO(ctypes.Structure):
                _fields_ = [(n, ctypes.c_uint64) for n in (
                    "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
                    "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]

            class EXTENDED(ctypes.Structure):
                _fields_ = [("BasicLimitInformation", BASIC),
                            ("IoInfo", IO),
                            ("ProcessMemoryLimit", ctypes.c_size_t),
                            ("JobMemoryLimit", ctypes.c_size_t),
                            ("PeakProcessMemoryUsed", ctypes.c_size_t),
                            ("PeakJobMemoryUsed", ctypes.c_size_t)]

            kernel.CreateJobObjectW.restype = wintypes.HANDLE
            job = kernel.CreateJobObjectW(None, None)
            if not job:
                return
            info = EXTENDED()
            info.BasicLimitInformation.LimitFlags = 0x2000   # KILL_ON_JOB_CLOSE
            ok = kernel.SetInformationJobObject(
                wintypes.HANDLE(job), 9, ctypes.byref(info), ctypes.sizeof(info))
            if not ok:
                kernel.CloseHandle(wintypes.HANDLE(job))
                return
            self.handle = job
            self._kernel = kernel
        except Exception:
            self.handle = None

    def add(self, process: subprocess.Popen) -> bool:
        if not self.handle:
            return False
        try:
            from ctypes import wintypes
            return bool(self._kernel.AssignProcessToJobObject(
                wintypes.HANDLE(self.handle), wintypes.HANDLE(int(process._handle))))
        except Exception:
            return False


# ---------------------------------------------------------------------------
# The supervisor
# ---------------------------------------------------------------------------

class Supervisor:
    """Run one encoder and keep it running until stop() is called."""

    def __init__(self, data_dir: str, command=None, log=None):
        self.data_dir = data_dir
        self.command = command or encoder_command(data_dir)
        self.log = log or Log(data_dir)
        self.child = None
        self.job = KillOnCloseJob()
        self._stop = threading.Event()
        self._killed_for = ""          # why we ended the child ourselves
        self.restarts = 0

    # -- the child ---------------------------------------------------------
    def _start_child(self) -> None:
        environment = dict(os.environ)
        environment["RDS_DATA_DIR"] = self.data_dir
        # The encoder's own restart button just exits under a supervisor: we
        # bring it back, which is cleaner than it starting its own replacement.
        environment["RDS_MANAGED"] = "1"
        log_path = os.path.join(self.data_dir, "encoder.log")
        _rotate(log_path)
        output = open(log_path, "a", encoding="utf-8", errors="replace")
        output.write(f"\n===== started {time.strftime('%Y-%m-%d %H:%M:%S')} =====\n")
        output.flush()
        options = {}
        if sys.platform == "win32":
            options["creationflags"] = 0x08000000          # CREATE_NO_WINDOW
        else:
            options["start_new_session"] = False
        try:
            self.child = subprocess.Popen(
                self.command, env=environment, cwd=os.path.dirname(self.command[0]) or None,
                stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT,
                **options)
        finally:
            output.close()
        self.job.add(self.child)
        self.started_at = time.time()
        self._killed_for = ""

    def _end_child(self, why: str = "") -> None:
        child = self.child
        if child is None or child.poll() is not None:
            return
        self._killed_for = why
        try:
            if sys.platform == "win32":
                child.kill()
            else:
                child.terminate()
                try:
                    child.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    child.kill()
        except Exception:
            pass

    # -- the watchdog ------------------------------------------------------
    def _watch(self, child) -> None:
        """Ask the encoder whether it is answering; end it if it has stopped."""
        if self._stop.wait(STARTUP_GRACE):
            return
        misses = 0
        while not self._stop.is_set() and child.poll() is None:
            if answering(self.data_dir, timeout=CHECK_TIMEOUT):
                misses = 0
            else:
                misses += 1
                if misses >= FAILURES_TO_RESTART:
                    self._end_child(f"it stopped answering for "
                                    f"{int(misses * CHECK_EVERY)} s")
                    return
            if self._stop.wait(CHECK_EVERY):
                return

    # -- the loop ----------------------------------------------------------
    def run(self) -> int:
        lock = SingleInstance(self.data_dir)
        if not lock.acquire():
            self.log(f"another supervisor is already running for {self.data_dir}; "
                     "leaving it to it")
            return 0
        pid_path = os.path.join(self.data_dir, PID_NAME)
        try:
            with open(pid_path, "w", encoding="utf-8") as fh:
                fh.write(str(os.getpid()))
        except OSError:
            pass
        self.log(f"supervising the encoder for {self.data_dir}")
        backoff = 0
        try:
            while not self._stop.is_set():
                # Something already answering on this port - an encoder started
                # by hand, say - would make ours fail to bind and spin. Wait
                # for it to go instead of fighting it.
                if self.child is None and answering(self.data_dir, timeout=1.5):
                    self.log("an encoder is already answering on this port; "
                             "waiting for it to stop before starting one")
                    while not self._stop.is_set() and answering(self.data_dir, 1.5):
                        self._stop.wait(5.0)
                    continue
                try:
                    self._start_child()
                except Exception as exc:
                    self.log(f"could not start the encoder: {exc}", "encoder failed to start")
                    self._stop.wait(BACKOFF[min(backoff, len(BACKOFF) - 1)])
                    backoff += 1
                    continue
                child = self.child
                threading.Thread(target=self._watch, args=(child,), daemon=True).start()
                # Never a bare child.wait(): a stop() that lands just before the
                # child existed would leave this waiting on it forever, with
                # nobody left to end it. Keep listening for stop instead.
                code = child.poll()
                while code is None:
                    if self._stop.wait(0.5):
                        self._end_child()
                    code = child.poll()
                up = time.time() - self.started_at
                self.child = None
                if self._stop.is_set():
                    break
                deliberate = code == 0 and not self._killed_for
                if up >= STABLE_AFTER or deliberate:
                    backoff = 0
                delay = BACKOFF[min(backoff, len(BACKOFF) - 1)]
                if not deliberate:
                    # Only a failure grows the back-off: somebody who clicks
                    # Restart should not wait longer each time they do.
                    backoff += 1
                self.restarts += 1
                if self._killed_for:
                    reason = f"was ended by the supervisor because {self._killed_for}"
                elif deliberate:
                    reason = "exited cleanly (a restart from the web interface)"
                else:
                    reason = f"stopped unexpectedly with exit code {code}"
                self.log(f"the encoder {reason} after {int(up)} s up; "
                         f"starting it again in {delay} s",
                         "" if deliberate else "encoder restarted")
                self._stop.wait(delay)
        finally:
            self._end_child()
            try:
                os.remove(pid_path)
            except OSError:
                pass
            lock.release()
            self.log("supervisor stopped")
        return 0

    def stop(self) -> None:
        self._stop.set()
        self._end_child()


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    data_dir = None
    for index, item in enumerate(argv):
        if item == "--data-dir" and index + 1 < len(argv):
            data_dir = argv[index + 1]
        elif item.startswith("--data-dir="):
            data_dir = item.split("=", 1)[1]
    data_dir = data_dir or default_data_directory()
    os.makedirs(data_dir, exist_ok=True)
    supervisor = Supervisor(data_dir)
    for name in ("SIGTERM", "SIGINT", "SIGBREAK"):
        if hasattr(signal, name):
            try:
                signal.signal(getattr(signal, name), lambda *_: supervisor.stop())
            except (OSError, ValueError):
                pass
    return supervisor.run()


if __name__ == "__main__":
    sys.exit(main())
