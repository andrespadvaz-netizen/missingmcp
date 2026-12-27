/** Transport only. Separate project; Engine library pinned to motor 51 / release 14.
 * One monotonic receipt survives forever; only the latest result is cached.
 * Railway persists it before sending a higher sequence. Old sequences never run;
 * gaps are valid because a paused context may be skipped while another proceeds.
 * Never log requests, results, exceptions or signing/provider credentials.
 */
function doPost(e) {
  try {
    var raw = e && e.postData && e.postData.contents;
    if (!raw || raw.length > 1048576 || Utilities.newBlob(raw).getBytes().length > 1048576) { return json_({error: 'invalid_request'}); }
    var envelope = JSON.parse(raw);
    var secret = PropertiesService.getScriptProperties().getProperty('GATEWAY_BRIDGE_SECRET');
    if (!secret || secret.length < 32 || typeof envelope.payload !== 'string' || typeof envelope.signature !== 'string') {
      return json_({error: 'unauthorized'});
    }
    var signature = Utilities.computeHmacSha256Signature(envelope.payload, secret, Utilities.Charset.UTF_8)
      .map(function (b) { return ('0' + ((b + 256) % 256).toString(16)).slice(-2); }).join('');
    var mismatch = signature.length ^ envelope.signature.length;
    for (var i = 0; i < signature.length; i++) { mismatch |= signature.charCodeAt(i) ^ envelope.signature.charCodeAt(i); }
    if (mismatch) { return json_({error: 'unauthorized'}); }
    var p = JSON.parse(envelope.payload);
    if (!Number.isSafeInteger(p.timestamp) || Math.abs(Date.now()/1000-p.timestamp) > 90) {
      return json_({error: 'invalid_request'});
    }
    // Lens is a signed, read-only request.  It must not enter the durable
    // execution receipt: doing so would consume a productive sequence and
    // make a harmless retrieval capable of blocking paid work.
    if (p.action === 'lens_context') { return json_(dispatchLensContext_(p)); }
    if (!Number.isSafeInteger(p.seq) || p.seq < 1 || !/^[a-f0-9-]{36}$/.test(p.id) ||
        !/^[a-f0-9]{64}$/.test(p.fingerprint) || ['run','advance','status','write','write_status'].indexOf(p.action) < 0) {
      return json_({error: 'invalid_request'});
    }
    if (p.action === 'advance') { return json_(execute_(p)); }
    return json_(p.action === 'write' || p.action === 'write_status' ? dispatchWrite_(p) : dispatch_(p));
  } catch (_) { return json_({error: 'bridge_failure'}); }
}

function json_(value) {
  return ContentService.createTextOutput(JSON.stringify(value)).setMimeType(ContentService.MimeType.JSON);
}

