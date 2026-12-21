/* ThermoHuddle Operator Panel: strict v3 calibration import + flock age tracking.
 * Works in read-only validation/preview mode on static hosts (GitHub Pages),
 * and activates/verifies on the Raspberry Pi only via the local loopback operator server.
 */
(function (root) {
  'use strict';

  const SCHEMA_V3 = 'thermohuddle.config.v3';
  const EYES_ONNX_SHA = '009da90b9b796c2e284ecf90510c5e63c5e3fd8c438d0e7e6fa4b2d501d5f363';
  const EARS_ONNX_SHA = '1182e2d693a20ae322bb5f3f937ac4dbc921b650fd71f66f4604fa85a60b7e55';
  const SHA_RE = /^[0-9a-f]{64}$/;

  const TOP_KEYS = [
    'schema', 'version', 'parent_sha256', 'created_utc', 'approved_by',
    'approved_utc', 'note', 'source', 'models', 'eyes', 'ears', 'baseline', 'behavior',
  ];
  const SOURCE_KEYS = ['cycle', 'batch_sha256', 'frames_labelled', 'audio_windows_labelled'];
  const MODELS_KEYS = ['eyes_sha256', 'ears_sha256'];
  const EYES_KEYS = ['counting_threshold', 'iou', 'lighting'];
  const LIGHTING_KEYS = ['min_mean_luma', 'max_mean_luma', 'min_std_luma', 'max_dark_frac', 'max_bright_frac'];
  const EARS_KEYS = ['threshold', 'vote_k', 'vote_n', 'fan_blank_s', 'quiet_floor_db'];
  const BASELINE_KEYS = ['eyes_counting_threshold', 'ears_threshold', 'vote'];
  const BEHAVIOR_KEYS = ['clumping_r_max', 'dispersion_r_min', 'voice_ratio_min'];

  function isPlainObject(v) {
    return Boolean(v) && typeof v === 'object' && !Array.isArray(v);
  }

  function isInt(v) {
    return typeof v === 'number' && Number.isInteger(v);
  }

  function isFiniteNum(v) {
    return typeof v === 'number' && Number.isFinite(v);
  }

  function normalizeConfigText(text) {
    if (typeof text !== 'string') throw new Error('Config input must be text.');
    const normalized = text.replace(/\r\n/g, '\n').replace(/\r/g, '\n').trim();
    if (!normalized) throw new Error('Config JSON is empty.');
    return normalized + '\n';
  }

  /* Strict JSON parser that rejects duplicate object keys in any nested object. */
  function parseStrictJsonNoDups(text) {
    let i = 0;
    const len = text.length;
    function skipWs() {
      while (i < len && (text[i] === ' ' || text[i] === '\t' || text[i] === '\n' || text[i] === '\r')) i++;
    }
    function parseString() {
      if (text[i] !== '"') throw new Error('Expected string at offset ' + i);
      const start = i;
      i++;
      while (i < len) {
        const ch = text[i];
        if (ch === '\\') {
          i += 2;
          continue;
        }
        if (ch === '"') {
          i++;
          return JSON.parse(text.slice(start, i));
        }
        i++;
      }
      throw new Error('Unterminated JSON string.');
    }
    function parseValue() {
      skipWs();
      if (i >= len) throw new Error('Unexpected end of JSON.');
      const ch = text[i];
      if (ch === '{') return parseObject();
      if (ch === '[') return parseArray();
      if (ch === '"') return parseString();
      const start = i;
      while (i < len && !' \t\n\r,}]'.includes(text[i])) i++;
      const token = text.slice(start, i);
      if (token === 'NaN' || token === 'Infinity' || token === '-Infinity') {
        throw new Error('Non-finite JSON constant not allowed: ' + token);
      }
      return JSON.parse(token);
    }
    function parseArray() {
      i++; // [
      const arr = [];
      skipWs();
      if (text[i] === ']') { i++; return arr; }
      while (i < len) {
        arr.push(parseValue());
        skipWs();
        if (text[i] === ',') { i++; continue; }
        if (text[i] === ']') { i++; return arr; }
        throw new Error('Expected , or ] in array at offset ' + i);
      }
      throw new Error('Unterminated JSON array.');
    }
    function parseObject() {
      i++; // {
      const obj = {};
      const seen = new Set();
      skipWs();
      if (text[i] === '}') { i++; return obj; }
      while (i < len) {
        skipWs();
        const key = parseString();
        if (seen.has(key)) throw new Error('Duplicate JSON key: "' + key + '"');
        seen.add(key);
        skipWs();
        if (text[i] !== ':') throw new Error('Expected : after key "' + key + '"');
        i++;
        Object.defineProperty(obj, key, {
          value: parseValue(),
          enumerable: true,
          writable: true,
          configurable: true,
        });
        skipWs();
        if (text[i] === ',') { i++; continue; }
        if (text[i] === '}') { i++; return obj; }
        throw new Error('Expected , or } in object at offset ' + i);
      }
      throw new Error('Unterminated JSON object.');
    }
    const result = parseValue();
    skipWs();
    if (i !== len) throw new Error('Trailing content after JSON object.');
    return result;
  }

  function checkKeys(obj, expected, label) {
    if (!isPlainObject(obj)) throw new Error(label + ' must be a JSON object.');
    const actual = Object.keys(obj);
    const expSet = new Set(expected);
    const missing = expected.filter((k) => !Object.prototype.hasOwnProperty.call(obj, k));
    const extra = actual.filter((k) => !expSet.has(k));
    if (missing.length || extra.length) {
      const parts = [];
      if (missing.length) parts.push('missing [' + missing.join(', ') + ']');
      if (extra.length) parts.push('unknown [' + extra.join(', ') + ']');
      throw new Error(label + ' key mismatch: ' + parts.join('; '));
    }
  }

  function checkRange(val, lo, hi, label, loInc = true, hiInc = true) {
    if (!isFiniteNum(val)) throw new Error(label + ' must be a finite number.');
    const okLo = loInc ? val >= lo : val > lo;
    const okHi = hiInc ? val <= hi : val < hi;
    if (!okLo || !okHi) {
      throw new Error(label + ' must be in ' + (loInc ? '[' : '(') + lo + ', ' + hi + (hiInc ? ']' : ')'));
    }
  }

  function checkUtc(val, label) {
    if (typeof val !== 'string' || !val.trim()) throw new Error(label + ' must be an ISO-8601 UTC string.');
    if (!/(Z|[+-]\d{2}:\d{2})$/.test(val.trim()) || Number.isNaN(Date.parse(val))) {
      throw new Error(label + ' must include timezone offset and be valid ISO-8601.');
    }
  }

  function checkSha(val, label) {
    if (typeof val !== 'string' || !SHA_RE.test(val)) {
      throw new Error(label + ' must be 64 lowercase hex characters.');
    }
  }

  function validateReviewedV3(obj) {
    if (!isPlainObject(obj)) throw new Error('Config must be a JSON object.');
    if (obj.schema !== SCHEMA_V3) {
      throw new Error('Exact schema "' + SCHEMA_V3 + '" is required (got "' + String(obj.schema) + '").');
    }
    checkKeys(obj, TOP_KEYS, 'config');
    if (!isInt(obj.version) || obj.version < 3) throw new Error('version must be an integer >= 3.');
    checkSha(obj.parent_sha256, 'parent_sha256');
    checkUtc(obj.created_utc, 'created_utc');
    if (typeof obj.approved_by !== 'string' || !obj.approved_by.trim() || obj.approved_by.trim().length > 60) {
      throw new Error('approved_by must be 1–60 characters.');
    }
    checkUtc(obj.approved_utc, 'approved_utc');
    if (typeof obj.note !== 'string' || obj.note.length > 500) {
      throw new Error('note must be a string <= 500 characters.');
    }

    const src = obj.source;
    checkKeys(src, SOURCE_KEYS, 'source');
    if (src.cycle !== 1) throw new Error('source.cycle must be 1 (real Cycle 1 reviewed config only).');
    checkSha(src.batch_sha256, 'source.batch_sha256');
    if (!isInt(src.frames_labelled) || src.frames_labelled < 1) {
      throw new Error('source.frames_labelled must be an integer >= 1.');
    }
    if (!isInt(src.audio_windows_labelled) || src.audio_windows_labelled < 1) {
      throw new Error('source.audio_windows_labelled must be an integer >= 1.');
    }

    const models = obj.models;
    checkKeys(models, MODELS_KEYS, 'models');
    checkSha(models.eyes_sha256, 'models.eyes_sha256');
    checkSha(models.ears_sha256, 'models.ears_sha256');
    if (models.eyes_sha256 !== EYES_ONNX_SHA) {
      throw new Error('models.eyes_sha256 does not match the pinned YOLO11n ONNX model.');
    }
    if (models.ears_sha256 !== EARS_ONNX_SHA) {
      throw new Error('models.ears_sha256 does not match the pinned TinyDistressCNN ONNX model.');
    }

    const eyes = obj.eyes;
    checkKeys(eyes, EYES_KEYS, 'eyes');
    checkRange(eyes.counting_threshold, 0.05, 0.95, 'eyes.counting_threshold');
    checkRange(eyes.iou, 0.0, 1.0, 'eyes.iou', false, true);

    const light = eyes.lighting;
    checkKeys(light, LIGHTING_KEYS, 'eyes.lighting');
    checkRange(light.min_mean_luma, 0.0, 100.0, 'eyes.lighting.min_mean_luma');
    checkRange(light.max_mean_luma, 150.0, 255.0, 'eyes.lighting.max_mean_luma');
    checkRange(light.min_std_luma, 0.0, 50.0, 'eyes.lighting.min_std_luma');
    checkRange(light.max_dark_frac, 0.0, 1.0, 'eyes.lighting.max_dark_frac', false, true);
    checkRange(light.max_bright_frac, 0.0, 1.0, 'eyes.lighting.max_bright_frac', false, true);

    const ears = obj.ears;
    checkKeys(ears, EARS_KEYS, 'ears');
    checkRange(ears.threshold, 0.5, 0.995, 'ears.threshold');
    if (!isInt(ears.vote_k) || !isInt(ears.vote_n) || ears.vote_k < 1 || ears.vote_k > ears.vote_n || ears.vote_n > 10) {
      throw new Error('ears.vote_k and ears.vote_n must be integers with 1 <= vote_k <= vote_n <= 10.');
    }
    checkRange(ears.fan_blank_s, 0.0, 3600.0, 'ears.fan_blank_s');
    checkRange(ears.quiet_floor_db, -90.0, -20.0, 'ears.quiet_floor_db');

    const base = obj.baseline;
    checkKeys(base, BASELINE_KEYS, 'baseline');
    checkRange(base.eyes_counting_threshold, 0.05, 0.95, 'baseline.eyes_counting_threshold');
    checkRange(base.ears_threshold, 0.5, 0.995, 'baseline.ears_threshold');
    if (!Array.isArray(base.vote) || base.vote.length !== 2 || !isInt(base.vote[0]) || !isInt(base.vote[1])
        || base.vote[0] < 1 || base.vote[0] > base.vote[1] || base.vote[1] > 10) {
      throw new Error('baseline.vote must be [k, n] integers with 1 <= k <= n <= 10.');
    }

    const beh = obj.behavior;
    checkKeys(beh, BEHAVIOR_KEYS, 'behavior');
    checkRange(beh.clumping_r_max, 0.60, 0.90, 'behavior.clumping_r_max');
    checkRange(beh.dispersion_r_min, 1.05, 1.35, 'behavior.dispersion_r_min');
    checkRange(beh.voice_ratio_min, 0.05, 0.60, 'behavior.voice_ratio_min');
    if (beh.clumping_r_max >= beh.dispersion_r_min) {
      throw new Error('behavior.clumping_r_max must be < behavior.dispersion_r_min.');
    }
    return obj;
  }

  function validateRawV3Text(rawText) {
    const normalized = normalizeConfigText(rawText);
    const parsed = parseStrictJsonNoDups(normalized);
    validateReviewedV3(parsed);
    return { normalized, config: parsed };
  }

  async function sha256Hex(text) {
    if (typeof crypto !== 'undefined' && crypto.subtle && typeof TextEncoder !== 'undefined') {
      const buf = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(text));
      return Array.from(new Uint8Array(buf)).map((b) => b.toString(16).padStart(2, '0')).join('');
    }
    return null;
  }

  const exported = {
    SCHEMA_V3,
    EYES_ONNX_SHA,
    EARS_ONNX_SHA,
    normalizeConfigText,
    parseStrictJsonNoDups,
    validateReviewedV3,
    validateRawV3Text,
    sha256Hex,
  };

  if (typeof module !== 'undefined' && module.exports) {
    module.exports = exported;
  }
  if (root) {
    root.ThermoHuddleOperator = exported;
  }

  if (typeof document === 'undefined') return;

  const MAX_CONFIG_FILE_BYTES = 262144; // 256 KiB safety cap for calibration JSON files
  const SESSION_NAME_KEY = 'thermohuddle.operatorName';
  let memoryOperatorName = '';

  let opState = {
    localAvailable: false,
    csrfToken: null,
    status: null,
    lastPreview: null,
    busy: false,
    activeView: 'name',
    inputRev: 0,
  };

  function readSessionName() {
    try {
      if (typeof sessionStorage !== 'undefined' && sessionStorage) {
        const stored = sessionStorage.getItem(SESSION_NAME_KEY);
        if (typeof stored === 'string') return stored.trim().slice(0, 60);
      }
    } catch (_) {
      // Fallback to in-memory session name when sessionStorage is unavailable
    }
    return memoryOperatorName;
  }

  function writeSessionName(name) {
    const clean = String(name == null ? '' : name).trim().slice(0, 60);
    memoryOperatorName = clean;
    try {
      if (typeof sessionStorage !== 'undefined' && sessionStorage) {
        if (clean) sessionStorage.setItem(SESSION_NAME_KEY, clean);
        else sessionStorage.removeItem(SESSION_NAME_KEY);
      }
    } catch (_) {
      // In-memory fallback already updated
    }
    return clean;
  }

  function getOperatorName() {
    const input = $('op-operator-name');
    const raw = input ? input.value : readSessionName();
    return String(raw || '').trim().slice(0, 60);
  }

  function setActiveView(view, opts) {
    const valid = view === 'age' || view === 'json' ? view : 'name';
    opState.activeView = valid;
    const views = ['name', 'age', 'json'];
    for (let i = 0; i < views.length; i++) {
      const v = views[i];
      const btn = $('op-nav-' + v);
      const panel = $('op-panel-' + v);
      const isSelected = v === valid;
      if (btn) btn.setAttribute('aria-pressed', isSelected ? 'true' : 'false');
      if (panel) panel.hidden = !isSelected;
    }
    if (opts && opts.focusInput && valid === 'name') {
      const input = $('op-operator-name');
      if (input && typeof input.focus === 'function') input.focus();
    }
  }

  function requireOperatorName(targetMsgId, actionLabel) {
    const by = getOperatorName();
    if (by) {
      writeSessionName(by);
      return by;
    }
    const prompt = 'Enter your operator name first before ' + actionLabel + '.';
    setMsg(targetMsgId, prompt, 'err');
    setMsg('op-name-msg', prompt, 'err');
    setActiveView('name', { focusInput: true });
    return null;
  }

  const $ = (id) => document.getElementById(id);

  function esc(s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, (c) => (
      { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]
    ));
  }

  function setMsg(id, text, kind) {
    const el = $(id);
    if (!el) return;
    el.textContent = text || '';
    el.className = 'op-msg' + (kind ? ' op-msg-' + kind : '');
  }

  async function apiGetStatus() {
    try {
      const r = await fetch('/api/operator/status', { cache: 'no-store' });
      if (!r.ok) return null;
      const ct = r.headers.get('content-type') || '';
      if (!ct.includes('application/json')) return null;
      return await r.json();
    } catch (_) {
      return null;
    }
  }

  async function apiPost(path, payload) {
    const r = await fetch(path, {
      method: 'POST',
      cache: 'no-store',
      headers: {
        'Content-Type': 'application/json',
        'X-Operator-Token': opState.csrfToken || '',
      },
      body: JSON.stringify(payload),
    });
    const data = await r.json().catch(() => ({ error: 'Invalid response from local operator server.' }));
    return { ok: r.ok, status: r.status, data };
  }

  function renderStatus() {
    const modeEl = $('op-mode-badge');
    const summaryEl = $('op-active-summary');
    const archiveEl = $('op-archive-summary');
    const inboxBox = $('op-inbox-box');
    const inboxSummaryEl = $('op-inbox-summary');
    const inboxBtn = $('op-inbox-preview-btn');
    const ageEl = $('op-age-summary');
    const applyBtn = $('op-apply-btn');
    const rbBtn = $('op-rollback-btn');
    const startAgeBtn = $('op-age-start-btn');
    const resetAgeBtn = $('op-age-reset-btn');
    const topAgePill = $('op-age-pill');

    if (!opState.localAvailable || !opState.status) {
      if (modeEl) {
        modeEl.textContent = 'Read-Only Preview (Remote / Static)';
        modeEl.className = 'op-badge op-badge-warn';
      }
      if (summaryEl) {
        summaryEl.innerHTML =
          '<p>Connected to a static host (e.g., GitHub Pages). You can paste and strictly validate a <code>thermohuddle.config.v3</code> JSON here, but applying changes to the Raspberry Pi requires launching <code>bash start_app.sh --operator</code> on the Pi.</p>';
      }
      if (archiveEl) {
        archiveEl.innerHTML =
          '<p class="op-note">Storage, Google Drive backup, and Return Inbox status are only available on the Raspberry Pi local operator server.</p>';
      }
      if (inboxBox) inboxBox.hidden = true;
      if (inboxBtn) inboxBtn.disabled = true;
      if (ageEl) {
        ageEl.innerHTML =
          '<p>Flock age is tracked on the Raspberry Pi (<code>~/thermohuddle-config/cohort.json</code>). Open the Pi-local operator server to start or reset Day 1.</p>';
      }
      if (topAgePill) topAgePill.textContent = 'Age: Pi-local';
      if (applyBtn) applyBtn.disabled = true;
      if (rbBtn) rbBtn.disabled = true;
      if (startAgeBtn) startAgeBtn.disabled = true;
      if (resetAgeBtn) resetAgeBtn.disabled = true;
      return;
    }

    const st = opState.status;
    if (modeEl) {
      modeEl.textContent = st.frozen
        ? 'Pi Local Operator · Frozen (Cycle ' + st.lock.cycle + ')'
        : 'Pi Local Operator · Ready';
      modeEl.className = 'op-badge ' + (st.frozen ? 'op-badge-warn' : 'op-badge-ok');
    }

    const ver = st.runtime_verification || { all_verified: false, workers: {} };
    const vis = ver.workers && ver.workers.vision ? ver.workers.vision : { verified: false, reason: 'missing' };
    const aud = ver.workers && ver.workers.audio ? ver.workers.audio : { verified: false, reason: 'missing' };

    if (summaryEl) {
      summaryEl.innerHTML =
        '<div class="op-kv-grid">' +
        '<div><span>Active SHA</span><strong>' + esc(st.active_sha ? st.active_sha.slice(0, 12) : 'None') + '</strong></div>' +
        '<div><span>Study Cycle</span><strong>' + esc(st.lock && st.lock.cycle ? 'Cycle ' + st.lock.cycle + (st.frozen ? ' (Frozen)' : '') : 'Unset') + '</strong></div>' +
        '<div><span>Vision Worker</span><strong class="' + (vis.verified ? 'op-ok' : 'op-warn') + '">' + esc(vis.verified ? 'Verified' : vis.reason) + '</strong></div>' +
        '<div><span>Audio Worker</span><strong class="' + (aud.verified ? 'op-ok' : 'op-warn') + '">' + esc(aud.verified ? 'Verified' : aud.reason) + '</strong></div>' +
        '</div>' +
        (st.active_error ? '<p class="op-msg op-msg-err">' + esc(st.active_error) + '</p>' : '');
    }

    const arch = st.archive || { available: false, reason: 'not_configured' };
    if (archiveEl) {
      if (!arch.available) {
        archiveEl.innerHTML =
          '<div class="op-archive-head"><strong>Storage &amp; Backup</strong><span class="op-badge op-badge-warn">Not initialized</span></div>' +
          '<p class="op-note">Archive service has not written a status snapshot yet (' + esc(arch.reason || 'unavailable') + '). Manual USB/WinSCP JSON import remains available below.</p>';
      } else {
        const disk = arch.disk || {};
        const drv = arch.drive || {};
        const q = arch.queue || {};
        const tl = arch.timelapses || {};
        const modeLabel = arch.mode === 'drive_active'
          ? (drv.reachable ? 'Drive Active' : 'Drive Offline (Queued)')
          : 'Offline Dry-Run';
        const staleLabel = arch.stale ? ' · Stale' : '';
        const badgeCls = (arch.stale || disk.low_disk || (arch.mode === 'drive_active' && !drv.reachable))
          ? 'op-badge-warn'
          : 'op-badge-ok';
        const alertsHtml = (arch.alerts && arch.alerts.length)
          ? '<ul class="op-archive-alerts">' + arch.alerts.slice(0, 3).map((a) => '<li>' + esc(a.message || a.code) + '</li>').join('') + '</ul>'
          : '';
        archiveEl.innerHTML =
          '<div class="op-archive-head"><strong>Storage &amp; Backup</strong><span class="op-badge ' + badgeCls + '">' + esc(modeLabel + staleLabel) + '</span></div>' +
          '<div class="op-kv-grid">' +
          '<div><span>Pi Disk Free</span><strong class="' + (disk.low_disk ? 'op-warn' : 'op-ok') + '">' + esc(disk.free_gb != null ? disk.free_gb + ' GB' : 'Unknown') + '</strong></div>' +
          '<div><span>Drive Queue</span><strong>' + esc((q.verified || 0) + ' verified · ' + ((q.queued || 0) + (q.failed || 0)) + ' pending') + '</strong></div>' +
          '<div><span>Cleanup Mode</span><strong>' + esc(arch.cleanup_enabled ? 'Opt-in (' + arch.retention_hours + 'h + 2nd backup)' : 'Report-only (protected)') + '</strong></div>' +
          '<div><span>Daily Timelapses</span><strong>' + esc((tl.daily_complete || 0) + ' complete') + '</strong></div>' +
          '</div>' +
          alertsHtml;
      }
    }

    const inbox = arch.available ? arch.inbox : null;
    if (inboxBox && inboxSummaryEl && inboxBtn) {
      if (inbox && inbox.status === 'staged' && inbox.sha256) {
        const sum = inbox.summary || {};
        inboxBox.hidden = false;
        inboxSummaryEl.innerHTML =
          '<div class="op-archive-head"><strong>Google Drive Return Inbox</strong><span class="op-badge op-badge-ok">Staged for review</span></div>' +
          '<p class="op-note">File: <code>' + esc(inbox.remote_name || 'config.json') + '</code> · SHA <code>' + esc(inbox.sha256.slice(0, 12)) + '</code>' +
          (sum.approved_by ? ' · Approved by ' + esc(sum.approved_by) : '') +
          '. Reviewing loads it into the validator below; nothing is applied until you confirm.</p>';
        inboxBtn.disabled = opState.busy || st.frozen;
      } else if (inbox && (inbox.status === 'rejected' || inbox.status === 'ambiguous')) {
        inboxBox.hidden = false;
        inboxSummaryEl.innerHTML =
          '<div class="op-archive-head"><strong>Google Drive Return Inbox</strong><span class="op-badge op-badge-warn">' + esc(inbox.status) + '</span></div>' +
          '<p class="op-msg op-msg-err">' + esc(inbox.error || 'Return Inbox file could not be staged.') + '</p>';
        inboxBtn.disabled = true;
      } else {
        inboxBox.hidden = true;
        inboxBtn.disabled = true;
      }
    }

    const coh = st.cohort || { status: 'missing' };
    if (topAgePill) {
      topAgePill.textContent = coh.status === 'active'
        ? 'Day ' + coh.day + '/14 · ' + coh.provisional_floor_target_c + '°C'
        : 'Age: ' + coh.status;
    }
    if (ageEl) {
      ageEl.innerHTML =
        '<div class="op-kv-grid">' +
        '<div><span>Cohort Status</span><strong>' + esc(coh.status) + '</strong></div>' +
        '<div><span>Brooding Day</span><strong>' + esc(coh.day != null ? 'Day ' + coh.day + ' of 14' : 'Unavailable') + '</strong></div>' +
        '<div><span>Provisional Floor Target</span><strong>' + esc(coh.provisional_floor_target_c != null ? coh.provisional_floor_target_c + ' °C' : 'None') + '</strong></div>' +
        '<div><span>Started UTC</span><strong>' + esc(coh.started_utc || 'Not started') + '</strong></div>' +
        '</div>' +
        '<p class="op-note">' + esc(coh.reason || '') + ' Air comfort band is not validated; camera and microphone never control heaters or fans.</p>';
    }

    if (rbBtn) rbBtn.disabled = opState.busy || st.frozen || !st.active_sha;
    if (startAgeBtn) startAgeBtn.disabled = opState.busy || coh.status === 'active' || coh.status === 'clock_rollback' || coh.status === 'post_study';
    if (resetAgeBtn) resetAgeBtn.disabled = opState.busy || !coh.started_utc;
    if (applyBtn) applyBtn.disabled = opState.busy || st.frozen || !opState.lastPreview || !opState.lastPreview.valid || opState.lastPreview.active_sha !== st.active_sha;
    const valBtn = $('op-validate-btn');
    if (valBtn) valBtn.disabled = opState.busy;
  }

  function renderPreview(preview) {
    const box = $('op-preview-box');
    if (!box) return;
    if (!preview) {
      box.innerHTML = '';
      return;
    }
    const cfg = preview.config;
    const rows = (preview.diff || []).map((d) =>
      '<tr class="' + (d.changed ? 'op-changed' : '') + '"><td>' + esc(d.field) + '</td><td>' + esc(d.before) + '</td><td>' + esc(d.after) + '</td></tr>'
    ).join('');
    box.innerHTML =
      '<div class="op-preview-card">' +
      '<div><strong>Validated ' + esc(cfg.schema) + '</strong> · SHA <code>' + esc((preview.sha256 || '').slice(0, 12)) + '</code> · Approved by ' + esc(cfg.approved_by) + '</div>' +
      (rows
        ? '<table class="op-diff-table"><thead><tr><th>Parameter</th><th>Current</th><th>New</th></tr></thead><tbody>' + rows + '</tbody></table>'
        : '<div class="op-note">Counting: ' + esc(cfg.eyes.counting_threshold) +
          ' · Clumping R &lt; ' + esc(cfg.behavior.clumping_r_max) +
          ' · Dispersion R &gt; ' + esc(cfg.behavior.dispersion_r_min) +
          ' · Voice ratio &gt;= ' + esc(cfg.behavior.voice_ratio_min) +
          ' · Distress: ' + esc(cfg.ears.threshold) + ' (' + esc(cfg.ears.vote_k) + '/' + esc(cfg.ears.vote_n) + ')</div>') +
      '</div>';
  }

  function invalidatePreview(opts) {
    const clearMsg = !opts || opts.clearMsg !== false;
    const bumpRev = !opts || opts.bumpRev !== false;
    if (bumpRev) opState.inputRev += 1;
    const hadPreview = Boolean(opState.lastPreview);
    opState.lastPreview = null;
    renderPreview(null);
    const confirmBox = $('op-apply-confirm');
    if (confirmBox) confirmBox.checked = false;
    if (clearMsg) setMsg('op-import-msg', '', '');
    if (hadPreview || clearMsg) renderStatus();
  }

  async function refreshStatus() {
    const prevLocal = opState.localAvailable;
    const prevSha = opState.status ? opState.status.active_sha : null;
    const st = await apiGetStatus();
    if (st && st.mode === 'local_operator') {
      opState.localAvailable = true;
      opState.csrfToken = st.csrf_token;
      opState.status = st;
      if (
        (!prevLocal && opState.lastPreview) ||
        (opState.lastPreview && opState.lastPreview.active_sha && opState.lastPreview.active_sha !== st.active_sha) ||
        (prevSha && prevSha !== st.active_sha && opState.lastPreview)
      ) {
        invalidatePreview({ clearMsg: true, bumpRev: true });
      }
    } else {
      opState.localAvailable = false;
      opState.csrfToken = null;
      opState.status = null;
      if (prevLocal && opState.lastPreview) {
        invalidatePreview({ clearMsg: true, bumpRev: true });
      }
    }
    renderStatus();
  }

  async function handleInboxPreview() {
    if (opState.busy || !opState.localAvailable || !opState.status) return;
    const arch = opState.status.archive;
    const inbox = arch && arch.available ? arch.inbox : null;
    if (!inbox || inbox.status !== 'staged' || !inbox.sha256) {
      setMsg('op-import-msg', 'No staged Drive Return Inbox configuration is currently available.', 'err');
      return;
    }
    invalidatePreview({ clearMsg: true, bumpRev: true });
    const revAtStart = opState.inputRev;
    const shaAtStart = opState.status.active_sha;
    opState.busy = true;
    renderStatus();
    try {
      const res = await apiPost('/api/operator/inbox/preview', { expected_sha256: inbox.sha256 });
      if (
        opState.inputRev !== revAtStart ||
        !opState.localAvailable ||
        (opState.status && shaAtStart && opState.status.active_sha !== shaAtStart)
      ) {
        return;
      }
      if (!res.ok) {
        setMsg('op-import-msg', 'Drive Inbox rejected by Pi: ' + (res.data.error || 'validation failed'), 'err');
        return;
      }
      if (res.data.batch_verified !== true || typeof res.data.raw_json !== 'string') {
        setMsg('op-import-msg', 'Drive Inbox preview failed provenance check.', 'err');
        return;
      }
      const textarea = $('op-json-input');
      if (textarea) textarea.value = res.data.raw_json;
      opState.lastPreview = { ...res.data, rawText: res.data.raw_json, inputRev: revAtStart };
      renderPreview(opState.lastPreview);
      setMsg(
        'op-import-msg',
        'Loaded from Drive Return Inbox and verified against Pi Cycle 1 batch.json. Check the diff and confirm to apply.',
        'ok'
      );
    } catch (err) {
      if (opState.inputRev === revAtStart) {
        setMsg('op-import-msg', 'Drive Inbox preview error: ' + (err && err.message ? err.message : String(err)), 'err');
      }
    } finally {
      opState.busy = false;
      renderStatus();
    }
  }

  async function handleValidate() {
    if (opState.busy) return;
    const textarea = $('op-json-input');
    const raw = textarea ? textarea.value : '';
    const revAtStart = opState.inputRev;
    const localAtStart = opState.localAvailable;
    const shaAtStart = opState.status ? opState.status.active_sha : null;
    opState.lastPreview = null;
    renderPreview(null);
    const confirmBox = $('op-apply-confirm');
    if (confirmBox) confirmBox.checked = false;
    opState.busy = true;
    renderStatus();
    try {
      const local = validateRawV3Text(raw);
      const localSha = await sha256Hex(local.normalized);
      if (opState.inputRev !== revAtStart || (textarea && textarea.value !== raw)) {
        return;
      }
      if (opState.localAvailable && localAtStart) {
        const res = await apiPost('/api/operator/preview', { raw_json: local.normalized });
        if (
          opState.inputRev !== revAtStart ||
          (textarea && textarea.value !== raw) ||
          !opState.localAvailable ||
          (opState.status && shaAtStart && opState.status.active_sha !== shaAtStart)
        ) {
          return;
        }
        if (!res.ok) {
          setMsg('op-import-msg', 'Rejected by Pi: ' + (res.data.error || 'validation failed'), 'err');
          return;
        }
        if (res.data.batch_verified !== true) {
          opState.lastPreview = null;
          renderPreview(null);
          setMsg(
            'op-import-msg',
            'Cannot apply: local Cycle 1 batch.json is missing on the Pi, so provenance could not be verified.',
            'err'
          );
          return;
        }
        opState.lastPreview = { ...res.data, rawText: local.normalized, inputRev: revAtStart };
        renderPreview(opState.lastPreview);
        setMsg('op-import-msg', 'Schema and Pi provenance verified. Ready to apply.', 'ok');
      } else if (!opState.localAvailable && !localAtStart) {
        opState.lastPreview = {
          valid: true,
          sha256: localSha || '',
          config: local.config,
          diff: [],
          rawText: local.normalized,
          inputRev: revAtStart,
        };
        renderPreview(opState.lastPreview);
        setMsg('op-import-msg', 'Valid thermohuddle.config.v3 JSON (read-only preview; run Pi-local operator server to apply).', 'ok');
      } else {
        setMsg('op-import-msg', 'Operator connection mode changed during validation; click Validate & Preview again.', 'err');
      }
    } catch (err) {
      if (opState.inputRev === revAtStart) {
        setMsg('op-import-msg', 'Rejected: ' + (err && err.message ? err.message : String(err)), 'err');
      }
    } finally {
      opState.busy = false;
      renderStatus();
    }
  }

  async function handleFileSelection(fileInput) {
    const file = fileInput && fileInput.files && fileInput.files[0];
    if (!file) return;
    invalidatePreview({ clearMsg: true, bumpRev: true });
    const revAtRead = opState.inputRev;
    if (opState.busy) {
      setMsg('op-import-msg', 'Wait for the current operation to finish before loading another file.', 'err');
      fileInput.value = '';
      return;
    }
    if (typeof file.size === 'number' && file.size > MAX_CONFIG_FILE_BYTES) {
      setMsg('op-import-msg', 'Rejected: JSON file is too large (max 256 KB).', 'err');
      fileInput.value = '';
      return;
    }
    try {
      let text;
      if (typeof file.arrayBuffer === 'function' && typeof TextDecoder !== 'undefined') {
        const buf = await file.arrayBuffer();
        text = new TextDecoder('utf-8', { fatal: true }).decode(buf);
      } else if (typeof file.text === 'function') {
        text = await file.text();
      } else {
        throw new Error('Browser cannot read this file.');
      }
      if (opState.inputRev !== revAtRead) return;
      const ta = $('op-json-input');
      if (ta) ta.value = text;
      fileInput.value = '';
      await handleValidate();
    } catch (err) {
      fileInput.value = '';
      if (opState.inputRev === revAtRead) {
        setMsg('op-import-msg', 'Could not read UTF-8 JSON file: ' + (err && err.message ? err.message : String(err)), 'err');
      }
    }
  }

  async function handleApply() {
    if (opState.busy || !opState.localAvailable || !opState.status || !opState.lastPreview || !opState.lastPreview.rawText) return;
    const textarea = $('op-json-input');
    if (opState.lastPreview.inputRev !== opState.inputRev || (textarea && normalizeConfigText(textarea.value) !== opState.lastPreview.rawText)) {
      setMsg('op-import-msg', 'JSON input changed since preview; click Validate & Preview again.', 'err');
      invalidatePreview({ clearMsg: false, bumpRev: false });
      return;
    }
    if (opState.lastPreview.active_sha !== opState.status.active_sha) {
      setMsg('op-import-msg', 'Active config changed since preview; click Validate & Preview again.', 'err');
      invalidatePreview({ clearMsg: false, bumpRev: false });
      return;
    }
    const by = requireOperatorName('op-import-msg', 'applying to the Pi');
    if (!by) return;
    const confirmBox = $('op-apply-confirm');
    if (!confirmBox || !confirmBox.checked) {
      setMsg('op-import-msg', 'Check the confirmation box before applying to the Pi.', 'err');
      return;
    }
    opState.busy = true;
    renderStatus();
    setMsg('op-import-msg', 'Applying config and verifying vision + audio workers...', '');
    try {
      const res = await apiPost('/api/operator/apply', {
        raw_json: opState.lastPreview.rawText,
        by,
        expected_active_sha: opState.lastPreview.active_sha,
        confirm: true,
      });
      if (res.ok && res.data.verified) {
        setMsg('op-import-msg', 'Applied and verified on both vision and audio workers (' + res.data.sha256.slice(0, 12) + ').', 'ok');
        opState.lastPreview = null;
        if (confirmBox) confirmBox.checked = false;
        renderPreview(null);
      } else {
        const detail = res.data.rollback_detail ? ' Rollback: ' + res.data.rollback_detail : '';
        setMsg('op-import-msg', 'Apply did not verify: ' + (res.data.error || 'failed') + '.' + detail, 'err');
      }
    } catch (err) {
      setMsg('op-import-msg', 'Network or server error while applying: ' + (err && err.message ? err.message : String(err)), 'err');
    } finally {
      opState.busy = false;
      await refreshStatus();
    }
  }

  async function handleRollback() {
    if (opState.busy || !opState.localAvailable || !opState.status) return;
    const by = requireOperatorName('op-import-msg', 'rolling back');
    if (!by) return;
    if (!window.confirm('Roll back to the previous active calibration config and restart inference workers?')) return;
    opState.busy = true;
    renderStatus();
    setMsg('op-import-msg', 'Rolling back and verifying workers...', '');
    try {
      const res = await apiPost('/api/operator/rollback', {
        by,
        expected_active_sha: opState.status.active_sha,
        confirm: true,
      });
      if (res.ok && res.data.verified) {
        setMsg('op-import-msg', 'Rolled back and verified (' + res.data.sha256.slice(0, 12) + ').', 'ok');
      } else {
        setMsg('op-import-msg', 'Rollback warning: ' + (res.data.error || res.data.restart_message || 'unverified'), 'err');
      }
    } catch (err) {
      setMsg('op-import-msg', 'Network or server error during rollback: ' + (err && err.message ? err.message : String(err)), 'err');
    } finally {
      opState.busy = false;
      await refreshStatus();
    }
  }

  async function handleAgeStart() {
    if (opState.busy || !opState.localAvailable) return;
    const by = requireOperatorName('op-age-msg', 'starting Day 1');
    if (!by) return;
    const note = ($('op-age-note') && $('op-age-note').value || '').trim();
    if (!window.confirm('Start Flock Age Day 1 right now on the Raspberry Pi?')) return;
    opState.busy = true;
    renderStatus();
    try {
      const res = await apiPost('/api/operator/cohort/start', { by, note, confirm: true });
      if (res.ok) {
        setMsg('op-age-msg', 'Cohort Day 1 started and saved to Pi.', 'ok');
      } else {
        setMsg('op-age-msg', 'Start failed: ' + (res.data.error || 'unknown error'), 'err');
      }
    } catch (err) {
      setMsg('op-age-msg', 'Network error starting Day 1: ' + (err && err.message ? err.message : String(err)), 'err');
    } finally {
      opState.busy = false;
      await refreshStatus();
    }
  }

  async function handleAgeReset() {
    if (opState.busy || !opState.localAvailable || !opState.status || !opState.status.cohort || !opState.status.cohort.started_utc) return;
    const by = requireOperatorName('op-age-msg', 'resetting Day 1');
    if (!by) return;
    const note = ($('op-age-note') && $('op-age-note').value || '').trim();
    if (!window.confirm('Reset Flock Age back to Day 1 for a new cohort? This replaces the current cohort start timestamp.')) return;
    opState.busy = true;
    renderStatus();
    try {
      const res = await apiPost('/api/operator/cohort/reset', {
        by,
        expected_started_utc: opState.status.cohort.started_utc,
        note,
        confirm: true,
      });
      if (res.ok) {
        setMsg('op-age-msg', 'Cohort reset to Day 1 on Pi.', 'ok');
      } else {
        setMsg('op-age-msg', 'Reset failed: ' + (res.data.error || 'unknown error'), 'err');
      }
    } catch (err) {
      setMsg('op-age-msg', 'Network error resetting Day 1: ' + (err && err.message ? err.message : String(err)), 'err');
    } finally {
      opState.busy = false;
      await refreshStatus();
    }
  }

  function openModal() {
    const m = $('opmodal');
    if (!m) return;
    m.classList.add('open');
    const saved = readSessionName();
    const nameInput = $('op-operator-name');
    if (nameInput && !nameInput.value && saved) nameInput.value = saved;
    if (!getOperatorName()) {
      setActiveView('name', { focusInput: true });
    } else {
      setActiveView(opState.activeView || 'name');
      const closeBtn = $('op-close-btn');
      if (closeBtn && typeof closeBtn.focus === 'function') closeBtn.focus();
    }
    refreshStatus();
  }

  function closeModal() {
    const m = $('opmodal');
    if (!m) return;
    m.classList.remove('open');
    const trigger = $('btn-operator');
    if (trigger && typeof trigger.focus === 'function') trigger.focus();
  }

  document.addEventListener('DOMContentLoaded', () => {
    const openBtn = $('btn-operator');
    const closeBtn = $('op-close-btn');
    const modal = $('opmodal');
    const fileInput = $('op-file-input');
    const nameInput = $('op-operator-name');
    const nameSaveBtn = $('op-name-save-btn');
    const nameClearBtn = $('op-name-clear-btn');

    const saved = readSessionName();
    if (nameInput && saved) nameInput.value = saved;
    setActiveView(saved ? 'age' : 'name');

    if (openBtn) openBtn.addEventListener('click', openModal);
    if (closeBtn) closeBtn.addEventListener('click', closeModal);
    if (modal) {
      modal.addEventListener('click', (e) => { if (e.target === modal) closeModal(); });
    }
    document.addEventListener('keydown', (e) => {
      if (e.key === 'Escape' && modal && modal.classList.contains('open')) closeModal();
    });

    const navName = $('op-nav-name');
    const navAge = $('op-nav-age');
    const navJson = $('op-nav-json');
    if (navName) navName.addEventListener('click', () => setActiveView('name', { focusInput: true }));
    if (navAge) navAge.addEventListener('click', () => setActiveView('age'));
    if (navJson) navJson.addEventListener('click', () => setActiveView('json'));

    if (nameSaveBtn) {
      nameSaveBtn.addEventListener('click', () => {
        const clean = writeSessionName(nameInput ? nameInput.value : '');
        if (nameInput) nameInput.value = clean;
        if (!clean) {
          setMsg('op-name-msg', 'Enter a non-empty operator name.', 'err');
          if (nameInput && typeof nameInput.focus === 'function') nameInput.focus();
        } else {
          setMsg('op-name-msg', 'Saved "' + clean + '" for this browser session.', 'ok');
        }
      });
    }
    if (nameClearBtn) {
      nameClearBtn.addEventListener('click', () => {
        writeSessionName('');
        if (nameInput) nameInput.value = '';
        setMsg('op-name-msg', 'Session operator name cleared.', '');
      });
    }
    if (nameInput) {
      nameInput.addEventListener('input', () => {
        writeSessionName(nameInput.value);
      });
    }

    if (fileInput) {
      fileInput.addEventListener('change', () => handleFileSelection(fileInput));
    }

    const jsonInput = $('op-json-input');
    if (jsonInput) {
      jsonInput.addEventListener('input', () => invalidatePreview({ clearMsg: true, bumpRev: true }));
    }

    const valBtn = $('op-validate-btn');
    const inboxPreviewBtn = $('op-inbox-preview-btn');
    const appBtn = $('op-apply-btn');
    const rbBtn = $('op-rollback-btn');
    const startBtn = $('op-age-start-btn');
    const resetBtn = $('op-age-reset-btn');
    if (valBtn) valBtn.addEventListener('click', handleValidate);
    if (inboxPreviewBtn) inboxPreviewBtn.addEventListener('click', handleInboxPreview);
    if (appBtn) appBtn.addEventListener('click', handleApply);
    if (rbBtn) rbBtn.addEventListener('click', handleRollback);
    if (startBtn) startBtn.addEventListener('click', handleAgeStart);
    if (resetBtn) resetBtn.addEventListener('click', handleAgeReset);

    refreshStatus();
  });
})(typeof window !== 'undefined' ? window : globalThis);
