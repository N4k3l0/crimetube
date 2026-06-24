/**
 * AI VIDEO FACTORY — Dashboard Controller
 * Cinematic production pipeline command center.
 */

const API = '';
let currentView = 'home';
let refreshTimer = null;
let _loaded = {}; // tracks which views have done their initial render
const ERROR_DISPLAY_TTL = 30_000; // hide errors after 30s (survives page refresh via localStorage)
const _ERROR_LS_KEY = 'avf_error_first_seen';

function _errorStore() {
    try { return JSON.parse(localStorage.getItem(_ERROR_LS_KEY) || '{}'); } catch { return {}; }
}
function _errorStoreSave(store) {
    try { localStorage.setItem(_ERROR_LS_KEY, JSON.stringify(store)); } catch {}
}

function errorVisible(shotId, type, errorText) {
    if (!errorText) return false;
    const key = `${shotId}:${type}:${errorText}`;
    const store = _errorStore();
    if (!store[key]) { store[key] = Date.now(); _errorStoreSave(store); }
    return (Date.now() - store[key]) < ERROR_DISPLAY_TTL;
}

// ─── API ─────────────────────────────────────────────────────────────────────

async function api(endpoint, method = 'GET') {
    const res = await fetch(`${API}${endpoint}`, {
        method,
        headers: { 'Content-Type': 'application/json' },
    });
    if (!res.ok) {
        const err = await res.json().catch(() => ({ detail: res.statusText }));
        throw new Error(err.detail || `API ${res.status}`);
    }
    return res.json();
}

// ─── Helpers ─────────────────────────────────────────────────────────────────

function tag(status) {
    if (!status) return '<span class="tag tag-idle">—</span>';
    return `<span class="tag tag-${status}">${status}</span>`;
}

function priTag(pri) {
    return `<span class="tag tag-${pri || 'normal'}">${pri || 'normal'}</span>`;
}

function esc(str) {
    if (!str) return '';
    return str.replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;');
}

function truncate(str, n) {
    if (!str) return '—';
    return str.length > n ? str.substring(0, n) + '...' : str;
}

function parseError(errorStr) {
    if (!errorStr) return '';
    const m = errorStr.match(/^\[([^\]]+)\]\s*(.*)/s);
    if (m) {
        return `${errorTypeBadge(m[1])} ${esc(m[2])}`;
    }
    return esc(errorStr);
}

// ─── Navigation ──────────────────────────────────────────────────────────────

function navigate(view, params = {}) {
    currentView = view;
    window._vp = params;
    stopRefresh();
    _loaded = {}; // reset so the new view gets its initial spinner

    document.querySelectorAll('.nav-item').forEach(n => {
        n.classList.toggle('active', n.dataset.view === view);
    });

    const el = document.getElementById('main-content');
    const header = document.getElementById('view-header');
    const actions = document.getElementById('view-actions');

    switch (view) {
        case 'home':
            setTitle('COMMAND CENTER');
            actions.innerHTML = '';
            renderHome(el);
            break;
        case 'jobs':
            setTitle('SHOT MANIFEST');
            actions.innerHTML = '';
            renderJobs(el);
            break;
        case 'detail':
            setTitle('SHOT DETAIL');
            actions.innerHTML = '';
            renderDetail(el, params.id);
            break;
        case 'logs':
            setTitle('SYSTEM LOGS');
            actions.innerHTML = '';
            renderLogs(el);
            break;
        case 'gallery':
            setTitle('ASSET GALLERY');
            actions.innerHTML = '';
            renderGallery(el);
            break;
        default:
            renderHome(el);
    }
}

function setTitle(t) {
    document.querySelector('.view-title').textContent = t;
}

function startRefresh(fn, ms = 6000) {
    stopRefresh();
    refreshTimer = setInterval(fn, ms);
}

function stopRefresh() {
    if (refreshTimer) { clearInterval(refreshTimer); refreshTimer = null; }
}

function updateSystemPulse(workers) {
    const dot = document.querySelector('.pulse-dot');
    const label = document.querySelector('.pulse-label');
    if (!dot || !label) return;

    const imgRunning = workers?.image?.thread_alive;
    const vidRunning = workers?.video?.thread_alive;

    if (imgRunning || vidRunning) {
        dot.classList.add('active');
        label.classList.add('active');
        const parts = [];
        if (imgRunning) parts.push('IMG');
        if (vidRunning) parts.push('VID');
        label.textContent = parts.join(' + ') + ' ACTIVE';
    } else {
        dot.classList.remove('active');
        label.classList.remove('active');
        label.textContent = 'SYSTEM IDLE';
    }
}

// ─── HOME ────────────────────────────────────────────────────────────────────

