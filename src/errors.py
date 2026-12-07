"""Errors that steer the watchdog: a task that failed, the game left mid-task, a Robux safety stop."""


class WatchdogError(Exception):
    """Base class."""


class TaskFailed(WatchdogError):
    """An in-game task could not be done (a target missing, a click not confirmed, ...)."""


class AmbiguousTarget(TaskFailed):
    """A text is on screen more than once and nothing says which one is meant: never a guess."""


class Interrupted(WatchdogError):
    """The game was left mid-task (kicked, disconnected) or tasks were paused: stop right there, count no failure."""

    def __str__(self) -> str:
        return f"INTERRUPTED: {super().__str__()}"


class SafetyStop(WatchdogError):
    """Robux safety: a click was refused, or a purchase prompt / gift dialog appeared after one of our clicks."""

    def __str__(self) -> str:
        return f"SAFETY: {super().__str__()}"


class AgentError(WatchdogError):
    """The desktop agent in Windows answered with an error."""


class AgentUnavailable(AgentError):
    """The desktop agent can't be reached (Windows still starting, agent not running yet)."""
