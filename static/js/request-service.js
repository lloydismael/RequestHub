(() => {
  const data = document.getElementById('service-data');
  if (!data) return;
  const options = JSON.parse(data.textContent);
  const root = data.closest('.rmf-service');
  const input = root.querySelector('[role=combobox]');
  const { account_name: account, service_choice: choice, service_confirmation: confirmation } = input.form.elements;
  const clear = root.querySelector('button');
  const menu = document.getElementById('service-options');
  const status = document.getElementById('service-status');
  const links = document.getElementById('service-links');
  const saved = Array.from(links.children);
  const key = value => value.trim().replace(/\s+/g, ' ').toLowerCase();
  const savedId = saved.length === 1 ? new URL(saved[0].href).searchParams.get('focus') : '';
  const compact = value => key(value).replace(/[-\s]/g, '');
  const dialog = document.getElementById('service-dialog');
  const editorAction = root.querySelector('[data-service-open]');
  const unlinkButtons = Array.from(document.querySelectorAll('[data-service-unlink]'));
  const linked = root.dataset.serviceLinked === 'true';
  let unlinked = false;
  let external = JSON.parse(document.getElementById('service-confirmed')?.textContent || 'null');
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

  function select(option, fromDialog = false) {
    external = fromDialog ? option : null;
    if (confirmation) confirmation.value = fromDialog && !option.same_account ? `${option.pk}:${option.customer}` : '';
    choice.value = String(option.pk);
    input.value = option.name;
    if (fromDialog) {
      input.closest('details').open = true;
      expanded = false;
      editorAction.focus();
    } else input.focus();
    render();
    menu.querySelector('[aria-selected=true]')?.scrollIntoView({ block: 'nearest' });
  }

  function render() {
    highlight(-1);
    menu.replaceChildren();
    links.replaceChildren();
    const changed = Boolean(account && account.value.trim() !== root.dataset.account.trim());
    const isLinked = linked && !unlinked;
    const readOnly = changed || isLinked;
    if (readOnly !== input.readOnly) input.readOnly = readOnly;
    input.setAttribute('aria-readonly', String(readOnly));
    const wasChanged = input.dataset.accountChanged === 'true';
    if (changed !== wasChanged) {
      input.dataset.accountChanged = String(changed);
      if (changed) {
        input.value = '';
        if (!unlinked) choice.value = '';
      } else if (!unlinked) input.value = root.dataset.original;
    }
    clear.hidden = changed || isLinked || !input.value;
    if (editorAction) {
      editorAction.disabled = changed;
      editorAction.textContent = isLinked ? 'Change linked SQR' : input.value ? 'Change link' : 'Link to Existing SQR';
    }
    unlinkButtons.forEach(button => { button.disabled = changed; });
    if (!choice.value || choice.value === 'edited') {
      external = null;
      if (confirmation) confirmation.value = '';
    }
    if (choice.value === 'unlink') {
      external = null;
      if (confirmation) confirmation.value = '';
    }
    const untouched = !choice.value && input.value === root.dataset.original;
    const selected = untouched ? savedId : choice.value;
    const current = external || options.find(item => String(item.pk) === selected && item.name === input.value);
    if (!changed && untouched) links.append(...saved);
    else if (!changed && isLinked && !choice.value) links.append(...saved);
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
    for (const option of changed || isLinked || !expanded ? [] : options) {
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
      : isLinked ? 'This name comes from the linked SQR. Change the linked SQR or unlink it to edit.'
      : !options.length && !current && !(untouched && saved.length) ? 'No SQRs available for this account.'
      : expanded && menu.hidden ? 'No matches. Try another SQR number or service name.' : '';
    input.setCustomValidity(!changed && !isLinked && !untouched && !current && input.value.trim()
      ? 'Select an SQR or clear the field.' : '');
  }

  function openList() {
    if (expanded || input.readOnly || (linked && !unlinked)) return;
    expanded = true;
    render();
  }
  if (dialog) {
    const search = dialog.querySelector('input');
    const browse = dialog.querySelector('[data-browse]');
    const warning = dialog.querySelector('[data-warning]');
    const results = dialog.querySelector('[data-results]');
    const message = dialog.querySelector('[role=status]');
    const back = dialog.querySelector('[data-back]');
    let pending, timer, controller;

    function choose(option) {
      dialog.close();
      select(option, true);
    }

    function showResults({ options: matches, more }) {
      message.textContent = more ? 'Showing 50 results. Refine your search for more.'
        : matches.length ? '' : search.value.trim() ? 'No matches. Try another number, service or customer.'
        : 'No SQRs assigned to this request. Search for an existing SQR.';
      let previous;
      for (const option of matches) {
        if (previous !== option.related) {
          const heading = document.createElement('h3');
          heading.textContent = option.related ? `Assigned to ${results.dataset.request}` : 'Other accessible SQRs';
          results.append(heading);
          previous = option.related;
        }
        const button = document.createElement('button');
        button.type = 'button';
        const code = document.createElement('strong');
        code.textContent = option.reference_code;
        const label = document.createElement('span');
        label.textContent = option.name;
        const customer = document.createElement('small');
        customer.textContent = option.customer + (option.same_account ? '' : ' · Different customer');
        label.append(customer);
        button.append(code, label);
        button.onclick = () => {
          if (option.same_account) return choose(option);
          pending = option;
          browse.hidden = true;
          warning.hidden = false;
          warning.querySelector('p').textContent = `${option.reference_code} · ${option.name} belongs to ${option.customer}. This request is for ${root.dataset.account}.`;
          back.focus();
        };
        results.append(button);
      }
    }

    function stopSearch() {
      clearTimeout(timer);
      controller?.abort();
    }

    function lookup(delay) {
      stopSearch();
      results.replaceChildren();
      message.textContent = 'Searching...';
      timer = setTimeout(async () => {
        controller = new AbortController();
        const { signal } = controller;
        const url = new URL(location.pathname, location.origin);
        url.searchParams.set('service_search', search.value.trim());
        try {
          const response = await fetch(url, { signal, cache: 'no-store' });
          if (!response.ok) throw new Error();
          const payload = await response.json();
          if (!signal.aborted) showResults(payload);
        } catch {
          if (!signal.aborted) message.textContent = 'Could not load SQRs. Try searching again.';
        }
      }, delay);
    }

    function showSearch() {
      warning.hidden = true;
      browse.hidden = false;
      search.focus();
    }
    document.querySelectorAll('[data-service-open]').forEach(button => {
      button.onclick = () => {
        const changed = Boolean(account && account.value.trim() !== root.dataset.account.trim());
        if (changed || (input.readOnly && !(linked && !unlinked))) {
          input.closest('details').open = true;
          account.focus();
          return;
        }
        search.value = '';
        dialog.showModal();
        showSearch();
        lookup(0);
      };
    });
    search.oninput = () => lookup(200);
    dialog.onclose = stopSearch;
    dialog.querySelector('[data-cancel]').onclick = () => dialog.close();
    dialog.querySelector('[data-confirm]').onclick = () => choose(pending);
    back.onclick = showSearch;
  }
  input.addEventListener('focus', openList);
  input.addEventListener('click', openList);
  input.addEventListener('input', () => {
    if (linked && !unlinked) return;
    expanded = true;
    choice.value = 'edited';
    render();
  });
  clear.addEventListener('click', () => {
    if (linked && !unlinked) return;
    input.value = '';
    input.dispatchEvent(new Event('input', { bubbles: true }));
    input.focus();
  });
  unlinkButtons.forEach(button => {
    button.addEventListener('click', () => {
      if (linked) {
        unlinked = true;
        choice.value = 'unlink';
        input.value = '';
        input.readOnly = false;
        input.closest('details').open = true;
        input.focus();
        render();
        return;
      }
      input.value = '';
      input.dispatchEvent(new Event('input', { bubbles: true }));
      input.focus();
    });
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
