import asyncio
import json
import httpx
import pytest
from missingmcp.config import load_config
from missingmcp.metis.queue import Queue, RequestError
from missingmcp.metis.transport import Worker, _validate_lens_context_response
from missingmcp.adapters.metis import MetisAdapter
from missingmcp.adapters.base import LoginError, SessionExpired
from missingmcp.metis.direct_audit import DirectAudit


@pytest.mark.asyncio
async def test_bridge_redirect_logs_are_private_and_context_resets(monkeypatch, capsys):
    import logging
    from missingmcp.log import _StructuredHandler, private_transport
    from missingmcp.metis.transport import Bridge
    real_client = httpx.AsyncClient
    handler = _StructuredHandler()
    logger = logging.getLogger('httpx')
    prior = logger.level
    logger.setLevel(logging.INFO)
    logger.addHandler(handler)
    def response(request):
        if request.url.host == 'bridge.test':
            return httpx.Response(302, headers={'location':'https://result.test/?user_content_key=PRIVATE_RESULT'})
        return httpx.Response(200,json={'id':'id-1','seq':1,'state':'DONE'})
    monkeypatch.setattr(httpx,'AsyncClient',lambda **kw:real_client(transport=httpx.MockTransport(response),**kw))
    try:
        await Bridge('https://bridge.test/', 'secret').call('status',{'id':'id-1','seq':1,'fingerprint':'fp','context_project':'METIS'})
        assert not private_transport.get()
        logger.info('ordinary request remains visible')
        output = capsys.readouterr().out
        assert 'PRIVATE_RESULT' not in output
        assert 'ordinary request remains visible' in output
    finally:
        logger.removeHandler(handler)
        logger.setLevel(prior)

SECRET = 'storage-secret-' * 4
REQUEST = {'request':'Consulta Metis: ¿cuál es el estado del proyecto?', 'idempotency_key':'test-request-0001',
           'context': {'project':'METIS', 'source':'current_request'}}


@pytest.mark.asyncio
async def test_direct_audit_calls_opposite_provider_and_returns_terminal(monkeypatch):
    cfg = load_config({'GATEWAY_SECRET': SECRET, 'METIS_OPENAI_API_KEY': 'oa-secret',
                       'METIS_ANTHROPIC_API_KEY': 'an-secret'})
    direct = DirectAudit(cfg)
    calls = []

    async def fake_post(url, body, headers):
        calls.append((url, body, headers))
        return ({'id': 'msg-1', 'model': 'claude-sonnet-5', 'stop_reason': 'end_turn',
                 'content': [{'type': 'text', 'text': 'Auditoría completa'}],
                 'usage': {'input_tokens': 10, 'output_tokens': 5}}, 'req-1')

    monkeypatch.setattr(direct, '_post', fake_post)
    result = await direct.run('OPENAI', 'Revisa esta decisión', 'METIS')
    assert result['status'] == 'COMPLETED'
    assert result['final_answer'] == 'Auditoría completa'
    assert result['transport'] == 'DIRECT_API'
    assert result['writes_attempted'] == 0
    assert result['cost_known'] is True
    assert result['cost_usd'] == .00007
    assert calls[0][0].endswith('/v1/messages')


@pytest.mark.asyncio
async def test_direct_audit_requires_andres_is_terminal(monkeypatch):
    cfg = load_config({'GATEWAY_SECRET': SECRET, 'METIS_OPENAI_API_KEY': 'oa-secret',
                       'METIS_ANTHROPIC_API_KEY': 'an-secret'})
    direct = DirectAudit(cfg)

    async def fake_openai(request, context):
        return 'REQUIRES_ANDRES: elige A o B', {'input_tokens': 2}, 'gpt-6.1-sol', 'resp-1'

    monkeypatch.setattr(direct, '_openai', fake_openai)
    result = await direct.run('ANTHROPIC', 'Decide', 'PERSONAL/HEALTH_OS')
    assert result['status'] == 'REQUIRES_ANDRES'
    assert result['context_project'] == 'PERSONAL/HEALTH_OS'


@pytest.mark.asyncio
async def test_direct_audit_openai_reserves_visible_output_and_reports_exhaustion(monkeypatch):
    cfg = load_config({'GATEWAY_SECRET': SECRET, 'METIS_OPENAI_API_KEY': 'oa-secret',
                       'METIS_ANTHROPIC_API_KEY': 'an-secret'})
    direct = DirectAudit(cfg)
    calls = []

    async def exhausted(url, body, headers):
        calls.append(body)
        return ({'id': 'resp-exhausted', 'model': 'gpt-6.1-sol',
                 'status': 'incomplete', 'incomplete_details': {'reason': 'max_output_tokens'},
                 'output': [{'type': 'reasoning'}],
                 'usage': {'input_tokens': 12000, 'output_tokens': 8192,
                           'output_tokens_details': {'reasoning_tokens': 8192}}}, 'request-1')

    monkeypatch.setattr(direct, '_post', exhausted)
    result = await direct.run('ANTHROPIC', 'Auditoría extensa', 'METIS')
    assert len(calls) == 1
    assert calls[0]['max_output_tokens'] == 8192
    assert calls[0]['reasoning'] == {'effort': 'low'}
    assert calls[0]['model'] == 'gpt-6.1-sol'
    assert calls[0]['prompt_cache_options'] == {'mode': 'explicit'}
    assert result['status'] == 'FAILED'
    assert result['error_code'] == 'OUTPUT_TOKEN_LIMIT'
    assert result['provider_request_id'] == 'resp-exhausted'
    assert result['model'] == 'gpt-6.1-sol'
    assert result['cost_known'] is True
    assert result['cost_usd'] == .10592
    assert result['writes_attempted'] == 0


