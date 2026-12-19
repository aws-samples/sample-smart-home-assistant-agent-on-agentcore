# 接入契约：把一个 A2A Agent 接进这套系统

这份文档是给**不了解主 Agent 任何配置**的人看的。照着做,你的 Agent 会被自动发现并可以
被授权使用;不照着做,失败是**静默的**,而且有两个方向。

日期：2026-08-15(第二版:接口面收窄到三样);2026-10-02 修订:manifest 2.0,全授权的调用方带
`a2a-<cardName>.*`(§3.1),只列 per-skill group 的 authorizer 改为拦截(§5),经 A2A gateway 的委派先过内容筛查(§6)

---

## 0. 一句话版本

> **注册到 Registry 让你被发现;你自己 Runtime 的 authorizer 决定谁能调用你。**

第一件事完全自动 —— 主 Agent、Admin Console、编排器都不需要改代码或重新部署。第二件事
是你必须配的,而且需要知道本部署的两个值 —— **不要手抄,去拿 §1 的 manifest。**

## 0.1 你和平台之间只有三个接口

| # | 接口 | 谁做 |
|---|---|---|
| 1 | 一个入站 A2A endpoint,只接受平台 A2A gateway 代用户换来的 access token,并按 claim 自我约束 | **你** |
| 2 | 一条合规 AgentCard 的 `AGENT` 记录 | **你** |
| 3 | 审批 + 给用户授权 | **平台**(这是控制点,不会下放) |

**没有第四样。** 平台侧需要的一切都从 #2 推导:控制台列表、编排器工具、委派提示词、
gateway target、Dashboard 白名单 —— 全部。如果你发现自己需要请平台团队"顺手加一下某个
配置",那是 bug,请提出来。

---

## 1. 先拿 manifest,别手抄任何值

**Admin Console → 探索 → 集成注册中心 → A2A 代理 → 「平台契约」按钮 → 复制 JSON。**
或者直接调:

```bash
curl -s -H "Authorization: $ID_TOKEN" \
  "$ADMIN_API/registry/records?action=a2a-manifest" | jq .
```

里面有:`discoveryUrl`、`registryId`、你的门要认的 audience 和 client(`authorizer.allowedAudience` /
`authorizer.allowedClients`)、group 命名模板、authorizer 模板、卡的必填字段、生命周期规则、gateway URL。

**它是从执行这些规则的代码生成的**(`shared/a2a_manifest.py` 读 `a2a_conformance` /
`a2a_groups` / `a2a_session`),所以"我们公布的"和"我们检查的"不可能不一致。有测试断言
把真实卡名代进 manifest 的 authorizer 模板之后,能通过审批门那个检查器。

把 `manifestVersion` 钉进你的 CI。字段只增不 bump,改语义会 bump。当前是 **4.0**:令牌交换是唯一形态,
3.0 里的 idToken 门已经不存在,卡上声明的 scheme 也从 `endUserIdToken` 改名为 `exchangedUserAccessToken`。

**当前是 `2.0`(2026-10-02)。** 从 1.0 升上来是因为改了一条规则:被授了卡上**全部** skill 的调用方,
token 里带的是 `groups.wildcardSkillGroup`(`a2a-<cardName>.*`),不再是逐个 skill 的 group(§3.1)。只认
per-skill group 的容器会拒掉的恰恰是这批调用方,所以这是改语义,不是加字段。2.0 同时新增
`groups.grantLayers` 和 `invocation.brandClaim`(§3.1)。手里的 `a2a_preflight.py` 如果是 2.0 之前拷的,它只认
major 1,会对 2.0 的 manifest 报 `manifest-version-unknown`(block)—— 重新拷一遍 §7.1 的两个文件即可。

---

## 2. 自动发生的部分

一条 `APPROVED` 的 `AGENT` 记录进 Registry 之后,以下都不需要任何人做任何事:

