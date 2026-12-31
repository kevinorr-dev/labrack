"""Signals: they end an operation as a failure would, and don't end its recovery."""
import contextlib
import signal

from . import Failure

SIGNALS = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)


class Interrupted(Failure):
    pass


def on_signal(number, _):
    raise Interrupted(f"stopped by {signal.Signals(number).name}")


@contextlib.contextmanager
def uninterrupted():
    """Let recovery finish even when the signal that caused it is sent again."""
    # A handler that does nothing, because SIG_IGN would be inherited by every program recovery runs.
    before = [signal.signal(number, lambda *_: None) for number in SIGNALS]
    try:
        yield
    finally:
        for number, handler in zip(SIGNALS, before, strict=True):
            signal.signal(number, handler)