/** Persist first and acknowledge quickly. Provider work runs outside the HTTP request. */
function dispatch_(p) {
  var props = PropertiesService.getScriptProperties();
  var lock = LockService.getScriptLock();
  if (!lock.tryLock(100)) { return {id:p.id, seq:p.seq, state:'BUSY'}; }
  try {
    var receipt = JSON.parse(props.getProperty('receipt') || '{"seq":0}');
    if (p.seq < receipt.seq) { return archived_(props,p) || {id:p.id, seq:p.seq, state:'GONE'}; }
    if (p.seq === receipt.seq) {
      if (p.id !== receipt.id || p.fingerprint !== receipt.fingerprint) return {id:p.id,seq:p.seq,state:'CONFLICT'};
      if (receipt.state === 'DONE') return cached_(props, receipt);
      return {id:receipt.id,seq:receipt.seq,state:receipt.state === 'ACCEPTED' ? 'ACCEPTED' : 'RUNNING',checkpoint:receipt.next_call || null};
    }
    if (p.action === 'status') {
      receipt={seq:p.seq,id:p.id,fingerprint:p.fingerprint,state:'RUNNING',chunks:0,durable_chunks:0};
      props.setProperty('receipt',JSON.stringify(receipt));
      finish_(props,receipt,{status:'FAILED',error:'DISPATCH_NOT_DELIVERED',cost_usd:0,cost_known:true,engine_execution_id:null,final_answer:null});
      return cached_(props,receipt);
    }
    if (p.origin_model !== undefined && ['OPENAI','ANTHROPIC'].indexOf(p.origin_model) < 0) return {id:p.id,seq:p.seq,state:'INVALID_ORIGIN'};
    if (typeof p.context_project !== 'string' || !/^[A-Z0-9_.-]+(?:\/[A-Z0-9_.-]+)*$/.test(p.context_project)) return {id:p.id,seq:p.seq,state:'INVALID_CONTEXT'};
    if (typeof p.request !== 'string' || !p.request.trim() || Utilities.newBlob(p.request).getBytes().length > 128000) return {id:p.id,seq:p.seq,state:'INVALID_REQUEST'};
    var hash=Utilities.computeDigest(Utilities.DigestAlgorithm.SHA_256,p.request,Utilities.Charset.UTF_8)
      .map(function(b){return ('0'+((b+256)%256).toString(16)).slice(-2);}).join('');
    if (hash !== p.fingerprint) return {id:p.id,seq:p.seq,state:'CONFLICT'};
    receipt={seq:p.seq,id:p.id,fingerprint:p.fingerprint,state:'ACCEPTED',chunks:0,durable_chunks:0,accepted_at:Date.now()};
    props.setProperty('receipt',JSON.stringify(receipt));
    clearDurable_(props,receipt);
    storeDurable_(props,receipt,{request:p.request,origin_model:p.origin_model || 'ANTHROPIC',context_project:p.context_project,calls:[]});
    // Railway is the single normal checkpoint driver. Apps Script triggers
    // remain an explicit recovery path because Web App executions cannot be
    // relied on to install and start a trigger under the deployment identity.
    return {id:p.id,seq:p.seq,state:'ACCEPTED'};
  } finally { lock.releaseLock(); }
}

/**
 * Installable trigger entry point. It is the only path that runs the engine.
 *
 * A provider call is still persisted and accounted before the next one starts,
 * but a warm worker now consumes as many durable checkpoints as fit inside a
 * conservative Apps Script time budget.  The old implementation scheduled a
 * fresh Google trigger after every provider call; trigger latency, rather than
 * model latency, made a five-turn audit take seven to ten minutes.
 */
function bridgeWorkerTick() {
  deleteBridgeTriggers_('bridgeWorkerTick');
  deleteBridgeTriggers_('bridgeWatchdogTick');
  var props=PropertiesService.getScriptProperties();
  var receipt=JSON.parse(props.getProperty('receipt') || '{"seq":0}');
  if (['ACCEPTED','CHECKPOINT'].indexOf(receipt.state) < 0) return;
  var deadline=Date.now()+240000;
  while (['ACCEPTED','CHECKPOINT'].indexOf(receipt.state) >= 0 && Date.now() < deadline) {
    execute_({action:'status',seq:receipt.seq,id:receipt.id,fingerprint:receipt.fingerprint});
    receipt=JSON.parse(props.getProperty('receipt') || '{"seq":0}');
  }
  if (receipt.state === 'CHECKPOINT') scheduleBridgeWorker_();
}

/** A separate trigger converts a killed Apps Script worker into a diagnosable terminal receipt. */
function bridgeWatchdogTick() {
  deleteBridgeTriggers_('bridgeWatchdogTick');
  var props=PropertiesService.getScriptProperties();
  var lock=LockService.getScriptLock();
  if (!lock.tryLock(100)) return;
  try {
    var receipt=JSON.parse(props.getProperty('receipt') || '{"seq":0}');
    if (receipt.state === 'RUNNING' && Date.now()-(receipt.started_at || 0) > 420000) {
      finish_(props,receipt,{status:'FAILED',error:'ENGINE_WORKER_INTERRUPTED',failure_stage:'ENGINE_BACKGROUND_WORKER',
        cost_usd:null,cost_known:false,engine_execution_id:receipt.id,final_answer:null,requires_review:true});
    }
  } finally { lock.releaseLock(); }
}

function scheduleBridgeWorker_() {
  deleteBridgeTriggers_('bridgeWorkerTick');
  deleteBridgeTriggers_('bridgeWatchdogTick');
  ScriptApp.newTrigger('bridgeWorkerTick').timeBased().after(1000).create();
}

function scheduleBridgeWatchdog_() {
  deleteBridgeTriggers_('bridgeWatchdogTick');
  ScriptApp.newTrigger('bridgeWatchdogTick').timeBased().after(430000).create();
}

