<#
InvestorCity desktop agent. Runs in the logged-in desktop session (scheduled task "InvestorCity Agent", at logon) and
does there what needs that session: Roblox's window, mouse and keyboard input, its process, log and settings.
Installed and kept current by the watchdog (over SSH); it listens on 127.0.0.1 only, and the watchdog reaches it
through its SSH connection to this VM. One request per connection: a JSON line in, a JSON line out:
{ "ok": true, "data": ... } or { "ok": false, "error": "..." }.
#>
param([int]$Port = 47001)
$ErrorActionPreference = 'Stop'
$Version = '__VERSION__'
try { (Get-Process -Id $PID).PriorityClass = 'AboveNormal' } catch { }   # the VM's CPU is at 100% (Roblox)

Add-Type -AssemblyName System.Windows.Forms
Add-Type -Namespace IC -Name W -MemberDefinition @'
[DllImport("user32.dll")] public static extern bool SetForegroundWindow(IntPtr h);
[DllImport("user32.dll")] public static extern IntPtr GetForegroundWindow();
[DllImport("user32.dll", CharSet = CharSet.Unicode)] public static extern IntPtr FindWindow(string cls, string title);
[DllImport("user32.dll")] public static extern bool IsWindowVisible(IntPtr h);
[DllImport("user32.dll")] public static extern bool ShowWindow(IntPtr h, int cmd);
[DllImport("user32.dll")] public static extern bool ShowWindowAsync(IntPtr h, int cmd);
[DllImport("user32.dll")] public static extern bool IsIconic(IntPtr h);
[DllImport("user32.dll")] public static extern bool IsZoomed(IntPtr h);
[DllImport("user32.dll")] public static extern bool GetWindowRect(IntPtr h, out RECT r);
[DllImport("user32.dll")] public static extern bool SetWindowPos(IntPtr h, IntPtr a, int x, int y, int cx, int cy, uint f);
[DllImport("user32.dll")] public static extern void mouse_event(uint f, int dx, int dy, uint d, UIntPtr e);
[DllImport("user32.dll")] public static extern void keybd_event(byte vk, byte scan, uint f, UIntPtr e);
[DllImport("user32.dll")] public static extern int GetSystemMetrics(int i);
[DllImport("user32.dll")] public static extern bool SetProcessDPIAware();
[StructLayout(LayoutKind.Sequential)] public struct RECT { public int Left, Top, Right, Bottom; }
'@
[IC.W]::SetProcessDPIAware() | Out-Null

# ------------------------------------------------------------------ Roblox's process
# The exe registered for Roblox links (kept current by Roblox's updater), else the newest installed one.
function Get-RobloxExe {
    foreach ($proto in 'roblox', 'roblox-player') {
        $cmd = (Get-ItemProperty -Path "Registry::HKEY_CLASSES_ROOT\$proto\shell\open\command" -ErrorAction SilentlyContinue).'(default)'
        if ($cmd -match '^"([^"]+\.exe)"' -and (Test-Path -LiteralPath $Matches[1])) { return $Matches[1] }
    }
    $exe = Get-ChildItem "$env:ProgramFiles\Roblox\Versions\*\RobloxPlayerBeta.exe", "$env:LOCALAPPDATA\Roblox\Versions\*\RobloxPlayerBeta.exe" -ErrorAction SilentlyContinue |
           Sort-Object LastWriteTime -Descending | Select-Object -First 1
    if ($exe) { return $exe.FullName }
    throw 'RobloxPlayerBeta.exe not found (Roblox not installed?)'
}

# Client process names: today's, plus whatever exe the link handler points at after an update.
function Get-RobloxNames {
    $names = @('RobloxPlayerBeta')
    try { $names += [IO.Path]::GetFileNameWithoutExtension((Get-RobloxExe)) } catch { }
    $names | Where-Object { $_ -notmatch 'Installer|Launcher' } | Select-Object -Unique
}

function Get-RobloxProcess {
    Get-Process -Name (Get-RobloxNames) -ErrorAction SilentlyContinue |
        Sort-Object { $_.MainWindowHandle -eq [IntPtr]::Zero } | Select-Object -First 1
}

