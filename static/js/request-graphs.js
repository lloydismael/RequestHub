(function () {
    'use strict';

    const charts = window.rhCharts;

    function draw(id, data, { label = 'Requests', semantic, trend = false, field = 'values' } = {}) {
        const series = [{ label, values: data?.[field] || [] }];
        const labels = data?.labels || [];
        const spec = trend ? { labels, series } : charts.rank(labels, series);
        charts.mount(document.getElementById(id), { ...spec, type: trend ? 'line' : 'bar', horizontal: !trend,
            integer: label !== 'Hours', semantic });
    }

    const requestor = charts.read('requestor-report-data');
    if (requestor) charts.lazy('request-report-graph-pane', 'request-report-graph-tab', () => {
        draw('requestor-status-chart', requestor.request_status, { semantic: 'status' });
        draw('requestor-priority-chart', requestor.request_priority, { semantic: 'priority' });
        draw('requestor-engagement-chart', requestor.request_engagement);
        draw('requestor-monthly-chart', requestor.request_monthly, { trend: true });
    });

    const activity = charts.read('activity-report-data');
    if (activity) charts.lazy('activity-graph-pane', 'activity-graph-tab', () => {
        draw('request-status-chart', activity.request_status, { semantic: 'status' });
        draw('request-priority-chart', activity.request_priority, { semantic: 'priority' });
        draw('activity-type-chart', activity.activity_type, { label: 'Activities' });
        draw('activity-monthly-chart', activity.monthly, { label: 'Hours', field: 'hours', trend: true });
    });
}());