@pytest.mark.asyncio
async def test_retired_or_unpriced_openai_override_fails_before_dispatch(monkeypatch):
    for model in ('gpt-5', 'gpt-5-2025-08-07', 'unknown-model'):
        cfg = load_config({'GATEWAY_SECRET': SECRET, 'METIS_OPENAI_API_KEY': 'test-key',
                           'METIS_OPENAI_MODEL': model})
        direct = DirectAudit(cfg)

        async def no_dispatch(*args, **kwargs):
            pytest.fail('unpriced model dispatched')

        monkeypatch.setattr(direct, '_post', no_dispatch)
        result = await direct.run('ANTHROPIC', 'Audita', 'METIS')
        assert result['status'] == 'FAILED'
        assert result['error_code'] == 'MODEL_PRICE_UNVERIFIED'


@pytest.mark.asyncio
async def test_openai_refusal_and_wrong_model_do_not_claim_priced_completion(monkeypatch):
    direct = DirectAudit(load_config({'GATEWAY_SECRET': SECRET,
                                      'METIS_OPENAI_API_KEY': 'test-key'}))

    async def refusal(url, body, headers):
        return ({'id': 'resp-refusal', 'status': 'completed', 'model': 'gpt-6.1-sol',
                 'output': [{'type': 'message', 'content': [
                     {'type': 'refusal', 'refusal': 'Cannot help'},
                     {'type': 'output_text', 'text': 'Partial text'}]}],
                 'usage': {'input_tokens': 100, 'output_tokens': 25}}, 'req-refusal')

    monkeypatch.setattr(direct, '_post', refusal)
    result = await direct.run('ANTHROPIC', 'Audita', 'METIS')
    assert result['status'] == 'FAILED'
    assert result['error_code'] == 'PROVIDER_REFUSAL'
    assert 'final_answer' not in result

    async def wrong_model(url, body, headers):
        return ({'id': 'resp-other', 'status': 'completed', 'model': 'other-model',
                 'output_text': 'Dictamen',
                 'usage': {'input_tokens': 100, 'output_tokens': 25}}, 'req-other')

    monkeypatch.setattr(direct, '_post', wrong_model)
    result = await direct.run('ANTHROPIC', 'Audita', 'METIS')
    assert result['status'] == 'COMPLETED'
    assert result['cost_known'] is False
    assert result['cost_usd'] is None


@pytest.mark.asyncio
async def test_openai_mock_http_error_preserves_request_contract(monkeypatch):
    cfg = load_config({'GATEWAY_SECRET': SECRET, 'METIS_OPENAI_API_KEY': 'test-key'})
    direct = DirectAudit(cfg)
    seen = []
    real_client = httpx.AsyncClient

    def mock_response(request):
        seen.append(json.loads(request.content))
        assert request.url.path == '/v1/responses'
        return httpx.Response(429, headers={'x-request-id': 'rate-limit-1'},
                              json={'error': {'message': 'fixture only'}})

    monkeypatch.setattr(httpx, 'AsyncClient', lambda **kwargs: real_client(
        transport=httpx.MockTransport(mock_response), **kwargs))
    result = await direct.run('ANTHROPIC', 'Audita', 'METIS')
    assert len(seen) == 1
    assert seen[0]['model'] == 'gpt-6.1-sol'
    assert seen[0]['reasoning'] == {'effort': 'low'}
    assert seen[0]['prompt_cache_options'] == {'mode': 'explicit'}
    assert result['status'] == 'FAILED'
    assert result['error_code'] == 'PROVIDER_HTTP_429'
    assert result['retryable'] is True
    assert result['provider_request_id'] == 'rate-limit-1'
    assert 'fixture only' not in str(result)


@pytest.mark.asyncio
@pytest.mark.parametrize('status', ['queued', 'in_progress', 'failed', None])
async def test_openai_nonterminal_status_never_completes(monkeypatch, status):
    direct = DirectAudit(load_config({'GATEWAY_SECRET': SECRET,
                                      'METIS_OPENAI_API_KEY': 'test-key'}))

    async def response(url, body, headers):
        payload = {'id': 'resp-nonterminal', 'model': 'gpt-6.1-sol',
                   'output_text': 'Text that must not be released',
                   'usage': {'input_tokens': 100, 'output_tokens': 20}}
        if status is not None:
            payload['status'] = status
        return payload, 'request-nonterminal'

    monkeypatch.setattr(direct, '_post', response)
    result = await direct.run('ANTHROPIC', 'Audita', 'METIS')
    assert result['status'] == 'FAILED'
    assert result['error_code'] == ('PROVIDER_FAILED' if status == 'failed'
                                    else 'PROVIDER_NONTERMINAL')
    assert result['provider_status'] == status
    assert 'final_answer' not in result


