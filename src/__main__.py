"""python -m investorcity: the watchdog and its API, next to dockur's VM."""

import secrets

from . import logs
from .api import serve
from .config import Settings
from .game import Game
from .ocr import Ocr
from .vm import Agent, Guest, Vnc
from .watchdog import Watchdog


def main() -> None:
    logs.setup()
    cfg = Settings.from_env()
    agent = Agent(Guest(cfg.vm_host, cfg.vm_user, cfg.vm_password), cfg.agent_port)
    dog = Watchdog(cfg, agent, Game(cfg, Vnc(), agent, Ocr(cfg.ocr_threads)))
    token = cfg.api_token or secrets.token_urlsafe(24)
    if not cfg.api_token:
        logs.log.info("API token for this run: %s", token)
    serve(dog, cfg.api_port, token)
    dog.run()


if __name__ == "__main__":
    main()
