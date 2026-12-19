(() => {
    'use strict';
    if (!document.documentElement.classList.contains('login-christmas')) return;

    const body = document.body;
    const scene = document.querySelector('.xmas-scene');
    const card = document.querySelector('.login-card');
    if (!scene || !card) return;

    const motionQuery = window.matchMedia('(prefers-reduced-motion: reduce)');
    const mobileQuery = window.matchMedia('(max-width: 520px)');
    const lightsQuery = window.matchMedia('(min-width: 480px)');
    let pageHidden = false;
    const reduced = () => motionQuery.matches || body.classList.contains('pref-reduce-motion') || body.classList.contains('pref-reduce-effects');
    const dark = () => body.classList.contains('dark-mode');
    const hidden = () => pageHidden || document.hidden;
    const parked = () => hidden() || body.classList.contains('theme-switching');

    function seeded(seed) {
        let state = seed >>> 0;
        return () => {
            state = (state + 0x6D2B79F5) >>> 0;
            let t = state;
            t = Math.imul(t ^ (t >>> 15), t | 1);
            t ^= t + Math.imul(t ^ (t >>> 7), t | 61);
            return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
        };
    }

    function flakeSprite(color, stops) {
        const sprite = document.createElement('canvas');
        sprite.width = sprite.height = 64;
        const context = sprite.getContext('2d');
        const gradient = context.createRadialGradient(32, 32, 0, 32, 32, 32);
        stops.forEach(([offset, alpha]) => gradient.addColorStop(offset, `rgba(${color}, ${alpha})`));
        context.fillStyle = gradient;
        context.fillRect(0, 0, sprite.width, sprite.height);
        return sprite;
    }

    function startSnow() {
        const canvas = document.createElement('canvas');
        canvas.className = 'xmas-snow';
        canvas.setAttribute('aria-hidden', 'true');
        scene.appendChild(canvas);
        const context = canvas.getContext('2d');
        if (!context) return;
        const far = flakeSprite('230, 241, 255', [[0, 1], [0.46, 0.95], [0.78, 0.4], [1, 0]]);
        const middle = flakeSprite('255, 255, 255', [[0, 1], [0.33, 0.92], [0.65, 0.47], [1, 0]]);
        const near = flakeSprite('255, 255, 255', [[0, 0.76], [0.4, 0.58], [0.78, 0.15], [1, 0]]);

        let width = 0;
        let height = 0;
        let flakes = [];
        let frame = 0;
        let last = 0;
        let queued = 0;
        let time = 0;

        function resize() {
            width = scene.clientWidth;
            height = scene.clientHeight;
            const random = seeded(2712);
            time = 0;
            const ratio = Math.min(window.devicePixelRatio || 1, 2, Math.sqrt(1800000 / (width * height)));
            canvas.width = Math.round(width * ratio);
            canvas.height = Math.round(height * ratio);
            context.setTransform(ratio, 0, 0, ratio, 0, 0);

            // Layered Drift: 12 times the original total at each viewport, mostly distant snow.
            const count = 12 * (mobileQuery.matches ? 63 : width < 1100 ? 104 : 129);
            flakes = [];
            const between = (min, max) => min + random() * (max - min);
            function addLayer(end, sprite, { depth, alpha, size, speed }) {
                while (flakes.length < end) {
                    flakes.push({
                        sprite,
                        x: random() * (width + 60),
                        y: random() * (height + 40),
                        size: between(...size),
                        speed: between(...speed),
                        depth: depth * between(0.75, 1.25),
                        alpha: alpha + random() * 0.32,
                        phase: random() * Math.PI * 2,
                        sway: between(0.38, 0.94),
                    });
                }
            }
            addLayer(count * 0.55, far, { depth: 0.48, alpha: 0.55, size: [2.4, 5.8], speed: [15, 31] });
            addLayer(count * 0.938, middle, { depth: 0.9, alpha: 0.64, size: [5, 11], speed: [30, 52] });
            addLayer(count, near, { depth: 1.42, alpha: 0.28, size: [14, 33], speed: [49, 78] });
        }

        function draw(time) {
            context.clearRect(0, 0, width, height);
            for (const flake of flakes) {
                const { sprite, size, phase } = flake;
                const wave = Math.sin(time * flake.sway + phase) + 0.42 * Math.sin(time * 0.51 + phase * 0.4);
                // Wrap beyond the edges so even the largest soft flakes enter gradually.
                const x = (flake.x + width + 60 + flake.depth * (9 * time + 15 * wave)) % (width + 60) - 30;
                const y = (flake.y + flake.speed * time) % (height + 40) - 20;
                context.globalAlpha = flake.alpha * (0.93 + 0.07 * Math.sin(time * 0.77 + phase));
                context.drawImage(sprite, x - size / 2, y - size / 2, size, size);
            }
            context.globalAlpha = 1;
        }

        function step(now) {
            frame = 0;
            if (!shouldRun()) return;
            if (last && now - last < 1000 / 32) {
                frame = requestAnimationFrame(step);
                return;
            }
            const dt = last ? Math.min(0.05, (now - last) / 1000) : 0;
            last = now;
            time += dt;
            draw(time);
            frame = requestAnimationFrame(step);
        }

        // Snow falls in either appearance; the light-spill glow stays dark-only.
        function shouldRun() { return !reduced() && !parked(); }
        function sync() {
            if (shouldRun()) {
                if (!frame) {
                    last = 0;
                    frame = requestAnimationFrame(step);
                }
            } else if (frame) {
                cancelAnimationFrame(frame);
                frame = 0;
            }
        }
        function refresh() {
            queued = 0;
            resize();
            draw(time);
            sync();
        }
        refresh();
        window.addEventListener('resize', () => {
            if (!queued) queued = requestAnimationFrame(refresh);
        }, { passive: true });
        return sync;
    }

    function startSpill() {
        const canvas = document.createElement('canvas');
        canvas.className = 'xmas-light-spill';
        const context = canvas.getContext('2d');
        if (!context) return () => {};
        scene.appendChild(canvas);
        const sprites = new Map();
        function sprite(color) {
            if (!sprites.has(color)) {
                const image = document.createElement('canvas');
                image.width = image.height = 128;
                const ctx = image.getContext('2d');
                const light = ctx.createRadialGradient(64, 64, 0, 64, 64, 64);
                light.addColorStop(0, color);
                light.addColorStop(.28, `${color}9e`);
                light.addColorStop(.62, `${color}29`);
                light.addColorStop(1, `${color}00`);
                ctx.fillStyle = light;
                ctx.fillRect(0, 0, 128, 128);
                sprites.set(color, image);
            }
            return sprites.get(color);
        }
        function stamp(image, x, y, rx, ry, angle, alpha) {
            context.save();
            context.translate(x, y);
            context.rotate(angle);
            context.globalAlpha = alpha;
            context.drawImage(image, -rx, -ry, rx * 2, ry * 2);
            context.restore();
        }
        let current = null;
        function draw() {
            if (hidden()) return;
            if (!current || !dark() || !lightsQuery.matches) {
                if (canvas.width !== 1) canvas.width = canvas.height = 1;
                return;
            }
            const bounds = canvas.getBoundingClientRect();
            if (!bounds.width || !bounds.height) return;
            const ratio = Math.min(1, Math.sqrt(850000 / (bounds.width * bounds.height)));
            const width = Math.max(1, Math.floor(bounds.width * ratio));
            const height = Math.max(1, Math.floor(bounds.height * ratio));
            if (canvas.width !== width) canvas.width = width;
            if (canvas.height !== height) canvas.height = height;
            context.setTransform(1, 0, 0, 1, 0, 0);
            context.clearRect(0, 0, width, height);

            const box = card.getBoundingClientRect();
            const sx = box.width / card.offsetWidth, sy = box.height / card.offsetHeight;
            const left = box.left - bounds.left + card.clientLeft * sx;
            const top = box.top - bounds.top + card.clientTop * sy;
            context.setTransform(width / bounds.width, 0, 0, height / bounds.height, 0, 0);
            for (const { position, color, emission } of current.bulbs) {
                const { x, y, nx, ny, angle } = position;
                const radians = angle * Math.PI / 180;
                const dx = Math.sin(radians), dy = -Math.cos(radians);
                const tipX = left + (x + dx * 10.5 * current.scale) * sx;
                const tipY = top + (y + dy * 10.5 * current.scale) * sy;
                const image = sprite(color);
                const outward = .72 + .28 * (1 + nx * dx + ny * dy) / 2;
                stamp(image, tipX + nx * 25, tipY + ny * 25 + 5, 83, 56,
                    Math.atan2(ny, nx), .21 * emission * outward);
                // A wider, shallow lobe suggests bounce in the snow below the card.
                if (ny > 0) stamp(image, tipX + dx * 9 + nx * 18, tipY + ny * 49, 65, 34,
                    nx * -.22, .30 * emission * ny * outward);
            }
        }
        let queued = 0;
        function queueDraw() {
            if (!current || !dark() || parked() || queued) return;
            queued = requestAnimationFrame(() => { queued = 0; draw(); });
        }
        window.addEventListener('scroll', queueDraw, { passive: true });
        for (const type of ['animationend', 'transitionend']) {
            card.addEventListener(type, event => { if (event.target === card) queueDraw(); });
        }
        return next => { current = next; draw(); };
    }

    // Set page visibility before the shared renderer handles the same event.
    window.addEventListener('pagehide', () => { pageHidden = true; sync(); });
    window.addEventListener('pageshow', () => { pageHidden = false; sync(); });
    const syncSnow = startSnow();
    window.requestHubChristmasCardLights?.(card, { paint: startSpill() });
    function sync() { syncSnow?.(); }
    new MutationObserver(sync).observe(body, { attributes: true, attributeFilter: ['class'] });
    motionQuery.addEventListener('change', sync);
    document.addEventListener('visibilitychange', sync);
})();
