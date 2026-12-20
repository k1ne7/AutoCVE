"""Read-only projections of existing audit records; never fabricate shared state."""
from __future__ import annotations
import hashlib,json
from datetime import datetime
from sqlalchemy import select,func
from app.models.audit_session import AuditSession,AuditToolCall
from app.models.agent_task import AgentFinding,AgentEvent
from .store import redact

def date(value):return value.isoformat() if isinstance(value,datetime) else value

async def detail(db,task,identifier):
    kind,_,key=identifier.partition(':')
    if kind=='tool':
        row=await db.scalar(select(AuditToolCall).join(AuditSession,AuditSession.id==AuditToolCall.session_id)
            .where(AuditToolCall.id==key,AuditSession.task_id==task.id))
        if row:
            return entry(task,'tool:'+row.id,'evidence',row.tool_name+' · '+row.status,
                json.dumps({'input':row.input_payload,'output':row.output_payload,'error':row.error_message},ensure_ascii=False,default=str),
                row.status,row.started_at,'session:'+row.session_id,
                {'session_id':row.session_id,'tool_call_id':row.id,'origin':'persisted_tool_call'})
    if kind=='finding':
        row=await db.scalar(select(AgentFinding).where(AgentFinding.id==key,AgentFinding.task_id==task.id))
        if row:return entry(task,identifier,'candidate',row.title,row.description or '',
                            'review_required',row.created_at,attributes={'file_path':row.file_path,'origin':'persisted_finding'})
    if kind=='event':
        row=await db.scalar(select(AgentEvent).where(AgentEvent.id==key,AgentEvent.task_id==task.id))
        if row:return entry(task,identifier,'progress',str(row.event_type),str(row.message or ''),'recorded',row.created_at,
                            attributes={'origin':'persisted_event'})
    return None

def entry(task,identifier,kind,title,content,status,created_at,agent_id=None,attributes=None):
    return {'id':identifier,'run_id':'legacy:'+task.id,'agent_id':agent_id,'kind':kind,'title':redact(title),
        'content':redact(content)[:30000],'status':status,'version':1,'evidence_refs':[],
        'attributes':attributes or {},'created_at':date(created_at),'updated_at':date(created_at)}

async def snapshot(db,task):
    root='legacy:'+task.id
    agents=[];entries=[];relations=[]
    def edge(source,target,kind):
        relations.append({'id':source+'>'+target,'source_id':source,'target_id':target,'kind':kind})
    sessions=(await db.execute(select(AuditSession.id,AuditSession.state,AuditSession.created_at,AuditSession.updated_at,
        AuditSession.recon_payload['metadata']['agent_type'].as_string().label('role'))
        .where(AuditSession.task_id==task.id).order_by(AuditSession.created_at).limit(50))).all()
    ids={row.id for row in sessions}
    for row in sessions:
        identifier='session:'+row.id
        agents.append({'id':identifier,'name':row.role or '历史审查会话','role':row.role or 'legacy',
            'status':row.state,'session_id':row.id,'heartbeat_at':date(row.updated_at),
            'summary':'来自已有会话记录','generation':0,'work':{'objective':'历史执行记录'}})
        edge(root,identifier,'derived')
    calls=(await db.execute(select(AuditToolCall.id,AuditToolCall.session_id,AuditToolCall.tool_name,
        AuditToolCall.status,AuditToolCall.started_at).join(AuditSession,AuditSession.id==AuditToolCall.session_id)
        .where(AuditSession.task_id==task.id).order_by(AuditToolCall.started_at.desc(),AuditToolCall.id).limit(250))).all()
    for row in reversed(calls):
        identifier='tool:'+row.id;owner='session:'+row.session_id if row.session_id in ids else None
        entries.append(entry(task,identifier,'evidence',row.tool_name+' · '+row.status,
            '已持久化的工具调用，点击查看输入与输出。',row.status,row.started_at,owner,
            {'session_id':row.session_id,'origin':'persisted_tool_call'}))
        edge(owner or root,identifier,'produced')
    findings=(await db.execute(select(AgentFinding.id,AgentFinding.title,func.substr(AgentFinding.description,1,700),
        AgentFinding.created_at).where(AgentFinding.task_id==task.id).order_by(AgentFinding.created_at.desc()).limit(100))).all()
    for identifier,title,content,created in findings:
        key='finding:'+identifier
        entries.append(entry(task,key,'candidate',title,content or '', 'review_required',created,
            attributes={'origin':'persisted_finding'}));edge(root,key,'produced')
    events=(await db.execute(select(AgentEvent.id,AgentEvent.event_type,AgentEvent.message,AgentEvent.created_at)
        .where(AgentEvent.task_id==task.id).order_by(AgentEvent.created_at.desc()).limit(50))).all()
    for identifier,kind,message,created in reversed(events):
        key='event:'+identifier
        entries.append(entry(task,key,'progress',str(kind),str(message or '')[:700],'recorded',created,
            attributes={'origin':'persisted_event'}));edge(root,key,'produced')
    revision=int(hashlib.sha256(json.dumps([task.status,agents,entries],default=str,sort_keys=True).encode()).hexdigest()[:12],16)
    return {'enabled':True,'legacy':True,'pending':False,
        'notice':'旧执行记录视图：最多显示最近 250 次工具调用、100 条发现及 50 条事件；完整内容见原日志。发送要求会创建关联的只读协作审查，保留原任务。',
        'run':{'id':root,'task_id':task.id,'status':task.status,'revision':revision,'settings_snapshot':{'mode':'legacy_projection'}},
        'agents':agents,'entries':entries,'relations':relations,'commands':[]}
