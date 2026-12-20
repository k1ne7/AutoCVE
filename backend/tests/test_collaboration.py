import asyncio
from types import SimpleNamespace

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.db.base import Base
from app.models.user import User
from app.models.project import Project
from app.models.agent_task import AgentTask
from app.models.collaboration import BlackboardRevision, CollaborationAgent
from app.services.collaboration.store import CollaborationStore, Conflict
from app.services.collaboration.context import CollaborationScope, current_scope, prepare_messages
from app.services.collaboration.runner import CollaborativeAuditRunner
from app.services.agent.agents.base import AgentResult


@pytest_asyncio.fixture
async def store(tmp_path):
    engine = create_async_engine('sqlite+aiosqlite:///'+str(tmp_path/'audit.sqlite'))
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with sessions() as db:
        db.add(User(id='owner', email='owner@example.test', hashed_password='test'))
        db.add(Project(id='project', name='demo', owner_id='owner', source_type='repository'))
        db.add(AgentTask(id='task', project_id='project', created_by='owner', version_label='main'))
        await db.commit()
    result = CollaborationStore(sessions)
    yield result
    await engine.dispose()


async def setup_agent(store, key='finding'):
    run = await store.open_run('task', {'concurrency': 3})
    agent = await store.create_agent(run['id'], 'finding', key, {'objective': 'review', 'checks': ['review source']}, key)
    token = await store.claim(run['id'], agent['id'])
    return run, agent, token


@pytest.mark.asyncio
async def test_evidence_versions_and_stale_writes(store):
    run, agent, token = await setup_agent(store)
    args = (run['id'], agent['id'], token)
    with pytest.raises(ValueError, match='requires evidence'):
        await store.publish(*args, kind='fact', title='unsupported')
    evidence = await store.evidence(*args, session_id='session', tool_call_id='call',
        tool_name='Read', status='completed', output={'content': 'source code'})
    fact = await store.publish(*args, kind='fact', title='verified source exists', evidence_refs=[evidence['id']])
    updated = await store.publish(*args, kind='fact', title='updated explanation', evidence_refs=[evidence['id']],
        entry_id=fact['id'], expected_version=1)
    assert updated['version'] == 2
    with pytest.raises(Conflict):
        await store.publish(*args, kind='hypothesis', title='stale', entry_id=fact['id'], expected_version=1)
    async with store.sessions() as db:
        versions = (await db.execute(select(BlackboardRevision).where(BlackboardRevision.entry_id == fact['id']))).scalars().all()
        assert [row.version for row in versions] == [1, 2]
    assert any(edge['kind']=='supports' for edge in (await store.snapshot(run['id']))['relations'])


@pytest.mark.asyncio
async def test_commands_are_idempotent_and_acknowledged_at_boundary(store):
    run, agent, token = await setup_agent(store)
    first = await store.command(run['id'], 'owner', kind='guide', content='check tenancy', request_id='same')
    second = await store.command(run['id'], 'owner', kind='guide', content='duplicate', request_id='same')
    assert first['id'] == second['id']
    assert first['status'] == 'queued'
    state = await store.checkpoint(run['id'], agent['id'], token, deliver_guidance=True)
    assert state['instructions'][0]['content'] == 'check tenancy'
    assert (await store.snapshot(run['id']))['commands'][0]['status'] == 'applied'
    marker = current_scope.set(CollaborationScope(store, run['id'], agent['id'], token, 'owner', 'task'))
    try:
        original = [{'role': 'user', 'content': 'audit'}]
        prepared = await prepare_messages(original)
        assert len(original)==1 and 'check tenancy' in prepared[-1]['content']
    finally:
        current_scope.reset(marker)


@pytest.mark.asyncio
async def test_lease_fences_old_worker_and_blocks_duplicate_claim(store):
    run, agent, token = await setup_agent(store)
    with pytest.raises(Conflict):
        await store.claim(run['id'], agent['id'])
    async with store.sessions() as db:
        row = await db.get(CollaborationAgent, agent['id'])
        row.owner_token = 'new-owner'
        await db.commit()
    with pytest.raises(Conflict):
        await store.publish(run['id'], agent['id'], token, kind='hypothesis', title='stale worker')


