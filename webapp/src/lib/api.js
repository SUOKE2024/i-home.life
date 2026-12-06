/**
 * 索克家居 WebApp API 客户端 — PASETO 封装（项目约定：PASETO 而非 JWT）
 *
 * 与后端 app/api/* 对齐；token 存 localStorage key 'paseto_token'（跨端共享登录态）。
 * 同源请求，dev 由 Vite proxy /api → localhost:8000。
 */

const TOKEN_KEY = 'paseto_token'
// 认证改造 v4.public：refresh 令牌本地键（跨端共享登录态）
const REFRESH_KEY = 'paseto_refresh_token'

let onUnauthorizedCb = null
// 单飞刷新：并发 401 共享同一次 /api/auth/refresh，避免 SPA 多组件重复轮换触发族撤销
let _refreshPromise = null

export function setOnUnauthorized(cb) {
  onUnauthorizedCb = cb
}

export function getToken() {
  return localStorage.getItem(TOKEN_KEY) || ''
}

export function setToken(token) {
  localStorage.setItem(TOKEN_KEY, token)
}

export function getRefreshToken() {
  return localStorage.getItem(REFRESH_KEY) || ''
}

/** 登录响应统一持久化 access + refresh 令牌。 */
export function setTokens(accessToken, refreshToken) {
  if (accessToken) localStorage.setItem(TOKEN_KEY, accessToken)
  if (refreshToken) localStorage.setItem(REFRESH_KEY, refreshToken)
}

export function clearToken() {
  localStorage.removeItem(TOKEN_KEY)
  localStorage.removeItem(REFRESH_KEY)
  localStorage.removeItem('user_info')
}

/**
 * 刷新令牌（单飞）。成功返回 true 并更新本地令牌；失败返回 false。
 * 并发调用共享同一次请求，避免多组件同时 401 触发多次轮换（旧 RT 二次使用会被判重放）。
 */
export function refreshTokens() {
  if (_refreshPromise) return _refreshPromise
  const rt = getRefreshToken()
  if (!rt) return Promise.resolve(false)
  _refreshPromise = (async () => {
    try {
      const res = await fetch(buildUrl('/api/auth/refresh'), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ refresh_token: rt }),
      })
      if (!res.ok) return false
      const data = await res.json().catch(() => undefined)
      if (data && data.access_token) {
        setTokens(data.access_token, data.refresh_token)
        return true
      }
      return false
    } catch {
      return false
    } finally {
      _refreshPromise = null
    }
  })()
  return _refreshPromise
}

function buildUrl(path) {
  if (path.startsWith('http')) return path
  return path.startsWith('/') ? path : `/${path}`
}

/**
 * 从错误响应体提取可读文案。
 * FastAPI 422 的 detail 为数组（[{loc, msg, type}]），须拍平为字符串，
 * 否则 toast 直接渲染对象会报错——错误信息必须能透出给用户，不得静默。
 */
function extractErrorMessage(errorBody, status) {
  const detail = errorBody && (errorBody.detail || errorBody.message)
  if (Array.isArray(detail)) {
    const parts = detail
      .map((d) => {
        if (typeof d === 'string') return d
        // 兼容两代 422 详情：旧 FastAPI {loc, msg, type} / 新统一信封 {field, type, message}
        const loc = Array.isArray(d?.loc)
          ? d.loc.filter((p) => p !== 'body').join('.')
          : (typeof d?.field === 'string' ? d.field : '')
        return [loc, d?.msg || d?.message || d?.type || ''].filter(Boolean).join(': ')
      })
      .filter(Boolean)
    return parts.length ? parts.join('；') : `HTTP ${status}`
  }
  if (detail && typeof detail === 'object') return JSON.stringify(detail)
  return detail || `HTTP ${status}`
}

/** 原始请求（不改写 401，交由 request 统一处理刷新/登出）。 */
async function doFetch(path, options = {}) {
  const token = getToken()
  const headers = { 'Content-Type': 'application/json', ...(options.headers || {}) }
  if (token) headers['Authorization'] = `Bearer ${token}`
  const { retried: _retried, headers: _headers, ...rest } = options
  const res = await fetch(buildUrl(path), { ...rest, headers })
  if (res.ok) {
    const data = await res.json().catch(() => undefined)
    return { status: res.status, result: { isSuccess: true, status: res.status, data } }
  }
  const errorBody = await res.json().catch(() => undefined)
  return {
    status: res.status,
    result: { isSuccess: false, status: res.status, error: extractErrorMessage(errorBody, res.status) },
  }
}

