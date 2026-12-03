"""Bound a regex operation while keeping file access and result paging in the Broker."""

import marshal
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path

MATCH_TIMEOUT = 0.5
_MAX_INLINE_CASELESS_LITERAL = 64
_REGEX_META = frozenset(r"\.^$*+?{}[]()|")


def needs_regex_worker(pattern: str, fixed_strings: bool, ignore_case: bool) -> bool:
    return (
        not fixed_strings and not _REGEX_META.isdisjoint(pattern)
        or ignore_case and len(pattern) > _MAX_INLINE_CASELESS_LITERAL
    )


@contextmanager
def regex_worker(rx, signal):
    try:
        worker = RegexScan(rx.pattern, rx.flags, signal, MATCH_TIMEOUT)
    except (OSError, RuntimeError) as error:
        raise RegexStopped(f"Could not start the regex worker: {error}") from error
    try:
        yield worker
    finally:
        worker.close()


class RegexStopped(Exception):
    pass


class RegexScan:
    def __init__(self, pattern, flags, signal, timeout):
        self.signal = signal
        self.timeout = timeout
        self.deadline = None
        self.reason = None
        self.closed = threading.Event()
        self.lock = threading.Lock()
        self.process = subprocess.Popen(
            [sys.executable, "-I", "-S", str(Path(__file__).with_name("_regex_worker.py"))],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        )
        self.guard = threading.Thread(target=self._watch, name="regex search deadline")
        try:
            self.guard.start()
            # Acknowledge compilation before the first search budget starts.
            if self._exchange((pattern, int(flags)), timeout=5) is not True:
                raise RegexStopped("Regex worker failed to start.")
        except BaseException:
            self.close()
            raise

    def _watch(self):
        while not self.closed.wait(0.01):
            with self.lock:
                if self.signal.is_set():
                    self.reason = "File search cancelled."
                elif self.deadline is not None and time.monotonic() >= self.deadline:
                    self.reason = "Regex search timed out. Simplify the pattern or use fixed_strings=true."
                else:
                    continue
                self.process.kill()
                return

    def _set_timeout(self, seconds):
        with self.lock:
            self.deadline = None if seconds is None else time.monotonic() + seconds

    def _exchange(self, request, *, timeout, acknowledge=False):
        self._set_timeout(5 if acknowledge else timeout)
        try:
            marshal.dump(request, self.process.stdin)
            self.process.stdin.flush()
            if acknowledge:
                if marshal.load(self.process.stdout) != "matching":
                    raise RegexStopped("Regex worker failed to acknowledge the input.")
                self._set_timeout(timeout)
            while (response := marshal.load(self.process.stdout)) == "progress":
                self._set_timeout(timeout)
            return response
        except (EOFError, OSError, ValueError) as error:
            raise RegexStopped(self.reason or "Regex worker stopped before returning a result.") from error
        finally:
            self._set_timeout(None)

    def hits(self, operation, subject, *, batch):
        # Return the first hit without waiting for another one. Paging can stop here.
        limit = 1
        while True:
            spans = self._exchange((operation, subject, limit), timeout=self.timeout, acknowledge=operation != "more")
            yield from spans
            if len(spans) < limit:
                return
            operation, subject, limit = "more", None, batch

    def close(self):
        self.closed.set()
        if self.guard.ident is not None:
            self.guard.join()
        self.process.kill()
        self.process.wait()
        try:
            self.process.stdin.close()
        except OSError:
            # The child has exited. Discard any buffered input left on its closed pipe.
            pass
        finally:
            self.process.stdout.close()
