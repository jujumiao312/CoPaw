# 任务类型报表落盘接口（/api/monitor/report/task-type*）

更新：2026-11-24。本文是落盘接口的契约真源。指标口径仍以
[../2026-09-13-jkh-task-report/DESIGN.md](../2026-09-13-jkh-task-report/DESIGN.md) 与
[DIMENSIONS.md](../2026-09-13-jkh-task-report/DIMENSIONS.md) 为准；本文只说明数据来源替换成
数仓预聚合落盘表（高斯 → TDSQL）之后的参数、响应与差异。

## 1. 定位与数据来源

| 项 | 内容 |
| --- | --- |
| 目标 | 把 `/task-type-report`、`/task-type-report/export` 的全部能力改为读预聚合表，降低 TDSQL 明细扫描压力 |
| 数据表 | `swe_rm_claw_list_ind_stat`（报表行及日期汇总）；不再依赖 `swe_task_type_report_batch` |
| 表结构 | `src/monitor/app/database/schema.py`（权威 DDL；现场提供表定义，历史 Gauss/Hive 装载文件仅作参考） |
| 数据写入 | 由现场作业自行写入，本仓库不提供装载脚本；写入方须按 `schema.py` 的 DDL 与本文第 2/3 节遵守列语义（`'ALL'`、NULL 规则），并保证对外查询时数据完整 |
| 行覆盖 | 主键 `(dw_dat_dt, source_id, dim_hash)`，同键 upsert 即幂等重写；源侧已消失的维度行若没被清掉会继续出数，属已确认取舍 |
| 有权限客户经理数 | `permission_manager_count` 读落盘列 `auth_manager_cnt`（源侧 `AUTH_MANAGER_CNT`，由仓内按现行口径预计算）；接口只读列，**不再实时 JOIN** `swe_cron_jobs` + `jkh_user_inf`。仅总体/分行/支行汇总返回，技能明细及客户经理维度不查询并返回 `null`；列值为 `NULL` 时返回 0。口径与改造前一致，装载由现场作业完成 |
| 在线接口 | `/api/monitor/cron/task-type-report`、`/export`、`/options` 保持不变，仍按明细实时统计 |
| 代码 | `routers/task_type_snapshot.py`、`services/report/task_type_snapshot.py`、`models/task_type_snapshot.py` |
| 历史链路 | Hive 版（`hive/task_type_report_tdsql.sql`）保留作参考，其建表语句已过时，以 `schema.py` 为准 |

接口前缀 `/api/monitor/report`，五个接口：

| 接口 | 作用 | 对应在线接口 |
| --- | --- | --- |
| `GET /task-type` | 主查询（九种组合、三类任务） | `GET /task-type-report` |
| `GET /task-type/export` | 全量 XLSX 导出 | `GET /task-type-report/export` |
| `GET /task-type/options` | 分行/支行/技能下拉选项 | `GET /task-type-report/options` |
| `GET /task-type/dates` | 最近一个有快照的日期（单行点查） | 新增 |
| `GET /task-type/status` | 快照存在性与九组合行数核对 | 新增 |

落盘表 2026-11-23 迭代新增 5 列（权威定义仍以 `schema.py` 为准）：

| 物理列 | 含义 | 接口字段 |
| --- | --- | --- |
| `auth_manager_cnt` | 有权限客户经理人数 | `permission_manager_count` |
| `new_task_manager_cnt` | 有推送任务客户经理人数 | `new_task_manager_count` |
| `total_execute_job` | 总推送任务数，仅 `push_plan` 有值 | `total_execute_job` |
| `frs_brn_org_id` | 综合支行号，不适用为 `ALL` | 综合支行组合下的 `org_id` |
| `frs_brn_org_nm` | 综合支行名称 | 综合支行组合下的 `org_name` |

同时 `rpt_combo` 新增 `org_frs`（综合支行 · 支行维度）、`org_frs_skill`（综合支行 · 支行技能明细），
共九个组合；`dim_hash` 生成列改为条件式：`IF(rpt_combo IN ('org_frs','org_frs_skill'), frs_brn_org_id, brn_org_id)`
作为网点键，老组合的 `dim_hash` 不变、无需迁移（否则该组合下 `brn_org_id='ALL'` 会让同一分行下所有综合支行行主键冲突）。