@pytest.mark.asyncio
async def test_direct_audit_openai_completed_text_is_terminal(monkeypatch):
    cfg = load_config({'GATEWAY_SECRET': SECRET, 'METIS_OPENAI_API_KEY': 'oa-secret',
                       'METIS_ANTHROPIC_API_KEY': 'an-secret'})
    direct = DirectAudit(cfg)

    async def completed(url, body, headers):
        assert url.endswith('/v1/responses')
        assert body['max_output_tokens'] == 8192
        assert body['reasoning'] == {'effort': 'low'}
        return ({'id': 'resp-complete', 'status': 'completed', 'model': 'gpt-6.1-sol',
                 'output': [{'type': 'message', 'content': [
                     {'type': 'output_text', 'text': 'Dictamen completo'}]}],
                 'usage': {'input_tokens': 100, 'output_tokens': 25}}, 'request-3')

    monkeypatch.setattr(direct, '_post', completed)
    result = await direct.run('ANTHROPIC', 'Audita', 'METIS')
    assert result['status'] == 'COMPLETED'
    assert result['final_answer'] == 'Dictamen completo'
    assert result['model'] == 'gpt-6.1-sol'
    assert result['writes_attempted'] == 0


@pytest.mark.asyncio
async def test_direct_audit_does_not_claim_completion_for_partial_openai_text(monkeypatch):
    cfg = load_config({'GATEWAY_SECRET': SECRET, 'METIS_OPENAI_API_KEY': 'oa-secret',
                       'METIS_ANTHROPIC_API_KEY': 'an-secret'})
    direct = DirectAudit(cfg)

    async def partial(url, body, headers):
        return ({'id': 'resp-partial', 'status': 'incomplete',
                 'incomplete_details': {'reason': 'max_output_tokens'},
                 'output': [{'type': 'message', 'content': [
                     {'type': 'output_text', 'text': 'Análisis parcial'}]}],
                 'usage': {'input_tokens': 100, 'output_tokens': 8192}}, 'request-2')

    monkeypatch.setattr(direct, '_post', partial)
    result = await direct.run('ANTHROPIC', 'Audita', 'METIS')
    assert result['status'] == 'FAILED'
    assert result['error_code'] == 'OUTPUT_TOKEN_LIMIT'
    assert 'final_answer' not in result


@pytest.mark.asyncio
async def test_direct_audit_tool_does_not_create_queue_row(tmp_path, monkeypatch):
    cfg = load_config({'GATEWAY_SECRET': SECRET, 'DATA_DIR': str(tmp_path),
        'METIS_BRIDGE_URL':'https://script.google.com/macros/s/abc/exec',
        'METIS_BRIDGE_SECRET':'b'*32, 'METIS_OPERATOR_KEY':'o'*32,
        'METIS_OPENAI_API_KEY':'oa-secret', 'METIS_ANTHROPIC_API_KEY':'an-secret'})
    adapter = MetisAdapter(cfg)

    async def terminal(origin, request, context):
        return {'status':'COMPLETED', 'final_answer':'ok', 'transport':'DIRECT_API',
                'receipt_id':'receipt-1', 'context_project':context,
                'target_model_provider':'OPENAI', 'elapsed_ms':12,
                'cost_known':True, 'cost_usd':0.001}

    monkeypatch.setattr(adapter.direct_audit, 'run', terminal)
    login = adapter.start_login({'metis_key':'o'*32})
    body = json.dumps({'jsonrpc':'2.0','id':1,'method':'tools/call', 'params':{
        'name':'metis_cross_audit','arguments':{'request':'Audita esto',
        'context':{'project':'METIS','source':'current_request'}}}}).encode()
    _, _, data = await adapter.handle(None, login.account_key, login.blob, body)
    result = json.loads(json.loads(data)['result']['content'][0]['text'])
    assert result['status'] == 'COMPLETED'
    assert adapter.queue.db.execute('SELECT count(*) FROM metis_executions').fetchone()[0] == 0
    receipt = adapter.queue.db.execute('SELECT * FROM metis_direct_audits').fetchone()
    assert receipt['status'] == 'COMPLETED'
    assert receipt['context_project'] == 'METIS'
    assert receipt['origin_model'] == 'ANTHROPIC'
    listed = adapter.queue.list_direct_audits('metis-operator', 'METIS', '2026-01-01', '2026-12-31')
    assert listed['count'] == 1
    assert listed['audits'][0] == {
        'receipt_id':'receipt-1', 'origin':'ANTHROPIC', 'destination':'OPENAI',
        'status':'COMPLETED', 'cost_known':True, 'cost_usd':0.001,
        'elapsed_ms':12, 'provider_request_id':None, 'provider':'OPENAI',
        'model':None, 'created_at':listed['audits'][0]['created_at']}
    assert 'receipt_enc' not in listed['audits'][0]
    assert 'request_sha256' not in listed['audits'][0]
    adapter.queue.close()


def test_lens_gateway_accepts_only_partition_scoped_evidence():
    good = {'status': 'READY', 'resolved_context': 'ANDREA', 'documents': [
        {'context': 'ANDREA', 'source': 'DRIVE', 'content': 'evidence'}
    ]}
    assert _validate_lens_context_response(good) == good
    with pytest.raises(ValueError):
        _validate_lens_context_response({**good, 'documents': [{
            'context': 'FINAL_FINAL', 'source': 'DRIVE', 'content': 'cross-context'
        }]})
    with pytest.raises(ValueError):
        _validate_lens_context_response({**good, 'documents': [{
            'context': 'ANDREA', 'source': 'DRIVE', 'content': 'x' * 1201
        }]})