# ------------------------------------------------------------------ the window
# A Run dialog in front means someone is typing a command into it: input sent now would end up in the game.
function Test-RunDialog { $w = [IC.W]::FindWindow('#32770', 'Run'); $w -ne [IntPtr]::Zero -and [IC.W]::IsWindowVisible($w) }
function Wait-RunDialogGone {
    $until = [DateTime]::UtcNow.AddSeconds(60)
    while ((Test-RunDialog) -and [DateTime]::UtcNow -lt $until) { Start-Sleep -Milliseconds 500 }
}

function Get-WindowInfo {
    $p = Get-RobloxProcess
    if (-not $p -or $p.MainWindowHandle -eq [IntPtr]::Zero) { return @{ found = $false; pid = $(if ($p) { $p.Id } else { 0 }) } }
    $h = $p.MainWindowHandle
    $r = New-Object IC.W+RECT
    [IC.W]::GetWindowRect($h, [ref]$r) | Out-Null
    $wa = [System.Windows.Forms.Screen]::FromHandle($h).WorkingArea
    @{ found = $true; hwnd = $h.ToInt64(); pid = $p.Id; left = $r.Left; top = $r.Top; right = $r.Right; bottom = $r.Bottom
       iconic = [IC.W]::IsIconic($h); zoomed = [IC.W]::IsZoomed($h); foreground = ([IC.W]::GetForegroundWindow() -eq $h)
       area = @($wa.Left, $wa.Top, $wa.Width, $wa.Height); runDialog = [bool](Test-RunDialog) }
}

# Text can only be read and clicked where the window is on screen: move it fully onto its monitor (never resized,
# except a window bigger than the screen, which is maximized).
function Move-OnScreen($h) {
    if ([IC.W]::IsZoomed($h)) { return '' }
    $wa = [System.Windows.Forms.Screen]::FromHandle($h).WorkingArea
    $r = New-Object IC.W+RECT
    [IC.W]::GetWindowRect($h, [ref]$r) | Out-Null
    $w = $r.Right - $r.Left; $hh = $r.Bottom - $r.Top
    if ($w -gt $wa.Width + 16 -or $hh -gt $wa.Height + 16) {
        [IC.W]::ShowWindow($h, 3) | Out-Null; Start-Sleep -Seconds 2
        return 'Roblox window was bigger than the screen; maximized it.'
    }
    $x = [Math]::Min([Math]::Max($r.Left, $wa.Left - 8), $wa.Right - $w + 8)
    $y = [Math]::Min([Math]::Max($r.Top, $wa.Top), $wa.Bottom - $hh + 8)
    if ($x -ne $r.Left -or $y -ne $r.Top) {
        [IC.W]::SetWindowPos($h, [IntPtr]::Zero, $x, $y, 0, 0, 0x0005) | Out-Null   # NOSIZE | NOZORDER
        Start-Sleep -Seconds 1
        return "Moved the Roblox window back on screen ($x,$y)."
    }
    ''
}

function Set-RobloxFront {
    $p = Get-RobloxProcess
    if (-not $p -or $p.MainWindowHandle -eq [IntPtr]::Zero) { throw 'Roblox has no window.' }
    $h = $p.MainWindowHandle
    Wait-RunDialogGone
    if ([IC.W]::IsIconic($h)) { [IC.W]::ShowWindow($h, 9) | Out-Null; Start-Sleep -Milliseconds 500 }   # SW_RESTORE
    $note = Move-OnScreen $h
    if ([IC.W]::GetForegroundWindow() -ne $h) {
        # a tap of Alt lets a background process take the foreground
        [IC.W]::keybd_event(0x12, 0, 0, [UIntPtr]::Zero)
        [IC.W]::keybd_event(0x12, 0, 2, [UIntPtr]::Zero)
        [IC.W]::SetForegroundWindow($h) | Out-Null
        Start-Sleep -Milliseconds 400
    }
    $info = Get-WindowInfo
    $info.note = $note
    $info
}

# Minimizes the main windows of processes with this name (e.g. TeamViewer), and a window with this title.
function Hide-Windows([string]$Name) {
    $n = 0
    foreach ($p in @(Get-Process -Name $Name -ErrorAction SilentlyContinue)) {
        if ($p.MainWindowHandle -ne [IntPtr]::Zero) { [IC.W]::ShowWindowAsync($p.MainWindowHandle, 6) | Out-Null; $n++ }
    }
    $w = [IC.W]::FindWindow($null, $Name)
    if ($w -ne [IntPtr]::Zero) { [IC.W]::ShowWindowAsync($w, 6) | Out-Null; $n++ }
    $n
}

