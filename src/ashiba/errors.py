"""Failures that identify the operation and the user's next action."""

__all__ = ["AshibaError", "SettingsError"]


class AshibaError(Exception):
    """A preparation failure that can be displayed without a traceback."""

    def __init__(self, operation: str, reason: str, next_action: str) -> None:
        self.operation = operation
        self.reason = reason
        self.next_action = next_action
        super().__init__(f"{operation}: {reason}. Next: {next_action}")


class SettingsError(AshibaError):
    """An invalid or missing consumer setting."""
