import assert from 'node:assert/strict';
import {spawn} from 'node:child_process';
import {once} from 'node:events';
import fs from 'node:fs/promises';
import http from 'node:http';
import {createRequire} from 'node:module';
import os from 'node:os';
import path from 'node:path';
import {createInterface} from 'node:readline';
import {fileURLToPath} from 'node:url';

const {Client, StreamableHTTPClientTransport} = createRequire(import.meta.url)('playwright-core/lib/utilsBundle');
const directory = await fs.mkdtemp(path.join(os.tmpdir(), 'headless-profile-test-'));
const profile = path.join(directory, 'profile');
const baggageSeen = [];
const site = http.createServer((req, res) => {
  if (req.url.startsWith('/baggage')) {
    baggageSeen.push(`${req.url} ${req.headers.baggage ?? '-'}`);
    const run = new URL(req.url, origin).searchParams.get('run');
    if (req.url.startsWith('/baggage?')) {
      res.setHeader('Content-Type', 'text/html');
      res.end(`<script src="/baggage-script.js?run=${run}"></script>` +
        `<iframe src="http://localhost:${site.address().port}/baggage-frame?run=${run}"></iframe>`);
    } else res.end('');
    return;
  }
  if (req.url === '/element') {
    res.setHeader('Content-Type', 'text/html');
    res.end('<button>Press</button>');
    return;
  }
  if (req.url === '/sign-in') res.setHeader('Set-Cookie', 'test_login=yes; HttpOnly; Max-Age=3600; Path=/');
  if (req.url === '/sign-in') {
    res.writeHead(302, {Location: '/signed-in'}).end();
    return;
  }
  if (req.url === '/signed-in' && req.headers.cookie?.includes('test_login=yes')) site.emit('signed-in');
  res.end(req.headers.cookie?.includes('test_login=yes') ? 'Signed in' : 'Signed out');
});
site.listen(0, '127.0.0.1');
await once(site, 'listening');
const origin = 'http://127.0.0.1:' + site.address().port;

async function quitChrome(userDataDir) {
  const [port, browserPath] = (await fs.readFile(path.join(userDataDir, 'DevToolsActivePort'), 'utf8')).trim().split('\n');
  const socket = new WebSocket(`ws://127.0.0.1:${port}${browserPath}`);
  await new Promise((resolve, reject) => {
    socket.onopen = resolve;
    socket.onerror = () => reject(new Error('Cannot reach Chrome to quit it.'));
  });
  socket.send(JSON.stringify({id: 1, method: 'Browser.close'}));
}

async function run(check) {
  const server = spawn(process.execPath, [fileURLToPath(new URL('./server.mjs', import.meta.url)),
    '--headless', '--browser', 'chrome', '--sandbox', '--shared-browser-context', '--user-data-dir', profile,
    '--host', '127.0.0.1', '--port', '0'], {cwd: directory, stdio: ['ignore', 'ignore', 'pipe']});
  const clients = [];
  const exited = once(server, 'exit');
  try {
    for await (const line of createInterface({input: server.stderr})) {
      const url = line.match(/Listening on (http:\/\/127\.0\.0\.1:\d+)/)?.[1];
      if (!url) continue;
      const connect = async () => {
        const transport = new StreamableHTTPClientTransport(new URL('/mcp', url));
        const client = new Client({name: 'headless-test', version: '1'});
        clients.push({transport, client});
        await client.connect(transport);
        const call = async (name, args = {}) => {
          const result = await client.callTool({name, arguments: args});
          assert(!result.isError, JSON.stringify(result.content));
          return result.content.map(item => item.text).join('\n');
        };
        call.rejects = async (name, args) => {
          const result = await client.callTool({name, arguments: args}).catch(error => ({isError: true, error}));
          assert(result.isError, `${name} accepted ${JSON.stringify(args)}`);
        };
        return call;
      };
      return await check(connect);
    }
    throw Error('Headless server did not start');
  } finally {
    for (const {client, transport} of clients) {
      await transport.terminateSession().catch(() => {});
      await client.close();
    }
    server.kill();
    await exited;
  }
}