/**
 * 统一请求。返回 { isSuccess, status, data, error }。
 * 401 → 先单飞 /api/auth/refresh 并重放原请求；仍失败则清 token + 触发未授权回调（跳登录）。
 */
export async function request(path, options = {}) {
  let outcome
  try {
    outcome = await doFetch(path, options)
  } catch (err) {
    return { isSuccess: false, status: 0, error: err instanceof Error ? err.message : String(err) }
  }
  if (outcome.status === 401 && !options.retried && !path.startsWith('/api/auth/refresh')) {
    const refreshed = await refreshTokens()
    if (refreshed) return request(path, { ...options, retried: true })
  }
  if (outcome.status === 401) {
    clearToken()
    if (onUnauthorizedCb) onUnauthorizedCb()
    return { isSuccess: false, status: 401, error: '认证过期，请重新登录' }
  }
  return outcome.result
}

// ──────────────────────────────────────────────────────────────
// 认证
// ──────────────────────────────────────────────────────────────

export async function login(phone, password) {
  const r = await request('/api/auth/login', {
    method: 'POST',
    body: JSON.stringify({ phone, password }),
  })
  if (r.isSuccess && r.data && r.data.access_token) {
    setTokens(r.data.access_token, r.data.refresh_token)
    localStorage.setItem('user_info', JSON.stringify(r.data.user || {}))
  }
  return r
}

export async function register(phone, name, password, role = 'homeowner') {
  const r = await request('/api/auth/register', {
    method: 'POST',
    body: JSON.stringify({ phone, name, password, role }),
  })
  if (r.isSuccess && r.data && r.data.access_token) {
    setTokens(r.data.access_token, r.data.refresh_token)
    localStorage.setItem('user_info', JSON.stringify(r.data.user || {}))
  }
  return r
}

export async function me() {
  return request('/api/auth/me')
}

export async function logout() {
  const rt = getRefreshToken()
  // 携带 refresh_token 让后端撤销整个令牌族（缺省时仅按 access jti 撤销）
  const r = await request('/api/auth/logout', {
    method: 'POST',
    body: JSON.stringify(rt ? { refresh_token: rt } : {}),
  })
  clearToken()
  return r
}

// ──────────────────────────────────────────────────────────────
// 运营商一键登录（阿里云号码认证 H5）
// ──────────────────────────────────────────────────────────────

/** 获取 H5 一键登录鉴权 Token（后端调用 GetAuthToken，返回 accessToken/jwtToken） */
export async function getOneClickAuthToken() {
  return request('/api/auth/oneclick/h5/auth-token', { method: 'POST' })
}

/** H5 一键登录：用 JS SDK 返回的 spToken 换取 PASETO Token */
export async function oneClickH5Login(spToken) {
  const r = await request('/api/auth/oneclick/h5/login', {
    method: 'POST',
    body: JSON.stringify({ sp_token: spToken }),
  })
  if (r.isSuccess && r.data && r.data.access_token) {
    setTokens(r.data.access_token, r.data.refresh_token)
    localStorage.setItem('user_info', JSON.stringify(r.data.user || {}))
  }
  return r
}

// ──────────────────────────────────────────────────────────────
// 演示账号（对齐 scripts/seed.py 体验账户 / 123456）
// ──────────────────────────────────────────────────────────────

export const DEMO_ACCOUNTS = [
  { phone: '13800138000', label: '业主 · 张先生', hint: '完整演示项目（推荐）', role: 'homeowner', landing: '/' },
  { phone: '13900139000', label: '设计师 · 李设计师', hint: 'AI 设计工作台', role: 'designer', landing: '/console/' },
  { phone: '13700137000', label: '供应链 · 供应商', hint: '采购与供应', role: 'supplier', landing: '/console/procurement' },
  { phone: '13600136000', label: '监理', hint: '质检验收', role: 'contractor', landing: '/console/quality' },
  { phone: '13500135000', label: '管理员', hint: '平台全功能', role: 'admin', landing: '/' },
]

/** 一键演示登录：用指定演示账号直接换取 PASETO Token */
export async function demoLogin(phone = DEMO_ACCOUNTS[0].phone) {
  return login(phone, '123456')
}

// ──────────────────────────────────────────────────────────────
// 微信开放平台「网站应用」扫码登录
// ──────────────────────────────────────────────────────────────

