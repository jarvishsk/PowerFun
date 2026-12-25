---
name: powerfun
description: 跑步数据分析（PowerFun）——Garmin 跑步数据更新、综合报告、最新或指定日期深度分析、跑者自述教练点评、重点专项分析报告（6.2 FIT record 级复盘与确定性关键对比）。触发：“跑步数据分析”＋跑者自述（常规完整流程：拉数据＋综合报告＋最新深析）、“深度分析11月6日跑步数据”（只更新或补跑指定日期深析，不更新综合报告）、“重点分析11月6日跑步”（只生成 run_focus 专项报告）、“重点分析 2026-11-22 嘉兴半马，对比横店马拉松”（指定参照）、“重要训练，出三报告”（常规完整流程＋重点专项＋缓存刷新互链），以及跑步分析、跑分、更新跑步数据、深度分析、重点分析、体感。指定日期深析未写日期时不得执行，先要求补充日期。项目位于 /Users/jarvis/Projects/KimiWork/PowerFun。
---

# PowerFun 跑步分析（KimiWork 入口）

项目根：`/Users/jarvis/Projects/KimiWork/PowerFun`，解释器：`.venv/bin/python`（Python 3.14）。
所有命令在项目根执行。确定性分析由 Python 内核完成，模型只解释已计算事实，不重新推导数值。

## 触发语义与命令

### “跑步数据分析”＋跑者自述 / 常规完整流程

每次跑完收到此提示时，必须完成“增量拉数 → 正式更新 → 最新一次深析 → 综合分析报告”全流程，不得只读取旧 parquet 生成报告。将关键词后的完整跑者自述原样填入 `<跑者自述>`。

```bash
# 1. 中国区 Garmin Personal API 隔离增量拉取
.venv/bin/python main.py --fetch-new --stage .runtime/garmin-validation

# 2. 检查 fetch_stats.json 的新增、更新、缺失字段和分圈结果；异常则停止。
#    对照通过后正式写入，自动备份原数据到 .runtime/backups/<时间戳>/
.venv/bin/python main.py --fetch-new

# 3. 确认最新活动是本次跑步。第一阶段：计算分析数据并准备最新深析；
#    缓存未命中时输出 LLM_REQUEST_REQUIRED=<path> 并退出
.venv/bin/python main.py --load-parquet --deep-analyze latest --user-note "<跑者自述>" --prepare-llm

# 4. 缓存未命中时，KimiWork 会话读取 request.md，以当前模型生成六小节点评
#    （含 <<<BRIEF>>>...<<<END>>>），写入 .runtime/llm/<activity_id>/response.md。
#    模型只解释事实，不重新计算指标。

# 5. 第二阶段：校验 response 并渲染最新深析和综合分析报告
.venv/bin/python main.py --load-parquet --deep-analyze latest --user-note "<跑者自述>" \
  --llm-response .runtime/llm/<activity_id>/response.md
```

- 缓存命中时第一阶段直接输出 `LLM_CACHE_HIT`，并生成最新深析和综合分析报告，无需模型。
- 命中条件为 activity_id、`prompt_version` 与 `analysis_hash`（当次结构化分析数据的 SHA-256）一致，且体感备注语义不变。人工课型、Pa:Hr 工作段或参照结果变化后旧缓存自动失效，须重新 prepare；旧格式缓存安全未命中。
- 若没有拉到本次活动，明确告知，不得把旧活动当作刚完成的跑步生成新点评。
- 校验失败会指出问题并退出：修正 response.md 后重跑第二阶段；不会写缓存、不会生成正式报告。
- 六小节标题（顺序固定）：🔥 本次跑步小结 / 🏃 强度与负荷分析 / ⚙️ 技术效率分析 / 📈 能力变化趋势 / 🔄 分圈表现分析 / 🛠️ 问题与修正。
- 统计证据语义（第二批，只由 Python 内核计算，点评不得自行推翻）：短期总样本 n≥5 才进入方向判断，且心率、配速、效率按各指标自身有效样本 n≥5 且当前值有效逐项放行（总样本达标但某指标有效样本不足或当前值缺失时，仅该指标降级为「样本有限」并保留描述，不给方向结论；3—4 次只描述数值与差值，<3 次数据不足）；长期跨温区/全部 LSD 同池只作表现描述（不得写能力进步/退步），同温区且逐月剔除方向稳定才允许能力 verdict——全量分类「稳定」也不例外，全量稳定但逐月剔除方向不稳时不得输出确定「稳定」，应为「趋势待确认」；同比每指标 ≥3 有效样本才有中位数、≥3 有效月份（普通课型每月≥2、LSD 每月≥1）才有月斜率；历史百分位有效效率 n≥10 才排名。

