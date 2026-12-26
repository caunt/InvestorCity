"""The VM, seen from the dockur container: screen, mouse and keys through QEMU's VNC; SSH into Windows; and a tiny
agent in the desktop session for the Roblox window and process. Nothing is written to disk on either side."""

import base64
import hashlib
import json
import socket
import struct
import threading
import time
from collections.abc import Callable
from contextlib import suppress
from typing import Any

import numpy as np
import paramiko
from PIL import Image


class UnavailableError(Exception):
    """Windows, SSH or the agent is not up (yet)."""


def monitor(command: str) -> None:
    """A command to QEMU's monitor, its answer read to the end."""
    with socket.socket(socket.AF_UNIX) as s, suppress(TimeoutError):
        s.settimeout(3)
        s.connect("/run/shm/monitor.sock")
        s.recv(4096)  # its greeting
        s.sendall(command.encode() + b"\n")
        while s.recv(65536):
            pass


class Vnc:
    """Screenshots straight into memory, and real input through QEMU's USB tablet and keyboard."""

    def __init__(self) -> None:
        self.sock: socket.socket | None = None
        self.size, self.at = (0, 0), (-1, -1)  # the screen; where the mouse was put last
        self.lock = threading.Lock()

    def screenshot(self) -> Image.Image:
        return self._io(self._frame)

    def click(self, x: float, y: float, right: bool = False) -> None:
        """A wiggle onto the spot (Roblox acts on a button it saw the mouse move onto), then a press long enough for
        slow frames."""
        for dx, dy, pause in ((-6, -4, 0.1), (6, 4, 0.1), (0, 0, 0.2)):
            self.pointer(x + dx, y + dy)
            time.sleep(pause)
        self.pointer(x, y, 4 if right else 1)
        time.sleep(0.2)
        self.pointer(x, y)

    def wheel(self, x: float, y: float, up: bool, pause: float = 0.7) -> None:
        """A notch; a mouse coming from elsewhere wiggles there first: Roblox scrolls the list it saw the mouse move
        onto, and a mouse that jumped there in one step leaves notch after notch to the list it was over before."""
        if self.at != (round(x), round(y)):
            for dx, dy in ((-6, -4), (6, 4), (0, 0)):
                self.pointer(x + dx, y + dy)
                time.sleep(0.15)
        self.pointer(x, y, 8 if up else 16)
        self.pointer(x, y)
        time.sleep(pause)

    def key(self, keysym: int, hold: float = 0.15) -> None:
        for down, pause in ((1, hold), (0, 0.15)):
            self._io(lambda down=down: self.sock.sendall(struct.pack(">BBxxI", 4, down, keysym)))
            time.sleep(pause)

    def pointer(self, x: float, y: float, buttons: int = 0) -> None:
        self.at = (round(x), round(y))
        self._io(lambda: self.sock.sendall(struct.pack(">BBHH", 5, buttons, max(0, round(x)), max(0, round(y)))))

    def _io[T](self, action: Callable[[], T]) -> T:
        with self.lock:
            try:
                if not self.sock:
                    self._connect()
                return action()
            except (OSError, struct.error):
                if self.sock:
                    self.sock.close()
                self.sock = None
                raise

    def _read(self, n: int) -> bytes:
        data = b""
        while len(data) < n:
            if not (chunk := self.sock.recv(n - len(data))):
                raise ConnectionError("VNC connection closed")
            data += chunk
        return data

    def _connect(self) -> None:
        self.sock = socket.create_connection(("127.0.0.1", 5900), timeout=15)
        self.sock.sendall(self._read(12))  # the server's protocol version
        self._read(self._read(1)[0])  # security types: None is ours
        self.sock.sendall(b"\x01")
        if self._read(4) != b"\0\0\0\0":
            raise ConnectionError("VNC refused the connection")
        self.sock.sendall(b"\x01")  # shared: viewers stay connected
        self.size = struct.unpack(">HH", self._read(4))
        self._read(16)  # its pixel format
        self._read(struct.unpack(">I", self._read(4))[0])  # its name
        self.sock.sendall(struct.pack(">BxxxBBBBHHHBBBxxx", 0, 32, 24, 0, 1, 255, 255, 255, 16, 8, 0))  # 32-bit colour
        self.sock.sendall(struct.pack(">BxHii", 2, 2, 0, -223))  # raw, and DesktopSize when the resolution changes

    def _frame(self) -> Image.Image:
        width, height = self.size
        self.sock.sendall(struct.pack(">BBHHHH", 3, 0, 0, 0, width, height))
        while (kind := self._read(1)[0]) != 0:
            if kind == 3:  # clipboard text
                self._read(struct.unpack(">3xI", self._read(7))[0])
        frame = np.zeros((height, width, 3), np.uint8)
        for _ in range(struct.unpack(">xH", self._read(3))[0]):
            x, y, w, h, encoding = struct.unpack(">HHHHi", self._read(12))
            if encoding == -223:
                self.size = (w, h)
                return self._frame()
            frame[y : y + h, x : x + w] = np.frombuffer(self._read(w * h * 4), np.uint8).reshape(h, w, 4)[:, :, 2::-1]
        return Image.fromarray(frame)