# ------------------------------------------------------------------ input Roblox registers
function ConvertTo-Absolute([int]$X, [int]$Y) {
    $sw = [IC.W]::GetSystemMetrics(0); $sh = [IC.W]::GetSystemMetrics(1)
    @([int][Math]::Round($X * 65535.0 / [Math]::Max(1, $sw - 1)), [int][Math]::Round($Y * 65535.0 / [Math]::Max(1, $sh - 1)))
}

function Send-Move([int]$X, [int]$Y) {
    $a = ConvertTo-Absolute $X $Y
    [IC.W]::mouse_event(0x8001, $a[0], $a[1], 0, [UIntPtr]::Zero)   # MOVE | ABSOLUTE
}

# Real mouse-move input onto the spot (Roblox ignores a teleported cursor), a small wiggle so the button sees the hover,
# and a press held long enough to span a few slow frames (shorter timings missed "Use 1" in a maximized window).
function Send-Click([int]$X, [int]$Y, [bool]$Right) {
    Wait-RunDialogGone
    Send-Move $X $Y
    Start-Sleep -Milliseconds 250
    [IC.W]::mouse_event(0x0001, 2, 0, 0, [UIntPtr]::Zero)
    Start-Sleep -Milliseconds 250
    [IC.W]::mouse_event(0x0001, -2, 0, 0, [UIntPtr]::Zero)
    Start-Sleep -Milliseconds 500
    $down, $up = if ($Right) { 0x0008, 0x0010 } else { 0x0002, 0x0004 }
    if (Test-RunDialog) { throw 'A Run dialog opened during the click; not pressing.' }   # last moment
    [IC.W]::mouse_event($down, 0, 0, 0, [UIntPtr]::Zero)
    Start-Sleep -Milliseconds 350
    [IC.W]::mouse_event($up, 0, 0, 0, [UIntPtr]::Zero)
}

function Send-Wheel([int]$X, [int]$Y, [int]$Delta) {
    Wait-RunDialogGone
    Send-Move $X $Y
    Start-Sleep -Milliseconds 250
    [IC.W]::mouse_event(0x0800, 0, 0, [BitConverter]::ToUInt32([BitConverter]::GetBytes([int32]$Delta), 0), [UIntPtr]::Zero)
    Start-Sleep -Milliseconds 700
}

# Roblox reads scan codes: the scan code goes with the virtual key.
function Send-Key([int]$Vk, [int]$Scan) {
    Wait-RunDialogGone
    [IC.W]::keybd_event([byte]$Vk, [byte]$Scan, 0, [UIntPtr]::Zero); Start-Sleep -Milliseconds 150
    [IC.W]::keybd_event([byte]$Vk, [byte]$Scan, 2, [UIntPtr]::Zero)
}

