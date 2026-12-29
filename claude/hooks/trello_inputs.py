import json
import re
import sys


REQUIRED_FIELDS = {
    'mcp__trello__trelloReadBoard': {
        'list': (),
        'list_by_workspace': ('workspaceId',),
        'get': ('boardId',),
        'list_labels': ('boardId',),
        'list_custom_fields': ('boardId',),
        'list_activity': ('boardId',),
    },
    'mcp__trello__trelloReadCard': {
        'get': ('cardIdOrUrl',),
        'get_comment': ('cardIdOrUrl', 'commentId'),
        'list_comments': ('cardIdOrUrl',),
        'list_attachments': ('cardIdOrUrl',),
        'list_custom_field_items': ('cardIdOrUrl',),
        'list_activity': ('cardIdOrUrl',),
        'list_by_board': ('boardIdOrUrl',),
        'list_by_list': ('listId',),
    },
    'mcp__trello__trelloSearch': {
        'search_boards': ('query',),
        'search_cards': ('query',),
    },
    'mcp__trello__trelloWriteCard': {
        'create': ('listId', 'name'),
        'update': ('cardId',),
        'move': ('cardId', 'listId'),
        'archive': ('cardId',),
        'mark_done': ('cardId',),
        'attach_label': ('cardId', 'labelId'),
        'detach_label': ('cardId', 'labelId'),
        'add_comment': ('cardId', 'text'),
        'update_comment': ('cardId', 'commentId', 'text'),
    },
}
CARD_URL = re.compile(r'https?://(?:www\.)?trello\.com/c/', re.IGNORECASE)


def input_problem(tool, arguments):
    if not isinstance(tool, str) or tool not in REQUIRED_FIELDS or not isinstance(arguments, dict):
        return None
    name = tool.rsplit('__', 1)[-1]
    action = arguments.get('action')
    if action in (None, ''):
        fields = 'action, query' if name == 'trelloSearch' and arguments.get('query') in (None, '') else 'action'
        return f'{name}에 {fields} 값을 지정하세요.'
    if not isinstance(action, str) or action not in REQUIRED_FIELDS[tool]:
        return None
    required = REQUIRED_FIELDS[tool][action]
    missing = [field for field in required if arguments.get(field) in (None, '')]
    if missing:
        return f'{name} {action}에 {", ".join(missing)} 값을 지정하세요.'
    if 'cardId' in required:
        card_id = arguments['cardId']
        if isinstance(card_id, str) and CARD_URL.match(card_id):
            return f'{name}의 cardId에는 trelloReadCard get으로 조회한 id(ARI)를 쓰세요.'
    return None


def check_input(tool, arguments):
    reason = input_problem(tool, arguments)
    if reason:
        return {'hookSpecificOutput': {'hookEventName': 'PreToolUse', 'permissionDecision': 'deny',
                                       'permissionDecisionReason': reason}}
    return None


if __name__ == '__main__':
    payload = json.load(sys.stdin)
    output = check_input(payload.get('tool_name'), payload.get('tool_input'))
    if output:
        json.dump(output, sys.stdout, ensure_ascii=False)
