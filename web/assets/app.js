/* KinoProof Studio frontend: no framework, no build step. Works against the
 * Python studio server (live SSE) and as a static gallery/viewer on Vercel. */
(() => {
  'use strict';

  const PHASES = ['plan', 'generate', 'edit', 'look', 'repair', 'deliver'];
  const PHASE_LABEL = { plan: 'Plan', generate: 'Generate', edit: 'Edit', look: 'Look', repair: 'Repair', deliver: 'Deliver' };
  const TERMINAL = new Set(['done', 'failed', 'stopped']);
  const STATUS = {
    planned: { label: 'Planned', tone: 'idle' },
    'image-generating': { label: 'Generating image', tone: 'work' },
    'image-ready': { label: 'Image ready', tone: 'ready' },
    'audio-generating': { label: 'Generating voice', tone: 'work' },
    'audio-ready': { label: 'Voice ready', tone: 'ready' },
    composing: { label: 'Editing', tone: 'work' },
    composed: { label: 'Edited', tone: 'ready' },
    repairing: { label: 'Repairing shot', tone: 'repair' },
    repaired: { label: 'Repaired', tone: 'repair' },
  };
  const KIND_LABEL = { subject: 'subject', 'text-artifact': 'text in artwork', blank: 'blank frame', framing: 'framing', caption: 'caption', continuity: 'continuity' };
  const VOICES_FALLBACK = ['nova', 'alloy', 'echo', 'fable', 'onyx', 'shimmer'];

  const app = {
    mode: 'loading',
    config: null,
    session: { authenticated: false, user: null, balance: null, quota: null },
    route: { name: 'studio', token: null },
    form: { prompt: '', title: '', shots: 3, voice: 'nova', seed: 42, max_repairs: 2, max_cost: '0.25' },
    formError: null,
    submitting: false,
    stopping: false,
    stopError: null,
    authNotice: null,
    meta: null,
    view: null,
    run: null,
    source: null,
    live: false,
    freshSeq: 0,
    es: null,
    timers: [],
    replaying: false,
    replayEvents: [],
    replayIndex: 0,
    events: [],
    runsRows: null,
    pollTimer: null,
    lightbox: false,
    editing: false,
    editingPlan: null,
    editBusy: false,
    editError: null,
    publishBusy: false,
    publishNotice: null,
    publishError: null,
    versions: null,
  };

  const $ = (sel, root = document) => root.querySelector(sel);
  // The studio can be served under a path prefix (for example /studio on Vercel).
  const BASE = ((document.querySelector('meta[name="kp-base"]') || {}).content || '').replace(/\/+$/, '');
  function b(path) {
    if (!path) return BASE || '/';
    if (/^https?:\/\//.test(path)) return path;
    const p = String(path).startsWith('/') ? String(path) : '/' + path;
    if (!BASE) return p;
    if (p === BASE || p.startsWith(BASE + '/')) return p;
    return BASE + p;
  }

  function esc(value) {
    return String(value ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  }
  function isTerminal(status) { return TERMINAL.has(status); }
  function tsMs(ts) { const n = Date.parse(ts); return Number.isNaN(n) ? 0 : n; }
  function hhmmss(ts) { const d = new Date(ts); return Number.isNaN(d.getTime()) ? '' : d.toISOString().slice(11, 19); }
  function fmtDate(ts) {
    if (!ts) return '';
    const d = new Date(ts);
    if (Number.isNaN(d.getTime())) return String(ts);
    return d.toLocaleString(undefined, { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' });
  }
  function fmtCost(v) {
    if (v === null || v === undefined || !Number.isFinite(Number(v))) return '—';
    const n = Number(v);
    return '$' + (Math.abs(n) < 0.01 ? n.toFixed(5) : n.toFixed(4));
  }
  function fmtBalance(v) { return '$' + Number(v).toFixed(2); }
  function fmtSecs(v, decimals = 1) {
    if (v === null || v === undefined || !Number.isFinite(Number(v))) return '—';
    const n = Number(v);
    if (n < 60) return n.toFixed(decimals) + ' s';
    return Math.floor(n / 60) + 'm ' + String(Math.round(n % 60)).padStart(2, '0') + 's';
  }
  function fmtClock(sec) {
    const s = Math.max(0, Math.round(Number(sec) || 0));
    return Math.floor(s / 60) + ':' + String(s % 60).padStart(2, '0');
  }
  function mediaUrl(view, file, version) {
    if (!file) return '';
    let url;
    if (/^https?:\/\//.test(file)) url = file;
    else url = (view.mediaBase || '') + String(file).replace(/^\/+/, '');
    if (url.startsWith('/')) url = b(url);
    if (version) url += (url.includes('?') ? '&' : '?') + 'v=' + encodeURIComponent(version);
    return url;
  }
  function announce(text) { const el = $('#live-region'); if (el) el.textContent = text; }

  async function api(path, opts = {}) {
    const init = { cache: 'no-store', credentials: 'same-origin', ...opts, headers: { ...(opts.headers || {}) } };
    if (opts.body && typeof opts.body !== 'string') { init.body = JSON.stringify(opts.body); init.headers['Content-Type'] = 'application/json'; }
    const res = await fetch(b(path), init);
    let data = null;
    try { data = await res.json(); } catch (e) { data = null; }
    if (!res.ok) {
      const err = new Error((data && data.error && data.error.message) || ('Request failed (' + res.status + ')'));
      err.status = res.status; err.code = data && data.error && data.error.code;
      throw err;
    }
    return data;
  }

  // ---------- state: view + event reducer ----------
  function normalizeMeta(meta) {
    const m = { ...(meta || {}) };
    if (!m.media_base && m.id) m.media_base = '/media/' + m.id + '/';
    if (!m.options) m.options = {};
    if (!Array.isArray(m.warnings)) m.warnings = [];
    return m;
  }

  function createView(meta) {
    const phases = {};
    PHASES.forEach((p) => { phases[p] = { status: 'pending', seconds: 0, activeStartTs: null }; });
    return {
      meta, title: meta.title || null, prompt: meta.prompt || '', status: meta.status || 'queued',
      outcome: meta.outcome || null, error: meta.error || null, mediaBase: meta.media_base || '',
      options: meta.options || {}, shots: [], shotById: {}, phases, activePhase: null, log: [],
      cost: { spent: meta.cost_usd ?? null, limit: meta.options.max_cost ?? null, balance: null },
      rounds: [], prompts: [],
      final: {
        duration_s: meta.duration_s ?? null, video: null, audio: null, media_url: meta.media_url || null,
        review_pass: meta.review_pass ?? null, warnings: meta.warnings || [], title: meta.title || null,
        cost_usd: meta.cost_usd ?? null, rounds: null, technical_pass: null,
      },
      finalUrl: null, deliveredFile: null, startedAtTs: null, endedAtTs: null, lastSeq: 0, renderPass: 0,
    };
  }

  function ensureRound(v, n) {
    let r = v.rounds.find((x) => x.round === n);
    if (!r) { r = { round: n, pass: null, summary: '', issues: [], frames: [], contact: null, changed: null }; v.rounds.push(r); v.rounds.sort((a, b) => a.round - b.round); }
    return r;
  }
  function ensureShot(v, id, index) {
    let s = v.shotById[id];
    if (!s) {
      s = { id, index: index ?? v.shots.length, status: 'planned', narration: '', caption: '', planned_seconds: null, render_seconds: null, image: null, imageSeq: null, audio: null, hasAudio: false, flag: null, repairNote: null, attempt: 1, fallback: false, repaired: false };
      v.shotById[id] = s; v.shots.push(s);
    }
    return s;
  }
  function closeActivePhases(v, status) {
    PHASES.forEach((name) => {
      const p = v.phases[name];
      if (p.status === 'active') {
        if (p.activeStartTs) p.seconds = (p.seconds || 0) + Math.max(0, (Date.now() - p.activeStartTs) / 1000);
        p.status = status; p.activeStartTs = null;
      }
    });
    v.activePhase = null;
  }

  function applyEvent(v, ev) {
    if (!ev || typeof ev !== 'object') return;
    if (ev.seq && ev.seq <= v.lastSeq) return;
    if (ev.seq) v.lastSeq = ev.seq;
    const d = ev.data || {};
    const ts = tsMs(ev.ts) || Date.now();
    switch (ev.type) {
      case 'run.start':
        v.prompt = d.prompt || v.prompt; v.options = { ...v.options, ...(d.options || {}) };
        if (v.options.max_cost != null) v.cost.limit = v.options.max_cost;
        v.startedAtTs = ts; if (!isTerminal(v.status)) v.status = 'running';
        break;
      case 'phase.start': {
        const p = v.phases[d.phase];
        if (p) { p.status = 'active'; p.activeStartTs = ts; v.activePhase = d.phase; }
        break;
      }
      case 'phase.end': {
        const p = v.phases[d.phase];
        if (p) {
          p.status = 'done';
          p.seconds = (p.seconds || 0) + (Number.isFinite(Number(d.seconds)) ? Number(d.seconds) : (p.activeStartTs ? Math.max(0, (ts - p.activeStartTs) / 1000) : 0));
          p.activeStartTs = null;
        }
        if (v.activePhase === d.phase) v.activePhase = null;
        break;
      }
      case 'plan.ready':
        v.title = d.title || v.title; v.meta.title = v.title; v.logline = d.logline || ''; v.style = d.style || '';
        v.shots = []; v.shotById = {};
        (Array.isArray(d.shots) ? d.shots : []).forEach((s, i) => {
          const shot = ensureShot(v, s.id, i);
          shot.narration = s.narration || ''; shot.caption = s.caption || ''; shot.planned_seconds = s.seconds ?? null; shot.status = 'planned';
        });
        break;
      case 'shot.status': {
        const s = ensureShot(v, d.shot, d.index);
        if (d.index != null) s.index = d.index;
        if (d.narration) s.narration = d.narration;
        if (d.caption) s.caption = d.caption;
        if (d.planned_seconds != null) s.planned_seconds = d.planned_seconds;
        if (d.render_seconds != null) s.render_seconds = d.render_seconds;
        if (d.status) {
          s.status = d.status;
          if (d.status === 'image-generating') { s.attempt = d.attempt || 1; s.fallback = !!d.fallback; }
          if (d.status === 'repaired') { s.flag = null; s.repaired = true; }
        }
        break;
      }
      case 'shot.media': {
        const s = ensureShot(v, d.shot);
        if (d.kind === 'image' || d.kind === 'clip') {
          s.image = mediaUrl(v, d.file, ev.seq); s.imageSeq = ev.seq; s.mediaFile = d.file;
          if (d.repaired) s.repaired = true;
        } else if (d.kind === 'audio') { s.audio = d.file; s.hasAudio = true; }
        break;
      }
      case 'render.file': v.renderPass = d.pass_no || v.renderPass + 1; break;
      case 'review.start': ensureRound(v, d.round); break;
      case 'review.frame': {
        const r = ensureRound(v, d.round);
        r.frames.push({ shot: d.shot, file: d.file, url: mediaUrl(v, d.file, ev.seq), at_s: d.at_s });
        break;
      }
      case 'review.contact': { const r = ensureRound(v, d.round); r.contact = mediaUrl(v, d.file, ev.seq); break; }
      case 'review.round': {
        const r = ensureRound(v, d.round);
        r.pass = !!d.pass; r.summary = d.summary || ''; r.issues = Array.isArray(d.issues) ? d.issues : [];
        if (r.pass) v.shots.forEach((s) => { s.flag = null; });
        else r.issues.forEach((i) => { const s = v.shotById[i.shot]; if (s) s.flag = i.problem || 'Reviewer flagged this shot.'; });
        v.final.review_pass = !!d.pass;
        break;
      }
      case 'repair.start': { const r = ensureRound(v, d.round); r.repairFlagged = d.flagged || []; break; }
      case 'repair.prompt': {
        v.prompts.push({ round: d.round, shot: d.shot, kind: d.kind || 'image', old_prompt: d.old_prompt || '', new_prompt: d.new_prompt || '', problem: d.problem || '' });
        const s = v.shotById[d.shot];
        if (s) {
          if (d.kind === 'caption') s.caption = d.new_prompt || s.caption;
          else s.repairNote = d.problem || 'Revised prompt applied.';
        }
        break;
      }
      case 'repair.done': { const r = ensureRound(v, d.round); r.changed = d.changed || []; break; }
      case 'cost.update':
        if (typeof d.spent_usd === 'number') { v.cost.spent = d.spent_usd; v.meta.cost_usd = d.spent_usd; }
        if (typeof d.balance_total === 'number') v.cost.balance = d.balance_total;
        if (d.limit_usd != null) v.cost.limit = d.limit_usd;
        break;
      case 'log.line':
        v.log.push({ ts: ev.ts, stage: d.stage || 'director', message: d.message || '' });
        if (v.log.length > 300) v.log.splice(0, v.log.length - 300);
        break;
      case 'deliver.file':
        v.final.duration_s = d.duration_s ?? v.final.duration_s; v.final.video = d.video || v.final.video;
        v.final.audio = d.audio || v.final.audio; v.final.technical_pass = d.technical_pass ?? null;
        v.deliveredFile = d.file || 'final.mp4'; v.finalUrl = mediaUrl(v, v.deliveredFile, ev.seq);
        break;
      case 'deliver.media':
        v.final.media_url = d.media_url || v.final.media_url; v.meta.media_url = v.final.media_url;
        break;
      case 'run.done': {
        v.status = 'done'; v.outcome = d.outcome || 'warn'; v.title = d.title || v.title; v.meta.title = v.title;
        v.meta.status = 'done'; v.meta.outcome = v.outcome;
        v.final.title = v.title; v.final.duration_s = d.duration_s ?? v.final.duration_s;
        v.final.cost_usd = d.cost_usd ?? v.cost.spent; v.final.media_url = d.media_url ?? v.final.media_url;
        v.final.review_pass = !!d.review_pass; v.final.warnings = Array.isArray(d.warnings) ? d.warnings : [];
        v.final.video = d.video || v.final.video; v.final.audio = d.audio || v.final.audio;
        v.final.rounds = d.rounds ?? v.rounds.length;
        if (typeof d.cost_usd === 'number') v.cost.spent = d.cost_usd;
        v.finalUrl = mediaUrl(v, v.deliveredFile || 'final.mp4', ev.seq);
        v.endedAtTs = ts; v.meta.cost_usd = v.cost.spent; v.meta.media_url = v.final.media_url;
        v.meta.review_pass = v.final.review_pass; v.meta.warnings = v.final.warnings;
        v.meta.duration_s = v.final.duration_s;
        closeActivePhases(v, 'done');
        break;
      }
      case 'run.error':
        v.status = 'failed'; v.outcome = 'failed'; v.error = d.message || 'The run failed.';
        v.meta.status = 'failed'; v.meta.outcome = 'failed'; v.meta.error = v.error;
        if (typeof d.spent_usd === 'number') v.cost.spent = d.spent_usd;
        v.endedAtTs = ts; closeActivePhases(v, 'failed');
        break;
      case 'run.stopped':
        v.status = 'stopped'; v.outcome = 'stopped'; v.meta.status = 'stopped'; v.meta.outcome = 'stopped';
        if (typeof d.spent_usd === 'number') v.cost.spent = d.spent_usd;
        v.endedAtTs = ts; closeActivePhases(v, 'stopped');
        break;
      default: break;
    }
  }

  // ---------- top bar and routing ----------
  const BRAND_MARK = '<svg class="brand__mark" viewBox="0 0 64 64" aria-hidden="true"><rect width="64" height="64" rx="12" fill="#17161a" stroke="#e8a33d" stroke-width="3"/><rect x="12" y="17" width="40" height="30" rx="3" fill="none" stroke="#e8a33d" stroke-width="3"/><path d="M27 23l14 9-14 9z" fill="#f0e9db"/></svg>';

  function topbarHtml() {
    const runner = app.mode === 'runner';
    const name = app.route.name;
    const isView = name === 'view';
    const brandHref = b(runner && !isView ? '/' : '/runs');
    let nav = '';
    if (isView) nav = '<nav class="nav" aria-label="Main"><a class="nav__link" href="' + b('/runs') + '" data-link>All runs</a></nav>';
    else if (runner) nav = '<nav class="nav" aria-label="Main"><a class="nav__link" href="' + b('/') + '" data-link ' + (name === 'studio' ? 'aria-current="page"' : '') + '>Studio</a><a class="nav__link" href="' + b('/runs') + '" data-link ' + (name === 'runs' ? 'aria-current="page"' : '') + '>Runs</a></nav>';
    else nav = '<nav class="nav" aria-label="Main"><a class="nav__link" href="' + b('/runs') + '" data-link ' + (name === 'runs' ? 'aria-current="page"' : '') + '>Runs</a></nav>';
    let account = '';
    if (runner && !isView) {
      if (app.session.authenticated) {
        const u = app.session.user || {};
        const bal = app.session.balance;
        const quota = app.session.quota;
        account = '<div class="account">' + (u.picture ? '<img class="account__avatar" src="' + esc(u.picture) + '" alt="">' : '') +
          '<span class="account__name">' + esc(u.name || 'Signed in') + '</span>' +
          (bal ? '<span class="account__balance">' + fmtBalance(bal.total) + ' balance</span>' : '') +
          (quota && quota.max_runs ? '<span class="account__balance">' + Math.max(0, quota.max_runs - quota.used_runs) + ' runs left today</span>' : '') +
          '<button class="btn btn--ghost btn--small" type="button" data-action="logout">Sign out</button></div>';
      } else if (name === 'studio') {
        account = '<div class="account"><a class="btn btn--primary btn--small" href="' + b('/api/auth/login') + '">Sign in with Pollinations</a></div>';
      }
    }
    return '<div class="topbar__inner"><a class="brand" href="' + brandHref + '" data-link aria-label="KinoProof Studio home">' + BRAND_MARK + 'KinoProof<span class="brand__sub">Studio</span></a>' + nav + account + '</div>';
  }
  function renderTopbar() { const el = $('#topbar'); if (el) el.innerHTML = topbarHtml(); }

  function footHtml() {
    return '<footer class="foot"><span>KinoProof Studio by GekkeTovie</span><a href="https://github.com/GekkeTovie/kinoproof" rel="noopener">Source on GitHub</a><span>Built for Pollinations quest #22497. Images and narration use Pollinations quest credit.</span></footer>';
  }

  function cleanupRun() {
    if (app.es) { try { app.es.close(); } catch (e) { /* ignore */ } app.es = null; }
    clearTimers();
    clearPoll();
    app.meta = null; app.view = null; app.source = null; app.live = false; app.freshSeq = 0;
    app.replaying = false; app.replayEvents = []; app.replayIndex = 0; app.events = [];
    app.run = null; app.stopping = false; app.stopError = null; app.submitting = false;
    app.editing = false; app.editingPlan = null; app.editBusy = false; app.editError = null;
    app.publishBusy = false; app.publishNotice = null; app.publishError = null; app.versions = null;
  }
  function clearTimers() { app.timers.forEach((t) => clearTimeout(t)); app.timers = []; }
  function clearPoll() { if (app.pollTimer) { clearInterval(app.pollTimer); app.pollTimer = null; } }

  function navigate(url) {
    try { history.pushState({}, '', url); } catch (e) { location.href = url; return; }
    closeLightbox();
    onRoute();
  }

  async function onRoute() {
    closeLightbox();
    cleanupRun();
    let path = location.pathname.replace(/\/+$/, '') || '/';
    if (BASE && (path === BASE || path.startsWith(BASE + '/'))) path = path.slice(BASE.length) || '/';
    if (path === '/runs' || path === '/gallery') app.route = { name: 'runs', token: null };
    else if (path.startsWith('/v/')) app.route = { name: 'view', token: path.slice(3).split('/')[0] };
    else app.route = { name: 'studio', token: null };
    renderTopbar();
    if (app.route.name === 'runs') await renderRunsRoute();
    else if (app.route.name === 'view') await openViewer(app.route.token);
    else if (app.mode === 'runner' && app.session.authenticated) {
      if (await resumeStudioRun()) return;
      renderStudioRoute();
    }
    else if (app.mode === 'runner') renderStudioRoute();
    else await renderStaticHome();
  }

  // Reconnect to the live run on reload, so a viewer never loses the stage.
  async function resumeStudioRun() {
    let saved = null;
    try { saved = sessionStorage.getItem('kp_last_run'); } catch (e) { /* ignore */ }
    try {
      const data = await api('/api/runs');
      const rows = data.runs || [];
      const active = rows.find((r) => r.status === 'running' || r.status === 'queued');
      const row = active || (saved ? rows.find((r) => r.id === saved) : null);
      if (!row) {
        if (saved) { try { sessionStorage.removeItem('kp_last_run'); } catch (e) { /* ignore */ } }
        return false;
      }
      startDirectorRun(row, active ? 'Reconnected to the live run.' : '');
      return true;
    } catch (e) { return false; }
  }

  // ---------- studio view ----------
  function callSheetHtml() {
    const f = app.form;
    const voices = (app.config && app.config.voices) || VOICES_FALLBACK;
    const active = app.run && app.view && !isTerminal(app.view.status);
    const finished = app.run && app.view && isTerminal(app.view.status);
    const disabled = app.submitting || !!app.run ? ' disabled' : '';
    const shotOpts = [2, 3, 4, 5].map((n) => '<option value="' + n + '"' + (Number(f.shots) === n ? ' selected' : '') + '>' + n + '</option>').join('');
    const voiceOpts = voices.map((v) => '<option value="' + esc(v) + '"' + (f.voice === v ? ' selected' : '') + '>' + esc(v) + '</option>').join('');
    const repairOpts = [0, 1, 2, 3, 4].map((n) => '<option value="' + n + '"' + (Number(f.max_repairs) === n ? ' selected' : '') + '>' + n + '</option>').join('');
    const costOpts = ['0.05', '0.10', '0.15', '0.25', '0.35', '0.50'].map((v) => '<option value="' + v + '"' + (Number(f.max_cost) === Number(v) ? ' selected' : '') + '>$' + v + '</option>').join('');
    let note = '';
    if (app.formError) note = '<p class="form__notice form__notice--error" role="alert">' + esc(app.formError) + '</p>';
    else if (active) note = '<p class="form__notice form__notice--info">A run is in progress on the stage. You can stop it from the run header.</p>';
    else if (finished) note = '<p class="form__notice form__notice--info">The last run is finished. Use Run again on the final cut, or wait and start a new brief below.</p>';
    return '<aside class="panel call-sheet" aria-labelledby="call-sheet-title">' +
      '<h2 id="call-sheet-title">Call sheet</h2>' +
      '<p class="call-sheet__lead">Write the brief. KinoProof plans, generates, edits, reviews and repairs the cut in the open.</p>' +
      '<form class="form" id="run-form" novalidate>' +
      '<div class="field"><label for="f-prompt">Prompt</label>' +
      '<textarea class="textarea" id="f-prompt" name="prompt" maxlength="500" placeholder="A 15-second narrated mini-documentary about how a lighthouse guides ships through fog at night." required>' + esc(f.prompt) + '</textarea>' +
      '<div class="char-count"><span id="char-count">' + f.prompt.length + '</span> / 500</div></div>' +
      '<div class="field"><label for="f-title">Title <span class="field__hint">(optional)</span></label>' +
      '<input class="input" id="f-title" name="title" maxlength="80" value="' + esc(f.title) + '" placeholder="Let the director name it"></div>' +
      '<div class="field-row"><div class="field"><label for="f-shots">Shots</label><select class="select" id="f-shots" name="shots">' + shotOpts + '</select></div>' +
      '<div class="field"><label for="f-voice">Voice</label><select class="select" id="f-voice" name="voice">' + voiceOpts + '</select></div></div>' +
      '<div class="field-row"><div class="field"><label for="f-seed">Seed</label><input class="input" id="f-seed" name="seed" type="number" min="0" max="2147483647" step="1" value="' + esc(f.seed) + '"></div>' +
      '<div class="field"><label for="f-repairs">Max repairs</label><select class="select" id="f-repairs" name="max_repairs">' + repairOpts + '</select></div></div>' +
      '<div class="field"><label for="f-cost">Cost limit (USD)</label><select class="select" id="f-cost" name="max_cost">' + costOpts + '</select>' +
      '<span class="field__hint">Hard stop for this run. Uses your Pollinations quest credit; no paid video clips or music.</span></div>' +
      note +
      '<button class="btn btn--primary btn--wide" type="submit"' + disabled + '>' + (app.submitting ? 'Starting run…' : 'Start run') + '</button>' +
      '<p class="form__foot">Runs are saved in the studio. Anyone with the viewer link can watch, read-only and without an account.</p>' +
      '</form></aside>';
  }

  function stageHtml() {
    const v = app.view;
    if (!v) return emptyStageHtml();
    const parts = [];
    parts.push(runHeadHtml(v, app.meta || v.meta));
    parts.push(phaseBarHtml(v));
    parts.push(statusNoticeHtml(v));
    if (v.status === 'done' && v.finalUrl) parts.push(finalHtml(v));
    if (app.editing && app.run && isTerminal(v.status)) parts.push(editPanelHtml(v));
    parts.push(storyboardHtml(v));
    parts.push(workbenchHtml(v));
    return parts.join('');
  }

  function emptyStageHtml() {
    return '<section class="panel empty-stage" aria-labelledby="empty-title">' +
      '<h2 id="empty-title">The cutting room is quiet.</h2>' +
      '<p>Write a brief in the call sheet and start a run. Every shot, vision review, repair and the final cut will appear here while it happens.</p>' +
      '<div class="empty-stage__actions"><a class="btn btn--ghost" href="' + b('/runs') + '" data-link>See previous cuts</a></div>' +
      '</section>';
  }

  function outcomeInfo(row) {
    if (row.status === 'queued') return { label: 'Queued', tone: 'idle' };
    if (row.status === 'running') return { label: 'Live now', tone: 'work' };
    if (row.status === 'stopped') return { label: 'Stopped', tone: 'idle' };
    if (row.status === 'failed') return { label: 'Failed', tone: 'fail' };
    if (row.outcome === 'pass') return { label: 'Vision passed', tone: 'pass' };
    if (row.outcome === 'warn') return { label: 'Delivered with warnings', tone: 'warn' };
    return { label: row.outcome || row.status || 'Done', tone: 'idle' };
  }

  function viewerLink() {
    if (app.run && app.run.viewUrl) return new URL(b(app.run.viewUrl), location.origin).href;
    if (app.route.name === 'view' && app.route.token) return location.origin + b('/v/' + app.route.token);
    return location.href;
  }

  function runHeadHtml(v, meta) {
    const oi = outcomeInfo({ status: v.status, outcome: v.outcome });
    const title = v.title || meta.title || (v.status === 'queued' ? 'Queued for the cutting room' : v.status === 'running' ? 'Planning the cut' : 'Untitled run');
    const chips = [];
    if (v.status === 'running') chips.push('<span class="chip chip--work" id="run-clock"><span class="chip__pulse" aria-hidden="true"></span>Live ' + (v.startedAtTs ? fmtClock(Math.max(0, (Date.now() - v.startedAtTs) / 1000)) : '0:00') + '</span>');
    else chips.push('<span class="chip chip--' + oi.tone + '">' + (oi.tone === 'work' ? '<span class="chip__pulse" aria-hidden="true"></span>' : '') + esc(oi.label) + '</span>');
    if (v.status === 'done' && v.outcome === 'pass') chips.push('<span class="chip chip--pass">Vision sign-off passed</span>');
    if (v.shots.length) chips.push('<span class="chip chip--idle">' + v.shots.length + ' shots</span>');
    if (v.options.voice) chips.push('<span class="chip chip--idle">Voice ' + esc(v.options.voice) + '</span>');
    if (v.cost.limit != null) chips.push('<span class="chip chip--idle">Limit ' + fmtCost(v.cost.limit) + '</span>');
    if ((meta.version || 1) > 1) chips.push('<span class="chip chip--idle">Version ' + esc(meta.version) + '</span>');
    const versionLinks = (app.versions && app.versions.length > 1)
      ? '<nav class="version-links" aria-label="Versions">' + app.versions.map((vr) =>
          '<a class="version-link" href="' + esc(b(vr.view_url)) + '" data-link' + (Number(vr.version) === Number(meta.version || 1) ? ' aria-current="true"' : '') + '>' +
          'Version ' + esc(vr.version) + (vr.status && isTerminal(vr.status) ? '' : ' · ' + esc(vr.status || '')) + '</a>').join('') + '</nav>'
      : '';
    const actions = [];
    if (app.mode === 'runner' && app.run) {
      if (v.status === 'queued' || v.status === 'running') {
        actions.push('<button class="btn btn--danger btn--small" type="button" data-action="stop-run"' + (app.stopping ? ' disabled' : '') + '>' + (app.stopping ? 'Stopping…' : 'Stop run') + '</button>');
      }
      actions.push('<button class="btn btn--small" type="button" data-action="copy-link" data-url="' + esc(b(app.run.viewUrl)) + '">Copy viewer link</button>');
      actions.push('<a class="btn btn--ghost btn--small" href="' + esc(b(app.run.viewUrl)) + '" data-link>Open viewer</a>');
      if (isTerminal(v.status)) actions.push('<button class="btn btn--primary btn--small" type="button" data-action="run-again">Run again</button>');
    } else if (app.source === 'viewer') {
      if (app.replaying) actions.push('<button class="btn btn--small" type="button" data-action="skip-replay">Skip to end</button>');
      else if (isTerminal(v.status) && app.events.length > 1) actions.push('<button class="btn btn--small" type="button" data-action="replay">Replay progress</button>');
      actions.push('<button class="btn btn--ghost btn--small" type="button" data-action="copy-link" data-url="' + esc(location.pathname) + '">Copy viewer link</button>');
    }
    const stopErr = app.stopError ? '<p class="form__notice form__notice--error" role="alert">' + esc(app.stopError) + '</p>' : '';
    return '<header class="run-head"><div class="run-head__main">' +
      '<h1 class="run-head__title">' + esc(title) + '</h1>' +
      (v.prompt ? '<p class="run-head__prompt">' + esc(v.prompt) + '</p>' : '') +
      '<div class="run-head__meta">' + chips.join('') + '</div>' + versionLinks + stopErr + '</div>' +
      (actions.length ? '<div class="run-head__actions">' + actions.join('') + '</div>' : '') +
      '</header>';
  }

  function phaseTimeText(p) {
    if (!p) return '—';
    if (p.status === 'active' && p.activeStartTs) return fmtClock((Date.now() - p.activeStartTs) / 1000);
    if (p.status === 'done') return fmtClock(p.seconds || 0);
    if (p.status === 'failed' || p.status === 'stopped') return p.seconds ? fmtClock(p.seconds) : '—';
    return '—';
  }
  function phaseBarHtml(v) {
    const done = v.status === 'done';
    const items = PHASES.map((name) => {
      const p = v.phases[name] || { status: 'pending', seconds: 0, activeStartTs: null };
      let cls = 'phase';
      let stateLabel = 'Waiting';
      if (p.status === 'active') { cls += ' phase--active'; stateLabel = 'Now'; }
      else if (p.status === 'done') {
        cls += ' phase--done'; stateLabel = 'Done';
        if (name === 'repair' && !p.seconds && done) { cls += ' phase--skipped'; stateLabel = 'Not needed'; }
      } else if (p.status === 'failed') { cls += ' phase--failed'; stateLabel = 'Failed'; }
      else if (p.status === 'stopped') { cls += ' phase--failed'; stateLabel = 'Stopped'; }
      else if (done) { stateLabel = 'Not needed'; cls += ' phase--skipped'; }
      return '<li class="' + cls + '" data-phase="' + name + '"><span class="phase__name">' + PHASE_LABEL[name] + '</span>' +
        '<span class="phase__time" data-phase-time="' + name + '">' + phaseTimeText(p) + '</span>' +
        '<span class="phase__state">' + stateLabel + '</span></li>';
    }).join('');
    return '<section class="phase-strip" aria-label="Production phases"><ol class="phase-list">' + items + '</ol></section>';
  }

  function statusNoticeHtml(v) {
    if (v.status === 'failed') {
      const actions = [];
      if (app.source === 'director' && app.run) actions.push('<button class="btn btn--primary btn--small" type="button" data-action="run-again">Run again</button>');
      if (app.run || app.route.name === 'view') actions.push('<button class="btn btn--small" type="button" data-action="copy-link" data-url="' + esc(viewerLink()) + '">Copy viewer link</button>');
      return '<div class="notice notice--error" role="alert"><h2>The run stopped before delivery</h2>' +
        '<p>' + esc(v.error || v.meta.error || 'The pipeline exited with an error.') + '</p>' +
        '<p>No video was delivered for this run.</p>' +
        (actions.length ? '<div class="notice__actions btn-row">' + actions.join('') + '</div>' : '') + '</div>';
    }
    if (v.status === 'stopped') {
      const spent = v.cost.spent != null ? ' Cost spent: ' + fmtCost(v.cost.spent) + '.' : '';
      const actions = [];
      if (app.source === 'director' && app.run) actions.push('<button class="btn btn--primary btn--small" type="button" data-action="run-again">Run again</button>');
      if (app.run || app.route.name === 'view') actions.push('<button class="btn btn--small" type="button" data-action="copy-link" data-url="' + esc(viewerLink()) + '">Copy viewer link</button>');
      return '<div class="notice notice--warn" role="status"><h2>Run stopped</h2>' +
        '<p>The director stopped this run before delivery.' + spent + '</p>' +
        (actions.length ? '<div class="notice__actions btn-row">' + actions.join('') + '</div>' : '') + '</div>';
    }
    if (v.status === 'queued') {
      return '<div class="notice" role="status"><p>This run is in the queue. It starts when the studio worker is free.</p></div>';
    }
    return '';
  }

  function shotPlaceholderText(s) {
    switch (s.status) {
      case 'planned': return 'Waiting for its turn';
      case 'image-generating': return s.fallback ? 'Primary model failed. Generating with the fallback model…' : 'Generating the image…';
      case 'image-ready': return 'Image ready';
      case 'audio-generating': return 'Generating narration…';
      case 'audio-ready': return 'Voice ready';
      case 'composing': return 'Editing in FFmpeg…';
      case 'composed': return 'Shot edited';
      case 'repairing': return 'Regenerating with the revised prompt…';
      case 'repaired': return 'Repaired shot ready';
      default: return 'Waiting';
    }
  }

  function storyboardHtml(v) {
    if (!v.shots.length) {
      return '<section class="storyboard-wrap" aria-labelledby="sb-title"><div class="panel__head"><h2 id="sb-title">Storyboard</h2><span class="panel__note">Waiting for the cut plan</span></div>' +
        '<div class="panel"><p class="round-empty">' + (v.status === 'queued' ? 'The run is queued. The storyboard appears as soon as the director has written the cut plan.' : 'The director is planning the shots. Cards appear here as soon as plan.json is ready.') + '</p></div></section>';
    }
    const cards = v.shots.map((s, i) => {
      const st = STATUS[s.status] || { label: s.status || 'Planned', tone: 'idle' };
      const hasImage = !!s.image;
      const fresh = s.imageSeq && s.imageSeq === app.freshSeq;
      const frame = hasImage
        ? '<img class="shot__img" src="' + esc(s.image) + '" alt="' + esc(s.caption || s.narration || ('Shot ' + s.id)) + '" loading="lazy"' + (fresh ? ' data-fresh="1"' : '') + '>'
        : '<div class="shot__placeholder' + (st.tone === 'work' ? ' shot__placeholder--work' : st.tone === 'repair' ? ' shot__placeholder--repair' : '') + '">' + esc(shotPlaceholderText(s)) + '</div>';
      const cls = 'shot' + (s.status === 'repairing' ? ' shot--repairing' : '') + ((s.flag && s.status !== 'repaired') ? ' shot--flagged' : '');
      const flag = s.flag ? '<p class="shot__flag">Review note: ' + esc(s.flag) + '</p>' : '';
      const repair = s.repairNote && s.repaired ? '<p class="shot__repair">Repaired from reviewer note: ' + esc(s.repairNote) + '</p>' : '';
      const foot = [];
      if (s.planned_seconds != null) foot.push('<span>Plan ' + fmtSecs(s.planned_seconds, 0) + '</span>');
      if (s.render_seconds != null) foot.push('<span>Cut ' + fmtSecs(s.render_seconds, 1) + '</span>');
      if (s.hasAudio) foot.push('<span>Voice ready</span>');
      if (s.repaired) foot.push('<span>Regenerated once</span>');
      return '<article class="' + cls + '" aria-label="Shot ' + (i + 1) + '">' +
        '<div class="shot__bar"><span class="shot__id">Shot ' + String(i + 1).padStart(2, '0') + ' <span aria-hidden="true">/</span> ' + esc(s.id) + '</span>' +
        '<span class="chip chip--' + st.tone + '">' + (st.tone === 'work' ? '<span class="chip__pulse" aria-hidden="true"></span>' : '') + esc(st.label) + '</span></div>' +
        '<div class="shot__frame">' + frame + '</div>' +
        '<div class="shot__body"><p class="shot__narration">' + esc(s.narration || 'Narration arrives with the cut plan.') + '</p>' +
        (s.caption ? '<p class="shot__caption"><span>Caption</span> ' + esc(s.caption) + '</p>' : '') +
        flag + repair +
        (foot.length ? '<div class="shot__foot">' + foot.join('') + '</div>' : '') +
        '</div></article>';
    }).join('');
    return '<section class="storyboard-wrap" aria-labelledby="sb-title"><div class="panel__head"><h2 id="sb-title">Storyboard</h2>' +
      '<span class="panel__note">' + v.shots.length + ' shots in shooting order from plan.json</span></div>' +
      '<div class="storyboard">' + cards + '</div></section>';
  }

  function workbenchHtml(v) {
    const review = '<section class="panel" aria-labelledby="review-title"><div class="panel__head"><h2 id="review-title">Vision review</h2>' +
      '<span class="panel__note">' + (v.rounds.length ? v.rounds.length + (v.rounds.length === 1 ? ' round' : ' rounds') : 'No review yet') + '</span></div>' + reviewHtml(v) + '</section>';
    const logCost = '<section class="panel" aria-labelledby="log-title"><div class="panel__head"><h2 id="log-title">Cost and log</h2>' +
      '<span class="panel__note">' + v.log.length + ' lines</span></div>' + costHtml(v) +
      '<div class="log" id="run-log" role="log" aria-label="Director log" tabindex="0">' + logHtml(v) + '</div></section>';
    return '<div class="workbench">' + review + logCost + '</div>';
  }

  function reviewHtml(v) {
    if (!v.rounds.length) {
      return '<p class="round-empty">No review yet. The vision model looks at frames extracted from the rendered MP4, not at the source images.</p>';
    }
    return v.rounds.map((r) => {
      let chip;
      if (r.pass === true) chip = '<span class="chip chip--pass">Passed</span>';
      else if (r.pass === false) chip = '<span class="chip chip--fail">Needs repair</span>';
      else chip = '<span class="chip chip--review"><span class="chip__pulse" aria-hidden="true"></span>Reviewing</span>';
      const frames = r.frames.length
        ? '<div class="frames">' + r.frames.map((f) => {
            const cap = 'Shot ' + f.shot + ' review frame at ' + fmtSecs(f.at_s, 1);
            return '<figure class="frame"><img src="' + esc(f.url) + '" alt="' + esc(cap) + '" loading="lazy" data-action="zoom" data-src="' + esc(f.url) + '" data-caption="' + esc(cap) + '">' +
              '<figcaption><span>Shot ' + esc(f.shot) + '</span><span>' + (f.at_s != null ? fmtSecs(f.at_s, 1) : '') + '</span></figcaption></figure>';
          }).join('') + '</div>'
        : '';
      const issues = r.issues.length
        ? '<div class="issues">' + r.issues.map((i) => '<div class="issue"><div class="issue__head">Shot ' + esc(i.shot || 'unknown') + ', ' + esc(KIND_LABEL[i.kind] || i.kind || 'issue') + '</div>' +
            '<p class="issue__problem">' + esc(i.problem || '') + '</p></div>').join('') + '</div>'
        : '';
      const prompts = v.prompts.filter((p) => p.round === r.round);
      const promptHtml = prompts.length
        ? '<div class="prompts">' + prompts.map((p) => {
            const oldText = p.old_prompt ? esc(p.old_prompt) : 'No earlier prompt was recorded.';
            const newText = p.new_prompt ? esc(p.new_prompt) : 'The reviewer returned no new prompt.';
            return '<div class="prompt-change"><div class="prompt-change__head">Prompt change for shot ' + esc(p.shot) + (p.kind === 'caption' ? ' (caption)' : '') + '</div>' +
              (p.problem ? '<p class="review-round__summary">Reviewer note: ' + esc(p.problem) + '</p>' : '') +
              '<div class="prompt-change__grid"><div class="prompt-change__col"><span class="prompt-change__label">Before</span><div class="prompt-change__text">' + oldText + '</div></div>' +
              '<div class="prompt-change__col prompt-change__col--new"><span class="prompt-change__label">After</span><div class="prompt-change__text">' + newText + '</div></div></div></div>';
          }).join('') + '</div>'
        : '';
      return '<article class="review-round"><div class="review-round__head"><h3 class="review-round__title">Review round ' + r.round + '</h3>' + chip + '</div>' +
        (r.summary ? '<p class="review-round__summary">' + esc(r.summary) + '</p>' : '') + frames + issues + promptHtml + '</article>';
    }).join('');
  }

  function costHtml(v) {
    const spent = v.cost.spent;
    const limit = v.cost.limit;
    const balance = v.cost.balance;
    const pct = spent != null && limit ? Math.max(0, Math.min(1, Number(spent) / Number(limit))) : 0;
    const over = spent != null && limit != null && Number(spent) > Number(limit);
    const sub = (balance != null && app.source === 'director') ? 'Balance left ' + fmtBalance(balance) : (spent == null ? 'Cost appears after the first paid call' : 'Spent from the Pollinations balance');
    const label = 'Cost used ' + (spent == null ? 'unknown' : fmtCost(spent)) + ' of ' + (limit == null ? 'no limit' : fmtCost(limit));
    return '<div class="cost"><div class="cost__row"><span class="cost__spent">' + (spent == null ? '—' : fmtCost(spent)) + '</span>' +
      '<span class="cost__limit">' + (limit != null ? 'limit ' + fmtCost(limit) : 'no limit') + '</span></div>' +
      '<p class="cost__sub">' + esc(sub) + '</p>' +
      '<div class="meter' + (over ? ' meter--over' : '') + '" role="img" aria-label="' + esc(label) + '"><div class="meter__fill" style="--pct:' + pct.toFixed(3) + '"></div></div></div>';
  }

  function logClass(stage) {
    if (stage === 'review') return ' log__line--review';
    if (stage === 'repair') return ' log__line--repair';
    if (stage === 'compose') return ' log__line--compose';
    if (stage === 'deliver') return ' log__line--deliver';
    return '';
  }
  function logHtml(v) {
    if (!v.log.length) return '<span class="log-empty">The director log will appear here.</span>';
    return v.log.map((l) => '<div class="log__line' + logClass(l.stage) + '"><span class="log__time">' + esc(hhmmss(l.ts)) + '</span>' +
      '<span class="log__stage">[' + esc(l.stage) + ']</span><span class="log__msg">' + esc(l.message) + '</span></div>').join('');
  }

  function finalHtml(v) {
    const f = v.final;
    const video = f.video || {};
    const audio = f.audio;
    const title = f.title || v.title || 'Final cut';
    const warn = (f.warnings || []).length
      ? '<div class="final__warn"><strong>Open warnings</strong><ul>' + f.warnings.map((w) => '<li>' + esc(w) + '</li>').join('') + '</ul></div>'
      : '';
    const poster = (v.shots[0] && v.shots[0].image) ? ' poster="' + esc(v.shots[0].image) + '"' : '';
    const specs = [];
    specs.push('<dt>Duration</dt><dd>' + fmtSecs(f.duration_s, 1) + '</dd>');
    if (video.width) specs.push('<dt>Resolution</dt><dd>' + video.width + ' × ' + video.height + '</dd>');
    if (video.codec) specs.push('<dt>Video codec</dt><dd>' + esc(video.codec) + (video.pix_fmt ? ', ' + esc(video.pix_fmt) : '') + '</dd>');
    if (audio && audio.codec) specs.push('<dt>Audio codec</dt><dd>' + esc(audio.codec) + (audio.sample_rate ? ', ' + esc(audio.sample_rate) + ' Hz' : '') + '</dd>');
    specs.push('<dt>Cost</dt><dd>' + fmtCost(f.cost_usd != null ? f.cost_usd : v.cost.spent) + '</dd>');
    specs.push('<dt>Vision review</dt><dd>' + (f.review_pass ? 'Passed' : 'Delivered with warnings') + (f.rounds ? ' in ' + f.rounds + (f.rounds === 1 ? ' round' : ' rounds') : '') + '</dd>');
    if (f.media_url) specs.push('<dt>Media link</dt><dd><a href="' + esc(f.media_url) + '" rel="noopener" target="_blank">' + esc(f.media_url) + '</a></dd>');
    const actions = [];
    const director = app.source === 'director' && app.run;
    if (director && f.review_pass && !v.meta.published) actions.push('<button class="btn btn--primary" type="button" data-action="publish-run"' + (app.publishBusy ? ' disabled' : '') + '>' + (app.publishBusy ? 'Publishing…' : 'Publish to gallery') + '</button>');
    if (director) actions.push('<button class="btn" type="button" data-action="edit-run"' + (app.editing ? ' disabled' : '') + '>Edit and re-render</button>');
    if (director) actions.push('<button class="btn" type="button" data-action="run-again">Run again</button>');
    actions.push('<button class="btn" type="button" data-action="copy-link" data-url="' + esc(app.run ? b(app.run.viewUrl) : location.pathname) + '">Copy viewer link</button>');
    if (f.media_url) actions.push('<button class="btn btn--ghost" type="button" data-action="copy-text" data-url="' + esc(f.media_url) + '">Copy media link</button>');
    if (director) actions.push('<a class="btn btn--ghost" href="' + esc(b(app.run.viewUrl)) + '" data-link>Open viewer</a>');
    if (director && v.meta.published) actions.push('<a class="btn btn--ghost" href="' + b('/runs') + '" data-link>In the gallery</a>');
    const warnNote = f.review_pass ? '' : '<p class="panel__note">The vision reviewer did not pass every check. The warnings are listed in full.</p>';
    const pubNotice = app.publishNotice ? '<p class="form__notice form__notice--info" role="status">' + esc(app.publishNotice) + '</p>' : '';
    const pubError = app.publishError ? '<p class="form__notice form__notice--error" role="alert">' + esc(app.publishError) + '</p>' : '';
    return '<section class="panel final" aria-labelledby="final-title"><div class="panel__head"><h2 id="final-title">Final cut</h2><span class="panel__note">' + esc(title) + '</span></div>' +
      '<div class="final__video-wrap"><video class="final__video" controls playsinline preload="metadata"' + poster + ' src="' + esc(v.finalUrl) + '"></video></div>' + warnNote + warn +
      '<div class="final__grid"><dl class="specs">' + specs.join('') + '</dl><div class="final__actions">' + actions.join('') + pubNotice + pubError + '</div></div></section>';
  }

  function editPanelHtml(v) {
    const idMap = {};
    ((app.editingPlan && app.editingPlan.shots) || []).forEach((s) => { idMap[s.id] = s; });
    const costOpts = ['0.05', '0.10', '0.15', '0.25', '0.35', '0.50'].map((c) =>
      '<option value="' + c + '"' + (Number(v.cost.limit || 0.25) === Number(c) ? ' selected' : '') + '>$' + c + '</option>').join('');
    const error = app.editError ? '<p class="form__notice form__notice--error" role="alert">' + esc(app.editError) + '</p>' : '';
    const shots = v.shots.map((s, i) => {
      const planShot = idMap[s.id] || {};
      const seconds = s.planned_seconds != null ? s.planned_seconds : (s.render_seconds != null ? s.render_seconds : 4);
      return '<fieldset class="edit-shot"><legend>Shot ' + (i + 1) + ' · ' + esc(s.id) + '</legend>' +
        '<div class="field-row"><div class="field"><label for="ed-cap-' + esc(s.id) + '">Caption</label>' +
        '<input class="input" id="ed-cap-' + esc(s.id) + '" name="cap-' + esc(s.id) + '" maxlength="80" value="' + esc(s.caption || '') + '"></div>' +
        '<div class="field"><label for="ed-sec-' + esc(s.id) + '">Seconds</label>' +
        '<input class="input" id="ed-sec-' + esc(s.id) + '" name="sec-' + esc(s.id) + '" type="number" min="1" max="10" step="0.5" value="' + esc(seconds) + '"></div></div>' +
        '<div class="field"><label for="ed-nar-' + esc(s.id) + '">Narration</label>' +
        '<textarea class="textarea textarea--short" id="ed-nar-' + esc(s.id) + '" name="nar-' + esc(s.id) + '" maxlength="300" rows="2">' + esc(s.narration || '') + '</textarea></div>' +
        '<div class="field"><label for="ed-prm-' + esc(s.id) + '">Image prompt</label>' +
        '<textarea class="textarea textarea--short" id="ed-prm-' + esc(s.id) + '" name="prm-' + esc(s.id) + '" maxlength="1000" rows="3">' + esc(planShot.image_prompt || '') + '</textarea></div>' +
        '</fieldset>';
    }).join('');
    return '<section class="panel edit-panel" aria-labelledby="edit-title"><div class="panel__head"><h2 id="edit-title">Edit cut sheet</h2>' +
      '<span class="panel__note">Renders a new version. Version ' + esc(v.meta.version || 1) + ' stays as it is.</span></div>' +
      '<p class="panel__note">Change the title, captions, narration, shot length or image prompt. The new version keeps its own cost limit and the review runs again.</p>' + error +
      '<form class="form" id="edit-form" novalidate>' +
      '<div class="field-row"><div class="field"><label for="ed-title">Title</label>' +
      '<input class="input" id="ed-title" name="title" maxlength="80" value="' + esc(v.title || v.meta.title || '') + '"></div>' +
      '<div class="field"><label for="ed-cost">Cost limit (USD)</label><select class="select" id="ed-cost" name="max_cost">' + costOpts + '</select></div></div>' +
      '<div class="edit-grid">' + shots + '</div>' +
      '<div class="btn-row"><button class="btn btn--primary" type="submit"' + (app.editBusy ? ' disabled' : '') + '>' + (app.editBusy ? 'Queueing new version…' : 'Render new version') + '</button>' +
      '<button class="btn btn--ghost" type="button" data-action="cancel-edit">Cancel</button></div></form></section>';
  }

  async function openEditPanel() {
    if (!app.run || app.editBusy) return;
    app.editError = null; app.publishNotice = null; app.publishError = null;
    try {
      const data = await api('/api/runs/' + encodeURIComponent(app.run.id) + '/plan');
      app.editingPlan = data.plan || null; app.editing = true;
      renderStageOnly();
      const form = $('#edit-form'); if (form && form.scrollIntoView) form.scrollIntoView({ block: 'nearest' });
      announce('Edit cut sheet opened.');
    } catch (err) {
      app.editError = err.message || 'The cut plan could not be loaded.';
      renderStageOnly();
    }
  }

  async function submitEdit(e) {
    e.preventDefault();
    if (!app.run || !app.view || app.editBusy) return;
    const form = e.target;
    const fd = new FormData(form);
    const payload = {
      title: String(fd.get('title') || '').trim(), max_cost: Number(fd.get('max_cost') || app.view.cost.limit || 0.25),
      shots: app.view.shots.map((s) => ({
        id: s.id, caption: String(fd.get('cap-' + s.id) ?? ''), narration: String(fd.get('nar-' + s.id) ?? ''),
        seconds: Number(fd.get('sec-' + s.id) || 4), image_prompt: String(fd.get('prm-' + s.id) ?? ''),
      })),
    };
    app.editBusy = true; app.editError = null; renderStageOnly();
    try {
      const data = await api('/api/runs/' + encodeURIComponent(app.run.id) + '/edit', { method: 'POST', body: payload });
      app.editBusy = false; app.editing = false; app.editingPlan = null;
      startDirectorRun(data.run, 'New version queued for render.');
    } catch (err) {
      app.editBusy = false;
      if (err.status === 401) await refreshSession();
      app.editError = err.message || 'The new version could not be queued.';
      renderTopbar(); renderStageOnly();
    }
  }

  async function publishCurrentRun() {
    if (!app.run || app.publishBusy) return;
    app.publishBusy = true; app.publishError = null; app.publishNotice = null; renderStageOnly();
    try {
      const data = await api('/api/runs/' + encodeURIComponent(app.run.id) + '/publish', { method: 'POST', body: '{}' });
      app.publishBusy = false;
      if (app.view && app.view.meta) {
        app.view.meta.published = true; app.view.meta.example_id = data.example_id;
        app.view.meta.published_url = data.view_url;
      }
      app.publishNotice = data.message || (data.already_published ? 'This run is already in the gallery.' : 'Published to the gallery.');
      renderStageOnly(); announce('Published to the gallery.');
    } catch (err) {
      app.publishBusy = false;
      if (err.status === 401) await refreshSession();
      app.publishError = err.message || 'Publishing failed.';
      renderTopbar(); renderStageOnly();
    }
  }

  function stageAfterRender() {
    const log = $('#run-log');
    if (log) log.scrollTop = log.scrollHeight;
  }
  function renderStageOnly() {
    const stage = $('#stage');
    if (!stage || !app.view) return;
    stage.innerHTML = stageHtml();
    stageAfterRender();
  }

  function renderStudioRoute() {
    if (app.mode === 'static') { renderStaticHome(); return; }
    if (!app.session.authenticated) { renderAuthGate(); return; }
    const main = $('#main');
    main.innerHTML = '<div class="shell"><div class="studio-grid">' + callSheetHtml() + '<section id="stage" class="stage" aria-label="Live run">' + stageHtml() + '</section></div></div>' + footHtml();
    stageAfterRender();
  }

  function authNoticeHtml() {
    if (!app.authNotice) return '';
    return '<p class="form__notice form__notice--error auth-card__error" role="alert">' + esc(app.authNotice) + '</p>';
  }
  function renderAuthGate() {
    const main = $('#main');
    main.innerHTML = '<div class="shell"><section class="panel auth-card" aria-labelledby="auth-title">' +
      '<h1 id="auth-title">Sign in, then call the shots.</h1>' +
      '<p>KinoProof Studio directs runs on your own Pollinations balance. Sign in with Pollinations; the studio never asks for an API key in the browser.</p>' +
      '<ul class="auth-card__list">' +
      '<li>Uses Pollinations sign-in with OAuth 2.1 and PKCE, the flow behind Pollinations Pay.</li>' +
      '<li>You approve access, the budget and the expiry on Pollinations. Images and narration use quest credit first.</li>' +
      '<li>Your user key stays on the studio server and goes only to the pipeline process. It never enters a page, event or log.</li>' +
      '<li>Viewer links are public, read-only and need no account.</li>' +
      '</ul>' +
      '<div class="btn-row"><a class="btn btn--primary" href="' + b('/api/auth/login') + '">Sign in with Pollinations</a><a class="btn btn--ghost" href="' + b('/runs') + '" data-link>Watch previous runs</a></div>' +
      authNoticeHtml() +
      '<p class="auth-card__foot">Prefer the command line? Set POLLINATIONS_API_KEY in your shell and run skills/kinoproof/scripts/kinoproof.py. The studio is an alternative front end for the same pipeline.</p>' +
      '</section></div>';
  }

  async function refreshSession() {
    try {
      const data = await api('/api/auth/session');
      app.session = { authenticated: !!data.authenticated, user: data.user || null, balance: data.balance || null, quota: data.quota || null };
    } catch (e) {
      app.session = { authenticated: false, user: null, balance: null, quota: null };
    }
  }

  async function submitRun() {
    if (app.submitting) return;
    const prompt = String(app.form.prompt || '').trim();
    if (prompt.length < 8) { app.formError = 'Describe the film in at least 8 characters.'; renderStudioRoute(); const ta = $('#f-prompt'); if (ta) ta.focus(); return; }
    app.submitting = true; app.formError = null; app.stopError = null;
    renderStudioRoute();
    try {
      const payload = {
        prompt, title: String(app.form.title || '').trim() || null, shots: Number(app.form.shots) || 3,
        voice: app.form.voice || 'nova', seed: Number(app.form.seed) || 0,
        max_repairs: Number(app.form.max_repairs), max_cost: Number(app.form.max_cost),
      };
      const data = await api('/api/runs', { method: 'POST', body: payload });
      startDirectorRun(data.run);
    } catch (err) {
      app.submitting = false;
      if (err.status === 401) { app.formError = 'Your Pollinations sign-in expired. Sign in again.'; await refreshSession(); renderTopbar(); }
      else app.formError = err.message || 'The run could not start.';
      renderTopbar();
      renderStudioRoute();
    }
  }

  function startDirectorRun(runRow, notice) {
    if (app.es) { try { app.es.close(); } catch (e) { /* ignore */ } app.es = null; }
    clearTimers();
    app.meta = normalizeMeta(runRow);
    app.meta.media_base = runRow.media_base || ('/media/' + runRow.id + '/');
    app.view = createView(app.meta);
    // Events from seq 1 rebuild the view; never start in a terminal state from saved meta.
    app.view.status = 'queued'; app.view.outcome = null; app.view.error = null;
    app.source = 'director'; app.live = true; app.freshSeq = 0; app.events = [];
    app.replaying = false; app.submitting = false; app.stopping = false; app.stopError = null; app.formError = null;
    app.editing = false; app.editingPlan = null; app.editBusy = false; app.editError = null;
    app.publishBusy = false; app.publishNotice = null; app.publishError = null; app.versions = runRow.versions || null;
    app.run = { id: runRow.id, viewUrl: runRow.view_url, token: runRow.token };
    try { sessionStorage.setItem('kp_last_run', runRow.id); } catch (e) { /* ignore */ }
    renderTopbar(); renderStudioRoute();
    connectSSE('/api/runs/' + encodeURIComponent(runRow.id) + '/stream', 'director');
    api('/api/runs/' + encodeURIComponent(runRow.id)).then((full) => {
      if (app.run && app.run.id === runRow.id && full && Array.isArray(full.versions)) {
        app.versions = full.versions;
        if (app.view) renderStageOnly();
      }
    }).catch(() => { /* optional */ });
    announce(notice !== undefined ? notice : 'Run queued.');
  }

  // ---------- SSE and live events ----------
  function connectSSE(url, source) {
    if (app.es) { try { app.es.close(); } catch (e) { /* ignore */ } }
    const es = new EventSource(b(url));
    app.es = es;
    es.onmessage = (msg) => {
      let ev;
      try { ev = JSON.parse(msg.data); } catch (e) { return; }
      if (source !== app.source) return;
      handleLiveEvent(ev);
    };
    es.onerror = () => {
      if (app.es !== es) return;
      if (!app.view || isTerminal(app.view.status)) { try { es.close(); } catch (e) { /* ignore */ } app.es = null; return; }
      // Otherwise EventSource reconnects by itself and sends Last-Event-ID.
    };
  }

  function handleLiveEvent(ev) {
    if (!app.view) return;
    if (ev.seq && ev.seq <= app.view.lastSeq) return;
    app.events.push(ev);
    applyEvent(app.view, ev);
    app.freshSeq = ev.seq || 0;
    if (ev.type === 'phase.start') announce('Phase: ' + (PHASE_LABEL[ev.data.phase] || ev.data.phase) + '.');
    else if (ev.type === 'review.round') announce('Review round ' + ev.data.round + (ev.data.pass ? ' passed.' : ' needs repair.'));
    else if (ev.type === 'run.done') announce('Run complete. ' + (ev.data.outcome === 'pass' ? 'Vision sign-off passed.' : 'Delivered with warnings.'));
    else if (ev.type === 'run.error') announce('Run failed.');
    else if (ev.type === 'run.stopped') announce('Run stopped.');
    if (isTerminal(app.view.status)) {
      app.live = false; app.stopping = false; app.stopError = null;
      if (app.es) { try { app.es.close(); } catch (e) { /* ignore */ } app.es = null; }
      if (app.source === 'director') {
        renderTopbar();
        if (app.route.name === 'studio') renderStudioRoute();
        refreshSession().then(() => { renderTopbar(); });
      } else {
        renderStageOnly();
        renderTopbar();
      }
    } else {
      renderStageOnly();
    }
  }

  // ---------- viewer ----------
  function renderMainLoading(text) {
    $('#main').innerHTML = '<div class="shell"><div class="notice" role="status"><p>' + esc(text) + '</p></div></div>';
  }

  async function openViewer(token) {
    renderMainLoading('Opening the viewer…');
    try {
      if (app.mode === 'runner') {
        const metaRaw = await api('/api/view/' + encodeURIComponent(token));
        const meta = normalizeMeta(metaRaw);
        if (!isTerminal(meta.status)) {
          cleanupRun();
          app.meta = meta; app.view = createView(meta); app.source = 'viewer'; app.live = true; app.freshSeq = 0; app.events = [];
          app.versions = meta.versions || null;
          renderTopbar();
          $('#main').innerHTML = '<div class="shell"><section id="stage" class="stage" aria-label="Live viewer">' + stageHtml() + '</section></div>' + footHtml();
          stageAfterRender();
          connectSSE('/api/view/' + encodeURIComponent(token) + '/stream', 'viewer');
          return;
        }
        const data = await api('/api/view/' + encodeURIComponent(token) + '/events');
        cleanupRun();
        app.meta = meta; app.view = createView(meta); app.source = 'viewer'; app.live = false; app.freshSeq = 0;
        app.versions = meta.versions || null;
        const events = Array.isArray(data.events) ? data.events : [];
        app.events = events.slice();
        events.forEach((ev) => applyEvent(app.view, ev));
        app.freshSeq = 0;
        renderTopbar();
        $('#main').innerHTML = '<div class="shell"><section id="stage" class="stage" aria-label="Run viewer">' + stageHtml() + '</section></div>' + footHtml();
        stageAfterRender();
        if (new URLSearchParams(location.search).get('replay') === '1') startReplay(app.events);
      } else {
        let data;
        try { data = await api('/data/runs/' + encodeURIComponent(token) + '.json'); }
        catch (err) {
          if (err.status !== 404) throw err;
          data = await api('/gallery-data/' + encodeURIComponent(token) + '.json');
        }
        cleanupRun();
        app.meta = normalizeMeta(data.meta); app.view = createView(app.meta); app.source = 'viewer'; app.live = false;
        app.events = Array.isArray(data.events) ? data.events.slice() : [];
        app.events.forEach((ev) => applyEvent(app.view, ev));
        app.freshSeq = 0;
        renderTopbar();
        $('#main').innerHTML = '<div class="shell"><section id="stage" class="stage" aria-label="Run viewer">' + stageHtml() + '</section></div>' + footHtml();
        stageAfterRender();
        if (new URLSearchParams(location.search).get('replay') === '1') startReplay(app.events);
      }
    } catch (err) {
      cleanupRun();
      app.source = 'viewer';
      renderTopbar();
      const missing = err.status === 404;
      $('#main').innerHTML = '<div class="shell"><div class="notice' + (missing ? '' : ' notice--error') + '" role="alert"><h2>' + (missing ? 'This viewer link does not exist.' : 'The viewer could not load this run.') + '</h2>' +
        '<p>' + (missing ? 'Check the link, or open the runs gallery to pick another cut.' : esc(err.message || 'Try again in a moment.')) + '</p>' +
        '<div class="notice__actions btn-row"><a class="btn btn--primary" href="' + b('/runs') + '" data-link>Open the runs gallery</a></div></div></div>';
    }
  }

  // ---------- replay ----------
  function startReplay(events) {
    if (!events || events.length < 2 || !app.meta) return;
    clearTimers();
    const base = { ...app.meta, status: 'queued', outcome: null, duration_s: null, cost_usd: null, media_url: null, review_pass: null, warnings: [], error: null };
    app.view = createView(base); app.freshSeq = 0; app.replaying = true; app.live = false;
    app.replayEvents = events; app.replayIndex = 0;
    renderStageOnly();
    stepReplay();
  }
  function stepReplay() {
    if (!app.replaying || !app.view) return;
    const events = app.replayEvents;
    if (app.replayIndex >= events.length) { finishReplay(); return; }
    const i = app.replayIndex;
    const ev = events[i];
    applyEvent(app.view, ev);
    app.freshSeq = ev.seq || 0;
    app.replayIndex = i + 1;
    renderStageOnly();
    if (isTerminal(app.view.status) && app.replayIndex < events.length) { finishReplay(); return; }
    let delay = 110;
    const prevTs = i > 0 ? tsMs(events[i - 1].ts) : 0;
    const curTs = tsMs(ev.ts);
    if (prevTs && curTs && curTs > prevTs) delay = Math.min(1200, Math.max(90, (curTs - prevTs) * 220));
    app.timers.push(setTimeout(stepReplay, delay));
  }
  function finishReplay() {
    clearTimers(); app.replaying = false; app.freshSeq = 0;
    renderTopbar();
    renderStageOnly();
    announce('Replay finished.');
  }
  function skipReplay() {
    clearTimers();
    const events = app.replayEvents;
    while (app.view && app.replayIndex < events.length) {
      applyEvent(app.view, events[app.replayIndex]);
      app.replayIndex += 1;
    }
    app.freshSeq = 0;
    finishReplay();
  }

  // ---------- runs gallery ----------
  function runCardHtml(row) {
    const oi = outcomeInfo(row);
    const viewUrl = b(row.view_url || ('/v/' + row.token));
    const thumb = b(row.thumb || ((row.media_base || '') + 'shots/s1.jpg'));
    const title = row.title || (row.status === 'queued' ? 'Queued run' : row.status === 'running' ? 'Live run' : 'Untitled run');
    const facts = [];
    if (row.duration_s != null) facts.push('<span>' + fmtSecs(row.duration_s, 1) + '</span>');
    if (row.cost_usd != null) facts.push('<span>' + fmtCost(row.cost_usd) + '</span>');
    if (row.created_at) facts.push('<span>' + esc(fmtDate(row.created_at)) + '</span>');
    const actions = [];
    if (row.status === 'running' || row.status === 'queued') actions.push('<a class="btn btn--primary btn--small" href="' + esc(viewUrl) + '" data-link>Watch live</a>');
    else actions.push('<a class="btn btn--small" href="' + esc(viewUrl) + '" data-link>Watch</a>');
    if (row.status === 'done' && row.token) actions.push('<a class="btn btn--ghost btn--small" href="' + esc(viewUrl) + '?replay=1" data-link>Replay</a>');
    return '<article class="run-card">' +
      '<a class="run-card__thumb" href="' + esc(viewUrl) + '" data-link aria-label="Watch ' + esc(title) + '"><img src="' + esc(thumb) + '" alt=""></a>' +
      '<div class="run-card__body"><h2 class="run-card__title">' + esc(title) + '</h2>' +
      (row.prompt ? '<p class="run-card__prompt">' + esc(row.prompt) + '</p>' : '') +
      '<div class="run-card__meta"><span class="chip chip--' + oi.tone + '">' + (oi.tone === 'work' ? '<span class="chip__pulse" aria-hidden="true"></span>' : '') + esc(oi.label) + '</span>' +
      (row.example ? '<span class="chip chip--idle">Example run</span>' : '') +
      (row.version && row.version > 1 ? '<span class="chip chip--idle">Version ' + esc(row.version) + '</span>' : '') +
      (row.published && !row.example ? '<span class="chip chip--pass">In the gallery</span>' : '') +
      (row.options && row.options.shots ? '<span class="chip chip--idle">' + esc(row.options.shots) + ' shots</span>' : '') +
      '</div><div class="run-card__foot"><div class="run-card__facts">' + facts.join('') + '</div></div>' +
      '<div class="btn-row">' + actions.join('') + '</div></div></article>';
  }

  function runsListHtml(rows) {
    if (!rows || !rows.length) return '<div class="notice"><p>No runs yet. Sign in and start the first one from the studio.</p></div>';
    return '<div class="runs-grid">' + rows.map(runCardHtml).join('') + '</div>';
  }

  // The static site reads its built-in runs from /data/runs and merges the S3 gallery
  // (served through /gallery-data). When the storage or its route is down, the built-in
  // list stays available.
  async function loadRuns() {
    if (app.mode === 'runner') { const data = await api('/api/runs'); return data.runs || []; }
    let base = [];
    try { const data = await api('/data/runs/index.json'); base = data.runs || []; } catch (err) { base = []; }
    try {
      const data = await api('/gallery-data/index.json');
      const extra = Array.isArray(data.runs) ? data.runs : [];
      const byId = new Map(base.map((r) => [r.id, r]));
      extra.forEach((r) => { if (r && r.id) byId.set(r.id, r); });
      const rows = Array.from(byId.values());
      rows.sort((a, b) => String(b.created_at || '').localeCompare(String(a.created_at || '')) || String(b.id || '').localeCompare(String(a.id || '')));
      return rows;
    } catch (err) { return base; }
  }

  async function renderRunsRoute() {
    const intro = app.mode === 'runner'
      ? 'Every run keeps its storyboard, review verdicts, repairs and final video. Open one to watch the result, join a live run or replay how it was made.'
      : 'Every recorded run keeps its storyboard, review verdicts, repairs and final video. Open one to watch the result or replay how it was made.';
    $('#main').innerHTML = '<div class="shell"><div class="page-head"><h1>Previous cuts</h1><p>' + intro + '</p></div><div id="runs-list"><p class="round-empty">Loading runs…</p></div></div>' + footHtml();
    const fill = async () => {
      const host = $('#runs-list');
      if (!host) return;
      try {
        const rows = await loadRuns();
        app.runsRows = rows;
        host.innerHTML = runsListHtml(rows);
      } catch (err) {
        host.innerHTML = '<div class="notice notice--error" role="alert"><h2>The runs could not be loaded.</h2><p>' + esc(err.message || 'Try again in a moment.') + '</p></div>';
      }
    };
    await fill();
    if (app.mode === 'runner' && app.route.name === 'runs') {
      clearPoll();
      app.pollTimer = setInterval(() => {
        if (app.route.name !== 'runs' || document.hidden) return;
        const rows = app.runsRows || [];
        if (rows.some((r) => r.status === 'running' || r.status === 'queued')) fill();
      }, 5000);
    }
  }

  const PUBLIC_STUDIO_URL = 'https://kinoproof.vercel.app/studio';

  async function renderStaticHome() {
    $('#main').innerHTML = '<div class="shell"><div class="page-head"><h1>A proof-gated video director.</h1>' +
      '<p>This hosted copy is the read-only gallery and viewer. Watch finished runs and replays here, or open the live studio to direct, edit and publish a new cut.</p></div>' +
      '<div class="notice"><p>The live director runs as a long-lived Python service with FFmpeg, beyond the serverless time limit of this gallery. Open the studio, sign in with Pollinations, start a run, edit the cut sheet into a new version and publish the approved cut here. Viewer links stay public and need no account.</p>' +
      '<div class="notice__actions btn-row"><a class="btn btn--primary" href="' + PUBLIC_STUDIO_URL + '">Open the live studio</a><a class="btn" href="/runs" data-link>Open the runs gallery</a><a class="btn btn--ghost" href="https://github.com/GekkeTovie/kinoproof" rel="noopener">Read the setup</a></div></div>' +
      '<div class="page-head" style="margin-top:36px"><h2 style="font-family:var(--font-display);font-size:1.7rem">Recorded cuts</h2></div>' +
      '<div id="runs-list"><p class="round-empty">Loading runs…</p></div></div>' + footHtml();
    const host = $('#runs-list');
    if (!host) return;
    try { host.innerHTML = runsListHtml(await loadRuns()); }
    catch (err) { host.innerHTML = '<div class="notice"><p>No recorded runs are available here yet.</p></div>'; }
  }

  // ---------- lightbox + copy ----------
  function openLightbox(src, caption) {
    closeLightbox();
    const el = document.createElement('div');
    el.className = 'lightbox'; el.id = 'lightbox'; el.setAttribute('role', 'dialog'); el.setAttribute('aria-modal', 'true'); el.setAttribute('aria-label', 'Review frame');
    el.innerHTML = '<div class="lightbox__inner"><div class="lightbox__bar"><span>' + esc(caption || 'Review frame') + '</span>' +
      '<button class="btn btn--small" type="button" data-action="close-lightbox">Close</button></div>' +
      '<img src="' + esc(src) + '" alt="' + esc(caption || 'Review frame') + '"></div>';
    document.body.appendChild(el);
    const btn = el.querySelector('button'); if (btn) btn.focus();
  }
  function closeLightbox() { const el = $('#lightbox'); if (el) el.remove(); }

  async function copyText(text, btn) {
    let ok = true;
    try {
      if (navigator.clipboard && window.isSecureContext) await navigator.clipboard.writeText(text);
      else {
        const ta = document.createElement('textarea');
        ta.value = text; ta.setAttribute('readonly', ''); ta.style.position = 'fixed'; ta.style.opacity = '0';
        document.body.appendChild(ta); ta.select();
        ok = document.execCommand('copy'); ta.remove();
      }
    } catch (e) { ok = false; }
    if (btn) {
      const old = btn.textContent;
      btn.textContent = ok ? 'Copied' : 'Copy failed';
      setTimeout(() => { if (btn.isConnected) btn.textContent = old; }, 1600);
    }
    announce(ok ? 'Copied to the clipboard.' : 'Could not copy. Select the link and copy it by hand.');
  }

  // ---------- clock ----------
  function tick() {
    if (!app.view) return;
    const v = app.view;
    PHASES.forEach((name) => {
      const p = v.phases[name];
      const el = document.querySelector('[data-phase-time="' + name + '"]');
      if (el && p) el.textContent = phaseTimeText(p);
    });
    const clock = $('#run-clock');
    if (clock && v.status === 'running' && v.startedAtTs) {
      clock.innerHTML = '<span class="chip__pulse" aria-hidden="true"></span>Live ' + fmtClock(Math.max(0, (Date.now() - v.startedAtTs) / 1000));
    }
  }

  // ---------- event handlers ----------
  function onClick(e) {
    const lb = e.target.closest ? e.target.closest('#lightbox') : null;
    if (lb && e.target === lb) { closeLightbox(); return; }
    const link = e.target.closest ? e.target.closest('a[data-link]') : null;
    if (link && !e.metaKey && !e.ctrlKey && !e.shiftKey && !e.altKey && link.origin === location.origin) {
      e.preventDefault();
      const url = link.pathname + link.search;
      if (url !== location.pathname + location.search) navigate(url);
      return;
    }
    const el = e.target.closest ? e.target.closest('[data-action]') : null;
    if (!el) return;
    const action = el.getAttribute('data-action');
    if (action === 'zoom') { e.preventDefault(); openLightbox(el.getAttribute('data-src'), el.getAttribute('data-caption')); return; }
    if (action === 'close-lightbox') { closeLightbox(); return; }
    if (action === 'copy-link') {
      e.preventDefault();
      const raw = el.getAttribute('data-url') || location.href;
      const abs = /^https?:\/\//.test(raw) ? raw : new URL(b(raw.startsWith('/') ? raw : '/' + raw), location.origin).href;
      copyText(abs, el); return;
    }
    if (action === 'copy-text') {
      e.preventDefault(); copyText(el.getAttribute('data-url') || '', el); return;
    }
    if (action === 'logout') {
      e.preventDefault();
      (async () => {
        try { await api('/api/auth/logout', { method: 'POST', body: '{}' }); } catch (err) { /* ignore */ }
        app.session = { authenticated: false, user: null, balance: null, quota: null };
        try { sessionStorage.removeItem('kp_last_run'); } catch (e) { /* ignore */ }
        cleanupRun(); app.formError = null; app.authNotice = null;
        renderTopbar(); renderStudioRoute();
      })();
      return;
    }
    if (action === 'stop-run') {
      e.preventDefault();
      if (!app.run || app.stopping) return;
      app.stopping = true; app.stopError = null; renderStageOnly();
      api('/api/runs/' + encodeURIComponent(app.run.id) + '/stop', { method: 'POST', body: '{}' })
        .catch((err) => { app.stopping = false; app.stopError = err.message || 'The run could not be stopped.'; renderStageOnly(); });
      return;
    }
    if (action === 'run-again') {
      e.preventDefault();
      try { sessionStorage.removeItem('kp_last_run'); } catch (e) { /* ignore */ }
      cleanupRun(); app.formError = null; app.stopError = null;
      renderTopbar(); renderStudioRoute();
      const ta = $('#f-prompt'); if (ta) ta.focus();
      return;
    }
    if (action === 'edit-run') { e.preventDefault(); openEditPanel(); return; }
    if (action === 'cancel-edit') { e.preventDefault(); app.editing = false; app.editError = null; renderStageOnly(); return; }
    if (action === 'publish-run') { e.preventDefault(); publishCurrentRun(); return; }
    if (action === 'replay') { e.preventDefault(); startReplay(app.events); return; }
    if (action === 'skip-replay') { e.preventDefault(); skipReplay(); return; }
  }

  function onSubmit(e) {
    if (e.target && e.target.id === 'run-form') { e.preventDefault(); submitRun(); }
    else if (e.target && e.target.id === 'edit-form') { submitEdit(e); }
  }
  function onInput(e) {
    if (e.target && e.target.id === 'f-prompt') {
      app.form.prompt = e.target.value;
      const c = $('#char-count'); if (c) c.textContent = String(e.target.value.length);
    }
  }
  function onChange(e) {
    const map = { 'f-title': 'title', 'f-shots': 'shots', 'f-voice': 'voice', 'f-seed': 'seed', 'f-repairs': 'max_repairs', 'f-cost': 'max_cost' };
    const key = e.target && e.target.id ? map[e.target.id] : null;
    if (key) app.form[key] = e.target.value;
  }
  function onKeydown(e) {
    if (e.key === 'Escape') { if ($('#lightbox')) closeLightbox(); }
  }

  function handleAuthQuery() {
    const params = new URLSearchParams(location.search);
    const auth = params.get('auth');
    if (!auth) return;
    if (auth === 'failed') app.authNotice = 'Pollinations sign-in did not complete. Try again, or check that the redirect URI matches this studio address.';
    else if (auth === 'denied') app.authNotice = 'Sign-in was cancelled on Pollinations.';
    params.delete('auth');
    const qs = params.toString();
    try { history.replaceState({}, '', location.pathname + (qs ? '?' + qs : '')); } catch (e) { /* ignore */ }
  }

  async function boot() {
    renderTopbar();
    $('#main').innerHTML = '<div class="shell"><div class="notice" role="status"><p>Starting KinoProof Studio…</p></div></div>';
    try {
      const ctrl = new AbortController();
      const timer = setTimeout(() => ctrl.abort(), 2500);
      const res = await fetch(b('/api/health'), { cache: 'no-store', signal: ctrl.signal });
      clearTimeout(timer);
      if (res.ok) {
        const data = await res.json();
        if (data && data.ok && data.mode === 'runner') {
          app.mode = 'runner';
          app.config = await api('/api/config');
        } else app.mode = 'static';
      } else app.mode = 'static';
    } catch (e) { app.mode = 'static'; }
    if (app.mode === 'runner') await refreshSession();
    handleAuthQuery();
    document.addEventListener('click', onClick);
    document.addEventListener('submit', onSubmit);
    document.addEventListener('input', onInput);
    document.addEventListener('change', onChange);
    document.addEventListener('keydown', onKeydown);
    document.addEventListener('error', (e) => {
      const t = e.target;
      if (t && t.tagName === 'IMG') {
        const card = t.closest ? t.closest('.run-card__thumb') : null;
        if (card) { t.style.display = 'none'; card.classList.add('run-card__thumb--empty'); }
      }
    }, true);
    window.addEventListener('popstate', onRoute);
    setInterval(tick, 1000);
    await onRoute();
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', boot);
  else boot();
})();