async function renderHome(el) {
    const isRefresh = _loaded.home;
    if (!isRefresh) {
        el.innerHTML = '<div class="loading-state"><div class="loader"></div><p>LOADING TELEMETRY...</p></div>';
    }

    try {
        const [stats, workers, logs, quota, quotaBreakdown] = await Promise.all([
            api('/api/stats'),
            api('/api/workers/status'),
            api('/api/logs?limit=20'),
            api('/api/veo/quota').catch(() => ({ available: null, used: null, total: null, error: 'fetch_failed' })),
            api('/api/quota/breakdown?project=current').catch(() => null),
        ]);

        updateSystemPulse(workers);

        const total = stats.total_shots;
        const imgDone = (stats.image_status.complete || 0) + (stats.image_status.approved || 0);
        const vidDone = (stats.video_status.complete || 0) + (stats.video_status.approved || 0);
        const imgPct = total ? Math.round((imgDone / total) * 100) : 0;
        const vidPct = total ? Math.round((vidDone / total) * 100) : 0;
        const clusterCount = Object.keys(stats.clusters || {}).length;
        const imgFailed = stats.image_status.failed || 0;
        const vidFailed = stats.video_status.failed || 0;

        const s1 = isRefresh ? '' : 'fade-in stagger-1';
        const s2 = isRefresh ? '' : 'fade-in stagger-2';
        const s3 = isRefresh ? '' : 'fade-in stagger-3';
        const s4 = isRefresh ? '' : 'fade-in stagger-4';

        const imgW = workers.image || {};
        const vidW = workers.video || {};
        const imgRunning = imgW.thread_alive;
        const vidRunning = vidW.thread_alive;

        el.innerHTML = `
            <div class="${s1}">
                <div class="stats-row">

                    <!-- TOTAL SHOTS + AUDIT -->
                    <div class="stat-block">
                        <div class="stat-label">TOTAL SHOTS</div>
                        <div class="stat-value">${total}</div>
                        <div class="stat-sub">
                            ${Object.entries(stats.priority || {}).map(([k, v]) =>
                                `${priTag(k)} <span style="font-size:11px;color:var(--text-dim)">${v}</span>`
                            ).join(' ')}
                        </div>
                        <div class="stat-divider"></div>
                        <div class="stat-section-label">AUDIT</div>
                        <div id="audit-panel" class="stat-audit">
                            ${auditPanel()}
                        </div>
                    </div>

                    <!-- IMAGES + IMAGE WORKER -->
                    <div class="stat-block accent-green">
                        <div class="stat-label">IMAGES</div>
                        <div class="stat-value">${imgDone} <span class="unit">/ ${total}</span></div>
                        <div class="progress-track">
                            <div class="progress-fill progress-amber" style="width:${imgPct}%"></div>
                        </div>
                        <div class="stat-sub">
                            ${tag('pending')} <span style="font-size:11px;color:var(--text-dim)">${stats.image_status.pending || 0}</span>
                            ${imgFailed ? tag('failed') + ' <span style="font-size:11px;color:var(--text-dim)">' + imgFailed + '</span>' : ''}
                        </div>
                        <div class="stat-divider"></div>
                        ${inlineWorker('image', imgW)}
                    </div>

                    <!-- VIDEOS + VIDEO WORKER -->
                    <div class="stat-block accent-teal">
                        <div class="stat-label">VIDEOS</div>
                        <div class="stat-value">${vidDone} <span class="unit">/ ${total}</span></div>
                        <div class="progress-track">
                            <div class="progress-fill progress-teal" style="width:${vidPct}%"></div>
                        </div>
                        <div class="stat-sub">
                            ${tag('blocked')} <span style="font-size:11px;color:var(--text-dim)">${stats.video_status.blocked || 0}</span>
                            ${tag('pending')} <span style="font-size:11px;color:var(--text-dim)">${stats.video_status.pending || 0}</span>
                        </div>
                        <div class="stat-divider"></div>
                        ${inlineWorker('video', vidW, quota)}
                    </div>

                    <!-- CLUSTERS -->
                    <div class="stat-block accent-blue">
                        <div class="stat-label">CLUSTERS</div>
                        <div class="stat-value">${clusterCount}</div>
                        <div class="stat-sub" style="display:flex;flex-wrap:wrap;gap:1px 8px;align-items:flex-start;max-height:170px;flex-direction:column">
                            ${Object.entries(stats.clusters || {}).map(([k, v]) =>
                                `<span style="font-size:10px;color:var(--text-ghost)">${k} <span style="color:var(--text-dim)">${v}</span></span>`
                            ).join('')}
                        </div>
                    </div>

                </div>
            </div>

            <div class="${s2}" style="margin-bottom:16px">
                <div class="stats-row">

                    <!-- QUOTA OVERVIEW -->
                    <div class="stat-block">
                        <div class="stat-label">CREDITS REMAINING</div>
                        <div class="stat-value">${quota.available != null ? quota.available : '—'} <span class="unit">/ ${quota.total || '—'}</span></div>
                        ${quota.total ? `<div class="progress-track"><div class="progress-fill progress-amber" style="width:${Math.round(((quota.total - (quota.available || 0)) / quota.total) * 100)}%"></div></div>` : ''}
                        <div class="stat-sub" style="font-size:10px;color:var(--text-dim)">
                            ${quota.error ? '<span style="color:var(--error)">quota fetch failed</span>' : `${quota.used || 0} used on provider`}
                        </div>
                    </div>

                    <!-- IMAGE CREDITS -->
                    <div class="stat-block accent-green">
                        <div class="stat-label">IMAGE CREDITS</div>
                        <div class="stat-value">${quotaBreakdown ? quotaBreakdown.image.successful : '—'}</div>
                        <div class="stat-sub" style="font-size:10px">
                            <span style="color:var(--text-dim)">successful</span>
                            ${quotaBreakdown && quotaBreakdown.image.failed ? `<br><span style="color:var(--error)">${quotaBreakdown.image.failed} failed</span> <span style="color:var(--text-ghost)">(wasted)</span>` : ''}
                            ${quotaBreakdown && quotaBreakdown.image.in_progress ? `<br><span style="color:var(--amber)">${quotaBreakdown.image.in_progress} in progress</span>` : ''}
                        </div>
                    </div>

                    <!-- VIDEO CREDITS -->
                    <div class="stat-block accent-teal">
                        <div class="stat-label">VIDEO CREDITS</div>
                        <div class="stat-value">${quotaBreakdown ? quotaBreakdown.video.successful : '—'}</div>
                        <div class="stat-sub" style="font-size:10px">
                            <span style="color:var(--text-dim)">successful</span>
                            ${quotaBreakdown && quotaBreakdown.video.failed ? `<br><span style="color:var(--error)">${quotaBreakdown.video.failed} failed</span> <span style="color:var(--text-ghost)">(wasted)</span>` : ''}
                            ${quotaBreakdown && quotaBreakdown.video.in_progress ? `<br><span style="color:var(--amber)">${quotaBreakdown.video.in_progress} in progress</span>` : ''}
                        </div>
                    </div>

                    <!-- WASTE -->
                    <div class="stat-block ${quotaBreakdown && quotaBreakdown.summary.waste_percentage > 30 ? 'accent-red' : ''}">
                        <div class="stat-label">WASTE RATE</div>
                        <div class="stat-value">${quotaBreakdown ? quotaBreakdown.summary.waste_percentage + '%' : '—'}</div>
                        <div class="stat-sub" style="font-size:10px">
                            ${quotaBreakdown ? `<span style="color:var(--error)">${quotaBreakdown.summary.wasted_on_errors}</span> <span style="color:var(--text-ghost)">credits wasted</span><br><span style="color:var(--text-dim)">${quotaBreakdown.summary.total_credits_used} total used</span>` : ''}
                        </div>
                    </div>

                </div>
            </div>

            <div class="${s2}">
                <div class="activity-card">
                    <div class="activity-header">
                        <span class="activity-label">RECENT ACTIVITY</span>
                        <button class="btn btn-ghost btn-sm" onclick="navigate('logs')">VIEW ALL</button>
                    </div>
                    <div class="activity-feed">
                        ${logs.logs.length === 0
                            ? '<div class="log-empty">NO ACTIVITY YET — START A WORKER TO BEGIN</div>'
                            : logs.logs.map(logRow).join('')}
                    </div>
                </div>
            </div>

            <div class="${s3}">
                <div class="section-label">ACTIONS</div>
                <div class="quick-actions">
                    <button class="btn" onclick="retryAllFailed()">RETRY FAILED</button>
                    <button class="btn" onclick="syncImport()">RE-IMPORT CSV</button>
                    <button class="btn" onclick="syncExport()">EXPORT CSV</button>
                </div>
            </div>
        `;

        document.querySelectorAll('[data-action]').forEach(b => b.addEventListener('click', handleWorkerBtn));
        _loaded.home = true;
        if (!refreshTimer) startRefresh(() => { if (currentView === 'home') renderHome(el); }, 7000);
    } catch (err) {
        if (!isRefresh) {
            el.innerHTML = `<div class="empty-state"><p>CONNECTION ERROR: ${esc(err.message)}</p><button class="btn btn-amber" onclick="navigate('home')" style="margin-top:16px">RETRY</button></div>`;
        }
    }
}

