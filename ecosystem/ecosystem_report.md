# 电厂工单推送审核智能体 · 生态使用与贡献说明

智维工作室 · [项目复赛分支](https://github.com/Hugo-Tian/powerplant-review-agent/tree/competition/demo-20261215) · 2026 年 12 月 23 日

## 工单如何进入 openJiuwen

对同一条工单，值班人员可以核对某位专工的匹配依据，也可以检查整张工单应当交给哪些岗位。这两类任务共用工单和评分记录，审核输出保留在应用内，最终决定由人作出。

| 用户操作 | 框架与项目代码的分工 | 如何核对 |
|---|---|---|
| 让审核助手调查 | [API](../api/routers/agents.py) 选择 [ReActAgent](../core/agent_openjiuwen.py)。宿主将只读查询包装成工具，记录成功调用和返回。模型提交建议后，宿主检查证据、数字和分数 | 查看 `/llm/status` 和该次审核的 `engine`、`steps`、`evidence`、`dropped_evidence` |
| 理解、调查、复核 | 设置 `AGENT_ENGINE=openjiuwen_team` 后重启。[HandoffTeam](../core/agent_team.py) 协调三个角色，允许退回调查。项目代码验证结论，保留补问 | 查看交接与复核意见，运行 [团队集成测试](../tests/test_agent_team.py) |
| 核对整单接收范围 | [单主审](../core/agent_dispatch.py) 用 ReActAgent 读取工单、规程与岗位。按风险分层等模式由[项目编排器](../core/agent_orchestrator.py)选择所需审核步骤 | 在工作台选择模式，对同一输入查看建议名单、处置原因及值班确认状态 |

HandoffTeam 用于单条推送的协作审核。整单四模式对比使用另一条编排流程。规则直接返回的结果和展示库回放均不能证明本次调用了框架。

## 可复用成果 · EvidenceCheck 1.0.0

**已上架的独立工具**　Hugo-Tian 于 12 月 15 日提交了 [EvidenceCheck 工具证据核验 1.0.0](https://agentichub.openjiuwen.com/skills/503696ce67e0451bac8bd1a1665da7a3?version=1.0.0)。12 月 22 日，我们在未登录的 Agentic Hub 市场搜索到这个 Skill，并打开了显示发布者、版本和下载入口的详情页。资产编号为 `503696ce67e0451bac8bd1a1665da7a3`。

**社区已受理的提案**　12 月 15 日，我们在 openJiuwen 的 agent-core 仓库提交 [Feature Issue #3929](https://github.com/openJiuwen-ai/agent-core/issues/3929)，建议为 ReActAgent 增加按工具调用 ID 核对数值证据的示例。提案附有错引案例、接口建议和验收方法。[12 月 21 日的社区回复](https://github.com/openJiuwen-ai/agent-core/issues/3929#issuecomment-7913372794)确认已受理并交由负责人评估。12 月 23 日复核时，Issue 仍为 Open，带有 `status/ACCEPTED` 标签。是否采纳仍待答复，尚无相关 PR 合入。

**离线复现**　从市场下载组件，或在[复赛分支的 Skill 目录](https://github.com/Hugo-Tian/powerplant-review-agent/tree/competition/demo-20261215/ecosystem/evidencecheck)查看全部 5 个文件。下方示例使用合成库存数据，无需电厂工单或模型密钥。

库存查询第一次返回 A 区 13 件，第二次返回 B 区 3 件。若模型引用第一次调用，却写 A 区有 3 件，按字符串片段查找或把两次返回合在一起都可能误判。独立 Skill 逐次核对调用 ID、原文引句、符号、百分号与数字精度，能标出该错误。其他场景可直接更换输入记录。

- [Skill 说明](evidencecheck/SKILL.md) · [校验源码](evidencecheck/scripts/verify.py) · [正确输入](evidencecheck/assets/pass.json) · [错引示例](evidencecheck/assets/review.json)
- 独立运行仅需 Python 3.11+ 标准库。宿主提供本次成功调用的返回记录，模型仅提出待核对的证据。切勿让模型自行编写核验依据。
- 项目在[单条结论校验](../core/agent.py)和[整单审核](../core/agent_dispatch.py)中共享数字核对逻辑。单条模式允许同轮已调用工具的交叉引用，并保留业务阈值例外。整单模式按工具名核对。独立 Skill 默认逐次核对，未设置业务豁免。
- 仅核对来源、原文片段与数值。即使数字出现，也需要人检查对象、单位、否定与业务含义。尚未测量该组件引入后的现场准确率变化。

在仓库根目录执行以下命令。第一条返回 0，第二条返回 1，并分别标出数字不符、引文不符和来源缺失。退出码 2 表示输入错误。

```powershell
python ecosystem/evidencecheck/scripts/verify.py ecosystem/evidencecheck/assets/pass.json
python ecosystem/evidencecheck/scripts/verify.py ecosystem/evidencecheck/assets/review.json
```

在已安装 openJiuwen 的项目环境中，下面的测试通过本机模拟模型服务驱动实际 ReActAgent。它检查模型引用无依据数字时能否转为人工判断，无需外部密钥。

```powershell
$env:NO_PROXY = 'localhost,127.0.0.1,::1'
.\.jiuwen-venv\Scripts\python.exe -W ignore -m unittest tests.test_evidence_skill tests.test_agent_openjiuwen.OpenJiuwenAgentTests.test_unsubstantiated_number_requires_review -v
```

## EvidenceGuard 1.0.0 插件的本地验证

在 EvidenceCheck 的基础上，我们把按调用 ID 核验的流程拆成五个可单独调用的工具，分别用于综合核验、数值与单位检查、跨调用错引定位、来源追溯和报告汇总。调用方可以只查来源，也可以一次拿到全部待复核项。

例如，原始读数为 8 MW，模型写成了 8 kW。两边数值都是 8，插件会提示单位不符。若 A 区库存被写成 B 区的 3 件，插件会列出可能引用的另一次调用，保留原引用供人核实。匹配通过仍需人工判断对象和业务含义。

12 月 23 日，插件压缩包通过 Agentic Hub 命令行工具的本地校验。解压后在 openJiuwen 0.1.19.post3 环境运行 33 项插件测试，全部通过。两条正常样例均匹配，四条异常样例分别识别出跨调用错引、引文不符、来源缺失和单位不符。上述测试只验证本地功能，市场上架状态以 Agentic Hub 公开详情为准。

[插件说明与样例](plugins/evidenceguard/README.md) · [测试用例](../tests/test_evidenceguard.py)

## 如何解释现有实验

[四模式实验](../docs/2026-12-13-03-四模式实测与消融实验.md)在 24 张合成工单上重复三轮。分层模式直接判对 150/216 个岗位，模拟值班确认后判对 198/216。分层相较全量专家节省 22.1% 的 token。上述数据是加入本次数字核验改动前的记录，衡量审核策略差异，无法单独归因于框架或新组件。
