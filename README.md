# 电厂工单推送审核智能体（PowerOps Review Agent）

**智维工作室 · 复赛演示版**　[源码分支](https://github.com/Hugo-Tian/powerplant-review-agent/tree/competition/demo-20261215) · [生态使用与贡献说明](ecosystem/ecosystem_report.md) · [EvidenceCheck 独立 Skill](ecosystem/evidencecheck/SKILL.md)

在有仓库访问权限的环境中运行 `git clone --branch competition/demo-20261215 --single-branch https://github.com/Hugo-Tian/powerplant-review-agent.git`。进入仓库根目录，按下文“部署与快速上手”启动，随后选择“三分钟演示”。只想验证数字与引文核对时，可直接运行独立 Skill 的两个示例，无需模型密钥。

> **工单分类 v2（2026-11-18）**：缺陷状态为有缺陷 / 无缺陷 / 待确认；处理优先级仅为紧急 > 高 > 普通。无缺陷显示正常、优先级为空；信息不足显示待确认，不能当成正常。设备功能状态仍独立使用 normal / degraded / failed。
> 工单理解输出改为 `defect_review` 和 `priority_review`；`level_review` 仅作为旧响应兼容/升级摘要。历史重要映射高、一般/建议映射普通，并保留原始值。历史等级不推断缺陷状态。旧报告的效果数据与只升不降说明属于旧协议，不能作为新版验证结果。迁移说明见 [PRIORITY_V2](docs/PRIORITY_V2.md)。


> openJiuwen 智能体创新大赛参赛作品 · 方向：办公（流程自动化）/ 设备互联
> 许可证：Apache-2.0 · 所有演示数据均为模拟数据

火电厂每天产生大量设备缺陷工单，系统要决定“这条工单该推给哪位专工”。本作品在规则推荐模型之上，加入大模型工单理解和一个基于 **openJiuwen ReActAgent** 的审核智能体：对分数模棱两可的推送，智能体自己决定查什么（工单、评分构成、用户画像、相似历史工单与当时的人工结论、同机组近况、本人审核习惯、假设试算、推送规程、设备—部件知识库），给出“推送 / 不推送 / 需人工判断”的建议和可追溯的证据；还可以用 **openJiuwen 多智能体团队**（工单理解 → 调查 → 复核）复核结论，并反向判断这条工单还应推给谁；人工确认或修改后，系统再从反馈中学习权重和画像，但每项调整都要人批准才生效。

![系统总体架构](docs/images/architecture.png)

![推送工作台与审核助手（多智能体团队，模拟数据）](docs/images/ui_workbench_agent.png)

## 应用场景

- **用户**：电厂运维专工（汽轮机、电气、锅炉等）与值班审核人员。
- **痛点**：工单量大、描述不规范；按设备类型粗推，专工被无关工单淹没，关键缺陷又可能漏推；人工逐条审核推送结果耗时，审核依据也不留痕。
- **作品做什么**：大模型把非结构化工单转成受约束的标签；评分模型给出个性化推送分；审核智能体只处理“需重点审核”的那一部分，像值班工程师一样调查并留下证据链；人的每次确认/修改都变成可审计的学习信号。

## 技术架构

```text
新工单 ─► ① 工单理解：规则 + TF-IDF + 大模型（词表白名单 / 原文引用校验 / 缺陷与优先级分开判断）
       ─► ② 用户画像：手工基础兴趣 + 行为学习（时间衰减 + 饱和函数）
       ─► ③ 四维加权评分 v2（设备 / 行为 / 岗位 / 厂家，紧急保底，岗位专属权重）
       ─► ④ 相似历史工单 + 重点审核分流（含文本检查：未识别设备、字段与原文不符、设备词只作地点）
       ─► ⑤ 审核智能体（openJiuwen ReActAgent）
              Thought → Action（9 个只读工具，LocalFunction 注册）→ Observation，最多 8 次工具调用
              或多智能体团队（openJiuwen HandoffTeam）：理解 → 调查 → 复核（可退回一次），附漏推 / 多推提示
              └► submit_conclusion ─► 结论护栏：证据须来自本次调用的工具、数字须可在返回中找到、矛盾即降级
       ─► ⑥ 人工确认 / 修改 ─► 反馈学习（有效反馈自动校准岗位权重，画像建议和新词由人工审核）
存储：SQLite（工单、推送历史、反馈、行为、画像、智能体调查记录）  界面：Vue 3 工作台
知识：推送规程（core/policy.py）、设备—部件知识库（70 个部件、180 个叫法）
```

详细说明见 [系统架构说明](docs/competition/ARCHITECTURE.md)。

审核智能体（单条推送的调查）有三个可互换的引擎，接口、存储和界面完全相同：

| 引擎 | 文件 | 说明 |
|---|---|---|
| openJiuwen（默认） | `core/agent_openjiuwen.py` | openJiuwen agent-core `ReActAgent` 驱动推理-行动循环；工具以 `LocalFunction` 注册到 `ability_manager`；`AFTER_MODEL_CALL` 回调记录推理过程。需 Python 3.11–3.13 |
| openJiuwen 多智能体团队 | `core/agent_team.py` | openJiuwen `HandoffTeam` 编排工单理解员、调查员、复核员三个 ReActAgent，用 `transfer_to` 交接；结论由代码汇总校验；另给出可能漏推 / 多推的专工 |
| 内置 | `core/agent.py` | 自写的工具调用循环，用于没有安装 openjiuwen 的环境（如 Python 3.14） |

由环境变量 `AGENT_ENGINE=openjiuwen|openjiuwen_team|builtin` 选择，未设置时装了 openjiuwen 就用它。`GET /llm/status` 返回当前引擎。

## 功能详解

- **模型工程化**：独立 `PushPredictor`，复用规则与 TF-IDF 提取、四维匹配评分，提供结构化接口、输入校验和推送理由。
- **全栈开发**：Vue 3 + Vite、FastAPI + Swagger、SQLite，实现工单导入、新建预测、查询排序和持久保存。
- **行为驱动画像**：查看详情、查询、下载、点赞等行为写入 SQLite，按原论文公式（动作权重 × 停留时长 × e^(-λΔt)）累加，再用饱和函数换算为兴趣（少量点击不会把兴趣拉满）；模拟岗位的手工兴趣作为基础值，行为只会在其上提高兴趣。
- **大模型工单理解（可选）**　模型提取标签并分别核对缺陷状态与处理优先级。保留原填报值，模型建议需有原文依据。新词只进入待确认列表。未配置或调用失败时使用规则提取，结果按工单内容缓存在 SQLite。
- **相似历史工单**：本地按“文本字符 n-gram TF-IDF × 0.7 + 标签重合度 × 0.3”检索相似工单，不调用外部接口；详情里列出相似工单及它们当时被人工确认还是修改、修改理由是什么。
- **AI 推送解读**：在详情面板点击“生成 AI 解读”，大模型根据评分明细、用户画像和相似工单写一段说明。它不改变分数，引用的相似工单必须是真实存在的，结果缓存。
- **重点审核分流**：分数落在 0.4–0.6 灰区、大模型上调了等级、大模型识别出规则没覆盖的设备、大模型调用失败、本人曾修改过相似工单且修正分与本条分数相差超过 0.15、未识别出设备、设备类型字段在原文中没有出现、设备词只出现在地点描述中（如汽机房、主变区域），满足任一条件的推送会标为“需重点审核”并写明原因，其余可以快速过一遍。
- **反馈学习（学习与评估页）**：用人工审核结果计算模型与人工的一致程度；反推一组更贴近人工判断的四维权重；把反复出现的人工修改转成画像调整建议（附依据，启用大模型时附 AI 复盘）；审核大模型发现的新词并加入词典。保存有效反馈会自动校准岗位权重并留存修改记录。紧急推送、无缺陷记录和由岗位规程直接定分的样本等不参与校准。单独请求权重拟合只会生成建议，画像建议和新词仍需人工审核。
- **审核助手 Agent（openJiuwen ReActAgent）**：对“需重点审核”的推送，大模型自主决定调查步骤，从 9 个只读工具中选用：工单、评分构成、用户画像、相似工单及人工结论、同机组工单、本人审核历史、假设试算、推送规程、设备—部件知识库。最多 8 步，最后给出“建议推送 / 不推送 / 需人工判断”、建议分和证据。每条证据必须来自本次实际调用过的工具，证据里的数字必须能在本次调查的工具返回中找到（允许四舍五入），否则标为“未核实”；没有有效证据或结论自相矛盾时降级为“需人工判断”。完整调查过程留档，Agent 不修改任何分数，“按建议审核”只是预填表单，仍需人工保存。
- **这条工单推给谁**。一个 openJiuwen 审核智能体读取工单及原文依据、全部在册岗位的职责与当前匹配结果，复核紧急程度，逐个岗位给出本机组和其他机组的接收建议。程序将建议展开到个人，标出可能漏推、多推和需人工判断的人员。疑似紧急交值班人员确认。工作台保留工具调用记录和待补问的问题。
- **值班台**。值班人员可批量审核重点工单，核对疑似紧急的原文依据和确认后涉及的人员，查看最近的漏推、多推及紧急快速通道记录。
- **值班长（跨工单）**：一个 openJiuwen 智能体读一个班次的全部工单，找出同一机组同一设备接连出问题、重复录入、应升级的工单，给值班人员提醒（只给建议）。
- **成本**。每次调查记录实际 token 用量。旧版多岗位代理的模拟评测曾测得每条工单约 1–2 分钱（deepseek-flash）。单个工单审核智能体的成本需用新运行记录测量。
- **串行团队（openJiuwen HandoffTeam，保留作对照）**：理解员不看评分只读原文，判断实际设备（须引用原文）、实际等级和应接收人；调查员在此基础上调查；复核员专门质疑调查结论，可退回一次；复核最终仍有异议时降级为“需人工判断”。理解员给出的应接收人与系统当前推送对比，提示可能漏推、可能多推的专工。
- **设备—部件知识库**：70 个部件、180 个叫法，对应所属系统、设备代码和负责岗位（通用专业常识）。无歧义的叫法启动时加入规则词典，有歧义的只供智能体查询和分流提示。
- **多专业会诊**：接单员判断信息是否足够（不够就列出待补充的问题）；机务、电气、热控专家互不可见地独立诊断，有分歧时交叉质询一轮；主持人按证据强度排序原因、确定责任专业，不收敛时给出现场检查项；安全审核员判断作业类型，系统按规则表生成安全措施清单（可否决）；再按技能、班次、在手任务推荐检修人员。工作台“多专业会诊”面板，`POST /orders/{id}/consult`。
- **热控岗位**：第四个岗位（热控专工）和“热工测点 / 仪表”设备代码；推送规程写明测点故障归热控、设备真实异常不推热控。
- **功能失效 / 劣化**：工单理解额外判断每个设备的功能状态（失效：功能已失去，含冗余全部失去；劣化：能力下降、冗余减少、趋势变坏；正常：只是测点故障），须引用原文。失效会进入重点审核；等级复核没判紧急时转值班人员确认。分类参考英文维修工单数据集 MaintIE。
- **困难工单评测与专工盲评**：95 条刻意构造的难例（主集 + 五批留出集，留出集在相应改动前提交），分批比较规则、单智能体、团队和按岗位调查；专工盲评表只给专工看工单原文，用来检验系统和我们自己的标注。
- **评分公式 v2**：负责机组的工单只有设备对口或紧急时才拿满岗位分，避免同机组无关工单带固定底分；每个岗位可以有自己的四维权重。
- **批量重新推送**：原每日 07:00 定时任务改为 `POST /push/run` 手动触发，用最新画像对全部工单重新评分，结果没变的不新增历史。
- **人机协同**：人工确认/修改后刷新可读，原模型结果及每次反馈保留；新预测重新进入待审核状态。

**效果口径**：文档中出现的一致率、平均误差等数字，参照的都是 `scripts/simulate_review.py` 的规则审核结论，数据都是模拟工单，只能说明流程和约束按设计工作，不代表真实电厂效果（见 [数据来源说明](docs/competition/DATA_STATEMENT.md)）。评分是规则与画像驱动的匹配分，未提供监督训练权重。匹配分不是正确概率；`confidence` 返回 null，界面显示“未校准”。模拟画像权重是演示输入。人工反馈不自动训练模型，不展示准确率/召回率。

## 部署与快速上手（Windows）

**首次运行请双击 `launch_demo.bat`。** 需要 Python 3.11–3.13 和 Node.js 20.19+（含 npm）。实测 Python 3.13.7、Node.js 24.14.1。启动脚本优先通过 `py` 选择 3.13、3.12 或 3.11，亦可使用 PATH 中的兼容 Python。

1. 若要演示智能体，请将 `llm.env.example.bat` 复制为 `llm.env.bat`，只取消一个服务商的配置注释并填入自己的密钥。保留本地副本，勿上传。没有模型配置时可体验规则评分和人工反馈。
2. 运行 `launch_demo.bat`。首次执行需要联网，脚本会创建 `.jiuwen-venv`，安装并检查依赖，执行 `npm ci` 和 `npm run build`，验证 openJiuwen 导入。后续启动会复用环境和前端产物。依赖清单或前端输入变化时会重新准备对应部分。
3. 启动后会打开 [工作台](http://127.0.0.1:8000/)，[API 文档](http://127.0.0.1:8000/docs)可查看接口。按 Ctrl+C 停止。随后可按下方“三分钟演示”核对工作流。使用外部模型时请只输入模拟资料。

在项目根目录用 PowerShell 执行以下命令可做安装自检，或在指定端口手动打开页面。

```powershell
.\launch_demo.bat --check
.\launch_demo.bat --port 8001 --no-browser
```

自检会准备后端和页面，检查引擎导入和模型配置状态，不启动服务、不请求模型。实际推理需通过新工单和工具记录核对。若环境损坏，关闭应用后将原 `.jiuwen-venv` 改名备份，再运行自检。请勿删除 `data` 目录。若首次安装因 Windows 路径长度限制失败，请将仓库放在较短的目录下。

如需分步部署，可双击 `setup_openjiuwen.bat` 仅准备后端，在 `frontend-vue` 中依次执行 `npm.cmd ci`、`npm.cmd run build`，回到根目录运行 `.\start_demo.bat`。仅使用内置引擎的独立环境见 `setup_venv.bat` 和 `requirements-demo.txt`。依赖见 `requirements-openjiuwen.txt`、`frontend-vue/package.json`，许可证见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。

SQLite 自动创建于 `data/demo.sqlite3`，重启保留；`DEMO_DB_PATH` 可指定其他数据库文件。开发前端时保持后端运行，在 `frontend-vue` 执行 `npm run dev`（http://127.0.0.1:5173，代理到后端，可用 `DEMO_API_TARGET` 修改）。

## 接入大模型（可选）

配置 `llm.env.bat` 后重启 `launch_demo.bat` 即可（模型 `deepseek-flash`，已关闭思考模式；`deepseek-chat` 已于 2026-07-24 下线）。换其他服务商可参考 `llm.env.example.bat`。支持任何 OpenAI 兼容接口（DeepSeek、通义千问、本地 Ollama 等）和 Anthropic Claude。启动后左下角显示“大模型：模型名”即为启用。

- 工单理解结果按“提示词版本 + 模型 + 工单原文 + 等级”缓存；更换模型或修改工单内容会重新调用。单独发起审核或调查还会产生额外的模型请求。
- 导入 320 条模拟工单时会产生 320 次调用（4 条并发），请留意费用；本地 Ollama 不产生费用。
- `GET /llm/status` 查看是否启用，`GET /terms/candidates` 查看大模型发现的词表外新词。

## 三分钟演示

### 新建一条模拟工单并现场审核

1. 访问 `http://127.0.0.1:8000/llm/status`，检查 `enabled` 为真，`agent_engine` 为 `openjiuwen` 或 `openjiuwen_team`。无密钥可体验规则评分和人工操作，无法完整演示模型审核。
2. 在“值班调度台”点击“新建工单并自动派审”，选择“励磁双通道故障（低报紧急）”。核对原文、填报优先级“普通”和机组 #1。默认勾选自动派审，保存后为 8 位虚构专工计算匹配分，并按风险分层复核。
3. 核对整单推送结论和工具调用。若想单独演示“主审加独立校验”，建单时取消勾选自动派审，点击“保存并预测”，再展开“模式对照与手动重审（评委实验区）”选择该模式并审核。若出现疑似紧急提示，模拟值班人员核对后再确认或驳回。
4. 进入“专工收件箱”，选择 #1/#2 电气专工。默认列表包含正式接收记录和已发到本人的站内预警。其他待核对候选人、未派审的初筛结果可在“全部记录”查看。核对个人评分、提交反馈，再切到 #3/#4 专工检查接收范围。站内预警只在演示系统中可见，不接入电厂生产系统。请使用合成工单，模型服务可能按调用收费。

### 备用展示库

先正常启动一次以初始化 `data/demo.sqlite3`，再停止服务后生成展示库。展示库用于讲解既有结果，回放时应标明预计算状态。现场演示请保留上面的新工单执行环节。

```powershell
.\.jiuwen-venv\Scripts\python.exe scripts\make_showcase_db.py --env-file llm.env.bat   # 约 3 分钟，复制演示库并预先跑完智能体
start_demo.bat showcase                                                               # 用展示库启动
```

展示库在 `data/demo_showcase.sqlite3`（不进仓库，可随时重建），里面预置 6 条工单，建议按这个顺序讲（搜索工单号，点开详情，看“审核助手”和“这条工单推给谁”）：

| 工单 | 讲什么 |
|---|---|
| HOLD-C01 | 设备字段误填“发电机”，规则给汽轮机专工 0.21 分会漏推；智能体纠正，提示汽轮机专工漏推、电气专工多推 |
| HARD-B06 | “汽轮机厂房屋面漏雨”：设备词只作地点，规则多推；按岗位调查判为不推 |
| HOLD4-16 | DEH 失电跳闸：本机组紧急，快速通道，三个专业都必须推送 |
| HOLD4-01 | 润滑油压偏低，填报“一般”：紧急程度智能体判紧急、等级复核判重要 → 疑似紧急；到左侧“值班台”看待确认列表，点“确认为紧急”演示值班确认 |
| HOLD3-08 | #3 炉水冷壁泄漏（其他机组紧急）：只推锅炉专工作参考，不推其他专业 |
| HOLD4-12 | 胶球清洗收球率低：相关设备，不推送 |

模型输出可能变化，生成脚本会打印每条的实际结果。上表是场景说明，请按当前记录展示并解释差异。
注意：在展示库里点了“确认为紧急”后，这条就不再是待确认状态；需要再演示时重新生成展示库。

### 可选的批量体验

0. 左下角显示“大模型：deepseek-flash”，启动窗口显示 “Review agent engine: openJiuwen ReActAgent”。

1. 在“专工收件箱”选择“汽轮机专工”，点击“导入模拟工单（320 条）”。在“全部记录”查看当前岗位的预测结果。重复导入会跳过已有工单。
2. 按匹配分排序，搜索工单、筛选审核状态，点击标题查看四维评分、提取标签和推送理由。
3. 点击“确认”；再点击“修改”，填写修正分数/类型及理由。刷新页面核对保存结果和反馈历史。
4. 多点几条工单查看详情，画像栏会出现新学到的兴趣；点击“按最新画像重新推送”，结果变化的工单重新进入待确认。
5. 筛选“需重点审核”，在详情里点击“让审核助手调查”，查看它一步步调用了哪些工具、给出的建议和证据；也可以用“批量预审”一次处理多条。用 `AGENT_ENGINE=openjiuwen_team` 启动时，还会看到复核意见、工单理解和可能漏推 / 多推的专工。
6. 返回“值班调度台”，点击“新建工单并自动派审”，输入设备与异常原文。也可在“专工收件箱”切换岗位并导入同批工单，对比推荐差异。

### 工单审核模式与评测

最新结果见[第三轮四模式实测与消融实验](docs/2026-12-13-03-四模式实测与消融实验.md)。本轮补充了分阶段用量、值班模拟、人工核对原因和三岗与五岗的路由对照。下方模型对比表保留[第一轮结果](docs/2026-12-13-01-分层审核改造回顾.md)，证据规则和确认流程的变化见[第二轮报告](docs/2026-12-13-02-风险审核迭代报告.md)。

用本次保存的模型记录离线复算，无需密钥。输出文件须使用未占用的路径。

```powershell
.\.jiuwen-venv\Scripts\python.exe scripts\dispatch_ablation.py data\eval\multi_vs_single_round3_20261213.json --out data\eval\ablation_recheck.json
```

各审核模式发现“无缺陷”与原文风险或失效线索冲突时会转值班核实，离线也能处理。重新审核不会关闭未决事项。工作台和值班台提交确认时携带正在查看的 `run_id`，若记录已更新或已处理，接口返回 409，请刷新后核对。

本地可用以下命令运行 6 组、84 张模拟单的五岗位路由检查。加 `--strip-demo` 可去掉合成数据固定前缀。命令只检查分流，不调用模型。

```powershell
.\.jiuwen-venv\Scripts\python.exe scripts\eval_multi_vs_single.py --route-only --all-holdouts --five-roles
```

在“值班调度台”打开一张工单，展开“模式对照与手动重审（评委实验区）”选择审核模式。建单默认按风险分层。协作审核接口 `POST /orders/{event_id}/multi-agent-review` 支持以下三种 `mode`。

| 模式 | 审核流程 |
|---|---|
| `multi_tiered` | 常规明确工单沿用规则，单一专业灰区交给黄道主审。主审发现疑似紧急时先发站内预警，再自动转红道联审一次。初筛已判为风险或职责不清的工单直接进入红道。 |
| `multi_full` | 安全守门员先读原文，各专家共享结论、职责表与名册。有缺陷且没有接收人时，再核对是否漏推。 |
| `primary_verified` | 整单主审给出所有岗位建议，独立校验员核对风险。紧急判断有分歧、缺少接收人或证据时，复核员可凭原文补推或提出补问。 |

当工单原文同时出现多路火检信号失去与燃烧仍不稳定，或双通道故障与切至手动、失去自动跟踪等线索时，系统会单独提示值班核实。四种整单审核模式共享这项检查，工作台和值班台会显示命中的原文。系统保留当前复核等级，已按紧急处理的工单不会因此重复送审。提示基于有限文本规则，仍需人工核对原文。下方历史实验早于这次规则更新。

**黄道转红道。** 主审提出紧急升级时，系统先校验原文引证和工具证据。出现待确认的疑似紧急记录后，调度接口先保存预警和初审记录，再调用安全守门员独立核对。守门员不读黄道结论。岗位专家并行复核，紧急判断不一致或缺少接收人时触发对抗复核。转审阶段共享 120 秒等待预算。联审失败、超时或意见不一致都保留待确认记录。晚到的联审结果不会覆盖已完成的人工决定。

**站内预警与补发。** 预警与正式定级分开记录。疑似紧急时，本机组全部在册专工，以及已匹配或经审核建议接收的其他机组专工，先在专工收件箱看到预警。无需等待人工确认。机组不明时不能推断本机组范围，须人工核对。在调度台或值班台勾选漏推人员，确认紧急后按最新名册补齐本机组并追加勾选人员。按工单当前待确认记录和人员 ID 去重，已预警人员只更新状态。判定不紧急时解除预警，保留常规审核结论。历史记录没有投递凭据时不推定已发。演示仅写入本地 SQLite 并在站内展示，不发短信、不调用现场推送服务。下表为改动前的历史结果。

以下命令用配置的模型，对两组合成留出工单的四种模式各运行三轮。每轮 24 张工单、72 个岗位判断。

```powershell
.\.jiuwen-venv\Scripts\python.exe scripts\eval_multi_vs_single.py --env-file llm.env.bat --repeats 3 --workers 6
```

每个模式保留每轮的岗位判断、守门员采用的等级和引文、复核修订、调用量与耗时。`role_agree` 统计可直接作出的正确判断。`pending_expected` 和 `pending_unexpected` 分别统计紧急候选中参考答案要求推送和无需推送的人次。`emergencies_flagged` 和 `non_emergencies_flagged` 按工单统计进入值班确认的真紧急和非紧急事件。[逐单评测结果](data/eval/multi_vs_single_repeated.json)

第一轮使用 `deepseek-flash`，并发数为 6。每种模式共有 216 个岗位判断。括号内为三轮正确率的实测范围。其余计数是三轮合计，5 张低报紧急单共出现 15 次，19 张非紧急单共出现 57 次。新脚本将自动另存结果，`simulated_duty_agree` 只代表用参考等级模拟确认或驳回之后的正确判断数。

| 模式 | 可直接判对的岗位 | 漏推 / 误推 | 待确认候选中应推 / 无需推 | 其他待人工 | 真紧急送值班 | 非紧急送值班 | 平均 token / 单 |
|---|---:|---:|---:|---:|---:|---:|---:|
| 单主审 | 91.7%（87.5%–94.4%） | 15 / 2 | 0 / 0 | 1 | 0/15 | 0/57 | 13,755 |
| 按风险分层 | 75.0%（73.6%–76.4%） | 3 / 0 | 24 / 24 | 3 | 15/15 | 12/57 | 24,905 |
| 全量岗位专家 | 74.5%（73.6%–76.4%） | 3 / 0 | 24 / 28 | 0 | 15/15 | 14/57 | 30,841 |
| 主审加独立校验 | 77.3%（73.6%–79.2%） | 6 / 0 | 24 / 12 | 7 | 12/15 | 7/57 | 21,835 |

分层模式将 5 张低报紧急工单全部送入红道，同时每轮有 4 张非紧急工单进入值班确认。主审加独立校验三轮都漏报了 `HOLD-D03`（其他机组锅炉爆管并跳闸），复核记录反复要求澄清“模拟”标记是否代表演练。结果反映的是这 24 张模拟工单上的表现。

## 目录与接口

| 路径 | 内容 |
|---|---|
| `core/inference.py`、`core/matching.py`、`core/nlp.py` | 推理、评分、标签提取 |
| `core/llm.py` | 大模型工单理解：服务商适配、词表/原文约束校验、等级复核、缓存与降级 |
| `core/similar.py` | 相似历史工单检索 |
| `core/learning.py` | 权重拟合、画像调整建议、一致性指标 |
| `core/agent_openjiuwen.py` | 审核智能体：openJiuwen ReActAgent 引擎 |
| `core/agent.py` | 审核工具集、结论护栏、内置引擎 |
| `core/agent_dispatch.py`、`core/agent_urgency.py` | 单智能体工单审核，以及可独立调用的紧急程度检查 |
| `core/agent_team.py` | 串行团队（openJiuwen HandoffTeam，作对照） |
| `scripts/scale_test.py` | 员工规模测试 |
| `core/agent_consult.py`、`core/consult.py`、`scripts/eval_consult.py` | 多专业会诊、安全措施、派工与对照评测 |
| `scripts/generate_plant_data.py`、`data/synthetic/roster.json`、`case_library.json`、`orders_large.json` | 虚构人员名单与排班、历史案例库、大批量工单 |
| `core/finetune.py`、`scripts/export_finetune.py`、`scripts/train_lora.py` | 本地模型微调：导出人工审核记录为训练数据、LoRA / QLoRA 训练（管线已就绪，尚未用真实数据训练） |
| `core/policy.py`、`core/knowledge.py`、`data/knowledge/` | 推送规程、设备—部件知识库 |
| `scripts/eval_hard_cases.py`、`data/synthetic/hard_cases*.json`、`data/eval/` | 困难工单评测与结果 |
| `scripts/make_blind_review.py`、`scripts/score_blind_review.py`、`data/blind_review/` | 专工盲评表、答案键与计分 |
| `scripts/simulate_review.py` | 按岗位规则模拟审核（`--undo` 撤销） |
| `docs/competition/` | 参赛材料：需求与场景、系统架构、落地可行性、创意亮点、界面示意、数据来源、既有基础与新增贡献、参考文档、开发日志 |
| `docs/diagrams/`、`frontend-vue/render-docs.mjs` | 架构图源文件；生成架构图 PNG 与文档 PDF |
| `scripts/evaluate.py` | 命令行输出一致性指标与权重拟合结果：`python scripts/evaluate.py [数据库路径]` |
| `core/profile_builder.py` | 行为 → 画像构建（原 PostgreSQL 版 ProfileBuilder 的无数据库移植） |
| `demo_api.py`、`core/sqlite_store.py` | API 与 SQLite 表（工单、预测、反馈、用户、行为、画像） |
| `frontend-vue/` | Vue 管理工作台 |
| `data/synthetic/`、`scripts/generate_demo_data.py` | 可复现模拟数据与生成器 |
| `tests/`、`frontend-vue/tests/` | 后端功能与浏览器流程测试 |

`POST /predict` 返回推送结果，可传显式 `profile` 或只传 `user_id`（使用该用户的行为画像）；`POST /behaviors` 上报行为；`GET /users/{id}/profile` 读取画像；`POST /push/run` 批量重新推送；`GET /orders` 返回工单、历史与当前人工审核结果；`POST /predictions/{id}/feedback` 保存确认/修正。前端通过同源 `/api` 别名访问。详见 [API](docs/api.md)、[推理](docs/inference.md)、[SQLite](docs/sqlite.md)、[模拟数据](data/synthetic/README.md)。

## 本地模型微调（可选）

试点积累了专工审核记录后，可以用它们微调厂内部署的开源模型，再通过 `LLM_BASE_URL` 接入，代码不改。目前仓库里只有模拟数据，没有训练过，训练脚本遇到模拟数据默认拒绝运行。

```powershell
# 1. 导出训练数据（默认排除评测题和规则模拟的审核记录）
.\.jiuwen-venv\Scripts\python.exe scripts\export_finetune.py --db data\demo.sqlite3 --out data\finetune
# 2. 只检查数据（不需要 torch）
.\.jiuwen-venv\Scripts\python.exe scripts\train_lora.py --data data\finetune --dry-run
# 3. 在有 GPU 的单独环境中训练（12 GB 显存可用 --load-4bit 训练 7B 模型）
pip install -r requirements-finetune.txt
python scripts/train_lora.py --data data/finetune --base Qwen/Qwen2.5-7B-Instruct --out runs/lora-v1 --load-4bit
```

说明见《技术落地可行性方案》“本地模型微调”一节。

## 验证

```powershell
# 在 .jiuwen-venv 中运行全部测试。未安装 openjiuwen 时，部分集成测试会跳过。
$env:NO_PROXY = '127.0.0.1,localhost,::1'
$env:Path = "$(Resolve-Path .jiuwen-venv/Scripts);$env:Path"
.\.jiuwen-venv\Scripts\python.exe -W ignore -m unittest discover -s tests -v
cd frontend-vue
npm run build
npx playwright install chromium
npm run test:e2e
```

浏览器测试在 8766 端口使用独立临时数据库，覆盖导入、确认、修改、刷新读取、新建预测、连接异常恢复和移动端布局。测试验证功能，不代表模型效果指标。

原 React 前端、PostgreSQL 后端已归档到 [旧版目录](_legacy/README.md)。新版使用 Vue 和 SQLite，面向本地演示，默认手工填写审核人。部分 API 可启用[角色及令牌校验](api/auth.py)，默认关闭。旧版的工单字段定义仍供合成数据兼容性测试使用。

## 许可证与声明

- 本作品以 [Apache License 2.0](LICENSE) 开源，版权声明见 [NOTICE](NOTICE)。
- 第三方依赖与许可证：[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。
- 既有基础与本次新增贡献：[docs/competition/BASELINE_AND_CONTRIBUTIONS.md](docs/competition/BASELINE_AND_CONTRIBUTIONS.md)；开发日志：[docs/competition/DEVLOG.md](docs/competition/DEVLOG.md)。
- 数据全部为模拟生成，说明见 [docs/competition/DATA_STATEMENT.md](docs/competition/DATA_STATEMENT.md)。
