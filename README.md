# 主动心智 Proactive Mind

让 AstrBot 的机器人**自己决定**要不要主动、什么时候再醒、醒了之后干什么、要不要说话。
v0.5 起按 **对话 / 爱好 / 临时** 三类作业管理节奏，一轮决策只在**同一个上下文**里注入一次人格、一次流水。

- 插件名：`astrbot_plugin_proactive_mind`　版本：`0.17.0`
- 适配：AstrBot `>= 4.24.0, < 5`（4.29.4 实机验证）
- 依赖：无第三方包

---

## 1. 三类作业

| 类型 | 数量 | 触发时的上下文 | 触发后 |
| --- | --- | --- | --- |
| **对话** | 恒 1 | 人格 + LivingMemory 流水（默认 50 条） | **触发就必须更新**：到点/用户消息后一定排下一次（时间来自回复标记 > 模型 > 默认间隔） |
| **爱好** | 恒 1 | 人格 + 爱好记忆（默认 30 条）+ 近期流水（默认 20 条） | 做事 → 写记忆（本轮总结 + 下轮计划）→ 排下一个（循环） |
| **临时** | 0..N | 人格 + 流水 + 备注 | 只执行一次，**不重建** |

- 用户消息触发的周期 **等同于对话节奏**。
- `basic.user_message_mode=record_only`（A 模式）：主 Agent 的回复**就是**这次对话 job 的执行体，插件这一轮只记账（更新作业/按需写记忆），**永不补话** → 一条用户消息只回一条。
- 下次时间靠三处，按优先级：回复末尾的 `[[pmind_next:+90m]]` 标记（发送前被抠掉，用户看不到）→ 模型 JSON 里的 `dialogue_next_at` → `wake.default_interval_minutes` 兜底。
- 作业 id：`pmind:<umo>:dialogue|hobby|temp:<id>`；重启后按 `jobs` 恢复，过期按配置补跑/顺延。
- 所有作业的**创建**都在周期最后一步（发送 → 落库 → 写记忆 → 排作业）。

## 2. 一轮是怎么跑的（单上下文）

```
messages = [ system: 人格+规则 ,  user: 状态块 + 上下文块 + 输出格式 ]
① 一次调用：act / reason / thought / steps / message（草稿）/ memory / 下次时间
② 若有工具：执行 → 在同一份 messages 末尾追加工具结果 → 再问一次「定稿 message」
   （mind.single_request=true 时跳过②，直接用草稿）
③ 发送 → 落库（平台历史 + LivingMemory）→ 写记忆 → 创建/更新作业
```
`trace.context_stats` 会记录 `{requests, persona_units, flow_units}`，可在面板轨迹上直接看到"请求 1~2 次 · 人格 1 · 流水 1"。

## 3. 记忆：用 LivingMemory 自己的总结模式

- 插件**不再拼** `【主动行为｜…】` 模板；模型输出字段 `memory`（自然语言），原样交给 `memorize_long_term_memory`，由它的 `build_memory_from_structured_data → _build_storage_format` 规范化。
- **只有爱好周期自动写记忆**（本轮总结 + 下轮计划，创建下一个爱好作业之前写）。
- **对话 / 临时周期不自动写**：需要留记忆时，由她自己决定调用 `memorize_long_term_memory` 工具；轨迹里会记 `by: model_tool`（调了）或 `reason: model_decides`（没调）。
- `memory.mode`：`tool`（默认）｜`reflection`（不调工具，只靠 echo 后的反思）｜`both`——只作用于爱好周期。
- topics：`proactive_mind`、`trigger:<kind>`；爱好额外带 `proactive_hobby`（也是下次检索的标记）。

## 4. 爱好记忆怎么取

1. `documents.metadata.topics` 含 `proactive_hobby`（近 30 条，`hobby.memory_count`）；
2. 不足 → 按 `hobby.keywords`（兴趣/爱好/喜欢/想学…）搜正文与标签；
3. 仍不足 → 用近期记忆补满；
4. 再加 `hobby.flow_count` 条近期流水。

只读 `livingmemory.db`，不写任何东西；失败降级为空列表，不影响周期。

## 5. 不复读策略（面板里"三个字"那种循环）