### “深度分析11月6日跑步数据” / 只更新或补跑指定日期深析

只生成该日深析报告，不得生成或更新综合报告 `PowerFun.html`。将自然语言日期转换为 `YYYY-MM-DD`，并始终使用 `--deep-only`：

```bash
# 例如“深度分析11月6日跑步数据”在当前语境下映射为 2026-11-06
.venv/bin/python main.py --load-parquet --deep-analyze 2026-11-06 --deep-only

# 若输出 LLM_REQUEST_REQUIRED，由当前 KimiWork 模型生成 response.md 后执行：
.venv/bin/python main.py --load-parquet --deep-analyze 2026-11-06 --deep-only \
  --llm-response .runtime/llm/<activity_id>/response.md
```

- 未写年份但已写月日时，在现有数据范围内选择最近的一个该月日；语境明确指向其他年份时使用对应年份。
- 完全未写日期（如“深度分析跑步数据”）时，不得执行任何数据更新或报告命令，不得默认 `latest`；先要求补充日期。
- 同日匹配多次活动时列出候选并要求更精确条件，不得自行猜测。

### “重点分析11月6日跑步” / 只补重点专项分析报告（6.2）

生成该活动的重点专项分析报告（基于 FIT record 的确定性分析，五固定小节），只更新 `PowerFun_Reports/run_focus_*.html`，不更新综合报告、不动标准深析缓存。同样两阶段：

```bash
# 第一阶段：FIT 归档 → record 确定性分析缓存 → 自动选择参照并写 request.md
.venv/bin/python main.py --load-parquet --focus-analyze 2026-11-06 --prepare-llm
# 缓存未命中时输出 LLM_REQUEST_REQUIRED=<.runtime/llm/focus/<activity_id>/request.md>

# 可选：跑者指定对比参照时，两阶段都带同一个 --compare-to。
# “重点分析 2026-11-22 嘉兴半马，对比横店马拉松”映射为：
.venv/bin/python main.py --load-parquet --focus-analyze 2026-11-22 \
  --compare-to 横店马拉松 --prepare-llm

# KimiWork 会话读取 request.md，生成五小节点评（含 <<<BRIEF>>>...<<<END>>>），
# 写入 .runtime/llm/focus/<activity_id>/response.md（与 context.json 同目录）

# 第二阶段：校验上下文与五小节 → 渲染 run_focus_*.html
.venv/bin/python main.py --load-parquet --focus-analyze 2026-11-06 \
  --llm-response .runtime/llm/focus/<activity_id>/response.md
```

