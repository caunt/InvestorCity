"""The VM, from inside the dockur container:
  Monitor  QEMU's monitor socket: screenshots of the VM's screen (no CPU inside Windows)
  Guest    SSH into Windows with dockur's USERNAME / PASSWORD (OpenSSH is installed by the OEM setup)
  Agent    the desktop agent (agent.ps1) in the logged-in session: window, input, Roblox's process, log and settings.
           Installed and updated over SSH, reached through an SSH tunnel to its port on the VM's 127.0.0.1.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import socket
import threading
import time
from importlib import resources
from pathlib import Path
from typing import Any

import paramiko
from PIL import Image

from . import __version__
from .errors import AgentError, AgentUnavailable, WatchdogError

log = logging.getLogger("investorcity")


class Monitor:
    """QEMU's human monitor (HMP) on the unix socket dockur starts it with."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()

    def _command(self, cmd: str, timeout: float = 15) -> str:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(timeout)
            s.connect(str(self.path))
            buf = b""
            while not buf.endswith(b"(qemu) "):   # the banner, then the prompt
                chunk = s.recv(4096)
                if not chunk:
                    break
                buf += chunk
            s.sendall(cmd.encode() + b"\n")
            out = b""
            while not out.endswith(b"(qemu) "):
                chunk = s.recv(4096)
                if not chunk:
                    break
                out += chunk
        return out.decode(errors="replace")

    def screendump(self) -> Image.Image:
        """The VM's whole screen as QEMU shows it."""
        with self._lock:
            path = self.path.parent / f"investorcity-shot-{os.getpid()}.png"   # tmpfs, gone right after
            path.unlink(missing_ok=True)
            out = self._command(f"screendump {path} -f png")
            deadline = time.monotonic() + 5
            size = -1
            while time.monotonic() < deadline:   # written asynchronously by some display devices
                if path.exists() and path.stat().st_size == size and size > 0:
                    break
                size = path.stat().st_size if path.exists() else -1
                time.sleep(0.05)
            try:
                with Image.open(path) as img:
                    return img.convert("RGB")
            except OSError as e:
                raise WatchdogError(f"screendump failed: {out.strip() or e}") from e
            finally:
                path.unlink(missing_ok=True)


class Guest:
    """SSH into the Windows VM."""

    def __init__(self, host: str, user: str, password: str) -> None:
        self.host, self.user, self.password = host, user, password
        self._client: paramiko.SSHClient | None = None
        self._lock = threading.RLock()

    def _ssh(self) -> paramiko.SSHClient:
        with self._lock:
            t = self._client.get_transport() if self._client else None
            if t is None or not t.is_active():
                c = paramiko.SSHClient()
                c.set_missing_host_key_policy(paramiko.AutoAddPolicy())   # the VM's private network; nothing saved
                try:
                    c.connect(self.host, username=self.user, password=self.password, timeout=10, banner_timeout=20,
                              auth_timeout=20, look_for_keys=False, allow_agent=False)
                except (OSError, paramiko.SSHException) as e:
                    raise AgentUnavailable(f"SSH to {self.host} failed: {e}") from e
                c.get_transport().set_keepalive(30)
                self._client = c
            return self._client

    def run(self, script: str, timeout: float = 120) -> str:
        """Runs a PowerShell script in Windows (outside the desktop session) and returns its output."""
        encoded = base64.b64encode(script.encode("utf-16-le")).decode()
        cmd = f"powershell -NoProfile -NonInteractive -ExecutionPolicy Bypass -EncodedCommand {encoded}"
        _, stdout, stderr = self._ssh().exec_command(cmd, timeout=timeout)
        out = stdout.read().decode("utf-8", "replace")
        code = stdout.channel.recv_exit_status()
        if code != 0:
            raise WatchdogError(f"PowerShell in the VM failed ({code}): {stderr.read().decode('utf-8', 'replace').strip()[:500]}")
        return out

    def put(self, data: bytes, remote: str) -> None:
        with self._ssh().open_sftp() as sftp, sftp.open(remote, "wb") as f:
            f.write(data)

    def tunnel(self, port: int, timeout: float = 10) -> paramiko.Channel:
        try:
            return self._ssh().get_transport().open_channel("direct-tcpip", ("127.0.0.1", port), ("127.0.0.1", 0), timeout=timeout)
        except (OSError, paramiko.SSHException) as e:
            raise AgentUnavailable(f"agent port {port} not reachable: {e}") from e

    def close(self) -> None:
        with self._lock:
            if self._client:
                self._client.close()
                self._client = None