# ------------------------------------------------------------------ Roblox's settings
# Roblox reads GlobalBasicSettings_*.xml at start (so this runs while it is closed). Only values already there change.
# Its window size and position are saved only on a normal close, and the watchdog closes it by force: the placement the
# window last had in game is written here, so a restarted Roblox opens as it was (the watchdog never picks a size).
function Set-RobloxSettings($Req) {
    $f = Get-ChildItem "$env:LOCALAPPDATA\Roblox\GlobalBasicSettings_*.xml" -ErrorAction SilentlyContinue | Sort-Object LastWriteTime -Descending | Select-Object -First 1
    if (-not $f) { return '' }
    $xml = [IO.File]::ReadAllText($f.FullName)
    $new = $xml -replace '(<int name="FramerateCap">)-?\d+(</int>)', "`${1}$($Req.fps)`${2}" `
                -replace '(<int name="GraphicsQualityLevel">)\d+(</int>)', "`${1}$($Req.quality)`${2}" `
                -replace '(<token name="SavedQualityLevel">)\d+(</token>)', "`${1}$($Req.quality)`${2}" `
                -replace '(<float name="MasterVolume">)[-+.\deE]+(</float>)', "`${1}$($Req.volume)`${2}"
    $win = ''
    $pl = $Req.placement
    if ($pl) {
        if ($pl.max) {
            $new = $new -replace '(<bool name="StartMaximized">)\w+(</bool>)', '${1}true${2}'
            $win = ', window maximized'
        } else {
            $new = $new -replace '(<bool name="StartMaximized">)\w+(</bool>)', '${1}false${2}' `
                        -replace '(<Vector2 name="StartScreenPosition">\s*<X>)[-+.\deE]+(</X>\s*<Y>)[-+.\deE]+(</Y>)', "`${1}$($pl.x)`${2}$($pl.y)`${3}" `
                        -replace '(<Vector2 name="StartScreenSize">\s*<X>)[-+.\deE]+(</X>\s*<Y>)[-+.\deE]+(</Y>)', "`${1}$($pl.w)`${2}$($pl.h)`${3}"
            $win = ", window $($pl.w)x$($pl.h) at $($pl.x),$($pl.y)"
        }
    }
    if ($new -eq $xml) { return '' }
    [IO.File]::WriteAllText($f.FullName, $new, (New-Object Text.UTF8Encoding($false)))
    "Roblox settings: frame rate cap $($Req.fps), graphics quality $($Req.quality), volume $($Req.volume)$win."
}

# ------------------------------------------------------------------ Roblox's log
# Only lines the watchdog acts on are sent: found by a fast ordinal search, then cut out whole.
$EventKeywords = '! Joining game', 'Connection accepted from', 'has been disconnected with reason', 'Disconnect code:'

function Get-EventLines([string]$Text) {
    $starts = New-Object System.Collections.Generic.SortedSet[int]
    foreach ($k in $EventKeywords) {
        $i = $Text.IndexOf($k, [StringComparison]::Ordinal)
        while ($i -ge 0) {
            [void]$starts.Add($Text.LastIndexOf("`n", $i) + 1)
            $i = $Text.IndexOf($k, $i + $k.Length, [StringComparison]::Ordinal)
        }
    }
    foreach ($st in $starts) {
        $e = $Text.IndexOf("`n", $st)
        if ($e -lt 0) { $e = $Text.Length }
        $Text.Substring($st, $e - $st).TrimEnd("`r")
    }
}

# The newest client log. Loose on purpose (only "Player" in the name) so a Roblox update that renames logs still works.
function Get-NewestLog {
    Get-ChildItem -Path "$env:LOCALAPPDATA\Roblox\logs" -Filter '*.log' -File -ErrorAction SilentlyContinue |
        Where-Object { $_.Name -match 'Player' -and $_.Name -notmatch 'CrashHandler|Installer|Launcher|Studio' } |
        Sort-Object CreationTimeUtc -Descending | Select-Object -First 1
}

function Open-Shared([string]$Path) { [IO.File]::Open($Path, [IO.FileMode]::Open, [IO.FileAccess]::Read, [IO.FileShare]'ReadWrite, Delete') }

# New whole lines since $Pos of the newest log (a new log is read from its start). grown = bytes taken in.
function Read-Log([string]$Path, [int64]$Pos) {
    $f = Get-NewestLog
    if (-not $f) { return @{ path = $null } }
    if ($f.FullName -ne $Path) { $Pos = 0 }
    $fs = Open-Shared $f.FullName
    try {
        $len = $fs.Length
        if ($len -lt $Pos) { $Pos = 0 }
        $count = [int][Math]::Min($len - $Pos, [int64]16MB)
        $buf = [byte[]]::new($count)
        $n = 0
        if ($count -gt 0) { $fs.Seek($Pos, 'Begin') | Out-Null; $n = $fs.Read($buf, 0, $count) }
    } finally { $fs.Dispose() }
    $use = 0
    if ($n -gt 0) { $cut = [Array]::LastIndexOf($buf, [byte]10, $n - 1); if ($cut -ge 0) { $use = $cut + 1 } }
    $text = [Text.Encoding]::UTF8.GetString($buf, 0, $use)
    @{ path = $f.FullName; name = $f.Name; length = $len; pos = $Pos + $use; grown = $use; lines = @(Get-EventLines $text) }
}

