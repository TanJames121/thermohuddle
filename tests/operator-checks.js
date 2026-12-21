'use strict';

const assert = require('node:assert/strict');
const op = require('../operator.js');

function validV3() {
  return {
    schema: 'thermohuddle.config.v3',
    version: 3,
    parent_sha256: 'a'.repeat(64),
    created_utc: '2026-12-18T12:00:00+00:00',
    approved_by: 'James',
    approved_utc: '2026-12-18T12:00:00+00:00',
    note: 'Cycle 1 reviewed',
    source: {
      cycle: 1,
      batch_sha256: 'b'.repeat(64),
      frames_labelled: 12,
      audio_windows_labelled: 10,
    },
    models: {
      eyes_sha256: op.EYES_ONNX_SHA,
      ears_sha256: op.EARS_ONNX_SHA,
    },
    eyes: {
      counting_threshold: 0.45,
      iou: 0.5,
      lighting: {
        min_mean_luma: 20,
        max_mean_luma: 235,
        min_std_luma: 8,
        max_dark_frac: 0.85,
        max_bright_frac: 0.85,
      },
    },
    ears: {
      threshold: 0.88,
      vote_k: 3,
      vote_n: 5,
      fan_blank_s: 600,
      quiet_floor_db: -55,
    },
    baseline: {
      eyes_counting_threshold: 0.4,
      ears_threshold: 0.9059,
      vote: [3, 5],
    },
    behavior: {
      clumping_r_max: 0.8,
      dispersion_r_min: 1.2,
      voice_ratio_min: 0.25,
    },
  };
}

let passed = 0;
function check(name, fn) {
  fn();
  passed++;
  console.log(`ok ${passed} - ${name}`);
}

check('valid v3 JSON passes strict validator and normalizes CRLF', () => {
  const raw = JSON.stringify(validV3(), null, 2).replace(/\n/g, '\r\n');
  const res = op.validateRawV3Text(raw);
  assert.equal(res.config.schema, 'thermohuddle.config.v3');
  assert.equal(res.normalized.endsWith('\n'), true);
  assert.equal(res.normalized.includes('\r'), false);
});

check('rejects duplicate nested JSON keys', () => {
  const raw = '{"schema":"thermohuddle.config.v3","behavior":{"clumping_r_max":0.7,"clumping_r_max":0.8}}';
  assert.throws(() => op.parseStrictJsonNoDups(raw), /Duplicate JSON key/);
});

check('rejects non-finite constants and trailing junk', () => {
  assert.throws(() => op.parseStrictJsonNoDups('{"a": NaN}'), /Non-finite/);
  assert.throws(() => op.parseStrictJsonNoDups('{"a": 1} {}'), /Trailing content/);
});

check('rejects __proto__ injection cleanly as unknown key', () => {
  const raw = JSON.stringify(validV3()).replace('"note":', '"__proto__":{},"note":');
  assert.throws(() => op.validateRawV3Text(raw), /unknown \[__proto__\]/);
});

check('rejects v2 schema, wrong model digest, Cycle 2 source, and out-of-range behavior', () => {
  const v2 = validV3();
  v2.schema = 'thermohuddle.config.v2';
  assert.throws(() => op.validateReviewedV3(v2), /Exact schema/);

  const badModel = validV3();
  badModel.models.ears_sha256 = '0'.repeat(64);
  assert.throws(() => op.validateReviewedV3(badModel), /ears_sha256/);

  const badCycle = validV3();
  badCycle.source.cycle = 2;
  assert.throws(() => op.validateReviewedV3(badCycle), /cycle must be 1/);

  const badBeh = validV3();
  badBeh.behavior.clumping_r_max = 0.95;
  assert.throws(() => op.validateReviewedV3(badBeh), /clumping_r_max/);
});

// === DOM & workflow checks via Node VM ===
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

function makeElement(id) {
  const attrs = {};
  const listeners = {};
  return {
    id,
    value: '',
    textContent: '',
    innerHTML: '',
    className: '',
    disabled: false,
    checked: false,
    hidden: false,
    focused: false,
    files: [],
    classList: {
      _set: new Set(),
      add(c) { this._set.add(c); },
      remove(c) { this._set.delete(c); },
      contains(c) { return this._set.has(c); },
    },
    setAttribute(k, v) { attrs[k] = String(v); },
    getAttribute(k) { return attrs[k]; },
    focus() { this.focused = true; },
    addEventListener(ev, fn) { (listeners[ev] = listeners[ev] || []).push(fn); },
    async trigger(ev, eventObj = {}) {
      for (const fn of listeners[ev] || []) {
        await fn(eventObj);
      }
    },
  };
}