function formatStage(stage) {
    if (!stage) return '';
    return stage.replace(/_/g, ' ');
}

function elapsed(isoStr) {
    if (!isoStr) return '';
    const ms = Date.now() - new Date(isoStr).getTime();
    if (ms < 0) return '0s';
    const s = Math.floor(ms / 1000);
    if (s < 60) return `${s}s`;
    const m = Math.floor(s / 60);
    const rs = s % 60;
    return `${m}m ${rs}s`;
}

function errorTypeBadge(errorType) {
    if (!errorType) return '';
    const label = errorType.replace(/_/g, ' ');
    return `<span class="error-type-badge">${label}</span>`;
}

function inlineWorker(type, s, quota) {
    const d = s || {};
    const running = d.thread_alive;
    const label = type === 'image' ? 'IMAGE WORKER' : 'VIDEO WORKER';

    const stageHtml = (running && d.current_stage)
        ? `<div style="font-size:10px;color:var(--text-dim);margin-top:4px">${formatStage(d.current_stage)}${d.current_shot_id ? ` — <strong onclick="navigate('detail',{id:'${d.current_shot_id}'})" style="cursor:pointer;color:var(--text-main)">${d.current_shot_id}</strong>` : ''}</div>`
        : '';

    const errorHtml = d.last_error
        ? `<div style="font-size:10px;color:#e05;margin-top:4px;display:flex;align-items:flex-start;gap:4px">
               <span style="flex:1">${esc(d.last_error).substring(0, 100)}</span>
               <button onclick="clearWorkerError('${type}')" style="background:none;border:none;color:var(--text-dim);cursor:pointer;font-size:12px;padding:0;flex-shrink:0">✕</button>
           </div>`
        : '';

    const metaHtml = `
        <div style="display:flex;gap:12px;font-size:10px;color:var(--text-dim);margin-top:4px">
            <span>Done: <strong style="color:var(--text-main)">${d.completed_count || 0}</strong></span>
            ${d.failed_count ? `<span>Failed: <strong style="color:#e05">${d.failed_count}</strong></span>` : ''}
            ${running && d.active_threads > 0 ? `<span>Active: <strong style="color:var(--amber)">${d.active_threads}/${d.parallel_tabs || '?'}</strong></span>` : ''}
        </div>`;

    const quotaHtml = (type === 'video' && quota && quota.available !== null && !quota.error)
        ? `<div style="margin-top:6px">
               <div style="display:flex;justify-content:space-between;font-size:10px;color:var(--text-dim);margin-bottom:3px">
                   <span>VEO QUOTA</span>
                   <span style="color:${quota.available/quota.total > 0.4 ? 'var(--teal)' : quota.available/quota.total > 0.15 ? 'var(--amber)' : '#e05'}">${quota.available} / ${quota.total}</span>
               </div>
               <div class="progress-track" style="height:2px">
                   <div class="progress-fill" style="width:${quota.total ? Math.round(quota.available/quota.total*100) : 0}%;background:var(--teal)"></div>
               </div>
           </div>`
        : '';

    return `
        <div style="display:flex;align-items:center;justify-content:space-between">
            <span style="font-size:10px;font-weight:700;letter-spacing:.08em;color:var(--text-dim)">${label}</span>
            ${running
                ? `<button class="btn btn-danger btn-sm" data-action="stop" data-worker="${type}">STOP</button>`
                : `<button class="btn btn-amber btn-sm" data-action="start" data-worker="${type}">START</button>`
            }
        </div>
        ${metaHtml}
        ${stageHtml}
        ${errorHtml}
        ${quotaHtml}
    `;
}

