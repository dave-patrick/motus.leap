const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

test('bulk maintenance shows the reason for partial failures', async () => {
  const html = fs.readFileSync('web/maintenance.html', 'utf8');
  const start = html.indexOf('async function maintPost(');
  const end = html.indexOf('function maintKeep(', start);
  const notices = [];
  let loads = 0;
  const context = {
    window: {}, document: {body: {contains: () => false}},
    localStorage: {getItem: () => 'token'},
    fetch: async () => ({json: async () => ({status: 'partial', succeeded: 0, failed: 4, errors: ['Choose an existing destination']})}),
    toast: (...args) => notices.push(args), loadMaintenance: async () => { loads++; },
  };
  vm.createContext(context);
  vm.runInContext(html.slice(start, end), context);
  await context.maintPost({action: 'fix_all', type: 'misplaced'});
  assert.equal(notices[0][1], 'warning');
  assert.match(notices[0][0], /Choose an existing destination/);
  assert.equal(loads, 1);
});
