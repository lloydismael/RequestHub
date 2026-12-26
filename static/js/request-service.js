(() => {
  const data = document.getElementById('service-data');
  if (!data) return;
  const groups = JSON.parse(data.textContent);
  const root = data.closest('.rmf-service');
  const input = root.querySelector('[role=combobox]');
  const account = input.form.elements.account_name;
  const reselect = input.form.elements.service_reselect;
  const clear = root.querySelector('button');
  const menu = document.getElementById('service-options');
  const links = document.getElementById('service-links');
  const saved = Array.from(links.children);
  const hint = document.getElementById('service-hint');
  const help = hint.textContent;
  const clean = value => value.trim().replace(/\s+/g, ' ');
  const key = value => clean(value).toLowerCase();
  const changedAccount = () => account && account.value.trim() !== root.dataset.account.trim();
  let active = -1;

  function close() {
    menu.hidden = true;
    active = -1;
    input.setAttribute('aria-expanded', 'false');
    input.removeAttribute('aria-activedescendant');
  }

  function preview() {
    clear.hidden = !input.value;
    links.replaceChildren();
    if (changedAccount()) {
      hint.textContent = 'Save the account change to search its SQRs.';
      return;
    }
    if (input.value === root.dataset.original && !reselect.value) {
      links.append(...saved);
    } else {
      const group = groups.find(item => key(item.name) === key(input.value));
      for (const source of group?.sources || []) {
        const link = document.createElement('a');
        link.textContent = source.reference_code;
        const tracker = new URL(root.dataset.tracker, location.origin);
        if (tracker.origin !== location.origin) continue;
        tracker.searchParams.set('focus', source.pk);
        tracker.searchParams.set('q', source.reference_code);
        link.href = tracker.href;
        link.target = '_blank';
        link.rel = 'noopener';
        links.append(link);
      }
    }
    const n = links.childElementCount;
    hint.textContent = n ? `${n} linked SQR${n === 1 ? '' : 's'}` : help;
    if (!n && clean(input.value)) {
      hint.textContent = input.value === root.dataset.original ? 'No visible SQR links' : 'For this REQ only';
    }
  }

  function open() {
    close();
    if (changedAccount()) return;
    menu.replaceChildren();
    const query = key(input.value);
    const options = groups.filter(item => key(item.name).includes(query));
    if (query && !options.some(item => key(item.name) === query)) {
      options.push({name: clean(input.value), sources: []});
    }
    options.forEach(({name, sources}, index) => {
      const option = document.createElement('div');
      option.id = `service-option-${index}`;
      option.setAttribute('role', 'option');
      option.setAttribute('aria-selected', 'false');
      const n = sources.length;
      option.textContent = n ? `${name} · ${n} SQR${n === 1 ? '' : 's'}` : `Create “${name}” on this REQ only`;
      option.addEventListener('mousedown', event => event.preventDefault());
      option.addEventListener('click', () => {
        input.value = name;
        reselect.value = n ? '1' : '';
        preview();
        close();
      });
      menu.append(option);
    });
    menu.hidden = !options.length;
    input.setAttribute('aria-expanded', String(!menu.hidden));
  }

  input.addEventListener('input', () => { reselect.value = ''; preview(); open(); });
  input.addEventListener('focus', open);
  input.addEventListener('click', open);
  input.addEventListener('blur', close);
  input.addEventListener('keydown', event => {
    if (event.isComposing) return;
    if (event.key === 'Escape') close();
    if (event.key === 'Enter' && active >= 0) {
      event.preventDefault();
      menu.children[active].click();
    }
    if (!['ArrowDown', 'ArrowUp'].includes(event.key)) return;
    event.preventDefault();
    if (menu.hidden) open();
    if (menu.hidden) return;
    const count = menu.childElementCount;
    menu.children[active]?.setAttribute('aria-selected', 'false');
    active = event.key === 'ArrowDown' ? (active + 1) % count : active <= 0 ? count - 1 : active - 1;
    const option = menu.children[active];
    option.setAttribute('aria-selected', 'true');
    input.setAttribute('aria-activedescendant', option.id);
    option.scrollIntoView({block: 'nearest'});
  });
  clear.addEventListener('click', () => {
    input.value = '';
    reselect.value = '';
    input.focus();
    preview();
    open();
  });
  for (const type of ['change', 'input']) {
    account?.addEventListener(type, () => {
      if (changedAccount()) { input.value = ''; reselect.value = ''; }
      close();
      preview();
    });
  }
  preview();
})();