@pytest.mark.asyncio
async def test_parallel_specialists_have_independent_contexts(store):
    active, peak = 0, 0
    seen = []
    barrier = asyncio.Event()
    async def execute(role, payload, scope):
        nonlocal active, peak
        assert current_scope.get().agent_id == scope.agent_id
        if role == 'finding':
            active += 1
            peak = max(peak, active)
            seen.append(scope.agent_id)
            if active >= 2: barrier.set()
            await asyncio.wait_for(barrier.wait(), 3)
            await asyncio.sleep(0.02)
            active -= 1
            evidence = await store.evidence(scope.run_id, scope.agent_id, scope.token,
                session_id="test-session", tool_call_id=scope.agent_id, tool_name="Read",
                status="completed", output={"content":"reviewed source"})
            await store.complete_work(scope.run_id, scope.agent_id, scope.token,
                [{"id":item["id"],"status":"reviewed","reason":"checked source","evidence_refs":[evidence["id"]]}
                 for item in (await scope.boundary())["checks"]], [])
        return AgentResult(success=True, data={'findings': [], 'summary': 'checked'})
    workflow = {'effective_agents': {'scan': False, 'triage': False, 'finding': True, 'verification': False}}
    parent = SimpleNamespace(_resolve_workflow_state=lambda c: workflow,
        _merge_findings=lambda lists: sum(lists, []), _finalize_findings=lambda f,v:f,
        emit_event=None)
    async def emit(*a, **kw): pass
    parent.emit_event=emit
    runner = CollaborativeAuditRunner(parent, store=store, executor=execute)
    result = await runner.run({'task_id':'task','project_id':'project','project_root':'.',
        'config':{'user_id':'owner','collaboration_concurrency':3},'project_info':{'name':'demo'}})
    assert result.success, result.error
    assert peak>=2 and len(set(seen))==3
    board = await store.snapshot(runner.run_id)
    assert board['run']['status']=='completed'
    assert len({row['id'] for row in board['agents'] if row['role']=='finding'})==3
    events = await store.events(runner.run_id)
    assert [row['sequence'] for row in events] == sorted(set(row['sequence'] for row in events))


@pytest.mark.asyncio
async def test_pause_waits_for_ack_and_resume_releases_boundary(store):
    run, agent, token = await setup_agent(store)
    await store.command(run['id'], 'owner', kind='pause', request_id='pause')
    assert (await store.snapshot(run['id']))['run']['status']=='pausing'
    scope = CollaborationScope(store,run['id'],agent['id'],token,'owner','task')
    waiting=asyncio.create_task(scope.boundary())
    await asyncio.sleep(0.15)
    assert not waiting.done()
    assert (await store.snapshot(run['id']))['run']['status']=='paused'
    await store.command(run['id'], 'owner', kind='resume', request_id='resume')
    await asyncio.wait_for(waiting, 2)
    assert (await store.snapshot(run['id']))['agents'][0]['status']=='running'


@pytest.mark.asyncio
async def test_completion_cannot_use_finalizer_as_source_evidence(store):
    run,agent,token=await setup_agent(store)
    evidence=await store.evidence(run['id'],agent['id'],token,session_id='s',tool_call_id='f',
        tool_name='FinalizeFinding',status='completed',output={})
    with pytest.raises(ValueError,match='not source inspection'):
        await store.complete_work(run['id'],agent['id'],token,
            [{'id':'0','status':'reviewed','reason':'done','evidence_refs':[evidence['id']]}],[])
    gate=await store.finalization_gate(run['id'],agent['id'],token)
    assert not gate['allowed']


