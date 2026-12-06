const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const source = fs.readFileSync(path.join(__dirname, '../static/approach-panel.js'), 'utf8');

function harness(fetch) {
  const items = new Map();
  const get = id => {
    if (!items.has(id)) items.set(id, { textContent: '', disabled: false, addEventListener() {} });
    return items.get(id);
  };
  const context = vm.createContext({ document: { getElementById: get }, fetch });
  vm.runInContext(source, context);
  return { get, panel: context.M1ApproachPanel };
}

test('vendor arrival feedback does not become a physical completion claim', () => {
  const h = harness();
  h.panel.render({ state: 'arrived', completion_confirmed: false, physical_stop_confirmed: false });
  assert.equal(h.get('approach-state').textContent, '到达尚未确认');
  h.panel.render({ state: 'arrived', completion_confirmed: true, physical_stop_confirmed: true });
  assert.equal(h.get('approach-state').textContent, '已到达并停稳');
});

test('unknown and disconnected ranges cannot appear as zero or a live target', () => {
  const h = harness();
  h.panel.render({ state: 'approaching', active: true, target: { range_verified: false, distance_m: null } });
  assert.equal(h.get('approach-distance').textContent, '距离未确认');
  h.panel.render({ state: 'approaching', active: true, target: { range_verified: true, distance_m: 1.3 } }, false);
  assert.equal(h.get('approach-distance').textContent, '距离未确认');
  assert.equal(h.get('approach-stop').disabled, true);
});

test('readiness inspection only reads and explains missing calibration and mounting', async () => {
  const calls = [];
  const h = harness(async (...args) => {
    calls.push(args);
    return { ok: true, json: async () => ({ perception: { blocking_reasons: ['perception_profile_unavailable'] },
      sensors: { business: { is_on_car: 0, is_on_charger: 1, is_charging: 1 } } }) };
  });
  await h.panel.inspect();
  assert.deepEqual(calls, [['/api/approach/preflight']]);
  assert.match(h.get('approach-check-detail').textContent, /联合标定.*尚未上小车.*充电桩/);
});

test('vendor motion displays vendor distance and ignores diagnostic calibration gates', async () => {
  const h = harness(async () => ({ ok: true, json: async () => ({
    controller: { perception_mode: 'vendor_polar' }, native_session: { ready: true },
    perception: { blocking_reasons: ['perception_profile_unavailable'] },
    sensors: { business: { is_on_car: 1, is_on_charger: 0, is_charging: 0 } },
  }) }));
  await h.panel.inspect();
  assert.equal(h.get('approach-check-detail').textContent, '基础条件已就绪，发起后由厂家获取人物目标');
  h.panel.render({ state: 'arrived', completion_confirmed: true, physical_stop_confirmed: true,
    target: { source: '/audio_track/polar_target', distance_m: .33 } });
  assert.equal(h.get('approach-distance').textContent, '厂家约 0.33 米');
  assert.equal(h.get('approach-detail').textContent, '厂家报告到达，底盘已确认停稳');
});
