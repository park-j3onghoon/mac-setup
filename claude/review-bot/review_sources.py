"""Read-only MCP server for a review's local knowledge and the owners' local clones.

Git reads the local default branch after fast-forwarding it to the remote, or a named branch or tag in a
temporary worktree fetched just before the read."""
from __future__ import annotations

import contextlib
import argparse
import json
from pathlib import Path
import re
import subprocess
import sys


CONFIG = Path(__file__).resolve().parents[2] / 'private/claude/review-sources.json'
NAME = re.compile(r'[a-zA-Z0-9][a-zA-Z0-9._-]*')
GITHUB_ORIGIN = re.compile(r'(?:https://github\.com/|git@github\.com:|ssh://git@github\.com(?::22)?/)'
                           r'([\w.-]+)/([\w.-]+?)(?:\.git)?/?', re.I)
PRIVATE_NAME = re.compile(r'secret|credential|passwd|password|^id_(rsa|ed25519|ecdsa|dsa)|kubeconfig|'
                          r'token\.json|service.account|^\.env|^\.?(aws|ssh|gnupg|git|docker|kube|config|netrc|'
                          r'npmrc|pypirc|gitconfig|gitmodules|mcp\.json|authinfo|htpasswd)$|'
                          r'\.(pem|key|p12|pfx|jks|keystore|kdbx)$', re.I)
PRIVATE_VALUE = re.compile(r'-----BEGIN [\w ]*PRIVATE KEY-----|github_pat_|gh[pousr]_[A-Za-z0-9]{20,}|'
                           r'sk-ant-|xox[abpr]-|AKIA[0-9A-Z]{16}')
STRING = {'type': 'string'}
SOURCE = {'type': 'string', 'description': 'knowledge or git/<repository>. A missing repository is cloned '
          'from the configured organization.'}
REF = {'branch': STRING, 'tag': STRING}
PAGE = {'offset': {'type': 'integer', 'minimum': 0}}


def tool(name, description, fields, required=()):
    return {'name': name, 'description': description, 'annotations': {'readOnlyHint': True},
            'inputSchema': {'type': 'object', 'properties': fields, 'required': list(required),
                            'additionalProperties': False}}


TOOLS = [
    tool('list_sources', 'List approved local knowledge and Git repository names.', {}),
    tool('find_files', 'List paths containing a text fragment. Git defaults to the default branch updated to the '
         'remote. Use branch or tag to read a named revision. Each page has up to 200 paths.',
         {'source': SOURCE, 'contains': STRING, **REF, **PAGE}, ['source']),
    tool('read_file', 'Read up to 200 lines of a source file. Use the same source and ref as find_files.',
         {'source': SOURCE, 'path': STRING, **REF, **PAGE}, ['source', 'path']),
]


def safe_path(name):
    path = Path(name)
    return (name and path.as_posix() == name and not path.is_absolute()
            and all(p != '..' and not PRIVATE_NAME.search(p) for p in path.parts)
            and not any(ord(c) < 32 for c in name))


