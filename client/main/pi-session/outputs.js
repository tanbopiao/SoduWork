
















const fs = require('fs');
const path = require('path');
const { fileURLToPath } = require('url');
const deliveryContract = require('../conversation/delivery-contract');
const fileChangeJournal = require('../conversation/file-change-journal');
const metadata = require('../conversation/metadata-snapshot.cjs');
const { mtimeMs } = require('../file-stat-time.cjs');

const SKIP_DIRS = new Set(['skills', 'node_modules', '.git', '.pi', '__pycache__', '.venv', 'node-compile-cache']);
const SKIP_EXT = new Set(['.tmp', '.part', '.crdownload', '.swp']);
const MAX_FILES = 60;
const SCAN_CAP = MAX_FILES + 1;       // Scan one extra entry to distinguish an exact limit from truncation.
const MAX_DEPTH = 3;
const IO_LIMIT = 16;
const pendingScans = new Map();
const journalIds = new WeakMap();
let nextJournalId = 0;
const ioQueue = [];
let activeIO = 0;

// All sessions share this bound. A large old workspace may have no matching
// outputs at all, so the 60-result cap cannot bound its filesystem work.
function fileIO(operation) {
  return new Promise((resolve, reject) => {
    const run = () => {
      activeIO++;
      Promise.resolve().then(operation).then(resolve, reject).finally(() => {
        activeIO--;
        ioQueue.shift()?.();
      });
    };
    if (activeIO < IO_LIMIT) run(); else ioQueue.push(run);
  });
}

function _skip(name) {
  if (!name || name.startsWith('.') || name.startsWith('~$')) return true;
  return SKIP_EXT.has(path.extname(name).toLowerCase());
}

/* Synchronous compatibility entry for legacy API users and tests. Main-process requests use
   scanAsync: the result cap does not bound visits to older workspace files. */
function collect(dir, since, depth, out, changed, root = dir, verifyBefore = since) {
  if (depth > MAX_DEPTH || out.length >= SCAN_CAP) return out;
  let entries;
  try { entries = fs.readdirSync(dir, { withFileTypes: true }); } catch (e) { return out; }
  // Read this directory's files before descending. An alphabetically earlier
  // runtime/cache subtree must not consume the entire index before a report
  // beside it is even considered. Do not exclude ordinary files under temp/.
  for (const ent of entries) {
    if (out.length >= SCAN_CAP) break;
    const name = ent.name;
    if (_skip(name)) continue;
    const full = path.join(dir, name);
    if (!ent.isFile()) continue;
    let st;
    try { st = fs.statSync(full); } catch (e) { continue; }
    // Compare at the same precision as stored output timestamps. Filesystem
    // conversion can report an exact millisecond as e.g. 123.999 instead of 124.
    const at = Math.round(st.mtimeMs);
    let recorded = false;
    const receipt = at < verifyBefore && changed?.get(full);
    if (matchesTimeAndSize(receipt, st.size, at)) {
      try {
        recorded = matchesDigest(receipt, st, metadata.digest(receipt.root, receipt.file, receipt.size));
      }
      catch (_) { /* A replaced or unreadable file cannot use its old receipt. */ }
    }
    if (since && at < since && !recorded) continue;
    out.push({ path: full, name, size: st.size, at, ...(recorded ? { recorded } : {}) });
  }
  for (const ent of entries) {
    if (out.length >= SCAN_CAP) break;
    if (!ent.isDirectory() || _skip(ent.name) || SKIP_DIRS.has(ent.name)) continue;
    collect(path.join(dir, ent.name), since, depth + 1, out, changed, root, verifyBefore);
  }
  return out;
}

async function collectAsync(dir, since, depth, out, changed, root = dir, verifyBefore = since) {
  if (depth > MAX_DEPTH || out.length >= SCAN_CAP) return out;
  let entries;
  try { entries = await fileIO(() => fs.promises.readdir(dir, { withFileTypes: true })); }
  catch (_) { return out; }
  const files = entries.filter(ent => ent.isFile() && !_skip(ent.name));
  for (let offset = 0; offset < files.length && out.length < SCAN_CAP; offset += IO_LIMIT) {
    const batch = await Promise.all(files.slice(offset, offset + IO_LIMIT).map(async ent => {
      const full = path.join(dir, ent.name);
      try {
        const st = await fileIO(() => fs.promises.stat(full));
        const at = Math.round(st.mtimeMs);
        const receipt = at < verifyBefore && changed?.get(full);
        const recorded = await matchesDigestAsync(receipt, st);
        if (since && at < since && !recorded) return null;
        return { path: full, name: ent.name, size: st.size, at, ...(recorded ? { recorded } : {}) };
      } catch (_) { return null; }
    }));
    // Concurrent metadata reads must not change which first 60 files win.
    for (const row of batch) {
      if (row && out.length < SCAN_CAP) out.push(row);
    }
  }
  for (const ent of entries) {
    if (out.length >= SCAN_CAP) break;
    if (!ent.isDirectory() || _skip(ent.name) || SKIP_DIRS.has(ent.name)) continue;
    await collectAsync(path.join(dir, ent.name), since, depth + 1, out, changed, root, verifyBefore);
  }
  return out;
}

/* List outputs newest first using since as the session-start boundary. */
function journalCandidates(cwd, journal, canonicalRoot) {
  // A completed content receipt can recover writes when the filesystem clock lags.
  // The regular walk still enforces directory, depth, symlink and count limits.
  if (!cwd || !journal || journal.truncated || !canonicalRoot || !Array.isArray(journal.files) ||
      path.resolve(journal.cwd || '') !== canonicalRoot) return new Map();
  return new Map(journal.files.filter(row =>
    ['created', 'modified', 'renamed'].includes(row.action) && row.after?.exists &&
    row.after.path === row.path && /^[a-f0-9]{64}$/.test(row.after.hash || '')
  ).map(({path: relative, after}) => [path.join(cwd, relative),
    { ...after, root: canonicalRoot, file: path.join(canonicalRoot, relative) }]));
}

