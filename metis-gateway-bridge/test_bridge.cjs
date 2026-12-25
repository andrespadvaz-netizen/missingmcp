const fs = require('node:fs');
const vm = require('node:vm');
const crypto = require('node:crypto');
const zlib = require('node:zlib');
const assert = require('node:assert/strict');
let tests = 0;
function fixture() {
  const secret = 'test-bridge-secret'.repeat(3);
  const data = {GATEWAY_BRIDGE_SECRET: secret};
  let calls = 0, locked = false, level = 'LEVEL_0', triggers = [];
  let limits = {MAX_RUN_BUDGET_USD:2,MAX_DAILY_BUDGET_USD:5,MAX_MONTHLY_BUDGET_USD:25};
  const blob = (x,contentType) => ({contentType,getBytes:()=>Buffer.isBuffer(x)?x:Buffer.from(x), getDataAsString:()=>Buffer.from(x).toString()});
  const props = {getProperty:k=>data[k]??null, setProperty:(k,v)=>{data[k]=v;},
    getProperties:()=>({...data}), setProperties:(batch,deleteOthers)=>{assert.equal(deleteOthers,false);Object.assign(data,batch);}, deleteProperty:k=>{delete data[k];}};
  const context = {
    PropertiesService:{getScriptProperties:()=>props},
    LockService:{getScriptLock:()=>({tryLock:()=>{if(locked)return false;locked=true;return true;},releaseLock:()=>{locked=false;}})},
    ScriptApp:{getProjectTriggers:()=>triggers,
      deleteTrigger:trigger=>{triggers=triggers.filter(x=>x!==trigger);},
      newTrigger:name=>({timeBased:()=>({after:()=>({create:()=>{const trigger={getHandlerFunction:()=>name};triggers.push(trigger);return trigger;}})})})},
    ContentService:{MimeType:{JSON:'json'},createTextOutput:s=>({setMimeType:()=>JSON.parse(s)})},
    Utilities:{Charset:{UTF_8:'utf8'}, DigestAlgorithm:{SHA_256:'sha256'},
      computeHmacSha256Signature:(p,s)=>[...crypto.createHmac('sha256',s).update(p).digest()],
      computeDigest:(a,p)=>[...crypto.createHash('sha256').update(p).digest()],
      newBlob:blob, gzip:b=>blob(zlib.gzipSync(b.getBytes()),'application/x-gzip'), ungzip:b=>{assert.equal(b.contentType,'application/x-gzip');return blob(zlib.gunzipSync(b.getBytes()));},
      base64Encode:b=>Buffer.from(b).toString('base64'),base64Decode:s=>Buffer.from(s,'base64')},
    Engine:{Config:{runLevel:()=>level,limits:()=>({...limits}),LEVELS:{LEVEL_0:'LEVEL_0',LEVEL_2:'LEVEL_2'},
      _setRunLevel:x=>{level=x;},_setLimits:x=>{limits={...x};},hasSecret:()=>true},
      OpenAIAdapter:{create:()=>({})},AnthropicAdapter:{create:()=>({})},
      Orchestrator:{run:()=>{calls++;return {status:'COMPLETED',execution_id:'engine-1',route:'CROSS_AUDIT',
        final_answer:'Texto íntegro 漢🙂'.repeat(5000),limits:{estimated_cost_usd:.2,cost_known:true},
        handoff:{reconciled:true},audit:{blocks_materially:false},degradation:null};}}},
    Date,Number,JSON,Object,Error
  };
  vm.createContext(context);
  vm.runInContext(fs.readFileSync(__dirname+'/Bridge.gs','utf8'), context);
  vm.runInContext(fs.readFileSync(__dirname+'/WriteBridge.gs','utf8'), context);
  function rawRequest(seq=1,action='run',override={}) {
    const p = {seq,id:'11111111-1111-4111-8111-111111111111',action,request:'Consulta Metis',context_project:'METIS',
      fingerprint:crypto.createHash('sha256').update('Consulta Metis').digest('hex'),timestamp:Math.floor(Date.now()/1000),...override};
    const payload=JSON.stringify(p), signature=crypto.createHmac('sha256',secret).update(payload).digest('hex');
    return context.doPost({postData:{contents:JSON.stringify({payload,signature})}});
  }
  function drain() {
    let guard=20;
    while(triggers.length && guard--) {const trigger=triggers.shift();context[trigger.getHandlerFunction()]();}
    assert.ok(guard>0,'background worker did not terminate');
  }
  function request(seq=1,action='run',override={}) {
    const first=rawRequest(seq,action,override);
    if(first.state==='ACCEPTED') return rawRequest(seq,'advance',override);
    return first;
  }
  return {context,data,request,rawRequest,drain,calls:()=>calls,level:()=>level,triggers:()=>triggers.length};
}
function test(name, fn) {fn(); tests++; console.log('PASS '+name);}
test('Full artifact survives signed transport and retries without truncation',()=>{
  const f=fixture();
  const text='Contexto: ANDREA\n'+Array.from({length:42},(_,i)=>`Slide ${i+1}: ${'áé漢🙂'.repeat(130)}`).join('\n');
  let received;
  let operatorContext;
  f.context.Engine.Orchestrator.run=(request,opts)=>{received=request;operatorContext=opts.operator_context;return {status:'COMPLETED',limits:{cost_known:true,estimated_cost_usd:0},terminal_completion:[{attempt:1,stop_reason:'completed'}]};};
  const payload={request:text,fingerprint:crypto.createHash('sha256').update(text).digest('hex')};
  assert.ok(Buffer.byteLength(text)>16000);
  const r=f.request(1,'run',payload);
  assert.equal(r.state,'DONE');assert.equal(received,text);
  assert.equal(operatorContext,'METIS');
  assert.equal(r.result.terminal_completion[0].stop_reason,'completed');
  assert.equal(f.request(1,'run',payload).state,'DONE');
});
test('Bridge rejects a missing context before durable receipt or engine spend',()=>{
  const f=fixture();
  const r=f.rawRequest(1,'run',{context_project:undefined});
  assert.equal(r.state,'INVALID_CONTEXT');assert.equal(f.calls(),0);assert.equal(f.data.receipt,undefined);
});
test('Run returns durable ACK, status is read-only, and advance drives work immediately',()=>{
  const f=fixture();const ack=f.rawRequest();
  assert.equal(ack.state,'ACCEPTED');assert.equal(f.calls(),0);assert.equal(f.triggers(),0);
  assert.equal(f.rawRequest(1,'status').state,'ACCEPTED');assert.equal(f.calls(),0);
  assert.equal(f.rawRequest(1,'advance').state,'DONE');assert.equal(f.calls(),1);
  assert.equal(f.rawRequest(1,'status').state,'DONE');assert.equal(f.calls(),1);
});
test('Trigger scheduling prunes stale workers and operator repair resumes the same durable receipt',()=>{
  const f=fixture();const ack=f.rawRequest();assert.equal(ack.state,'ACCEPTED');
  for(let i=0;i<25;i++) f.context.scheduleBridgeWorker_();
  assert.equal(f.triggers(),1,'only one worker trigger survives');
  const repair=f.context.repairBridgeRuntime();
  assert.equal(repair.id,ack.id);assert.equal(repair.seq,ack.seq);
  assert.equal(repair.state,'ACCEPTED');assert.equal(repair.worker_scheduled,true);
  assert.equal(f.triggers(),1,'repair does not duplicate the trigger');
  f.drain();assert.equal(f.rawRequest(1,'status').state,'DONE');assert.equal(f.calls(),1);
  assert.equal(f.triggers(),0,'worker and watchdog triggers are removed after completion');
});
test('Bridge enforces UTF-8 limit before spending and accepts escaped boundary',()=>{
  for(const text of ['é'.repeat(64000), '\u0001'.repeat(128000)]) {
    const f=fixture();
    const r=f.request(1,'run',{request:text,fingerprint:crypto.createHash('sha256').update(text).digest('hex')});
    assert.equal(r.state,'DONE');assert.equal(f.calls(),1);
  }
  const f=fixture(), text='é'.repeat(64001);
  assert.equal(f.request(1,'run',{request:text}).state,'INVALID_REQUEST');
  assert.equal(f.calls(),0);assert.equal(f.data.receipt,undefined);
});
test('Authenticated run; exact full answer, engine ID, route, cost, restored level',()=>{
  const f=fixture(), r=f.request();
  assert.equal(r.state,'DONE');assert.equal(r.result.engine_execution_id,'engine-1');
  assert.equal(r.result.final_answer,'Texto íntegro 漢🙂'.repeat(5000));
  assert.equal(r.result.route,'CROSS_AUDIT');assert.equal(r.result.cost_usd,.2);
  assert.equal(r.result.engine_version,51);assert.equal(r.result.engine_release,14);
  assert.equal(f.level(),'LEVEL_0');assert.equal(f.calls(),1);
});
test('Retry after response loss does not repeat paid run',()=>{
  const f=fixture();f.request();f.request();f.request(1,'status');assert.equal(f.calls(),1);
});
test('Old sequence never runs after cache advances',()=>{
  const f=fixture();f.request();f.request(2);assert.equal(f.request().state,'GONE');assert.equal(f.calls(),2);
});
test('A higher sequence may skip a context-scoped paused lane',()=>{
  const f=fixture();f.request();assert.equal(f.request(3).state,'DONE');assert.equal(f.calls(),2);
});
test('A review-required receipt survives later contexts',()=>{
  const f=fixture();
  f.context.Engine.Orchestrator.run=()=>({status:'FAILED',execution_id:'uncertain',route:'CROSS_AUDIT',
    final_answer:null,limits:{estimated_cost_usd:null,cost_known:false}});
  const first=f.request();assert.equal(first.result.requires_review,true);
  f.context.Engine.Orchestrator.run=()=>({status:'COMPLETED',execution_id:'later',route:'LOCAL',
    final_answer:'ok',limits:{estimated_cost_usd:0,cost_known:true}});
  assert.equal(f.request(2).state,'DONE');
  const recovered=f.rawRequest(1,'status');
  assert.equal(recovered.state,'DONE');assert.equal(recovered.result.engine_execution_id,'uncertain');
  assert.equal(recovered.result.requires_review,true);
});
test('Conflicting identity or payload cannot reuse receipt',()=>{
  const f=fixture();f.request();assert.equal(f.request(1,'run',{fingerprint:'0'.repeat(64)}).state,'CONFLICT');assert.equal(f.calls(),1);
});
test('Missing delivery becomes tombstone; late run cannot spend',()=>{
  const f=fixture();assert.equal(f.request(1,'status').result.error,'DISPATCH_NOT_DELIVERED');
  f.request();assert.equal(f.calls(),0);
});
test('Status never executes and watchdog makes a killed worker terminal',()=>{
  const f=fixture();f.request();let receipt=JSON.parse(f.data.receipt);receipt.state='RUNNING';receipt.started_at=0;
  f.data.receipt=JSON.stringify(receipt);assert.equal(f.rawRequest(1,'status').state,'RUNNING');
  f.context.bridgeWatchdogTick();assert.equal(f.rawRequest(1,'status').result.error,'ENGINE_WORKER_INTERRUPTED');
  f.request();assert.equal(f.calls(),1);
});
test('Warm worker advances durable provider calls without trigger latency or duplicate accounting',()=>{
  const f=fixture();let paid=0, accounted=0;const executionIds=[];
  const base={name:'ANTHROPIC',buildRequest:()=>({max_tokens:100}),
    complete:()=>{paid++;return {text:'turn '+paid,tool_requests:[],usage:{estimated_cost_usd:.1},stop_reason:'completed',provider_model:'test',provider_request_id:'req-'+paid};},
    completeWithTools:function(r){return this.complete(r);},normalizeResponse:x=>x,redactProviderError:e=>e};
  f.context.Engine.AnthropicAdapter.create=()=>base;
  f.context.Engine.OpenAIAdapter.create=()=>base;
  f.context.Engine.Orchestrator.run=(request,opts)=>{
    executionIds.push(opts.execution_id);let cost=0;
    try {
      for(let i=0;i<3;i++) {
        const value=opts.providers.ANTHROPIC.complete({prompt:request});
        const replayed=opts.provider_replay.isReplay(value);
        cost+=value.usage.estimated_cost_usd;
        if(!replayed)accounted++;
        opts.provider_replay.onAccounted(value,replayed);
      }
    } catch(e) {
      if(e.code==='CONFIG' && /DURABLE_YIELD/.test(e.message)) {
        return {status:'FAILED',blocks:[{code:'CONFIG',detail:'DURABLE_YIELD'}],limits:{cost_known:true,estimated_cost_usd:cost}};
      }
      throw e;
    }
    return {status:'COMPLETED',execution_id:opts.execution_id,route:'CROSS_AUDIT',final_answer:'complete',
      blocks:[],limits:{cost_known:true,estimated_cost_usd:cost}};
  };
  assert.equal(f.rawRequest().state,'ACCEPTED');
  f.context.bridgeWorkerTick();const done=f.rawRequest(1,'status');
  assert.equal(done.state,'DONE');assert.equal(done.result.status,'COMPLETED');
  assert.equal(paid,3);assert.equal(accounted,3);
  assert.equal(done.result.provider_checkpoint_timings.length,3);
  assert.equal(done.result.bridge_pass_timings.length,3);
  assert.deepEqual(done.result.bridge_pass_timings.map(t=>t.replayed_calls),[0,1,2]);
  assert.ok(done.result.bridge_pass_timings.every(t=>t.total_ms>=t.engine_ms && t.engine_ms>=0));
  assert.ok(done.result.provider_checkpoint_timings.every(x=>typeof x.duration_ms==='number'));
  assert.deepEqual(executionIds,[f.request().id,f.request().id,f.request().id]);
  assert.equal(f.request(1,'status').state,'DONE');assert.equal(paid,3);
});

