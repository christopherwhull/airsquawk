'use strict';

// The SIMULATED DATA banner (#sim-warning, or [data-sim-warning] on pages that style their own):
// shown until /api/data-source says the live source is not the simulator (adsb.lol, FAA FDPS or a
// real receiver), then hidden. html.real-data lets the stylesheets close the gap it leaves.
(() => {
  const banners = () => document.querySelectorAll('#sim-warning, [data-sim-warning]');
  if (!banners().length || typeof fetch !== 'function') return;
  fetch('/api/data-source', { cache: 'no-store' })
    .then(response => (response.ok ? response.json() : null))
    .then(source => {
      if (!source || source.simulated !== false) return;
      document.documentElement.classList.add('real-data');
      banners().forEach(banner => { banner.hidden = true; });
    })
    .catch(() => {});
})();

(() => {
  if (document.getElementById('page-nav')) return;

  const existingNav = document.getElementById('nav');
  if (existingNav) {
    const toggle = open => existingNav.classList.toggle('open', open ?? !existingNav.classList.contains('open'));
    const btn = document.getElementById('nav-btn');
    if (btn) btn.addEventListener('click', e => { e.stopPropagation(); toggle(); });
    document.addEventListener('click', e => { if (!existingNav.contains(e.target)) toggle(false); });
    document.addEventListener('keydown', e => { if (e.key === 'Escape') toggle(false); });
    return;
  }

  const title = document.querySelector('header h1') || document.querySelector('#header h1') || document.querySelector('h1');
  if (!title) return;

  const params = new URLSearchParams(location.search);
  const hex = (params.get('hex') || '').trim();
  const nav = document.createElement('div');
  nav.id = 'page-nav';
  nav.innerHTML = `
    <button id="page-nav-btn" type="button" title="Go to another page (Alt+P)">☰ Pages ▾</button>
    <div id="page-nav-menu">
      <div class="grp">Maps</div>
      <a href="/heatmap-v2">Heatmap v2</a>
      <div class="grp">Dashboard</div>
      <a href="/live">Live</a>
      <a href="/airlines">Airlines</a>
      <a href="/flights">Flights</a>
      <a href="/positions">Positions</a>
      <a href="/squawk">Squawk</a>
      <a href="/reception">Reception</a>
      <a href="/cache">Cache Status</a>
      <div class="grp">Flights</div>
      <a href="/tracker">Aircraft Tracker</a>
      <a href="/flightplan-lookup.html${hex ? `?hex=${encodeURIComponent(hex)}` : ''}">Flight Plan Lookup</a>
      <a href="/arrival-sequence.html">Arrival Sequence</a>
      <a href="/arrivals-departures">Arrivals &amp; Departures</a>
      <div class="grp">Simulator</div>
      <a href="/insert-flights">Insert Flights</a>
      <a href="/divert${hex ? `?hex=${encodeURIComponent(hex)}` : ''}">Divert a Flight</a>
      <div class="grp">Reference</div>
      <a href="/api" target="_blank">API routes</a>
    </div>`;
  title.insertAdjacentElement('afterend', nav);

  const toggle = open => nav.classList.toggle('open', open ?? !nav.classList.contains('open'));
  document.getElementById('page-nav-btn').addEventListener('click', e => { e.stopPropagation(); toggle(); });
  document.addEventListener('click', e => { if (!nav.contains(e.target)) toggle(false); });
  document.addEventListener('keydown', e => {
    if (e.key === 'Escape') toggle(false);
    if (e.altKey && (e.key === 'p' || e.key === 'P')) { e.preventDefault(); toggle(); } // as the button's title says
  });
})();