@pytest.fixture
def queue(tmp_path):
    q = Queue(str(tmp_path/'gateway.db'), SECRET)
    yield q
    q.close()


def test_identity_idempotency_and_conflict(queue):
    one = queue.create('operator', REQUEST)
    assert one == queue.create('operator', REQUEST)
    assert one['execution_id'] == one['correlation_id']
    assert one['status'] == 'QUEUED'
    with pytest.raises(RequestError, match='conflict'):
        queue.create('operator', {**REQUEST,'request':'Otra necesidad'})
    with pytest.raises(RequestError, match='not_found'):
        queue.get('intruder', one['execution_id'])


@pytest.mark.asyncio
async def test_client_poll_waits_for_worker_result_without_another_execution(queue, monkeypatch):
    monkeypatch.setattr('missingmcp.adapters.metis.POLL_WAIT_SECONDS', .05)
    adapter = object.__new__(MetisAdapter)
    adapter.queue = queue
    first = queue.create('operator', REQUEST)
    row = queue.next()
    queue.claim(row)
    async def finish():
        await asyncio.sleep(.01)
        queue.finish(row, {'status':'COMPLETED','final_answer':'resultado íntegro','cost_usd':.01,'cost_known':True})
    task = asyncio.create_task(finish())
    reply = await adapter.wait_execution('operator', first['execution_id'])
    await task
    assert reply['status'] == 'COMPLETED'
    assert reply['final_answer'] == 'resultado íntegro'
    assert reply['execution_id'] == first['execution_id']
    assert queue.db.execute('SELECT count(*) FROM metis_executions').fetchone()[0] == 1
    with pytest.raises(RequestError, match='not_found'):
        await adapter.wait_execution('intruder', first['execution_id'])


@pytest.mark.asyncio
async def test_client_poll_timeout_keeps_pending_and_does_not_dispatch(queue, monkeypatch):
    monkeypatch.setattr('missingmcp.adapters.metis.POLL_WAIT_SECONDS', .01)
    adapter = object.__new__(MetisAdapter)
    adapter.queue = queue
    first = queue.create('operator', REQUEST)
    reply = await asyncio.wait_for(adapter.wait_execution('operator', first['execution_id']), .5)
    assert reply['status'] == 'QUEUED'
    assert queue.next()['dispatched'] is None


@pytest.mark.parametrize('args', [None, {}, [], {**REQUEST,'model':'OPENAI'},
    {**REQUEST,'request':' '}, {**REQUEST,'request':'ñ'*64001},
    {**REQUEST,'request':42}, {**REQUEST,'idempotency_key':'short'}])
def test_invalid_payload(queue, args):
    with pytest.raises(RequestError):
        queue.create('operator', args)
    assert queue.next() is None


def test_durable_encrypted_queue(tmp_path):
    path = str(tmp_path/'gateway.db')
    q = Queue(path, SECRET)
    one = q.create('operator', REQUEST)
    assert q.claim(q.next())
    assert not q.claim(q.next())
    q.close()
    q = Queue(path, SECRET)
    assert q.get('operator',one['execution_id'])['status'] == 'DISPATCHED'
    compiled = q.request(q.next())
    assert compiled.startswith('Contexto: METIS\n')
    assert compiled.endswith(REQUEST['request'])
    assert REQUEST['request'] not in q.next()['request_enc']
    q.close()


class FakeBridge:
    def __init__(self, status='COMPLETED', lose=False):
        self.calls = []
        self.lose = lose
        self.result = {'status':status,'engine_execution_id':'engine-original',
                       'final_answer':'Respuesta íntegra á漢🙂\n'*3000, 'route':'CROSS_AUDIT',
                       'cost_usd':0.12,'cost_known':True,'limits':{'max_run_budget_usd':1}}

    async def call(self, action, row, request):
        self.calls.append(action)
        if self.lose and action == 'run':
            raise httpx.ReadTimeout('contains secret: must never be logged')
        return {'state':'DONE','seq':row['seq'],'id':row['id'],'result':self.result}


@pytest.mark.asyncio
@pytest.mark.parametrize('status', ['COMPLETED','FAILED','REQUIRES_ANDRES'])
async def test_lifecycle_exact_result_and_paid_retry(queue, status):
    one = queue.create('operator',REQUEST)
    bridge = FakeBridge(status, lose=True)
    worker = Worker(queue,bridge)
    await worker.step()
    assert queue.get('operator',one['execution_id'])['status'] == 'DISPATCHED'
    # New worker simulates service restart, and client resubmission reuses ID.
    worker = Worker(queue, bridge)
    assert queue.create('operator',REQUEST)['execution_id'] == one['execution_id']
    await worker.step()
    await worker.step()
    answer = queue.get('operator',one['execution_id'])
    assert answer['status'] == status
    for key, value in bridge.result.items():
        assert answer[key] == value
    assert bridge.calls == ['run','advance']


@pytest.mark.asyncio
async def test_client_disconnect_does_not_own_worker(queue):
    one = queue.create('operator',REQUEST)
    stop = asyncio.Event()
    worker = Worker(queue,FakeBridge())
    task = asyncio.create_task(worker.run(stop))
    await asyncio.sleep(.02)
    stop.set()
    await task
    assert queue.get('operator',one['execution_id'])['status'] == 'COMPLETED'