## 2. 通用约定

- 请求头：主查询、导出、选项、状态接口都必须带 `X-Source-Id`、`X-Bbk-Id`；
  `X-Bbk-Id` 不是 `100` 时强制把 `first_bbk_id` 固定为该值，与在线接口共用 `enforce_branch`。
- 错误结构：与在线接口一致；参数问题 422 `report_validation_error`，
  跨分行 403 `report_scope_forbidden`，机构名称歧义 422 `organization_name_ambiguous`。
- 新增错误码：

  | 状态 | code | 含义 |
  | --- | --- | --- |
  | 404 | `report_snapshot_not_found` | 该跑数日期 + 来源没有快照行 |
  | 422 | `report_filter_not_supported` | 机构/人员筛选与所选组合维度不匹配 |

- 比例仍为百分点数值，零分母返回 `null`；`read_evidence` 与在线接口一致。

响应兼容保留 `batch`、`status`、`latest_ready_prt_dt`：按快照表的 `dw_dat_dt + source_id` 分组并别名返回 `prt_dt`，`row_total` 为实际行数，`sync_date = prt_dt`，`loaded_at = null`。`ready` 仅表示该日期已有数据，不保证装载完成；日期列表不包含无数据日期。

起止日不查 `stat_start_dt` / `stat_end_dt` 列：按 DDL 约定这两列由 `dw_dat_dt` 推导（`stat_start_dt` = 当月 1 号，`stat_end_dt` = `dw_dat_dt`），服务端直接由 `dw_dat_dt` 计算出参。原实现的 `MIN(stat_start_dt)` / `MAX(stat_end_dt)` 会让聚合按索引逐行回表读宽行（本表 100+ 指标列，单行约 1KB），单日快照几十万行时是该接口的慢 SQL 主因（实测同规模数据覆盖索引约快 9 倍）。

### 2.1 表未升级时的自动降级（重要）

本次迭代新增的 5 列可能晚于代码上线。服务启动后首次报表请求会用
`SELECT <新列> FROM swe_rm_claw_list_ind_stat LIMIT 0` 探测列是否存在（不返回行、不扫数据），
结果缓存 300 秒；缺失时**整份下线新增能力**，保证老功能照常可用：

| 能力 | 表已升级 | 表未升级（降级） |
| --- | --- | --- |
| SELECT 列集合 | 含 `auth_manager_cnt` / `new_task_manager_cnt` / `total_execute_job` | 不查这三列（避开 `Unknown column` 导致 500） |
| `permission_manager_count` | 读 `auth_manager_cnt` | 回退到改造前的实时口径（`swe_cron_jobs` + `jkh_user_inf`） |
| `new_task_manager_count` / `total_execute_job` | 按规则返回 | 恒为 `null`（前端渲染 `—`） |
| `org_type` | `zero_special` / `frs` 双轨 | 强制按 `zero_special`（`org` / `org_skill`），`frs` 不报错、不返回空 |
| `options?kind=orgs&org_type=frs` | 读 `org_frs` 的 `frs_brn_org_id` | 仍按 `org` 的 `brn_org_id` 返回 |
| 导出 | 新增两列 + 综合支行表头 | 不带新两列，表头固定「网点号/网点名称」 |
| `/task-type/status` | `EXPECTED_COMBOS` 9 个 | 只看 7 个（不误报 `org_frs` 缺失） |
| `/task-type/dates` | 不受影响 | 不受影响 |

DDL 上线后无需重启：探测缓存过期即自动切回全量能力（日志打印
`task_type_report_schema_advanced=true/false` 只在状态变化时出现）。
需要人工锁定为降级模式时可设 `MONITOR_TASK_TYPE_REPORT_LEGACY_SCHEMA=true`。

> 注：新列已存在但装载作业还没回填数据时，`permission_manager_count` 会读到 `NULL` → 返回 0；
> 此阶段可临时打开上面的 legacy 开关，改为实时口径。

## 3. 主查询 GET /task-type

### 3.1 请求参数