PORT = 47001
# The agent runs the PowerShell sent to it, one base64 line per connection, and answers with the output as JSON.
AGENT = r"""$Version = '{version}'
$listener = [Net.Sockets.TcpListener]::new([Net.IPAddress]::Loopback, {port})
$listener.Start()
while ($true) {
    $client = $listener.AcceptTcpClient()
    try {
        $stream = $client.GetStream()
        $script = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String([IO.StreamReader]::new($stream).ReadLine()))
        $out = try { & ([scriptblock]::Create($script)) | ConvertTo-Json -Compress } catch { 'ERROR: ' + $_ }
        $bytes = [Text.Encoding]::UTF8.GetBytes([string]$out)
        $stream.Write($bytes, 0, $bytes.Length)
    } catch { } finally { $client.Close() }
}"""
VERSION = hashlib.sha256(AGENT.encode()).hexdigest()[:12]
# Started in the desktop session, from memory, by a scheduled task that is removed right after.
START = r"""Get-NetTCPConnection -LocalPort {port} -State Listen -ErrorAction SilentlyContinue | ForEach-Object { Stop-Process -Id $_.OwningProcess -Force }
$action = New-ScheduledTaskAction -Execute "$env:SystemRoot\System32\conhost.exe" -Argument '--headless powershell -NoProfile -EncodedCommand {command}'
$principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType Interactive -RunLevel Highest
Register-ScheduledTask InvestorCity -Action $action -Principal $principal -Settings (New-ScheduledTaskSettingsSet -ExecutionTimeLimit 0) -Force | Out-Null
Start-ScheduledTask InvestorCity
Start-Sleep -Seconds 3
Unregister-ScheduledTask InvestorCity -Confirm:$false"""
# The Roblox window restored and in front, never resized: where it is.
WINDOW = r"""if (-not ('W.U' -as [type])) {
    Add-Type -Namespace W -Name U -MemberDefinition @'
[DllImport("user32.dll")] public static extern IntPtr GetForegroundWindow();
[DllImport("user32.dll")] public static extern bool SetForegroundWindow(IntPtr h);
[DllImport("user32.dll")] public static extern bool ShowWindow(IntPtr h, int c);
[DllImport("user32.dll")] public static extern bool IsIconic(IntPtr h);
[DllImport("user32.dll")] public static extern bool IsZoomed(IntPtr h);
[DllImport("user32.dll")] public static extern bool GetWindowRect(IntPtr h, out RECT r);
[DllImport("user32.dll")] public static extern void keybd_event(byte v, byte s, uint f, long e);
[DllImport("user32.dll")] public static extern bool SetProcessDPIAware();
public struct RECT { public int Left, Top, Right, Bottom; }
'@
    [W.U]::SetProcessDPIAware() | Out-Null
}
$h = (Get-Process RobloxPlayerBeta -ErrorAction SilentlyContinue | Where-Object MainWindowHandle -ne 0 | Select-Object -First 1).MainWindowHandle
if (-not $h) { return }
if ([W.U]::IsIconic($h)) { [W.U]::ShowWindow($h, 9) | Out-Null; Start-Sleep -Milliseconds 500 }
if ([W.U]::GetForegroundWindow() -ne $h) {  # an Alt tap allows taking the foreground
    [W.U]::keybd_event(0x12, 0, 0, 0); [W.U]::keybd_event(0x12, 0, 2, 0); [W.U]::SetForegroundWindow($h) | Out-Null; Start-Sleep -Milliseconds 400
}
$r = New-Object W.U+RECT
[W.U]::GetWindowRect($h, [ref]$r) | Out-Null
@{ x = $r.Left; y = $r.Top; w = $r.Right - $r.Left; h = $r.Bottom - $r.Top; max = [W.U]::IsZoomed($h); front = [W.U]::GetForegroundWindow() -eq $h }"""
# Light settings (30 fps, lowest graphics, muted) and the window where it was (Roblox saves that only on a normal
# close), then the game.
LAUNCH = r"""$file = Get-ChildItem "$env:LOCALAPPDATA\Roblox\GlobalBasicSettings_*.xml" -ErrorAction SilentlyContinue | Sort-Object LastWriteTime | Select-Object -Last 1
if ($file) {
    $x = [IO.File]::ReadAllText($file.FullName) -replace '(<int name="FramerateCap">)-?\d+', '${1}30' -replace '(<float name="MasterVolume">)[-+.\deE]+', '${1}0' `
        -replace '(<int name="GraphicsQualityLevel">)\d+', '${1}1' -replace '(<token name="SavedQualityLevel">)\d+', '${1}1'
    if ($p) {
        $x = $x -replace '(<bool name="StartMaximized">)\w+', "`${1}$("$($p.max)".ToLower())" `
            -replace '(name="StartScreenPosition">\s*<X>)[-\d.]+(</X>\s*<Y>)[-\d.]+', "`${1}$($p.x)`${2}$($p.y)" `
            -replace '(name="StartScreenSize">\s*<X>)[-\d.]+(</X>\s*<Y>)[-\d.]+', "`${1}$($p.w)`${2}$($p.h)"
    }
    [IO.File]::WriteAllText($file.FullName, $x)
}
$command = foreach ($key in 'roblox-player', 'roblox') { (Get-ItemProperty "Registry::HKEY_CLASSES_ROOT\$key\shell\open\command" -ErrorAction SilentlyContinue).'(default)' }
Start-Process (@($command)[0] -replace '^"([^"]+)".*', '$1') $uri"""