@pytest.mark.asyncio
async def test_worker_advances_checkpoints_without_five_second_tax(queue, monkeypatch):
    one = queue.create('operator', REQUEST)
    class CheckpointBridge(FakeBridge):
        async def call(self, action, row, request=None):
            self.calls.append(action)
            if action == 'run':
                return {'state':'ACCEPTED','seq':row['seq'],'id':row['id']}
            return {'state':'DONE','seq':row['seq'],'id':row['id'],'result':self.result}
    bridge = CheckpointBridge()
    worker = Worker(queue, bridge)
    sleeps = []
    real_wait_for = asyncio.wait_for

    async def observed_wait(awaitable, timeout):
        sleeps.append(timeout)
        return await real_wait_for(awaitable, timeout)

    monkeypatch.setattr(asyncio, 'wait_for', observed_wait)
    stop = asyncio.Event()
    task = asyncio.create_task(worker.run(stop))
    for _ in range(100):
        if queue.get('operator', one['execution_id'])['status'] == 'COMPLETED':
            break
        await asyncio.sleep(.01)
    stop.set()
    await task
    assert queue.get('operator', one['execution_id'])['status'] == 'COMPLETED'
    assert bridge.calls == ['run', 'advance']
    assert .1 in sleeps


def test_receipt_exposes_queue_timing(queue):
    one = queue.create('operator', REQUEST)
    queued = queue.get('operator', one['execution_id'])
    assert queued['dispatched_at'] is None and queued['queue_wait_ms'] is None
    row = queue.next(); queue.claim(row)
    active = queue.get('operator', one['execution_id'])
    assert active['dispatched_at'] is not None
    assert active['queue_wait_ms'] >= 0


def test_capacity_fail_closed(queue):
    for i in range(5):
        queue.create('operator',{**REQUEST,'idempotency_key':f'request-number-{i:04d}'})
    with pytest.raises(RequestError,match='queue_full'):
        queue.create('operator',REQUEST)


def test_legacy_canonical_context_header_preserves_subproject_isolation(queue):
    request = {'request': 'Contexto: PERSONAL/HEALTH_OS\nAudita el gate A.',
               'idempotency_key': REQUEST['idempotency_key']}
    created = queue.create('operator', request)
    assert created['context_project'] == 'PERSONAL/HEALTH_OS'


@pytest.mark.parametrize('env', [
    {'METIS_BRIDGE_URL':'http://evil/exec'},
    {'METIS_OPERATOR_KEY':'short'},
    {'METIS_BRIDGE_URL':'https://script.google.com/macros/s/abc/exec',
     'METIS_OPERATOR_KEY':'x'*32,'METIS_BRIDGE_SECRET':'x'*32}
])
def test_incomplete_config_fails_closed(env):
    with pytest.raises(ValueError):
        load_config({'GATEWAY_SECRET':SECRET, **env})


@pytest.mark.asyncio
async def test_mcp_authorization_and_contract(tmp_path):
    cfg = load_config({'GATEWAY_SECRET':SECRET,'DATA_DIR':str(tmp_path),
        'METIS_BRIDGE_URL':'https://script.google.com/macros/s/abc/exec',
        'METIS_BRIDGE_SECRET':'b'*32,'METIS_OPERATOR_KEY':'o'*32})
    adapter = MetisAdapter(cfg)
    with pytest.raises(LoginError):
        adapter.start_login({'metis_key':'wrong'})
    login = adapter.start_login({'metis_key':'o'*32})
    assert 'o'*32 not in login.blob
    body = json.dumps({'jsonrpc':'2.0','id':1,'method':'tools/call',
                       'params':{'name':'metis_create_execution','arguments':REQUEST}}).encode()
    with pytest.raises(SessionExpired):
        await adapter.handle(None,'intruder',login.blob,body)
    with pytest.raises(SessionExpired):
        await adapter.handle(None,login.account_key,'wrong',body)
    status, headers, data = await adapter.handle(None,login.account_key,login.blob,body)
    assert status == 200
    result = json.loads(data)['result']
    assert not result['isError']
    assert json.loads(result['content'][0]['text'])['status'] == 'QUEUED'
    assert 'o'*32 not in data.decode() and 'b'*32 not in data.decode()
    adapter.queue.close()


@pytest.mark.asyncio
async def test_uncertain_transport_pauses_new_spend(queue):
    one = queue.create('operator',REQUEST)
    queue.claim(queue.next())
    queue.db.execute("UPDATE metis_executions SET dispatched=1")
    bridge = FakeBridge()
    async def unavailable(*args):
        raise httpx.ConnectError('secret')
    bridge.call = unavailable
    await Worker(queue,bridge).step()
    answer = queue.get('operator',one['execution_id'])
    assert answer['status'] == 'FAILED' and answer['requires_review']
    assert answer['cost_usd'] is None
    assert queue.next() is None
    with pytest.raises(RequestError,match='paused'):
        queue.create('operator',{**REQUEST,'idempotency_key':'new-request-0002'})
    assert queue.create('operator',REQUEST)['execution_id'] == one['execution_id']


