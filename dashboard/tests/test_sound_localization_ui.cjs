const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const root = path.resolve(__dirname, '..');
const source = fs.readFileSync(path.join(root, 'static/app.js'), 'utf8');
const fragment = source.slice(source.indexOf('const soundLocalizationView ='), source.indexOf('function headTrackingExplanation('));

function harness(fetchImpl = async () => ({ ok: true, status: 200, json: async () => ({ collecting: true }) })) {
  const elements = new Map();
  const element = id => {
    if (!elements.has(id)) elements.set(id, { textContent: '', disabled: false, hidden: true,
      dataset: {}, value: 0, className: '', querySelector: () => element(id + '-label') });
    return elements.get(id);
  };
  const context = vm.createContext({
    $: element, text: (id, value) => { element(id).textContent = value; },
    number: (value, digits, suffix = '') => Number(value).toFixed(digits) + suffix,
    age: value => Math.round(value * 1000) + ' ms',
    fetch: fetchImpl, AbortController, setTimeout, clearTimeout,
  });
  vm.runInContext(fragment, context);
  return { elements, element, context, render: (data, connected = true) => {
    context.data = data;
    context.connected = connected;
    vm.runInContext('renderSoundLocalization(data, connected)', context);
  } };
}

function base() {
  return { online: true, valid: false, reason: 'uncalibrated', azimuth_deg: null,
    capture: { online: true }, calibration: { calibrated: false, draft_templates: [] } };
}

test('invalid or null direction is never shown as a zero-degree source', () => {
  const h = harness();
  h.render(base());
  assert.equal(h.element('sound-localization-direction').textContent, '暂无可靠方向');
  assert.match(h.element('sound-localization-detail').textContent, /标定/);
  h.render({ ...base(), valid: true, azimuth_deg: 0, age_ms: 20, quality_score: 0,
    calibration: { calibrated: true } });
  assert.match(h.element('sound-localization-direction').textContent, /前方.*0°/);
  assert.equal(h.element('sound-localization-quality').textContent, '0.00');
});

test('360-degree fingerprint result labels score width as not a confidence interval', () => {
  const h = harness();
  h.render({ ...base(), valid: true, azimuth_deg: -117.4, quality_score: .81,
    source: 'cross_spectrum_fingerprint', frame: 'base_link', resolution_deg: 1,
    sector_resolution_deg: 30, sector_deg: -120, score_peak_width_deg: 8,
    angular_uncertainty_deg: 8, uncertainty_calibrated: false,
    fingerprint_margin: .247, calibration: { calibrated: true, scope: 'horizontal_360',
      active_model: { mode: 'empirical_cross_spectrum' } } });
  assert.match(h.element('sound-localization-direction').textContent, /右侧.*-117.4°/);
  assert.match(h.element('sound-localization-detail').textContent, /连续 1°.*30° 标定扇区 -120°.*得分峰宽 8°（非置信区间）.*0.25/);
  assert.equal(h.element('sound-localization-frame').textContent, '机器人坐标');
  assert.equal(h.element('sound-calibration-left').disabled, true);
  assert.equal(h.element('sound-calibration-commit').disabled, true);
  assert.match(h.element('sound-calibration-model').textContent, /12 方向/);
});

test('calibration progress and draft readiness control all three sample actions', () => {
  const h = harness();
  h.render({ ...base(), calibration: { collecting: true, label: 'left', remaining_seconds: 2.5,
    accepted_frames: 10, progress: 0.4 } });
  assert.equal(h.element('sound-calibration-left').disabled, true);
  assert.equal(h.element('sound-calibration-right').disabled, true);
  assert.equal(h.element('sound-calibration-progress').value, 0.4);
  assert.match(h.element('sound-calibration-status').textContent, /左前.*2.5 秒/);
  h.render({ ...base(), calibration: { can_commit: true,
    draft_templates: ['left', 'front', 'right'].map(label => ({ label })) } });
  assert.equal(h.element('sound-calibration-commit').disabled, false);
  assert.match(h.element('sound-calibration-left').textContent, /重采/);
});

test('WebSocket loss disables calibration and hides old valid direction', () => {
  const h = harness();
  h.render({ ...base(), valid: true, azimuth_deg: 45 }, false);
  assert.equal(h.element('sound-calibration-left').disabled, true);
  assert.equal(h.element('sound-calibration-commit').disabled, true);
  assert.equal(h.element('sound-localization-direction').textContent, '暂无可靠方向');
});

test('recent bearing is shown as history while current invalid direction stays invalid', () => {
  const h = harness();
  const data = { ...base(), reason: 'silent', calibration: { calibrated: true },
    quality_score: 0,
    recent_observation: { available: true, azimuth_deg: 45, age_ms: 1200, max_age_ms: 3000, quality_score: .72 } };
  h.render(data);
  assert.match(h.element('sound-localization-direction').textContent, /当前无新定位；最近左侧.*1.2 秒前/);
  assert.match(h.element('sound-localization-detail').textContent, /当前没有新的可靠定位/);
  assert.equal(h.element('sound-localization-pill-label').textContent, '最近观测');
  assert.equal(h.element('sound-localization-quality').textContent, '0.72');
  h.render({ ...data, recent_observation: { ...data.recent_observation, age_ms: 3001 } });
  assert.equal(h.element('sound-localization-direction').textContent, '暂无可靠方向');
  h.render(data, false);
  assert.equal(h.element('sound-localization-direction').textContent, '暂无可靠方向');
  h.render({ ...data, recent_observation: { ...data.recent_observation, azimuth_deg: null } });
  assert.equal(h.element('sound-localization-direction').textContent, '暂无可靠方向');
});

test('a second click cannot create another calibration request while one is pending', async () => {
  let resolve;
  let calls = 0;
  const h = harness(() => { calls += 1; return new Promise(done => { resolve = done; }); });
  h.render(base());
  const first = vm.runInContext('updateSoundCalibration("start", {label:"left",azimuth_deg:45,duration_seconds:4})', h.context);
  const second = vm.runInContext('updateSoundCalibration("start", {label:"front",azimuth_deg:0,duration_seconds:4})', h.context);
  assert.equal(calls, 1);
  assert.equal(h.element('sound-calibration-right').disabled, true);
  resolve({ ok: true, status: 200, json: async () => ({ collecting: true, label: 'left' }) });
  await first;
  await second;
  assert.equal(h.element('sound-calibration-right').disabled, true);
});

test('server calibration errors are visible and the user can retry', async () => {
  const h = harness(async () => ({ ok: false, status: 409,
    json: async () => ({ error: { message: '采样人声不足' } }) }));
  h.render(base());
  await vm.runInContext('updateSoundCalibration("start", {label:"left",azimuth_deg:45,duration_seconds:4})', h.context);
  assert.match(h.element('sound-localization-error').textContent, /采样人声不足/);
  assert.equal(h.element('sound-calibration-left').disabled, false);
});

test('HTML keeps all calibration controls and has no duplicate IDs', () => {
  const html = fs.readFileSync(path.join(root, 'static/index.html'), 'utf8');
  const ids = [...html.matchAll(/\bid="([^"]+)"/g)].map(match => match[1]);
  assert.equal(ids.length, new Set(ids).size);
  for (const id of ['sound-calibration-left', 'sound-calibration-front', 'sound-calibration-right',
    'sound-calibration-commit', 'sound-calibration-reset', 'head-tracking-toggle']) {
    assert.ok(ids.includes(id), id);
  }
});