旧版会把 `上次我的判断：{"reason": "…三个字…"}` 和 `我上次主动说话内容：…三个字…` 逐轮注入，导致模型自己复述自己。现在：
- 上次主动消息只在 `state.recent_sent_hours`（默认 6h）内回放，超时只写"内容不再回放"；
- 上次判断只保留 `行动/不打扰`，**不再注入理由原文**；
- 提示词硬规则：不复述上一轮措辞、不反复催同一件事、已翻篇的旧话题不再索要回答；
- `flow.flow_max_age_hours`（默认 24h）裁掉隔夜旧流水；
- **流水读取绕过 LivingMemory 的短缓存**：它的缓存按"上次查询的 limit"落库，而它自己的空闲检测会调 `get_messages(limit=2)`，导致我们只读到 1~2 条（曾造成"她只剩最后一句上下文、开始自编自演"）。现在固定 `use_cache=False` 直读，并在条数异常时记 warning；
- 面板轨迹对相邻两条判断做相似度标注（`panel.trace_similarity`，≥0.85 显示"疑似复读"）。

## 6. 设置项（Dashboard → 插件配置）

关键项（其余见配置页提示）：

| 配置 | 默认 | 说明 |
| --- | --- | --- |
| `wake.default_interval_minutes` | 120 | 对话兜底间隔 |
| `hobby.default_interval_minutes` | 180 | 爱好兜底间隔 |
| `hobby.memory_count` / `flow_count` | 30 / 20 | 爱好轮上下文 |
| `hobby.memory_tag` / `keywords` | `proactive_hobby` / 兴趣… | 爱好记忆检索 |
| `hobby.tool_whitelist` | bilibili_read / search_memes / web_search | 爱好轮工具 |
| `temp.max_jobs` | 5 | 临时作业上限 |
| `limit.max_consecutive_wakes` | 3 | -1 无限 / 0 不再创建 / N |
| `mind.single_request` | 关 | 一轮只发一次请求 |
| `memory.mode` | tool | 记忆写入方式 |
| `state.recent_sent_hours` | 6 | 旧主动消息回放时限 |
| `flow.flow_max_age_hours` | 24 | 流水回溯上限 |
| `panel.stale_hours` | 6 | 面板"很久没主动说过话"阈值 |
| `basic.user_message_mode` | decide | `record_only`=只记账不补话（A 模式） |
| `basic.next_time_marker` | 开 | 解析并抠掉 `[[pmind_next:…]]` |
| `mind.catalog_max_entries` | 24 | 工具目录上限（0=不限） |
| `mind.catalog_char_budget` | 8000 | 工具目录字符预算（0=不限） |
| `mind.tool_deny_pattern` | 见默认 | 额外剔除的工具名正则（已放宽，只挡破坏性/自身工具）|

## 7. 面板与命令

- 面板：每个会话分三块（对话 / 爱好 / 临时），可改时间、取消、立即跑一次；显示"上次主动消息（含 25 小时前这类标注）""最近一条对话""爱好下轮计划"；轨迹显示请求次数/人格/流水计数与"疑似复读"。
- 命令（管理员）：
  - `/mind status`
  - `/mind dialogue +30m`　`/mind hobby +3h [下轮想做什么]`
  - `/mind temp +10m 提醒内容`
  - `/mind cancel [dialogue|hobby|temp[:id]|all]`
  - `/mind run [dialogue|hobby|temp]`　`/mind count [reset]`　`/mind tools`　`/mind on|off`
- 工具（给主 Agent）：
  - `pmind_wake`：临时提醒（一次性、可多个）；
  - `pmind_schedule`：三类都能排——`dialogue` / `hobby`（可带 `intent` 下轮计划，带 `summary` 会**先写记忆再建作业**）/ `temp`。
  - 延时回复用它俩，不要原地 sleep。

## 8. 状态文件与迁移

`data/plugin_data/astrbot_plugin_proactive_mind/state.json`（version 2）：

```jsonc
{"version": 2,
 "sessions": {"<umo>": {
   "jobs": {
     "dialogue": {"next_at": "...", "updated_at": "...", "last_spoke_at": null, "cancelled": false},
     "hobby":    {"next_at": "...", "intent": "下轮要做什么", "intent_at": "...", "memory_id": null, "runs": 0, "cancelled": false},
     "temp":     [{"id": "t-xxxx", "next_at": "...", "note": "...", "created_by": "pmind_wake", "created_at": "..."}]
   }}},
 "traces": [ ... ]}
```

- v1 → v2 自动迁移：`next_wake_at → jobs.dialogue`；`explicit_wake_at → 一条 temp`；`pending_note → jobs.hobby.intent`；迁移前备份 `state.json.bak-v1-<ts>`。

## 9. 自测

```bash
cd <plugin_dir>
python -m unittest discover -s tests -t . -v     # 45 个用例
python -m compileall -q .
```

覆盖：时间/配置、状态迁移、三类作业模型、流水清洗与去重、爱好记忆检索（tag→关键词→近期）、
上下文唯一性（人格 1 / 流水 1）、不回放旧话、三条周期的端到端（含"记忆先于排程"顺序断言）、
工具回流第二次请求、单请求模式、上限拦截、临时作业不重建、调度器多类作业触发与恢复。