AGENT_TASK = "InvestorCity Agent"
AGENT_DIR = r"C:\ProgramData\InvestorCity"
AGENT_SCRIPT = AGENT_DIR + r"\agent.ps1"

# Registers the agent as a logon task in the desktop session and (re)starts it. Also retires the old PowerShell watchdog
# ("Roblox Watchdog" task): two watchdogs must never drive the same game.
_INSTALL = r"""
$ErrorActionPreference = 'Stop'
$user = "$env:USERDOMAIN\$env:USERNAME"
$old = Get-ScheduledTask -TaskName 'Roblox Watchdog' -ErrorAction SilentlyContinue
if ($old -and $old.State -ne 'Disabled') { $old | Disable-ScheduledTask | Out-Null; 'retired the old Roblox Watchdog task' }
Get-CimInstance Win32_Process -Filter "Name='powershell.exe'" | Where-Object { $_.CommandLine -match 'RobloxWatchdog\.ps1' -or $_.CommandLine -match 'InvestorCity\\agent\.ps1' } |
    ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
$a = New-ScheduledTaskAction -Execute "$env:SystemRoot\System32\conhost.exe" -Argument '--headless powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "__SCRIPT__" -Port __PORT__'
$t = New-ScheduledTaskTrigger -AtLogOn -User $user
$p = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Highest
$s = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1)
Register-ScheduledTask -TaskName '__TASK__' -Action $a -Trigger $t -Principal $p -Settings $s -Force | Out-Null
Start-ScheduledTask -TaskName '__TASK__'
"""


def _agent_source(port: int) -> tuple[str, str]:
    text = resources.files("investorcity").joinpath("agent.ps1").read_text(encoding="utf-8")
    version = f"{__version__}-{hashlib.sha256(text.encode()).hexdigest()[:12]}"
    return text.replace("__VERSION__", version).replace("param([int]$Port = 47001)", f"param([int]$Port = {port})"), version


class Agent:
    def __init__(self, guest: Guest, port: int) -> None:
        self.guest, self.port = guest, port
        self.script, self.version = _agent_source(port)
        self._lock = threading.Lock()

    def request(self, cmd: str, timeout: float = 30, **args: Any) -> dict[str, Any]:
        with self._lock:
            chan = self.guest.tunnel(self.port)
            try:
                chan.settimeout(timeout)
                chan.sendall((json.dumps({"cmd": cmd, **args}) + "\n").encode())
                data = b""
                while not data.endswith(b"\n"):
                    chunk = chan.recv(65536)
                    if not chunk:
                        break
                    data += chunk
            except (OSError, paramiko.SSHException) as e:
                raise AgentUnavailable(f"agent did not answer '{cmd}': {e}") from e
            finally:
                chan.close()
        if not data:
            raise AgentUnavailable(f"agent closed the connection on '{cmd}'")
        res = json.loads(data.decode("utf-8-sig"))
        if not res.get("ok"):
            raise AgentError(f"{cmd}: {res.get('error')}")
        return res.get("data") or {}

    def ensure(self) -> None:
        """The agent runs, and it is this version (else it is installed / updated and started)."""
        try:
            if self.request("ping", timeout=10).get("version") == self.version:
                return
            log.info("Desktop agent is an older version; updating it.")
        except (AgentUnavailable, AgentError):
            log.info("Desktop agent not running; installing / starting it.")
        self.guest.run(f"New-Item -ItemType Directory -Force -Path '{AGENT_DIR}' | Out-Null")
        self.guest.put(self.script.encode("utf-8"), "/" + AGENT_SCRIPT.replace("\\", "/"))
        out = self.guest.run(_INSTALL.replace("__SCRIPT__", AGENT_SCRIPT).replace("__PORT__", str(self.port)).replace("__TASK__", AGENT_TASK))
        for line in out.splitlines():
            if line.strip():
                log.info("VM: %s", line.strip())
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            time.sleep(2)
            try:
                if self.request("ping", timeout=5).get("version") == self.version:
                    log.info("Desktop agent %s running.", self.version)
                    return
            except (AgentUnavailable, AgentError):
                continue
        raise AgentUnavailable("the desktop agent did not start within a minute (is the user logged in?)")


class Vm:
    def __init__(self, monitor_socket: Path, host: str, user: str, password: str, agent_port: int) -> None:
        self.monitor = Monitor(monitor_socket)
        self.guest = Guest(host, user, password)
        self.agent = Agent(self.guest, agent_port)
