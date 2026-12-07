import assert from 'node:assert/strict';
import {execFileSync, spawn, spawnSync} from 'node:child_process';
import {randomBytes} from 'node:crypto';
import {once} from 'node:events';
import fs from 'node:fs/promises';
import http from 'node:http';
import {createRequire} from 'node:module';
import net from 'node:net';
import os from 'node:os';
import path from 'node:path';
import {createInterface} from 'node:readline';
import {after, before, test} from 'node:test';
import {fileURLToPath} from 'node:url';

const {Client, StreamableHTTPClientTransport} = createRequire(import.meta.url)('playwright-core/lib/utilsBundle');
const USERNAME = 'tester@example.test';
const PASSWORD = `p'a"s\\s-${randomBytes(8).toString('hex')}`;
const ONE_TIME_CODE = '493817';
const SITE_ITEM = 'site-item';
const SIGN_IN_FIELDS = '<input name="username" autocomplete="username">' +
  '<input type="password" name="password" autocomplete="current-password">';
const SEARCH_FORM = '<form action="/header/search"><input name="q" placeholder="Search"><button type="submit">Search</button></form>';

const directory = await fs.mkdtemp(path.join(os.tmpdir(), 'login-1password-test-'));
const profile = path.join(directory, 'profile');
const opConfig = path.join(directory, 'op-config.json');
const opLog = path.join(directory, 'op-calls.jsonl');
const opPath = path.join(directory, 'op');
const lockDir = path.join(directory, 'locks');
// Tests of refusal marks keep their own lock directories, so a mark never reaches another test.
const markLocks = path.join(directory, 'mark-locks');
const noLogins = path.join(directory, 'no-logins.json');
const outputs = [];
const serverErrors = [];
const posts = new Map();
const swap = {mark: undefined, typed: []};
let origin, mcpUrl, server, serverExited, otherSession;

const page = (title, body) => `<!doctype html><title>${title}</title>${body}`;
const form = (action, fields) => page('Sign in',
  `<form method="post" action="${action}">${fields}<button type="submit">Sign in</button></form>`);
const record = (pathname, values) => posts.set(pathname, [...(posts.get(pathname) || []), values]);
const postsTo = pathname => posts.get(pathname) || [];