/** 本标签页发起扫码时记录的 state；回调页只接受与之相同的 state。 */
export const WECHAT_OAUTH_STATE_KEY = 'wechat_oauth_state'

/** 获取微信扫码授权链接（后端签发防 CSRF state，前端整页跳转） */
export async function wechatAuthorizeUrl() {
  return request('/api/auth/wechat/authorize-url')
}

/** 微信回调登录：code/state 换 PASETO Token */
export async function wechatLogin(code, state) {
  const r = await request('/api/auth/wechat/login', {
    method: 'POST',
    body: JSON.stringify({ code, state }),
  })
  if (r.isSuccess && r.data && r.data.access_token) {
    setTokens(r.data.access_token, r.data.refresh_token)
    localStorage.setItem('user_info', JSON.stringify(r.data.user || {}))
  }
  return r
}

// ──────────────────────────────────────────────────────────────
// 聚合看板
// ──────────────────────────────────────────────────────────────

export async function getDashboardOverview() {
  return request('/api/dashboard/overview')
}

// ──────────────────────────────────────────────────────────────
// 项目
// ──────────────────────────────────────────────────────────────

export async function listProjects() {
  return request('/api/projects')
}

export async function getProject(projectId) {
  return request(`/api/projects/${encodeURIComponent(projectId)}`)
}

// 项目全链路 7 阶段进度（立项→设计→预算→采购→施工→质检→结算）
export async function getProjectTimeline(projectId) {
  return request(`/api/projects/${encodeURIComponent(projectId)}/timeline`)
}

// 家的生命线：空间 / 预警 / 里程碑（健康分由预警严重度在前端估算）
export async function getFloorplans(projectId) {
  return request(`/api/floorplans/project/${projectId}`)
}
export async function getFloorplan(planId) {
  return request(`/api/floorplans/${planId}`)
}
export async function getProgressAlerts(projectId) {
  return request(`/api/construction/progress-alerts/${projectId}`)
}
export async function getMilestones(projectId) {
  return request(`/api/construction/milestones/${projectId}`)
}
// 首页 Feed：A2UI 8 类主动卡片（按项目现有数据组合，诚实标注）
export async function getFeedCards(projectId) {
  return request(`/api/feed/${projectId}`)
}

export async function createProject(data) {
  return request('/api/projects', { method: 'POST', body: JSON.stringify(data) })
}

export async function updateProject(projectId, data) {
  return request(`/api/projects/${encodeURIComponent(projectId)}`, {
    method: 'PATCH',
    body: JSON.stringify(data),
  })
}

export async function deleteProject(projectId) {
  return request(`/api/projects/${encodeURIComponent(projectId)}`, { method: 'DELETE' })
}

// ──────────────────────────────────────────────────────────────
// 预算
// ──────────────────────────────────────────────────────────────

export async function getBudgetByProject(projectId) {
  return request(`/api/budgets/project/${encodeURIComponent(projectId)}`)
}

// ──────────────────────────────────────────────────────────────
// 施工
// ──────────────────────────────────────────────────────────────

export async function getConstructionTasks(projectId) {
  return request(`/api/construction/tasks/${encodeURIComponent(projectId)}`)
}

export async function createConstructionTask(projectId, data) {
  return request(`/api/construction/tasks/${encodeURIComponent(projectId)}`, {
    method: 'POST',
    body: JSON.stringify(data),
  })
}

export async function getQualityIssues(projectId) {
  return request(`/api/construction/quality-issues/${encodeURIComponent(projectId)}`)
}

export async function getQualityChecklist(phase) {
  return request(`/api/construction/quality-checklist/${encodeURIComponent(phase)}`)
}

// QA Inspector Agent：生成验收报告（可选 include_chart → chart_b64 诊断图表 + chart_analysis 视觉解读）
export async function generateAcceptanceReport(payload) {
  return request('/api/agents/qa-inspector/acceptance-report', {
    method: 'POST',
    body: JSON.stringify(payload),
  })
}

// ──────────────────────────────────────────────────────────────
// 采购
// ──────────────────────────────────────────────────────────────

export async function getProcurementOrders(projectId) {
  return request(`/api/procurement/orders/${encodeURIComponent(projectId)}`)
}

export async function createProcurementOrder(projectId, data) {
  return request(`/api/procurement/orders/${encodeURIComponent(projectId)}`, {
    method: 'POST',
    body: JSON.stringify(data),
  })
}

