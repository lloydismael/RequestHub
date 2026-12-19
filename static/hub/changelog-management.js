(function () {
    'use strict';

    const dialog = document.querySelector('#changelogs-pane #changelog-editor');
    if (!dialog || !dialog.showModal) return;

    const newEntry = document.getElementById('changelog-new');
    const routed = dialog.open;

    function showEditor() {
        dialog.showModal();
        dialog.scrollTop = 0;
        (dialog.querySelector('#changelog-errors') || dialog.querySelector('h2')).focus();
    }

    if (routed) {
        // Direct links and invalid submissions render an in-flow editor without JS.
        dialog.removeAttribute('open');
        showEditor();
    } else {
        newEntry.setAttribute('aria-haspopup', 'dialog');
        newEntry.addEventListener('click', function (event) {
            if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
            event.preventDefault();
            showEditor();
        });
    }

    dialog.querySelectorAll('[data-cl-close]').forEach(function (link) {
        link.addEventListener('click', function (event) {
            event.preventDefault();
            dialog.close();
        });
    });
    dialog.addEventListener('close', function () {
        if (routed) {
            const back = dialog.querySelector('[data-cl-close]');
            window.location.replace(back.href);
        } else {
            dialog.querySelector('form').reset();
            newEntry.focus();
        }
    });
}());