/** Keep the project below Apps Script's 20-trigger quota. */
function deleteBridgeTriggers_(handler) {
  ScriptApp.getProjectTriggers().forEach(function(trigger) {
    if (trigger.getHandlerFunction() === handler) ScriptApp.deleteTrigger(trigger);
  });
}

/**
 * Operator recovery for a durable ACCEPTED/CHECKPOINT receipt. It never
 * creates a new execution and never advances a RUNNING receipt whose provider
 * outcome could be uncertain.
 */
function repairBridgeRuntime() {
  deleteBridgeTriggers_('bridgeWorkerTick');
  deleteBridgeTriggers_('bridgeWatchdogTick');
  var receipt=JSON.parse(PropertiesService.getScriptProperties().getProperty('receipt') || '{"seq":0}');
  if (['ACCEPTED','CHECKPOINT'].indexOf(receipt.state) >= 0) {
    scheduleBridgeWorker_();
    return {repaired:true,id:receipt.id,seq:receipt.seq,state:receipt.state,worker_scheduled:true};
  }
  if (receipt.state === 'RUNNING') {
    scheduleBridgeWatchdog_();
    return {repaired:false,id:receipt.id,seq:receipt.seq,state:receipt.state,worker_scheduled:false,requires_review:true};
  }
  return {repaired:true,id:receipt.id || null,seq:receipt.seq || 0,state:receipt.state || null,worker_scheduled:false};
}

