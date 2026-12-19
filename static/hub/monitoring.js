(() => {
    'use strict';

    function createPoller({sources, isVisible, schedule, cancel, load, update}) {
        const states = Object.entries(sources).map(([name, interval]) => ({name, interval, failures: 0}));
        let paused = false;
        let denied = false;

        function clear(state) {
            if (state.timer !== undefined) cancel(state.timer);
            state.timer = undefined;
            state.controller?.abort();
            state.controller = undefined;
        }

        async function run(state) {
            if (denied || !isVisible() || state.controller) return;
            clear(state);
            const controller = new AbortController();
            state.controller = controller;
            let result;
            try {
                result = await load(state.name, controller.signal);
            } catch {
                result = {status: 'unavailable'};
            }
            if (state.controller !== controller) return;
            state.controller = undefined;
            if (result.status === 'denied') {
                denied = true;
                states.forEach(clear);
            }
            update(state.name, result);
            if (!denied && !paused && isVisible()) {
                state.failures = result.status === 'ok' ? 0 : Math.min(state.failures + 1, 5);
                state.timer = schedule(() => run(state), Math.min(state.interval * 2 ** state.failures, 120000));
            }
        }

        function refresh() { states.forEach(run); }
        return {
            refresh,
            setPaused(value) {
                paused = value;
                if (paused) states.forEach(clear);
                else refresh();
            },
            visibilityChanged() {
                if (!isVisible()) states.forEach(clear);
                else if (!paused) refresh();
            },
        };
    }

    const finite = Number.isFinite;
    function appendSample(history, sample) {
        if (!finite(sample.time)) return history;
        return [...history.filter(point => sample.time - 300000 < point.time && point.time < sample.time), sample].slice(-61);
    }

    function addLatencySample(history, sample) {
        const sameWorker = history.at(-1)?.worker === sample.worker;
        return appendSample(sameWorker ? history : [], {
            time: Date.parse(sample.sampled_at), worker: sample.worker,
            a: sample.p95_ms, aIsLowerBound: sample.p95_is_lower_bound === true, b: sample.average_ms,
        });
    }

    function seriesSegments(points, key, gap) {
        const segments = [];
        let previous = null;
        for (const point of points) {
            if (!finite(point[key]) || (key === 'a' && point.aIsLowerBound)) {
                previous = null;
                continue;
            }
            if (previous === null || point.time - previous > gap) segments.push([]);
            segments.at(-1).push(point);
            previous = point.time;
        }
        return segments;
    }

    function transactionRate(before, after) {
        if (!before || !finite(before.transactions) || !finite(after.transactions)
            || before.stats_reset_at !== after.stats_reset_at || after.transactions < before.transactions) return null;
        const seconds = (Date.parse(after.sampled_at) - Date.parse(before.sampled_at)) / 1000;
        return seconds > 0 && seconds <= 30 ? (after.transactions - before.transactions) / seconds : null;
    }

    if (typeof module === 'object' && module.exports) {
        module.exports = {createPoller, addLatencySample, transactionRate, seriesSegments};
        return;
    }

    const root = document.getElementById('monitoring-pane');
    if (!root) return;
    const fields = Object.fromEntries([...root.querySelectorAll('[data-mon]')].map(node => [node.dataset.mon, node]));
    const pauseButton = root.querySelector('[data-monitor-pause]');
    const refreshButton = root.querySelector('[data-monitor-refresh]');
    const storageMeter = root.querySelector('[data-storage-meter]');
    const storageReadings = root.querySelector('[data-storage-readings]');
    const setup = root.querySelector('#monitor-connection-setup');
    const platformNotice = root.querySelector('.monitor-platform-notice');
    const setupLink = root.querySelector('[data-monitor-setup-link]');
    setupLink.addEventListener('click', () => {
        setup.hidden = false;
        setup.open = true;
        setup.querySelector('summary').focus({preventScroll: true});
    });
    const empty = '—';
    const timeFormat = new Intl.DateTimeFormat(undefined, {hour: '2-digit', minute: '2-digit', second: '2-digit'});
    const numbers = new Intl.NumberFormat(undefined, {maximumFractionDigits: 2});
    const timeText = time => finite(time) ? timeFormat.format(time) : empty;
    const number = (value, unit = '') => finite(value) ? numbers.format(value) + unit : empty;
    const bytes = value => {
        if (!finite(value)) return empty;
        const units = [' B', ' KiB', ' MiB', ' GiB', ' TiB', ' PiB'];
        let index = 0;
        while (value >= 1024 && index < units.length - 1) { value /= 1024; index += 1; }
        return number(value, units[index]);
    };
    const ms = (value, lowerBound = false) => (lowerBound && finite(value) ? '>' : '') + number(value, ' ms');
    const percent = value => number(value, '%');
    let lastDatabase = null;
    let lastAppTime = null;
    let lastDatabaseTime = null;
    let latency = [];
    let queryLatency = [];
    let paused = false;
    let blocked = false;
    let pageActive = true;
    let liveMode = 'loading';
    let platform = null;

    function set(key, value) {
        const field = fields[key];
        if (!field || field.textContent === value) return;
        const unit = field.classList.contains('monitor-number') && value.match(/( ms|%)$/);
        if (unit) {
            const suffix = document.createElement('small');
            suffix.textContent = unit[0];
            field.replaceChildren(value.slice(0, unit.index), suffix);
        } else field.textContent = value;
    }

    function badge(key, label, tone = 'neutral') {
        set(key, label);
        fields[key].dataset.tone = tone;
    }

    function updatePollBadge() {
        if (blocked) badge('poll-status', 'Session ended or access changed', 'warning');
        else if (paused) badge('poll-status', 'Updates paused', 'warning');
        else if (liveMode === 'unavailable') badge('poll-status', 'Live unavailable · retrying', 'warning');
        else if (liveMode === 'current') badge('poll-status', 'Live', 'good');
        else badge('poll-status', 'Waiting');
    }

    function sampled(sample, kind = 'Sampled') {
        const time = Date.parse(sample);
        return finite(time) ? `${kind} ${timeText(time)}` : 'No sample yet';
    }

    function svgElement(tag, attributes) {
        const node = document.createElementNS('http://www.w3.org/2000/svg', tag);
        Object.entries(attributes).forEach(([name, value]) => node.setAttribute(name, value));
        return node;
    }

    function drawSeries(svg, segments, key, x, y) {
        const series = svg.dataset.monitorChart || `spark-${svg.dataset.monitorSpark}`;
        const id = `monitor-${series}-${key}-fill`;
        const group = svgElement('g', {class: `monitor-series-${key}`});
        const gradient = svgElement('linearGradient', {id, x2: '0%', y2: '100%'});
        gradient.append(svgElement('stop', {offset: 0, 'stop-color': 'currentColor', 'stop-opacity': .22}),
            svgElement('stop', {offset: 1, 'stop-color': 'currentColor', 'stop-opacity': 0}));
        group.append(gradient);
        for (const segment of segments) {
            const first = segment[0];
            if (segment.length === 1) {
                group.append(svgElement('circle', {cx: x(first.time), cy: y(first[key]), r: 3, fill: 'currentColor'}));
                continue;
            }
            const line = segment.map(point => `${x(point.time).toFixed(2)},${y(point[key]).toFixed(2)}`).join(' ');
            group.append(svgElement('polygon', {points: `${x(first.time)},${y(0)} ${line} ${x(segment.at(-1).time)},${y(0)}`, fill: `url(#${id})`}),
                svgElement('polyline', {points: line, fill: 'none', stroke: 'currentColor', 'vector-effect': 'non-scaling-stroke'}));
        }
        svg.append(group);
    }

    function spark(name, points, gap) {
        const svg = root.querySelector(`[data-monitor-spark="${name}"]`);
        svg.replaceChildren();
        const segments = seriesSegments(points, 'a', gap);
        if (!segments.some(segment => segment.length > 1)) return;
        const start = points[0].time;
        const duration = points.at(-1).time - start;
        const max = Math.max(1, ...segments.flat().map(point => point.a));
        drawSeries(svg, segments, 'a', time => 2 + (time - start) / duration * 96, value => 37 - value / max * 34);
    }

    function chart(name, points, end, windowMs, max, format, gap, noData) {
        const svg = root.querySelector(`[data-monitor-chart="${name}"]`);
        const table = root.querySelector(`[data-monitor-table="${name}"]`);
        const axis = root.querySelector(`[data-monitor-axis="${name}"]`);
        const hasData = finite(end) && points.some(point => finite(point.a) || finite(point.b));
        fields[`${name}-chart-empty`].hidden = hasData;
        set(`${name}-chart-empty`, noData);
        set(`${name}-chart-end`, hasData ? timeText(end) : empty);
        axis.replaceChildren();
        svg.replaceChildren();
        table.replaceChildren();
        if (!hasData) {
            const cell = table.insertRow().insertCell();
            cell.colSpan = 3;
            cell.textContent = noData;
            return;
        }

        const x = time => 4 + ((time - end + windowMs) / windowMs) * 512;
        const y = value => 140 - Math.min(value, max) / max * 130;
        for (let division = 3; division >= 0; division -= 1) {
            const value = max * division / 3;
            svg.append(svgElement('line', {x1: 4, x2: 516, y1: y(value), y2: y(value), class: 'monitor-gridline'}));
            const label = document.createElement('span');
            label.textContent = number(Math.round(value));
            axis.append(label);
        }
        for (const key of ['a', 'b']) drawSeries(svg, seriesSegments(points, key, gap), key, x, y);
        for (const point of [...points].reverse()) {
            const row = table.insertRow();
            const header = document.createElement('th');
            header.scope = 'row';
            header.textContent = timeText(point.time);
            row.append(header);
            row.insertCell().textContent = format(point.a, point.aIsLowerBound);
            row.insertCell().textContent = format(point.b);
        }
    }

    function renderLive({app, database}, roundTrip) {
        lastAppTime = app.sampled_at;
        lastDatabaseTime = database.sampled_at;
        set('app-p95', ms(app.p95_ms, app.p95_is_lower_bound));
        set('app-sample', timeText(Date.parse(lastAppTime)));
        set('app-requests', number(app.requests));
        set('app-average', ms(app.average_ms));
        set('app-errors', number(app.errors));
        set('app-roundtrip', ms(roundTrip));
        badge('app-status', 'Responding', 'good');

        const label = {reachable: 'Reachable', partial: 'Probe only', unreachable: 'Unreachable'}[database.status] || 'Unknown';
        badge('db-status', label, database.status === 'reachable' ? 'good' : 'warning');
        set('db-latency', ms(database.latency_ms));
        set('db-sample', sampled(lastDatabaseTime, `${label} · checked`));
        set('db-size', bytes(database.size_bytes));
        set('db-connections', number(database.connections));
        set('db-transactions', number(transactionRate(lastDatabase, database), ' tx/s'));
        set('db-locks', number(database.lock_waits));
        set('db-cache', percent(database.cache_hit_percent));
        lastDatabase = database;

        latency = addLatencySample(latency, app);
        queryLatency = appendSample(queryLatency, {time: Date.parse(lastDatabaseTime), a: database.latency_ms});
        spark('app', latency, 15000);
        spark('db', queryLatency, 15000);
        const max = Math.max(30, Math.ceil(Math.max(0, ...latency.flatMap(point => [point.a, point.b]).filter(finite)) / 30) * 30);
        chart('app', latency, latency.at(-1)?.time, 300000, max, ms, 15000, 'No worker latency readings yet');
    }

    const platformWindowMs = 15 * 60 * 1000;
    const inactivePlatformStatuses = new Set([
        'unconfigured', 'invalid_configuration', 'invalid_auth_configuration', 'credential_unavailable', 'access_denied',
    ]);
    const azureLabels = {
        unconfigured: 'Not configured', invalid_configuration: 'Check resource ID',
        invalid_auth_configuration: 'Check authentication mode', credential_unavailable: 'Sign-in unavailable',
        loading: 'Fetching samples', current: 'Reporting', partial: 'Partial data', delayed: 'Delayed data',
        no_data: 'No samples', missing: 'No samples', unavailable: 'Azure unavailable', access_denied: 'Azure access denied',
    };
    const sourceNotes = {
        invalid_auth_configuration: 'Check AZURE_MONITOR_AUTH_MODE.',
        credential_unavailable: 'Check az login or the App Service identity.',
        access_denied: 'Monitoring Reader access required.',
        no_data: 'No Azure samples in 15 minutes.',
    };

    function platformSource(incoming, previous, now) {
        const source = incoming || (inactivePlatformStatuses.has(previous?.status)
            ? previous : {status: 'unavailable', metrics: {}});
        if (inactivePlatformStatuses.has(source.status)) return {status: source.status, metrics: {}};
        const fallback = ['loading', 'unavailable'].includes(source.status);
        const metrics = {...source.metrics};
        let retained = false;
        for (const [name, metric] of Object.entries(previous?.metrics || {})) {
            const next = metrics[name];
            if (next?.status === 'access_denied' || (!fallback && next?.status !== 'unavailable')) continue;
            const time = Date.parse(metric.sampled_at);
            if (!finite(metric.value) || !finite(time) || time < now - platformWindowMs || time > now
                || time <= Date.parse(next?.sampled_at)) continue;
            metrics[name] = {...metric, status: 'stale'};
            retained = true;
        }
        return {status: fallback && retained ? 'delayed' : source.status, metrics};
    }
    const serverFormats = {
        memory_percent: percent, iops: value => number(value, ' IOPS'), active_connections: number,
        connections_failed: number, backup_storage_used: bytes,
    };
    const siteFormats = {
        Requests: number, Http5xx: number, HttpResponseTime: value => ms(finite(value) ? value * 1000 : null),
        AverageMemoryWorkingSet: bytes, CpuTime: value => number(value, ' CPU-s'),
    };
    const storageFormats = {storage_used: bytes, storage_free: bytes, storage_percent: percent};
    const hasReading = (metrics, formats) => Object.keys(formats).some(name => finite(metrics[name]?.value));

    function metricText(metric, fallback, stale) {
        if (!metric?.sampled_at) return fallback;
        const time = Date.parse(metric.sampled_at);
        if (!finite(time)) return fallback;
        const delayed = stale || metric.status === 'stale' || Date.now() - time >= 300000;
        return delayed ? `Delayed ${timeText(time)}` : timeText(time);
    }

    function renderAzureReadings(source, formats, stale, group) {
        const metrics = source?.metrics || {};
        const samples = [];
        const times = new Set();
        for (const [name, format] of Object.entries(formats)) {
            const metric = metrics[name];
            set(name, format(metric?.value));
            const status = metric?.status || source?.status;
            const fallback = blocked ? 'Access unavailable' : inactivePlatformStatuses.has(status) || ['loading', 'unavailable'].includes(status)
                ? azureLabels[status] : 'No samples';
            const sample = fields[`${name}-sample`];
            set(`${name}-sample`, metricText(metric, fallback, stale));
            sample.hidden = false;
            if (finite(metric?.value) && finite(Date.parse(metric.sampled_at))) {
                samples.push(sample);
                times.add(metric.sampled_at);
            }
        }
        if (!group) return;
        const shared = times.size === 1 && samples.every(sample => sample.textContent === samples[0].textContent);
        const scope = {site: 'Azure · All instances · 1 min', server: 'Azure · Server · 1 min', storage: 'Azure'}[group];
        fields[`${group}-sample`].hidden = !samples.length || (!shared && group === 'storage');
        set(`${group}-sample`, shared ? `${scope} · ${samples[0].textContent}` : scope);
        if (shared) samples.forEach(sample => { sample.hidden = true; });
    }

    function renderSource(key, source, formats, stale) {
        const status = source?.status || 'unavailable';
        const metrics = source?.metrics || {};
        const hasReadings = hasReading(metrics, formats);
        const label = blocked ? 'Access unavailable' : stale && !inactivePlatformStatuses.has(status)
            ? 'Refresh failed' : azureLabels[status];
        badge(`${key}-status`, label || 'Unknown', status === 'current' && !stale ? 'good' : 'warning');
        root.querySelector(`[data-monitor-readings="${key}"]`).hidden = !hasReadings;
        root.querySelector(`[data-monitor-setting="${key}"]`).hidden = !['unconfigured', 'invalid_configuration'].includes(status);
        const anyDenied = Object.values(metrics).some(metric => metric.status === 'access_denied');
        const note = sourceNotes[status] || (anyDenied ? 'Some metrics require Monitoring Reader access.'
            : !hasReadings && ['current', 'partial', 'delayed'].includes(status) ? 'No samples for these metrics.' : '');
        fields[`${key}-note`].hidden = !note;
        set(`${key}-note`, note);
        renderAzureReadings(source, formats, stale, key);
    }

    function renderPlatform(data, stale = false) {
        const postgres = data?.postgres;
        const site = data?.web_app;
        const status = postgres?.status || 'unavailable';
        renderSource('server', postgres, serverFormats, stale);
        renderSource('site', site, siteFormats, stale);
        renderAzureReadings(postgres, {cpu_percent: percent}, stale);
        renderAzureReadings(postgres, storageFormats, stale, 'storage');

        const metrics = postgres?.metrics || {};
        const usage = metrics.storage_percent?.value;
        storageReadings.hidden = !hasReading(metrics, storageFormats);
        storageMeter.hidden = !finite(usage);
        if (storageMeter.hidden) storageMeter.removeAttribute('value');
        else storageMeter.value = usage;
        fields['storage-note'].hidden = !storageReadings.hidden;
        set('storage-note', blocked ? 'Access unavailable' : inactivePlatformStatuses.has(status) || ['loading', 'unavailable'].includes(status)
            ? azureLabels[status] : 'No Azure disk samples');

        const points = new Map();
        for (const [name, key] of [['cpu_percent', 'a'], ['storage_percent', 'b']]) {
            for (const [timestamp, value] of metrics[name]?.history || []) {
                const time = Date.parse(timestamp);
                if (!finite(time)) continue;
                if (!points.has(time)) points.set(time, {time});
                points.get(time)[key] = value;
            }
        }
        const end = Date.now();
        const history = [...points.values()].filter(point => end - platformWindowMs <= point.time && point.time <= end).sort((a, b) => a.time - b.time);
        spark('cpu', history, 90000);
        chart('platform', history, end, platformWindowMs, 100, percent, 90000, blocked ? 'Access unavailable'
            : ['current', 'partial', 'delayed'].includes(status) ? 'No utilization samples' : azureLabels[status] || 'Azure samples unavailable');

        const needsSetup = [postgres, site].some(source => inactivePlatformStatuses.has(source?.status));
        platformNotice.hidden = !needsSetup && !stale && !blocked;
        setupLink.hidden = !needsSetup;
        if (!needsSetup) setup.hidden = true;
        set('platform-note', blocked ? 'Reopen Monitoring after signing in.' : stale ? 'Azure refresh failed.' : 'Azure Monitor');
    }

    function update(name, result) {
        if (result.status === 'denied') {
            blocked = true;
            pauseButton.disabled = refreshButton.disabled = true;
            latency = [];
            queryLatency = [];
            spark('app', latency, 15000);
            spark('db', queryLatency, 15000);
            lastDatabase = lastAppTime = lastDatabaseTime = platform = null;
            for (const key of Object.keys(fields)) set(key, empty);
            storageMeter.hidden = true;
            chart('app', [], null, 300000, 30, ms, 15000, 'Reopen Monitoring after signing in');
            renderPlatform(null);
            badge('app-status', 'Access unavailable', 'warning');
            badge('db-status', 'Access unavailable', 'warning');
            updatePollBadge();
            return;
        }
        if (name === 'platform') {
            const now = Date.now();
            const incoming = result.status === 'ok' ? result.payload : null;
            platform = Object.fromEntries(['postgres', 'web_app'].map(key => [key, platformSource(
                incoming?.[key], platform?.[key], now,
            )]));
            renderPlatform(platform, result.status !== 'ok');
            return;
        }
        liveMode = result.status === 'ok' ? 'current' : 'unavailable';
        if (liveMode === 'current') {
            renderLive(result.payload, result.roundTrip);
        } else {
            badge('app-status', lastAppTime ? 'Live data stale' : 'No live data', 'warning');
            badge('db-status', lastDatabaseTime ? 'Live data stale' : 'No live data', 'warning');
            set('app-sample', sampled(lastAppTime, 'Last sampled'));
            set('db-sample', sampled(lastDatabaseTime, 'Last checked'));
            lastDatabase = null;
        }
        updatePollBadge();
    }

    async function load(name, signal) {
        const start = performance.now();
        const response = await fetch(root.dataset[`${name}Url`], {
            headers: {Accept: 'application/json'}, cache: 'no-store', credentials: 'same-origin', redirect: 'manual',
            signal: AbortSignal.any([signal, AbortSignal.timeout(name === 'live' ? 8000 : 27000)]),
        });
        if ([401, 403].includes(response.status) || response.type === 'opaqueredirect') return {status: 'denied'};
        if (!response.ok) return {status: 'unavailable'};
        return {status: 'ok', payload: await response.json(), roundTrip: performance.now() - start};
    }

    const poller = createPoller({
        sources: {live: 5000, platform: 60000}, isVisible: () => pageActive && !document.hidden,
        schedule: (fn, delay) => setTimeout(fn, delay), cancel: id => clearTimeout(id), load, update,
    });
    pauseButton.disabled = refreshButton.disabled = false;
    pauseButton.addEventListener('click', () => {
        if (blocked) return;
        paused = !paused;
        pauseButton.querySelector('i').className = paused ? 'bi bi-play' : 'bi bi-pause';
        pauseButton.querySelector('span').textContent = paused ? 'Resume' : 'Pause';
        pauseButton.setAttribute('aria-label', paused ? 'Resume updates' : 'Pause updates');
        if (paused) lastDatabase = null;
        poller.setPaused(paused);
        updatePollBadge();
    });
    refreshButton.addEventListener('click', poller.refresh);
    document.addEventListener('visibilitychange', () => {
        if (document.hidden) lastDatabase = null;
        poller.visibilityChanged();
    });
    window.addEventListener('pagehide', () => { pageActive = false; poller.visibilityChanged(); });
    window.addEventListener('pageshow', () => { pageActive = true; poller.visibilityChanged(); });
    poller.refresh();
})();
