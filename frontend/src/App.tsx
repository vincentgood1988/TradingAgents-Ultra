import { BrowserRouter, Navigate, Routes, Route, useLocation } from 'react-router-dom'
import { Suspense, lazy, useEffect } from 'react'
import { SpeedInsights } from '@vercel/speed-insights/react'
import Layout from './components/Layout'
import Login from './pages/Login'
import Dashboard from './pages/Dashboard'
import FeatureGate from './components/FeatureGate'
import AdminEntry from './pages/admin/AdminEntry'
import AdminLogin from './pages/admin/Login'
import AdminProfile from './pages/admin/Profile'
import { ADMIN_PAGE_SLUGS, type AdminPageSlug } from './services/adminPages'
import { adminPath } from './services/adminApi'
import { FUSION_PREF_KEYS } from './services/fusionPrefs'
import { USER_ROUTE_PATHS, type UserRoutePath } from './services/userRoutes'
import { useAuthStore } from './stores/authStore'

// 首屏核心走静态 import：登录页、主框架（Layout）、默认落地页（Dashboard）。
// 其余页面按路由懒加载：每页一个 chunk，首次进入该路由才下载；同域页面的公共依赖由打包器自动并到共享块。
// 运营端的登录与个人中心两页额外留在静态：它们是既有用例同步渲染的锚点，且都是运营端入口形状的页面。

// 用户端常驻页
const Analysis = lazy(() => import('./pages/Analysis'))
const Reports = lazy(() => import('./pages/Reports'))
const Portfolio = lazy(() => import('./pages/Portfolio'))
const Settings = lazy(() => import('./pages/Settings'))
const Feedback = lazy(() => import('./pages/Feedback'))

// 用户端融合模块
const Picker = lazy(() => import('./pages/fusion/Picker'))
const Longhubang = lazy(() => import('./pages/fusion/Longhubang'))
const Macro = lazy(() => import('./pages/fusion/Macro'))
const NewsFlow = lazy(() => import('./pages/fusion/NewsFlow'))
const Sector = lazy(() => import('./pages/fusion/Sector'))
const Monitor = lazy(() => import('./pages/fusion/Monitor'))
const PortfolioJobs = lazy(() => import('./pages/fusion/Portfolio'))
const Trading = lazy(() => import('./pages/fusion/Trading'))
const Review = lazy(() => import('./pages/fusion/Review'))
const Backtest = lazy(() => import('./pages/fusion/Backtest'))
const Invite = lazy(() => import('./pages/fusion/Invite'))
const Wallet = lazy(() => import('./pages/fusion/Wallet'))
const Realname = lazy(() => import('./pages/fusion/Realname'))
const Subscription = lazy(() => import('./pages/fusion/Subscription'))

// 运营端页面
const AdminOnboarding = lazy(() => import('./pages/admin/Onboarding'))
const AdminDashboard = lazy(() => import('./pages/admin/Dashboard'))
const AdminFeedback = lazy(() => import('./pages/admin/Feedback'))
const AdminOperators = lazy(() => import('./pages/admin/Operators'))
const AdminUsers = lazy(() => import('./pages/admin/Users'))
const AdminPlans = lazy(() => import('./pages/admin/Plans'))
const AdminSubscriptions = lazy(() => import('./pages/admin/Subscriptions'))
const AdminOrders = lazy(() => import('./pages/admin/Orders'))
const AdminCommissionRules = lazy(() => import('./pages/admin/CommissionRules'))
const AdminCommissionRecords = lazy(() => import('./pages/admin/CommissionRecords'))
const AdminWithdrawals = lazy(() => import('./pages/admin/Withdrawals'))
const AdminInvites = lazy(() => import('./pages/admin/Invites'))
const AdminRealname = lazy(() => import('./pages/admin/Realname'))
const AdminSysConfig = lazy(() => import('./pages/admin/SysConfig'))
const AdminPlatformTasks = lazy(() => import('./pages/admin/PlatformTasks'))
const AdminOpsStatus = lazy(() => import('./pages/admin/OpsStatus'))
const AdminLogsAudit = lazy(() => import('./pages/admin/LogsAudit'))
const AdminMaintenance = lazy(() => import('./pages/admin/Maintenance'))

function RequireAuth({ children }: { children: JSX.Element }) {
  const { user, hydrated, hydrate } = useAuthStore()
  const location = useLocation()

  useEffect(() => {
    if (!hydrated) void hydrate()
  }, [hydrated, hydrate])

  if (!hydrated) {
    return <div className="min-h-screen flex items-center justify-center muted">加载中...</div>
  }

  if (!user) {
    // 落到根路径的旧链接（含外部转发的邀请链接）要保留 query，否则 ?invite=xxx 会被扔掉。
    return <Navigate to={`/login${location.search}`} replace />
  }

  return children
}

/** 懒加载页面的兜底：不白屏，样式与 RequireAuth 的加载态一致；首屏核心不走这里。 */
function PageLoading() {
  return <div className="min-h-screen flex items-center justify-center muted">加载中...</div>
}

