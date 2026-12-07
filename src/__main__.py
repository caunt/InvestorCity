"""Entry point: python -m investorcity (started by the image next to dockur)."""

from __future__ import annotations

import logging

from . import __version__
from .config import Settings
from .logs import setup
from .store import Store
from .vm import Vm
from .watchdog import Watchdog

log = logging.getLogger("investorcity")


def main() -> None:
    cfg = Settings.from_env()
    setup(cfg.state_dir)
    log.info("InvestorCity %s; VM %s as %s.", __version__, cfg.vm_host, cfg.vm_user)
    store = Store(cfg.state_dir)
    vm = Vm(cfg.monitor_socket, cfg.vm_host, cfg.vm_user, cfg.vm_password, cfg.agent_port)
    dog = Watchdog(cfg, store, vm)
    if cfg.api_token:
        from .api import serve_in_background

        serve_in_background(dog, cfg.api_port, cfg.api_token)
    else:
        log.info("API off: no API_TOKEN.")
    dog.run()


if __name__ == "__main__":
    main()