## 10. 回滚

停用插件后删除 `data/plugins/astrbot_plugin_proactive_mind/`；数据在
`data/plugin_data/astrbot_plugin_proactive_mind/`（`state.json`、`memory_fallback.jsonl`），可一并删除。
不修改 LivingMemory 的数据库结构与配置（只读它的流水与记忆表）。

## 11. 许可证

[MIT](LICENSE) © 2026 redfoxhu

---

## 更新日志

### 0.17.0

- 新增对话节奏 / 爱好节奏「10 分钟内互斥暂停」：
  - 两条节奏的下一次触发时间相差 **小于 10 分钟**，且另一条更晚时，先触发的那条开始执行（投递主 Agent 或插件模式开始决定）后，后触发那条的倒计时暂停：取消它的调度作业、把剩余秒数存入 `jobs.<kind>.paused`（含 `by` / `remaining_seconds` / `scheduled_at` / `paused_at`）。
  - 先执行的一轮完整结束后（主 Agent 在 after_message_sent 完成记账后恢复；插件模式在 run_cycle 返回后；兜底记账/宽限期兜底后也会恢复），把暂停的倒计时按剩余秒数重新排上；若先执行轮已经通过标记/工具重新排了那条节奏，以新排程为准。
  - 先执行轮忘记写标记也会在执行结束后直接恢复暂停的倒计时。
  - 面板：暂停期间显示 `已暂停（等<对话轮/爱好轮>执行完，剩余 X）`，倒计时冻结，不参与 `tickCountdown` 的每秒递减；恢复后重新显示绿色倒计时。
  - 手动改时间/提前触发/取消/恢复作业会清除暂停状态；插件重载/重启后会自动把 `paused` 的倒计时按剩余秒数恢复。对应纯逻辑 `core/rhythm_pause.py`。

### 0.16.0

- `sd_generate` 每次出图请求返回后（成功或 HTTP 失败）自动清空显存：插件调用 WebUI 的 `POST /sdapi/v1/unload-checkpoint`（内部 `send_model_to_cpu` + `torch_gc`：模型权重退回 CPU、清理 CUDA 缓存/IPC）。
- 清理前会查 `/sdapi/v1/progress`，若 WebUI 还有排队或正在跑的生成任务则跳过，避免打断页面/其他来源的并发生成。
- 当前 `--medvram-sdxl` 下 next 生图会自动把权重按需搬回 GPU；实测 unload 后 512×512 4 步 21s、832×1216 30 步 61s 均正常、显存回落到 ~115–145 MiB。

### 0.15.3

- 悬空决策轨迹不再单独作为孤儿节点堆在轨迹区：按时间定位后，绑定到它之后最近的一条用户消息（没有后续用户消息则绑到最后一条用户消息），显示在该用户消息下方；删除这条用户消息时同步删除这些轨迹（仍通过 `drop_traces` 持久化删除）。例如 `20:21:44 main_agent_wake`、`20:16:59 hobby_grace` 会绑到之后的 `#276 用户` 消息。
- 完全没有任何用户消息的会话才保留独立轨迹节点。

### 0.15.2

- 删除消息时同步清除**所有**悬空决策轨迹（包括消息正文为空的 `hobby_grace` 爱好兜底记录，例如「爱好 · hobby_grace · 流水 0 条 · 判断：爱好轮宽限期内没有记账…」）；删除的 trace_id 仍随保存走 `drop_traces` 持久化移除。

### 0.15.1

- 修复「最近决策轨迹」里点每条消息的「删除」后，与该消息关联的决策轨迹（如「对话 · user_message · 判断：记录模式…」）变成孤儿堆积在顶部的问题：
  - 删除消息时同时移除该节点已挂载的 traces；
  - 同时清掉当前已悬空、正文非空的孤儿 traces（以前点删除堆积下来的那部分）；
  - 删除的 trace_id 随「保存到平台流水」用 `drop_traces` 提交，`StateStore.remove_traces()` 从 `state.json` 的 traces 中永久移除（不会刷新后又冒出来）；取消/重新读取会恢复未保存的本地删除。
  - 「一键清空」仍走 `clear_traces` 清空全部轨迹，逻辑不变。

### 0.15.0