function execute_(p) {
  var props = PropertiesService.getScriptProperties();
  var lock = LockService.getScriptLock();
  if (!lock.tryLock(100)) { return {id: p.id, seq: p.seq, state: 'BUSY'}; }
  try {
    var receipt = JSON.parse(props.getProperty('receipt') || '{"seq":0}');
    var resuming = false;
    var durableState = null;
    var passStarted = Date.now();
    if (p.seq < receipt.seq) { return archived_(props,p) || {id:p.id, seq:p.seq, state:'GONE'}; }
    if (p.seq === receipt.seq) {
      if (p.id !== receipt.id || p.fingerprint !== receipt.fingerprint) {
        return {id:p.id, seq:p.seq, state:'CONFLICT'};
      }
      if (receipt.state === 'CHECKPOINT' || receipt.state === 'ACCEPTED') {
        if (['status','advance'].indexOf(p.action) < 0) {
          return {id:receipt.id, seq:receipt.seq, state:'RUNNING', checkpoint:receipt.next_call};
        }
        durableState = loadDurable_(props, receipt);
        p.request = durableState.request;
        p.origin_model = durableState.origin_model;
        p.context_project = durableState.context_project;
        receipt.state = 'RUNNING';
        receipt.started_at = Date.now();
        props.setProperty('receipt', JSON.stringify(receipt));
        scheduleBridgeWatchdog_();
        resuming = true;
      }
      if (receipt.state === 'RUNNING') {
        if (!resuming) {
          // Acquiring this lock proves the prior executor ended (including timeout).
          finish_(props, receipt, {status:'FAILED', error:'ENGINE_INTERRUPTED',
            cost_usd:null, cost_known:false, engine_execution_id:null,
            final_answer:null, requires_review:true});
        }
      }
      if (!resuming) { return cached_(props, receipt); }
    }
    if (!resuming && p.seq !== receipt.seq + 1) { return {id:p.id, seq:p.seq, state:'SEQUENCE_GAP'}; }
    if (!resuming && p.action === 'run') {
      if (p.origin_model !== undefined && ['OPENAI','ANTHROPIC'].indexOf(p.origin_model) < 0) {
        return {id:p.id,seq:p.seq,state:'INVALID_ORIGIN'};
      }
      if (typeof p.context_project !== 'string' || !/^[A-Z0-9_.-]+(?:\/[A-Z0-9_.-]+)*$/.test(p.context_project)) {
        return {id:p.id,seq:p.seq,state:'INVALID_CONTEXT'};
      }
      if (typeof p.request !== 'string' || !p.request.trim() || Utilities.newBlob(p.request).getBytes().length > 128000) {
        return {id:p.id, seq:p.seq, state:'INVALID_REQUEST'};
      }
      var hash = Utilities.computeDigest(Utilities.DigestAlgorithm.SHA_256, p.request, Utilities.Charset.UTF_8)
        .map(function(b) { return ('0'+((b+256)%256).toString(16)).slice(-2); }).join('');
      if (hash !== p.fingerprint) { return {id:p.id, seq:p.seq, state:'CONFLICT'}; }
    }
    // Commit spend receipt BEFORE the engine. Never erase or decrement seq.
    if (!resuming) {
      receipt = {seq:p.seq, id:p.id, fingerprint:p.fingerprint, state:'RUNNING', chunks:0, durable_chunks:0};
      props.setProperty('receipt', JSON.stringify(receipt));
    }
    if (!resuming && p.action === 'status') {
      // Close an undelivered dispatch. Any delayed run now observes this tombstone.
      finish_(props, receipt, {status:'FAILED', error:'DISPATCH_NOT_DELIVERED',
        cost_usd:0, cost_known:true, engine_execution_id:null, final_answer:null});
      return cached_(props, receipt);
    }
    if (!resuming) {
      clearDurable_(props, receipt);
      storeDurable_(props, receipt, {request:p.request, origin_model:p.origin_model || 'ANTHROPIC', context_project:p.context_project, calls:[]});
    }
    var previous = Engine.Config.runLevel();
    var previousLimits = Engine.Config.limits();
    try {
      if (previous !== Engine.Config.LEVELS.LEVEL_0) { throw new Error('unexpected_level'); }
      var productive = props.getProperty('GATEWAY_PRODUCTIVE_ENABLED') === 'true';
      Engine.Config._setRunLevel(productive ? 'LEVEL_3' : Engine.Config.LEVELS.LEVEL_2);
      // The same lock still covers the receipt and its already-loaded checkpoint.
      if (!durableState) durableState = loadDurable_(props, receipt);
      var uncertain=durableState.calls.filter(function(c){return c.state === 'STARTED';});
      if (uncertain.length) {
        var reservable=uncertain.every(function(c){return Number.isFinite(c.cost_bound_usd) && c.cost_bound_usd>=0;});
        var accounted=durableState.calls.filter(function(c){return c.state==='ACCOUNTED';}).reduce(function(total,c){
          var cost=c.response && c.response.usage && c.response.usage.estimated_cost_usd;
          return total+(Number.isFinite(cost)?cost:0);
        },0);
        var reserve=uncertain.reduce(function(total,c){return total+(Number.isFinite(c.cost_bound_usd)?c.cost_bound_usd:0);},0);
        finish_(props, receipt, {status:'FAILED', error:'DURABLE_PROVIDER_UNCERTAIN',
          cost_usd:reservable ? accounted+reserve : null, cost_known:reservable,
          cost_basis:reservable ? 'AUTOMATIC_CONSERVATIVE_CALL_BOUND' : null,
          reserved_cost_usd:reservable ? reserve : null,
          engine_execution_id:null, final_answer:null, requires_review:!reservable});
        return cached_(props, receipt);
      }
      var replay = durableReplay_(props, receipt, durableState);
      var priorCalls = durableState.calls.length;
      var engineStarted = Date.now();
      var result = Engine.Orchestrator.run(p.request, {
        execution_id: p.id,
        // First client is Claude. Identity is server-declared, never client-selected.
        current_model: p.origin_model || 'ANTHROPIC',
        operator_context: p.context_project,
        mandate: {source:'FIXED_POLICY',requests_execution:productive},
        providers: {
          OPENAI:replay.wrap(Engine.OpenAIAdapter.create()),
          ANTHROPIC:replay.wrap(Engine.AnthropicAdapter.create())
        },
        provider_replay: replay.hooks
      });
      // Bounded timings only: no request, result, arguments, keys, or free text.
      var engineEnded = Date.now();
      var timings = Array.isArray(receipt.pass_timings) ? receipt.pass_timings : [];
      if (timings.length < 32) timings.push({
        ordinal:timings.length+1, replayed_calls:priorCalls,
        total_ms:Math.max(0,engineEnded-passStarted),
        engine_ms:Math.max(0,engineEnded-engineStarted)
      });
      receipt.pass_timings = timings;
      if (isDurableYield_(result)) {
        receipt.state = 'CHECKPOINT';
        receipt.next_call = durableState.calls.length + 1;
        props.setProperty('receipt', JSON.stringify(receipt));
        return {id:receipt.id, seq:receipt.seq, state:'RUNNING', checkpoint:receipt.next_call};
      }
      var output = {
        status: ['COMPLETED','FAILED','REQUIRES_ANDRES'].indexOf(result.status) >= 0 ? result.status : 'REQUIRES_ANDRES',
        engine_status:result.status, engine_execution_id:result.execution_id,
        route:result.route, final_answer:result.final_answer,
        cost_usd:result.limits.estimated_cost_usd, cost_known:result.limits.cost_known,
        limits:result.limits, handoff:result.handoff, audit:result.audit,
        degradation:result.degradation, blocks:result.blocks,
        tool_errors:safeToolErrors_(result.tool_errors),
        reconciliation_stop_reason:result.reconciliation_stop_reason,
        terminal_completion:result.terminal_completion || [],
        model_completion:result.model_completion || [],
        provider_provenance:result.provider_provenance || [],
        provider_checkpoint_timings:durableState.calls.map(function(c,index){
          return {ordinal:index+1,provider:c.provider || null,method:c.method || null,
            duration_ms:Number.isFinite(c.duration_ms) ? c.duration_ms : null};
        }),
        bridge_pass_timings:receipt.pass_timings || [],
        bridge_accepted_at_ms:Number.isFinite(receipt.accepted_at) ? receipt.accepted_at : null,
        bridge_engine_done_at_ms:Date.now(),
        requires_review:result.limits.cost_known !== true,
        bridge_version:82,
        engine_version:51,
        engine_release:14,
        resolved_context:result.resolved_context,
        write_plan:result.write_plan || [],
        write_plan_verified:productive && result.status === 'COMPLETED' && !!result.action_plan && result.action_plan.valid === true
      };
      finish_(props, receipt, output);
      clearDurable_(props, receipt);
    } catch (_) {
      finish_(props, receipt, {status:'FAILED', error:'ENGINE_OR_PERSISTENCE_FAILURE',
        cost_usd:null, cost_known:false, engine_execution_id:null, final_answer:null, requires_review:true});
    } finally {
      Engine.Config._setLimits(previousLimits);
      Engine.Config._setRunLevel(previous);
    }
    return cached_(props, receipt);
  } finally { lock.releaseLock(); }
}