@pytest.mark.asyncio
async def test_high_priority_hypothesis_blocks_completion_until_disposition(store):
    run,agent,token=await setup_agent(store)
    args=(run['id'],agent['id'],token)
    evidence=await store.evidence(*args,session_id='s',tool_call_id='r',tool_name='Read',status='completed',output={})
    await store.complete_work(*args,[{'id':'0','status':'reviewed','reason':'checked','evidence_refs':[evidence['id']]}],[])
    hypothesis=await store.publish(*args,kind='hypothesis',title='pending',attributes={'priority':'high'})
    assert not (await store.finalization_gate(*args))['allowed']
    await store.publish(*args,kind='hypothesis',title='ruled out',status='rejected',entry_id=hypothesis['id'],
        expected_version=1,evidence_refs=[evidence['id']],attributes={'priority':'high'})
    assert (await store.finalization_gate(*args))['allowed']


@pytest.mark.asyncio
async def test_api_enforces_task_ownership_and_command_deduplication(store,monkeypatch):
    from fastapi import FastAPI
    from httpx import AsyncClient,ASGITransport
    from app.api import deps
    from app.db.session import get_db
    from app.api.v1.endpoints import collaboration as api
    run,agent,token=await setup_agent(store)
    app=FastAPI();app.include_router(api.router)
    async def session():
        async with store.sessions() as db:yield db
    app.dependency_overrides[get_db]=session
    app.dependency_overrides[deps.get_current_user]=lambda:SimpleNamespace(id='owner')
    monkeypatch.setattr(api,'CollaborationStore',lambda:store)
    async with AsyncClient(transport=ASGITransport(app=app),base_url='http://test') as client:
        response=await client.get('/tasks/task')
        assert response.status_code==200,response.text
        first=await client.post('/tasks/task/commands',json={'kind':'guide','content':'review auth','request_id':'same'})
        second=await client.post('/tasks/task/commands',json={'kind':'guide','content':'repeat','request_id':'same'})
        assert first.status_code==202 and first.json()['id']==second.json()['id']
        cancelled=await client.post('/tasks/task/commands',json={'kind':'cancel','request_id':'stop-worker'})
        assert cancelled.status_code==202
        assert (await client.get('/tasks/task')).json()['run']['status']=='cancelled'
        app.dependency_overrides[deps.get_current_user]=lambda:SimpleNamespace(id='other')
        assert (await client.get('/tasks/task')).status_code==404
        assert (await client.post('/tasks/task/commands',json={'kind':'cancel','request_id':'attack'})).status_code==404


@pytest.mark.asyncio
async def test_published_knowledge_is_owner_scoped_and_withdrawal_takes_effect(store):
    from app.models.collaboration import KnowledgeCase
    from app.services.collaboration.knowledge import search_cases
    run,agent,token=await setup_agent(store)
    async with store.sessions() as db:
        db.add(User(id='other',email='other@example.test',hashed_password='x'))
        db.add_all([KnowledgeCase(id='own',owner_id='owner',title='CWE-639 tenancy',content='对象归属校验',status='published',content_hash='own'),
                    KnowledgeCase(id='foreign',owner_id='other',title='CWE-639 secret',content='private',status='published',content_hash='foreign')])
        await db.commit()
    scope=CollaborationScope(store,run['id'],agent['id'],token,'owner','task')
    result=await search_cases(scope,'CWE-639',5)
    assert [case['id'] for case in result['cases']]==['own']
    assert result['degraded_reason']=='embedding_not_configured'
    async with store.sessions() as db:
        row=await db.get(KnowledgeCase,'own');row.status='withdrawn';await db.commit()
    assert (await search_cases(scope,'CWE-639',5))['cases']==[]

@pytest.mark.asyncio
async def test_recovery_retains_guidance_but_does_not_repeat_old_cancel(store):
    run,agent,token=await setup_agent(store)
    await store.command(run['id'],'owner',kind='guide',content='preserve scope',request_id='guide')
    await store.command(run['id'],'owner',kind='cancel',request_id='cancel')
    await store.agent_state(run['id'],agent['id'],token,'cancelled')
    # Simulate worker loss after the cancel command, before its final event.
    reopened=await store.open_run('task',{})
    assert reopened['id']==run['id'] and reopened['status']=='running'
    token2=await store.claim(run['id'],agent['id'])
    assert token2!=token
    state=await store.checkpoint(run['id'],agent['id'],token2)
    assert not state['cancelled'] and state['instructions'][0]['content']=='preserve scope'


