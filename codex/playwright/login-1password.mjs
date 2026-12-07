// Signs the shared headless Chrome profile in to one site with the site's 1Password Login item.
// Credentials stay in this process: never print them or pass them in arguments, files or logs.
import {execFile} from 'node:child_process';
import {randomBytes} from 'node:crypto';
import fs from 'node:fs/promises';
import {createRequire} from 'node:module';
import os from 'node:os';
import path from 'node:path';
import {setTimeout as delay} from 'node:timers/promises';
import {fileURLToPath} from 'node:url';
import {promisify} from 'node:util';

const {Client, StreamableHTTPClientTransport} = createRequire(import.meta.url)('playwright-core/lib/utilsBundle');
const execFileAsync = promisify(execFile);

const DEFAULT_MCP_URL = 'http://127.0.0.1:8933/mcp';
const DEFAULT_OP_PATH = '/opt/homebrew/bin/op';
const DEFAULT_LOGINS_PATH = fileURLToPath(new URL('../../private/codex/playwright/logins.json', import.meta.url));
const DEFAULT_LOCK_DIR = path.join(os.homedir(), '.local/share/codex-playwright/headless/login-locks');
// Ends before the 120 s default Bash timeout, leaving time to close the browser session and print the result.
const DEADLINE_MS = 110000;
const CALL_TIMEOUT_MS = 30000;
const OP_TIMEOUT_MS = 45000;
const CLOSE_TIMEOUT_MS = 5000;
const LOCK_POLL_MS = 500;
const STALE_LOCK_MS = 2 * DEADLINE_MS;
const TOTP_PERIOD_S = 30;
const TOTP_MIN_REMAINING_S = 5;
const LOOPBACK_HOSTS = ['127.0.0.1', 'localhost'];
// Exit statuses are documented in README.md.
const Outcome = Object.freeze({
  browserUnavailable: {code: 1, label: 'browser unavailable'},
  ambiguousItem: {code: 2, label: 'several 1Password items match'},
  noItem: {code: 3, label: 'no 1Password item'},
  notSignedIn: {code: 4, label: 'not signed in'},
  onePasswordFailed: {code: 5, label: '1Password failed'},
  unsupported: {code: 6, label: 'unsupported sign-in'},
});

class SignInStopped extends Error {
  constructor(outcome, message) {
    super(message);
    this.outcome = outcome;
  }
}

// A failure whose message holds no credentials.
class SafeError extends Error {}

export async function main(argv, options = {}) {
  try {
    if (argv.length !== 1) throw new SignInStopped(Outcome.unsupported, 'usage: node login-1password.mjs <https URL>');
    const result = await signIn({...options, url: argv[0]});
    console.log(`${result.status}: ${result.url}${result.title ? ` (${result.title})` : ''}`);
    return 0;
  } catch (error) {
    if (!(error instanceof SignInStopped)) throw error;
    console.log(`${error.outcome.label}: ${error.message}`);
    return error.outcome.code;
  }
}

async function signIn({url, mcpUrl = DEFAULT_MCP_URL, opPath = DEFAULT_OP_PATH, loginsPath = DEFAULT_LOGINS_PATH,
  lockDir = DEFAULT_LOCK_DIR, allowLoopbackHttp = false, deadlineMs = DEADLINE_MS}) {
  const target = parseTarget(url, allowLoopbackHttp);
  const flow = {deadline: {at: Date.now() + deadlineMs, ms: deadlineMs}, submittedSecret: false};
  const locks = new Map();
  // Runs for one host take turns, so a second run finds the first one's sign-in instead of submitting again.
  const takeTurn = async host => {
    if (!locks.has(host)) locks.set(host, await acquireLock(lockDir, host, flow.deadline));
  };
  try {
    await takeTurn(target.hostname);
    const browser = await openBrowser(mcpUrl, flow.deadline);
    try {
      return await completeSignIn({target, browser, flow, allowLoopbackHttp, loginsPath, opPath, lockDir, takeTurn});
    } finally {
      await browser.close();
    }
  } catch (error) {
    if (error instanceof SignInStopped) throw error;
    const outcome = flow.submittedSecret ? Outcome.notSignedIn : Outcome.browserUnavailable;
    throw new SignInStopped(outcome, error instanceof SafeError ? error.message : `unexpected ${error.name}`);
  } finally {
    // A lock left behind is taken over by the next run, so it must not replace the result.
    for (const release of locks.values()) await release().catch(() => {});
  }
}