function workerCard(type, s, quota) {
    const d = s || {};
    const running = d.thread_alive;
    const label = type === 'image' ? 'IMAGE WORKER' : 'VIDEO WORKER';

    const stageHtml = (running && d.current_stage) ? `
        <div class="worker-stage-row">
            <span class="worker-stage-dot"></span>
            <span class="worker-stage-name">${formatStage(d.current_stage)}</span>
            ${d.stage_started_at ? `<span class="worker-elapsed" data-since="${d.stage_started_at}">${elapsed(d.stage_started_at)}</span>` : ''}
        </div>` : '';

    const shotHtml = d.current_shot_id ? `
        <div class="worker-current">
            Shot: <strong onclick="navigate('detail',{id:'${d.current_shot_id}'})" style="cursor:pointer">${d.current_shot_id}</strong>
        </div>` : '';

    const errorHtml = d.last_error ? `
        <div class="worker-error" style="display:flex;align-items:flex-start;gap:6px">
            <span style="flex:1">${d.last_error_type ? errorTypeBadge(d.last_error_type) : ''}${esc(d.last_error).substring(0, 120)}</span>
            <button onclick="clearWorkerError('${type}')" style="background:none;border:none;color:var(--text-dim);cursor:pointer;font-size:14px;line-height:1;padding:0;flex-shrink:0" title="Dismiss">✕</button>
        </div>` : '';

    return `
        <div class="worker-card ${running ? 'is-active' : ''}">
            <div class="worker-top">
                <div>
                    <div class="worker-name">${label}</div>
                    <div class="worker-status" style="margin-top:4px">${tag(d.status || 'idle')}</div>
                </div>
                <div>
                    ${running
                        ? `<button class="btn btn-danger btn-sm" data-action="stop" data-worker="${type}">STOP</button>`
                        : `<button class="btn btn-amber btn-sm" data-action="start" data-worker="${type}">START</button>`
                    }
                </div>
            </div>
            <div class="worker-meta">
                <div class="worker-meta-item">
                    <span>Active:</span>
                    <span class="worker-meta-val ${running && d.active_threads > 0 ? 'worker-active-count' : ''}">${d.active_threads || 0} / ${d.parallel_tabs || '—'}</span>
                </div>
                <div class="worker-meta-item">
                    <span>Done:</span>
                    <span class="worker-meta-val">${d.completed_count || 0}</span>
                </div>
                <div class="worker-meta-item">
                    <span>Failed:</span>
                    <span class="worker-meta-val ${d.failed_count ? 'has-errors' : ''}">${d.failed_count || 0}</span>
                </div>
                ${running && d.started_at ? `
                <div class="worker-meta-item">
                    <span>Uptime:</span>
                    <span class="worker-meta-val worker-elapsed" data-since="${d.started_at}">${elapsed(d.started_at)}</span>
                </div>` : ''}
            </div>
            ${stageHtml}
            ${shotHtml}
            ${errorHtml}
            ${type === 'video' && quota ? (function() {
                if (!quota || quota.error === 'auth') return `<div class="worker-quota-bar" style="opacity:0.5"><span style="font-size:10px;color:var(--text-dim)">VEO QUOTA — TOKEN INVALID</span></div>`;
                if (quota.available === null) return '';
                const qPct = quota.total ? Math.round((quota.available / quota.total) * 100) : 0;
                const qColor = qPct > 40 ? 'var(--accent-teal)' : qPct > 15 ? 'var(--accent-amber)' : '#e05555';
                return `
                    <div class="worker-quota-bar">
                        <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:4px">
                            <span style="font-size:10px;color:var(--text-dim);letter-spacing:.05em">VEO QUOTA</span>
                            <span style="font-size:11px;color:${qColor};font-weight:500">${quota.available} <span style="color:var(--text-ghost)">/ ${quota.total}</span></span>
                        </div>
                        <div class="progress-track" style="height:3px">
                            <div class="progress-fill" style="width:${qPct}%;background:${qColor}"></div>
                        </div>
                    </div>`;
            })() : ''}
        </div>
    `;
}

async function clearWorkerError(workerType) {
    try {
        await api(`/api/workers/${workerType}/clear-error`, 'POST');
        navigate('home');
    } catch (err) {
        alert(err.message);
    }
}

async function handleWorkerBtn(e) {
    const action = e.target.dataset.action;
    const worker = e.target.dataset.worker;
    e.target.disabled = true;
    try {
        await api(`/api/workers/${worker}/${action}`, 'POST');
        setTimeout(() => navigate('home'), 800);
    } catch (err) {
        alert(err.message);
        e.target.disabled = false;
    }
}

// ─── AUDIT ───────────────────────────────────────────────────────────────────

let _auditState = { status: 'idle', log: [], issues: [], shots_audited: 0, shots_fixed: 0 };

function auditPanel() {
    const s = _auditState;
    const running = s.status === 'running';
    const done = s.status === 'done';
    const hasError = s.status === 'error';

    const statusColor = running ? 'var(--amber)' : done ? 'var(--teal)' : hasError ? '#e05' : 'var(--text-dim)';
    const statusLabel = running ? 'RUNNING…' : done ? 'DONE' : hasError ? 'ERROR' : 'IDLE';

    const summary = (done || hasError) && s.shots_audited
        ? `<div style="font-size:10px;color:var(--text-dim);margin-top:4px">`
          + `${s.shots_audited} checked`
          + (s.shots_fixed ? ` — <span style="color:var(--amber)">${s.shots_fixed} issues found</span>` : ' — all clean')
          + `</div>`
        : '';

    // Show scrollable log while running AND after completion so results are visible
    const logLines = (s.log || []).filter(l => l.trim());
    const showLog = (running || done || hasError) && logLines.length;
    const logHtml = showLog
        ? `<div id="audit-log-scroll" style="margin-top:6px;max-height:130px;overflow-y:auto;background:var(--bg);border:1px solid var(--border);border-radius:3px;padding:6px 8px">
               ${logLines.map(l => {
                   const color = l.includes('SHOT ') ? 'var(--amber)'
                       : l.includes('Done') || l.includes('clean') || l.includes('passed') ? 'var(--teal)'
                       : l.includes('ERROR') ? '#e05'
                       : 'var(--text-dim)';
                   return `<div style="font-size:10px;font-family:monospace;line-height:1.6;color:${color}">${esc(l)}</div>`;
               }).join('')}
           </div>`
        : '';

    return `
        <div style="display:flex;align-items:center;justify-content:space-between;gap:8px">
            <span style="font-size:10px;color:${statusColor};font-weight:700">${statusLabel}</span>
            <div style="display:flex;gap:6px">
                ${!running
                    ? `<button class="btn btn-teal btn-sm" onclick="runAudit(false)">RUN</button>
                       <button class="btn btn-sm" onclick="runAudit(true)" style="opacity:0.55">DRY</button>`
                    : `<button class="btn btn-danger btn-sm" disabled>RUNNING</button>`
                }
            </div>
        </div>
        ${summary}
        ${logHtml}
    `;
}

async function runAudit(dryRun = false) {
    try {
        _auditState = { status: 'running', log: [], issues: [], shots_audited: 0, shots_fixed: 0 };
        document.getElementById('audit-panel').innerHTML = auditPanel();
        await api(`/api/audit/run${dryRun ? '?dry_run=true' : ''}`, 'POST');
        pollAudit();
    } catch (err) {
        alert('Audit failed to start: ' + err.message);
    }
}

