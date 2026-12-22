"""Trello 카드에 파일 하나를 첨부한다. key와 token은 키체인에서 읽어 curl의 표준 입력으로만 넘긴다."""

import argparse
import json
from pathlib import Path
import re
import subprocess
import sys


API = 'https://api.trello.com/1/cards'
CARD = re.compile(r'(?:https://trello\.com/c/)?([A-Za-z0-9]{8})(?:/[^\s?#]*)?')
KEYCHAIN = ('trello-api-key', 'trello-api-token')
UPLOAD_SECONDS = 300


def main(arguments=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('card', type=short_link, help='카드 주소(https://trello.com/c/…)나 shortLink 8자')
    parser.add_argument('file', type=existing_file, help='첨부할 파일 경로')
    options = parser.parse_args(arguments)
    attached = attach(options.card, options.file)
    print(f"첨부했습니다: {attached['name']} ({attached['bytes']}바이트) https://trello.com/c/{options.card}")


def short_link(value):
    card = CARD.fullmatch(value)
    if not card:
        raise argparse.ArgumentTypeError('카드 주소(https://trello.com/c/…)나 shortLink 8자를 넘기세요')
    return card[1]


def existing_file(value):
    path = Path(value).expanduser().resolve()
    if not path.is_file():
        raise argparse.ArgumentTypeError(f'파일이 없습니다: {path}')
    if set('",;\\\n') & set(str(path)):
        raise argparse.ArgumentTypeError('경로에 큰따옴표, 쉼표, 쌍반점, 역슬래시, 줄바꿈이 없는 파일로 넘기세요')
    return path


def attach(card, path):
    key, token = map(keychain, KEYCHAIN)
    header = f'header = "Authorization: OAuth oauth_consumer_key=\\"{key}\\", oauth_token=\\"{token}\\""\n'
    result = subprocess.run(
        ['/usr/bin/curl', '-q', '--silent', '--show-error', '--fail', '--max-time', str(UPLOAD_SECONDS), '--config', '-',
         '--form', f'file=@"{path}"', f'{API}/{card}/attachments'],
        input=header, capture_output=True, text=True)
    if result.returncode:
        sys.exit(f'첨부하지 못했습니다(curl {result.returncode}). {hide(result.stderr, key, token)}\n'
                 '401이면 키체인의 token을, 404면 카드 주소를 확인하세요. 시간 초과면 카드에 이미 붙었는지 본 뒤 다시 실행하세요.')
    attached = json.loads(result.stdout)
    if attached['bytes'] != path.stat().st_size:
        sys.exit(f"올라간 크기({attached['bytes']})가 파일 크기({path.stat().st_size})와 다릅니다. 카드의 첨부를 확인하세요.")
    return attached


def keychain(name):
    found = subprocess.run(['/usr/bin/security', 'find-generic-password', '-s', name, '-w'], capture_output=True, text=True)
    value = found.stdout.strip()
    if found.returncode or not value:
        sys.exit(f'키체인에서 {name} 항목을 읽지 못했습니다. 키체인 잠금과 항목 이름을 확인하세요.')
    if not re.fullmatch(r'\w+', value):
        sys.exit(f'키체인의 {name} 값이 Trello 형식이 아닙니다. 항목을 다시 저장하세요.')
    return value


def hide(text, *secrets):
    for secret in secrets:
        text = text.replace(secret, '(가림)')
    return text.strip()


if __name__ == '__main__':
    main()