- 「最近决策轨迹」同步显示平台流水里的 think 折叠块（默认折叠）；每条有 think 的消息（含工具轮占位消息，工具轮的 think 显示在工具组内）旁有「剥离数据库 / 还原数据库」按钮。
- 新增 `core/think_store.py`（`plugin_data/<插件>/think_store.json`）：按“去掉 think 后的消息指纹 + 同指纹序号”存档 think 部件；在面板标记剥离后点「保存到平台流水」，DB 相应消息的 think 被移除，但面板里仍能展开查看；点「还原数据库」再保存可按原部件（含 encrypted 签名）放回。
- 工具栏新增「剥离全部think」「还原全部think」「开启/取消自动剥离think」。
- 自动剥离（配置 `mind.auto_strip_think`，默认关）：开启后，每轮主 Agent 完整结束（`on_agent_done`，所有工具轮结束后）由插件自动把本轮（最后一条 user 消息之后）的 assistant think 从平台 DB 剥离，并写入 think_store 存档；面板中这些消息仍显示可折叠 think，按钮状态为「还原数据库」。
- 其他消息的文本 / 图片 / tool_calls / tool_call_id 不受 think 剥离影响。

### 0.14.0

- 「最近决策轨迹」保存平台流水改为**局部同步**（`core/flow_sync.py`）：
  - 只改 text 时只替换该消息的 text 部件（按 diff 映射回原多段 text），think / 图片 / tool_calls / tool_call_id 原样保留；
  - 改 role 只改 role；删消息时整条消息（含 think 与工具调用）一并删除；插入的新消息只带 text；
  - 面板看不到的系统消息、以及加载后新追加的消息（`base_count` 之后）原样保留；
  - 每条 flow item 带 `hidx`（原 history 下标），保存时回传 `base_count`；一键清空再保存仍是空历史 + 清轨迹。
- 修复决策轨迹左侧超长灰色竖线/括号：内联 trace 和 `.flow-traces` 不再画左边框。
- 决策轨迹里的「对话 / 爱好 / 临时」用不同颜色（蓝 / 橙 / 紫）显示。

### 0.13.2

- `sd_generate` 被平台工具超时取消（`asyncio.CancelledError`）时，也向 `sd_history.json` 补记一条失败，面板「最近三次生图提示词（含失败）」能看到这次尝试及提示词（之前只在 HTTP 失败时记录，平台超时直接丢失）。
- 已把 2026-12-17 15:40:12 那次 120 秒超时的提示词补回生图历史。

### 0.13.1

- 主 Agent 轮次也采集工具步骤：新增 `on_using_llm_tool` / `on_llm_tool_respond` 钩子，把每次工具调用的名称、参数、成功/失败和错误写入 event extras；记账（含兜底、续段、用户消息记录模式）时写进 trace.steps，面板「最近决策轨迹」能看到成功/失败（平台超时未返回的工具会标为失败：未返回结果）。
- 说明：AstrBot 默认 `agent.config.misc.tool_call_timeout = 120` 秒，生图慢时会被平台在 120 秒掐断（插件 HTTP 超时是 900 秒）；本轮已把该配置调到 300 秒。

### 0.13.0

- 新增开关 `basic.marker_strip_stage`（面板「全局设置 → 标记剥离阶段」）：
  - `decorating_result`（默认）：`[[pmind_next:…]]` 只在 `on_decorating_result`（发送前）剥离，平台流水/历史保留标记（与 AstrBot 4.30.4 之前行为一致）；
  - `llm_response`：模型响应时就剥离（更早更安全，但 AstrBot 4.30.5 起平台流水里不再有标记）。
  - 两种模式下 `on_llm_response` 仍负责采集标记时间、写 event extra 与兜底暂存。

### 0.12.9

- 投喂区 TSV 解析：role=user 的消息用尾部 timestamp（epoch 秒）自动合成 `<system_reminder>Current datetime: YYYY-MM-DD HH:MM (CST), Weekday: …</system_reminder>`，与平台流水一致；已有 reminder 的不重复加，assistant 消息不加。

### 0.12.8

- 修「一键清空 + 投喂」后决策轨迹又冒出来：`load()` 每 20 秒不再直接覆盖 `view.traces`（改由 `loadPlatformFlow` 在非编辑/非清空状态下统一更新）；清空后只有点「取消」才会恢复原轨迹。

### 0.12.7

- 投喂区解析补上 conversations.db `messages` 的 **TSV（制表符）导出**格式（`id\tsession\trole\t正文(含多行)\tsender_id\t…`）：原先只认 `|` 分隔，导致整份 txt 被当成 1 条用户消息。

### 0.12.6

- 修视图状态不持久：排序/折叠状态改由服务端保存（`page/flow/ui`、`page/flow/ui/save`，存在会话的 `flow_ui` 里），localStorage 仅作本地兜底；iframe 里 localStorage 不可用也能保持。
- 修绿色「取消」按钮看不见字：`button.ghost` 的选择器优先级压过 `.btn-cancel`，改为 `button.btn-cancel` 强制绿底白字。

### 0.12.5