| 环节 | 机制 |
|---|---|
| Admin Console → 集成注册中心 → A2A 代理 列出你 | 每次请求实时 list+get,无缓存 |
| 管理员的授权页出现你的 skill 清单 | 同一份实时目录 |
| 编排器给你注册 `a2a_<agent>_<skill>` 工具 | 从 Registry 取 APPROVED 记录,60 秒缓存 |
| 委派提示词里出现你的路由说明 | 每请求从被授权的卡构建 |
| 你的 system prompt 可被管理员治理 | 合法 agentType 集合从 Registry 派生 |
| **Dashboard 统计包含你的 token / TTFT** | 白名单从 Registry 推导(见 §6) |
| **A2A gateway 给你建 target** | 从 Registry 收敛(见 §6) |

所以:**不需要提前知道主 Agent 的任何配置就能被发现。** 但"被发现"≠"能被调用"。

---

## 3. 你必须配的:Runtime 的 inbound authorizer

你收到的是 `Authorization: Bearer <A2A gateway 代终端用户换来的 access token>`(RFC 8693 令牌交换)。
它的 `sub` / `email` / 品牌 claim / `cognito:groups` 都是那个用户的,`aud` 是 sub-agent 专用的 audience,
`client_id` 是 gateway 自己的交换客户端,有效期五分钟。**终端用户登录拿到的 idToken 和 access token 到不了
你这里,也不该被你接受**:编排器把用户身份换成发给 gateway 的 token,gateway 再换成发给你的这一个。没有 m2m
token,没有第二个头 —— 授权信息就在这个 token 的 `cognito:groups` claim 里。

`customJWTAuthorizer` 四件事:

1. **`discoveryUrl`** —— manifest 的 `authorizer.discoveryUrl`。
2. **`allowedAudience`** —— manifest 的 `authorizer.allowedAudience`(一个 resource server 标识,不是 app
   client id)。它说明"这个 token 是发给 sub-agent 的"。
3. **`allowedClients`** —— manifest 的 `authorizer.allowedClients`(gateway 的交换客户端)。它说明"这个 token
   是 gateway 换出来的"。**两个都要配**:本部署里任何能做令牌交换的工作负载都能申请到这个 audience,只配
   audience 的门可以被绕过 gateway 直接调用,审批门报 `front-door-open` 并拦下。
4. **`customClaims`** —— `CONTAINS_ANY` 匹配 `cognito:groups`,值是**一个** group:
   门口 group `a2a-<cardName>`。**不能**换成你的 per-skill group 列表:全授权的调用方 token 里没有
   任何 per-skill group(§3.1),这样配的 authorizer 正好把授权最全的人拒在门外,审批门报
   `claim-skill-groups-only` 并拦下(§5)。

### 3.1 两层授权,读同一个 claim 的不同部分

```
门口 (你的 Runtime authorizer)   CONTAINS_ANY ["a2a-<cardName>"]
                                 ← 一个 group,你这个 agent 的生命周期内永不改变
容器里 (你的代码)                从同一个已验签 claim 里读 a2a-<cardName>.<skillId>
                                 或 a2a-<cardName>.*(= 你卡上的全部 skill)
                                 ← 决定"这次调用被授了哪几个 skill"
```

**你的容器必须把 `.*` 展开。** 某个用户在你这个 agent 上的有效授权覆盖了卡上**全部** skill 时,平台的
pre-token 触发器会把逐个 skill 的 group 折叠成一个 `a2a-<cardName>.*`,为的是 token 体积(语音客户端拒收
base64url 后超过 4096 字符的 token)。规则(manifest 的 `groups.wildcard` / `groups.wildcardSkillGroup`):

- 判断 skill 之前,把 `*` 展开成**你自己卡上**的 skill id。按字面去比,它匹配不到任何 skill,你会把授权最全
  的调用方全部拒掉。参考实现:`a2a-agent-registry/common/server.py` 的 `skills_from_claims`(用
  `shared/a2a_groups.py` 的 `expand_skills`)。
- 只认点名**你这张卡**的 `.*`;别的卡的 `.*` 在你这里什么都不授。`*` 只可能是**整个** skill 部分,
  `a2a-x.a*`、`a2a-*.s` 都不是合法 group,不要当通配解析。