// ──────────────────────────────────────────────────────────────
// 结算
// ──────────────────────────────────────────────────────────────

export async function getSettlementByProject(projectId) {
  return request(`/api/settlements/project/${encodeURIComponent(projectId)}`)
}

// ──────────────────────────────────────────────────────────────
// 智能家居（app/api/smart_home.py：方案按房间组织）
// ──────────────────────────────────────────────────────────────

/** 按项目列出智能家居方案（GET /api/smart-home/schemes/project/{project_id}） */
export async function getSmartHomeSchemes(projectId) {
  return request(`/api/smart-home/schemes/project/${encodeURIComponent(projectId)}`)
}

/**
 * 新建智能家居方案（POST /api/smart-home/schemes）。
 * 请求体对齐 SmartHomeSchemeCreate：project_id 必填 + room_name 必填，
 * 后端无 scheme_name/description 字段（按房间组织，勿误用）。
 */
export async function createSmartHomeScheme(projectId, data) {
  return request('/api/smart-home/schemes', {
    method: 'POST',
    body: JSON.stringify({ ...data, project_id: projectId }),
  })
}

// ──────────────────────────────────────────────────────────────
// 物料
// ──────────────────────────────────────────────────────────────

export async function getMaterialCategories() {
  return request('/api/materials/categories')
}

export async function getMaterials() {
  return request('/api/materials')
}

export async function getMaterial(materialId) {
  return request(`/api/materials/${encodeURIComponent(materialId)}`)
}

export async function getMaterialCert(materialId) {
  return request(`/api/eco-materials/certs/${encodeURIComponent(materialId)}`)
}

export async function addBomItem(data) {
  return request('/api/materials/bom', {
    method: 'POST',
    body: JSON.stringify(data),
  })
}

// ──────────────────────────────────────────────────────────────
// VR 全景 / AR 量房（视觉表现层）
// ──────────────────────────────────────────────────────────────

export async function getVRPanoramas(projectId) {
  return request(`/api/vr/panoramas/project/${encodeURIComponent(projectId)}`)
}

export async function getVRPanorama(panoramaId) {
  return request(`/api/vr/panoramas/${encodeURIComponent(panoramaId)}`)
}

export async function getVRScenes(projectId) {
  return request(`/api/vr/scenes/project/${encodeURIComponent(projectId)}`)
}

/** 供应商列表（M4 供应商实景展厅，设计 4.2） */
export async function listSuppliers() {
  return request('/api/procurement/suppliers')
}

// ── M4 服务商作品集展厅（设计 4.3）──

/** 工程队列表（服务商作品集） */
export async function listCrews() {
  return request('/api/crews')
}

/** 工程队匹配（用户漫游后发起接单） */
export async function matchCrews(data) {
  return request('/api/crews/match', {
    method: 'POST',
    body: JSON.stringify(data),
  })
}

/** 工程队作品集聚合（施工进度 + 质检时间线，设计 4.3） */
export async function getCrewPortfolio(crewId) {
  return request(`/api/crews/${encodeURIComponent(crewId)}/portfolio`)
}

// ── M4 服务商付费展厅：积分商城权益兑换（设计 4.3）──

/** 积分商城商品列表（category=vip 为展厅权益商品） */
export async function getMallItems(category) {
  const q = category ? `?category=${encodeURIComponent(category)}` : ''
  return request(`/api/points/mall${q}`)
}

/** 兑换服务商展厅权益（作品集置顶 / VR 实拍） */
export async function redeemCrewBenefit(crewId, itemId) {
  return request(`/api/crews/${encodeURIComponent(crewId)}/benefits/redeem`, {
    method: 'POST',
    body: JSON.stringify({ item_id: itemId }),
  })
}

/** 工程队展厅权益兑换记录 */
export async function getCrewBenefits(crewId) {
  return request(`/api/crews/${encodeURIComponent(crewId)}/benefits`)
}

// ── 设计 4.1 效果图漫游：AI 效果图发布为效果图全景（content_source=effect）──

/** 把 AI 效果图发布为效果图漫游全景（2D 平面预览，诚实标注非实景） */
export async function publishEffectRender(data) {
  return request('/api/vr/panoramas/from-effect-render', {
    method: 'POST',
    body: JSON.stringify(data),
  })
}

// ──────────────────────────────────────────────────────────────
// 设计流程编排（风格/预算选供应商 → VR 效果图 → 可行性分析）
// ──────────────────────────────────────────────────────────────