| 参数 | 规则 |
| --- | --- |
| `end_date` | 必填，`YYYY-MM-DD`，= 跑数日期（落盘分区），同时是统计截止日 |
| `start_date` | 可选，只允许等于 `end_date` 当月 1 号；缺省取当月 1 号。其它区间返回 422 |
| `group_by` | `overall` / `branch` / `org` / `manager` / `skill`，默认 `overall` |
| `skill_detail` | 默认 false；true 时 `group_by` 不能是 `overall` 或 `skill`；2026-10-21 起不再过滤 `skill_cnt`，技能总数为 0 的行也会返回（分页总数和导出一致） |
| `task_type` | 可选 `push_plan` / `ask_plan` / `push_other` |
| `first_bbk_id` / `first_bbk_name` | 分行筛选，需要组合含分行维度（见 3.4） |
| `org_id` / `org_name` | 网点筛选，需要组合含网点维度；物理列随 `org_type` 切换（零专 `brn_org_id` / 综合 `frs_brn_org_id`） |
| `org_type` | `zero_special`（默认）/ `frs`，**仅 `group_by=org` 时生效**，无「全部」、不做 UNION；非法值 422 `report_validation_error` |
| `user_id` | 客户经理筛选，只支持 `group_by=manager` |
| `skill_name` | 最大 256 字符，仅 `group_by=skill`；按 `skill_nm`（逻辑列 `cn_name`）精确匹配，其它维度传该参数返回 422 |
| `keyword` | 最大 100 字符，仅 `group_by=manager` / `skill`；匹配 `user_name` / `user_id` / `pst_lvl` |
| `page` / `page_size` | 成对出现，仅 `group_by=manager` / `skill` 且指定 `task_type` 时可用；`page_size` 1..100 |

组合映射：`(group_by, skill_detail, org_type)` → `rpt_combo`，共九个组合：

| group_by | skill_detail | org_type | rpt_combo | 网点键物理列 |
| --- | --- | --- | --- | --- |
| `overall` | false | — | `overall` | — |
| `branch` | false | — | `branch` | — |
| `org` | false | `zero_special` | `org` | `brn_org_id` / `brn_org_nm` |
| `org` | false | `frs` | `org_frs` | `frs_brn_org_id` / `frs_brn_org_nm` |
| `manager` | false | — | `manager` | `brn_org_id` |
| `branch` | true | — | `branch_skill` | — |
| `org` | true | `zero_special` | `org_skill` | `brn_org_id` / `brn_org_nm` |
| `org` | true | `frs` | `org_frs_skill` | `frs_brn_org_id` / `frs_brn_org_nm` |
| `manager` / `skill` | true | — | `manager_skill` | `brn_org_id` |

`org_type` 对 `org` 以外的维度一律忽略（按表中「—」列走零专口径）。
因此 `manager` / `skill` 维度下的 `org_id` 筛选**恒为 `brn_org_id`**，不接受综合支行号；
支行下拉按类型取数时，前端不要把这些维度拿到的综合支行号作为 `org_id` 传回主查询。

支行名称解析（`org_name`）：`org_type=frs` 时从落盘表 `org_frs` 组合按 `frs_brn_org_nm` 去重解析，
与 `options?kind=orgs&org_type=frs` 同源、不依赖 `jkh_user_inf`；歧义仍返回 422
`organization_name_ambiguous`，无匹配返回空结果。零专口径仍走名单快照 `jkh_user_inf`。

技能维度 `group_by=skill` 不新增落盘组合标签，直接复用 `manager_skill`：
行仍按 客户经理 × 技能 展开（`first_bbk_id` / `org_id` / `user_id` / `skill_id`），
`cn_name` 即技能名称，作为前端表格首列；`skill_count` / `permission_manager_count` /
`active_manager_count` 返回 `null`，`active_task_count` / `paused_task_count` 取
`active_job_cnt` / `paused_job_cnt`（与客户经理维度一致）。
技能维度不使用 `skill_detail`，`skill_name` 只在该维度下生效。
`keyword` 在技能维度下同样生效：`manager_skill` 行的客户经理三列都有值，按与客户经理维度
一致的语义匹配 `cm_nm` / `cm_id` / `pst_lvl`。