- 它反映的是 token 签发那一刻的卡:你给卡加了 skill,已签发的 `.*` token 在过期之前也覆盖新 skill(换来的
  token 有效期五分钟);之后签发的 token 按新卡计算,会回到逐个 skill 的 group。
- 成员关系(管理员在控制台改的东西)永远按 skill 存,`.*` 只出现在 token 里。

**一个用户持有哪些 group,是签发 token 时按三层算出来的**(manifest 的 `groups.grantLayers`:
`platform` → `brand` → `user`):每个 agent 取最具体的、有条目的那一层,空条目表示该品牌或该用户被禁用。你只会
看到结果 group,所以两个不同品牌的用户在你这里可以有不同的授权。同一个 token 上还有终端用户的品牌 id
(`invocation.brandClaim`,即 `brand` claim,平台按服务端绑定写入,用户没有品牌时不带)。你的 agent 要按品牌
区别行为时可以读它;它**不是**授权依据 —— `cognito:groups` 已经包含了品牌那一层的授权。

**加 skill 不需要重新配 authorizer,也不需要重新部署 runtime。** 这是 2026-08-15 改的。
以前门口那份列表枚举了每个 skill,而 `CONTAINS_ANY` **没有通配符**,于是被授了新 skill 的
用户在门口被拒、且没有任何日志。那份枚举**换不来任何门禁强度** —— 门口只要命中任意一个就
放行,而容器随后用同一个 claim 做同样的判断。

**你的容器必须自己做 skill 层判断。** 门口只回答"能不能碰这个 agent",一个只持有
`a2a-<cardName>` 而没有任何 skill group 的调用方**会通过门口**。参考实现:
`a2a-agent-registry/common/server.py` 的 `skills_from_claims` + `enforce_allowed_skills`
(空集合 → 拒绝,而不是"不限制")。

**会改门口 group 的只有一件事:改卡名。** group 名按卡名编,改名对每个执行点都是一个新
agent,原有授权不会跟过去。

### 3.2 生成正确的配置

```bash
./venv/bin/python scripts/a2a-authorizer-contract.py --card path/to/card.json
./venv/bin/python scripts/a2a-authorizer-contract.py --record-id <recordId> --format cli
```

输出可以整段贴进 `UpdateAgentRuntime` 的 `authorizerConfiguration`。注意
`update-agent-runtime` 是 **full PUT** —— `roleArn`、`agentRuntimeArtifact`、
`networkConfiguration` 也要原样传回,否则会被清掉。

### 3.3 两个方向的静默失败

| 配错的方式 | 后果 | 你会看到什么 |
|---|---|---|
| `customClaims` 缺失或写松 | **池子里任何登录用户都能调你的全部 skill**,授权层等于不存在 | 什么都看不到。一切正常工作 |
| pool / audience 配错 | 已授权用户被门口拒掉(401) | 编排器照样注册工具,模型调用后返回 `A2A agent call failed: ...`,然后道歉 |

两种情况下 Registry 状态都是 `approved`。**这两种现在都过不了审批门(§5)。**

---

## 4. 卡本身的约束

- **卡名和每个 skill id 必须匹配 manifest 的 `groups.namePattern`**
  (`^[A-Za-z0-9][A-Za-z0-9_-]*$`)。group 名是 `a2a-<cardName>.<skillId>`,`.` 是分隔符;
  名字里有点、空格或其他字符 → 编不出 group 名 → 授权被**静默跳过**(只有一行 warning)。
  group 名总长上限 128。
- **卡必须能通过真正的 A2A schema 校验**。缺 `capabilities` / `defaultInputModes` /
  `securitySchemes` 会被 Registry 拒,报 "does not match any supported version" ——
  听起来像版本问题,其实是完整性问题。manifest 的 `card.requiredFields` 是清单。
