'use strict';
const assert = require('node:assert/strict');
const { test } = require('node:test');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { EventEmitter } = require('node:events');

test('桌面查找菜单只转发通知，解绑后不再触发', () => {
  const ipcRenderer = new EventEmitter();
  const pages = {};
  const contextBridge = { exposeInMainWorld: (key, value) => { pages[key] = value; } };
  const source = fs.readFileSync(path.join(__dirname, '../src/preload.js'), 'utf8');
  vm.runInNewContext(source, { require: () => ({ ipcRenderer, contextBridge }) });
  const calls = [];
  const off = pages.yunmeng.onFind((...args) => calls.push(args));
  ipcRenderer.emit('app:find', { sender: true }, 'unused');
  off();
  ipcRenderer.emit('app:find');
  assert.deepEqual(calls, [[]]);
});
