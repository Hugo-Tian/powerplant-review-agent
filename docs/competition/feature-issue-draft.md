# [Feature] Add a ReActAgent example that verifies numeric evidence against individual tool calls

**已提交**　2026 年 12 月 15 日，Hugo-Tian 提交了 [openJiuwen-ai/agent-core #3929](https://github.com/openJiuwen-ai/agent-core/issues/3929)。以下保留起草记录，正式内容见链接。

## Use case

In a review assistant, a ReActAgent can call the same read-only tool several times with different arguments. The host needs to check which observation supports each claim before a person accepts the recommendation. A valid tool name alone cannot identify a particular observation.

## Minimal scenario

1. The host records two successful calls under distinct IDs. `stock:1` returns “Zone A has 13 items”. `stock:2` returns “Zone B has 3 items”.
2. The model submits a claim “Zone A has 3 items” citing `stock:1`.
3. A substring search finds 3 in 13. Searching all outputs also finds 3 in the second result. Both strategies can accept a wrong citation.

This is an application-level validation problem. It can be demonstrated without a live model or external service.

## Proposal

Would maintainers accept a small runnable example under the ReActAgent examples? The host would collect successful results per run and call ID, accept structured references in a final submission tool, and validate them before returning a review decision. The example could show how to handle an optional exact quote, rounded decimal values, and an unknown or failed invocation. No changes to the default agent behavior are required.

## Acceptance cases

- Accept a count of 13 attributed to the first call and 3 attributed to the second.
- Flag 3 attributed to the first call, an absent quote, and an ID from another run.
- Keep the original observation local. Return only the reference, status and missing numeric tokens.
- Explain that matching numbers alone cannot establish meaning or units.

We have an offline Python example and a local model-replay test using openjiuwen 0.1.19.post3. Which public callback or tool result interface would you recommend for correlating invocation IDs across parallel tool calls in an upstream example?
