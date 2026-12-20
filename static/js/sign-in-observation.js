(() => {
    'use strict';
    const config = document.currentScript.dataset;
    const key = 'requestHub.signInObservation';
    const checkbox = document.querySelector('.login-observation input[type="checkbox"]');

    async function observe(reference) {
        const signal = AbortSignal.timeout(5000);
        const options = {signal, redirect: 'error', cache: 'no-store', referrerPolicy: 'no-referrer'};
        const local = (url, data) => fetch(url, {
            ...options, method: 'POST', mode: 'same-origin',
            headers: {'Content-Type': 'application/json', 'X-CSRFToken': config.csrf},
            body: JSON.stringify({reference, ...data}),
        });
        const pending = await local(config.challenge);
        if (pending.status !== 200) return;
        const {challenge} = await pending.json();
        const observation = await fetch(config.observer, {
            ...options, credentials: 'omit', headers: {'X-Observation-Challenge': challenge},
        });
        if (observation.status !== 200) return;
        await local(config.complete, {envelope: await observation.json()});
    }

    try {
        const pending = sessionStorage.getItem(key);
        sessionStorage.removeItem(key);
        if (checkbox) {
            checkbox.checked = false;
            checkbox.closest('.login-observation').hidden = false;
            window.addEventListener('pageshow', () => { checkbox.checked = false; });
            checkbox.form.addEventListener('submit', () => {
                if (!checkbox.checked) return;
                const reference = checkbox.form.elements.observation_reference.value;
                try {
                    sessionStorage.setItem(key, JSON.stringify({reference, expires: Date.now() + 60000}));
                } catch {
                    checkbox.checked = false;
                }
            });
        }
        if (pending) {
            const {reference, expires} = JSON.parse(pending);
            if (expires > Date.now()) observe(reference).catch(() => {});
        }
    } catch {
        // Optional local storage must never be required for sign-in.
    }
})();
