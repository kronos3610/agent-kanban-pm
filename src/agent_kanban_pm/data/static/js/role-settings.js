/* Role settings: the worker leads, the other roles live under "Advanced", and one
   Save writes every changed row. Rows own their draft state, so saving (or failing
   to save) one role never resets another. */
(function () {
    'use strict';
    const WORKER = 'worker';
    const WORKER_HELP = 'The agent that does your tasks.';
    const ROLE_HELP = {
        orchestrator: 'Optional. Plans work and routes cards to the other agents on its own.',
        ui: 'Optional. A label for front-end and design work.',
        architecture: 'Optional. A label for design decisions and technical planning.',
        test: 'Optional. A label for writing and running tests.',
        diff_review: 'Optional. A label for reviewing the changes an agent made.',
        git_pr: 'Optional. A label for committing, pushing and opening pull requests.'
    };
    const GENERIC_HELP = 'Optional label for routing work.';

    function element(tag, text, className) {
        const node = document.createElement(tag);
        if (text) node.textContent = text;
        if (className) node.className = className;
        return node;
    }
    function field(row, title, control, id) {
        const label = element('label', title, 'role-field');
        control.id = id;
        control.className = 'form-input';
        label.htmlFor = id;
        label.append(control);
        row.append(label);
        return control;
    }
    function choices(select, options, value) {
        select.replaceChildren();
        options.forEach(([key, label]) => select.add(new Option(label, key)));
        select.value = value;
    }

    /* One role: Agent, Model, Approvals (+ Session mode). Returns the row node and
       the few operations the panel needs. */
    function buildRow(name, data, assigned) {
        const primary = name === WORKER;
        const current = assigned.get(name);
        const candidates = new Map((data.candidates || [])
            .filter(candidate => candidate.installed).map(candidate => [candidate.agent, candidate]));
        if (current && !candidates.has(current.agent)) candidates.set(current.agent, current);

        const row = element('div', '', 'role-settings-row' + (primary ? ' role-settings-primary' : ''));
        row.dataset.role = name;
        const head = element('div', '', 'role-row-head');
        const unsaved = element('span', 'Unsaved', 'role-unsaved');
        unsaved.hidden = true;
        head.append(element('strong', name), unsaved,
            element('p', primary ? WORKER_HELP : (ROLE_HELP[name] || GENERIC_HELP), 'role-help'));
        row.append(head);

        const agent = field(row, 'Agent', element('select'), 'role-agent-' + name);
        const options = [...candidates.values()].map(c =>
            [c.agent, c.display_name + (c.installed ? '' : ' (unavailable)')]);
        // A saved assignment cannot be cleared from here, so only offer "none" before one exists.
        if (!current) options.unshift(['', primary ? 'Choose an agent' : 'Not set']);
        choices(agent, options, current?.agent || '');

        const modelSlot = element('div');
        row.append(modelSlot);
        let model;
        function updateModels(value) {
            modelSlot.replaceChildren();
            const candidate = candidates.get(agent.value);
            const models = candidate?.models || [];
            model = field(modelSlot, 'Model', element(models.length ? 'select' : 'input'), 'role-model-' + name);
            if (models.length) {
                const defaultLabel = candidate.default_model ? 'CLI default (' + candidate.default_model + ')' : 'CLI default';
                const modelOptions = models.map(id => [id, id === 'default' || id === candidate.agent + '-default' ? defaultLabel : id]);
                if (value && !models.includes(value)) modelOptions.unshift([value, value + ' (currently unavailable)']);
                choices(model, modelOptions, value || models[0]);
            } else {
                model.placeholder = 'CLI default';
                model.value = value || '';
            }
        }

        const autonomy = field(row, 'Approvals', element('select'), 'role-autonomy-' + name);
        choices(autonomy, [['supervised', 'Ask for approval'], ['auto', 'Automatic — bypass approval prompts']],
            current?.autonomy || 'supervised');

        // The worker keeps its main area to three controls; session mode tucks away until it is non-default.
        let modeHost = row;
        if (primary) {
            modeHost = element('details', '', 'role-row-more');
            modeHost.open = Boolean(current?.mode && current.mode !== 'headless');
            modeHost.append(element('summary', 'Session mode'));
            row.append(modeHost);
        }
        const mode = field(modeHost, 'Session mode', element('select'), 'role-mode-' + name);
        const modes = [...new Set(['headless', 'interactive', current?.mode].filter(Boolean))];
        choices(mode, modes.map(value => [value, value]), current?.mode || 'headless');

        function read() {
            return {agent: agent.value, model: model.value || '', mode: mode.value, autonomy: autonomy.value};
        }
        updateModels(current?.model);
        let saved = read();
        const api = {
            name,
            node: row,
            candidate: () => candidates.get(agent.value),
            // Nothing to save until an agent is chosen; every other control only counts once it differs.
            dirty() {
                const now = read();
                return Boolean(now.agent) && Object.keys(now).some(key => now[key] !== saved[key]);
            },
            // A dirty row can only be written if its CLI is installed on this machine.
            blocked() {
                return api.dirty() && !candidates.get(agent.value)?.installed;
            },
            describe() {
                return agent.selectedOptions[0]?.textContent || agent.value;
            },
            mark() {
                const changed = api.dirty();
                row.classList.toggle('role-settings-changed', changed);
                unsaved.hidden = !changed;
            },
            async save() {
                const candidate = candidates.get(agent.value);
                const now = read();
                await window.apiFetch('/ui/api/roles/assign', {
                    method: 'POST',
                    headers: window.entityHeaders({'Content-Type': 'application/json'}),
                    body: JSON.stringify({role: name, agent: now.agent, command: candidate.command,
                        model: now.model || null, mode: now.mode, autonomy: now.autonomy})
                }, 'Failed to save role');
                saved = now;
                api.mark();
            },
            setDisabled(disabled) {
                row.querySelectorAll('input, select').forEach(control => { control.disabled = disabled; });
            }
        };
        agent.addEventListener('change', () => {
            updateModels(agent.value === saved.agent ? saved.model : null);
        });
        row.addEventListener('catalog-change', event => {
            const changed = event.detail;
            if (!changed.installed) return;
            candidates.set(changed.agent, changed);
            if (agent.value === changed.agent) updateModels(model.value);
        });
        return api;
    }

    /* Strict workflow is a server-wide switch, applied as soon as it is toggled. */
    function buildWorkflowSection() {
        const section = element('div', '', 'role-workflow');
        const label = element('label', '', 'role-workflow-toggle');
        const box = document.createElement('input');
        box.type = 'checkbox';
        box.id = 'workflow-strict';
        box.disabled = true;
        label.append(box, element('strong', 'Strict workflow'));
        const help = element('p', 'Off by default. When on, cards must pass stage gates (plan, test plan, diff review) ' +
            'and moving past a gate asks for an override reason.', 'role-help');
        help.id = 'workflow-strict-help';
        box.setAttribute('aria-describedby', help.id);
        const status = element('p', '', 'role-workflow-status');
        status.id = 'workflow-strict-status';
        status.setAttribute('aria-live', 'polite');
        section.append(label, help, status);

        function show(state) {
            box.checked = Boolean(state.strict);
            box.disabled = Boolean(state.forced_by_env);
            status.textContent = state.forced_by_env
                ? 'Set by the KANBAN_STRICT_WORKFLOW environment variable (' + (state.strict ? 'on' : 'off') +
                  '). Change it there.'
                : '';
        }
        function load() {
            return window.apiFetch('/ui/api/workflow', {}, 'Could not load the workflow setting').then(show)
                .catch(error => { status.textContent = error.message; });
        }
        box.addEventListener('change', async () => {
            const wanted = box.checked;
            box.disabled = true;
            status.textContent = 'Saving…';
            try {
                const state = await window.apiFetch('/ui/api/workflow', {
                    method: 'POST',
                    headers: window.entityHeaders({'Content-Type': 'application/json'}),
                    body: JSON.stringify({strict: wanted})
                }, 'Could not change the workflow setting');
                show(state);
                status.textContent = state.strict ? 'Strict workflow is on.' : 'Strict workflow is off.';
            } catch (error) {
                box.checked = !wanted;
                await load();
                status.textContent = error.message;  // e.g. forced by the server environment
            }
        });
        load();
        return section;
    }

    window.renderRoleCliPanel = function (data) {
        const list = document.getElementById('team-list');
        list.replaceChildren();
        const assigned = new Map((data.roles || []).map(role => [role.role, role]));
        const names = data.role_names || [...assigned.keys()];
        const rows = [WORKER, ...names.filter(name => name !== WORKER)].map(name => buildRow(name, data, assigned));

        const form = element('form', '', 'role-settings-panel');
        form.noValidate = true;
        form.append(rows[0].node);
        if (!(data.candidates || []).some(candidate => candidate.installed)) {
            form.append(element('p', 'No supported agent CLI was found on this machine. Install one, then reopen this dialog.',
                'role-empty text-warning'));
        }

        const advanced = element('details', '', 'role-settings-advanced');
        advanced.append(element('summary', 'Advanced: more roles'));
        advanced.append(element('p', 'These roles are optional labels for routing work. Leaving them empty is fine; ' +
            'the worker handles everything on its own.', 'role-help role-advanced-intro'));
        rows.slice(1).forEach(row => advanced.append(row.node));
        advanced.append(buildWorkflowSection());
        form.append(advanced);

        const actions = element('div', '', 'role-settings-actions');
        const button = element('button', 'Save changes', 'btn btn-primary');
        button.type = 'submit';
        const feedback = element('p', '', 'role-feedback');
        feedback.setAttribute('role', 'status');
        actions.append(button, feedback);
        form.append(actions);

        let busy = false;
        function refresh() {
            rows.forEach(row => row.mark());
            button.disabled = busy || !rows.some(row => row.dirty()) || rows.some(row => row.blocked());
        }
        // Edits invalidate the last result; an uninstalled CLI explains why Save is off.
        function onEdit() {
            const blocked = rows.find(row => row.blocked());
            feedback.textContent = blocked ? blocked.name + ': ' + blocked.describe() + ' is not installed.' : '';
            refresh();
        }
        function onFormEdit(event) {
            if (!event.target.closest('.role-workflow')) onEdit();
        }
        form.addEventListener('input', onFormEdit);
        form.addEventListener('change', onFormEdit);
        // A model catalog edit can swap a row's model list underneath it.
        rows.forEach(row => row.node.addEventListener('catalog-change', refresh));

        form.addEventListener('submit', async event => {
            event.preventDefault();
            const pending = rows.filter(row => row.dirty());
            if (busy || !pending.length || pending.some(row => row.blocked())) return;
            busy = true;
            rows.forEach(row => row.setDisabled(true));
            feedback.textContent = 'Saving…';
            refresh();
            const done = [];
            const failed = [];
            for (const row of pending) {
                try {
                    await row.save();
                    done.push(row.name);
                } catch (error) {
                    failed.push(row.name + ': ' + error.message);
                }
            }
            busy = false;
            rows.forEach(row => row.setDisabled(false));
            feedback.textContent = failed.length
                ? (done.length ? 'Saved ' + done.join(', ') + '. ' : '') + 'Could not save ' + failed.join('; ')
                : 'Saved';
            refresh();
            if (done.length) {
                if (typeof window.refreshBoardFromServer === 'function') window.refreshBoardFromServer();
                if (typeof window.onRoleSettingsSaved === 'function') window.onRoleSettingsSaved();
            }
        });

        refresh();
        list.append(form);
    };
})();
