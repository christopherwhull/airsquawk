// public/page-nav.js: the SIMULATED DATA banner follows /api/data-source
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const script = fs.readFileSync(path.join(__dirname, '..', 'public', 'page-nav.js'), 'utf8');

async function loadPage(source, { ok = true } = {}) {
  const banners = [{ hidden: false }, { hidden: false }];
  const classes = new Set();
  const fetch = jest.fn().mockResolvedValue({ ok, json: async () => source });
  const document = {
    getElementById: () => null,
    querySelector: () => null, // no title: the menu part stops early
    querySelectorAll: selector => (selector === '#sim-warning, [data-sim-warning]' ? banners : []),
    documentElement: { classList: { add: name => classes.add(name) } },
  };
  vm.runInNewContext(script, { document, fetch, location: { search: '' }, URLSearchParams });
  await new Promise(resolve => setImmediate(resolve));
  return { banners, classes, fetch };
}

test('hides every banner when the live source is not simulated', async () => {
  const page = await loadPage({ provider: 'fdps', simulated: false });
  expect(page.fetch).toHaveBeenCalledWith('/api/data-source', { cache: 'no-store' });
  expect(page.banners.map(b => b.hidden)).toEqual([true, true]);
  expect(page.classes.has('real-data')).toBe(true);
});

test('keeps the banner for the simulator, and when the source is unknown', async () => {
  for (const [source, options] of [
    [{ provider: 'piaware', simulated: true }, {}],
    [{}, {}],
    [null, { ok: false }],
  ]) {
    const page = await loadPage(source, options);
    expect(page.banners.map(b => b.hidden)).toEqual([false, false]);
    expect(page.classes.size).toBe(0);
  }
});
