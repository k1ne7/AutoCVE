from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import shutil
from pathlib import Path
from time import monotonic

from app.core.config import settings
from app.services.agent.agents.base import AgentResult
from .context import CollaborationScope, current_scope
from .store import CollaborationStore, Conflict, TERMINAL

SPECIALISTS = [
    ("authorization", "授权与租户隔离", "沿入口、权限校验和对象归属检查认证、授权及跨租户数据访问，核实中间件与上游防护。"),
    ("dataflow", "输入处理与敏感数据流", "追踪外部输入至文件、查询、模板、网络请求和执行接口，核实过滤、编码及实际可达性。"),
    ("business", "业务状态与边界条件", "检查状态变更、事务、并发、资源生命周期和业务前置条件，结合权限及信任边界核查逻辑缺陷。"),
]


def safe_component(value):
    value = str(value)
    if not value or len(value) > 80 or any(c not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-" for c in value):
        raise ValueError("Invalid workspace identifier")
    return value


def file_digest(path):
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024*1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def inspected_files(entries):
    output = set()
    for entry in entries:
        if entry["kind"] != "evidence" or entry["status"] != "completed" or entry["attributes"].get("tool_name") not in {"Read","read_file","read_many_files"}:
            continue
        arguments = entry["attributes"].get("input", {})
        paths = arguments.get("file_paths") or [arguments.get("file_path")]
        for value in paths:
            if not value: continue
            value = str(value).replace("\\","/")
            if "/.auditai_workspaces/collaboration/" in value and "/repo/" in value:
                value = value.split("/repo/",1)[1]
            output.add(value)
    return output


def copy_workspace(source, task_id, agent_id):
    parent = Path(settings.MANAGED_PROJECTS_ROOT).resolve()/".auditai_workspaces"/"collaboration"/safe_component(task_id)/safe_component(agent_id)
    target = parent/"repo"
    parent.mkdir(parents=True, exist_ok=True)
    if (parent/"complete.json").is_file() and target.is_dir():
        return str(target)
    temporary = parent/"preparing"
    if temporary.exists():
        assert temporary.resolve().is_relative_to(parent.resolve())
        shutil.rmtree(temporary)
    shutil.copytree(source, temporary, ignore=shutil.ignore_patterns(
        ".git", ".auditai", ".auditai_workspaces", "node_modules", ".venv", "__pycache__"), symlinks=True)
    # Do not allow repository symlinks to point into another worker's workspace.
    for item in temporary.rglob("*"):
        if item.is_symlink() and not item.resolve().is_relative_to(temporary.resolve()):
            item.unlink()
    if target.exists():
        assert target.resolve().is_relative_to(parent.resolve())
        shutil.rmtree(target)
    temporary.rename(target)
    manifest = []
    for item in target.rglob("*"):
        if item.is_file() and not item.is_symlink():
            manifest.append((str(item.relative_to(target)), file_digest(item)))
    (parent/"complete.json").write_text(json.dumps({"source_digest": hashlib.sha256(
        json.dumps(sorted(manifest)).encode()).hexdigest(), "files": len(manifest)}), encoding="utf-8")
    return str(target)


class CollaborativeAuditRunner:
    def __init__(self, orchestrator, *, store=None, executor=None):
        self.parent = orchestrator
        self.store = store or CollaborationStore()
        self.executor = executor or self._invoke_agent
        self.run_id = None
        self.input = None
        self.workspaces = {}

    async def _invoke_agent(self, role, payload, scope):
        from app.api.v1.endpoints.agent_tasks import _initialize_tools
        from app.services.agent.tools import SandboxManager
        from app.services.llm.service import LLMService

        template = self.parent.sub_agents[role]
        workspace = await asyncio.to_thread(copy_workspace, self.input["project_root"], scope.task_id, scope.agent_id+"_"+scope.token)
        self.workspaces[scope.agent_id] = workspace
        # Copy only immutable, generated scan artifacts to the triage instance.
        # Source code and every executor's writes remain in independent workspaces.
        if role == "triage":
            scan_workspace = Path(payload.get("scan_data", {}).get("_collaboration_workspace", "")).resolve()
            allowed = Path(settings.MANAGED_PROJECTS_ROOT).resolve()/".auditai_workspaces"/"collaboration"/safe_component(scope.task_id)
            if not scan_workspace.is_relative_to(allowed):
                raise ValueError("Scan workspace is outside this audit")
            artifacts = scan_workspace/".auditai"/"scans"
            if artifacts.is_dir():
                await asyncio.to_thread(shutil.copytree, artifacts, Path(workspace)/".auditai"/"scans",
                                        dirs_exist_ok=True, symlinks=False)
        sandbox = SandboxManager()
        await sandbox.initialize()
        llm = LLMService(user_config=copy.deepcopy(template.llm_service._user_config),
                         usage_task_id=scope.task_id, usage_user_id=scope.user_id)
        try:
            tools = await _initialize_tools(workspace, llm, template.llm_service._user_config,
                sandbox_manager=sandbox, exclude_patterns=payload.get("config", {}).get("exclude_patterns"),
                target_files=payload.get("config", {}).get("target_files"), project_id=self.input["project_id"],
                event_emitter=template.event_emitter, task_id=scope.task_id, user_id=scope.user_id)
            from .tools import legacy_collaboration_tools
            readonly = {"read_file", "read_many_files", "list_files", "search_code", "extract_function", "think", "finish"}
            role_tools = {key:tool for key,tool in tools.get(role, {}).items() if key in readonly}
            role_tools.update(legacy_collaboration_tools())
            agent = type(template)(llm_service=llm, tools=role_tools, event_emitter=template.event_emitter)
            agent.config = copy.deepcopy(template.config)
            agent.config.name += " · " + payload.get("specialist_name", role)
            agent.parent_id = getattr(self.parent, "_agent_id", None)
            agent.set_cancel_callback(lambda: self.parent._cancelled or bool(
                self.parent._cancel_callback and self.parent._cancel_callback()))
            agent._task_id = scope.task_id
            payload = {**payload, "project_root": workspace,
                       "project_info": {**payload.get("project_info", {}), "root": workspace}}
            if role == "finding":
                from .tools import KnowledgeSearch, ReadInput
                await KnowledgeSearch().execute(ReadInput(query=payload.get("task_context", "")+" "+
                    json.dumps(payload.get("project_info", {}).get("languages", []), ensure_ascii=False), limit=5), None)
            if role in {"scan", "triage"}:
                # The scanner and triage implementations are deterministic pipeline
                # entrypoints on the parent. Give each invocation isolated tools.
                stage_parent = type(self.parent)(llm_service=llm, tools=tools.get("orchestrator", {}),
                    event_emitter=template.event_emitter, sub_agents={role: agent})
                stage_parent.set_cancel_callback(lambda: agent.is_cancelled)
                stage_parent._runtime_context = {"project_root": workspace, "task_id": scope.task_id}
                recon = AgentResult(success=True, data=payload["recon_data"])
                if role == "scan":
                    return await stage_parent._run_scan_pipeline(input_data=payload, recon_result=recon,
                                                                config=payload.get("config", {}))
                return await stage_parent._run_runtime_triage(input_data=payload, recon_result=recon,
                    scan_result=AgentResult(success=True, data=payload["scan_data"]), config=payload.get("config", {}))
            if role in {"finding","verification"}:
                from .review import run_source_review
                return await run_source_review(llm, role_tools, payload, scope)
            return await agent.run(payload)
        finally:
            if getattr(sandbox, '_docker_client', None) is not None:
                await asyncio.to_thread(sandbox._docker_client.close)

    async def stage(self, role, name, objective, payload, key):
        checklists = {
            "authorization": ["追踪外部入口、身份建立与授权中间件，核实实际可达条件",
                              "检查对象归属及租户边界，核实横向和纵向访问控制",
                              "检查替代入口和反证，记录未覆盖路径"],
            "dataflow": ["追踪外部可控输入至敏感操作，保留入口到汇点依据",
                         "核实校验、编码、参数化和上游防护是否有效",
                         "检查绕过条件及可利用前提，记录反证与环境限制"],
            "business": ["核实关键状态变更的前置条件、权限和不变量",
                         "检查事务、并发及资源生命周期的异常路径",
                         "检查边界输入、回滚和幂等性，记录未覆盖路径"],
        }
        row = await self.store.create_agent(self.run_id, role, name,
            {"objective": objective, "checks": checklists.get(payload.get("specialist_key"), [objective]), "scope": payload.get("specialist_key", role)}, key)
        saved = row.get("work", {}).get("result")
        if row["status"] == "completed" and saved:
            return AgentResult(**{k:v for k,v in saved.items() if k in AgentResult.__dataclass_fields__ and k != "handoff"})
        while True:
            try:
                token = await self.store.claim(self.run_id, row["id"])
                break
            except Conflict:
                control = await self.store.control_status(self.run_id, row["id"])
                if control["cancelled"] or getattr(self.parent, "is_cancelled", False):
                    raise asyncio.CancelledError("Audit cancelled while waiting for executor lease")
                await asyncio.sleep(2)
        if token is None:
            row = await self.store.get_agent(row["id"])
            saved = row.get("work", {}).get("result")
            if saved:
                return AgentResult(**{k:v for k,v in saved.items() if k in AgentResult.__dataclass_fields__ and k != "handoff"})
            return AgentResult(success=False, error="Completed stage has no cached result")
        scope = CollaborationScope(self.store, self.run_id, row["id"], token,
            self.input["config"]["user_id"], self.input["task_id"])
        marker = current_scope.set(scope)
        execution = None
        watcher = None
        try:
            await scope.boundary()
            await self.parent.emit_event("dispatch", name, metadata={"agent": role, "agent_run_id": row["id"], "collaboration_run_id": self.run_id})

            async def watch():
                while True:
                    await asyncio.sleep(5)
                    await self.store.heartbeat(self.run_id, row["id"], token)
                    control = await self.store.control_status(self.run_id, row["id"])
                    cancelled = control["cancelled"]
                    if cancelled:
                        raise asyncio.CancelledError("Operator cancelled agent")

            execution = asyncio.create_task(self.executor(role, {**payload, "task_context": objective,
                "task": objective, "specialist_name": name}, scope))
            watcher = asyncio.create_task(watch())
            done, _ = await asyncio.wait({execution, watcher}, return_when=asyncio.FIRST_COMPLETED)
            if watcher in done:
                await watcher
            result = await execution
            if not isinstance(result, AgentResult):
                raise TypeError("Agent returned an invalid result")
            data = result.data if isinstance(result.data, dict) else {}
            if role == "scan" and row["id"] in self.workspaces:
                data["_collaboration_workspace"] = self.workspaces[row["id"]]
                result.data = data
            if role == "finding" and result.success:
                gate = await self.store.finalization_gate(self.run_id, row["id"], token)
                if not gate["allowed"]:
                    result = AgentResult(success=False, data=data,
                        error="专项未完成证据化检查或存在高价值未决假设")
            findings = data.get("findings", [])
            evidence = [item for item in await self.store.recent_entries(self.run_id, ["evidence"], 200)
                        if item["agent_id"] == row["id"] and item["status"] == "completed"]
            for index, finding in enumerate(findings):
                if not isinstance(finding, dict) or role == "verification":
                    continue
                candidate = await self.store.publish(self.run_id, row["id"], token, kind="candidate",
                    title=finding.get("title") or "待复核问题", content=json.dumps(finding, ensure_ascii=False, default=str),
                    status="rejected" if finding.get("verdict") == "false_positive" else "review_required",
                    evidence_refs=finding.get("evidence_refs") or [item["id"] for item in evidence if finding.get("file_path") and
                        str(finding["file_path"]) in str(item["attributes"].get("input", {}))][:20],
                    attributes={"severity": finding.get("severity"), "assertion": "model_reported"},
                    stable_key=f"finding:{row['id']}:{index}")
                finding["collaboration_entry_id"] = candidate["id"]
            await self.store.publish(self.run_id, row["id"], token, kind="conclusion",
                title=name+"阶段结论", content=str(data.get("summary") or result.error or "阶段执行结束"),
                status="completed" if result.success else "blocked",
                evidence_refs=[item["id"] for item in evidence[:20]], attributes={"success": result.success},
                stable_key="stage-result:"+row["id"]+":"+str(row["generation"]+1))
            await self.store.agent_state(self.run_id, row["id"], token,
                "completed" if result.success else "failed", str(data.get("summary") or result.error or ""), result=result.to_dict())
            return result
        except asyncio.CancelledError:
            await self.store.agent_state(self.run_id, row["id"], token, "cancelled", "执行已取消，已发布的记录保留")
            raise
        except Exception as exc:
            await self.store.agent_state(self.run_id, row["id"], token, "failed", str(exc))
            return AgentResult(success=False, error=str(exc))
        finally:
            for task in (execution, watcher):
                if task and not task.done(): task.cancel()
            await asyncio.gather(*(task for task in (execution, watcher) if task), return_exceptions=True)
            current_scope.reset(marker)

    async def run(self, input_data):
        started = monotonic()
        self.input = input_data
        self.parent._runtime_context = {"project_root":input_data["project_root"],
            "project_info":input_data.get("project_info", {}), "config":input_data.get("config", {}),
            "task_id":input_data["task_id"]}
        workflow = self.parent._resolve_workflow_state(input_data.get("config", {}))
        concurrency = min(4, max(2, int(input_data.get("config", {}).get("collaboration_concurrency", 3))))
        run = await self.store.open_run(input_data["task_id"], {"concurrency": concurrency,
            "workflow": workflow, "execution_profile": "source_review", "project_id": input_data["project_id"], "source": input_data.get("project_info", {}).get("name")})
        self.run_id = run["id"]
        tasks = []
        results = []
        try:
            await self.store.publish(self.run_id, None, None, kind="goal", title="项目安全审计",
                content=str(input_data.get("config", {}).get("user_instructions") or input_data.get("project_info", {}).get("name", "")),
                stable_key="audit-goal", relation=(self.run_id, "derived"))
            recon = await self.stage("recon", "项目画像", "识别技术栈、入口、信任边界及优先审计路径，明确未知范围。", input_data, "stage:recon")
            results.append(recon)
            if not recon.success:
                raise RuntimeError(recon.error or "Project profiling failed")
            recon_data = recon.data if isinstance(recon.data, dict) else {}
            base = {**input_data, "previous_results": {"recon": recon.to_dict()}, "recon_data": recon_data}
            semaphore = asyncio.Semaphore(concurrency)

            async def specialist(key, title, objective):
                async with semaphore:
                    try:
                        return await self.stage("finding", title, objective+
                            " 使用共享黑板持续保存候选和反证。未确认问题保持候选，不要求必须发现漏洞。",
                            {**base, "specialist_key": key, "config": {**base.get("config", {}),
                                "user_instructions": str(base.get("config", {}).get("user_instructions") or "")+"\n专项范围："+objective}},
                            "specialist:"+key)
                    except asyncio.CancelledError:
                        return AgentResult(success=False, error="专项执行已取消")

            async def scans():
                if not workflow["effective_agents"]["scan"]:
                    return AgentResult(success=True, data={"findings": [], "skipped": True})
                async with semaphore:
                    scan = await self.stage("scan", "静态扫描", "执行已配置扫描器，记录不可用工具和未覆盖语言。", base, "stage:scan")
                results.append(scan)
                if not scan.success or not workflow["effective_agents"]["triage"]:
                    return scan
                async with semaphore:
                    return await self.stage("triage", "扫描结果复核", "检查扫描候选的代码证据并明确保留或排除理由。",
                        {**base, "scan_data": scan.data or {}}, "stage:triage")

            if workflow["effective_agents"]["finding"]:
                tasks.extend(asyncio.create_task(specialist(*item)) for item in SPECIALISTS)
            tasks.append(asyncio.create_task(scans()))
            phase_results = await asyncio.gather(*tasks, return_exceptions=True)
            for result in phase_results:
                results.append(result if isinstance(result, AgentResult) else AgentResult(success=False, error=type(result).__name__))
            findings = self.parent._merge_findings([result.data.get("findings", [])
                for result in results if isinstance(result.data, dict)])
            verification = None
            if findings and workflow["effective_agents"]["verification"]:
                verification = await self.stage("verification", "独立复核与验证",
                    "独立复核候选的源代码、防护条件与证据关系，记录支持或反对依据。"
                    "使用只读代码工具和共享黑板，区分代码判断与实际运行验证，未经运行验证保持候选。",
                    {**base, "previous_results": {"findings": findings}}, "stage:verification")
                results.append(verification)
            final = self.parent._finalize_findings(findings, verification)
            board = await self.store.snapshot(self.run_id)
            for finding in final:
                finding["model_verdict"] = finding.get("verdict") or finding.get("report_status")
                if finding.get("verdict") != "false_positive":
                    finding["verdict"] = finding["report_status"] = "candidate"
                    finding["is_verified"] = False
            blockers = [entry["id"] for entry in board["entries"] if entry["kind"] in {"hypothesis", "candidate"}
                and entry["status"] in {"open", "running", "blocked"} and entry["attributes"].get("priority") == "high"]
            errors = [result.error for result in results if not result.success]
            if not workflow["effective_agents"]["finding"] and not workflow["effective_agents"]["scan"]:
                errors.append("未启用任何审计分析分支")
            status = "needs_review" if blockers or errors else "completed"
            summary = {"mode": "collaborative", "candidate_count": len(final), "verified_count": sum(bool(item.get("is_verified")) for item in final),
                       "unresolved_high_priority": blockers, "blocked_stages": errors,
                       "coverage_basis": "planned specialist work items, not percentage of repository proven safe"}
            finished = await self.store.finish(self.run_id, status, json.dumps(summary, ensure_ascii=False))
            if finished == "cancelled":
                raise asyncio.CancelledError("Operator cancelled during finalization")
            return AgentResult(success=not errors and not blockers,
                error="审计存在未完成检查或重要候选，详见协作工作台" if errors or blockers else None,
                data={"findings": final, "summary": summary, "collaboration_run_id": self.run_id,
                      "analyzed_files": len(inspected_files(board["entries"])),
                      "verification_candidates": findings},
                tokens_used=sum(result.tokens_used or 0 for result in results),
                duration_ms=int((monotonic()-started)*1000))
        except asyncio.CancelledError:
            await self.store.finish(self.run_id, "cancelled", "操作者取消，已发布证据保留")
            raise
        except Exception as exc:
            if await self.store.finish(self.run_id, "needs_review", str(exc)) == "cancelled":
                raise asyncio.CancelledError("Operator cancelled during error handling")
            return AgentResult(success=False, error=str(exc), data={"findings": [], "collaboration_run_id": self.run_id})
        finally:
            for task in tasks:
                if not task.done(): task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
