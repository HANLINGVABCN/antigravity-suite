let suiteUpdateTimer = null;
let suiteUpdateRequestedJob = null;
let suiteUpdateBusy = false;
const updatePhases = new Set(['queued','downloading','verifying','dependencies','backup','installing','restarting','rolling_back']);

function formatUpdateBytes(bytes) {
    const n = Math.max(0, Number(bytes) || 0);
    if (n >= 1024 * 1024) return (n / (1024 * 1024)).toFixed(1) + ' MB';
    if (n >= 1024) return Math.round(n / 1024) + ' KB';
    return n + ' B';
}

function formatUpdateSpeed(bps) {
    const n = Math.max(0, Number(bps) || 0);
    if (n >= 1024 * 1024) return (n / (1024 * 1024)).toFixed(1) + ' MB/s';
    if (n >= 1024) return Math.round(n / 1024) + ' KB/s';
    return n + ' B/s';
}

function renderSuiteUpdateProgress(job, forceVisible) {
    const wrap = document.getElementById('suite-update-progress-wrap');
    if (!wrap) return;
    const label = document.getElementById('suite-update-progress-label');
    const pctEl = document.getElementById('suite-update-progress-pct');
    const bar = document.getElementById('suite-update-progress-bar');
    const phase = (job && job.phase) || 'idle';
    const visible = Boolean(forceVisible || updatePhases.has(phase));
    wrap.hidden = !visible;
    if (!visible) return;

    let pct = typeof job.progress_percent === 'number' ? Math.max(0, Math.min(100, Math.round(job.progress_percent))) : null;
    let text = '准备中…';
    if (phase === 'queued') {
        text = '已提交更新任务，正在连接下载源…';
        if (pct === null) pct = 4;
    } else if (phase === 'downloading') {
        if (job.total_bytes > 0) {
            text = formatUpdateBytes(job.downloaded_bytes || 0) + ' / ' + formatUpdateBytes(job.total_bytes);
            if (job.speed_bps > 0) text += ' · ' + formatUpdateSpeed(job.speed_bps);
        } else {
            text = '正在下载更新包…';
        }
        if (pct === null) pct = 10;
    } else if (phase === 'verifying') {
        text = '下载完成，正在校验安装包完整性 (SHA-256)…';
        pct = 100;
    } else if (phase === 'dependencies') {
        text = '正在准备运行环境…';
        if (pct === null) pct = 85;
    } else if (phase === 'backup') {
        text = '正在备份配置快照…';
        if (pct === null) pct = 90;
    } else if (phase === 'installing') {
        text = job.preserve_antigravity ? '正在覆盖安装（反重力保持运行）…' : '正在覆盖安装…';
        pct = 100;
    } else if (phase === 'restarting') {
        text = job.preserve_antigravity ? '正在重启控制中心（反重力保持运行）…' : '正在重启控制中心…';
        pct = 100;
    } else if (phase === 'rolling_back') {
        text = '正在回滚恢复原版本…';
        pct = 100;
    } else if (phase === 'success') {
        text = '更新完成，即将自动刷新…';
        pct = 100;
    }

    const barWidth = pct === null ? 15 : Math.max(pct, phase === 'queued' ? 4 : pct);
    if (label) label.textContent = text;
    if (pctEl) pctEl.textContent = pct === null ? '进行中' : pct + '%';
    if (bar) bar.style.width = barWidth + '%';
}