function createMockEnv({ statusResp = null, previewHandler = null, storageThrows = false } = {}) {
  const ids = [
    'btn-operator', 'op-age-pill', 'opmodal', 'op-close-btn', 'op-mode-badge',
    'op-nav-name', 'op-nav-age', 'op-nav-json',
    'op-panel-name', 'op-panel-age', 'op-panel-json',
    'op-operator-name', 'op-name-save-btn', 'op-name-clear-btn', 'op-name-msg',
    'op-age-summary', 'op-age-note', 'op-age-start-btn', 'op-age-reset-btn', 'op-age-msg',
    'op-active-summary', 'op-file-input', 'op-json-input', 'op-preview-box',
    'op-apply-confirm', 'op-validate-btn', 'op-apply-btn', 'op-rollback-btn', 'op-import-msg',
  ];
  const els = Object.fromEntries(ids.map((id) => [id, makeElement(id)]));
  const docListeners = {};
  const store = new Map();
  const sessionStorage = storageThrows
    ? {
        getItem() { throw new Error('blocked'); },
        setItem() { throw new Error('blocked'); },
        removeItem() { throw new Error('blocked'); },
      }
    : {
        getItem(k) { return store.has(k) ? store.get(k) : null; },
        setItem(k, v) { store.set(k, String(v)); },
        removeItem(k) { store.delete(k); },
      };

  const posts = [];
  const fetch = async (url, opts = {}) => {
    if (url === '/api/operator/status') {
      const st = typeof statusResp === 'function' ? await statusResp() : statusResp;
      if (!st) return { ok: false, status: 404, headers: { get: () => 'text/plain' } };
      return { ok: true, status: 200, headers: { get: () => 'application/json' }, json: async () => st };
    }
    const body = opts.body ? JSON.parse(opts.body) : {};
    posts.push({ url, body });
    if (url === '/api/operator/preview' && previewHandler) {
      return previewHandler(body);
    }
    return {
      ok: true,
      status: 200,
      headers: { get: () => 'application/json' },
      json: async () => ({ valid: true, batch_verified: true, sha256: 'c'.repeat(64), active_sha: 'a'.repeat(64), config: validV3(), diff: [] }),
    };
  };

  const sandbox = {
    window: { confirm: () => true },
    document: {
      getElementById: (id) => els[id] || null,
      addEventListener: (ev, fn) => { (docListeners[ev] = docListeners[ev] || []).push(fn); },
    },
    sessionStorage,
    fetch,
    TextEncoder,
    TextDecoder,
    crypto: globalThis.crypto,
    console,
    setTimeout,
  };
  sandbox.window.window = sandbox.window;
  const src = fs.readFileSync(path.resolve(__dirname, '../operator.js'), 'utf8');
  vm.runInNewContext(src, sandbox);
  return {
    els,
    posts,
    async init() {
      for (const fn of docListeners.DOMContentLoaded || []) await fn();
      await new Promise((r) => setTimeout(r, 15));
    },
  };
}

