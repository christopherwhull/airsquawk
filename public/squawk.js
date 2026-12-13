const squawkCategories = [
    { key: 'special', label: 'EMERGENCY (7500, 7600, 7700)' },
    { key: 'vfr', label: 'VFR (1200)' },
    { key: 'low', label: 'IFR LOW (0000–1777)' },
    { key: 'high', label: 'IFR HIGH (2000–7777)' },
    { key: 'other', label: 'OTHER' }
];
const squawkRowLimit = 2000;
const escapeSquawkHtml = value => String(value ?? '').replace(/[&<>"']/g, c =>
    ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

function squawkCategory(transition) {
    const codes = [transition.from, transition.to].filter(code => typeof code === 'string' && /^[0-7]{4}$/.test(code));
    if (codes.some(code => ['7500', '7600', '7700'].includes(code))) return 'special';
    if (codes.includes('1200')) return 'vfr';
    if (codes.some(code => code <= '1777')) return 'low';
    if (codes.some(code => code >= '2000')) return 'high';
    return 'other';
}

// source 'live' (FAA FDPS mode): only code changes seen since the server started, no stored history.
function squawkSourceNote(data) {
    if (!data || data.source !== 'live') return '';
    const since = data.liveSince ? ` since ${new Date(data.liveSince).toLocaleString()} (server start)` : '';
    return ` · live FAA FDPS data only${since}; codes change when ATC reassigns them`;
}

function renderSquawkTransitions(transitions, data) {
    const groups = Object.fromEntries(squawkCategories.map(category => [category.key, []]));
    for (const transition of transitions) groups[squawkCategory(transition)].push(transition);
    document.getElementById('summary').textContent = `Total transitions: ${transitions.length}${squawkSourceNote(data)}`;
    document.getElementById('categories').innerHTML = squawkCategories.map(category => {
        const group = groups[category.key].sort((a, b) => (b.timestamp || 0) - (a.timestamp || 0));
        const rows = group.slice(0, squawkRowLimit).map(t => `<tr>
            <td>${escapeSquawkHtml(t.flight || '—')}</td><td>${escapeSquawkHtml(t.hex || '—')}</td>
            <td>${escapeSquawkHtml(t.from ?? '—')}</td><td>${escapeSquawkHtml(t.to ?? '—')}</td>
            <td>${escapeSquawkHtml(t.timestamp ? new Date(t.timestamp).toLocaleString() : '—')}</td>
            <td>${escapeSquawkHtml(t.altitude ?? '—')}</td></tr>`).join('');
        const limitNotice = group.length > squawkRowLimit ? ` (showing newest ${squawkRowLimit})` : '';
        return `<section><h2>${category.label} (${group.length})${limitNotice}</h2>${rows
            ? `<div class="table-wrap"><table><thead><tr><th>Flight</th><th>Hex</th><th>From</th><th>To</th><th>Time</th><th>Altitude</th></tr></thead><tbody>${rows}</tbody></table></div>`
            : '<p>No transitions in this category.</p>'}</section>`;
    }).join('');
}

let squawkRequest = 0;
async function refreshSquawk() {
    const request = ++squawkRequest;
    const error = document.getElementById('error');
    try {
        const windowValue = document.getElementById('window').value;
        let query;
        if (windowValue === 'custom') {
            const start = new Date(document.getElementById('start-time').value).getTime();
            const end = new Date(document.getElementById('end-time').value).getTime();
            if (!Number.isFinite(start) || !Number.isFinite(end) || start >= end) {
                throw new Error('Choose a valid start and end time, with start before end.');
            }
            query = `startTime=${start}&endTime=${end}`;
        } else {
            query = `hours=${encodeURIComponent(windowValue)}`;
        }
        const response = await fetch(`/api/squawk-transitions?${query}`, { cache: 'no-store' });
        if (!response.ok) throw new Error(`HTTP ${response.status}`);
        const data = await response.json();
        const transitions = Array.isArray(data) ? data : data.transitions;
        if (!Array.isArray(transitions)) throw new Error('Invalid squawk transition response.');
        if (request !== squawkRequest) return;
        renderSquawkTransitions(transitions, data);
        error.textContent = '';
    } catch (e) {
        if (request === squawkRequest) error.textContent = `Error loading transitions: ${e.message}`;
    }
}

document.getElementById('refresh').onclick = refreshSquawk;
document.getElementById('window').onchange = refreshSquawk;
for (const id of ['start-time', 'end-time']) {
    document.getElementById(id).onchange = () => { document.getElementById('window').value = 'custom'; };
}
refreshSquawk();
setInterval(refreshSquawk, 60000);