function renderSuiteUpdate(data) {
    const job = data.job || {};
    suiteUpdateBusy = updatePhases.has(job.phase);
    document.getElementById('update-current-version').textContent = 'v' + data.current_version;
    document.getElementById('pill-suite-version').textContent = '项目 v' + data.current_version;
    document.getElementById('update-latest-version').textContent = data.latest_version ? 'v' + data.latest_version : '尚未检查';
    const status = document.getElementById('suite-update-status');
    status.className = 'diag ' + (job.phase === 'error' ? 'abnormal' : job.phase === 'success' ? 'normal' : suiteUpdateBusy ? 'checking' : '');
    status.textContent = suiteUpdateBusy || ['error','success'].includes(job.phase) ? job.message :
        data.check_error || (data.latest_version ? data.update_available ? '发现新版本，可以点击自动更新。' : '当前已是最新正式版。' : '点击检查更新，从本项目 GitHub 发布页读取版本。');
    if (job.phase === 'error' && data.check_error) status.textContent += ' ' + data.check_error;
    const isFinishedCurrentJob = job.phase === 'success' && suiteUpdateRequestedJob === job.job_id;
    renderSuiteUpdateProgress(job, isFinishedCurrentJob);
    document.getElementById('suite-update-support').textContent = data.support_reason || '';
    document.getElementById('suite-update-notes-content').textContent = data.notes || '尚无更新说明。';
    document.getElementById('suite-check-update').disabled = suiteUpdateBusy;
    const button = document.getElementById('suite-start-update');
    button.disabled = suiteUpdateBusy || !data.supported || !data.update_available;
    button.textContent = suiteUpdateBusy ? '更新中…' : (data.update_mode === 'installer' || data.update_mode === 'portable') ? '一键下载并更新' : '自动更新';
    document.getElementById('btn-suite-update').textContent = suiteUpdateBusy ? '项目更新中…' : '更新项目';
    if (suiteUpdateBusy && !suiteUpdateTimer) suiteUpdateTimer = setInterval(pollSuiteUpdate, 600);
    if (!suiteUpdateBusy && suiteUpdateTimer) { clearInterval(suiteUpdateTimer); suiteUpdateTimer = null; }
    if (isFinishedCurrentJob) {
        suiteUpdateRequestedJob = null;
        setTimeout(() => { if (window.isEmbeddedPortal?.()) window.suiteNavigateTop('/?portal=1'); else window.location.reload(); }, 1000);
    }
}

async function pollSuiteUpdate() {
    try {
        const response = await fetch('/__suite/api/system/update/status', {cache:'no-store'});
        renderSuiteUpdate(await response.json());
    } catch (error) {
        if (suiteUpdateBusy) {
            document.getElementById('suite-update-status').textContent = '控制中心正在覆盖安装并重启（反重力保持运行），通常需数秒，页面将自动恢复…';
            renderSuiteUpdateProgress({phase: 'restarting', preserve_antigravity: true, progress_percent: 100}, true);
        } else {
            document.getElementById('suite-update-status').textContent = '可能是暂时连接失败，请稍后重新检查。';
        }
    }
}

async function openSuiteUpdate() {
    PortalUI.open('modal-suite-update');
    await pollSuiteUpdate();
    if (!suiteUpdateBusy) await checkSuiteUpdate();
}

async function checkSuiteUpdate() {
    const button = document.getElementById('suite-check-update');
    button.disabled = true;
    document.getElementById('suite-update-status').textContent = '正在检查 GitHub 最新正式版…';
    try {
        const response = await fetch('/__suite/api/system/update/check',{method:'POST'});
        renderSuiteUpdate(await response.json());
    } catch (error) {
        PortalUI.showError('modal-suite-update',error.message);
    } finally { button.disabled = suiteUpdateBusy; }
}

async function startSuiteUpdate() {
    const button = document.getElementById('suite-start-update');
    const checkBtn = document.getElementById('suite-check-update');
    button.disabled = true;
    button.textContent = '正在准备更新…';
    if (checkBtn) checkBtn.disabled = true;
    PortalUI.clearError('modal-suite-update');
    const status = document.getElementById('suite-update-status');
    status.className = 'diag checking';
    status.textContent = '正在提交更新任务并连接下载源，请稍候…';
    renderSuiteUpdateProgress({phase: 'queued', progress_percent: 4}, true);
    try {
        const response = await fetch('/__suite/api/system/update/start',{method:'POST'});
        const data = await response.json();
        if (!response.ok) throw new Error(data.error || '启动更新失败');
        suiteUpdateRequestedJob = data.job?.job_id || null;
        renderSuiteUpdate(data);
    } catch (error) {
        PortalUI.showError('modal-suite-update',error.message);
        await pollSuiteUpdate();
    }
}
pollSuiteUpdate();