- 最近决策轨迹视图：
  - 排序（正序/倒序）与折叠状态（用户/助手/工具）写入 `localStorage`，下次打开视图保持一致；
  - 顶部新增「一键清空」：清空视图里全部消息与决策轨迹；随后点「保存到平台流水」会保存空平台流水并同时清空插件决策轨迹；
  - 任何修改（改字/改角色/删除/插入/清空）后顶部出现绿色「取消」按钮，点击复原到上次读取/保存的状态并隐藏按钮。

### 0.12.4

- 回复标记兜底记账：等待时间从写死的 15 秒改为可配置 `mind.reply_fallback_delay_seconds`（10–1800，默认 120 秒）；新增开关 `mind.reply_fallback_record`（默认开，关掉则整个兜底不启用）。避免工具循环或 QQ 发送慢时抢在正常 `after_message_sent` 记账之前导致同轮记两次。

### 0.12.3

- 内联决策轨迹不再重复显示「回复（主 Agent）：…」与「下次：…」（助手正文已含同质信息）。
- 同一条助手消息用到的工具（空正文的工具调用占位 + 其后的工具结果）并入该消息块内显示，投喂区在该块之外；新增「折叠/展开所有工具」按钮（连续多条工具折叠为一个工具组）。
- 恢复 `isEditing()`（此前误删导致「会话卡渲染失败：isEditing is not defined」）。

### 0.12.2

- 最近决策轨迹面板：
  - 顶部新增「倒序/正序」切换、「折叠/展开所有用户消息」「折叠/展开所有助手消息」按钮；
  - 「决策轨迹（只读）」按 `trace.message` 与 assistant 消息正文匹配后并入对应消息下方（匹配不上的按时间插到最近的锚点消息后），不再单列。

### 0.12.1

- 修 `core/webapi.py` 缺 `import json`（平台流水解析拿到空列表的根因），并把 import 放到 `from __future__` 之后。

### 0.12.0

- 面板「最近决策轨迹」新增「平台流水（可编辑）」区，正文与 AstrBot 当前对话同步（含每条用户消息）：
  - 每条消息可直接改角色/正文、删除；每条消息前/后有可折叠「投喂区」可插入新消息；
  - 投喂区支持输入多行文本、拖入 txt 文件批量解析插入；
  - 支持粘贴 LivingMemory `conversations.db` 的 `messages` 表多行记录（`id|session|role|content|…`）自动转成消息；
  - 「保存到平台流水」经 AstrBot 的 `conversation_manager.create_event_writer(...).save_history()` 写回平台会话（会生成一条 `legacy_replace` rebase）。
  - 新增接口：`GET page/dialogue/history`、`POST page/dialogue/history/save`。

### 0.11.1

- 关闭 `mind.sd_self_check` 后 `sd_look` 不再暴露：
  - 插件/主动心智工具目录在关闭时跳过 `sd_look`；
  - 每个 LLM 请求在最后一个 `on_llm_request` 钩子里按开关同步（关闭即刻移除、打开补回，不需要重载插件）；
  - `sd_generate` 关闭自检时的提示不再说“自己用 sd_look 看”。

### 0.11.0

- 爱好轮标记并进对话新增开关 `mind.merge_hobby_topic_into_dialogue`（面板「爱好轮标记并进对话」）：
  - 开（默认，保持原逻辑）：话题分句去重合并；时间只许提前、不许推后；
  - 关：爱好轮的标记直接覆盖对话话题与下次时间（更晚的时间也照用）。
- `merge_hobby_time_into_dialogue` 仅在开关打开时生效；两项已加入面板保存白名单与 schema。

### 0.10.0

- 空回复兜底（`mind.empty_reply_rescue`，默认开）：provider 把整段回答写进 `reasoning_content`、正文返回 `content=''` 且无工具调用时，用同一轮 `system_prompt`/`contexts`/`image_urls` 自动重试（`empty_reply_rescue_attempts`，默认 2 次），拿到正文后回填 `result_chain` 正常投递，并打日志。每轮只兜底一次。

### 0.9.1

- 修「最近一轮注入的记忆」抓不到：抓取从 `inject_wake_hint` 挪到独立钩子 `capture_injected_memories`（`priority=-1000002`，最后执行）。LivingMemory 的注册顺序会变，之前它排在我们后面时整轮就抓成 0 条。
- 内容没变时每 60 秒仍刷新一次抓取时间，面板不再停在很久以前那一轮。

### 0.9.0

- 主动唤醒进 LivingMemory 会话库（`wake.record_to_livingmemory`，默认开）：唤醒事件带 `lm_record_wake` 标记，配套 `core/lm_patch.py` 的 `record-wake` 补丁。
- 补丁只放行**助手正文**：`is_synthetic_wakeup_event` 对带标记的事件返回 False（记忆反思不再跳过），`add_message_from_event` 对这类事件的 user 侧一律拒写——唤醒提示词不会被她自己当成"我说过的话"。
- `lm_patch.py` 重构为多补丁（`relative-age` / `record-wake`），各自独立开关、幂等、带备份，`--name=` 可单打，`--revert` 可回滚。