async function completeSignIn({target, browser, flow, allowLoopbackHttp, loginsPath, opPath, lockDir, takeTurn}) {
  const attribute = `data-ai-login-${randomBytes(16).toString('hex')}`;
  const openSignIn = async () => {
    await browser.run('browser_navigate', {url: target.href});
    const page = await readPage(browser, attribute);
    if (page.form === 'none') {
      if (page.httpStatus >= 400)
        throw new SignInStopped(Outcome.unsupported, `${printable(page.url)} answered HTTP ${page.httpStatus} without a sign-in form`);
      return page;
    }
    requireSupportedPage(page, allowLoopbackHttp);
    return page;
  };
  let page = await openSignIn();
  // Runs that start on different hosts can share one sign-in host; the one that waited there opens the page again.
  if (page.form !== 'none' && page.url.hostname !== target.hostname) {
    await takeTurn(page.url.hostname);
    page = await openSignIn();
  }
  if (page.form === 'none') return {status: 'already signed in', url: printable(page.url)};
  const host = page.url.hostname;
  const stayOnSignIn = url => {
    if (!isSecure(url, allowLoopbackHttp)) throw new SignInStopped(Outcome.unsupported, `${url.origin} is not https; nothing was sent`);
    if (url.hostname !== host)
      throw new SignInStopped(Outcome.unsupported, `the sign-in moved from ${host} to ${url.hostname}; nothing was sent there`);
  };
  const logins = await readLogins(loginsPath);
  const op = onePassword(opPath, logins.account, flow.deadline);
  const item = await chooseItem(op, host, logins);
  // Every try of a refused password counts toward the site's lockout, and runs from other AI sessions would make it
  // again, so the refusal is kept until the item changes. An item can serve several hosts, so its runs also take turns.
  await takeTurn(`item-${item.id}`);
  const rejection = path.join(lockDir, `${item.id}.rejected`);
  const rejectedAt = await fs.readFile(rejection, 'utf8').catch(error => { if (error.code !== 'ENOENT') throw error; });
  const askUser = `ask the user to fix the password of "${item.title}" in 1Password`;
  if (rejectedAt === item.updatedAt)
    throw new SignInStopped(Outcome.notSignedIn,
      `the password was refused on an earlier run; ${askUser}, and delete ${rejection} only if they say it is right`);
  const filled = new Set();
  let step;
  for (;;) {
    requireSupportedPage(page, allowLoopbackHttp);
    stayOnSignIn(page.url);
    if (filled.has(page.form)) {
      // A sign-in form right after the password refuses it, unless the server failed (5xx) and judged nothing.
      if (step !== 'password' || page.httpStatus >= 500) {
        const status = page.httpStatus >= 400 ? ` (HTTP ${page.httpStatus})` : '';
        throw new SignInStopped(Outcome.notSignedIn, `still on the ${page.form} step after the ${step} step${status}; not retried`);
      }
      await fs.writeFile(rejection, item.updatedAt, {mode: 0o600});
      throw new SignInStopped(Outcome.notSignedIn,
        `${host} showed its sign-in form again after the password; ${askUser}, since runs with it stop until the item changes`);
    }
    await fillStep({browser, page, item, op, flow, stayOnSignIn});
    filled.add(page.form);
    await submit(browser, page);
    step = page.form;
    page = await readPage(browser, attribute);
    if (page.form === 'none') {
      // A page that fails to load shows as chrome-error://chromewebdata/.
      if (!['http:', 'https:'].includes(page.url.protocol))
        throw new SignInStopped(Outcome.notSignedIn, `the page did not load after the ${step} step`);
      if (page.httpStatus >= 400)
        throw new SignInStopped(Outcome.notSignedIn, `${printable(page.url)} answered HTTP ${page.httpStatus} after the ${step} step`);
      return {status: 'signed in', url: printable(page.url), title: item.title};
    }
  }
}

