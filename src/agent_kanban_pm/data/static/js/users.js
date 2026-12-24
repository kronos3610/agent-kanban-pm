var roleEditorLoaded = false;
    var roleEditorDirty = false;
    var roleQuery = new URLSearchParams(window.location.search);
    var requestedRole = roleQuery.get('focus') || '';
    var roleReturnUrl = roleQuery.get('return') || '';
    var returnLink = document.getElementById('role-return-link');
    if (returnLink && roleReturnUrl.indexOf('/ui/projects/') === 0) {
        returnLink.href = roleReturnUrl;
        returnLink.hidden = false;
    }

    function focusRequestedRole() {
        if (!requestedRole) return;
        var row = document.querySelector('.role-settings-row[data-role="' +
            CSS.escape(requestedRole) + '"]');
        if (!row) return;
        // Optional roles sit in the collapsed "Advanced" section: open it before focusing.
        var hidden = row.closest('details');
        if (hidden) hidden.open = true;
        row.classList.add('role-settings-focus');
        row.scrollIntoView({block: 'center'});
        var select = row.querySelector('select');
        if (select) select.focus();
    }
    window.onRoleSettingsSaved = function() { roleEditorDirty = true; };

    function toggleRoleEditor() {
        var container = document.getElementById('role-editor-container');
        var btnText = document.getElementById('role-editor-btn-text');
        if (!container) return;

        if (container.style.display === 'none') {
            container.style.display = 'block';
            if (btnText) btnText.textContent = 'Hide editor';
            if (!roleEditorLoaded) {
                roleEditorLoaded = true;
                apiFetch('/ui/api/roles', {}, 'Failed to load roles').then(function(data) {
                    if (window.renderRoleCliPanel) {
                        window.renderRoleCliPanel(data);
                        focusRequestedRole();
                    }
                }).catch(function(err) {
                    roleEditorLoaded = false;
                    var list = document.getElementById('team-list');
                    if (list) {
                        list.replaceChildren();
                        var error = document.createElement('p');
                        error.className = 'text-danger';
                        error.textContent = 'Failed to load roles: ' + err.message;
                        list.append(error);
                    }
                });
            }
        } else {
            if (roleEditorDirty) {
                window.location.reload();
                return;
            }
            container.style.display = 'none';
            if (btnText) btnText.textContent = 'Configure roles';
        }
    }

    document.addEventListener('DOMContentLoaded', function() {
        if (requestedRole) toggleRoleEditor();
    });

(function () {
    const panel = document.getElementById('model-catalog');
    const form = document.getElementById('model-catalog-form');
    const cli = document.getElementById('catalog-cli');
    const flag = document.getElementById('catalog-flag');
    const custom = document.getElementById('catalog-custom');
    const feedback = document.getElementById('catalog-feedback');
    const refresh = document.getElementById('catalog-refresh');
    const save = form.querySelector('[type="submit"]');
    const entries = new Map();
    let busy = false;
    function render() {
        const entry = entries.get(cli.value);
        if (!entry) return;
        if (entry.model_flag && !Array.from(flag.options).some(o => o.value === entry.model_flag)) {
            flag.add(new Option(entry.model_flag, entry.model_flag));
        }
        flag.value = entry.model_flag || '';
        flag.disabled = Boolean(entry.native_flag);
        document.getElementById('catalog-help').textContent = entry.native_flag
            ? 'The CLI or adapter supplies this flag. Clearing custom IDs keeps discovered models.'
            : 'Choose a flag only if this CLI supports it. Leave it blank to use the CLI default.';
        custom.value = entry.custom_models.join('\n');
        document.getElementById('catalog-summary').textContent = 'Available models (' + entry.available_models.length + ')';
        document.getElementById('catalog-options').replaceChildren(...entry.available_models.map(name => {
            const item = document.createElement('li');
            item.textContent = name;
            return item;
        }));
        feedback.textContent = '';
    }
    function notify(entry) {
        document.querySelectorAll('.role-settings-row').forEach(row =>
            row.dispatchEvent(new CustomEvent('catalog-change', {detail: entry})));
    }
    async function request(write) {
        if (busy) return;
        busy = true;
        const current = cli.value;
        const data = {custom_models: custom.value.split(/\r?\n/).map(s => s.trim()).filter(Boolean),
            model_flag: flag.disabled ? null : flag.value || null};
        const wasDisabled = flag.disabled;
        cli.disabled = custom.disabled = save.disabled = refresh.disabled = flag.disabled = true;
        feedback.textContent = write ? 'Saving…' : 'Loading models…';
        try {
            if (write) {
                const entry = await apiFetch('/clis/' + encodeURIComponent(current) + '/models', {
                    method: 'PUT', headers: {'Content-Type':'application/json', 'X-Entity-ID': CURRENT_ENTITY_ID || ''},
                    body: JSON.stringify(data)
                }, 'Failed to save models');
                entries.set(entry.agent, entry);
                notify(entry);
                render();
                feedback.textContent = 'Saved. Choose a model in Configure roles.';
            } else {
                const rows = await apiFetch('/clis/models', {}, 'Failed to load models');
                entries.clear();
                cli.replaceChildren();
                for (const row of rows) {
                    entries.set(row.agent, row);
                    cli.add(new Option(row.display_name + (row.installed ? '' : ' (not installed)'), row.agent));
                    notify(row);
                }
                cli.value = entries.has(current) ? current : (rows.find(r => r.installed) || rows[0])?.agent || '';
                render();
                if (!rows.length) feedback.textContent = 'No tools configured.';
            }
        } catch (error) {
            flag.disabled = wasDisabled;
            feedback.textContent = error.message;
        } finally {
            busy = false;
            cli.disabled = custom.disabled = refresh.disabled = false;
            save.disabled = !entries.has(cli.value);
        }
    }
    panel.addEventListener('toggle', () => { if (panel.open && !entries.size) request(false); });
    refresh.addEventListener('click', () => request(false));
    cli.addEventListener('change', render);
    form.addEventListener('submit', event => { event.preventDefault(); request(true); });
})();