test('Durable receipt records provider checkpoint duration',()=>{
  const f=fixture();
  const base={name:'ANTHROPIC',buildRequest:()=>({max_tokens:100}),
    complete:()=>({text:'ok',tool_requests:[],usage:{estimated_cost_usd:.1},stop_reason:'completed',provider_model:'test',provider_request_id:'req'}),
    completeWithTools:function(r){return this.complete(r);},normalizeResponse:x=>x,redactProviderError:e=>e};
  f.context.Engine.AnthropicAdapter.create=()=>base;
  f.context.Engine.OpenAIAdapter.create=()=>base;
  f.context.Engine.Orchestrator.run=(request,opts)=>{
    const value=opts.providers.ANTHROPIC.complete({prompt:request});
    opts.provider_replay.onAccounted(value,opts.provider_replay.isReplay(value));
    return {status:'FAILED',blocks:[{code:'CONFIG',detail:'DURABLE_YIELD'}],limits:{estimated_cost_usd:.1,cost_known:true}};
  };
  f.rawRequest();
  f.rawRequest(1,'advance');
  const state=JSON.parse(f.context.Utilities.ungzip(f.context.Utilities.newBlob(f.context.Utilities.base64Decode(f.data.durable_0),'application/x-gzip')).getDataAsString('UTF-8'));
  assert.equal(state.calls[0].state,'ACCOUNTED');
  assert.equal(typeof state.calls[0].duration_ms,'number');
  assert.ok(state.calls[0].duration_ms>=0);
});
test('Interrupted prepared provider call closes with conservative reserve and no pause',()=>{
  const f=fixture();
  const state={request:'Consulta Metis',origin_model:'ANTHROPIC',context_project:'METIS',calls:[
    {state:'STARTED',provider:'ANTHROPIC',method:'complete',cost_bound_usd:.75,started_at:1}
  ]};
  const receipt={seq:1,id:'11111111-1111-4111-8111-111111111111',
    fingerprint:crypto.createHash('sha256').update('Consulta Metis').digest('hex'),state:'CHECKPOINT',chunks:0,durable_chunks:0};
  f.data.receipt=JSON.stringify(receipt);f.context.storeDurable_(f.context.PropertiesService.getScriptProperties(),receipt,state);
  const done=f.rawRequest(1,'advance');
  assert.equal(done.state,'DONE');assert.equal(done.result.error,'DURABLE_PROVIDER_UNCERTAIN');
  assert.equal(done.result.cost_known,true);assert.equal(done.result.cost_usd,.75);
  assert.equal(done.result.cost_basis,'AUTOMATIC_CONSERVATIVE_CALL_BOUND');
  assert.equal(done.result.requires_review,false);
});
test('Engine human decision and budget failure retained, not substituted',()=>{
  for (const status of ['REQUIRES_ANDRES','FAILED']) {
    const f=fixture();f.context.Engine.Orchestrator.run=()=>({status,execution_id:'blocked',final_answer:'Límite alcanzado',limits:{cost_known:true,estimated_cost_usd:0}});
    assert.equal(f.request().result.status,status);
  }
});
test('Fail closed on missing secret, invalid signature, stale request and fingerprint',()=>{
  const f=fixture();
  assert.equal(f.request(1,'run',{timestamp:1}).error,'invalid_request');
  assert.equal(f.request(1,'run',{fingerprint:'0'.repeat(64)}).state,'CONFLICT');
  assert.equal(f.context.doPost({postData:{contents:JSON.stringify({payload:'{}',signature:'0'.repeat(64)})}}).error,'unauthorized');
  delete f.data.GATEWAY_BRIDGE_SECRET;assert.equal(f.request().error,'unauthorized');assert.equal(f.calls(),0);
});
test('Pin remains immutable and async trigger scope is explicit',()=>{
  const manifest=JSON.parse(fs.readFileSync(__dirname+'/appsscript.json'));
  assert.equal(manifest.dependencies.libraries[0].version,'51');
  assert.equal(manifest.dependencies.libraries[0].developmentMode,false);
  assert.ok(manifest.oauthScopes.includes('https://www.googleapis.com/auth/script.scriptapp'));
  assert.doesNotMatch(fs.readFileSync(__dirname+'/Bridge.gs','utf8'),/Logger\.|console\.|api\.openai\.com|api\.anthropic\.com/);
});
console.log(`${tests} bridge checks passed`);

