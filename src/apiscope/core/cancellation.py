"""Cooperative cancellation signal shared by synchronous execution services."""


class JobCanceledError(Exception):
    """Raised when a managed job should stop at a safe execution boundary."""
