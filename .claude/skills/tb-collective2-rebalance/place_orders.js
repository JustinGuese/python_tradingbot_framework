async (page) => {
  // Template: targets.py fills the placeholders and writes .playwright-mcp/c2_orders.js.
  const orders = __ORDERS__;
  const workingBefore = __WORKING__;
  if (!page.url().includes('/webtrader/__STRATEGY__')) return { abort: 'wrong page', url: page.url() };
  const f = page.frames().find((fr) => fr.url().includes('/wt'));
  if (!f) return { abort: 'WebTrader iframe not found' };
  const body = () => f.locator('body').innerText();
  const count = async () => Number((await body()).match(/Orders \((\d+)\/\d+\)/)[1]);

  // Also stops a second run of the same file from doubling every order.
  if ((await count()) !== workingBefore)
    return { abort: 'working-order count changed; rerun targets.py', expected: workingBefore, seen: await count() };

  const done = [];
  for (const [sym, side, qty] of orders) {
    const n = await count();
    const search = f.locator('input[placeholder="Equity symbol"]:visible');
    await search.click({ timeout: 8000 });
    await search.fill('');
    await search.pressSequentially(sym, { delay: 120 });
    await page.waitForTimeout(2500);
    await f
      .locator('.p-autocomplete-item:visible, li[role=option]:visible')
      .filter({ hasText: new RegExp('USD\\s*' + sym + '\\s*$') })
      .first()
      .dispatchEvent('click', {}, { timeout: 8000 });
    await page.waitForTimeout(2500);
    // The radio input is visually hidden: click its styled box.
    await f
      .locator(`.p-radiobutton:has(input[name=buySell_stocks][value=${side.toLowerCase()}]) .p-radiobutton-box`)
      .dispatchEvent('click');
    const q = f.locator('input#quantity_stock'); // the id is also on its wrapper element
    await q.click({ timeout: 8000 });
    await q.press('Control+a');
    await q.pressSequentially(String(qty), { delay: 100 });
    await q.press('Tab');
    await page.waitForTimeout(1500);

    const line = ((await body()).match(/Order = [^\n]+/) || [''])[0];
    if (!new RegExp(`^Order = ${side} ${qty} ${sym} @ [\\d.,]+ Market DAY$`).test(line))
      return { stopped: sym, reason: 'summary line mismatch', line, done };
    const label = side === 'BUY' ? 'Place Buy Order' : 'Place Sell Order';
    await f.locator('button:visible').filter({ hasText: label }).dispatchEvent('click');
    await page.waitForTimeout(4000);
    const after = await count();
    done.push(line);
    if (after !== n + 1) {
      const popups = await f.locator('.p-toast-message:visible, [role=dialog]:visible').allInnerTexts();
      return { stopped: sym, reason: 'order count did not rise by 1', popups, done };
    }
  }
  return { done };
}