/** Bounded, closed-vocabulary diagnostics. Never persist model arguments or free text. */
function safeToolErrors_(errors) {
  if (!Array.isArray(errors)) return [];
  var names = ['productive.inspect','productive.propose','notion.search','notion.fetch','notion.decisions',
    'asana.search','asana.get','drive.search','drive.fetch','calendar.read','simulate.notion_write',
    'simulate.asana_write','simulate.calendar_write','simulate.drive_write','simulate.gmail_send'];
  var codes = ['CONFIG_ERROR','MISSING_CREDENTIAL','CONTEXT_AMBIGUOUS','AUTHORITY_CONFLICT',
    'AUTHORITY_DENIED','AUTHORITY_WIDENED','TOOL_NOT_ALLOWED','PLAN_INVALID','LEDGER_UNAVAILABLE',
    'LEDGER_CONSISTENCY','LEDGER_SUBSTANCE','HANDOFF_EXPIRED','HANDOFF_REPLAY','HANDOFF_INVALID',
    'LIMIT_EXCEEDED','PROVIDER_ERROR','READ_FAILED','SCHEMA_ERROR','REAL_WRITE_ATTEMPT',
    'LEVEL_VIOLATION','SOURCE_PARTITION_UNDECLARED','PARTITION_VIOLATION','PRICE_UNKNOWN',
    'BUDGET_UNCONFIGURED','CURRENCY_CONFLICT','ERROR'];
  var reasons = ['PRODUCTIVE_POLICY_INCOMPLETE','PRODUCTIVE_CONTEXT_INVALID','PROTECTED_IDS_INVALID',
    'READ_CONTEXT_UNKNOWN','READ_PARTITION_SOURCE_INVALID','READ_PARTITION_CONTEXT_MISMATCH',
    'PRODUCTIVE_DESTINATION_INVALID','PRODUCTIVE_ROOT_REUSED','PRODUCTIVE_WRITES_DISABLED',
    'PRODUCTIVE_CONTEXT_OR_DESTINATION_DENIED','INVALID_OBJECT_ID','PROTECTED_OBJECT',
    'CROSS_CONTEXT_OBJECT','OBJECT_OUTSIDE_DESTINATION','INVALID_ARGUMENTS','UNKNOWN_OR_MISSING_FIELDS',
    'INVALID_TEXT','EMPTY_UPDATE','INVALID_COMPLETED','REPLACEMENT_NOT_UNIQUE','INVALID_DUE_DATE',
    'CANON_REQUIRES_OPERATOR','PRODUCTIVE_TOOL_DENIED','INSPECTION_REQUIRED','OPERATION_NOT_ALLOWED',
    'WRONG_TARGET_KIND','CONFLICTING_PROPOSAL','AUTHORITY_CHANGED','SNAPSHOT_EXPIRED',
    'MIXED_OR_UNAUTHORIZED_PLAN','DUPLICATE_OR_CONFLICTING_TARGET','PROVIDER_NOT_ALLOWED',
    'SHARED_DATABASE_NOT_A_ROUTINE_PAGE','ARCHIVED_ANCESTOR','ARCHIVED_OBJECT','REVISION_UNAVAILABLE',
    'UNSUPPORTED_NOTION_BLOCK','FORMATTED_NOTION_BLOCK_REQUIRES_TARGETED_EDITOR',
    'NOTION_PAGE_TOO_LARGE_FOR_ROUTINE_EDITOR','PROJECT_UNAVAILABLE','TASK_MEMBERSHIP_UNSUPPORTED',
    'PROTECTED_RITUAL_TASK','TASK_MULTIHOMED','TASK_ANCESTRY_UNRESOLVED','TASK_OUTSIDE_PROJECT',
    'DRIVE_PARENT_UNRESOLVED','DRIVE_NOT_EDITABLE','DESTINATION_NOT_FOLDER','DRIVE_CANNOT_CREATE_CHILD',
    'ROUTINE_EDITOR_SUPPORTS_GOOGLE_DOCUMENTS','OBJECT_TOO_LARGE_FOR_ROUTINE_EDITOR',
    'TOO_MANY_PARAGRAPHS','REPLACEMENT_COUNT_UNEXPECTED','EDIT_CONFLICT','PROVIDER_ID_MISSING',
    'READBACK_MISMATCH','PROVIDER_HTTP_400','PROVIDER_HTTP_401','PROVIDER_HTTP_403','PROVIDER_HTTP_404',
    'PROVIDER_HTTP_409','PROVIDER_HTTP_422','PROVIDER_HTTP_429','PROVIDER_HTTP_500',
    'PROVIDER_HTTP_502','PROVIDER_HTTP_503','PROVIDER_HTTP_504'];
  return errors.slice(0,32).map(function(e) {
    e = e && typeof e === 'object' ? e : {};
    var name = names.indexOf(e.name) >= 0 ? e.name : 'UNKNOWN_TOOL';
    var code = codes.indexOf(e.code) >= 0 ? e.code : 'UNKNOWN_ERROR';
    // Engine authorityDenied uses the exact reason as its message. Allow only
    // the enumerated literal, never copy arbitrary provider/model text.
    if ((name === 'productive.inspect' || name === 'productive.propose') &&
        code === 'AUTHORITY_DENIED' && reasons.indexOf(e.error) >= 0) code = e.error;
    return {name:name,code:code};
  });
}