function writeFixture() {
  const f=fixture();let effects=0;f.data.GATEWAY_PRODUCTIVE_ENABLED='true';
  f.context.Engine.ProductiveAdapter={apply:()=>{
    const r=JSON.parse(f.data.write_receipt);assert.equal(r.state,'RUNNING');
    assert.equal(f.level(),'LEVEL_3');effects++;
    return {status:'CONFIRMED',verified:true,provider_object_id:'synthetic-object'};
  }};
  const write={context:'TEST',payload:{text:'Acentos á y 漢🙂'}};
  const fingerprint=crypto.createHash('sha256').update(f.context.canonicalWrite_(write)).digest('hex');
  return {...f,effects:()=>effects,send:(seq=1,action='write',overrides={})=>f.request(seq,action,{write,fingerprint,...overrides})};
}
test('Write receipt precedes effect and exact replay cannot duplicate',()=>{
  const f=writeFixture();assert.equal(f.send().result.status,'CONFIRMED');
  assert.equal(f.send().result.provider_object_id,'synthetic-object');
  assert.equal(f.send(1,'write_status').result.status,'CONFIRMED');
  assert.equal(f.effects(),1);assert.equal(f.level(),'LEVEL_0');
});
test('Undelivered write status seals a tombstone against late delivery',()=>{
  const f=writeFixture();assert.equal(f.send(1,'write_status').result.error,'WRITE_NOT_DELIVERED');
  assert.equal(f.send().result.status,'REJECTED');assert.equal(f.effects(),0);
});
test('Interrupted write reports uncertainty without replay',()=>{
  const f=writeFixture();f.send();const r=JSON.parse(f.data.write_receipt);r.state='RUNNING';delete r.result;
  f.data.write_receipt=JSON.stringify(r);
  assert.equal(f.send(1,'write_status').result.status,'UNCERTAIN');f.send();assert.equal(f.effects(),1);
});
test('Disabled, conflicting, stale and out of sequence writes cause zero effects',()=>{
  const f=writeFixture();assert.equal(f.send(2).state,'SEQUENCE_GAP');
  assert.equal(f.send(1,'write',{fingerprint:'0'.repeat(64)}).state,'CONFLICT');
  assert.equal(f.send(1,'write',{timestamp:1}).error,'invalid_request');
  f.data.GATEWAY_PRODUCTIVE_ENABLED='false';assert.equal(f.send().result.status,'REJECTED');assert.equal(f.effects(),0);
});
test('Lost write receipt save preserves RUNNING barrier',()=>{
  const f=writeFixture(),props=f.context.PropertiesService.getScriptProperties(),save=props.setProperty;
  let lost=false;props.setProperty=(k,v)=>{if(k==='write_receipt' && JSON.parse(v).state==='DONE' && !lost){lost=true;throw Error('storage cut');}save(k,v);};
  f.send();assert.equal(f.effects(),1);
  assert.equal(f.send(1,'write_status').result.status,'UNCERTAIN');assert.equal(f.effects(),1);
});

