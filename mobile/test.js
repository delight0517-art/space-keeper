// node mobile/test.js — runs Code.gs against a fake Drive.
const fs = require('fs'), vm = require('vm'), assert = require('assert'), path = require('path');
const updates = [];
let meta = { ownedByMe: true, mimeType: 'video/mp4', modifiedTime: 't1' };
const file = (id, md5, bytes) => ({ id, name: id, md5Checksum: md5, quotaBytesUsed: String(bytes), modifiedTime: 't1' });
const context = {
  Drive: {
    About: { get: () => ({ storageQuota: { limit: '100', usage: '40', usageInDriveTrash: '3' } }) },
    Files: {
      list: (o) => o.q.includes('name contains')
        ? { files: [{ id: 'r', name: 'spacekeeper-report-mac.json', size: '10' }, { id: 'x', name: 'old spacekeeper-report-', size: '1' }] }
        : { files: [file('a', 'm1', 9), file('b', 'm1', 9), file('c', 'm2', 5), file('d', '', 5)] },
      get: () => meta,
      update: (body, id) => updates.push([body.trashed, id]),
    },
  },
  DriveApp: { getFileById: () => ({ getBlob: () => ({ getDataAsString: () => '{"schemaVersion":1,"computer":"mac"}' }) }) },
};
vm.createContext(context);
vm.runInContext(fs.readFileSync(path.join(__dirname, 'Code.gs'), 'utf8'), context);
const data = context.getOverview();
assert.strictEqual(data.quota.usage, 40);
assert.strictEqual(data.duplicates.length, 1);
assert.strictEqual(data.duplicates[0].map((f) => f.id).join(), 'a,b');
assert.strictEqual(data.computers.length, 1);
assert.throws(() => context.trashFile('a', 'older'));
meta = { ...meta, ownedByMe: false };
assert.throws(() => context.trashFile('a', 't1'));
meta = { ownedByMe: true, mimeType: 'application/vnd.google-apps.folder', modifiedTime: 't1' };
assert.throws(() => context.trashFile('a', 't1'));
assert.strictEqual(updates.length, 0);
meta = { ownedByMe: true, mimeType: 'video/mp4', modifiedTime: 't1' };
context.trashFile('a', 't1');
assert.deepStrictEqual(updates, [[true, 'a']]);
console.log('mobile ok');

// The page script renders that data without errors (minimal fake DOM, not a real browser).
const node = () => ({ kids: [], textContent: '', append(...k) { this.kids.push(...k); } });
const ids = {};
let ok;
const run = { withSuccessHandler(f) { ok = f; return run; }, withFailureHandler() { return run; }, getOverview() { ok(data); } };
const page = { document: { getElementById: (i) => (ids[i] = ids[i] || node()), createElement: node }, google: { script: { run } } };
vm.createContext(page);
vm.runInContext(fs.readFileSync(path.join(__dirname, 'Index.html'), 'utf8').split('<script>')[1].split('</script>')[0], page);
assert.ok(ids.content.kids.length > 5);
assert.ok(ids.status.textContent.includes('40 B'));
console.log('page ok');