export async function createDesignFlow(data) {
  return request('/api/design-flow', { method: 'POST', body: JSON.stringify(data) })
}

export async function getDesignFlow(flowId) {
  return request(`/api/design-flow/${encodeURIComponent(flowId)}`)
}

export async function matchDesignFlowSuppliers(flowId) {
  return request(`/api/design-flow/${encodeURIComponent(flowId)}/suppliers/match`, { method: 'POST' })
}

export async function selectDesignFlowSupplier(flowId, data) {
  return request(`/api/design-flow/${encodeURIComponent(flowId)}/suppliers/select`, {
    method: 'POST',
    body: JSON.stringify(data || {}),
  })
}

export async function renderDesignFlow(flowId) {
  return request(`/api/design-flow/${encodeURIComponent(flowId)}/render`, { method: 'POST' })
}

export async function generateDesignFlowDrawings(flowId) {
  return request(`/api/design-flow/${encodeURIComponent(flowId)}/drawings`, { method: 'POST' })
}

export async function getDesignFlowDrawings(flowId) {
  return request(`/api/design-flow/${encodeURIComponent(flowId)}/drawings`)
}

export async function adjustDesignFlow(flowId, data) {
  return request(`/api/design-flow/${encodeURIComponent(flowId)}/adjust`, {
    method: 'POST',
    body: JSON.stringify(data || {}),
  })
}

export async function confirmDesignFlow(flowId) {
  return request(`/api/design-flow/${encodeURIComponent(flowId)}/confirm`, { method: 'POST' })
}

export async function getDesignFlowFeasibility(flowId) {
  return request(`/api/design-flow/${encodeURIComponent(flowId)}/feasibility`)
}

export async function suggestDesignFlow(flowId) {
  return request(`/api/design-flow/${encodeURIComponent(flowId)}/suggest`, { method: 'POST' })
}

// ── 窗帘智能展厅（单店铺固定「官渡区帘享空间窗帘布艺经营部」）──

/** 窗帘展厅总览（店铺 + 系列 + 安装方式 + 灯光预设 + 展示区域） */
export async function getCurtainShowroomOverview() {
  return request('/api/curtain-showroom/overview')
}

/** 窗帘展品列表（可按系列/品牌/材质筛选，3D 换装数据源） */
export async function getCurtainShowroomProducts(filters = {}) {
  const params = new URLSearchParams()
  if (filters.series_id) params.set('series_id', filters.series_id)
  if (filters.brand) params.set('brand', filters.brand)
  if (filters.fabric) params.set('fabric', filters.fabric)
  const q = params.toString()
  return request(`/api/curtain-showroom/products${q ? `?${q}` : ''}`)
}

/**
 * 统一 multipart 上传（PASETO 头，不走 JSON request）。
 * 返回 { isSuccess, status, data, error }，与 request 契约一致。
 */
async function uploadFormData(path, form, retried = false) {
  const token = getToken()
  try {
    const res = await fetch(buildUrl(path), {
      method: 'POST',
      headers: token ? { Authorization: `Bearer ${token}` } : {},
      body: form,
    })
    if (res.status === 401 && !retried) {
      // 先单飞刷新后重放一次原请求
      const refreshed = await refreshTokens()
      if (refreshed) return uploadFormData(path, form, true)
    }
    if (res.status === 401) {
      clearToken()
      if (onUnauthorizedCb) onUnauthorizedCb()
      return { isSuccess: false, status: 401, error: '认证过期，请重新登录' }
    }
    if (res.ok) {
      const data = await res.json().catch(() => undefined)
      return { isSuccess: true, status: res.status, data }
    }
    const errorBody = await res.json().catch(() => undefined)
    return { isSuccess: false, status: res.status, error: extractErrorMessage(errorBody, res.status) }
  } catch (err) {
    return { isSuccess: false, status: 0, error: err instanceof Error ? err.message : String(err) }
  }
}

/** 上传真实面料贴图（multipart，三件套：texture/normal/roughness） */
export async function uploadCurtainMap(productId, mapType, file) {
  const form = new FormData()
  form.append('file', file)
  return uploadFormData(
    `/api/curtain-showroom/products/${encodeURIComponent(productId)}/maps/${encodeURIComponent(mapType)}`,
    form,
  )
}