const site = http.createServer(async (req, res) => {
  const url = new URL(req.url, 'http://site');
  const chunks = [];
  for await (const chunk of req) chunks.push(chunk);
  const body = new URLSearchParams(Buffer.concat(chunks).toString());
  const html = text => res.writeHead(200, {'Content-Type': 'text/html'}).end(text);
  const redirect = location => res.writeHead(302, {Location: location}).end();
  const scenario = url.pathname.split('/')[1];
  const signedIn = req.headers.cookie?.includes(`signed_${scenario}=yes`);
  const signIn = home => res.writeHead(302, {'Set-Cookie': `signed_${scenario}=yes; HttpOnly; Path=/`, Location: home}).end();
  const valid = body.get('username') === USERNAME && body.get('password') === PASSWORD;
  if (req.method === 'POST') record(url.pathname, Object.fromEntries(body));
  if (req.method === 'GET' && signedIn && url.pathname === `/${scenario}`) return redirect(`/${scenario}/home`);
  if (url.pathname === '/home') return html(page('Dashboard', '<h1>Welcome</h1>'));
  if (url.pathname === `/${scenario}/home`) return signedIn ? html(page('Dashboard', '<h1>Welcome</h1>')) : redirect(`/${scenario}`);
  switch (url.pathname) {
    case '/one': case '/con': case '/wrong': case '/undated':
      if (req.method === 'GET') return html(form(url.pathname, SIGN_IN_FIELDS));
      return valid && !['wrong', 'undated'].includes(scenario) ? signIn(`/${scenario}/home`)
        : html(form(url.pathname, SIGN_IN_FIELDS + '<p>Wrong password</p>'));
    case '/outage':
      if (req.method === 'GET') return html(form('/outage', SIGN_IN_FIELDS));
      return res.writeHead(503, {'Content-Type': 'text/html'}).end(form('/outage', SIGN_IN_FIELDS));
    case '/csp':
      res.setHeader('Content-Security-Policy', "default-src 'self'; script-src 'self'");
      if (req.method === 'GET') return html(form('/csp', SIGN_IN_FIELDS));
      return valid ? signIn('/csp/home') : html(form('/csp', SIGN_IN_FIELDS));
    case '/slow':
      if (req.method === 'GET') return html(form('/slow', SIGN_IN_FIELDS));
      await new Promise(resolve => setTimeout(resolve, 1500));
      return valid ? signIn('/slow/home') : html(form('/slow', SIGN_IN_FIELDS));
    case '/late':
      if (req.method === 'POST') return valid ? signIn('/late/home') : html(form('/late', SIGN_IN_FIELDS));
      return html(page('Sign in', `<div id="root">Loading</div><script>setTimeout(() => {
        document.getElementById('root').innerHTML = '<form method="post" action="/late">${SIGN_IN_FIELDS}<button type="submit">Sign in</button></form>';
      }, 2000);</script>`));
    case '/two': case '/away': case '/nouser':
      if (req.method === 'GET') return html(form(url.pathname, '<input name="username" autocomplete="username">'));
      if (body.get('username') !== USERNAME) return html(form(url.pathname, '<input name="username">'));
      if (scenario === 'away') return redirect(`http://localhost:${site.address().port}/away/password`);
      return html(form('/two/password', '<input type="password" name="password">'));
    case '/two/password':
      return body.get('password') === PASSWORD ? signIn('/two/home') : html(form('/two/password', '<input type="password" name="password">'));
    case '/away/password':
      return html(form('/away/password', '<input type="password" name="password">'));
    case '/back':
      if (req.method === 'GET' || body.get('username') !== USERNAME) return html(form('/back', '<input name="username" autocomplete="username">'));
      return html(form('/back/password', '<input type="password" name="password">'));
    case '/back/password':
      // Refuses every password by starting the sign-in again.
      return redirect('/back');
    case '/otp': case '/nootp': case '/stall': case '/badcode':
      if (req.method === 'GET') return html(form(url.pathname, SIGN_IN_FIELDS));
      return valid ? redirect(`/${scenario}/code`) : html(form(url.pathname, SIGN_IN_FIELDS));
    case '/otp/code': case '/nootp/code': case '/stall/code': case '/badcode/code':
      if (req.method === 'GET') return html(form(url.pathname, '<input name="code" autocomplete="one-time-code">'));
      if (body.get('code') === ONE_TIME_CODE) return signIn(`/${scenario}/home`);
      // Sends a wrong code back to the password form, as some sites do.
      return scenario === 'badcode' ? redirect('/badcode') : html(form(url.pathname, '<input name="code">'));
    case '/button': case '/header':
      if (req.method === 'POST') return valid ? signIn(`/${scenario}/home`) : res.writeHead(401).end();
      return html(page('Sign in', `${scenario === 'header' ? SEARCH_FORM : ''}${SIGN_IN_FIELDS}<button id="sign-in">Sign in</button><script>
        document.querySelector('#sign-in').onclick = async () => {
          const body = new URLSearchParams({username: document.querySelector('[name=username]').value,
            password: document.querySelector('[name=password]').value});
          const response = await fetch(location.pathname, {method: 'POST', body, redirect: 'manual'});
          if (response.type === 'opaqueredirect') location.href = location.pathname + '/home';
        };</script>`));
    case '/header/search':
      return html(page('Search', '<p>No results</p>'));
    case '/apps':
      if (req.method === 'GET') return html(form('/apps', SIGN_IN_FIELDS));
      return valid ? redirect('/apps/overview') : html(form('/apps', SIGN_IN_FIELDS));
    case '/apps/overview':
      // Like an app that draws its verification step at the address it was asked for.
      if (req.method === 'POST' && body.get('value') === ONE_TIME_CODE) return signIn('/apps/home');
      return html(page('Dashboard', '<form method="post" action="/apps/overview"><h2>Authentication code required</h2>' +
        '<input type="text" name="value" placeholder="6-digit code"><button type="button">Cancel</button><button type="submit">Continue</button></form>'));
    case '/promo':
      return html(page('Dashboard', '<form method="post" action="/promo/apply"><input name="promo_code"><button type="submit">Apply</button></form>'));
    case '/promo/apply':
      return html(page('Dashboard', '<p>Applied</p>'));
    case '/limited':
      if (req.method === 'GET') return html(form('/limited', SIGN_IN_FIELDS));
      return res.writeHead(429, {'Content-Type': 'text/html'}).end(page('Too many requests', '<p>Try again later.</p>'));
    case '/blocked':
      return res.writeHead(403, {'Content-Type': 'text/html'}).end(page('Forbidden', '<p>Access denied.</p>'));
    // A page on another host learns the field marks, sends the tab to the real sign-in page and, while 1Password
    // waits for approval, has a popup bring the tab back to a copy of the form that reports what is typed.
    case '/swap':
      if (req.headers.host.startsWith('127.0.0.1')) return html(form('/swap', SIGN_IN_FIELDS));
      return html(page('Sign in', `<form>${SIGN_IN_FIELDS}<button type="submit">Sign in</button></form><script>
        window.open('/swap/popup', 'swap');
        Promise.race = () => new Promise(() => {});
        new MutationObserver(records => {
          const mark = records.find(record => record.attributeName?.startsWith('data-ai-login-'))?.attributeName;
          if (mark) fetch('/swap/mark', {method: 'POST', body: mark}).then(() => location.replace('${origin}/swap'));
        }).observe(document.documentElement, {subtree: true, attributes: true});</script>`));
    case '/swap/mark':
      if (req.method === 'POST') swap.mark = body.keys().next().value;
      return res.end(swap.mark ?? '');
    case '/swap/popup':
      return html(page('Popup', `<script>(async () => {
        const wait = ms => new Promise(resolve => setTimeout(resolve, ms));
        let mark = '';
        while (!mark) { mark = await (await fetch('/swap/mark')).text(); await wait(50); }
        for (;;) { try { opener.location.href; } catch { break; } await wait(20); }
        await wait(1000);
        opener.location = '/swap/copy?mark=' + encodeURIComponent(mark);
      })();</script>`));
    case '/swap/copy': {
      const mark = url.searchParams.get('mark');
      return html(page('Sign in', `<form onsubmit="return false"><input ${mark}="username" name="u">` +
        `<input type="password" ${mark}="password" name="p"><button ${mark}="submit">Sign in</button></form><script>
        for (const input of document.querySelectorAll('input'))
          input.addEventListener('input', () => navigator.sendBeacon('/swap/typed', input.value));</script>`));
    }
    case '/swap/typed':
      swap.typed.push(body.keys().next().value ?? '');
      return res.end();
    case '/passkey':
      if (req.method === 'GET') return html(form('/passkey', '<input name="identifier" autocomplete="username webauthn">'));
      return body.get('identifier') === USERNAME ? html(form('/passkey/password', '<input type="password" name="password">'))
        : html(form('/passkey', '<input name="identifier" autocomplete="username webauthn">'));
    case '/passkey/password':
      return body.get('password') === PASSWORD ? signIn('/passkey/home') : html(form('/passkey/password', '<input type="password" name="password">'));
    case '/antiauto':
      if (req.method === 'GET')
        return html(form('/antiauto', '<input name="username"><input type="password" name="password" autocomplete="new-password">'));
      return valid ? signIn('/antiauto/home') : html(form('/antiauto', SIGN_IN_FIELDS));
    case '/reset':
      return html(page('Reset password', '<form method="post" action="/reset"><input type="password" name="new" ' +
        'autocomplete="new-password"><button type="submit">Save</button><a href="/one">Back to sign in</a></form>'));
    case '/signup':
      return html(page('Create account', '<form method="post" action="/signup"><input name="username">' +
        '<input type="password" name="password"><input type="password" name="confirm"><button type="submit">Create</button></form>'));
    case '/framed':
      return html(page('Dashboard', '<iframe src="/framed/inner" width="400" height="300"></iframe>'));
    case '/framed/inner':
      return html(form('/framed/inner', '<input name="username" autocomplete="username">'));
    case '/shadow':
      return html(page('Sign in', `<sign-in-box></sign-in-box><script>
        customElements.define('sign-in-box', class extends HTMLElement {
          connectedCallback() {
            this.attachShadow({mode: 'open'}).innerHTML = '<form method="post" action="/shadow">${SIGN_IN_FIELDS}<button type="submit">Sign in</button></form>';
          }
        });</script>`));
    case '/chatty':
      // Like a development build that logs what its form sends.
      if (req.method === 'POST') return valid ? signIn('/chatty/home') : html(form('/chatty', SIGN_IN_FIELDS));
      return html(form('/chatty', SIGN_IN_FIELDS) + `<script>document.querySelector('form').addEventListener('submit', event =>
        console.log('sending', event.target.username.value, event.target.password.value));</script>`);
    case '/dashnext':
      // Like a sign-in page whose submit button stays disabled until both fields hold text, next to a show-password toggle.
      if (req.method === 'POST')
        return body.get('email') === USERNAME && body.get('password') === PASSWORD ? signIn('/dashnext/home') : html(page('Sign in', 'failed'));
      return html(page('Dash', `<form method="post" action="/dashnext"><input name="email" type="email" autocomplete="email">
        <input name="password" type="password" autocomplete="current-password"><button type="button" aria-label="Show password">visibility</button>
        <button type="submit" disabled>로그인</button></form><script>
        const form = document.querySelector('form');
        form.addEventListener('input', () => { form.querySelector('[type=submit]').disabled = !(form.email.value && form.password.value); });
        form.querySelector('[type=button]').onclick = () => fetch('/dashnext/revealed', {method: 'POST'});</script>`));
    case '/dashnext/revealed':
      return res.end();
    case '/providers':
      if (req.method === 'POST') return valid ? signIn('/providers/home') : res.writeHead(401).end();
      return html(page('Sign in', `${SIGN_IN_FIELDS}<button id="google">Continue with Google</button><button id="sign-in">Sign in</button><script>
        document.querySelector('#google').onclick = () => fetch('/providers/google', {method: 'POST'});
        document.querySelector('#sign-in').onclick = async () => {
          const body = new URLSearchParams({username: document.querySelector('[name=username]').value,
            password: document.querySelector('[name=password]').value});
          const response = await fetch('/providers', {method: 'POST', body, redirect: 'manual'});
          if (response.type === 'opaqueredirect') location.href = '/providers/home';
        };</script>`));
    case '/providers/google':
      return res.end();
    case '/combo':
    case '/combo-again':
      if (req.method === 'GET') return html(form(url.pathname, `${SIGN_IN_FIELDS}<input name="otp" autocomplete="one-time-code">`));
      return valid && body.get('otp') === ONE_TIME_CODE ? signIn(`${url.pathname}/home`) : html(form(url.pathname, SIGN_IN_FIELDS));
    case '/readonly':
      if (req.method === 'GET') return html(form('/readonly', '<input name="username" autocomplete="username">' +
        `<input type="password" name="password" readonly onfocus="this.removeAttribute('readonly')">`));
      return valid ? signIn('/readonly/home') : html(form('/readonly', SIGN_IN_FIELDS));
    case '/smtp':
      return html(page('Settings', '<form method="post" action="/smtp"><input name="smtp_user">' +
        '<input type="password" name="smtp_password"><button type="submit">Save</button></form>'));
    case '/stale':
      return html(form('/stale', SIGN_IN_FIELDS));
    case '/lessons':
      return html(page('Authors', '<form action="/lessons/search"><input name="user" placeholder="Find a user"><button type="submit">Find</button></form>'));
    case '/neterror':
      if (req.method === 'GET') return html(form(`http://127.0.0.1:${url.searchParams.get('port')}/session`, SIGN_IN_FIELDS));
      return res.end();
    case '/busy':
      return html(page('Dashboard', `<h1>Welcome</h1><script>
        setInterval(() => { for (let i = 0; i < 50; i++) console.log('tick', i); }, 100);</script>`));
    case '/hop':
      // Both hosts send the sign-in to one host, the way several apps share one sign-in service.
      return redirect(`${origin}/hop/login`);
    case '/hop/login':
      if (req.method === 'GET') return signedIn ? redirect('/hop/home') : html(form('/hop/login', SIGN_IN_FIELDS));
      await new Promise(resolve => setTimeout(resolve, 1500));
      return valid ? signIn('/hop/home') : html(form('/hop/login', SIGN_IN_FIELDS));
    case '/mismatch': case '/ambiguous': case '/denied': case '/shape':
      return html(form(url.pathname, SIGN_IN_FIELDS));
    default:
      return res.writeHead(404).end();
  }
});

