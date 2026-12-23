# EvidenceGuard 智能体证据核验 1.0.0

同一工具先查 A 区，返回库存 13 件，再查 B 区，返回 3 件。模型引用第一次调用，却写成「A 区 3 件」。EvidenceGuard 会标记这条引用，提示第二次调用可能是数字来源。它保留原始引用，供人复查。

这是一个 openJiuwen Agent Plugin。五个工具共享同一份输入，可分别调用。工具只在内存中检查本次提供的文本，无需模型密钥、数据库或远程服务。示例数据均为合成数据。

## 离线试跑

在包含 plugin.yaml 的目录中，用 Python 3.11 或以上版本运行下列命令。Windows 用户请用 cmd，Linux 和 macOS 用户可用终端。离线命令只依赖 Python 标准库。

```sh
python -B evidenceguard/tools/guard.py < evidenceguard/examples/pass.json
python -B evidenceguard/tools/guard.py < evidenceguard/examples/review.json
```

第一组共 2 条，均匹配，退出码 0。第二组共 4 条，分别提示跨调用错引、引文不符、来源缺失和单位不符，退出码 1。输入格式错误返回 2。命令从标准输入读取不超过 256 KiB 的 UTF-8 JSON，拒绝重复键。

## 插件调用

宿主按 `evidenceguard/manifest.json` 加载工具类，在 openJiuwen 环境中用 `await tool.invoke(payload)` 调用。异步迭代 `tool.stream(payload)` 也会得到一份完整结果。

- `verify_evidence` 逐条核对调用 ID、引文、数值和单位。
- `check_numeric_consistency` 只检查指定来源，有引文时只检查引文中的数值。
- `detect_cross_call_mismatch` 用 `cross_call_indices` 列出疑似错引，逐条给出候选调用 ID。
- `check_source_traceability` 只查来源 ID 和可选的原文引句。未提供引文时只验证 ID。
- `generate_audit_report` 给出逐条结果、状态计数和待复核下标。离线命令也采用这种格式。

```json
{
  "outputs": {"stock:1": "A 区 13 件", "stock:2": "B 区 3 件"},
  "evidence": [{"tool": "stock:1", "fact": "A 区 3 件"}]
}
```

宿主应从同一次运行的成功调用构建可信的 `outputs`，最多 64 个唯一 ID，禁止由模型填写。待核对的 `evidence` 包含 1 至 100 条记录。每条的 `tool` 填调用 ID，`fact` 填待核对陈述，选填 `quote` 必须逐字引用。每个 ID 最长 128 字符，每条陈述或引文最长 2048 字符，每条陈述最多 32 个数字。

上述示例返回 `needs_review=true`。第 0 条的 `status` 为 `cross_call_mismatch`，候选为 `stock:2`。候选仅说明其他调用存在匹配内容，不会改变原引用。所有下标从 0 开始。宿主遇到 `error` 或 `needs_review=true` 时应转人工复核。结果含调用 ID 和部分待核对数字，展示前仍需脱敏。

## 能力边界

只核对可观察文本。整数和零要求数值精确匹配，其他小数允许按陈述精度四舍五入。常见单位区分大小写，支持千瓦与 kW 等别名，不换算量纲。未知单位、中文量词和复杂公式可能无法完整识别。无数字的陈述在综合检查中至少需要逐字引文。即使全部匹配，也要人工判断对象、否定、因果、单位语境和业务结论。

许可证见 [Apache-2.0](evidenceguard/LICENSE)。
