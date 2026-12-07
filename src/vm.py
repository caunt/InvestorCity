"""The VM from inside the dockur container: its screen over QEMU's VNC, SSH into Windows, and the desktop agent.
Nothing is written to disk on either side."""

import base64
import gzip
import hashlib
import json
import socket
import struct
import threading
import time
from importlib import resources
from typing import Any

import numpy as np
import paramiko
from PIL import Image

from .errors import AgentError, AgentUnavailableError, WatchdogError
from .logs import log


class Vnc:
    """Screenshots from QEMU's VNC server, straight into memory."""

    def __init__(self, host: str = "127.0.0.1", port: int = 5900) -> None:
        self.address = (host, port)
        self._socket: socket.socket | None = None
        self._size = (0, 0)
        self._lock = threading.Lock()

    def _read(self, n: int) -> bytes:
        data = bytearray()
        while len(data) < n:
            chunk = self._socket.recv(n - len(data))
            if not chunk:
                raise WatchdogError("VNC connection closed")
            data += chunk
        return bytes(data)

    def _connect(self) -> None:
        self._socket = socket.create_connection(self.address, timeout=15)
        self._socket.sendall(self._read(12))  # echo the protocol version
        self._read(self._read(1)[0])  # security types; choose None
        self._socket.sendall(b"\x01")
        if struct.unpack(">I", self._read(4))[0]:
            raise WatchdogError("VNC refused the connection")
        self._socket.sendall(b"\x01")  # shared: other viewers stay connected
        width, height = struct.unpack(">HH", self._read(4))
        self._read(16)
        self._read(struct.unpack(">I", self._read(4))[0])
        self._size = (width, height)
        # 32-bit true colour, then encodings: raw, and DesktopSize for resolution changes
        self._socket.sendall(struct.pack(">BxxxBBBBHHHBBBxxx", 0, 32, 24, 0, 1, 255, 255, 255, 16, 8, 0))
        self._socket.sendall(struct.pack(">BxHii", 2, 2, 0, -223))

    def screenshot(self) -> Image.Image:
        with self._lock:
            try:
                if not self._socket:
                    self._connect()
                return self._frame()
            except (OSError, WatchdogError, struct.error):
                if self._socket:
                    self._socket.close()
                self._socket = None
                raise

    def _frame(self) -> Image.Image:
        width, height = self._size
        self._socket.sendall(struct.pack(">BBHHHH", 3, 0, 0, 0, width, height))
        while True:
            kind = self._read(1)[0]
            if kind == 0:
                break
            if kind == 3:  # clipboard text
                self._read(3)
                self._read(struct.unpack(">I", self._read(4))[0])
        frame = np.zeros((height, width, 3), np.uint8)
        for _ in range(struct.unpack(">xH", self._read(3))[0]):
            x, y, w, h, encoding = struct.unpack(">HHHHi", self._read(12))
            if encoding == -223:  # DesktopSize: the screen changed size
                self._size = (w, h)
                return self._frame()
            pixels = np.frombuffer(self._read(w * h * 4), np.uint8).reshape(h, w, 4)
            frame[y : y + h, x : x + w] = pixels[:, :, 2::-1]
        return Image.fromarray(frame)


class Guest:
    """SSH into Windows with dockur's USERNAME / PASSWORD."""

    def __init__(self, host: str, user: str, password: str) -> None:
        self.host, self.user, self.password = host, user, password
        self._client: paramiko.SSHClient | None = None
        self._lock = threading.Lock()

    def _ssh(self) -> paramiko.SSHClient:
        with self._lock:
            transport = self._client.get_transport() if self._client else None
            if not transport or not transport.is_active():
                client = paramiko.SSHClient()
                client.set_missing_host_key_policy(paramiko.AutoAddPolicy())  # noqa: S507 -- the VM's private network
                try:
                    client.connect(
                        self.host, username=self.user, password=self.password, timeout=10, look_for_keys=False
                    )
                except (OSError, paramiko.SSHException) as e:
                    raise AgentUnavailableError(f"SSH to {self.host}: {e}") from e
                self._client = client
            return self._client

    def run(self, script: str) -> str:
        """Run PowerShell in Windows, outside the desktop session."""
        encoded = base64.b64encode(script.encode("utf-16-le")).decode()
        _, out, err = self._ssh().exec_command(
            f"powershell -NoProfile -NonInteractive -EncodedCommand {encoded}", timeout=120
        )
        text = out.read().decode(errors="replace")
        if out.channel.recv_exit_status():
            raise WatchdogError(f"PowerShell in the VM: {err.read().decode(errors='replace').strip()[:300]}")
        return text

    def tunnel(self, port: int) -> paramiko.Channel:
        try:
            return (
                self._ssh()
                .get_transport()
                .open_channel("direct-tcpip", ("127.0.0.1", port), ("127.0.0.1", 0), timeout=10)
            )
        except (OSError, paramiko.SSHException) as e:
            raise AgentUnavailableError(f"agent port {port}: {e}") from e