async function runAsyncChecks() {
  const localStatus = {
    mode: 'local_operator',
    csrf_token: 'tok-1',
    active_sha: 'a'.repeat(64),
    frozen: false,
    lock: { cycle: 1, frozen_sha: null },
    cohort: { status: 'missing', day: null, started_utc: null },
    runtime_verification: { all_verified: true, workers: { vision: { verified: true }, audio: { verified: true } } },
  };

  // 6. Separated panels, sessionStorage fallback, and missing-name routing
  {
    const env = createMockEnv({ statusResp: localStatus, storageThrows: true });
    await env.init();
    assert.equal(env.els['op-panel-name'].hidden, false);
    assert.equal(env.els['op-panel-age'].hidden, true);
    assert.equal(env.els['op-panel-json'].hidden, true);

    // Switch to Flock Age and try starting Day 1 with empty name -> routes to Name + focuses input
    await env.els['op-nav-age'].trigger('click');
    assert.equal(env.els['op-panel-age'].hidden, false);
    assert.equal(env.els['op-panel-name'].hidden, true);
    env.els['op-age-note'].value = 'Cycle 1 note';
    await env.els['op-age-start-btn'].trigger('click');
    assert.equal(env.els['op-panel-name'].hidden, false);
    assert.equal(env.els['op-operator-name'].focused, true);
    assert.match(env.els['op-name-msg'].textContent, /Enter your operator name/);
    assert.equal(env.posts.length, 0);

    // Save name (with fallback memory storage) and verify unsent age note is preserved
    env.els['op-operator-name'].value = '  James  ';
    await env.els['op-name-save-btn'].trigger('click');
    assert.equal(env.els['op-operator-name'].value, 'James');
    await env.els['op-nav-age'].trigger('click');
    assert.equal(env.els['op-age-note'].value, 'Cycle 1 note');
    passed++;
    console.log(`ok ${passed} - separated Name/Age/JSON panels, storage fallback, and missing-name routing`);
  }

  // 7. File selection handles valid UTF-8, invalid UTF-8, oversize, and read failures cleanly
  {
    const env = createMockEnv({ statusResp: localStatus });
    await env.init();
    await env.els['op-nav-json'].trigger('click');

    // Oversize file rejected
    env.els['op-file-input'].files = [{ size: 300000, arrayBuffer: async () => new ArrayBuffer(4) }];
    await env.els['op-file-input'].trigger('change');
    assert.match(env.els['op-import-msg'].textContent, /too large/);

    // Invalid UTF-8 bytes rejected
    env.els['op-file-input'].files = [{ size: 4, arrayBuffer: async () => new Uint8Array([0xff, 0xfe, 0xfd]).buffer }];
    await env.els['op-file-input'].trigger('change');
    assert.match(env.els['op-import-msg'].textContent, /Could not read UTF-8/);

    // File read exception rejected cleanly
    env.els['op-file-input'].files = [{ size: 10, arrayBuffer: async () => { throw new Error('disk read error'); } }];
    await env.els['op-file-input'].trigger('change');
    assert.match(env.els['op-import-msg'].textContent, /disk read error/);

    // Valid UTF-8 v3 file loads and previews
    const validText = JSON.stringify(validV3(), null, 2) + '\n';
    const bytes = new TextEncoder().encode(validText);
    env.els['op-file-input'].files = [{ size: bytes.byteLength, arrayBuffer: async () => bytes.buffer }];
    await env.els['op-file-input'].trigger('change');
    assert.equal(env.els['op-apply-btn'].disabled, false);
    assert.match(env.els['op-import-msg'].textContent, /Ready to apply/);

    // Editing textarea invalidates preview, unchecks confirm, and clears stale success message
    env.els['op-apply-confirm'].checked = true;
    env.els['op-json-input'].value += ' ';
    await env.els['op-json-input'].trigger('input');
    assert.equal(env.els['op-apply-btn'].disabled, true);
    assert.equal(env.els['op-apply-confirm'].checked, false);
    assert.equal(env.els['op-import-msg'].textContent, '');
    assert.equal(env.els['op-preview-box'].innerHTML, '');
    passed++;
    console.log(`ok ${passed} - file upload validation, invalid UTF-8/oversize/read-error handling, and edit invalidation`);
  }

  // 8. Async preview race (editing textarea while preview request is in flight) discards stale preview
  {
    let releasePreview;
    const previewReady = new Promise((r) => { releasePreview = r; });
    const env = createMockEnv({
      statusResp: localStatus,
      previewHandler: async () => {
        await previewReady;
        return {
          ok: true,
          status: 200,
          headers: { get: () => 'application/json' },
          json: async () => ({ valid: true, batch_verified: true, sha256: 'c'.repeat(64), active_sha: 'a'.repeat(64), config: validV3(), diff: [] }),
        };
      },
    });
    await env.init();
    env.els['op-json-input'].value = JSON.stringify(validV3(), null, 2) + '\n';
    const pending = env.els['op-validate-btn'].trigger('click');
    await new Promise((r) => setTimeout(r, 10));
    // Edit while preview is in-flight
    env.els['op-json-input'].value += '\n';
    await env.els['op-json-input'].trigger('input');
    releasePreview();
    await pending;
    assert.equal(env.els['op-apply-btn'].disabled, true);
    assert.equal(env.els['op-preview-box'].innerHTML, '');
    passed++;
    console.log(`ok ${passed} - async preview race discards stale server response after textarea edit`);
  }

  // 9. Static read-only mode keeps all mutations disabled even with valid v3 preview
  {
    const env = createMockEnv({ statusResp: null });
    await env.init();
    env.els['op-json-input'].value = JSON.stringify(validV3(), null, 2) + '\n';
    await env.els['op-validate-btn'].trigger('click');
    assert.match(env.els['op-import-msg'].textContent, /read-only preview/);
    assert.equal(env.els['op-apply-btn'].disabled, true);
    assert.equal(env.els['op-rollback-btn'].disabled, true);
    assert.equal(env.els['op-age-start-btn'].disabled, true);
    assert.equal(env.els['op-age-reset-btn'].disabled, true);
    passed++;
    console.log(`ok ${passed} - static read-only mode keeps all mutation controls disabled`);
  }

  // 10. Missing local Cycle 1 batch.json (batch_verified=false) blocks preview caching and disables Apply
  {
    const env = createMockEnv({
      statusResp: localStatus,
      previewHandler: async () => ({
        ok: true,
        status: 200,
        headers: { get: () => 'application/json' },
        json: async () => ({ valid: true, batch_verified: false, sha256: 'c'.repeat(64), active_sha: 'a'.repeat(64), config: validV3(), diff: [] }),
      }),
    });
    await env.init();
    env.els['op-json-input'].value = JSON.stringify(validV3(), null, 2) + '\n';
    await env.els['op-validate-btn'].trigger('click');
    assert.equal(env.els['op-apply-btn'].disabled, true);
    assert.equal(env.els['op-preview-box'].innerHTML, '');
    assert.match(env.els['op-import-msg'].textContent, /batch\.json is missing/);
    passed++;
    console.log(`ok ${passed} - missing batch.json provenance (batch_verified=false) blocks apply and clears preview`);
  }

  console.log(`operator checks: ${passed} passed`);
}

runAsyncChecks().catch((err) => {
  console.error(err);
  process.exit(1);
});