@pytest.mark.asyncio
async def test_history_replays_entry_versions_and_real_relations(store):
    run,agent,token=await setup_agent(store)
    first=await store.publish(run['id'],agent['id'],token,kind='hypothesis',title='first')
    revision=(await store.snapshot(run['id']))['run']['revision']
    await store.publish(run['id'],agent['id'],token,kind='hypothesis',title='second',
                        entry_id=first['id'],expected_version=1)
    prior=await store.history(run['id'],revision)
    current=await store.snapshot(run['id'])
    assert next(item for item in prior['entries'] if item['id']==first['id'])['title']=='first'
    assert next(item for item in current['entries'] if item['id']==first['id'])['title']=='second'
    assert {item['id'] for item in prior['relations']}=={item['id'] for item in current['relations']}


@pytest.mark.asyncio
async def test_real_orchestrator_merge_uses_audit_root_and_retains_candidates(store,tmp_path):
    from app.services.agent.agents.orchestrator import OrchestratorAgent
    (tmp_path/'app.py').write_text('print("example")',encoding='utf-8')
    parent=OrchestratorAgent(llm_service=SimpleNamespace(),tools={},sub_agents={})
    parent._resolve_workflow_state=lambda config: {'effective_agents':{
        'scan':False,'triage':False,'finding':True,'verification':False}}
    async def execute(role,payload,scope):
        if role=='finding':
            evidence=await store.evidence(scope.run_id,scope.agent_id,scope.token,
                session_id='s',tool_call_id=scope.agent_id,tool_name='Read',status='completed',
                output={'input':{'file_path':'app.py'},'content':'reviewed'})
            checks=(await scope.boundary())['checks']
            await store.complete_work(scope.run_id,scope.agent_id,scope.token,[
                {'id':item['id'],'status':'reviewed','reason':'checked source','evidence_refs':[evidence['id']]}
                for item in checks],[])
            return AgentResult(success=True,data={'findings':[{'title':'candidate','file_path':'app.py',
                'line_start':1,'vulnerability_type':'test','severity':'medium','verdict':'confirmed'}]})
        return AgentResult(success=True,data={})
    result=await CollaborativeAuditRunner(parent,store=store,executor=execute).run({
        'task_id':'task','project_id':'project','project_root':str(tmp_path),'project_info':{},
        'config':{'user_id':'owner'}})
    assert result.success,result.error
    assert len(result.data['findings'])==1
    finding=result.data['findings'][0]
    assert finding['file_path']=='app.py' and finding['report_status']=='candidate'
    assert finding['is_verified'] is False and finding['collaboration_entry_id']


@pytest.mark.asyncio
async def test_guidance_receipt_requires_model_request_and_prompt_is_bounded(store):
    run,agent,token=await setup_agent(store)
    for i in range(5):
        await store.command(run['id'],'owner',kind='guide',content=str(i)+'x'*7999,request_id=str(i))
    state=await store.checkpoint(run['id'],agent['id'],token)
    assert len(state['instructions'])==1
    assert all(item['status']=='queued' for item in (await store.snapshot(run['id']))['commands'])
    marker=current_scope.set(CollaborationScope(store,run['id'],agent['id'],token,'owner','task'))
    try:
        messages=await prepare_messages([{'role':'user','content':'inspect source'}])
        assert len(messages[-1]['content'])<20000
        commands=(await store.snapshot(run['id']))['commands']
        assert sum(item['status']=='applied' for item in commands)==1
        applied=next(item for item in commands if item['status']=='applied')
        assert applied['acknowledgements'][agent['id']]['delivery']=='model_request'
    finally:
        current_scope.reset(marker)