function accountingFixture() {
  const f=fixture(); f.request();
  const receipt=JSON.parse(f.data.receipt);
  f.context.finish_(f.context.PropertiesService.getScriptProperties(),receipt,
    {status:'FAILED',error:'ENGINE_INTERRUPTED',cost_known:false,cost_usd:null,requires_review:true,final_answer:null});
  vm.runInContext(fs.readFileSync(__dirname+'/Diagnostics.gs','utf8'),f.context);
  let daily=.4,monthly=5,counterCalls=0;
  f.context.Engine.Ledger={spend:s=>s==='DAILY'?daily:monthly,addSpend:n=>{daily+=n;monthly+=n;counterCalls++;}};
  const review={execution_id:receipt.id,seq:receipt.seq,day:new Date().toISOString().slice(0,10),
    cost_usd:.07,daily_before:.4,monthly_before:5,evidence_sha256:'a'.repeat(64),provider_request_id:'req-test'};
  return {f,review,counterCalls:()=>counterCalls,resetDaily:n=>{daily=n;}};
}
test('Operator accounting review adds spend exactly once and preserves FAILED',()=>{
  const {f,review,counterCalls}=accountingFixture();
  f.context.applyAccountingReview_(review); f.context.applyAccountingReview_(review);
  const result=f.request(1,'status').result;
  assert.equal(result.status,'FAILED');assert.equal(result.final_answer,null);
  assert.equal(result.cost_usd,.07);assert.equal(result.accounting_reconciliation.ledger_verified,true);
  assert.equal(counterCalls(),1);assert.equal(f.calls(),1);
});
test('Interrupted accounting write resumes without charging again',()=>{
  const {f,review,counterCalls}=accountingFixture();
  const finish=f.context.finish_;f.context.finish_=()=>{throw Error('storage failure');};
  assert.throws(()=>f.context.applyAccountingReview_(review));
  f.context.finish_=finish;f.context.applyAccountingReview_(review);
  assert.equal(counterCalls(),1);assert.equal(f.request(1,'status').result.cost_known,true);
});
test('Changed counters or receipt keep the incident paused',()=>{
  const {f,review,counterCalls,resetDaily}=accountingFixture();resetDaily(.43);
  assert.throws(()=>f.context.applyAccountingReview_(review));assert.equal(counterCalls(),0);
  assert.equal(f.request(1,'status').result.cost_known,false);
  review.seq=2;assert.throws(()=>f.context.applyAccountingReview_(review));
});
console.log(`${tests} total bridge checks passed`);

