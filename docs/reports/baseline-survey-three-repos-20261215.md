# 三仓存量基线梳理与改造规划（i-home.life / suoke.club / suoke_life）

> 日期：2026-12-15 ｜ 角色：架构师 ｜ 性质：**只读梳理 + 规划**，本文件不改动任何代码
> 工作副本：`i-home.life@trae/agent-371659ec7907e88a`、`suoke.club@trae/agent-ef487e87f9eead75`、`suoke_life@trae/agent-620b37214fee5244`（三仓工作区均干净，非 main）

---

## 0. 结论摘要

1. **发布门当前实际不在生效状态（P0，三仓通病）**：三仓均未设置 `core.hooksPath`、`.git/hooks/` 下无 `pre-commit`，而 GitHub Actions 不可用。项目自称的"发布门 = 本地 pre-commit + 门禁脚本"在现有工作副本上**没有任何自动触发点**，门禁只能人工记得跑。
2. **治理水位差异极大**：`suoke_life` 门禁最完整（`Makefile` 156 个目标、5 个门禁脚本实测全绿、shared 分发守护通过）；`i-home.life` 次之（`pre-commit` 含 flake8/mypy、`scripts/test_baseline.json` 基线门禁、3 条 workflow）；`suoke.club` 最弱（`Makefile` 仅 6 个 E2E 目标，`pre-commit` 只有通用文件钩子，**无 flake8、无 pytest**）。
3. **跨仓契约存在三处实质偏离**：PASETO 令牌声明键（`typ` vs `type`）、RBAC 角色体系（5 / 6 / 13 三套，无映射表）、ATH 与 A2A 方言（三套互不兼容的实现，其中 `suoke_life` 的 A2A 不校验 `metadata.session`，与它自己引用的互操作规范冲突）。
4. **最高单项安全风险在 suoke.club**：`backend/shared/store.py` 的 PG 模式开关在 import 时读环境变量且**无生产守卫**，`PG_MODE` 缺省即静默退回进程内内存；而 `infra/*.tf` 显式 `ignore_changes=[environment_variables]` 且**从未注入 `PG_MODE`**——环境变量一旦丢失，全平台静默丢数据。
5. **改造顺序建议**：先"让门禁可执行"（零业务风险）→ 再"跨仓契约单源化"→ 再"巨型文件切分"→ 最后"存储/部署一致性"。第一批 5 项低风险改造见 §6，均在 1 天内可验证。

---

## 1. 取证方式（可复核）

### 1.1 已读契约文件

