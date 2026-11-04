const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

test('queue polling continues when previous findings already exist', async () => {
  const html = fs.readFileSync('web/maintenance.html', 'utf8');
  const start = html.indexOf('async function runScanFromMaintenance()');
  const end = html.indexOf('function buildPlaylistOptionsHtml', start);
  let poll, stopped = false, loads = 0;
  const btn = {};
  const context = {
    document: {getElementById: () => btn}, window: {}, toast() {},
    authFetch: async () => ({ok: true, json: async () => ({status: 'queued'})}),
    loadMaintenance: async () => { loads++; },
    maintenanceData: {duplicated_videos: [{video_id: 'old'}]},
    setInterval: callback => { poll = callback; return 1; },
    clearInterval: () => { stopped = true; }, DOMPurify: {sanitize: x => x},
  };
  vm.createContext(context);
  vm.runInContext(html.slice(start, end), context);
  await context.runScanFromMaintenance();
  await poll();
  assert.equal(loads, 1);
  assert.equal(stopped, false);
  assert.equal(btn.disabled, true);
});
