(() => {
    const assign = document.querySelector('[data-request-assign]');
    const details = document.getElementById('request-details');
    const field = assign && document.getElementById(assign.hash.slice(1));
    if (field && details) {
        assign.addEventListener('click', event => {
            event.preventDefault();
            details.open = true;
            field.focus({ preventScroll: true });
            field.scrollIntoView({ block: 'center' });
        });
    }

    const update = document.querySelector('[data-request-update]');
    const message = document.querySelector('#request-update textarea[name="message"]');
    if (!update || !message) return;

    update.addEventListener('click', event => {
        event.preventDefault();
        const ownerId = update.dataset.requestUpdate;
        const people = document.getElementById('request-mention-people');
        if (ownerId && people && !message.value.trim()) {
            const owner = JSON.parse(people.textContent).find(person => String(person.id) === ownerId);
            if (owner) {
                message.value = `@${owner.username} `;
                message.dispatchEvent(new Event('input', { bubbles: true }));
            }
        }
        message.focus({ preventScroll: true });
        message.scrollIntoView({ block: 'center' });
    });
})();