function matchesTimeAndSize(receipt, size, at) {
  return receipt && receipt.size === size && size <= fileChangeJournal.DEFAULTS.maxHashBytes &&
    Math.round(receipt.mtimeMs) === at;
}

function matchesDigest(receipt, observed, { stat, revision }) {
  return stat.nlink === 1n && matchesTimeAndSize(receipt, Number(stat.size), Math.round(mtimeMs(stat))) &&
    Number(stat.dev) === observed.dev && Number(stat.ino) === observed.ino &&
    revision === receipt.hash;
}

async function matchesDigestAsync(receipt, observed) {
  if (!matchesTimeAndSize(receipt, observed.size, Math.round(observed.mtimeMs))) return false;
  try {
    const proof = await fileIO(() => metadata.digestAsync(receipt.root, receipt.file, receipt.size));
    return matchesDigest(receipt, observed, proof);
  } catch (_) { return false; }
}

async function withVerifiedJournal(files, cwd, root, journal) {
  const candidates = journalCandidates(cwd, journal, root);
  return Promise.all(files.map(async file => {
    const receipt = candidates.get(file.path);
    if (file.changedInTurn || !matchesTimeAndSize(receipt, file.size, file.at)) return file;
    const current = await fileIO(() => fs.promises.stat(file.path)).catch(() => null);
    return current && await matchesDigestAsync(receipt, current) ? { ...file, changedInTurn: true } : file;
  }));
}

function scan(cwd, since, turnSince, journal) {
  const scopeSince = Number(since) || 0, scopeTurn = Number(turnSince) || 0;
  let root;
  if (cwd && journal) { try { root = (fs.realpathSync.native || fs.realpathSync)(cwd); } catch (_) { /* No recovery outside a verified root. */ } }
  return scanned(cwd, scopeSince, scopeTurn,
    cwd ? collect(cwd, scopeSince, 0, [], journalCandidates(cwd, journal, root), cwd, Math.max(scopeSince, scopeTurn)) : []);
}

function scanned(cwd, since, turnSince, out) {
  const scope = { since: Number(since) || 0, turnSince: Number(turnSince) || 0 };
  const truncated = out.length > MAX_FILES;
  // The extra row only detects truncation. Select by the traversal priority
  // before sorting for display, so a newer overflow row cannot evict a root report.
  const files = out.slice(0, MAX_FILES).sort((a, b) => b.at - a.at).map(({ recorded, ...item }) => ({
    ...item,
    relative: path.relative(cwd, item.path).split(path.sep).join('/'),
    changedInTurn: Boolean(Number(turnSince) && (Number(item.at) >= Number(turnSince) || recorded)),
  }));
  const delivery = deliveryContract.classify(cwd || '', files);
  if (Number(turnSince)) {
    const verified = new Set(files.filter(file => file.changedInTurn && file.at < turnSince).map(file => file.relative));
    delivery.items = delivery.items.map((item) => ({
      ...item,
      changedInTurn: Number(item.at || 0) >= Number(turnSince) || verified.has(item.relative),
    }));
  }
  return { files, truncated, delivery, ...scope };
}

function scanAsync(cwd, since, turnSince, journal) {
  const scopeSince = Number(since) || 0, scopeTurn = Number(turnSince) || 0;
  if (journal && !journalIds.has(journal)) journalIds.set(journal, ++nextJournalId);
  const key = JSON.stringify([cwd || '', scopeSince, scopeTurn, journal ? journalIds.get(journal) : 0]);
  if (pendingScans.has(key)) return pendingScans.get(key);
  // Only share in-flight work, never stale file contents or a failed scan.
  const request = (async () => {
    const root = cwd && journal ? await fileIO(() => fs.promises.realpath(cwd)).catch(() => '') : '';
    return scanned(cwd, scopeSince, scopeTurn,
      cwd ? await collectAsync(cwd, scopeSince, 0, [], journalCandidates(cwd, journal, root), cwd, Math.max(scopeSince, scopeTurn)) : []);
  })()
    .finally(() => { if (pendingScans.get(key) === request) pendingScans.delete(key); });
  pendingScans.set(key, request);
  return request;
}

function list(cwd, since, turnSince) { return scan(cwd, since, turnSince).files; }

/*
 * Restrict renderer-opened files to this conversation's workspace.
 */
function inside(cwd, target) {
  if (!cwd || !target) return false;
  let root, p;
  try {
    const realpath = fs.realpathSync.native || fs.realpathSync;
    root = realpath(cwd);
    p = realpath(target);
  } catch (_) {
    return false;
  }
  const rel = path.relative(root, p);
  return !!rel && !rel.startsWith('..') && !path.isAbsolute(rel);
}

function navigation(cwd, raw) {
  let url;
  try { url = new URL(String(raw || '')); } catch (_) { return { kind: 'blocked' }; }
  if (url.protocol === 'http:' || url.protocol === 'https:') {
    return { kind: 'external', url: url.href };
  }
  if (url.protocol === 'file:') {
    try {
      const target = fileURLToPath(url);
      if (inside(cwd, target)) return { kind: 'inside', url: url.href, path: target };
    } catch (_) { /* malformed file URL */ }
  }
  return { kind: 'blocked' };
}

module.exports = { list, scan, scanAsync, withVerifiedJournal, inside, navigation, _collect: collect };