async function fillStep({browser, page, item, op, flow, stayOnSignIn}) {
  // The page can rewrite the marks, so the selector itself keeps the password out of text fields.
  const typeInto = async (name, text, {secret = false, type = ''} = {}) => {
    const ref = await browser.focus(`input${type}[${page.attribute}="${name}"]`, stayOnSignIn);
    if (secret) flow.submittedSecret = true;
    await browser.type(ref, text);
  };
  // Checked before anything is typed, so a form the item cannot complete is not submitted.
  if (page.code && !item.hasOneTimeCode)
    throw new SignInStopped(Outcome.unsupported, `the site asks for a one-time code that "${item.title}" does not hold`);
  if (page.username) {
    if (!item.username) throw new SignInStopped(Outcome.noItem, `"${item.title}" has no username`);
    await typeInto('username', item.username);
  }
  if (page.form === 'password') await typeInto('password', item.password, {secret: true, type: '[type=password]'});
  if (page.code) await typeInto('code', await readOneTimeCode(op, item.id, flow.deadline), {secret: true});
}

async function submit(browser, page) {
  const settle = {waitForSettled: true};
  try {
    if (page.submit) await browser.run('browser_click', {element: 'sign-in button', target: `[${page.attribute}="submit"]`, ...settle});
    else await browser.run('browser_press_key', {key: 'Enter', ...settle});
  } catch (error) {
    if (!isNavigationRace(error)) throw error;
  }
}

// Forms the page check reports but this helper does not fill.
const unsupportedForms = new Map([
  ['iframe', host => `the sign-in form on ${host} is inside a frame`],
  ['shadow', host => `the sign-in form on ${host} is inside a shadow root`],
  ['several-passwords', host => `${host} shows several password fields`],
  ['new-password', host => `${host} asks for a new password`],
]);

function requireSupportedPage(page, allowLoopbackHttp) {
  const unsupported = unsupportedForms.get(page.form);
  if (unsupported) throw new SignInStopped(Outcome.unsupported, unsupported(page.url.hostname));
  if (!isSecure(page.url, allowLoopbackHttp))
    throw new SignInStopped(Outcome.unsupported, `${page.url.origin} is not https; nothing was sent`);
}

async function readPage(browser, attribute) {
  for (;;) {
    try {
      const form = parseEvaluation(await browser.run('browser_evaluate',
        {function: `async () => JSON.stringify(await (${detectLoginForm})(${JSON.stringify(attribute)}))`}));
      // The evaluation runs in the page and the page can forge it, so the URL and status come from the browser.
      const {url, httpStatus} = trustedPageState(await browser.run('browser_snapshot', {depth: 1}));
      return {...form, url, httpStatus, attribute};
    } catch (error) {
      if (!isNavigationRace(error)) throw error;
    }
  }
}