### 0.8.3

- 记忆折叠区在内容没变时跳过重绘：20 秒一次的整页刷新不再把你正在翻阅的记忆区拽回顶部。

### 0.8.2

- 修「最近一轮注入的记忆」显示为空：`last_memories` 挂在 `sessions[]` 里，前端改成从会话里取时间最新的一份（原来只读顶层，永远读到空）。

### 0.8.1

- 记忆抓取去重：工具循环里一轮会有多次 LLM 请求，内容没变就不再重复写状态。

### 0.8.0

- 面板新增折叠区「最近一轮注入的记忆（不含平台对话流水）」：每轮 LLM 请求时抓取记忆块（`<RAG-…Memory>` / `<memory>`），显示时间、条数、字符数与每块原文（每块最多 6000 字、最多 6 块）。
- 纯文本抽取逻辑独立成 `core/injected_memory.py`（不依赖 astrbot，可单测）。

### 0.7.4

- 修「来源」仍显示爱好轮合并：用户轮（record_only）与重建分支从标记写话题时补上 `topic_from="marker"`，不再沿用爱好轮留下的来源；这两处也补上"本轮没给话题就清空旧话题"。

### 0.7.3

- `page/dialogue/topic` 支持可选的 `from=marker|tool|hobby_marker`（默认 panel），用于修正历史话题的来源标注。

### 0.7.2

- 修面板「来源」谎报：爱好轮合并如果全是重复（没并进新内容），不再把话题来源改成「爱好轮合并」，保留原来源。
- 上一轮没拿到标记时清掉旧话题：重复投递且无标记的分支也会把 `dialogue.topic` 清空，避免面板继续显示上上轮的话题。

### 0.7.1

- 爱好轮把「下次要做的事」并进对话话题时改为**分句去重**：重复/换语序的句子丢掉，只保留真正不一样的部分（`merge_topic_diff`），不再整段拼接后截断。
- 判重三档：子串包含、字符相似度 ≥ `mind.topic_merge_similarity`（默认 0.7）、二字组合 ≥80% 命中。纯改写（换一套词）仍识别不了，属已知边界。

### 0.7.0

- 面板新增「爱好投喂区」：拖文件（txt/md/json/脚本）进来 → 每轮爱好开始时提示里先列出这些文件的绝对路径，让她**先读完再动手**。目录 `plugin_data/…/hobby_inbox/`，单文件 ≤2 MB，后缀白名单。
- 临时提醒每条加上绿色倒计时（和对话/爱好共用每秒刷新）。
- 配置：`hobby.inbox_enabled`（默认开）控制是否注入投喂区文件。

### 0.6.22

- `wake.cancel_window_minutes` 默认改为 **0 = 不限**：你一发消息就清掉当前对话排期（不再受"15 分钟以内"限制），她这轮回复后重排。
- 面板倒计时改为**每秒刷新**（`tickCountdown` 真正按 `data-target` 重算），不再 20 秒才跳一次。

### 0.6.21

- 只认真正的消息事件：QQ `notice`（戳一戳/群通知/离线文件）、`request`、`meta_event` 与空事件不再被当成"用户来了"，避免通知把临近唤醒清掉。
- 撤唤醒恢复为"清空"（不再顺延）：清掉后由她这轮回复重排；用户发消息时面板倒计时立即消失。

### 0.6.20

- 用户说话时不再"清空"临近唤醒，改为**顺延** `wake.cancel_reschedule_minutes`（默认 10 分钟）：既不让唤醒插进她正在跑的一轮，也不会留下"无排期"的空档（面板倒计时不会突然消失，她这轮失败也不至于断链）。

### 0.6.19

- 修「⑤ 工具说明」保存报“没有可修改的配置项”：`sd_tool_description` / `sd_self_*` 同时补进 `CONFIG_PATCH_WHITELIST` 与 `DEFAULTS[mind]`（`Settings.update` 会跳过 DEFAULTS 里没有的键）。

### 0.6.18

- 删除 `mind.sd_prompt_example`；新增 `mind.sd_tool_description`：`sd_generate` 的**整段工具说明**由用户在面板第 ⑤ 格直接改（留空用内置默认）。

### 0.6.17

- 补模板改为**按标签去重合并**：她已写过的标签不重复添加（大小写不敏感），只补缺的；正向/负向同一套规则。

### 0.6.16

