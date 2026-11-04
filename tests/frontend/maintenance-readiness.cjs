const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

test('sorting summary separates ready moves from missing or unavailable destinations', () => {
  const html = fs.readFileSync('web/maintenance.html', 'utf8');
  const start = html.indexOf('function updateMisplacedReadiness(');
  assert.ok(start >= 0, 'Queue must show which videos can actually move');
  const end = html.indexOf('function renderFilteredMaintenance(', start);
  const summary = {}, button = {};
  const context = {playlistsMap: {available: 'Available'},
    document: {getElementById: id => ({'misplaced-readiness-summary': summary, 'btn-fix-all-misplaced': button})[id]}};
  vm.createContext(context);
  vm.runInContext(html.slice(start, end), context);
  context.updateMisplacedReadiness([{mapped_playlist_id: 'available'}, {mapped_playlist_id: null}, {mapped_playlist_id: 'deleted'}]);
  assert.match(summary.textContent, /1 ready to move.*2 need a destination/);
  assert.match(button.innerHTML, /Move ready.*1/);
  assert.equal(button.disabled, false);
  context.updateMisplacedReadiness([{mapped_playlist_id: null}]);
  assert.equal(button.disabled, true);
});
