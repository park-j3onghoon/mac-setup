import json
import re
import unittest

import review_connectors as connectors


class ReviewConnectorsTest(unittest.TestCase):
    def test_codex_denies_unlisted_apps_and_uses_exact_read_tool_names(self):
        args = connectors.codex_connector_args()
        self.assertIn('apps._default.enabled=false', args)
        apps = [v for v in args if v.startswith('apps.asdk_')]
        tools = set()
        for app in apps:
            self.assertIn('default_tools_enabled=false', app)
            tools.update(re.findall(r'"([^"]+)"=\{enabled=true\}', app))
        self.assertEqual(tools, {
            'slack.slack_search_public', 'slack.slack_search_public_and_private', 'slack.slack_read_thread',
            'slack.slack_read_channel', 'slack.slack_read_file', 'slack.slack_read_canvas',
            'atlassian.searchConfluence', 'atlassian.getConfluenceContent', 'atlassian.getAccessibleAtlassianResources',
        })
        local_linear, = [v for v in args if v.startswith('mcp_servers.linear=')]
        names = json.loads(local_linear.split('enabled_tools=', 1)[1].removesuffix('}'))
        self.assertEqual(set(names), {
            'list_issues', 'get_issue', 'list_comments', 'list_documents', 'get_document',
            'list_projects', 'get_project', 'get_attachment',
        })


if __name__ == '__main__':
    unittest.main()