class Windows:
    """SSH into Windows (dockur's USERNAME and PASSWORD), and the agent through a tunnel to its port there."""

    def __init__(self, host: str, user: str, password: str) -> None:
        self.login = {"hostname": host, "username": user, "password": password, "timeout": 10, "look_for_keys": False}
        self.client: paramiko.SSHClient | None = None
        self.placement: dict[str, Any] | None = None  # the window, for the next launch
        self.lock = threading.Lock()

    def ssh(self) -> paramiko.Transport:
        if not (self.client and self.client.get_transport() and self.client.get_transport().is_active()):
            self.client = paramiko.SSHClient()
            self.client.set_missing_host_key_policy(paramiko.AutoAddPolicy())  # the VM's own network
            try:
                self.client.connect(**self.login)
                # a VM frozen or reset closes nothing: 30 s without an answer end it, not an hour
                for option, value in ((socket.TCP_KEEPIDLE, 15), (socket.TCP_USER_TIMEOUT, 30000)):
                    self.client.get_transport().sock.setsockopt(socket.IPPROTO_TCP, option, value)
                self.client.get_transport().sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
            except (OSError, paramiko.SSHException) as e:
                raise UnavailableError(f"SSH to {self.login['hostname']}: {e}") from e
        return self.client.get_transport()

    def __call__(self, script: str) -> Any:
        """PowerShell in the desktop session, through the agent."""
        with self.lock:
            try:
                channel = self.ssh().open_channel("direct-tcpip", ("127.0.0.1", PORT), ("127.0.0.1", 0))
                channel.settimeout(60)
                channel.sendall(base64.b64encode(script.encode()) + b"\n")
                out = b"".join(iter(lambda: channel.recv(65536), b"")).decode()
                channel.close()
            except (OSError, paramiko.SSHException) as e:
                raise UnavailableError(f"the desktop agent: {e}") from e
        if out.startswith("ERROR: "):
            raise UnavailableError(f"the desktop agent: {out[7:300]}")
        return json.loads(out) if out.strip() else None

    def ensure(self) -> None:
        """This version of the agent, running."""
        with suppress(UnavailableError, ValueError):
            if self("$Version") == VERSION:
                return
        agent = AGENT.replace("{version}", VERSION).replace("{port}", str(PORT))
        start = START.replace("{port}", str(PORT)).replace(
            "{command}", base64.b64encode(agent.encode("utf-16-le")).decode()
        )
        with self.lock:
            self.ssh()
            command = f"powershell -EncodedCommand {base64.b64encode(start.encode('utf-16-le')).decode()}"
            self.client.exec_command(command, timeout=120)[1].channel.recv_exit_status()
        for _ in range(30):
            time.sleep(2)
            with suppress(UnavailableError, ValueError):
                if self("$Version") == VERSION:
                    return
        raise UnavailableError("the desktop agent did not start (is the user logged in?)")

    def window(self) -> dict[str, Any] | None:
        if window := self(WINDOW):
            self.placement = window
        return window

    def running(self) -> bool:
        return bool(self("@(Get-Process RobloxPlayerBeta -ErrorAction SilentlyContinue).Count"))

    def stop(self) -> None:
        self("Stop-Process -Name RobloxPlayerBeta -Force -ErrorAction SilentlyContinue; Start-Sleep -Seconds 3")

    def launch(self, uri: str) -> None:
        placement = f"'{json.dumps(self.placement)}' | ConvertFrom-Json" if self.placement else "$null"
        self(f"$uri = '{uri}'\n$p = {placement}\n{LAUNCH}")