- 五小节标题（顺序固定）：🎯 训练目标与完成评价 / 🔬 关键过程与能力表现 / 🔁 关键对比 / 📐 关键数据与风险提示 / 💡 总结与下一步建议。
- 当前重点报告 Prompt 为 v5。内部依次分析“目标与背景 → 表现与执行 → 表现形成机制 → 训练刺激／比赛策略 → 限制与代价 → 能力证据与更新 → 综合评价”，但不得扩成七节；全文只突出 1—2 个关键发现。
- 第一小节必须分别写出“计划与执行／实际表现／能力证据”三项判断和理由：计划符合度与调整合理性分开，无计划时计划符合度不适用；目标完成、执行优秀和能力优秀不得画等号；能力证据须说明强度和适用范围。
- 比赛复盘重点分析天气修正、目标、配速策略、检查点、成绩形成机制与比赛代价；训练分析重点分析训练目的、目标强度、刺激实现、输出稳定性、配速／心率／功率／体感一致性与训练成本。
- 未提供跑者自述时不得从结果反推真实决策意图；单次活动不得识别有氧、意志力等因素贡献或证明阈值提升。即使提供两次活动对比，也只能写有限表现证据，不得写成确定的能力进步、退步或历史能力更新。
- `--compare-to` 只能配合 `--focus-analyze`，支持活动 ID、明确日期和标题关键词；指定参照找不到或有歧义时停止并请求精确化，不得静默改选。跨课型或跨比赛距离的指定参照标为“非同类参照”，只比较共同口径。
- 未指定参照时，只从目标开始时间之前、同生效课型且结构可比的活动中自动选择；参照选择、差值、单位和方向全部由 Python 计算，关键对比表由系统渲染，模型只解释差异。更换参照或参照分析事实变化会使 focus 缓存失效。
- 参照 FIT 获取或分析失败时保留主报告，并在关键对比中说明不可用原因；没有合适参照时不强行比较。
- 报告必须以资深马拉松教练视角回答“目标完成得怎样、做对了什么、主要限制是什么、下一次怎么练”，不得写成数据审计；使用自然中文、常用单位和合理舍入。
- 固定展示：心率、配速、功率合并为一张共享时间轴过程图；检查点只显示计划窗口、实际累计时间、偏差与执行结果，不显示分圈核对或赛前动作；不展示“数据质量与技术口径”区。
- 严格执行“prepare → 读取 request → 一次写全 response → 校验并渲染”两阶段流程；response 通过后直接交付，不在生成任务中临时改模板或追加非必要审计。缓存命中时跳过模型，直接渲染。
- 固定验收只查：活动与日期正确、教练五小节齐全、中文与合理舍入、单张合并过程图、固定表格真实渲染、无技术区和分圈核对、互链存在。展示规则需要变化时另起修改，不混入单次报告生成。
- 跑者明确自述的课型、训练目的和课程结构就是人工信息。执行会话必须据此分析，并在生成重点报告前把自述落实为该活动的课型覆盖和工作段边界；不得向跑者回复“未配置人工工作段”，不得要求跑者理解系统配置。
- 活动选择同 `--deep-analyze`（latest / 日期 / 标题 / 活动 ID）；多候选列出后要求精确化。
- 支持 `--user-note`（体感备注参与 focus 缓存键）与 `--force`（仅失效 focus 层）。
- 隐私边界：request 只含确定性结构化摘要；原始逐秒 record、GPS 坐标、凭据及 record／lap 数据核对一律不进入模型。
- record 缓存键入 FIT SHA-256、analyzer 版本、人工分段配置与 race plan；内容变化自动失效。
- moving 时间仅使用 FIT 官方 `total_moving_time`，缺失保持空白，不得以速度阈值推算。
- 间歇课整场 Pa:Hr 不适用；工作/恢复段仅来自跑者明确自述、人工配置或 FIT 明确标记。没有可界定的课程结构时按已有事实分析并说明段落证据不足，绝不猜组。
- 重点报告命名只能是 `run_focus_<YYYYMMDD>_<activity_id>.html`；不得使用临时 `race_focus` 脚本或 lap 页面冒充重点报告。
- “跑分 2026-11-06”保留为同义入口，同样只生成指定日期深析。

### “重要训练，出三报告” / 常规完整流程＋重点专项分析

老板说“跑步数据分析，今天这场是重要训练，出三报告。体感：……”时，先执行上方常规完整流程（增量拉数、最新标准深析、综合报告），再以 **latest＋同一跑者自述** 执行重点专项分析两阶段。不得仅凭普通“跑步数据分析”自动生成重点报告，也不得把旧活动当作本次跑步。

重点报告生成后，再以最新活动和同一跑者自述执行一次标准深析渲染，使命中既有标准 LLM 缓存，并刷新深析页头及综合报告“标准深析”单元格里的重点报告入口；不得为互链重新生成模型内容：

```bash
.venv/bin/python main.py --load-parquet --deep-analyze latest --user-note "<同一跑者自述>"
```

对历史活动只补重点报告时，既有 HTML 不会自动变化；老板要求立即显示入口时，使用原体感备注重渲染对应标准深析及综合报告。链接只扫描已有 `run_focus_*.html`，不触发分析或模型调用。