@pytest.mark.asyncio
async def test_actual_readonly_runtime_persists_session_tools_and_completion(store,tmp_path):
    import json
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from app.services.agent.tools.file_tool import FileReadTool
    from app.services.collaboration.review import run_source_review
    from app.models.audit_session import AuditSession, AuditToolCall

    source=tmp_path/'sample.py'
    source.write_text('print("code review fixture")',encoding='utf-8')
    path=store.sessions.kw['bind'].url.database
    sync_engine=create_engine('sqlite:///'+path)
    sync_sessions=sessionmaker(sync_engine,expire_on_commit=False)
    run,agent,token=await setup_agent(store)
    scope=CollaborationScope(store,run['id'],agent['id'],token,'owner','task')
    class LLM:
        calls=0
        async def chat_completion_stream(self,**kwargs):
            assert kwargs['agent_type']=='source_review'
            names={tool['function']['name'] for tool in kwargs['tools']}
            assert not names.intersection({'Bash','PowerShell','Write'})
            await prepare_messages(kwargs['messages'])
            self.calls+=1
            if self.calls==1:
                name,args='Read',{'file_path':'sample.py'}
            elif self.calls==2:
                evidence=(await store.recent_entries(run['id'],['evidence']))[0]
                name,args='CompleteAuditWork',{'checks':[{'id':'0','status':'reviewed','reason':'Read the fixture source',
                    'evidence_refs':[evidence['id']]}]}
            else:
                name,args='FinalizeReview',{'findings':[],'summary':'Checked fixture source; no runtime validation performed.'}
            yield {'type':'tool_call','tool_call':{'id':'call-'+str(self.calls),'name':name,'arguments':json.dumps(args)}}
            yield {'type':'done','content':'','finish_reason':'tool_calls','usage':{}}
    marker=current_scope.set(scope)
    try:
        result=await run_source_review(LLM(),{'read_file':FileReadTool(str(tmp_path))},
            {'project_id':'project','project_info':{'root':str(tmp_path)},'config':{'finding_runtime_max_iterations':8}},
            scope,session_factory=sync_sessions)
        assert result.success,result.error
        assert result.tool_calls==3 and result.data['findings']==[]
        async with store.sessions() as db:
            sessions=(await db.execute(select(AuditSession))).scalars().all()
            calls=(await db.execute(select(AuditToolCall))).scalars().all()
            assert len(sessions)==1 and sessions[0].task_id=='task'
            assert {item.tool_name for item in calls}=={'Read','CompleteAuditWork','FinalizeReview'}
        assert source.read_text(encoding='utf-8')=='print("code review fixture")'
    finally:
        current_scope.reset(marker)
        sync_engine.dispose()


@pytest.mark.asyncio
async def test_knowledge_api_versions_deduplicates_and_preserves_owner_scope(store,monkeypatch):
    from fastapi import FastAPI
    from httpx import AsyncClient,ASGITransport
    from app.api import deps
    from app.db.session import get_db
    from app.api.v1.endpoints import collaboration as api
    app=FastAPI();app.include_router(api.router)
    async def session():
        async with store.sessions() as db:yield db
    app.dependency_overrides[get_db]=session
    app.dependency_overrides[deps.get_current_user]=lambda:SimpleNamespace(id='owner')
    async with AsyncClient(transport=ASGITransport(app=app),base_url='http://test') as client:
        payload={'title':'Authorization review example','content':'Check object ownership and record supporting evidence.','status':'draft','root_cause':'原子状态处理'}
        created=await client.post('/knowledge',json=payload)
        assert created.status_code==201,created.text
        identifier=created.json()['id']
        searched=await client.get('/knowledge',params={'q':'原子状态处理'})
        assert [item['id'] for item in searched.json()['items']]==[identifier]
        assert (await client.post('/knowledge',json=payload)).status_code==409
        changed=await client.put('/knowledge/'+identifier,json={**payload,'status':'published','expected_version':1})
        assert changed.status_code==200 and changed.json()['version']==2
        assert (await client.put('/knowledge/'+identifier,json={**payload,'expected_version':1})).status_code==409
        history=await client.get('/knowledge/'+identifier+'/history')
        assert [item['version'] for item in history.json()['items']]==[1,2]
        app.dependency_overrides[deps.get_current_user]=lambda:SimpleNamespace(id='another-user')
        assert (await client.get('/knowledge/'+identifier+'/history')).status_code==404
        assert (await client.get('/knowledge')).json()['items']==[]