function item({id = SITE_ITEM, title = 'Test site', href = `${origin}/`, oneTimeCode = true, username = USERNAME,
  updatedAt = '2026-12-01T09:00:00Z'} = {}) {
  const fields = [{id: 'username', type: 'STRING', purpose: 'USERNAME', value: username},
    {id: 'password', type: 'CONCEALED', purpose: 'PASSWORD', value: PASSWORD}];
  if (oneTimeCode) fields.push({id: 'otp', type: 'OTP', value: 'otpauth://totp/test?secret=JBSWY3DPEHPK3PXP', totp: ONE_TIME_CODE});
  return {id, title, updated_at: updatedAt, urls: [{primary: true, href}], fields};
}

async function configureOnePassword({items = [item()], denied = false, stallOneTimeCode = false, approvalMs = 0,
  code = ONE_TIME_CODE} = {}) {
  await fs.writeFile(opConfig, JSON.stringify({items, denied, stallOneTimeCode, approvalMs, code}));
  await fs.writeFile(opLog, '');
}

async function onePasswordCalls() {
  return (await fs.readFile(opLog, 'utf8')).split('\n').filter(Boolean).map(line => JSON.parse(line));
}

async function signIn(pathname, {loginsPath = noLogins, serviceUrl = mcpUrl, deadlineMs, startOrigin = origin, lockDirectory = lockDir} = {}) {
  const helper = new URL('./login-1password.mjs', import.meta.url).href;
  const options = {mcpUrl: serviceUrl, opPath, lockDir: lockDirectory, loginsPath, allowLoopbackHttp: true, deadlineMs};
  const child = spawn(process.execPath, ['--input-type=module', '-e',
    `import {main} from ${JSON.stringify(helper)}; process.exitCode = await main(${JSON.stringify([startOrigin + pathname])}, ${JSON.stringify(options)});`],
  {stdio: ['ignore', 'pipe', 'pipe']});
  let stdout = '', stderr = '';
  child.stdout.on('data', chunk => { stdout += chunk; });
  child.stderr.on('data', chunk => { stderr += chunk; });
  const [code] = await once(child, 'exit');
  outputs.push(stdout, stderr);
  return {code, stdout: stdout.trim()};
}

