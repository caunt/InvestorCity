"""Exceptions that steer the watchdog."""


class WatchdogError(Exception):
    """Base class."""


class TaskFailedError(WatchdogError):
    """An in-game task could not be done: a target missing, a click not confirmed."""


class AmbiguousTargetError(TaskFailedError):
    """A target is on screen more than once and nothing says which one: never a guess."""


class TaskInterruptedError(WatchdogError):
    """The game was left mid-task, or tasks were paused: stop at once, count no failure."""

    def __str__(self) -> str:
        return f"INTERRUPTED: {super().__str__()}"


class SafetyStopError(WatchdogError):
    """Robux safety refused a click, or a purchase prompt followed one."""

    def __str__(self) -> str:
        return f"SAFETY: {super().__str__()}"


class AgentError(WatchdogError):
    """The desktop agent answered with an error."""


class AgentUnavailableError(AgentError):
    """The desktop agent can't be reached (Windows starting, agent not running)."""