- **`securitySchemes` / `security` 请从 manifest 的 `card.securitySchemes` 原样抄,把
  `{cardName}` 换成你的卡名。** 这是 manifest 里唯一一段"也要放进卡里"的内容,因为
  `securitySchemes` 是 A2A 协议字段:调用方是读它来决定发什么凭证的。当前这套部署的答案是
  **平台代终端用户换来的 access token**(scheme 名 `exchangedUserAccessToken`,`openIdConnect`,签发者就是
  authorizer 校验的那个 discoveryUrl),授权靠 `cognito:groups` claim —— **没有 m2m token,没有第二个
  header,用户自己登录拿到的 token 会被拒**。从 3.0 manifest 抄来的卡还写着 `endUserIdToken`,要换掉。
  `security` 里的 scope 列表是**空的**:A2A 没有"必须持有某个 group"这种字段,所以那条要求
  写在 description 里,机器可读的规则在 `groups.doorGroup`。
  > 这个字段是**声明性**的:平台没有任何地方读它来做授权判断(判断在你的 Runtime
  > authorizer)。所以声明了不等于安全,而**声明错了会把相信你的调用方全部坑死** —— 他们
  > 会去取一个门口不认的凭证,而卡片告诉他们这么做是对的。`scripts/a2a-preflight.py` 会把
  > 不一致报成 `card-security-mismatch`(note 级,不拦部署)。
- **改一张已 APPROVED 的卡会把记录打回 `DRAFT`**,需要重新审批。授权不会丢:撤销扫描给
  in-flight 记录留了一个重新审批窗口(manifest 的 `lifecycle.reapprovalGraceSeconds`,
  默认 1 小时)。
- **`DEPRECATED` 是终态** —— 之后任何状态变更都会失败。记录**不会**消失(2026-08-24 复测):
  它仍以 `status=DEPRECATED` 列出,`GetRegistryRecord` 也照常返回;要清掉它得
  `delete_registry_record`。恢复只能重建,而重建会得到新的 recordId,原有授权全部失效。想临时停用请用 `reject`(可以再批准),**不要用 `deprecate`**。
- **改卡名 = 发一个新 agent。** 工具名、group 名、按 recordId 存的授权会同时变或失配。
  这条工具兜不住,需要你自己有版本纪律。
- **默认拿不到用户原话。** 编排器委派时发给你的是它**转述**后的请求,不是用户输入的原文。
  如果你的 agent 必须判断用户自己的话(情绪、明确的同意),在卡的
  `capabilities.extensions` 里声明 manifest 的 `invocation.userUtteranceExtension`
  (`urn:smarthome:a2a:ext:user-utterance:v1`),编排器才会把本轮原话(截断到 2000 字符)
  放进 `Message.metadata.userUtterance`。这个声明在管理员审批的那条记录上,所以谁能拿到
  用户原话是审批时决定的。原话**没有经过验证**:它是调用方的输入,只能用来处理调用方本人
  的事。目前只有平台自己的 `customer-service-agent` 声明了它。

---

## 5. 系统怎么检查你 —— 而且这是**审批门**

`GET /registry/records?action=a2a-conformance`,控制台的 A2A Agents 页有一列 **Authorizer**:

- 从你的卡 `url` 回溯到 Runtime(经 A2A gateway 的 target,或 target 建好之前的 runtime URL),
- 读它的 `authorizerConfiguration`,
- 与卡推出的期望值比对,按方向报告。

**2026-08-15 起这不只是报告:不合规的 AGENT 记录批不过去。** 审批返回 409 并附上具体
finding。哪些拦、哪些不拦:

| 严重度 | 含义 | 审批 |
|---|---|---|
| **`open`** | 有人能调到他不该调的(如 `customClaims` 缺失) | **拦** |
| **`closed`** | 已授权的人被拒(如 pool / audience 配错,或 authorizer 还在用旧的 per-skill 列表) | **拦** |
| `info` | Runtime 读不到(比如在别的账号) | 放行,报告 |

`info` 不拦是刻意的:"读不到"不等于"配错了"。**把能用的东西报成红色,是让检查被忽略的最快方式。**

"还在用旧的 per-skill 列表"(`claim-skill-groups-only`)以前是 `info`:那时每个被授权的人都持有
per-skill group,门口命中任意一个即放行,runtime 是能用的,只是还带着"加 skill 要重部署"的耦合。
2026-10-02 起全授权的调用方只带门口 group 和 `a2a-<cardName>.*`(§3.1),这种 authorizer 会把他们拒在门外,
所以它现在是 `closed`,批不过去。修法是重跑 `scripts/a2a-authorizer-contract.py`,把 `customClaims` 换成门口
group,授权数据不用动。