- 删掉 `sd_generate` 描述里那段「两种情况」的详细说明，只留一句「会自动按配置补齐」。
- 「她自己形象」的判定与模板全部改成可配置：`mind.sd_self_hint_enabled / sd_self_markers / sd_self_anchor_tags / sd_self_positive / sd_self_negative / sd_self_size / sd_self_steps / sd_self_cfg`。
- 画她自己且她没显式给参数时，画幅/步数/CFG 取配置值（默认 832x1216 / 30 / 6.0）。

### 0.6.15

- 撤唤醒提前到「收到消息」那一刻（`aggregate_user_messages` 入口的 `_note_user_activity`）：消息一到就清掉面板倒计时并取消调度器里的作业，不再等回复送达才动手。
- 修 0.6.14 的时序问题：23:04 那次取消没生效，是因为旧逻辑挂在 `after_message_sent`，而她在打字期间那一步还没跑。

### 0.6.14

- 用户说话时不再被“到点唤醒”打断：`wake.cancel_on_user_message`（默认开）+ `wake.cancel_window_minutes`（默认 15）——临近到点的对话唤醒直接撤销，等她这轮回复完再重排。
- 投递闸门增加“她还在跑”判断：上一轮（含生图 60-90 秒）未结束时，到点唤醒顺延 120 秒再投，不再插进工具循环。

### 0.6.13

- `sd_generate` 区分两种情形：画**她自己**（潜鲸鲸/鲸鱼娘）时先读工作区 `形象提示词_生图模板.md` 并照抄固定核心/负向/参数；画别的题材不受限。
- 兜底：prompt 明显在画她但缺身份锚点（发色/鳍耳/体型/负向）时，工具自动按模板补齐并在日志标注，不覆盖她自己写的动作与穿搭。

### 0.6.12

- 无标记时不再用随机兜底覆盖已有的未来排期：若 `dialogue.next_at` 还在 10 分钟以外，保留原时间（`next_from=keep_existing`），避免"她随手一句回复把 22:45 顶成明早 06:50"。

### 0.6.11

- 标记兜底：同一次投递的"续段"带 `[[pmind_next:...]]` 时，不再被去重闸门整条丢掉，只更新对话节奏（不改计数、不重记账）。
- `on_decorating_result` 增加两条兜底：结果链为空时从事件文本 / 结果纯文本里解析标记。

### 0.6.10

- `wake.catch_up_delay_minutes`（0-60）：补跑不再是"一律立即"，改为按填写的分钟数延后补跑；0 = 立即。

### 0.6.9

- 面板「会话与三类作业」底部新增两个折叠块：最近三次生图提示词（含失败）与她的工作区产物（从会话卡片移出）。
- 生图历史落在 `data/plugin_data/astrbot_plugin_proactive_mind/sd_history.json`（成功/失败都记，保留最近 50 条）。

### 0.6.8

- 面板布局调整：提示词板块置顶并横排（①-⑤ 从左往右）；全局节奏与出站文本处理左右并排、等高。

### 0.6.7

- 生图工具描述里的提示词示例改为可配置：`mind.sd_prompt_example`（面板“提示词”区 ⑤，可保存/恢复默认）。
- 该示例只影响 `sd_generate` 的工具说明（她据此决定 prompt 写法），不参与提示词注入。

### 0.6.6

- `wake_hint` 收窄为**仅对话轮**到点唤醒注入；爱好轮/临时提醒轮不再注入（各有爱好块与备注）。
- 面板与 schema 文案同步说明适用范围。

### 0.6.5

- 面板「提示词（可改，可恢复默认）」纳入 `wake_prompt`，四份提示词按注入顺序排列：
  wake_prompt → wake_hint → hobby_hint → output_hint。

### 0.6.4

- 新增 `mind.wake_prompt`：到点唤醒的 prompt 模板可改，支持 `{label}/{kind}/{note}/{link}` 占位符。
- 唤醒识别加固：即便改掉开头的 `[系统唤醒]`，也按模板前缀与 extras 识别，不会误当用户消息。

### 0.6.3

- 新增 `mind.serve_sessions`：只服务指定会话；未列出的群聊/私聊不排作业、不唤醒、不主动说话。
- 去掉“拿不到 umo 就回退到第一个会话”的逻辑，面板与工具改为显式报错。
- README 增加多会话安全边界与 LivingMemory 记忆隔离说明。

### 0.6.2

- 市场审核整改：`core/*` 日志统一 `from astrbot.api import logger`，移除内置 `logging` 用法。
- 数据落点：出图 / 补丁备份 / cookie 备份统一写入 `data/plugin_data/astrbot_plugin_proactive_mind/`，去除本机绝对路径。
- 跨插件副作用改为显式开关且默认关闭：`mind.lm_patch_enabled`、`mind.bili_sync_video_plugin`。
- 兜底上下文注入补 `_no_save` 标记，不再进入会话库。
- 版本号统一（`metadata.yaml` / `PLUGIN_VERSION` / README）。

