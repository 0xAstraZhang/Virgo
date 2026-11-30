"""Run blocking test clients in a joinable worker with bounded teardown."""

import threading
from concurrent.futures import Future
from contextlib import contextmanager


@contextmanager
def in_worker(call, *, name, timeout):
    result = Future()

    def run():
        try:
            result.set_result(call())
        except BaseException as error:
            result.set_exception(error)

    worker = threading.Thread(target=run, name=name, daemon=True)
    worker.start()
    try:
        yield result
    finally:
        worker.join(timeout)
        assert not worker.is_alive(), f"{name} survived teardown"
