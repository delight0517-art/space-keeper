// Space Keeper mobile: runs inside your own Google account. Only you can open it.
var SCAN_LIMIT = 1000;
var FOLDER = 'application/vnd.google-apps.folder';
var REPORT_PREFIX = 'spacekeeper-report-';

function doGet() {
  return HtmlService.createHtmlOutputFromFile('Index')
    .setTitle('Space Keeper')
    .addMetaTag('viewport', 'width=device-width, initial-scale=1');
}

function getOverview() {
  var quota = Drive.About.get({ fields: 'storageQuota' }).storageQuota;
  var files = Drive.Files.list({
    q: "'me' in owners and trashed = false and mimeType != '" + FOLDER + "'",
    orderBy: 'quotaBytesUsed desc',
    pageSize: SCAN_LIMIT,
    fields: 'nextPageToken,files(id,name,size,quotaBytesUsed,md5Checksum,modifiedTime,webViewLink)'
  });
  var rows = (files.files || []).map(function (f) {
    return { id: f.id, name: f.name, bytes: Number(f.quotaBytesUsed || f.size || 0),
             md5: f.md5Checksum || '', modifiedTime: f.modifiedTime, link: f.webViewLink };
  });
  return {
    quota: { limit: Number(quota.limit || 0), usage: Number(quota.usage || 0),
             drive: Number(quota.usageInDrive || 0), trash: Number(quota.usageInDriveTrash || 0) },
    scanned: rows.length,
    partial: !!files.nextPageToken,
    largest: rows.slice(0, 50),
    duplicates: duplicateGroups(rows).slice(0, 20),
    computers: macReports()
  };
}

// Same content checksum and size means the files are byte-for-byte copies.
function duplicateGroups(rows) {
  var groups = {};
  rows.forEach(function (row) {
    if (!row.md5 || !row.bytes) return;
    var key = row.md5 + ':' + row.bytes;
    (groups[key] = groups[key] || []).push(row);
  });
  return Object.keys(groups)
    .map(function (key) { return groups[key]; })
    .filter(function (group) { return group.length > 1; })
    .sort(function (a, b) { return b[0].bytes * (b.length - 1) - a[0].bytes * (a.length - 1); });
}

// Reports written by `spacekeeper mobile-publish` on your computers.
function macReports() {
  var found = Drive.Files.list({
    q: "'me' in owners and trashed = false and name contains '" + REPORT_PREFIX + "'",
    orderBy: 'modifiedTime desc',
    pageSize: 10,
    fields: 'files(id,name,size)'
  }).files || [];
  return found.filter(function (f) {
    return f.name.indexOf(REPORT_PREFIX) === 0 && Number(f.size) < 200000;
  }).map(function (f) {
    try {
      var report = JSON.parse(DriveApp.getFileById(f.id).getBlob().getDataAsString());
      return report.schemaVersion === 1 ? report : null;
    } catch (error) {
      return null;
    }
  }).filter(Boolean);
}

// Moves one file to the Drive trash (restorable for 30 days). Never deletes for good.
function trashFile(id, modifiedTime) {
  var file = Drive.Files.get(id, { fields: 'ownedByMe,mimeType,modifiedTime,trashed' });
  if (!file.ownedByMe || file.mimeType === FOLDER) throw new Error('내 파일만 휴지통으로 보낼 수 있습니다.');
  if (file.modifiedTime !== modifiedTime) throw new Error('목록을 본 뒤 파일이 바뀌었습니다. 새로 고침 후 다시 확인하세요.');
  Drive.Files.update({ trashed: true }, id);
  return { id: id };
}
