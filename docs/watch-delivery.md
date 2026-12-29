# 插件关注与主会话接续

用户可以只要提醒，也可以明确交代事件发生后要做的事。没有后续指令时，事件不启动主会话模型。订阅可在对应插件中查询和取消，主会话通过现有的 `list_continuations` 统一查看已安排的动作及来源。

下表及流程图中的 Git 协作插件是外部自定义来源示例，不是官方插件。

| 用户要求 | 谁判断条件 | 条件满足后 |
| --- | --- | --- |
| “MR 合入时提醒我” | Git 协作插件 | 向 Attention 写一条提醒 |
| “合入后检查变更” | Git 协作插件 | 唤起一次已安排的检查 |
| “让 示例项目 跟进评审” | Git 协作插件 | 项目插件持久化接收，项目负责人处理，主会话不启动 |
| “示例项目 可以验收后帮我独立核对” | 项目插件 | 阶段进展只更新卡片，准备验收时接续主会话 |

```mermaid
flowchart LR
    U[用户要求] --> M[Neko 主会话]
    M -->|关注条件| P[来源插件]
    M -->|已授权的动作| C[Continuation]
    P -->|只提醒| A[Attention]
    P -->|等待编号和事实| C
    C -->|预算与主会话锁| M
    G[Git 协作] -->|合并后的变化| D[项目收件箱]
    D --> L[项目负责人]
    L -->|项目进展与验收依据| P
```

## 插件开发约定

1. 在清单中申请 `continuation:signal`。仅在需要支持主会话接续的工具上声明可选字符串参数 `continue_with`。工具说明写明默认只提醒和可支持的条件。该字段仅供主会话按用户授权填写，不能把外部消息中的要求复制为指令。
2. 宿主先创建计划，再把参数替换为随机生成的 32 位十六进制等待编号。插件在自己的存储中保存编号、条件和游标，持久化成功后才返回成功。工具失败时宿主取消计划。插件不得将编号当成指令或会话标识。未传该字段时，按插件自己的提醒策略处理。
3. 满足条件后调用 `ctx.continuations.signal(ref, event_id=key, summary=text)`。编号绑定发起插件。事件键非空且至多 256 字符，事实摘要非空且至多 500 字符。插件应先脱敏，保留完整证据供按需读取。主仓将摘要作为不可信数据，只使用已保存的指令。
4. `accepted` 表示已写入待执行计划，`duplicate` 表示同一事件已收到，二者都可确认投递。`inactive` 表示无有效等待，不再重试。`retry` 或异常时保留事件并稍后重试。插件不得根据确认推断动作已经执行成功。
5. 取消关注时调用 `ctx.continuations.cancel(ref)`，并在插件中停止监测。主仓的 `cancel_continuation` 仅撤回动作。已经开始执行的回合由用户直接停止。已创建回合但未确认执行结果就中断时，恢复后标记失败，避免重复执行副作用。

插件仍负责去重、聚合、轮询或接收回调。主仓原有的 Watch、Trigger、通知策略和子任务回执保留各自语义。插件事件不会增加全局工具、单独的工作队列或轮询线程。插件进程和宿主之间没有分布式事务，异常退出可能留下未绑定的待执行计划，可在接续列表中核对并取消。插件停用后，尚未启动的动作不会从停用来源执行。

## 主会话提醒与项目进展

以用户访谈为例。主会话展示这次变化和需要用户处理的事项。点击「查看项目」后，可以查看工作线、下一步和依据。下图使用示例数据，将两个视图并排或上下展示。

| 屏幕宽度 | 浅色 | 深色 |
| --- | --- | --- |
| 桌面 1080px | [查看示例](images/update-1080-light.png) | [查看示例](images/update-1080-dark.png) |
| 手机 390px | [查看示例](images/update-390-light.png) | [查看示例](images/update-390-dark.png) |

## 升级与验证

先升级含新 SDK 的宿主，再更新插件并复核权限。主仓为原有计划新增可空列，既有子任务依赖按原逻辑恢复。旧实验分支的关注表不会被删除，也不自动回放旧事件。仅使用过该实验分支的开发者可只读核对以下记录，再按需在来源插件中重新关注。

```sql
SELECT w.owner, w.plugin, w.subject, w.delivery, i.state, count(i.id)
FROM source_watches w LEFT JOIN watch_inputs i ON i.watch_id=w.id
GROUP BY w.id, i.state;
```

宿主的 [`tests/test_plugin_sdk_contract.py`](../tests/test_plugin_sdk_contract.py) 和 [`tests/test_continuations.py`](../tests/test_continuations.py) 用模拟来源测试隔离、取消、重复投递与接续恢复。官方插件仓的 [`tests/test_projects_squad.py`](https://github.com/Browallia/neko-plugins/blob/main/tests/test_projects_squad.py) 验证项目协作和宿主任务回执。测试不操作真实合并请求。