function isDurableYield_(result) {
  return !!(result && result.blocks && result.blocks.some(function(b) {
    return b && b.code === 'CONFIG' && String(b.detail || '').indexOf('DURABLE_YIELD') !== -1;
  }));
}

/**
 * Replays accounted provider results and permits exactly one new paid call in
 * each engine pass. A warm worker may run multiple passes while time remains.
 * An intent is durable before network dispatch; the
 * response becomes replayable only after ProviderAdapter has charged Ledger.
 */
function durableReplay_(props, receipt, state) {
  var cursor = 0;
  var newCalls = 0;
  var lastWasReplay = false;
  var pendingIndex = null;
  var prepared = null;

  function save() { storeDurable_(props, receipt, state); }
  function invoke(base, method, args) {
    var index = cursor++;
    var prior = state.calls[index];
    if (prior && prior.state === 'ACCOUNTED') {
      lastWasReplay = true;
      return JSON.parse(JSON.stringify(prior.response));
    }
    if (prior || newCalls >= 1) {
      var y = new Error('DURABLE_YIELD'); y.code = 'CONFIG'; throw y;
    }
    state.calls.push({state:'STARTED', provider:base.name || null, method:method,
      started_at:Date.now(),cost_bound_usd:prepared && prepared.provider===base.name ? prepared.cost_bound_usd : null,
      model:prepared && prepared.provider===base.name ? prepared.model : null,
      max_output_tokens:prepared && prepared.provider===base.name ? prepared.max_output_tokens : null});
    prepared=null;
    pendingIndex = index;
    newCalls++;
    lastWasReplay = false;
    save();
    return base[method].apply(base, args);
  }

  function wrap(base) {
    return {
      name: base.name,
      buildRequest: function(request, tools) {
        var prior = state.calls[cursor];
        return prior && prior.state === 'ACCOUNTED' ? null :
          (typeof base.buildRequest === 'function' ? base.buildRequest(request, tools) : null);
      },
      complete: function(request) { return invoke(base, 'complete', [request]); },
      completeWithTools: function(request, tools) { return invoke(base, 'completeWithTools', [request, tools]); },
      normalizeResponse: function(raw) { return base.normalizeResponse(raw); },
      redactProviderError: function(error) { return base.redactProviderError(error); }
    };
  }

  return {
    wrap: wrap,
    hooks: {
      onPrepared: function(value) { prepared=JSON.parse(JSON.stringify(value)); },
      isReplay: function() { return lastWasReplay; },
      onAccounted: function(normalized, replayed) {
        if (replayed) { return; }
        var started=state.calls[pendingIndex] && state.calls[pendingIndex].started_at;
        state.calls[pendingIndex] = {state:'ACCOUNTED', response:normalized,
          started_at:started || null, accounted_at:Date.now(),
          duration_ms:started ? Date.now()-started : null};
        pendingIndex = null;
        save();
      }
    }
  };
}

