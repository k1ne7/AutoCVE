import { lazy, Suspense, type ReactNode } from 'react';

import Account from '@/pages/Account';
import AdminDashboard from '@/pages/AdminDashboard';
import AgentAudit from '@/pages/AgentAudit';
const CollaborationPage = lazy(() => import('@/pages/Collaboration'));
const KnowledgeCases = lazy(() => import('@/pages/KnowledgeCases'));
import AuditSession from '@/pages/AuditSession';
import AuditTasks from '@/pages/AuditTasks';
import CheckmarxScan from '@/pages/CheckmarxScan';
import Dashboard from '@/pages/Dashboard';
import HomeCover from '@/pages/HomeCover';
import OneClickCVE from '@/pages/OneClickCVE';
import ProjectDetail from '@/pages/ProjectDetail';
import Projects from '@/pages/Projects';
import ReportTemplatesPage from '@/pages/ReportTemplatesPage';
import SkillsManager from '@/pages/SkillsManager';
import TaskDetail from '@/pages/TaskDetail';
import TokenUsage from '@/pages/TokenUsage';
import VulnerabilityManagement from '@/pages/VulnerabilityManagement';

export interface RouteConfig {
  name: string;
  labelKey: string;
  path: string;
  element: ReactNode;
  visible?: boolean;
}

// const enableCheckmarxScan = import.meta.env.VITE_ENABLE_CHECKMARX_SCAN === 'true';
const enableCheckmarxScan = false;
const routes: RouteConfig[] = [
  { name: '协作审计工作台', labelKey: 'routes.collaboration', path: '/agent-audit/:taskId/collaboration', element: <Suspense fallback={<div className="p-6">加载协作工作台…</div>}><CollaborationPage /></Suspense>, visible: false },
  { name: '漏洞案例库', labelKey: 'routes.knowledgeCases', path: '/knowledge-cases', element: <Suspense fallback={<div className="p-6">加载案例库…</div>}><KnowledgeCases /></Suspense>, visible: true },
  { name: '首页', labelKey: "routes.home", path: '/', element: <HomeCover />, visible: true },
  { name: 'Agent审计详情', labelKey: "routes.agentAuditDetail", path: '/agent-audit/:taskId', element: <AgentAudit />, visible: false },
  { name: '审计会话', labelKey: "routes.auditSession", path: '/audit-sessions/:sessionId', element: <AuditSession />, visible: false },
  { name: '仪表盘', labelKey: "routes.dashboard", path: '/dashboard', element: <Dashboard />, visible: true },
  { name: '项目管理', labelKey: "routes.projects", path: '/projects', element: <Projects />, visible: true },
  { name: '一键CVE', labelKey: "routes.oneClickCve", path: '/one-click-cve', element: <OneClickCVE />, visible: true },
  { name: '项目详情', labelKey: "routes.projectDetail", path: '/projects/:id', element: <ProjectDetail />, visible: false },
  { name: '审计任务', labelKey: "routes.auditTasks", path: '/audit-tasks', element: <AuditTasks />, visible: true },
  { name: '用量统计', labelKey: "routes.tokenUsage", path: '/token-usage', element: <TokenUsage />, visible: true },
  { name: '任务详情', labelKey: "routes.taskDetail", path: '/tasks/:id', element: <TaskDetail />, visible: false },
  { name: 'Skills管理', labelKey: "routes.skills", path: '/skills', element: <SkillsManager />, visible: true },
  { name: '报告模板', labelKey: "routes.reportTemplates", path: '/report-templates', element: <ReportTemplatesPage />, visible: false },
  { name: '漏洞管理', labelKey: "routes.vulnerabilities", path: '/vulnerabilities', element: <VulnerabilityManagement />, visible: true },
  ...(enableCheckmarxScan
    ? [{ name: 'Checkmarx扫描', labelKey: "routes.checkmarxScan", path: '/checkmarx-scan', element: <CheckmarxScan />, visible: true }]
    : []),
  { name: '系统设置', labelKey: "routes.settings", path: '/admin', element: <AdminDashboard />, visible: true },
  { name: '账号管理', labelKey: "routes.account", path: '/account', element: <Account />, visible: false },
];

export default routes;
