#!/usr/bin/python3 -I
import argparse
import fcntl
from html import escape
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import re
import subprocess
import sys


def main():
    parser = argparse.ArgumentParser(description='Name this cmux tab or label local HTML with its workspace and tab names.')
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument('task', nargs='?', type=clean_title)
    action.add_argument('--html', type=Path, nargs='+', metavar='FILE')
    parser.add_argument('--card', type=clean_title, help='Linear issue title')
    args = parser.parse_args()
    if args.html and args.card:
        parser.error('--card requires a task')
    surface = os.environ.get('CMUX_SURFACE_ID')
    if not surface:
        parser.error('CMUX_SURFACE_ID is missing. Run this inside the target cmux terminal.')

    try:
        with open(__file__, 'rb') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            workspace, tab, others = read_tabs(surface)
            title = tab['title']
            if args.task:
                title = choose_title(args.task, args.card, others)
                run_cmux('rename-tab', '--workspace', workspace['id'], '--surface', tab['id'], '--title', title)
        for path in args.html or ():
            label_report(path, workspace['title'], title)
        print(title)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        sys.exit(f'cmux-session: {error}')


def clean_title(value):
    title = ' '.join(value.split())
    if not title or re.search(r'[\x00-\x1f\x7f-\x9f]', title):
        raise argparse.ArgumentTypeError('Expected a nonempty title without control characters')
    return title


def read_tabs(surface):
    tree = json.loads(run_cmux('--id-format', 'both', '--json', 'tree', '--all'))
    current = None
    others = set()
    for window in tree['windows']:
        for workspace in window['workspaces']:
            for pane in workspace['panes']:
                for tab in pane['surfaces']:
                    if tab['type'] != 'terminal':
                        continue
                    if tab['id'].lower() == surface.lower():
                        current = workspace, tab
                    else:
                        others.add(tab['title'])
    if current is None:
        raise ValueError(f'No cmux terminal for CMUX_SURFACE_ID={surface}')
    return *current, others


def run_cmux(*args):
    return subprocess.run(['cmux', *args], check=True, text=True, stdout=subprocess.PIPE, timeout=10).stdout


def choose_title(task, card, others):
    if card and card not in others:
        return card
    base = f'{card} - {task}' if card else task
    title = base
    number = 2
    while title in others:
        title = f'{base} ({number})'
        number += 1
    return title


def label_report(path, workspace, title):
    if path.suffix.lower() not in ('.html', '.htm'):
        raise ValueError(f'Expected a local HTML report: {path}')
    original = path.read_bytes().decode('utf-8')
    positions = ReportPositions(original)
    name = escape(title)
    banner = ('<div data-cmux-session style="background:#eff6ff;color:#17365d;padding:8px 12px;'
              'margin:0 0 16px;font:14px/1.5 system-ui,sans-serif;overflow-wrap:anywhere">'
              f'cmux 워크스페이스 <strong>{escape(workspace)}</strong>, 탭 <strong>{name}</strong></div>')
    body = original[positions.content:]
    head = original[:positions.content]
    previous = re.match(r'<div data-cmux-session [^>]*>(?:cmux 워크스페이스 <strong>[^<]*</strong>, 탭|cmux 세션) '
                        r'<strong>([^<]*)</strong></div>', body)
    if previous:
        body = body[previous.end():]
    if positions.title is None:
        head = head[:positions.head_end] + f'<title>[{name}]</title>' + head[positions.head_end:]
    else:
        rest = head[positions.title:]
        if previous:
            old_prefix = f'[{previous[1]}]'
            if rest.startswith(old_prefix):
                rest = rest[len(old_prefix):].removeprefix(' ')
        prefix = f'[{name}]' if rest.lower().startswith('</title>') else f'[{name}] '
        head = head[:positions.title] + prefix + rest
    updated = head + banner + body
    if updated != original:
        path.write_bytes(updated.encode('utf-8'))


class ReportPositions(HTMLParser):
    def __init__(self, source):
        super().__init__()
        self.lines = source.split('\n')
        self.title = self.head_end = self.content = None
        self.metadata = None
        self.feed(source)
        self.close()
        if self.content is None:
            raise ValueError('Expected <body> or visible HTML content')
        if self.head_end is None:
            self.head_end = self.content

    def position(self):
        line, column = self.getpos()
        return sum(map(len, self.lines[:line - 1])) + line - 1 + column

    def handle_starttag(self, tag, attrs):
        if self.content is not None or self.metadata:
            return
        if tag in ('title', 'script', 'style', 'noscript', 'template'):
            self.metadata = tag
        if tag == 'title':
            self.title = self.position() + len(self.get_starttag_text())
        elif tag == 'body':
            if self.head_end is None:
                self.head_end = self.position()
            self.content = self.position() + len(self.get_starttag_text())
        elif not self.metadata and tag not in ('html', 'head', 'meta', 'base', 'link'):
            self.content = self.position()

    def handle_endtag(self, tag):
        if tag == self.metadata:
            self.metadata = None
        if tag == 'head':
            self.head_end = self.position()

    def handle_data(self, data):
        if self.content is None and not self.metadata and data.lstrip('\ufeff').strip():
            self.content = self.position()


if __name__ == '__main__':
    main()
