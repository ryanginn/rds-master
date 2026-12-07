"""RDS Master as a Windows service.

Read this before using it: a Windows service runs in session 0, where the
per-session audio engine does not exist. MME, DirectSound and WASAPI all go
through that engine, so a service cannot open them. **Kernel streaming
(WDM-KS) and ASIO do work**, because they talk to the driver underneath, which
is how StereoTool and BreakawayOne run as services.

So: pick the WDM-KS or ASIO version of your output device in the Audio tab
before installing this, or use session mode instead, which runs the encoder in
your own logon where every host API works.

What the service does is run the supervisor, which runs rds-master.exe as a
child process, starts it again whenever it stops, and ends and restarts it if
it stops answering. The encoder used to run inside this process on a thread,
and when that thread died the service carried on reporting itself RUNNING with
nothing behind it - so Windows never restarted it. Now, if the supervisor
itself ever fails, the service process exits, and the recovery actions the
installer sets make Windows start it again.

Needs pywin32.
"""
from __future__ import annotations

import os
import sys
import threading

import servicemanager
import win32event
import win32service
import win32serviceutil

PROGRAM_DIR = os.path.dirname(os.path.abspath(sys.executable))
DATA_DIR = os.path.join(os.environ.get("PROGRAMDATA", r"C:\ProgramData"),
                        "RDS Master")


class RDSMasterService(win32serviceutil.ServiceFramework):
    _svc_name_ = "RDSMaster"
    _svc_display_name_ = "RDS Master encoder"
    _svc_description_ = ("Generates the RDS subcarrier and serves the web "
                         "interface, and restarts the encoder if it stops. "
                         "Needs a WDM-KS or ASIO output device: a service "
                         "cannot open an MME or WASAPI one.")

    def __init__(self, args):
        super().__init__(args)
        self.stop_event = win32event.CreateEvent(None, 0, 0, None)
        self.supervisor = None
        self.stopping = False
        os.environ.setdefault("RDS_DATA_DIR", DATA_DIR)

    def SvcStop(self):
        self.stopping = True
        self.ReportServiceStatus(win32service.SERVICE_STOP_PENDING)
        if self.supervisor is not None:
            self.supervisor.stop()
        win32event.SetEvent(self.stop_event)

    def SvcDoRun(self):
        servicemanager.LogMsg(servicemanager.EVENTLOG_INFORMATION_TYPE,
                              servicemanager.PYS_SERVICE_STARTED,
                              (self._svc_name_, ''))
        try:
            os.makedirs(DATA_DIR, exist_ok=True)
        except OSError:
            pass
        worker = threading.Thread(target=self._supervise, daemon=True)
        worker.start()
        win32event.WaitForSingleObject(self.stop_event, win32event.INFINITE)

    def _supervise(self):
        try:
            sys.path.insert(0, PROGRAM_DIR)
            import supervisor

            command = [os.path.join(PROGRAM_DIR, "rds-master.exe"),
                       "--data-dir", DATA_DIR]
            self.supervisor = supervisor.Supervisor(DATA_DIR, command=command)
            self.supervisor.run()
        except Exception as exc:                       # noqa: BLE001
            servicemanager.LogErrorMsg(f"RDS Master supervisor failed: {exc}")
        if not self.stopping:
            # Not asked to stop, yet the supervisor is gone. Exit with an
            # error so the recovery actions restart the service; reporting
            # RUNNING with nothing behind it is what this used to do.
            servicemanager.LogErrorMsg("RDS Master supervisor ended on its own; "
                                       "exiting so Windows restarts the service")
            os._exit(1)


if __name__ == "__main__":
    if len(sys.argv) == 1:
        servicemanager.Initialize()
        servicemanager.PrepareToHostSingle(RDSMasterService)
        servicemanager.StartServiceCtrlDispatcher()
    else:
        win32serviceutil.HandleCommandLine(RDSMasterService)
