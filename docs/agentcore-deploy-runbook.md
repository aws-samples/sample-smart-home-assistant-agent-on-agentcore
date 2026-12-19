# AgentCore 部署演示操作手册 — Sub-Agent 与 Skill

两条独立的演示链路, 都从本地出发, 终点都是 Admin Console 里可见、可授权:

| | Flow A — A2A Sub-Agent | Flow B — Skill |
| --- | --- | --- |
| 交付物 | 一个跑在 AgentCore Runtime 上的专家 agent | 一份编排 agent 加载的指令文档 |
| 本地能做什么 | 起 A2A server, 真实对话调试 | 写 / 校验 `SKILL.md` |
| 要不要构建镜像 | 要 (CodeBuild, 5–10 分钟) | **不要** |
| 注册对象 | Registry `AGENT` 记录 (AgentCard) | Registry `SKILL` 记录 (`agentSkillsDefinition`) |
| 生效方式 | 给用户授权 → Cognito group / token claim → 下次登录 | 从 Registry 导入到 DynamoDB → 下次调用 |
| 演示时长 | 约 20 分钟 (含构建等待) | 约 5 分钟 |
| 代码包 | `logs/agentcore-deploy-demo/demo-agent-air-quality/` | `logs/agentcore-deploy-demo/demo-skill-indoor-air-report/` |

两个代码包各自有独立的 README(更细的分步说明), 本文是**串起来讲**的操作流程 +
判断依据 + 排错表。

> **2026-08-15 第二版:接口面收窄到三样。** 一个 A2A 团队和平台之间现在只有三个接口 ——
> 你的入站 endpoint、你的 AgentCard 记录、我们的审批+授权。其余全部从记录推导。
> 这一版消除的耦合:
> - **加 skill 不再需要重部署 runtime**(门口收成一个稳定的 agent 级 group,见 A2)
> - **不用再手抄任何配置** —— Admin Console → 集成注册中心 → A2A 代理 → **「平台契约」**
>   按钮给出机器可读的 manifest,由执行规则的同一份代码生成
> - **合规检查变成审批门**(A5.5):不合规批不过去,纠错回路留在 agent 团队那边
> - **gateway target 与 Dashboard 白名单从 Registry 收敛** —— 不用再找平台团队加配置
>
> **2026-08-15 第一版新增/修改了四处, 演示时值得单独讲:**
> 1. **A5.5 authorizer 一致性检查** —— 注册让你被发现, 你自己的 authorizer 决定谁能调你。
>    这是"任何人都能接进来"这句话唯一还需要知道本部署配置的地方, 现在有明文契约 +
>    生成器 + 控制台标红。
> 2. **A6 全局授权不再落 membership** —— 由 pre-token-generation trigger 在发 token 时注入
>    `cognito:groups`。原因是 Cognito 那条 25 RPS 不可调的写配额。
> 3. **A8 非 APPROVED 现在是真的调不动**, 且升版有**重新审批宽限期**, 所以升版是停机而不是
>    丢授权。
> 4. **A7 主 Agent 的 session id 会跨 A2A 传到子 Agent**, 于是一次 turn 的 token 可以跨委派
>    加总 —— 以前做不到。
>
> 另外: 本部署的子 Agent 都挂在一个专用的 **A2A Gateway**(`smarthome-a2a-gw`)后面, 并且
> **只能经它调用**: 编排器发出的是换给这个网关的 token, 子 Agent 的门只认网关再换出来的
> token。卡的 url 要是 `{gatewayUrl}/{target}`; 用自己的 runtime URL 注册的卡能注册、不能被
> 委派。target 由控制台的网关对账(`?action=a2a-gateway-reconcile`)或
> `scripts/setup-a2a-gateway.py` 建立, 新建的 target 一律做令牌交换。

> **先说清楚一件事: AgentCore CLI 没有 registry 子命令。**
> `agentcore --help` 里没有任何 registry 相关命令(0.26 / 0.27 如此, 1.7.0 仍然如此)。
> Registry 在 2026-08-06 GA 时搬到了 `agent-registry-control`, 旧的 `bedrock-agentcore`
> 命名空间 2026-09-17 之后不再提供 Registry。
> 所以: **Runtime 部署用 CLI(`agentcore create` / `deploy`), Registry 注册用脚本
> (boto3 打 GA 接口)** —— 就是两个包里的 `register_record.py` / `publish_skill.py`。
> 演示时按这个说法讲, 比说"用 CLI 注册"准确。

---

## 0. 环境准备 (演示前 10 分钟做完)

> **代码包不在 git 里。** `logs/` 已被 gitignore,下文的 `logs/agentcore-deploy-demo/...`
> 两个包需要先在**仓库根目录**刷新一遍:
>
> ```bash
> # 在仓库根目录执行
> ./venv/bin/python scripts/export-deploy-demo.py           # 刷新 logs/agentcore-deploy-demo/ 与 logs/agentcore-deploy-demo.tar.gz
> ./venv/bin/python scripts/export-deploy-demo.py --check   # 只报告漂移, 不写文件
> ```
>
> 它把仓库里的共享代码(`a2a-agent-registry/common/`、`shared/memory_actor.py`、
> `shared/config_layers.py`、`shared/agent_registry.py`)和两个包的 `demo-config.json`(来自 `cdk-outputs.json` +
> `agentcore-state.json`)重新拷进包里。**demo 专属代码(`main.py`、`register_record.py`、
> `publish_skill.py` 等)只存在于包里**:目录不存在时脚本会直接退出并提示先解开
> `logs/agentcore-deploy-demo.tar.gz`,缺文件时拒绝写出。
>
> 下文所有 `cd logs/agentcore-deploy-demo/...` 都是**相对仓库根目录**;本文也会被拷进包根
> (`logs/agentcore-deploy-demo/agentcore-deploy-runbook.md`),从那里读时去掉
> `logs/agentcore-deploy-demo/` 前缀即可。

```bash
# 1) CLI 与依赖
agentcore --version                 # 期望 >= 1.7.0
npm install -g @aws/agentcore@latest  # 需要升级时
pip install -r requirements.txt     # 在两个包各自目录里

# 2) 凭据与区域
aws sts get-caller-identity
aws configure get region            # 应为 us-west-2

# 3) boto3 是否认得 GA 的 Registry 命名空间 —— 最常见的第一个坑
python3 -c "import boto3;print('agent-registry-control' in boto3.Session().get_available_services())"
# False 就升级: pip install -U 'boto3>=1.43.67'

# 4) 两个包的配置是否指向同一套环境(在仓库根目录执行;
#    agent 包多出 userPool / chatbotUrl 几个字段, 其余共同字段应一致)
cat logs/agentcore-deploy-demo/demo-agent-air-quality/demo-config.json \
    logs/agentcore-deploy-demo/demo-skill-indoor-air-report/demo-config.json
```

演示前的健康检查(确认基座是活的):

```bash
cd logs/agentcore-deploy-demo/demo-skill-indoor-air-report   # 相对仓库根目录
python publish_skill.py --list      # 列出 registry 里所有 SKILL 记录(任意状态)
```

其中应至少有 9 条 `APPROVED` 的内建 skill(`agent/skills/` 下每个目录一条,由
`scripts/publish-builtin-skills.py` 发布);Skill ERP 发布过的记录(任意状态)也会出现,
所以总数通常比 9 多(2026-08-14 的基线是 10 条 SKILL 记录)。

能列出来说明: 凭据、区域、registryId、boto3 版本四件事全对。这一条命令是整场演示
最省时间的前置检查。