def test_uncertain_execution_pauses_only_its_context(queue):
    a={**REQUEST,'idempotency_key':'context-a-request-0001','context':{'project':'ANDREA','source':'current_request'}}
    b={**REQUEST,'idempotency_key':'context-b-request-0001','context':{'project':'SHOKKO','source':'current_request'}}
    first=queue.create('operator',a); row=queue.next(); queue.claim(row)
    queue.finish(row,{'status':'FAILED','cost_known':False,'cost_usd':None,'requires_review':True})
    with pytest.raises(RequestError,match='context_paused'):
        queue.create('operator',{**a,'idempotency_key':'context-a-request-0002'})
    second=queue.create('operator',b)
    assert second['context_project']=='SHOKKO' and second['context_paused'] is False
    assert queue.next()['id']==second['execution_id']
    assert queue.get('operator',first['execution_id'])['context_paused'] is True


def test_http_auth_isolation_and_malformed_request(tmp_path):
    from starlette.testclient import TestClient
    from missingmcp.app import build_app
    from missingmcp import store
    cfg = load_config({'GATEWAY_SECRET':SECRET,'DATA_DIR':str(tmp_path),
        'METIS_BRIDGE_URL':'https://script.google.com/macros/s/abc/exec',
        'METIS_BRIDGE_SECRET':'b'*32,'METIS_OPERATOR_KEY':'o'*32})
    app = build_app(cfg)
    conn = store.init_db(cfg.db_path)
    store.upsert_account(conn,'metis','metis-operator',__import__('hashlib').sha256(('o'*32).encode()).hexdigest(),SECRET)
    store.create_access_token(conn,store.hash_token('valid'),'metis','metis-operator','client')
    store.create_access_token(conn,store.hash_token('other'),'garmin','metis-operator','client')
    store.upsert_account(conn,'metis-chatgpt','metis-operator',__import__('hashlib').sha256(('o'*32).encode()).hexdigest(),SECRET)
    store.create_access_token(conn,store.hash_token('openai-valid'),'metis-chatgpt','metis-operator','openai-client')
    # No lifespan: this test must never contact the remote bridge.
    client = TestClient(app)
    body={'jsonrpc':'2.0','id':1,'method':'tools/call','params':{'name':'metis_create_execution','arguments':REQUEST}}
    assert client.post('/metis/mcp',json=body).status_code == 401
    assert client.post('/metis/mcp',json=body,headers={'Authorization':'Bearer other'}).status_code == 401
    good=client.post('/metis/mcp',json=body,headers={'Authorization':'Bearer valid'})
    assert good.status_code == 200 and not good.json()['result']['isError']
    bad=client.post('/metis/mcp',json={**body,'params':42},headers={'Authorization':'Bearer valid'})
    assert bad.status_code == 200 and bad.json()['error']['code'] == -32602
    assert client.get('/metis').status_code == 200
    assert client.get('/.well-known/oauth-protected-resource/metis/mcp').status_code == 200
    assert client.post('/metis-chatgpt/mcp',json=body,headers={'Authorization':'Bearer valid'}).status_code == 401
    assert client.post('/metis/mcp',json=body,headers={'Authorization':'Bearer openai-valid'}).status_code == 401
    openai_body={**body,'params':{**body['params'],'arguments':{**REQUEST,'idempotency_key':'openai-request-0001'}}}
    good_openai=client.post('/metis-chatgpt/mcp',json=openai_body,headers={'Authorization':'Bearer openai-valid'})
    assert good_openai.status_code == 200 and not good_openai.json()['result']['isError']
    assert conn.execute("SELECT origin_model FROM metis_executions WHERE idem='openai-request-0001'").fetchone()[0] == 'OPENAI'
    assert client.get('/metis-chatgpt').status_code == 200
    assert client.get('/.well-known/oauth-protected-resource/metis-chatgpt/mcp').status_code == 200
    conn.close()


@pytest.mark.asyncio
async def test_accounting_review_reads_only_and_preserves_failure(queue, monkeypatch):
    # The first review must also run immediately on a freshly started host.
    monkeypatch.setattr('missingmcp.metis.transport.time.monotonic', lambda: 0)
    first = queue.create('operator', REQUEST)
    row = queue.next()
    queue.claim(row)
    failure = {'status':'FAILED','error':'ENGINE_INTERRUPTED','cost_known':False,
               'cost_usd':None,'requires_review':True,'final_answer':None}
    queue.finish(row, failure)
    row = queue.paused_execution()
    proof = {'execution_id':row['id'],'seq':row['seq'],'ledger_verified':True,
             'evidence_sha256':'a'*64}
    reviewed = {**failure,'cost_known':True,'cost_usd':.072375,'requires_review':False,
                'accounting_reconciliation':proof}
    calls = []
    class ReviewedBridge:
        async def call(self, action, execution, request=None):
            calls.append((action, execution['id'], request))
            return {'state':'DONE','result':reviewed}
    await Worker(queue, ReviewedBridge()).step()
    answer = queue.get('operator', first['execution_id'])
    assert calls == [('status',first['execution_id'],None)]
    assert answer['status'] == 'FAILED' and answer['final_answer'] is None
    assert answer['original_failure'] == failure
    assert answer['cost_usd'] == .072375 and not answer['gateway_paused']
    assert queue.create('operator', REQUEST)['execution_id'] == first['execution_id']
    assert queue.next() is None
    assert not queue.reconcile_accounting(row, reviewed)


@pytest.mark.parametrize('uncertain_error', [
    'TRANSPORT_UNCERTAIN', 'ENGINE_INTERRUPTED',
    'ENGINE_WORKER_INTERRUPTED', 'DURABLE_PROVIDER_UNCERTAIN'])