# On startup: the event lines nearest the end of the newest log (read backwards, 4 MB at a time).
function Read-LogTail {
    $f = Get-NewestLog
    if (-not $f) { return @{ path = $null } }
    $fs = Open-Shared $f.FullName
    $lines = @()
    try {
        $len = $fs.Length; $end = $len
        while ($end -gt 0) {
            $start = [Math]::Max([int64]0, $end - 4MB)
            $buf = [byte[]]::new([int]($end - $start))
            $fs.Seek($start, 'Begin') | Out-Null
            $n = $fs.Read($buf, 0, $buf.Length)
            $lines = @(Get-EventLines ([Text.Encoding]::UTF8.GetString($buf, 0, $n)) | Where-Object { $_ -match '^\d{4}-\d\d-\d\dT' })
            if ($lines.Count -or $start -eq 0) { break }
            $end = $start + 4KB   # a small overlap, so a line split across chunks is not lost
        }
    } finally { $fs.Dispose() }
    @{ path = $f.FullName; name = $f.Name; length = $len; lines = $lines }
}

# ------------------------------------------------------------------ requests
function Invoke-Request($Req) {
    switch ([string]$Req.cmd) {
        'ping'     { return @{ version = $Version; pid = $PID; session = (Get-Process -Id $PID).SessionId } }
        'window'   { return (Get-WindowInfo) }
        'front'    { return (Set-RobloxFront) }
        'click'    { Send-Click ([int]$Req.x) ([int]$Req.y) ([bool]$Req.right); return @{ done = $true } }
        'move'     { Send-Move ([int]$Req.x) ([int]$Req.y); return @{ done = $true } }
        'wheel'    { Send-Wheel ([int]$Req.x) ([int]$Req.y) ([int]$Req.delta); return @{ done = $true } }
        'key'      { Send-Key ([int]$Req.vk) ([int]$Req.scan); return @{ done = $true } }
        'procs'    {
            $items = @(Get-Process -Name (Get-RobloxNames) -ErrorAction SilentlyContinue | ForEach-Object {
                @{ pid = $_.Id; name = $_.ProcessName; window = ($_.MainWindowHandle -ne [IntPtr]::Zero); responding = $_.Responding
                   started = $(try { $_.StartTime.ToUniversalTime().ToString('o') } catch { '' }); mb = [int]($_.WorkingSet64 / 1MB) } })
            return @{ items = $items }
        }
        'stop'     {
            $p = @(Get-Process -Name (Get-RobloxNames) -ErrorAction SilentlyContinue)
            if ($p.Count) { $p | Stop-Process -Force -ErrorAction SilentlyContinue; Start-Sleep -Seconds 3 }
            return @{ stopped = $p.Count }
        }
        'launch'   { $exe = Get-RobloxExe; Start-Process -FilePath $exe -ArgumentList ([string]$Req.uri); return @{ exe = $exe } }
        'settings' { return @{ message = (Set-RobloxSettings $Req) } }
        'log'      { return (Read-Log ([string]$Req.path) ([int64]$Req.pos)) }
        'logtail'  { return (Read-LogTail) }
        'minimize' { return @{ count = (Hide-Windows ([string]$Req.name)) } }
        'quit'     { return @{ bye = $true } }
        default    { throw "unknown command '$($Req.cmd)'" }
    }
}

$listener = [Net.Sockets.TcpListener]::new([Net.IPAddress]::Loopback, $Port)
$listener.Start()
while ($true) {
    $client = $listener.AcceptTcpClient()
    $quit = $false
    try {
        $client.ReceiveTimeout = 30000
        $stream = $client.GetStream()
        $reader = New-Object IO.StreamReader($stream, [Text.Encoding]::UTF8)
        $writer = New-Object IO.StreamWriter($stream, (New-Object Text.UTF8Encoding($false)))
        $writer.AutoFlush = $true
        $req = $reader.ReadLine() | ConvertFrom-Json
        $res = try { @{ ok = $true; data = (Invoke-Request $req) } } catch { @{ ok = $false; error = $_.Exception.Message } }
        $writer.WriteLine(($res | ConvertTo-Json -Compress -Depth 8))
        $quit = [string]$req.cmd -eq 'quit'
    } catch { } finally { $client.Close() }
    if ($quit) { break }
}
$listener.Stop()
