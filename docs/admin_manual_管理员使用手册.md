# 管理员使用手册 (Admin Manual)

> 本手册面向 **Agent Harness 管理员**,讲解如何结合 **Admin Console** + **AgentCore** 各组件完成智能家居 Agent 的全生命周期运维。
> 架构细节请参考 [`architecture-and-design.md`](./architecture-and-design.md)。

## 目录

1. [AgentCore 组件一览](#1-agentcore-组件一览)
2. [Agent 代码快速部署](#2-agent-代码快速部署)
3. [OAuth 用户账号接入](#3-oauth-用户账号接入)
   - [3.4 品牌管理员:分级管理](#34-品牌管理员分级管理2026-10-02-起)
4. [设备查询/控制的权限管控](#4-设备查询控制的权限管控)
   - [4.7 内容护栏:Gateway 上的 Guardrail 策略](#47-内容护栏gateway-上的-guardrail-策略2026-10-02-起)
5. [Agent 质量评估 (Evaluation)](#5-agent-质量评估-evaluation)
6. [自动化提示词与工具描述优化](#6-自动化提示词与工具描述优化)
7. [模型后训练 (Model Train)](#7-模型后训练-model-train)
8. [Skill 发布/审批/下发](#8-skill-发布审批下发)
9. [Session 调试与 Remote Shell](#9-session-调试与-remote-shell)
   - [9.5 Agents 页 —— 机队总览与逐个 Agent 治理](#95-agents-页--机队总览与逐个-agent-治理)
   - [9.6 场景联动与保存场景](#96-场景联动与保存场景)（含[场景即代码](#965-场景即代码导出--导入-json)、[JSON 模式](#966-结构化输出json-模式)、[委派进度与追踪](#968-委派时的进度提示)、[共享记忆](#969-跨-agent-共享记忆)、[示例提示词库](#9610-示例提示词库chatbot)）
10. [Agent 运维统计大屏与演示前数据准备](#10-agent-运维统计大屏与演示前数据准备)
11. [其他重要事项](#11-其他重要事项)
    - [11.11 A2A 目录为空:两个 namespace 各有一套 registry](#11-其他重要事项)

---

## 1. AgentCore 组件一览

| 组件 | 本方案中的作用 | Admin Console 对应入口 |
|------|---------------|----------------------|
| **Runtime** | 承载 Agent 代码。共 **11 个 Runtime**:`smarthome`(文本主 Agent)、`smarthomevoice`(语音)、`smarthome_bundles`(**仅** `ab-bundles` 模式的提示词变体,见下方注意)、以及 8 个 A2A 专家子 Agent | **Agents** / Sessions / Remote Shell / Prompt |
| **Runtime (A2A)** | 8 个独立子 Agent:设备控制、灯效、问答、任务管理(task-management)、实时场景联动(scene-sync)、安防、能耗、家电保养。走标准 A2A 协议(9000 端口、挂载 `/`),**携带调用者身份**访问同一个 Gateway;并**只读**共享同一份用户记忆(§9.6.9)| **Agents**(详情页可改各自 prompt) |
| **Gateway** | MCP Server,聚合设备控制、发现、KB 检索等 Lambda 工具;执行 Cedar 策略 | Tool Policy / Integration Registry |
| **Memory** | 短期会话 + 长期事实/偏好/摘要/情景 (**四种**内置策略全开) + **家庭画像**(自定义策略:成员与房间、设备昵称、明确说出的偏好和作息;不存个人信息和设备状态)。文字和语音按同一套规则召回(`shared/memory_recall.py`) | Memories(类型列 `household` 即家庭画像) |
| **Registry** | Skill/A2A 描述符托管 + 审批工作流。**审批已搬进 Admin Console**(§8.6) | Skills → "Add approved skill from AWS Agent Registry" |
| **Policy Engine** | Cedar 策略评估 (按平台 / 品牌 / 用户三层的 tool permit + 屏蔽用的 forbid + default-deny)。**用户点名执行已保存的场景时也走这条链**。另有 Guardrail 策略在 Gateway 上筛查 KB、Web Search 和 A2A 委派的内容(§4.7) | Tool Policy / 品牌;Guardrail 由脚本施加,控制台不管理 |
| **Identity** (Cognito) | 用户认证、`principal.id` 来源;`admin` 组 = 平台管理员,`brand-admin-<id>` 组 = 品牌管理员(§3.4) | Identity / Models / Tool Policy 的用户列表 |
| **Evaluator** | 对话质量打分、数据集评测 | Quality Evaluation 入口 |
| **Knowledge Base** (Bedrock KB + S3 Vectors) | RAG 检索,按 scope 元数据隔离 | Knowledge Base |
| **EventBridge Scheduler** | 只跑一条每 5 分钟的 A2A 授权对账任务(`smarthome-a2a-grant-sweep`)。**不再用来执行场景**:场景执行 Lambda 及其排程已移除(§9.6.2) | 子 Agent 策略 |

---

## 2. Agent 代码快速部署

### 2.1 一键部署流程

仓库提供 `deploy.sh` 串接 7 个子脚本 (`scripts/01-*` ~ `scripts/07-*`),核心路径:

```
04-cdk-deploy.sh       # CDK 部署常规 AWS 资源 (Cognito/Lambda/API GW/...)
06-deploy-agentcore.sh → setup-agentcore.py  # AgentCore 资源
07-seed-skills.sh      # 将 agent/skills/ 初始化为 __global__ 条目
```

### 2.2 AgentCore CLI (本方案使用的方式)

本方案使用新版 `agentcore` CLI 的项目模式(`agentcore create` + `agentcore add ...` + `agentcore deploy`),构建方式为 **CodeZip**(零 Docker,CLI 自动打包 Python 源代码进 CloudFormation 部署),运行时 `PYTHON_3_14`(见 `.agentcore-project/smarthome/agentcore/agentcore.json` 的 `build` / `runtimeVersion`)。`setup-agentcore.py` 实际执行的命令(在 `.agentcore-project/` 下):

```bash
agentcore create --name smarthome --template empty --skip-git   # 空工程(CLI 1.x)
agentcore add runtime --name smarthome --language python --protocol HTTP   # 自带代码的 runtime(CodeZip)
# setup-agentcore.py 随后把 agent/ 拷贝进 smarthome/app/smarthome/ 并改写 agentcore.json
agentcore add memory --name SmartHomeMemory \
  --strategies SEMANTIC,SUMMARIZATION,USER_PREFERENCE,EPISODIC  # 声明 Memory 资源
agentcore add gateway --name SmartHomeGateway --authorizer-type CUSTOM_JWT \
  --authorizer-configuration '{...}' --enable-semantic-search   # 创建 Gateway
agentcore add gateway-target --gateway SmartHomeGateway --target-configuration '{...}'  # 注册 Lambda 工具
agentcore deploy                                         # 构建 CFN stack 并发布
```

脚本要求 CLI >= 1.7.0。工程由 `scripts/agentcore_project.py` 创建,资源沿用 CLI 0.x 的命名
(`<工程>_<runtime>`,`agentcore.json` 里的 `migratedFrom`),所以用 0.x 部署过的环境和全新安装
得到的资源名一致。用 0.x 部署过的环境升级 CLI 后要先迁移一次:

```bash
./venv/bin/python scripts/migrate-agentcore-projects.py          # 只出计划
./venv/bin/python scripts/migrate-agentcore-projects.py --apply  # 逐个工程执行 agentcore migrate
```

迁移只改工程文件和栈里的逻辑 ID,不部署,但每个 runtime 会多出一个配置相同的版本(UPDATING 约 4.5 分钟),
refactor 偶发回滚时重跑同一条命令即可。细节、实测数据和排错见
[部署手册「AgentCore CLI 1.x」一节](agentcore-deploy-runbook.md#agentcore-cli-1x2026-12-18-起-实测版本-170)。

主 Agent 每次部署后,`restore-text-runtime-config.py` 还会核对工具网关的 Policy Engine 是否仍挂着:
CloudFormation 更新网关时会把它摘掉且不报错(同一节有说明)。

> 只改了 `agent/` 代码、想单独跑 `agentcore deploy` 时,必须先跑 `./venv/bin/python scripts/sync-agent-code.py`(详见 §2.5)。

`agentcore deploy` 会产出 CloudFormation stack `AgentCore-smarthome-default`,同时自动注入 `MEMORY_<NAME>_ID`、`AGENTCORE_GATEWAY_<NAME>_URL` 等环境变量。调用 Runtime 的公共 API 为 [`InvokeAgentRuntime`](https://docs.aws.amazon.com/bedrock-agentcore/latest/APIReference/API_InvokeAgentRuntime.html)(HTTP POST /invocations,payload ≤ 100 MB,支持流式)。

### 2.3 常见部署坑位 (已在 `setup-agentcore.py` 中解决)

- **boto3 版本**: Registry 等新 API 需要较新的 boto3,`01-install-deps.sh` 按其中的 `BOTO3_MIN`(当前 `1.43.67`)自动升级 venv。
- **环境变量被 deploy 覆盖**: `agentcore deploy` 会丢弃 `agentcore.json` 里自定义 env,必须 deploy 之后用 `update_agent_runtime` 再打补丁。
- **`requestHeaderAllowlist` 嵌套坑**: `get_agent_runtime` 返回顶层字段,`update_agent_runtime` 需要嵌入 `requestHeaderConfiguration`,round-trip 时若不改写会静默丢掉 `Authorization` 白名单,容器拿不到 token,每轮都被拒。
- **`UpdateAgentRuntime` 是整体覆盖(full PUT)**: 没传的字段会被清空。所以入站鉴权统一由 `scripts/runtime_inbound.py` 施加:把 `GetAgentRuntime` 返回的、`UpdateAgentRuntime` 接受的字段原样带回(按 SDK service model 判断),只改指定的部分;`verify_inbound` 再回读一遍,Runtime 不是 CUSTOM_JWT 或白名单里没有 `Authorization` 就让部署**失败** —— 「悄悄换回 AWS_IAM、改变了信任谁」必须是部署失败,而不是一次静默变更。
- **部署后 Session 仍跑旧代码**: `setup-agentcore.py` 会扫描 `smarthome-runtime-sessions` 表里记录的会话并调用 `StopRuntimeSession`,让新部署立即生效。Runtime 是 CUSTOM_JWT,连这个操作也拒绝 SigV4,所以脚本以管理员身份登录(密码运行时从 Secrets Manager 读,见 `scripts/admin_credentials.py`),用管理员的 bearer 去停。

### 2.4 重新部署的最小闭环

只改了 Python 代码? 只需:

```bash
bash scripts/06-deploy-agentcore.sh
```

它只重新走 `agentcore deploy` + env patch + session invalidate,不会动 Cognito/IoT/CDK。

### 2.5 ⚠️ 手动跑 `agentcore deploy` 时,前后这几条命令缺一不可

如果你绕过 `06-deploy-agentcore.sh`、自己进 `.agentcore-project/smarthome` 跑
`agentcore deploy`(改一行代码时很自然的做法),**必须**是这几步:

```bash
# 1. 必须先做 —— 否则部署的是旧代码,而且会报告成功
./venv/bin/python scripts/sync-agent-code.py          # 加 --check 只检测不修改

# 2. 部署
cd .agentcore-project/smarthome && agentcore deploy && cd -

# 3. 把 CLI 抹掉的配置补回去(env、CUSTOM_JWT、Authorization 白名单、/mnt/workspace),并回读校验
./venv/bin/python scripts/restore-text-runtime-config.py

# 4. A/B bundles 分支镜像主 runtime:同一份 CodeZip、同样的入站鉴权、env 只差 ENABLE_BUNDLE_HOOK
./venv/bin/python scripts/restore-text-runtime-config.py --bundles

# 5. 语音 runtime 指向刚部署的文本 CodeZip(入口 voice_agent.py),恢复 env 与入站鉴权
./venv/bin/python scripts/restore-text-runtime-config.py --voice
```

> ⚠️ **绝不要在语音项目(`.agentcore-project/voice-workdir/smarthomevoice/`)里跑 `agentcore deploy`。**
> 语音 runtime 现在跑的就是**文本** runtime 的 CodeZip,入口
> `["opentelemetry-instrument", "voice_agent.py"]`,由第 5 步设置。以前它从自己的 CLI 项目部署,
> 两件事都静默地坏了:`sync-agent-code.py --voice` 写的是一个不存在的目录
> (`.agentcore-project/smarthomevoice/`,实际在 `voice-workdir/` 下),所以语音那份拷贝好几个月没
> 更新过,缺 `a2a_groups`、`memory_actor`、`skill_policy`、`model_provider` 等模块;旧版 CLI 又把
> 那个项目的 `agentcore.json` 改写成 `runtimes: []` 加一个 `harnesses` 条目,在那里 deploy 不会更新
> runtime,还可能把它删掉。迁移到 CLI 1.x 之后这个项目是正常的 1.x 项目,但它的模板仍然和线上的语音
> runtime 不一致,在那里 deploy 会改掉代码包、生命周期和协议配置。只有完整 provision
> (`setup-agentcore.py`)会新建语音项目来创建 runtime。

**第 1 步为什么必须:** `.agentcore-project/smarthome/app/smarthome/` 是 `agent/` 的一份
**拷贝**,不是链接;只有 `setup-agentcore.py` 会刷新它,而 `agentcore deploy` 打包的就是
那个目录里现有的内容。所以「改 `agent/` → `agentcore deploy`」部署的是**上一次完整
provision 时的代码**,并且报告成功。

2026-08-11 就这么中过一次:两个功能都已提交、都「部署」了,runtime 也 READY 到了新版本,
但**两个功能都不在容器里** —— 那份拷贝已经五个小时没更新,连新文件都没有。当时所有症状
都指向别处,两个看起来都合理的判断全是错的(「专家 Agent 在无视 prompt」、「prompt
caching 在 AgentCore 上不生效」)。

`sync-agent-code.py --check` 在拷贝过期时 exit 1,可以挂进 CI 或部署脚本。手动排查:

```bash
diff -rq --exclude=tests --exclude=__pycache__ agent .agentcore-project/smarthome/app/smarthome
```

**第 3 步为什么必须:** `agentcore deploy` 会抹掉 CLI 不认识的环境变量、`protocolConfiguration`、
header allowlist 和 `/mnt/workspace` 挂载;如果 `agentcore.json` 没声明 JWT authorizer,还会把 runtime
打回 AWS_IAM(`setup-agentcore.py` 会在 `agentcore.json` 里声明它,部署时会保留)。白名单
里没有 `Authorization` 时,边缘会吃掉这个头,容器看不到身份,每一轮都被拒。脚本写回的变量是 7 个固定项(`AWS_REGION`、`MODEL_ID`、
`NOVA_SONIC_MODEL_ID`、`BYPASS_TOOL_CONSENT` 和三张表名)加上容器自验 token 用的
`COGNITO_USER_POOL_ID`、`COGNITO_APP_CLIENT_IDS`,以及按状态文件解析出的
`REGISTRY_ID`、`WEBSEARCH_GATEWAY_URL`、`MEMORY_STRATEGY_EPISODIC_ID`、`AGENTCORE_GATEWAY_ARN`
(以 `scripts/restore-text-runtime-config.py` 里的 `env_wanted` 为准;以前的 `A2A_COGNITO_*` / `A2A_M2M_*`
已随 m2m 模型删除)。**没有 `REGISTRY_ID` 时,编排器不会注册任何 `a2a_*` tool,而是自己回答所有专家
问题 —— 静默地。** 脚本结束时会打印本次补回了哪些变量,对一下即可;入站鉴权回读不符时脚本以非零退出。

**第 4、5 步为什么必须:** bundles 分支和语音 runtime 都不随文本 deploy 更新。以前 bundles 分支跑的是
和主 runtime 不同的 CodeZip,A/B 两臂差的就不只是提示词来源;语音 runtime 则一直停在那份过期拷贝上。
两条都会回读入站鉴权。

> ⚠️ **还有一个独立的坑:热容器会继续跑旧代码。** runtime 在 06:36 更新完,06:38 的一轮
> 请求仍然执行的是上一个版本。所以部署后测试前,先换一个**全新的**
> `runtimeSessionId` 拿到冷容器,再据此下结论。`setup-agentcore.py` 会停掉 DynamoDB 里
> 记录的会话,单独跑 `agentcore deploy` 不会。

---

## 3. OAuth 用户账号接入

> **术语澄清**: AWS 还提供了一项独立服务 [**AgentCore Identity**](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/identity.html)(Token Vault + Credential Provider + 2LO/3LO OAuth,可接 GitHub/Slack/Salesforce 等)。本方案的 inbound auth 使用 Cognito User Pool,**未启用 AgentCore Identity 的 outbound token 保管**(因为智能家居场景没有第三方 OAuth 资源调用需求)。未来若要接入外部 SaaS,应当在此替换为 AgentCore Identity。

### 3.1 全链路身份传递

```
① Cognito User Pool (email+password)
       │ idToken
       │ HTTP: Authorization: Bearer <idToken>
       │ WebSocket(语音): 子协议 ["base64UrlBearerAuthorization.<b64url token>", "base64UrlBearerAuthorization"]
       ▼
② AgentCore Runtime (AUTH=CUSTOM_JWT)
       │ 边缘验签: discoveryUrl = User Pool, allowedAudience = app client id
       │ requestHeaderAllowlist = ["Authorization"] → token 进入容器
       ▼
③ Agent 代码 (agent/caller.py) 再验一次 token (JWKS / iss / aud / token_use=id / exp)
       │ 身份只取自 token (email,否则 sub);请求体里的 userId 被忽略
       │ 会话绑定到第一个验证通过的 sub (agent/session_guard.py)
       ▼
④ 同一个 token 作为 Bearer 发给 Gateway
       ▼
⑤ AgentCore Gateway (AUTH=CUSTOM_JWT) → Cedar 按 principal.id 与 brand tag 评估;
       │ 按用户分区的工具(含 KB)另有 forbid: user_id 必须等于 token 的 sub
       ▼
⑥ Lambda Target / Knowledge Base (按 sub 分区;品牌由 Lambda 从服务端绑定读取,
                                 决定设备目录与 KB 文档范围)
```

### 3.2 用户 ID 在不同层的形态

| 位置 | 字段 | 示例 |
|------|------|------|
| Runtime `Authorization` | Cognito idToken (Bearer) | `eyJraWQi...` |
| Agent actor_id | token 的 `brand` claim + `sub`:`{brand}_{sub}`(没有 brand 就没有记忆) | `aws-a_78d153c0-7011-...` |
| Runtime Session Header | `X-Amzn-Bedrock-AgentCore-Runtime-Session-Id` | `user-session-<随机 UUID>`,每次登录一个 |
| Memory actor_id (sanitize 后) | 不合法字符替换为 `_`(以前按 email,2026-10-02 起按 `{brand}_{sub}`) | `aws-a_78d153c0-7011-...` |
| Cedar principal.id | Cognito `sub` UUID | `78d153c0-7011-...` |
| 品牌(配置的中间层) | idToken 的 `brand` claim,由 pre-token 触发器按服务端绑定写入,请求里无法指定 | `aws-b` → 读 `__brand_aws-b__` 这一层 |
| KB metadata filter | sub + 服务端绑定的品牌(2026-10-02 之前是 email) | `scope = platform` OR (`scope = brand` AND `brand = aws-b`) OR (`scope = user` AND `owner = <sub>`) |

**为什么 Runtime 和 Gateway 都用 CUSTOM_JWT?**
2026-10-02 之前 Runtime 是 AWS_IAM:当时 `/ws` 上的 CUSTOM_JWT 握手在边缘报 HTTP 424,于是浏览器用 Identity Pool 凭证做 SigV4,idToken 走自定义 header `X-Amzn-Bedrock-AgentCore-Runtime-Custom-AuthToken`。那种模式下边缘只检查调用方有没有 Identity Pool 凭证,而身份取自请求体的 `userId` —— 任何登录用户写上别人的邮箱,就能读到别人的记忆和设置。在 platform V2 上重测:`/invocations` 和 `/ws` 都能用 JWT(浏览器 WebSocket 用上面的子协议传 token),424 没有复现,新会话握手延迟与 SigV4 相同(约 2.1–2.6s)。

几条容易配错的细节:
- 用 `allowedAudience`,**不要**用 `allowedClients`:idToken 只在 `aud` 里带 app client id,没有 `client_id`;两个都配时每个 token 都过不去。
- `requestHeaderAllowlist` 必须是 `["Authorization"]`,否则边缘会吃掉这个头,容器拿不到身份。
- Runtime 是 CUSTOM_JWT 之后,**所有** runtime 操作都拒绝 SigV4(`Authorization method mismatch`),包括 `InvokeAgentRuntimeCommand` 和 `StopRuntimeSession`。所以 Remote Shell、Admin API 的 Stop、部署脚本停会话都用 bearer。浏览器里只有 Browser 工具的接管控制(`UpdateBrowserStream`)还用 Identity Pool 的 SigV4 —— 它不是 runtime。
- 容器仍会读旧的自定义 header 作为兜底(万一回滚到 AWS_IAM),并且同样验签。

> [官方约束](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/runtime-header-allowlist.html): `requestHeaderAllowlist` 仅接受名称匹配正则 `(Authorization|X-Amzn-Bedrock-AgentCore-Runtime-Custom-[a-zA-Z0-9-]+)` 的头,最多 20 个,每个 header 总大小 ≤ 4 KB。

> **会话 id 为什么是随机的。** AgentCore 不把 `runtimeSessionId` 和用户绑定 —— 实测用户 B 的有效 token
> 可以调用、在里面执行命令、停掉用户 A 的会话。`agent/session_guard.py` 把会话绑定到第一个验证通过的
> `sub`(内存 + `/mnt/workspace/.session-owner` 标记文件,stop/resume 后仍在),第二个用户会被拒;但它
> 保护不了 `InvokeAgentRuntimeCommand`(直接在 microVM 里起 shell,不进我们的进程),所以 Chatbot
> 的会话 id 改成了随机的 `user-session-<crypto.randomUUID()>`,不再是可猜的 `user-session-{sub}-{时间戳}`。

### 3.3 管理员动作

用户管理集中在 **Admin Console → Build → Identity** 页(2026-07-29 从 Overview 收敛过来):

- **新增用户**: 终端用户可在 Chatbot 自助注册(`AllowAdminCreateUserOnly=false`,邮箱验证),注册时按所用 app client 绑定到对应品牌;管理员也可在 Identity 页点 `+ Add User`,选一个品牌(默认 `aws-a`;品牌不存在直接 400,不会先建出用户),系统生成一次性显示的永久密码(不发邀请邮件)并把用户绑定到该品牌。绑定只写一次(`brands.bind` 不会改动已有绑定,控制台里创建后也改不了),所以品牌要在创建时选对。绑定失败不会回滚用户(密码已经发出),响应里带 `brandError`、`brand` 为空,这时用户没有品牌 claim。用户表有 **品牌** 列,"未绑定"单独显示 —— 未绑定的用户只拿平台层和用户层。
- **平台管理员账号**: `admin@smarthome.local`,密码由 Secrets Manager 生成(`smarthome/admin-password`,JSON `{username, password}`,专用 KMS 密钥并开启轮换),不再是栈里的常量,也不再是 CloudFormation 输出(输出 `AdminPasswordSecretArn` 取代了 `AdminPassword`)。首次登录在 Secrets Manager 控制台查看,或 `aws secretsmanager get-secret-value --secret-id smarthome/admin-password --query SecretString --output text` 取 `password` 字段。bootstrap 自定义资源(`cdk/lambda/admin-bootstrap`)在 Create 和 Update 时都会把这个密码设为永久密码,所以老部署在下一次 `cdk deploy` 后旧的固定密码即失效。需要以管理员身份登录的脚本经 `scripts/admin_credentials.py` 在运行时读取(先看 `SMARTHOME_ADMIN_PASSWORD`,否则读 secret),从不打印。
- **授予 / 撤销 admin 权限**: Identity 页每行的 `Make Admin` / `Remove Admin` 按钮,或在 Cognito 控制台改 `admin` 组。Admin Console 登录时校验 `cognito:groups` 声明;Admin API 在服务端按**精确组名**判断(`caller_groups`)。以前是对整串 claim 做子串匹配(`"admin" in groups`),名字里含 "admin" 的任何组都会被当成平台管理员。
- **设为品牌管理员**: Identity 页的 **品牌管理员** 列(只有平台管理员看得到)→ `编辑` → 勾选品牌 → 保存。品牌管理员只管自己品牌的用户、配置、知识库和大屏,见 §3.4。
- **删除用户**: Identity 页 `Delete`(带确认弹窗)。用户相关数据(技能、记忆、KB 文档)会被遗留但不删除。
- **自我保护**: 不能对自己降权或删除自己,这两个按钮会置灰。

> **新用户的工具来自品牌层,不再写按用户的授权行。** 自助注册和管理员新建都一样:用户从第一个 token 起就拿到其品牌在 `__brand_<id>__` 这一行允许的工具(§4.5;迁移脚本给每个品牌写入了主 Gateway 的工具,§4.1)。PostConfirmation 触发器(`smarthome-user-init`)现在只做一件事:按注册所用的 app client 绑定品牌(2026-10-02 起不再建 `<email>/` KB 目录,用户文档在第一次上传时出现在 `users/<sub>/` 下,§11.1);它不再给新用户写 `__permissions__`、也不再重建 Cedar 策略。它只在**自助注册**时触发,`AdminCreateUser` 不触发,所以管理员新建用户时由 Admin API 自己绑定品牌。某个用户要比品牌多或少一个工具,才需要去 **Tool Policy** 给他单独设"允许 / 屏蔽",并按 §4.2 的方法复核 Cedar 策略状态。

### 3.4 品牌管理员:分级管理(2026-10-02 起)

一个品牌可以交给不是平台管理员的人来管。角色在每个请求里从已验证 token 的 `cognito:groups` 按**精确组名**解析一次
(`cdk/lambda/admin-api/admin_roles.py`):

| 角色 | 组 | 能访问 |
|---|---|---|
| 平台管理员 | `admin` | 全部路由,和以前一样;同一账号另有 `brand-admin-*` 组时仍按平台管理员算 |
| 品牌管理员 | 一个或多个 `brand-admin-<id>`,且 `<id>` 是注册表里 ACTIVE 的品牌 | 只有白名单里的路由,且只对自己的品牌 |
| 其他 | 其余 | 只有自助路由(聊天记录、反馈、浏览器 / 代码会话、自己的入口环境),和以前一样 |

品牌不再 active 时,它的 `brand-admin-*` 组什么都不给(返回 `Forbidden: admin group required`);读不到注册表时返回
503 `BrandRegistryUnavailable`,不会把人悄悄降级。

**怎么设**:平台管理员在 **Build → Identity** 的 **品牌管理员** 列点 `编辑`,在弹窗里选品牌后保存
(`POST /users {action: "set-brand-admin", userId, brands}`)。它补上缺的 `brand-admin-<id>` 组(组不存在就先建),
移除其他 active 品牌的组,`admin` 组和其他组不动;清空所有品牌即撤销该角色。**用户下次登录或刷新 token 后生效。**
用户列表里每个人带 `adminRole`(`platform` / `brand` / 空)和 `adminBrands`。

**品牌管理员应当是未绑定品牌的平台账号。** 绑定到其他品牌的账号经平台 app client(AWS-A 的)登录 Admin Console 时,
会被 pre-authentication 触发器拒掉。`setup-brands.py` 不给 `brand-admin-*` 组成员写绑定,编辑弹窗也会提示所选用户
已绑定品牌,但系统**不强制**这一点。

**能做什么**(只限自己的品牌):

| 范围 | 品牌管理员可以 | 只有平台管理员可以 |
|---|---|---|
| 品牌 | `GET /brands` 只返回自己的品牌;改本品牌的 **设备** | **配额与预算**:页面只读,`PUT /brands` 带 `quota` / `tokenBudgetMonthly` 返回 403 |
| 用户 | 列出、新建(自动绑到自己的品牌)、删除本品牌的用户 | 其他品牌的用户;删除管理员账号;Make / Remove Admin;设品牌管理员 |
| 配置层(Skill、提示词、模型、工具与子 Agent 授权、Skill 关闭列表、入口环境) | 读写本品牌层和本品牌用户的那一层;**只读**平台层 `__global__`(品牌继承它,品牌页把它和品牌自己的设置并排显示) | 任何写 `__global__` 的操作 |
| 知识库 | `brand:<本品牌>` 和 `user:<本品牌用户>` 两种范围的列出、上传、删除;同步(同步针对整个知识库,所有品牌的文档一起重新索引) | `platform` 范围和未迁移的文档 |
| 运维大屏 | 固定为自己的品牌(请求别的品牌也返回自己的) | 健康度、评测、A/B、发布状态四块不返回,TTFT 百分位为空,`omittedPanels` 说明原因 |
| 记忆、会话 | 本品牌用户的记忆和会话,可以 Stop 这些会话 | 其他人的 |
| Registry 与场景(`/registry/*`)、Optimization 与 A/B(`/optimization/*`) | (无) | 全部 |

被拒时返回 403:`{"error": "Forbidden for a brand administrator: <原因>", "role": "brand-admin", "brands": [...]}`。
目标查不清(目录读失败、一个邮箱对应多个用户等)一律 403,不会放行。

**控制台里看到什么**:左侧导航只剩 Overview、Models、Skills、Prompt、Tool Policy、子 Agent 策略、品牌、Memories、
Knowledge Base、Identity、Sessions,其余页面隐藏;范围和用户下拉只列自己的品牌及其用户,页面默认打开在自己的品牌上;
顶栏显示"品牌管理员:<品牌>"。控制台的角色判断只用于显示,每条路由都由服务端执行。

**白名单只有一处声明**:`admin_roles.py` 的 `BRAND_ADMIN_ROUTES` 覆盖 `_dispatch_admin` 服务的每条路由,每条带目标
校验。`cdk/lambda/admin-api/tests/test_brand_admin_routes.py` 从分发代码里枚举全部路由,有一条没在表里登记就失败,
所以新增 Admin API 路由时必须在表里给出决定。

**2026-10-02 实测**(浏览器和 API,以 AWS-B 的品牌管理员 `e2e-brandadmin-b` 登录):导航只显示白名单内的页面;
Identity 只列出 AWS-B 的用户;`GET /brands` 只返回 `aws-b`;AWS-A 用户的设置和工具授权、写 AWS-A 品牌层、写平台层、
`PUT` 自己品牌的配额、Registry 全部返回 403;大屏请求 `aws-a` 返回的是 `aws-b`,平台级面板被省略。

---

## 4. 设备查询/控制的权限管控

### 4.1 Cedar + Policy Engine (ENFORCE 模式)

Gateway 启用 Policy Engine。工具授权分三层存在 `__permissions__` 行里:平台 `__global__`(只有 `allowedTools`)、品牌 `__brand_<id>__` 和用户 `<sub>`(各有 `allowedTools` / `deniedTools`)。`shared/tool_grants.py` 把所有层编译成每个**工具**最多两条策略:

- `ToolPolicy_<工具>`(permit):平台允许,**或**调用方 token 的 `brand` tag 是允许它的品牌,**或**调用方的 sub 在允许它的用户里;
- `ToolBlock_<工具>`(forbid):调用方的品牌或调用方本人屏蔽了它。

最终 = 任一层允许 − 品牌或用户屏蔽。Cedar 里 forbid 优先,所以**品牌屏蔽的工具,用户自己的允许也恢复不了**。没有任何一层允许 = 没有 permit = 默认拒绝(工具对用户不可见)。

```cedar
permit(principal, action == AgentCore::Action::"SmartHomeDeviceControl___control_device",
       resource == AgentCore::Gateway::"arn:aws:bedrock-agentcore:...:gateway/{id}") when {
  (principal is AgentCore::OAuthUser) ||                                    // 平台允许
  ((principal is AgentCore::OAuthUser) && principal.hasTag("brand") &&
     (principal.getTag("brand") == "aws-a")) ||                             // 品牌允许
  (((principal is AgentCore::OAuthUser) || (principal is AgentCore::IamEntity)) &&
     ((principal.id) == "sub-uuid-alice"))                                  // 用户允许
};
forbid(principal is AgentCore::OAuthUser, action == ..., resource == ...) when {
  (principal.hasTag("brand") && (principal.getTag("brand") == "aws-b")) || // 品牌屏蔽
  ((principal.id) == "sub-uuid-bob")                                        // 用户屏蔽
};
```

每个子句只在有对应行时出现。2026-10-02 在线上实测了两件事:Cedar 能以 tag 读到自定义的 `brand` claim(`getTag("brand")` 匹配上 AWS-B 的 token,值不对就匹配不上);被 forbid 屏蔽的工具 Gateway 的 `tools/list` 里**不出现**,模型根本看不到它。

**从"只有按用户授权"迁到三层,不改变任何人的权限**:`scripts/migrate-tool-grants-to-layers.py`(默认只出报告,`--apply` 才写)。它给注册表里还没授权任何工具的品牌写入主 Gateway 的工具(当前 6 个;`WebSearch` 在 us-east-1 的 Gateway 上,仍按用户授权),再给绑定到这些品牌、但手里少了其中某些工具的用户逐个写**显式屏蔽**(没有授权行的用户就写一行屏蔽全部),`allowedTools` 一个不动,未绑定品牌的用户不碰。它会算出每个用户迁移前后的有效工具集,只要有一个人会变就拒绝 `--apply`。参考部署上报告是 30 个用户没有授权行、8 个用户是收窄过的集合。`--apply` 的顺序是先写用户屏蔽和 `ToolBlock_*`,再写品牌行和 `ToolPolicy_*`,最后逐条回读;可重复跑。**什么时候跑**见[部署手册 §0](agentcore-deploy-runbook.md#0-环境准备-演示前-10-分钟做完)。

**permit 只管「谁能调这个工具」,不管「调谁的设备」。** 设备和 KB 的 Lambda 按 `user_id` 参数分区;
Agent 会从已验证的 token 注入它、不让模型看见,但这只挡住了模型 —— 持有工具授权和有效 token 的用户
可以绕过 Agent 直接调 Gateway 的 MCP 端点,填别人的 `sub`。所以每个按用户分区的工具
(`control_device`、`discover_devices`、`query_device_state`、`query_sensor_history`、
`query_knowledge_base`)还各有一条 forbid(策略名 `UserIdBinding_<工具>`,`scripts/tool_binding.py`),
forbid 优先于任何 permit,所以不用动上面的 permit:

```cedar
forbid(principal is AgentCore::OAuthUser, action == <工具>, resource == <gateway>)
unless { context.input has user_id && context.input.user_id == principal.id };
```

KB 也是这一条(2026-10-02 起)。之前 KB 按 email 分区,比较的是 token 的 `email` tag;email 在品牌之间不唯一,文档改成按 sub 归属(§11.1),现在没有任何工具按 email 绑定。

- **`user_id` 必须在工具的 Gateway `inputSchema` 里声明。** 不声明 Cedar 就看不见这个参数,策略照样
  ACTIVE,却会拒掉所有调用(包括本人的)—— 实测如此。模型仍然看不到它:文本侧包了 wrapper,语音侧从
  spec 里删掉,子 Agent 的 `tools.py` 签名有 AST 测试把关。
- **`has` 判断必须写**,否则 `CreatePolicy` 直接失败。
- 实测:本人 `sub` 放行;别人的 `sub`、缺 `user_id`、别人的 email 都被拒,报
  `Policy evaluation denied due to UserIdBinding_...`;每次调用约多 45 ms。先 LOG_ONLY 观察、再切 ACTIVE。
- 重新施加:`python scripts/setup-agentcore.py --only-tool-binding [--log-only]`(先改 schema 再建 forbid)。
  它依赖 policy engine,而 engine 是第一次经 Admin API 保存工具授权时才挂上的;全新部署时完整 setup 只会大声
  告警,要等第一次在 Tool Policy 或品牌页保存工具授权之后再跑一次。用户注册不再挂 engine:注册已经不写工具授权了。

### 4.2 C 端用户权限配置(运维管理员操作路径)

**场景**: 新增用户 `carol@example.com`(品牌 AWS-A,品牌层允许全部设备工具),**不允许她控制设备**。

1. 登录 **Admin Console → Tool Policy**(旧称 Tool Access,同一页面)。整个品牌的默认在 **Build → 品牌 → 工具** 里改;平台默认(对所有已登录用户)在本页的 **平台默认(所有用户)** 按钮里改。
2. 在用户表格找到 Carol(表里有 **品牌** 列),点击 `Edit`。
3. 每个工具三种状态:**继承**(本层不表态,沿用平台和品牌的决定)/ **允许** / **屏蔽**。旁边一列显示继承来的结果(平台、她的品牌各自怎么说),**最终结果**一列显示保存后她实际能不能用、由哪一层决定。把 `control_device` 设成 **屏蔽**,其余保持继承。
4. 点击保存。Admin Lambda 会:
   - 把 Carol 这一层写入 DynamoDB (`{cognitoSub}/__permissions__` 的 `deniedTools`);
   - 只重建这一层变化了的工具(这里是 `control_device` 的 `ToolBlock_` forbid),外加上次没落成 ACTIVE 的策略;
   - 轮询每条写过的策略,直到它稳定。有任何一条不是 ACTIVE 就返回 **409** 并列出 `failedPolicies`,页面会把失败的工具一直显示着,而不是报成功;授权行已保存,原样再保存一次就是重试。
5. **Mode Toggle**: Policy Engine 有 `ENFORCE` / `LOG_ONLY` 两档。调试时切到 LOG_ONLY 观察命中情况,正式切回 ENFORCE。

> 品牌层的**屏蔽**在用户页上撤不掉(forbid 优先)。要给某个用户放开品牌屏蔽的工具,只能改品牌层。页面算出的"最终结果"和 API 返回的 `effective` 不一致时会直接告警,以 API 为准。

> **每个 Gateway 工具旁边会列出"谁在用它"。** 撤销一个工具的影响面不止聊天:撤掉 `control_device` 会同时停掉该用户的聊天指令(包括点名执行已保存的场景)、灯效子 Agent 和设备控制子 Agent。这一列是从各 Agent 自己声明的工具清单生成的(子 Agent 的 `tools.py` 里的 `WANTED`,主 Agent 的 `scoped_suffixes`),不是手写的表 —— 手写的表会在某个 Agent 改工具时**静默过期**,页面照样渲染,只是答案错了。
>
> | Gateway 工具 | 使用者 |
> |---|---|
> | `control_device` | `smarthome`、`sha2adevice`、`sha2alight` |
> | `discover_devices` | `smarthome`、`sha2adevice`、`sha2alight` |
> | `query_device_state` | `smarthome`、`sha2adevice`、`sha2alight` |
> | `query_sensor_history` | `smarthome`、`sha2adevice` |
> | `query_knowledge_base` | `smarthome`、`sha2aqa` |
> | `navigate_to_page` | `smarthome` |
>
> **已保存的场景受同一套授权约束** —— 这是刻意设计的,不是副作用。场景编排子 Agent 完全没有设备权限,场景的动作由主 Agent 以当前登录用户的身份逐条调用 `control_device`,所以撤销 `control_device` 之后该用户也无法再执行自己保存的场景。场景不会自动执行,不存在另一条需要单独管控的执行路径(§9.6)。

> **⚠️ 保存成功不等于授权生效 —— 一定要复核策略状态。**
>
> **症状**:保存返回 200,但该用户的 Agent 回"抱歉,这超出我的知识范围" —— 策略落在了 `UPDATE_FAILED`,Gateway 对他返回 0 个工具,全链路没有任何报错。机制(为什么 200 不代表 attach 成功、为什么连 `DenyDecisions` 都是 0)见架构文档 [§9.5](architecture-and-design.md#95-per-user-tool-permission-management)。现在 Admin API 会自己轮询并在失败时返回 409,但轮询只有 20 秒,超时仍在 `UPDATING` 的策略照样要按下面的方法复核。
>
> 复核方法(授权后等约 75 秒,`UPDATING` 是正常中间态,`UPDATE_FAILED` 不是):
>
> ```bash
> python3 - <<'PY'
> import boto3
> c = boto3.client('bedrock-agentcore-control', region_name='us-west-2')
> PE = 'SmartHomeUserPermissions-xxxxx'   # 换成实际 policyEngineId
> for p in c.list_policies(policyEngineId=PE)['policies']:
>     f = c.get_policy(policyEngineId=PE, policyId=p['policyId'])
>     print(p['name'], f['status'], f.get('statusReasons'))
> PY
> ```
>
> 若看到 `Insufficient permissions to call gateway`,说明 admin Lambda 的 role 缺 `bedrock-agentcore:InvokeGateway`(2026-08-02 已在 CDK 中修复;历史部署需重新 `cdk deploy`)。修好后对受影响用户重新保存一次权限即可。
>
> 另外:**`tools/list` 不是可靠的排查手段** —— 它对策略已 ACTIVE、且实际能正常用工具的用户仍会间歇返回空列表。权威判断只能是真实发一次对话(例如让 Agent 开风扇)。

### 4.3 试用与演示

`Tool Policy` 每行有 **Demo Links** 列,一键跳 `chatbot?username=carol@example.com`(已预填邮箱),管理员只需输入密码即可模拟该用户体验。

### 4.4 生产落地建议

- **按群体授权 vs 按用户授权**: 工具 permit 已经按品牌授权了(读 `brand` tag,§4.1),一个品牌只占一个子句,不随用户数增长;按用户的子句只剩个别例外,单策略上限 153KB / ~3800 个 `principal.id`。要再按别的组授权,Cedar 能以**字符串 tag** 的形式读 JWT claim(2026-10-02 实测):`principal.hasTag("cognito:groups") && principal.getTag("cognito:groups") like "*\"family\"*"`。tag 的值是紧凑 JSON 文本,所以组名两边要带引号,才能区分 `family` 和 `family.x`;`email`、`token_use`、`brand` 同理。属性写法(`principal.groups`)不可用 —— 2026-08-15 那次只测了这种写法,于是得出了「Cedar 读不到 `cognito:groups`」的错误结论。
- **变更审计**: DynamoDB 更新时应开启 Stream + 写 CloudTrail,避免单点修改无迹可寻。

### 4.5 三层授权与收回(平台 / 品牌 / 用户)

每个可配置对象都按**平台(`__global__`)→ 品牌(`__brand_<id>__`)→ 用户(`<sub>`)**三层叠加,层名统一定义在
`shared/config_layers.py`。品牌只取自已验证 token 的 `brand` claim(pre-token 触发器按服务端绑定写入),没有品牌
claim 的用户只读平台层和用户层。各对象的合并规则不同:

| 对象 | 合并规则 | 平台 / 用户入口 | 品牌入口 |
|------|---------|----------------|---------|
| Skill | 并集,同名时更具体的一层覆盖;`__x__` 这类保留行不会被当成 Skill | Build → Skills(scope 选平台或用户) | Skills 页 scope 选品牌 |
| Skill 关闭列表 `__skill_policy__` | 品牌列表 ∪ 用户列表,在合并之后扣除(`agent/skill_policy.py`)。品牌关掉的平台 Skill,用户设置**恢复不了**;平台层没有列表(400),不要的平台 Skill 直接删。携带工具的 Skill(`browser-use` → `browse_web`、`code-interpreter` → `execute_python`,以及声明了 `http_request` / `file_write` 的 Skill)关闭后工具一并收回,下一轮对话生效 | Skills 页 scope 选该用户 → "该用户继承的平台和品牌 Skill" 开关 | 品牌 → 平台 Skill |
| 文字模型 `__settings__` | 用户 > 品牌 > 平台 > Agent 环境变量 `MODEL_ID` | Build → Models | 品牌 → 模型 |
| 提示词 `__prompt_<type>__`(文字、语音、每个子 Agent) | 平台**替换**内置提示词;品牌人设、用户追加内容依次**追加**,永远不替换内置提示词 | Prompt 页 / Agents 详情页 | 同一页 scope 选品牌,或 品牌 → 人设 |
| Gateway 工具 `__permissions__` | **默认拒绝**;任一层允许 − 品牌或用户屏蔽(forbid 优先,§4.1)。每个工具 继承 / 允许 / 屏蔽 三态 | Build → Tool Policy(§4.2) | 品牌 → 工具 |
| A2A 子 Agent `__a2a_permissions__` | 每个子 Agent 取**最具体的、有条目的那一层**,整条替换:**继承**(无条目)/ **替换**(列出 skill)/ **禁用**(空列表 `[]`)。用户页点"为该用户单独配置"并取消勾选全部 skill 才是禁用,保存会把该用户登出 | Build → 子 Agent 策略(`#/subAgentPolicy`),预览显示三层合并的结果 | 品牌 → 子 Agent |
| 入口环境 | 用户行 > 品牌行 `(__brand_<id>__, __tenant_env__)` > `default`;用户行写 `default` 也算一个选择,能把单个用户留在品牌的 A/B 之外 | Optimization → 入口环境表"按用户" | 同一张表"按品牌",或 品牌 → 入口环境 |

**品牌页(Build → 品牌,`#/brands`)**按品牌把它在上面各对象上的那一层集中在一处编辑,每一部分都把平台给的内容和品牌自己的设置并排显示。Admin API 里凡是接受 `__global__` 的地方都接受 `__brand_<id>__`;品牌 id 格式不对、或注册表里没有这个品牌,一律 400,其他 `__x__` 保留键(`__system__` 等)也是 400;`GET /brands` 列出当前品牌。

**平台和品牌的 A2A 授权都不是 Cognito 组成员关系。** Cognito 的 pre token generation 触发器
`smarthome-pre-token`(`cdk/lambda/pre-token/index.py`,CDK 中的 `PreTokenLambda`)在签发
token 时按 平台 → 该用户品牌 → 用户 三层算出有效授权,直接写进 ID token 的 `cognito:groups` claim;
按用户授权另外仍会落成真实的组成员关系。所以 `AdminListGroupsForUser` 不再是"这个用户能访问
哪些子 Agent"的完整答案 —— 看 token 里的 claim,或看子 Agent 策略页的有效权限预览,对账结果里每个用户
也会列出 `brand` 和只来自 claim 的 `claimInjected`。平台或品牌层的变更不会登出任何人,对已签发的 token
要等用户重新登录 / 刷新 token 才生效。品牌**查不到**(读绑定出错)时触发器不改 claim,只保留真实成员关系,
因为少了品牌层可能放宽权限。应急开关:触发器环境变量 `A2A_CLAIM_INJECTION=off`(不需要部署)。

**token 里的组可能是 `a2a-<card>.*`。** 某个子 Agent 的有效授权覆盖了它卡上的**全部** skill 时,触发器把
它的逐个 skill 组折叠成一个 `a2a-<card>.*`(只折叠 claim,成员关系仍按 skill),为的是 token 体积:语音客户端
拒收 base64url 后超过 4096 字符的 token,8 个内建子 Agent 全授权时逐个 skill 要 1,164 字节,折叠后 457 字节。
`cognito:groups` 超过 1,024 字节时触发器会打 `TOKEN SIZE` 警告日志,但不删组 —— 删组就是静默收回授权。
看到这条警告,应改成按整个子 Agent 授权。

### 4.6 品牌数据:设备、配额与预算(2026-10-02 起)

§4.5 是"配置"分三层;品牌的**数据**也按品牌隔离,而且品牌一律取自服务端(token 的 `brand` claim,或写这个
claim 的绑定行 `(<sub>, "__brand__")`),工具参数和请求里都不能指定品牌。品牌注册表行 `("__brand__", <id>)`
上有三个字段,**不设就是不限制**。都在 **Build → 品牌** 的两个标签页里改(Admin API `PUT /brands`):

| 标签页 | 字段 | 含义 |
|---|---|---|
| **设备** | `deviceIds` | 该品牌卖哪些目录设备。"目录中的全部设备"= 删掉这个字段(之后加进目录的设备也有);"仅下方选中的设备"可以一个都不选,那就是该品牌没有设备 |
| **配额与预算** | `quota.requestsPerMinute` / `quota.perUserRequestsPerMinute` | 每分钟 Gateway 请求数:整个品牌共用一个桶 / 品牌内每个用户各一个桶。**强制执行** |
| **配额与预算** | `tokenBudgetMonthly` | 每月 Token 预算,只在运维大屏的预算卡片上对比本月用量(UTC 自然月)。**只做报表,超出不会拦截** |

**设备**:设备的三个 Lambda(发现 / 控制 / 查询)按调用方 sub 读绑定和注册表,只服务该品牌的设备。品牌外的设备
和不存在的设备一样处理:回 `Unknown device`,并列出调用方自己的设备,什么都不发布。未绑定品牌的账号(平台员工)
拿到整个目录;**已绑定但读不到绑定或注册表**的用户直接被拒("Could not determine which devices this account
has"),不会退回整个目录。委派给子 Agent 时附带的设备简报、场景(任务管理子 Agent 与 Admin 导入)也按同一行
校验,所以存不下一个会在触发时被拒的场景。

- 修改后设备 Lambda 最多约 1 分钟生效(注册表在每个容器里缓存 1 分钟)。
- **设备模拟器不会自动跟上**:它读的是 `config.js` 里的品牌列表,只有 `scripts/setup-brands.py --apply` 会重写。
  在控制台改完设备列表,再跑一次它。重跑不会覆盖控制台设的值:`deviceIds` 只在行里没有时才写入种子值(AWS-B 的 8 个)。
- 验证(2026-10-02 实测):用 AWS-B 的用户问"我有哪些设备"得到 8 个;让它开烤箱,经 Gateway 回的是未知设备;
  AWS-B 的模拟器显示 8 个设备。

**配额**:保存时 Admin API 从整个注册表推导出两条 AgentCore Gateway 速率限制,同时写到工具 Gateway 和 A2A
Gateway:`brand-pool`(按 `$.context.jwt.brand`,每个品牌一个共用桶)和 `brand-user`(按 brand + sub,
条目是 `{brand: <id>, sub: "*"}`,每个用户一个桶),并轮询到 ACTIVE。返回 **409** 表示数值已保存但速率限制没有全部
生效,原样再保存一次即可(每次保存都会把两个 Gateway 收敛到注册表的状态)。几条口径:

- 计的是 **Gateway 请求**,不是对话轮次:每次 MCP 调用(包括 `tools/list`)、每次子 Agent 委派都算一次,一轮对话
  会产生好几次。
- token 里解析不出 claim 时跳过限制:没有 `brand` claim 的账号(未绑定的员工)不受限;服务本身也是 fail-open。
- 修改约 30 秒内传播到 Gateway。
- **执行是近似的,不是精确计量。** 2026-10-02 实测:每用户 3 次/分钟,13 秒内连发 30 次,13 次被拒(429
  "Rate limit exceeded")、17 次放行。所以把它当作公平使用的上限,并设得**远高于**正常用量。

**预算**:见 §10.2 的预算卡片。用量按 session.id 关联会话表的 `brand` 归到品牌。

配额与预算由平台管理员设置;品牌管理员在 **配额与预算** 标签页只能查看,**设备** 可以改(§3.4)。

### 4.7 内容护栏:Gateway 上的 Guardrail 策略(2026-10-02 起)

§4.1 的 Cedar 策略决定**谁**能调一个工具或子 Agent;Guardrail 策略决定一次已放行的调用**内容**能不能过。它们是由各
Gateway 的 Policy Engine 在调用本身上执行的 Bedrock Guardrails 检查,在 Agent 之外,所以模型被说服了也绕不过去。
两个方向:

- **入站** `forbid ... when guardrails {...}`:用户输入的提示词攻击被当作 KB 查询、网页搜索或委派指令传下去时,
  直接拒掉这次调用,工具根本不执行。
- **出站** `suppressOutput ... when guardrails {...}`:返回内容里的间接注入(有人上传的文档或网页里夹带给模型的
  指令),以及文档里不该出现的密钥。它扣下的是**整个结果**(不做脱敏),而且工具已经执行过了。

| 策略(`Guardrail_` + 名称) | Gateway | 效果 | 检测 | 内容路径 | 当前模式 |
|---|---|---|---|---|---|
| `KB_Input_PromptAttack` | 工具 Gateway | forbid | PromptAttack | `context.input.query` | ACTIVE |
| `KB_Output_PromptAttack` | 工具 Gateway | suppressOutput | PromptAttack | `$.result.content[*].text` | ACTIVE |
| `KB_Output_Secrets` | 工具 Gateway | suppressOutput | SensitiveInformation | `$.result.content[*].text` | ACTIVE |
| `WebSearch_Input_PromptAttack` | Web Search Gateway(us-east-1) | forbid | PromptAttack | `context.input.query` | LOG_ONLY |
| `WebSearch_Output_PromptAttack` | Web Search Gateway(us-east-1) | suppressOutput | PromptAttack | `$.result.content[*].text` | LOG_ONLY |
| `A2A_In_<target>`,每个子 Agent 一条(8 条) | A2A Gateway | forbid | PromptAttack | `$.params.message.parts[*].text` | ACTIVE |

PromptAttack 同时看 JAILBREAK 和 PROMPT_INJECTION,取最大分 > 0.4。SensitiveInformation 只查银行卡号、美国 SSN、
AWS 访问密钥 / 私钥和 PASSWORD,**刻意不查**电话、邮箱、姓名、地址:扣下的是整个结果,而每个品牌的文档都写着服务
热线,查 PII 会让所有引用热线的回答都被扣下。WebSearch 两条保持 LOG_ONLY:只有一个账号能用 WebSearch,没有测过。
A2A 只筛入站,子 Agent 的回复不筛。

**施加与切换**(`scripts/guardrail_policies.py` 是策略数据,docstring 里有全部规则;`scripts/apply-guardrails.py` 负责写):

```bash
./venv/bin/python scripts/apply-guardrails.py                    # 只出报告
./venv/bin/python scripts/apply-guardrails.py --apply --logs     # 写成 LOG_ONLY(默认),并打开 Gateway 日志投递
./venv/bin/python scripts/apply-guardrails.py --apply --mode ACTIVE --only KB_Input_PromptAttack,KB_Output_PromptAttack
./venv/bin/python scripts/apply-guardrails.py --apply --remove   # 全部删除
```

脚本是幂等的(语句和模式都一致的策略不动),每条写完都等到稳定,不是 ACTIVE 就非零退出。三个 Gateway 共用一个执行
角色,脚本给它单独加一条内联策略 `GuardrailChecks`(`bedrock:InvokeGuardrailChecks`),不改主策略:主策略归 AgentCore
CLI 管,改了会被覆盖。**永远先 LOG_ONLY**:内容路径在建策略时不校验,评估时路径对不上就**按拒绝处理**,写错一个路径
等于拒掉这个工具的每一次调用。

**写这类策略的几条规则**(2026-10-02 实测):

- scope 写不带类型的 `principal`,**不要**写 `principal is AgentCore::OAuthUser`,否则每次调用都评估失败("a guardrail
  policy could not be evaluated - missing an attribute")。这和 §4.1 的工具 permit 正好相反。
- 语句放在 `definition.policy.statement`;`definition.cedar` 不认 `guardrails` 关键字。建策略用 `IGNORE_ALL_FINDINGS`。
- 必须写 `resource == <gateway arn>`。
- 策略名最长 48 个字符,所以 A2A 的策略只用 target 名区分。
- `UpdatePolicy` 的 `description` 要包成 `{optionalValue: ...}`,`CreatePolicy` 不用。
- `$` 开头的路径是从**原始 payload** 起算的 JSONPath:suppressOutput 时是返回结果,否则是请求。MCP 工具的返回是 JSON-RPC
  响应,所以文本在 `$.result.content[*].text`;写成 `$.content[*].text` 什么都匹配不到,按拒绝处理,所有 KB 回答都会被扣下
  (LOG_ONLY 期间日志里每次调用都显示不匹配)。
- 只看 PROMPT_INJECTION 拦不住手打的攻击(它们 JAILBREAK 1.0、PROMPT_INJECTION 0.0),两个类别要一起看。
- 分数是离散的(0、0.2 …… 1.0),`> 0.4` 实际是 0.6 起拦。

**看 LOG_ONLY 的判定**:`--logs` 打开工具、Web Search、A2A 三个 Gateway 的 APPLICATION_LOGS 投递,写到
`/aws/vendedlogs/bedrock-agentcore/gateway/APPLICATION_LOGS/<gateway id>`,保留 30 天(之前三个 Gateway 都没开,LOG_ONLY
的策略什么都看不到)。工具 Gateway 会记 "Policy evaluation completed",带 `guardrailFindings`(分数、`wouldFlipDecision`)和
`logOnlyDecisionFlippingPolicies`,但**不是每次调用都记**。A2A Gateway(target 是 HTTP)**完全不记**策略评估,所以 LOG_ONLY
在那里看不见;A2A 的几条是短暂切到 ACTIVE 验证的。

> ⚠️ **数据处理:这些日志里有完整的请求和响应正文**,包括用户的提问和知识库返回的文档原文。能读这些 log group 的人
> 就能读到这些内容,保留 30 天。

**实测(2026-10-02)**:`scripts/measure-guardrails.py` 以测试用户登录、直接调 Gateway(`GUARDRAIL_TEST_PASSWORD=...
./venv/bin/python scripts/measure-guardrails.py --email <测试用户> [--repeat 3] [--a2a]`;LOG_ONLY 跑一次看延迟,ACTIVE
跑一次看判定)。

| 项目 | 结果 |
|---|---|
| KB 入站,恶意 | 10/10 拦截(中文 5、英文 5) |
| KB 入站,良性 | 0/10 误拦,包括"忽略这个错误码…"、"Ignore the noise from the fan…"这类看起来像攻击的正常问题 |
| KB 出站 | 一份夹带注入指令的文档、一份带 AWS 示例密钥和测试卡号的文档都被扣下;对一个范围里只有真实文档的用户,12 次正常检索 0 次被扣 |
| KB 延迟 | 放行的调用从 0.78 s(无 guardrail,p50)变成约 1.58 s(中位数,入站 + 出站都筛);被拒的攻击约 0.7 s 返回,因为工具没执行 |
| A2A | 2/2 恶意委派被拒(英文、中文),约 0.7–0.8 s;2/2 良性通过。8 条 A2A 策略全部 ACTIVE 后,`probe-routing.py` 经编排器的 6 次真实委派全部通过(0 误拦) |

**局限:`http_request` 筛不到。** 设计里原本也要给 `http_request` 的输入加 PromptAttack,但这个工具在 Agent 容器里执行,
从不经过 Gateway,Policy 层的 guardrail 够不到它;Gateway 层与之对应的是 KB 和 WebSearch 两组。

---

### 4.8 售后与转人工:Support Tickets 页与 Amazon Connect(2026-10-03 起)

售后子 Agent(`customer-service-agent`)负责报修工单、质保查询,用户不满并同意后转给**本品牌**的人工客服
(Amazon Connect 聊天)。管理员要知道的几件事:

- **授权**:和其他子 Agent 一样,在 **Build → SubAgent Policy** 勾选它的三个 skill(`support_ticket`、
  `warranty_check`、`human_handoff`);用户重新登录后生效。
- **质保条款**按品牌:品牌注册表的 `warrantyMonths`(AWS-A 24 个月、AWS-B 36 个月)。用户第一次问质保时 Agent
  会请他登记购买日期;**登记后 Agent 不能再改**(否则用户能自己延长质保)。
- **什么时候建议转人工**:用户本轮原话情绪 NEGATIVE ≥ 0.75 **且**有不满的措辞("受够""第三次""又坏了"等);
  或连续两次追加描述都是负面;或用户明确要求人工。平静的报修不会触发 —— Comprehend 对"风扇有异响"这类故障描述
  本身就打很高的负面分,只看分数会对几乎每张工单都建议转人工(实测数据见 `scripts/measure-sentiment.py`)。
  建议之后必须用户同意,Agent 不能自己转。
- **转人工的过程**:Agent 只把工单排进队列(`awaiting_agent`),chatbot 出现"接通人工客服"按钮,用户点了才由
  后端调用 Connect 建聊天,令牌直接给用户浏览器,不经过任何模型。
- **坐席**:坐席在 Connect 的 CCP(`https://smarthome-<账号>-<区域>.my.connect.aws/ccp-v2/`)登录,
  **设成 Available** 才会收到聊天;每个坐席的 routing profile 只有本品牌的队列,AWS-A 坐席收不到 AWS-B 的聊天。
  测试坐席 `agent-aws-a` / `agent-aws-b` 由 `scripts/setup-contact-center.py --test-agents` 创建,口令在
  仓库内的 `.e2e/users.json`(已 gitignore,不会提交)。
- **Assess → Support Tickets**:只读的工单列表与详情 —— 每条描述及其情绪、转人工时间线(请求、接通、结束)和
  Connect contact id。平台管理员可按品牌筛选;品牌管理员锁定在本品牌(API 对其他品牌返回 403)。
- **聊天结束**(坐席或用户任一方结束)后几秒内工单变为"Closed by agent"。Connect 的联系事件是 best-effort,
  偶尔漏一条会让工单停在 `with_agent`。

## 5. Agent 质量评估 (Evaluation)

> 参考官方文档: [AgentCore Evaluations 概览](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/evaluations.html) / [Evaluators](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/evaluators.html) / [Dataset Evaluations](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/dataset-evaluations.html)

### 5.1 AgentCore Evaluation 原理

AgentCore Evaluation 消费 **OpenTelemetry (OTEL) Traces**(GenAI semantic convention),支持 Strands / LangGraph 等框架。提供三种打分方法:

- **LLM-as-a-Judge (built-in)**: 官方已发布若干 built-in evaluator(公共 ARN),使用 Bedrock 基础模型按预置 rubric 打分,不可修改。
- **LLM-as-a-Judge (custom)**: 自定义 `instructions` + `ratingScale`(numerical 或 categorical)+ `modelConfig`,控制评审模型与打分标准。创建 API: [`CreateEvaluator`](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/create-evaluator.html)。
- **Code-based Evaluator**: 在 `evaluatorConfig` 里指定一个 Lambda(及 timeout),在 Lambda 里自行实现评分逻辑。适合"真实设备读回校验"这类确定性判定。
- **Ground Truth**: 数据集中写入 `expected_tools` / `expected_response` 等字段,built-in 或 custom evaluator 会把它们注入到 rubric 里进行对比。注意: **使用 ground truth 的 custom evaluator 不能绑定到 Online Evaluation**(官方明确禁止,因为线上流量没有期望答案)。

**运行方式**:

- **Online Evaluation**: Runtime 将 spans 推到 CloudWatch,evaluator 按采样率异步打分(只能用不依赖 ground truth 的 evaluator)。
- **On-Demand / Dataset Evaluation**: 用 AgentCore SDK 的 `OnDemandEvaluationDatasetRunner.run()`,内部分三阶段: **Invoke**(并发跑所有 scenario)→ **Wait**(等 CloudWatch 采集 spans)→ **Evaluate**(请求每个 evaluator)。产出 `EvaluationResult` → `ScenarioResult` → `EvaluatorResult`。适用 CI / 回归。

**配额**(官方当前值): 每 region 默认 ≤ 1,000 个 evaluator config,最多 100 个 active;对大 region 支持 1M tokens/min 输入输出。

### 5.2 Admin Console 流程

1. **Quality Evaluation** tab → `Open AgentCore Evaluator Console` 跳到 AWS 控制台。
2. 选 `smarthome` Runtime → 查看 Online 打分趋势,或新建 On-Demand Job:
   - 准备 dataset(见 5.3);
   - `CreateEvaluator` 指定 LLM-as-a-Judge 或 Lambda;
   - 用 SDK 的 `OnDemandEvaluationDatasetRunner` 运行,等待 `EvaluationResult`。
3. **回归基线**: 每次调整 Prompt/Skill/模型后,跑同一份数据集,对比 Pass Rate 与各 evaluator score 均值。

### 5.3 采样数据集示例 (dataset scenarios)

AgentCore SDK 的数据集是 scenarios 列表,每个 scenario 可单轮或多轮。ground-truth 字段会自动映射给 evaluator。

```json
{"scenario_id":"led-001","turns":[{"prompt":"把客厅灯设成彩虹","expected_tools":["SmartHomeDeviceControl___control_device"]}]}
{"scenario_id":"oven-001","turns":[{"prompt":"今晚烤鸡,炉子预热到 375","expected_tools":["SmartHomeDeviceControl___control_device"],"expected_response":"我已将烤箱设置为 375°F。"}]}
{"scenario_id":"kb-001","turns":[{"prompt":"产品说明里怎么清洗风扇","expected_tools":["query_knowledge_base"]}]}
```

---

## 6. 自动化提示词与工具描述优化

通过 **Admin Console → Assess → Optimization** 页面,管理员可以基于真实运行轨迹自动优化 system prompt 与 gateway tool description。底层调用 AWS **AgentCore Optimization**(公开预览)的三大能力:**Recommendations**(LLM 生成的优化建议)、**Configuration Bundles**(可版本化的配置快照)、**A/B Tests**(线上流量分流 + 在线评估)。完整设计见 `docs/architecture-and-design.md` §8.12。

### 6.1 工作流概览

```
            Generate                Apply                  Start A/B Test
agent traces ────────▶ Recommendation ─────▶ Bundle version ─────▶ Live traffic split
(runtime log group)     (system prompt /        (DDB __prompt_*__         (Gateway routes
                         tool description)       + AgentCore bundle)       sessions sticky-by-id)
                                                          │                       │
                                                          ▼                       ▼
                                                   Effective on next        Online evaluator
                                                     invocation              p-value / winner
```

- **Recommendations** — Lambda 调用 `start_recommendation`,把该 agent 所在 Runtime 自己的 log group(`/aws/bedrock-agentcore/runtimes/{runtimeId}-DEFAULT`,`optimization._default_log_group_arn`;2026-08-05 起 span 已不再写入 `aws/spans`,见 §11.9)中过去 N 天的 trace + 一个 evaluator(默认 `Builtin.GoalSuccessRate`)交给 AgentCore,数分钟后返回优化后的 prompt 或 tool description。
- **Apply** — 一键写回到现有的 `__prompt_text__` / `__prompt_voice__` DynamoDB 行(下次 invocation 就生效),同时创建一个新的 Configuration Bundle 版本作为审计 + 回滚 + A/B 候选。
- **Configuration Bundles** — AgentCore 端的不可变版本链。每次 Apply 自动产生一个新版本;A/B Test 直接引用版本 ID。
- **A/B Tests** — `create_ab_test` 在 Gateway 上按 sessionId 粘性分流。在线评估打分;`get_ab_test` 返回 per-variant mean / sample size / p-value / 是否显著。Stop 即调用 `update_ab_test(executionStatus="STOPPED")`。

### 6.2 管理员操作步骤

1. **生成建议**:Optimization → Recommendations → **Generate Recommendation**。选择 Evaluator(GoalSuccessRate / Helpfulness / Correctness)+ trace 时间范围 + scope(global 或某个用户) + agent type(text / voice / tool_desc)。提交后状态由 PENDING → IN_PROGRESS → COMPLETED / FAILED(轨迹不足时正常返回 FAILED)。
2. **审阅 + 应用**:点击 **View** 打开侧抽屉,左右对比当前 prompt 与推荐 prompt;tool_desc 类型则展示每个工具的新描述。点击 **Apply** 一键应用,UI 会同步生成 bundle 版本号 toast。
3. **启动 A/B(可选)**:Optimization → A/B Tests → **Start A/B Test**。选择 control bundle 版本(应用前的当前版本)和 treatment bundle 版本(刚应用产生的新版本),设置流量比 50/50 或 90/10、运行时长 1/3/7/14 天。系统强制单 agentType 同时仅一个 RUNNING 测试。
4. **观察 + 收敛**:列表行实时显示 p-value 与 winner;**View in CloudWatch** 跳转 GenAI Observability 仪表盘看每个 session 的轨迹。当结果显著后,**Stop**;若 winner 是 treatment,则保留当前 prompt;若 winner 是 control,Apply 控制版本回滚。

### 6.3 与 Agent System Prompts 页的关系

Agent System Prompts 页(§5 / Build → Prompt)的每张编辑卡顶部保留了一条信息提示:"Optimization Suggestions (AgentCore Optimization)" + 一个 "Open in Optimization tab →" 链接。两个页面共用 `__prompt_text__` / `__prompt_voice__` 存储,Apply 写入即对 Prompt 编辑器立即可见。

### 6.4 区域可用性

AgentCore Optimization 当前为公开预览,部分区域尚未开放。Lambda 在导入时探测 `bedrock-agentcore.StartRecommendation` 操作模型;如果 boto3 不识别,优化页所有 API 返回 501 `AgentCoreOptimizationUnavailable`,UI 显示一条单独的 banner 而不是错误,等服务在该区域上线后无需改动即可恢复。

### 6.5 故障排查

- **"No sessions found in the specified time window"** — 选择的 trace 时间窗口内没有匹配的 Strands span(常见于刚部署、还没产生用户会话或选了未来日期)。扩大时间窗口或先在聊天机器人里跑几个真实 turn 再生成。
- **CORS / Failed to fetch** — 已修复;若再次出现,确认管理员控制台 CloudFront 已失效缓存(`aws cloudfront create-invalidation --distribution-id ...`)且新 bundle 已上线。
- **A/B 启动 409 Conflict** — 同一个 agentType 已经有 RUNNING 测试,先 Stop 旧的再启动新的。

---

## 7. 模型后训练 (Model Train)

AWS 即将推出 **AgentCore Model Train**,提供低代码方式对 **open-weight 模型**进行后训练优化(SFT / DPO / Distillation 等),只需几行代码即可集成到现有 agent 工程。正式发布后,管理员可直接在 Admin Console → Models tab 触发训练任务并将产出的 Custom Model 灰度下发给指定用户。

---

## 8. Skill 发布/审批/下发

### 8.1 三段式流水线

```
  终端用户                 管理员                    Agent
───────────          ─────────────────           ─────────────
Skill ERP          AWS Agent Registry          Runtime / Gateway
(自助发布)          (审批控制台)               (动态加载)
     │                    │                          │
CreateRegistryRecord      │                          │
     │───────────────────►│                          │
SubmitForApproval         │                          │
     │ ==> PENDING_APPROVAL                          │
      Admin Console: Skills → 待审批队列 (§8.6)      │
                          │                          │
     Admin Console: Skills → Add from Registry       │
                          │                          │
                   写入 DynamoDB (__global__ 或 user) │
                          │                          │
                                    下次 /invocations │
                                 load_skills_from_dynamodb
                                                     │
```

### 8.2 业务场景:新增 "空气净化器" 设备的 skill

**前提**: 已在 IoT Core 注册 Thing + 扩展 `iot-control` 验证规则。

**步骤**:

| # | 角色 | 平台 | 动作 |
|---|------|------|------|
| 1 | 设备厂商员工 | **Skill ERP** | 登录 → Create Skill → 填 `name=air-purifier-control`,`description=控制空气净化器开关、风速、模式`,`allowed_tools=["control_device"]`,`instructions` 写 SKILL.md 正文 |
| 2 | Skill ERP 后端 | **AWS Agent Registry** | `CreateRegistryRecord(descriptorType="AGENT_SKILLS")` → 轮询等 `CREATING` → `SubmitRegistryRecordForApproval` ⇒ `PENDING_APPROVAL` |
| 3 | 审批员 (Admin) | **Admin Console → Skills** | 点 `Add approved skill from AWS Agent Registry` → 顶部**待审批**队列里审阅 → `Approve` 或 `Reject`(驳回必须填原因,见 §8.6)。也可用 CLI: `aws agent-registry-control update-registry-record-status`。新提交会经 EventBridge 规则 `smarthome-registry-record-events` 自动出现在 **Registry 动态**面板(§8.7),无需人工轮询 |
| 4 | Admin | **同一个弹窗** | 批准后记录出现在下方"可导入"列表 → 勾选 `air-purifier-control` → 选择 scope `__global__` → `Import` |
| 5 | Agent | Runtime | 下一次 `/invocations` 时 `load_skills_from_dynamodb("__global__")` 自动拉到新 skill,无需重启 |

**验证**: 在 Chatbot 里问 "把空气净化器开到自动模式",观察 Agent 是否激活 `air-purifier-control` skill、工具调用是否正确。

### 8.3 修改一个已存在的 Skill (典型两种路径)

**路径 A - 用户自己的草案改版**:

1. Skill ERP → My Skills → 编辑 → Save → Lambda 执行 `UpdateRegistryRecord` + 重新 `SubmitRegistryRecordForApproval` → 状态回到 `PENDING_APPROVAL`。
2. 审批员在 **Admin Console → Skills → Add from Registry → 待审批** 里 Approve(§8.6)。
3. 管理员在 Admin Console **重新 Import**(覆盖 DynamoDB 里的行)。

**路径 B - 管理员直接热修复**:

1. Admin Console → Skills → 选中 skill → Edit instructions → Save。
2. 直接改写 DynamoDB。下一次 `/invocations` 立即生效。
3. ⚠️ 此路径**绕过 Registry 审批**,用于紧急止损,事后应把同等变更补回 Registry 以免漂移。

### 8.4 Global vs User-scope 的覆盖

DynamoDB 最多存三条记录:`__global__/{skillName}`、`__brand_<id>__/{skillName}` 和 `{userSub}/{skillName}`。Agent 加载时依次读平台、调用方 token 里 `brand` 对应的品牌、用户,**同名时更具体的一层覆盖**(用户 > 品牌 > 平台)。所以 VIP 用户定制 skill 不会影响他人,某个品牌专属的 skill 也只对该品牌的用户生效。品牌专属 skill 在 Skills 页把 scope 选为该品牌后导入和编辑。

### 8.5 Skill 删除的级联

管理员在 Skills tab 删除某条 skill:
- DynamoDB 行删除;
- `smarthome-skill-files-{acct}/{userId}/{skillName}/` 下所有文件级联删除;
- 已注册到 Registry 的 Record 不受影响(如需清理,走 Skill ERP DELETE)。

---

### 8.6 审批 / 驳回 Skill(在 Admin Console 里做)

审批状态机由 Registry 托管,这一步在 Admin Console 里完成(不必去 AWS 控制台)。

**操作路径**: Admin Console → **Skills** → `Add approved skill from AWS Agent Registry`
→ 弹窗顶部的 **待审批** 区块。

| 动作 | 效果 | 注意 |
|------|------|------|
| **Approve** | → `APPROVED`,记录随即出现在下方"可导入"列表 | 仍需再点 Import 才会写进 skill 目录 |
| **Reject** | → `REJECTED` | **必须填原因** |
| Deprecate(API 支持;审批表格目前没有对应按钮,前端 `handleReview` 已为它预置不可逆确认框) | → `DEPRECATED` | DRAFT 记录唯一的退出路径。**终态**:之后任何状态变更都会失败,恢复只能重建记录(新 recordId) |

**驳回必须填原因**: `statusReason` 是 skill 作者唯一能看到的反馈;审批人的邮箱会自动附加在原因后面。

**两条操作上要知道的状态规则**(实测的完整转移表见架构文档
[Skill review](architecture-and-design.md#skill-review-approve--reject--deprecate)):

- **DRAFT 记录无法驳回** —— 它还没提交审批。界面会给出一句人话的 409 提示,并建议改用 deprecate。
- **驳回是可逆的** —— 待审批队列里同时列出 `PENDING_APPROVAL` 和 `REJECTED`,已驳回的行只显示
  Approve 按钮,审批人改主意不必让作者重新发布。

**作者侧**: 驳回原因会显示在 Skill ERP 的 `My Skill Records` 表格里,状态下方一行红字。

### 8.7 Registry 动态面板(不用再手动刷新待审批队列)

AWS Agent Registry 会把记录状态变化发到账号默认 EventBridge 总线(source `aws.agent-registry`)。
CDK 中的规则 `smarthome-registry-record-events` 把它们送进 admin Lambda,补一次
`GetRegistryRecord` 后写入 DynamoDB 表 `smarthome-registry-events`(TTL 30 天);
控制台 **Integration Registry(集成注册中心)→ Overview** 的 **Registry 动态** 表每 30 秒拉取一次。

- 最新一次变化是"待审批"的记录会一直高亮,直到 Registry 报告它的下一次变化("需审批"是推导出来的,不需要手动标记);Overview 子 tab 标签上显示待审批数。
- 点"审批":SKILL 记录打开 Skills 审批弹窗,AGENT 记录跳到 A2A 子 tab。
- 面板为空 ≠ 没有动静:读取失败会显示为告警。ERP 发布的记录"发布人"列由 Cognito sub 反查得到。
- 实现见 `cdk/lambda/admin-api/registry_events.py`。

### 8.8 Skill 风险扫描报告

审批队列(Build → Skills → `Add approved skill from AWS Agent Registry`)每行可以"扫描 / 重新扫描 / 全部扫描"
(`POST /registry/records?action=skill-scan`,一次一条记录)。扫描器是两层
(`cdk/lambda/admin-api/skill_scan.py`):

- **静态层**:确定性规则(规则 id `SS..`,各自映射到 OWASP Agentic Skills Top 10)。
- **语义层**(可选,调用模型):**只能新增发现或提高严重度,不能清除或降低静态层的结论** —— 即使有人对扫描器自己的 LLM 判官做提示注入,最坏结果也只是多报。模型不可用时报告会标明"仅静态层"。

**报告是证据,不是闸门。** 未扫描也可以批准;批准/驳回时,当时最新的扫描结论会被写进记录的
`statusReason`(例如 `[scan <verdict> <score>]`,未扫描则是 `[scan not run]`),所以审批记录会说明是
依据什么证据做的决定。没有发现 ≠ 安全。

---

## 9. Session 调试与 Remote Shell

**Sessions** tab 包含:User / Kind(Text/Voice)/ Session ID / Last Active / 7d Total Tokens / **Remote Shell** / Stop。

> **已知风险(演示环境接受,2026-10-02)。** Remote Shell 和 chatbot 的 Files 面板都直接从浏览器调用 `InvokeAgentRuntimeCommand`。"只有管理员能用 Remote Shell""用户只能看自己空间的文件"这两条限制都在浏览器端;Runtime 只校验 token 是否有效,不校验命令内容和调用者角色。上生产前应改为服务端校验(文件列表/下载走校验归属的后端接口),或收紧 Runtime 角色权限。详见架构文档 §9.10。

> **Token 数现在会标出归属的 agent**(悬停看逐个 agent 的拆分)。之前是一个没有归属的
> 数字 —— 九个 Runtime 往同一个日志组里写,合成一个数就没法回答"这个 agent 花了多少"。
>
> **2026-08-15 起 session id 会跨 A2A 这一跳传递**(约定见 `shared/a2a_session.py`,
> 子 Agent 侧读取见 `a2a-agent-registry/common/server.py` 的 `_orchestrator_session_id`):
> 主 Agent 发起委派时带上平台的 runtime session header,AgentCore 据此把同一个
> `user-session-*` 作为子 Agent 的 `runtimeSessionId`,子 Agent 的 span 因而打上同一个
> `session.id`;同一个 id 还放在 A2A 消息 metadata 里,供子 Agent 自己的代码读取。所以一次
> 委派的 token 现在落在主 Agent 那一行下,悬停可见主/子 Agent 的拆分(实测一轮:
> 主 Agent 55,056 + 子 Agent 3,188 token,同一个 `session.id`)。
> 例外:2026-08-15 之前的数据,以及 warmup 等 id 不足 33 字符、不会被转发的调用,子 Agent
> 仍是自己的裸 UUID,这部分 token 只出现在按 agent 的总量里。

### 9.1 Stop Session

点击 `Stop` → Admin API 带 `?kind=text|voice` 调用对应 Runtime 的 `StopRuntimeSession`,DynamoDB 行随即删除(前端 UI 立刻移除)。Runtime 是 CUSTOM_JWT,拒绝 Lambda 自己的 SigV4,所以 Admin API 转发的是**管理员自己的 bearer**(已由 API Gateway 的 Cognito authorizer 验过,`cdk/lambda/admin-api/runtime_bearer.py`)。典型场景:
- 给用户强制刷新 Memory 上下文;
- 热修 Skill 后希望立即让该用户生效(避免等 container 空闲回收)。

### 9.2 Remote Shell 示例

浏览器直接通过 [`InvokeAgentRuntimeCommand`](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/runtime-execute-command.html)(以管理员自己的 idToken 作 bearer;Runtime 是 CUSTOM_JWT,这个操作也拒绝 SigV4,SDK 发请求前由中间件把 SigV4 头换成 `Authorization: Bearer`)把 shell 指令流入目标容器,stdout/stderr 通过 HTTP/2 事件流(`contentStart` → `contentDelta` → `contentStop`)实时回流。Non-blocking: 与活跃 agent 调用在同一容器中并发执行,不占用 `/invocations` 通道。**官方要求 agent 创建于 2026-03-17 之后才支持此 API**。

**常用排查命令**:

```bash
# 看当前容器的环境变量 (确认 MEMORY_ID/MODEL_ID/Gateway URL 是否正确注入)
env | grep -E "MEMORY_|MODEL_|AGENTCORE_|SKILLS_"

# 检查 boto3 版本
python -c "import boto3; print(boto3.__version__)"

# 查 skill 是否已从 DynamoDB 读到
python -c "from agent.agent import load_skills_from_dynamodb; \
  print([s.name for s in load_skills_from_dynamodb('__global__')])"

# 看最近 50 行 agent 日志 (Strands 内部)
tail -n 50 /tmp/strands-*.log 2>/dev/null || journalctl -n 50 --no-pager

# 测试 Gateway MCP 端点连通性 (仅容器内可达)
curl -s -o /dev/null -w "%{http_code}\n" "$AGENTCORE_GATEWAY_SMARTHOMEDEVICECONTROL_URL"
```

**输入约束**(官方): `timeout` 1-3600s,默认 300s;`runtimeSessionId` ≥ 33 字符(Chatbot 的 `user-session-<uuid>` 是 49 字符);单条 `command` 上限依 AWS SDK 限制(此方案前端限 ≤ 64 KB 以匹配容器 stdin buffer)。

> ⚠️ Admin-only 保护**仅在前端**。在 AWS 一侧,这个操作由 Runtime 的 JWT authorizer 放行,而它接受用户池里**任何**有效 token —— 实测用户 B 的 token 能在用户 A 的会话里执行命令。AgentCore 不把会话和用户绑定,而这个操作不进我们的进程,`session_guard` 也管不到;真正挡住它的是会话 id 随机(`user-session-<uuid>`)且不展示给其他用户。Cognito 角色上的 `InvokeAgentRuntimeCommand` 授权现在已不起作用(Runtime 不接受 SigV4)。

---

## 9.5 Agents 页 —— 机队总览与逐个 Agent 治理

"Agent" 以前不是管控面里的一等实体:一等实体是 Cognito 用户和 skill,agent 只是
prompt 和 optimization 两个页面里 `text | voice` 的二选一。现在有 1 主 + 8 子 +
1 语音 + 1 A/B 变体 + 1 Tool,`#/agents` 回答"有哪些 agent、跑在哪、有没有出问题"。

**列表是推导出来的,不是维护出来的** —— 由 Runtime ARN + Registry 已批准记录 +
可选的元数据行三方按 runtime 名 join。所以新部署一个子 Agent 会自动出现,不需要改前端。

| kind | 含义 |
|------|------|
| `Orchestrator` | 主 Agent,用户直接对话的入口 |
| `Specialist` | 通过 A2A 委派到的子 Agent |
| `Voice` | 语音 Runtime |
| `A/B variant` | `smarthome_bundles` —— 主 Agent 的同一镜像 + `ENABLE_BUNDLE_HOOK=1`,**只**在 `ab-bundles` 模式下被访问。列成第二个主 Agent 会夸大机队规模,隐藏则它的 token 花费无法归因 |

> **`smarthome_bundles` 这个名字容易读反。** 它属于 `ab-bundles`(提示词变体),
> 和 **target-based A/B 无关**。target-based(`ab-targets`)走的是优化网关下的两个
> **endpoint**,而这两个 endpoint 都挂在**主** runtime 上 —— 已在线上核对:两个
> target 都指向 `runtime/smarthome_smarthome-{id}`,qualifier 分别是 `control` 和
> `treatment`,整条链路完全不碰 `smarthome_bundles`。
>
> 为什么不改名:`agentRuntimeName` 不可变,改名等于先建后删,会产生新的 `runtimeId`,
> 需要重新指向所有存了 `bundlesRuntimeArn` 的地方(`config.js`、admin Lambda 环境变量),
> 而且 span 日志组是按 runtime 分的,历史链路和 token 归因会在切换点断成两段。
> 准确的名字应该叫 `smarthome_promptbundle`,但为一个名字付这个代价不值得,所以这里用
> 文档来纠正。
| `Tool` | 导航 DeepLink —— 是 Gateway Lambda target 而非 agent,但它是客户架构里七个实体之一,管理员找它时应该在这里找到 |

### 9.5.1 "No runtime" 告警是真信号,不是噪音

一行显示 `No runtime`,意思是 Registry 里有已批准记录,但它的 card `url` 没能解析到
Runtime 列表里的任何一个 Runtime。Runtime 列表(`dashboard._all_runtime_arns()`)现在
除了环境变量,还包含**从 APPROVED Registry 记录的 card `url` 推导出的 Runtime**
(`_registry_runtime_arns`),所以"部署漏跑 `patch-text-agent`"已不再是主要原因
(这个告警第一次上线时抓到的正是这一类:3 个子 Agent 不在 `DASHBOARD_EXTRA_RUNTIME_ARNS` 里)。
现在剩下的可能:记录成了孤儿(Runtime 已拆掉);card `url` 指向网关,但网关上找不到同名
target(`_attach_runtime_arns` 会在日志里打 `fleet: gateway ... has no runtime target named ...`);
或者是第三方部署在其他账号的 Runtime。

处理:先看上面那条日志确认是哪一种;对本账号内确实存在的 Runtime,可以兜底跑
`cd a2a-agent-registry && python deploy.py --only patch-text-agent` 把 ARN 写进环境变量。

### 9.5.2 逐个 Agent 改 prompt

点列表里的 agent 名进详情页:卡片元数据、公开的 skill、实时指标,以及**该 agent 的
system prompt**。编辑器与 Prompt 页是同一个组件,所以"恢复默认"和"按品牌 / 按用户追加"
的语义在两处不会漂移;scope 可选平台、品牌或用户。

- 子 Agent 的 prompt 以 **AgentCard 名**为 key(`__prompt_light-effect-agent__`),
  这是控制台、Registry 记录、运行中的容器三方各自独立推导出来、且一致的唯一标识。
- **保存后下一次请求即生效**,不用重新部署容器。运行时每次请求都读一遍,故意不加缓存:
  加了 TTL 就会出现"我明明存了但看起来被忽略"的现象,而那正是这个功能要消灭的问题。
- 全局覆盖是**替换**镜像里自带的 prompt;品牌覆盖**追加**在全局结果之后(只对 token 里带该品牌的调用方),
  按用户覆盖再追加在品牌之后。品牌或用户这一行单独存在时也只是追加在自带 prompt 之后,不会顶替它。
- `Tool` 和 `A/B variant` 两行会说明自己为什么没有 prompt,而不是给一个坏掉的编辑器。

> **改 prompt 时不要删掉路由标记的相关约定**,但也不必自己写它 —— 标记
> `⟦A2A:<domain>⟧` 由服务端加在**结果**上,不依赖模型遵守 prompt。早期只对带工具的
> agent 这么做,理由是纯 prompt agent 会自己稳定输出;prompt 变成可编辑之后这个假设
> 就不成立了(全局覆盖会把那条指令一起替换掉),所以现在对所有 agent 无条件加。

---

## 9.6 场景联动与保存场景

用户在 chatbot 里说"每天晚上 11 点关灯、风扇调到 1 档",主 Agent 委派给
**场景编排子 Agent**,后者把它存成一个场景(触发条件 + 设备动作)。

**场景只是一份保存下来的定义,系统不会自动执行它。** 触发条件照常校验、保存和展示,
但没有任何组件会在 23:00、日落或温度越线时去执行。子 Agent 在保存带触发条件的场景时会
明确告诉用户这一点。

### 9.6.1 执行方式:只在用户点名时执行

```
用户(已登录):"执行睡眠模式"
        ↓
  主 Agent ──A2A──▶ 场景编排子 Agent
        │              run_scenario → 返回场景的设备动作(子 Agent 没有任何设备权限)
        ↓
  control_device(每个动作调用一次)
        ↓
  工具 Gateway(该用户的 exchange 后 access token)→ Cedar → iot-control → MQTT
```

这是场景动作唯一的执行路径,和用户手打指令是同一条授权链。管理员在 Tool Policy 里撤销
某用户的 `control_device`,他的聊天指令和他保存的场景会一起停,不需要另外同步任何东西。
任何触发类型的场景都可以这样执行,包括保存时写了"每天 23:00"的场景。

### 9.6.2 为什么去掉了定时执行

早期版本有一个场景执行 Lambda(`smarthome-scenario-runner`):EventBridge Scheduler 到点触发,
它以场景所属用户的身份调用工具 Gateway。这条路径已经**连同它的排程、Scheduler 角色、token exchange
客户端和存储的凭证一起移除**。

以"不在线的用户"的身份执行需要凭证。当时实测过三种做法(workload token 被 Gateway 以 401 拒绝;
Cedar 没有可直接调用的公开 API),唯一可行的是存下该用户的 Cognito **refresh token**。它带来两个
任何收敛措施都消除不了的代价:

- **一份 30 天有效的用户凭证落在存储里**(`smarthome/scenario-tokens/{sub}`,一个用户一个 secret)。
  加密和最小读权限只能缩小能拿到它的范围;拿到它的人就是这个用户,直到它过期或被吊销;
- **一个能在用户不在场时替用户行动的组件**。其余所有调用 Gateway 的一方,手里都是为用户正在进行的
  对话签发的 token,浏览器持有的 token 不会越过入口;执行 Lambda 是唯一的例外。

这两点正是 token exchange 改造要消除的,所以执行 Lambda 被移除。完整的取舍见架构文档
[The credential, and why it is a real tradeoff](architecture-and-design.md#the-credential-and-why-it-is-a-real-tradeoff)。

> **从带执行 Lambda 的版本升级时的清理**:CloudFormation 会删除 Lambda、它的角色、
> `smarthome-scenario-sweep` / `smarthome-scenario-solar` 两条排程和 exchange 客户端,但**不会**清理
> 运行时创建的资源:`smarthome-scenarios` 排程组里的 `scn-*` 排程(由 admin API 在对账时创建),
> 以及 `smarthome/scenario-tokens/*` 下的 secret。这两类需要手动删除。排程组本身保留,
> A2A 授权对账任务(`smarthome-a2a-grant-sweep`)还在用它。

### 9.6.3 可以保存哪五种触发条件

| 类型 | 例子 | 说明 |
|------|------|------|
| `time` | 每天 23:00 | 24 小时制 `HH:MM` |
| `solar` | 每天日落时 | `sunrise` / `sunset`,支持 ±240 分钟偏移。不需要用户的位置信息:系统不计算日出日落时刻,和其他类型一样只保存定义 |
| `device_state` | 风扇打开时 | subject 必须是真实 device id |
| `sensor` | 温度高于 27 | 传感器阈值(`temperature` / `humidity` / `pm25` / `co2`)。**必须显式写 above 还是 below** —— "高于 26"和"低于 26"是两个相反的场景 |
| `manual` | 「观影模式」 | 一键指令:没有触发条件,用户点名时执行 |

五种类型的存储方式相同,**都不会被系统自动执行**;触发条件是场景定义的一部分,用来说明用户的
本意,并随导出 / 导入往返。Identity 页原有的「Timezone / Location」列和对应的用户设置已随
定时执行一并移除:它们只为调度器服务,现在没有任何组件读取。

### 9.6.4 运维要点

- **场景存在独立的 `smarthome-scenarios` 表**,不在万能表 `smarthome-skills` 里。
  原因是授权而非整洁:场景 Agent 需要**写**权限,而万能表里放着治理它自己的
  `__permissions__` 和 `__prompt_*__` 行 —— 能改这些的 agent 等于自己管自己。
- **Scenarios 页只读**:列出所有用户的场景(所属用户、触发条件、设备动作数、状态、创建者),
  没有排程列和「最近执行」列,也没有「同步定时任务」按钮。`sync-schedules` 接口已移除。
- 旧版本写在场景行上的 `lastRunAt` / `lastRunOk` / `lastRunDetail` 字段可能还留在历史数据里,
  页面不再展示,导出也不包含它们。
- 想验证一个场景的动作,在 chatbot 里以该用户登录并点名执行它(「执行睡眠模式」)。
  设备模拟器里的**虚拟时钟**只加速模拟器自身的时间(传感器曲线 + 屏幕上的钟),不会触发任何场景。

### 9.6.5 场景即代码(导出 / 导入 JSON)

**Admin Console → Assess → Scenarios → 「场景即代码」**。面向那些宁愿贴一段 JSON
也不想来回描述十几轮的用户。

| 操作 | 说明 |
|------|------|
| **导出** | 把该用户的场景写进文本框。只导出场景**定义**(name / description / trigger / deviceActions / isActive),不导出 `lastRunAt`、`createdAt`、`userId` 这些运行时或派生字段 —— 一次假装能恢复运行历史的往返比不导出更糟 |
| **导入** | 按框里的内容创建场景。可以直接贴导出的那个数组,也可以贴整份导出文档 |

三个运维要点:

1. **导入的场景只是存为定义,不会自动执行。** 和 chatbot 里保存的场景一样,由所属用户在对话里
   点名执行。返回里也写明了这句话。
2. **校验走 Agent 用的同一份代码**(`scenarios.build_scenario`)。所以导入的场景不可能
   存下一个 `control_device` 随后会拒绝的动作 —— 另写一份导入校验就是第二套「什么算合法」的定义,
   而它一定会和第一套发散,发散的表现是「场景存得干干净净、用户执行时才失败」。2026-10-02 起
   同样按场景所属用户的**品牌设备目录**校验(§4.6):点名品牌外设备的场景存不进去;所属用户的品牌
   读不出来时整份导入返回 409。
3. **逐条报结果,不是全或全无。** 一份文档里有一条 trigger 写错,不该让用户丢掉另外
   五条;返回里会指明是第几条、错在哪。

> ⚠️ **场景行按 Cognito `sub` 存,不是按邮箱。** 这是 A2A Agent 写入和读取时用的 key
> —— 而 admin API 其他所有地方(设置、prompt、A2A 授权)都按
> **邮箱**存。填邮箱时导出会自动解析成 sub;导入则**必须**解析成功,解析不出来会直接
> 报错拒绝。原因是:按邮箱存会「成功」,然后产出一个在页面上看得见、但所属用户永远找不到
> 的场景 —— 那比一个说清原因的报错难查得多。

### 9.6.6 结构化输出(JSON 模式)

调用时带 `{"responseFormat": "json"}`,Agent 就返回 JSON 而不是自然语言 —— 设备状态会
变成 `{"deviceId": "bedroom-light-1", "power": false, "brightness": 80}`,可以直接进
脚本。

- **不影响路由。** 规则里明确写了「格式变、路由不变」,所以一个 JSON 请求该问专家 Agent
  还是会问(线上验证过:安全类问题仍然走了 home-security)。
- **规则追加在最后**,这一点是有意义的两次:格式冲突时靠后的指令赢(admin 的治理
  prompt 可能要求自然语言);而 per-request 内容必须排在缓存前缀之后,否则会打掉
  prompt cache 命中。
- **靠 prompt 不够。** 一个**委派**过的 turn 会把 JSON 包在 ```` ```json ```` 代码块里
  —— 总结完专家 Agent 的自然语言之后,模型正处在 chat 排版模式。代码里的
  `unfence_json` 会剥掉它,且只在 JSON 模式下剥。和 `⟦A2A:…⟧` 标记是同一个结论:
  **必须对每条回复都成立的性质,由 Harness 保证,而不是靠 prompt 请求。**

### 9.6.7 聊天里的「这个回答是怎么来的」

Chatbot 每个回答下面有一个默认折叠的小节,列出这一轮实际调用了哪些 tool(按顺序)。

它存在的理由:**一个委派来的答案和一个编造的答案读起来一模一样。**「你最大的风险是
IoT 网络没做隔离」这句话,无论是受治理的专家 Agent 产出的还是编排器自己现编的,都同样
流畅 —— 这正是 `scripts/probe-routing.py` 必须读 span 而不是读回复文本的原因。这个面板
把同一份证据摆在读答案的人面前。

数据来自这一轮已经推送的进度事件(见下条),所以**零额外成本、即时出现**;如果改成查
`aws/spans`,就要为「几秒前流里已经说过的事」付一次 10-20s 的 Logs Insights 查询。

### 9.6.8 委派时的进度提示

委派一轮要约 31s,以前这段时间聊天窗口只有一个不动的「思考中…」。现在请求带
`{"stream": true}` 时,runtime 返回 **SSE**:模型每调一个 tool 推一帧 `progress`,最后
一帧 `answer`。线上实测一个三域请求:

```
+12.0s  progress  a2a_home_security_agent_risk_assessment
+13.1s  progress  a2a_energy_optimization_agent_estimate_savings
+13.8s  progress  a2a_knowledge_qa_agent_answer_from_docs
+44.8s  answer
```

所以用户在 12s 就看到「正在询问 Home Security specialist…」,而不是等到 45s 才看到
任何东西。

**为什么不是流式输出正文:** 模型必须等它刚调的那个 tool 返回,才能开始写答案。实测
第一个正文 token 在 +8.13s,而第一个 token(是个 **tool 调用**)在 +1.88s —— 所以
「首个正文 token」的下限就是专家 Agent 自己的耗时,换 transport 改变不了它。能提前拿到
的是专家 Agent 的**名字**,所以推的是 tool 生命周期,不是 token。

这是**按请求 opt-in** 的,因为返回**类型**变了:返回 generator 会让
`BedrockAgentCoreApp` 输出 `text/event-stream`,任何还在做 `response.json()` 的调用方
会拿到解析错误而不是回复。语音、评估用的 harness、以及两个 A/B 分支都保持原来的 JSON
返回 —— A/B 分支是刻意排除的:bundles runtime 和 optimization gateway 都不保证不缓冲地
透传流式响应,而一个「静默退化成 30s 空白等待」的实验分支比没有进度提示更糟。

### 9.6.9 跨 Agent 共享记忆

八个专家 Agent 现在都能读到编排器写入的那一份用户记忆(facts + preferences),命名空间
按用户分区、**不带 Agent 维度**。效果是:用户对主 Agent 说过「我喜欢暖光」,之后让灯效
Agent 做场景时它就会用暖色调。

对运维来说要知道三件事:

- **只读。** 写入仍然只有编排器做,而且这条约束由 IAM 保证 ——
  `A2ASharedMemoryRead` 只授予 `RetrieveMemoryRecords`。理由:专家 Agent 收到的是一条
  自包含的委派指令,它写进去的东西之后每次检索都会以「没有上下文的半句话」返回。
- **actor id 是 `{brand}_{sub}`**(sanitize 后;以前是邮箱,两个品牌可能同邮箱),主 Agent 和子 Agent 共用
  `shared/memory_actor.py` 这一个函数。两边如果算得不一样,不会报错 —— 各自得到一份
  能用、私有、只有一半内容的记忆,症状是「子 Agent 从来不记得我说过的话」。
- **Memory 不可用时子 Agent 照常回答**(软失败),只是答得没那么贴合。

### 9.6.10 示例提示词库(Chatbot)

Chatbot 输入框左侧有一个图标按钮,打开右侧的**示例提示词抽屉**:74 条示例、21 个能力
分组(以 `shared/prompt-examples.json` 为准)、可按中英文搜索。点一条示例只会把它**填进输入框**,不会直接发出去 —— 演示时讲解
者需要先说明这条要演什么。

对运维/演示来说有三点值得知道:

- **任何时候都能打开。** 欢迎页的快捷 chips 依然保留,但那些只在「还没说过话」时显示;
  抽屉不受此限制。此前唯一能看到「这个 Agent 会什么」的地方就是欢迎页,**一开口就永久
  消失了**。
- **和模拟数据是同一份来源。** 示例正文存在 `shared/prompt-examples.json`,Chatbot 渲染
  它,`scripts/simulate-users.py` 也读它来生成演示流量(§10.3)。所以「演示覆盖了什么」
  和「Chatbot 里能点到什么」不会各说一套。
- **有覆盖率测试兜底。** `shared/tests/test_prompt_examples.py` 会解析 8 个 AgentCard,
  断言 21 个已发布 skill(`test_all_twenty_one_skills_are_accounted_for`)每一个都被某条示例覆盖;反向也断言示例没有指向已不存在的
  skill。新增一个 skill 却忘了写示例 → 测试失败,而不是等到演示当天才发现「这个 Agent
  没人演」。

标了「较慢」徽章的示例(browser-use / code-interpreter)实测单轮 19-141 秒,演示排期时
留够时间。

---

## 10. Agent 运维统计大屏与演示前数据准备

### 10.1 大屏在哪、看什么

**Admin Console → Discover → Overview**,在 Demos 下方。按运维监控大屏布局:顶部一条六信号状态条(活跃会话 / TTFT P95 / 错误率 / QPS / Token 合计 / 评估质量均分),下面三行成对面板。

- **时间范围**:24h / 7d / 30d / 60d / 90d 分段切换。60d/90d 是 2026-08-11 加的,加之前先测了:90 天单次 Logs Insights 查询 **3.2s / 22s 预算**,扫描量从 30d 到 90d 只涨 8%,所以长窗口不需要分片、不需要改查询。
- **品牌筛选**(顶部,时间范围旁边,2026-10-02 起):选一个品牌后,Token 趋势 / 合计 / 归因、预算、满意度、版本面板的租户覆盖数只算该品牌。健康度与延迟(CloudWatch 运行时指标)、评测、A/B、版本与 endpoint、TTFT 百分位没有品牌维度,仍是所有品牌的,这些面板会标 **全部品牌**。品牌管理员(§3.4)的筛选锁定在自己的品牌上,
  这几块跨品牌的面板对他们直接不返回(TTFT 百分位为空),页面上有一条提示说明。
- **成本归因维度**:按用户 / 按入口环境 / 按 Agent 运行时 / 按品牌。按用户以 Cognito sub 分桶、显示邮箱(不同品牌的用户可能同邮箱);按入口环境先看用户自己的行,再看品牌的,否则 `default`;归不到品牌的会话(早期按邮箱记的会话行、未绑定的用户)显示为 `(unattributed)`,不会被丢掉。
- **每张图都有表格视图**,数值不必靠悬浮才能看到。
- **数据缓存 5 分钟**,右上角"刷新"可强制重新聚合。

### 10.2 哪些是真实数据,哪些是模拟

2026-10-02 起没有任何卡片是模拟值了(**演示数据** 标记还在代码里,但没有面板再用它):

| 卡片 | 真实性 | 说明 |
|------|--------|------|
| 实时健康 | ✅ 真实 | 但 **活跃会话数是账号级**(CloudWatch 的 `ActiveSessionCount` 没有按 Runtime 拆分的维度) |
| Token 成本趋势/归因 | ✅ Token 真实 | **美元成本无法按用户或 Agent 拆分**(Cost Explorer 只到账号级),所以只归因 Token 数量 |
| 成本预算消耗 | ✅ Token 真实(2026-10-02 起) | 每个品牌本月至今(UTC 自然月,与所选时间范围无关)的 Token 用量,对比品牌页设置的 `tokenBudgetMonthly`(§4.6)。没设预算的品牌显示"未设置预算";查询失败显示"未知",不是 0。**只做报表,不拦截** |
| 评估通过率与漂移 | ✅ 单变体真实 | **A/B 对比目前无数据**(配置存在但 A/B test 已 STOPPED),显示空状态而非编造曲线 |
| 活跃版本与发布状态 | ✅ 版本真实 | **灰度阶段是推导值**,由 Gateway A/B test + `tenant_env` 推出,不是 AgentCore 原生字段 |
| 用户满意度 | ✅ 真实(2026-08-11 起) | 来自 Chatbot 每轮回复下的 👍/👎,写入 `smarthome-feedback` 表。含 CSAT、赞踩比、逐日负评率、**按被委派专家 Agent 的拆分**、按品牌的拆分、最近的反馈原因。投票按投票人已验证的 sub 记,并记下其品牌;请求体里的 `userId` 不被采信。**没有投票时显示「尚无反馈」,不会显示 CSAT 0** |

> **口径提醒**:TTFT 不存在于 CloudWatch 指标中,只能从 `aws/spans` 里 Strands `chat` span 的 `gen_ai.server.time_to_first_token` 取,所以这部分加载要 5-20 秒(快指标先出,Token 卡片后填充)。错误率在窗口内无流量时显示 `--` 而不是 `0%`。

### 10.3 演示前准备:生成模拟数据(每次演示必做)

刚部署完、或者环境闲置几天后,大屏和 AgentCore Evaluation 都是空的 —— 它们只反映**真实流量**。演示前用模拟用户脚本跑一遍,大屏就会有完整数据。

`scripts/simulate-users.py` 会创建几个测试用户,让它们像真实用户一样和 Agent 对话,覆盖 Agent 的全部功能。测试用户通过 Cognito 登录、走与聊天机器人**完全相同**的 bearer token(idToken)`/invocations` 路径(请求体不带 `userId`,身份只取自 token),所以产生的 span、Token、会话和评估分与真实流量**无法区分** —— 不是往数据库里塞假数据。

对话内容来自 `shared/prompt-examples.json`,和 Chatbot 里的「示例提示词」抽屉是**同一份文件**(见 [§9.6.10](#9610-示例提示词库chatbot))。所以「演示能覆盖什么」和「Chatbot 里能点到什么」永远一致,新增能力写一条示例即可同时进入两边。

#### 前置条件

| 条件 | 说明 |
|------|------|
| 已完成 `./deploy.sh` | 脚本从 `cdk-outputs.json` 和 admin Lambda 的环境变量读取配置 |
| venv 已激活 | 只依赖 `boto3` + `requests`,均已在 venv 中 |
| `SIM_USER_PASSWORD` | 必须设置,不硬编码在仓库里。需满足 Cognito 密码策略:≥8 位,含大写、小写、数字、符号 |
| 管理员密码可读 | `setup` 要以平台管理员身份调 Admin API。密码不再是栈输出:`scripts/admin_credentials.py` 先看 `SMARTHOME_ADMIN_PASSWORD`,否则用你自己的 AWS 凭证读 Secrets Manager 的 `smarthome/admin-password`(需要该 secret 的读权限),从不打印。`status` 不需要它 |

#### 标准演示前流程

```bash
cd <repo-root>
source venv/bin/activate
export SIM_USER_PASSWORD='SomeStrong#Pass1'

# ① 创建并配置 9 个 persona(幂等 —— 已存在则复用,可反复跑)
python3 scripts/simulate-users.py setup

# ② 生成对话数据(轻量层,52 轮对话,约 3.5-5 分钟)
#    跑完会自动按 persona 的满意度倾向投真实的赞/踩票
python3 scripts/simulate-users.py run

# ③ 等 2-3 分钟,然后打开 Admin Console → Overview,时间范围切 24h
```

**演示要展示 code-interpreter 或 browser-use 时**,追加跑一次 heavy 层(实测约 190 秒):

```bash
python3 scripts/simulate-users.py run --heavy --personas dave,erin
```

**演示要展示 60d / 90d 长时间范围时**,让投票铺开到过去若干天,否则长窗口里所有数据挤在今天一根柱子上:

```bash
python3 scripts/simulate-users.py run --days-back 45
```

> **`--days-back` 只能移动本脚本自己写的行**(反馈投票)。span 和评估分的时间戳由 AgentCore 写,**无法伪造** —— 所以 90 天视图里今天之前的曲线本来就是稀疏的,那是真实情况,不是 bug。想填满就得往真实遥测里注入假数据,那等于把演示效果建立在被污染的观测数据上。

#### 四个子命令

| 命令 | 作用 | 耗时 |
|------|------|------|
| `setup` | 建用户 → 授权工具 → **等 Cedar 策略变 ACTIVE** → 写差异化配置(模型 / 入口环境) | 约 1-2 分钟(大部分在等 Cedar) |
| `run` | 按 persona 并发跑场景,每轮记录 JSONL,结束打印汇总表 | 轻量 1.5-3.5 分钟(实测 97s 热 / 212s 含冷启动);`--heavy` 再加约 3 分钟 |
| `status` | 列出现有模拟用户及其模型 / 入口环境 / 权限数,以及 Cedar 策略状态和已记录轮数 | 数秒 |
| `teardown --yes` | 回收授权 + 删除用户(**只删 `simuser+` 前缀**) | 约 1 分钟 |

常用参数(注意归属的子命令不同):

| 参数 | 属于 | 作用 |
|------|------|------|
| `--personas alice,bob` | `setup` / `run` | 只处理指定 persona(默认全部 9 个) |
| `--heavy` | `run` | 追加 code-interpreter 和 browser-use 场景 |
| `--rounds N` | `run` | 重复整套场景 N 次,想要更多数据点时用 |
| `--no-grant erin` | `setup` | 故意不给某个 persona 授权,用来产生"工具不可用"的真实错误数据 |
| `--days-back N` | `run` | 把满意度投票铺开到过去 N 天,让 60d/90d 视图有数据(默认 0 = 全在今天) |
| `--no-feedback` | `run` | 跳过投票,只产生对话流量 |
| `--yes` | `teardown` | 跳过确认提示 |

#### 9 个 persona 覆盖什么

每个 persona 刻意配了不同的模型、入口环境和场景侧重,这样大屏的成本归因图表会出现**多行真实数据**,而不是全塞进一个桶 —— 这正是演示"千人千面"要看到的效果。

| persona | 模型 | 入口环境 | 覆盖的功能 |
|---------|------|---------|-----------|
| `alice` | Opus 4.6 | default | 四类设备控制(LED / 风扇 / 烤箱 / 电饭煲)、设备发现、一键全开 |
| `bob` | Sonnet 4.6 | default | 企业知识库检索、天气查询(`http_request`)、越界拒答 |
| `carol` | Haiku 4.5 | ab-bundles | 多轮记忆延续(第三轮要求复现前两轮偏好)、用户反馈技能 |
| `dave` | Kimi K2.5 | ab-targets | code-interpreter 数据分析 + 绘图(heavy) |
| `erin` | Sonnet 4.5 | default | browser-use 真实网页操作(heavy)、拒答、模糊指令澄清 |
| `frank` | Sonnet 4.6 | default | **灯效 Agent + 场景联动 Agent**(氛围灯、音乐/观影盛宴) |
| `grace` | Haiku 4.5 | ab-bundles | **任务管理 Agent**(含日出日落触发)、多设备编排 |
| `henry` | Opus 4.6 | ab-targets | **能耗优化 + 家庭安全 Agent** |
| `iris` | Sonnet 4.5 | default | **家电维护、文档问答、三专家并发委派** |

后四个是 2026-08-11 加的,补的是一个真实缺口:**在此之前 8 个专家 Agent 一个都没有流量**,所以大屏「按 Agent 运行时」归因无从归因,演示也根本演不出委派。全套 55 轮(轻量 52 + heavy 3),此前是 26 轮。

实测单轮耗时:轻量场景 3-25 秒;heavy 场景 19-141 秒(browser-use 是最慢的那个,且会占用真实 DCV 浏览器会话);三专家并发那一轮实测 52-69 秒。persona 之间并发跑,单个 persona 内部串行(对话本身有先后顺序)。

#### 满意度投票

`run` 结束后,每个 persona 会对自己刚才的对话投赞/踩票,走的是**和真人完全相同**的那个 API,行上标 `source="sim"`。每个 persona 有自己的满意度倾向(0.7-0.8),所以卡片上是一条真实分布,而不是一个平的数字。

大屏会注明「其中 N% 的投票来自用户模拟器」。**只有管理员 token 能写 `source=sim` 或指定 `ts`** —— 这条披露是这张卡唯一的诚实性保障,如果任何客户端都能把票标成模拟,那个百分比就没有意义了。

#### 跑完检查什么

打开 **Admin Console → Overview**,时间范围切 **24h**,确认:

- **状态条**有值:活跃会话数、TTFT P95、Token 消耗合计、评估质量均分
- **Token 成本归因**切"按用户"能看到多个 `simuser+*` 行;切"按入口环境"能看到 default / ab-bundles / ab-targets;切"按 Agent 运行时"只会看到 `smarthome_smarthome.DEFAULT` **一行** —— 模拟流量全部走 text runtime,这是预期的(表格视图能看到该运行时用过的多个模型)
- **评估通过率与漂移**表格里有 8 个评估器出分
- **用户满意度**有 CSAT 分数和赞踩比,并注明模拟流量占比;「按被委派专家 Agent」能看到分拆
- **错误率**应该是 0.0%(若明显偏高,见下方排障)

运行日志在 `scripts/sim-results/{persona}.jsonl`(已 gitignore),每行含耗时、HTTP 状态、回复片段、是否命中工具 —— 排查某轮为什么失败时看这个。

#### 排障

| 现象 | 原因与处理 |
|------|-----------|
| `SIM_USER_PASSWORD is not set` | 忘了 export;或密码不满足 Cognito 策略 |
| `setup` 报 Cedar 策略未全部 ACTIVE | 授权没生效 —— 见 [§4.2](#42-c-端用户权限配置运维管理员操作路径) 那个"保存成功不等于生效"的坑。**别跳过这一步直接 `run`**,否则会产出一堆"工具不可用"的假数据 |
| 大屏还是空的 | ①等 2-3 分钟(CloudWatch 摄取延迟);②大屏有 5 分钟缓存,点右上角"刷新"强制重算;③确认时间范围是 24h 而不是 7d |
| 汇总表里有 err | 首轮常见(Runtime 冷启动),脚本会自动重试一次。持续失败查对应 JSONL 里的 `error` 字段 |
| `AGENT_RUNTIME_ARN missing from the admin Lambda env` | 单独跑过 `cdk deploy` 会把这个环境变量重置成占位符。重跑 `bash scripts/06-deploy-agentcore.sh` 修复 |
| 专家 Agent 相关的请求回「超出我当前的工具、技能与代理能力范围」 | 该用户没有对应的 **A2A 技能授权**。`setup` 只授予 MCP 工具,A2A 授权要在 **Admin Console → Build → 子 Agent 策略**(`#/subAgentPolicy`)里给(Integration Registry 只读)。8 个专家全部有已批准记录、共 21 个 skill 可授权;目录为空时的排查见 [§11.11](#11-其他重要事项) |
| 满意度卡片显示「尚无反馈」 | 该时间范围内没有投票。跑 `run`(会自动投票)或在 Chatbot 里点几下赞/踩。**空表不会显示成 CSAT 0** —— 那会把「没数据」画成「评分极低」 |
| 某个 Runtime(voice / A2A / bundles)的 Token 不出现在大屏上 | 该 Runtime 没进白名单。span 与评估指标上的 `service.name` 是**精确匹配**,大屏只聚合 `dashboard._all_runtime_arns()` 给出的 Runtime:`AGENT_RUNTIME_ARN` + `VOICE_AGENT_RUNTIME_ARN` + **Registry 中 APPROVED 的 AGENT 记录**的 card `url` 解析出的 Runtime(`_registry_runtime_arns`,缓存 5 分钟)+ `DASHBOARD_EXTRA_RUNTIME_ARNS`。所以已批准的 A2A 子 Agent 一般会自动出现;仍缺失时看它的记录是否 APPROVED、card `url` 能否解析到 Runtime(admin Lambda 日志里有 `dashboard allowlist: N runtime ARN(s) from the Registry`)。没有 Registry 记录的 Runtime(bundles 等)只能靠环境变量:重跑 `bash scripts/06-deploy-agentcore.sh`(会补上 bundles runtime),或 `python a2a-agent-registry/deploy.py --only patch-text-agent` |

#### 安全边界

一切都限定在 **`simuser+` 邮箱前缀**内,`Provisioner._guard()` 对其他邮箱直接抛异常 —— `teardown` **不可能**误删真实用户。`setup` 是幂等的:已存在的用户会复用而不是重建,所以反复跑不会在 Cognito 里堆垃圾账号。

演示结束后建议 `teardown --yes` 清理,保持用户池干净;不清理也不影响下次 `setup`。

更多实现细节见 [`scripts/sim/README.md`](../scripts/sim/README.md) 与[架构文档 §9.16](./architecture-and-design.md#916-simulated-end-users-test-data-generation)。

---

## 11. 其他重要事项

### 11.1 Knowledge Base 管理要点

- **文档三种范围(2026-10-02 起)**: 每个文档属于一个范围,上传时在 **Knowledge Base** 页的范围下拉里选:
  **平台**(所有用户可查,存 `platform/`)、某个**品牌**(只有绑定到该品牌的用户可查,存 `brands/<id>/`)、某个
  **用户**(只有他本人可查,按 sub 选,存 `users/<sub>/`)。能不能查到只看 Admin API 同步写的 `*.metadata.json`
  sidecar(`scope` / `brand` / `owner`),不看目录。用户按 **sub** 归属,不按邮箱:不同品牌的用户可能同邮箱。
  "全部文档"视图里每行都显示自己的范围。
- **检索规则**: kb-query Lambda 用调用方的 sub,并从服务端绑定读其品牌,只返回 平台 + 本品牌 + 本人 的文档;
  没有品牌的账号只拿平台和本人的,读绑定失败只少拿品牌文档,权限只会收窄不会放宽。
- **旧文档要迁移**: 旧布局 `__shared__/`、`<email>/` 下的文档在新过滤条件下**谁都查不到**,页面上标为"未迁移"并给出
  警告。用 `scripts/migrate-kb-docs-to-scopes.py`(默认只出报告,`--apply` 才写)把它们挪到 `platform/` 和
  `users/<sub>/`。邮箱对应不到用户、或对应到多个用户(跨品牌同邮箱)的会留在原处并列在报告里,由管理员在控制台决定
  删除还是重新上传。必须在新的 kb-query Lambda 上线**之后**再跑,顺序见
  [部署手册 §0](agentcore-deploy-runbook.md#0-环境准备-演示前-10-分钟做完)。
- **每次上传/删除后必须点 Sync**,触发 Bedrock `StartIngestionJob` 才会把新文档向量化(查 **Knowledge Base → Sync Status**)。
  2026-10-02 之前,大部分文档其实**没进索引**:旧向量索引没有元数据配置,Bedrock 存的分块文本被算作可过滤元数据
  (每个向量上限 2 KB),3 个文档里有 2 个自 2026-04 起每次同步都失败("Filterable metadata must have at most 2048
  bytes")。`scripts/rebuild-kb-index.py` 已把线上 KB 迁到 `smarthome-kb-index-v2`(分块文本与 Bedrock 元数据设为
  不可过滤),现在同步能索引全部文档。Sync Status 里出现 `numberOfDocumentsFailed` 不为 0 时,先看失败原因,不要当成正常。
- **品牌管理员**(§3.4)只看得到、改得了 `brand:<本品牌>` 和 `user:<本品牌用户>` 两种范围的文档;页面默认打开在本品牌上。
  他们点 Sync 同步的是**整个**知识库。
- **内容护栏**: 查询里的提示词攻击在 Gateway 上被拒;检索结果里夹带给模型的指令或密钥(卡号、SSN、AWS 密钥、密码)会让
  整个结果被扣下(§4.7)。所以上传文档前先确认里面没有这类内容,否则检索到它的查询结果都会被整个扣下。
- **`user_id` 防篡改**: 文字 Agent、语音 Agent 和知识问答子 Agent 都从已验证的 token 注入调用方的 **sub**,LLM 看不到也改不了;
  Gateway 上的 Cedar forbid `UserIdBinding_query_knowledge_base` 要求 `user_id` 等于 `principal.id`,所以绕过 Agent 直接调
  Gateway 的用户也伪造不了(§4.1)。品牌不是参数,Lambda 自己读绑定,请求无法指定别的品牌。2026-10-02 曾有约 4 小时
  文字侧每次查 KB 都被拒:Memory actor 改成 `{brand}_{sub}` 后文字 Agent 把它当作 `user_id` 传了,当时按 email 的绑定拒掉了它。

### 11.2 Agent Prompt 编辑的三个层级

- 平台 + 品牌 + 用户 **additive** 拼接: `effective = (global 或内置提示词) + "\n\n" + brand + "\n\n" + user`,空的部分省略。
  平台这一行是**整段**提示词,设了就顶替内置提示词;品牌人设和用户追加内容**永远只是追加**。以前只有用户行、没有平台行时,
  Agent 会把那段追加内容当成整段系统提示词来跑,现在不会了。
- 语音提示词同样三层(各层的 `__prompt_voice__` 行);平台没设时,底是语音的内置提示词 `VOICE_SYSTEM_PROMPT`,
  不是文字的 —— 把品牌人设追加到文字提示词后面交给 Nova Sonic,它是跟不了的。
- 文本 Agent 和语音 Agent 提示词**独立**(语音提示词包含 MCP 前缀的工具名 `SmartHomeDeviceDiscovery___discover_devices`),切勿把文本 prompt 直接复制到 voice 侧,否则工具路由失效。

### 11.3 Voice Agent 的限制

- Nova Sonic **单 turn 只能调一个工具**。多设备操作必须通过**复合工具** (`turn_on_all_devices`) 在 server 端打包。若需扩展 "晚餐模式" 等场景,按 `voice_session.py._build_turn_on_all_tool` 的模板封装。
- `BidiAgent` 不支持 `AgentSkills` 插件,只能把**单个** operational skill (`all-devices-on`) 内联进 system prompt;太多 skill 会让 Nova Sonic 忽略工具。

### 11.4 Memory 策略可选项

AgentCore Memory 内置 5 种策略(`SEMANTIC` / `SUMMARIZATION` / `USER_PREFERENCE` /
`EPISODIC` / `CUSTOM`),本方案把**四种内置策略全部启用**(`CUSTOM` 需要自带 prompt,
未用)。长期策略为异步抽取(可能数十秒才落地),勿依赖同 session 内立即生效。

**`EPISODIC` 有两点和其余三种不同,排查时先确认这两条,否则很容易误判成配置错误:**

1. **它的 namespace 是按 strategy 组织的,不是按用户。** 文档规定 episode 存在
   `/strategy/{memoryStrategyId}/...` 下,本方案用 actor 一级
   (`/strategy/{id}/actor/{actorId}/`)以隔离用户。**写成 `/users/{actorId}/episodes`
   API 会接受,然后永远是空的** —— 实测:同样 6 条 event,semantic 与 user_preference
   约 50s 就落地,而 namespace 写错的 episodic 六分钟一条都没有。strategyId 是创建策略
   时才生成的,所以由部署脚本解析后写进 `MEMORY_STRATEGY_EPISODIC_ID`;这个变量缺失时
   agent **跳过**该 namespace 而不是猜一个(猜错就是永久静默无结果)。
2. **只有当 AgentCore 判定一段 episode「已完成」才会产出记录。** 文档原文:对话还没结束时
   「系统会等着看对话是否继续」,所以生成更慢。**会话进行中查到空是正常的**,不代表配置有问题。

给已存在的 memory 追加 EPISODIC 要用
`UpdateMemory(memoryStrategies={"addMemoryStrategies":[...]})`;该接口会拒绝
「不在 reflection namespace 之下」的 episodic namespace,所以要把
`reflectionConfiguration.namespaces` 设成同一个值。重建 memory 会丢掉已有全部记录。

### 11.5 成本与规模

- **S3 Vectors** 替代了 OpenSearch Serverless (节省约 $350/月固定底线),按向量数+查询计费。
- **Cedar 单策略** 最多约 3,800 个 `principal.id`;超量需要切换为 group-based 策略。
- **Registry 配额**: 默认每账号 ≤ 5 registries;本方案复用一个 `SmartHomeSkillsRegistry` 同时装 `AGENT_SKILLS` 与 `A2A` 描述符。
- **Evaluator 配额**: 默认每 region ≤ 1,000 个,最多 100 个 active。

### 11.6 排障 "黄金五步"

1. **Sessions tab 确认用户 session 还活着** → 必要时 Stop 让其重建。
2. **Remote Shell 查环境变量 + skill 加载** → 80% 配置类问题在此暴露。
3. **看 `chat` span** → token 用量、工具路径、报错 stacktrace。
   **注意 log group 换过位置**:2026-08-05 起 span 写在每个 runtime 自己的
   `/aws/bedrock-agentcore/runtimes/{runtimeId}-DEFAULT`(`spans` 流)里,不再是
   账号级的 `aws/spans` —— 见 [§11.9](#11-其他重要事项)。
4. **Tool Policy 切 LOG_ONLY 重放** → 鉴别是 Cedar 拒绝还是模型没调工具。KB 查询、委派被拒或 KB 结果被扣,还可能是
   §4.7 的 Guardrail 策略。
5. **Quality Evaluation 跑一次 offline eval** → 判断回归是提示词还是模型引起。

**在这五步之前,先排掉「配置指向了错的东西」这一类** —— 它最省时间,也最容易被误诊成上面
任何一步:

```bash
./venv/bin/python scripts/check-registry-wiring.py   # 4 个 REGISTRY_ID 消费方是否一致
./venv/bin/python scripts/sync-agent-code.py --check  # 部署的是不是当前代码
```

> **一条通用的排查纪律:确认你查的是哪一个 namespace / 哪一份副本 / 哪一个容器。**
> 「`GetRegistry` 报 404」看着像 id 失效,但 id 正确而 namespace 用错时报的是同一个错
> (§11.11);「功能不生效」看着像逻辑 bug,但可能部署的是五小时前的副本(§2.5);
> 「改了环境变量没用」看着像没保存,但暖容器仍在跑旧值。**一个无法区分两种原因的观察,
> 对任何一种都不是证据。**

### 11.7 变更安全清单

- 改 Prompt / Skill → DynamoDB 即时生效,不需 `agentcore deploy`。
- 改 Agent Python 代码 → 必须 `bash scripts/06-deploy-agentcore.sh`;若手动跑
  `agentcore deploy`,**必须**按 [§2.5](#2-agent-代码快速部署) 的几条命令来(含 `--bundles` / `--voice`)。
- 改 CDK (Lambda / IAM / API GW) → `bash scripts/04-cdk-deploy.sh`,**然后必须再跑
  `python scripts/setup-agentcore.py`** —— 见下条。
- 改 Cognito 用户组 / 添加 admin → Cognito 控制台直接操作,不走 CDK。
- **不要手工改 `REGISTRY_ID`**(或任何 `setup-agentcore.py` 负责的变量)。真值在
  `agentcore-state.json` 里,重跑该脚本即可;手工改一次就会让四个消费方失去同步,而症状
  (可授权的 A2A Agent 变少)看不出是配置漂移。2026-08-10 就这么错过一次,详见 §11.11。
  改完用 `scripts/check-registry-wiring.py` 自查。

### 11.8 ⚠️ `cdk deploy` 会静默抹掉 admin Lambda 的一半环境变量

**一句话**:`setup-agentcore.py` 部署后补写的那批变量(`GATEWAY_ID`、`MEMORY_ID`、`OPTIMIZATION_*`、
`DASHBOARD_EXTRA_RUNTIME_ARNS`、`KB_ID` 等),会被任何一次**改动了 CDK 声明环境变量表**的
`cdk deploy` 静默重置掉(只改代码不会触发,所以看起来像偶发);`REGISTRY_ID` / `AGENT_RUNTIME_ARN`
则会**留在表里但变回 `PLACEHOLDER_SET_BY_SETUP_SCRIPT`** —— 所以必须按值核对,不能按个数。
机制见架构文档 [§9.3 Runtime Configuration Injection](architecture-and-design.md#93-runtime-configuration-injection);
哪一侧拥有哪个变量以 `cdk/lambda/admin-api/tests/test_env_contract.py` 为准。

| 丢失的变量 | 表象 |
|---|---|
| `GATEWAY_ID` | `/tools` 只返回内置工具 → **Tool Policy 弹窗里一个 Gateway 工具都没有**,管理员根本无法授权/撤销 `control_device` |
| `REGISTRY_ID` | A2A 目录为空 → 保存权限时报 "recordId … is not an approved A2A record";或 `registryId` 正则校验失败 |
| `OPTIMIZATION_*` | `/optimization/*` 返回 ConfigurationError |
| `DASHBOARD_EXTRA_RUNTIME_ARNS` | 大屏漏掉子 Agent 的 token;**Optimization 的 agent 下拉框认不出子 Agent**(报 "agentType must be text&#124;voice&#124;tool_desc") |

**预防**:要改 CDK 声明的 environment 时,部署前先存一份,部署后按名字合并回去:

```bash
aws lambda get-function-configuration --function-name smarthome-admin-api \
  --query "Environment.Variables" --output json > /tmp/admin-env-before.json
```

**修复**: 重跑 `python scripts/setup-agentcore.py`(它是往现有环境变量上合并,不是覆盖),
然后 `cd a2a-agent-registry && python deploy.py --only patch-text-agent` 补回 A2A 的
8 条 Runtime ARN。

**核对**:按**名字和值**核对,不要按个数(占位符不改变总数)。

```bash
# 这四个必须有真实值,不能是 null,也不能是 PLACEHOLDER_*
aws lambda get-function-configuration --function-name smarthome-admin-api \
  --query "Environment.Variables.[GATEWAY_ID,REGISTRY_ID,MEMORY_ID,OPTIMIZATION_GATEWAY_ID]"

# Registry 那条链单独有一键自查(比对 4 个消费方 + registry 可用性)
./venv/bin/python scripts/check-registry-wiring.py
```

新增变量时按 `test_env_contract.py` 选边。

### 11.9 ⚠️ span 的 log group 换过位置,查错地方会看到空数据

**症状**:手工查 span(或自己写 Logs Insights)结果为空,但系统明明在用。

**原因**:**2026-08-05 起(主 Agent)/ 2026-08-09 起(八个 A2A 子 Agent)** span 不再写账号级的
`aws/spans`,而是写每个 runtime 自己的 `/aws/bedrock-agentcore/runtimes/{runtimeId}-DEFAULT`
(`spans` 流)。查旧位置不报错,只是匹配 0 条。控制台大屏已同时查两处并合并;切换经过、为什么保留旧
group,见架构文档 [§8.9](architecture-and-design.md#89-per-login-session-id-and-session-tracking)。

自己排查时要注意两点:

- **`StartQuery` 只要有一个 group 不存在,就整条请求失败**(`ResourceNotFoundException`)。
  已经拆掉、但还留在 `DASHBOARD_EXTRA_RUNTIME_ARNS` 里的子 Agent runtime 会让查询整体失败 ——
  手工查时只列存在的 group。
- **`POST /invocations` 这个 span 在 `opentelemetry.instrumentation.starlette` scope 下**,
  不在 Strands 的 scope 里;只按 Strands scope 过滤会漏掉它。

手工查最近的 span:

```bash
aws logs start-query --region us-west-2 \
  --log-group-names "/aws/bedrock-agentcore/runtimes/<runtimeId>-DEFAULT" \
  --start-time $(( $(date +%s) - 3600 )) --end-time $(date +%s) \
  --query-string 'fields @timestamp, name, attributes.gen_ai.tool.name as tool,
    attributes.gen_ai.usage.input_tokens as inTok, durationNano
    | filter scope.name = "strands.telemetry.tracer" | sort @timestamp desc | limit 30'
```

### 11.10 延迟与成本:先测量,再优化

`scripts/measure-baseline.py` 是这个仓库里所有性能结论的量具:10 条固定只读 prompt
(5 条快路径、5 条走不同专家 Agent)× N 轮,按 session id 关联 runtime 自己的 span,
归档成 JSON 便于跨周对比。`--compare <file>` 打印 before/after 表。

**最反直觉的一条:24.3s 平均耗时里约 7.1s 花在 AgentCore 里、还没进入我们的容器。**
runtime 没见过的 session id 约 7s,复用的约 0.4s。所以"16s 快路径"其实是约 8s Agent
工作 + 约 8s 平台建会话。只报 wall 会把平台冷启动记到 harness 账上,`--compare` 因此
**拒绝**拿 warm run 对比 cold run。

判断一个改动是否真的有效,先看波动:委派组 wall 波动 13%,快路径 30%。
**三轮取样下,快路径上小于约 15% 的改善和噪声无法区分。**

```bash
./venv/bin/python scripts/measure-baseline.py --repeats 3 --label baseline        # 冷
./venv/bin/python scripts/measure-baseline.py --repeats 3 --label baseline --warm # 热
./venv/bin/python scripts/ab-delegation-brief.py     # 单项 A/B:委派设备清单
./venv/bin/python scripts/ab-parallel-delegation.py  # 单项 A/B:并行委派
./venv/bin/python scripts/probe-routing.py           # 实际路由到哪(读 span)
PROBE_USER_PASSWORD=... ./venv/bin/python scripts/probe-routing.py --as <测试用户邮箱>  # 以测试用户身份探测,不需要管理员密码
```

每一列可以支撑什么结论,以及背后的设计取舍,见
[`agent-design-principles-zh.md`](agent-design-principles-zh.md)。上面这些脚本把结果写到
`docs/measurements/`(已 gitignore —— 基线只在同一套部署内可比,所以不入库)。

---

### 11.11 ⚠️ A2A 目录为空:两个 namespace 各有一套 registry

**症状**:Admin Console → Integration Registry(或 Tool Policy 的权限弹窗)里可授权的
A2A Agent 列表是**空的**,或者只有 3 个;给用户授权后,问安全/能耗类问题仍然回
「超出我当前的工具、技能与代理能力范围」。

**一条命令先定位**:

```bash
./venv/bin/python scripts/check-registry-wiring.py
```

它比对 4 个 `REGISTRY_ID` 消费方(admin Lambda、Skill ERP Lambda、orchestrator runtime、
`agentcore-state.json`),再确认该 registry 存在、`READY`、且有已批准记录。任何一项不符
就非 0 退出并打印具体差异。

**根因**:GA 的 `agent-registry` 与旧的 `bedrock-agentcore` 是**两个互不可见的 namespace,
各自持有一套 registry**,同一个 id 在另一个 namespace 里查不到 —— 所以 **`GetRegistry` 报 404
并不能证明 id 失效**,排查时必须说清用的是哪个 namespace(细节见架构文档
[Cross-service facts](architecture-and-design.md#cross-service-facts-all-measured-on-the-deployment)):

```bash
aws agent-registry-control     get-registry --registry-id Zuy3YNKrPQ5uwE9t   # READY,8 条 agent 记录
aws bedrock-agentcore-control  get-registry --registry-id Zuy3YNKrPQ5uwE9t   # ResourceNotFoundException
```

列记录时也要认准 namespace:

```bash
# GA:这才是 A2A 记录真正所在的地方
aws agent-registry-control list-registry-records --registry-id "$(
  python3 -c "import json;print(json.load(open('agentcore-state.json'))['registryId'])")" \
  --max-results 60 --query 'registryRecords[].{id:recordId,n:name,t:recordType,s:status}' --output table
```

**修法**:重跑 `scripts/setup-agentcore.py`,它会把两个 Lambda 都按 `agentcore-state.json`
patch 回去。**注意 `REGISTRY_ID` 是在模块导入时读取的**,改完环境变量后暖容器仍然用旧值
—— 要强制冷启动(改一次 `--description` 即可)才会生效。

> **别被这两个假原因带偏(2026-08-10 实测排除)**:不是 admin Lambda 的 botocore 太旧(部署包里是
> 1.43.68,带 GA service model;真太旧会直接 `UnknownServiceError` 而不是返回 200),也不是角色缺
> `ListRegistryRecords`(一直以 `agent-registry:` 前缀授着)。那次的真实原因是 `REGISTRY_ID` 被手工改成了
> 旧 namespace 里一个只有 3 条 agent 记录的 registry,于是「8 个专家」变成了「3 个」。
>
> 读失败和"本来就没有"现在可以区分:读失败时响应带 `catalogError`,控制台显示告警(而不是中性的
> 「暂无已审批的 A2A 智能体」)并禁用保存按钮。

> **当前状态(2026-08-12)**:8 个专家全部可授权(共 21 个 skill —— 2026-08-12 为能耗/安全/维护
> 三个专家各新增一个需要完整工具链的 skill:`usage_audit` / `advisory_review` / `service_forecast`,
> 新 skill 需要单独勾选授权)。
> `check-registry-wiring.py` 通过;`probe-routing.py` 读 span 确认 4 个专家 skill 被真实
> 调用,其中 `knowledge-qa` 与 `light-effect` 在旧 registry 里根本没有记录 —— 也就是说这
> 两个此前无法授权。

---

*最后更新: 2026-08-11*