### 3.2 响应

```json
{
  "metric_version": "jkh_task_report_v1_snapshot",
  "consistency": "snapshot",
  "timezone": "Asia/Shanghai",
  "source_id": "RMASSIST",
  "prt_dt": "2026-09-17",
  "start_date": "2026-09-01",
  "end_date": "2026-09-17",
  "group_by": "branch",
  "skill_detail": false,
  "rpt_combo": "branch",
  "sync_date": "2026-09-17",
  "resolved_filters": {"first_bbk_id": null, "org_id": null},
  "ratio_unit": "percent",
  "read_evidence": {"push": "execution_is_read", "ask": "assumed_from_success"},
  "warnings": ["period_ratios_not_cohort_conversion", "snapshot_month_to_date"],
  "batch": {
    "prt_dt": "2026-09-17", "source_id": "RMASSIST", "status": "ready",
    "stat_start_dt": "2026-09-01", "stat_end_dt": "2026-09-17",
    "sync_date": "2026-09-17", "row_total": 576123,
    "loaded_at": null
  },
  "items": [
    {
      "first_bbk_id": "001", "first_bbk_name": "甲分行",
      "org_id": null, "org_name": null,
      "user_id": null, "user_name": null, "sapid": null, "pst_lvl": null,
      "skill_id": null, "cn_name": null,
      "task_type": "push_plan", "task_type_name": "推送(名单+方案)",
      "skill_count": 36, "permission_manager_count": 1280,
      "new_task_manager_count": 890, "active_manager_count": 212,
      "total_execute_job": 3120, "suc_execute_job": 3021,
      "read_tasks": 2870, "read_rate": 95.0,
      "recommended_customers": 15320, "read_customer_count": 4210,
      "plan_read_rate": 27.48, "insight_customer_count": 1330,
      "click_to_insight_rate": 8.68, "insight_count": 1520,
      "phone_customer_count": 640, "click_to_phone_rate": 4.18,
      "phone_count": 700
    }
  ],
  "page": null, "page_size": null, "total": 150, "has_more": false
}
```

`items` 行结构与在线接口相同（另多两个新指标，见下），前端维度字段无需改；
不同点：

1. `metric_version` 为 `jkh_task_report_v1_snapshot`，`consistency` 为 `snapshot`；
2. 新增 `prt_dt` / `rpt_combo` / `batch` 三个字段，说明数据来自哪个批次；
3. `start_date` 固定为当月 1 号，`warnings` 固定包含 `snapshot_month_to_date`；
4. 不适用维度返回 `null`：上游对“本组合用不到的维度”落的是 `'ALL'`（含名称列，
   见 [gauss/README.md](../../../gauss/README.md) 第 4 节），接口按组合维度与 `'ALL'`
   两种判据还原成 `null`；机构维度存在但名单里缺机构号时返回空串（与在线接口一致）。
5. `task_type_name` 以码值映射为准（`push_plan` / `ask_plan` / `push_other` →
   `推送(名单+方案)` / `主动提问` / `推送(仅方案)`），**不再优先取落盘 `job_type_nm`**，
   以避开仓内历史旧文案。

`warnings` 顺序：`period_ratios_not_cohort_conversion` → `snapshot_month_to_date` →
（技能明细或技能维度）`skill_rows_not_additive` → （无匹配）`no_matching_organization` /
`no_matching_skills` → （截断）`report_rows_truncated`。

### 3.3 分页与截断

- 传 `page`/`page_size` 时返回该页并给出 `total`、`has_more`，与在线接口分页语义一致；
- 不传分页时一次返回全量，但最多 `200000` 行；触及上限会截断并附
  `report_rows_truncated`，`total` 为返回行数。需要全量请用导出接口。

### 3.4 筛选与组合维度矩阵

落盘表把每个组合单独聚合，因此筛选必须落在该组合包含的维度上（否则返回 422
`report_filter_not_supported`）：

