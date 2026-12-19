(() => {
    'use strict';
    const queue = document.querySelector('.eq-layout');
    if (!queue) return;

    const panel = queue.querySelector('.eq-details');
    const dialog = queue.querySelector('dialog');
    const mobile = window.matchMedia('(max-width: 767px)');
    let selected = queue.querySelector('[data-queue-row]');
    let details = panel.querySelector('article');

    function select(row) {
        selected.setAttribute('aria-pressed', 'false');
        details.hidden = true;
        selected = row;
        selected.setAttribute('aria-pressed', 'true');
        details = document.getElementById(row.getAttribute('aria-controls'));
        details.hidden = false;
        panel.scrollTop = 0;
        if (mobile.matches) {
            dialog.append(details);
            dialog.showModal();
        }
    }

    // Move, rather than copy, the selected request's forms between layouts.
    dialog.addEventListener('close', () => {
        const article = dialog.querySelector('article');
        if (article) panel.append(article);
    });
    mobile.addEventListener('change', () => {
        if (dialog.open) dialog.close();
    });
    for (const row of queue.querySelectorAll('[data-queue-row]')) {
        row.setAttribute('role', 'button');
        row.setAttribute('aria-pressed', String(row === selected));
        row.addEventListener('click', event => {
            if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
            event.preventDefault();
            select(row);
        });
        row.addEventListener('keydown', event => {
            if (event.key === ' ') {
                event.preventDefault();
                select(row);
            }
        });
    }
})();