@pytest.mark.asyncio
async def test_cancel_only_stops_requested_task():
    from app.services.agent import task_executor as executor
    one=SimpleNamespace(cancel=lambda:None)
    two=SimpleNamespace(cancel=lambda:pytest.fail('Another task must not be cancelled'))
    executor._running_tasks.update({'cancel-one':one,'keep-two':two})
    try:
        executor.request_agent_task_cancellation('cancel-one')
        assert executor.is_task_cancelled('cancel-one')
        assert not executor.is_task_cancelled('keep-two')
    finally:
        executor._running_tasks.pop('cancel-one',None);executor._running_tasks.pop('keep-two',None)
        executor.clear_task_cancellation('cancel-one')


@pytest.mark.asyncio
async def test_cancel_racing_with_completion_cannot_report_success(store,monkeypatch):
    original=store.finish
    async def racing_finish(run_id,status,summary):
        if status=='completed':
            await store.command(run_id,'owner',kind='cancel',request_id='cancel-at-finalization')
        return await original(run_id,status,summary)
    monkeypatch.setattr(store,'finish',racing_finish)
    async def emit(*args,**kwargs):pass
    parent=SimpleNamespace(_resolve_workflow_state=lambda config:{'effective_agents':{
        'scan':True,'triage':False,'finding':False,'verification':False}},
        _merge_findings=lambda groups:[],_finalize_findings=lambda findings,verification:findings,emit_event=emit)
    async def execute(*args):return AgentResult(success=True,data={})
    runner=CollaborativeAuditRunner(parent,store=store,executor=execute)
    with pytest.raises(asyncio.CancelledError):
        await runner.run({'task_id':'task','project_id':'project','project_root':'.',
            'config':{'user_id':'owner'},'project_info':{}})
    assert (await store.snapshot(runner.run_id))['run']['status']=='cancelled'


@pytest.mark.asyncio
async def test_create_collaborative_task_is_explicit_and_persists_its_runtime_configuration(store,monkeypatch):
    from fastapi import FastAPI
    from httpx import AsyncClient,ASGITransport
    from unittest.mock import AsyncMock
    from app.api import deps
    from app.db.session import get_db
    from app.api.v1.endpoints import agent_tasks as api
    app=FastAPI();app.include_router(api.router)
    async def session():
        async with store.sessions() as db:yield db
    app.dependency_overrides[get_db]=session
    app.dependency_overrides[deps.get_current_user]=lambda:SimpleNamespace(id='owner')
    schedule=AsyncMock()
    monkeypatch.setattr(api,'_schedule_agent_task',schedule)
    async with AsyncClient(transport=ASGITransport(app=app),base_url='http://test') as client:
        response=await client.post('/',json={'project_id':'project','version_label':'main','execution_mode':'collaborative',
            'collaboration_concurrency':4,'finding_runtime_stack':'legacy'})
        assert response.status_code==200,response.text
        async with store.sessions() as db:
            task=await db.get(AgentTask,response.json()['id'])
            assert task.agent_config['execution_mode']=='collaborative'
            assert task.agent_config['collaboration_concurrency']==4
            assert task.agent_config['finding_runtime_stack']=='runtime'
        schedule.assert_awaited_once()
        invalid=await client.post('/',json={'project_id':'project','version_label':'main','execution_mode':'collaborative',
            'collaboration_concurrency':10})
        assert invalid.status_code==422
        assert schedule.await_count==1


@pytest.mark.asyncio
async def test_completed_readonly_session_cannot_restart_through_full_tool_runtime(store):
    from fastapi import HTTPException
    from app.api.v1.endpoints.audit_sessions import _assert_no_active_collaboration
    async with store.sessions() as db:
        task=await db.get(AgentTask,'task')
        task.agent_config={'execution_mode':'collaborative'}
        task.status='completed'
        await db.commit()
        with pytest.raises(HTTPException) as exc:
            await _assert_no_active_collaboration(db,SimpleNamespace(task_id='task'))
        assert exc.value.status_code==409