/** 用户端页面元素表：键集必须与路由清单一致，清单加了路径却漏了元素，类型检查会直接报红。 */
const USER_ELEMENTS: Record<UserRoutePath, JSX.Element> = {
  '/': <Dashboard />,
  '/analysis': <Analysis />,
  '/reports': <Reports />,
  '/portfolio': <Portfolio />,
  '/settings': <Settings />,
  '/picker': (
    <FeatureGate switchKey={FUSION_PREF_KEYS.picker}>
      <Picker />
    </FeatureGate>
  ),
  '/longhubang': (
    <FeatureGate switchKey={FUSION_PREF_KEYS.longhubang}>
      <Longhubang />
    </FeatureGate>
  ),
  '/macro': (
    <FeatureGate switchKey={FUSION_PREF_KEYS.macro}>
      <Macro />
    </FeatureGate>
  ),
  '/news-flow': (
    <FeatureGate switchKey={FUSION_PREF_KEYS.newsflow}>
      <NewsFlow />
    </FeatureGate>
  ),
  '/sector': (
    <FeatureGate switchKey={FUSION_PREF_KEYS.sector}>
      <Sector />
    </FeatureGate>
  ),
  '/monitor': (
    <FeatureGate switchKey={FUSION_PREF_KEYS.monitor}>
      <Monitor />
    </FeatureGate>
  ),
  // 实盘交易页自己区分开关两层：运营端关闭时仍整页拦，用户自己关闭时只禁用下单区并给出打开入口。
  // 因此这里不再套 FeatureGate，否则用户关掉开关后进不了页面，也就打不开页内的「闸门」弹窗。
  '/trading': <Trading />,
  // review / backtest / portfolio-jobs 属持仓记录与策略验证的常驻页，不受功能开关控制：
  // 开关组只覆盖可选的分析插件，关掉它们仍可正常使用系统其余部分。feedback 同理，不属可选插件。
  '/portfolio-jobs': <PortfolioJobs />,
  '/review': <Review />,
  '/backtest': <Backtest />,
  '/feedback': <Feedback />,
  // 订阅到期后仍可用的四页：禁用清单里没有它们，闸门不拦。
  '/invite': <Invite />,
  '/wallet': <Wallet />,
  '/wallet/realname': <Realname />,
  '/subscription': <Subscription />,
}

/** 运营端入口前缀取运营参数（构建期变量优先，其次按地址栏反推），不写死。 */
const ADMIN_BASE = `/${adminPath()}`

/** 后缀 → 页面：键集必须与页面清单一致，清单加了页面却漏了元素，类型检查会直接报红。 */
const ADMIN_ELEMENTS: Record<AdminPageSlug, JSX.Element> = {
  login: <AdminLogin />,
  onboarding: <AdminOnboarding />,
  dashboard: <AdminDashboard />,
  feedback: <AdminFeedback />,
  profile: <AdminProfile />,
  users: <AdminUsers />,
  operators: <AdminOperators />,
  plans: <AdminPlans />,
  subscriptions: <AdminSubscriptions />,
  orders: <AdminOrders />,
  'commission-rules': <AdminCommissionRules />,
  'commission-records': <AdminCommissionRecords />,
  withdrawals: <AdminWithdrawals />,
  invites: <AdminInvites />,
  realname: <AdminRealname />,
  config: <AdminSysConfig />,
  tasks: <AdminPlatformTasks />,
  ops: <AdminOpsStatus />,
  logs: <AdminLogsAudit />,
  maintenance: <AdminMaintenance />,
}

/** 运营端路由表由页面清单生成：加页面只改清单与元素表，路由与前缀反推同时跟上。 */
const ADMIN_PAGES: Array<{ path: string; element: JSX.Element }> = ADMIN_PAGE_SLUGS.map((path) => ({
  path,
  // 每个运营端页面各自一个 chunk，兜底边界就落在这一条路由上，别的页面不受牵连。
  element: (
    <Suspense fallback={<PageLoading />}>
      {ADMIN_ELEMENTS[path]}
    </Suspense>
  ),
}))

function App() {
  return (
    <BrowserRouter>
      <Routes>
        <Route path="/login" element={<Login />} />
        {/* 入口路由须排在 ADMIN_PAGES 之前：/admin 与 /admin/login 是两条路径，先命中入口才不会落进用户端壳子。 */}
        <Route path={ADMIN_BASE} element={<AdminEntry basePath={ADMIN_BASE} />} />
        {ADMIN_PAGES.map((page) => (
          <Route key={page.path} path={`${ADMIN_BASE}/${page.path}`} element={page.element} />
        ))}
        <Route
          path="*"
          element={
            <RequireAuth>
              <Layout>
                {/* 鉴权守卫在 Suspense 外层：未登录先被守卫拦下，不会先挂加载态再跳登录 */}
                <Suspense fallback={<PageLoading />}>
                  <Routes>
                    {USER_ROUTE_PATHS.map((path) => (
                      <Route key={path} path={path} element={USER_ELEMENTS[path]} />
                    ))}
                  </Routes>
                </Suspense>
              </Layout>
            </RequireAuth>
          }
        />
      </Routes>
      <SpeedInsights />
    </BrowserRouter>
  )
}

export default App