| 组合 | 支持的分行筛选 | 支持的网点筛选 | 支持的经理筛选 |
| --- | --- | --- | --- |
| `overall` | 否 | 否 | 否 |
| `branch` / `branch_skill` | 是 | 否 | 否 |
| `org` / `org_skill`（零专） | 是 | 是（`brn_org_id`） | 否 |
| `org_frs` / `org_frs_skill`（综合） | 是 | 是（`frs_brn_org_id`） | 否 |
| `manager` / `manager_skill` | 是 | 是（`brn_org_id`） | 是 |
| `skill`（复用 `manager_skill`） | 是 | 是（`brn_org_id`） | 否 |

需要“总体只在某分行范围内”的口径时，请用 `branch` 组合按分行筛选，或调用在线接口。
`keyword` 适用于 `manager` 与 `skill` 维度（两者都有客户经理列），其余维度传该参数返回 422；
技能维度下与客户经理维度同一语义匹配 `cm_nm` / `cm_id` / `pst_lvl`。

### 指标适用范围（2026-11-24）

- 技能明细不读取 `skill_cnt` 指标，`skill_count`、`permission_manager_count` 返回 `null`。
- 分行、支行和客户经理汇总自 2026-10-21 起不再过滤 `skill_cnt`（技能总数为 0 的行也返回），列表、分页 `total`、全量导出共用条件。
- `permission_manager_count` 读落盘列 `auth_manager_cnt`（不再实时 JOIN 名单），仅总体/分行/支行汇总返回；客户经理汇总及技能明细返回 `null`。列值为 `NULL` 时返回 0。
- `new_task_manager_count` ← `new_task_manager_cnt`，仅**分行/支行汇总**（`branch`、`org`、`org_frs`）返回；`overall`、技能明细、客户经理/技能维度返回 `null`。
- `total_execute_job` ← `total_execute_job`，**只有 `push_plan` 有值**；`ask_plan` / `push_other` 返回 `null`。`overall` 返回 `null`（不对外暴露）；分行/支行/客户经理/技能四个维度及技能明细都返回。
- 客户经理新增 `active_task_count` ← `active_job_cnt`、`paused_task_count` ← `paused_job_cnt`；保留源表 `NULL`（主动提问无此指标），其他维度返回 `null`。
- 技能维度复用 `manager_skill` 组合，行按 客户经理 × 技能 展开：`skill_count`、`permission_manager_count`、`active_manager_count`、`new_task_manager_count` 返回 `null`，`active_task_count` / `paused_task_count` 与客户经理维度一致；`skill_name` 按物理列 `skill_nm` 精确过滤，`keyword` 与客户经理维度同语义匹配客户经理三列，`warnings` 追加 `skill_rows_not_additive`。
- `org_id` / `org_name` 的物理列随组合切换：零专 `brn_org_id` / `brn_org_nm`，综合 `frs_brn_org_id` / `frs_brn_org_nm`；原名不追加分行名称。
- 技能明细导出删除技能数、权限人数及有推送任务客户经理人数；经理/技能导出在原「有权限客户经理数、有推送任务客户经理人数、活跃客户经理数」三个位置依次放当前活跃任务数、当前暂停任务数。旧在线接口导出保持原契约。

## 4. 导出 GET /task-type/export

与在线导出相同：必须指定 `task_type`，不能传 `page`/`page_size`，其余筛选参数与主查询一致
（含 `org_type`，列集合与主查询同组合裁剪）。
`group_by=skill` 同样支持导出，首列为技能名称（`cn_name`），随后是分行/网点/客户经理标识列，
不导出 `技能数`、`有权限客户经理数`、`活跃客户经理数`，任务数两列沿用客户经理维度的位置。

2026-11-24 迭代新增两列并位于固定位置：

- `有推送任务客户经理人数`：紧跟「有权限客户经理数」，仅分行/支行（非技能明细）导出；
- `总推送任务数`：紧跟「成功任务数」之前，四个维度与技能明细都导出，但仅 `push_plan` 导出；
  `ask_plan` / `push_other` 与 `overall` 维度不带该列。

综合支行表头：`org_type=frs`（即 `rpt_combo` 为 `org_frs` / `org_frs_skill`）时，
「网点号 / 网点名称」改为「综合支行号 / 综合支行名称」；零专维持原名。