这样纠错回路完全在你这边:失败信息里直接给你要跑的命令,不需要经过点 Approve 的那个人。
平台管理员可以 `?force=true` 强制批准,但会写进记录的 `statusReason` 留痕。

---

## 6. 以前要找平台团队、现在自动的事

- **A2A gateway target。** 所有委派都走一个专用 gateway(集中出口、每 target 审计、Cedar per-agent kill
  switch),而且**这是必经之路,不是可选项**(manifest 的 `gateway.optional` 为 `false`):编排器发出的 token
  是发给 gateway 的,只有 gateway 能换出你的门认的那个 token,卡的 `url` 直接指向 runtime 时调用会在你自己的
  门口被拒。流程是:先用 runtime URL 注册(平台靠它读你的 authorizer),记录 APPROVED 之后
  `POST /registry/records?action=a2a-gateway-reconcile&apply=true` 会按 manifest 的
  `gateway.targetNameTemplate`(= 你的卡名)给你建一个做令牌交换的 target,
  然后把卡的 `url` 改成 `gateway.targetUrlTemplate` 填好的地址。
  reconcile 按 **runtime 而不是 target 名字**匹配已有 target,所以重复跑不会建出重复项。
- **进了 gateway,委派内容会先被筛查(2026-10-02 起)。** 平台在 A2A gateway 上给每个 target 挂一条 guardrail
  forbid(`Guardrail_A2A_In_<target>`):`message/send` 的全部文本(`$.params.message.parts[*].text`)先过 Bedrock
  Guardrails 的 PromptAttack(JAILBREAK + PROMPT_INJECTION,最大分 > 0.4),命中就在 gateway 上拒掉,你的容器收不到
  这次调用,自己的日志里也就没有它(A2A gateway 也不记策略评估)。只筛**入站**,你的回复不筛。策略按 gateway 的 `A2ADelegationPermit` 列出的 target 逐条生成,由平台跑
  `scripts/apply-guardrails.py` 写入,新 target 要等平台重跑一次。实测:2/2 恶意委派被拒(约 0.7–0.8 s),2/2 良性
  通过;8 条全部 ACTIVE 时,经编排器的 6 次真实委派全部通过。它只拦提示词攻击,委派文本里的其他内容仍由你的容器处理。
- **Dashboard 统计。** 不再需要有人把你的 runtime ARN 加进 `DASHBOARD_EXTRA_RUNTIME_ARNS`。
  白名单现在从 Registry 的 APPROVED 记录推导(卡的 `url` → runtime ARN),APPROVED 就在里面。

---

## 7. 自己验证,不需要我们在场

### 7.1 部署之前:离线 pre-flight(可以放进你自己的 CI)

**这一步不需要我们账号的任何权限。** 把 §1 的 manifest 存成文件,和你的 card 一起喂给它:

```bash
python scripts/a2a-preflight.py --card card.json --manifest manifest.json
python scripts/a2a-preflight.py --card card.json --manifest manifest.json \
    --authorizer authorizer.json          # 顺便把要部署的 authorizer 一起核
python scripts/a2a-preflight.py --card card.json --manifest manifest.json \
    --print-authorizer > authorizer.json  # 直接生成应该部署的那份
python scripts/a2a-preflight.py --card c.json --manifest m.json --json  # 给 CI 解析
```

**只要两个文件**:`scripts/a2a-preflight.py` 和 `shared/a2a_preflight.py`,并排放在
任意目录,`python3` 就能跑 —— 纯标准库、不碰 AWS、不读我们的仓库。把这两个文件拷进你的
CI 即可,`block`/`risk` 时 exit 1。

**它的规则是从 manifest 里读的,不是从我们代码里读的。** 两个后果:你能自己跑;而且
manifest 里没有的规则它会报 `manifest-incomplete` 而**不是**回落到某个默认值 —— 否则
"公布的契约"就会悄悄不再是真正的契约。