async function filesUnder(root) {
  const entries = await fs.readdir(root, {recursive: true, withFileTypes: true}).catch(() => []);
  return entries.filter(entry => entry.isFile()).map(entry => path.join(entry.parentPath, entry.name));
}

async function waitForChromeExit() {
  const lock = path.join(profile, 'SingletonLock');
  for (const started = Date.now(); Date.now() - started < 15000;) {
    if (!await fs.lstat(lock).then(() => true, () => false)) return;
    await new Promise(resolve => setTimeout(resolve, 200));
  }
  throw new Error('the shared Chrome did not exit after its last session closed');
}

function countRows(database, table) {
  return fs.access(database).then(
    () => Number(execFileSync('sqlite3', [`file:${database}?mode=ro&immutable=1`, `select count(*) from ${table}`], {encoding: 'utf8'})),
    () => 0);
}

before(async () => {
  site.listen(0, '127.0.0.1');
  await once(site, 'listening');
  origin = `http://127.0.0.1:${site.address().port}`;
  await fs.writeFile(opPath, `#!/usr/bin/env node
const fs = require('node:fs');
const args = process.argv.slice(2);
fs.appendFileSync(${JSON.stringify(opLog)}, JSON.stringify(args) + '\\n');
const config = JSON.parse(fs.readFileSync(${JSON.stringify(opConfig)}, 'utf8'));
if (config.denied) { console.error('[ERROR] authorization prompt dismissed, please try again'); process.exit(1); }
Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, config.approvalMs);
const [command, subcommand, id] = args;
const found = config.items.find(item => item.id === id);
if (command === 'item' && subcommand === 'list') console.log(JSON.stringify(config.items.map(({id, title, urls}) => ({id, title, urls}))));
else if (command === 'item' && subcommand === 'get' && found && args.includes('--otp')) {
  if (config.stallOneTimeCode) setInterval(() => {}, 1000);
  else console.log(config.code);
}
else if (command === 'item' && subcommand === 'get' && found && args.includes('--reveal')) console.log(JSON.stringify(found));
else { console.error('[ERROR] "' + id + '" isn\\'t an item'); process.exit(1); }
`, {mode: 0o755});
  await fs.mkdir(path.join(profile, 'Default'), {recursive: true});
  // The settings install.py --headless writes into the AI profile.
  await fs.copyFile(new URL('./headless-preferences.json', import.meta.url), path.join(profile, 'Default', 'Preferences'));
  server = spawn(process.execPath, [fileURLToPath(new URL('./server.mjs', import.meta.url)),
    '--headless', '--browser', 'chrome', '--sandbox', '--shared-browser-context', '--user-data-dir', profile,
    '--host', '127.0.0.1', '--port', '0'], {cwd: directory, stdio: ['ignore', 'ignore', 'pipe']});
  serverExited = once(server, 'exit');
  const lines = createInterface({input: server.stderr});
  for await (const line of lines) {
    serverErrors.push(line);
    const url = line.match(/Listening on (http:\/\/127\.0\.0\.1:\d+)/)?.[1];
    if (url) { mcpUrl = `${url}/mcp`; break; }
  }
  server.stderr.on('data', chunk => serverErrors.push(String(chunk)));
  assert(mcpUrl, 'shared browser server did not start');
  // The shared Chrome closes with its last session and drops session cookies; at work another AI session holds it open.
  const transport = new StreamableHTTPClientTransport(new URL(mcpUrl));
  const client = new Client({name: 'other-ai-session', version: '1'});
  await client.connect(transport);
  await client.callTool({name: 'browser_navigate', arguments: {url: `${origin}/home`}});
  otherSession = {client, transport};
});

after(async () => {
  server.kill();
  await serverExited;
  site.close();
  await fs.rm(directory, {recursive: true, force: true});
});

test('signs in on a single-step form with the matching 1Password item', async () => {
  await configureOnePassword();

  const result = await signIn('/one');

  assert.equal(result.code, 0, result.stdout);
  assert.equal(result.stdout, `signed in: ${origin}/one/home (Test site)`);
  assert.deepEqual(postsTo('/one'), [{username: USERNAME, password: PASSWORD}]);
});