try {
  // Use native Chrome's profile and keychain defaults, as the manual login does.
  const signedIn = once(site, 'signed-in', {signal: AbortSignal.timeout(45000)});
  const chrome = spawn('/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
    ['--headless', '--no-first-run', '--no-default-browser-check', '--remote-debugging-port=0',
      '--user-data-dir=' + profile, origin + '/sign-in'],
    {stdio: 'ignore'});
  const chromeExited = once(chrome, 'exit');
  try {
    await signedIn;
    // SIGTERM skips Chrome's cookie flush, losing cookies set in the last 30 s; quit as the user does.
    await quitChrome(profile);
    await chromeExited;
  } finally { chrome.kill(); await chromeExited; }
  await run(async connect => {
    const first = await connect(), second = await connect();
    await first('browser_navigate', {url: origin + '/first'});
    await second('browser_navigate', {url: origin + '/second'});
    assert.match(await second('browser_evaluate', {function: '() => document.body.textContent'}), /Signed in/);
    await first('browser_evaluate', {function: '() => { window.open("/popup"); }'});
    await first('browser_tabs', {action: 'new', url: origin + '/extra'});
    const tabs = await first('browser_tabs', {action: 'list'});
    assert(tabs.includes('/popup') && tabs.includes('/extra') && !tabs.includes('/second'));
    const others = await second('browser_tabs', {action: 'list'});
    assert(!others.includes('/first') && !others.includes('/popup') && !others.includes('/extra'));
    await first('browser_close');
    assert.match(await second('browser_evaluate', {function: '() => location.pathname'}), /second/);
    await second('browser_close');
  });
  await run(async connect => {
    const next = await connect();
    await next('browser_navigate', {url: origin + '/again'});
    assert.match(await next('browser_evaluate', {function: '() => document.body.textContent'}), /Signed in/);
    await next('browser_navigate', {url: origin + '/element'});
    const ref = (await next('browser_snapshot')).match(/button "Press" \[ref=(\w+)\]/)?.[1];
    assert(ref, 'The snapshot has no ref for the button.');
    assert.match(await next('browser_evaluate', {element: 'button', target: ref, function: 'element => element.textContent'}),
      /^### Result\n"Press"$/m);
    await next('browser_close');
  });
  await run(async connect => {
    const first = await connect(), second = await connect();
    const open = async (call, url) => {
      await call('browser_navigate', {url});
      await call('browser_evaluate', {function: '() => document.readyState === "complete" || new Promise(resolve => addEventListener("load", () => resolve(true)))'});
    };
    await first('browser_set_baggage', {baggage: 'env=a'});
    await open(first, origin + '/baggage?run=a1');
    // A value that a header cannot carry is refused and leaves the session's baggage as it was.
    await first.rejects('browser_set_baggage', {baggage: 'env=a\nb'});
    await open(second, origin + '/baggage?run=b1');
    await first('browser_tabs', {action: 'new', url: origin + '/baggage?run=a2'});
    await open(first, origin + '/baggage?run=a2-again');
    // A popup sends the baggage once the session tracks it; its first request can go out before that.
    await first('browser_evaluate', {function: '() => { window.open("/baggage?run=p1"); }'});
    const popup = (await first('browser_tabs', {action: 'list'})).match(/^- (\d+):.*run=p1/m)?.[1];
    assert(popup, 'The popup is not among the session tabs.');
    await first('browser_tabs', {action: 'select', index: Number(popup)});
    await open(first, origin + '/baggage?run=p2');
    await first('browser_set_baggage', {baggage: ''});
    await open(first, origin + '/baggage?run=p3');
    const requests = (run, baggage) => ['/baggage?', '/baggage-script.js?', '/baggage-frame?'].map(prefix => `${prefix}run=${run} ${baggage}`);
    assert.deepEqual(baggageSeen.filter(line => !/run=(a2|p1) /.test(line)).sort(), [...requests('a1', 'env=a'), ...requests('b1', '-'),
      ...requests('a2-again', 'env=a'), ...requests('p2', 'env=a'), ...requests('p3', '-')].sort());
    assert(baggageSeen.includes('/baggage?run=a2 env=a'), baggageSeen.join('\n'));
    await first('browser_close');
    await second('browser_close');
  });
  console.log('Headless login survived restart. Concurrent clients had independent tabs, popups, cleanup and baggage headers. ' +
    'An evaluate given a target ran on that element.');
} finally {
  site.close();
  await fs.rm(directory, {recursive: true, force: true});
}
