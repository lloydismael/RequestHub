(() => {
    const {offer, complete, csrf} = document.currentScript.dataset;
    const panel = document.getElementById('device-location-offer');
    const actions = panel.querySelector('.location-actions');
    const message = panel.querySelector('[role="status"]');
    const outcomes = {
        captured: 'One location reading was shared for this sign-in.',
        declined: 'Location not shared.',
        denied: 'Location permission denied. No position was shared.',
        timeout: 'Location request timed out. No position was shared.',
        unavailable: 'Your device could not determine its location.',
        insecure: 'Location requires a secure connection.',
        unsupported: 'Your browser does not support location sharing.'
    };
    const post = (url, body) => fetch(url, {
        method: 'POST', mode: 'same-origin', redirect: 'error', cache: 'no-store',
        headers: {'Content-Type': 'application/json', 'X-CSRFToken': csrf},
        body: JSON.stringify(body)
    });

    function requestReading() {
        if (!window.isSecureContext) return {status: 'insecure'};
        if (!navigator.geolocation) return {status: 'unsupported'};
        return new Promise(resolve => {
            navigator.geolocation.getCurrentPosition(({coords, timestamp}) => {
                const {latitude, longitude, accuracy} = coords;
                resolve({status: 'captured', latitude, longitude, accuracy, timestamp});
            }, error => {
                resolve({status: ({1: 'denied', 3: 'timeout'})[error.code] || 'unavailable'});
            }, {maximumAge: 0, enableHighAccuracy: true, timeout: 15000});
        });
    }

    async function showOffer() {
        const start = Date.now();
        const response = await post(offer, {});
        if (response.status !== 200) return;
        const {reference, remaining_ms} = await response.json();
        const deadline = start + remaining_ms;
        if (!reference || !Number.isFinite(deadline) || Date.now() >= deadline) return;
        const expiry = setTimeout(() => { panel.hidden = true; }, deadline - Date.now());
        actions.addEventListener('click', async event => {
            const button = event.target.closest('[data-choice]');
            if (!button || actions.hidden || panel.hidden || Date.now() >= deadline) return;
            actions.hidden = true;
            message.textContent = button.dataset.choice === 'share' ? 'Requesting one reading…' : 'Saving choice…';
            message.focus({preventScroll: true});
            try {
                const result = button.dataset.choice === 'share' ? await requestReading() : {status: 'declined'};
                if (panel.hidden || Date.now() >= deadline) return;
                const saved = await post(complete, {reference, ...result});
                if (saved.status !== 204) throw new Error();
                message.textContent = outcomes[result.status];
                document.dispatchEvent(new CustomEvent('device-location-saved', {
                    detail: {status: result.status, message: message.textContent}
                }));
            } catch {
                message.textContent = 'Could not confirm your location choice. You can continue using Request Hub.';
            } finally {
                clearTimeout(expiry);
                panel.querySelector('#location-question').textContent = 'Device location for this sign-in';
                panel.querySelector('#location-terms').hidden = true;
            }
        });
        panel.hidden = false;
    }

    window.addEventListener('pagehide', () => { panel.hidden = true; });
    // The offer is optional: a lost request must not interfere with navigation.
    showOffer().catch(() => { panel.hidden = true; });
})();
