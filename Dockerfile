# syntax=docker/dockerfile:1
# dockur's Windows VM with the InvestorCity watchdog beside it. CI pins BASE to dockur's current digest.
ARG BASE=docker.io/dockurr/windows:latest
FROM ${BASE}

# Tiny11 Core, the lightest Windows Roblox runs on. No GPU: every frame is drawn by the CPU, so cores buy FPS.
# Hyper-V enlightenments need the hypervisor bit visible. Port 8080 (the API) stays in the container.
ENV VERSION=core11 RAM_SIZE=16G CPU_CORES=8 CPU_MODEL=Skylake-Client CPU_FLAGS=vmx=on,hle=off,rtm=off \
    VM=Y VMX=Y HV=Y HOST_PORTS=8080

# Python 3.12 of its own: rapidocr-onnxruntime does not support dockur's 3.13. Headless OpenCV replaces the
# opencv-python dependency, which needs libGL.
COPY --from=ghcr.io/astral-sh/uv:0.5.11 /uv /usr/local/bin/uv
COPY pyproject.toml /tmp/investorcity/
COPY src /tmp/investorcity/src
RUN UV_PYTHON_INSTALL_DIR=/opt/python uv venv --no-cache -p 3.12 /opt/investorcity \
 && uv pip install --no-cache -p /opt/investorcity/bin/python /tmp/investorcity opencv-python-headless onnxruntime pyclipper shapely pyyaml six tqdm \
 && uv pip install --no-cache -p /opt/investorcity/bin/python --no-deps rapidocr-onnxruntime==1.4.4 \
 && /opt/investorcity/bin/python -c "import investorcity.api, rapidocr_onnxruntime" \
 && rm -rf /tmp/investorcity

# First boot of a fresh Windows (dockur runs C:\OEM\install.bat once): UTC clock (QEMU's clock is UTC), no sleep,
# OpenSSH for the watchdog, and Roblox. Signing in to Roblox is the one manual step (dockur's viewer, port 8006).
COPY <<'EOF' /oem/install.bat
@echo off
tzutil /s "UTC"
powercfg /change standby-timeout-ac 0
powercfg /change monitor-timeout-ac 0
powercfg /hibernate off
set fetch=curl -fsSL --retry 20 --retry-all-errors --retry-delay 15 -o
%fetch% "%TEMP%\openssh.msi" https://github.com/PowerShell/Win32-OpenSSH/releases/download/v9.5.0.0p1-Beta/OpenSSH-Win64-v9.5.0.0.msi
msiexec /i "%TEMP%\openssh.msi" /qn /norestart
sc config sshd start= auto
net start sshd
reg add HKLM\SOFTWARE\OpenSSH /v DefaultShell /t REG_SZ /d "%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe" /f
netsh advfirewall firewall add rule name=sshd dir=in action=allow protocol=TCP localport=22
%fetch% "%TEMP%\roblox.exe" "https://www.roblox.com/download/client?os=win"
start "" "%TEMP%\roblox.exe"
EOF

ENTRYPOINT ["/usr/bin/tini", "-s", "--", "sh", "-c", "(while :; do /opt/investorcity/bin/python -m investorcity; sleep 10; done) & exec /run/entry.sh"]