class Sources:
    def __init__(self, config, stack):
        self.config = config
        self.stack = stack
        self.snapshots = {}
        self.clones = {}
        self.catalog = None

    def approved_origin(self, clone, name):
        from review_bot import git
        url = git(clone, 'remote', 'get-url', 'origin', check=False).stdout.strip()
        origin = GITHUB_ORIGIN.fullmatch(url)
        return (origin and origin[1].casefold() in {o.casefold() for o in self.config['allowed_owners']}
                and origin[2].casefold() == name.casefold())

    def available(self):
        if self.catalog is not None:
            return self.catalog
        from review_bot import clone_path
        knowledge = Path(self.config['knowledge']).expanduser()
        if not knowledge.is_dir():
            raise ValueError('등록한 지식 디렉토리를 확인할 수 없음')
        catalog = {'knowledge': knowledge}
        for owner in self.config['allowed_owners']:
            # 리뷰 PR의 메인 클론과 같은 자리(~/{owner 소문자}/{repo})다.
            folder = clone_path(f'{owner}/x').parent
            for clone in sorted(folder.iterdir()) if folder.is_dir() else ():
                if (not NAME.fullmatch(clone.name) or clone.is_symlink() or f'git/{clone.name}' in catalog
                        or not (clone / '.git').is_dir() or (clone / '.git').is_symlink()):
                    continue
                if self.approved_origin(clone, clone.name):
                    catalog['git/' + clone.name] = clone
        self.catalog = catalog
        return catalog

    def snapshot(self, clone, branch, tag):
        from review_bot import git, reference_checkout, refresh_default_branch
        key = (clone, branch, tag)
        if key not in self.snapshots:
            if branch is None and tag is None:
                sha, synced = refresh_default_branch(clone)
                revision = sha if synced else f'{sha} (로컬 기본 브랜치에 로컬 변경이 있어 원격 최신 커밋을 읽음)'
                tree = clone
            else:
                tree = self.stack.enter_context(reference_checkout(clone, branch=branch, tag=tag))
                sha = revision = git(tree, 'rev-parse', 'HEAD').stdout.strip()
            records = git(tree, '-c', 'core.quotePath=false', 'ls-tree', '-rz', sha).stdout.split('\0')
            blobs = {}
            for record in filter(None, records):
                meta, path = record.split('\t', 1)
                mode, kind, oid = meta.split()
                if mode in ('100644', '100755') and kind == 'blob' and safe_path(path):
                    blobs[path] = oid
            self.snapshots[key] = (revision, blobs)
        return self.snapshots[key]

    def call(self, name, args):
        schema = next((t['inputSchema'] for t in TOOLS if t['name'] == name), None)
        if (not schema or not isinstance(args, dict) or set(args) - schema['properties'].keys()
                or set(schema['required']) - args.keys()):
            raise ValueError('도구 이름과 허용된 인자를 확인하세요')
        if any(not isinstance(v, str) or len(v) > 2048 for k, v in args.items() if k != 'offset'):
            raise ValueError('문자열 인자를 확인하세요')
        offset = args.get('offset', 0)
        if type(offset) != int or offset < 0:
            raise ValueError('offset은 0 이상의 정수입니다')
        sources = self.available()
        if name == 'list_sources':
            return sorted(sources)
        source, branch, tag = args['source'], args.get('branch'), args.get('tag')
        if branch is not None and tag is not None:
            raise ValueError('등록한 source와 branch 또는 tag 하나를 지정하세요')
        root = sources.get(source) or self.clones.get(source)
        if root is None:
            prefix, sep, repo = source.partition('/')
            owner = next(iter(self.config['allowed_owners']), '')
            if prefix != 'git' or not sep or not NAME.fullmatch(repo) or not NAME.fullmatch(owner):
                raise ValueError('등록된 source 또는 허용된 조직의 저장소 이름을 지정하세요')
            from review_bot import clone_path, clone_repo
            root = clone_path(f'{owner}/{repo}')
            if not root.exists():
                clone_repo(f'{owner}/{repo}', root)
            if not self.approved_origin(root, repo):
                raise ValueError('요청한 저장소와 clone의 origin이 일치하지 않습니다')
            self.clones[source] = root
        knowledge = source == 'knowledge'
        if knowledge:
            if branch is not None or tag is not None:
                raise ValueError('지식 문서는 현재 로컬 파일을 읽습니다')
            revision = 'local'
        else:
            revision, blobs = self.snapshot(root, branch, tag)
        if name == 'find_files':
            if knowledge:
                paths = (p.relative_to(root).as_posix() for p in root.rglob('*.md')
                         if p.is_file() and p.resolve() == p.absolute())
            else:
                paths = blobs.keys()
            fragment = args.get('contains', '').casefold()
            paths = sorted(p for p in paths if safe_path(p) and fragment in p.casefold())
            rows = paths[offset:offset + 200]
            total = len(paths)
        else:
            path = args['path']
            if not safe_path(path):
                raise ValueError('읽기 가능한 상대 파일 경로를 지정하세요')
            if knowledge:
                file = root / path
                if (file.suffix != '.md' or file.resolve() != file.absolute() or not file.is_file()
                        or file.stat().st_size > 4_000_000):
                    raise ValueError('읽기 가능한 지식 문서를 찾을 수 없음')
                content = file.read_text()
            else:
                from review_bot import git
                oid = blobs.get(path)
                if not oid or int(git(root, 'cat-file', '-s', oid).stdout) > 4_000_000:
                    raise ValueError('해당 ref에서 읽기 가능한 파일을 찾을 수 없음')
                content = git(root, 'cat-file', 'blob', oid).stdout
            if '\0' in content or PRIVATE_VALUE.search(content):
                raise ValueError('보호된 내용이 들어 있는 파일은 제공하지 않습니다')
            lines = content.splitlines()
            rows = lines[offset:offset + 200]
            total = len(lines)
            if sum(map(len, rows)) > 100_000:
                raise ValueError('텍스트 페이지의 최대 크기를 초과했습니다')
        return {'source': source, 'revision': revision, 'offset': offset, 'rows': rows,
                'next_offset': offset + len(rows) if total > offset + len(rows) else None}


def serve(config, reader, writer):
    with contextlib.ExitStack() as stack:
        sources = Sources(config, stack)
        for line in reader:
            message = json.loads(line)
            if 'id' not in message:
                continue
            reply = {'jsonrpc': '2.0', 'id': message['id']}
            method = message.get('method')
            if method == 'initialize':
                version = message.get('params', {}).get('protocolVersion')
                if version not in ('2024-11-05', '2025-03-26', '2025-06-18', '2025-11-25'):
                    version = '2025-06-18'
                reply['result'] = {'protocolVersion': version, 'capabilities': {'tools': {}},
                                   'serverInfo': {'name': 'review-sources', 'version': '1'}}
            elif method == 'tools/list':
                reply['result'] = {'tools': TOOLS}
            elif method == 'ping':
                reply['result'] = {}
            elif method == 'tools/call':
                params = message.get('params', {})
                try:
                    result = sources.call(params['name'], params.get('arguments', {}))
                    text, failed = json.dumps(result, ensure_ascii=False), False
                except (ValueError, KeyError, OSError, subprocess.SubprocessError) as error:
                    # Git stderr can include authenticated URLs, and OS errors disclose host paths.
                    text = str(error) if type(error) is ValueError else '요청한 자료나 원격 ref를 확인할 수 없음'
                    failed = True
                reply['result'] = {'content': [{'type': 'text', 'text': text}], 'isError': failed}
            else:
                reply['error'] = {'code': -32601, 'message': 'Method not found'}
            print(json.dumps(reply, ensure_ascii=False), file=writer, flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--owner')
    owner = parser.parse_args().owner
    config = json.loads(CONFIG.read_text())
    if owner:
        if owner.casefold() not in {value.casefold() for value in config['allowed_owners']}:
            parser.error('등록된 저장소 소유자를 지정하세요')
        config['allowed_owners'] = [owner]
    serve(config, sys.stdin, sys.stdout)
