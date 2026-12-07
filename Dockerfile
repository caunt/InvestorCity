# InvestorCity: dockur's Windows VM + the watchdog and its HTTP API, in one image.
# CI builds it on every push and whenever dockurr/windows publishes a new version (BASE pins the exact digest).
ARG BASE=docker.io/dockurr/windows:latest
FROM ${BASE}

# The VM, as tuned live (2026-12-06): Tiny11 Core, the lightest Windows Roblox runs on; 8 cores and 16 GB; a Skylake CPU
# with VMX and Hyper-V enlightenments (they need the hypervisor bit visible). There is no GPU, so every frame is drawn
# by the CPU: cores are what buys FPS. (dockur v6 ignores "-cpu" in ARGUMENTS; CPU_MODEL / CPU_FLAGS replace it.)
ENV VERSION="core11" \
    RAM_SIZE="16G" \
    CPU_CORES="8" \
    CPU_MODEL="Skylake-Client" \
    CPU_FLAGS="vmx=on,hle=off,rtm=off" \
    VM="Y" \
    VMX="Y" \
    HV="Y" \
    HOST_PORTS="8080" \
    API_PORT="8080" \
    STATE_DIR="/storage/investorcity"

RUN apt-get update \
 && apt-get install -y --no-install-recommends python3-venv \
 && rm -rf /var/lib/apt/lists/*

# RapidOCR is installed without its opencv-python dependency (that one needs libGL); the headless OpenCV replaces it.
COPY pyproject.toml README.md /tmp/investorcity/
COPY src /tmp/investorcity/src
RUN python3 -m venv /opt/investorcity \
 && /opt/investorcity/bin/pip install --no-cache-dir /tmp/investorcity \
 && /opt/investorcity/bin/pip install --no-cache-dir --no-deps "rapidocr-onnxruntime>=1.4.4" \
 && /opt/investorcity/bin/pip install --no-cache-dir onnxruntime opencv-python-headless pyclipper shapely six pyyaml tqdm \
 && /opt/investorcity/bin/python -c "import rapidocr_onnxruntime, investorcity.api" \
 && rm -rf /tmp/investorcity

# First-boot setup of a fresh Windows: dockur copies /oem to C:\OEM and runs install.bat once, after the install.
COPY oem /oem
COPY docker/start.sh /app/start.sh
RUN chmod 755 /app/start.sh

EXPOSE 8080
ENTRYPOINT ["/usr/bin/tini", "-s", "/app/start.sh"]