返回真实 XLSX（工作表名 `统计报表` 或 `技能明细`），
超过 `50000` 行返回 413 `report_export_too_large`，`Content-Disposition` 暴露给前端。

## 5. 选项 GET /task-type/options

参数 `end_date`、`kind=branches|orgs|skills`、可选 `first_bbk_id`（查支行选项时必须指定分行，
否则 422 `report_branch_required`）、可选 `org_type`（`zero_special` 默认 / `frs`，仅 `kind=orgs` 生效）。

**全部选项只读落盘快照表 `swe_rm_claw_list_ind_stat`，不再查询 `jkh_user_inf`。**
均按请求 `end_date` 当天、对应组合去重取数，响应 `sync_date` 为请求的 `end_date`；
当天没有快照行时返回空 `items`（不返回 404，也不回退到其它日期）。仍保留 `X-Bbk-Id` 分行权限限制。

| kind | 组合 | 取值列 → 返回 |
| --- | --- | --- |
| `branches` | `branch` | `frs_bbk_org_id` / `frs_bbk_org_nm` → `{value, label}` |
| `orgs`（`zero_special`） | `org` | `brn_org_id` / `brn_org_nm` |
| `orgs`（`frs`） | `org_frs` | `frs_brn_org_id` / `frs_brn_org_nm` |
| `skills` | `manager_skill` | `skill_nm` → `{value: skill_nm, label: skill_nm}` |

机构选项会对空串名称用 ID 回退（`COALESCE(MIN(NULLIF(name, '')), id)`），按 ID 升序；
`skills` 只取 `skill_cnt <> 0` 且 `skill_nm` 非空的行，按名称去重排序。
传入 `first_bbk_id` 时均按分行收窄。

## 6. 日期 GET /task-type/dates

参数：`month`（可选 `YYYY-MM`；指定时只看该月）。`limit` 已废弃（仅做 1..90 兼容校验，不影响结果）。
返回最近**一个**有快照的日期：

```json
{
  "source_id": "RMASSIST",
  "latest_ready_prt_dt": "2026-09-17",
  "items": [
    {"prt_dt": "2026-09-17", "status": "ready", "row_total": 0,
     "stat_start_dt": "2026-09-01", "stat_end_dt": "2026-09-17",
     "loaded_at": null}
  ]
}
```

实现：**一次主键前缀点查**，不扫历史范围。

```sql
-- 缺省
SELECT dw_dat_dt AS prt_dt FROM swe_rm_claw_list_ind_stat
WHERE source_id = ? ORDER BY dw_dat_dt DESC LIMIT 1;
-- month=2026-11（扫描范围收窄到该月半开区间）
SELECT dw_dat_dt AS prt_dt FROM swe_rm_claw_list_ind_stat
WHERE source_id = ? AND dw_dat_dt >= ? AND dw_dat_dt < ?
ORDER BY dw_dat_dt DESC LIMIT 1;
```

`source_id` 是主键第二列，所以 **不能** 写成
`WHERE source_id = ? ... GROUP BY dw_dat_dt, source_id ORDER BY dw_dat_dt DESC LIMIT n`：
它无法靠 `LIMIT` 提前结束，会退化成整索引扫描 + 临时表排序，是页面加载的慢 SQL 主因
（本地同构数据：43ms → 0ms）。带上 `ORDER BY dw_dat_dt DESC LIMIT 1` 后
沿主键索引反向扫、命中第一个 `source_id` 匹配行就停。

语义与前端用法（重要）：

- 前端只用两个信息：`latest_ready_prt_dt`（默认日期）、结果起点（`items[0].prt_dt`）。
- **不再返回历史日期列表，因此不再把「有数据空缺的日期」置灰**；用户选到断档日时，
  报表接口返回 404 `report_snapshot_not_found` → 页面展示「暂无出仓数据」空态。
- 仍会置灰「晚于最近快照日、早于 T-1」的日期（它们本来就没数据）。
- 日期列表**不统计行数**，`row_total` 恒为 `0`；需要精确行数用 `GET /task-type/status`。
- 指定 `month` 时只看该月；该月无快照则 `items` 为空、`latest_ready_prt_dt` 为 `null`
  （不返回 404，也不回退到其它月份）。

