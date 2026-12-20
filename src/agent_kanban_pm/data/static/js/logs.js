(() => {
    const byId = id => document.getElementById('log-' + id);
    const form = byId('filters'), feed = byId('feed'), live = byId('live');
    let params = new URLSearchParams(), offset = 0, stream, generation = 0, watching = true;
    const text = (tag, value, css) => {
        const el = document.createElement(tag);
        el.textContent = value;
        if (css) el.className = css;
        return el;
    };
    function status(value, state) {
        byId('status').textContent = value;
        byId('status').dataset.state = state;
    }
    function entry(item) {
        const row = document.createElement('details');
        row.dataset.key = [item.source, item.id, item.kind].join(':');
        const summary = document.createElement('summary');
        const time = text('time', item.time ? new Date(item.time).toLocaleString(undefined, {
            month:'short', day:'numeric', hour:'2-digit', minute:'2-digit', second:'2-digit', hour12:false
        }) : 'Undated');
        if (item.time) time.dateTime = item.time;
        const level = text('span', item.severity, 'log-level');
        level.dataset.level = item.severity;
        summary.append(time, level, text('span', item.source, 'log-source'),
            text('span', [item.agent, item.kind, item.message].filter(Boolean).join(' · '), 'log-preview'));
        const info = [item.time && new Date(item.time).toLocaleString(), item.project, item.agent, item.kind,
            item.task_id && 'Task #' + item.task_id, item.session_id && 'Session #' + item.session_id];
        const observed = item.observed_models.length ? item.observed_models : [item.resolved_model].filter(Boolean);
        if (observed.length) info.push('Observed ' + observed.join(', '));
        if (item.requested_model) info.push('Requested ' + item.requested_model);
        const body = text('div', '', 'log-body');
        body.append(text('div', info.filter(Boolean).join(' · '), 'log-muted'), text('pre', item.message));
        if (item.session_id) {
            const button = text('button', 'Show session #' + item.session_id, 'btn btn-secondary btn-sm');
            button.onclick = () => {
                form.reset();
                form.elements.session_id.value = item.session_id;
                form.scrollIntoView({block:'start'});
            };
            body.append(button);
        }
        row.append(summary, body);
        return row;
    }
    function show(data) {
        const open = new Set([...feed.querySelectorAll('details[open]')].map(row => row.dataset.key));
        const focus = document.activeElement.closest('details')?.dataset.key;
        const rows = data.items.map(entry);
        for (const row of rows) row.open = open.has(row.dataset.key);
        feed.replaceChildren(...rows);
        if (!rows.length) feed.append(text('p', 'No events match these filters.', 'log-muted'));
        rows.find(row => row.dataset.key === focus)?.querySelector('summary').focus({preventScroll:true});
        byId('newer').disabled = !offset;
        byId('older').disabled = !data.more;
        byId('range').textContent = rows.length ? 'Events ' + (offset+1) + '–' + (offset+rows.length) : '';
        const period = days => days ? days + ' days' : 'keep indefinitely';
        byId('retention').textContent = 'Server & activity logs · ' + period(data.retention.logs) +
            '   /   Transcripts · ' + period(data.retention.transcripts);
        status(watching ? 'Live · latest events' : 'Paused', watching ? 'live' : 'paused');
    }
    async function files() {
        if (!byId('archives').open) return;
        const session = params.get('session_id');
        const box = byId('files');
        box.textContent = 'Loading…';
        try {
            const result = await apiFetch('/logs/transcripts' + (session ? '?session_id=' + session : ''));
            if (session !== params.get('session_id')) return;
            box.replaceChildren();
            for (const file of result) {
                const name = file.name.replace(/-[0-9a-f]{32}\.txt\.gz$/, '');
                const link = text('a', name + ' · ' + new Date(file.updated).toLocaleString() +
                    ' · ' + Math.ceil(file.size/1024) + ' KB · Download .gz');
                link.href = '/logs/transcripts/' + encodeURIComponent(file.name);
                link.download = file.name;
                box.append(link);
            }
            if (!result.length) box.textContent = 'No transcripts available yet.';
        } catch (e) { box.textContent = e.message; }
    }
    function load() {
        const gen = ++generation;
        stream?.close();
        live.textContent = watching ? 'Pause live updates' : 'Resume live updates';
        byId('export').href = '/logs/export?' + params;
        status('Loading…', 'loading');
        if (watching) {
            stream = new EventSource('/logs/stream?' + params);
            stream.onmessage = e => { if (gen === generation) show(JSON.parse(e.data)); };
            stream.onerror = () => { if (gen === generation) status('Live feed disconnected · retrying', 'error'); };
        } else {
            apiFetch('/logs?' + params + '&offset=' + offset).then(data => {
                if (gen === generation) show(data);
            }).catch(e => { if (gen === generation) status(e.message, 'error'); });
        }
    }
    function apply() {
        params = new URLSearchParams();
        for (const [key, value] of new FormData(form)) {
            if (value) params.set(key, ['since','until'].includes(key) ? new Date(value).toISOString() : value);
        }
        offset = 0;
        load();
        files();
    }
    form.onsubmit = e => { e.preventDefault(); apply(); };
    form.onreset = () => setTimeout(apply, 0);
    live.onclick = () => {
        watching = !watching;
        if (watching) { offset = 0; load(); }
        else { stream?.close(); generation++; status('Paused', 'paused'); live.textContent = 'Resume live updates'; }
    };
    for (const [key,delta] of [['older',75],['newer',-75]]) {
        byId(key).onclick = () => {
            watching = false;
            offset = Math.max(0,offset + delta);
            load();
            feed.scrollIntoView({block:'start'});
        };
    }
    byId('archives').ontoggle = files;
    window.addEventListener('pagehide', () => stream?.close());
    window.addEventListener('pageshow', e => { if (e.persisted) load(); });
    apiFetch('/logs/options').then(options => {
        for (const [key, rows] of Object.entries(options))
            for (const [id,name] of rows) form.elements[key].add(new Option(name,id));
    }).catch(e => status(e.message,'error'));
    load();
})();
