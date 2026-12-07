<#
InvestorCity desktop agent: runs in the logged-in session (task "InvestorCity Agent") and does what needs it.
Listens on 127.0.0.1 only; the watchdog reaches it through SSH. One JSON line in, one JSON line out per connection.
#>
param([int]$Port = 47001)
$ErrorActionPreference = 'Stop'
$Version = '__VERSION__'
try { (Get-Process -Id $PID).PriorityClass = 'AboveNormal' } catch { }   # the VM's CPU is busy with Roblox

Add-Type -AssemblyName System.Windows.Forms
Add-Type -Namespace IC -Name W -MemberDefinition @'
[DllImport("user32.dll")] public static extern bool SetForegroundWindow(IntPtr h);
[DllImport("user32.dll")] public static extern IntPtr GetForegroundWindow();
[DllImport("user32.dll", CharSet = CharSet.Unicode)] public static extern IntPtr FindWindow(string c, string t);
[DllImport("user32.dll")] public static extern bool IsWindowVisible(IntPtr h);
[DllImport("user32.dll")] public static extern bool ShowWindow(IntPtr h, int cmd);
[DllImport("user32.dll")] public static extern bool IsIconic(IntPtr h);
[DllImport("user32.dll")] public static extern bool IsZoomed(IntPtr h);
[DllImport("user32.dll")] public static extern bool GetWindowRect(IntPtr h, out RECT r);
[DllImport("user32.dll")] public static extern bool SetWindowPos(IntPtr h, IntPtr a, int x, int y, int cx, int cy, uint f);
[DllImport("user32.dll")] public static extern void mouse_event(uint f, int dx, int dy, uint d, long e);
[DllImport("user32.dll")] public static extern void keybd_event(byte vk, byte scan, uint f, long e);
[DllImport("user32.dll")] public static extern int GetSystemMetrics(int i);
[DllImport("user32.dll")] public static extern bool SetProcessDPIAware();
[StructLayout(LayoutKind.Sequential)] public struct RECT { public int Left, Top, Right, Bottom; }
'@
[IC.W]::SetProcessDPIAware() | Out-Null

