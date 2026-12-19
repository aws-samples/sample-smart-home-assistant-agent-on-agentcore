# Smart Home Assistant Agent — Agent Harness 管理平台

> **Agent Harness 管理平台**，以智能家居场景为示例，展示如何在 AWS AgentCore 上构建完整的 Agent 运维管控体系：技能编排、模型选择、工具权限（per-user Cedar 策略）、**企业知识库**、外部集成、会话监控、长期记忆查看和质量评估。

基于 AWS AgentCore Runtime/Memory/Gateway 构建的 AI 智能家居控制系统。用户可以通过聊天机器人用**自然语言文字**或**实时语音对讲**（Nova Sonic 双向流式）控制模拟 IoT 设备（LED 矩阵灯、电饭煲、风扇、烤箱）。管理控制台按 **Discover / Build / Deploy / Assess** 四个阶段组织 18 个页面，覆盖 Agent 全生命周期，其中 Overview 页内置 **Agent 运维统计大屏**（实时健康、Token 成本归因、评估漂移、版本发布状态）。**Skill ERP** 网站让普通用户可以自助发布技能到 **AWS Agent Registry**，审批通过后一键导入到技能目录。

> **实现原理、架构图、协议细节** 请参见 [`docs/architecture-and-design.md`](docs/architecture-and-design.md)。本 README 专注于**部署和使用**。

## 设计理念（先读这一节）

九个 Agent(一个编排器 + 八个 A2A 专家)跑在各自的 AgentCore Runtime 上。真正值得看的
不是拓扑,而是**哪些设计是被实测和线上故障逼出来的**。完整版见
[`docs/agent-design-principles-zh.md`](docs/agent-design-principles-zh.md),每条都配
代码位置(文件 + 符号名)与数字;这里只列最反直觉的五条。

**1. 会碰用户数据的 tool 必须是工厂,不能是列表。** 启动时建一次 tool 列表会把第一个
到达的用户钉死在后续每个请求上 —— 不报错、不打日志,Agent 照样流畅回答。这是一个长得
像"系统正常"的跨用户数据泄漏。`common/server.py` 按请求重建(`tools_factory(caller)`);`user_id` 从闭包里
来,**不出现在任何模型可见的签名里** —— 模型能填的参数,prompt injection 就能填。但对模型藏起来只挡住了模型:
持有有效 token 的用户可以绕过 Agent 直接调 Gateway、填别人的 `sub`。所以 Gateway 再用一条 Cedar
forbid 把 `user_id` 绑定到 token 的 `sub`(`scripts/tool_binding.py`)—— 前提是 schema 里**声明**了这个字段,
否则 Cedar 看不见它,策略照样 ACTIVE,却拒掉所有调用(实测)。

**2. 多数"性能优化"的预期实测方向是错的。** Spec 5 四个延迟阶段里只有 S2(委派时带设备清单,-10%)
符合预期,下面这些预期都被自己的测量推翻:

| 预期 | 实测 |
|---|---|
| Prompt caching 降延迟(AWS 文档:最高 85%) | 延迟 **2%**(噪声内),但 token **降 98%** |
| 并行委派需要新建 | Strands **本来就并发**,坏的是 transport(第三个委派直接崩) |
| 预热能省冷启动 | 闲置 100 分钟后首调只慢 **0.3s** —— 没东西可省,方案作废 |
| 流式透传把 TTFT 从 30s 降到个位数 | **做不到**:模型必须等 tool 返回才能写正文 |

所以先建测量工具(`scripts/measure-baseline.py`)再动手,不是流程洁癖 —— 三条优化互相
影响,不固定测量方法就只能"声称"改善。

**3. 延迟要分清哪部分不是你的。** 24.3s 平均耗时里 **7.1s 花在 AgentCore 里、还没进
容器**:全新 session id 约 7s,复用约 0.4s。所以"16s 快路径"其实是 8s Agent 工作 + 8s
平台建会话。只报 wall 会把平台冷启动记在 harness 账上 —— 两个方向都会错。

**4. tool 的 description 压得住 system prompt。** S2 把设备清单塞进委派消息、prompt
改成"别再调 discover_devices",部署两次都没效果 —— 因为 `discover_devices` 自己的
docstring 还写着 "Call this FIRST, every time"。它贴在模型正要决策的那个 tool 上,所以
它赢。**回复里完全看不出来**:答案一直是对的,优化从来没发生。

**5. 要防的不是崩溃,是"静默成功"。** 这个系统历史上几乎每个 bug 都报告成功:redeploy
"成功"却把所有 A2A 授权作废;大屏"没有数据"整整六天像是系统闲置;`agentcore deploy`
成功但打包的是旧代码。对策每次都一样 —— **在声称做了这件事的代码之外去断言它**:读
span 不读回复文本、按 botocore service model 校验而不是按文档、把部署副本和仓库
diff 一遍。

![architecture](screenshots/architecture.drawio.png)
![chatbot](screenshots/smarthomeassistant-chat.png)
![device simulator](screenshots/smarthomeassistant-devices-v2.png)
![admin console](screenshots/smarthomeassistant-admin.png)

## 前置条件

