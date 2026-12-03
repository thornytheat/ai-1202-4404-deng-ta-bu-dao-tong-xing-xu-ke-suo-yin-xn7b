# 灯塔步道通行许可索引接口约定

## 查询

请求使用 JSON 对象。`request_id` 在同一读者下唯一，完全相同的重试读取已签发回执。`subject` 关联同一次业务，`text` 是原始查询。`district`、`category` 可限制地区与入口分区，`wind_grade` 描述请求规格。`amount` 与 `limit` 为正整数。`from_request` 关联本读者同一业务的前序回执。

`at` 是 UTC Unix 秒，可省略。目录、词典和观测取当时版本。历史请求仍需通过现在的授权和禁令。目录条目、关闭令和有效期均使用 `[opens, closes)`。

`GET /api/permit/receipt?request_id=…` 默认按当前生效版本复核；上游换版仍返回 `edition_changed`。审计可用 `mode=frozen` 或 `replay=1` 读取该读者名下的不可变原始回执，回执中的补正前推荐、原始读数和依据不会被后续版本改写。若要用原时点重新计算，应以原请求参数（保留原 `at`）和新的 `request_id` 再查；晚于该时点生效的撤回或补正版不会进入旧时点决策。

## 目录与限制

一个目录条目由 `identifier`、`title`、`detail`、`source`、`district`、`category`、`tags`、`audience`、`opens`、`closes`、`capacity`、`wind_grade`、`quality`、`fallback`、`flags` 和 `partner` 给出。`sequence` 为来源端单调游标，`upsert` 替换条目，`withdraw` 保留游标并移出当前目录。`fallback` 的单位为 km/h，在没有可用观测时使用。入口风级承载和小组人数同时满足。

`POST /api/admin/stage` 使用 `draft, expected_generation, changes` 准备增量，`publish` 使用 `draft, effective_at` 签发，`restore` 使用 `target_generation, expected_generation, effective_at` 恢复旧内容并保留当前游标。相同编号和版本的相同操作可重试，提交到旧世代会得到 409。`restrictions` 用 `rules` 全量替换现行限制，包含 `kind, selector, subject, opens, closes, reason`。授权的 `subject` 为 `principal:role`，角色须出现在条目 `audience`。

## 检索与在线特征

主通道采用稀有词覆盖，只统计可见且通过准入的目录。第二候选来源为 `phrase_chain`。系统以 `weight / (rrf_floor + rank)` 合并两个通道，原始分数不跨通道直接比较。名次和平分按标识稳定打破。

`observations` 用 `rows` 追加 `gust_kmh`，包含 `identifier, field, sampled, received, schema, unit, value, origin`，可选 `source_id` 或 `station_id` 标识物理测风来源；未提供时以 `origin` 作为来源键。`lexicon` 用 `entries` 提交 `source, target, priority, scope`。两者均带 `expected_generation` 与 `effective_at`。第 2 版使用 km/h，第 1 版的 m/s 按 `legacy_factor` 转换。采样与交付两时刻都不晚于查询时才可用，并受 `feature_ttl` 约束。按近三次有效观测的衰减权重平滑，版本兼容后再汇总。回执的 `trail_entrances[].signals.correction` 保留单位因子、逐条补正值、平滑权重和保守包络；`signals.wind_review` 给出停发线判定。

测风记录撤回使用同一观测流的 `withdrawals`：选择器可为 `record_id`，或 `identifier/entrance_ref` 加 `sampled, received, schema, origin/source_id` 的非空组合；也可调用 `POST /api/admin/wind_withdrawal`（别名 `wind_withdraw`），或在 `rows` 中提交 `operation:"withdraw"` 的选择行。撤回会在该版快照中移除匹配记录并保存墓碑；此后相同记录的迟到原始行、重复提交或重试都返回 `withdrawn_observation`，不能重新参与推荐。旧 edition 不删除，因此原时点仍可复现撤回/补正前的依据。

停发线为 `gust_limit`，判定使用严格小于；`measurement_tolerance` 定义边界不确定带。同一入口同一采样时刻的补正读数若分别满足 `< gust_limit` 与 `>= gust_limit`，标记 `split_on_stop_line` 并将该入口列入强制待复测；读数或平滑估计落入容差带时标记 `near_stop_line`。待复测范围沿“入口—当前有效读数—测风来源”的血缘闭包划定：从冲突来源出发，只连接在查询时点仍有该来源有效读数的邻口；仅行政区、分区或地理位置相邻不传播。直接冲突入口和无独立安全佐证且接近停发线的共用来源入口在当前回执中暂不推荐并列入 `pending_retest`；有新鲜独立来源且全部读数低于 `gust_limit - measurement_tolerance`，或带 `sheltered` 标记的入口可保留推荐但给出咨询标记。回执顶层 `wind_review.scope_groups`、`pending_retest`、`advisories` 与 `evidence` 说明范围、动作和逐条依据，`wind_correction` 是其精简视图。

若首批相关命中全部因阵风边界或超限未形成可推荐行，查询会以同一查询词启动 `broad` 召回：放开单通道名次和候选条数上限，在所有已通过目录、授权、窗口、人数和风级准入的条目中重新融合、补正和裁决。最终回执的 `details.recall_expansion` 记录首批拒绝原因、扩大召回数和救回入口，`retrieval.diagnostics.recall_profile` 为 `broad_wind_rescue`。若扩大后仍无安全入口，返回带类型的风/时间拒绝原因，而不是回退旧结果或空泛失败。

## 签发与反馈

`trail_entrances` 是最终列表，`selection` 是给海岸巡护员的业务摘要。`rejected` 给出过滤原因汇总，未授权条目不参与候选统计。`binding` 记录目录、词典、限制和观测版本。上游换版后旧回执返回 `edition_changed`，客户端以新请求编号重新查询。反馈字段为 `request_id, action_id, kind, item_id, note`，同一 `action_id` 可安全重试。
