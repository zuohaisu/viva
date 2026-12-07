// Test-only observer in the real DSH process. Leave arguments, bytes and
// return values untouched. Record only actual hello replies and launch PIDs;
// no authentication frames, access tokens, or additional client connections.
const net = require('node:net'), cp = require('node:child_process');
const { appendFileSync } = require('node:fs');
const log = r => appendFileSync(process.env.AUDIT, JSON.stringify(r)+'\n', {mode:0o600});
const sockets = new WeakMap(), write = net.Socket.prototype.write, push = net.Socket.prototype.push;
net.Socket.prototype.write = function (chunk,...rest) {
  if (typeof chunk === 'string' && chunk.startsWith('{"method":"hello","params":')) sockets.set(this,'');
  return write.call(this,chunk,...rest);
};
net.Socket.prototype.push = function (chunk,...rest) {
  if (chunk && sockets.has(this)) {
    const s=sockets.get(this)+chunk.toString();
    if(s.includes('\n')){ sockets.delete(this); const r=JSON.parse(s.split('\n')[0]); if(r.result?.instanceId) log({type:'hello',instanceId:r.result.instanceId}); }
    else sockets.set(this,s);
  }
  return push.call(this,chunk,...rest);
};
const spawn=cp.spawn;
cp.spawn=function (cmd,args,...rest){
  const child=spawn.call(this,cmd,args,...rest);
  if(args?.[0]?.endsWith('/local-runtime/service.js') && args[1]===process.env.PILOT_PROFILE) log({type:'launcher',pid:child.pid});
  return child;
};
require('node:module').syncBuiltinESMExports();