### 跑者自述归档与复用（6.1）

- 新自述通过 `--user-note` 原样按活动归档到 `data/runner_notes/<activity_id>.json`；同一活动只保留一份当前原文，重复提交相同内容幂等，提交新内容则更新当前原文。
- 标准深析与重点专项分析都先调用同一归档层：显式传入的新自述优先并归档；未传或只传空白时自动读取该活动已归档原文。首次生成、两阶段第二次运行、后续 `--force` 重生成均不必重复粘贴自述。
- 两类报告必须使用同一份完整原文；标准深析已取消 800 字截断，标准 `LLM_PROMPT_VERSION = 15`，重点 `FOCUS_LLM_PROMPT_VERSION = 5`。
- 全部自述汇总页为 `reports/Runner_Notes.html`，按活动日期倒序、支持搜索；综合报告生成时若汇总页存在，显示“查看全部跑者自述”入口。
- 旧运行时请求中的自述可回填到同一归档；无法从现存请求恢复的历史内容不得编造。
- 自述只保存在本机，不上传，不写入 Garmin 主表；报告仍沿用 user_note_hash 进行缓存一致性校验。

### “更新跑步数据并生成报告”

```bash
# 增量拉取（中国区 Garmin Personal API），先写隔离目录验证
.venv/bin/python main.py --fetch-new --stage .runtime/garmin-validation
# 字段与分圈对照通过后，正式写入（自动备份原数据到 .runtime/backups/<时间戳>/）
.venv/bin/python main.py --fetch-new
# 再生成报告（最新深析 + 综合报告）
.venv/bin/python main.py --load-parquet
```

在线步骤前置条件：`.secrets/garmin-personal-api-key`（中国区 Personal API Key，权限 600）。
密钥文件不存在时停止在线步骤，请老板在本机写入，不要在聊天中发送 Key。

## 产物位置

- 综合报告：`reports/PowerFun.html`（10 个图表，本地静态资源 `reports/assets/`）
- 深析报告：`reports/PowerFun_Reports/run_analysis_*.html`
- 重点专项分析报告：`reports/PowerFun_Reports/run_focus_*.html`
- 标准 LLM 缓存：`cache/llm/llm_<activity_id>.md`（frontmatter 含 user_note_hash / model / prompt_version / analysis_hash）；命中需四者一致，旧三行格式缓存安全未命中（不报错、不删除）
- 重点专项缓存：`cache/llm/focus/<activity_id>.md`；两阶段上下文与请求位于 `.runtime/llm/focus/<activity_id>/`

## 人工课型覆盖（5.0 第一批）

`config/activity_overrides.toml` 以人工训练目的把指定活动覆盖为 `tempo_run`（节奏跑）或
`intensity_run`（间歇跑），可选 `pa_hr_laps = [起, 止]` 指定 Pa:Hr 人工工作段（两端包含）：

```toml
schema_version = 1

[activities."659451010"]
category = "tempo_run"
pa_hr_laps = [4, 9]
```

- 覆盖只在报告入口生效：每行保留 `category_auto`（原自动分类）与 `category_source`（auto/manual），不回写 parquet，自动分类逻辑不变。
- 节奏跑只按 `pa_hr_laps` 计算 Pa:Hr；缺段或选段失败不计算且不回退整场。间歇跑默认不计算整场 Pa:Hr，明确指定连续稳态段才计算该段。普通课型整场口径不变。
- 配置非法（无法解析、category 不允许、段落非两个正整数或起点大于终点）时报告前报错停止；配置中不存在的 activity_id 只警告不阻断。

## 禁止事项

- 不得读取 OpenClaw 环境（`~/.openclaw/.env`）、不得使用任何外部模型 API Key。
- 不得生成 PDF、不得安装 Playwright/Chromium。
- 不得访问、写入或清理任何 iCloud 文件或目录。
- 不得让模型替代 Python 重新计算指标；数值一律来自确定性分析内核。
- 不得创建定时任务；不得把数据、报告或凭据上传到公开仓库。