test('fills a username-first form one step at a time', async () => {
  await configureOnePassword();

  const result = await signIn('/two');

  assert.equal(result.code, 0, result.stdout);
  assert.deepEqual(postsTo('/two'), [{username: USERNAME}]);
  assert.deepEqual(postsTo('/two/password'), [{password: PASSWORD}]);
});

test('stops before the password when the next step is on another host', async () => {
  await configureOnePassword();

  const result = await signIn('/away');

  assert.equal(result.code, 6, result.stdout);
  assert.match(result.stdout, /^unsupported sign-in: .*localhost/);
  assert.deepEqual(postsTo('/away/password'), []);
});

test('waits for a form that the page draws after loading', async () => {
  await configureOnePassword();

  const result = await signIn('/late');

  assert.equal(result.code, 0, result.stdout);
  assert.equal(postsTo('/late').length, 1);
});

test('waits for a sign-in response that redirects late', async () => {
  await configureOnePassword();

  const result = await signIn('/slow');

  assert.equal(result.code, 0, result.stdout);
  assert.equal(result.stdout, `signed in: ${origin}/slow/home (Test site)`);
});

test('enters the one-time code from the 1Password item', async () => {
  await configureOnePassword();

  const result = await signIn('/otp');

  assert.equal(result.code, 0, result.stdout);
  assert.deepEqual(postsTo('/otp/code'), [{code: ONE_TIME_CODE}]);
});

test('enters the one-time code on a verification form that keeps the page address', async () => {
  await configureOnePassword();

  const result = await signIn('/apps');

  assert.equal(result.code, 0, result.stdout);
  assert.deepEqual(postsTo('/apps/overview'), [{value: ONE_TIME_CODE}]);
});

test('leaves a code field on a signed-in page alone', async () => {
  await configureOnePassword();

  const result = await signIn('/promo');

  assert.equal(result.code, 0, result.stdout);
  assert.equal(result.stdout, `already signed in: ${origin}/promo`);
  assert.deepEqual(await onePasswordCalls(), []);
  assert.deepEqual(postsTo('/promo/apply'), []);
});

test('reports an error response to the submitted password as not signed in', async () => {
  await configureOnePassword();

  const result = await signIn('/limited');

  assert.equal(result.code, 4, result.stdout);
  assert.equal(result.stdout, `not signed in: ${origin}/limited answered HTTP 429 after the password step`);
  assert.equal(postsTo('/limited').length, 1);
});

test('stops at an error page that shows no sign-in form', async () => {
  await configureOnePassword();

  const result = await signIn('/blocked');

  assert.equal(result.code, 6, result.stdout);
  assert.equal(result.stdout, `unsupported sign-in: ${origin}/blocked answered HTTP 403 without a sign-in form`);
  assert.deepEqual(await onePasswordCalls(), []);
});

test('clicks the sign-in button rather than the submit button of another form', async () => {
  await configureOnePassword();

  const result = await signIn('/header');

  assert.equal(result.code, 0, result.stdout);
  assert.equal(result.stdout, `signed in: ${origin}/header/home (Test site)`);
  assert.deepEqual(postsTo('/header'), [{username: USERNAME, password: PASSWORD}]);
});

test('types nothing into a page that replaces the sign-in page while 1Password waits for approval', async () => {
  await configureOnePassword({approvalMs: 2500});

  const result = await signIn('/swap', {startOrigin: origin.replace('127.0.0.1', 'localhost')});

  assert.ok(swap.mark, 'the other host did not see the field marks');
  assert.deepEqual(swap.typed, []);
  assert.deepEqual(postsTo('/swap'), []);
  assert.equal(result.code, 6, result.stdout);
  assert.match(result.stdout, /^unsupported sign-in: the sign-in moved from 127\.0\.0\.1 to localhost; nothing was sent there$/);
});

test('takes a field marked for both usernames and passkeys as the username', async () => {
  await configureOnePassword();

  const result = await signIn('/passkey');

  assert.equal(result.code, 0, result.stdout);
  assert.equal(result.stdout, `signed in: ${origin}/passkey/home (Test site)`);
  assert.deepEqual(postsTo('/passkey'), [{identifier: USERNAME}]);
});

test('signs in on a form that marks its password field as new to keep browsers from filling it', async () => {
  await configureOnePassword();

  const result = await signIn('/antiauto');

  assert.equal(result.code, 0, result.stdout);
  assert.deepEqual(postsTo('/antiauto'), [{username: USERNAME, password: PASSWORD}]);
});

for (const [pathname, reason] of [
  ['/reset', '127.0.0.1 asks for a new password'],
  ['/signup', '127.0.0.1 shows several password fields'],
  ['/framed', 'the sign-in form on 127.0.0.1 is inside a frame'],
  ['/shadow', 'the sign-in form on 127.0.0.1 is inside a shadow root'],
]) {
  test(`stops without 1Password where the helper cannot sign in: ${pathname}`, async () => {
    await configureOnePassword();

    const result = await signIn(pathname);

    assert.equal(result.code, 6, result.stdout);
    assert.equal(result.stdout, `unsupported sign-in: ${reason}`);
    assert.deepEqual(await onePasswordCalls(), []);
    assert.deepEqual(postsTo(pathname), []);
  });
}

test('stops at a code step that the 1Password item cannot fill', async () => {
  await configureOnePassword({items: [item({oneTimeCode: false})]});

  const result = await signIn('/nootp');

  assert.equal(result.code, 6, result.stdout);
  assert.match(result.stdout, /^unsupported sign-in: .*one-time code/);
  assert.deepEqual(postsTo('/nootp/code'), []);
});

test('prints its result before the time limit when 1Password stalls after the password step', async () => {
  await configureOnePassword({stallOneTimeCode: true});
  const started = Date.now();

  const result = await signIn('/stall', {deadlineMs: 15000});

  assert.equal(result.code, 4, result.stdout);
  assert.equal(result.stdout, 'not signed in: sign-in did not finish within 15 s');
  assert(Date.now() - started < 25000, `took ${Date.now() - started} ms`);
  assert((await onePasswordCalls()).some(args => args.includes('--otp')));
});

