"""Read-only MCP server for a review's local knowledge and the owners' local clones.

Git reads the local default branch after fast-forwarding it to the remote, or a named branch or tag in a
temporary worktree fetched just before the read."""
from __future__ import annotations

import contextlib
import argparse
import datetime
import json
from pathlib import Path
import re
import subprocess
import sys
from urllib.parse import urlencode
from urllib.error import HTTPError
from urllib.request import Request, urlopen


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


LOG_TOOLS = [
    tool(name, description + ' For this repository only. Use a literal method or event name in contains, '
         '1 to 1440 minutes, optional ISO 8601 end with time zone. Last seven days only. '
         'Optional true_flag matches a configured boolean field in body.',
         {'minutes': STRING, 'contains': STRING, 'end': STRING, 'true_flag': STRING}, ['minutes', 'contains'])
    for name, description in [('count_logs', 'Count matching production log lines.'),
                              ('read_logs', 'Read up to 20 masked JSON log entries. Missing fields may be redacted.')]
]


def log_ready(target):
    request = Request(target['url'] + '/loki/api/v1/labels?since=1m', headers={'X-Scope-OrgID': target['namespace']})
    try:
        with urlopen(request, timeout=7) as response:
            return json.loads(response.read(65536)).get('status') == 'success'
    except (OSError, ValueError):
        return False


def query_logs(target, args, name):
    minutes = int(args['minutes'])
    text = args['contains']
    now = datetime.datetime.now(datetime.timezone.utc)
    end = datetime.datetime.fromisoformat(args['end'].replace('Z', '+00:00')) if args.get('end') else now
    if (not 1 <= minutes <= 1440 or not end.tzinfo or end > now
            or end - datetime.timedelta(minutes=minutes) < now - datetime.timedelta(days=7)
            or not re.fullmatch(r'[A-Za-z][A-Za-z0-9_.]{1,99}', text)):
        raise ValueError('최근 일주일 안에서 최대 하루와 메서드 또는 이벤트 이름을 지정하세요')
    stream = '{app=' + json.dumps(target['app']) + '} |= ' + json.dumps(text, ensure_ascii=False)
    if 'true_flag' in args:
        flag = args['true_flag']
        if flag not in target.get('safe_flags', []):
            raise ValueError('허용되지 않은 필드입니다')
        stream += f' | json selected="body.{flag}" | __error__="" | selected="true"'
    if name == 'count_logs':
        path = 'query'
        params = {'query': f'sum(count_over_time({stream} [{minutes}m]))', 'time': end.isoformat()}
    else:
        path = 'query_range'
        params = {'query': stream, 'start': (end - datetime.timedelta(minutes=minutes)).isoformat(),
                  'end': end.isoformat(), 'limit': 20, 'direction': 'backward'}
    request = Request(target['url'] + '/loki/api/v1/' + path + '?' + urlencode(params),
                      headers={'X-Scope-OrgID': target['namespace']})
    try:
        with urlopen(request, timeout=12) as response:
            data = json.loads(response.read(1024 * 1024))
    except HTTPError as error:
        if error.code < 500:
            raise ValueError('로그 조회가 거절됐습니다. 조회 범위와 권한을 확인하세요') from error
        raise ValueError('LOKI_CONNECTION_UNAVAILABLE') from error
    except OSError as error:
        raise ValueError('LOKI_CONNECTION_UNAVAILABLE') from error
    if data['status'] == 'success' and name == 'read_logs' and data['data']['resultType'] == 'streams':
        return masked_logs(target, data['data']['result'])
    if name != 'count_logs' or data['status'] != 'success' or data['data']['resultType'] != 'vector':
        raise ValueError('로그 집계 결과를 확인할 수 없습니다')
    rows = data['data']['result']
    return {'count': sum(int(row['value'][1]) for row in rows)}


def masked_logs(target, streams):
    # Only typed, known fields can leave the local process. Never forward stream labels or arbitrary messages.
    rows, skipped = [], 0
    for stream in streams:
        for timestamp, line, *_ in stream['values']:
            try:
                entry = json.loads(line)
            except ValueError:
                entry = None
            if not isinstance(entry, dict):
                skipped += 1
                continue
            row = {'timestamp_ns': str(int(timestamp))}
            method = entry.get('request_name')
            if isinstance(method, str) and re.fullmatch(r'[A-Z][a-zA-Z]{1,80}Request', method):
                row['request_name'] = method
            if entry.get('level') in ('trace', 'debug', 'info', 'warn', 'warning', 'error', 'critical', 'fatal'):
                row['level'] = entry['level']
            for field in ('msg', 'type'):
                if entry.get(field) in target.get('messages', []):
                    row[field] = entry[field]
            body = entry.get('body')
            if isinstance(body, dict):
                row['body'] = {key: body[key] for key in target.get('safe_flags', []) if type(body.get(key)) is bool}
            rows.append(row)
    return {'rows': rows, 'skipped': skipped, 'limit': 20, 'masked': True}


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
        schema = next((t['inputSchema'] for t in self.tools() if t['name'] == name), None)
        if (not schema or not isinstance(args, dict) or set(args) - schema['properties'].keys()
                or set(schema['required']) - args.keys()):
            raise ValueError('도구 이름과 허용된 인자를 확인하세요')
        if any(not isinstance(v, str) or len(v) > 2048 for k, v in args.items() if k != 'offset'):
            raise ValueError('문자열 인자를 확인하세요')
        offset = args.get('offset', 0)
        if type(offset) != int or offset < 0:
            raise ValueError('offset은 0 이상의 정수입니다')
        if name in ('read_logs', 'count_logs'):
            return query_logs(self.config['log_target'], args, name)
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


    def tools(self):
        return TOOLS + LOG_TOOLS if self.config.get('log_target') else TOOLS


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
                reply['result'] = {'tools': sources.tools()}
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
    parser.add_argument('--log-repo')
    options = parser.parse_args()
    owner = options.owner
    config = json.loads(CONFIG.read_text())
    if owner:
        if owner.casefold() not in {value.casefold() for value in config['allowed_owners']}:
            parser.error('등록된 저장소 소유자를 지정하세요')
        config['allowed_owners'] = [owner]
        if options.log_repo and options.log_repo.startswith(owner + '/'):
            config['log_target'] = config.get('log_targets', {}).get(options.log_repo)
    serve(config, sys.stdin, sys.stdout)
