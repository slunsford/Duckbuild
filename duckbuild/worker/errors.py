class RunError(Exception):
    """A run can't go ahead; the message is shown on the run page."""


class Blocked(RunError):
    """The service account isn't set up for the run: something it reads is missing. Found before dbt starts, so
    the run ends as blocked, with the reconcile operations that would fix it."""


class Cancelled(Exception):
    """Someone cancelled the run while it waited, on flights or for its turn to write."""