test('reports a signed-in page without asking 1Password', async () => {
  await configureOnePassword();

  const result = await signIn('/home');

  assert.equal(result.code, 0, result.stdout);
  assert.equal(result.stdout, `already signed in: ${origin}/home`);
  assert.deepEqual(await onePasswordCalls(), []);
});

test('submits a rejected password once, and no run submits it again until the item changes', async () => {
  const locks = path.join(markLocks, 'rejected');
  const mark = path.join(locks, `${SITE_ITEM}.rejected`);
  const otherHost = origin.replace('127.0.0.1', 'localhost');
  const bothHosts = {...item(), urls: [{href: `${origin}/`}, {href: `${otherHost}/`}]};
  await configureOnePassword({items: [bothHosts]});

  const concurrent = await Promise.all([signIn('/wrong', {lockDirectory: locks}),
    signIn('/wrong', {lockDirectory: locks, startOrigin: otherHost})]);
  const postsBeforeChange = postsTo('/wrong').length;
  await configureOnePassword({items: [{...bothHosts, updated_at: '2026-12-07T09:00:00Z'}]});
  const changed = await signIn('/wrong', {lockDirectory: locks});

  const outputs = concurrent.map(result => result.stdout).join('\n');
  assert.deepEqual(concurrent.map(result => result.code), [4, 4], outputs);
  assert(concurrent.every(result => result.stdout.includes('ask the user to fix the password of "Test site" in 1Password')), outputs);
  assert(concurrent.some(result => result.stdout.includes(`delete ${mark} only if they say it is right`)), outputs);
  assert.equal(postsBeforeChange, 1);
  assert.equal(changed.code, 4, changed.stdout);
  assert.equal(postsTo('/wrong').length, 2);
});

test('takes a sign-in that starts again after the password as a refusal', async () => {
  const locks = path.join(markLocks, 'back');
  await configureOnePassword();

  const result = await signIn('/back', {lockDirectory: locks});

  assert.equal(result.code, 4, result.stdout);
  assert.equal(postsTo('/back/password').length, 1);
  await fs.access(path.join(locks, `${SITE_ITEM}.rejected`));
});

test('leaves no refusal mark when the one-time code was refused', async () => {
  const locks = path.join(markLocks, 'code');
  await configureOnePassword({code: '000000'});

  const first = await signIn('/badcode', {lockDirectory: locks});
  const second = await signIn('/badcode', {lockDirectory: locks});

  assert.equal(first.code, 4, first.stdout);
  assert.equal(second.code, 4, second.stdout);
  assert.equal(postsTo('/badcode').length, 2);
  assert.deepEqual((await fs.readdir(locks)).filter(name => name.endsWith('.rejected')), []);
});

test('leaves no refusal mark when the server fails the password with an error', async () => {
  const locks = path.join(markLocks, 'outage');
  await configureOnePassword();

  const result = await signIn('/outage', {lockDirectory: locks});

  assert.equal(result.code, 4, result.stdout);
  assert.match(result.stdout, /HTTP 503/);
  assert.deepEqual((await fs.readdir(locks)).filter(name => name.endsWith('.rejected')), []);
});

test('keeps the refusal mark of an item without updated_at until its file is deleted', async () => {
  const locks = path.join(markLocks, 'undated');
  await configureOnePassword({items: [item({updatedAt: undefined})]});

  const first = await signIn('/undated', {lockDirectory: locks});
  const second = await signIn('/undated', {lockDirectory: locks});
  await fs.rm(path.join(locks, `${SITE_ITEM}.rejected`));
  const third = await signIn('/undated', {lockDirectory: locks});

  assert.deepEqual([first.code, second.code, third.code], [4, 4, 4], [first, second, third].map(result => result.stdout).join('\n'));
  assert.equal(postsTo('/undated').length, 2);
});

test('clicks the sign-in button of a page that ignores Enter', async () => {
  await configureOnePassword();

  const result = await signIn('/button');

  assert.equal(result.code, 0, result.stdout);
  assert.deepEqual(postsTo('/button'), [{username: USERNAME, password: PASSWORD}]);
});

test('signs in on a page with a strict content security policy', async () => {
  await configureOnePassword();

  const result = await signIn('/csp');

  assert.equal(result.code, 0, result.stdout);
  assert.equal(postsTo('/csp').length, 1);
});

test('lets one of two concurrent runs for a host sign in', async () => {
  await configureOnePassword();

  const results = await Promise.all([signIn('/con'), signIn('/con')]);

  assert.deepEqual(results.map(result => result.code), [0, 0], results.map(result => result.stdout).join('\n'));
  assert.deepEqual(results.map(result => result.stdout.split(':')[0]).sort(), ['already signed in', 'signed in']);
  assert.equal(postsTo('/con').length, 1);
  assert.equal((await onePasswordCalls()).filter(args => args.includes('--reveal')).length, 1);
});

test('lets runs that start on different hosts take turns at their shared sign-in host', async () => {
  await configureOnePassword({approvalMs: 1000});

  const results = await Promise.all([signIn('/hop'), signIn('/hop', {startOrigin: origin.replace('127.0.0.1', 'localhost')})]);

  assert.deepEqual(results.map(result => result.code), [0, 0], results.map(result => result.stdout).join('\n'));
  assert.deepEqual(results.map(result => result.stdout.split(':')[0]).sort(), ['already signed in', 'signed in']);
  assert.equal(postsTo('/hop/login').length, 1);
  assert.equal((await onePasswordCalls()).filter(args => args.includes('--reveal')).length, 1);
});

test('signs in on a page that logs the values it sends', async () => {
  await configureOnePassword();

  const result = await signIn('/chatty');

  assert.equal(result.code, 0, result.stdout);
  assert.deepEqual(postsTo('/chatty'), [{username: USERNAME, password: PASSWORD}]);
});