function Get-RobloxExe {
    foreach ($protocol in 'roblox', 'roblox-player') {   # kept current by Roblox's updater
        $command = (Get-ItemProperty "Registry::HKEY_CLASSES_ROOT\$protocol\shell\open\command" -ErrorAction SilentlyContinue).'(default)'
        if ($command -match '^"([^"]+\.exe)"' -and (Test-Path $Matches[1])) { return $Matches[1] }
    }
    $exe = Get-ChildItem "$env:LOCALAPPDATA\Roblox\Versions\*\RobloxPlayerBeta.exe", "$env:ProgramFiles\Roblox\Versions\*\RobloxPlayerBeta.exe" `
        -ErrorAction SilentlyContinue | Sort-Object LastWriteTime -Descending | Select-Object -First 1
    if (-not $exe) { throw 'Roblox is not installed' }
    $exe.FullName
}

function Get-Roblox {
    $names = @('RobloxPlayerBeta')
    try { $names += [IO.Path]::GetFileNameWithoutExtension((Get-RobloxExe)) } catch { }
    @(Get-Process -Name ($names | Select-Object -Unique) -ErrorAction SilentlyContinue)
}

function Get-RobloxWindow { (Get-Roblox | Where-Object MainWindowHandle -ne 0 | Select-Object -First 1).MainWindowHandle }

function Test-RunDialog { $w = [IC.W]::FindWindow('#32770', 'Run'); $w -ne 0 -and [IC.W]::IsWindowVisible($w) }

function Wait-RunDialog {   # someone typing into a Run dialog: input now would land in the game
    $until = (Get-Date).AddMinutes(1)
    while ((Test-RunDialog) -and (Get-Date) -lt $until) { Start-Sleep -Milliseconds 500 }
}

function Get-WindowInfo {
    $h = Get-RobloxWindow
    if (-not $h) { return @{ found = $false } }
    $r = New-Object IC.W+RECT
    [IC.W]::GetWindowRect($h, [ref]$r) | Out-Null
    @{ found = $true; left = $r.Left; top = $r.Top; right = $r.Right; bottom = $r.Bottom
       iconic = [IC.W]::IsIconic($h); zoomed = [IC.W]::IsZoomed($h); foreground = [IC.W]::GetForegroundWindow() -eq $h }
}

# Restored, fully on its screen (never resized, unless bigger than the screen) and in front.
function Show-Roblox {
    $h = Get-RobloxWindow
    if (-not $h) { throw 'Roblox has no window' }
    Wait-RunDialog
    if ([IC.W]::IsIconic($h)) { [IC.W]::ShowWindow($h, 9) | Out-Null; Start-Sleep -Milliseconds 500 }
    $note = ''
    if (-not [IC.W]::IsZoomed($h)) {
        $area = [Windows.Forms.Screen]::FromHandle($h).WorkingArea
        $r = New-Object IC.W+RECT
        [IC.W]::GetWindowRect($h, [ref]$r) | Out-Null
        $w = $r.Right - $r.Left; $hh = $r.Bottom - $r.Top
        if ($w -gt $area.Width + 16 -or $hh -gt $area.Height + 16) {
            [IC.W]::ShowWindow($h, 3) | Out-Null; $note = 'Maximized the Roblox window (bigger than the screen).'
        } else {
            $x = [Math]::Min([Math]::Max($r.Left, $area.Left - 8), $area.Right - $w + 8)
            $y = [Math]::Min([Math]::Max($r.Top, $area.Top), $area.Bottom - $hh + 8)
            if ($x -ne $r.Left -or $y -ne $r.Top) {
                [IC.W]::SetWindowPos($h, 0, $x, $y, 0, 0, 0x5) | Out-Null; $note = "Moved the Roblox window on screen ($x,$y)."
            }
        }
    }
    if ([IC.W]::GetForegroundWindow() -ne $h) {
        [IC.W]::keybd_event(0x12, 0, 0, 0); [IC.W]::keybd_event(0x12, 0, 2, 0)   # an Alt tap allows taking the foreground
        [IC.W]::SetForegroundWindow($h) | Out-Null
        Start-Sleep -Milliseconds 400
    }
    (Get-WindowInfo) + @{ note = $note }
}

function Move-Mouse([int]$X, [int]$Y) {
    $w = [IC.W]::GetSystemMetrics(0) - 1; $h = [IC.W]::GetSystemMetrics(1) - 1
    [IC.W]::mouse_event(0x8001, [int]($X * 65535 / $w), [int]($Y * 65535 / $h), 0, 0)   # absolute move
}

# Roblox ignores a teleported cursor: real moves, a wiggle for the hover, a press long enough for slow frames.
function Send-Click([int]$X, [int]$Y, [bool]$Right) {
    Wait-RunDialog
    Move-Mouse $X $Y; Start-Sleep -Milliseconds 250
    [IC.W]::mouse_event(1, 2, 0, 0, 0); Start-Sleep -Milliseconds 250
    [IC.W]::mouse_event(1, -2, 0, 0, 0); Start-Sleep -Milliseconds 500
    if (Test-RunDialog) { throw 'a Run dialog opened during the click' }
    $down, $up = if ($Right) { 8, 16 } else { 2, 4 }
    [IC.W]::mouse_event($down, 0, 0, 0, 0); Start-Sleep -Milliseconds 350
    [IC.W]::mouse_event($up, 0, 0, 0, 0)
}

function Send-Wheel([int]$X, [int]$Y, [int]$Delta) {
    Wait-RunDialog
    Move-Mouse $X $Y; Start-Sleep -Milliseconds 250
    [IC.W]::mouse_event(0x800, 0, 0, [BitConverter]::ToUInt32([BitConverter]::GetBytes($Delta), 0), 0)
    Start-Sleep -Milliseconds 700
}

function Hide-Windows([string]$Name) {   # by process name, or by window title
    $windows = @(Get-Process $Name -ErrorAction SilentlyContinue | Where-Object MainWindowHandle -ne 0 | ForEach-Object MainWindowHandle)
    $windows += @([IC.W]::FindWindow($null, $Name) | Where-Object { $_ -ne 0 })
    $windows | Select-Object -Unique | ForEach-Object { [IC.W]::ShowWindow($_, 6) | Out-Null }
    @($windows | Select-Object -Unique).Count
}

function Send-Key([byte]$Vk, [byte]$Scan) {   # Roblox reads scan codes
    Wait-RunDialog
    [IC.W]::keybd_event($Vk, $Scan, 0, 0); Start-Sleep -Milliseconds 150
    [IC.W]::keybd_event($Vk, $Scan, 2, 0)
}

# Written while Roblox is closed. The window's last in-game placement goes in too: Roblox only saves it on a normal
# close, and the watchdog closes it by force.
function Set-RobloxSettings($Request) {
    $file = Get-ChildItem "$env:LOCALAPPDATA\Roblox\GlobalBasicSettings_*.xml" -ErrorAction SilentlyContinue |
        Sort-Object LastWriteTime -Descending | Select-Object -First 1
    if (-not $file) { return '' }
    $old = [IO.File]::ReadAllText($file.FullName)
    $new = $old -replace '(<int name="FramerateCap">)-?\d+', "`${1}$($Request.fps)" `
                -replace '(<int name="GraphicsQualityLevel">)\d+', "`${1}$($Request.quality)" `
                -replace '(<token name="SavedQualityLevel">)\d+', "`${1}$($Request.quality)" `
                -replace '(<float name="MasterVolume">)[-+.\deE]+', "`${1}$($Request.volume)"
    $p = $Request.placement
    if ($p) {
        $new = $new -replace '(<bool name="StartMaximized">)\w+', "`${1}$(([string]$p.max).ToLower())"
        if (-not $p.max) {
            $new = $new -replace '(name="StartScreenPosition">\s*<X>)[-\d.]+(</X>\s*<Y>)[-\d.]+', "`${1}$($p.x)`${2}$($p.y)" `
                        -replace '(name="StartScreenSize">\s*<X>)[-\d.]+(</X>\s*<Y>)[-\d.]+', "`${1}$($p.w)`${2}$($p.h)"
        }
    }
    if ($new -eq $old) { return '' }
    [IO.File]::WriteAllText($file.FullName, $new)
    "Roblox settings written (fps $($Request.fps), quality $($Request.quality), volume $($Request.volume), window $(if ($p) { 'kept' } else { 'as saved' }))."
}

# The newest client log; loose on purpose, so renamed logs after a Roblox update still match.
function Get-RobloxLog {
    Get-ChildItem "$env:LOCALAPPDATA\Roblox\logs\*.log" -ErrorAction SilentlyContinue |
        Where-Object { $_.Name -match 'Player' -and $_.Name -notmatch 'CrashHandler|Installer|Launcher|Studio' } |
        Sort-Object CreationTimeUtc -Descending | Select-Object -First 1
}

$Keywords = '! Joining game', 'Connection accepted from', 'has been disconnected with reason', 'Disconnect code:'

function Read-Text([string]$Path, [int64]$Start, [int64]$End) {
    $stream = [IO.File]::Open($Path, 'Open', 'Read', 'ReadWrite, Delete')
    try {
        $buffer = [byte[]]::new($End - $Start)
        $stream.Seek($Start, 'Begin') | Out-Null
        [Text.Encoding]::UTF8.GetString($buffer, 0, $stream.Read($buffer, 0, $buffer.Length))
    } finally { $stream.Dispose() }
}

function Select-Events([string]$Text) { @($Text -split "`n" | Where-Object { $l = $_; $Keywords | Where-Object { $l.Contains($_) } } | ForEach-Object TrimEnd) }

# Whole lines added since $Pos (a new log is read from its start); only the lines the watchdog acts on are sent.
function Read-RobloxLog([string]$Path, [int64]$Pos) {
    $file = Get-RobloxLog
    if (-not $file) { return @{ path = $null } }
    if ($file.FullName -ne $Path -or $file.Length -lt $Pos) { $Pos = 0 }
    $text = Read-Text $file.FullName $Pos ([Math]::Min($file.Length, $Pos + 16MB))
    $text = $text.Substring(0, $text.LastIndexOf("`n") + 1)
    $taken = [Text.Encoding]::UTF8.GetByteCount($text)
    @{ path = $file.FullName; name = $file.Name; pos = $Pos + $taken; grown = $taken; lines = Select-Events $text }
}

# On start: the events nearest the end of the newest log, read backwards 4 MB at a time.
function Read-RobloxLogTail {
    $file = Get-RobloxLog
    if (-not $file) { return @{ path = $null } }
    $end = $file.Length
    do {
        $start = [Math]::Max(0, $end - 4MB)
        $lines = Select-Events (Read-Text $file.FullName $start $end)
        $end = $start + 4KB
    } until ($lines.Count -or $start -eq 0)
    @{ path = $file.FullName; name = $file.Name; length = $file.Length; lines = $lines }
}

function Invoke-Request($r) {
    switch ($r.cmd) {
        'ping'     { @{ version = $Version } }
        'window'   { Get-WindowInfo }
        'show'     { Show-Roblox }
        'click'    { Send-Click $r.x $r.y $r.right; @{} }
        'move'     { Move-Mouse $r.x $r.y; @{} }
        'wheel'    { Send-Wheel $r.x $r.y $r.delta; @{} }
        'key'      { Send-Key $r.vk $r.scan; @{} }
        'running'  { @{ count = @(Get-Roblox).Count } }
        'stop'     { $p = Get-Roblox; $p | Stop-Process -Force; if ($p) { Start-Sleep 3 }; @{} }
        'launch'   { $exe = Get-RobloxExe; Start-Process $exe $r.uri; @{ exe = $exe } }
        'settings' { @{ message = Set-RobloxSettings $r } }
        'log'      { Read-RobloxLog $r.path $r.pos }
        'logtail'  { Read-RobloxLogTail }
        'minimize' { @{ count = Hide-Windows $r.name } }
        default    { throw "unknown command '$($r.cmd)'" }
    }
}

$listener = [Net.Sockets.TcpListener]::new([Net.IPAddress]::Loopback, $Port)
$listener.Start()
while ($true) {
    $client = $listener.AcceptTcpClient()
    try {
        $client.ReceiveTimeout = 30000
        $stream = $client.GetStream()
        $request = [IO.StreamReader]::new($stream).ReadLine() | ConvertFrom-Json
        $reply = try { @{ ok = $true; data = Invoke-Request $request } } catch { @{ ok = $false; error = $_.Exception.Message } }
        $writer = [IO.StreamWriter]::new($stream, [Text.UTF8Encoding]::new($false))
        $writer.WriteLine(($reply | ConvertTo-Json -Compress -Depth 5))
        $writer.Flush()
    } catch { } finally { $client.Close() }
}
