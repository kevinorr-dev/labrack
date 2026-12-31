"""Signals: they end the command as a failure would, but never halfway through creating or destroying a guest."""
import contextlib
import signal

from . import Failure

_held = None  # the signals that came while deferred() was in force, or None when it isn't


class Interrupted(Failure):
    pass


def _on_signal(number, _):
    if _held is None:
        raise Interrupted(f"stopped by {signal.Signals(number).name}")
    _held.append(number)


def install(job):
    """A job on a node goes on when its connection is lost, so there SIGHUP says nothing."""
    for number in (signal.SIGTERM, signal.SIGINT):
        signal.signal(number, _on_signal)
    signal.signal(signal.SIGHUP, signal.SIG_IGN if job else _on_signal)


@contextlib.contextmanager
def deferred():
    """Hold signals back until the end of the block."""
    global _held
    outer, _held = _held, [] if _held is None else _held
    try:
        yield
    finally:
        came, _held = _held, outer
    if outer is None and came:
        _on_signal(came[0], None)