# Starts the agent in the desktop session through a one-shot task, removed right after it starts. Also retires the
# old PowerShell watchdog's task and what version 0.1 left behind.
_START = r"""
Get-ScheduledTask 'Roblox Watchdog' -ErrorAction SilentlyContinue | Disable-ScheduledTask | Out-Null
Unregister-ScheduledTask 'InvestorCity Agent' -Confirm:$false -ErrorAction SilentlyContinue
Remove-Item C:\ProgramData\InvestorCity -Recurse -Force -ErrorAction SilentlyContinue
Get-NetTCPConnection -LocalPort {port} -State Listen -ErrorAction SilentlyContinue | ForEach-Object { Stop-Process -Id $_.OwningProcess -Force }
$user = "$env:USERDOMAIN\$env:USERNAME"
$action = New-ScheduledTaskAction -Execute "$env:SystemRoot\System32\conhost.exe" -Argument '{argument}'
$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Highest
Register-ScheduledTask InvestorCity -Action $action -Principal $principal -Settings (New-ScheduledTaskSettingsSet -ExecutionTimeLimit 0) -Force | Out-Null
Start-ScheduledTask InvestorCity
Start-Sleep -Seconds 3
Unregister-ScheduledTask InvestorCity -Confirm:$false
"""


class Agent:
    """agent.ps1, running from memory in the desktop session: window, input, Roblox's process, log and settings.
    Reached through an SSH tunnel to its port on the VM's 127.0.0.1."""

    def __init__(self, guest: Guest, port: int) -> None:
        self.guest, self.port = guest, port
        script = resources.files(__package__).joinpath("agent.ps1").read_text(encoding="utf-8")
        self.version = hashlib.sha256(script.encode()).hexdigest()[:12]
        self._script = script.replace("__VERSION__", self.version)
        self._lock = threading.Lock()

    def __call__(self, command: str, timeout: float = 30, **args: Any) -> dict[str, Any]:
        with self._lock:
            channel = self.guest.tunnel(self.port)
            try:
                channel.settimeout(timeout)
                channel.sendall(json.dumps({"cmd": command, **args}).encode() + b"\n")
                data = b""
                while not data.endswith(b"\n") and (chunk := channel.recv(65536)):
                    data += chunk
            except (OSError, paramiko.SSHException) as e:
                raise AgentUnavailableError(f"agent did not answer '{command}': {e}") from e
            finally:
                channel.close()
        if not data:
            raise AgentUnavailableError(f"agent closed the connection on '{command}'")
        reply = json.loads(data)
        if not reply["ok"]:
            raise AgentError(f"{command}: {reply['error']}")
        return reply.get("data") or {}

    def _running(self) -> bool:
        try:
            return self("ping", timeout=5).get("version") == self.version
        except AgentError:
            return False

    def ensure(self) -> None:
        """Start this version of the agent unless it already runs."""
        if self._running():
            return
        log.info("Starting the desktop agent %s.", self.version)
        packed = base64.b64encode(gzip.compress(self._script.encode())).decode()
        bootstrap = (
            "$s = [IO.StreamReader]::new([IO.Compression.GZipStream]::new([IO.MemoryStream]::new("
            f"[Convert]::FromBase64String('{packed}')), [IO.Compression.CompressionMode]::Decompress)).ReadToEnd(); "
            f"& ([scriptblock]::Create($s)) -Port {self.port}"
        )
        argument = f'--headless powershell -NoProfile -ExecutionPolicy Bypass -Command "{bootstrap}"'.replace("'", "''")
        self.guest.run(_START.replace("{port}", str(self.port)).replace("{argument}", argument))
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            time.sleep(2)
            if self._running():
                return
        raise AgentUnavailableError("the desktop agent did not start (is the user logged in?)")
