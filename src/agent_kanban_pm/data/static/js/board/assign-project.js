    // --- Assignment ---
    window.openAssignModal = function(taskId) {
        document.getElementById('assign-task-id').value = taskId;
        var listEl = document.getElementById('assign-entity-list');
        listEl.innerHTML = '<p class="text-secondary">Loading roles...</p>';
        openModal('assign-modal');
        apiFetch('/ui/api/roles', {}, 'Failed to load roles').then(function(data) {
            listEl.replaceChildren();
            var rolesList = data.roles || [];
            if (!rolesList.length) {
                var empty = document.createElement('div');
                empty.className = 'empty-state text-center';
                empty.style.padding = '1.5rem 0';
                var msg = document.createElement('p');
                msg.className = 'text-secondary';
                msg.style.marginBottom = '0.75rem';
                msg.textContent = 'No roles configured.';
                var cfgBtn = document.createElement('button');
                cfgBtn.className = 'btn btn-sm btn-primary';
                cfgBtn.type = 'button';
                cfgBtn.textContent = 'Configure agents';
                cfgBtn.addEventListener('click', function() {
                    closeModal('assign-modal');
                    openTeamModal();
                });
                empty.append(msg, cfgBtn);
                listEl.append(empty);
                return;
            }
            rolesList.forEach(function(r) {
                var item = document.createElement('div');
                item.className = 'entity-item';
                var info = document.createElement('span');
                var strong = document.createElement('strong');
                strong.textContent = r.role || '';
                info.append(strong, document.createTextNode(' \u2192 ' + (r.display_name || '') + ' '));
                var cmdMeta = document.createElement('small');
                cmdMeta.className = 'text-secondary';
                var model = r.model ? ' \u00B7 ' + r.model : '';
                cmdMeta.textContent = '(' + (r.command || '') + model + ')';
                info.append(cmdMeta);
                if (!r.installed) {
                    var unavail = document.createElement('small');
                    unavail.className = 'text-danger';
                    unavail.style.cssText = 'display:block;font-size:0.75rem;margin-top:0.2rem;';
                    unavail.textContent = "CLI '" + (r.command || '') + "' not found on PATH";
                    info.append(unavail);
                }
                var assignBtn = document.createElement('button');
                assignBtn.className = 'btn btn-sm btn-primary';
                assignBtn.type = 'button';
                assignBtn.textContent = 'Assign';
                if (!r.installed) {
                    assignBtn.disabled = true;
                    assignBtn.title = "Cannot assign: CLI '" + (r.command || '') + "' is not installed on PATH";
                } else {
                    assignBtn.addEventListener('click', function() {
                        assignRoleToTask(taskId, r.role, assignBtn);
                    });
                }
                item.append(info, assignBtn);
                listEl.append(item);
            });
        }).catch(function() { listEl.innerHTML = '<p class="text-danger">Failed to load roles.</p>'; });
    };
    window.toggleSetupChecklist = function() {
        var grid = document.getElementById('setup-steps-grid');
        var icon = document.getElementById('checklist-toggle-icon');
        if (!grid) return;
        if (grid.style.display === 'none') {
            grid.style.display = 'grid';
            if (icon) icon.innerHTML = '&#9650;';
        } else {
            grid.style.display = 'none';
            if (icon) icon.innerHTML = '&#9660;';
        }
    };
    window.openWorkspaceFolderPicker = function() {
        editProject();
        openFolderPicker('project-form-path');
    };
    window.assignRoleToTask = function(taskId, roleName, btn, overrideReason) {
        btn.disabled = true; btn.textContent = '...';
        apiFetch('/ui/tasks/' + taskId + '/assign-role', {
            method: 'POST',
            headers: window.entityHeaders({ 'Content-Type': 'application/json' }),
            body: JSON.stringify({ role: roleName, override_reason: overrideReason || '' })
        }, 'Failed to assign role')
            .then(function() {
                showToast('Assigned to ' + roleName, 'success');
                closeModal('assign-modal');
                return refreshBoardFromServer();
            })
            .catch(function(err) {
                if (!overrideReason && err.message.toLowerCase().indexOf('override reason is required') !== -1) {
                    btn.disabled = false; btn.textContent = 'Assign';
                    return requestPolicyOverride({
                        parentModalId: 'assign-modal',
                        title: 'Start work anyway?',
                        actionLabel: 'Assign and start anyway',
                        blocker: err.message.replace(/\.? A human override reason is required to start work$/i, ''),
                        evidenceLabel: 'Starting this worker is blocked by:',
                        gates: []
                    }).then(function(decision) {
                        if (decision && decision.proceed) {
                            return window.assignRoleToTask(taskId, roleName, btn, decision.reason);
                        }
                    });
                }
                showToast('Error: ' + err.message, 'error');
                btn.disabled = false; btn.textContent = 'Assign';
            });
    };
    window.assignEntity = function(taskId, entityId, btn) {
        btn.disabled = true; btn.textContent = '...';
        apiFetch('/ui/tasks/' + taskId + '/assign', { method: 'POST', headers: window.entityHeaders({ 'Content-Type': 'application/json' }), body: JSON.stringify({ entity_id: entityId, action: 'assign' }) }, 'Failed to assign task')
            .then(function() { showToast('Assigned!', 'success'); closeModal('assign-modal'); return refreshBoardFromServer(); })
            .catch(function(err) { showToast('Error: ' + err.message, 'error'); btn.disabled = false; btn.textContent = 'Assign'; });
    };
    window.unassignEntity = function(taskId, entityId, badge) {
        apiFetch('/ui/tasks/' + taskId + '/assign', { method: 'POST', headers: window.entityHeaders({ 'Content-Type': 'application/json' }), body: JSON.stringify({ entity_id: entityId, action: 'unassign' }) }, 'Failed to unassign task')
            .then(function() { badge.remove(); showToast('Unassigned', 'success'); return refreshBoardFromServer(); })
            .catch(function(err) { showToast('Error: ' + err.message, 'error'); });
    };

    // --- Project ---
    window.editProject = function() { openModal('project-modal'); };
    window.clearProjectPathError = function() { setFolderPathError('project-form-path-error', ''); };
    window.submitProjectEdit = function() {
        var name = document.getElementById('project-form-name').value.trim();
        var desc = document.getElementById('project-form-desc').value.trim();
        var pathInput = document.getElementById('project-form-path');
        var path = pathInput.value.trim();
        if (!name) { showToast('Project name is required', 'error'); return; }
        var problem = folderPathProblem(path);
        if (problem) {
            setFolderPathError('project-form-path-error', problem);
            pathInput.focus();
            return;
        }
        clearProjectPathError();
        apiFetch('/ui/projects/' + PROJECT_ID + '/edit', { method: 'PATCH', headers: window.entityHeaders({ 'Content-Type': 'application/json' }), body: JSON.stringify({ name: name, description: desc, path: path }) }, 'Failed to update project')
            .then(function() { location.reload(); })
            .catch(function(err) {
                if (isFolderPathError(err.message)) {
                    setFolderPathError('project-form-path-error', err.message);
                    pathInput.focus();
                } else {
                    showToast('Error: ' + err.message, 'error');
                }
            });
    };
    window.openStagePolicyModal = function() {
        openModal('stage-policy-modal');
        loadStagePolicies();
    };
    function loadStagePolicies() {
        var list = document.getElementById('stage-policy-list');
        list.innerHTML = '<p class="text-secondary">Loading policies...</p>';
        apiFetch('/agents/projects/' + PROJECT_ID + '/stage-policies', {headers: window.entityHeaders()}, 'Failed to load stage policies')
            .then(function(policies) {
                if (!policies.length) { list.innerHTML = '<p class="text-secondary">No policies yet. Click "Seed Defaults" to create standard policies for this project.</p>'; return; }
                var html = policies.map(function(p) {
                    var roles = (p.on_enter_roles || []).join(', ') || 'none';
                    var outputs = (p.required_outputs || []).join(', ') || 'none';
                    var reviewMode = p.review_mode || 'none';
                    var parallel = p.allow_parallel ? 'Yes' : 'No';
                    var needsMove = p.requires_orchestrator_move ? 'Yes' : 'No';
                    return '<div class="entity-item" style="padding:0.75rem;border-bottom:1px solid var(--border-color);">' +
                        '<div style="display:grid;grid-template-columns:1fr 1fr;gap:0.5rem;">' +
                        '<div><strong>' + escapeHtml(p.stage_key) + '</strong></div>' +
                        '<div><small class="text-secondary">Review: ' + escapeHtml(reviewMode) + '</small></div>' +
                        '<div><small>Roles: ' + escapeHtml(roles) + '</small></div>' +
                        '<div><small>Outputs: ' + escapeHtml(outputs) + '</small></div>' +
                        '<div><small>Parallel: ' + escapeHtml(parallel) + '</small></div>' +
                        '<div><small>Orchestrator move: ' + escapeHtml(needsMove) + '</small></div>' +
                        '</div></div>';
                }).join('');
                list.innerHTML = html;
            })
            .catch(function(err) { list.innerHTML = '<p class="text-danger">' + escapeHtml(err.message) + '</p>'; });
    }
    window.seedDefaultPolicies = function() {
        apiFetch('/agents/projects/' + PROJECT_ID + '/stage-policies/defaults', {method: 'POST', headers: window.entityHeaders({'Content-Type': 'application/json'})}, 'Failed to seed policies')
            .then(function() { showToast('Default stage policies seeded', 'success'); loadStagePolicies(); })
            .catch(function(err) { showToast('Failed to seed policies: ' + err.message, 'error'); });
    };
    window.openTeamModal = function() {
        openModal('team-modal');
        document.getElementById('team-list').innerHTML = '<p class="text-secondary">Loading roles...</p>';
        apiFetch('/ui/api/roles', {}, 'Failed to load roles').then(function(data) { renderRoleCliPanel(data); }).catch(function(err) { document.getElementById('team-list').innerHTML = '<p class="text-danger">' + escapeHtml(err.message) + '</p>'; });
    };
    // --- Approval Queue ---
    var allPendingApprovals = [];
    var currentApprovalId = null;
    var approvalRequestSerial = 0;
    var approvalQueueReady = false;
    var reviewNextApproval = false;
    var resolvingApprovals = new Set();
    var approvalDrafts = new Map();

    function presentNextApproval() {
        if (!reviewNextApproval || currentApprovalId || !allPendingApprovals.length) return;
        if (document.querySelector('.modal-overlay[aria-hidden="false"]')) return;
        reviewNextApproval = false;
        openApprovalPopup(allPendingApprovals[0].id);
    }
    async function fetchAgentApprovals() {
        var serial = ++approvalRequestSerial;
        try {
            var response = await fetch('/agents/approvals?project_id=' + PROJECT_ID + '&all_pending=true', { headers: window.entityHeaders() });
            if (!response.ok) throw new Error('Approval queue unavailable');
            var pending = await response.json();
            if (serial !== approvalRequestSerial) return;
            var previous = new Set(allPendingApprovals.map(function(a) { return a.id; }));
            var ids = new Set(pending.map(function(a) { return a.id; }));
            if (approvalQueueReady) {
                pending.forEach(function(a) {
                    if (previous.has(a.id)) return;
                    reviewNextApproval = true;
                    showToast('Approval needed: ' + a.title, 'warning');
                    sendOSNotification('Approval Requested', a.title, a.task_id);
                });
            }
            approvalQueueReady = true;
            if (currentApprovalId && !ids.has(currentApprovalId)) {
                closeApprovalPopup();
                reviewNextApproval = true;
            }
            if (!pending.length) reviewNextApproval = false;
            approvalDrafts.forEach(function(_, id) { if (!ids.has(id)) approvalDrafts.delete(id); });
            updateApprovalsBadge(pending.length);
            allPendingApprovals = pending;
            updateHeaderBell(pending);
            presentNextApproval();

            // Update per-task approval indicators
            document.querySelectorAll('.kanban-task-revamp').forEach(function(card) {
                updateCardApprovalIndicator(parseInt(card.dataset.taskId), 0);
            });
            var taskApprovalCounts = {};
            pending.forEach(function(a) { if (a.task_id) taskApprovalCounts[a.task_id] = (taskApprovalCounts[a.task_id] || 0) + 1; });
            Object.keys(taskApprovalCounts).forEach(function(tid) { updateCardApprovalIndicator(parseInt(tid), taskApprovalCounts[tid]); });
        } catch(e) { console.error('fetchAgentApprovals', e); }
    }
    function updateApprovalsBadge(count) {
        var badge = document.getElementById('approvals-badge');
        if (!badge) return;
        if (count > 0) { badge.textContent = count; badge.style.display = ''; } else { badge.style.display = 'none'; }
    }
    function updateHeaderBell(pending) {
        var countEl = document.getElementById('header-bell-count');
        var listEl = document.getElementById('bell-dropdown-list');
        if (countEl) {
            if (pending.length > 0) { countEl.textContent = pending.length; countEl.style.display = ''; }
            else { countEl.style.display = 'none'; }
        }
        if (listEl) {
            if (!pending.length) { listEl.innerHTML = '<p class="text-secondary" style="font-size:0.8rem;">No pending approvals.</p>'; }
            else {
                listEl.innerHTML = pending.map(function(a) {
                    return '<div class="insight-item" style="cursor:pointer;border-left:3px solid #fbbf24;" onclick="openApprovalPopup(' + a.id + ')"><div style="display:flex;justify-content:space-between;align-items:center;"><span class="insight-title">' + escapeHtml(a.title || a.approval_type) + '</span><span style="background:#fbbf24;color:#111;padding:0.1rem 0.5rem;border-radius:1rem;font-size:0.7rem;font-weight:700;">pending</span></div><div class="insight-meta">' + escapeHtml(a.approval_type) + ' \u00B7 ' + (a.task_id ? 'Task #' + a.task_id + ' \u00B7 ' : '') + timeAgo(a.requested_at) + '</div></div>';
                }).join('');
            }
        }
    }
    function renderApprovalList(elementId, approvals, withControls, emptyText) {
        var el = document.getElementById(elementId);
        if (!el) return;
        if (!approvals.length) { el.innerHTML = '<p class="text-secondary" style="font-size:0.8rem;">' + emptyText + '</p>'; return; }
        el.innerHTML = approvals.map(function(a) { return renderApprovalItem(a, withControls); }).join('');
    }
    async function resolveApproval(approvalId, decision) {
        if (resolvingApprovals.has(approvalId)) return;
        resolvingApprovals.add(approvalId);
        var fromPopup = currentApprovalId === approvalId;
        var note = (document.getElementById(fromPopup ? 'approval-popup-note' : 'approval-note-' + approvalId) || {}).value || '';
        if (fromPopup) setApprovalBusy(true);
        var resolvedApproval = allPendingApprovals.find(function(a) { return String(a.id) === String(approvalId); });
        try {
            await apiFetch('/agents/approvals/' + approvalId + '/resolve', {
                method: 'PATCH',
                headers: window.entityHeaders({ 'Content-Type': 'application/json' }),
                body: JSON.stringify({ decision: decision, response_message: note || null })
            }, 'Failed to resolve approval');
            showToast('Approval ' + decision, 'success');
            if (currentApprovalId === approvalId) {
                closeApprovalPopup();
                reviewNextApproval = true;
            }
            approvalDrafts.delete(approvalId);
            await fetchAgentApprovals();
            if (activeTaskId && (!resolvedApproval || !resolvedApproval.task_id || Number(resolvedApproval.task_id) === Number(activeTaskId))) {
                fetchTaskApprovals(activeTaskId);
            }
        } catch(e) {
            showToast('Error: ' + e.message, 'error');
            await fetchAgentApprovals();
        } finally {
            resolvingApprovals.delete(approvalId);
            if (currentApprovalId === approvalId) setApprovalBusy(false);
        }
    }

    // --- Open workspace ---
    async function openWorkspace(path) {
        if (!path) { showToast('No workspace folder set for this project', 'warning'); return; }
        try {
            var res = await fetch('/ui/api/open-workspace', { method: 'POST', headers: window.entityHeaders({'Content-Type': 'application/json'}), body: JSON.stringify({path: path}) });
            var data = await res.json().catch(function() { return {}; });
            if (res.ok) showToast('Opened ' + (data.path || path), 'success');
            else showToast('Could not open: ' + (data.detail || res.statusText), 'error');
        } catch(e) { showToast('Open failed: ' + e.message, 'error'); }
    }
    async function syncGithub() {
        showToast('Syncing GitHub contributions...', 'info');
        try {
            var resp = await fetch('/agents/projects/' + PROJECT_ID + '/contributions/sync/github', { method: 'POST', headers: window.entityHeaders({'Content-Type': 'application/json'}) });
            var data = await resp.json();
            if (resp.ok) { showToast('Synced ' + (data.created || 0) + ' new items (' + (data.seen || 0) + ' total)', 'success'); }
            else showToast('Sync failed: ' + (data.detail || 'Unknown error'), 'error');
        } catch(err) { showToast('Sync error: ' + err.message, 'error'); }
    }