/** 上传 3DGS 实景场景（.spz/.ply，multipart）并登记为高斯全景（评估报告 2026-09-12 P0） */
export async function uploadSplatPanorama(projectId, roomName, file, floorplanId) {
  const form = new FormData()
  form.append('project_id', projectId)
  form.append('room_name', roomName)
  if (floorplanId) form.append('floorplan_id', floorplanId)
  form.append('file', file)
  return uploadFormData('/api/vr/panoramas/upload-splat', form)
}

/** 对全景（含 3DGS 实景）做 AI 换装（virtual staging，评估报告 2026-09-12 P2） */
export async function restagePanorama(panoramaId, style, prompt) {
  return request(`/api/vr/panoramas/${encodeURIComponent(panoramaId)}/restage`, {
    method: 'POST',
    body: JSON.stringify({ style, prompt: prompt || undefined }),
  })
}

/** 施工进度 3DGS 数字存档时间线（评估报告 2026-09-12 P3） */
export async function getConstructionSnapshots(projectId) {
  return request(`/api/construction/projects/${encodeURIComponent(projectId)}/snapshots`)
}

/** 上传施工节点 3DGS 实景快照（.spz/.ply/.glb，multipart，评估报告 P3） */
export async function uploadConstructionSnapshot(projectId, stage, file, opts = {}) {
  const form = new FormData()
  form.append('stage', stage)
  if (opts.taskId) form.append('task_id', opts.taskId)
  if (opts.roomName) form.append('room_name', opts.roomName)
  if (opts.notes) form.append('notes', opts.notes)
  form.append('file', file)
  return uploadFormData(`/api/construction/projects/${encodeURIComponent(projectId)}/snapshots`, form)
}

// ── P0 设备热点联动（2026-08-12）──

/** 3D 设备图层聚合：设备锚点 + 状态 + 关联场景 + 最近传感器快照 */
export async function getDeviceOverlay(projectId) {
  return request(`/api/vr/projects/${encodeURIComponent(projectId)}/device-overlay`)
}

/** 设备命令（3D 场景/语音入口，action_status 诚实标注） */
export async function deviceCommand(deviceId, body) {
  return request(`/api/smart-home/devices/${encodeURIComponent(deviceId)}/command`, {
    method: 'POST',
    body: JSON.stringify(body || {}),
  })
}

/** 场景执行（3D 场景/语音触发入口） */
export async function sceneExecute(sceneId, triggerSource = 'vr_overlay') {
  return request(`/api/scene-automation/scenes/${encodeURIComponent(sceneId)}/execute`, {
    method: 'POST',
    body: JSON.stringify({ trigger_source: triggerSource }),
  })
}

/** 检测设备 AR 能力并返回推荐方法 + 降级链（POST /api/surveys/ar/device-capability） */
export async function arDeviceCapability(body) {
  return request('/api/surveys/ar/device-capability', {
    method: 'POST',
    body: JSON.stringify(body || {}),
  })
}

// ── Web 麦克风 → 后端语音端点 ──

/** 语音文本处理（复用后端 /api/voice/process-enhanced：情绪检测 + Agent 路由） */
export async function processVoice(text, projectId = null) {
  return request('/api/voice/process-enhanced', {
    method: 'POST',
    body: JSON.stringify({ text, project_id: projectId, emotion_enabled: true }),
  })
}

// ── Web 定位 → 后端传感器端点 ──

/** 上传传感器快照（复用后端 /api/sensors/snapshot：GPS/IMU 落库 + 场景触发检查） */
export async function uploadSensorSnapshot(body) {
  return request('/api/sensors/snapshot', {
    method: 'POST',
    body: JSON.stringify(body || {}),
  })
}

/** 创建 AR 量房扫描会话（POST /api/surveys/ar/sessions） */
export async function createARScanSession(data) {
  return request('/api/surveys/ar/sessions', {
    method: 'POST',
    body: JSON.stringify(data || {}),
  })
}

/** 按项目列出 AR 量房扫描会话（GET /api/surveys/ar/sessions/project/:id） */
export async function listARSessions(projectId) {
  return request(`/api/surveys/ar/sessions/project/${encodeURIComponent(projectId)}`)
}

/** 开始扫描（POST /api/surveys/ar/sessions/:id/start） */
export async function startARScan(sessionId) {
  return request(`/api/surveys/ar/sessions/${encodeURIComponent(sessionId)}/start`, { method: 'POST' })
}