def test_signed_terminal_receipt_replaces_any_uncertain_failure(queue, uncertain_error):
    first = queue.create('operator', REQUEST)
    row = queue.next(); queue.claim(row)
    queue.finish(row, {'status':'FAILED','error':uncertain_error,
                       'cost_known':False,'cost_usd':None,'requires_review':True,
                       'failure_stage':'BRIDGE_DELIVERY','final_answer':None})
    terminal = {'status':'COMPLETED','cost_known':True,'cost_usd':.27065225,
                'requires_review':False,'failure_stage':None,
                'final_answer':'dictamen'}
    paused = queue.paused_execution()
    assert queue.reconcile_terminal(paused, terminal)
    answer = queue.get('operator', first['execution_id'])
    assert answer['status'] == 'COMPLETED'
    assert answer['cost_known'] is True and answer['cost_usd'] == .27065225
    assert answer['transport_reconciliation']['basis'] == 'SIGNED_TERMINAL_BRIDGE_RECEIPT'
    assert answer['original_failure']['error'] == uncertain_error
    assert answer['context_paused'] is False and answer['gateway_paused'] is False


@pytest.mark.parametrize('change', [
    {'accounting_reconciliation':{}}, {'cost_usd':float('nan')},
    {'cost_usd':-1}, {'requires_review':True}, {'status':'COMPLETED'},
    {'accounting_reconciliation':{'execution_id':'other','seq':1,'ledger_verified':True,'evidence_sha256':'a'*64}},
])
def test_accounting_review_fails_closed(queue, change):
    queue.create('operator', REQUEST)
    row=queue.next(); queue.claim(row)
    queue.finish(row, {'status':'FAILED','cost_known':False,'requires_review':True})
    reviewed={'status':'FAILED','cost_known':True,'cost_usd':.1,'requires_review':False,
              'accounting_reconciliation':{'execution_id':row['id'],'seq':row['seq'],
              'ledger_verified':True,'evidence_sha256':'a'*64}, **change}
    assert not queue.reconcile_accounting(row, reviewed)
    assert queue.paused_execution() is not None


@pytest.mark.asyncio
async def test_operator_reviewed_receipt_unpauses_only_exact_execution(queue):
    from missingmcp.metis import transport

    first = queue.create('operator', REQUEST)
    row = queue.next(); queue.claim(row)
    queue.finish(row, {'status':'FAILED','cost_known':False,'cost_usd':None,
                       'requires_review':True,'final_answer':None})
    paused = queue.paused_execution()
    receipt = {'cost_usd':2.0,'error':'PROVIDER_ERROR',
               'basis':'CONSERVATIVE_RUN_BUDGET_RESERVE','evidence_sha256':'b'*64}
    monkey = {(paused['id'], paused['seq']): receipt}
    original = transport._INTERRUPTED_RECEIPTS
    transport._INTERRUPTED_RECEIPTS = monkey
    try:
        class NoBridge:
            async def call(self, *args, **kwargs):
                raise AssertionError('reviewed receipt must not contact the bridge')
        await Worker(queue, NoBridge()).step()
    finally:
        transport._INTERRUPTED_RECEIPTS = original
    answer = queue.get('operator', first['execution_id'])
    assert answer['status'] == 'FAILED'
    assert answer['cost_known'] is True and answer['cost_usd'] == 2.0
    assert answer['accounting_reconciliation']['execution_id'] == first['execution_id']
    assert answer['accounting_reconciliation']['seq'] == paused['seq']
    assert answer['accounting_reconciliation']['evidence_sha256'] == 'b'*64
    assert answer['accounting_reconciliation']['basis'] == 'CONSERVATIVE_RUN_BUDGET_RESERVE'
    assert answer['error'] == 'PROVIDER_ERROR'
    assert answer['gateway_paused'] is False


# Regression for the exact legacy v78 status-only receipt, not a general
# default for absent review flags. The original local failure and raw bridge
# result are preserved; no new run, provider call or write is dispatched.
LEGACY_V78 = {'status':'FAILED','error':'DISPATCH_NOT_DELIVERED',
              'cost_usd':0,'cost_known':True,'engine_execution_id':None,
              'final_answer':None}
LOCAL_UNCERTAIN = {'status':'FAILED','error':'TRANSPORT_UNCERTAIN',
                   'cost_known':False,'cost_usd':None,'requires_review':True,
                   'failure_stage':'BRIDGE_DELIVERY','engine_execution_id':None,
                   'final_answer':None}


@pytest.mark.asyncio
async def test_legacy_v78_no_delivery_reconciles_once_without_reexecution(queue):
    first = queue.create('operator', REQUEST)
    row = queue.next(); queue.claim(row)
    queue.finish(row, LOCAL_UNCERTAIN)
    calls = []
    class LegacyBridge:
        async def call(self, action, execution, request=None):
            calls.append((action, execution['id'], request))
            return {'state':'DONE','result':LEGACY_V78.copy()}
    await Worker(queue, LegacyBridge()).step()
    answer = queue.get('operator', first['execution_id'])
    assert calls == [('status', first['execution_id'], None)]
    assert answer['status'] == 'FAILED'
    assert answer['error'] == 'DISPATCH_NOT_DELIVERED'
    assert answer['cost_known'] is True and answer['cost_usd'] == 0
    assert answer['requires_review'] is False and not answer['context_paused']
    assert answer['original_failure'] == LOCAL_UNCERTAIN
    review = answer['transport_reconciliation']
    assert review['execution_id'] == first['execution_id'] and review['seq'] == row['seq']
    assert review['compatibility'] == 'V78_NO_DELIVERY'
    assert review['raw_bridge_result'] == LEGACY_V78
    assert queue.paused_execution() is None
    assert not queue.reconcile_terminal(row, LEGACY_V78)
    assert queue.create('operator', REQUEST)['execution_id'] == first['execution_id']
    assert queue.next() is None


