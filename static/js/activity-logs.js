(() => {
    'use strict';

    const dialog = document.getElementById('create-activity-modal');
    const form = document.getElementById('activity-log-form');
    // Model booleans render as True/False, but the billing select uses lowercase values.
    if (form.dataset.initialBilling) form.elements.is_billable.value = form.dataset.initialBilling;
    const open = () => {
        dialog.showModal();
        form.scrollTop = 0;
        form.querySelector('[role="alert"], input:not([type="hidden"]):enabled, select:enabled')?.focus();
    };
    document.getElementById('new-activity-btn').addEventListener('click', open);
    for (const id of ['close-activity-btn', 'cancel-activity-btn']) {
        document.getElementById(id).addEventListener('click', () => dialog.close());
    }
    dialog.addEventListener('click', event => {
        if (event.target !== dialog) return;
        const rect = dialog.getBoundingClientRect();
        if (event.clientX < rect.left || event.clientX > rect.right || event.clientY < rect.top || event.clientY > rect.bottom) {
            dialog.close();
        }
    });
    if (dialog.dataset.openOnLoad) {
        dialog.addEventListener('close', () => {
            const url = new URL(location.href);
            url.searchParams.delete('edit');
            url.searchParams.delete('request');
            url.hash = '';
            location.replace(url);
        });
        open();
    }
    document.getElementById('worklog-delete')?.addEventListener('submit', event => {
        if (!confirm('Delete this activity log entry?')) event.preventDefault();
    });
    document.getElementById('activity-month-filter').addEventListener('change', event => event.target.form.requestSubmit());
    document.getElementById('worklog-reports').addEventListener('click', () => {
        const tab = document.getElementById('activity-graph-tab');
        tab.click();
        tab.focus();
        tab.scrollIntoView({ block: 'center' });
    });

    const report = window.rhCharts.read('activity-report-data');
    const months = document.getElementById('worklog-months');
    const types = document.getElementById('worklog-types');
    const monthly = report.monthly;
    const selected = document.querySelector('#activity-month-filter option:checked');
    const selectedIndex = selected.value ? Number(selected.dataset.chartIndex) : monthly.labels.length - 1;
    const peak = Math.max(...monthly.hours) || 1;
    monthly.labels.forEach((label, i) => {
        const item = document.createElement('li');
        const bar = document.createElement('span');
        const value = document.createElement('strong');
        value.textContent = monthly.hours[i];
        bar.style.height = `${monthly.hours[i] / peak * 100}%`;
        bar.append(value);
        if (i === selectedIndex) item.classList.add('is-current');
        item.append(bar, label);
        months.append(item);
    });
    if (months.scrollWidth > months.clientWidth) {
        months.tabIndex = 0;
        const current = months.querySelector('.is-current') || months.lastElementChild;
        months.scrollLeft = current.offsetLeft - (months.clientWidth - current.offsetWidth) / 2;
    }

    const breakdown = window.rhCharts.rank(report.activity_type.labels, [{ values: report.activity_type.values }]);
    const counts = breakdown.series[0].values;
    breakdown.labels.forEach((label, i) => {
        const item = document.createElement('li');
        const count = document.createElement('strong');
        count.textContent = `${counts[i]} ${counts[i] === 1 ? 'entry' : 'entries'}`;
        const track = document.createElement('div');
        track.className = 'worklog-track';
        const bar = document.createElement('span');
        bar.style.width = `${counts[i] / counts[0] * 100}%`;
        track.append(bar);
        item.append(label, count, track);
        types.append(item);
    });
    for (const list of [months, types]) {
        if (!list.childElementCount) {
            const empty = document.createElement('li');
            empty.textContent = 'No activity logged yet.';
            list.append(empty);
        }
    }
})();
