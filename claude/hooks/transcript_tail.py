"""Claude JSONL 기록의 끝부터 필요한 객체까지만 읽는다."""

import json
import os


def reverse_lines(stream, end=None):
    offset = stream.seek(0, os.SEEK_END) if end is None else end
    fragments = []
    while offset:
        size = min(offset, 64 * 1024)
        offset -= size
        stream.seek(offset)
        rows = stream.read(size).split(b'\n')
        fragments.append(rows.pop())
        if rows:
            line = b''.join(reversed(fragments))
            fragments = [rows.pop(0)]
            yield line
            yield from reversed(rows)
    if fragments:
        yield b''.join(reversed(fragments))


def reverse_entries(path, end=None):
    with open(path, 'rb') as stream:
        for line in reverse_lines(stream, end):
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if isinstance(entry, dict):
                yield entry
