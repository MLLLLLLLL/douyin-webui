'use strict';

// 常驻签名进程：从 stdin 读取 JSON 请求，在同一个 vm 上下文中调用 douyin.js，
// 避免 PyExecJS 每次 call 都新起 Node 并重新执行整份脚本。

const fs = require('fs');
const path = require('path');
const readline = require('readline');
const vm = require('vm');

const scriptPath = process.argv[2] || path.join(__dirname, 'douyin.js');
const source = fs.readFileSync(scriptPath, 'utf8');
const sandbox = { console };
vm.createContext(sandbox);
vm.runInContext(source, sandbox, { filename: scriptPath });

const respond = (payload) => {
  process.stdout.write(JSON.stringify(payload) + '\n');
};

const rl = readline.createInterface({ input: process.stdin, crlfDelay: Infinity });
rl.on('line', (line) => {
  if (!line.trim()) return;
  let request;
  try {
    request = JSON.parse(line);
  } catch (err) {
    respond({ id: null, error: 'invalid json request' });
    return;
  }
  try {
    const fn = sandbox[request.method];
    if (typeof fn !== 'function') {
      throw new Error('unknown signer method: ' + String(request.method));
    }
    const result = fn(String(request.query || ''), String(request.ua || ''));
    respond({ id: request.id, result });
  } catch (err) {
    respond({ id: request.id, error: String((err && err.stack) || err) });
  }
});