| 仓库 | 文件 |
|---|---|
| i-home.life | [CLAUDE.md](file:///workspace/i-home.life-tdsjnqc3/CLAUDE.md)（248 行）、`CODE_WIKI.md`、`DEPLOY.md`、`.pre-commit-config.yaml`、`scripts/test_baseline.json` |
| suoke.club | [SPEC.md](file:///workspace/suoke.club-h4qmtgs4/SPEC.md)（1458 行）、`CLAUDE.md`、[KNOWN_ISSUES.md](file:///workspace/suoke.club-h4qmtgs4/KNOWN_ISSUES.md)（379 行）、[ATH_ALIGNMENT.md](file:///workspace/suoke.club-h4qmtgs4/ATH_ALIGNMENT.md)、`PASETO_V4_PUBLIC_ALIGNMENT.md`、`SUOKE_AGENT_INTEROP_SPEC_V1.md`、`ECOSYSTEM_SUOKE_LIFE.md` |
| suoke_life | [AGENTS.md](file:///workspace/suoke_life-rmmftb1o/AGENTS.md)、`CLAUDE.md`（1084 行）、`Makefile`、`config/*.json`（24 个契约基线） |

### 1.2 已实跑的门禁脚本（suoke_life，全部只读）

| 命令 | 结果 |
|---|---|
| `python3 scripts/check_error_code_registry.py` | ✅ 域编码对账通过（登记 389 / 引用 378，11 条建议 deprecated） |
| `python3 scripts/verify_error_body_ssot_baseline.py` | ✅ 5 项全 OK（`local_exception_handlers: 1 (cap 1)` 等） |
| `python3 scripts/check_fc_deploy_paths.py` | ✅ 扫描 61 个 `deploy_fc3.sh`，未合规 0 |
| `python3 scripts/verify_intent_contract.py` | ✅ 129 条路由校验通过 |
| `python3 scripts/check_workflow_paths.py` | ✅ 全部 `working-directory` / 测试文件存在 |
| `python3 scripts/sync_shared_modules.py --verify` | ✅ 零本地副本，SSOT 166 个 `.py` 完整 |

> 说明：以上 6 项是**目前仓库里唯一能一键复现的健康信号**，但都不在 git hook 里（见 §4 A-1）。

### 1.3 规模基线（便于后续量化和验收）

| 指标 | i-home.life | suoke.club | suoke_life |
|---|---|---|---|
| 后端代码行（非测试） | 109,034（`app/`） | 95,028（`backend/`） | 832,894（`functionai_services/`） |
| 后端测试行 | 68,905 | 52,839 | 321,686 |
| 测试用例（`def test_`） | 2,648 | 2,840 | 2,831（仅统计 `test_*.py` 文件内） |
| 服务/模块数 | 89 个路由模块、784 个路由 | 13 个 FC 服务 | 61 个 FC 服务 |
| 前端 | Flutter 62,752 行 + webapp 12,742 + 控制台 31,036 | Flutter + webapp + admin-web + 3 端小程序 | Flutter 580,466 行 + `web_app` 93,570 + 小程序 |
| 迁移 / ORM | alembic 70 个版本、73 个 model 文件 | PG 迁移在 `backend/shared/db.py` 内自建 | 各服务迁移 + `shared/` |

---

## 2. 仓库画像与主要入口

| | i-home.life | suoke.club | suoke_life |
|---|---|---|---|
| 形态 | **模块化单体**（`app/` 单进程） | **13 个 FC 函数**，每服务一个 `index.py` | **61 个 FC 函数**，每组一个 `s.yaml` |
| 路由方式 | FastAPI `include_router`（`app/main.py` 94 处） | `handler(event, ctx)` 内 **if/elif 手工分支**（227 处） | FastAPI，`shared/fc_adapter.create_service_entrypoint` 统一入口 |
| 唯一入口 | [app/main.py](file:///workspace/i-home.life-tdsjnqc3/app/main.py) | `backend/*-svc/index.py::handler` | `functionai_services/*/*/main.py`（59 个） |
| 共享层 | 单体内部 `app/services/` | [backend/shared/](file:///workspace/suoke.club-h4qmtgs4/backend/shared)（132 模块 / 45,687 行） | [functionai_services/shared/](file:///workspace/suoke_life-rmmftb1o/functionai_services/shared)（168 文件 / 41,124 行） |
| 部署 | ECS + Nginx + systemd（`scripts/ihome.service`）+ FC 定时触发器 | FC 3.0 + Terraform `infra/` + ECS 网关 WebSocket | FC 3.0 三步法 + OSS 依赖分发（`make sync-shared`） |
| 权限底座 | [app/rbac.py](file:///workspace/i-home.life-tdsjnqc3/app/rbac.py)、`app/standards/`、`app/ontology/` | `backend/shared/rbac.py` | `shared/auth_client.py` + `shared/agent_auth_middleware.py` |

---

## 3. 逐仓结构与老化/耦合点

### 3.1 i-home.life（治理最好，单体在长胖）

**结构**：`app/api/`（89 模块）/ `app/services/`（135 个，48,743 行）/ `app/models/`（73）/ `app/agents/`（30）/ `app/mcp/` / `app/eval/`；前端 `flutter_app/`、`webapp/`（24 页）、`console-src/`（77 页）。

**老化/耦合点**

| # | 问题 | 证据 |
|---|---|---|
| 1 | 路由注册单点：`main.py` 1,181 行、94 处 `include_router`，与 89 个模块强耦合，任何新增模块都要改这一处 | [app/main.py](file:///workspace/i-home.life-tdsjnqc3/app/main.py) |
| 2 | 巨型路由文件：`agents.py` 2,984 行 / 34 路由、`construction.py` 1,735 行、`voice_realtime.py` 1,011 行 | `app/api/agents.py`、`app/api/construction.py` |
| 3 | 配置单文件 1,007 行（`app/config.py`），所有 feature flag 与密钥校验堆在一起 | [app/config.py](file:///workspace/i-home.life-tdsjnqc3/app/config.py) |
| 4 | **service → api 反向依赖**：`agent_tool_registry` 直接 import 路由层私有函数 `_route_voice_to_agent`，分层被打穿 | `app/services/agent_tool_registry.py:581` |
| 5 | 契约数字漂移：CLAUDE.md 声明"3114 passed（2026-10-28）"，门禁基线文件是 `3105 / 2026-10-26`，两者不一致 | [CLAUDE.md:126](file:///workspace/i-home.life-tdsjnqc3/CLAUDE.md#L126) vs `scripts/test_baseline.json` |
| 6 | 硬编码个人路径残留（脚本与契约文档），跨平台/CI 会失败 | `scripts/ohos-ready.sh:36`、`CLAUDE.md:246`；`docs/` 下 30 个文件含 `file:///Users/netsong/...` |
| 7 | 8 个 API 模块无同名测试文件（未被覆盖或测试名不对齐）：`agent_approvals`、`agent_identity`、`agent_skills`、`ai_usage`、`fde_field_service`、`feed`、`hard_decoration`、`space_assets` | `app/api/*.py` 与 `tests/test_*.py` 比对 |
| 8 | "已真机化"的叙事与代码能力不一致（仓储内既有报告指出米家真机路径在两条生产链路不可达），文档需复核 | `docs/reports/partner-franchise-tech-assessment-20260922.md:19`；代码 `app/services/scene_automation_service.py` |

**做得好的地方**（改造时不要破坏）：`pre-commit` 含 flake8(120)/复杂度 15/mypy；`scripts/check_test_baseline.py` 基线棘轮；`scripts/check_schema_drift.py` 已覆盖 CHECK 约束；`integrity_error_handler` 全局约束转译；无 JWT 残留（`grep "import jwt" app/ == 0`）。

---

### 3.2 suoke.club（能力密度最高，工程化最薄）

**结构**：`backend/` 下 13 个 `*-svc/index.py`（合计 **24,707 行**）+ `shared/`（132 模块 / 45,687 行）+ `gateway/`（ECS WebSocket，1,225 行）+ `infra/`（Terraform）+ 4 套前端。

**老化/耦合点**

| # | 问题 | 证据 |
|---|---|---|
| 1 | **单文件服务**：`ai-agent-svc/index.py` 7,202 行、`farm-svc` 3,891、`tour-svc` 3,345、`fsc-svc` 2,004、`shop-svc` 1,892、`auth-svc` 1,841 | `wc -l backend/*-svc/index.py` |
| 2 | **无框架路由**：227 处 `if method == "..." and path == "..."` 手工分发，没有 OpenAPI/自动校验/中间件栈；路由与实现同文件，`KNOWN_ISSUES.md:98`（GW-001）已承认「网关 ROUTES 与服务路由不同步」是门禁盲区 | `backend/*-svc/index.py`，例：`auth-svc/index.py:1638-1839` |
| 3 | **双存储抽象长期并存**：`shared/store.py` 4,967 行（内存 dict）+ `shared/db.py` 3,576 行（PG），逐个方法 `if _PG_MODE:` 分叉；`_PG_MODE` 在 **import 时**读取，缺省 `"0"`，**无生产守卫**，docstring 自述"冷启动后清空，仅用于 dev 联调" | [store.py:18](file:///workspace/suoke.club-h4qmtgs4/backend/shared/store.py#L18)、`store.py:252-339` |
| 4 | **IaC 覆盖面与观测面不一致**：`infra/` 声明 12 个函数，`content-svc` 无 Terraform 资源；所有函数 `lifecycle.ignore_changes=[environment_variables, role, code]`，**从未注入 `PG_MODE`** | `infra/main.tf`、`infra/services_booking_labor.tf` |
| 5 | **本地发布门最薄**：`Makefile` 只有 6 个目标（全是 webapp E2E），无 `test`/`lint`；`.pre-commit-config.yaml` 只有 pre-commit-hooks 通用集（**无 flake8、无 pytest**）；GH Actions 因额度耗尽不可用（`KNOWN_ISSUES.md:77` CI-001） | [Makefile](file:///workspace/suoke.club-h4qmtgs4/Makefile)、`.pre-commit-config.yaml` |
| 6 | 文档事实漂移三处：`CLAUDE.md:24` 写"10 个 FC 微服务"（实际 13）；`ECOSYSTEM_SUOKE_LIFE.md` 写"9 个 FC 微服务"、"suoke_life 55 个 FC"（实际 61）；`CLAUDE.md:23` 写 Flutter 3.27，`app/pubspec.yaml` 约束 `sdk: ^3.4.0`（Dart 3.4 时代），仓内无 `.fvmrc` | 同左 |
| 7 | 遗留缺陷台账 19 条中仍有可复现项：`AUTH-001` 角色授权在旧 access_token 上不生效、`OPS-001` 网关根 `/health` 遮蔽服务运行态、`VP-001` 声纹无活体检测 | [KNOWN_ISSUES.md](file:///workspace/suoke.club-h4qmtgs4/KNOWN_ISSUES.md) |
| 8 | `backend/contracts/` 仅 `TraceV1.sol` 一个合约，其余存证契约散落在 `shared/chain.py`（731 行）与 `shared/fisco_channel.py` | `backend/contracts/`、`backend/shared/` |

**做得好的地方**：`shared/` 是真正的单源（各服务 `from shared import ...` 而**无本地副本**）；`ATH_ALIGNMENT.md` 把 P0 十项逐条落到文件与测试；`KNOWN_ISSUES.md` 是可持续的债务台账（这是三仓里唯一成体系的风险登记册）。

---

### 3.3 suoke_life（体系最完备，体量与超长文件最突出）

**结构**：`functionai_services/` 61 个服务（`global-services` 14 / `node-ai-inference` 14 / `node-data-storage` 13 / `node-general-services` 29）+ `shared/` 168 文件；Flutter `lib/` 1,228 个 dart 文件、30 个页面目录、198 个 `*_screen.dart`；`web_app/` 独立 React 应用；`miniapp/`；`config/` 24 个契约基线；`Makefile` 156 个目标。

**老化/耦合点**

| # | 问题 | 证据 |
|---|---|---|
| 1 | **超长文件集中在 agents-service**：`api/v1/routes.py` **13,547 行**、`core/long_term_memory.py` 3,419、`core/enhanced_base_agent.py` 2,779、`core/active_health_intervention.py` 2,730、`agents/soer/handlers.py` 5,356、`agents/xiaoke/xiaoke_skills_registry.py` 4,569 | `functionai_services/node-ai-inference/agents-service/` |
| 2 | 其余服务也有巨型单文件：`accessibility-service/core/services.py` 4,718、`diagnostic-service/api/v1/domain/orchestration_routes.py` 3,932 | 同左 |
| 3 | Flutter 巨型组件与硬编码技能表：`lib/core/skills/xiaoai_skills.dart` 9,361 行、`lib/widgets/agent_chat_screen.dart` 5,150 行、`lib/config/app_config.dart` 4,323 行（四智能体技能各一两千行，改一处要动大文件） | `lib/` |
| 4 | **shared SSOT 底线守住但边界例外**：`sync-shared --verify` 通过（零本地副本），但 `environmental-perception-service/app.py:87` 仍本地定义 `register_exception_handlers` 桩（同一文件还有 `fc_handler_error_body`、`normalize_fc_event_for_mangum` 本地桩），这正是 SSOT 基线里 `local_exception_handlers: 1 (cap 1)` 的那 1 个 | [app.py:70-110](file:///workspace/suoke_life-rmmftb1o/functionai_services/node-general-services/environmental-perception-service/app.py#L70-L110) |
| 5 | **冷启动配置缺口**：7 个 `s.yaml` 无 `instanceLifecycleConfig` / 无 `initializer`——`audit-exporter`、`db-exporter`、`drift-exporter`、`log-exporter`、`metrics-exporter`（均为轻量 exporter，风险低）+ 两个聚合文件 `global-services/s.yaml`、`node-ai-inference/s.yaml`（需确认是否被逐服务 `s.yaml` 覆盖） | `find functionai_services -name s.yaml` 交叉 grep |
| 6 | ATH/A2A 实现放在**服务内**而非 shared：`agents-service/core/ath_handshake.py` 是 9 步状态机模型，而 suoke.club 的 ATH 是 `shared/ath_handshake.py` 的 scope 交集模型——同名不同物，跨仓无对齐（详见 §4 B-3） | `agents-service/core/ath_handshake.py` |
| 7 | 三套前端并存：Flutter `lib/`（58 万行）+ `web_app/`（React 93,570 行）+ `miniapp/`，功能面重叠，缺少「哪端是权威实现」的显式约定 | `lib/`、`web_app/`、`miniapp/` |
| 8 | 少量 `try/except pass` 残留：`node-general-services` 粗筛 17 处 `try:` 后紧跟 `pass`（需逐条复核是否触及 forbid `try: pass` 规则） | `functionai_services/node-general-services/**` |
| 9 | 26 条 workflow 全部依赖 GH Actions，当前不可用 → 只有 6 个门禁脚本 + `Makefile` 目标在起作用，其余检查（`test-coverage`、`security`、`performance`、`vault-key-rotation` 等）事实上停摆 | `.github/workflows/`（26 个） |

**做得好的地方**：`shared/health_check.py` 已按"fallback 恒 unhealthy / 503"根治；`config/*_baseline.json` 棘轮化（错误体、部署路径、前端 service key）；`make sync-shared-verify` 守零副本；`token_revocation.py` 有显式逻辑库变量 `TOKEN_REVOCATION_REDIS_DB`。

---

## 4. 技术债与风险清单

> 等级：**P0** 立即处理（安全/数据/发布门）｜**P1** 本轮处理（契约/正确性）｜**P2** 排期处理（结构/可维护）｜**P3** 顺手处理（文档/一致性）

### A. 治理与发布门

| ID | 等级 | 问题 | 位置 | 后果 |
|---|---|---|---|---|
| A-1 | **P0** | 三仓 git hooks 均未安装：`core.hooksPath` 未设、`.git/hooks/pre-commit` 不存在 | 三仓 `.git/hooks/`、`suoke_life/.githooks/`、`.husky/` | GH Actions 不可用时，门禁**完全不在发布路径上**；`suoke_life` 的 `.githooks/pre-commit`（敏感信息扫描）与 `.husky/pre-commit` 是死配置 |
| A-2 | P1 | `suoke.club` 无后端 lint/test 门禁 | `Makefile`、`.pre-commit-config.yaml` | 24,707 行 `index.py` 无静态检查，flake8/mypy 从未跑过 |
| A-3 | P2 | `suoke_life` 26 条 workflow 与 156 个 Makefile 目标之间存在孤儿门禁（`check-all` 不含 `error-body-ssot-verify` / `fc-deploy-paths-verify` / `sync-shared-verify`） | `Makefile:461` | 门禁存在但没人调用，回归可长期无人发现（仓库自身注释亦记录过此类事故） |
| A-4 | P3 | `i-home.life` 契约文档与门禁基线数字不一致 | `CLAUDE.md:126` vs `scripts/test_baseline.json` | 基线棘轮判定标准模糊 |

### B. 跨仓契约偏离（架构师主责）

| ID | 等级 | 问题 | 证据 | 影响 |
|---|---|---|---|---|
| B-1 | **P1** | **PASETO 声明键无单源**：`suoke.club` 用 `typ="at"/"rt"`；`suoke_life` 双写 `type` + `typ`；`i-home.life` 只写 `type` 并用 footer `{"typ":"rt"}` 区分刷新令牌。三仓各自在自己的注释里描述"生态契约"，但没有共享校验库 | `suoke.club/backend/shared/paseto_auth.py:145`（校验 `typ`）；`suoke_life/.../auth-service/core/tokens.py:294-301`（双写并注「生态契约别名」）；`i-home.life/app/auth/paseto_handler.py:336,371` | 任一端新增校验（如强制 `typ`）即断链；跨仓排障成本高 |
| B-2 | **P1** | **跨生态 SSO 不校验令牌类型与撤销**：`verify_ecosystem_token` 验签 + `iss` 后直接返回 `{user_id, username, roles, type}`，`type` 只回传不断言；无 `aud` 校验、无撤销查询 | `suoke.club/backend/shared/paseto_auth.py:218-255`；消费点 `backend/auth-svc/index.py:249-297` | `suoke_life` 的 **refresh 令牌**（同样带 `user_id`/`iss`）可被换成本系统会员 access token；用户登出后（suoke_life 已撤销 jti）仍可换取 |
| B-3 | **P1** | **ATH 两套模型**：club 侧 `{domain}.{action}` scope + session receipt + DB 持久化吊销/消费（`delegation_revocations` 等）；life 侧 9 步状态机 `HandshakeStage` 枚举 + `ath_capability_status`，无 scope 原子、无 session receipt 语义 | `suoke.club/backend/shared/ath_handshake.py:36-70`；`suoke_life/.../agents-service/core/ath_handshake.py:38-60` | 同一"ATH 已完成"的说法在两侧含义不同，无法互验；i-home 侧仅有治理审计条款（`app/services/agent_governance_audit.py`）而无协议实现 |
| B-4 | **P1** | **A2A 三种方言**：club = JSON-RPC `handshake/start|confirm` + `message/send` 且 `metadata.session` **必填**（`SESSION_REQUIRED`）；life = JSON-RPC 仅 `message/send`，`metadata` 只取 `agent`/`prev_action_signature`，**不校验 session**；i-home = REST `POST /api/a2a/tasks/send` + 可选 `handshake_token`，非 JSON-RPC | `suoke.club/SUOKE_AGENT_INTEROP_SPEC_V1.md:47-52`（v1.10 规定 session 必填）；`suoke.club/backend/ai-agent-svc/index.py`；`suoke_life/.../api/v1/a2a_routes.py:230-240,920`；`i-home.life/app/api/a2a.py:88-122` | `suoke_life` 引用了该规范却未实现其 session 闸门，按规范属"先握手后访问"未落地；跨仓互通只能点对点适配 |
| B-5 | **P1** | **RBAC 角色体系未统一**：`i-home` = homeowner/designer/contractor/supplier/admin；`suoke.club` = member/grower/provider/operator/observer/verifier；`suoke_life` = 13 角色（`UserRole`）。三套之间**无映射表** | `i-home.life/app/rbac.py:30-33`；`suoke.club/backend/shared/rbac.py:17`；`suoke_life/lib/models/user/user_model.dart` | 生态 SSO 只能硬编码降级（`suoke.club` 侧 `_ECOSYSTEM_CLUB_ROLE = "member"` 已是这种妥协），角色演进无约束 |
| B-6 | P2 | 令牌撤销机制三套且互不可见：life = Redis `auth:token_revoked:{jti}` + 用户级（`TOKEN_REVOCATION_REDIS_DB` 默认 3）；i-home = Redis `revoked_jti:{jti}` + 内存兜底；club = **仅 refresh 族撤销**，access token 无法撤销 | `suoke_life/shared/token_revocation.py:19-60`；`i-home.life/app/auth/paseto_handler.py:78-110`；`suoke.club/backend/auth-svc/index.py:938,1553`；`suoke.club/KNOWN_ISSUES.md:287`（AUTH-001） | B-2 的根因之一；agent 间长会话无法统一失效 |
| B-7 | P3 | 各仓 `AGENTS.md/CLAUDE.md` 均声明"统一角色体系"，但实际无单源文件承载该约定 | 三仓契约文档 | 认知与实现不符 |

### C. 安全与数据正确性

| ID | 等级 | 问题 | 位置 | 后果 |
|---|---|---|---|---|
| C-1 | **P0** | `PG_MODE` 缺省静默内存态 + 无生产守卫 + IaC 不注入且 `ignore_changes` | `suoke.club/backend/shared/store.py:18`、`infra/main.tf` | 生产环境变量丢失即全站写进程内存，冷启动清空且**无任何报错** |
| C-2 | P1 | club 遗留：`SEC-001` 地块控制权门禁、`SEC-002` 地块列表未鉴权（M2/M3 级），仅在台账登记 | `suoke.club/KNOWN_ISSUES.md:115,149` | 跨租户越权（需确认修复状态） |
| C-3 | P1 | 生态 SSO 令牌类型不校验（=B-2） | 同上 | 令牌类型混用 |
| C-4 | P2 | life 侧 `try/except pass` 粗筛 17 处 | `functionai_services/node-general-services/**` | 异常被吞、故障不可观测 |
| C-5 | P2 | i-home `docs/` 内 30 个文件含 `file:///Users/netsong/...` 绝对路径，`scripts/ohos-ready.sh:36` 同类 | `i-home.life/scripts/`、`docs/reports/` | 脚本换机即失败；文档链接在他人机器上全部失效 |

### D. 结构与可维护性

| ID | 等级 | 问题 | 位置 |
|---|---|---|---|
| D-1 | P1 | `suoke.life` `agents-service/api/v1/routes.py` 13,547 行 | `functionai_services/node-ai-inference/agents-service/api/v1/routes.py` |
| D-2 | P1 | `suoke.club` `ai-agent-svc/index.py` 7,202 行；`farm-svc` 3,891；`tour-svc` 3,345 | `backend/*-svc/index.py` |
| D-3 | P1 | `suoke.club` 227 处手工 `if method/path` 路由，无 schema 校验、无 OpenAPI | 同 D-2 |
| D-4 | P2 | i-home `app/api/agents.py` 2,984 行、`app/main.py` 1,181 行、`app/config.py` 1,007 行 | `i-home.life/app/` |
| D-5 | P2 | i-home 分层倒置：service 依赖 api 私有函数 | `app/services/agent_tool_registry.py:581` |
| D-6 | P2 | life Flutter 巨型技能表/巨型页面（9,361 / 5,150 行） | `lib/core/skills/`、`lib/widgets/agent_chat_screen.dart` |
| D-7 | P2 | life 三端前端职责重叠（Flutter / web_app / miniapp），无权威端约定 | `lib/`、`web_app/`、`miniapp/` |
| D-8 | P3 | `suoke.club/backend/contracts/` 只有一个 `.sol`，存证契约散落 `shared/chain.py`(731)/`shared/fisco_channel.py` | 同左 |

### E. 测试

| ID | 等级 | 问题 | 位置 |
|---|---|---|---|
| E-1 | P1 | club：服务级测试分布不均——`agentic-svc` 仅 9 个测试文件命中、`content-svc` 仅 12 条路由分支对应极薄覆盖；关键词命中口径粗糙，真实覆盖率需逐服务复核 | `backend/tests/`、`backend/content-svc/index.py` |
| E-2 | P2 | club：PG 路径只有 6 个测试文件涉及 `PG_MODE`，内存/ PG 双实现的行为等价性缺系统化验证（C-1 的放大器） | `backend/tests/` |
| E-3 | P2 | i-home：8 个 API 模块无同名测试 | `app/api/` vs `tests/` |
| E-4 | P2 | life：`node-general-services` 中仍有依赖"宿主机 python 环境"的测试（仓库自述本机无 `ifcopenshell` 时 IFC 用例被 skip） | `Makefile`、各服务 `tests/` |

### F. 部署与配置

| ID | 等级 | 问题 | 位置 |
|---|---|---|---|
| F-1 | P1 | club：`content-svc` 无 Terraform 资源，11+1 个函数靠控制台/脚本部署，与 IaC 漂移 | `infra/main.tf`、`infra/services_booking_labor.tf` |
| F-2 | P1 | club：`ignore_changes=[environment_variables, role, code]` 使 Terraform 既不注入也不校验关键 env（含 `PG_MODE`）→ 配置漂移不可见 | `infra/main.tf:102,172,241,310,371` |
| F-3 | P2 | life：7 个 `s.yaml` 缺 `instanceLifecycleConfig`（5 个 exporter + 2 个聚合文件），冷启动承担模块导入成本 | 见 §3.3 #5 |
| F-4 | P2 | i-home：FC 定时触发器使用**手工签发的静态 PASETO admin 令牌**（`exp=2027-04-14`，无自动轮换），到期三任务静默 401 | `CLAUDE.md:186-187` |
| F-5 | P3 | 三仓文档中的服务数量/版本号漂移（club 写 10/9 实为 13；suoke_life 写 55 实为 61） | `suoke.club/CLAUDE.md:24`、`ECOSYSTEM_SUOKE_LIFE.md` |

---

## 5. 改造清单（按优先级）

> 风险等级按"改动可能引入的回归面"评估；验证方式均为**可在本仓立即执行**的命令。

### 第 1 批（本轮，低风险，先做）—— 详见 §6

| ID | 目标 | 影响面 | 风险 | 验证 |
|---|---|---|---|---|
| R1 | 三仓安装本地 git hooks，让门禁真正生效 | 仅 `.git/hooks` + 一处 `install-hooks` 脚本 | 低 | `git commit` 空提交被门禁拦下 |
| R2 | `suoke.club` 补最小后端门禁（flake8 + pytest 冒烟） | `Makefile`、`.pre-commit-config.yaml` | 低 | `make lint` / `make test-backend` 可跑 |
| R3 | `suoke.club` 给 `store.py` 加生产守卫（生产 + 非 PG → 拒绝启动） | `backend/shared/store.py` 单文件 | 低-中 | 新单测 + 现有 2840 用例不回归 |
| R4 | `suoke.life` 消灭 `environmental-perception-service` 的本地异常处理器桩 | 单文件 3 个桩函数 | 低 | `make error-body-ssot-verify` 中 `local_exception_handlers` 由 1 降为 0 |
| R5 | 文档数字与事实对齐（club 服务数、i-home 基线数字、个人路径） | 3-4 个 md + 1 个脚本 | 低 | `grep` 复核 + `make workflow-paths-verify` |

### 第 2 批（契约收口，需跨仓评审）

| ID | 目标 | 影响面 | 风险 | 验证 |
|---|---|---|---|---|
| R6 | 建立**跨仓 PASETO 校验契约文档 + 双方断言**：统一 `type`（`access`/`refresh`）+ 保留 `typ` 别名一个版本周期；撤销检查接口化 | 三仓各 1 个鉴权模块 + 1 份契约文档 | 中 | 三仓各自跑登录→刷新→登出→重放用例；club 侧新增 refresh 令牌拒绝用例 |
| R7 | `verify_ecosystem_token` 补 `type` 断言 + `aud` 断言 + 撤销回调 | `suoke.club/backend/shared/paseto_auth.py` | 中 | 用 suoke_life refresh 令牌换取 club token 必须 401 |
| R8 | A2A 方言收敛：`suoke_life` 增加 `metadata.session` 校验（可先 warn-only 灰度，再转强制）；i-home 增 `/a2a` JSON-RPC 适配层 | life `a2a_routes.py`、i-home `app/api/a2a.py` | 中-高 | 按 `SUOKE_AGENT_INTEROP_SPEC_V1.md` §3.1.1 全量对拍；club 现有 `test_a2a_handshake_http.py` 作为参照 |
| R9 | ATH 单源：把 scope 模型与 9 步状态机的对应关系写成一份映射文档，先做"术语对齐 + 能力矩阵"，不强行合并实现 | 文档 + 两侧 `ath_handshake` 注释 | 低 | 评审通过；两侧能力矩阵逐项可指认 |
| R10 | RBAC 角色映射表（`platform_role ↔ domain_role`），落在各仓 `config/` 或 `backend/contracts/` | 3 份小映射文件 | 低-中 | 生态 SSO 用例：life 13 角色 → club 6 角色 → i-home 5 角色的确定性映射 |

### 第 3 批（结构治理，需排期）

| ID | 目标 | 影响面 | 风险 | 验证 |
|---|---|---|---|---|
| R11 | `suoke.life` 拆分 `agents-service/api/v1/routes.py`（13.5k 行）为 `domain/` 子路由，按域切 | 单服务多文件 | 中 | `pytest functionai_services/node-ai-inference/agents-service/tests` 全绿 + 路由表快照比对 |
| R12 | `suoke.club` 把 `ai-agent-svc/index.py`（7.2k 行）按 A2A/MCP/技能/审计分层；为 `handler` 引入声明式路由表（`ROUTES` 单源） | 单服务多文件 | 中-高 | 227 条路由快照比对（method+path 不变）+ 全量测试 |
| R13 | i-home 拆 `app/api/agents.py`（3k 行）与 `app/main.py` 路由注册（改为按域聚合 router） | `app/api/`、`app/main.py` | 中 | 路由快照比对 + 2,648 用例不回归 |
| R14 | 消除 i-home service→api 反向依赖 | `agent_tool_registry.py` + `voice_realtime.py` | 中 | 依赖方向断言测试（禁止 `from app.api` in `app/services`） |
| R15 | life Flutter 技能表外置为资源/生成物（`lib/core/skills/*.dart` 各数千行） | `lib/core/skills/` | 中 | `flutter analyze` + 黄金用例 |
| R16 | i-home 定时触发器令牌轮换自动化 | 脚本 + 运维流程 | 中 | `python3 scripts/rotate_timer_token.py verify` |

---

## 6. 第一批适合动手的低风险改造项（5 项）

### R1 —— 让门禁真正生效（三仓，最高性价比）

**现状**：三仓 `git config core.hooksPath` 为空、`.git/hooks/pre-commit` 不存在（实测）。`suoke_life` 的 `.githooks/pre-commit`（敏感信息扫描）与 `.husky/pre-commit` 是死配置。

**做法**（每仓各一步，不动业务代码）：
1. `suoke_life`：新增 `make install-hooks` → `git config core.hooksPath .githooks`，并在 `.githooks/pre-commit` 末尾串联 `pre-commit run --hook-stage pre-commit`（或 `lefthook`）。
2. `i-home.life`：新增 `make install-hooks` → `pre-commit install`（`.pre-commit-config.yaml` 已就绪，含 flake8/mypy）。
3. `suoke.club`：`pre-commit install` + 在 `Makefile` 补 `install-hooks` 目标。

**风险**：低（只改 `.git` 配置与 Makefile 目标；钩子内容不变）。
**验证**：`git config --get core.hooksPath` 有值；故意提交一个含 `password = "xxx"` 的临时文件被拒；`git commit --allow-empty` 能过。

### R2 —— `suoke.club` 补最小后端门禁

**现状**：`Makefile` 仅 6 个 webapp E2E 目标；`.pre-commit-config.yaml` 无 flake8、无 pytest；GH Actions 不可用。
**做法**：`Makefile` 增 `lint-backend`（flake8 `--max-line-length=120 --max-complexity=15` 作用于 `backend/`）与 `test-backend`（`cd backend && python -m pytest tests/ -x -q`）；`.pre-commit-config.yaml` 追加 flake8 钩子（先 `exclude` 已知存量文件，按棘轮方式只拦新增）。
**风险**：低（新增目标，不改现有脚本；首跑必然有大量存量告警 → 用 baseline 文件方式只拦增量）。
**验证**：`make lint-backend`、`make test-backend` 均可执行并输出基线数字；文档记录首跑基线。

### R3 —— `suoke.club` `store.py` 生产守卫

**现状**：`_PG_MODE = os.environ.get("PG_MODE", "0") == "1"`，无生产判断；`infra/` 不注入该变量且 `ignore_changes`。
**做法**：`is_pg_mode()` 之外新增启动期断言——当 `ENV/prod`（或 `env == "prod"`）且 `_PG_MODE is False` 时 `raise RuntimeError`（与 `shared/db.py:3348-3351` 已有的"prod/PG_MODE=1 直接拒绝"同构，风格一致）。
**风险**：低-中（若生产确实未注入 `PG_MODE`，此改动会让服务**启动失败**——这正是期望行为，但需先确认生产实际值；建议先加"日志 + /health 暴露 `storage_mode`"一步，再加 fail-closed）。
**验证**：新增单测（`ENV=prod` + `PG_MODE` 缺省 → 抛错；`PG_MODE=1` → 正常）；`/health` 暴露 `storage_mode`；全量 `pytest backend/tests -x` 不回归。

### R4 —— `suoke.life` 清掉最后一个本地异常处理器桩

**现状**：`environmental-perception-service/app.py:87` 在 `except ImportError` 分支里定义 `def register_exception_handlers(app): return app`（以及 `fc_handler_error_body`、`normalize_fc_event_for_mangum` 桩），违反"禁止本地定义"硬约束，且是 SSOT 基线里 `local_exception_handlers: 1 (cap 1)` 的来源；更实质的问题是**导入失败时静默降级为不注册处理器**，错误体不再统一。
**做法**：把三个桩改为「记录日志 + `raise`」或「按 503 fail-closed 返回」，与 `medical-service` / `admin-service` 既有的加固测试断言保持一致（`tests/unit/test_v5381_hardening.py:273` 已有"禁止本地定义"的断言范式）。
**风险**：低（不改成功路径；异常路径从"静默"变"显式失败"，符合项目诚实降级原则）。
**验证**：`cd functionai_services/global-services/api-gateway && python -m pytest tests -q` 不受影响；`make error-body-ssot-verify` 中 `local_exception_handlers` 从 1 降到 0（需同步 `scripts/verify_error_body_ssot_baseline.py` 的 cap）；该服务自身 `tests/` 全绿。

### R5 —— 契约文档与事实对齐（零代码风险）

具体 4 处：
1. `suoke.club/CLAUDE.md:24` "10 个阿里云 FC 微服务" → 13（并在 `ECOSYSTEM_SUOKE_LIFE.md` 同步"9 个"与"suoke_life 55 个"）。
2. `i-home.life/CLAUDE.md:126` 的 `3114 passed` 与 `scripts/test_baseline.json` 的 `3105` 对齐（并在该 JSON 的 `updated_at` 说明里写清取数命令）。
3. `i-home.life/scripts/ohos-ready.sh:36` 的 `/Users/netsong/...` 改为 `$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)` 派生（对齐 `scripts/lib_compat.sh` 的 `get_project_root()`）。
4. `suoke.club` 补 `.fvmrc` 或明确 Flutter 版本基线与团队 Flutter 3.41.7 的差距（当前 `app/pubspec.yaml` 为 `sdk: ^3.4.0`）。

**风险**：低（文档 + 1 行脚本）。
**验证**：`grep -rn "/Users/netsong" i-home.life --include=*.sh` 为空；`make workflow-paths-verify`（life）不受影响；`suoke.club` 文档服务数与 `ls backend/*-svc` 一致。

---

## 7. 未确认项（需业务侧/运维侧确认后再排期）

1. **club 生产 `PG_MODE` 实际值**：`infra/` 不注入且 `ignore_changes`，只能从 FC 控制台/`/health` 确认。**这是 R3 的前置**。
2. **club `content-svc` 是否仍在服务**：无 Terraform 资源、无 HTTP 路由分支（`index.py` 仅 285 行），需确认是否为下线残留。
3. **club `SEC-001` / `SEC-002` / `AUTH-001` / `OPS-001` 当前修复状态**：台账有登记但未见关闭标记，需运维确认线上表现。
4. **i-home 米家真机链路是否可达**：`docs/reports/partner-franchise-tech-assessment-20260922.md:19` 指出的 `pool.get(ecosystem)` 不带凭据问题需代码级复核后再决定是否修改文档表述。
5. **life 三端前端（Flutter / web_app / miniapp）的权威端与下线计划**：影响 R15 和后续资源投放。
6. **`node-ai-inference/s.yaml` 与 `global-services/s.yaml` 两个聚合文件** 是否被 `batch_deploy_*.sh` 使用（若不使用，F-3 的实际缺口只有 5 个 exporter）。

---

## 附录：本次梳理所用关键命令

```bash
# 分支与工作区
git -C <repo> symbolic-ref -q HEAD && git -C <repo> status --porcelain
# 规模
wc -l app/api/*.py | sort -rn | head
grep -rhcE "^@router\.(get|post|put|patch|delete)" <repo>/app/api/*.py | awk '{s+=$1} END{print s}'
grep -cE 'if method == ".*" and path == ' backend/*-svc/index.py
# 门禁实测（suoke_life）
python3 scripts/check_error_code_registry.py
python3 scripts/verify_error_body_ssot_baseline.py
python3 scripts/check_fc_deploy_paths.py
python3 scripts/verify_intent_contract.py
python3 scripts/check_workflow_paths.py
python3 scripts/sync_shared_modules.py --verify
# 钩子状态
git -C <repo> config --get core.hooksPath; ls <repo>/.git/hooks/pre-commit
```