function pollAudit() {
    const tick = async () => {
        try {
            _auditState = await api('/api/audit/status');
            const panel = document.getElementById('audit-panel');
            if (panel) {
                panel.innerHTML = auditPanel();
                const logBox = document.getElementById('audit-log-scroll');
                if (logBox) logBox.scrollTop = logBox.scrollHeight;
            }
            // Fast poll (500ms) while running; stop once done
            if (_auditState.status === 'running') setTimeout(tick, 500);
        } catch (_) {}
    };
    // First poll after 300ms — audit can finish in under a second
    setTimeout(tick, 300);
}

// Resume polling if audit was running when page loaded
(async () => {
    try {
        const s = await api('/api/audit/status');
        _auditState = s;
        if (s.status === 'running') pollAudit();
    } catch (_) {}
})();

// ─── JOBS ────────────────────────────────────────────────────────────────────

let filters = { status: '', cluster: '', priority: '' };

async function renderJobs(el) {
    const isRefresh = _loaded.jobs;
    if (!isRefresh) {
        el.innerHTML = '<div class="loading-state"><div class="loader"></div><p>LOADING MANIFEST...</p></div>';
    }

    try {
        const params = new URLSearchParams();
        if (filters.status) params.set('status', filters.status);
        if (filters.cluster) params.set('cluster', filters.cluster);
        if (filters.priority) params.set('priority', filters.priority);
        params.set('limit', '100');

        const [data, stats] = await Promise.all([
            api(`/api/jobs?${params}`),
            api('/api/stats'),
        ]);

        const clusters = Object.keys(stats.clusters || {}).sort();

        el.innerHTML = `
            <div>
                <div class="table-filters">
                    <select class="filter-select" id="f-status" onchange="applyFilters()">
                        <option value="">All Status</option>
                        <option value="pending" ${filters.status==='pending'?'selected':''}>Pending</option>
                        <option value="generating" ${filters.status==='generating'?'selected':''}>Generating</option>
                        <option value="complete" ${filters.status==='complete'?'selected':''}>Complete</option>
                        <option value="approved" ${filters.status==='approved'?'selected':''}>Approved</option>
                        <option value="failed" ${filters.status==='failed'?'selected':''}>Failed</option>
                        <option value="blocked" ${filters.status==='blocked'?'selected':''}>Blocked</option>
                    </select>
                    <select class="filter-select" id="f-cluster" onchange="applyFilters()">
                        <option value="">All Clusters</option>
                        ${clusters.map(c => `<option value="${c}" ${filters.cluster===c?'selected':''}>${c}</option>`).join('')}
                    </select>
                    <select class="filter-select" id="f-priority" onchange="applyFilters()">
                        <option value="">All Priority</option>
                        <option value="critical" ${filters.priority==='critical'?'selected':''}>Critical</option>
                        <option value="high" ${filters.priority==='high'?'selected':''}>High</option>
                        <option value="normal" ${filters.priority==='normal'?'selected':''}>Normal</option>
                        <option value="low" ${filters.priority==='low'?'selected':''}>Low</option>
                    </select>
                    <span class="filter-count">${data.total} SHOT${data.total!==1?'S':''}</span>
                </div>
            </div>

            <div>
                <table class="data-table">
                    <thead>
                        <tr>
                            <th>ID</th>
                            <th>Beat</th>
                            <th>Cluster</th>
                            <th>Type</th>
                            <th>Shot</th>
                            <th>Priority</th>
                            <th>Image</th>
                            <th>Video</th>
                            <th></th>
                        </tr>
                    </thead>
                    <tbody>
                        ${data.jobs.map(jobRow).join('')}
                    </tbody>
                </table>
            </div>
        `;

        _loaded.jobs = true;
        if (!refreshTimer) startRefresh(() => { if (currentView === 'jobs') renderJobs(el); }, 8000);
    } catch (err) {
        if (!isRefresh) {
            el.innerHTML = `<div class="empty-state"><p>ERROR: ${esc(err.message)}</p></div>`;
        }
    }
}