## 7. 状态 GET /task-type/status

参数 `end_date`；返回批次信息、九个组合的行数与缺失组合（`missing_combos`），
用于出仓后核对完整性（`EXPECTED_COMBOS` 含 `org_frs` / `org_frs_skill`）：

```json
{
  "batch": {"prt_dt": "2026-09-17", "source_id": "RMASSIST", "status": "ready",
            "row_total": 576123, "sync_date": "2026-09-17",
            "stat_start_dt": "2026-09-01", "stat_end_dt": "2026-09-17",
            "loaded_at": null},
  "combo_counts": [{"rpt_combo": "manager_skill", "row_cnt": 421000}],
  "missing_combos": ["org_frs", "org_skill", "org_frs_skill"]
}
```

该日期与来源没有快照行时返回 404；不再返回批次状态相关的 409。

## 8. 前端切换指引

1. URL：`/api/monitor/cron/task-type-report` → `/api/monitor/report/task-type`，
   导出与选项同理；请求头不变。
2. 日期：把 `start_date`/`end_date` 改为只传 `end_date`（跑数日期），
   日期选择器数据源换成 `/task-type/dates`（只返回最近一个有数据的日期，
   用它定默认日期并禁掉晚于它的日期，仍以 T-1 为上限）。
   `/dates` 不再返回历史日期列表，**不再把断档日置灰**：选到无数据的日期时，
   报表接口返回 404 → 展示「暂无出仓数据」空态。`limit` 参数已废弃，可继续传（不影响结果）。
3. 响应：行字段不变；如需提示“落盘口径”，读 `consistency` / `warnings` / `batch`。
4. 机构筛选：按 3.4 的矩阵限制可选范围（例如总体汇总不允许选分行）。支行维度新增「支行类型」
   筛选器（零专 / 综合，无「全部」、默认零专），切类型时同时改支行下拉
   （`options?kind=orgs&org_type=`）与主查询的 `org_type`；分行维度下切换也用它区分两类支行。
   客户经理/技能维度忽略 `org_type`，`org_id` 只能传零专支行号（见 3.1）。
5. 空态：仅 `report_snapshot_not_found` 显示暂无出仓数据；其它错误显示失败信息，不再提示批次装载中。权限人数（有权限/有推送任务客户经理人数）仅在总体/分行/支行汇总展示，`总推送任务数` 仅 `push_plan` 有值。
6. 任务类型文案按 `task_type` 枚举在前端本地映射：「推送（名单+方案）」「主动提问」「推送（仅方案）」，不依赖响应里的 `task_type_name`。
6. 技能维度：统计维度选「技能」时 `group_by=skill`，表格首列为技能名称且不再下钻；技能下拉走
   `options?kind=skills&first_bbk_id=<当前分行>`，选中后以 `skill_name` 精确过滤（仅该维度有效）；
   客户经理搜索框以 `keyword` 过滤（`manager` / `skill` 维度通用）。

## 9. 测试与运行

```powershell
.\venv\Scripts\python.exe -m pytest tests/test_task_type_report_snapshot.py -q
```

测试覆盖组合映射（含 `(org, skill_detail) × (zero_special/frs)` 四条路径与 `org_type` 仅对 `org` 生效）、
维度还原、NULL 语义（`'ALL'`、`new_task_manager_count` / `total_execute_job` 适用面）、
任务类型过滤与排序、`task_type_name` 码值映射、分页与 `has_more`、关键字转义、
筛选维度限制、`org_type` 非法值 422、跨分行 403、名称歧义 422、综合支行名称解析与选项取数、
无快照行 404、来源隔离、日期/状态（`missing_combos` 九个组合）/选项接口、
XLSX 导出列（新增两列、综合支行表头、列集合裁剪）与参数校验，
以及 `batch` 汇总不得对未索引的 `stat_start_dt` / `stat_end_dt` 做 `MIN`/`MAX`（避免宽行回表）。
SQLite 只验证逻辑与 SQL 形状，不代表 TDSQL 方言与性能；上线前需在目标环境核对执行计划与耗时。