test('Known-object reconciliation uses readback only and retains prior failure',()=>{
  const f=fixture();f.data.GATEWAY_PRODUCTIVE_ENABLED='true';let effects=0,readable=false,matching=true;
  const write={context:'TEST',destination:'docs',provider:'DRIVE',operation:'create',object_id:'folder',policy_revision:'r',policy_hash:'hash',payload:{title:'Test',text:'Body'}};
  f.context.Engine.Schemas={payloadHash:()=> 'hash'};
  f.context.Engine.ProductivePolicy={config:()=>({revision:'r'}),destination:()=>({provider:'DRIVE'})};
  f.context.Engine.ProductiveAdapter={apply:()=>{effects++;return {status:'UNCERTAIN',verified:false,provider_object_id:'known',error:'PROVIDER_HTTP_403'};},
    inspect:(d,id)=>{assert.equal(id,'known');if(!readable)throw Error('403');return {url:'https://docs.google.com/document/d/known/edit'};},verify:()=>matching};
  const fingerprint=crypto.createHash('sha256').update(f.context.canonicalWrite_(write)).digest('hex');
  const call=action=>f.request(1,action,{write,fingerprint});
  assert.equal(call('write').result.status,'UNCERTAIN');
  assert.equal(call('write_status').result.status,'UNCERTAIN');readable=true;matching=false;
  assert.equal(call('write_status').result.status,'UNCERTAIN');matching=true;
  const result=call('write_status').result;
  assert.equal(result.status,'CONFIRMED');assert.equal(result.reconciliation.prior_error,'PROVIDER_HTTP_403');
  assert.equal(call('write').result.status,'CONFIRMED');assert.equal(effects,1);assert.equal(f.level(),'LEVEL_0');
});
test('Terminal diagnostic is closed, bounded, survives authenticated status replay, and contains no raw arguments',()=>{
  const f=fixture();
  const secret='PRIVATE_PAYLOAD_SENTINEL';
  const errors=[
    {name:'productive.inspect',code:'AUTHORITY_DENIED',error:'PRODUCTIVE_CONTEXT_OR_DESTINATION_DENIED',source:secret},
    {name:'productive.propose',code:'AUTHORITY_DENIED',error:'EMPTY_UPDATE',source:secret},
    {name:'productive.propose',code:'AUTHORITY_DENIED',error:'INVALID_TEXT '+secret,source:secret},
    {name:secret,code:secret,error:secret,source:secret},
    {name:'asana.get',code:'READ_FAILED',error:secret,source:secret},
    null,
    ...Array.from({length:40},()=>({name:'productive.propose',code:'AUTHORITY_DENIED',error:'INSPECTION_REQUIRED',source:secret}))
  ];
  let runs=0;
  f.context.Engine.Orchestrator.run=()=>{runs++;return {status:'REQUIRES_ANDRES',execution_id:'engine-91',
    final_answer:'No se ejecutó escritura.',limits:{cost_known:true,estimated_cost_usd:.1},tool_errors:errors};};
  const r=f.request();
  assert.equal(r.state,'DONE');assert.equal(r.result.status,'REQUIRES_ANDRES');assert.equal(r.result.bridge_version,82);
  assert.equal(r.result.write_plan_verified,false);assert.equal(r.result.tool_errors.length,32);
  assert.deepEqual(JSON.parse(JSON.stringify(r.result.tool_errors.slice(0,6))),[
    {name:'productive.inspect',code:'PRODUCTIVE_CONTEXT_OR_DESTINATION_DENIED'},
    {name:'productive.propose',code:'EMPTY_UPDATE'},
    {name:'productive.propose',code:'AUTHORITY_DENIED'},
    {name:'UNKNOWN_TOOL',code:'UNKNOWN_ERROR'},
    {name:'asana.get',code:'READ_FAILED'},
    {name:'UNKNOWN_TOOL',code:'UNKNOWN_ERROR'}
  ]);
  assert.ok(r.result.tool_errors.every(e=>Object.keys(e).sort().join(',')==='code,name'));
  assert.ok(!JSON.stringify(r).includes(secret));assert.equal(f.level(),'LEVEL_0');assert.equal(runs,1);
  const again=f.request(1,'status');
  assert.deepEqual(again.result.tool_errors,r.result.tool_errors);assert.equal(runs,1);
  assert.ok(!Object.keys(f.data).some(k=>/^durable_\d+$/.test(k)));
});
test('Missing and malformed diagnostic lists are safe and do not affect completed status',()=>{
  const f=fixture();
  for (const value of [undefined,null,{},'PRIVATE_PAYLOAD_SENTINEL']) {
    assert.deepEqual(JSON.parse(JSON.stringify(f.context.safeToolErrors_(value))),[]);
  }
  const r=f.request();assert.equal(r.result.status,'COMPLETED');
  assert.deepEqual(JSON.parse(JSON.stringify(r.result.tool_errors)),[]);assert.equal(f.level(),'LEVEL_0');
});
console.log(`${tests} total bridge checks including readback reconciliation passed`);