| 条件 | 版本 | 用途 | 安装方式 |
|------|------|------|---------|
| [Node.js](https://nodejs.org/) | >= 18.x | 构建 React 应用、运行 CDK | [下载安装包](https://nodejs.org/en/download) 或 [nvm](https://github.com/nvm-sh/nvm#installing-and-updating) |
| [npm](https://www.npmjs.com/) | >= 9.x | 包管理 | 随 Node.js 一起安装 |
| [Python 3](https://www.python.org/) | >= 3.12 | AgentCore 部署脚本、Agent 代码 | [下载安装包](https://www.python.org/downloads/) 或系统包管理器 |
| [AWS CLI](https://aws.amazon.com/cli/) | >= 2.x | AWS 凭证配置 | [官方安装指南](https://docs.aws.amazon.com/cli/latest/userguide/getting-started-install.html) |
| [agentcore CLI](https://www.npmjs.com/package/@aws/agentcore) | >= 1.7.0 | 部署 AgentCore 资源（Gateway / Runtime / Memory） | `npm install -g @aws/agentcore` · [Starter Toolkit 文档](https://aws.github.io/bedrock-agentcore-starter-toolkit/api-reference/cli.html) |
| [boto3](https://boto3.amazonaws.com/v1/documentation/api/latest/index.html) | >= 1.43.67 | 部署脚本中的 AgentCore / Agent Registry API 调用 | 见下方[快速开始](#快速开始)的 `pip install`（`scripts/01-install-deps.sh` 会自动升级） |
| AWS 账号 | — | 需开通 Bedrock AgentCore、Claude Sonnet 4.6 和 Nova Sonic 模型访问权限 | 见下方说明 |

> **agentcore CLI 走 npm，不是 pip。** 早期版本的本文档写的是 `pip install strands-agents-builder`，那个包提供的是 `strands` 命令（一个 Strands 示例 agent），**并不会**安装 `deploy.sh` 所需的 `agentcore`。正确方式是 `npm install -g @aws/agentcore`；`deploy.sh` 启动时会校验版本 >= 0.13.0（该版本修掉了一个会让 `agentcore deploy` 失败的 scaffold-test 回归）。升级用 `npm install -g @aws/agentcore@latest`。

**重要：** 部署前需在 [Bedrock 控制台 > 模型访问](https://console.aws.amazon.com/bedrock/home#/modelaccess) 中申请：
- **Claude Sonnet 4.6**（调用时用跨区 profile id `us.anthropic.claude-sonnet-4-6`）用于文字聊天
- **Amazon Nova Sonic**（`amazon.nova-2-sonic-v1:0`）用于语音对讲

### 部署者 IAM 权限

执行 `deploy.sh` 的 IAM 用户/角色需要以下 AWS 服务权限（详细清单和最小 IAM 策略 JSON 见 [docs/architecture-and-design.md §9.1](docs/architecture-and-design.md#91-two-stack-architecture)）：

| 服务 | 用途 |
|------|------|
| CloudFormation / CDK / S3 / CloudFront / Lambda / DynamoDB | 基础资源 |
| Cognito / Cognito Identity | 用户身份、Identity Pool 临时凭证 |
| IoT Core | 设备端点 + Thing |
| Bedrock / S3 Vectors | 知识库向量化 + 检索；Nova Sonic 双向流式推理 |
| Bedrock AgentCore | Gateway、Runtime、Memory、Policy Engine |
| Polly | 预渲染语音欢迎语 |
| Secrets Manager / KMS | 生成并加密管理员密码（`smarthome/admin-password`） |
| IAM / STS / Logs / API Gateway | 角色、身份、日志、管理 API |

---

## 快速开始

```bash
# 1. 配置 AWS 凭证
aws configure

# 2. 安装 agentcore CLI（npm 全局包，deploy.sh 会校验版本 >= 1.7.0；脚本按 CLI 1.x 的命令集编写，已用 1.7.0 验证）
#    用 CLI 0.x 部署过的环境：升级 CLI 后、下一次部署前，先跑一次
#    ./venv/bin/python scripts/migrate-agentcore-projects.py（先出计划，加 --apply 执行 `agentcore migrate`）
npm install -g @aws/agentcore@latest
agentcore --version

# 3. 设置 Python 环境
python3 -m venv venv
source venv/bin/activate
pip install strands-agents strands-agents-builder bedrock-agentcore boto3 mcp pyyaml

# 4. 一键部署
./deploy.sh
```

部署完成后，`deploy.sh` 会输出四个前端的 URL（设备模拟器、聊天机器人、管理控制台、Skill ERP）、管理员用户名，以及管理员密码所在的 Secrets Manager secret。**密码不会被打印**：它由 Secrets Manager 生成（`smarthome/admin-password`，JSON `{username, password}`，专用 KMS 密钥并开启轮换），不再是写死在栈里的常量或 CloudFormation 输出（输出 `AdminPasswordSecretArn` 取代了原来的 `AdminPassword`）。首次登录时在 Secrets Manager 控制台查看，或：

```bash
aws secretsmanager get-secret-value --secret-id smarthome/admin-password \
  --query SecretString --output text      # 取其中的 password 字段
```

已有部署在下一次 `cdk deploy` 时会自动换成生成的密码（bootstrap 自定义资源在 Create 和 Update 时都会设置），旧的固定密码随即失效。需要以管理员身份登录的脚本在运行时读取它（先看环境变量 `SMARTHOME_ADMIN_PASSWORD`，否则读这个 secret，见 `scripts/admin_credentials.py`），且从不打印。

### 部署内容概览

`deploy.sh` 是一个薄封装，按顺序运行 `scripts/0[1-7]-*.sh` 7 个脚本。每个脚本开头都会打印自己创建的 AWS 资源，方便调试或只重跑某一步。

| 步骤 | 脚本 | 职责 |
|------|------|------|
| 1 | `01-install-deps.sh` | CDK npm 依赖 + 为 Lambda 打包最新 boto3 |
| 2 | `02-build-frontends.sh` | 构建三个 React 前端产物 |
| 3 | `03-cdk-bootstrap.sh` | `cdk bootstrap`（幂等） |
| 4 | `04-cdk-deploy.sh` | 部署 CDK 堆栈：Cognito、IoT、Lambda、DynamoDB、KB、API Gateway、S3+CloudFront |
| 5 | `05-fix-cognito.sh` | 开启自助注册 + 邮箱自动验证 |
| 6 | `06-deploy-agentcore.sh` | 部署 AgentCore 堆栈：Gateway、Target、Runtime（含预渲染语音欢迎语）、Memory；把文本 / 语音 / bundles 三个 Runtime 的入站鉴权设为 CUSTOM_JWT（用户自己的 idToken，只在 Runtime 边缘校验，容器拿不到它，改用令牌交换）并**回读校验**，不符合就让部署失败；给按用户分区的工具绑定 `user_id`（Cedar）；以管理员身份停掉旧会话，让新代码立即生效 |
| 7 | `07-seed-skills.sh` | 将 `agent/skills/` 下的内置技能写入 DynamoDB |

> **部分重跑：** 只改了前端 → 重跑 2 + 4；只改了 Agent Python 代码 → 重跑 6；只换了内置技能文件 → 重跑 7。

---

## 使用指南

### 聊天机器人 —— 文字与语音双模式

1. 打开部署输出里的聊天机器人 URL，注册/登录
2. 输入框左侧 🎤 按钮切换语音 / 文字模式
3. **文字模式**：输入即发，Claude Sonnet 4.6（或管理员在 Build → Models 指定的模型）回复
4. **语音模式**：浏览器弹出麦克风授权 → 听到预渲染欢迎语"欢迎使用智能家居设备助手" → 开始语音对话，Nova Sonic 双向流式处理
5. 语音模式下说"把风扇打开到中档"等指令，Agent 会通过 MCP 网关真实触发 IoT 设备命令
6. **浏览器实时预览**（右侧默认折叠的 rail，点击展开）：问 Agent 任何需要查实时网页的问题("books.toscrape.com 上评分最高的那类书前三本是什么"、"去 csa-iot.org 看 Matter 最新版加了哪些设备类型"、"httpbin.org/headers 显示浏览器发了什么请求头"),无需手动说"use browse_web"—— skill 描述会让模型自行调用。右侧 DCV 实时流按 1280×800 渲染（窗口更小时自动出现滚动条），每步截图保存到 Agent 的 `/mnt/workspace/<session>/browser/`，"文件"标签页可下载。任务完成后 AgentCore 会话保持 **15 分钟** 不关，点 **"接管控制"** 就能自己继续浏览/验证码/点筛选，不需要重新触发一次工具。详见 [架构文档 §9.11](docs/architecture-and-design.md#911-browser-use--live-agent-web-automation)

> **演示网站要挑不做真人校验的。** AgentCore 浏览器带 `enableWebBotAuth=true`,但这只在**参与 web-bot-auth 的站点**上有用;Google、Amazon、淘宝都不参与,会直接弹验证码,演示当场卡死。示例库里现在用的是 `books.toscrape.com`(专为抓取练习而建)、`httpbin.org`(回显请求)、`csa-iot.org` / `en.wikipedia.org` / `news.ycombinator.com`(正常对待爬虫)。**换站点之前先自己跑一遍。**
7. **示例提示词库**：输入框左侧图标打开右侧抽屉 —— **74 条示例、21 个能力分组**、可按中英文搜索,覆盖八个专家 Agent 的全部 21 个 skill(灯效、场景联动、保存场景、能耗审计、安全公告核对、维护预测、文档问答、多域并发),并标注每组会调用到的专家/工具/技能。点一条只填入输入框、不自动发送。抽屉**任何时候都能打开**；欢迎屏的快捷 chips 依然保留，但那些只在还没说过话时显示。示例正文来自 `shared/prompt-examples.json`，模拟用户脚本读的是**同一份文件**，且有覆盖率测试断言每个已发布 skill 都被覆盖 —— 详见[架构文档 §9.20.1](docs/architecture-and-design.md#9201-the-shared-example-library)
8. **逐轮反馈**：每条回复下有 👍/👎，点 👎 可补一句原因。投票携带该轮的委派 trace，写入 `smarthome-feedback` 表，直接驱动 Overview 的「用户满意度」卡片
9. **我的文件**（"文件"标签页顶部）：用户长期保存的文件，放在 Amazon S3 Files 上，重新登录、换设备都还在，只有本人看得到。让助手"把这段内容保存到我的文件"，或在这里上传文件让助手读。浏览器经管理 API 的预签名 URL 上传下载，助手经 `user-files` 子 Agent 的文件系统挂载点读写同一份数据。下面的"本次会话的工作区"仍是按登录划分的 session storage。见[架构文档 §9.4.6](docs/architecture-and-design.md#946-each-users-file-space-amazon-s3-files)

### 管理控制台 —— Agent Harness Control Center

用管理员账号登录：用户名 `admin@smarthome.local`，密码从 Secrets Manager 的 `smarthome/admin-password` 取（见[快速开始](#快速开始)）。登录页也提供 **自助注册** 通道（邮箱即用户名，Cognito 发 6 位验证码验证邮箱）。

> **注册 ≠ 有管理员权限。** 本控制台只对 `admin` 组成员（平台管理员）和品牌管理员开放。新注册的账号能登录，但会看到"访问被拒绝"，需要联系管理员把你加入 `admin` 组（Admin Console → Build → Identity 页的 `Make Admin`，或 `aws cognito-idp admin-add-user-to-group`），或在 Identity 页把你设为某个品牌的管理员。在此之前可以直接使用**聊天机器人** —— 所有终端用户功能（智能家居对话、设备控制、知识库问答）都不需要管理员权限。注册页和"访问被拒绝"页都给出了聊天机器人的直达链接。

左侧导航按 Agent 生命周期分成四段，共 18 个页面：

| 分段 | 页面 | 能做什么 |
|------|------|---------|
| **Discover** | **Overview** | 产品说明 + 架构图（默认折叠）以及 **Agent 运维统计大屏**（见下节）。三个 Demo 入口已移至侧边栏「演示入口」分组 |
| Discover | **Agents** | **机队总览**：1 主 + 8 子 + 1 语音 + 1 A/B 变体 + 1 Tool，含运行时名、状态、skill 数与实时指标。点进详情页可**逐个 Agent 编辑 system prompt**（保存后下一次请求即生效，不用重新部署容器）。列表由 Runtime ARN + Registry 记录推导，新部署的子 Agent 自动出现 |
| Discover | **Integration Registry** | 工具集成概览 + 从 AWS Agent Registry 读取记录：**A2A Agent** 子页读已批准记录（显示名称/端点/能力/发布者），**Skills** 子页读全部已注册技能（含 DRAFT / 待审批 / 已驳回，状态列区分） |
| **Build** | **Models** | 设置全局默认 LLM 模型；按用户覆盖文字模型与视觉模型。清单由 `ListFoundationModels` + `ListInferenceProfiles` **实时拉取**（本部署 88 个），不再硬编码 |
| Build | **Skills** | 编辑/删除技能（完整 [Agent Skills 规范](https://agentskills.io/specification) 字段）；技能目录文件管理（S3 预签名 URL）；全局 + 按用户覆盖。**新技能只能从 AWS Agent Registry 导入已批准记录** —— 控制台不再本地创建技能，统一由 Registry 注册与审批 |
| Build | **Prompt** | 编辑文字/语音 agent 与各子 Agent 的 system prompt（平台默认 + 品牌人设 + 按用户追加，范围可选品牌），运行时叠加拼接；追加层永远不会替换出厂 prompt |
| Build | **Tool Policy** | 按用户配置可调用的工具（Cedar 策略）；内置工具与 Gateway 工具并列并用 Badge 区分；ENFORCE / LOG_ONLY 切换。每个 Gateway 工具旁列出**谁在用它** —— 撤掉 `control_device` 会同时停掉聊天指令和两个子 Agent |
| Build | **子 Agent 策略（SubAgent Policy）** | 按 skill 授权 A2A 专家 Agent（`#/subAgentPolicy`）：范围选「全局默认（所有用户）」或某个用户（品牌这一层在「品牌」页编辑，预览按平台 → 品牌 → 用户三层显示），展开 agent 勾选 skill 后保存。授权落成 Cognito 组 / token claim，用户**重新登录**后生效；在用户范围下单独配置成空列表即可把全局授权从该用户身上收回 |
| Build | **品牌（Brands）** | 编辑某个品牌这一层（`#/brands`，平台 → 品牌 → 用户的中间层）：人设（文字/语音 prompt 追加）、模型、子 Agent 允许/屏蔽/继承、工具允许/屏蔽/继承（Cedar `getTag("brand")`）、对该品牌关闭的平台 skill、入口环境、设备目录、请求配额（Gateway 限流）与月度 Token 预算（配额与预算对品牌管理员只读） |
| Build | **Memories** | 查看每个用户的长期记忆（事实 + 偏好 + 情景，来自 AgentCore Memory 的四种内置策略） |
| Build | **Knowledge Base** | 上传文档到企业知识库（PDF、TXT、MD、DOCX、CSV 等）；一键触发 Bedrock KB 向量化同步；每个文档属于平台、某个品牌或某个用户（按 sub）三种范围之一 |
| Build | **Identity** | 已注册用户表，**以及全部用户管理**：新增用户、提权/降权、删除，以及「品牌管理员」列（平台管理员为用户指定可管理的品牌）（原先在 Overview，已统一收敛到此处；不能对自己降权或删除） |
| **Deploy** | **Instance Type** | 计算实例类型（当前 MicroVM，EC2 规划中） |
| Deploy | **Sessions** | 每次登录的运行时会话列表（用户 / 类型 / 会话 ID / 最近活跃 / 近 7 天 Token，**并标出 token 归属的 agent**）、一键 Stop，以及 **Remote Shell**（在 Runtime 容器里执行 shell 命令，stdout/stderr 流式回传） |
| **Assess** | **Agent Guardrails** | 跳转 AgentCore Evaluator + Bedrock Guardrails 控制台。Gateway 上的内容护栏（KB、Web Search 与 A2A 委派的提示词攻击和密钥筛查）由 `scripts/apply-guardrails.py` 施加，不在此页管理，见[管理员手册 §4.7](docs/admin_manual_管理员使用手册.md#47-内容护栏gateway-上的-guardrail-策略2026-10-02-起) |
| Assess | **Support Tickets** | 售后工单（只读）：每条描述的情绪、转人工时间线和 Amazon Connect contact id。品牌管理员只看到本品牌的工单。见[管理员手册 §4.8](docs/admin_manual_管理员使用手册.md#48-售后与转人工support-tickets-页与-amazon-connect2026-10-03-起) |
| Assess | **Scenarios** | 所有用户保存的场景：所属用户、触发条件、设备动作（场景只是定义，不会自动执行）；**「场景即代码」**导出/导入 JSON |
| Assess | **Observability** | 跳转 CloudWatch Gen-AI Observability |
| Assess | **Evaluations** | 跳转 AgentCore Evaluations 控制台 |
| Assess | **Optimization** | AgentCore Optimization：推荐、配置包、目标级 A/B 测试、按用户配置入口环境（entryEnvironment）。优化目标可选**任意已部署的 Agent**（下拉选项来自机队，不是硬编码） |

> **品牌管理员**（`brand-admin-<id>` 组）只看到 Overview、Models、Skills、Prompt、Tool Policy、子 Agent 策略、品牌、Memories、Knowledge Base、Identity、Sessions 这 11 页，范围和用户下拉只列自己的品牌及其用户；Registry、Optimization、场景等平台级页面隐藏，服务端对这些路由返回 403。详见[管理员手册 §3.4](docs/admin_manual_管理员使用手册.md#34-品牌管理员分级管理2026-10-02-起)。

#### Agent 运维统计大屏（Overview 页内）

面向"统一入口 Super App"管理员的运维视图，按监控大屏布局：顶部一条六信号状态条，下面三行成对面板。架构图默认折叠，打开页面即见运维数据。顶部可切换时间范围（24h / 7d / 30d / 60d / 90d，作用于除预算外的全部面板，预算固定按本月）；品牌筛选在时间范围旁边（没有品牌维度的面板标注「全部品牌」）；成本归因维度（按用户 / 入口环境 / Agent 运行时 / 品牌）位于「Token 成本归因」面板内，因为它只影响该面板。每张图都配表格视图。

> **「按入口环境」不是按客户计费。** 它聚合的是 `tenant_env` 的三种模式（`default` / `ab-bundles` / `ab-targets`），也就是 A/B 分流组之间的成本对比 —— 本项目没有独立的租户实体。真正的按客户归因需要先引入 tenant 实体（如 Cognito 组或 `tenantId` 属性）。

| 指标组 | 数据来源 | 是否真实 |
|--------|---------|---------|
| 实时健康（活跃会话、TTFT P95/P99、错误率、QPS） | `AWS/Bedrock-AgentCore` 指标 + span 日志组，跨全部已登记 Runtime 汇总并附每个 Runtime 的分解 | ✅ |
| Token 成本趋势与归因（输入/输出各一根柱子） | Strands `chat` span。自 2026-08-05 起写在**每个 runtime 自己的** `/aws/bedrock-agentcore/runtimes/{id}-DEFAULT` 里；账号级 `aws/spans` 仍一并查询以保留切换前的历史 | ✅ Token；❌ 美元成本 |
| 成本预算消耗（按品牌，本月至今 UTC） | 品牌注册表的 `tokenBudgetMonthly` 对比同一批 Token span | ✅ Token（只做报表，不拦截） |
| 评估通过率与漂移 | `Bedrock-AgentCore/Evaluations` | ✅ 单变体；❌ A/B 对比 |
| 活跃版本与发布状态 | Runtime Endpoint/Version + CloudTrail | ✅ 版本；⚠️ 灰度阶段为推导值 |
| 用户满意度（CSAT、赞踩比、逐日负评率、按被委派专家拆分） | `smarthome-feedback` 表，来自 Chatbot 每轮回复下的 👍/👎 | ✅ |

已经没有模拟数据的卡片：「成本预算消耗」2026-10-02 起是真实的，按品牌对比本月至今的 Token 用量与该品牌的月度 Token 预算。满意度卡片 2026-08-11 起是真实的：Chatbot 每轮回复下加了 👍/👎，投票携带该轮的**委派 trace**，所以「哪个专家招来的踩」第一次可回答；**没有投票时显示「尚无反馈」而不是 CSAT 0** —— 把「没数据」画成「评分极低」和编造数据是同一类错误。几个口径要点：**TTFT 不存在于 CloudWatch 指标中**，只能从 span 属性取；**美元成本无法按用户/Agent 拆分**（Cost Explorer 只到账号级），所以只归因 Token 数量；**灰度阶段没有原生字段**，由 Gateway A/B test 与 `tenant_env` 推导而来；**每个 Runtime 必须显式登记** —— span 与评估指标上的 `service.name` 是精确匹配，大屏聚合的是由 `AGENT_RUNTIME_ARN` + `VOICE_AGENT_RUNTIME_ARN` + `DASHBOARD_EXTRA_RUNTIME_ARNS` 构成的白名单（A2A 部署脚本会自动登记自己）。详见 [`docs/architecture-and-design.md` §9.15](docs/architecture-and-design.md#915-agent-operations-dashboard)。

> 大屏默认是空的 —— 需要真实流量才有数据。用下面的[模拟用户脚本](#生成测试数据模拟真实用户)一条命令生成。

### Skill ERP —— 用户自助发布技能

Skill ERP 是面向**普通终端用户**的技能发布站点（不要求 `admin` 组成员），每个登录用户只能看到和管理自己创建的技能。

1. 打开部署输出里的 Skill ERP URL
2. 用自己的 Cognito 账号注册/登录（与聊天机器人共用账户体系）
3. 点击 "+ 创建技能"，填写名称/描述/指令/允许的工具/许可证/兼容性/元数据（**不支持文件上传** — AWS Agent Registry 的 agentSkills 描述符只承载 SKILL.md + 定义 JSON）
4. 保存后，记录会自动以 `agentSkills` descriptorType 发布到 AWS Agent Registry（`SmartHomeSkillsRegistry`），并自动触发 `SubmitRegistryRecordForApproval`
5. 状态栏会显示 `PENDING / SUBMITTED / APPROVED / REJECTED`，可以随时编辑或删除。**被驳回时，审批人填的原因会直接显示在状态下方** —— 这是作者唯一能收到的反馈
6. 管理员在 **Admin Console → Skills → "Add approved skill from AWS Agent Registry"** 的**待审批队列**里 Approve / Reject（驳回必须填原因），批准后同一个弹窗即可导入技能目录 —— 不再需要去 AWS 控制台

### A2A 专家 Agent（可选，演示用）

`a2a-agent-registry/` 下有 **10 个**独立部署的 A2A (Agent-to-Agent) 专家 agent，演示主 Agent 如何通过标准 A2A 协议委派给专家：

| Agent | Skill | 模型 | 触达设备？ |
|-------|-------|------|-----------|
| `device-control-agent` | 多设备编排、能力消歧 | Haiku 4.5 | ✅ 经 Gateway |
| `light-effect-agent` | 心情/图片 → 灯效 | Haiku 4.5 | ✅ 经 Gateway |
| `knowledge-qa-agent` | 文档问答、故障排查 | Nova Lite | ✅ 知识库 |
| `task-management-agent` | 任务/自动化（触发器+动作） | Haiku 4.5 | ❌ 只规划，见下节 |
| `scene-sync-agent` | 音乐/观影盛宴（实时驱动） | Haiku 4.5 | ✅ 经 Gateway |
| `home-security-agent` | 风险评估、事件响应 | Haiku 4.5 | ❌ 纯建议 |
| `energy-optimization-agent` | 节能测算、电价分析 | Nova Lite | ❌ 纯建议 |
| `appliance-maintenance-agent` | 保养计划、故障诊断 | Nova Lite | ❌ 纯建议 |
| `customer-service-agent` | 报修工单、质保、情绪与转人工 | Haiku 4.5 | ❌ 自有工单表 |
| `user-files-agent` | 保存/读取/搜索本人文件 | Haiku 4.5 | ❌ S3 Files 挂载（唯一在 VPC 里的 runtime） |

**这不是"多几个 agent"而已 —— 关键在于身份没有在委派时丢掉：**

- 浏览器的 **idToken 止步于 Runtime 边缘**：AgentCore Identity 校验它，容器拿不到它。编排器用自己的 workload token 换一个 5 分钟的 access token（受众 `smarthome-a2a`）去调 `smarthome-a2a-gw` 网关；网关的 target 再用它自己的 client 换一次，受众变成 `smarthome-agents`。没有 m2m 凭证、也没有第二个 header。AgentCard 从 2026-08-15 起指向 `smarthome-a2a-gw` 网关。
- 子 Agent 的门只认这一种 token：`allowedAudience` = `smarthome-agents`，`allowedClients` = A2A 网关的交换 client，外加 `a2a-<card>` 组。用户登录拿到的 idToken / access token 直接打过来会被拒。
- 授权就是 token 里签名过的 `cognito:groups` claim（Cognito 组 `a2a-<agent>` / `a2a-<agent>.<skill>`）：子 Agent Runtime 的 authorizer 在进容器**之前**就拒绝没有该 Agent 授权组的调用方，容器再从同一个 claim 推导 skill 子集（`common/server.py` `skills_from_claims`），为空就拒绝。调用方无法自己放宽授权 —— 旧的客户端自报 `X-A2A-Allowed-Skills` header 已经删除。
- 子 Agent **独立重新验签**（JWKS / issuer / audience / 过期），再换一次受众为 `smarthome-tools` 的 token 去开工具 Gateway。`sub`、`cognito:groups`、`brand` 由 pre-token 触发器（V2）在每次交换时重新写入，所以 **Cedar 评估的是真实终端用户**。子 Agent 自己没有任何设备权限。session id 不是凭证，走 A2A 消息的 metadata。

其他要点：

- **`./deploy.sh` 不会部署它们** —— 保持基础系统精简。
- 部署方式（依赖 `./deploy.sh` 已跑通）：
  ```bash
  cd a2a-agent-registry
  python deploy.py                              # 全量
  python deploy.py --agent light-effect          # 只部署一个
  cd ..
  ./venv/bin/python scripts/setup-a2a-gateway.py --policy ENFORCE   # A2A 网关 + 每个子 Agent 一个做令牌交换的 target + Cedar 许可
  ./venv/bin/python scripts/cutover-a2a-cards.py --to gateway       # 把网关 URL 发布到 AgentCard 并重新审批到 APPROVED
  python a2a-agent-registry/smoke_test.py        # 8 个 agent 的正向探测 + 负向鉴权用例
  ```
  没有网关时委派是**失败关闭**的：子 Agent 的门只认网关换出来的 token。`./venv/bin/python scripts/setup-obo.py` 默认只报告不改动，在全新安装上应全部显示 already；`--apply` 用来收敛令牌交换上线之前的旧安装。
- Admin 在 **Admin Console → Build → 子 Agent 策略（SubAgent Policy）** 按 skill 授权（全局或按用户）；用户**重新登录**拿到新 token 后，主 Agent 在下一次调用时加载。**未授权的 skill 根本不会注册**，模型看不见也就无法被 prompt injection 诱导去调用。
- **每个子 Agent 的 prompt 可以在 Admin Console → Agents → 详情页单独编辑**，保存后下一次请求即生效，不需要重新部署容器。
- 委派一轮约 30 秒（直接回答约 15 秒）—— A2A 这一跳不走流式，所以主 Agent 在专家答完之前不会输出任何内容。这一点写在运维大屏的 TTFT 说明里，不是藏起来。
- 完整部署流程、测试提示词和逐步演示指南见 [`a2a-agent-registry/README.md`](a2a-agent-registry/README.md)。

### 保存场景

在 chatbot 里说「每天晚上 11 点关灯、风扇调到 1 档」，主 Agent 会委派给场景编排子 Agent，把它存成一个**场景**（触发条件 + 设备动作）。

**场景是一份保存下来的定义，系统不会自动执行它。** 触发条件照常校验和保存，但没有任何组件会在 23:00、日落或温度越线时去执行；子 Agent 在保存带触发条件的场景时会明确告诉用户这一点。场景的动作只在用户在对话里点名时执行（「执行睡眠模式」）：子 Agent 返回场景的动作，主 Agent 以当前登录用户的身份逐条调用 `control_device`，和用户手打指令走的是同一条 Gateway → Cedar → `iot-control` 授权链。

可以保存五种触发条件：

| 类型 | 说明 |
|---|---|
| **时间** | 24 小时制 `HH:MM` |
| **日出/日落** | `sunrise` / `sunset`，可带偏移（「日落前 30 分钟」）|
| **设备状态** | 某个设备变成某个状态 |
| **传感器阈值** | 温度 / 湿度 / PM2.5 / CO₂，必须显式写 above 或 below —— 「高于 26」和「低于 26」是两个相反的场景 |
| **一键指令** | 没有触发条件，只在用户点名时执行（「执行观影模式」）|

日出/日落场景和其他类型一样保存，**不需要用户的位置信息**：没有任何组件计算日出日落时刻，触发条件只是场景定义的一部分。

管理员在 **Admin Console → Assess → 场景** 看所有用户的场景：所属用户、触发条件、设备动作数，并可用「场景即代码」导出/导入。

> **为什么没有定时执行。** 早期版本有一个场景执行 Lambda，由 EventBridge Scheduler 到点触发，以场景所属用户的身份调用 Gateway。以「不在线的用户」身份执行需要一份凭证，当时存的是用户的 **Cognito refresh token**：一份 30 天有效的用户凭证落在 Secrets Manager 里，再加上一个能在用户不在场时替他行动的组件。这两点正是这套架构其余部分要避免的，所以执行 Lambda、它的排程和存下来的 refresh token 都已移除（详见 `docs/architecture-and-design.md` §9.17）。

设备模拟器里配了三样"道具"给场景用：**虚拟时钟**（最高 3600 倍速，只加速模拟器自身的时间和传感器曲线）、**屏幕同步**（电视背光四个分区跟随程序化画面的四边取色）、**音乐同步**（合成节拍 + 蓝牙 idle → pairing → connected 三态）。

### 音乐盛宴与观影盛宴（实时驱动）

「保存下来以后再跑」和「现在就跑起来」是两件事，由两个子 Agent 分开做，这个拆分本身就是设计：

- `task-management-agent` 有自己的表、**没有任何设备权限**。
- `scene-sync-agent` 有 Gateway 设备工具、**没有表**。

合成一个的话，能写场景的 Agent 就同时有了一条自己的设备通路 —— 而这正是 `shared/scenarios.py` 存在的目的（场景是数据，不是能力）。两边都做不了对方那一半，由主 Agent 串起来，并且**存成一键指令之前会先问用户**。

在 chatbot 里说「让客厅的灯跟着音乐跳起来」：电视背光进入 `music` 同步模式，其余灯具按节奏跑 `chase`。这里有一个天然会静默失败的环节 —— 音乐要走蓝牙音箱，链路没连上灯就不会动，而配对需要一两秒。所以 Agent 会**轮询 `bluetooth` 状态直到它稳定**，并且把「还在配对中」当成一个和成功/失败都不同的答案：

| 状态 | Agent 的回应 |
|---|---|
| `connected` | 驱动灯具，报告盛宴已启动 |
| `pairing` | 说链路还没起来，建议稍后再试 —— **不猜它会往哪边走** |
| `idle` | 明确说没有配对的音箱，请用户去连 —— **绝不报成功** |

猜错的代价是不对称的：把 `pairing` 当失败，是让用户去重连一个两秒后就能用的音箱；把 `idle` 当成功，是让用户对着一屋子不动的灯发愣。

### 发现能力：示例提示词库

Chatbot 输入框左侧的图标打开右侧抽屉：**74 条示例、21 个能力分组**、中英文可搜,覆盖八个专家 Agent 的全部 **21 个 skill**、全部 7 个 Gateway 工具和全部 9 个内置技能。点一条只填入输入框、不自动发送 —— 演示时讲解者需要先说明这条要演什么。抽屉任何时候都能开；欢迎屏 chips 只在还没说过话时显示。

**每个分组现在带徽章,标出这条提示词会调用到什么**:蓝色是 A2A 专家、绿色是工具、灰色是内置技能。这些数据以前就在文件里、但一处都没渲染,于是讲解者只能凭记忆说「这条会走安全 Agent」—— 而演示当天要记的恰好就是这个。

这份清单**只有一处来源**（`shared/prompt-examples.json`）：Chatbot 渲染它，模拟用户脚本也读它。此前两边各写一份（TS 的 i18n key 和 Python 的场景列表），而两份清单不一致**不会报错** —— 症状是演示当天才发现没人演过安全 Agent。现在有覆盖率测试:21 个已发布 skill 每个都必须被某条示例覆盖,反向也断言示例没指向已删除的 skill。**2026-08-12 起这个断言扩到了工具和技能**:此前只查 A2A,而工具分组的 `covers` 全是空的 —— 也就是「示例覆盖了全部功能」这句话其实只对子 Agent 验证过。工具清单取自 `cdk/lambda/admin-api/tool_consumers.py`(它本身由各 agent 的声明生成),技能清单取自 `agent/skills/` 的目录,所以两边都不用手写第二份。

### 面向开发者的四件事

客户产品在开发者社区有大量用户，所以有四个功能是给「宁愿写脚本、不想聊天」的人准备的。全部 opt-in，默认路径不变。

**1. 委派进度提示。** 委派一轮约 31s，以前这段时间只有一个不动的「思考中…」。请求带 `{"stream": true}` 时 runtime 返回 SSE，模型每调一个 tool 推一帧。实测一个三域请求在 **12.0s** 就报出第一个专家 Agent，而答案在 44.8s 才到 —— 用户提前 33 秒知道系统在干什么。

  流式**只推 tool 生命周期，不推正文 token**，因为正文做不到更快：模型必须等它刚调的 tool 返回才能开始写答案（实测首个正文 token 在 +8.13s，而首个 token 是个 tool 调用，在 +1.88s）。

**2. 「这个回答是怎么来的」。** 每条回答下面折叠着这一轮实际调用的 tool 列表。它的价值在于：**一个委派来的答案和一个编造的答案读起来一模一样** —— 这正是测路由必须读 span 而不是读回复文本的原因。数据来自上面那条进度流，所以零额外成本。

**3. 结构化输出。** 请求带 `{"responseFormat": "json"}`，设备状态就变成 `{"deviceId": "bedroom-light-1", "power": false, "brightness": 80}` 而不是一段描述亮度的话。**格式变、路由不变** —— JSON 请求该问专家 Agent 还是会问。

**4. 场景即代码。** Admin Console → Scenarios → 「场景即代码」，把用户的场景导出成 JSON、改完再导入。校验走 Agent 用的**同一份**代码（`scenarios.build_scenario`），所以导入的场景不可能存下一个设备目录不接受的动作。导入的场景只是存为定义，不会自动执行。

**另外：逐轮反馈。** 每条回复下 👍/👎，点 👎 可补一句原因。投票带上该轮的委派 trace 存进 `smarthome-feedback` 表，所以「哪个专家招来的踩」可以直接查。这张卡在 2026-08-11 之前是**假数据**，原因很直接：Chatbot 根本没有反馈控件 —— 唯一的反馈路径是 `user-feedback` 技能往容器里写 JSON 文件，只能靠 Remote Shell 一个个看，无法聚合成数字。

自助发布 skill / A2A Agent 见 **Skill ERP** 站点（任何已确认的 Cognito 用户都能发，审批后进目录）。

### 性能与实测

所有性能结论都有量具。归档写到 `docs/measurements/`（已 gitignore —— 基线只在同一套部署内
可比，所以是测量者本地的东西；列的含义见
[`agent-design-principles-zh.md`](docs/agent-design-principles-zh.md)）：

```bash
./venv/bin/python scripts/measure-baseline.py --repeats 3 --label baseline   # 10 条固定 prompt
./venv/bin/python scripts/ab-delegation-brief.py       # 单项 A/B：委派设备清单
./venv/bin/python scripts/ab-parallel-delegation.py    # 单项 A/B：并行委派
./venv/bin/python scripts/probe-routing.py             # 实际路由到哪（读 span）；--as <邮箱> 以测试用户探测（密码放 PROBE_USER_PASSWORD）
./venv/bin/python scripts/check-registry-wiring.py     # 四处 REGISTRY_ID 是否一致、registry 是否可用
GUARDRAIL_TEST_PASSWORD=... ./venv/bin/python scripts/measure-guardrails.py --email <测试用户>  # Guardrail 拦截率、误报率与延迟
./venv/bin/python scripts/measure-sentiment.py          # 售后：Comprehend 情绪判定与三条转人工规则的命中
./venv/bin/python scripts/setup-contact-center.py --apply [--test-agents]  # 写 Connect 配置与各品牌队列；测试坐席口令只存 .e2e/（已 gitignore）
./venv/bin/python scripts/measure-memory-recall.py      # 记忆：检索分数分布，阈值 vs 按排名截断
./venv/bin/python scripts/measure-memory-use.py         # 记忆：模型拿到记忆后是否用上 / 是否声称"没有记忆"
./venv/bin/python scripts/measure-memory-strategies.py  # 记忆：同样的对话，内置策略与家庭画像各存了什么（约 10 分钟）
./venv/bin/python scripts/setup-memory-strategies.py --apply  # 记忆：收敛家庭画像自定义策略与它的执行角色
FRONT_DOOR_PASSWORD=... ./venv/bin/python scripts/probe-front-door.py --user <测试用户>  # 前门回归:用户自己的 idToken / access token 直接打工具网关、搜索网关、A2A 网关和每个子 Agent,必须全部被拒(任何一处放行即退出码 1)
./venv/bin/python scripts/measure-routing.py --user <邮箱> --password-file .e2e/users.json  # 路由准确率（读 span），冷/有前例两相，含前例效应
```

已完成的优化：

| 改动 | 实测 |
|---|---|
| 委派时带上相关设备清单（省掉子 Agent 开场那次 `discover_devices`） | **-1.64s（-10%）**，四对 A/B 全胜 |
| 并行委派（event loop 移到自己的线程） | 三域请求 **51.1s → 17.2s（-66%）** |
| Prompt caching（编排器约 10.5k token 的固定前缀） | 计费 input token **29,644 → 9**（线上 CloudWatch `InputTokenCount`，窗口合计）；延迟 2%（噪声内）|
| 委派进度流 | 首个可见信号 **31s → 12s** |

> **报数字要分清哪部分不是你的。** 24.3s 平均耗时里约 **7.1s 花在 AgentCore 里、还没进容器**：全新 session id 约 7s，复用约 0.4s。只报总耗时会把平台冷启动记在 harness 账上。

### 添加管理员用户

给自助注册的用户开通管理控制台权限。两种方式：

- **控制台**：Admin Console → Build → **Identity** 页，找到该用户点 `Make Admin`。
- **品牌管理员**（只管某个品牌）：同一页「品牌管理员」列点 `编辑`，选品牌后保存。应使用未绑定品牌的平台账号，见[管理员手册 §3.4](docs/admin_manual_管理员使用手册.md#34-品牌管理员分级管理2026-10-02-起)。
- **命令行**：

  ```bash
  aws cognito-idp admin-add-user-to-group \
    --user-pool-id <USER_POOL_ID> \
    --username <EMAIL> \
    --group-name admin
  ```

用户重新登录后即可进入控制台（`admin` 组信息在 idToken 的 `cognito:groups` 声明里，需要重新签发令牌才会生效）。

> **注意**：新用户（自助注册或管理员在 Identity 页新建）都不再写按用户的工具授权：工具来自其**品牌**这一层（Identity 页新建时选品牌，自助注册按所用 app client 绑定）。只有要比品牌多给或少给某个工具时，才去 **Tool Policy** 给该用户单独设「允许 / 屏蔽」，并按 [管理员手册 §4.2](docs/admin_manual_管理员使用手册.md) 复核 Cedar 策略状态。

### 生成测试数据（模拟真实用户）

刚部署完，运维大屏和 AgentCore Evaluation 都是空的 —— 它们需要真实流量。这个脚本创建几个测试用户，让它们像真实用户一样和 Agent 对话，覆盖 Agent 的全部功能：

```bash
export SIM_USER_PASSWORD='SomeStrong#Pass1'   # 需满足 Cognito 密码策略

python3 scripts/simulate-users.py setup       # 创建并配置 9 个 persona（幂等）
python3 scripts/simulate-users.py run         # 轻量层，52 轮，约 3.5-5 分钟（含自动投票）
python3 scripts/simulate-users.py run --heavy # 追加 code-interpreter + browser-use
python3 scripts/simulate-users.py run --days-back 45   # 投票铺开到过去 45 天，供 60d/90d 视图
python3 scripts/simulate-users.py status      # 查看现有模拟用户及其配置
python3 scripts/simulate-users.py teardown --yes
```

9 个 persona 各带不同的模型、租户模式和场景侧重(含八个专家 Agent 的委派),走与聊天机器人**完全相同**的 bearer token(idToken)`/invocations` 路径,所以 span、Token、会话和评估分与真实流量无法区分;跑完还会投**真实的**赞/踩票(标 `source="sim"`)。一切限定在 `simuser+` 邮箱前缀内,`teardown` 不可能误删真实用户。跑完等两三分钟再看大屏(CloudWatch 摄取延迟 + 5 分钟缓存)。

**persona 清单、参数、跑完该检查什么与排障**见 [管理员手册 §10.3](docs/admin_manual_管理员使用手册.md#103-演示前准备生成模拟数据每次演示必做);实现细节见 [`scripts/sim/README.md`](scripts/sim/README.md) 与[架构文档 §9.16](docs/architecture-and-design.md#916-simulated-end-users-test-data-generation)。

---

## 本地开发

### 设备模拟器

```bash
cd device-simulator && npm install && npm start  # http://localhost:3001
```

创建 `device-simulator/public/config.js`（用 `cdk-outputs.json` 里的值）：
```javascript
window.__CONFIG__ = {
  iotEndpoint: "YOUR_IOT_ENDPOINT",
  region: "us-west-2",
  cognitoIdentityPoolId: "YOUR_IDENTITY_POOL_ID",
  cognitoUserPoolId: "YOUR_USER_POOL_ID",   // 必须登录:身份池不再发放未认证身份
  cognitoClientId: "YOUR_CLIENT_ID"
};
```

### 聊天机器人

```bash
cd chatbot && npm install && npm start  # http://localhost:3000
```

创建 `chatbot/public/config.js`：
```javascript
window.__CONFIG__ = {
  cognitoUserPoolId: "YOUR_USER_POOL_ID",
  cognitoClientId: "YOUR_CLIENT_ID",
  cognitoDomain: "YOUR_DOMAIN",
  cognitoIdentityPoolId: "YOUR_IDENTITY_POOL_ID",  // 仅 Browser 接管控制(UpdateBrowserStream)用;Runtime 调用直接用 idToken
  agentRuntimeArn: "YOUR_RUNTIME_ARN",
  region: "us-west-2"
};
```

### 管理控制台

```bash
cd admin-console && npm install && npm start  # http://localhost:3002
```

创建 `admin-console/public/config.js`：
```javascript
window.__CONFIG__ = {
  cognitoUserPoolId: "YOUR_USER_POOL_ID",
  cognitoClientId: "YOUR_CLIENT_ID",
  adminApiUrl: "YOUR_ADMIN_API_URL",
  agentRuntimeArn: "YOUR_RUNTIME_ARN",
  region: "us-west-2"
};
```

### Skill ERP

```bash
cd skill-erp && npm install && npm start  # http://localhost:3003
```

创建 `skill-erp/public/config.js`：
```javascript
window.__CONFIG__ = {
  cognitoUserPoolId: "YOUR_USER_POOL_ID",
  cognitoClientId: "YOUR_CLIENT_ID",
  erpApiUrl: "YOUR_SKILL_ERP_API_URL",
  region: "us-west-2"
};
```

### Strands Agent

```bash
source venv/bin/activate
export AWS_REGION=us-west-2
export MODEL_ID=us.anthropic.claude-sonnet-4-6   # 默认值，可省略
cd agent && python agent.py  # http://localhost:8080
```

本地 smoke test：
```bash
curl http://localhost:8080/ping
curl -X POST http://localhost:8080/invocations \
  -H "Content-Type: application/json" \
  -d '{"prompt": "Turn on the LED matrix to rainbow mode"}'
```

---

## 配置与自定义

- **更换 LLM**：管理控制台 Models 页签按用户/全局覆盖，无需重新部署；或编辑 `agent/agent.py` / 设置 `MODEL_ID` 环境变量修改默认值（默认 `us.anthropic.claude-sonnet-4-6`）
- **更换语音欢迎语**：编辑 `scripts/setup-agentcore.py` 中的 Polly 文案/Voice，重跑步骤 6
- **自定义域名**：在 `cdk/lib/smarthome-stack.ts` 中为 CloudFront 分发加 `domainNames` + ACM 证书

---

## 月度成本估算

本方案全部采用 AWS Serverless 托管服务，按实际用量付费。以下按日活用户（DAU）1 万、10 万、100 万三个量级估算月度成本（us-west-2，价格截至 2025 年）。

**假设**：每用户每天 10 次对话，每次含 1 次 LLM 调用 + 1.5 次工具调用 + 0.3 次 KB 查询；LLM 为 Kimi K2.5（输入 ~800 tokens，输出 ~200 tokens。**这份成本估算是按 Kimi 单价算的，默认模型已改为 Claude Sonnet 4.6，单价更高——数字未重算，换算前不要直接引用**）；知识库 1000 个文档（~500MB），每月同步 4 次；语音模式对话中每 10 次文本调用搭配 2 次 Nova Sonic 语音对话。

| 模块 | 服务 | 1 万 DAU | 10 万 DAU | 100 万 DAU |
|------|------|---------|----------|-----------|
| **AI Agent** | AgentCore Runtime | ~$150 | ~$1,500 | ~$15,000 |
| **文字 LLM** | Bedrock (Kimi K2.5) | ~$80 | ~$800 | ~$8,000 |
| **语音双向流** | Bedrock (Nova Sonic) | ~$50 | ~$500 | ~$5,000 |
| **工具路由** | AgentCore Gateway | ~$15 | ~$150 | ~$1,500 |
| **策略引擎** | AgentCore Policy Engine | ~$5 | ~$50 | ~$500 |
| **长期记忆** | AgentCore Memory | ~$20 | ~$200 | ~$2,000 |
| **知识库检索** | Bedrock KB (Retrieve) | ~$10 | ~$100 | ~$1,000 |
| **向量嵌入** | Bedrock (Cohere Embed) | ~$2 | ~$2 | ~$2 |
| **向量存储** | S3 Vectors | <$1 | ~$5 | ~$50 |
| **设备控制 / 管理 API / 其他 Lambda** | Lambda + API Gateway | ~$5 | ~$40 | ~$400 |
| **用户认证** | Cognito（前 50K MAU 免费） | $0 | ~$250 | ~$4,500 |
| **前端托管 / 数据存储** | S3 + CloudFront + DynamoDB | ~$10 | ~$70 | ~$600 |
| **质量评估** | AgentCore Evaluator | ~$10 | ~$100 | ~$1,000 |
| | **月度总计** | **~$358** | **~$3,767** | **~$39,552** |
| | **每用户每月** | **~$0.036** | **~$0.038** | **~$0.040** |

**Serverless 成本优势**：无运维、无空闲成本、线性扩展、规模经济递减。**S3 Vectors** 是按向量计费的纯 Serverless 服务，1 万 DAU 场景下每月不到 $1；之前的方案使用 OpenSearch Serverless 有 ~$350/月 的底价。

> 以上为估算值，实际成本取决于具体使用模式。建议使用 [AWS Pricing Calculator](https://calculator.aws/) 精确计算。

---

## Voice Agent 启动延迟测试

Voice Agent 从点击按钮到听到首帧回应的延迟，是用一套 Playwright 测试方案（`voice-latency-test/`）测出来的。**这套方案是本地开发用的测量工具，不包含在仓库里**（`voice-latency-test/` 和 `vision-latency-test/` 都已 gitignore），这里只保留它的测试设计与结论。

两种测试模式：

| 模式 | 模拟场景 | 单轮 | 100 轮 |
|---|---|---:|---:|
| `run-session-cold.sh` | 老用户回来点语音（测服务端 Python worker 冷启动）| ~18 s | ~30 min |
| `run-fresh-login.sh` | 新用户登录后立即点语音（测端到端用户旅程 + 前端优化）| ~60 s | ~100 min |

两种模式的区别在于是否包含登录：session-cold 只测服务端 Python worker 冷启动，fresh-login 测端到端用户旅程（含前端优化）。详细协议、两种模式的完整对比、以及已实施的 16 项延迟优化清单记录在这套本地工具自带的文档里，未随仓库发布。

---

## 销毁资源

**顺序很重要：** AgentCore 资源必须在 CDK 堆栈之前销毁。

```bash
source venv/bin/activate

# 1. 先销毁 AgentCore（Gateway、Target、Runtime、Memory）
python3 scripts/teardown-agentcore.py

# 2. 再销毁 CDK 堆栈
cd cdk && npx cdk destroy --all --force
```

销毁脚本只删除 `agentcore-state.json` 中记录的资源。

---

## 故障排除

### 部署相关

- **`agentcore CLI not found`** → `npm install -g @aws/agentcore`（**不是** pip 包；详见[前置条件](#前置条件)）
- **`agentcore deploy fails: Target not found in aws-targets.json`** → 部署脚本会自动生成，手动跑的话创建 `[{"name": "default", "region": "us-west-2", "account": "YOUR_ACCOUNT_ID"}]`
- **`CDK synth fails: pyproject.toml not found`** → `agent/pyproject.toml` 必须存在（仓库已含）
- **`Bedrock Model Access Denied`** → Bedrock 控制台申请当前默认模型（Claude Sonnet 4.6）+ Nova Sonic 访问权限；换过模型的话申请那一个
- **`@aws-sdk/client-bedrockagentcorecontrol does not exist`** → 正常，AgentCore 资源由 `agentcore` CLI 创建（步骤 6），不由 CDK 直接创建
- **销毁失败 `Gateway has targets associated`** → 销毁脚本会按顺序处理；手动跑时 `aws cloudformation delete-stack --stack-name AgentCore-smarthome-default`
- **`create_registry failed: ServiceQuotaExceededException ... maximum number of registries (5)`** → 账号已经达到 AWS Agent Registry 的默认配额（5）。如果该账号已经有名为 `SmartHomeSkillsRegistry` 的 Registry，部署脚本会自动复用；否则需在 AWS Service Quotas 控制台申请提额，或删除不用的 Registry。
- **`boto3 ... is below the required 1.43.67`** → venv 中的 boto3 过旧。1.43.67 是首个包含 `agent-registry` / `agent-registry-control` 两个 service 的版本（AWS Agent Registry 于 2026-08-06 GA 时迁到该命名空间）。重跑 `scripts/01-install-deps.sh`（会自动升级），或 `pip install --upgrade boto3`。
- **Skill ERP 新建技能后卡在 DRAFT 状态** → 表示 `SubmitRegistryRecordForApproval` 在记录仍处于 `CREATING` 时被调用。最新 Lambda 会轮询 `GetRegistryRecord` 直到状态脱离 `CREATING` 再提交，更新 Lambda 代码即可（重跑 `scripts/04-cdk-deploy.sh` 或 `aws lambda update-function-code`）。
- **Build → 子 Agent 策略（SubAgent Policy）里没有可授权的 A2A Agent（或只有 3 个）** → 跑 `./venv/bin/python scripts/check-registry-wiring.py`(比对四处 `REGISTRY_ID` 并确认 registry 为 READY 且有已批准记录)。最常见的原因是用了**旧 `bedrock-agentcore` namespace** 的 id —— 同一个 id 在另一个 namespace 里必然 404,所以单看 `GetRegistry` 报错**不能**断定 id 失效。修法是重跑 `scripts/setup-agentcore.py` 并强制冷启动;详见[管理员手册 §11.11](docs/admin_manual_管理员使用手册.md#11-其他重要事项)。
- **⚠️ 跑过 `cdk deploy` 之后：Tool Policy 里一个 Gateway 工具都不显示 / Optimization 认不出子 Agent / `/optimization/*` 报 ConfigurationError** → admin Lambda 里由 `setup-agentcore.py` 补写的环境变量被重置了(只有**改了 CDK 声明的 environment** 的那次部署才会触发,只改代码不会;`REGISTRY_ID` 会变回 `PLACEHOLDER`,所以要按名字和值核对,不能按个数)。修复:重跑 `python scripts/setup-agentcore.py`,再 `cd a2a-agent-registry && python deploy.py --only patch-text-agent`,最后 `scripts/check-registry-wiring.py` 要 exit 0。预防、核对命令和症状表见[管理员手册 §11.8](docs/admin_manual_管理员使用手册.md#11-其他重要事项)。

### 前端相关

- **设备模拟器 MQTT 失败** → 浏览器控制台检查 Cognito Identity Pool ID、IoT 端点、IAM 角色。必须先登录（身份池不再发放未认证身份）；已认证角色只允许 client id `<sub>-*`、主题 `smarthome/<sub>/*`，所以用别的 client id 前缀或别人的主题会被拒，这是预期行为
- **聊天机器人 401 / 403 / 每轮都回「请重新登录」** → Runtime 是 CUSTOM_JWT，不看 IAM：确认 `config.js` 的 `cognitoClientId` 在 Runtime 的 `allowedAudience` 里、`agentRuntimeArn` 正确；再确认 Runtime 仍是 CUSTOM_JWT 且 `Authorization` 在 header 白名单里 —— 单跑 `agentcore deploy` 之后要跑 `scripts/restore-text-runtime-config.py`，它会回读并在不符时报错。`Authorization method mismatch` 表示有调用方还在用 SigV4
- **语音模式立即断开** → 关闭码 4401：token 没通过容器内校验，或这个会话属于另一个用户，重新登录即可；关闭码 1006：升级在边缘被拒（浏览器拿不到状态码），多半是 token 过期，或语音 Runtime 不是 CUSTOM_JWT —— 跑 `scripts/restore-text-runtime-config.py --voice`
- **语音模式连上但听不到 Nova Sonic 回复** → DevTools → Network → `/ws` 行 → Messages，若能看到 `bidi_audio_stream` 说明服务端正常；通常是浏览器 `AudioContext` 需用户交互后才能播放，点击页面任意位置再试
- **语音欢迎语没播** → 多半是刚部署完有旧会话缓存了老代码；`scripts/setup-agentcore.py` 会自动停掉 DynamoDB 里记录的会话，但如果用户是在部署**之前**就已连接的，重新登录一次即可

### 管理控制台相关

- **`Access Denied`** → 登录用户必须在 Cognito `admin` 组，或是某个 ACTIVE 品牌的 `brand-admin-<id>` 组成员；刚设完要重新登录
- **管理 API 403 `Forbidden: admin group required`** → JWT `cognito:groups` claim 必须含 `admin`（或 ACTIVE 品牌的 `brand-admin-<id>`）
- **管理 API 403 `Forbidden for a brand administrator: ...`** → 品牌管理员访问了平台专属的路由（Registry、Optimization、配额与预算、平台层写入等）或别的品牌，属预期行为
- **技能加载失败** → 检查 AgentCore Runtime 的 `SKILLS_TABLE_NAME` 环境变量和 DynamoDB 权限；聊天机器人硬刷新（`Ctrl+Shift+R`）清缓存。（以前「会话显示 "default"」也归在这里：那是请求体没带 `userId` 时的兜底身份。现在身份只取自已验证的 token，没有 token 的请求直接被拒，不会再出现 `default`。）

---

## 演示注意事项（Demo 前必读）

下面每一块都有一个「看起来正常但其实没生效」的失败模式。**每一条都是实测踩过的**，不是理论风险。

### 一、模型清单（实时拉取）

默认模型 **`us.anthropic.claude-sonnet-4-6`**,走 `bedrock-runtime` 的 Converse。注意这是
**跨区 inference profile id**:裸的 `anthropic.claude-sonnet-4-6` 不支持按需调用,直接用会报
"on-demand throughput isn't supported"。

模型清单**不再硬编码**,由 `ListFoundationModels` + `ListInferenceProfiles` 实时合并
(本部署实测 **88 个模型**),所以 Bedrock 上新模型之后不用改代码。有 inference profile 的
模型只显示 profile id,裸 id 故意不给——给了就是给一个会在调用时失败的选项。

演示前检查:

| 检查 | 怎么看 | 出问题的样子 |
|---|---|---|
| 模型清单能拉到 | Build → Models 页顶部**没有**黄色告警 | 有告警说明两个 listing 之一失败了,下拉框会缺一批模型。**这不等于账号里没开通模型**,通常是 `bedrock:ListInferenceProfiles` 权限没到位 |
| 模型通路正常 | Runtime 日志 `model path: ... endpoint=runtime caching=cache-point strategy=anthropic` | `strategy=unavailable` 表示该模型不支持 cache point,只影响成本不影响功能;这一行是判断缓存有没有生效的**唯一**信号 |

**Bedrock Mantle 目前没有集成。** GPT-5.x 系列只在 `bedrock-mantle` 上,双通路版本做完并在实环境
验证过之后按要求撤掉了。重新接入前请先读 `agent/model_provider.py` 里记下的实测结论,尤其是这几条
(都不是从文档能看出来的):

- listing 在 `.../v1/models`;文档(Gemma 4 blog、GPT-5.6 Luna model card)写的 `/openai/v1`
  这条路 listing 会 **404**。
- Mantle 上两套 OpenAI 兼容 API 在不同路径,而且**没有模型同时支持两套**:
  `openai.gpt-5.6-luna`、`google.gemma-4-31b` 只支持 Responses(`/openai/v1`),
  `minimax.minimax-m2.5` 只支持 Chat Completions(`/v1`)。用错的那套会返回
  `400 The model '...' does not support the '...' API`。
- **没有任何接口告诉你某个模型支持哪套** —— `/v1/models` 和 `/v1/models/{id}` 只返回状态和
  数据保留策略。只能探测 + 缓存。
- 鉴权是短期 bearer token(`aws-bedrock-token-generator`),不是 SigV4;IAM 另需
  `bedrock-mantle:CreateInference|Get*|List*` 与 `CallWithBearerToken`。

**关于 prompt caching 的 98% 数字**:那是 Anthropic 显式 cache point 的实测值,当前默认模型正好
走这条路,所以数字仍然成立。但它**不描述 Mantle**(自动前缀缓存,形状不同),将来接回去要重测。

### 二、SubAgent Policy（A2A 授权改成 Cognito 组）

**授权模型已经换了。** 以前是 DDB 里一行 grants + 客户端自报 `X-A2A-Allowed-Skills`；现在一个授权就是一个 **Cognito 组** `a2a-<agent>.<skill>`，由每个 sub-agent Runtime 的 `customJWTAuthorizer.customClaims` 校验 `cognito:groups`——**在我们的代码跑之前，由平台拒绝**，调用方无法伪造或放宽。

为什么不用 AgentCore Policy（Cedar）：**实测证实 Cedar 表达不了这一层**。A2A target 没有对应的 Cedar action，AWS 自己的 `StartPolicyGeneration` 对「允许某用户调用某 target」直接回 `Non-translatable: cannot be expressed`，而同一个生成器对「允许某用户调用 control_device 工具」能正常生成。细节见 `docs/superpowers/specs/2026-08-12-*-design.md` §2.4。

**已完成切换（2026-08-12）**，8 个 sub-agent 全部在跑 claim 校验。切换过程踩到三个坑，都写进代码注释了，这里列出来是因为它们**都不会报错、只会静默拒绝或静默放开**（前两行已按令牌交换之后的现状改写）：

| 坑 | 症状 | 结论 |
|---|---|---|
| `allowedAudience` 和 `allowedClients` 只配了一个 | 只配 `allowedClients`:idToken 时代已授权用户被拒 `Claim 'client_id' value mismatch`;只配 `allowedAudience`:本部署里任何能做令牌交换的 workload 都能绕过网关直接调子 Agent | `allowedClients` 校验的是 **access token** 才有的 `client_id`(idToken 带的是 `aud`)。门现在收到的是交换出来的 **access token**,所以两个都要配:`allowedAudience` = `smarthome-agents`,`allowedClients` = A2A 网关的交换 client |
| `Authorization` 不在子 Agent 的 header 白名单 | 平台放行了,容器却读不到 token | Runtime edge 会**吃掉** Authorization。子 Agent 要读网关换出来的 token,所以**必须**加白名单;编排器的三个 Runtime 正相反,**不加**,用户的 idToken 因此进不了容器 |
| `CreateGroup` 写在 per-user 循环里 | 保存返回 200,但 39 个用户里 33 个一个组都没进 | 组是共享的,一次建好即可;Cognito 对 ~680 次并发 CreateGroup 直接 `TooManyRequestsException` |

验证结果:已授权用户拿到专家真实回复(带 `⟦A2A:home-security⟧` 标记),未授权用户被**平台层**拒绝(401,容器都没进),旧 m2m token 已彻底失效。`smoke_test.py` 的负向用例全通过。

演示时必须知道的三件事：

1. **撤销权限会把用户踢下线。** 组成员关系是签在 token 里的，不强制刷新的话撤销要等到 token 过期（1h）才生效。所以撤销时会调 `AdminUserGlobalSignOut`。**改全局默认可能一次踢掉所有人**——演示中途别改全局。
2. **授权是即时的，但要重新登录才能看到。** 加组之后用户当前的 token 里还没有那个组，需要重新登录（或等 token 刷新）才能拿到。**演示脚本要把「授权 → 重新登录 → 提问」按这个顺序走**，否则会看到「明明勾上了却说没有这个专家」。
3. **首次全局授权会超时,但不是失败。** 把 8 个 sub-agent 一次性授权给全部用户,是 40 用户 × 17 组 ≈ 680 次
   Cognito 调用,超过 API Gateway 的 29s 上限。**后台会继续跑完**——页面会提示「仍在写入」并让你点「对账组成员」
   确认,不要重复保存。稳定态下每次改动只涉及少数用户,不会触发这个。
4. **两套存储要对账。** DDB 存的是意图（global + per-user，per-user 按 sub-agent **覆盖** global，不是并集），Cognito 组是物化后的运行时真相。保存时同步，但单向同步会漂移，所以页面上有对账动作。演示前跑一次对账，确认没有 out-of-sync 用户。

自动发现（需求里的「不需要改提示词」）：路由表现在是**每轮从已授权的 AgentCard 生成的**，所以授权一个新 sub-agent 之后不用改 prompt、不用改代码、不用重新部署，主 agent 就会路由过去。代价是路由表质量取决于 sub-agent 作者在 card 里写的 skill description。

### 三、Integration Registry

两个子页都是从 AgentCore Registry 读记录：A2A Agents 只读 **APPROVED**；Skills 读**全部状态**（DRAFT / PENDING_APPROVAL / APPROVED / REJECTED），因为管理员来这个页面的问题通常正是「某个技能为什么还没上线」，只列已批准的会让「还没提交」和「从来没注册过」长得一模一样 —— 状态列负责区分。空列表和「查询失败」在页面上是**两种不同的显示**：查询失败会显示原因（warning），空就是空。看到空列表先确认是哪一种，再去 Bedrock 控制台找。

**Skills 页少记录 ≠ 页面坏了。** 内置技能由 `scripts/seed-skills.py` 直接写进 DynamoDB,
**不会**自动出现在 Registry 里 —— 2026-08-12 之前这个 registry 只有 1 条 SKILL 记录,而线上跑着 9 个技能。
两个存储回答的是不同问题:DynamoDB 是 **agent 运行时加载**的,Registry 是 **策展人能看见并审批**的。
现在 `scripts/07-seed-skills.sh` 会两件都做;单独补跑:

```bash
./venv/bin/python scripts/publish-builtin-skills.py --dry-run   # 先看会改什么
./venv/bin/python scripts/publish-builtin-skills.py             # 幂等,按 dedup 名原地更新
```

幂等很重要:`recordId` 是 `importedFromRegistry` 指向的东西,重建记录会把所有已导入关系变成孤儿。

### 四、Web Search（AgentCore Gateway 连接器）

**这个工具在 us-east-1,其他所有东西在 us-west-2。** AWS 只在 us-east-1 提供托管的
`web-search` 连接器,所以它挂在单独的 `smarthome-websearch-gw` 上(复用同一个 IAM 角色和同一个
Cognito authorizer,discovery URL 跨区可用,已实测)。在 us-west-2 建这个 target 会报:

```
ValidationException: Connector integration web-search is not available for this account.
```

**这条报错会把人带偏** —— 它看起来像账号权限问题,其实是区域问题;同样的调用在 us-east-1 直接成功。

演示前检查:

| 检查 | 怎么看 | 出问题的样子 |
|---|---|---|
| 工具出现在 Tool Policy | Build → Tool Policy,应看到 `WebSearch`(标注 region us-east-1) | 看不到 = 连接器没建成,或 `WEBSEARCH_GATEWAY_ID` 没进 admin Lambda |
| 已授权用户能用 | 勾上 `WebSearch` → **重新登录** → 问一个需要时事的问题 | 策略是按 `sub` 匹配的,勾了不重新登录看不到变化 |
| 主 runtime 拿到了 URL | 运行时环境变量里有 `WEBSEARCH_GATEWAY_URL` | 没有 = agent 不会搜网,而且**没有任何报错** |

两个坑,都是实测:

1. **`principal.id` 是 Cognito `sub`,不是邮箱。** 用邮箱写出来的策略状态是 **ACTIVE**、谁都匹配不上,
   于是工具从 `tools/list` 里消失 —— 授权保存成功、实际全拒。控制台本来就是按 `user.sub` 存的,别改。
2. **没有策略 = 全放开。** tools gateway 在 `ENFORCE` 模式下、策略数为 0,却照样给出全部 6 个工具;
   只有某个工具存在 permit 之后,它才开始默认拒绝。所以保存权限时只重建**真正变化**的工具
   (对称差),否则给一个人加一个新工具,会顺手给 6 个设备工具建出 permit,把没有权限行的
   26 个用户全部挡掉 —— 而返回的是「保存成功」。

### 五、A2A 专家 Agent 的能力边界

三个原本「只有提示词」的专家(能耗/安全/家电维护)现在都有自己的工具链了,演示时有两点要知道:

1. **服务日期类的演示需要设备模拟器开着。** `service_forecast` 是按**实测斜率**推日期的,
   模拟器关着就没有历史数据,agent 会诚实地说「过去一周没有读数」而不是编一个日期 —— 这是对的行为,
   但演示效果取决于有没有数据。先跑 `scripts/simulate-users.py` 或把模拟器开一会儿。
2. **新增的 3 个 skill 需要单独授权。** `usage_audit` / `advisory_review` / `service_forecast`
   是新发布的,重新部署**不会**自动授权。去 Build → SubAgent Policy 勾上(全局或按用户),然后**重新登录**。

### 部署顺序（A2A 相关改动）

> 历史:2026-08-12 曾做过一次 m2m → claim 的协调切换。旧的 m2m 双 token 模型和 `--legacy-m2m-auth` 开关已从代码中删除。之后子 Agent 一度直接接受终端用户的 idToken;该路径已于 2026-12-18 删除,现在只接受 A2A 网关换出来的 access token,不再有并存窗口。
>
> **2026-10-02 那一轮改动(配置分三层 + token 里折叠成 `a2a-<card>.*`)顺序相反:** 先部署子 Agent 和主 runtime(第 3、4 步),再 `cdk deploy`(带 pre-token 的改动),最后跑工具授权迁移脚本。原因和命令见[部署手册 §0](docs/agentcore-deploy-runbook.md#0-环境准备-演示前-10-分钟做完)。

```bash
# 1. CDK：admin Lambda 的 IAM 等基础设施
cd cdk && npx cdk deploy --require-approval never && cd ..

# 2. 给演示用户授权(没有授权的话委派会在门口被拒)
#    控制台 Build → SubAgent Policy 勾选，或直接调 PUT /users/{userId}/permissions?action=a2a

# 3. 八个 sub-agent
python a2a-agent-registry/deploy.py
#    全新安装还要建 A2A 网关并把 AgentCard 指过去(已有网关时重复跑是无操作):
./venv/bin/python scripts/setup-a2a-gateway.py --policy ENFORCE
./venv/bin/python scripts/cutover-a2a-cards.py --to gateway

# 4. 主 runtime：先同步代码再部署，否则发的是旧代码
python scripts/sync-agent-code.py
(cd .agentcore-project/smarthome && agentcore deploy)
python scripts/restore-text-runtime-config.py            # deploy 会清掉 runtime env / 白名单，这步不是可选的；会回读 CUSTOM_JWT
python scripts/restore-text-runtime-config.py --bundles  # A/B bundles 分支镜像主 runtime（同一份 CodeZip）
python scripts/restore-text-runtime-config.py --voice    # 语音 runtime 跑的就是文本 runtime 的 CodeZip
#    绝不要在语音项目（.agentcore-project/voice-workdir/）里跑 agentcore deploy

# 5. 验证
python a2a-agent-registry/smoke_test.py        # 含负向授权用例
python scripts/measure-baseline.py             # 换模型后的延迟基线
```

> `smoke_test.py` 对**没有授权**的 agent 会报 SKIPPED 而不是 FAIL —— 对一个没授权的 agent 做正向探测
> 测不到任何东西(authorizer 本来就该拒),把它算成失败只会得到 6 条红线。要覆盖全部 8 个,先在
> SubAgent Policy 里全部勾上并重新登录。

手动跑 `agentcore deploy` 时这几条命令为什么缺一不可,见[管理员手册 §2.5](docs/admin_manual_管理员使用手册.md#2-agent-代码快速部署)。

---

## 文档

| 文档 | 内容 |
|------|------|
| 本 README | 部署、使用、本地开发、成本估算、故障排除 |
| [`docs/architecture-and-design.md`](docs/architecture-and-design.md) | 架构图、组件设计、认证模型、语音模式实现细节、**A2A 专家 Agent 的身份透传与 skill 强制**、**SubAgent Policy 与 Cognito 组授权（§9.5.1，含 Cedar 为何不可用的实测）**、**双 endpoint 模型通路与 Bedrock Mantle（§8.8）**、**场景编排（保存场景，不自动执行）**、**Agents 机队页**、AgentCore CLI 坑、运维大屏与测试数据设计、API 参考、MQTT 命令、技术选型 |
| [`docs/admin_manual_管理员使用手册.md`](docs/admin_manual_管理员使用手册.md) | 管理员运维手册:部署闭环、身份接入、**品牌管理员(分级管理)**、权限管控(含授权复核与工具影响面)、**Gateway 内容护栏(Guardrail 策略)**、**售后与转人工(Amazon Connect)**、质量评估、提示词优化、Skill 审批流水线、**Agents 机队与逐个 Agent prompt**、**场景联动与保存场景**、Session 调试、运维大屏、`cdk deploy` 环境变量陷阱 |
| [`docs/agent-design-principles-zh.md`](docs/agent-design-principles-zh.md) | **Agent 设计理念(中文)**:Harness 设计、Context 工程、Prompt 设计三章。每条都配本仓 file:line 与实测数字;与预期相反的结论会写明预期本身 |
| [`docs/agent-design-principles.md`](docs/agent-design-principles.md) | 同上,英文版 |
| [`scripts/sim/README.md`](scripts/sim/README.md) | 模拟用户脚本:persona 配置、覆盖范围、安全边界与已知坑位 |

---

## 安全

详见 [CONTRIBUTING](CONTRIBUTING.md#security-issue-notifications)。

## 许可证

本项目使用 MIT-0 许可证。详见 LICENSE 文件。

---
---

# English Version

> **Agent Harness management platform**, using a smart home scenario to demonstrate how to build a complete Agent operations and governance system on AWS AgentCore: skill orchestration, model selection, tool access control (per-user Cedar policies), **enterprise knowledge base (on S3 Vectors)**, **Integration Registry (A2A agents)**, session monitoring (with **Remote Shell** debug console), long-term memory viewing, and safety guardrails.

AI-powered smart home control system built on AWS AgentCore Runtime/Memory/Gateway. Users chat with the assistant via **natural-language text** or **real-time voice conversation** (Amazon Nova Sonic bi-directional streaming) to control simulated IoT devices (LED Matrix, Rice Cooker, Fan, Oven). The admin console organises 18 pages across four lifecycle stages — **Discover / Build / Deploy / Assess** — including an **agent operations dashboard** on Overview (live health, token cost attribution, evaluation drift, release state) and a **Remote Shell** per-session debug console. The **Skill ERP** site lets end users publish their own skills and A2A agents to **AWS Agent Registry**; admins can then one-click import approved records into the skills catalog or browse A2A agents in the Integration Registry. The enterprise knowledge base uses the **S3 Vectors** serverless store (pay-per-vector, no fixed cost).

> **Implementation details, architecture diagrams, protocol specs** live in [`docs/architecture-and-design.md`](docs/architecture-and-design.md). This README focuses on **deployment and usage**.

## Design principles (read this first)

Nine agents — one orchestrator plus eight A2A specialists — each on its own
AgentCore Runtime. The topology is the least interesting part. What is worth reading
is **which decisions were forced by a measurement or a production failure**. The
full set is in [`docs/agent-design-principles.md`](docs/agent-design-principles.md),
each entry citing the code (file and symbol) and a number; here are the five most
counter-intuitive.

**1. A tool that touches user data must be a factory, never a list.** Building the
tool list once at startup pins whichever user arrived first onto every later
request — no error, no log line, and the agent keeps answering fluently. It is a
cross-user data leak that looks exactly like a working system.
`common/server.py` rebuilds per request (`tools_factory(caller)`), and `user_id` comes from a closure so
it appears in **no** model-facing signature: a parameter the model can fill is a
parameter a prompt injection can fill. Hiding it from the model stops only the model,
though: a user with a valid token could call the Gateway directly with someone else's
`sub`. So the Gateway also binds `user_id` to the token's `sub` with a Cedar forbid
(`scripts/tool_binding.py`) — which works only if the schema **declares** the field;
undeclared, Cedar cannot see it and the ACTIVE policy denies every call (measured).

**2. Most of our "performance work" pointed the wrong way.** Of Spec 5's four
latency phases only S2 (naming the devices in the delegation, -10%) held up as
expected; every expectation below was overturned by its own measurement:

| Expected | Measured |
|---|---|
| Prompt caching cuts latency (AWS docs: up to 85%) | latency **2%** (noise); tokens **-98%** |
| Parallel delegation needs building | Strands was **already** concurrent; the transport was broken (the 3rd delegation crashed) |
| Prewarming removes a cold start | **0.3s** after 100 minutes idle — nothing to win, proposal dropped |
| Streaming drops TTFT from 30s to single digits | **impossible**: the model can't write prose before its tool returns |

Building the instrument first (`scripts/measure-baseline.py`) was not process
hygiene — three of those optimisations move the same number, and without a fixed
method none of them could have been attributed afterwards, only claimed.

**3. Separate the latency you own from the latency you rent.** Of a 24.3s mean
turn, **7.1s is spent inside AgentCore before our container is entered** — ~7s for
a session id the runtime has never seen, ~0.4s for a reused one. So a "16s fast
path" is about 8s of agent work behind 8s of platform session creation, and quoting
wall alone credits the platform's cold start to the harness in both directions.

**4. A tool's description outranks the system prompt about that tool.** We added a
device list to each delegation and rewrote the prompts to say "stop calling
`discover_devices`". Two deploys later, nothing had changed — because
`discover_devices`' own docstring still opened with "Call this FIRST, every time",
and that text is attached to the very tool the model is deciding about. **Nothing
was visible in any reply**: the answers stayed correct and the optimisation simply
never happened.

**5. Design against silent success, not against crashes.** Nearly every bug in this
system's history reported success: a redeploy that "worked" while voiding every
user's A2A grants; a dashboard that read "no data" for six days as though the system
were idle; an `agentcore deploy` that succeeded while packaging stale code. The
response is always the same — **assert the thing you want from outside the code that
claims to do it**: read spans rather than reply text, validate against the botocore
service model rather than the docs, diff the deployed copy against the repo.

## Prerequisites

| Requirement | Version | Purpose | How to install |
|-------------|---------|---------|----------------|
| [Node.js](https://nodejs.org/) | >= 18.x | Build React apps, run CDK | [Installer](https://nodejs.org/en/download) or [nvm](https://github.com/nvm-sh/nvm#installing-and-updating) |
| [npm](https://www.npmjs.com/) | >= 9.x | Package management | Ships with Node.js |
| [Python 3](https://www.python.org/) | >= 3.12 | AgentCore setup script, agent code | [Installer](https://www.python.org/downloads/) or your system package manager |
| [AWS CLI](https://aws.amazon.com/cli/) | >= 2.x | AWS credentials | [Official install guide](https://docs.aws.amazon.com/cli/latest/userguide/getting-started-install.html) |
| [agentcore CLI](https://www.npmjs.com/package/@aws/agentcore) | >= 1.7.0 | Deploy AgentCore resources (Gateway / Runtime / Memory) | `npm install -g @aws/agentcore` · [Starter Toolkit docs](https://aws.github.io/bedrock-agentcore-starter-toolkit/api-reference/cli.html) |
| [boto3](https://boto3.amazonaws.com/v1/documentation/api/latest/index.html) | >= 1.43.67 | AgentCore / Agent Registry API calls in setup script | Via the `pip install` in [Quick Start](#quick-start) below (`scripts/01-install-deps.sh` upgrades it automatically) |
| AWS Account | — | With Bedrock AgentCore, Claude Sonnet 4.6 and Nova Sonic model access | See below |

> **The agentcore CLI comes from npm, not pip.** Earlier revisions of this README said `pip install strands-agents-builder`; that package provides a `strands` command (a sample Strands agent) and does **not** install the `agentcore` binary `deploy.sh` needs. Use `npm install -g @aws/agentcore`. `deploy.sh` checks for >= 0.13.0 on startup (that release fixed a scaffold-test regression that broke `agentcore deploy`). Upgrade with `npm install -g @aws/agentcore@latest`.

**Important:** In [Bedrock Console > Model Access](https://console.aws.amazon.com/bedrock/home#/modelaccess), request access to:
- **Claude Sonnet 4.6** (invoked as the cross-region profile id `us.anthropic.claude-sonnet-4-6`) for text chat
- **Amazon Nova Sonic** (`amazon.nova-2-sonic-v1:0`) for voice conversation

### Deployer IAM Permissions

The IAM user/role running `deploy.sh` needs permissions for (full list + minimal IAM policy JSON in [docs/architecture-and-design.md §9.1](docs/architecture-and-design.md#91-two-stack-architecture)):

| Service | Purpose |
|---------|---------|
| CloudFormation / CDK / S3 / CloudFront / Lambda / DynamoDB | Core infrastructure |
| Cognito / Cognito Identity | User auth, Identity Pool temporary credentials |
| IoT Core | Endpoint + Things |
| Bedrock / S3 Vectors | KB vectorization + retrieval; Nova Sonic bi-directional streaming |
| Bedrock AgentCore | Gateway, Runtime, Memory, Policy Engine |
| Polly | Pre-render voice welcome clip |
| Secrets Manager / KMS | Generate and encrypt the admin password (`smarthome/admin-password`) |
| IAM / STS / Logs / API Gateway | Roles, identity, logging, admin API |

---

## Quick Start

```bash
# 1. Configure AWS credentials
aws configure

# 2. Install the agentcore CLI (global npm package; deploy.sh checks for >= 1.7.0; the scripts use the CLI 1.x command set, verified with 1.7.0)
#    A deployment made with CLI 0.x: after upgrading the CLI and before the next deploy, run once
#    ./venv/bin/python scripts/migrate-agentcore-projects.py (shows a plan; --apply runs `agentcore migrate`)
npm install -g @aws/agentcore@latest
agentcore --version

# 3. Set up Python environment
python3 -m venv venv
source venv/bin/activate
pip install strands-agents strands-agents-builder bedrock-agentcore boto3 mcp pyyaml

# 4. Deploy everything
./deploy.sh
```

After deployment, `deploy.sh` prints URLs for all four frontends (device simulator, chatbot, admin console, Skill ERP), the admin username, and the Secrets Manager secret that holds the admin password. **The password is never printed**: Secrets Manager generates it (`smarthome/admin-password`, JSON `{username, password}`, under a dedicated KMS key with rotation), and it is no longer a literal in the stack or a CloudFormation output (`AdminPasswordSecretArn` replaces the old `AdminPassword` output). To sign in the first time, read it in the Secrets Manager console, or:

```bash
aws secretsmanager get-secret-value --secret-id smarthome/admin-password \
  --query SecretString --output text      # the "password" field
```

An existing deployment moves off the old fixed password at its next `cdk deploy` (the bootstrap custom resource sets the generated one on Create and on Update). Scripts that sign in as the admin read it at run time (`SMARTHOME_ADMIN_PASSWORD` if set, otherwise the secret; see `scripts/admin_credentials.py`) and never print it.

### Deployment Overview

`deploy.sh` is a thin wrapper that runs `scripts/0[1-7]-*.sh` in order. Each script prints the AWS resources it creates so you can debug or re-run a single step.

| Step | Script | Responsibility |
|------|--------|----------------|
| 1 | `01-install-deps.sh` | CDK npm deps + bundle latest boto3 into Lambda dirs |
| 2 | `02-build-frontends.sh` | Build the 3 React frontends |
| 3 | `03-cdk-bootstrap.sh` | `cdk bootstrap` (idempotent) |
| 4 | `04-cdk-deploy.sh` | Deploy CDK stack: Cognito, IoT, Lambda, DynamoDB, KB, API Gateway, S3+CloudFront |
| 5 | `05-fix-cognito.sh` | Enable self-signup + email verification |
| 6 | `06-deploy-agentcore.sh` | Deploy AgentCore stack: Gateway, Targets, Runtime (with pre-rendered welcome audio), Memory; set the text, voice and bundles runtimes' inbound auth to CUSTOM_JWT (the user's own idToken, validated at the Runtime edge only: the container never receives it and exchanges tokens instead) and **read it back**, failing the deploy if it did not stick; bind each per-user tool's `user_id` in Cedar; stop old sessions, as the admin, so the fresh code takes effect immediately |
| 7 | `07-seed-skills.sh` | Write `agent/skills/*/SKILL.md` into DynamoDB |

> **Partial re-runs:** changed frontend only → rerun 2 + 4; changed agent code only → rerun 6; changed built-in skill files only → rerun 7.

---

## Usage

### Chatbot — Text and Voice Modes

1. Open the chatbot URL from the deploy output, sign up / sign in
2. 🎤 button left of the input box toggles voice / text mode
3. **Text mode**: type and send, Claude Sonnet 4.6 (or the model an admin set in Build → Models) responds
4. **Voice mode**: browser prompts for mic access → you hear the pre-rendered welcome clip "欢迎使用智能家居设备助手" → start talking, Nova Sonic does bi-directional streaming
5. Voice-mode commands like "打开风扇到中档" trigger actual MQTT device commands via the MCP gateway
6. **Live browser preview** (right-side rail, collapsed by default — click a label to expand): ask the agent any live-web question ("what does example.com say right now?", "find top 3 wireless earbuds under $100 on Amazon", "summarize the Python Wikipedia page") without saying `browse_web` — the skill description auto-routes it to the tool. The right panel streams the real Chrome via DCV at 1280×800 (scrollbars appear when the panel is narrower); each step is screenshotted into the agent's `/mnt/workspace/<session>/browser/` which the Files tab can browse and download. After the tool returns, the AgentCore session stays alive for **15 minutes** — click **Take control** to drive the browser manually (fill captchas, click filters, etc.) without a new tool call. See [architecture §9.11](docs/architecture-and-design.md#911-browser-use--live-agent-web-automation).
7. **Example prompt library**: an icon beside the input opens a right-hand drawer — **74 examples in 21 capability groups**, searchable in both languages, covering all 21 skills across the eight specialist agents (lighting moods, live scene sync, sunrise/sunset schedules, energy audit, advisory review, service forecasting, docs Q&A, concurrent delegation), with badges naming the specialists, tools and skills each group calls. Clicking one stages it in the input rather than sending it. The drawer opens at **any** point in a conversation; the welcome-screen chips remain but only show before the first message. The text comes from `shared/prompt-examples.json`, which the simulated-users script reads too — and a coverage test asserts every published skill is covered. See [architecture §9.20.1](docs/architecture-and-design.md#9201-the-shared-example-library).
8. **Per-turn feedback**: 👍/👎 under every reply, with an optional reason after a 👎. Each vote carries that turn's delegation trace and lands in the `smarthome-feedback` table, driving the Overview **User satisfaction** card directly.

### Admin Console — Agent Harness Control Center

Log in as `admin@smarthome.local` with the password from the Secrets Manager secret `smarthome/admin-password` (see [Quick Start](#quick-start)). The login page also offers **self-service registration** (the email is the username; Cognito emails a 6-digit code to verify it).

> **Registering does not grant admin permission.** This console is open only to members of the `admin` group (platform admins) and to brand admins. A newly registered account can sign in but lands on "Access Denied" until an administrator adds it to the group (`Make Admin` on Build → Identity, or `aws cognito-idp admin-add-user-to-group`) or makes it a brand's admin on the Identity page. Until then, use the **chatbot** — every end-user capability (smart home conversation, device control, knowledge base) works without admin rights. Both the sign-up form and the Access Denied page link straight to it.

The side navigation groups 18 pages by agent lifecycle stage:

| Stage | Page | What you can do |
|-------|------|-----------------|
| **Discover** | **Overview** | Product intro + architecture diagram (collapsed by default) and the **agent operations dashboard** (see below). The three demo launchers moved to the side nav's **Demos** group |
| Discover | **Agents** | **Fleet view**: 1 orchestrator + 8 specialists + voice + an A/B variant + 1 tool, with runtime name, status, skill count and live metrics. The detail page **edits that agent's system prompt** — saved, and in effect on its next request, with no container redeploy. The list is derived from runtime ARNs + Registry records, so a newly deployed sub-agent appears with no frontend change |
| Discover | **Integration Registry** | Tool integration overview + **A2A Agents sub-tab**: approved A2A records from AWS Agent Registry with endpoint / auth / capabilities / publisher (details drawer shows the full agent card), and a **Skills sub-tab** listing every registered skill at any status (DRAFT / pending / approved / rejected), told apart by the Status column |
| **Build** | **Models** | Set the global default LLM; override text and vision models per user (Kimi, Claude 4.5/4.6, DeepSeek, Qwen, Llama 4, OpenAI GPT, ...) |
| Build | **Skills** | Edit/delete skills with full [Agent Skills spec](https://agentskills.io/specification) fields; manage skill directory files via S3 presigned URLs; global + per-user overrides. **New skills arrive only by importing an approved record from AWS Agent Registry** — the console no longer creates one locally, so registration and review stay in the Registry |
| Build | **Prompt** | Edit the text / voice agent and sub-agent system prompts (platform default + brand persona + per-user addendum; a brand can be the scope); the runtime concatenates them, and an addendum never replaces the shipped prompt |
| Build | **Tool Policy** | Configure per-user tool permissions (Cedar policies); built-in and gateway tools listed side-by-side with source badges; toggle ENFORCE / LOG_ONLY. Each gateway tool also names **who calls it** — revoking `control_device` stops chat commands and two specialists |
| Build | **SubAgent Policy** | Grant A2A specialist agents per skill (`#/subAgentPolicy`): pick the scope (global default or one user; the brand layer is edited on the Brands page and the preview shows platform, brand and user), expand an agent, tick skills, save. Grants become Cognito groups / token claims and take effect after the user **signs in again**; an explicit empty list in a user scope takes a global grant away from that one user |
| Build | **Brands** | Edit one brand's layer (`#/brands`, between platform and user): persona (text / voice prompt addendum), model, sub-agents allow / block / inherit, tools allow / block / inherit (Cedar `getTag("brand")`), platform skills disabled for the brand, entry environment, device catalog, request quota (gateway rate limits) and monthly token budget (quota and budget are read-only to a brand admin) |
| Build | **Memories** | View each user's long-term memory (facts + preferences + episodes, from AgentCore Memory's four built-in strategies) |
| Build | **Knowledge Base** | Upload documents to the enterprise KB (PDF, TXT, MD, DOCX, CSV, ...); one-click Bedrock KB vectorization sync; each document is in one scope: the platform, a brand, or a user (by sub) |
| Build | **Identity** | Registered-users table **and all user management**: create, promote/demote admin, delete, and a **Brand admin of** column where a platform admin chooses the brands a user administers. (These lived on Overview previously; consolidated here. Self-demotion and self-deletion stay disabled.) |
| **Deploy** | **Instance Type** | Compute class configuration (MicroVM today, EC2 planned) |
| Deploy | **Sessions** | Per-login runtime sessions (user / kind / session ID / last active / 7-day tokens, **labelled with the owning agent**); Stop with one click; **Remote Shell** streams shell commands inside the runtime container — admin-only SSH-style debug console |
| **Assess** | **Agent Guardrails** | Links to AgentCore Evaluator + Bedrock Guardrails consoles. The content guardrails on the gateways (prompt-attack and secrets screening of KB, web search and A2A delegations) are applied by `scripts/apply-guardrails.py`, not from this page; see [architecture §9.5.2](docs/architecture-and-design.md#952-guardrails-in-agentcore-policy) |
| Assess | **Support Tickets** | After-sales tickets (read-only): the sentiment of each description, the hand-off timeline and the Amazon Connect contact id. A brand admin sees their brand's tickets only. See [architecture §9.4.5](docs/architecture-and-design.md#945-after-sales-support-and-human-handoff-amazon-connect) |
| Assess | **Scenarios** | Every user's saved scenes: owner, trigger, device actions (a scene is a definition and is not run automatically); **Scenes as Code** exports/imports them as JSON |
| Assess | **Observability** | Link to CloudWatch Gen-AI Observability |
| Assess | **Evaluations** | Link to the AgentCore Evaluations console |
| Assess | **Optimization** | AgentCore Optimization: recommendations, configuration bundles, target-based A/B tests, per-tenant entry environment. The target can be **any deployed agent** — the options come from the fleet, not a hardcoded list |

> **Brand admins** (`brand-admin-<id>` groups) see 11 pages (Overview, Models, Skills, Prompt, Tool Policy, SubAgent Policy, Brands, Memories, Knowledge Base, Identity, Sessions), with pickers limited to their own brands and those brands' users; the registry, Optimization, Scenarios and the other platform pages are hidden, and the server answers 403 on their routes. See [architecture §9.4.4](docs/architecture-and-design.md#944-tiered-administration-platform-and-brand-admins).

#### Agent operations dashboard (on Overview)

A monitoring-wall view for the administrator of a unified consumer entry point: a six-signal status strip on top, then three rows of paired panels. The architecture diagram is collapsed by default so the metrics are on screen when the page opens. Time range (24h / 7d / 30d / 60d / 90d) sits at the top and scopes every panel but the budget, which is always the current month; a brand filter sits beside it (panels with no brand dimension are labelled "all brands"); the cost-attribution dimension (by user / entry environment / agent runtime / brand) lives inside the **Token cost attribution** panel because it only affects that panel. Every chart has a table view.

> **"By entry environment" is not per-customer billing.** It aggregates the three `tenant_env` modes (`default` / `ab-bundles` / `ab-targets`) — a cost comparison across A/B routing groups. This project has no separate tenant entity; real per-customer attribution would need one first (a Cognito group or a `tenantId` attribute).

| Metric group | Source | Real? |
|---|---|---|
| Live health (active sessions, TTFT P95/P99, error rate, QPS) | `AWS/Bedrock-AgentCore` metrics + the span log groups, summed across every registered runtime with a per-runtime breakdown | ✅ |
| Token cost trend + attribution (input and output get a bar each; per-agent on Sessions) | Strands `chat` spans. Since 2026-08-05 these land in **each runtime's own** `/aws/bedrock-agentcore/runtimes/{id}-DEFAULT`; the account-wide `aws/spans` is still queried alongside so pre-cutover history survives | ✅ tokens; ❌ dollar cost |
| Budget consumption (per brand, month-to-date UTC) | the brand registry's `tokenBudgetMonthly` against the same token spans | ✅ tokens (reporting only, not enforced) |
| Evaluation scores & drift | `Bedrock-AgentCore/Evaluations` | ✅ single-variant; ❌ A/B |
| Active version & release state | Runtime Endpoint/Version + CloudTrail | ✅ versions; ⚠️ rollout stage derived |
| User satisfaction (CSAT, thumbs ratio, daily negative rate, per-specialist split) | `smarthome-feedback`, written by the chatbot's per-turn 👍/👎 | ✅ |

No card is simulated any more: budget consumption became real on 2026-10-02, comparing each brand's month-to-date tokens with its monthly token budget. Satisfaction became real on 2026-08-11: the chatbot grew a per-turn 👍/👎 and each vote carries that turn's **delegation trace**, so "which specialist draws the thumbs-down" is answerable for the first time. With no votes the card says "no feedback yet" rather than reporting a CSAT of 0 — drawing missing data as a bad score is the same class of mistake as inventing a good one. Four caveats worth knowing: **TTFT is not a CloudWatch metric** (it exists only as a span attribute); **dollar cost cannot be split per user or agent** (Cost Explorer resolves only to account level), so only token counts are attributed; **rollout stage has no native field** — it is derived from Gateway A/B tests plus `tenant_env`; and **every runtime must be registered explicitly** — `service.name` on spans and eval metrics is an exact match, so the dashboard aggregates over an allowlist built from `AGENT_RUNTIME_ARN` + `VOICE_AGENT_RUNTIME_ARN` + `DASHBOARD_EXTRA_RUNTIME_ARNS` (the A2A deploy script registers its own runtimes). Full detail in [`docs/architecture-and-design.md` §9.15](docs/architecture-and-design.md#915-agent-operations-dashboard).

> The dashboard starts empty — it needs real traffic. Generate some with the [simulated-users script](#generate-test-data-simulated-users).

### Skill ERP — end-user skill publishing

Skill ERP is a self-service skills site for **regular end users** (no `admin` group required). Each signed-in user sees and edits only the records they created.

1. Open the Skill ERP URL from the deploy output
2. Sign up / sign in with any Cognito account (the same user pool as the chatbot)
3. Click "+ Create Skill" and fill in name / description / instructions / allowed tools / license / compatibility / metadata (**no file upload** — AWS Agent Registry's agentSkills descriptor only carries SKILL.md + definition JSON)
4. On save, the record is published to AWS Agent Registry (`SmartHomeSkillsRegistry`) with `descriptorType=agentSkills` and auto-submitted for approval (`SubmitRegistryRecordForApproval`)
5. Status column shows `PENDING / SUBMITTED / APPROVED / REJECTED` — you can keep editing or delete at any time
5b. If rejected, **the curator's reason appears right under the status** — it is the only feedback the author receives
6. An admin approves or rejects in the **pending-review queue** inside **Admin Console → Skills → "Add approved skill from AWS Agent Registry"** (a reason is required to reject), then imports it from the same dialog — the AWS console is no longer involved

### A2A Specialist Agents (optional, for demo)

`a2a-agent-registry/` contains **8** independently deployable A2A (Agent-to-Agent) specialists the orchestrator delegates to over the standard A2A protocol:

| Agent | Skills | Model | Touches devices? |
|-------|--------|-------|------------------|
| `device-control-agent` | multi-device orchestration, capability disambiguation | Haiku 4.5 | ✅ via Gateway |
| `light-effect-agent` | mood / image → lighting effect | Haiku 4.5 | ✅ via Gateway |
| `knowledge-qa-agent` | documentation Q&A, troubleshooting | Nova Lite | ✅ knowledge base |
| `task-management-agent` | saved tasks and automations | Haiku 4.5 | ❌ plans only — see below |
| `scene-sync-agent` | music / video feasts, driven live | Haiku 4.5 | ✅ via Gateway |
| `home-security-agent` | risk assessment, incident response | Haiku 4.5 | ❌ advisory |
| `energy-optimization-agent` | savings estimates, tariff analysis | Nova Lite | ❌ advisory |
| `appliance-maintenance-agent` | maintenance schedule, diagnosis | Nova Lite | ❌ advisory |

**The point is not "more agents" — it is that identity is not lost at the hop:**

- The browser's **idToken stops at the Runtime edge**: AgentCore Identity validates it and the container never receives it. The orchestrator exchanges its workload token for a 5-minute access token (audience `smarthome-a2a`) and calls the `smarthome-a2a-gw` gateway with it; the gateway target exchanges again through its own client, for the audience `smarthome-agents`. No m2m credential, no second header. Since 2026-08-15 the AgentCards point at the `smarthome-a2a-gw` gateway.
- A sub-agent's door admits that token and nothing else: `allowedAudience` = `smarthome-agents`, `allowedClients` = the A2A gateway's exchange client, plus the `a2a-<card>` group. The idToken or access token a sign-in returns is refused there.
- A grant is the signed `cognito:groups` claim in that token (Cognito groups `a2a-<agent>` / `a2a-<agent>.<skill>`): the sub-agent Runtime's authorizer refuses a caller with no group for that agent before the container is entered, and the container derives the skill subset from the same claim (`common/server.py` `skills_from_claims`) and refuses an empty one. The caller cannot widen its own grant — the old client-set `X-A2A-Allowed-Skills` header is gone.
- The sub-agent **re-verifies the token independently** (JWKS signature, issuer, audience, expiry), then exchanges once more, for the audience `smarthome-tools`, to open the tools Gateway. The pre-token trigger (V2) writes `sub`, `cognito:groups` and `brand` again on every exchange, so **Cedar evaluates the real end user**. The sub-agent runtimes hold no device permissions of their own. The session id is not a credential and travels in the A2A message metadata.

Other notes:

- **`./deploy.sh` does NOT deploy them** — the base system stays minimal.
- Deploy (requires `./deploy.sh` already done):
  ```bash
  cd a2a-agent-registry
  python deploy.py                       # all of them
  python deploy.py --agent light-effect  # one only
  cd ..
  ./venv/bin/python scripts/setup-a2a-gateway.py --policy ENFORCE   # the A2A gateway, one exchanging target per sub-agent, the Cedar permit
  ./venv/bin/python scripts/cutover-a2a-cards.py --to gateway       # publish the gateway URL on the AgentCards and re-approve them
  python a2a-agent-registry/smoke_test.py   # positive probe per agent (8) + negative authorisation cases
  ```
  Without the gateway, delegation **fails closed**: a sub-agent's door admits only the token the gateway exchanged for. `./venv/bin/python scripts/setup-obo.py` reports and changes nothing by default, and on a fresh install every line should read "already"; `--apply` converges an install that predates token exchange.
- Grant access per skill (globally or per user) in **Admin Console → Build → SubAgent Policy**; the orchestrator picks it up once the user signs in again and gets a token carrying the new group. **An ungranted skill is never registered**, so the model cannot be talked into calling a tool it cannot see.
- **Each specialist's prompt is editable** at Admin Console → Agents → detail page; saved, and in effect on the next request, with no container redeploy.
- A delegated turn takes ~30s against ~15s direct — the A2A hop is non-streaming, so the orchestrator emits nothing until the specialist finishes. That is stated in the dashboard's TTFT hint rather than hidden.
- Full deploy flow, test prompts, and step-by-step demo walkthrough: [`a2a-agent-registry/README.md`](a2a-agent-registry/README.md).

### Saved scenes

Say "every night at 11pm turn the lights off and set the fan to low" in the chatbot: the orchestrator delegates to the task-management specialist, which stores it as a **scene** (a trigger plus device actions).

**A scene is a stored definition. Nothing runs it automatically.** The trigger is validated and saved, but no component acts at 23:00, at sunset or when a temperature is crossed, and the specialist says so when it saves a scene that has a trigger. A scene's actions run only when the user asks for it by name in a chat ("run sleep mode"): the specialist returns the scene's actions and the orchestrator calls `control_device` once per action as the signed-in user, through the same Gateway → Cedar → `iot-control` chain as a hand-typed command.

Five trigger kinds can be saved:

| Kind | Notes |
|---|---|
| **time** | 24-hour `HH:MM` |
| **solar** | `sunrise` or `sunset`, with an offset ("30 minutes before sunset") |
| **device state** | a device entering a state |
| **sensor threshold** | temperature / humidity / PM2.5 / CO₂ — you must say above or below, because "above 26" and "below 26" build opposite scenes |
| **manual** | no trigger; runs when the user names it ("run movie mode") |

A solar scene is saved like any other and **needs no location**: no component computes a sunrise or sunset time, so the trigger is only part of the stored definition.

**Admin Console → Assess → Scenarios** shows every user's scenes: the owner, the trigger and the number of device actions, with **Scenes as Code** to export and import them.

> **Why there is no scheduled execution.** An earlier version had a scenario runner Lambda that EventBridge Scheduler invoked on time and that called the Gateway as the scene's owner. Acting as an absent user needs a credential, and what it stored was the user's **Cognito refresh token**: a 30-day user credential at rest in Secrets Manager, plus a component able to act for a user who is not there. Those are the two things the rest of this architecture exists to avoid, so the runner, its schedules and the stored refresh tokens were removed (see `docs/architecture-and-design.md` §9.17).

The device simulator carries three props for scenes to sync to: a **virtual clock** (up to 3600x — it accelerates the simulator's own time and sensor curve), **screen sync** (the TV backlight's four segments follow the four edges of a procedural picture), and **music sync** (a synthesised beat plus a bluetooth `idle → pairing → connected` state machine).

### Music and video feasts, driven live

"Save it for later" and "make it happen now" are different jobs, and two sub-agents do them. The split is the design:

- `task-management-agent` owns a table and holds **no device permissions**.
- `scene-sync-agent` holds Gateway device tools and **no table**.

Merging them would give the agent that writes scenes a device path of its own — which is the single thing `shared/scenarios.py` exists to prevent (a scene is data, not a capability). Neither can do the other's half; the orchestrator strings them together, and **asks before saving a feast as a one-tap command**.

Say "make the living room lights dance to the music": the TV backlight goes into `music` sync mode and the other fixtures run a `chase` on the beat. There is a step in there that fails silently by nature — music goes through a Bluetooth speaker, the lights do nothing until that link is up, and pairing takes a second or two. So the agent **polls `bluetooth` until it settles**, and treats "still pairing" as an answer distinct from either outcome:

| State | What the agent says |
|---|---|
| `connected` | drives the lights and reports the feast is running |
| `pairing` | says the link has not come up yet, suggest retrying — **does not guess which way it went** |
| `idle` | says plainly that no speaker is paired and asks the user to connect one — **never reports success** |

The cost of guessing is asymmetric: reading `pairing` as failure tells the user to reconnect a speaker that was two seconds from working, and reading `idle` as success leaves them staring at a room of motionless lights.

`bluetooth` is a **readonly** capability: the catalog declares no action that writes it, and `validate_command` drops any parameter an action does not declare, so a command — including one a prompt injection talked a model into phrasing — cannot assert a link state the device alone may report.

### Discovery: the example prompt library

An icon beside the chatbot's input opens a right-hand drawer: **74 examples in 21 capability groups**, searchable in both languages, covering all **21** skills across the eight specialist agents, all 7 Gateway tools and all 9 built-in skills. Clicking one stages it in the input rather than sending it — a presenter needs a beat to say what the example is about to demonstrate. The drawer opens at any point in a conversation; the welcome-screen chips only show before the first message.

**Each group now carries badges naming what a prompt will actually call**: blue for A2A specialists, green for tools, grey for built-in skills. The data was already in the file and rendered nowhere, so a presenter had to know from memory which prompt hits which specialist — and that is exactly what nobody remembers during a demo.

The list has **exactly one source** (`shared/prompt-examples.json`): the chatbot renders it and the simulated-users script reads it. The two used to be maintained separately — TypeScript i18n keys and Python scenario lists — and two copies of one list do not fail loudly. The symptom is discovering mid-demo that nothing ever exercised the security agent. A coverage test now asserts every one of the 21 published skills is covered, and that no example points at a skill that no longer exists. **Since 2026-08-12 that assertion extends to tools and skills too**: it previously checked only A2A, and the tool groups carried an empty `covers`, so "the examples cover every feature" had only ever been verified for the sub-agents. The tool list comes from `cdk/lambda/admin-api/tool_consumers.py` (itself generated from the agents' declarations) and the skill list from the directories under `agent/skills/`, so neither is hand-maintained twice.

### Four things for developers

The customer's product has a large developer audience, so four features exist for users who would rather script the agent than converse with it. All four are opt-in; the default path is unchanged.

**1. Delegation progress.** A delegated turn takes ~31s, and the chatbot used to show a motionless "thinking…" for all of it. With `{"stream": true}` the runtime returns SSE, one frame per tool the model calls. Measured on a three-domain request: the first specialist is named at **12.0s**, the answer lands at 44.8s — the user learns what the system is doing 33 seconds earlier.

  The stream carries **tool lifecycle, not prose tokens**, because prose cannot be faster: the model must wait for the tool it just called to return. Measured, the first text delta is at +8.13s while the first token — a tool call — is at +1.88s.

**2. "How this was answered."** Each reply has a collapsed list of the tools that turn actually used. It matters because **a delegated answer and an invented one read identically** — precisely why measuring routing means reading spans rather than reply text. It is built from the progress stream above, so it costs nothing.

**3. Structured output.** `{"responseFormat": "json"}` turns a device state into `{"deviceId": "bedroom-light-1", "power": false, "brightness": 80}` instead of a sentence about brightness. **Format changes, routing does not** — a JSON request still consults the specialist that covers it.

**4. Scenes as code.** Admin Console → Scenarios → **Scenes as Code** exports a user's scenes as JSON and imports them back. Validation runs through **the same code the agent uses** (`scenarios.build_scenario`), so an imported scene cannot store an action the device catalog would refuse. An imported scene is stored as a definition and is not run automatically.

**Also: per-turn feedback.** 👍/👎 under every reply, with an optional reason after a 👎. Each vote carries that turn's delegation trace into the `smarthome-feedback` table, so "which specialist draws the thumbs-down" is directly queryable. This card was **mock data** until 2026-08-11 for a simple reason: the chatbot had no feedback control at all — the only path was the `user-feedback` skill writing JSON files into the container, readable one at a time through Remote Shell and never aggregatable into a figure.

Self-service skill / A2A publishing is the **Skill ERP** site: any confirmed Cognito user can publish, and a curator approves before it reaches the catalog.

### Performance, measured

Every performance claim in this repo has an instrument. Runs are written to
`docs/measurements/`, which is gitignored — a baseline is only comparable against
another from the same deployment, so the archive is local to whoever measured. The
columns are explained in
[`agent-design-principles.md`](docs/agent-design-principles.md):

```bash
./venv/bin/python scripts/measure-baseline.py --repeats 3 --label baseline   # 10 fixed prompts
./venv/bin/python scripts/ab-delegation-brief.py       # A/B: the delegation device brief
./venv/bin/python scripts/ab-parallel-delegation.py    # A/B: parallel delegation
./venv/bin/python scripts/probe-routing.py             # where requests actually routed (spans); --as <email> probes as a test user (password in PROBE_USER_PASSWORD)
./venv/bin/python scripts/check-registry-wiring.py     # all four REGISTRY_ID consumers agree, registry usable
GUARDRAIL_TEST_PASSWORD=... ./venv/bin/python scripts/measure-guardrails.py --email <test user>  # guardrail block rate, false positives, latency
```

What has been done:

| Change | Measured |
|---|---|
| Name the relevant devices in the delegation (so the specialist skips its opening `discover_devices`) | **-1.64s (-10%)**, winning 4/4 A/B pairs |
| Parallel delegation (event loop moved to its own thread) | three-domain request **51.1s → 17.2s (-66%)** |
| Prompt caching on the orchestrator's ~10.5k-token prefix | billed input tokens **29,644 → 9** (live CloudWatch `InputTokenCount`, window total); latency 2% (noise) |
| Delegation progress stream | first visible signal **31s → 12s** |

> **Quote numbers that separate what you own from what you rent.** Of a 24.3s mean turn, about **7.1s is spent inside AgentCore before the container is entered** — ~7s for a session id the runtime has never seen, ~0.4s for a reused one. Reporting total wall time alone credits the platform's cold start to the harness.

### Add Admin Users

Grant a self-registered user access to this console, either way:

- **Console**: Admin Console → Build → **Identity**, find the user and click `Make Admin`.
- **Brand admin** (one brand only): on the same page, `Edit` in the **Brand admin of** column, pick the brands, save. Use a platform account with no brand binding; see [architecture §9.4.4](docs/architecture-and-design.md#944-tiered-administration-platform-and-brand-admins).
- **CLI**:

  ```bash
  aws cognito-idp admin-add-user-to-group \
    --user-pool-id <USER_POOL_ID> \
    --username <EMAIL> \
    --group-name admin
  ```

The user must sign in again for it to take effect — group membership arrives in the idToken's `cognito:groups` claim, so a fresh token is required.

> **Note**: no new user, self-registered or created from the Identity page, gets a per-user tool grant any more: their tools come from their **brand**'s layer (the Identity page picks the brand at creation; self-signup binds the brand of the app client used). Give a user an explicit Allow or Block on **Tool Policy** only when they should differ from their brand, verified per [the admin manual §4.2](docs/admin_manual_管理员使用手册.md).

### Generate test data (simulated users)

Right after deploy the ops dashboard and AgentCore Evaluations are empty — they need real traffic. This script creates a few test users and has them converse with the agent like real users, covering the agent's full feature surface:

```bash
export SIM_USER_PASSWORD='SomeStrong#Pass1'   # must satisfy the Cognito password policy

python3 scripts/simulate-users.py setup       # create + configure 9 personas (idempotent)
python3 scripts/simulate-users.py run         # light tier, 52 turns, ~3.5-5 min (votes included)
python3 scripts/simulate-users.py run --heavy # adds code-interpreter + browser-use
python3 scripts/simulate-users.py run --days-back 45   # spread votes for the 60d/90d views
python3 scripts/simulate-users.py status      # who exists, with what config
python3 scripts/simulate-users.py teardown --yes
```

The nine personas differ in model, tenant mode and scenario mix (including delegation to all eight specialists). They sign in through Cognito and use the **same** bearer-token (idToken) `/invocations` path as the chatbot, so their spans, tokens, sessions and evaluation scores are indistinguishable from real usage, and each files **real** votes afterwards (tagged `source="sim"`). Everything is scoped to the `simuser+` email prefix, so `teardown` cannot delete real users. Wait two or three minutes before checking the dashboard (CloudWatch ingestion lag + 5-minute cache).

**Persona list, flags, what to verify afterwards and troubleshooting**: see [admin manual §10.3](docs/admin_manual_管理员使用手册.md#103-演示前准备生成模拟数据每次演示必做); implementation detail in [`scripts/sim/README.md`](scripts/sim/README.md) and [architecture §9.16](docs/architecture-and-design.md#916-simulated-end-users-test-data-generation).

---

## Local Development

### Device Simulator

```bash
cd device-simulator && npm install && npm start  # http://localhost:3001
```

Create `device-simulator/public/config.js` with deployed values (from `cdk-outputs.json`):
```javascript
window.__CONFIG__ = {
  iotEndpoint: "YOUR_IOT_ENDPOINT",
  region: "us-west-2",
  cognitoIdentityPoolId: "YOUR_IDENTITY_POOL_ID",
  cognitoUserPoolId: "YOUR_USER_POOL_ID",   // required: the Identity Pool no longer issues guest identities
  cognitoClientId: "YOUR_CLIENT_ID"
};
```

### Chatbot

```bash
cd chatbot && npm install && npm start  # http://localhost:3000
```

Create `chatbot/public/config.js`:
```javascript
window.__CONFIG__ = {
  cognitoUserPoolId: "YOUR_USER_POOL_ID",
  cognitoClientId: "YOUR_CLIENT_ID",
  cognitoDomain: "YOUR_DOMAIN",
  cognitoIdentityPoolId: "YOUR_IDENTITY_POOL_ID",  // only for Browser take/release control (UpdateBrowserStream); runtime calls use the idToken
  agentRuntimeArn: "YOUR_RUNTIME_ARN",
  region: "us-west-2"
};
```

### Admin Console

```bash
cd admin-console && npm install && npm start  # http://localhost:3002
```

Create `admin-console/public/config.js`:
```javascript
window.__CONFIG__ = {
  cognitoUserPoolId: "YOUR_USER_POOL_ID",
  cognitoClientId: "YOUR_CLIENT_ID",
  adminApiUrl: "YOUR_ADMIN_API_URL",
  agentRuntimeArn: "YOUR_RUNTIME_ARN",
  region: "us-west-2"
};
```

### Skill ERP

```bash
cd skill-erp && npm install && npm start  # http://localhost:3003
```

Create `skill-erp/public/config.js`:
```javascript
window.__CONFIG__ = {
  cognitoUserPoolId: "YOUR_USER_POOL_ID",
  cognitoClientId: "YOUR_CLIENT_ID",
  erpApiUrl: "YOUR_SKILL_ERP_API_URL",
  region: "us-west-2"
};
```

### Strands Agent

```bash
source venv/bin/activate
export AWS_REGION=us-west-2
export MODEL_ID=us.anthropic.claude-sonnet-4-6   # the default; optional
cd agent && python agent.py  # starts on http://localhost:8080
```

Local smoke test:
```bash
curl http://localhost:8080/ping
curl -X POST http://localhost:8080/invocations \
  -H "Content-Type: application/json" \
  -d '{"prompt": "Turn on the LED matrix to rainbow mode"}'
```

---

## Configuration & Customization

- **Change the LLM**: use Models tab in the admin console for per-user/global override (no redeploy); or edit `agent/agent.py` / set `MODEL_ID` env var for the default (defaults to `us.anthropic.claude-sonnet-4-6`)
- **Change the voice welcome clip**: edit the Polly text/voice in `scripts/setup-agentcore.py`, re-run step 6
- **Custom domain**: add `domainNames` + ACM certificate to the CloudFront distributions in `cdk/lib/smarthome-stack.ts`

---

## Monthly Cost Estimation

Fully AWS Serverless, pay-per-use. Estimates below are for 10K / 100K / 1M Daily Active Users (us-west-2, 2025 pricing).

**Assumptions**: each user averages 10 conversations/day with 1 LLM call + 1.5 tool calls + 0.3 KB queries; LLM is Kimi K2.5 (~800 input tokens, ~200 output. **This estimate is priced on Kimi; the default model is now Claude Sonnet 4.6, which costs more — these figures have not been recomputed, so do not quote them without converting**); KB has 1,000 docs (~500MB), synced 4x/month; roughly 2 of every 10 conversations use Nova Sonic voice mode.

| Module | Service | 10K DAU | 100K DAU | 1M DAU |
|--------|---------|---------|----------|--------|
| **AI Agent** | AgentCore Runtime | ~$150 | ~$1,500 | ~$15,000 |
| **Text LLM** | Bedrock (Kimi K2.5) | ~$80 | ~$800 | ~$8,000 |
| **Voice bi-di stream** | Bedrock (Nova Sonic) | ~$50 | ~$500 | ~$5,000 |
| **Tool Routing** | AgentCore Gateway | ~$15 | ~$150 | ~$1,500 |
| **Policy Engine** | AgentCore Policy Engine | ~$5 | ~$50 | ~$500 |
| **Long-term Memory** | AgentCore Memory | ~$20 | ~$200 | ~$2,000 |
| **KB Retrieval** | Bedrock KB (Retrieve) | ~$10 | ~$100 | ~$1,000 |
| **Vector Embedding** | Bedrock (Cohere Embed) | ~$2 | ~$2 | ~$2 |
| **Vector Store** | S3 Vectors | <$1 | ~$5 | ~$50 |
| **Device control / Admin API / other Lambda** | Lambda + API Gateway | ~$5 | ~$40 | ~$400 |
| **Authentication** | Cognito (first 50K MAU free) | $0 | ~$250 | ~$4,500 |
| **Frontend hosting / Data storage** | S3 + CloudFront + DynamoDB | ~$10 | ~$70 | ~$600 |
| **Quality Evaluation** | AgentCore Evaluator | ~$10 | ~$100 | ~$1,000 |
| | **Monthly Total** | **~$358** | **~$3,767** | **~$39,552** |
| | **Per User / Month** | **~$0.036** | **~$0.038** | **~$0.040** |

**Serverless advantages**: zero ops, zero idle cost, linear scaling, decreasing per-user cost at scale. **S3 Vectors** is fully pay-per-vector with no floor; at 10K DAU the vector store costs under $1/month. The previous setup used OpenSearch Serverless (~$350/month minimum).

> These are estimates. Use the [AWS Pricing Calculator](https://calculator.aws/) for precise numbers.

---

## Teardown

**Order matters:** AgentCore resources must be destroyed before the CDK stack.

```bash
source venv/bin/activate

# 1. Tear down AgentCore first (Gateway, Target, Runtime, Memory)
python3 scripts/teardown-agentcore.py

# 2. Then destroy CDK stack
cd cdk && npx cdk destroy --all --force
```

The teardown script only deletes resources tracked in `agentcore-state.json`.

---

## Troubleshooting

### Deployment

- **`agentcore CLI not found`** → `npm install -g @aws/agentcore` (**not** a pip package; see [Prerequisites](#prerequisites))
- **`agentcore deploy fails: Target not found in aws-targets.json`** → setup script seeds this; if running manually, create `[{"name": "default", "region": "us-west-2", "account": "YOUR_ACCOUNT_ID"}]`
- **`CDK synth fails: pyproject.toml not found`** → `agent/pyproject.toml` must exist (included in repo)
- **`Bedrock Model Access Denied`** → request access to the current default model (Claude Sonnet 4.6) + Nova Sonic in the Bedrock console; if you changed models, request that one
- **`@aws-sdk/client-bedrockagentcorecontrol does not exist`** → expected; AgentCore resources are created by the `agentcore` CLI (step 6), not by CDK directly
- **Teardown fails `Gateway has targets associated`** → the teardown script handles order; manually: `aws cloudformation delete-stack --stack-name AgentCore-smarthome-default`
- **`create_registry failed: ServiceQuotaExceededException ... maximum number of registries (5)`** → the account is at the AWS Agent Registry default quota (5). If a registry named `SmartHomeSkillsRegistry` already exists the deploy script reuses it automatically; otherwise request a quota increase in AWS Service Quotas or delete an unused registry.
- **`boto3 ... is below the required 1.43.67`** → venv boto3 is too old. 1.43.67 is the first release carrying the `agent-registry` and `agent-registry-control` services that AWS Agent Registry moved to when it went GA on 2026-08-06. Re-run `scripts/01-install-deps.sh` (which upgrades boto3) or `pip install --upgrade boto3`.
- **No A2A agents to grant in Build → SubAgent Policy (or only 3)** → run `./venv/bin/python scripts/check-registry-wiring.py` (compares the four `REGISTRY_ID` consumers and confirms the registry is READY with approved records). The usual cause is an id from the **legacy `bedrock-agentcore` namespace** — the same id 404s in the other namespace, so a `GetRegistry` failure alone does not prove the id is dead. Fix by re-running `scripts/setup-agentcore.py` and forcing a cold start; details in [Admin Manual §11.11](docs/admin_manual_管理员使用手册.md#11-其他重要事项).
- **Skill ERP records stuck in `DRAFT`** → `SubmitRegistryRecordForApproval` was called while the record was still `CREATING`. The current Lambda polls `GetRegistryRecord` until the record leaves `CREATING` before submitting — just push the latest code (re-run `scripts/04-cdk-deploy.sh` or `aws lambda update-function-code`).
- **⚠️ After a `cdk deploy`: no gateway tools in Tool Policy / Optimization rejects a sub-agent / `/optimization/*` returns ConfigurationError** → the env vars `setup-agentcore.py` patches into the admin Lambda were reset (only a deploy that **changes the CDK-declared environment** triggers it, code-only deploys do not; `REGISTRY_ID` comes back as `PLACEHOLDER`, so verify by name and value, never by count). Fix: re-run `python scripts/setup-agentcore.py`, then `cd a2a-agent-registry && python deploy.py --only patch-text-agent`, and `scripts/check-registry-wiring.py` must exit 0. Prevention, verification commands and the symptom table: [Admin Manual §11.8](docs/admin_manual_管理员使用手册.md#11-其他重要事项).

### Frontend

- **Device simulator MQTT fails** → browser console: check Cognito Identity Pool ID, IoT endpoint, IAM role. Sign-in is required (the Identity Pool no longer issues guest identities), and the authenticated role allows only client ids `<sub>-*` and topics `smarthome/<sub>/*`, so another client-id prefix or another user's topics are refused by design
- **Chatbot 401 / 403 / every turn says "sign in again"** → the runtime is CUSTOM_JWT, so IAM is not involved: verify that `cognitoClientId` in `config.js` is in the runtime's `allowedAudience` and that `agentRuntimeArn` is right; then that the runtime is still CUSTOM_JWT with `Authorization` allowlisted — after a bare `agentcore deploy`, run `scripts/restore-text-runtime-config.py`, which reads it back and fails if not. `Authorization method mismatch` means some caller is still using SigV4
- **Voice mode closes right after connect** → close code 4401: the token failed the container's check or the session belongs to another user; sign in again. Close code 1006: the upgrade was refused at the edge (the browser gets no status), usually an expired token or a voice runtime that is not CUSTOM_JWT — run `scripts/restore-text-runtime-config.py --voice`
- **Voice session connects but no audio from Nova Sonic** → DevTools → Network → `/ws` row → Messages. If `bidi_audio_stream` frames are arriving the server is fine; usually the browser `AudioContext` is still locked — click anywhere on the page (browser autoplay policy) and retry
- **Welcome clip silent** → typically leftover warm containers with stale code after a redeploy; `scripts/setup-agentcore.py` auto-stops DynamoDB-tracked sessions, but users connected **before** the deploy should simply log in again

### Admin Console

- **`Access Denied`** → logged-in user must belong to the `admin` Cognito group, or to a `brand-admin-<id>` group of an active brand; sign in again after being made one
- **Admin API returns 403 `Forbidden: admin group required`** → same — JWT `cognito:groups` claim must contain `admin` (or an active brand's `brand-admin-<id>`)
- **Admin API returns 403 `Forbidden for a brand administrator: ...`** → a brand admin reached a platform-only route (registry, optimization, quota and budget, platform-layer writes, ...) or another brand; expected
- **Skills not loading** → check `SKILLS_TABLE_NAME` env var on the AgentCore Runtime + DynamoDB permissions; hard-refresh the chatbot (`Ctrl+Shift+R`) to drop stale bundle. (Sessions showing user = "default" used to belong here: that was the fallback identity when the body carried no `userId`. Identity now comes only from the verified token and a request without one is refused, so `default` no longer appears.)

---

## Documentation

| Document | Covers |
|----------|--------|
| This README | Deployment, usage, local dev, cost estimation, troubleshooting |
| [`docs/architecture-and-design.md`](docs/architecture-and-design.md) | Architecture diagrams, component design, authentication model, voice-mode implementation details, **A2A identity forwarding and server-side skill enforcement**, **after-sales support and human handoff (Amazon Connect)**, **scene orchestration (saved scenes, not run automatically)**, **the Agents fleet page**, AgentCore CLI quirks, ops-dashboard and test-data design, API reference, MQTT schemas, technology choices |
| [`docs/admin_manual_管理员使用手册.md`](docs/admin_manual_管理员使用手册.md) | Administrator runbook (Chinese): deploy loop, identity, **brand admins (tiered administration)**, permission management incl. grant verification and tool blast radius, **gateway content guardrails**, **after-sales support and the Amazon Connect hand-off**, quality evaluation, prompt optimization, skill approval pipeline, **the Agents fleet and per-agent prompts**, **scenes and saved scenes**, session debugging, ops dashboard, the `cdk deploy` env-var trap |
| [`docs/agent-design-principles.md`](docs/agent-design-principles.md) | **Agent design principles** — Harness design, context engineering, prompt design. Every entry cites the code (`file:line`) and the number or bug that produced it; where a measurement contradicted the expectation, the expectation is named |
| [`scripts/sim/README.md`](scripts/sim/README.md) | Simulated-users script: persona configuration, coverage, safety boundary, known gotchas |

---

## Security

See [CONTRIBUTING](CONTRIBUTING.md#security-issue-notifications) for more information.

## License

This library is licensed under the MIT-0 License. See the LICENSE file.
