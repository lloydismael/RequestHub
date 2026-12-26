(() => {
  const data = document.getElementById('service-data');
  if (!data) return;
  const options = JSON.parse(data.textContent);
  const root = data.closest('.rmf-service');
  const input = root.querySelector('[role=combobox]');
  const { account_name: account, service_choice: choice } = input.form.elements;
  const clear = root.querySelector('button');
  const menu = document.getElementById('service-options');
  const status = document.getElementById('service-status');
  const links = document.getElementById('service-links');
  const saved = Array.from(links.children);
  const key = value => value.trim().replace(/\s+/g, ' ').toLowerCase();
  const savedId = saved.length === 1 ? new URL(saved[0].href).searchParams.get('focus') : '';
  const compact = value => key(value).replace(/[-\s]/g, '');
  let expanded = false;
  let active = -1;

  function highlight(index) {
    menu.children[active]?.classList.remove('is-active');
    active = index;
    const row = menu.children[index];
    if (!row) return input.removeAttribute('aria-activedescendant');
    row.classList.add('is-active');
    input.setAttribute('aria-activedescendant', row.id);
    row.scrollIntoView({ block: 'nearest' });
  }

  function select(option) {
    choice.value = String(option.pk);
    input.value = option.name;
    input.focus();
    render();
    menu.querySelector('[aria-selected=true]')?.scrollIntoView({ block: 'nearest' });
  }

  function render() {
    highlight(-1);
    menu.replaceChildren();
    links.replaceChildren();
    const changed = Boolean(account && account.value.trim() !== root.dataset.account.trim());
    if (changed !== input.readOnly) {
      input.readOnly = changed;
      input.value = changed ? '' : root.dataset.original;
      choice.value = '';
    }
    clear.hidden = changed || !input.value;
    const untouched = !choice.value && input.value === root.dataset.original;
    const selected = untouched ? savedId : choice.value;
    const current = options.find(item => String(item.pk) === selected && item.name === input.value);
    if (!changed && untouched) links.append(...saved);
    else if (!changed && current) {
      const url = new URL(root.dataset.tracker, location.origin);
      url.searchParams.set('focus', current.pk);
      url.searchParams.set('q', current.reference_code);
      const link = document.createElement('a');
      link.textContent = current.reference_code;
      link.href = url.href;
      link.target = '_blank';
      link.rel = 'noopener';
      links.append(link);
    }
    const query = untouched || current ? '' : key(input.value);
    const number = compact(query);
    for (const option of changed || !expanded ? [] : options) {
      if (!key(option.name).includes(query) && !compact(option.reference_code).includes(number || query)) continue;
      const row = document.createElement('div');
      row.setAttribute('role', 'option');
      row.setAttribute('aria-selected', String(untouched ? String(option.pk) === savedId : option === current));
      row.id = `service-option-${option.pk}`;
      const title = document.createElement('span');
      title.textContent = option.name;
      const code = document.createElement('strong');
      code.textContent = option.reference_code;
      row.append(title, code);
      row.addEventListener('click', () => select(option));
      menu.append(row);
    }
    menu.hidden = !menu.childElementCount;
    input.setAttribute('aria-expanded', String(!menu.hidden));
    status.textContent = changed ? 'Save the account change to browse its SQRs.'
      : !options.length ? 'No SQRs available for this account.'
      : expanded && menu.hidden ? 'No matches. Try another SQR number or service name.' : '';
    input.setCustomValidity(!changed && !untouched && !current && input.value.trim()
      ? 'Select an SQR or clear the field.' : '');
  }

  function openList() {
    if (expanded || input.readOnly) return;
    expanded = true;
    render();
  }
  input.addEventListener('focus', openList);
  input.addEventListener('click', openList);
  input.addEventListener('input', () => {
    expanded = true;
    choice.value = 'edited';
    render();
  });
  clear.addEventListener('click', () => {
    input.value = '';
    input.dispatchEvent(new Event('input', { bubbles: true }));
    input.focus();
  });
  input.addEventListener('blur', () => highlight(-1));
  input.addEventListener('keydown', event => {
    if (event.isComposing) return;
    if (event.key === 'Escape' && expanded) {
      expanded = false;
      render();
      event.preventDefault();
      return;
    }
    if (event.key === 'ArrowDown' || event.key === 'ArrowUp') openList();
    if (menu.hidden) return;
    if (event.key === 'Enter' && active >= 0) menu.children[active].click();
    else if (event.key === 'ArrowDown') highlight(Math.min(active + 1, menu.childElementCount - 1));
    else if (event.key === 'ArrowUp') highlight(active < 0 ? menu.childElementCount - 1 : Math.max(0, active - 1));
    else return;
    event.preventDefault();
  });
  account?.addEventListener('input', render);
  account?.addEventListener('change', render);
  render();
})();