它拦住的每一条,都是**不拦就会在很靠后、而且以误导性面目出现**的问题:

| 它报什么 | 不拦的话你会看到 |
|---|---|
| `card-incomplete` | Registry 拒绝并说 "does not match any supported version" —— 听起来是版本问题 |
| `card-name-unencodable` / `skill-id-unencodable` | 授权被**静默跳过**:管理员看到"已授权",用户在门口被拒 |
| `group-name-too-long` | 卡完全合法,但那个 skill **永远授不出去**,而且只有真去授权时才发现 |
| `url-unresolvable` | 我们没法从 url 回溯到 runtime,于是合规检查和路由都做不了 |
| `wrong-audience` / `wrong-client` | 门认的 audience 或 client 不是 gateway 换出来的那个:每一次委派都被拒 |
| `front-door-open` | 只配了 audience 没配 `allowedClients`:能用,但任何能做令牌交换的工作负载都能绕过 gateway 调你 |
| `claim-skill-groups-only` | authorizer 列的是 per-skill group 而不是门口 group:授了全部 skill、token 里只有 `.*` 的用户在门口被拒 |
| `manifest-version-unknown` | 你的 pre-flight 和 manifest 不是同一个大版本,它判的规则可能已经不是真正的规则 |
| `no-claim-check` | **池子里谁都能调你的全部 skill,而且一切看起来都正常** |

`no-claim-check` 是 `risk` 而不是 `note`,并且**会让 exit 1** —— 它的生产症状就是"能用"。

pre-flight 通过 ≈ 审批门(§5)会通过:两边的 authorizer 判定有测试双向钉住,所以我们不会
在 pre-flight 说行、在审批时说不行。

### 7.2 部署之后:真的打两次

```bash
./venv/bin/python scripts/a2a-delegation-smoke.py --record-id <recordId> --offline

./venv/bin/python scripts/a2a-delegation-smoke.py --record-id <recordId> \
    --granted-user alice@example.com --ungranted-user bob@example.com
```

它断言**两个方向**:被授权的拿到 200 和真实回复,**没被授权的在门口拿到 401/403**。

第二条才是关键。只测第一条的话,一个 `customClaims` 完全缺失、池子里谁都能调的 agent
**也会通过**。脚本还会拒绝给出无意义的结论:如果你传的"未授权用户"其实持有这个 agent 的
group,它报 FAIL 而不是 PASS;5xx 或传输错误也算 FAIL,因为那不能证明门是关着的。

---

## 8. 最小检查清单

1. 从 Admin Console 复制 **平台契约(manifest)**,存成文件,钉住 `manifestVersion`
2. `scripts/a2a-preflight.py --card ... --manifest ... --print-authorizer` 生成 authorizer
3. `scripts/a2a-preflight.py --card ... --manifest ... --authorizer ...` **exit 0**
   —— 第 4–6 步的错这里全都会先被拦下来
4. 容器里自己做 skill 层判断(空集合 → 拒绝),并把 `a2a-<cardName>.*` 展开成你自己卡上的全部 skill
5. Runtime 部署完成,`protocolConfiguration.serverProtocol = A2A`,authorizer 配好
6. 卡的 `url` 指向你的 runtime invocations 地址
7. 提交记录到 Registry 并等审批 → `APPROVED`(不合规会 409 并告诉你哪里)
8. 让管理员授权(全局、按品牌或按用户),然后跑一次带两个用户的 smoke test
9. 需要的话:`action=a2a-gateway-reconcile&apply=true` 进 gateway

把第 3 步放进你的 CI。它不需要我们账号的任何权限,所以从此我们不在你的排错回路里。

## 9. 我们不会下放的两件事

- **审批和授权。** 注册让你**可被授权**;是否授权是平台的决定。否则一个 agent 可以给
  自己授权。
- **接受本平台的 Cognito 池。** 共享用户就意味着共享身份提供方。能弱化的只是"怎么知道
  这些值"(→ manifest),不是"要不要知道"。