function storeDurable_(props, receipt, state) {
  var packed = Utilities.base64Encode(Utilities.gzip(Utilities.newBlob(JSON.stringify(state))).getBytes());
  if (packed.length > 360000) { throw new Error('DURABLE_STORAGE_CAPACITY'); }
  var chunks = Math.ceil(packed.length / 8000);
  var batch = {};
  for (var i=0; i<chunks; i++) { batch['durable_'+i] = packed.slice(i*8000,(i+1)*8000); }
  // Non-destructive chunk batch. Do not combine the receipt commit with the
  // chunk write, delete other keys or remove the durable STARTED/ACCOUNTED barrier.
  props.setProperties(batch, false);
  for (var j=chunks; j<(receipt.durable_chunks || 0); j++) { props.deleteProperty('durable_'+j); }
  receipt.durable_chunks = chunks;
  props.setProperty('receipt', JSON.stringify(receipt));
}

function loadDurable_(props, receipt) {
  var packed = '';
  for (var i=0; i<(receipt.durable_chunks || 0); i++) { packed += props.getProperty('durable_'+i) || ''; }
  if (!packed) { throw new Error('DURABLE_STATE_MISSING'); }
  return JSON.parse(Utilities.ungzip(Utilities.newBlob(Utilities.base64Decode(packed), 'application/x-gzip')).getDataAsString('UTF-8'));
}

function clearDurable_(props, receipt) {
  for (var i=0; i<(receipt.durable_chunks || 0); i++) { props.deleteProperty('durable_'+i); }
  receipt.durable_chunks = 0;
}

