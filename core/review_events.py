"""Per-review progress. Never send model messages, prompts, or raw tool arguments."""
from contextlib import contextmanager
from contextvars import ContextVar
from threading import Lock
from time import monotonic

_sink = ContextVar("dispatch_events", default=None)


@contextmanager
def capture(publish):
    started = monotonic()
    events = []
    lock = Lock()

    def send(kind, **fields):
        with lock:
            item = dict(kind=kind, ms=int((monotonic() - started) * 1000), **fields)
            events.append(item)
            publish(item)

    token = _sink.set(send)
    try:
        yield events
    finally:
        _sink.reset(token)


def current_sink():
    return _sink.get()
