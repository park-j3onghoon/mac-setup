"""Trello 리스트 안에서 카드 자리를 정한다.

Trello MCP는 카드 pos를 돌려주지 않아 REST로 읽고 쓴다. key와 token은 키체인
`trello-api-key`, `trello-api-token`에서 꺼내 헤더로만 보내고 출력하지 않는다.

    place.py insert CARD --top
    place.py insert CARD --after CARD
    place.py order LIST CARD...
"""

import argparse
import json
import subprocess
import sys
import urllib.parse
import urllib.request

API = "https://api.trello.com/1"
GAP = 65536


def position_between(before, after):
    if before is None and after is None:
        return GAP
    if before is None:
        return after / 2
    if after is None:
        return before + GAP
    return (before + after) / 2


def check_full_order(ordered, present):
    missing = [card for card in present if card not in ordered]
    unknown = [card for card in ordered if card not in present]
    repeated = sorted({card for card in ordered if ordered.count(card) > 1})
    if missing or unknown or repeated:
        raise SystemExit(
            "order는 리스트의 열린 카드를 한 번씩 모두 받아야 합니다. "
            f"빠진 카드 {missing}, 리스트에 없는 카드 {unknown}, 두 번 쓴 카드 {repeated}를 고쳐 다시 실행하세요."
        )


def keychain(name):
    return subprocess.run(
        ["security", "find-generic-password", "-s", name, "-w"],
        check=True, capture_output=True, text=True,
    ).stdout.strip()


def request(method, path, params=None):
    query = "?" + urllib.parse.urlencode(params) if params else ""
    auth = f'OAuth oauth_consumer_key="{keychain("trello-api-key")}", oauth_token="{keychain("trello-api-token")}"'
    req = urllib.request.Request(API + path + query, method=method, headers={"Authorization": auth})
    with urllib.request.urlopen(req, timeout=30) as response:
        return json.load(response)


def card(short_link):
    return request("GET", f"/cards/{short_link}", {"fields": "idList,pos,shortLink"})


def list_cards(list_id):
    cards = request("GET", f"/lists/{list_id}/cards", {"fields": "pos,shortLink"})
    return sorted(cards, key=lambda c: c["pos"])


def move(short_link, pos):
    request("PUT", f"/cards/{short_link}", {"pos": repr(pos)})


def insert(target, after):
    moving = card(target)
    others = [c for c in list_cards(moving["idList"]) if c["shortLink"] != target]
    if after is None:
        index = 0
    else:
        index = next((i + 1 for i, c in enumerate(others) if c["shortLink"] == after), None)
        if index is None:
            raise SystemExit(f"{after} 카드가 {target} 카드와 같은 리스트에 없습니다. 같은 리스트의 카드를 --after로 주세요.")
    before_pos = others[index - 1]["pos"] if index > 0 else None
    after_pos = others[index]["pos"] if index < len(others) else None
    move(target, position_between(before_pos, after_pos))
    print(f"{target} -> {index + 1}/{len(others) + 1}")


def order(list_id, ordered):
    present = [c["shortLink"] for c in list_cards(list_id)]
    check_full_order(ordered, present)
    for index, short_link in enumerate(ordered, start=1):
        move(short_link, index * GAP)
    print(f"{len(ordered)} cards ordered")


def main(argv):
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command", required=True)
    insert_parser = commands.add_parser("insert")
    insert_parser.add_argument("card")
    where = insert_parser.add_mutually_exclusive_group(required=True)
    where.add_argument("--top", action="store_true")
    where.add_argument("--after")
    order_parser = commands.add_parser("order")
    order_parser.add_argument("list")
    order_parser.add_argument("cards", nargs="+")
    args = parser.parse_args(argv)
    if args.command == "insert":
        insert(args.card, args.after)
    else:
        order(args.list, args.cards)


if __name__ == "__main__":
    main(sys.argv[1:])