/** 处理扫描数据，解析房间/点云/精度（POST /api/surveys/ar/sessions/:id/process） */
export async function processARScan(sessionId, data) {
  return request(`/api/surveys/ar/sessions/${encodeURIComponent(sessionId)}/process`, {
    method: 'POST',
    body: JSON.stringify(data || {}),
  })
}

/** 获取精度校验报告（GET /api/surveys/ar/sessions/:id/accuracy） */
export async function getARScanAccuracy(sessionId) {
  return request(`/api/surveys/ar/sessions/${encodeURIComponent(sessionId)}/accuracy`)
}

/** 添加测量校准点（POST /api/surveys/ar/points） */
export async function addARMeasurementPoint(data) {
  return request('/api/surveys/ar/points', {
    method: 'POST',
    body: JSON.stringify(data || {}),
  })
}

/** 将 AR 扫描结果应用到测量记录 Survey（POST /api/surveys/ar/sessions/:id/apply） */
export async function applyARScanSession(sessionId) {
  return request(`/api/surveys/ar/sessions/${encodeURIComponent(sessionId)}/apply`, { method: 'POST' })
}

// ──────────────────────────────────────────────────────────────
// Agent 聊天（SSE 流式）
// ──────────────────────────────────────────────────────────────

/**
 * SSE 流式聊天（对齐后端 /api/agents/chat/stream 事件：meta/token/done/error/thinking_step）。
 * onEvent 回调事件对象 { event, data, raw }。
 */
export async function streamChat({ message, projectId, sessionId }, onEvent, signal) {
  const token = getToken()
  const body = { message }
  if (projectId) body.project_id = projectId
  if (sessionId) body.session_id = sessionId

  const res = await fetch('/api/agents/chat/stream', {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
      ...(token ? { Authorization: `Bearer ${token}` } : {}),
    },
    body: JSON.stringify(body),
    signal,
  })
  if (!res.ok || !res.body) {
    const err = await res.json().catch(() => undefined)
    throw new Error((err && (err.detail || err.message)) || `HTTP ${res.status}`)
  }

  const reader = res.body.getReader()
  const decoder = new TextDecoder()
  let buffer = ''
  let doneMeta = null

  while (true) {
    const { value, done } = await reader.read()
    if (done) break
    buffer += decoder.decode(value, { stream: true })
    const lines = buffer.split('\n')
    buffer = lines.pop() || ''
    for (const line of lines) {
      const trimmed = line.trim()
      if (!trimmed.startsWith('data:')) continue
      const payloadStr = trimmed.slice(5).trim()
      let payload
      try {
        payload = JSON.parse(payloadStr)
      } catch {
        continue
      }
      const event = payload.event || payload.type || 'message'
      if (event === 'meta' && payload.data) doneMeta = payload.data
      onEvent({ event, data: payload.data ?? payload, raw: payload })
    }
  }
  return doneMeta
}

// ──────────────────────────────────────────────────────────────
// 全链路诊断（v1.10.x，管理端）
// ──────────────────────────────────────────────────────────────

export async function getDiagnosticsOverview() {
  return request('/api/diagnostics/overview')
}

export async function getDiagnosticsEndpoints() {
  return request('/api/diagnostics/endpoints')
}

export async function getDiagnosticsMetrics(hours = 24, category = '', endpoint = '') {
  const params = new URLSearchParams()
  params.set('hours', String(hours))
  if (category) params.set('category', category)
  if (endpoint) params.set('endpoint', endpoint)
  return request(`/api/diagnostics/metrics?${params}`)
}

export async function getDiagnosticsTraces({ limit = 50, endpoint = '', errorOnly = false, agent = '' } = {}) {
  const params = new URLSearchParams()
  params.set('limit', String(limit))
  if (endpoint) params.set('endpoint', endpoint)
  if (errorOnly) params.set('error_only', 'true')
  if (agent) params.set('agent', agent)
  return request(`/api/diagnostics/traces?${params}`)
}

export async function getDiagnosticsTraceDetail(traceId) {
  return request(`/api/diagnostics/traces/${encodeURIComponent(traceId)}`)
}

export async function getDiagnosticsAlerts(status = '') {
  const params = new URLSearchParams()
  if (status) params.set('status', status)
  return request(`/api/diagnostics/alerts?${params}`)
}

export async function acknowledgeDiagnosticsAlert(alertId) {
  return request(`/api/diagnostics/alerts/${encodeURIComponent(alertId)}/ack`, { method: 'POST' })
}