test('Batched durable chunks preserve unrelated properties and the separate receipt commitment',()=>{
  const f=fixture(), props=f.context.PropertiesService.getScriptProperties();
  f.data.GATEWAY_PRODUCTIVE_ENABLED='true'; f.data.review_5_meta='history';
  const receipt={seq:9,id:'11111111-1111-4111-8111-111111111111',state:'RUNNING',durable_chunks:0};
  const state={request:crypto.randomBytes(32000).toString('hex'),calls:[]};
  const originalSecret=f.data.GATEWAY_BRIDGE_SECRET;
  let batches=0, commits=0; const batch=props.setProperties, set=props.setProperty;
  props.setProperties=(values,drop)=>{batches++;assert.ok(Object.keys(values).length>1);assert.equal(drop,false);assert.equal(f.data.receipt,undefined);batch(values,drop);};
  props.setProperty=(key,val)=>{if(key==='receipt'){commits++;assert.equal(batches,1);}set(key,val);};
  f.context.storeDurable_(props,receipt,state);
  assert.equal(batches,1);assert.equal(commits,1);assert.equal(f.context.loadDurable_(props,receipt).request,state.request);
  assert.equal(f.data.GATEWAY_BRIDGE_SECRET,originalSecret);assert.equal(f.data.GATEWAY_PRODUCTIVE_ENABLED,'true');assert.equal(f.data.review_5_meta,'history');
});
test('Failed chunk batch cannot commit receipt or dispatch provider',()=>{
  const f=fixture(), props=f.context.PropertiesService.getScriptProperties();
  f.rawRequest();
  const id=JSON.parse(f.data.receipt).id;
  const base={name:'ANTHROPIC',complete:()=>{throw new Error('provider_called_after_failed_storage');}};
  let called=0; base.complete=()=>{called++;throw Error('unexpected provider');};
  f.context.Engine.AnthropicAdapter.create=()=>base;
  f.context.Engine.Orchestrator.run=(req,opt)=>{opt.providers.ANTHROPIC.complete({prompt:req});throw Error('unexpected');};
  props.setProperties=()=>{throw Error('synthetic_storage_failure');};
  const done=f.rawRequest(1,'advance');
  assert.equal(done.state,'DONE');assert.equal(done.result.status,'FAILED');assert.equal(done.result.requires_review,true);assert.equal(called,0);assert.equal(JSON.parse(f.data.receipt).id,id);
  assert.equal(f.rawRequest(1,'status').state,'DONE');assert.equal(called,0);
});
test('Six-provider synthetic workload reduces durable property calls without fewer calls or receipts',()=>{
  const f=fixture(),props=f.context.PropertiesService.getScriptProperties();
  let n={get:0,put:0,batch:0,delete:0},paid=0,accounted=0,passes=0;
  for(const [k,c] of [['getProperty','get'],['setProperty','put'],['setProperties','batch'],['deleteProperty','delete']]){
    const old=props[k];props[k]=(...args)=>{n[c]++;return old(...args);};
  }
  const corpus=Array.from({length:6},(_,i)=>Array.from({length:180},(_,j)=>crypto.createHash('sha256').update(i+':'+j).digest('hex')).join(''));
  const base={name:'OPENAI',complete:()=>({text:corpus[paid++],usage:{estimated_cost_usd:.01}}),normalizeResponse:b=>b};
  f.context.Engine.OpenAIAdapter.create=()=>base;
  f.context.Engine.Orchestrator.run=(r,o)=>{
    passes++;
    try{for(let i=0;i<6;i++){const val=o.providers.OPENAI.complete({});const replay=o.provider_replay.isReplay();if(!replay)accounted++;o.provider_replay.onAccounted(val,replay);}}
    catch(e){if(e.message==='DURABLE_YIELD')return {status:'FAILED',blocks:[{code:'CONFIG',detail:e.message}],limits:{cost_known:true,estimated_cost_usd:0}};throw e;}
    return {status:'COMPLETED',execution_id:o.execution_id,route:'CROSS_AUDIT',final_answer:'ok',limits:{cost_known:true,estimated_cost_usd:.06},blocks:[]};
  };
  f.rawRequest(1,'run',{origin_model:'OPENAI'});
  let terminal;for(let i=0;i<10;i++){terminal=f.rawRequest(1,'advance');if(terminal.state==='DONE')break;}
  assert.equal(terminal.result.status,'COMPLETED');assert.equal(paid,6);assert.equal(accounted,6);assert.equal(passes,6);
  const total=n.get+n.put+n.batch+n.delete;
  // Identical baseline workload on bridge v81: 146 calls. This is an I/O
  // operation count in a fake service, NOT a production latency benchmark.
  assert.ok(total<=90,JSON.stringify(n));
  assert.equal(terminal.result.bridge_pass_timings.length,6);
});
console.log(`${tests} total bridge checks including Block 1 candidate`);