### 0.6.1

- 新增连发聚合：文字与图片分开计时（`text_window_seconds` / `image_window_seconds` / `max_wait_seconds`），取代旧 `debounce_seconds`；私聊 `is_wake=True` 场景同样生效。
- 新增生图与看图工具：`sd_check` / `sd_models` / `sd_generate` / `sd_look`；`mind.sd_self_check` 关闭时连 `sd_look` 一并禁用。
- 新增知识库写入工具：`kb_list_docs` / `kb_upsert` / `kb_delete_doc`。
- 新增 B 站登录探活与提醒；链接解析独立为 `core/links.py`。
- 修复平台流量文本解析（递归抽取 text/content/message，解码 `\uXXXX` 残留）。
- LivingMemory 记忆时间补“距今多久”标注（`core/lm_patch.py`，默认关闭）。

### 0.5.1

- 修复：标记内容超过 64 字被正则拒掉导致"她给了时间却走随机兜底"（去掉长度上限）；话题存储上限 60 → 120 字。
- 修复：插件自己跑的工具轮在受限工具上被拒（如 qts 的 `browser_*` 仅管理员）——新增开关 `mind.synthetic_admin`（默认开），合成事件带管理员身份。
- 新增：轨迹记录工具入参（`steps[].args`，长值截断），面板展示 `tool(args) 成功/失败`，便于排查"URL 打错""权限不足"这类问题。
- 解析增强：标记里话题支持更长内容；`marker_unparsed` 如实记录解析失败的原文。

### 0.5.0

**作业与执行**

- 对话 / 临时作业交还主 Agent 执行（`mind.dialogue_execute` / `mind.temp_execute`），走完整管线：人格、LivingMemory 召回、工具循环、出站正则；爱好作业仍由插件自己跑。
- 唤醒事件带 `wake_id`，记账只认最近一次投递（`mind.wake_record_window_seconds`），一次投递只记一次账，杜绝流式分片多次触发导致"时间被改早"。
- 投递去重闸门 `mind.delivery_guard_seconds`：距上次投递过近的触发直接吞掉。
- 保底改成"宽限期"语义：投递后 `mind.provisional_grace_seconds` 内没有回复才补垫，**她给了下次时间就永不启用**。
- 启动时清理队列里积压的唤醒事件，避免重载/补跑堆事件导致"每 20 分钟冒一句"。
- `wake.catch_up_missed_wakes` 默认关闭：过期作业顺延而不是补跑；开启后按 `wake.catch_up_delay_minutes`（0-60）延后补跑。

**时间与区间**

- "默认间隔"与"随机区间"合并：没给时间时直接在 `wake.min_interval_minutes ~ max_interval_minutes` 之间随机；爱好同理（`hobby.min ~ max`，上限放宽到 3 天）。
- 解析器支持复合相对量：`+2h30m` / `+2小时30分` / `+1h45` / `+1天2小时`。
- 标记里的话题支持 `|`、`｜`、`¦` 分隔；时间解析失败时轨迹如实标记 `marker_unparsed`，不再假装用了标记。

**提示词**

- 拆成 `output_hint`（每轮注入）与 `wake_hint`（仅到点唤醒轮），面板可改、可恢复默认。
- 标记优先从正文解析；正文没有时回退读取思考块（`reasoning_content`），并标 `reply_marker_think`。
- 标记剥离钩子加高优先级（`priority=100`），先于 LivingMemory 执行，记忆库不再存标记。

**出站文本**

- 平台侧替换 → 分段 → 过滤三段处理，可在面板配置规则、段数、间隔并预览。

**面板**

- 顶部三块（全局节奏 / 提示词 / 出站文本处理）并排等高布局，窄屏单列。
- 会话卡显示下次话题、保底标记；轨迹区分 `reply_marker` / `reply_marker_think` / `random_fallback`。
- "疑似复读"不再把"记录模式"这类结构套话当成复读。

## 多会话（群聊 / 其他私聊）安全边界

- `mind.serve_sessions`：只服务这里列出的会话（umo，多行或用逗号分隔）。
  留空 = 不限制。填了之后，**未列出的会话不会排作业、不会被唤醒、也不会主动说话**；
  面板/工具调用若拿不到 umo 会直接报错，不再回退到“第一个会话”。
- 记忆隔离（LivingMemory，属第三方插件配置）：若要连群聊记忆都分开，把群的 umo 填进
  `filtering_settings.isolated_sessions`（逗号或换行分隔）；或整体改
  `filtering_settings.memory_scope_mode = "session"`（私聊之间也互不可见）。