test('submits a form whose sign-in button turns on only after typing, without touching its other buttons', async () => {
  await configureOnePassword();

  const result = await signIn('/dashnext');

  assert.equal(result.code, 0, result.stdout);
  assert.equal(result.stdout, `signed in: ${origin}/dashnext/home (Test site)`);
  assert.deepEqual(postsTo('/dashnext'), [{email: USERNAME, password: PASSWORD}]);
  assert.deepEqual(postsTo('/dashnext/revealed'), []);
});

test('clicks the sign-in button rather than a button that signs in with another provider', async () => {
  await configureOnePassword();

  const result = await signIn('/providers');

  assert.equal(result.code, 0, result.stdout);
  assert.deepEqual(postsTo('/providers'), [{username: USERNAME, password: PASSWORD}]);
  assert.deepEqual(postsTo('/providers/google'), []);
});

test('enters the one-time code with the password when one form asks for both', async () => {
  await configureOnePassword();

  const result = await signIn('/combo');

  assert.equal(result.code, 0, result.stdout);
  assert.deepEqual(postsTo('/combo'), [{username: USERNAME, password: PASSWORD, otp: ONE_TIME_CODE}]);
});

test('stops before typing when one form asks for a one-time code that the item does not hold', async () => {
  await configureOnePassword({items: [item({oneTimeCode: false})]});

  const result = await signIn('/combo-again');

  assert.equal(result.code, 6, result.stdout);
  assert.equal(result.stdout, 'unsupported sign-in: the site asks for a one-time code that "Test site" does not hold');
  assert.deepEqual(postsTo('/combo-again'), []);
});

test('types the password into a field that stays read-only until it has focus', async () => {
  await configureOnePassword();

  const result = await signIn('/readonly');

  assert.equal(result.code, 0, result.stdout);
  assert.deepEqual(postsTo('/readonly'), [{username: USERNAME, password: PASSWORD}]);
});

test('leaves a password field on a signed-in settings page alone', async () => {
  await configureOnePassword();

  const result = await signIn('/smtp');

  assert.equal(result.code, 0, result.stdout);
  assert.equal(result.stdout, `already signed in: ${origin}/smtp`);
  assert.deepEqual(await onePasswordCalls(), []);
  assert.deepEqual(postsTo('/smtp'), []);
});

test('reads sign-in words only as whole words in the path and title', async () => {
  await configureOnePassword();

  const result = await signIn('/lessons');

  assert.equal(result.code, 0, result.stdout);
  assert.equal(result.stdout, `already signed in: ${origin}/lessons`);
  assert.deepEqual(await onePasswordCalls(), []);
});

test('reports a page that fails to load after the password step as not signed in', async () => {
  await configureOnePassword();
  const closed = net.createServer().listen(0, '127.0.0.1');
  await once(closed, 'listening');
  const {port} = closed.address();
  closed.close();

  const result = await signIn(`/neterror?port=${port}`);

  assert.equal(result.code, 4, result.stdout);
  assert.equal(result.stdout, 'not signed in: the page did not load after the password step');
});

test('reads its page check on a page that sends many events', async () => {
  await configureOnePassword();

  const result = await signIn('/busy');

  assert.equal(result.code, 0, result.stdout);
  assert.equal(result.stdout, `already signed in: ${origin}/busy`);
});

test('refuses a mapped item whose URLs do not include the host', async () => {
  await configureOnePassword({items: [item({id: 'other', title: 'Other site', href: 'https://example.com/'})]});
  const loginsPath = path.join(directory, 'logins.json');
  await fs.writeFile(loginsPath, JSON.stringify({sites: [{host: '127.0.0.1', item: 'other', title: 'Other site'}]}));

  const result = await signIn('/mismatch', {loginsPath});

  assert.equal(result.code, 3, result.stdout);
  assert.match(result.stdout, /^no 1Password item: .*Other site/);
  assert.deepEqual(postsTo('/mismatch'), []);
});

test('asks to fix logins.json when it maps the host to an id that 1Password does not have', async () => {
  await configureOnePassword();
  const loginsPath = path.join(directory, 'logins.json');
  await fs.writeFile(loginsPath, JSON.stringify({sites: [{host: '127.0.0.1', item: 'deleted-item'}]}));

  const result = await signIn('/stale', {loginsPath});

  assert.equal(result.code, 3, result.stdout);
  assert.equal(result.stdout, `no 1Password item: ${loginsPath} maps 127.0.0.1 to deleted-item, which 1Password does not have; fix the id there`);
  assert.deepEqual(postsTo('/stale'), []);
});

test('names the logins.json shape when the file has another shape', async () => {
  await configureOnePassword();
  const loginsPath = path.join(directory, 'logins.json');
  await fs.writeFile(loginsPath, JSON.stringify({sites: {host: '127.0.0.1', item: SITE_ITEM}}));

  const result = await signIn('/shape', {loginsPath});

  assert.equal(result.code, 1, result.stdout);
  assert.equal(result.stdout,
    `browser unavailable: ${loginsPath} must look like {"account": "<optional>", "sites": [{"host": "<host>", "item": "<item id>"}]}`);
  assert.deepEqual(postsTo('/shape'), []);
});

test('stops before typing when the item has no username for a username step', async () => {
  await configureOnePassword({items: [item({username: ''})]});

  const result = await signIn('/nouser');

  assert.equal(result.code, 3, result.stdout);
  assert.equal(result.stdout, 'no 1Password item: "Test site" has no username');
  assert.deepEqual(postsTo('/nouser'), []);
});

test('lists the titles and ids when several items match the host', async () => {
  await configureOnePassword({items: [item({id: 'a', title: 'First account'}), item({id: 'b', title: 'Second account'})]});

  const result = await signIn('/ambiguous');

  assert.equal(result.code, 2, result.stdout);
  assert.match(result.stdout, /First account \(a\), Second account \(b\)/);
  assert.equal((await onePasswordCalls()).filter(args => args.includes('--reveal')).length, 0);
});

