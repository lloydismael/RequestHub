const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const script = fs.readFileSync(path.join(__dirname, '..', '..', 'static', 'js', 'login-christmas.js'), 'utf8');

function start() {
    const window = new EventTarget();
    window.matchMedia = () => new EventTarget();
    const document = new EventTarget();
    const classes = new Set();
    const toggle = (name, enabled) => enabled ? classes.add(name) : classes.delete(name);
    const scene = { clientWidth: 1200, clientHeight: 900, appendChild() {} };
    const elements = { '.xmas-scene': scene, '.login-card': new EventTarget() };
    let notify, paints = 0;
    Object.assign(document, {
        body: { classList: { contains: name => classes.has(name) } },
        documentElement: { classList: { contains: name => name === 'login-christmas' } },
        hidden: false,
        querySelector: selector => elements[selector],
        createElement() {
            return {
                setAttribute() {},
                getContext() {
                    return {
                        createRadialGradient: () => ({ addColorStop() {} }),
                        arc() {}, beginPath() {}, fill() {}, fillRect() {}, lineTo() {}, moveTo() {},
                        restore() {}, rotate() {}, save() {}, scale() {}, setTransform() {}, stroke() {}, translate() {},
                        drawImage() {},
                        clearRect() { paints++; },
                    };
                },
            };
        },
    });
    const frames = new Map();
    let next = 0;
    vm.runInNewContext(script, {
        window, document,
        MutationObserver: class { constructor(callback) { notify = callback; } observe() {} },
        requestAnimationFrame(callback) { frames.set(++next, callback); return next; },
        cancelAnimationFrame(id) { frames.delete(id); },
    });
    return {
        pending: () => frames.size,
        paints: () => paints,
        frame(now) {
            for (const [id, callback] of [...frames]) {
                if (!frames.delete(id)) continue;
                callback(now);
            }
        },
        appearance(name, enabled) { toggle(name, enabled); notify(); },
        hidden(value) {
            document.hidden = value;
            document.dispatchEvent(new Event('visibilitychange'));
        },
    };
}

test('sign-in snow animates in light mode as well as dark mode', () => {
    const app = start();
    const still = app.paints();
    assert.ok(still > 0);
    assert.ok(app.pending() > 0);
    app.frame(16);
    app.frame(80);
    assert.ok(app.paints() > still + 1);
    app.appearance('dark-mode', true);
    const swapped = app.paints();
    assert.ok(app.pending() > 0);
    app.frame(160);
    app.frame(224);
    assert.ok(app.paints() > swapped + 1);
});

test('sign-in snow parks during theme swaps and hidden visits', () => {
    const app = start();
    app.frame(16);
    const visible = app.paints();
    app.appearance('theme-switching', true);
    assert.equal(app.pending(), 0);
    app.hidden(true);
    app.appearance('theme-switching', false);
    app.frame(80);
    assert.equal(app.paints(), visible);
    assert.equal(app.pending(), 0);
    app.hidden(false);
    app.frame(160);
    assert.ok(app.paints() > visible);
});

test('reduced motion parks the light-mode snowfall', () => {
    const app = start();
    app.appearance('pref-reduce-motion', true);
    assert.equal(app.pending(), 0);
    app.appearance('pref-reduce-motion', false);
    assert.ok(app.pending() > 0);
});
