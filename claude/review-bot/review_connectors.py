"""Read-only Slack, Confluence and Linear tools for a review by either Codex profile."""

import json


SLACK = ('slack_search_public', 'slack_search_public_and_private', 'slack_read_thread',
         'slack_read_channel', 'slack_read_file', 'slack_read_canvas')
CONFLUENCE = ('getAccessibleAtlassianResources', 'searchConfluence', 'getConfluenceContent')
LINEAR = ('list_issues', 'get_issue', 'list_comments', 'list_documents', 'get_document',
          'list_projects', 'get_project', 'get_attachment')

# These identify the catalog apps. Individual account link IDs and tokens belong to the CLI.
CODEX_APPS = {
    'asdk_app_69a1d78e929881919bba0dbda1f6436d': ('slack', SLACK),
    'asdk_app_6a83901dde988191b3f3cefdcc19acfa': ('atlassian', CONFLUENCE),
}


def codex_connector_args():
    args = ['--enable', 'apps', '-c', 'apps._default.enabled=false']
    for app_id, (namespace, names) in CODEX_APPS.items():
        # A literal dotted MCP tool name must stay one TOML key.
        tools = ','.join(f'"{namespace}.{name}"={{enabled=true}}' for name in names)
        args.extend(['-c', f'apps.{app_id}={{enabled=true,default_tools_enabled=false,tools={{{tools}}}}}'])
    # Both profiles already use the Linear plugin's OAuth credentials.
    args.extend(['-c', 'mcp_servers.linear={url="https://mcp.linear.app/mcp",'
                 'oauth_resource="https://mcp.linear.app/mcp",enabled_tools=' + json.dumps(LINEAR) + '}'])
    return args
