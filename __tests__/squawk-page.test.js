const fs = require('fs');
const path = require('path');
const vm = require('vm');

function createPage(transitions, extra = {}) {
  const elements = Object.fromEntries(
    ['window', 'start-time', 'end-time', 'refresh', 'error', 'summary', 'categories']
      .map(id => [id, { value: '', innerHTML: '', textContent: '' }])
  );
  elements.window.value = '24';
  const fetch = jest.fn().mockResolvedValue({
    ok: true, json: async () => ({ transitions, ...extra }),
  });
  const context = vm.createContext({
    document: { getElementById: id => elements[id] },
    fetch,
    setInterval: jest.fn(),
    console,
  });
  vm.runInContext(fs.readFileSync(path.join(__dirname, '..', 'public', 'squawk.js'), 'utf8'), context);
  return { elements, fetch, context };
}

test('renders each transition once in its prioritized category, including special codes beyond the row limit', async () => {
  const low = Array.from({ length: 2001 }, (_, i) => ({
    from: '0001', to: '2000', timestamp: i + 1,
  }));
  const page = createPage([...low,
    { flight: '<unsafe>', from: '1200', to: '7500', timestamp: 3000, altitude: 0 },
    { from: '7600', to: '2345', timestamp: 3001 },
    { from: '1234', to: '7700', timestamp: 3002 },
    { from: '1200', to: '2345', timestamp: 3001 },
    { from: '2000', to: '7777', timestamp: 3002 },
    { from: '8888', to: '', timestamp: 3003 },
  ]);
  await page.context.refreshSquawk();
  const html = page.elements.categories.innerHTML;
  expect(page.elements.summary.textContent).toBe('Total transitions: 2007');
  expect(html).toMatch(/^<section><h2>EMERGENCY \(7500, 7600, 7700\) \(3\)/);
  expect(html).toContain('VFR (1200) (1)');
  expect(html).toContain('IFR LOW (0000–1777) (2001) (showing newest 2000)');
  expect(html).toContain('IFR HIGH (2000–7777) (1)');
  expect(html).toContain('OTHER (1)');
  expect(html).toContain('&lt;unsafe&gt;');
  expect(html).toContain('<td>0</td>');
});

test('says when the data is live FAA FDPS only', async () => {
  const liveSince = new Date('2026-12-13T08:00:00Z').getTime();
  const page = createPage([{ from: '1234', to: '2345', timestamp: liveSince + 1000 }], { source: 'live', liveSince });
  await page.context.refreshSquawk();
  expect(page.elements.summary.textContent).toBe(
    `Total transitions: 1 · live FAA FDPS data only since ${new Date(liveSince).toLocaleString()} (server start); codes change when ATC reassigns them`);

  const stored = createPage([]);
  await stored.context.refreshSquawk();
  expect(stored.elements.summary.textContent).toBe('Total transitions: 0');
});

test('validates custom dates and requests the selected range', async () => {
  const page = createPage([]);
  await page.context.refreshSquawk();
  page.elements.window.value = 'custom';
  await page.context.refreshSquawk();
  expect(page.elements.error.textContent).toContain('Choose a valid start and end time');
  page.elements['start-time'].value = '2026-12-01T10:00';
  page.elements['end-time'].value = '2026-12-01T11:00';
  await page.context.refreshSquawk();
  expect(page.fetch).toHaveBeenLastCalledWith(
    `/api/squawk-transitions?startTime=${new Date('2026-12-01T10:00').getTime()}&endTime=${new Date('2026-12-01T11:00').getTime()}`,
    { cache: 'no-store' }
  );
  expect(page.elements.error.textContent).toBe('');
});