function finish_(props, receipt, result) {
  var packed = Utilities.base64Encode(Utilities.gzip(Utilities.newBlob(JSON.stringify(result))).getBytes());
  if (packed.length > 360000) {
    result = {status:'FAILED', error:'RESULT_STORAGE_CAPACITY', requires_review:true,
      engine_execution_id:result.engine_execution_id, cost_usd:result.cost_usd,
      cost_known:result.cost_known, final_answer:null};
    packed = Utilities.base64Encode(Utilities.gzip(Utilities.newBlob(JSON.stringify(result))).getBytes());
  }
  // Latest result only; receipts block repeats even if this write is interrupted.
  var old = props.getProperties();
  Object.keys(old).filter(function(k) {return /^result_\d+$/.test(k);}).forEach(function(k) {props.deleteProperty(k);});
  var chunks = Math.ceil(packed.length / 8000);
  for (var i=0; i<chunks; i++) { props.setProperty('result_'+i, packed.slice(i*8000,(i+1)*8000)); }
  receipt.state = 'DONE'; receipt.chunks = chunks;
  props.setProperty('receipt', JSON.stringify(receipt));
  // A context-scoped pause must remain reconcilable after another context
  // advances the global sequence. Archive only review-required receipts; the
  // ordinary history already lives in encrypted SQLite on Railway.
  if (result.requires_review === true) { archive_(props,receipt,packed); }
}

function archive_(props,receipt,packed) {
  var prefix='review_'+receipt.seq+'_';
  var chunks=Math.ceil(packed.length/8000);
  for(var i=0;i<chunks;i++) props.setProperty(prefix+i,packed.slice(i*8000,(i+1)*8000));
  props.setProperty(prefix+'meta',JSON.stringify({id:receipt.id,fingerprint:receipt.fingerprint,chunks:chunks}));
}

function archived_(props,p) {
  var prefix='review_'+p.seq+'_', raw=props.getProperty(prefix+'meta');
  if(!raw) return null;
  var meta=JSON.parse(raw);
  if(meta.id!==p.id || meta.fingerprint!==p.fingerprint) return {id:p.id,seq:p.seq,state:'CONFLICT'};
  var packed='';
  for(var i=0;i<meta.chunks;i++) packed+=props.getProperty(prefix+i)||'';
  if(!packed) return {id:p.id,seq:p.seq,state:'ARCHIVE_CORRUPT'};
  return {id:p.id,seq:p.seq,state:'DONE',result:JSON.parse(Utilities.ungzip(
    Utilities.newBlob(Utilities.base64Decode(packed),'application/x-gzip')).getDataAsString('UTF-8'))};
}

function cached_(props, receipt) {
  var packed = '';
  for (var i=0;i<receipt.chunks;i++) {packed += props.getProperty('result_'+i) || '';}
  return {id:receipt.id, seq:receipt.seq, state:'DONE',
    result:JSON.parse(Utilities.ungzip(Utilities.newBlob(Utilities.base64Decode(packed), 'application/x-gzip')).getDataAsString('UTF-8'))};
}

/** Read-only capability probe: no credential values and no provider calls. */
function inspectBridge() {
  return {engine_version:51, engine_release:14, bridge_version:82, level:Engine.Config.runLevel(),
    productive_enabled:PropertiesService.getScriptProperties().getProperty('GATEWAY_PRODUCTIVE_ENABLED')==='true',
    providers_ready:Engine.Config.hasSecret('OPENAI_API_KEY') && Engine.Config.hasSecret('ANTHROPIC_API_KEY'),
    signing_ready:!!PropertiesService.getScriptProperties().getProperty('GATEWAY_BRIDGE_SECRET')};
}

/** Redacted operational probe. It exposes no request, model output or secret. */
function inspectBridgeReceipt() {
  var props=PropertiesService.getScriptProperties();
  var receipt=JSON.parse(props.getProperty('receipt') || '{"seq":0}');
  var summary={seq:receipt.seq || 0,id:receipt.id || null,state:receipt.state || null,
    next_call:receipt.next_call || null,chunks:receipt.chunks || 0,
    durable_chunks:receipt.durable_chunks || 0,started_at:receipt.started_at || null};
  if (receipt.state === 'DONE') {
    var result=cached_(props,receipt).result || {};
    summary.result_status=result.status || null;
    summary.cost_known=result.cost_known === true;
    summary.cost_usd=result.cost_usd === undefined ? null : result.cost_usd;
    summary.requires_review=result.requires_review === true;
    summary.failure_stage=result.failure_stage || null;
  }
  return summary;
}

/** Run once from the editor after deployment to grant the explicit trigger scope. */
function authorizeBridgeRuntime() {
  return {scriptapp_ready:Array.isArray(ScriptApp.getProjectTriggers())};
}

