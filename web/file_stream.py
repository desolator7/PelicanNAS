"""Messages and bounded byte copies between the web server and file service."""

import json

SOCKET = "/run/pelican-file-manager.sock"
MESSAGE_LIMIT = 128 * 1024
REPLY_LIMIT = 1024 * 1024
BLOCK = 256 * 1024


def read_message(stream, limit=MESSAGE_LIMIT):
    line = stream.readline(limit + 1)
    if len(line) > limit or not line.endswith(b"\n"):
        raise ValueError("Ungültige Dateianfrage.")
    value = json.loads(line)
    if not isinstance(value, dict):
        raise ValueError("Ungültige Dateianfrage.")
    return value


def message(value):
    return json.dumps(value).encode("ascii") + b"\n"


def copy_bytes(source, target, remaining):
    while remaining:
        block = source.read(min(BLOCK, remaining))
        if not block:
            raise EOFError("Die Dateiübertragung wurde unterbrochen.")
        target.write(block)
        remaining -= len(block)


class ChunkedArchive:
    """Write an unseekable ZIP as HTTP chunks, marking only a complete stream."""

    def __init__(self, stream):
        self.stream = stream

    def write(self, data):
        if data:
            self.stream.write(f"{len(data):x}\r\n".encode() + data + b"\r\n")
        return len(data)

    def flush(self):
        self.stream.flush()

    def finish(self):
        self.stream.write(b"0\r\n\r\n")
        self.flush()
