import json
from pathlib import Path
import re
import shlex
import subprocess
import unittest


HOOK = Path(__file__).with_name('trello_inputs.py')
SETTINGS = HOOK.parents[1] / 'settings.json'
CARD_URL = 'https://trello.com/c/Abcd1234/example'
CARD_ARI = 'ari:cloud:trello::card/workspace/w1/c1'


def run_pre_hook(tool, tool_input):
    tool_name = f'mcp__trello__trello{tool}'
    entries = json.loads(SETTINGS.read_text())['hooks']['PreToolUse']
    matching = [entry for entry in entries if re.search(entry['matcher'], tool_name)]
    if not matching:
        return ''
    entry, = matching
    hook, = entry['hooks']
    command = shlex.split(hook['command'])
    relative_path = Path(command[-1]).relative_to('$HOME/git/mac-setup')
    command[-1] = str(SETTINGS.parents[1] / relative_path)
    payload = {'hook_event_name': 'PreToolUse', 'tool_name': tool_name, 'tool_input': tool_input}
    return subprocess.run(command, input=json.dumps(payload), capture_output=True, text=True, check=True).stdout


class TrelloInputTests(unittest.TestCase):
    def test_names_missing_fields_for_the_selected_action(self):
        for tool, tool_input, missing in [
            ('ReadBoard', {}, ('action',)),
            ('ReadBoard', {'action': 'list_by_workspace'}, ('workspaceId',)),
            ('ReadBoard', {'action': 'get'}, ('boardId',)),
            ('ReadCard', {'action': 'get', 'cardId': CARD_ARI}, ('cardIdOrUrl',)),
            ('ReadCard', {'action': 'list_by_board'}, ('boardIdOrUrl',)),
            ('ReadCard', {'action': 'list_by_list'}, ('listId',)),
            ('ReadCard', {'action': 'get_comment'}, ('cardIdOrUrl', 'commentId')),
            ('Search', {}, ('action', 'query')),
            ('Search', {'action': 'search_cards', 'boardIds': []}, ('query',)),
            ('Search', {'action': 'search_boards', 'query': ''}, ('query',)),
            ('WriteCard', {}, ('action',)),
            ('WriteCard', {'action': 'create'}, ('listId', 'name')),
            ('WriteCard', {'action': 'move', 'boardId': 'b'}, ('cardId', 'listId')),
            ('WriteCard', {'action': 'attach_label', 'cardId': CARD_ARI}, ('labelId',)),
            ('WriteCard', {'action': 'add_comment', 'text': 'hello'}, ('cardId',)),
            ('WriteCard', {'action': 'update_comment', 'cardId': CARD_ARI}, ('commentId', 'text')),
        ]:
            with self.subTest(tool=tool, tool_input=tool_input):
                output = run_pre_hook(tool, tool_input)
                self.assertTrue(output, 'missing fields should be denied before the tool runs')
                decision = json.loads(output)['hookSpecificOutput']
                reason = decision['permissionDecisionReason']
                self.assertEqual(decision, {'hookEventName': 'PreToolUse', 'permissionDecision': 'deny',
                                            'permissionDecisionReason': reason})
                for expected in (tool, *missing):
                    self.assertIn(expected, reason)

    def test_explains_how_to_resolve_a_card_url_for_writing(self):
        output = run_pre_hook('WriteCard', {'action': 'archive', 'cardId': CARD_URL})
        self.assertTrue(output)
        decision = json.loads(output)['hookSpecificOutput']
        self.assertEqual(decision['permissionDecision'], 'deny')
        for expected in ('trelloReadCard', 'cardId', 'id'):
            self.assertIn(expected, decision['permissionDecisionReason'])

    def test_valid_ambiguous_and_unrecognized_calls_are_silent(self):
        for tool, tool_input in [
            ('ReadCard', {'action': 'get', 'cardIdOrUrl': CARD_URL}),
            ('ReadBoard', {'action': 'get', 'boardId': 'https://trello.com/b/Abcd1234/example'}),
            ('ReadBoard', {'action': 'list'}),
            ('Search', {'action': 'search_cards', 'query': ' ', 'boardIds': []}),
            ('WriteCard', {'action': 'update', 'cardId': CARD_ARI, 'desc': ''}),
            ('WriteCard', {'action': 'archive', 'cardId': 'opaque'}),
            ('WriteCard', {'action': 'add_comment', 'cardId': CARD_ARI, 'text': 'hello'}),
            ('WriteCard', {'action': 'future', 'cardId': CARD_URL}),
            ('WriteCard', {'action': ['archive']}),
            ('ReadList', {'action': 'get'}),
            ('ReadCardExtra', {'action': 'get'}),
            ('WriteCardExtra', {'action': 'get'}),
        ]:
            with self.subTest(tool=tool, tool_input=tool_input):
                self.assertEqual(run_pre_hook(tool, tool_input), '')


if __name__ == '__main__':
    unittest.main()
