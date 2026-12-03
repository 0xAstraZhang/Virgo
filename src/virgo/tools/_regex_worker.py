"""CPU-only Python re scanner. Input and replies use the calling interpreter's marshal format."""

import marshal
import re
import sys
from itertools import islice

_LINE_END = re.compile(r"\r\n|[\r\n\v\f\x1c-\x1e\x85\u2028\u2029]")


def _with_progress(items, reply):
    # A dense source line can have millions of cheap hits but only one visible
    # row. Send progress independently of the page's next eligible match.
    items = iter(items)
    while True:
        yield from islice(items, 2048)
        item = next(items, None)
        if item is None:
            return
        reply("progress")
        yield item


def _covered_hits(text, hits):
    """Send only hits that cover a new source line; the Broker formats the lines."""
    next_line = 0
    for match in hits:
        last = max(match.start(), match.end() - 1)
        if last >= next_line:
            yield match.span()
            end = _LINE_END.search(text, last)
            if end is None or end.end() == len(text):
                break
            next_line = end.end()


def scan():
    reader, writer = sys.stdin.buffer, sys.stdout.buffer

    def reply(value):
        marshal.dump(value, writer)
        writer.flush()

    pattern, flags = marshal.load(reader)
    rx = re.compile(pattern, flags)
    reply(True)
    hits = iter(())
    while True:
        operation, subject, limit = marshal.load(reader)
        if operation in ("lines", "log_lines"):
            # Saved log rows have already been split on LF by the Broker.
            lines = subject if operation == "log_lines" else subject.decode("utf-8", errors="replace").splitlines()
            hits = (
                (number, match.span())
                for number, line in _with_progress(enumerate(lines), reply)
                if (match := rx.search(line))
            )
        elif operation in ("text", "covered"):
            matches = _with_progress(rx.finditer(subject), reply)
            hits = _covered_hits(subject, matches) if operation == "covered" else (m.span() for m in matches)
        elif operation != "more":
            raise ValueError("Unknown regex operation")
        if operation != "more":
            reply("matching")
        reply(list(islice(hits, limit)))


if __name__ == "__main__":
    scan()