@pytest.mark.asyncio
async def test_oneclick_resume_dispatches_to_collaboration_without_legacy_session(store,monkeypatch):
    from fastapi import BackgroundTasks
    from unittest.mock import AsyncMock
    from app.api.v1.endpoints import one_click_cve as api,agent_tasks
    from app.models.one_click_cve import OneClickCveBatch,OneClickCveBatchProject
    resume=AsyncMock()
    monkeypatch.setattr(agent_tasks,'resume_agent_task',resume)
    async with store.sessions() as db:
        task=await db.get(AgentTask,'task');task.status='cancelled'
        task.agent_config={'execution_mode':'collaborative'}
        db.add(OneClickCveBatch(id='batch',user_id='owner',requested_count=1,status='completed'))
        await db.flush()
        db.add(OneClickCveBatchProject(id='batch-project',batch_id='batch',project_id='project',agent_task_id='task',
            github_full_name='local/fixture',repository_url='https://example.test/local/fixture',status='cancelled'))
        await db.commit()
        result=await api.resume_one_click_cve_project('batch','batch-project',db,SimpleNamespace(id='owner'),BackgroundTasks())
        assert result.status=='running'
        resume.assert_awaited_once()
        assert (await db.get(OneClickCveBatchProject,'batch-project')).status=='auditing'


@pytest.mark.asyncio
async def test_legacy_projection_reads_real_records_without_creating_a_run(store,monkeypatch):
    from app.api.v1.endpoints import collaboration as api
    from app.models.audit_session import AuditSession,AuditToolCall
    from app.models.collaboration import CollaborationRun
    async with store.sessions() as db:
        db.add(AuditSession(id='old-session',task_id='task',project_id='project',state='failed'))
        await db.flush()
        db.add(AuditToolCall(id='old-tool',session_id='old-session',turn_id='t',sequence=1,tool_use_id='call',
            tool_name='Read',status='completed',input_payload={'file_path':'demo.py'},output_payload={'text':'source'}))
        await db.commit()
    async with store.sessions() as db:
        result=await api.snapshot('task',db,SimpleNamespace(id='owner'))
        assert result['legacy'] is True and result['agents'][0]['session_id']=='old-session'
        evidence=next(item for item in result['entries'] if item['kind']=='evidence')
        value=await api.entry_detail('task',evidence['id'],db,SimpleNamespace(id='owner'))
        assert 'demo.py' in value['entry']['content']
        assert await db.scalar(select(CollaborationRun.id)) is None
        with pytest.raises(Exception) as exc:
            await api.entry_detail('task',evidence['id'],db,SimpleNamespace(id='intruder'))
        assert exc.value.status_code==404


@pytest.mark.asyncio
async def test_guided_followup_preserves_original_and_is_idempotent(store,monkeypatch):
    from fastapi import BackgroundTasks
    from unittest.mock import AsyncMock
    from app.api.v1.endpoints import collaboration as api,agent_tasks
    schedule=AsyncMock();monkeypatch.setattr(agent_tasks,'_schedule_agent_task',schedule)
    async with store.sessions() as db:
        parent=await db.get(AgentTask,'task');parent.status='completed'
        parent.audit_scope={'one_click_cve':{'batch_id':'old-batch'},'user_instructions':'original scope'}
        await db.commit()
    async with store.sessions() as db:
        payload=api.FollowupInput(content='核对对象归属并记录证据',request_id='once')
        first=await api.followup('task',payload,BackgroundTasks(),db,SimpleNamespace(id='owner'))
        second=await api.followup('task',payload,BackgroundTasks(),db,SimpleNamespace(id='owner'))
        assert first['task_id']==second['task_id']
        child=await db.get(AgentTask,first['task_id'])
        assert child.agent_config['execution_mode']=='collaborative'
        assert child.verification_level=='analysis_only'
        assert 'one_click_cve' not in child.audit_scope
        assert '核对对象归属' in child.audit_scope['user_instructions']
        parent=await db.get(AgentTask,'task')
        assert parent.status=='completed' and parent.audit_scope['one_click_cve']['batch_id']=='old-batch'
        schedule.assert_awaited_once()
