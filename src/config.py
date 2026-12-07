"""Settings, from the container's environment (shared with dockur)."""

import os
from dataclasses import dataclass, field
from pathlib import Path


def _env(name: str, default: str) -> str:
    return os.environ.get(name, "").strip() or default


def _vm_host() -> str:
    try:
        return _env("VM_HOST", Path("/run/shm/qemu.ip").read_text().strip())  # written by dockur
    except OSError:
        return _env("VM_HOST", "172.30.0.2")


@dataclass(frozen=True)
class Settings:
    place_id: int = 70476134485723
    state_dir: Path = Path("/storage/investorcity")
    vm_host: str = "172.30.0.2"
    vm_user: str = "Docker"
    vm_password: str = ""
    agent_port: int = 47001
    monitor_socket: Path = Path("/run/shm/monitor.sock")
    api_port: int = 8080
    api_token: str = ""
    ocr_threads: int = 4

    poll_seconds: float = 15
    reconnect_grace_min: float = 3  # Roblox's own rejoin gets this long after a disconnect
    join_timeout_min: float = 5
    other_device_retry_min: float = 1
    other_device_recheck_sec: float = 60  # kicked again this soon after reconnecting: long pause
    other_device_pause_min: float = 60
    log_silence_min: float = 15  # Roblox logs every ~2 min even on an error screen
    anti_idle_min: float = 10  # Roblox kicks after 20 idle minutes
    backoff_min: tuple[float, ...] = (0, 2, 5, 10, 20, 30)
    click_timeout_sec: float = 12
    click_lock_hours: float = 24
    hire_timeout_min: float = 15

    use_income_boosts: bool = True
    roblox: dict[str, float] = field(default_factory=lambda: {"fps": 30, "quality": 1, "volume": 0})

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(
            place_id=int(_env("PLACE_ID", str(cls.place_id))),
            state_dir=Path(_env("STATE_DIR", str(cls.state_dir))),
            vm_host=_vm_host(),
            vm_user=_env("USERNAME", cls.vm_user),
            vm_password=os.environ.get("PASSWORD", ""),
            api_port=int(_env("API_PORT", str(cls.api_port))),
            api_token=_env("API_TOKEN", ""),
            ocr_threads=int(_env("OCR_THREADS", str(cls.ocr_threads))),
            use_income_boosts=_env("USE_INCOME_BOOSTS", "1") not in {"0", "false", "no"},
        )
