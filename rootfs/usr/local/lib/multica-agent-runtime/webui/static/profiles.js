/* Env profiles: named variable sets applied to tasks with AGENT_ENV_PROFILE=<name> */
'use strict';

(() => {
  const state = { data: null, revealed: new Map(), editing: null, loading: false, timer: null };
  const POST_HEADERS = { Accept: 'application/json', 'Content-Type': 'application/json', 'X-WebUI': '1' };

  const post = (path, body) => api(path, { method: 'POST', headers: POST_HEADERS, body: JSON.stringify(body || {}) });
  const key = (profile, name) => `${profile}\u0000${name}`;
  const readOnly = () => Boolean(state.data?.read_only);

  async function load() {
    if (state.loading) return;
    state.loading = true;
    try {
      state.data = await api('/api/env-profiles');
      render();
    } catch (error) {
      state.data = null;
      $('profList').innerHTML = '';
      $('profEmpty').hidden = false;
      $('profEmptyText').textContent = String(error.message || error);
    } finally {
      state.loading = false;
    }
  }

  function schedule() {
    clearTimeout(state.timer);
    state.timer = setTimeout(() => {
      if (UI.current !== 'profiles') return;
      // never reload under an open editor: it would not lose input, but the list would jump
      if (document.visibilityState === 'visible' && $('profEditor').hidden) load().then(schedule);
      else schedule();
    }, (Number(UI.config.refresh_seconds) || 15) * 1000);
  }

  /* --- rendering ---------------------------------------------------------------------------- */

  function taskLabel(item) {
    const parts = [item.cli || 'agent'];
    if (item.issue_id) parts.push(`issue ${shortId(item.issue_id)}`);
    else if (item.task_id) parts.push(`task ${shortId(item.task_id)}`);
    if (item.agent_id) parts.push(`agent ${shortId(item.agent_id)}`);
    return parts.join(' · ');
  }

  function warningText(w) {
    const when = relativeTime(Date.now() / 1000 - Number(w.ts || 0));
    const who = escapeHtml(taskLabel(w));
    if (w.kind === 'missing') {
      return `<strong>${who}</strong>: profile <code>${escapeHtml(w.profile)}</code> does not exist, the task ran without it <span class="muted">(${when})</span>`;
    }
    const names = (w.names || []).map((n) => `<code>${escapeHtml(n)}</code>`).join(', ');
    return `<strong>${who}</strong>: profile <code>${escapeHtml(w.profile)}</code> overrode ${names} <span class="muted">(${when})</span>`;
  }

  function renderWarnings() {
    const d = state.data;
    const live = (d.tasks || []).filter((t) => t.missing.length || t.overridden.length || t.unhandled);
    const items = [
      ...live.map((t) => {
        const who = `<strong>${escapeHtml(taskLabel(t))}</strong> <span class="pill busy">running</span>`;
        if (t.unhandled) return `${who}: <code>AGENT_ENV_PROFILE=${escapeHtml(t.requested)}</code> was not applied (started without the profile shim; restart the runner)`;
        const bits = [];
        if (t.missing.length) bits.push(`missing profile ${t.missing.map((n) => `<code>${escapeHtml(n)}</code>`).join(', ')}`);
        if (t.overridden.length) bits.push(`overridden ${t.overridden.map((n) => `<code>${escapeHtml(n)}</code>`).join(', ')}`);
        return `${who}: ${bits.join('; ')}`;
      }),
      ...(d.warnings || []).map(warningText),
    ];
    $('profWarnings').hidden = items.length === 0;
    $('profWarningsTitle').textContent = `${items.length} env profile warning${items.length === 1 ? '' : 's'}`;
    $('profWarningList').innerHTML = items.map((html) => `<li>${html}</li>`).join('');
    $('profAck').hidden = readOnly() || !(d.warnings || []).length;
    renderProfileWarnings(live.length + (d.warnings || []).length);
  }

  function renderTasks() {
    const tasks = state.data.tasks || [];
    $('profTasksPanel').hidden = tasks.length === 0;
    $('profTaskRows').innerHTML = tasks
      .map((t) => {
        const status = t.unhandled
          ? '<span class="pill bad">not applied</span>'
          : [
              t.missing.length ? `<span class="pill bad" title="${escapeHtml(t.missing.join(', '))}">missing ${t.missing.length}</span>` : '',
              t.overridden.length ? `<span class="pill busy" title="${escapeHtml(t.overridden.join(', '))}">overrode ${t.overridden.length}</span>` : '',
            ].join(' ') || '<span class="pill ok">ok</span>';
        return `
          <tr>
            <td>${escapeHtml(taskLabel(t))} <span class="muted">pid ${t.pid}</span></td>
            <td><code>${escapeHtml(t.requested)}</code></td>
            <td>${t.applied.map((n) => `<code>${escapeHtml(n)}</code>`).join(', ') || '–'}</td>
            <td>${status} <button class="btn small ghost" data-env-source="pid:${t.pid}">Env</button></td>
          </tr>`;
      })
      .join('');
  }

  function renderProfiles() {
    const d = state.data;
    const profiles = d.profiles || [];
    const inUse = new Map();
    (d.tasks || []).forEach((t) => t.applied.forEach((n) => inUse.set(n, (inUse.get(n) || 0) + 1)));
    $('profNew').disabled = readOnly();
    $('profSummary').textContent = `${profiles.length} profile${profiles.length === 1 ? '' : 's'}${readOnly() ? ' · read-only mode' : ''}${
      d.injection === 'off' ? ' · AGENT_ENV_PROFILES=off: profiles are not applied' : ''
    }`;
    $('profFile').textContent = d.file || '';
    $('profEmpty').hidden = profiles.length > 0;
    $('profEmptyText').textContent = 'No profiles yet. Create one, then set AGENT_ENV_PROFILE=<name> in an agent’s custom env in Multica.';
    $('profList').innerHTML = profiles
      .map((p) => {
        const rows = p.vars
          .map((v) => {
            const revealed = state.revealed.has(key(p.name, v.name));
            const value = revealed ? state.revealed.get(key(p.name, v.name)) : v.value;
            const masked = v.secret && !revealed;
            const toggle = v.secret && d.reveal
              ? `<button class="btn small ghost" data-prof-reveal="${escapeHtml(p.name)}" data-var="${escapeHtml(v.name)}">${revealed ? 'Hide' : 'Reveal'}</button>`
              : '';
            return `
              <tr>
                <td class="env-name"><code>${escapeHtml(v.name)}</code>${v.secret ? '<span class="pill locked">secret</span>' : ''}</td>
                <td class="env-value ${masked ? 'masked' : ''}"><code>${escapeHtml(value === '' ? '(empty)' : value)}</code>${masked ? `<span class="dim">${v.length} chars</span>` : ''}</td>
                <td class="actions">${toggle}</td>
              </tr>`;
          })
          .join('');
        const used = inUse.get(p.name);
        return `
          <article class="prof-card">
            <div class="card-head">
              <h3><code>${escapeHtml(p.name)}</code> ${used ? `<span class="pill ok">${used} running</span>` : ''}</h3>
              <div class="card-actions">
                <button class="btn small ghost" data-prof-edit="${escapeHtml(p.name)}" ${readOnly() ? 'disabled' : ''}>Edit</button>
                <button class="btn small danger" data-prof-delete="${escapeHtml(p.name)}" ${readOnly() ? 'disabled' : ''}>Delete</button>
              </div>
            </div>
            ${p.description ? `<p class="desc">${escapeHtml(p.description)}</p>` : ''}
            <div class="table-wrap">
              <table class="compact env-table">
                <tbody>${rows || '<tr><td class="muted">No variables.</td></tr>'}</tbody>
              </table>
            </div>
          </article>`;
      })
      .join('');
  }

  function render() {
    if (!state.data) return;
    renderWarnings();
    renderTasks();
    renderProfiles();
  }

  /* --- editor ------------------------------------------------------------------------------- */

  function varRow(v) {
    // a secret is never sent to the page: empty input + data-keep means "keep the stored value"
    const keep = v && v.secret ? 'data-keep="1"' : '';
    const value = v && !v.secret ? v.value : '';
    const placeholder = v && v.secret ? `unchanged (secret, ${v.length} chars)` : 'value';
    return `
      <tr>
        <td><input data-field="name" value="${escapeHtml(v ? v.name : '')}" placeholder="NAME" spellcheck="false" autocapitalize="off" /></td>
        <td><input data-field="value" ${keep} value="${escapeHtml(value)}" placeholder="${escapeHtml(placeholder)}" spellcheck="false" autocapitalize="off" /></td>
        <td><button class="btn small ghost" type="button" data-prof-remove-var title="Remove">✕</button></td>
      </tr>`;
  }

  function openEditor(profile) {
    state.editing = profile ? profile.name : null;
    const form = $('profForm');
    form.elements.name.value = profile ? profile.name : '';
    form.elements.description.value = profile ? profile.description : '';
    $('profEditorTitle').textContent = profile ? `Edit profile ${profile.name}` : 'New profile';
    $('profVarRows').innerHTML = (profile && profile.vars.length ? profile.vars : [null]).map(varRow).join('');
    $('profImport').hidden = true;
    $('profImportText').value = '';
    $('profEditor').hidden = false;
    $('profEditor').scrollIntoView({ behavior: 'smooth', block: 'start' });
    form.elements.name.focus();
  }

  function closeEditor() {
    state.editing = null;
    $('profEditor').hidden = true;
  }

  function collectVars() {
    const vars = [];
    $('profVarRows').querySelectorAll('tr').forEach((row) => {
      const name = row.querySelector('[data-field="name"]').value.trim();
      const input = row.querySelector('[data-field="value"]');
      if (!name && !input.value) return;
      vars.push({ name, value: input.dataset.keep && input.value === '' ? null : input.value });
    });
    return vars;
  }

  function parseLines(text) {
    const out = [];
    text.split(/\r?\n/).forEach((raw) => {
      const line = raw.trim();
      if (!line || line.startsWith('#')) return;
      const match = /^(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$/.exec(line);
      if (!match) return;
      let value = match[2];
      if (value.length >= 2 && ((value[0] === '"' && value.endsWith('"')) || (value[0] === "'" && value.endsWith("'")))) {
        value = value.slice(1, -1);
      }
      out.push({ name: match[1], value });
    });
    return out;
  }

  function addVars(vars) {
    const body = $('profVarRows');
    vars.forEach((v) => {
      const existing = [...body.querySelectorAll('tr')].find((row) => row.querySelector('[data-field="name"]').value.trim() === v.name);
      if (existing) {
        const input = existing.querySelector('[data-field="value"]');
        input.value = v.value;
        delete input.dataset.keep;
        return;
      }
      // fill the empty first row instead of leaving it
      const blank = [...body.querySelectorAll('tr')].find(
        (row) => !row.querySelector('[data-field="name"]').value && !row.querySelector('[data-field="value"]').value,
      );
      if (blank) blank.remove();
      body.insertAdjacentHTML('beforeend', varRow({ name: v.name, value: v.value, secret: false }));
    });
  }

  $('profForm').addEventListener('submit', async (event) => {
    event.preventDefault();
    const form = event.currentTarget;
    const body = {
      original: state.editing,
      name: form.elements.name.value.trim(),
      description: form.elements.description.value.trim(),
      vars: collectVars(),
    };
    try {
      const saved = await post('/api/env-profiles/save', body);
      toast('Profile saved', `${saved.name}: ${saved.vars.length} variable${saved.vars.length === 1 ? '' : 's'}, used from the next task on`);
      state.revealed.clear();
      closeEditor();
      load();
    } catch (error) {
      toast('Not saved', String(error.message || error), 'error');
    }
  });

  $('profCancel').addEventListener('click', closeEditor);
  $('profNew').addEventListener('click', () => openEditor(null));
  $('profAddVar').addEventListener('click', () => {
    $('profVarRows').insertAdjacentHTML('beforeend', varRow(null));
    $('profVarRows').querySelector('tr:last-child input').focus();
  });
  $('profImportToggle').addEventListener('click', () => {
    $('profImport').hidden = !$('profImport').hidden;
    if (!$('profImport').hidden) $('profImportText').focus();
  });
  $('profImportApply').addEventListener('click', () => {
    const vars = parseLines($('profImportText').value);
    if (!vars.length) {
      toast('Nothing to add', 'Expected KEY=value lines', 'error');
      return;
    }
    addVars(vars);
    $('profImportText').value = '';
    $('profImport').hidden = true;
  });

  $('profAck').addEventListener('click', async () => {
    try {
      await post('/api/env-profiles/ack', {});
      load();
    } catch (error) {
      toast('Not dismissed', String(error.message || error), 'error');
    }
  });

  $('view-profiles').addEventListener('click', async (event) => {
    const button = event.target.closest('button');
    if (!button || !state.data) return;
    if (button.hasAttribute('data-prof-remove-var')) {
      button.closest('tr').remove();
      if (!$('profVarRows').querySelector('tr')) $('profVarRows').insertAdjacentHTML('beforeend', varRow(null));
      return;
    }
    const find = (name) => (state.data.profiles || []).find((p) => p.name === name);
    try {
      if (button.dataset.profEdit) {
        const profile = find(button.dataset.profEdit);
        if (profile) openEditor(profile);
      } else if (button.dataset.profDelete) {
        const name = button.dataset.profDelete;
        if (!window.confirm(`Delete env profile "${name}"? Tasks that name it will run without it (and warn).`)) return;
        await post('/api/env-profiles/delete', { name });
        toast('Profile deleted', name);
        if (state.editing === name) closeEditor();
        load();
      } else if (button.dataset.profReveal) {
        const k = key(button.dataset.profReveal, button.dataset.var);
        if (state.revealed.has(k)) state.revealed.delete(k);
        else {
          const result = await post('/api/env-profiles/reveal', { profile: button.dataset.profReveal, name: button.dataset.var });
          state.revealed.set(k, result.value);
        }
        renderProfiles();
      }
    } catch (error) {
      toast('Failed', String(error.message || error), 'error');
    }
  });

  registerView('profiles', {
    show() {
      load().then(schedule);
    },
    hide() {
      clearTimeout(state.timer);
    },
    refresh() {
      load();
    },
  });
})();
