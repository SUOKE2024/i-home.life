# 第二批改造派活清单（R6–R10）· 2026-12-15

> 依据：[baseline-survey-three-repos-20261215.md](file:///workspace/i-home.life-tdsjnqc3/docs/reports/baseline-survey-three-repos-20261215.md) §5 第 2 批
> 范围：**只含 R6–R10（契约收口）**，不含 R11–R16（结构治理）、不含 git push
> 使用方式：每个子项（R6.1、R6.2 …）即一张可派工单，含仓库、路径、改法、风险、验证、依赖
> 行号均为报告快照值，开发动手前用 `grep -n` 复核定位，勿按行号盲改

## 0. 总览与可执行性

| 子项 | 一句话 | 仓库 | 风险 | 现在能否执行 |
|---|---|---|---|---|
| R6.1 | 跨仓令牌契约文档（声明键/iss/aud/类型/撤销口径） | suoke.club（宿主）+ 另两仓引用 | 低 | ✅ 可直接执行 |
| R6.2 | 三仓验签侧同时接受 `typ` 与 `type`（双读，不双写） | 三仓各 1 文件 | 低 | ✅ 可直接执行 |
| R6.3 | 撤销状态跨仓查询接口化 | 三仓（需先定调用形态） | 中-高 | ⛔ 阻塞（见 §5 D-2、D-3） |
| R7.1 | `verify_ecosystem_token` 断言令牌类型为 access | suoke.club | 低-中 | ✅ 可直接执行 |
| R7.2 | `verify_ecosystem_token` 断言 `aud` | suoke.club | 中 | ⚠️ 半阻塞（先做影子校验，见 §5 D-4） |
| R7.3 | 生态 SSO 接入撤销检查 | suoke.club | 中-高 | ⛔ 阻塞（依赖 R6.3 + AUTH-001） |
| R8.1 | `suoke_life` A2A 补 `metadata.session` 影子校验（只记不拒） | suoke_life | 低-中 | ✅ 可直接执行 |
| R8.2 | `suoke_life` A2A session 强制（`SESSION_REQUIRED`） | suoke_life | 高 | ⛔ 阻塞（需灰度观察期 + 客户端排期） |
| R8.3 | `i-home` 增 `/a2a` JSON-RPC 适配层 | i-home.life | 中-高 | ⛔ 阻塞（协议归属需产品决策） |
| R9.1 | ATH 两套模型的能力矩阵 + 术语对照文档 | suoke.club + suoke_life | 低 | ✅ 可直接执行 |
| R9.2 | ATH 审计口径互指（i-home 治理审计章节引用矩阵） | i-home.life | 低 | ✅ 可直接执行 |
| R10.1 | 角色映射机制（配置 + resolver + 单测），默认最小权限 | 三仓 | 低-中 | ✅ 可直接执行 |
| R10.2 | 具体角色映射取值 | 三仓 | 中 | ⛔ 阻塞（需业务确认，见 §5 D-5） |

**建议派工顺序**：`R6.1 → R6.2 / R7.1 / R9.1 / R10.1（并行）→ R8.1 → R7.2 影子 → 观察 → R6.3 / R7.3 / R8.2 / R8.3 / R10.2`

---

## R6 · 跨仓 PASETO 校验契约单源

### R6.1 契约文档 + 机器可读契约文件

- **仓库**：`suoke.club` 为宿主（延续现有生态文档归口），另两仓只做引用不复制
- **路径**：
  - 扩写 [SUOKE_AGENT_INTEROP_SPEC_V1.md](file:///workspace/suoke.club-h4qmtgs4/SUOKE_AGENT_INTEROP_SPEC_V1.md) §2「身份对齐」→ 新增 §2.3「令牌声明契约」
  - 新增 `backend/contracts/ecosystem_token_contract.json`（该目录现只有 `TraceV1.sol`，正好承载契约件）
- **改法**（只写事实，不改代码）：
  1. 声明键矩阵：`suoke.life → {type:"access|refresh", typ:"at|rt"}`（双写）、`suoke.club → {typ}`、`i-home → {type}` + footer `{"typ":"rt"}`。明确**读取方必须双读**、写入方可保留别名一个版本周期。
  2. `iss` 白名单逐仓列明：`suoke-life-auth` / `i-home-auth` / club 自身签发者（club 侧现为 `_ECOSYSTEM_ISSUERS=("suoke-life-auth",)`，见 `backend/shared/paseto_auth.py:215`）。
  3. `aud` 现值：`suoke-life-app`（`auth-service/core/tokens.py:300`）、`i-home-app`（`app/auth/paseto_handler.py:338`）。
  4. TTL 与类型语义：i-home access 45min、life 由 auth-service 决定；refresh 不得当 access 用。
  5. 撤销语义：三仓 key 命名空间差异写清（见报告 §3.3 / §4 B-6），标注「当前不可跨仓查询，属已知缺口」。
- **风险**：低（纯文档 + 新 JSON，无运行时代码）
- **验证**：契约文件与三仓实际常量逐项对拍——club `grep -n "_ECOSYSTEM_ISSUERS\|expected_typ" backend/shared/paseto_auth.py`；life `grep -n '"type"\|"typ"\|"iss"\|"aud"' auth-service/core/tokens.py`；i-home `grep -n '"type"\|"iss"\|"aud"\|footer' app/auth/paseto_handler.py`，四组输出必须与契约 JSON 一致
- **依赖**：无

### R6.2 三仓验签侧双读 `typ` / `type`

- **仓库/路径（三处，各自独立 PR，互不阻塞）**：
  - `suoke.club/backend/shared/paseto_auth.py`（`verify_token` 现只读 `claims.get("typ")`，L145）
  - `suoke_life/functionai_services/shared/auth_client.py`（`verify_paseto_token` 现只读 `payload["type"]`，L804-922）
  - `i-home.life/app/auth/paseto_handler.py`（现只认 `type` + footer，L324-420 / L440-482）
- **改法**：每处抽一个 5 行内的私有 helper（如 `_token_type_of(claims)`），读取顺序 `claims.get("type") or claims.get("typ")`，再与期望值比对；**不改写入侧**（写入方的别名策略下一轮再收）。i-home 侧保留 footer `typ=rt` 判定不变（它是刷新令牌的强判据，不能退化为只读 claim）。
- **风险**：低（放宽而非收紧，不会让原本被拒的合法令牌继续被拒；唯一变化是原本会被拒的"另一端令牌"变为可读——这正是目的，但仍由 `iss` 白名单兜住来源）
- **验证**：
  - club：`cd backend && python -m pytest tests/ -q -k "paseto or auth"` 全绿；手写用例：仅带 `typ:"at"` 的令牌、仅带 `type:"access"` 的令牌都能通过
  - life：`cd functionai_services/shared && python -m pytest tests/test_auth_client.py -q`
  - i-home：`pytest tests -q -k "paseto or auth"`；新增 3 例（仅 `type` / 仅 `typ` / 两者冲突时以 `type` 为准）
- **依赖**：无（可与 R6.1 并行）

### R6.3 撤销状态跨仓查询接口化 ⛔

- **阻塞原因**：需先定"club 如何查 life 的撤销状态"的形态（见 §5 D-2、D-3），且 club 自身 access token 无法撤销（`KNOWN_ISSUES.md:287` AUTH-001）会让契约出现单向语义。
- **可先做的前置（不阻塞，属于 R6.1 的一部分）**：在契约文档中定型接口草案——`POST {auth_service}/internal/token/revocation/check {jti, user_id, iat}` → `{revoked: bool}`，调用方凭 `X-Suoke-Internal-Token`，失败按 fail-closed 拒绝（对齐"授权写入必须 fail-closed"）。
- **风险**：中-高（跨服务新增内网调用路径，若接错等价于全平台鉴权旁路——报告 §51.5 已记录该类事故）
- **验证（待解锁后）**：life 侧单测覆盖 revoked / not revoked / Redis 不可达三种；club 侧用"已登出的 life token"换取 club token 必须 401

---

## R7 · 生态 SSO 校验收口

### R7.1 `verify_ecosystem_token` 断言令牌类型

- **仓库/路径**：`suoke.club/backend/shared/paseto_auth.py:218-255`（函数现只把 `type` 回传，从不校验）
- **改法**：在 `iss` 校验之后加一步——取 `type`（走 R6.2 的双读 helper），**仅接受 `access` / `at`**，其余抛 `AuthError("ECOSYSTEM_TOKEN_TYPE_INVALID", ..., http=401)`；消费方 `backend/auth-svc/index.py:249-297`（`_ecosystem_suoke_life_login`）无需改动，它已在 `except paseto_auth.AuthError` 分支统一转错误响应。
- **风险**：低-中（会拒掉现存"用 refresh 令牌换会员令牌"的调用方；需先在 club 侧加访问日志统计 24h 内该分支命中量，无命中即直接上）
- **验证**：
  - 新增单测：用 life refresh 令牌调用 → 必须 401 且错误码为 `ECOSYSTEM_TOKEN_TYPE_INVALID`
  - 回归：`cd backend && python -m pytest tests/ -q -k "ecosystem"` 全绿
- **依赖**：R6.2（club 侧 helper）先合入，否则只带 `type` 的 life 令牌读不到类型

### R7.2 `aud` 断言 ⚠️（半阻塞：先影子）

- **仓库/路径**：同 R7.1 文件
- **改法（两阶段）**：
  1. **影子阶段（现在可做）**：解析 `aud` 并与 `("suoke-life-app",)` 比对，不一致只 `logger.warning` + 计入审计（`audit.ecosystem_call(..., detail="aud_mismatch")`），**不拒绝**。
  2. **强制阶段（需确认后）**：改为拒绝。
- **半阻塞原因**：需确认 suoke_life 是否存在不带 `aud` 的签发路径（M2M / 运维长效令牌），若存在则强制会误杀（见 §5 D-4）
- **风险**：中（强制阶段可能误杀合法 M2M 令牌）
- **验证**：影子阶段——`/health` 或审计日志中能查到 `aud_mismatch` 计数；强制阶段——用无 `aud` 令牌必须 401

### R7.3 生态 SSO 接入撤销检查 ⛔

- **阻塞原因**：完全依赖 R6.3；且 AUTH-001 未关闭前，只能单向（club 查 life），不能双向。
- **可先做**：在 `_ecosystem_suoke_life_login` 中预留调用点 + 配置开关（默认关，开启后 fail-closed），随 R6.3 一起验收。
- **风险**：中-高

---

## R8 · A2A 方言收敛

### R8.1 `suoke_life` A2A 补 `metadata.session` 影子校验

- **仓库/路径**：`suoke_life/functionai_services/node-ai-inference/agents-service/api/v1/a2a_routes.py:230-240`（`MessageSendRequest`）、`:920`（`params.metadata` 只取 `agent`/`prev_action_signature`）
- **改法**：在 `message/send` 处理里读取 `params.metadata.session`，**按情况进行三态记录**：`present` / `absent` / `invalid`，写入任务元数据与日志（如 `user_metadata["ath_session_state"]`），并在响应 `result.metadata` 中回显该字段，**不拒绝请求**。同时在模块 docstring 注明「对齐 `SUOKE_AGENT_INTEROP_SPEC_V1.md` §3.1.1，当前为影子期」。
- **风险**：低-中（纯观测，不改判定；注意不要把 `session` 混进 `user_metadata` 后再被下游当作用户输入回显——需显式白名单）
- **验证**：`cd functionai_services/node-ai-inference/agents-service && python -m pytest tests -q -k a2a` 全绿；新增 2 例（带 session / 不带 session）断言响应回显字段正确且 HTTP 均 200
- **依赖**：无

### R8.2 `suoke_life` session 强制 ⛔

- **阻塞原因**：强制会让所有现存 A2A 调用方（前端、club、生态伙伴）开始拿 `SESSION_REQUIRED`，需要 ①R8.1 影子数据证明调用方现状 ②客户端改造排期 ③开关灰度方案。
- **改法（解锁后）**：新增 config flag（如 `a2a_session_required`，默认 False），True 时缺 session 返回 JSON-RPC error `SESSION_REQUIRED`（错误码与 club 侧 `ATH_ALIGNMENT.md` §4.1 逐字一致）；同时把 `metadata.scope` 纳入同一闸门。
- **风险**：高（跨仓可用性）
- **验证**：开关关闭时 `-k a2a` 全绿；开启时全量生态联调通过；club 侧参照实现 `backend/tests/test_a2a_handshake_http.py`

### R8.3 `i-home` 增 `/a2a` JSON-RPC 适配层 ⛔

- **阻塞原因**：i-home 现有 `POST /api/a2a/tasks/send`（`app/api/a2a.py:88-122`）是自用 REST 契约 + `handshake_token` 可选；是否要对外提供 JSON-RPC、是否要与 club 的 `handshake/start|confirm` 对齐，属产品/生态定位决策，不是纯技术改造。
- **可先做（不阻塞）**：把 i-home 现有 A2A 能力（含 `_verify_task_handshake` 的四态 `verified/required_missing/absent/gate_disabled`）整理成一页能力清单，作为 R9.1 矩阵的 i-home 列。
- **风险**：中-高

---

## R9 · ATH 单源（先对齐，不合并实现）

### R9.1 ATH 能力矩阵 + 术语对照

- **仓库/路径**：
  - 新增 `suoke.club/docs/ATH_CAPABILITY_MATRIX.md`（club 已是 ATH 文档归口，见 `ATH_ALIGNMENT.md`）
  - `suoke_life/functionai_services/node-ai-inference/agents-service/core/ath_handshake.py` 模块 docstring 加一行指向该矩阵
- **改法**（文档，不动逻辑）：按报告 §4 B-3 的差异逐项列表——三方角色定义、凭据、scope 模型（club `{domain}.{action}` vs life 9 步状态机）、会话票据（club session receipt vs life 无）、吊销持久化（club DB 三表 vs life 进程内）、审计锚点。每行注「club 实现 / life 实现 / 是否等价 / 收敛建议」，并明确本轮**不合并实现**（合并成本远超收益）。
- **风险**：低
- **验证**：矩阵每行都能指到具体文件与函数；club `python3 backend/scripts/predeploy_ath_check.py --skip-external` 仍通过（证明确实没动实现）
- **依赖**：无

### R9.2 i-home 治理审计章节引用矩阵

- **仓库/路径**：`i-home.life/app/services/agent_governance_audit.py`（`ath_trust_layer` 章节）
- **改法**：只改审计输出里的说明文案/evidence 字符串，加一句「ATH 协议实现的跨仓能力矩阵见 club 仓 `docs/ATH_CAPABILITY_MATRIX.md`」；**不动 ATH1–5 检查逻辑**（`CLAUDE.md:68` 明确 OWASP 10 项与 ATH 5 项不得合并，既有测试断言 `total=10`）。
- **风险**：低
- **验证**：`pytest tests -q -k "governance or ath"` 全绿；`GET /api/admin/agent-governance-audit` 输出结构不变
- **依赖**：R9.1 产出文档后

---

## R10 · RBAC 角色映射

### R10.1 映射机制（配置 + resolver + 单测）

- **仓库/路径**：
  - `suoke.club/backend/contracts/role_mapping.json`（新建，与 R6.1 契约件同目录）
  - `suoke_life/config/role_mapping.json`（新建，对齐 `config/` 已有 24 个契约基线命名风格）
  - `i-home.life/config/role_mapping.json`（新建）
  - resolver 实现：club 放 `backend/shared/rbac.py` 旁（该文件已有 `normalize_role` / `perms_for`，L77-99）；life 放 `shared/auth_client.py` 的角色展开函数旁；i-home 放 `app/rbac.py`
- **改法**：JSON 结构 `{"<source_repo>": {"<source_role>": {"<target_repo>": "<target_role>", ...}}}`，**默认值恒为最小权限**（映射缺失 → 落到目标端只读角色，并在返回体标注 `role_mapping="fallback_min_privilege"`）。resolver 是纯函数（无 IO、无 DB），单测覆盖"缺失即降权、不得升权"。
- **风险**：低-中（新增配置与纯函数，未接入调用链前零影响；接入点只有 club 的 `_ECOSYSTEM_CLUB_ROLE` 一处）
- **验证**：三仓各加单测——`life admin → club 任意角色` 不得越权为 `operator`；缺失角色 → 最小权限且标注；`grep -rn "_ECOSYSTEM_CLUB_ROLE" backend/auth-svc/index.py` 处的硬编码改为读 resolver 后再跑 `pytest -k ecosystem`
- **依赖**：无（映射取值留空表 + 保守默认即可先合）

### R10.2 具体角色映射取值 ⛔

- **阻塞原因**：三套角色的业务语义不对齐（life 13 / club 6 / i-home 5），"life 的 doctor 在 club 应当是什么"属业务口径，架构侧只能给候选与红线（不得升权、医疗角色不得自动获得 operator）。
- **可先做**：R10.1 里先落"最小权限兜底"路径，业务确认后只改 JSON，不改代码。

---

## 5. 阻塞项与待确认信息（需业务/运维回答）

| 编号 | 待确认内容 | 阻塞谁 | 为什么必须先确认 |
|---|---|---|---|
| D-2 | 跨仓撤销查询的调用形态：直连 life auth-service 内网 / 经 api-gateway / 还是走 Redis 共享 | R6.3、R7.3 | 新增内网调用路径若配错即鉴权旁路（报告 §51.5 有前车之鉴） |
| D-3 | AUTH-001（club access token 无法撤销）是否本期修 | R6.3、R7.3 | 不修则契约只能是单向语义，必须写进文档免被误读为"已统一撤销" |
| D-4 | suoke_life 是否存在不带 `aud` 的签发路径（M2M / 运维长效令牌） | R7.2 强制阶段 | 有则强制会误杀合法令牌 |
| D-5 | life 13 角色 → club 6 角色 → i-home 5 角色的业务映射口径 | R10.2 | 属业务授权口径，架构不得单方决定 |
| D-6 | i-home 是否需要对外提供 A2A JSON-RPC / 是否加入 club 的 `handshake/start|confirm` 体系 | R8.3 | 生态定位决策 |
| D-7 | `suoke_life` A2A 现有外部调用方清单（谁在调 `POST /a2a`） | R8.2 灰度方案 | 决定 `a2a_session_required` 的默认值与切换窗口 |

> D-1（club 生产 `PG_MODE` 实际值）属第一批 R3 前置，本批不涉及。

---

## 6. 本轮统一约束

1. **不 push**：所有改动留在各自 `trae/agent-*` 分支工作区，不执行 `git push` / 不改远端。
2. **不碰运维与合规**：`infra/*.tf`、`scripts/deploy-*`、nginx 配置、`.env.production`、`assets/legal/`、`docs/compliance/` 一律不改。
3. **shared 改动必同步**：`suoke_life/functionai_services/shared/auth_client.py` 属 shared SSOT，改动后必须 `make sync-shared` 上传 OSS（本批 R6.2 会触及，是必做步骤而非可选）。
4. **契约三仓同改**：R6.2 / R10.1 涉及三仓，任一仓单独合入不构成"契约已统一"，DoD 需三仓同源。
5. **诚实标注**：影子期功能（R7.2 第一阶段、R8.1）必须在响应/日志中明确标注"未强制"，不得对外表述为"已按规范校验"。
6. **诊疗链路红线不变**：R6/R7 触及鉴权但不改判定语义；若某改动会波及 `GUARDRAIL_BLOCKLIST` 内模块（`auth`、`secrets_bootstrap` 等），需先评审再动手。

---

## 7. 派工建议（按仓切分，便于并行）

| 承接方 | 工单 | 说明 |
|---|---|---|
| club 后端 | R6.1、R7.1、R7.2(影子)、R9.1 主笔 | R6.1 是其余各项的输入，建议第一位做 |
| life 后端 | R6.2(life 侧)、R8.1、R9.1 分工、R10.1(life 侧) | shared 改动需带 `make sync-shared` |
| i-home 后端 | R6.2(i-home 侧)、R9.2、R10.1(i-home 侧) | 独立最小，可随时插入 |
| 架构侧 | R10.1 的 JSON schema 与"缺失即降权"红线、§5 待确认项推动 | 不写业务实现 |