// The page returns its state as a JSON string, which the server prints on one line; the server can add notes
// after it, such as how many older events it omitted.
function parseEvaluation(text) {
  const line = text.match(/(?:^|\n)### Result\n(.*)/)?.[1];
  try { return JSON.parse(JSON.parse(line)); } catch { throw new SafeError('the page did not return its sign-in state'); }
}

// The page section lists the URL first; the browser adds a status line only for a status outside 2xx.
function trustedPageState(text) {
  const section = text.match(/(?:^|\n)### Page\n((?:- .*(?:\n|$))*)/)?.[1] ?? '';
  const url = section.match(/^- Page URL: (.+)/)?.[1];
  if (!url) throw new SafeError('the browser did not report the page URL');
  return {url: new URL(url), httpStatus: Number(section.match(/^- HTTP status: (\d+)/m)?.[1] ?? 200)};
}

// The element's own line comes last at the top level, after any listing the page adds in front of it.
function snapshotRef(text) {
  const yaml = text.match(/(?:^|\n)### Snapshot\n```yaml\n([\s\S]*?)\n```/)?.[1] ?? '';
  const line = yaml.split('\n').findLast(line => line.startsWith('- ')) ?? '';
  return [...line.matchAll(/\[ref=((?:f\d+)?e\d+)\]/g)].at(-1)?.[1];
}

const isNavigationRace = error => error instanceof SafeError && /Execution context was destroyed|frame was detached|navigation/i.test(error.message);
const isSecure = (url, allowLoopbackHttp) => url.protocol === 'https:' ||
  (allowLoopbackHttp && url.protocol === 'http:' && LOOPBACK_HOSTS.includes(url.hostname));
const printable = url => url.origin + url.pathname;

function parseTarget(url, allowLoopbackHttp) {
  const target = URL.parse(url);
  if (!target) throw new SignInStopped(Outcome.unsupported, `not a URL: ${url}`);
  if (!isSecure(target, allowLoopbackHttp)) throw new SignInStopped(Outcome.unsupported, `${target.origin} is not https`);
  return target;
}

async function readLogins(loginsPath) {
  let text;
  try { text = await fs.readFile(loginsPath, 'utf8'); } catch (error) {
    if (error.code === 'ENOENT') return {path: loginsPath, sites: []};
    throw error;
  }
  let logins;
  try { logins = JSON.parse(text); } catch (error) { throw new SafeError(`${loginsPath} is not valid JSON: ${error.message}`); }
  if (!isLogins(logins))
    throw new SafeError(`${loginsPath} must look like {"account": "<optional>", "sites": [{"host": "<host>", "item": "<item id>"}]}`);
  return {path: loginsPath, account: logins.account, sites: logins.sites ?? []};
}

// The file is written by hand, so its shape is checked before its values reach op arguments.
const isLogins = value => typeof value === 'object' && value !== null && !Array.isArray(value) &&
  ['undefined', 'string'].includes(typeof value.account) && Array.isArray(value.sites ?? []) &&
  (value.sites ?? []).every(site => typeof site?.host === 'string' && typeof site?.item === 'string');

async function chooseItem(op, host, logins) {
  const mapped = logins.sites.find(site => site.host === host)?.item;
  const id = mapped ?? await findItemId(op, host);
  const item = parseItem(await op(['item', 'get', id, '--reveal', '--format', 'json']).catch(error => {
    // A mapped id goes stale when its item is made again, and op names an id it cannot find this way.
    if (mapped && /isn't an item/.test(error.message))
      throw new SignInStopped(Outcome.noItem, `${logins.path} maps ${host} to ${id}, which 1Password does not have; fix the id there`);
    throw error;
  }));
  if (!item.hosts.includes(host)) throw new SignInStopped(Outcome.noItem, `"${item.title}" has no URL for ${host}`);
  if (!item.password) throw new SignInStopped(Outcome.noItem, `"${item.title}" has no password`);
  return item;
}

async function findItemId(op, host) {
  const items = parseJson(await op(['item', 'list', '--categories', 'Login', '--format', 'json']));
  const matches = items.filter(item => hostsOf(item).includes(host));
  if (!matches.length) throw new SignInStopped(Outcome.noItem, `no Login item has a URL for ${host}`);
  if (matches.length > 1)
    throw new SignInStopped(Outcome.ambiguousItem,
      `${host}: ${matches.map(item => `${item.title} (${item.id})`).join(', ')}; add the chosen id to logins.json`);
  return matches[0].id;
}

function parseItem(text) {
  const item = parseJson(text);
  const fields = item.fields ?? [];
  const value = purpose => fields.find(field => field.purpose === purpose)?.value;
  return {
    id: item.id, title: item.title,
    // op's documentation does not list this key; without it a refusal stays until its file is deleted.
    updatedAt: item.updated_at ?? '',
    hosts: hostsOf(item),
    username: value('USERNAME'), password: value('PASSWORD'),
    hasOneTimeCode: fields.some(field => field.type === 'OTP'),
  };
}

// V8 quotes part of the input in JSON syntax errors, and op output holds secrets.
function parseJson(text) {
  try { return JSON.parse(text); } catch { throw new SignInStopped(Outcome.onePasswordFailed, 'op printed something other than JSON'); }
}

const hostsOf = item => (item.urls ?? []).map(({href}) => URL.parse(href.includes('://') ? href : `https://${href}`)?.hostname);

async function readOneTimeCode(op, id, deadline) {
  const remainingSeconds = TOTP_PERIOD_S - Math.floor(Date.now() / 1000) % TOTP_PERIOD_S;
  if (remainingSeconds < TOTP_MIN_REMAINING_S) await delay(timeLeft(deadline, remainingSeconds * 1000 + 500));
  return (await op(['item', 'get', id, '--otp'])).trim();
}

function onePassword(opPath, account, deadline) {
  return async args => {
    const timeout = timeLeft(deadline, OP_TIMEOUT_MS);
    try {
      const options = {timeout, maxBuffer: 4 * 1024 * 1024};
      return (await execFileAsync(opPath, account ? [...args, '--account', account] : args, options)).stdout;
    } catch (error) {
      if (error.code === 'ENOENT') throw new SignInStopped(Outcome.onePasswordFailed, `1Password CLI not found at ${opPath}`);
      if (error.killed && timeout < OP_TIMEOUT_MS) throw outOfTime(deadline);
      if (error.killed)
        throw new SignInStopped(Outcome.onePasswordFailed, `no answer within ${OP_TIMEOUT_MS / 1000} s; approve the Touch ID prompt or unlock 1Password`);
      throw new SignInStopped(Outcome.onePasswordFailed, String(error.stderr).trim().split('\n')[0] || `op exited with ${error.code}`);
    }
  };
}

async function openBrowser(mcpUrl, deadline) {
  const transport = new StreamableHTTPClientTransport(new URL(mcpUrl));
  // runtime.mjs keeps no console file for sessions with this name.
  const client = new Client({name: 'login-1password', version: '1'});
  const connectTimeout = timeLeft(deadline, CALL_TIMEOUT_MS);
  try { await client.connect(transport, {timeout: connectTimeout}); } catch {
    throw new SignInStopped(Outcome.browserUnavailable, `the shared browser does not answer at ${mcpUrl}`);
  }
  const call = (name, args) => client.callTool({name, arguments: args}, undefined, {timeout: timeLeft(deadline, CALL_TIMEOUT_MS)});
  const run = async (name, args) => {
    const result = await call(name, args).catch(error => { throw new SafeError(`${name} failed: ${error.message}`); });
    const text = result.content.map(item => item.text).join('\n');
    if (result.isError) throw new SafeError(describeToolError(text));
    return text;
  };
  return {
    run,
    // A snapshot reference resolves only in the document the snapshot was taken in, and the page URL comes
    // with the snapshot, so a document that replaces the checked one afterwards cannot receive the text.
    // Some forms keep a field read-only until it has focus, to stop browsers from filling it. The field is found
    // by its mark in the page: a server still running an older runtime.mjs returns no value for an evaluate given
    // a target.
    async focus(selector, checkPage) {
      const text = await run('browser_snapshot', {target: selector});
      checkPage(trustedPageState(text).url);
      const ref = snapshotRef(text);
      if (!ref) throw new SafeError('the sign-in field is hidden or covered');
      const editable = await run('browser_evaluate', {function: `() => {
        const field = document.querySelector(${JSON.stringify(selector)});
        field?.focus();
        return Boolean(field && !field.readOnly);
      }`});
      if (!/(?:^|\n)### Result\ntrue(?:\n|$)/.test(editable))
        throw new SignInStopped(Outcome.unsupported, 'the sign-in field stays read-only after it gets focus');
      return ref;
    },
    // The browser_type response repeats the typed text, so drop it even when it reports an error.
    async type(ref, text) {
      const result = await call('browser_type', {element: 'sign-in field', target: ref, text}).catch(() => ({isError: true}));
      if (result.isError) throw new SafeError('the sign-in page changed while its field was being filled');
    },
    async close() {
      // A server that stops answering must not hold back the result line; closing the client aborts the request.
      await Promise.race([transport.terminateSession().catch(() => {}), delay(CLOSE_TIMEOUT_MS, undefined, {ref: false})]);
      await client.close().catch(() => {});
    },
  };
}

// Caps a wait at what is left of the run, so the result line comes out before the caller gives up.
function timeLeft(deadline, limitMs) {
  const remainingMs = deadline.at - Date.now();
  if (remainingMs <= 0) throw outOfTime(deadline);
  return Math.min(limitMs, remainingMs);
}

const outOfTime = deadline => new SafeError(`sign-in did not finish within ${deadline.ms / 1000} s`);

function describeToolError(text) {
  const message = text.replace(/^### Error\n/, '').trim();
  if (message.includes('Browser is already in use'))
    return 'another Chrome holds the shared profile; quit its sign-in window (Command-Q) or wait for it to close';
  // Like the result line, addresses keep only their origin and path; a query can hold a sign-in token.
  return message.split('\n')[0].slice(0, 300).replace(/https?:\/\/[^\s"'<>]+/g, href => {
    const url = URL.parse(href);
    return url ? printable(url) : href;
  });
}

async function acquireLock(lockDir, host, deadline) {
  const lock = path.join(lockDir, `${host}.lock`);
  const unusable = error => new SafeError(`cannot use the lock directory ${lockDir}: ${error.code ?? error.name}`);
  await fs.mkdir(lockDir, {recursive: true, mode: 0o700}).catch(error => { throw unusable(error); });
  for (;;) {
    // link() publishes the PID together with the lock, so no reader sees an empty lock file.
    const draft = `${lock}.${process.pid}`;
    try {
      await fs.writeFile(draft, String(process.pid), {mode: 0o600});
      await fs.link(draft, lock);
      return () => fs.rm(lock, {force: true});
    } catch (error) {
      if (error.code !== 'EEXIST') throw unusable(error);
    } finally {
      await fs.rm(draft, {force: true});
    }
    const owner = await fs.readFile(lock, 'utf8').then(Number, () => undefined);
    // A lock that cannot be read is changing hands. A lock that was read is stale when its process is gone, or
    // when it is older than any run, because the process id of a crashed run can come back as another process.
    if (owner !== undefined && (!isRunning(owner) || await isOlderThan(lock, STALE_LOCK_MS))) {
      await fs.rm(lock, {force: true});
      continue;
    }
    if (Date.now() > deadline.at) throw new SignInStopped(Outcome.browserUnavailable, `another sign-in to ${host} is still running`);
    await delay(LOCK_POLL_MS);
  }
}

const isOlderThan = (file, ms) => fs.stat(file).then(stat => Date.now() - stat.mtimeMs > ms, () => false);

function isRunning(pid) {
  if (!Number.isInteger(pid) || pid <= 0) return false;
  try {
    process.kill(pid, 0);
    return true;
  } catch (error) {
    return error.code === 'EPERM';
  }
}

// Runs in the page through browser_evaluate. It marks the fields to fill with the run's attribute and
// reports the sign-in step it found. A page drawn by script gets until it has been quiet for 3 s, and
// fields this run marked before submitting mean the response has not replaced them yet.
async function detectLoginForm(attribute) {
  const submittedFields = [...document.querySelectorAll(`input[${attribute}]`)];
  // Whole words, so that paths and titles like /lessons or Authors do not count.
  const signInWords = /\b(?:log ?in|sign ?in|auth(?:entic\w*)?|sso)\b|로그인/i;
  const continueWords = /next|continue|submit|verify|다음|계속|확인/i;
  const usernameWords = /user|e-?mail|login|account|아이디|이메일/i;
  const codeWords = /otp|totp|mfa|2fa|one.?time|verif|passcode|code|token|인증/i;
  const verifyWords = /\b(?:otp|mfa|2fa|two.?(?:factor|step)|one.?time|verif\w*)\b|인증/i;
  const started = Date.now();
  let changedAt = Date.now();
  const observer = new MutationObserver(records => {
    if (records.some(record => record.attributeName !== attribute)) changedAt = Date.now();
  });
  observer.observe(document.documentElement, {subtree: true, childList: true, attributes: true, characterData: true});
  const shown = element => {
    const box = element.getBoundingClientRect();
    return box.width > 0 && box.height > 0 && getComputedStyle(element).visibility !== 'hidden';
  };
  // A read-only field that is empty becomes editable on focus; one that shows a value only displays it.
  const fillable = input => shown(input) && !input.disabled && !(input.readOnly && input.value);
  const describe = input => [input.name, input.id, input.placeholder, input.getAttribute('aria-label')].join(' ');
  // Autocomplete holds space-separated tokens, such as "username webauthn".
  const hasToken = (input, ...tokens) => (input.getAttribute('autocomplete') ?? '').toLowerCase().split(/\s+/)
    .some(token => tokens.includes(token));
  const textInputs = root => [...root.querySelectorAll('input')]
    .filter(input => ['text', 'email', 'tel', 'number'].includes(input.type) && fillable(input));
  const isCode = input => hasToken(input, 'one-time-code') || codeWords.test(describe(input));
  const findUsername = (root, before) => {
    const inputs = textInputs(root).filter(input => !isCode(input));
    return inputs.find(input => hasToken(input, 'username', 'email')) ??
      inputs.find(input => input.type === 'email' || usernameWords.test(describe(input))) ??
      (before && inputs.filter(input => input.compareDocumentPosition(before) & Node.DOCUMENT_POSITION_FOLLOWING).at(-1));
  };
  const label = button => `${button.textContent} ${button.value ?? ''} ${button.getAttribute('aria-label') ?? ''}`;
  const buttonWords = /^(?:log ?in|sign ?in|next|continue|submit|verify|로그인|다음|계속|확인)$/i;
  // A sign-in button can stay disabled until the fields hold text. A button of another form submits that form,
  // and a button named only by a sign-in word comes before one that also names a provider, like "Continue with Google".
  const findSubmit = root => {
    const owner = root instanceof HTMLFormElement ? root : null;
    const buttons = [...root.querySelectorAll('button, input[type=submit], input[type=button], [role=button]')]
      .filter(button => shown(button) && ('form' in button ? button.form : button.closest('form')) === owner);
    return buttons.find(button => owner && button.type === 'submit') ??
      buttons.find(button => buttonWords.test(label(button).trim())) ??
      buttons.find(button => signInWords.test(label(button)) || continueWords.test(label(button))) ??
      (buttons.length === 1 ? buttons[0] : undefined);
  };
  const inspect = () => {
    for (const element of document.querySelectorAll(`[${attribute}]`)) element.removeAttribute(attribute);
    const passwords = [...document.querySelectorAll('input[type=password]')].filter(fillable);
    const mark = (form, fields) => {
      for (const [name, element] of Object.entries(fields)) element?.setAttribute(attribute, name);
      const inputs = [fields.username, fields.password, fields.code].filter(Boolean);
      return {state: {form, username: Boolean(fields.username), code: Boolean(fields.code), submit: Boolean(fields.submit)}, inputs};
    };
    const unsupported = form => ({state: {form}, inputs: []});
    // Sign-up and password change forms ask for the password twice.
    if (passwords.length > 1) return unsupported('several-passwords');
    if (passwords.length === 1) {
      const [password] = passwords;
      const root = password.form ?? document;
      const submit = findSubmit(root);
      const signInPage = signInWords.test(`${location.pathname} ${document.title} ${submit ? label(submit) : ''}`);
      // Some sign-in forms call their password new to keep browsers from filling it; without sign-in words it is a new one.
      if (hasToken(password, 'new-password') && !signInPage) return unsupported('new-password');
      // A password field on a signed-in settings page, such as a mail server's, is not a sign-in step.
      if (signInPage || hasToken(password, 'current-password')) {
        // Some forms ask for the one-time code together with the password.
        const code = password.form && textInputs(password.form).find(isCode);
        return mark('password', {username: findUsername(root, password), password, code, submit});
      }
    }
    const code = textInputs(document).find(isCode);
    if (code) {
      // A promo or search code field on a signed-in page is not a sign-in step.
      const submit = findSubmit(code.form ?? document);
      const hints = `${location.pathname} ${document.title} ${code.form?.innerText ?? ''} ${submit?.textContent ?? ''}`;
      if (hasToken(code, 'one-time-code') || signInWords.test(hints) || verifyWords.test(hints)) return mark('code', {code, submit});
    }
    const username = findUsername(document);
    const submit = username && findSubmit(username.form ?? document);
    const hints = `${location.pathname} ${document.title} ${submit?.textContent ?? ''}`;
    if (username && signInWords.test(hints)) return mark('username', {username, submit});
    // The helper fills only the top document. A frame from another origin cannot be read, so it stays unseen.
    const asksToSignIn = root => [...root.querySelectorAll('input[type=password]')].some(fillable) ||
      Boolean(root.location && findUsername(root) && signInWords.test(`${root.location.pathname} ${root.title}`));
    if ([...document.querySelectorAll('iframe')].some(frame => frame.contentDocument && asksToSignIn(frame.contentDocument)))
      return unsupported('iframe');
    if (openShadowRoots(document).some(asksToSignIn)) return unsupported('shadow');
    return unsupported('none');
  };
  const openShadowRoots = root => [...root.querySelectorAll('*')]
    .flatMap(element => element.shadowRoot ? [element.shadowRoot, ...openShadowRoots(element.shadowRoot)] : []);
  try {
    for (;;) {
      const {state, inputs} = inspect();
      const unanswered = submittedFields.some(field => field.isConnected) && inputs.every(input => submittedFields.includes(input));
      const settled = document.readyState === 'complete' && Date.now() - changedAt >= 3000 && performance.now() >= 5000;
      if (Date.now() - started >= 20000 || (!unanswered && (state.form !== 'none' || settled))) return state;
      await new Promise(resolve => setTimeout(resolve, 250));
    }
  } finally {
    observer.disconnect();
  }
}

if (import.meta.main) process.exitCode = await main(process.argv.slice(2));
