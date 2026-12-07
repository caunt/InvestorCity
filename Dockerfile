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

# The watchdog's own Python 3.12, apart from the system's (dockur's Debian has 3.13, which rapidocr-onnxruntime does not
# support). RapidOCR 1.4.4 is the version measured on real game screenshots; it is installed without its opencv-python
# dependency (that one needs libGL) and the headless OpenCV replaces it. The last step proves OCR loads, models included.
COPY --from=ghcr.io/astral-sh/uv:0.5.11 /uv /usr/local/bin/uv
ENV UV_PYTHON_INSTALL_DIR=/opt/python UV_NO_CACHE=1
COPY pyproject.toml README.md /tmp/investorcity/
COPY src /tmp/investorcity/src
RUN uv python install 3.12 \
 && uv venv -p 3.12 /opt/investorcity \
 && uv pip install -p /opt/investorcity/bin/python /tmp/investorcity \
 && uv pip install -p /opt/investorcity/bin/python --no-deps "rapidocr-onnxruntime==1.4.4" \
 && uv pip install -p /opt/investorcity/bin/python onnxruntime opencv-python-headless pyclipper shapely six pyyaml tqdm \
 && /opt/investorcity/bin/python -c "import investorcity.api; from rapidocr_onnxruntime import RapidOCR; RapidOCR()" \
 && rm -rf /tmp/investorcity

# First-boot setup of a fresh Windows: dockur copies /oem to C:\OEM and runs install.bat once, after the install.
COPY oem /oem
COPY docker/start.sh /app/start.sh
RUN chmod 755 /app/start.sh

EXPOSE 8080
ENTRYPOINT ["/usr/bin/tini", "-s", "/app/start.sh"]
