"""Settings: from the environment (the container's, which dockur shares), with the values tuned live as defaults."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


def _env(name: str, default: str) -> str:
    value = os.environ.get(name, "").strip()
    return value or default


def _vm_host() -> str:
    # dockur writes the VM's address on its private network here (NAT mode: 172.30.0.2)
    explicit = os.environ.get("VM_HOST", "").strip()
    if explicit:
        return explicit
    try:
        return Path("/run/shm/qemu.ip").read_text().strip() or "172.30.0.2"
    except OSError:
        return "172.30.0.2"


@dataclass(frozen=True)
class Settings:
    # the game
    place_id: int = 70476134485723
    # where the watchdog keeps its log, state and failure evidence (inside the VM volume)
    state_dir: Path = Path("/storage/investorcity")
    # the VM: dockur's own USERNAME / PASSWORD are the Windows account the watchdog logs in with
    vm_host: str = "172.30.0.2"
    vm_user: str = "Docker"
    vm_password: str = ""
    agent_port: int = 47001
    monitor_socket: Path = Path("/run/shm/monitor.sock")
    # HTTP API (disabled without a token)
    api_port: int = 8080
    api_token: str = ""
    # OCR runs in the container, on cores the VM leaves idle
    ocr_threads: int = 4

    # timings (minutes unless named otherwise)
    poll_seconds: float = 15
    reconnect_grace_min: float = 3      # after a disconnect, give Roblox's own auto-rejoin this long
    join_timeout_min: float = 5         # after launching / "Joining game", wait this long for "Connection accepted"
    other_device_retry_min: float = 1   # kicked by another device: wait this long, then reconnect once
    other_device_recheck_sec: float = 60  # kicked again within this many seconds of reconnecting -> long pause
    other_device_pause_min: float = 60  # the long pause
    log_silence_min: float = 15         # Roblox logs every ~2 min even on an error screen; silence means hung
    anti_idle_min: float = 10           # 0 disables. Roblox kicks after 20 min without input
    backoff_min: tuple[float, ...] = (0, 2, 5, 10, 20, 30)
    click_timeout_sec: float = 12       # how long a click has to show its effect (the UI is slow at this VM's frame rate)
    click_lock_hours: float = 24        # Robux safety lock after a purchase prompt / gift dialog follows one of our clicks
    workers_hire_timeout_min: float = 15  # per position: how long to keep drawing applicants for one good enough

    # what the in-game tasks do
    collect_offline_earnings: bool = True
    use_income_boosts: bool = True      # use ONE Income Boost from stock at every anti-idle tick (a boost lasts 5 min)

    # Roblox settings written before every launch (no GPU here: every frame costs CPU)
    roblox_fps_cap: int = 30
    roblox_quality: int = 1
    roblox_volume: float = 0

    @classmethod
    def from_env(cls) -> Settings:
        return cls(
            place_id=int(_env("PLACE_ID", str(cls.place_id))),
            state_dir=Path(_env("STATE_DIR", str(cls.state_dir))),
            vm_host=_vm_host(),
            vm_user=_env("USERNAME", cls.vm_user),
            vm_password=os.environ.get("PASSWORD", ""),
            agent_port=int(_env("AGENT_PORT", str(cls.agent_port))),
            monitor_socket=Path(_env("MONITOR_SOCKET", str(cls.monitor_socket))),
            api_port=int(_env("API_PORT", str(cls.api_port))),
            api_token=os.environ.get("API_TOKEN", "").strip(),
            ocr_threads=int(_env("OCR_THREADS", str(cls.ocr_threads))),
            use_income_boosts=_env("USE_INCOME_BOOSTS", "1") not in ("0", "false", "no"),
            collect_offline_earnings=_env("COLLECT_OFFLINE_EARNINGS", "1") not in ("0", "false", "no"),
        )