export async function resolveDiagnosticsAlert(alertId) {
  return request(`/api/diagnostics/alerts/${encodeURIComponent(alertId)}/resolve`, { method: 'POST' })
}

export async function getDiagnosticsRecommendations(status = '') {
  const params = new URLSearchParams()
  if (status) params.set('status', status)
  return request(`/api/diagnostics/recommendations?${params}`)
}

export async function dismissDiagnosticsRecommendation(recId) {
  return request(`/api/diagnostics/recommendations/${encodeURIComponent(recId)}/dismiss`, { method: 'POST' })
}

export async function getDiagnosticsRum(hours = 24) {
  return request(`/api/diagnostics/rum?hours=${hours}`)
}

/**
 * 前端 RUM（Core Web Vitals）上报 — 公开端点，后端按 diagnostics_rum_enabled 门控落库。
 * 每页仅上报一次（约 4 条事件），失败静默。
 */
export function reportWebVitals(metrics = {}) {  try {
    const events = Object.entries(metrics)
      .filter(([, v]) => typeof v === 'number' && v >= 0)
      .map(([metric, value]) => ({
        type: 'perf',
        metric,
        value: Math.round(value * (metric === 'cls' ? 1000 : 1)) / (metric === 'cls' ? 1000 : 1),
        page: window.location.pathname,
        session_id: window.sessionStorage.getItem('ihome_rum_sid') || '',
      }))
    if (!events.length) return
    navigator.sendBeacon(
      '/api/analytics/collect',
      new Blob([JSON.stringify({ events })], { type: 'application/json' }),
    )
  } catch {
    /* RUM 上报失败静默 */
  }
}

// ──────────────────────────────────────────────────────────────
// 适老改造套餐 + 补贴资格预检（v1.17.0 政策适老化供给）
//   GET  /api/partial-renovation/quick-install/packages
//   GET  /api/elderly-adaptation/subsidy-profiles
//   POST /api/elderly-adaptation/subsidy-precheck（确定性估算，非资格认定）
// ──────────────────────────────────────────────────────────────

/** 标准快装套餐目录（含适老套餐 elderly_theme=true，前端自行过滤） */
export async function getQuickInstallPackages() {
  return request('/api/partial-renovation/quick-install/packages')
}

/** 可用补贴政策档案（含口径来源与免责声明） */
export async function getElderlySubsidyProfiles() {
  return request('/api/elderly-adaptation/subsidy-profiles')
}

/** 补贴资格预检（输出恒为估算值，is_estimate=true，非资格认定） */
export async function precheckElderlySubsidy(payload) {
  return request('/api/elderly-adaptation/subsidy-precheck', {
    method: 'POST',
    body: JSON.stringify(payload),
  })
}

// ──────────────────────────────────────────────────────────────
// 空间资产台账（Phase 3 存量空间资产化，app/api/space_assets.py）
//   轻资产红线：platform_role 恒为 service_provider，持有方不得为平台自身
// ──────────────────────────────────────────────────────────────

/** 枚举字典（类别/业态/持有方类型/改造状态） */
export async function getSpaceAssetEnums() {
  return request('/api/space-assets/enums')
}

/** 资产组合汇总（all_owners 仅管理员可跨 owner 汇总） */
export async function getSpaceAssetSummary(allOwners = false) {
  return request(`/api/space-assets/summary?all_owners=${allOwners}`)
}

/** 台账列表（按 owner 归属隔离） */
export async function getSpaceAssets({ asset_category, renovation_status, city, limit } = {}) {
  const qs = new URLSearchParams()
  if (asset_category) qs.set('asset_category', asset_category)
  if (renovation_status) qs.set('renovation_status', renovation_status)
  if (city) qs.set('city', city)
  if (limit) qs.set('limit', String(limit))
  const suffix = qs.toString() ? `?${qs.toString()}` : ''
  return request(`/api/space-assets${suffix}`)
}

/** 登记存量空间资产 */
export async function createSpaceAsset(data) {
  return request('/api/space-assets', { method: 'POST', body: JSON.stringify(data) })
}

/** 改造状态机流转（非法流转后端返回 409，不可跳跃） */
export async function transitionSpaceAssetStatus(assetId, newStatus) {
  return request(`/api/space-assets/${encodeURIComponent(assetId)}/status`, {
    method: 'POST',
    body: JSON.stringify({ new_status: newStatus }),
  })
}