**基座的主 Agent 要是刚改过代码**, 先按这个顺序部署完再开始演示(每一步为什么不能省, 见
[管理员手册 §2.5](admin_manual_管理员使用手册.md#2-agent-代码快速部署)):

```bash
# 在仓库根目录执行
./venv/bin/python scripts/sync-agent-code.py                       # 先同步, 否则部署的是旧拷贝
(cd .agentcore-project/smarthome && agentcore deploy)
./venv/bin/python scripts/restore-text-runtime-config.py            # env + CUSTOM_JWT + Authorization 白名单, 回读校验
./venv/bin/python scripts/restore-text-runtime-config.py --bundles  # A/B bundles 分支镜像主 runtime(同一份 CodeZip)
./venv/bin/python scripts/restore-text-runtime-config.py --voice    # 语音 runtime 跑的就是文本 runtime 的 CodeZip
```

**不要**在 `.agentcore-project/voice-workdir/` 里跑 `agentcore deploy`: 那个项目的模板和线上的语音
runtime 不一致, 在那里 deploy 会把代码包、生命周期和协议配置改成项目里声明的值(`agentcore migrate`
的计划里写着 first deploy updates `AgentRuntimeArtifact`、`LifecycleConfiguration`、
`ProtocolConfiguration`)。没迁移过的旧项目更糟: 被旧版 CLI 改写成了 `harnesses`, deploy 可能把 runtime 删掉。三条 restore 任何一条回读不到
CUSTOM_JWT 都会非零退出 —— 这时 chatbot 每一轮都会被拒, 别开始演示。

**2026-10-02 那一轮改动(配置分三层 + token 里折叠成 `a2a-<card>.*`)的部署顺序不能反:**

```bash
# 在仓库根目录执行
# 1. 先部署读 claim 的一方, 它们要先认得 a2a-<card>.*
./venv/bin/python a2a-agent-registry/deploy.py --skip registry   # 8 个子 Agent; 跳过 registry 步骤, 它会把卡的 url 改回 runtime 并把 APPROVED 打回待审批
#    主 Agent: 上面那 5 条(sync-agent-code + agentcore deploy + 3 条 restore)
# 2. 再部署 CDK: pre-token(三层 + 折叠)、admin API(三层 + GET /brands)、user-init(不再写工具授权)、控制台品牌页
bash scripts/02-build-frontends.sh && bash scripts/04-cdk-deploy.sh
# 3. admin API 上线之后再迁移工具授权: 先看报告, 确认没有人的权限会变, 再写
./venv/bin/python scripts/migrate-tool-grants-to-layers.py            # 只出报告(--verbose 列出每个用户)
./venv/bin/python scripts/migrate-tool-grants-to-layers.py --apply
```

顺序反了会怎样: pre-token 先上线, 被授了某个子 Agent **全部** skill 的用户, token 里就只剩 `a2a-<card>` 和
`a2a-<card>.*`, 还没更新的容器按字面比对 skill, 一个也认不出, 把他们全拒掉; 旧编排器也不会给他们注册
`a2a_*` 工具。之前照本手册部署过 demo agent 的, 第 1 步也要先跑 `scripts/export-deploy-demo.py` 刷新代码包
(包里的 `common/` 要带上展开 `.*` 的那版), 再重跑 Flow A 的 `deploy_runtime.py`。迁移必须等新 admin API 上线: 旧的 admin API(每次保存)和旧的 user-init(每次注册)都只按用户行重建
工具策略, 会把刚写好的品牌 permit 和屏蔽一起抹掉。迁移脚本做什么、为什么不改变任何人的权限, 见
[管理员手册 §4.1](admin_manual_管理员使用手册.md#41-cedar--policy-engine-enforce-模式)。

**2026-10-02 第二轮改动(品牌数据: KB 按 sub 归属并分平台 / 品牌 / 用户三种范围、按品牌的设备目录、用量按品牌归因、
品牌配额)用的部署顺序:**

```bash
# 在仓库根目录执行
# 1. CDK: kb-query 与三个设备 Lambda(读品牌绑定)、admin API(KB 范围、PUT /brands、仪表盘按品牌)、
#    user-init(不再建 KB 目录)、IAM(速率限制、设备 Lambda 读 skills 表)、控制台
bash scripts/02-build-frontends.sh && bash scripts/04-cdk-deploy.sh
# 2. 新 kb-query 上线之后迁移 KB 文档: __shared__/ -> platform/, <email>/ -> users/<sub>/
./venv/bin/python scripts/migrate-kb-docs-to-scopes.py           # 只出报告
./venv/bin/python scripts/migrate-kb-docs-to-scopes.py --apply   # 写, 最后跑一次同步并等它结束
# 3. KB 的 forbid 换成 principal.id, 并推送更新后的工具描述(先 schema 后 forbid)
./venv/bin/python scripts/setup-agentcore.py --only-tool-binding
# 4. 主 Agent(上面那 5 条: sync-agent-code + agentcore deploy + 3 条 restore) + 8 个子 Agent
./venv/bin/python a2a-agent-registry/deploy.py --skip registry
# 5. 品牌注册表写 deviceIds(只在没有时写种子值), 并发布进 chatbot 和模拟器的 config.js
./venv/bin/python scripts/setup-brands.py            # 只出报告
./venv/bin/python scripts/setup-brands.py --apply
```

- 第 2 步不能早于第 1 步: 旧 kb-query 只认旧 sidecar, 先挪文档会让所有文档在部署前都查不到。迁移报告里
  `unresolved` / `ambiguous`(邮箱对应不到用户, 或跨品牌对应到多个用户)的文档原地保留, 控制台 KB 页显示为"未迁移"。
- 第 3、4 步连着做: 两步之间, 还没更新的 Agent 传给 KB 的 `user_id` 不是 sub(语音和知识问答子 Agent 传 email),
  会被新的 forbid 拒掉; 反过来先做第 4 步, 新 Agent 传的 sub 又会被旧的 email forbid 拒掉。
- KB 还在旧索引 `smarthome-kb-index` 上的部署, 另外跑一次 `./venv/bin/python scripts/rebuild-kb-index.py`
  (先报告, 再 `--apply`)。完整的 `setup-agentcore.py` 会沿用已有的 S3_VECTORS KB, 不会换索引。脚本同名重建 KB、
  更新 `__kb_config__` / admin Lambda 的 `KB_ID` / `agentcore-state.json`, 跑一次同步, 有文档没索引成功就非零退出;
  已经在 `smarthome-kb-index-v2` 上时直接返回。旧索引保留, 新索引能正常回答之后再删。
- 在 config.js 改成 no-cache 之前就缓存过它的浏览器要强制刷新一次(Ctrl+Shift+R / Cmd+Shift+R), 否则还是旧的品牌
  列表和设备列表。以后在控制台 **品牌 → 设备** 改了设备列表, 要再跑一次 `setup-brands.py --apply` 模拟器才会跟上
  (设备 Lambda 约 1 分钟内自己生效)。
- 验证: AWS-B 的用户问"我有哪些设备"应得到 8 个, 让它开烤箱应回未知设备, AWS-B 的模拟器显示 8 个设备; 在 KB 页给
  某个品牌传一份文档并同步, 只有该品牌的用户能查到。各项机制见
  [管理员手册 §4.6 / §11.1](admin_manual_管理员使用手册.md#46-品牌数据设备配额与预算2026-10-02-起)。

**2026-10-02 第三轮改动(品牌管理员, 分级管理)只动 admin API 和控制台:**

```bash
# 在仓库根目录执行
# 1. CDK: admin API(admin_roles.py 的品牌路由白名单、set-brand-admin、用户列表的 adminRole / adminBrands、
#    仪表盘的 for_brand_admin)、控制台(按角色收窄导航和下拉、Identity 页的"品牌管理员"列)
bash scripts/02-build-frontends.sh && bash scripts/04-cdk-deploy.sh
# 2. 设品牌管理员: 控制台 Build → Identity → "品牌管理员"列 → 编辑, 或
#    POST /users {"action": "set-brand-admin", "userId": "<sub|email>", "brands": ["aws-b"]}
```

- admin Lambda 已有的 Cognito 权限(`CreateGroup`、`ListUsersInGroup`、`AdminAddUserToGroup` /
  `AdminRemoveUserFromGroup`)够用, 这一轮不改 IAM。
- 品牌管理员用**未绑定品牌**的平台账号: 绑定到别的品牌的账号经平台 app client(AWS-A 的)登录控制台会被
  pre-authentication 拒掉。系统不强制这一点, `setup-brands.py` 也不给 `brand-admin-*` 组成员写绑定。
- 角色在 token 里, 设完要**重新登录**才生效。
- 验证: 以品牌管理员登录, 左侧导航只剩白名单页面, Identity 只列本品牌用户, Integration Registry 和 Optimization
  不出现; 用他的 token 调 `GET /registry/records` 应得 403 `{"role": "brand-admin", ...}`, `GET /dashboard?brand=<别的品牌>`
  应返回他自己的品牌且带 `omittedPanels`。机制见
  [管理员手册 §3.4](admin_manual_管理员使用手册.md#34-品牌管理员分级管理2026-10-02-起)。

**2026-10-02 第四轮改动(Guardrail 策略)不部署代码, 只在三个 Gateway 的 Policy Engine 上写策略。永远先 LOG_ONLY:**

```bash
# 在仓库根目录执行
# 1. 先看报告: 三个 Gateway、各自的 engine、共用的执行角色, 以及每条策略会 create / update 什么
./venv/bin/python scripts/apply-guardrails.py
# 2. 写成 LOG_ONLY(默认), 给执行角色加内联策略 GuardrailChecks, 并打开 APPLICATION_LOGS 投递(30 天)
./venv/bin/python scripts/apply-guardrails.py --apply --logs
# 3. 以测试用户测一遍, 再到工具 Gateway 的 APPLICATION_LOGS 里看 guardrailFindings / wouldFlipDecision
GUARDRAIL_TEST_PASSWORD=... ./venv/bin/python scripts/measure-guardrails.py --email <测试用户>
# 4. 逐条切 ACTIVE: KB 三条与 A2A 八条(名字照第 1 步的报告); WebSearch 两条保持 LOG_ONLY
./venv/bin/python scripts/apply-guardrails.py --apply --mode ACTIVE \
    --only KB_Input_PromptAttack,KB_Output_PromptAttack,KB_Output_Secrets,A2A_In_<target>,...
# 5. 再测判定, 并确认真实委派没被误拦(以测试用户探测, 不需要管理员密码; 该用户要有子 Agent 授权, 品牌用户默认都有)
GUARDRAIL_TEST_PASSWORD=... ./venv/bin/python scripts/measure-guardrails.py --email <测试用户> --a2a
PROBE_USER_PASSWORD=... ./venv/bin/python scripts/probe-routing.py --as <测试用户>
```

- 第 2 步不能跳: 内容路径在建策略时不校验, 评估时对不上就按拒绝处理, 一条写错的 ACTIVE 策略会拒掉(出站的是扣下)这个工具的每一次调用。
- **重跑恢复的是已定的模式。** 每条护栏的目标模式记在 `scripts/guardrail_policies.py`(`Guardrail.mode`: KB 三条与 A2A 八条为 ACTIVE, WebSearch 两条为 LOG_ONLY), 不带 `--mode` 的 `--apply` 按它恢复;
  `--mode` 只用于临时覆盖(如先 LOG_ONLY 观察), 测完要把结论写回 `mode`。
- A2A Gateway 的 target 是 HTTP, **完全不记**策略评估, LOG_ONLY 在那里看不见: 这几条只能短暂切 ACTIVE, 用 `--a2a` 和
  `probe-routing.py` 验证, 有误拦就退回 LOG_ONLY。
- 出站那两行要先在测试用户自己的 KB 范围里放两份测试文档(一份夹带注入指令, 一份带示例密钥和测试卡号), 测完删掉。
- A2A 的策略按 Gateway 上 `A2ADelegationPermit` 列出的 `<target>___POST:/` 逐条生成, 新的 target 进了这条 permit 之后
  要再跑一次才会有它的那条。
- ⚠️ `--logs` 打开的日志里有**完整的请求和响应正文**(用户的提问、知识库返回的文档原文)。
- 2026-10-02 的实测结果、策略清单和规则见
  [管理员手册 §4.7](admin_manual_管理员使用手册.md#47-内容护栏gateway-上的-guardrail-策略2026-10-02-起)。

下文用到的 `$ID_TOKEN` 是**管理员**的 idToken。管理员密码由 Secrets Manager 生成
(`smarthome/admin-password`), 不在 `cdk-outputs.json` 里; 用仓库里的 helper 取 token, 密码不会经过
shell 或终端输出:

```bash
# 在仓库根目录执行; 需要能读这个 secret 的 AWS 凭证(或先 export SMARTHOME_ADMIN_PASSWORD)
ID_TOKEN=$(./venv/bin/python -c "import json,sys; sys.path.insert(0,'scripts'); \
import admin_credentials as a; o=json.load(open('cdk-outputs.json')); print(a.admin_id_token(o[next(iter(o))]))")
```

---

## Flow A — A2A Sub-Agent 部署流程

工作目录: `logs/agentcore-deploy-demo/demo-agent-air-quality/`(相对仓库根目录)。演示的 agent 是 `air-quality-agent`
(室内空气质量顾问, prompt-only)。

### A1. 本地调试 (2 分钟)

```bash
# 终端 1
AWS_REGION=us-west-2 python main.py
# 终端 2
AWS_REGION=us-west-2 python invoke_local.py
```

**要指给观众看的三行**:

```
INFO:common.server:A2A agent air-quality-agent ready — skills=['filter_advice', 'ventilation_plan'] tools=none
card.skills : ['ventilation_plan', 'filter_advice']
marker ⟦A2A:air-quality⟧ present: True
```

分别证明: 容器启动时就读定了自己的 skill 清单 / AgentCard 对外可解析 /
回复带路由 marker(上层用它确认真的路由到了这个专家)。

顺手演示权限闸门 —— 这一条比正向调用更有说服力:

```bash
python invoke_local.py --no-skills
# Request refused: X-A2A-Allowed-Skills is missing or empty — this agent requires an explicit skill grant.
```

讲法: **不带授权的请求被拒, 而不是被放行**。缺省不能比显式授权更宽松。

改 `air-quality/system_prompt.md` 后重启 `main.py` 就能看到效果 —— 本地这一圈的价值
就是把提示词和 card 调稳了再去构建镜像, 省掉每次 5–10 分钟的 CodeBuild。

### A2. 用 agentcore CLI 部署到 Runtime (5–10 分钟)

```bash
python deploy_runtime.py --dry-run    # 先展示将要写入的 env 和 authorizer
python deploy_runtime.py
```

三步, 讲清第三步为什么存在:

1. `agentcore create --name sha2aair --template empty --skip-git`, 再
   `agentcore add runtime --name sha2aair --language python --protocol A2A`
   —— 生成 CLI 项目, 把本包代码放进 code root(`app/sha2aair/`)。
   (CLI 1.x 的写法。0.26 是一条 `agentcore create --protocol A2A --framework Strands
   --model-provider Bedrock --memory none --build CodeZip --language Python`; 这些
   参数 1.x 已经没有了。)
2. `agentcore deploy` —— CodeBuild 构建 + CloudFormation 建 Runtime。
   **本地不需要 Docker**。(1.x 没有 `-y` / `--verbose`; 脚本里关掉 stdin 即可非交互。)
3. `UpdateAgentRuntime` 补三样 CLI 不管的东西: 自定义 env、CUSTOM_JWT authorizer
   (带 grant claim 校验)、request header allowlist。

**第三步是这条链路里最容易被跳过、也最致命的一步。** 只跑到第 2 步的 Runtime 是
"看起来部署好了其实是坏的": 没有 authorizer 去校验授权、没有 `COGNITO_*` 去验签
转发来的用户 token、边缘还会在容器看到之前**静默丢掉** `Authorization` 头 ——
平台说通过、容器说拒绝, 读起来像容器的 bug。

授权模型(一句话讲完):

```
门口 (Runtime authorizer)  CONTAINS_ANY ["a2a-air-quality-agent"]
                           ← 一个 group, agent 生命周期内不变。没授权的连容器都进不去
容器内 (common/server.py)  从同一个已验签 claim 读 a2a-air-quality-agent.<skill>,
                           或 a2a-air-quality-agent.*(两个 skill 都授了时, token 里折叠成这一个)
                           ← 推出"授了哪几个 skill"
```

**`card.json` 里加 skill 不需要重跑 `deploy_runtime.py`;改 `card.json` 的 `name` 需要**
(group 名按卡名编, 改名对每个执行点都是一个新 agent, 旧授权不会跟过去)。为什么门口只认一个
agent 级 group、`CONTAINS_ANY` 没有通配符意味着什么, 见接入契约
[§3.1 两层授权](a2a-agent-onboarding.md#31-两层授权读同一个-claim-的不同部分)。

### A3. 注册到 Registry, 用新 version (1 分钟)

```bash
python register_record.py --dry-run                 # 展示将要提交的完整 AgentCard
python register_record.py --record-version 0.1.0
```

得到 `recordId` 和 `status: PENDING_APPROVAL`。

### A4. 审批 (1 分钟)

AWS Console → Bedrock AgentCore → **Registry** → 选 registry → 选
`air-quality-agent` → **Approve**。

演示图快的话(**绕过审批闸门, 生产禁用**):

```bash
python register_record.py --record-version 0.1.0 --approve
```

### A5. Admin Console 里看到 (1 分钟)

**探索 → 集成注册中心 → A2A 代理** —— 出现 `air-quality-agent`, 版本 `0.1.0`。

没出现就先查状态: 这个页面只列 `APPROVED`。

### A5.5 核对 authorizer 与卡是否一致 (1 分钟, 2026-08-15 新增)

**这一步是整条流程里最容易被跳过、也最容易静默出错的一步。** 注册只让 agent **被发现**;
**能不能被调用**由它自己 Runtime 的 authorizer 决定, 而 authorizer 配错在两个方向上都是静默的
(太松: 谁都能调; 太紧: 已授权的人被 401) —— 两种情况下状态列都显示 `approved`。
两个方向的症状表见接入契约 [§3.3](a2a-agent-onboarding.md#33-两个方向的静默失败)。

演示时看 A2A Agents 页的 **`Authorizer` 列**:

- `Matches card` —— 一致
- `Too permissive`(红)—— 有人能调到他不该调的
- `Callers refused`(黄)—— 已授权的人被拒

抽屉里列出具体 finding 和修复命令。也可以直接调:

```bash
curl -s -H "Authorization: $ID_TOKEN" \
  "$ADMIN_API/registry/records?action=a2a-conformance" | jq '.records[] | {name, conformant, severity}'
```

`deploy_runtime.py` 本身就是按契约生成 authorizer 的, 所以照本手册走出来的 agent 天然一致。
别人自己部署的 runtime 用这个打印应有配置(和检查用的是同一个函数, 不会分叉):

```bash
# 在仓库根目录执行(scripts/ 在仓库里, card.json 在代码包里)
./venv/bin/python scripts/a2a-authorizer-contract.py \
  --card logs/agentcore-deploy-demo/demo-agent-air-quality/air-quality/card.json
./venv/bin/python scripts/a2a-authorizer-contract.py --record-id <recordId> --format cli
```

**这不只是报告 —— 它是审批门。** `open` / `closed` 两类不合规的 AGENT 记录批不过去
(审批返回 409 并附上 finding 和要跑的命令), `info` 放行只报告; 平台管理员可以
`?force=true` 强批并在 `statusReason` 留痕。2026-10-02 起, authorizer 列 per-skill group 而不是门口 group
(`claim-skill-groups-only`)从 `info` 升为 `closed`: 授了全部 skill 的用户 token 里只有 `.*`, 会在门口被拒。
严重度表与 `info` 为什么不拦, 见接入契约
[§5 审批门](a2a-agent-onboarding.md#5-系统怎么检查你--而且这是审批门)。

**加 skill 之后不再需要重跑这一步**(见 A2)。改卡名才需要。

第三方接入的完整契约见 [`a2a-agent-onboarding.md`](a2a-agent-onboarding.md),里面第一步就是从
Admin Console 的 **「平台契约」** 按钮复制 manifest,而不是手抄任何值。

### A6. 授权给用户 (2 分钟)

**构建 → 子 Agent 策略**(`#/subAgentPolicy`)→ **范围**选用户(或「全局默认(所有用户)」)→
展开 `air-quality-agent` → 勾 `ventilation_plan` → **保存授权**。
(2026-08-12 起 A2A 授权从「工具策略 → 管理权限」里搬出来成了独立页面。)
要给**一个品牌的所有用户**授权, 在 **构建 → 品牌 → 子 Agent** 里对 `air-quality-agent` 选「允许」并勾 skill;
用户页的有效权限预览会显示 平台 → 品牌 → 用户 三层合并后的结果。

后台做两件事: DynamoDB 里写 `a2aGrants`(按 recordId 存), 并落成**两个** Cognito
group(不存在会自动建):

- `a2a-air-quality-agent` —— 门钥匙, Runtime authorizer 匹配的就是它
- `a2a-air-quality-agent.ventilation_plan` —— 容器用它判断"授了哪几个 skill"

在用户范围下, 对某个 agent 点「为该用户单独配置」再取消所有勾选(而不是「恢复继承全局」),
会存成一个**空 skill 列表**, 那是"这个 agent 上对该用户什么都不授"的显式表达(也是收回
全局授权的唯一方式) —— 此时**连门钥匙都不发**, 用户在门口就被 401, 而不是进门再被容器拒。

```bash
aws cognito-idp admin-list-groups-for-user --region us-west-2 \
  --user-pool-id us-west-2_HwYYt6qLz --username <邮箱> --query 'Groups[].GroupName'
```

**2026-08-15 起, 全局授权不再落 membership; 2026-10-02 起品牌授权也一样。** 勾在 `__global__`
或品牌那一层的授权由 pre-token-generation trigger 在**发 token 时注入 `cognito:groups`**(按 平台 → 该用户的
品牌 → 用户 三层算), 所以上面那条 `admin-list-groups-for-user` **看不到它** —— 这是正常状态, 不是漂移。原因是 Cognito 的
`AdminAddUserToGroup` 属于 `UserUpdate` 类别, 25 RPS 且不可调, 每次改 membership 还计一次
MAU; "所有人都有"这件事写成一百万条 membership 是把一个常量写了一百万遍。**per-user
授权仍然是真实 membership**(它是少数派, 而且需要立即强制登出的能力)。

要看一个用户实际持有什么, 解他的 idToken:

```bash
# claim 里既有真实 membership, 也有 trigger 注入的全局授权
python - <<'EOF'
import base64, json, boto3
tok = boto3.client("cognito-idp", region_name="us-west-2").initiate_auth(
    ClientId="<userPoolClientId>", AuthFlow="USER_PASSWORD_AUTH",
    AuthParameters={"USERNAME": "<邮箱>", "PASSWORD": "<密码>"}
)["AuthenticationResult"]["IdToken"]
p = tok.split(".")[1]; p += "=" * (-len(p) % 4)
print(sorted(json.loads(base64.urlsafe_b64decode(p)).get("cognito:groups") or []))
EOF
```

两个 skill 都授了时, claim 里看到的是 `a2a-air-quality-agent` + `a2a-air-quality-agent.*`, 而不是两个
per-skill group —— trigger 把全授权的子 Agent 折叠成一个通配 group 来省 token 体积, 成员关系仍按 skill 存。
容器和编排器都会把 `.*` 展开成这张卡上的全部 skill。

**授权在下次登录 / 新会话才生效** —— grant 在 token 的 claim 里, 手上那个旧 token
里没有。演示时一定要重新登录, 否则会看起来像授权没生效。

### A7. chatbot 里验证 (2 分钟)

用被授权的用户重新登录 chatbot, 问:

> 室内 CO2 1250 ppm, 室外 PM2.5 90, 现在要不要开窗?

首次 10–30 秒(取 token + 解析 AgentCard)。铁证在日志里:

```bash
RT_ID=$(jq -r '.runtimeId' agentcore-state.json)     # 主 text agent; 在仓库根目录执行(该文件在仓库根)
aws logs filter-log-events \
  --log-group-name /aws/bedrock-agentcore/runtimes/${RT_ID}-DEFAULT \
  --region us-west-2 --start-time $(($(date +%s)*1000 - 600000)) \
  --filter-pattern '"A2A tools registered"' --query 'events[].message' --output text | tail -3
```

`A2A tools registered: N for actor=<email>` 说明工具挂上了; 再搜
`a2a_air_quality_agent_ventilation_plan` 能看到 `tool_use` + `tool_result`,
`tool_result` 第一行是 `⟦A2A:air-quality⟧` —— 这才证明答案来自下游子 Agent。

**2026-08-15 起还有一条更强的证据: 主 Agent 的 session id 会跨 A2A 这一跳传到子 Agent。**
去子 Agent 自己的日志组里搜:

```bash
aws logs filter-log-events \
  --log-group-name /aws/bedrock-agentcore/runtimes/<子Agent runtimeId>-DEFAULT \
  --region us-west-2 --start-time $(($(date +%s)*1000 - 600000)) \
  --filter-pattern '"delegated turn: orchestrator session"' \
  --query 'events[].message' --output text | tail -2
```

会打印 `delegated turn: orchestrator session=user-session-<uuid>` —— 和主 Agent 那一
轮是同一个 id。它走两条通道: 平台原生的 session 头(让 AgentCore 把这个 id 采纳为子 Agent
的 `runtimeSessionId`, 所以子 Agent 的 span 和日志流名都带它)+ A2A `Message.metadata`
(容器唯一能读到的通道 —— AgentCore 的 header allowlist 不放行 `x-amzn-` 头)。

由此可以按一次 turn 把两边的 token 加起来, 这是以前做不到的:

```bash
# 同一个 session.id 下, 主 Agent 与子 Agent 的 token 分别是多少
# (Logs Insights, 两个 runtime 的日志组一起查)
filter scope.name = "strands.telemetry.tracer"
| filter attributes.session.id = "<那个 session id>"
| filter ispresent(attributes.gen_ai.usage.total_tokens)
| stats sum(attributes.gen_ai.usage.total_tokens) by resource.attributes.service.name
```

### A8. 升一个新 version (演示的重点桥段, 3 分钟)

改 `system_prompt.md` 或 `card.json`, 然后:

```bash
python deploy_runtime.py                            # 重新构建 + 重新 patch
python register_record.py --record-version 0.2.0    # 原地升版, recordId 不变
```

**实测过的两条事实, 演示时讲出来最有价值:**

1. **原地升版 recordId 不变; `--new-record` 会造出同名的第二条记录、新的 recordId。**
   两种都能用, 但用户授权是**按 recordId** 存的 —— 换 recordId 等于: 昨天的授权指向
   没人用的记录、控制台里同一个 agent 出现两次、新那行勾选框全空。故障是静默的,
   用户只是突然没有这个专家了。**agent 用原地升版。**
2. **更新一条已 APPROVED 的记录, 状态会被打回 `DRAFT`。** 而 Admin Console 和编排
   agent(`agent/tools/a2a.py`)**都只认 `APPROVED`** 的 AGENT 记录。也就是说升版的
   那一刻, 这个专家对所有已授权用户消失, 直到重新审批通过。脚本会自动重新提交
   (→ `PENDING_APPROVAL`), 但 Approve 是人点的。

   → 运维含义: 升版属于**有窗口的变更**, 要么安排在维护窗口, 要么先 `--new-record`
   发新版本、审批通过后再切授权(蓝绿), 而不是直接原地改线上那条。

   **2026-08-15 起, 这个窗口只是"停机", 不再"丢授权"。** 撤销扫描(见下)给
   `DRAFT` / `PENDING_APPROVAL` 的记录留一个**重新审批宽限期**(默认 3600 秒,
   `A2A_GRANT_GRACE_SECONDS`), 窗口内不会去撤 Cognito group。所以升版之后重新审批通过,
   授权原样还在, 不需要重新勾一遍。超出宽限期才会真的撤。

3. **非 APPROVED 现在是真的调不动了。** 以前状态离开 APPROVED 只是让编排器不再注册工具 ——
   手里有 group 又知道 URL 的调用方**照样进得去**(URL 就写在 AgentCard 里)。现在有一个
   每 5 分钟的撤销扫描 + 写路径内联触发, 会把不可授权记录对应的 `a2a-` group 从持有者身上
   摘掉; 全局授权那一半由 token trigger 停止注入。判定规则一份, 两个执行点共用:

   | 状态 | 判定 |
   | --- | --- |
   | `APPROVED` | 可授权 |
   | `REJECTED` / `DEPRECATED` / 记录消失 | **立即**不可授权 |
   | `DRAFT` / `PENDING_APPROVAL` | 宽限期内仍可授权, 超出则不可 |

   撤销**不动授权意图** —— `__a2a_permissions__` 原样保留, 记录回到 APPROVED 后下一轮扫描
   幂等地加回去。所以最坏情况是一段停机, 不是丢数据。

### A9. 清理

```bash
python teardown.py --dry-run
python teardown.py
```

先删 Registry 记录再删 Runtime: 记录还在而 Runtime 已删, 持有授权的用户调用会在传输层
拿到 404, 看起来像网络问题。Cognito 的 grant group 不再需要手工清 —— 记录一消失,
撤销扫描下一轮(≤5 分钟)就会把对应的 group 从持有者身上摘掉。要立刻生效就在
**子 Agent 策略** 里取消勾选, 或直接跑一次扫描。

> **不要用 `deprecate` 当"临时停用"。** 2026-08-15 实测: `DEPRECATED` 是**终态**,
> `UpdateRegistryRecordStatus` 对它的任何目标状态都返回
> `Cannot update registry record in DEPRECATED status (terminal state)`, 包括回到
> APPROVED。记录**不会消失**(2026-08-24 复测): `ListRegistryRecords` 仍以
> `status=DEPRECATED` 列出它, `GetRegistryRecord` 也照常返回, 不会 `ResourceNotFoundException`;
> 真正把它清掉的是 `delete_registry_record`。恢复只能重建, 而重建会得到
> **新的 recordId**, 于是所有按 recordId 存的授权全部失效, 要逐条迁到新 id。
>
> 想可逆地停用请用 `reject`(`REJECTED` → `APPROVED` 是通的), 或者直接改授权。
> Admin Console 的审批界面不提供 deprecate 按钮(前端 `handleReview` 为它预置了一次不可逆
> 确认框, 但目前没有入口调用它)。

---

## Flow B — Skill 发布流程

工作目录: `logs/agentcore-deploy-demo/demo-skill-indoor-air-report/`(相对仓库根目录)。

### B1. 本地写 + 自检 (1 分钟)

```bash
python publish_skill.py --list        # 现有 SKILL 记录
python publish_skill.py --dry-run     # 完整载荷
```

`SKILL.md` 两条格式硬要求(都不在文档和 API model 里, 都是实测出来的):

1. **必须以 `---` frontmatter 开头**, 否则服务端拒绝:
   "data must start with frontmatter delimited by '---'"。
2. **工具列表键是 `allowed_tools`(下划线)。** 仓库里 `agent/skills/*/SKILL.md` 用的是
   `allowed-tools`(连字符, 给 DynamoDB seeder 的 YAML 解析器读); Admin Console 的
   **导入**路径是手写行解析器, 只认下划线。写错会静默导入一个空工具列表。

### B2. 发布, 用新 version (1 分钟)

```bash
python publish_skill.py --record-version 0.1.0
```

### B3. 审批 (1 分钟)

发布后 30 秒内, **Admin Console → 探索 → 集成注册中心 → 概览** 顶部的「Registry 动态」
面板出现一行高亮的 `indoor-air-report · 待审批`, 概览页签带角标; 点 **审批** 直接落到
构建 → 技能的审批弹窗, 该行标着「来自通知」。这是 Registry 发到 EventBridge 的事件
(2026-09-19 接入), 不是页面轮询 Registry。

也可以走 AWS Console → Bedrock AgentCore → Registry → `indoor-air-report` → **Approve**,
或演示图快 `--approve`(绕过闸门, 生产禁用)。无论在哪里批, 面板里那一行会在下一次
刷新后变成「已批准」, 高亮自动消失 —— 不需要任何人点「已读」。

拒绝时**必须**填理由: `statusReason` 是提交者唯一能看到的反馈, 空理由的拒绝和
"系统把我的 skill 弄丢了"无法区分。

### B4. Admin Console 里看到 (1 分钟)

**探索 → 集成注册中心 → 技能** —— 出现 `indoor-air-report`。

这一页和 **构建 → 技能** 回答的是两个不同的问题, 演示时要把这句说出来:

| 页面 | 回答什么 | 数据源 |
| --- | --- | --- |
| 探索 → 集成注册中心 → 技能 | **审批通过了什么** | Registry 的 APPROVED SKILL 记录 |
| 构建 → 技能 | **实际在跑什么** | DynamoDB `smarthome-skills` |

### B5. 导入 → 生效 (1 分钟)

**构建 → 技能 → 从 AgentCore Registry 添加已批准技能** → 勾选 → 选作用域
(`__global__` 或某个用户)→ **导入选中项**。

```bash
aws dynamodb get-item --region us-west-2 --table-name smarthome-skills \
  --key '{"userId":{"S":"__global__"},"skillName":{"S":"indoor-air-report"}}' \
  --query 'Item.{desc:description.S,tools:allowedTools.L,from:importedFromRegistry.S}'
```

编排 agent 下次调用就加载, **不需要重新部署 runtime**。

### B6. 升 version 与清理

```bash
python publish_skill.py --record-version 0.2.0                 # 原地
python publish_skill.py --record-version 0.2.0 --new-record    # 并存
python publish_skill.py --delete
```

skill 的升版和 agent 有一个关键差别: **两个存储是解耦的。** registry 记录被更新
(状态回到 DRAFT)时, 已经导入到 DynamoDB 的那份继续生效。好处是升版不打断线上;
陷阱是 registry 里已经改了、agent 用的还是导入时的旧内容 —— **必须重新导入**。
同理, `--delete` 不会撤回已经生效的 skill, 停用要去 **构建 → 技能** 删那一行。

---

## 版本号语义 (两条链路通用, 均已实测)

`name` 是 registry 的去重键, 且**与 `recordVersion` 组合唯一**。所以有两种"发新版本":

| | 原地升版 | 新建记录 |
| --- | --- | --- |
| 调用 | `UpdateRegistryRecord(recordVersion=…)` | `CreateRegistryRecord(name 相同, version 不同)` |
| recordId | 不变 | **新的** |
| 结果 | 一条记录, 版本号变了 | 同名两条记录并存 |
| 状态 | 已 APPROVED 的会被**打回 DRAFT** | 新记录从 DRAFT 开始 |
| 适合 | Agent(授权按 recordId 存)、想"一个东西一行" | 要保留可回滚的版本历史 |

两个脚本已经处理掉的 API 形状坑, 演示时一句话带过即可:

- `CreateRegistryRecord` 返回 **`recordArn`, 不是 `recordId`**(读 `recordId` 会存下 `None`)。
- `UpdateRegistryRecord` 把**每一层**都包进 `optionalValue`(`description` 也是), 而
  `recordVersion` / `name` 是裸字符串 —— 用 `agent_registry.as_update_descriptors()`, 别手写。
  为什么只包外层会让重部署悄悄换掉 recordId, 见架构文档
  [Deploy path](architecture-and-design.md#deploy-path)。
- 记录处于 `CREATING` / `UPDATING` 时 Update / Delete 被拒 —— 脚本里有 `wait_settled`。

状态机: `DRAFT` 必须先 submit 到 `PENDING_APPROVAL` 才能 `APPROVED`(直接置位报
"Invalid status transition"), `REJECTED → APPROVED` 可逆, `DEPRECATED` 是终态。实测的完整
转移表见架构文档 [Skill review](architecture-and-design.md#skill-review-approve--reject--deprecate)。

---

## Registry 事件通知的部署验证 (2026-09-19 新增, 1 分钟)

`cdk deploy` 之后, 三条命令确认事件链路是通的:

```bash
# 1) 规则存在且 ENABLED, 目标是 admin Lambda
aws events list-rules --region us-west-2 --name-prefix smarthome-registry-record-events \
  --query 'Rules[].{name:Name,state:State}'
aws events list-targets-by-rule --region us-west-2 --rule smarthome-registry-record-events \
  --query 'Targets[].Arn'

# 2) admin Lambda 的 resource policy 含 events.amazonaws.com, 且总长度 < 20480
aws lambda get-policy --region us-west-2 --function-name smarthome-admin-api \
  --query 'Policy' --output text | python3 -c "import sys,json;p=sys.stdin.read();print(len(p), 'events.amazonaws.com' in p)"

# 3) 发一条真实事件 (Skill ERP 提交一个 skill), 然后看 Lambda 日志有 stored 行
aws logs tail /aws/lambda/smarthome-admin-api --region us-west-2 --since 5m \
  --filter-pattern '"registry event"'
```

这次部署给 admin Lambda 的 CDK 声明环境加了 `REGISTRY_EVENTS_TABLE_NAME`, 属于会触发
setup 脚本变量被重置的那类变更(见下表最后一行)。部署前先
`aws lambda get-function-configuration --function-name smarthome-admin-api --query Environment.Variables > /tmp/admin-env-before.json`,
部署后按名字合并回去, 再跑 `scripts/check-registry-wiring.py`。

## 售后 / Amazon Connect 的部署(2026-10-03 新增)

售后子 Agent `customer-service-agent` 和转人工用的 Amazon Connect。顺序不能乱,**一次只跑一个部署**
(这台 7.7 GB 的机器同时跑 CDK、编排器和子 Agent 三个 synth 会内存不足,进程被直接杀掉)。

1. `scripts/04-cdk-deploy.sh` —— `cdk deploy --all` 先部署主栈(建 `smarthome-support` 表、
   管理 API 路由和 IAM),再部署 `SmartHomeContactCenterStack`(Connect 实例、每品牌一个队列和
   routing profile、聊天联系流、`smarthome-support-events` Lambda)。不要单独
   `--exclusively --outputs-file cdk-outputs.json`:那会把 `cdk-outputs.json` 改成只有 Connect
   栈,约 20 个脚本按 `outputs[next(iter(outputs))]` 读主栈。
2. `./venv/bin/python scripts/setup-contact-center.py --apply --test-agents` —— 写
   `("__support__", "__connect__")` 配置行和各品牌 `supportQueueArn`;`--test-agents` 建
   `agent-aws-a` / `agent-aws-b`,口令只写仓库内已 gitignore 的 `.e2e/users.json`(不放 `/tmp`:机器重启会清空)。
   坐席要在 CCP(`https://<alias>.my.connect.aws/ccp-v2/`)里设成 **Available** 才会收到聊天。
3. `cd a2a-agent-registry && ../venv/bin/python deploy.py --agent customer-service --skip patch-text-agent`
   —— 新 Agent 要跑 registry 步骤(建记录)。
4. `./venv/bin/python scripts/setup-brands.py --apply` —— 补 `warrantyMonths`,并把各品牌的
   app client 加进浏览器直接调用的入口(A/B 网关)的 authorizer。子 Agent 的 authorizer 不用动:
   它只接受 A2A 网关换发的 token,与用户从哪个 app client 登录无关。
5. `./venv/bin/python scripts/setup-a2a-gateway.py --policy ENFORCE` —— 建 A2A 网关 target(新建的一律做令牌交换),
   并把 `A2ADelegationPermit` 收敛到包含新 target(Cedar 默认拒绝 A2A,没进许可就是 403)。
6. `./venv/bin/python scripts/apply-guardrails.py --apply --only A2A_In_customer_service`
7. `./venv/bin/python scripts/cutover-a2a-cards.py --to gateway --agent customer-service` ——
   卡指向网关并重新审批到 APPROVED。
8. 控制台 SubAgent Policy 授权(Global 或品牌层),用户重新登录拿到新 group。
9. 编排器:`sync-agent-code.py --voice` → `agentcore deploy` → `restore-text-runtime-config.py`
   (默认、`--bundles`、`--voice`)。

**部署被打断后先查 runtime。** `deploy.py`(和 `setup-agentcore.py`)在 `agentcore deploy`
**之后**才补 env、CUSTOM_JWT 和 header allowlist。中途被杀,CloudFormation 仍会
`UPDATE_COMPLETE`,runtime 却没有 authorizer、没有 env —— 回落成 IAM 认证(关着,不是开着),
但所有 JWT 委派都失败。`GetAgentRuntime` 看 `authorizerConfiguration` / `environmentVariables`,
空了就把同一条 `deploy.py` 命令再跑一遍(CFN 无变更,补丁重新执行)。

**刚更新完的子 Agent 会短暂 403。** V2 平台准备快照要几分钟,这期间经网关的委派可能直接 403,
等 `GetAgentRuntime` 回到 `READY` 再测。

---

## 记忆策略与语音记忆的部署(2026-10-03 新增)

家庭画像是一个**带覆盖的内置策略**(自有抽取/合并提示词 + Claude Haiku 4.5),agentcore CLI 的
项目配置写不了它,也写不了它需要的执行角色。顺序:

1. `scripts/04-cdk-deploy.sh` —— 主栈新建 `smarthome-memory-extraction-<region>` 角色,输出
   `MemoryExtractionRoleArn`。
2. `./venv/bin/python scripts/setup-memory-strategies.py` 先看报告,再加 `--apply` —— 把角色设到
   memory 上,添加或更新 `SmartHomeMemory_Household`(提示词以
   `scripts/memory-strategies/household-*.md` 为准,文件改了重跑即更新)。只对之后写入的事件生效。
3. 编排器:`sync-agent-code.py --voice` → `agentcore deploy` → `restore-text-runtime-config.py`
   (默认、`--bundles`、`--voice`)。`--voice` 现在会从文字 runtime 复制 `MEMORY_*` 环境变量,
   并给语音角色写 `VoiceMemoryAccess`(CreateEvent / ListMemoryRecords / RetrieveMemoryRecords)。
   少了这一步语音既不写也不读记忆,而且不报错。

核对:

- `setup-memory-strategies.py`(不带 `--apply`)输出 `nothing to do`。
- 语音 runtime 的 `environmentVariables` 里有 `MEMORY_SMARTHOMEMEMORY_ID`。
- 文字 runtime 日志里每轮有 `Recalled memory: {...}`;语音日志里会话开始有
  `Voice WS: recalled memory {...}`。日志里不应再出现 `Failed to list messages`。
- 三个测量脚本可以随时复跑:`scripts/measure-memory-recall.py`(阈值)、
  `scripts/measure-memory-use.py`(模型是否用上记忆)、`scripts/measure-memory-strategies.py`
  (各策略存了什么,约 10 分钟,用完删除临时 actor)。

---

## 用户文件空间(S3 Files)的部署(2026-10-03 新增)

`user-files` 子 Agent 是唯一跑在 VPC 里的 runtime,挂载 S3 Files access point 到 `/mnt/userfiles`;
浏览器经管理 API 的预签名 URL 访问同一个 bucket。顺序(一次只跑一个部署):

1. **先核对 AZ。** AgentCore 的 VPC 模式只支持部分 AZ ID(us-west-2 是 usw2-az1/2/3),而 AZ 名字到 ID 的
   映射每个账号不同。`aws ec2 describe-availability-zones` 看一下前两个名字是否落在支持列表里,不是的话部署时加
   `-c userFilesAzs=us-west-2b,us-west-2c`(本账号 2a/2b 即 az1/az2)。
   `scripts/04-cdk-deploy.sh` —— 新栈 `SmartHomeUserFilesStack`:VPC(2 AZ + 1 NAT)、版本化 bucket
   `smarthome-user-files-<account>-<region>`、S3 Files 文件系统、两个 mount target、根目录 `/users` 的
   access point;主栈给 admin Lambda 加 `users/*` 前缀内的 S3 权限。首次约 10 分钟。
2. `cd a2a-agent-registry && ../venv/bin/python deploy.py --agent user-files --skip patch-text-agent`
   —— 部署后打补丁:VPC 模式 + 挂载 + `USER_FILES_ROOT`,角色上写 `A2AUserFilesAccess`。
   UpdateAgentRuntime 会**用角色的权限校验挂载**,缺权限报
   `Execution role is missing required permissions. Ensure the role has s3files:…`;脚本会重试几次
   (刚写入的策略要传播),同一个 action 一直被拒才是真缺。
3. `./venv/bin/python scripts/setup-a2a-gateway.py --policy ENFORCE` —— 建 target(做令牌交换)并把许可收敛到新 target。
4. `./venv/bin/python scripts/apply-guardrails.py --apply --only A2A_In_user_files`
5. `./venv/bin/python scripts/cutover-a2a-cards.py --to gateway --agent user-files`
6. chatbot:`(cd chatbot && npm run build)`,再跑一次 `scripts/04-cdk-deploy.sh`(chatbot 由 CDK 的
   BucketDeployment 发布,`prune: false`,不会删 `config.js`)。
7. 控制台 SubAgent Policy 授权 `user-files-agent`(Global 或品牌层),用户重新登录。

核对:

- `GetAgentRuntime`:`networkConfiguration.networkMode == VPC`,`filesystemConfigurations` 是
  `s3FilesAccessPoint`,`authorizerConfiguration` 还在。
- 第一次委派如果 424:先看 mount target 是否 `available`、runtime SG 到 mount target SG 的 2049 是否放行。
- **重新部署子 Agent 后,已登录用户还在跑旧版本。** 子 Agent 的 runtime session 就是编排器的 session,
  V2 平台把一个 session 固定在它开始时的版本上;测新代码要让用户重新登录(新 session id)。
- UpdateAgentRuntime 报 `cannot modify requireServiceS3Endpoint`:2026-06-11 之后创建的 VPC runtime
  不接受把 Get 返回的这个字段原样传回;`scripts/runtime_inbound.py` 的 `update_runtime` 已去掉它。
- 子 Agent 打包成以目录名命名的 Python 包(`user-files` → `user_files/`),`shared/` 里同名的模块会被它遮住;
  `common/tests/test_files_agent_wiring.py` 会拦下这种命名。

---

## AgentCore CLI 1.x(2026-12-18 起, 实测版本 1.7.0)

部署脚本现在只认 CLI 1.x 的命令集, `deploy.sh` 和 `scripts/agentcore_project.py` 都会拒绝低于
1.7.0 的 CLI。升级: `npm install -g @aws/agentcore@latest`。

### 1.x 和 0.x 的差别(都是实测)

| 项 | 0.26 | 1.7.0 | 脚本里怎么处理 |
| --- | --- | --- | --- |
| 建项目 | `agentcore create --protocol A2A --framework ... --build CodeZip` | `agentcore create --template empty --skip-git` + `agentcore add runtime --language python --protocol HTTP\|A2A` | `scripts/agentcore_project.py` |
| 非交互部署 | `agentcore deploy -y --verbose` | `agentcore deploy`, 关掉 stdin(`< /dev/null`)。`--yes` 在 1.x 是另一个意思: 项目里什么都没声明时确认删栈 | `deploy.py` / `setup-agentcore.py` |
| 项目格式 | agentcore.json `"version": 1` | `"version": 2`; runtime 的环境变量字段叫 `envVars` | 项目文件里不声明 env, 部署后 patch 写 |
| Runtime 名字 | `<project>_<runtime>` | 新项目是 `<project>_<target>_<runtime>`; agentcore.json 里带 `"migratedFrom": "v1"` 时沿用 0.x 的名字 | 新建项目一律写 `migratedFrom`(`keep_legacy_names`), 因为 dashboard、记忆策略脚本都按旧名字找资源 |
| 栈里的逻辑 ID | `ApplicationAgent<Name>...` / `McpGateway...` | `ApplicationRuntime<Name>...` / `ApplicationGateway...` | 0.x 部署的栈**必须先迁移**, 否则 1.x 的 deploy 会删掉重建 |
| 项目目录 | 每次部署删掉重建 | **保留**, 只重写 `app/<name>/` | 目录是项目和栈之间的纽带, 删了就得重新对上 |
| code root 里的 `Dockerfile` | 忽略(按 agentcore.json 的 `build: CodeZip`) | **一发现就把 runtime 改成 Container 构建**: `agentcore deploy` 先改写 agentcore.json(`build: Container`、加 `dockerfile`、删 `runtimeVersion`), 再因为"已部署 runtime 的制品类型不能改"而拒绝部署 | `agent/Dockerfile` 只用于本地容器测试, 不再拷进项目; `sync-agent-code.py` 发现后删掉拷贝里的那份并把 CodeZip 声明写回去(`agentcore_project.keep_codezip`) |
| 网关语义搜索 | 默认开 | 默认关; `--enable-semantic-search` 要求 `--protocol-type MCP` | `setup-agentcore.py` 直接在 agentcore.json 里写 `enableSemanticSearch: true` |

`agentcore deploy` 之后 runtime 上被清掉的东西和 0.x 一样(子 Agent 实测: 部署产生的那个版本没有
环境变量、没有 authorizer、没有 header 白名单), 所以**部署后 patch 这一步仍然不能省**。

主 Agent 的栈里还有网关和记忆, 1.x 部署出来的那个版本和 0.x 又有三处不同(实测, 部署版本对比
`restore-text-runtime-config.py` 之后的版本):

| 项 | `agentcore deploy` 产生的版本 | restore 之后的版本 |
| --- | --- | --- |
| 环境变量 | 只有 CLI 自己写的 5 个; `AGENTCORE_GATEWAY_SMARTHOMEGATEWAY_URL` 是**不带 `/mcp` 的裸 URL**; 多出 `AGENTCORE_GATEWAY_SMARTHOMEGATEWAY_ARN` 和 `MEMORY_SMARTHOMEMEMORY_ARN` | 19 个; 网关 URL 补回 `/mcp`; 两个 `_ARN` 变量删掉(没人读, V2 平台的环境变量总量上限约 1.5 KB) |
| authorizer | 只有 agentcore.json 里声明的那一个 audience | 两个 audience 都在 |
| 文件系统挂载 | 没有 | 恢复 |
| 执行角色的信任策略 | 加了 `aws:SourceArn` 条件, 只放行 `runtime/smarthome_smarthome*`; 共用这个角色的 bundles runtime 起不了新会话 | 追加 `runtime/smarthome_bundles*` |
| 协议 / 生命周期 / 平台版本 | 保留 | 保留 |

所以主 Agent 的 5 条命令顺序不变: `sync-agent-code.py` → `agentcore deploy < /dev/null` →
`restore-text-runtime-config.py` → `--bundles` → `--voice`。从 deploy 结束到 restore 结束这几分钟里,
默认 endpoint 指向的是那个残缺版本, bundles runtime 也起不了新会话, 两条命令之间不要停。代码侧也做了
兜底: `agent.py`、`voice_session.py`、`a2a-agent-registry/common/gateway_tools.py` 拿到裸 URL 时自己补
`/mcp`。这一次 1.x 部署没有更新网关(模板里的网关属性没变), Policy Engine 一直挂着。

### 把 0.x 的部署迁到 1.x(每个部署只做一次)

```bash
# 在仓库根目录执行
./venv/bin/python scripts/migrate-agentcore-projects.py                    # 只出计划
./venv/bin/python scripts/migrate-agentcore-projects.py --project sha2aqa --apply
./venv/bin/python scripts/migrate-agentcore-projects.py --apply            # 全部, 串行
```

它对每个 CLI 项目跑 `agentcore migrate`: 项目文件改成 v1 格式, CloudFormation 栈做一次
**stack refactor**(资源换逻辑 ID, 物理 ID 不变, 不新建、不替换、不删除)。计划里出现"替换"或
"删除"时脚本拒绝执行。迁移不部署任何东西; 之后的第一次部署照常走 `deploy.py` 或主 Agent 的那 5 条。

迁移不是零成本, 这几点 CLI 的计划里都不写:

- **每个 runtime 多一个版本, UPDATING 约 4.5 分钟。** refactor 时 CloudFormation 会带着 runtime
  当前的全部配置调一次 `UpdateAgentRuntime`, 再 `TagResource`(CloudTrail 里看得到)。配置逐项不变
  (代码包、authorizer、白名单、环境变量、平台版本), 但子 Agent 在 READY 之前拒绝委派, pin 住版本的
  endpoint 留在旧版本。所以一次迁一个, 把它当成一次部署来安排。
- **refactor 会偶发失败。** 参考部署上 15 次 refactor 有 5 次以 `Internal Failure` 回滚(AgentCore 侧的
  调用全部成功, 失败在 CloudFormation 自己)。回滚是干净的, CLI 也会把 v0 文件放回去, 但栈停在
  `UPDATE_ROLLBACK_COMPLETE`, 而 `agentcore migrate` 不接受这个状态, v0 项目又没法用 1.x 的 CLI
  部署来清掉它。脚本的处理: `--apply` 时如果栈的上一次更新是 refactor 且停在这个状态, 先做一次只加
  一个 Output(`RefactorRetryMarker`)、不碰任何资源的更新把栈带回 `UPDATE_COMPLETE`。**所以失败后直接
  重跑同一条命令即可。** 这个 Output 在下一次 `agentcore deploy` 时随模板一起被换掉; 从不部署的语音栈
  上它会一直留着, 无害。
- **网关的 Policy Engine。** refactor 也会让 CloudFormation 更新一次网关(回滚时再一次), 实测这两次
  更新都带着网关当前的配置, 引擎没有被摘掉; 会摘掉引擎的是下一小节那种"模板里网关属性变了"的更新。
  迁移脚本仍然记下迁移前每个网关挂的引擎, 迁移后(无论成功还是回滚)发现没了就挂回去。
- **语音项目。** 脚本跳过 `agentcore/.cli/deployed-state.json` 里没有任何 target 的项目(没有从这个
  目录部署过, 也就没有栈和它对应)。参考部署的语音项目曾是这种情况: 目录被旧版 CLI 改写成了
  `harnesses`, 栈 `AgentCore-smarthomevoice-default` 因此停在 0.x 的逻辑 ID 上。处理办法是按已部署的
  栈重建一份 0.x 项目再迁移: agentcore.json 里一个 runtime 条目(名字 `smarthomevoice`、入口
  `voice_agent.py`、HTTP、CodeZip), `deployed-state.json` 写上栈名和 runtime 的 id / arn / role,
  放回 `.agentcore-project/voice-workdir/smarthomevoice/`, 然后
  `migrate-agentcore-projects.py --project smarthomevoice --apply`。迁移前后语音 runtime 的配置和
  执行角色逐项不变, 只多出版本。迁移**之后仍然不要在语音项目里 deploy**(见「0. 环境准备」里主 Agent 的部署步骤)。
- `agentcore migrate` 要求项目已提交到 git, 而这些项目目录是被 gitignore 的本地状态。脚本给每个
  项目建一个**它自己的** git 仓库(`<project>/.git`), v0 文件一个提交, 迁移后的文件一个提交。留着它:
  这是 v0 项目唯一的副本, `git -C <project> diff HEAD~1` 能看到迁移改了什么。

### CloudFormation 更新网关时会摘掉 Policy Engine

工具网关是 CLI 栈(`AgentCore-smarthome-default`)里的资源, 但它的 Cedar Policy Engine 是 admin API
通过 `UpdateGateway` 挂上去的, CLI 项目里没有声明。**只要某次部署改了网关在模板里的任何属性**
(2026-12-18 那次是 authorizer 的 audience), CloudFormation 就按模板调 `UpdateGateway`, 请求里没有
`policyEngineConfiguration`, 引擎被摘掉。没有任何报错: 网关照常应答, 只是不再评估策略, 持有有效 token
的调用全部放行, 工具授权、`ToolBlock`、`UserIdBinding`、KB guardrail 一起失效。

核对(任何一次主 Agent 部署或迁移之后都值得看一眼):

```bash
aws bedrock-agentcore-control get-gateway --gateway-identifier <tools-gateway-id> \
  --query policyEngineConfiguration      # null = 已被摘掉
```

`restore-text-runtime-config.py` 现在每次都检查, 被摘掉就按名字(`SmartHomeUserPermissions`)挂回去,
并打印 `tools gateway policy engine: WAS DETACHED, attached again (...)`; 正常时打印
`attached (..., ENFORCE)`。CloudTrail 里它表现为一条 `invokedBy: cloudformation.amazonaws.com` 的
`UpdateGateway`。A2A 网关和 web-search 网关不在 CLI 栈里, 不受影响。

## 排错表

| 症状 | 原因 | 处理 |
| --- | --- | --- |
| `UnknownServiceError: agent-registry-control` | boto3 太旧 | `pip install -U 'boto3>=1.43.67'` |
| 注册被拒: "does not match any supported version" | AgentCard 不完整(缺 `capabilities` / `defaultInputModes` / `securitySchemes`) | 用 `render_card_for_registry` 输出的完整 card, 不要手工裁剪 |
| 注册被拒: "data must start with frontmatter delimited by '---'" | `skillMd` 没有 frontmatter | `SKILL.md` 以 `---` 开头 |
| `ConflictException: cannot be modified while in CREATING state` | 建完立刻改 | 等状态离开 CREATING(脚本里 `wait_settled`) |
| 记录建好了但控制台看不到 | 状态不是 `APPROVED` | 去 Registry 控制台 Approve |
| 升版后专家突然不可用 | 更新已 APPROVED 的记录会打回 DRAFT, 而控制台和编排 agent 只认 APPROVED | 重新审批; 或用 `--new-record` 做蓝绿 |
| 授权保存了但 agent 没有这个工具 | grant 在 token claim 里, 旧 token 没有 | 重新登录 / 开新会话 |
| 用户在门口被拒, 无日志 | 用户的 token 里没有 `a2a-<cardName>` 门钥匙。要么授权没落地, 要么手里是**迁移前签发的旧 token** | 重新登录换新 token;或跑一次 `?action=a2a-reconcile` 的 PUT 回填 |
| 迁移到门钥匙之后一批用户突然全被拒 | 授权侧还没发门钥匙就先翻了 authorizer —— 顺序反了 | `scripts/migrate-a2a-door-groups.py --rollback --apply` 回退, 回填后再翻 |
| 部署后每轮对话 `424 ... Received error (502) from runtime`, 日志里 `ImportError` | `agentcore deploy` 用 `uv` 按 **pyproject.toml**(不是 requirements.txt)重新解析依赖, 未锁版本的包漂移 (2026-09-18: mcp 1.29 → 2.1.1 删掉了 `streamablehttp_client`); 部署本身报成功 | 依赖已在 `agent/pyproject.toml` 与 `requirements.txt` 中钉死(2026-09-18 升到 strands[bidi] 1.56 / mcp 2.1.1 / bedrock-agentcore 1.23.1); 升级流程: `uv venv --python 3.14` 装新版本 → 跑 `agent/tests` → 导入 agent.py / voice_agent.py → 部署 → 一轮真实 chatbot 对话。MCP 连接改用 `MCPClient(url=, headers=)`, 不再依赖 mcp 的 transport 函数。任何 orchestrator 部署后, 先在 `-DEFAULT` 日志组 grep `Traceback` 再宣布成功 |
| `agentcore migrate` 报 refactor `failed (ROLLBACK_COMPLETE) ... Internal Failure` | CloudFormation 的 stack refactor 偶发失败(参考部署 15 次里 5 次), 已自动回滚, 资源没变 | 重跑 `scripts/migrate-agentcore-projects.py --project <名字> --apply`: 它先把栈从 `UPDATE_ROLLBACK_COMPLETE` 带回 `UPDATE_COMPLETE` 再迁移 |
| `agentcore migrate` 报 `Stack ... is UPDATE_ROLLBACK_COMPLETE; it must be CREATE_COMPLETE, UPDATE_COMPLETE, IMPORT_COMPLETE` | 上一条的后续: 直接用 CLI 重试会被拒 | 同上, 用迁移脚本 |
| 部署脚本退出: `stack AgentCore-<x>-default was deployed by AgentCore CLI v0 and has not been migrated` | 栈是 0.x 部署的, 1.x 直接部署会删掉重建资源 | 先跑 `scripts/migrate-agentcore-projects.py` |
| 没有工具授权的用户也能调工具; 网关日志里没有 `Policy evaluation completed` | 工具网关的 Policy Engine 被 CloudFormation 的一次网关更新摘掉了(见「CloudFormation 更新网关时会摘掉 Policy Engine」) | 跑 `restore-text-runtime-config.py`, 或在控制台保存一次任意工具授权; 用 `get-gateway` 的 `policyEngineConfiguration` 确认 |
| `agentcore deploy` 报 `Cannot change runtime/<x> from CodeZip to Container` | code root 里有 `Dockerfile`, CLI 1.x 把构建方式改成了 Container, 并且**已经改写了 agentcore.json** | 跑 `./venv/bin/python scripts/sync-agent-code.py`: 它删掉拷贝里的 Dockerfile 并恢复 `build: CodeZip` + `runtimeVersion`; `--check` 会把这种状态报成 `NOT CODEZIP` |
| `agentcore add gateway` 报 `--enable-semantic-search requires --protocol-type MCP` | CLI 1.x 的参数校验 | 不带这个参数, 在 agentcore.json 的网关条目里写 `"enableSemanticSearch": true`(`setup-agentcore.py` 的做法) |
| 部署后容器 401 / 拒绝一切请求 | 只跑了 `agentcore deploy`, 没做部署后 patch(env / authorizer / header allowlist) | 重跑 `deploy_runtime.py`(幂等) |
| 主 Agent 部署后 chatbot 每轮都回「请重新登录」, 或语音连上即断(关闭码 4401 / 1006) | 文本或语音 runtime 不再是 CUSTOM_JWT, 或 `Authorization` 不在白名单里, 容器拿不到可验的 token | 按 §0 的顺序重跑 `restore-text-runtime-config.py`(及 `--voice`); 它会回读, 不符就报错 |
| 调 `InvokeAgentRuntimeCommand` / `StopRuntimeSession` 报 `Authorization method mismatch` | runtime 是 CUSTOM_JWT, **所有**操作都拒绝 SigV4 | 用 bearer(用户或管理员的 idToken), 不要用 IAM 凭证签名 |
| 导入的 skill 没有工具 | frontmatter 写了 `allowed-tools`(连字符) | 改成 `allowed_tools` |
| registry 里改了但 agent 行为没变 | 两个存储解耦, DynamoDB 里还是导入时的旧内容 | 重新导入 |
| 子 Agent 启动即崩(ImportError) | `pyproject.toml` 少了代码 import 的依赖 | 依赖清单要覆盖所有 import(`python-jose`, `mcp` 等) |
| 注册好了、控制台显示 `approved`, 但**谁都调不到** | authorizer 的 pool / audience 不是本部署的 | A2A Agents 页看 `Authorizer` 列(`Callers refused`), 用 `a2a-authorizer-contract.py` 打印应有配置 |
| 注册好了, 但**没授权的人也能调** | authorizer 没配 `customClaims`, 授权层等于不存在 | 同上, `Authorizer` 列会显示 `Too permissive`(红) |
| 全局或品牌授权在 `admin-list-groups-for-user` 里看不到 | 2026-08-15 起全局授权、2026-10-02 起品牌授权由 token trigger 注入 claim, 不落 membership | 正常状态; 解 idToken 看 `cognito:groups`, 或看控制台 reconcile 页的 claim-injected 一行(每个用户还列出所属品牌) |
| 授了某个子 Agent **全部** skill 的用户被拒(门口 401, 或进门后 "no skill grant"), 只授部分 skill 的人正常 | token 里是 `a2a-<card>.*`, 而 authorizer 还在列 per-skill group(门口拒), 或容器 / 编排器是认得 `.*` 之前的版本(容器拒、编排器不注册工具)—— 多半是 §0 那轮改动的部署顺序反了 | A2A Agents 页看 `Authorizer` 列(`claim-skill-groups-only` 现在是 `closed`), 用 `a2a-authorizer-contract.py` 改成门口 group; 重新部署子 Agent / 主 Agent |
| pre-token 日志里出现 `TOKEN SIZE: cognito:groups ... bytes` | claim 超过 1,024 字节(多半是大量按 skill 的部分授权); 语音客户端拒收 base64url 后超过 4096 字符的 token, 最先坏的是语音 | 改成按整个子 Agent 授权(全授权会折叠成一个 `.*`); trigger 只告警, 不会删组 |
| `deprecate` 之后想恢复, 一切操作都被拒 | `DEPRECATED` 是终态(记录仍以 `DEPRECATED` 列出, 但无法再变更状态; 要清掉用 `delete_registry_record`) | 只能重建记录 → 新 recordId → 把授权逐条迁过去。临时停用请用 `reject` |
| Skill ERP 提交了, 「Registry 动态」面板 30 秒后还是空的 | 规则没匹配(看 `list-rules`), 或 admin Lambda 的 `REGISTRY_ID` 是 PLACEHOLDER 导致事件被当作"别的 registry"丢弃(日志 `ignored registry`), 或面板显示的是黄色"读取失败"而不是空 | 按上一节三步查; 面板把"读不到"和"没有事件"分开显示, 先看是哪一种 |
| 刚写了 guardrail 策略, KB 的每次调用都被拒或每个回答都被扣 | 内容路径对不上(建策略时不校验, 评估时按拒绝处理)。MCP 工具结果的路径是 `$.result.content[*].text`, 不是 `$.content[*].text` | 先退回 LOG_ONLY(`apply-guardrails.py --apply --only <名字>`), 改 `scripts/guardrail_policies.py` 的路径再写 |
| guardrail 策略对每次调用都评估失败, 报 "a guardrail policy could not be evaluated - missing an attribute" | scope 写了 `principal is AgentCore::OAuthUser` | guardrail 策略的 scope 只写 `principal` |
| A2A 的 guardrail 设成 LOG_ONLY, 日志里一条评估都看不到 | A2A Gateway(HTTP target)不记策略评估 | 正常; 短暂切 ACTIVE 验证 |
| 品牌管理员登录控制台失败, 报错里带 "This account cannot sign in to this app." | 账号绑定了别的品牌, pre-authentication 按平台 app client(AWS-A)拒绝 | 品牌管理员用未绑定品牌的平台账号 |
| 品牌管理员登录后仍是 "Access Denied" | token 是设角色之前签发的(控制台按 token 里的 `cognito:groups` 判断) | 重新登录 |
| 品牌管理员能进控制台, 但每个页面都 403 `Forbidden: admin group required` | `brand-admin-<id>` 的 `<id>` 不是注册表里 ACTIVE 的品牌, 这个组什么都不给 | 在 `GET /brands` 里确认品牌; 用 Identity 页重新设置 |
| 一次 `cdk deploy` 之后 sweep 报 `registryId failed to satisfy constraint` | admin Lambda 的 `REGISTRY_ID` 被重置成 PLACEHOLDER(**改了 CDK 声明的 environment 才会触发**, 只改代码不会) | 按名字合并恢复环境变量, 再跑 `scripts/check-registry-wiring.py` 确认 exit 0。完整核对步骤见[管理员手册 §11.8](admin_manual_管理员使用手册.md#11-其他重要事项) |

---

## 演示期间发现并已修复的两个 bug (Skill ERP)

准备这份演示时在 `cdk/lambda/skill-erp-api` 里发现两处真实缺陷, 修复已在提交
`f0a81e9`(2026-08-14)中合入; 该提交记录了当时已部署到 `smarthome-skill-erp-api` 并通过
Skill ERP 界面实测。改的是 Lambda 代码, 新环境需要 `cdk deploy` 才带上它:

1. **"编辑我已发布的记录"必然 500。** `update_my_record` / `update_my_a2a` 传的是
   `description=<裸字符串>` + Create 形状的 `descriptors`, 而 Update 要求
   `description={"optionalValue": ...}` 且 `descriptors` 每层包 `optionalValue`
   —— 请求根本没离开 Lambda 就抛 `ParamValidationError`。
   根因是 `shared/agent_registry.py` 的 Lambda 副本陈旧(缺 `as_update_descriptors`),
   而副本只在 `scripts/01-install-deps.sh` 里被 `cp` 刷新。
2. **编辑之后没有真的重新提交审批。** 提交前的等待只等 `CREATING` 离开, 但记录写完
   之后处于 `UPDATING` —— 旧检查把 `UPDATING` 当成"就绪", 于是
   `SubmitRegistryRecordForApproval` 撞上
   `ConflictException: cannot be modified while in UPDATING state`。这个失败被塞进
   `submitWarning` 里, 所以接口返回 200 而记录停在 `DRAFT`, 永远进不了审批队列。

修复内容: 刷新两个 Lambda 副本、两个更新调用点改用
`registry_ns.as_update_descriptors(...)` + `{"optionalValue": description}`、
把等待改成"等到状态不再是 CREATING/UPDATING"并在撞到瞬时冲突时重试一次。
新增三处测试防回归:

- `cdk/lambda/skill-erp-api/tests/test_registry_update_payload.py` —— 拿真实
  botocore shape 校验 handler 实际构造的 kwargs(原来的路由测试用 MagicMock,
  什么形状都收, 这就是 bug 能活下来的原因)
- `cdk/lambda/skill-erp-api/tests/test_submit_for_approval.py` —— 等待与重试语义
- `shared/tests/test_agent_registry_parity.py` —— 防止 Lambda 副本再次陈旧

实测结果(打真实 registry, 用完即删): create 与 update 都返回 200/201、无
`submitWarning`、状态 `PENDING_APPROVAL`、内容确实被改写、`optionalValue` 没有漏进
数据里。所以 Skill ERP 的编辑按钮和 `publish_skill.py` 两条路都可以演示 ——
**前提是目标环境的 `smarthome-skill-erp-api` 是 `f0a81e9` 之后部署的**(不确定就先 `cdk deploy`)。

---

## 演示时间表 (总计约 30 分钟)

| 分钟 | 内容 | 想让观众记住的一句话 |
| --- | --- | --- |
| 0–3 | Flow A 本地调试 + `--no-skills` 拒绝 | 本地就能真实对话, 缺省不比显式授权宽松 |
| 3–5 | `deploy_runtime.py --dry-run` 讲三步 | CLI 建 Runtime, 但 env / authorizer / header 要自己补回去 |
| 5–13 | 真实部署(CodeBuild 等待期间讲授权模型) | 授权是 token 里的签名 claim, 平台在容器之前就拦了 |
| 13–15 | 注册 + 审批 | CLI 没有 registry 命令, 注册走 GA API; 审批是产品里的闸门 |
| 15–19 | Admin Console 看到 + 授权 + 重新登录验证 | 授权按 recordId 存, 按 group 生效, 下次登录才有 |
| 19–22 | 升 version(原地)+ 讲两条实测事实 | 升版会把记录打回 DRAFT, 是有窗口的变更 |
| 22–27 | Flow B: 发布 → 审批 → 看到 → 导入 | 没有镜像、没有 Runtime; "审批了什么"和"在跑什么"是两页 |
| 27–30 | 对比与收尾 | 同一个 Registry 承载两类资产, 同一个审批闸门, 生效路径不同 |