@pytest.mark.parametrize('changes', [
    {'requires_review':True}, {'requires_review':None},
    {'error':'PROVIDER_ERROR'}, {'status':'COMPLETED'},
    {'cost_known':False}, {'cost_known':1}, {'cost_usd':False},
    {'cost_usd':None}, {'cost_usd':0.001}, {'cost_usd':float('nan')},
    {'engine_execution_id':'engine-1'}, {'final_answer':'unexpected'},
    {'write_plan':[]}, {'write_receipts':[]}, {'unexpected':True},
])
def test_legacy_v78_near_matches_remain_paused(queue, changes):
    first = queue.create('operator', REQUEST)
    row=queue.next(); queue.claim(row); queue.finish(row, LOCAL_UNCERTAIN)
    assert not queue.reconcile_terminal(row, {**LEGACY_V78, **changes})
    answer = queue.get('operator', first['execution_id'])
    assert answer['context_paused'] and answer['cost_known'] is False
    assert answer['error'] == 'TRANSPORT_UNCERTAIN'


@pytest.mark.parametrize('changes', [
    {'error':'ENGINE_INTERRUPTED'}, {'error':'DURABLE_PROVIDER_UNCERTAIN'},
    {'failure_stage':'ENGINE_BACKGROUND_WORKER'},
    {'engine_execution_id':'engine-1'}, {'cost_known':True},
])
def test_legacy_v78_cannot_reconcile_other_local_failures(queue, changes):
    first=queue.create('operator', REQUEST)
    row=queue.next(); queue.claim(row); queue.finish(row, {**LOCAL_UNCERTAIN, **changes})
    assert not queue.reconcile_terminal(row, LEGACY_V78)
    assert queue.get('operator', first['execution_id'])['context_paused']


@pytest.mark.parametrize('field', ['engine_execution_id','final_answer','cost_usd','cost_known'])
def test_legacy_v78_missing_required_field_remains_paused(queue, field):
    first=queue.create('operator', REQUEST)
    row=queue.next(); queue.claim(row); queue.finish(row, LOCAL_UNCERTAIN)
    malformed={k:v for k,v in LEGACY_V78.items() if k != field}
    assert not queue.reconcile_terminal(row, malformed)
    assert queue.get('operator', first['execution_id'])['context_paused']


@pytest.mark.asyncio
@pytest.mark.parametrize('mismatch', ['id','seq'])
async def test_legacy_v78_worker_rejects_uncorrelated_bridge_reply(queue, monkeypatch, mismatch):
    from missingmcp.metis.transport import Bridge
    first=queue.create('operator', REQUEST)
    row=queue.next(); queue.claim(row); queue.finish(row, LOCAL_UNCERTAIN)
    real_client=httpx.AsyncClient
    calls=[]
    def response(request):
        envelope=json.loads(request.content)
        payload=json.loads(envelope['payload'])
        calls.append(payload['action'])
        assert payload['action']=='status'
        reply={'id':row['id'],'seq':row['seq'],'state':'DONE','result':LEGACY_V78}
        reply[mismatch]='wrong-id' if mismatch=='id' else row['seq']+1
        return httpx.Response(200,json=reply)
    monkeypatch.setattr(httpx,'AsyncClient',lambda **kw:real_client(transport=httpx.MockTransport(response),**kw))
    await Worker(queue, Bridge('https://bridge.test/', 'test-signing-secret')).step()
    assert calls == ['status']
    assert queue.get('operator', first['execution_id'])['context_paused']


def test_execution_89_reviewed_reserve_is_exact_and_evidence_hashed():
    import hashlib
    from pathlib import Path
    from missingmcp.metis.transport import _INTERRUPTED_RECEIPTS
    path = Path(__file__).resolve().parents[1] / "docs/metis-execution-89-accounting-evidence.json"
    raw = path.read_bytes()
    evidence = json.loads(raw)
    receipt_id = "4d97e844-16ce-40e6-b5ce-00085f79467c"
    assert (evidence["execution_id"], evidence["seq"]) == (receipt_id, 89)
    assert evidence["operator_authorized"] is True
    assert evidence["provider_request_id"] is None
    assert evidence["cost_status"] == "UNKNOWN"
    assert evidence["terminal"] == "FAILED"
    receipt = _INTERRUPTED_RECEIPTS[(receipt_id, 89)]
    assert receipt["evidence_sha256"] == hashlib.sha256(raw).hexdigest()
    assert receipt["cost_usd"] == evidence["authorized_run_ceiling_usd"] == 2.0
    assert receipt["basis"] == "CONSERVATIVE_RUN_BUDGET_RESERVE"
    assert receipt["error"] == "PROVIDER_ERROR"
    assert (receipt_id, 88) not in _INTERRUPTED_RECEIPTS
    assert (receipt_id, 90) not in _INTERRUPTED_RECEIPTS
    assert ("another-execution", 89) not in _INTERRUPTED_RECEIPTS