function jobRow(j) {
    const expandId = `prompts-${j.id}`;
    const imgPrompt = j.resolved_image_prompt || j.content_prompt || '';
    const vidPrompt = j.resolved_video_prompt || j.video_prompt || '';
    const hasPrompts = imgPrompt || vidPrompt;
    return `<tr>
        <td class="cell-id" onclick="navigate('detail',{id:'${j.id}'})">${j.id}</td>
        <td class="cell-beat" title="${esc(j.beat_text)}">${esc(truncate(j.beat_text, 44))}</td>
        <td class="cell-cluster">${j.scene_cluster_id || '—'}</td>
        <td>${j.shot_type || '—'}</td>
        <td>${j.shot_role || ''} ${j.shot_label || ''}</td>
        <td>${priTag(j.priority)}</td>
        <td>${tag(j.image_status)}</td>
        <td>${tag(j.video_status)}</td>
        <td class="cell-actions">
            ${hasPrompts?`<button class="btn btn-sm btn-ghost" onclick="togglePrompts('${expandId}',this)" title="View prompts">&#9656;</button>`:''}
            ${j.image_status==='failed'?`<button class="btn btn-sm" onclick="retryImage('${j.id}')">RETRY</button>`:''}
            ${j.video_status==='failed'?`<button class="btn btn-sm" onclick="retryVideo('${j.id}')">RETRY</button>`:''}
            ${j.image_status==='complete'?`<button class="btn btn-green btn-sm" onclick="approveImage('${j.id}')">OK</button>`:''}
        </td>
    </tr>
    ${hasPrompts ? `<tr id="${expandId}" class="prompt-expand-row" style="display:none">
        <td colspan="9" style="padding:0">
            <div class="prompt-expand-body">
                <div class="prompt-expand-col">
                    <div class="prompt-expand-label">IMAGE PROMPT <button class="btn btn-sm btn-copy" onclick="copyPrompt('expand-img-${j.id}')">COPY</button></div>
                    <div class="prompt-display prompt-expand-text" id="expand-img-${j.id}">${esc(imgPrompt) || '—'}</div>
                </div>
                <div class="prompt-expand-col">
                    <div class="prompt-expand-label">VIDEO PROMPT <button class="btn btn-sm btn-copy" onclick="copyPrompt('expand-vid-${j.id}')">COPY</button></div>
                    <div class="prompt-display prompt-expand-text" id="expand-vid-${j.id}">${esc(vidPrompt) || '—'}</div>
                </div>
            </div>
        </td>
    </tr>` : ''}`;
}

function togglePrompts(id, btn) {
    const row = document.getElementById(id);
    if (!row) return;
    const open = row.style.display !== 'none';
    row.style.display = open ? 'none' : 'table-row';
    btn.innerHTML = open ? '&#9656;' : '&#9662;';
}

function applyFilters() {
    filters.status = document.getElementById('f-status').value;
    filters.cluster = document.getElementById('f-cluster').value;
    filters.priority = document.getElementById('f-priority').value;
    navigate('jobs');
}

// ─── DETAIL ──────────────────────────────────────────────────────────────────

async function renderDetail(el, id) {
    if (!id) { navigate('jobs'); return; }
    el.innerHTML = '<div class="loading-state"><div class="loader"></div><p>LOADING SHOT...</p></div>';

    try {
        const [job, logs, attempts] = await Promise.all([
            api(`/api/jobs/${id}`),
            api(`/api/logs?shot_id=${id}&limit=50`),
            api(`/api/jobs/${id}/attempts`),
        ]);

        const hasImg = job.image_file && ['complete','approved'].includes(job.image_status);

        el.innerHTML = `
            <button class="detail-back fade-in" onclick="navigate('jobs')">&#8592; BACK TO MANIFEST</button>

            <div class="detail-hero fade-in stagger-1">
                <div class="detail-title">SHOT ${job.id} &mdash; ${job.beat_type} ${job.shot_type} ${job.shot_label}</div>
                <div class="detail-subtitle">${esc(job.beat_text) || '—'}</div>
                <div style="margin-top:12px;display:flex;gap:8px;flex-wrap:wrap">
                    ${tag(job.image_status)} ${tag(job.video_status)} ${priTag(job.priority)}
                    ${job.image_status==='failed'?`<button class="btn btn-sm" onclick="retryImage('${job.id}')">RETRY IMAGE</button>`:''}
                    ${job.video_status==='failed'?`<button class="btn btn-sm" onclick="retryVideo('${job.id}')">RETRY VIDEO</button>`:''}
                    ${job.image_status==='complete'?`<button class="btn btn-green btn-sm" onclick="approveImage('${job.id}')">APPROVE IMAGE</button>`:''}
                </div>
            </div>

            <div class="detail-grid fade-in stagger-2">
                <!-- Left Column -->
                <div style="display:flex;flex-direction:column;gap:16px">
                    <div class="detail-section">
                        <div class="detail-section-head"><span class="detail-section-label">SHOT METADATA</span></div>
                        <div class="detail-section-body">
                            ${detailField('Cluster', `${job.scene_cluster_id || '—'} (${job.cluster_type || '—'})`)}
                            ${detailField('Shot Role', job.shot_role)}
                            ${detailField('Camera Move', job.camera_move)}
                            ${detailField('Lens', `${job.lens_type || '—'} ${job.focal_length_mm || ''}mm`)}
                            ${detailField('Duration', `${job.duration_s || '—'}s`)}
                            ${detailField('Motion', job.motion_intensity)}
                            ${detailField('Retries', job.retry_count || '0')}
                        </div>
                    </div>

                    <div class="detail-section">
                        <div class="detail-section-head"><span class="detail-section-label">NARRATIVE STATE</span></div>
                        <div class="detail-section-body">
                            ${detailField('Character', job.character_state)}
                            ${detailField('Guidebook', job.guidebook_state)}
                            ${detailField('Camp', job.camp_state)}
                            ${detailField('Camera Rel.', job.camera_relationship)}
                            ${detailField('Visual Payoff', '')}
                            <div class="prompt-display" style="margin-top:4px;max-height:100px">${esc(job.visual_payoff) || '—'}</div>
                            ${detailField('Cluster Purpose', '')}
                            <div class="prompt-display" style="margin-top:4px;max-height:100px">${esc(job.cluster_purpose) || '—'}</div>
                        </div>
                    </div>

                    <div class="detail-section">
                        <div class="detail-section-head"><span class="detail-section-label">CONTINUITY</span></div>
                        <div class="detail-section-body">
                            <div style="font-size:10px;letter-spacing:0.1em;color:var(--text-ghost);margin-bottom:4px">SUBJECT STATE</div>
                            <div class="prompt-display" style="font-size:11px;max-height:80px">${esc(job.image_subject_state) || '—'}</div>
                            <div style="font-size:10px;letter-spacing:0.1em;color:var(--text-ghost);margin-top:10px;margin-bottom:4px">MOTION PLAN</div>
                            <div class="prompt-display" style="font-size:11px;max-height:80px">${esc(job.video_motion_plan) || '—'}</div>
                        </div>
                    </div>
                </div>

                <!-- Right Column -->
                <div style="display:flex;flex-direction:column;gap:16px">
                    <div class="detail-section">
                        <div class="detail-section-head">
                            <span class="detail-section-label">IMAGE PROMPT</span>
                            <div style="display:flex;gap:6px;align-items:center">
                                <button class="btn btn-sm btn-copy" onclick="copyPrompt('img-prompt-${job.id}')">COPY</button>
                                ${tag(job.image_status)}
                            </div>
                        </div>
                        <div class="detail-section-body">
                            <div class="prompt-display" id="img-prompt-${job.id}">${esc(job.resolved_image_prompt || job.content_prompt) || '—'}</div>
                            ${errorVisible(job.id, 'image', job.image_error) ? `<div class="error-display">${parseError(job.image_error)}</div>` : ''}
                            ${hasImg ? `<img class="asset-preview" src="/assets/images/${job.image_file.split('/').pop()}" alt="Shot ${job.id}">` : ''}
                        </div>
                    </div>

                    <div class="detail-section">
                        <div class="detail-section-head">
                            <span class="detail-section-label">VIDEO PROMPT</span>
                            <div style="display:flex;gap:6px;align-items:center">
                                <button class="btn btn-sm btn-copy" onclick="copyPrompt('vid-prompt-${job.id}')">COPY</button>
                                ${tag(job.video_status)}
                            </div>
                        </div>
                        <div class="detail-section-body">
                            <div class="prompt-display" id="vid-prompt-${job.id}">${esc(job.resolved_video_prompt || job.video_prompt) || '—'}</div>
                            ${errorVisible(job.id, 'video', job.video_error) ? `<div class="error-display">${parseError(job.video_error)}</div>` : ''}
                            ${job.video_file ? `<video class="asset-preview" controls src="/assets/videos/${job.video_file.split('/').pop()}"></video>` : ''}
                        </div>
                    </div>
                </div>
            </div>

            <div class="fade-in stagger-3" style="margin-top:20px">
                <div class="log-container">
                    <div class="log-toolbar">
                        <span class="activity-label">GENERATION ATTEMPTS</span>
                        <span style="font-size:11px;color:var(--text-dim)">${attempts.jobs.length} attempt${attempts.jobs.length !== 1 ? 's' : ''}</span>
                    </div>
                    <div style="padding:8px 0">
                        ${attempts.jobs.length === 0
                            ? '<div class="log-empty">NO ATTEMPTS RECORDED YET</div>'
                            : attempts.jobs.map(j => {
                                const asset = attempts.assets.find(a => a.job_id === j.job_id);
                                const statusColor = j.status === 'done' ? 'var(--teal)' : j.status === 'failed' ? 'var(--red, #e05)' : 'var(--text-dim)';
                                const duration = j.started_at && j.finished_at
                                    ? ((new Date(j.finished_at) - new Date(j.started_at)) / 1000).toFixed(0) + 's'
                                    : '—';
                                return `<div style="display:flex;align-items:flex-start;gap:10px;padding:8px 12px;border-bottom:1px solid var(--border)">
                                    <div style="min-width:24px;font-size:11px;color:var(--text-dim);padding-top:1px">#${j.attempt}</div>
                                    <div style="flex:1">
                                        <div style="display:flex;gap:8px;align-items:center;margin-bottom:3px">
                                            <span style="font-size:11px;color:var(--text-ghost);text-transform:uppercase">${j.job_type}</span>
                                            <span style="font-size:11px;font-weight:600;color:${statusColor};text-transform:uppercase">${j.status}</span>
                                            <span style="font-size:10px;color:var(--text-dim)">${duration}</span>
                                        </div>
                                        ${j.error_message ? `<div style="font-size:10px;color:var(--amber);font-family:monospace;white-space:pre-wrap">${esc(j.error_message.slice(0, 200))}</div>` : ''}
                                        ${asset ? `<div style="font-size:10px;color:var(--teal);margin-top:3px">&#10003; ${asset.file_path}</div>` : ''}
                                    </div>
                                    <div style="font-size:10px;color:var(--text-ghost);white-space:nowrap">${j.created_at ? j.created_at.slice(11,19) : ''}</div>
                                </div>`;
                            }).join('')}
                    </div>
                </div>
            </div>

            <div class="fade-in stagger-3" style="margin-top:16px">
                <div class="log-container">
                    <div class="log-toolbar">
                        <span class="activity-label">SHOT LOG</span>
                    </div>
                    <div class="log-feed" style="max-height:200px">
                        ${logs.logs.length === 0
                            ? '<div class="log-empty">NO LOGS FOR THIS SHOT</div>'
                            : logs.logs.map(logRow).join('')}
                    </div>
                </div>
            </div>
        `;
    } catch (err) {
        el.innerHTML = `<div class="empty-state"><p>ERROR: ${esc(err.message)}</p></div>`;
    }
}

function detailField(key, val) {
    return `<div class="detail-field"><span class="detail-key">${key}</span><span class="detail-val">${esc(val) || '—'}</span></div>`;
}

// ─── LOGS ────────────────────────────────────────────────────────────────────

let logFilter = '';

async function renderLogs(el) {
    const isRefresh = _loaded.logs;
    if (!isRefresh) {
        el.innerHTML = '<div class="loading-state"><div class="loader"></div><p>LOADING LOGS...</p></div>';
    }

    try {
        const data = await api('/api/logs?limit=300');
        const filtered = filterLogEntries(data.logs);

        el.innerHTML = `
            <div>
                <div class="log-container">
                    <div class="log-toolbar">
                        <div class="log-filters">
                            <button class="log-filter-btn ${!logFilter?'active':''}" onclick="logFilter='';renderLogs(el)">ALL</button>
                            <button class="log-filter-btn ${logFilter==='image'?'active':''}" onclick="logFilter='image';renderLogs(document.getElementById('main-content'))">IMAGE</button>
                            <button class="log-filter-btn ${logFilter==='video'?'active':''}" onclick="logFilter='video';renderLogs(document.getElementById('main-content'))">VIDEO</button>
                            <button class="log-filter-btn ${logFilter==='ERROR'?'active-red':''}" onclick="logFilter='ERROR';renderLogs(document.getElementById('main-content'))">ERRORS</button>
                        </div>
                        <span style="font-size:10px;color:var(--text-ghost);letter-spacing:0.1em">${filtered.length} ENTRIES</span>
                    </div>
                    <div class="log-feed">
                        ${filtered.length === 0
                            ? '<div class="log-empty">NO LOG ENTRIES MATCH YOUR FILTER</div>'
                            : filtered.map(logRow).join('')}
                    </div>
                </div>
            </div>
        `;

        _loaded.logs = true;
        if (!refreshTimer) startRefresh(() => { if (currentView === 'logs') renderLogs(el); }, 5000);
    } catch (err) {
        if (!isRefresh) {
            el.innerHTML = `<div class="empty-state"><p>ERROR: ${esc(err.message)}</p></div>`;
        }
    }
}

function filterLogEntries(logs) {
    if (!logFilter) return logs;
    if (logFilter === 'ERROR') return logs.filter(l => l.level === 'ERROR');
    return logs.filter(l => l.worker_type === logFilter);
}

function logRow(l) {
    const ts = l.timestamp ? new Date(l.timestamp).toLocaleTimeString([], {hour:'2-digit',minute:'2-digit',second:'2-digit'}) : '';
    return `<div class="log-row">
        <span class="log-time">${ts}</span>
        <span class="log-type log-type-${l.worker_type}">${(l.worker_type||'').toUpperCase()}</span>
        <span class="log-id">${l.shot_id || '—'}</span>
        <span class="log-lvl log-lvl-${l.level}">${l.level}</span>
        <span class="log-message">${esc(l.message)}</span>
    </div>`;
}

// ─── Actions ─────────────────────────────────────────────────────────────────

async function retryImage(id) {
    try { await api(`/api/jobs/${id}/retry-image`, 'POST'); navigate(currentView, window._vp); }
    catch (e) { alert(e.message); }
}

async function retryVideo(id) {
    try { await api(`/api/jobs/${id}/retry-video`, 'POST'); navigate(currentView, window._vp); }
    catch (e) { alert(e.message); }
}

async function approveImage(id) {
    try { await api(`/api/jobs/${id}/approve-image`, 'POST'); navigate(currentView, window._vp); }
    catch (e) { alert(e.message); }
}

async function retryAllFailed() {
    try {
        const r = await api('/api/jobs/retry-all-failed', 'POST');
        alert(`Retried: ${r.image_retries} images, ${r.video_retries} videos`);
        navigate('home');
    } catch (e) { alert(e.message); }
}

async function syncImport() {
    try {
        const r = await api('/api/sync/import', 'POST');
        alert(`Imported ${r.imported} shots`);
        navigate('home');
    } catch (e) { alert(e.message); }
}

async function syncExport() {
    try {
        const r = await api('/api/sync/export', 'POST');
        alert(`Exported ${r.exported} shots to CSV`);
    } catch (e) { alert(e.message); }
}

// ─── Clipboard / Copy ────────────────────────────────────────────────────────

function copyPrompt(id) {
    const el = document.getElementById(id);
    if (!el) return;
    const text = el.innerText || el.textContent;
    navigator.clipboard.writeText(text).then(() => {
        const btn = el.parentElement.querySelector('.btn-copy');
        if (btn) {
            btn.textContent = 'COPIED';
            btn.classList.add('copied');
            setTimeout(() => { btn.textContent = 'COPY'; btn.classList.remove('copied'); }, 1600);
        }
    });
}

// ─── Live Elapsed Timer ──────────────────────────────────────────────────────

let elapsedTicker = null;

function startElapsedTicker() {
    stopElapsedTicker();
    elapsedTicker = setInterval(() => {
        document.querySelectorAll('.worker-elapsed[data-since]').forEach(el => {
            el.textContent = elapsed(el.dataset.since);
        });
    }, 1000);
}

function stopElapsedTicker() {
    if (elapsedTicker) { clearInterval(elapsedTicker); elapsedTicker = null; }
}

// ─── Gallery ─────────────────────────────────────────────────────────────────

let galleryFilter = 'all';  // all | images | videos | failed | approved

async function renderGallery(el) {
    const isRefresh = _loaded.gallery;
    if (!isRefresh) {
        el.innerHTML = `
            <div class="log-toolbar" style="margin-bottom:16px" id="gallery-toolbar"></div>
            <div class="gallery-grid" id="gallery-grid"></div>
        `;
    }

    try {
        const data = await api(`/api/jobs?limit=500`);
        _loaded.gallery = true;

        const shots = data.jobs;
        const withAssets = shots.filter(s => {
            if (galleryFilter === 'images') return s.image_file;
            if (galleryFilter === 'videos') return s.video_file;
            if (galleryFilter === 'failed') return s.image_status === 'failed' || s.video_status === 'failed';
            if (galleryFilter === 'approved') return s.image_status === 'approved';
            return s.image_file || s.video_file || s.image_status === 'failed';
        });

        // Update toolbar in-place (no blink)
        const toolbar = document.getElementById('gallery-toolbar');
        if (toolbar) toolbar.innerHTML = `
            ${['all','images','videos','approved','failed'].map(f =>
                `<button class="log-filter-btn ${galleryFilter===f?'active':''}"
                    onclick="galleryFilter='${f}';renderGallery(document.getElementById('main-content'))"
                >${f.toUpperCase()}</button>`
            ).join('')}
            <span style="margin-left:auto;font-size:11px;color:var(--text-dim)">${withAssets.length} shots</span>
        `;

        // Update grid in-place (no blink)
        const grid = document.getElementById('gallery-grid');
        if (grid) grid.innerHTML = withAssets.length
            ? withAssets.map(s => galleryTile(s)).join('')
            : '<div class="log-empty">NO ASSETS MATCH THIS FILTER</div>';

        if (!refreshTimer) startRefresh(() => { if (currentView === 'gallery') renderGallery(el); }, 10000);
    } catch (err) {
        el.innerHTML = `<div class="empty-state"><p>ERROR: ${esc(err.message)}</p></div>`;
    }
}

function galleryTile(shot) {
    const imgSrc = shot.image_file ? `/assets/images/${shot.image_file.split('/').pop()}` : null;
    const vidSrc = shot.video_file ? `/assets/videos/${shot.video_file.split('/').pop()}` : null;
    const imgOk = ['complete','approved'].includes(shot.image_status);
    const vidOk = shot.video_status === 'complete';
    const failed = shot.image_status === 'failed' || shot.video_status === 'failed';

    const borderColor = shot.image_status === 'approved' ? 'var(--teal)'
        : vidOk ? 'var(--amber)'
        : failed ? '#e05'
        : 'var(--border)';

    return `
        <div class="gallery-tile" style="border-color:${borderColor}"
             onclick="navigate('detail',{id:'${shot.id}'})">
            <div class="gallery-thumb">
                ${vidSrc
                    ? `<video src="${vidSrc}" muted loop
                           onmouseenter="this.play()" onmouseleave="this.pause();this.currentTime=0"
                           style="width:100%;height:100%;object-fit:cover"></video>`
                    : imgSrc
                        ? `<img src="${imgSrc}" style="width:100%;height:100%;object-fit:cover" loading="lazy">`
                        : `<div style="width:100%;height:100%;display:flex;align-items:center;justify-content:center;color:var(--text-ghost);font-size:10px">${shot.image_status.toUpperCase()}</div>`
                }
            </div>
            <div class="gallery-tile-footer">
                <span class="gallery-tile-id">${shot.id}</span>
                <div style="display:flex;gap:4px">
                    ${tag(shot.image_status)}
                    ${shot.video_file || shot.video_status !== 'blocked' ? tag(shot.video_status) : ''}
                </div>
            </div>
        </div>
    `;
}

// ─── Boot ────────────────────────────────────────────────────────────────────

document.addEventListener('DOMContentLoaded', () => {
    navigate('home');
    startElapsedTicker();
});
