# InvestorCity: first-boot setup of a fresh Windows (run once by install.bat). Everything the watchdog needs inside the VM:
# the UTC clock, no sleep, OpenSSH (the watchdog's way in) and Roblox. The watchdog installs its desktop agent itself.
$ErrorActionPreference = 'Continue'
$ProgressPreference = 'SilentlyContinue'   # Invoke-WebRequest is ~100x slower with its progress bar
$Log = Join-Path $PSScriptRoot 'setup.log'
function Log([string]$Msg) { "$(Get-Date -Format s) $Msg" | Out-File -FilePath $Log -Append -Encoding utf8 }

# Downloads, retrying while the network comes up.
function Get-File([string]$Url, [string]$Out) {
    for ($i = 1; $i -le 20; $i++) {
        try { Invoke-WebRequest -UseBasicParsing -Uri $Url -OutFile $Out; if ((Get-Item $Out).Length -gt 0) { return } } catch { Log "download try $i failed: $($_.Exception.Message)" }
        Start-Sleep -Seconds 15
    }
    throw "could not download $Url"
}

Log 'InvestorCity setup started.'

# 1. QEMU's clock (-rtc base=localtime) gives Windows UTC, so Windows must use the UTC time zone.
try { Set-TimeZone -Id 'UTC'; Log 'Time zone: UTC.' } catch { Log "time zone: $($_.Exception.Message)" }

# 2. Never sleep, never blank the screen: the game must keep running and stay visible.
powercfg /change standby-timeout-ac 0
powercfg /change monitor-timeout-ac 0
powercfg /hibernate off
Log 'Power: never sleep.'

# 3. OpenSSH server, from Microsoft's Win32-OpenSSH MSI (Tiny11 Core has no Windows Update source for the optional feature).
try {
    $msi = Join-Path $env:TEMP 'OpenSSH-Win64.msi'
    Get-File 'https://github.com/PowerShell/Win32-OpenSSH/releases/download/v9.5.0.0p1-Beta/OpenSSH-Win64-v9.5.0.0.msi' $msi
    $p = Start-Process msiexec.exe -ArgumentList "/i `"$msi`" /qn /norestart" -Wait -PassThru
    Remove-Item $msi -Force -ErrorAction SilentlyContinue
    Set-Service sshd -StartupType Automatic
    Start-Service sshd
    New-ItemProperty -Path 'HKLM:\SOFTWARE\OpenSSH' -Name DefaultShell -Value "$env:SystemRoot\System32\WindowsPowerShell\v1.0\powershell.exe" -PropertyType String -Force | Out-Null
    if (-not (Get-NetFirewallRule -Name 'sshd-in' -ErrorAction SilentlyContinue)) {
        New-NetFirewallRule -Name 'sshd-in' -DisplayName 'OpenSSH Server (port 22)' -Enabled True -Direction Inbound -Protocol TCP -LocalPort 22 -Action Allow | Out-Null
    }
    Log "OpenSSH: msiexec $($p.ExitCode), sshd $((Get-Service sshd).Status)."
} catch { Log "OpenSSH FAILED: $($_.Exception.Message)" }

# 4. Roblox. Its installer installs for this user and opens Roblox; the watchdog starts the game itself, so Roblox is closed
#    again once installed. Logging in to Roblox is the one thing left for a person (dockur's web viewer, port 8006).
try {
    $inst = Join-Path $env:TEMP 'RobloxPlayerInstaller.exe'
    Get-File 'https://www.roblox.com/download/client?os=win' $inst
    Start-Process -FilePath $inst
    $deadline = (Get-Date).AddMinutes(15)
    do {
        Start-Sleep -Seconds 10
        $exe = Get-ChildItem "$env:LOCALAPPDATA\Roblox\Versions\*\RobloxPlayerBeta.exe", "$env:ProgramFiles\Roblox\Versions\*\RobloxPlayerBeta.exe" -ErrorAction SilentlyContinue | Select-Object -First 1
    } until ($exe -or (Get-Date) -gt $deadline)
    Start-Sleep -Seconds 20
    Get-Process RobloxPlayerInstaller, RobloxPlayerBeta -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue
    Remove-Item $inst -Force -ErrorAction SilentlyContinue
    Log "Roblox: $(if ($exe) { $exe.FullName } else { 'NOT installed within 15 min' })."
} catch { Log "Roblox FAILED: $($_.Exception.Message)" }

Log 'InvestorCity setup done.'
