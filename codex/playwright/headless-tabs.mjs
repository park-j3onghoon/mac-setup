// A persistent context shares the login. Its "page" event also includes other
// clients' tabs, so register a page only from its creator or its known opener.
export function scopeHeadlessTabs(context, track) {
  const onCreated = context._onPageCreated.bind(context);
  let closing = false;
  const pending = new Set();
  async function finish(operation) {
    pending.add(operation);
    try { return await operation; } finally { pending.delete(operation); }
  }
  const register = (page, name) => {
    if (context.workPages.has(page) || page.isClosed()) return;
    if (closing) {
      void finish(page.close()).catch(() => {});
      return;
    }
    track(page);
    onCreated(page, name);
    page.on('popup', popup => register(popup, name));
  };
  context._onPageCreated = (page, name) => {
    if (name) register(page, name); // Named contexts already belong to this client.
  };
  async function newTab(name) {
    const browserContext = await context.ensureBrowserContext(name);
    const page = await browserContext.newPage();
    register(page, name);
    if (closing) throw new Error('Browser session closed while opening a tab.');
    const tab = context.tabs().find(tab => tab.page === page);
    context._setCurrentTab(tab);
    return tab;
  }
  context.newTab = name => {
    if (closing) throw new Error('Browser session closed.');
    return finish(newTab(name));
  };
  return async () => {
    closing = true;
    while (pending.size) await Promise.allSettled([...pending]);
  };
}
