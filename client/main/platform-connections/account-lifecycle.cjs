'use strict';
const fs = require('node:fs'), path = require('node:path'), crypto = require('node:crypto');
const runtime = require('./runtime.cjs');
const { assertNoLinks } = require('../plugin-resources');
const MARKER = '.soduwork-connection-state.json';
const INVALID_STATE = 'EPLATFORMCONNECTIONSTATE';
function location(app, key, scope) {
  const p = runtime.paths(app, key, scope), file = path.join(p.account, MARKER);
  assertNoLinks(p.root, file);
  return { ...p, file };
}
function read(app, key, scope) {
  const p = location(app, key, scope);
  let data;
  try { data = fs.readFileSync(p.file, 'utf8'); }
  catch (error) {
    if (error.code === 'ENOENT') return { revision: '', disconnected: false, connecting: false };
    throw Error('无法读取本机连接状态，请检查文件权限', { cause: error });
  }
  try {
    const value = JSON.parse(data);
    if (value.schema !== 1 || typeof value.revision !== 'string' || typeof value.disconnected !== 'boolean') throw Error();
    return value;
  } catch (_) {
    throw Object.assign(Error('本机连接状态记录已损坏，请先断开本机连接，再重新连接'), { code: INVALID_STATE });
  }
}
function write(app, key, scope, value) {
  const p = location(app, key, scope);
  const temporary = p.file + '.' + crypto.randomUUID() + '.next';
  const fd = fs.openSync(temporary, 'wx', 0o600);
  try {
    try { fs.writeFileSync(fd, JSON.stringify({ schema: 1, ...value })); fs.fsyncSync(fd); }
    finally { fs.closeSync(fd); }
    fs.renameSync(temporary, p.file);
  } catch (error) {
    try { fs.unlinkSync(temporary); } catch (_) { /* Preserve the original write failure. */ }
    throw error;
  }
  return value;
}
function begin(app, key, scope, disconnected, recoverRegistration) {
  let previous;
  if (key === 'feishu') {
    try { previous = read(app, key, scope); }
    catch (error) {
      if (!disconnected || error.code !== INVALID_STATE || !recoverRegistration) throw error;
      previous = { recovering: true, registration: recoverRegistration() };
    }
  }
  return write(app, key, scope, { revision: crypto.randomUUID(), disconnected, connecting: !disconnected, cleanupPending: disconnected,
    ...(previous?.registration ? { registration: previous.registration } : {}),
    ...(disconnected && previous?.recovering ? { recovering: true } : {}) });
}
function bindRegistration(app, scope, id, url) {
  const state = read(app, 'feishu', scope);
  if (state.disconnected) throw Error('连接操作已取消');
  return write(app, 'feishu', scope, {...state, registration:{id,url}});
}
function finish(app, key, scope, revision) {
  const current = read(app, key, scope);
  if (current.revision !== revision || current.disconnected) throw Error('连接操作已取消');
  return write(app, key, scope, { ...current, connecting: false });
}
function completeDisconnect(app, key, scope, revision) {
  const current = read(app, key, scope);
  if (current.revision !== revision || !current.disconnected) throw Error('连接状态已变化，请重新检查');
  return write(app, key, scope, { ...current, cleanupPending: false });
}
function current(app, key, scope, revision) {
  const value = read(app, key, scope);
  return value.revision === revision && !value.disconnected;
}
function clear(app, key, scope) {
  const p = location(app, key, scope);
  const account = fs.realpathSync(p.account), root = fs.realpathSync(p.root);
  if (!runtime.inside(root, account) || account === root) throw Error('连接授权目录越界');
  const targets = fs.readdirSync(p.account).filter(name => name !== MARKER && name !== '.soduwork-hub-binding.json').map(name => path.join(p.account, name));
  const check = target => {
    if (!runtime.inside(account, path.resolve(target)) || path.resolve(target) === account) throw Error('连接授权目录越界');
    assertNoLinks(p.root, target);
    const info = fs.lstatSync(target);
    if (info.isSymbolicLink()) throw Error('连接授权目录不能包含链接');
    if (info.isDirectory()) for (const name of fs.readdirSync(target)) check(path.join(target, name));
    else if (!info.isFile()) throw Error('连接授权目录包含不支持的文件');
  };
  // Validate every target before clearing dedicated authorization storage; exclude installation, other-account, and business directories.
  targets.forEach(check);
  targets.forEach(target => fs.rmSync(target, { recursive: true, force: false }));
}
module.exports = { read, begin, finish, completeDisconnect, bindRegistration, current, clear, MARKER, INVALID_STATE };