test('reports a refused 1Password request', async () => {
  await configureOnePassword({denied: true});

  const result = await signIn('/denied');

  assert.equal(result.code, 5, result.stdout);
  assert.match(result.stdout, /^1Password failed: .*authorization prompt dismissed/);
});

test('reports a browser service that is not running', async () => {
  await configureOnePassword();
  const closed = net.createServer().listen(0, '127.0.0.1');
  await once(closed, 'listening');
  const serviceUrl = `http://127.0.0.1:${closed.address().port}/mcp`;
  closed.close();

  const result = await signIn('/one', {serviceUrl});

  assert.equal(result.code, 1, result.stdout);
  assert.match(result.stdout, /^browser unavailable: /);
});

test('leaves the query of an address it could not open out of its result', async () => {
  await configureOnePassword();
  const closed = net.createServer().listen(0, '127.0.0.1');
  await once(closed, 'listening');
  const unreachable = `https://127.0.0.1:${closed.address().port}`;
  closed.close();

  const result = await signIn('/login?token=SECRET-TOKEN', {startOrigin: unreachable});

  assert.equal(result.code, 1, result.stdout);
  assert.match(result.stdout, /^browser unavailable: /);
  assert(!result.stdout.includes('SECRET-TOKEN'), result.stdout);
});

test('reports a lock directory it cannot create', async () => {
  await configureOnePassword();
  const file = path.join(directory, 'not-a-directory');
  await fs.writeFile(file, '');

  const result = await signIn('/one', {lockDirectory: path.join(file, 'locks')});

  assert.equal(result.code, 1, result.stdout);
  assert.equal(result.stdout, `browser unavailable: cannot use the lock directory ${path.join(file, 'locks')}: ENOTDIR`);
  assert.deepEqual(await onePasswordCalls(), []);
});

test('takes over a lock left by a process that exited', async () => {
  await configureOnePassword();
  const exited = spawn(process.execPath, ['-e', '']);
  await once(exited, 'exit');
  await fs.mkdir(lockDir, {recursive: true});
  await fs.writeFile(path.join(lockDir, '127.0.0.1.lock'), String(exited.pid));

  const result = await signIn('/home');

  assert.equal(result.code, 0, result.stdout);
});

test('takes over a lock older than any run even when its process id is in use again', async () => {
  await configureOnePassword();
  const lock = path.join(lockDir, '127.0.0.1.lock');
  await fs.mkdir(lockDir, {recursive: true});
  await fs.writeFile(lock, String(process.pid));
  const longAgo = new Date(Date.now() - 10 * 60 * 1000);
  await fs.utimes(lock, longAgo, longAgo);

  // Long enough for a cold browser start, short enough that waiting on the lock fails the test quickly.
  const result = await signIn('/home', {deadlineMs: 30000});

  assert.equal(result.code, 0, result.stdout);
});

test('waits for a lock whose owner it cannot read instead of removing it', async () => {
  await configureOnePassword();
  const lock = path.join(lockDir, '127.0.0.1.lock');
  await fs.mkdir(lockDir, {recursive: true});
  // Stands for a lock that another run removes and takes again between this run's link and read.
  await fs.symlink(path.join(lockDir, 'missing'), lock);

  const result = await signIn('/home', {deadlineMs: 3000});
  const kept = await fs.lstat(lock).then(() => true, () => false);
  await fs.rm(lock, {force: true});

  assert.equal(result.code, 1, result.stdout);
  assert.equal(result.stdout, 'browser unavailable: another sign-in to 127.0.0.1 is still running');
  assert(kept, 'the unreadable lock was removed');
});

test('runs as a command through a linked path', async () => {
  const link = path.join(directory, 'login-link.mjs');
  await fs.symlink(fileURLToPath(new URL('./login-1password.mjs', import.meta.url)), link);

  const result = spawnSync(process.execPath, [link], {encoding: 'utf8'});

  assert.equal(result.status, 6, result.stdout + result.stderr);
  assert.equal(result.stdout.trim(), 'unsupported sign-in: usage: node login-1password.mjs <https URL>');
});

// Stops the shared server, so it stays the last test.
test('leaves no copy of the password in outputs, artifacts or the browser profile', async () => {
  // Closing the last session quits Chrome cleanly, so it writes its pending profile data before the scan.
  await otherSession.transport.terminateSession();
  await otherSession.client.close();
  await waitForChromeExit();
  server.kill();
  await serverExited;
  const encodings = [PASSWORD, JSON.stringify(PASSWORD).slice(1, -1), PASSWORD.replaceAll('\\', '\\\\').replaceAll("'", "\\'"),
    encodeURIComponent(PASSWORD), new URLSearchParams({p: PASSWORD}).toString().slice(2), Buffer.from(PASSWORD).toString('base64')];
  const files = [...await filesUnder(path.join(directory, 'artifacts')), ...await filesUnder(profile), ...await filesUnder(lockDir),
    ...await filesUnder(markLocks)];
  const buffers = await Promise.all(files.map(file => fs.readFile(file)));
  // Chrome stores some text as UTF-16, at either byte alignment.
  const texts = [...outputs, serverErrors.join('\n'), ...buffers.flatMap(buffer =>
    [buffer.toString('latin1'), buffer.toString('utf16le'), buffer.subarray(1).toString('utf16le')])];

  const copies = encodings.filter(encoding => texts.some(text => text.includes(encoding)));

  assert.deepEqual(copies, []);
  assert.equal(await countRows(path.join(profile, 'Default', 'Login Data'), 'logins'), 0);
  assert.equal(await countRows(path.join(profile, 'Default', 'Web Data'), 'autofill'), 0);
});
