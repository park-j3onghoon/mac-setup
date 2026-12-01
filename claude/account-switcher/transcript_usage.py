"""Project counters from large JSONL records without retaining their message bodies."""
import json
import re

TOKEN = re.compile(rb'\s+|[{}\[\]:,"]|[^\s{}\[\]:,"]+')
STRING_DELIMITER = re.compile(rb'["\\]')


class LimitText:
    """Recognize the two Claude limit phrases across bounded text fragments."""
    def __init__(self):
        self.tail = b''
        self.hit = self.matched = False

    def feed(self, data):
        if self.matched:
            return
        for i, line in enumerate(data.lower().split(b'\n')):
            if i:
                self.tail, self.hit = b'', False
            sample = self.tail + line
            start = sample.find(b'hit your ')
            if b'usage limit reached' in sample or (b'limit' in sample if self.hit else
                    start >= 0 and b'limit' in sample[start + 9:]):
                self.matched = True
                return
            self.hit |= start >= 0
            self.tail = sample[-19:]


LIMIT_CONTENT = object()


def tokens(stream, size, *, limit_text=False):
    string = escape = False
    value = bytearray()
    phrase = None
    while size:
        block = stream.read(min(size, 32768))
        if not block:
            raise ValueError('Incomplete usage record')
        size -= len(block)
        pos = 0
        while pos < len(block):
            if string:
                if escape:
                    piece = block[pos:pos + 1]
                    pos += 1
                    escape = False
                else:
                    mark = STRING_DELIMITER.search(block, pos)
                    stop = mark.end() if mark else len(block)
                    piece = block[pos:stop]
                    pos = stop
                    if mark:
                        escape = mark.group() == b'\\'
                        string = escape
                if phrase is not None:
                    phrase.feed(piece)
                value.extend(piece[:max(0, 4096 - len(value))])
                if not string:
                    yield (bytes(value) if len(value) < 4096 else b'"usage limit reached"'
                           if phrase and phrase.matched else b'""')
                    phrase = None
                    value.clear()
                continue
            match = TOKEN.match(block, pos)
            piece = match.group()
            pos = match.end()
            if piece[:1] not in b'{}[]:," \t\r\n':
                value.extend(piece[:max(0, 4096 - len(value))])
                continue
            if value:
                yield bytes(value)
                value.clear()
            if piece == b'"':
                string = True
                phrase = LimitText() if limit_text else None
                value.extend(piece)
            elif not piece.isspace():
                yield piece
    if string:
        raise ValueError('Incomplete string in usage record')
    if value:
        yield bytes(value)


def project(stream, size, fields=(), *, error_record=False):
    source = iter(tokens(stream, size, limit_text=error_record))

    def skip_container():
        depth = 1
        while depth:
            item = next(source)
            depth += (item in (b'{', b'[')) - (item in (b'}', b']'))

    def content_blocks():
        phrase = LimitText()
        token = next(source)
        while token != b']':
            if token == b'{':
                text = read_object({'text': None}).get('text')
                if isinstance(text, str):
                    phrase.feed(text.encode('utf-8', 'replace'))
            elif token == b'[':
                skip_container()
            token = next(source)
            if token == b',':
                token = next(source)
            elif token != b']':
                raise ValueError('Invalid content list')
        return [{'text': 'usage limit reached'}] if phrase.matched else []

    def read_object(wanted):
        result = {}
        token = next(source)
        while token != b'}':
            if not token.startswith(b'"') or next(source) != b':':
                raise ValueError('Invalid usage record')
            key = json.loads(token)
            value = next(source)
            if key in wanted and isinstance(wanted[key], dict) and value == b'{':
                result[key] = read_object(wanted[key])
            elif wanted.get(key) is LIMIT_CONTENT and value == b'[':
                result[key] = content_blocks()
            elif value in (b'{', b'['):
                skip_container()
            elif key in wanted:
                result[key] = json.loads(value)
            token = next(source)
            if token == b',':
                token = next(source)
            elif token != b'}':
                raise ValueError('Invalid usage record')
        return result

    try:
        if next(source) != b'{':
            raise ValueError('Expected a usage object')
        if error_record:
            schema = dict.fromkeys(('type', 'uuid', 'timestamp', 'apiError', 'error', 'isApiErrorMessage'))
            schema['message'] = {'stop_reason': None, 'content': LIMIT_CONTENT}
        else:
            schema = {'type': None, 'timestamp': None,
                      'message': {'model': None, 'id': None, 'usage': dict.fromkeys(fields)}}
        result = read_object(schema)
        if next(source, None) is not None:
            raise ValueError('Trailing data in usage record')
        return result
    except StopIteration as error:
        raise ValueError('Incomplete usage record') from error
