// Synthetic fixture operator only. No production paths, real accounts, or profile reuse.
import assert from 'node:assert/strict';
import { mkdir, writeFile, readFile, readdir } from 'node:fs/promises';
import { join, resolve } from 'node:path';
import { pathToFileURL } from 'node:url';
const [op, root, dist, taskId, key] = process.argv.slice(2);
const profile = join(root, 'dsh/profiles/sdk-minimal/node_modules/@self-model/runtime-sdk');
const { LocalRuntimeClient } = await import(pathToFileURL(join(profile, 'dist/local-runtime/sdk.js')));
const fixture = resolve(root, 'fixture'), ns = 'app-b', individualId = 'isolated-individual';
const save = (name,value)=>writeFile(join(fixture,name),JSON.stringify(value),{mode:0o600});
if(op==='seed') {
  await mkdir(fixture,{mode:0o700});
  const { setup } = await import(pathToFileURL(join(dist,'test/fixtures/local-runtime.js')));
  const f = await setup(fixture,0,500);
  const config = JSON.parse(await readFile(join(fixture,'profile.json')));
  config.grants.find(g=>g.id==='b').capabilities=['getContext'];
  await save('profile.json',config);
  await save('individual-entry.json',{schema:'synthetic-individual-entry/1'});
  await save('task-memory.json',{schema:'synthetic-task-memory/1',tasks:[
    {individualId,taskId,branchId:'main',grants:['a','b']},
    {individualId,taskId,branchId:'separate',grants:['b']},
    {individualId:'other-individual',taskId,branchId:'main',grants:['other']} ]});
  await writeFile(join(root,'access.json'),JSON.stringify({a:f.a,b:f.b,other:f.outsider}),{mode:0o600,flag:'wx'});
  const a=new LocalRuntimeClient(f.a);
  try {await a.confirmIndividual((await a.previewIndividual(individualId)).confirmation);} finally {a.close();}
} else if(op==='negatives') {
  const f=JSON.parse(await readFile(join(root,'access.json')));
  const b=new LocalRuntimeClient(f.b), o=new LocalRuntimeClient(f.other);
  const scope={namespace:ns,sessionId:'negative',taskId,branchId:'main',roundId:'round'};
  const route=async(c,over={})=>(await c.beginRound({...scope,...over})).handle;
  try {
    const h=await route(b);
    await assert.rejects(b.bindSession({individualId,namespace:ns,sessionId:'static',taskId,branchId:'main'}),{code:'ROUND_REQUIRED'});
    await assert.rejects(b.appendObservations(h,[{}]),{code:'FORBIDDEN'});
    const otherNamespace=await readdir(join(root,'host-state'));
    let foreign;
    for(const file of otherNamespace){const record=JSON.parse(await readFile(join(root,'host-state',file))); if(record.route?.binding) foreign=record.route.binding.handle;}
    assert.ok(foreign); await assert.rejects(b.readMemorySource(foreign,key),{code:'FORBIDDEN'});
    await assert.rejects(b.beginRound({...scope,namespace:'app-a'}),{code:'FORBIDDEN'});
    const branch=await route(b,{branchId:'separate',sessionId:'wrong-branch'});
    await assert.rejects(b.readMemorySource(branch,key),{code:'SOURCE_UNAVAILABLE'});
    const wrong=await route(b,{taskId:'unshared',sessionId:'wrong-task'});
    await assert.rejects(b.readMemorySource(wrong,key),{code:'FORBIDDEN'});
    await o.confirmIndividual((await o.previewIndividual('other-individual')).confirmation);
    const outside=await route(o,{sessionId:'other-person',namespace:'app-a'});
    await assert.rejects(o.readMemorySource(outside,key),{code:'SOURCE_UNAVAILABLE'});
    console.log(JSON.stringify({static:'ROUND_REQUIRED',write:'FORBIDDEN',foreignHandle:'FORBIDDEN',namespace:'FORBIDDEN',wrongTask:'FORBIDDEN',otherBranch:'SOURCE_UNAVAILABLE',otherIndividual:'SOURCE_UNAVAILABLE'}));
  }finally{b.close();o.close();}
} else throw Error('unknown fixture operation');
