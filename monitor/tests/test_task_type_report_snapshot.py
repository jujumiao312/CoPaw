# -*- coding: utf-8 -*-
"""落盘快照接口：SQLite 验证过滤/排序/分页/装配，ASGI 验证契约与导出。

SQLite 只用于验证逻辑与 SQL 形状，不代表 TDSQL 方言与性能验证。
"""

import sqlite3
from datetime import date
from io import BytesIO
import re
from types import SimpleNamespace

import httpx
import pytest
from openpyxl import load_workbook

from monitor.app._app import app
from monitor.app.database import schema
from monitor.app.models.task_type_report import (
    COMMON_METRIC_FIELDS,
    COMMON_METRIC_INT_FIELDS,
    ReportOptionsParams,
)
from monitor.app.models.task_type_snapshot import SnapshotReportParams
from monitor.app.services.cron import task_type_report as cron_report
from monitor.app.services.report import task_type_snapshot as snapshot_module
from monitor.app.services.report.task_type_snapshot import (
    ADVANCED_COLUMNS,
    EXPECTED_COMBOS,
    LEGACY_EXPECTED_COMBOS,
    SNAPSHOT_SOURCE_COLUMNS,
    TaskTypeSnapshotService,
    combo_of,
)

BASE_URL = "/api/monitor/report/task-type"
HEADERS = {"X-Source-Id": "S", "X-Bbk-Id": "100"}
DATE = "2026-09-17"
DATE_VALUE = date(2026, 9, 17)
TASK_TYPES = ("push_plan", "ask_plan", "push_other")
LABELS = {
    "push_plan": "推送(名单+方案)",
    "ask_plan": "主动提问",
    "push_other": "推送(仅方案)",
}


class SqliteConnection:
    """把同步 sqlite3 包成报表服务需要的最小异步连接接口。"""

    def __init__(self, connection: sqlite3.Connection):
        self._connection = connection
        self._connection.row_factory = sqlite3.Row

    @property
    def is_connected(self) -> bool:
        return True

    async def fetch_all(self, sql: str, params=()):
        cursor = self._connection.execute(
            sql.replace("%s", "?"), tuple(params or ())
        )
        return [dict(row) for row in cursor.fetchall()]

    async def fetch_one(self, sql: str, params=()):
        rows = await self.fetch_all(sql, params)
        return rows[0] if rows else None

    async def execute(self, sql: str, params=()):
        self._connection.execute(sql.replace("%s", "?"), tuple(params or ()))
        self._connection.commit()


COMMON_SCHEMA_COLUMNS = ",\n    ".join(
    f"{field} {'INTEGER' if field in COMMON_METRIC_INT_FIELDS else 'REAL'}"
    for field in COMMON_METRIC_FIELDS
)
SCHEMA = f"""
CREATE TABLE swe_rm_claw_list_ind_stat(
    dw_dat_dt TEXT, source_id TEXT,
    rpt_combo TEXT, job_type TEXT, frs_bbk_org_id TEXT DEFAULT '',
    brn_org_id TEXT DEFAULT '', cm_id TEXT DEFAULT '',
    skill_id TEXT DEFAULT '', frs_bbk_org_nm TEXT DEFAULT '',
    brn_org_nm TEXT DEFAULT '', frs_brn_org_id TEXT DEFAULT '',
    frs_brn_org_nm TEXT DEFAULT '', cm_nm TEXT DEFAULT '',
    pst_lvl TEXT DEFAULT '', skill_nm TEXT DEFAULT '',
    job_type_nm TEXT DEFAULT '', skill_cnt INTEGER DEFAULT 0,
    auth_manager_cnt INTEGER, active_manager_cnt INTEGER,
    new_task_manager_cnt INTEGER, active_job_cnt INTEGER,
    paused_job_cnt INTEGER, total_execute_job INTEGER DEFAULT 0,
    suc_execute_job INTEGER DEFAULT 0,
    read_tasks INTEGER DEFAULT 0, read_rate REAL,
    recommended_customers INTEGER, read_customer_cnt INTEGER,
    plan_read_rate REAL, insight_customer_cnt INTEGER,
    click_to_insight_rate REAL, insight_cnt INTEGER,
    phone_customer_cnt INTEGER, click_to_phone_rate REAL,
    phone_cnt INTEGER,
    {COMMON_SCHEMA_COLUMNS},
    stat_start_dt TEXT, stat_end_dt TEXT);
CREATE TABLE jkh_user_inf(user_id TEXT, sync_date TEXT, first_bbk_id TEXT,
    org_id TEXT, first_bbk_nm TEXT, org_nm TEXT, user_name TEXT,
    pst_lvl TEXT);
CREATE TABLE swe_cron_jobs(tenant_id TEXT, source_id TEXT, status TEXT);
"""

INSERT_SQL = (
    "INSERT INTO swe_rm_claw_list_ind_stat ("
    "dw_dat_dt, source_id, rpt_combo, job_type, frs_bbk_org_id, "
    "brn_org_id, frs_brn_org_id, cm_id, skill_id, frs_bbk_org_nm, "
    "brn_org_nm, frs_brn_org_nm, cm_nm, pst_lvl, skill_nm, job_type_nm, "
    "skill_cnt, auth_manager_cnt, active_manager_cnt, "
    "new_task_manager_cnt, total_execute_job, suc_execute_job, "
    "read_tasks, read_rate, recommended_customers, "
    "stat_start_dt, stat_end_dt) VALUES ("
    ":prt_dt, :source_id, :rpt_combo, :task_type, :first_bbk_id, "
    ":org_id, :frs_brn_org_id, :user_id, :skill_id, :first_bbk_nm, "
    ":org_nm, :frs_brn_org_nm, :user_name, :pst_lvl, :cn_name, "
    ":task_type_name, :skill_cnt, :auth_manager_cnt, :active_manager_cnt, "
    ":new_task_manager_cnt, :total_execute_job, :suc_execute_job, "
    ":read_tasks, :read_rate, :recommended_customers, "
    ":stat_start_dt, :stat_end_dt)"
)


def snapshot_row(combo, dims, task_type, **metrics):
    """构造一行落盘快照；不适用维度的空串由 dims 缺省值提供。"""
    values = {
        "prt_dt": DATE,
        "source_id": "S",
        "rpt_combo": combo,
        "task_type": task_type,
        "task_type_name": LABELS[task_type],
        "first_bbk_id": "",
        "org_id": "",
        "frs_brn_org_id": "",
        "user_id": "",
        "skill_id": "",
        "first_bbk_nm": (
            "甲分行" if dims.get("first_bbk_id") == "001" else "乙分行"
        ),
        "org_nm": "同名支行",
        "frs_brn_org_nm": "综合支行",
        "user_name": "alice" if dims.get("user_id") == "alice" else "bob",
        "pst_lvl": "L2" if dims.get("user_id") == "alice" else "L1",
        "cn_name": "技能一" if dims.get("skill_id") else "",
        "stat_start_dt": "2026-09-01",
        "stat_end_dt": DATE,
        "skill_cnt": 1,
        "auth_manager_cnt": 1,
        "new_task_manager_cnt": 1,
        "total_execute_job": 3,
        "suc_execute_job": 3,
        "read_tasks": 2,
        "read_rate": 66.67,
        "active_manager_cnt": None,
        "recommended_customers": None,
    }
    values.update(dims)
    values.update(metrics)
    return values


def seed(connection: sqlite3.Connection) -> int:
    """只建快照、名单、权限来源三张表，准备六个组合数据。"""
    connection.executescript(SCHEMA)
    connection.executemany(
        "INSERT INTO jkh_user_inf VALUES(?,?,?,?,?,?,?,?)",
        [
            ("alice", DATE, "001", "01", "甲分行", "同名支行", "alice", "L2"),
            ("bob", DATE, "002", "01", "乙分行", "同名支行", "bob", "L1"),
            ("carol", DATE, "003", "03", "丙分行", "空支行", "carol", "L3"),
        ],
    )
    connection.executemany(
        "INSERT INTO swe_cron_jobs VALUES(?,?,?)",
        [
            ("alice", "S", "active"),
            ("alice", "S", "active"),
            ("bob", "S", "active"),
            ("bob", "OTHER", "active"),
        ],
    )
    rows = []
    for task_type in TASK_TYPES:
        rows.append(snapshot_row("overall", {}, task_type))
        for bbk, user in (("001", "alice"), ("002", "bob")):
            rows.append(
                snapshot_row("branch", {"first_bbk_id": bbk}, task_type)
            )
            rows.append(
                snapshot_row(
                    "org", {"first_bbk_id": bbk, "org_id": "01"}, task_type
                )
            )
            rows.append(
                snapshot_row(
                    "manager",
                    {"first_bbk_id": bbk, "org_id": "01", "user_id": user},
                    task_type,
                    active_manager_cnt=None if task_type == "ask_plan" else 1,
                    recommended_customers=(
                        None if task_type == "push_other" else 4
                    ),
                )
            )
            rows.append(
                snapshot_row(
                    "branch_skill",
                    {"first_bbk_id": bbk, "skill_id": "k1"},
                    task_type,
                )
            )
            rows.append(
                snapshot_row(
                    "manager_skill",
                    {
                        "first_bbk_id": bbk,
                        "org_id": "01",
                        "user_id": user,
                        "skill_id": "k1",
                    },
                    task_type,
                )
            )
    connection.executemany(INSERT_SQL, rows)
    common_assignments = ", ".join(
        f"{field} = ?" for field in COMMON_METRIC_FIELDS
    )
    common_values = tuple(
        index
        if field in COMMON_METRIC_INT_FIELDS
        else (index + 0.25) / 100
        if field == "vld_ctc_cust_rate"
        else index + 0.25
        for index, field in enumerate(COMMON_METRIC_FIELDS, 1)
    )
    connection.execute(
        f"UPDATE swe_rm_claw_list_ind_stat SET {common_assignments}",
        common_values,
    )
    connection.execute(
        "INSERT INTO swe_rm_claw_list_ind_stat ("
        "dw_dat_dt, source_id, rpt_combo, job_type, frs_bbk_org_id, "
        "brn_org_id, cm_id, skill_id, stat_start_dt, stat_end_dt) VALUES "
        "(?, 'OTHER', 'overall', 'push_plan', '', '', '', '', ?, ?)",
        (DATE, "2026-09-01", DATE),
    )
    connection.commit()
    return len(rows)


@pytest.fixture
def env(monkeypatch):
    raw = sqlite3.connect(":memory:")
    row_count = seed(raw)
    connection = SqliteConnection(raw)
    monkeypatch.setattr(cron_report, "get_db_connection", lambda: connection)
    # 列探测结果是模块级缓存，每个用例重新探一次，避免用例间互相影响。
    monkeypatch.setattr(
        snapshot_module, "_schema_probe", {"at": 0.0, "advanced": False}
    )
    yield SimpleNamespace(raw=raw, connection=connection, row_count=row_count)
    raw.close()


@pytest.fixture
def legacy_env(monkeypatch):
    """现场表还没加 2026-11-23 迭代的 5 个新列时的环境。"""
    raw = sqlite3.connect(":memory:")
    row_count = seed(raw)
    for column in ADVANCED_COLUMNS:
        raw.execute(f"ALTER TABLE swe_rm_claw_list_ind_stat DROP COLUMN {column}")
    raw.commit()
    connection = SqliteConnection(raw)
    monkeypatch.setattr(cron_report, "get_db_connection", lambda: connection)
    monkeypatch.setattr(
        snapshot_module, "_schema_probe", {"at": 0.0, "advanced": False}
    )
    yield SimpleNamespace(raw=raw, connection=connection, row_count=row_count)
    raw.close()


def params(**overrides) -> SnapshotReportParams:
    values = {"end_date": DATE}
    values.update(overrides)
    return SnapshotReportParams(**values)


def options(kind: str, bbk: str | None = None) -> ReportOptionsParams:
    return ReportOptionsParams(
        end_date=DATE_VALUE, kind=kind, first_bbk_id=bbk
    )


def service() -> TaskTypeSnapshotService:
    return TaskTypeSnapshotService()


async def request(path=BASE_URL, query=None, headers=None):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        return await client.get(
            path, params=query or {}, headers=headers or HEADERS
        )


@pytest.mark.asyncio
async def test_combo_mapping_and_dimension_restore(env):
    report = await service().get_report(
        params(group_by="manager", skill_detail=True), "S", "100"
    )
    assert report.rpt_combo == "manager_skill"
    assert report.consistency == "snapshot"
    assert report.metric_version == "jkh_task_report_v1_snapshot"
    assert report.sync_date == DATE
    assert report.start_date.isoformat() == "2026-09-01"
    assert report.total == 6
    row = report.items[0]
    assert row.first_bbk_id == "001"
    assert row.org_id == "01"
    assert row.user_id == "alice"
    assert row.sapid == "alice"
    assert row.skill_id == "k1"
    assert row.cn_name == "技能一"
    assert row.permission_manager_count is None
    assert row.skill_count is None
    assert row.task_type == "push_plan"
    assert row.task_type_name == "推送(名单+方案)"
    assert "skill_rows_not_additive" in report.warnings
    assert "snapshot_month_to_date" in report.warnings


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "group_by,skill_detail",
    [
        ("branch", False),
        ("org", False),
        ("manager", False),
        ("branch", True),
        ("manager", True),
    ],
)
async def test_common_metrics_return_for_each_available_dimension(
    env, group_by, skill_detail
):
    report = await service().get_report(
        params(group_by=group_by, skill_detail=skill_detail), "S", "100"
    )
    assert report.items
    for row in report.items:
        assert all(
            getattr(row, field) is not None
            for field in COMMON_METRIC_FIELDS
        )
        assert row.vld_ctc_cust_qty == 1
        assert row.vld_ctc_cust_rate == pytest.approx(2.25)
        assert row.wlth_prod_buy_cm_qty_t1 == 3
        assert row.fnd_inc_t14 == 46.25


@pytest.mark.asyncio
async def test_overall_rows_have_no_dimensions(env):
    report = await service().get_report(params(), "S", "100")
    assert report.rpt_combo == "overall"
    assert report.total == 3
    for row in report.items:
        assert row.first_bbk_id is None
        assert row.org_id is None
        assert row.user_id is None
        assert row.skill_id is None
        assert row.first_bbk_name is None
    assert report.batch.row_total == env.row_count


@pytest.mark.asyncio
async def test_task_type_filter_and_stable_order(env):
    single = await service().get_report(
        params(group_by="branch", task_type="ask_plan"), "S", "100"
    )
    assert [row.task_type for row in single.items] == ["ask_plan"] * 2
    full = await service().get_report(params(group_by="branch"), "S", "100")
    assert [row.task_type for row in full.items] == [
        "push_plan",
        "ask_plan",
        "push_other",
    ] * 2
    assert [row.first_bbk_id for row in full.items[:3]] == ["001"] * 3
    assert full.items[0].permission_manager_count == 1
    assert full.items[3].permission_manager_count == 1


@pytest.mark.asyncio
async def test_null_metrics_stay_null(env):
    report = await service().get_report(params(group_by="manager"), "S", "100")
    rows = {(row.task_type, row.user_id): row for row in report.items}
    assert rows[("ask_plan", "alice")].active_manager_count is None
    assert rows[("push_other", "alice")].recommended_customers is None
    assert rows[("push_plan", "alice")].recommended_customers == 4
    assert rows[("push_plan", "alice")].active_manager_count is None


@pytest.mark.asyncio
async def test_pagination_returns_total_and_has_more(env):
    report = await service().get_report(
        params(
            group_by="manager",
            task_type="push_plan",
            page=2,
            page_size=1,
        ),
        "S",
        "100",
    )
    assert report.total == 2
    assert report.page == 2 and report.page_size == 1
    assert report.has_more is False
    assert [row.user_id for row in report.items] == ["bob"]
    first_page = await service().get_report(
        params(
            group_by="manager",
            task_type="push_plan",
            page=1,
            page_size=1,
        ),
        "S",
        "100",
    )
    assert [row.user_id for row in first_page.items] == ["alice"]
    assert first_page.has_more is True


@pytest.mark.asyncio
async def test_keyword_matches_name_id_and_level(env):
    for keyword, expected in (
        ("ali", "alice"),
        ("L1", "bob"),
        ("bob", "bob"),
        ("1_", ""),
    ):
        report = await service().get_report(
            params(group_by="manager", task_type="push_plan", keyword=keyword),
            "S",
            "100",
        )
        assert [row.user_id for row in report.items] == (
            [expected] if expected else []
        )


@pytest.mark.asyncio
async def test_skill_dimension_keyword_filters_manager_columns(env):
    """技能维度支持客户经理搜索，语义与客户经理维度一致。"""
    queries: list[str] = []
    env.raw.set_trace_callback(queries.append)
    report = await service().get_report(
        params(
            group_by="skill",
            task_type="push_plan",
            keyword="alice",
            page=1,
            page_size=20,
        ),
        "S",
        "100",
    )
    assert report.total == 1
    assert [row.user_id for row in report.items] == ["alice"]
    select_sql = next(
        sql for sql in queries if "rpt_combo" in sql and "LIMIT" in sql
    )
    assert "rpt_combo = 'manager_skill'" in select_sql
    assert "cm_nm LIKE '%alice%' ESCAPE '!'" in select_sql
    assert "cm_id LIKE '%alice%' ESCAPE '!'" in select_sql
    assert "pst_lvl LIKE '%alice%' ESCAPE '!'" in select_sql


@pytest.mark.asyncio
@pytest.mark.parametrize("group_by", ["overall", "branch", "org"])
async def test_keyword_still_rejected_outside_manager_and_skill(env, group_by):
    response = await request(
        query={"end_date": DATE, "group_by": group_by, "keyword": "alice"}
    )
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "report_validation_error"


@pytest.mark.asyncio
async def test_filter_scope_must_match_combo(env):
    with pytest.raises(cron_report.ReportError) as excinfo:
        await service().get_report(params(first_bbk_id="001"), "S", "100")
    assert excinfo.value.code == "report_filter_not_supported"
    assert excinfo.value.status_code == 422
    with pytest.raises(cron_report.ReportError) as excinfo:
        await service().get_report(
            params(group_by="branch", org_id="01"), "S", "100"
        )
    assert excinfo.value.code == "report_filter_not_supported"


@pytest.mark.asyncio
async def test_scope_forbidden_and_ambiguous_name(env):
    with pytest.raises(cron_report.ReportError) as excinfo:
        await service().get_report(
            params(group_by="branch", first_bbk_id="003"), "S", "001"
        )
    assert excinfo.value.status_code == 403
    with pytest.raises(cron_report.ReportError) as excinfo:
        await service().get_report(
            params(group_by="org", org_name="同名支行"), "S", "100"
        )
    assert excinfo.value.code == "organization_name_ambiguous"


@pytest.mark.asyncio
async def test_name_resolution_narrows_scope(env):
    report = await service().get_report(
        params(group_by="branch", first_bbk_name="甲分行"), "S", "100"
    )
    assert report.resolved_filters.first_bbk_id == "001"
    assert {row.first_bbk_id for row in report.items} == {"001"}
    empty = await service().get_report(
        params(group_by="branch", first_bbk_name="不存在分行"), "S", "100"
    )
    assert empty.items == [] and empty.total == 0
    assert "no_matching_organization" in empty.warnings


@pytest.mark.asyncio
async def test_missing_and_loading_batch(env):
    with pytest.raises(cron_report.ReportError) as excinfo:
        await service().get_report(params(end_date="2026-09-30"), "S", "100")
    assert excinfo.value.status_code == 404
    assert excinfo.value.code == "report_snapshot_not_found"
    with pytest.raises(cron_report.ReportError) as excinfo:
        await service().get_report(params(end_date="2026-09-18"), "S", "100")
    assert excinfo.value.status_code == 404
    assert excinfo.value.code == "report_snapshot_not_found"


@pytest.mark.asyncio
async def test_source_isolation(env):
    report = await service().get_report(params(), "OTHER", "100")
    assert report.total == 1
    assert report.batch.source_id == "OTHER"


@pytest.mark.asyncio
async def test_report_without_batch_table_keeps_permission_counts(env):
    tables = {
        row[0]
        for row in env.raw.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        )
    }
    assert "swe_task_type_report_batch" not in tables
    response = await request(
        query={
            "end_date": DATE,
            "group_by": "org",
            "task_type": "push_plan",
        }
    )
    assert response.status_code == 200
    body = response.json()
    assert body["sync_date"] == DATE
    assert body["batch"]["sync_date"] == DATE
    assert body["batch"]["loaded_at"] is None
    assert [row["permission_manager_count"] for row in body["items"]] == [1, 1]


@pytest.mark.asyncio
async def test_dates_and_status(env):
    dates = await service().get_dates("S")
    assert [item.prt_dt.isoformat() for item in dates.items] == [
        DATE,
    ]
    assert dates.latest_ready_prt_dt.isoformat() == DATE
    scoped = await service().get_dates("S", "2026-09")
    assert len(scoped.items) == 1
    status = await service().get_status(params(), "S", "100")
    assert status.batch.status == "ready"
    counts = {item.rpt_combo: item.row_cnt for item in status.combo_counts}
    assert counts["manager"] == 6
    assert counts["overall"] == 3
    assert status.missing_combos == ["org_frs", "org_skill", "org_frs_skill"]


@pytest.mark.asyncio
async def test_options_follow_batch_snapshot(env):
    branches = await service().get_options(options("branches"), "S", "100")
    assert [item.value for item in branches.items] == ["001", "002"]
    assert branches.sync_date == DATE
    orgs = await service().get_options(options("orgs", "001"), "S", "100")
    assert [item.value for item in orgs.items] == ["01"]


@pytest.mark.asyncio
async def test_http_contract_and_validation(env):
    response = await request(query={"end_date": DATE, "group_by": "branch"})
    assert response.status_code == 200
    body = response.json()
    assert body["metric_version"] == "jkh_task_report_v1_snapshot"
    assert body["consistency"] == "snapshot"
    assert body["ratio_unit"] == "percent"
    assert body["read_evidence"]["ask"] == "assumed_from_success"
    assert body["resolved_filters"] == {
        "first_bbk_id": None,
        "org_id": None,
    }
    assert body["rpt_combo"] == "branch"
    assert len(body["items"]) == 6
    default_start = await request(query={"end_date": DATE})
    assert default_start.status_code == 200
    assert default_start.json()["start_date"] == "2026-09-01"
    bad_start = await request(
        query={"end_date": DATE, "start_date": "2026-09-02"}
    )
    assert bad_start.status_code == 422
    assert bad_start.json()["detail"]["code"] == "report_validation_error"
    missing_header = await request(headers={"X-Source-Id": "S"})
    assert missing_header.status_code == 422
    not_found = await request(query={"end_date": "2026-09-30"})
    assert not_found.status_code == 404
    not_ready = await request(query={"end_date": "2026-09-18"})
    assert not_ready.status_code == 404
    assert not_ready.json()["detail"]["code"] == "report_snapshot_not_found"
    filter_scope = await request(
        query={"end_date": DATE, "first_bbk_id": "001"}
    )
    assert filter_scope.status_code == 422
    assert (
        filter_scope.json()["detail"]["code"] == "report_filter_not_supported"
    )


@pytest.mark.asyncio
async def test_http_export_xlsx(env):
    response = await request(
        path=f"{BASE_URL}/export",
        query={
            "end_date": DATE,
            "group_by": "branch",
            "task_type": "push_plan",
        },
    )
    assert response.status_code == 200
    assert response.headers["content-type"].startswith(
        "application/vnd.openxmlformats"
    )
    assert "filename*=UTF-8''" in response.headers["content-disposition"]
    sheet = load_workbook(BytesIO(response.content)).active
    assert sheet.title == "统计报表"
    assert sheet.max_row == 3
    assert sheet["A1"].value == "分行号"
    assert sheet["A2"].value == "001"
    # 有权限客户经理数不在数据源里，导出必须带上接口实时算出来的值
    headers = [cell.value for cell in sheet[1]]
    assert "有权限客户经理数" in headers
    permission_column = headers.index("有权限客户经理数") + 1
    assert headers[-46] == "强接触客户数"
    assert headers[-1] == "基金中收(T+14)"
    assert sheet.cell(row=2, column=len(headers) - 45).value == 1
    rate_column = headers.index("强接触客户率") + 1
    rate_cell = sheet.cell(row=2, column=rate_column)
    assert rate_cell.value == pytest.approx(0.0225)
    assert rate_cell.number_format == "0.00%"
    assert sheet.cell(row=2, column=len(headers)).value == 46.25
    assert sheet.cell(row=2, column=permission_column).value == 1
    skill_export = await request(
        path=f"{BASE_URL}/export",
        query={
            "end_date": DATE,
            "group_by": "branch",
            "skill_detail": True,
            "task_type": "push_plan",
        },
    )
    skill_sheet = load_workbook(BytesIO(skill_export.content)).active
    assert skill_sheet.title == "技能明细"
    assert skill_sheet["C1"].value == "技能名称"
    without_type = await request(
        path=f"{BASE_URL}/export", query={"end_date": DATE}
    )
    assert without_type.status_code == 422
    with_page = await request(
        path=f"{BASE_URL}/export",
        query={
            "end_date": DATE,
            "group_by": "manager",
            "task_type": "push_plan",
            "page": 1,
            "page_size": 10,
        },
    )
    assert with_page.status_code == 422


@pytest.mark.asyncio
@pytest.mark.parametrize("group", ["overall", "branch", "org", "manager"])
async def test_export_task_type_names_are_canonical_for_every_group(
    env, group
):
    env.raw.execute(
        "UPDATE swe_rm_claw_list_ind_stat SET job_type_nm = job_type"
    )
    for task_type in TASK_TYPES:
        exported = await request(
            path=f"{BASE_URL}/export",
            query={
                "end_date": DATE,
                "group_by": group,
                "task_type": task_type,
            },
        )
        assert exported.status_code == 200
        workbook = load_workbook(BytesIO(exported.content))
        sheet = workbook.active
        headers = [cell.value for cell in sheet[1]]
        column = headers.index("任务类型") + 1
        values = [
            sheet.cell(row=row, column=column).value
            for row in range(2, sheet.max_row + 1)
        ]
        assert values and set(values) == {LABELS[task_type]}
        workbook.close()


@pytest.mark.asyncio
async def test_http_dates_status_and_options(env):
    dates = await request(path=f"{BASE_URL}/dates")
    assert dates.status_code == 200
    assert dates.json()["latest_ready_prt_dt"] == DATE
    scoped = await request(
        path=f"{BASE_URL}/dates", query={"month": "2026-09", "limit": 1}
    )
    assert len(scoped.json()["items"]) == 1
    status = await request(path=f"{BASE_URL}/status", query={"end_date": DATE})
    assert status.status_code == 200
    assert status.json()["missing_combos"] == [
        "org_frs",
        "org_skill",
        "org_frs_skill",
    ]
    options_response = await request(
        path=f"{BASE_URL}/options",
        query={"end_date": DATE, "kind": "branches"},
    )
    assert options_response.status_code == 200
    assert [item["value"] for item in options_response.json()["items"]] == [
        "001",
        "002",
    ]
    bad_month = await request(
        path=f"{BASE_URL}/dates", query={"month": "2026-13"}
    )
    assert bad_month.status_code == 422
    bad_kind = await request(
        path=f"{BASE_URL}/options",
        query={"end_date": DATE, "kind": "unknown"},
    )
    assert bad_kind.status_code == 422


def seed_high_source(connection: sqlite3.Connection) -> None:
    """造一批按高斯落数口径写入的行：不适用维度写 'ALL'。"""
    connection.executemany(
        "INSERT INTO swe_rm_claw_list_ind_stat ("
        "dw_dat_dt, source_id, rpt_combo, job_type, frs_bbk_org_id,"
        " brn_org_id, cm_id, skill_id, frs_bbk_org_nm, brn_org_nm,"
        " cm_nm, pst_lvl, skill_nm, job_type_nm, active_manager_cnt,"
        " skill_cnt) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,1)",
        [
            (
                DATE, "G", "overall", "push_plan", "ALL", "ALL", "ALL", "ALL",
                "ALL", "ALL", "ALL", "ALL", "ALL", LABELS["push_plan"], 7,
            ),
            (
                DATE, "G", "branch", "push_plan", "001", "ALL", "ALL", "ALL",
                "甲分行", "ALL", "ALL", "ALL", "ALL", LABELS["push_plan"], 7,
            ),
            (
                DATE, "G", "manager", "push_plan", "001", "01", "alice", "ALL",
                "甲分行", "同名支行", "alice", "L2", "ALL",
                LABELS["push_plan"], None,
            ),
            (
                DATE, "G", "branch", "push_plan", "ALL", "ALL", "ALL", "ALL",
                "ALL", "ALL", "ALL", "ALL", "ALL", LABELS["push_plan"], 7,
            ),
        ],
    )
    connection.commit()


@pytest.mark.asyncio
async def test_not_applicable_all_never_reaches_client(env):
    """高斯写 'ALL' 表示“本组合用不到的维度”，出参只能是 null。"""
    seed_high_source(env.raw)
    overall = await service().get_report(params(), "G", "100")
    for row in overall.items:
        assert row.first_bbk_id is None
        assert row.org_id is None
        assert row.user_id is None
        assert row.skill_id is None
        assert row.first_bbk_name is None
        assert row.cn_name is None
        assert row.pst_lvl is None
    branch = await service().get_report(params(group_by="branch"), "G", "100")
    by_bbk = {row.first_bbk_id: row for row in branch.items}
    assert by_bbk["001"].first_bbk_name == "甲分行"
    assert by_bbk["001"].org_id is None
    assert by_bbk["001"].skill_id is None
    # 组合维度列自己也是 'ALL' 时（上游异常数据）同样不能当机构号返回
    assert None in by_bbk
    assert by_bbk[None].first_bbk_name is None
    manager = await service().get_report(params(group_by="manager"), "G", "100")
    assert manager.items[0].user_id == "alice"
    assert manager.items[0].sapid == "alice"
    assert manager.items[0].pst_lvl == "L2"
    assert manager.items[0].cn_name is None
    response = await request(
        query={"end_date": DATE, "group_by": "manager"},
        headers={"X-Source-Id": "G", "X-Bbk-Id": "100"},
    )
    assert response.status_code == 200
    assert "ALL" not in response.text


def test_selected_columns_exist_in_table_ddl():
    """服务查询的列必须都建在表里：SQLite 夹具发现不了列名写错的情况。"""

    def declared_columns(ddl: str) -> set[str]:
        return set(
            re.findall(
                r"^\s*`?([a-z0-9_]+)`?\s+"
                r"(?:BIGINT|DATE|DATETIME|VARCHAR|DECIMAL|CHAR)\b",
                ddl,
                re.M,
            )
        )

    snapshot_columns = declared_columns(
        schema.CREATE_TASK_TYPE_REPORT_SNAPSHOT_TABLE
    )
    assert set(SNAPSHOT_SOURCE_COLUMNS) <= snapshot_columns
    # 综合支行列不在 SNAPSHOT_SOURCE_COLUMNS 的零专映射里，但必须建在表中。
    assert {"frs_brn_org_id", "frs_brn_org_nm"} <= snapshot_columns
    assert {
        "auth_manager_cnt",
        "new_task_manager_cnt",
        "total_execute_job",
    } <= snapshot_columns


@pytest.mark.asyncio
async def test_dates_return_latest_snapshot_only(env):
    """日期接口只返回最近一个有数据的日期：一次主键前缀点查，不扫历史范围。"""
    env.raw.executemany(
        "INSERT INTO swe_rm_claw_list_ind_stat "
        "(dw_dat_dt, source_id, rpt_combo, job_type) "
        "VALUES (?, ?, 'overall', 'push_plan')",
        [
            ("2026-09-20", "S"),
            ("2026-09-20", "S"),
            ("2026-10-01", "S"),
            ("2026-09-21", "OTHER"),
        ],
    )
    queries = []
    env.raw.set_trace_callback(queries.append)
    dates = await service().get_dates("S")
    # 最近有数据的日期跨月取，不被 month 限制
    assert dates.latest_ready_prt_dt.isoformat() == "2026-10-01"
    assert [item.prt_dt.isoformat() for item in dates.items] == ["2026-10-01"]
    # 日期列表不再统计当天行数，精确行数用 /status 核对
    assert dates.items[0].row_total == 0
    assert dates.items[0].status == "ready"
    assert dates.items[0].loaded_at is None
    assert dates.items[0].stat_start_dt.isoformat() == "2026-10-01"
    assert dates.items[0].stat_end_dt.isoformat() == "2026-10-01"
    probe_sql = [sql for sql in queries if "ORDER BY dw_dat_dt DESC" in sql]
    assert probe_sql
    for sql in probe_sql:
        # 不能回到范围扫描 + 分组排序的慢路径
        assert "GROUP BY dw_dat_dt" not in sql
        assert "MIN(" not in sql and "MAX(" not in sql
        assert sql.rstrip().upper().endswith("LIMIT 1")
    # month 把扫描范围收窄到该月，取月内最近一天
    scoped = await service().get_dates("S", "2026-09")
    assert [item.prt_dt.isoformat() for item in scoped.items] == ["2026-09-20"]
    # 该月没有数据时返回空，不回退到其它月份
    absent = await service().get_dates("S", "2026-08")
    assert absent.items == [] and absent.latest_ready_prt_dt is None
    empty = await service().get_dates("ABSENT")
    assert empty.items == [] and empty.latest_ready_prt_dt is None


@pytest.mark.asyncio
async def test_permission_counts_read_auth_manager_cnt(env):
    """有权限客户经理人数直接读仓内落盘列，不再实时 JOIN 名单。"""
    env.raw.execute(
        "UPDATE swe_rm_claw_list_ind_stat SET auth_manager_cnt = 5 "
        "WHERE rpt_combo = 'overall' AND source_id = 'S'"
    )
    report = await service().get_report(params(), "S", "100")
    assert all(row.permission_manager_count == 5 for row in report.items)
    other = await service().get_report(params(), "OTHER", "100")
    assert other.items[0].permission_manager_count == 0


@pytest.mark.asyncio
async def test_options_read_snapshot_only(env):
    """分行/支行选项只读落盘快照表，名单表（jkh_user_inf）不参与。"""
    env.raw.execute(
        "INSERT INTO jkh_user_inf VALUES(?,?,?,?,?,?,?,?)",
        (
            "later",
            DATE,
            "004",
            "04",
            "新分行",
            "新支行",
            "later",
            "L1",
        ),
    )
    env.raw.execute("DELETE FROM swe_rm_claw_list_ind_stat")
    branches = await request(
        path=f"{BASE_URL}/options",
        query={"end_date": DATE, "kind": "branches"},
    )
    assert branches.status_code == 200
    assert branches.json() == {"sync_date": DATE, "items": []}
    orgs = await request(
        path=f"{BASE_URL}/options",
        query={"end_date": DATE, "kind": "orgs", "first_bbk_id": "004"},
    )
    assert orgs.status_code == 200
    assert orgs.json() == {"sync_date": DATE, "items": []}


@pytest.mark.asyncio
async def test_options_orgs_keep_branch_scope(env):
    """支行选项按分行过滤读快照表；越权分行仍返回 403。"""
    forbidden = await request(
        path=f"{BASE_URL}/options",
        query={"end_date": DATE, "kind": "orgs", "first_bbk_id": "004"},
        headers={"X-Source-Id": "S", "X-Bbk-Id": "001"},
    )
    assert forbidden.status_code == 403


@pytest.mark.asyncio
async def test_permission_counts_null_column_reads_zero(env):
    """auth_manager_cnt 为空时按改造前口径还原为 0。"""
    env.raw.execute(
        "UPDATE swe_rm_claw_list_ind_stat SET auth_manager_cnt = NULL "
        "WHERE rpt_combo = 'org'"
    )
    response = await request(
        query={
            "end_date": DATE,
            "group_by": "org",
            "task_type": "push_plan",
        }
    )
    assert response.status_code == 200
    assert [
        row["permission_manager_count"] for row in response.json()["items"]
    ] == [0, 0]


@pytest.mark.asyncio
async def test_permission_counts_null_for_manager_and_skill_rows(env):
    """有权限客户经理人数仅总体/分行/支行有值，经理/技能维度保持 null。"""
    report = await service().get_report(params(group_by="manager"), "S", "100")
    assert {
        row.permission_manager_count for row in report.items
    } == {None}
    overall = await service().get_report(params(), "S", "100")
    assert {row.permission_manager_count for row in overall.items} == {1}
    env.raw.execute(
        "UPDATE swe_rm_claw_list_ind_stat SET auth_manager_cnt = NULL "
        "WHERE rpt_combo = 'overall'"
    )
    empty = await service().get_report(params(), "S", "100")
    assert {row.permission_manager_count for row in empty.items} == {0}


@pytest.mark.asyncio
@pytest.mark.parametrize("group", ["branch", "org", "manager"])
async def test_skill_details_include_zero_counts_before_paging_and_export(
    env, group
):
    env.raw.execute("DELETE FROM swe_rm_claw_list_ind_stat")
    dims = {"first_bbk_id": "001", "org_id": "01", "user_id": "alice"}
    rows = [
        snapshot_row(
            f"{group}_skill",
            {**dims, "skill_id": skill},
            "push_plan",
            skill_cnt=count,
        )
        for skill, count in (
            ("a_zero", 0),
            ("b_null", None),
            ("c", 1),
            ("d", 2),
        )
    ]
    rows.append(snapshot_row(group, dims, "push_plan", skill_cnt=0))
    env.raw.executemany(INSERT_SQL, rows)
    query = {
        "end_date": DATE,
        "group_by": group,
        "skill_detail": True,
        "task_type": "push_plan",
    }
    paged = {"page": 1, "page_size": 2} if group == "manager" else {}
    response = await request(query={**query, **paged})
    assert response.status_code == 200
    body = response.json()
    assert body["total"] == 4
    assert body["has_more"] is (group == "manager")
    assert [row["skill_id"] for row in body["items"]] == (
        ["a_zero", "b_null"]
        if group == "manager"
        else ["a_zero", "b_null", "c", "d"]
    )
    if paged:
        second = await request(query={**query, "page": 2, "page_size": 2})
        assert [row["skill_id"] for row in second.json()["items"]] == [
            "c",
            "d",
        ]
        assert second.json()["has_more"] is False
    export = await request(path=f"{BASE_URL}/export", query=query)
    assert export.status_code == 200
    sheet = load_workbook(BytesIO(export.content)).active
    assert sheet.max_row == 5
    summary = await request(query={**query, "skill_detail": False})
    assert summary.status_code == 200
    assert summary.json()["total"] == 1
    assert [row["skill_count"] for row in summary.json()["items"]] == [0]
    env.raw.execute("UPDATE swe_rm_claw_list_ind_stat SET skill_cnt = 0")
    kept = await request(query={**query, **paged})
    assert kept.status_code == 200
    assert kept.json()["total"] == 4
    assert kept.json()["items"] != []
    assert "no_matching_skills" not in kept.json()["warnings"]


@pytest.mark.asyncio
@pytest.mark.parametrize("group", ["branch", "org", "manager"])
async def test_skill_detail_filters_zero_success_execution(env, group):
    """技能明细只保留成功执行任务数不为 0 的技能行。"""
    env.raw.execute("DELETE FROM swe_rm_claw_list_ind_stat")
    dims = {"first_bbk_id": "001", "org_id": "01", "user_id": "alice"}
    env.raw.executemany(
        INSERT_SQL,
        [
            snapshot_row(
                f"{group}_skill",
                {**dims, "skill_id": skill},
                "push_plan",
                suc_execute_job=count,
            )
            for skill, count in (("zero", 0), ("one", 1), ("two", 2))
        ],
    )
    report = await service().get_report(
        params(group_by=group, skill_detail=True, task_type="push_plan"),
        "S",
        "100",
    )
    assert report.total == 2
    assert {row.skill_id for row in report.items} == {"one", "two"}
    assert all(row.suc_execute_job > 0 for row in report.items)


@pytest.mark.asyncio
async def test_skill_dimension_filters_zero_success_execution(env):
    """技能维度同样按成功执行任务数过滤。"""
    env.raw.execute("DELETE FROM swe_rm_claw_list_ind_stat")
    dims = {"first_bbk_id": "001", "org_id": "01", "user_id": "alice"}
    env.raw.executemany(
        INSERT_SQL,
        [
            snapshot_row(
                "manager_skill",
                {**dims, "skill_id": skill},
                "push_plan",
                suc_execute_job=count,
            )
            for skill, count in (("zero", 0), ("one", 1))
        ],
    )
    report = await service().get_report(
        params(group_by="skill", task_type="push_plan"), "S", "100"
    )
    assert report.total == 1
    assert report.items[0].skill_id == "one"


@pytest.mark.asyncio
@pytest.mark.parametrize("group", ["branch", "org", "manager"])
async def test_summary_keeps_zero_success_execution(env, group):
    """非技能明细的汇总视图不按成功执行任务数过滤。"""
    env.raw.execute("DELETE FROM swe_rm_claw_list_ind_stat")
    dims = {"first_bbk_id": "001", "org_id": "01", "user_id": "alice"}
    env.raw.executemany(
        INSERT_SQL,
        [
            snapshot_row(group, dims, "push_plan", suc_execute_job=count)
            for count in (0, 1)
        ],
    )
    report = await service().get_report(
        params(group_by=group, task_type="push_plan"), "S", "100"
    )
    assert report.total == 2
    assert {row.suc_execute_job for row in report.items} == {0, 1}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "group,detail",
    [
        ("branch", True),
        ("org", True),
        ("manager", True),
        ("manager", False),
    ],
)
async def test_unused_metrics_do_not_query(env, group, detail):
    queries = []
    env.raw.set_trace_callback(queries.append)
    report = await service().get_report(
        params(group_by=group, skill_detail=detail), "S", "100"
    )
    assert all(row.permission_manager_count is None for row in report.items)
    selects = [
        sql.split(" FROM ")[0]
        for sql in queries
        if "SELECT dw_dat_dt AS prt_dt," in sql and "rpt_combo" in sql
    ]
    assert selects
    if detail:
        assert all("skill_cnt" not in sql for sql in selects)
        assert all(row.skill_count is None for row in report.items)
    if group == "manager":
        assert all("active_manager_cnt" not in sql for sql in selects)


@pytest.mark.asyncio
@pytest.mark.parametrize("detail", [False, True])
@pytest.mark.parametrize("task_type", TASK_TYPES)
async def test_manager_task_counts_and_export(env, detail, task_type):
    env.raw.execute(
        "UPDATE swe_rm_claw_list_ind_stat SET active_job_cnt = 7, "
        "paused_job_cnt = 2 WHERE job_type <> 'ask_plan'"
    )
    query = dict(
        end_date=DATE,
        group_by="manager",
        skill_detail=detail,
        task_type=task_type,
    )
    response = await request(query=query)
    assert response.status_code == 200
    row = response.json()["items"][0]
    expected = [None, None] if task_type == "ask_plan" else [7, 2]
    assert [row["active_task_count"], row["paused_task_count"]] == expected
    assert row["permission_manager_count"] is None
    assert row["active_manager_count"] is None
    exported = await request(path=f"{BASE_URL}/export", query=query)
    assert exported.status_code == 200
    sheet = load_workbook(BytesIO(exported.content)).active
    headers = [cell.value for cell in sheet[1]]
    assert "有权限客户经理数" not in headers
    assert "活跃客户经理数" not in headers
    assert ("技能数" in headers) is not detail
    start = headers.index("任务类型") + (1 if detail else 2)
    assert headers[start : start + 2] == ["当前活跃任务数", "当前暂停任务数"]
    assert [sheet.cell(2, start + i + 1).value for i in range(2)] == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("group", ["branch", "org", "manager"])
async def test_summary_zero_skills_kept_before_total_and_export(
    env, group
):
    env.raw.execute("DELETE FROM swe_rm_claw_list_ind_stat")
    rows = [
        snapshot_row(
            group,
            dict(first_bbk_id=f"00{i}", org_id=f"0{i}", user_id=f"user{i}"),
            "push_plan",
            skill_cnt=n,
        )
        for i, n in enumerate([0, None, 1, 2])
    ]
    env.raw.executemany(INSERT_SQL, rows)
    query = dict(end_date=DATE, group_by=group, task_type="push_plan")
    paging = dict(page=1, page_size=2) if group == "manager" else {}
    response = await request(query={**query, **paging})
    assert response.status_code == 200
    body = response.json()
    assert body["total"] == 4
    assert body["has_more"] is (group == "manager")
    assert [row["skill_count"] for row in body["items"]] == (
        [0, 0] if paging else [0, 0, 1, 2]
    )
    exported = await request(path=f"{BASE_URL}/export", query=query)
    sheet = load_workbook(BytesIO(exported.content)).active
    headers = [cell.value for cell in sheet[1]]
    column = headers.index("技能数") + 1
    assert sheet.max_row == 5
    assert [sheet.cell(i, column).value for i in (2, 3, 4, 5)] == [0, 0, 1, 2]


@pytest.mark.asyncio
async def test_org_permission_count_is_scoped_to_branch_and_org(env):
    """auth_manager_cnt 按分行/支行行读值，不再跨维度实时 JOIN。"""
    env.raw.execute(
        "UPDATE swe_rm_claw_list_ind_stat SET auth_manager_cnt = 2 "
        "WHERE rpt_combo = 'branch' AND frs_bbk_org_id = '001'"
    )
    branch = await service().get_report(params(group_by="branch"), "S", "100")
    assert branch.items[0].permission_manager_count == 2
    org = await service().get_report(params(group_by="org"), "S", "100")
    assert {
        (row.first_bbk_id, row.org_id, row.permission_manager_count)
        for row in org.items
    } == {("001", "01", 1), ("002", "01", 1)}


@pytest.mark.asyncio
async def test_skill_dimension_uses_manager_skill_rows(env):
    """技能维度直接读 manager_skill，行按 客户经理 × 技能 展开。"""
    env.raw.execute(
        "UPDATE swe_rm_claw_list_ind_stat SET active_job_cnt = 7, "
        "paused_job_cnt = 2 WHERE rpt_combo = 'manager_skill'"
    )
    report = await service().get_report(
        params(group_by="skill", task_type="push_plan"), "S", "100"
    )
    assert report.rpt_combo == "manager_skill"
    assert report.group_by == "skill"
    assert report.skill_detail is False
    assert report.total == 2
    assert "skill_rows_not_additive" in report.warnings
    assert "snapshot_month_to_date" in report.warnings
    row = report.items[0]
    assert (row.first_bbk_id, row.org_id, row.user_id) == (
        "001",
        "01",
        "alice",
    )
    assert row.sapid == "alice"
    assert row.cn_name == "技能一"
    assert row.skill_id == "k1"
    assert row.skill_count is None
    assert row.permission_manager_count is None
    assert row.active_manager_count is None
    assert (row.active_task_count, row.paused_task_count) == (7, 2)


@pytest.mark.asyncio
async def test_skill_dimension_keeps_zero_skill_count_rows(env):
    env.raw.execute("DELETE FROM swe_rm_claw_list_ind_stat")
    dims = {"first_bbk_id": "001", "org_id": "01", "user_id": "alice"}
    env.raw.executemany(
        INSERT_SQL,
        [
            snapshot_row(
                "manager_skill",
                {**dims, "skill_id": skill},
                "push_plan",
                skill_cnt=count,
            )
            for skill, count in (("a", 0), ("b", None), ("c", 2))
        ],
    )
    report = await service().get_report(
        params(group_by="skill", task_type="push_plan"), "S", "100"
    )
    assert report.total == 3
    assert [row.skill_id for row in report.items] == ["a", "b", "c"]


@pytest.mark.asyncio
async def test_skill_name_filters_exact_skill_rows(env):
    env.raw.execute("DELETE FROM swe_rm_claw_list_ind_stat")
    dims = {"first_bbk_id": "001", "org_id": "01", "user_id": "alice"}
    env.raw.executemany(
        INSERT_SQL,
        [
            snapshot_row(
                "manager_skill",
                {**dims, "skill_id": skill},
                "push_plan",
                skill_cnt=1,
                cn_name=name,
            )
            for skill, name in (
                ("a", "客户经营方案生成"),
                ("b", "活动策划"),
                ("c", "客户经营方案生成"),
            )
        ],
    )
    report = await service().get_report(
        params(
            group_by="skill",
            task_type="push_plan",
            skill_name="客户经营方案生成",
        ),
        "S",
        "100",
    )
    assert report.total == 2
    assert {row.cn_name for row in report.items} == {"客户经营方案生成"}
    assert {row.skill_id for row in report.items} == {"a", "c"}
    # 技能名称只对技能维度生效，其它维度传该参数返回 422。
    other = await request(
        query={
            "end_date": DATE,
            "group_by": "manager",
            "skill_name": "客户经营方案生成",
        }
    )
    assert other.status_code == 422
    assert other.json()["detail"]["code"] == "report_validation_error"


@pytest.mark.asyncio
async def test_skill_dimension_filter_scope_and_paging(env):
    """技能维度允许分行/网点筛选，不允许客户经理筛选，分页须指定 task_type。"""
    scoped = await service().get_report(
        params(group_by="skill", first_bbk_id="001", org_id="01"), "S", "100"
    )
    assert {row.first_bbk_id for row in scoped.items} == {"001"}
    assert {row.org_id for row in scoped.items} == {"01"}
    with pytest.raises(cron_report.ReportError) as excinfo:
        await service().get_report(
            params(group_by="skill", user_id="alice"), "S", "100"
        )
    assert excinfo.value.code == "report_filter_not_supported"
    assert excinfo.value.status_code == 422
    first_page = await service().get_report(
        params(
            group_by="skill",
            task_type="push_plan",
            page=1,
            page_size=1,
        ),
        "S",
        "100",
    )
    assert first_page.total == 2 and first_page.has_more is True
    assert [row.user_id for row in first_page.items] == ["alice"]
    second_page = await service().get_report(
        params(
            group_by="skill",
            task_type="push_plan",
            page=2,
            page_size=1,
        ),
        "S",
        "100",
    )
    assert second_page.has_more is False
    assert [row.user_id for row in second_page.items] == ["bob"]


@pytest.mark.asyncio
async def test_skill_dimension_http_contract(env):
    response = await request(
        query={
            "end_date": DATE,
            "group_by": "skill",
            "task_type": "push_plan",
            "page": 1,
            "page_size": 20,
        }
    )
    assert response.status_code == 200
    body = response.json()
    assert body["group_by"] == "skill"
    assert body["rpt_combo"] == "manager_skill"
    assert body["skill_detail"] is False
    assert body["total"] == 2
    assert body["has_more"] is False
    assert body["items"][0]["cn_name"] == "技能一"
    without_task_type = await request(
        query={
            "end_date": DATE,
            "group_by": "skill",
            "page": 1,
            "page_size": 20,
        }
    )
    assert without_task_type.status_code == 422
    with_detail = await request(
        query={"end_date": DATE, "group_by": "skill", "skill_detail": True}
    )
    assert with_detail.status_code == 422


@pytest.mark.asyncio
async def test_skill_options_dedupe_sort_and_branch_scope(env):
    env.raw.execute("DELETE FROM swe_rm_claw_list_ind_stat")
    env.raw.executemany(
        INSERT_SQL,
        [
            snapshot_row(
                "manager_skill",
                {
                    "first_bbk_id": "001",
                    "org_id": "01",
                    "user_id": "alice",
                    "skill_id": "a",
                },
                "push_plan",
                skill_cnt=1,
                cn_name="alpha",
            ),
            snapshot_row(
                "manager_skill",
                {
                    "first_bbk_id": "001",
                    "org_id": "01",
                    "user_id": "bob",
                    "skill_id": "b",
                },
                "push_plan",
                skill_cnt=1,
                cn_name="alpha",
            ),
            snapshot_row(
                "manager_skill",
                {
                    "first_bbk_id": "001",
                    "org_id": "01",
                    "user_id": "alice",
                    "skill_id": "c",
                },
                "push_plan",
                skill_cnt=1,
                cn_name="",
            ),
            snapshot_row(
                "manager_skill",
                {
                    "first_bbk_id": "001",
                    "org_id": "01",
                    "user_id": "alice",
                    "skill_id": "d",
                },
                "push_plan",
                skill_cnt=1,
                cn_name=None,
            ),
            snapshot_row(
                "manager_skill",
                {
                    "first_bbk_id": "001",
                    "org_id": "01",
                    "user_id": "alice",
                    "skill_id": "e",
                },
                "push_plan",
                skill_cnt=0,
                cn_name="zero",
            ),
            snapshot_row(
                "manager_skill",
                {
                    "first_bbk_id": "002",
                    "org_id": "01",
                    "user_id": "bob",
                    "skill_id": "f",
                },
                "push_plan",
                skill_cnt=1,
                cn_name="beta",
            ),
            snapshot_row(
                "manager_skill",
                {
                    "first_bbk_id": "002",
                    "org_id": "01",
                    "user_id": "bob",
                    "skill_id": "g",
                },
                "push_plan",
                skill_cnt=1,
                cn_name="gamma",
            ),
        ],
    )
    all_skills = await service().get_options(options("skills"), "S", "100")
    assert all_skills.sync_date == DATE
    assert [item.value for item in all_skills.items] == [
        "alpha",
        "beta",
        "gamma",
    ]
    assert [item.value for item in all_skills.items] == [
        item.label for item in all_skills.items
    ]
    scoped = await service().get_options(options("skills", "001"), "S", "100")
    assert [item.value for item in scoped.items] == ["alpha"]


@pytest.mark.asyncio
async def test_skill_options_empty_without_snapshot(env):
    env.raw.execute("DELETE FROM swe_rm_claw_list_ind_stat")
    response = await request(
        path=f"{BASE_URL}/options",
        query={"end_date": DATE, "kind": "skills"},
    )
    assert response.status_code == 200
    assert response.json()["items"] == []


@pytest.mark.asyncio
async def test_skill_dimension_export_columns(env):
    response = await request(
        path=f"{BASE_URL}/export",
        query={
            "end_date": DATE,
            "group_by": "skill",
            "task_type": "push_plan",
        },
    )
    assert response.status_code == 200
    sheet = load_workbook(BytesIO(response.content)).active
    headers = [cell.value for cell in sheet[1]]
    assert headers[0] == "技能名称"
    assert headers[1:5] == ["分行号", "分行名称", "网点号", "网点名称"]
    assert "技能数" not in headers
    assert "有权限客户经理数" not in headers
    assert "活跃客户经理数" not in headers
    task_column = headers.index("任务类型")
    assert headers[task_column + 1 : task_column + 3] == [
        "当前活跃任务数",
        "当前暂停任务数",
    ]
    assert sheet.max_row == 3
    assert sheet["A2"].value == "技能一"
    with_detail = await request(
        path=f"{BASE_URL}/export",
        query={
            "end_date": DATE,
            "group_by": "skill",
            "skill_detail": True,
            "task_type": "push_plan",
        },
    )
    assert with_detail.status_code == 422


@pytest.mark.parametrize(
    "group_by,skill_detail,org_type,expected",
    [
        ("org", False, "zero_special", "org"),
        ("org", False, "frs", "org_frs"),
        ("org", True, "zero_special", "org_skill"),
        ("org", True, "frs", "org_frs_skill"),
        ("branch", False, "frs", "branch"),
        ("manager", True, "frs", "manager_skill"),
    ],
)
def test_combo_mapping_with_org_type(group_by, skill_detail, org_type, expected):
    """org_type 仅对 org 维度生效，其余维度维持原组合。"""
    assert combo_of(
        SnapshotReportParams(
            end_date=DATE,
            group_by=group_by,
            skill_detail=skill_detail,
            org_type=org_type,
        )
    ) == expected


def test_expected_combos_has_nine_combos():
    assert len(EXPECTED_COMBOS) == 9
    assert set(EXPECTED_COMBOS) == {
        "overall",
        "branch",
        "org",
        "org_frs",
        "manager",
        "branch_skill",
        "org_skill",
        "org_frs_skill",
        "manager_skill",
    }


@pytest.mark.asyncio
async def test_org_type_invalid_returns_422(env):
    cases = [
        (BASE_URL, {"end_date": DATE, "group_by": "org", "org_type": "bad"}),
        (
            f"{BASE_URL}/options",
            {"end_date": DATE, "kind": "orgs", "first_bbk_id": "001", "org_type": "bad"},
        ),
        (
            f"{BASE_URL}/export",
            {"end_date": DATE, "group_by": "org", "task_type": "push_plan", "org_type": "bad"},
        ),
    ]
    for path, query in cases:
        response = await request(path=path, query=query)
        assert response.status_code == 422
        assert response.json()["detail"]["code"] == "report_validation_error"


@pytest.mark.asyncio
async def test_org_frs_queries_frs_columns(env):
    env.raw.execute("DELETE FROM swe_rm_claw_list_ind_stat")
    env.raw.executemany(
        INSERT_SQL,
        [
            snapshot_row(
                "org_frs",
                {
                    "first_bbk_id": "001",
                    "frs_brn_org_id": "F01",
                    "frs_brn_org_nm": "综合一支行",
                },
                "push_plan",
                total_execute_job=11,
                new_task_manager_cnt=7,
            ),
            snapshot_row(
                "org_frs",
                {
                    "first_bbk_id": "001",
                    "frs_brn_org_id": "F02",
                    "frs_brn_org_nm": "综合二支行",
                },
                "ask_plan",
            ),
        ],
    )
    report = await service().get_report(
        params(group_by="org", org_type="frs"), "S", "100"
    )
    assert report.rpt_combo == "org_frs"
    assert {row.org_id for row in report.items} == {"F01", "F02"}
    assert {row.org_name for row in report.items} == {
        "综合一支行",
        "综合二支行",
    }
    by_id = {row.org_id: row for row in report.items}
    assert by_id["F01"].new_task_manager_count == 7
    assert by_id["F01"].total_execute_job == 11
    assert by_id["F02"].total_execute_job is None  # ask_plan 不产总推送任务数


@pytest.mark.asyncio
async def test_org_frs_skill_down_drill_routes_combo(env):
    env.raw.execute("DELETE FROM swe_rm_claw_list_ind_stat")
    env.raw.executemany(
        INSERT_SQL,
        [
            snapshot_row(
                "org_frs_skill",
                {
                    "first_bbk_id": "001",
                    "frs_brn_org_id": "F01",
                    "frs_brn_org_nm": "综合一",
                    "skill_id": "k1",
                },
                "push_plan",
                suc_execute_job=5,
                total_execute_job=8,
            ),
        ],
    )
    report = await service().get_report(
        params(
            group_by="org",
            org_type="frs",
            skill_detail=True,
            task_type="push_plan",
        ),
        "S",
        "100",
    )
    assert report.rpt_combo == "org_frs_skill"
    assert report.items[0].org_id == "F01"
    assert report.items[0].org_name == "综合一"
    assert report.items[0].skill_id == "k1"
    assert report.items[0].total_execute_job == 8
    assert report.items[0].new_task_manager_count is None


@pytest.mark.asyncio
async def test_options_frs_orgs_from_snapshot(env):
    env.raw.execute("DELETE FROM swe_rm_claw_list_ind_stat")
    env.raw.executemany(
        INSERT_SQL,
        [
            snapshot_row(
                "org_frs",
                {
                    "first_bbk_id": "001",
                    "frs_brn_org_id": "F01",
                    "frs_brn_org_nm": "综合一",
                },
                "push_plan",
            ),
            snapshot_row(
                "org_frs",
                {
                    "first_bbk_id": "001",
                    "frs_brn_org_id": "F02",
                    "frs_brn_org_nm": "综合二",
                },
                "push_plan",
            ),
            snapshot_row(
                "org_frs",
                {
                    "first_bbk_id": "002",
                    "frs_brn_org_id": "F03",
                    "frs_brn_org_nm": "综合三",
                },
                "push_plan",
            ),
        ],
    )
    orgs = await service().get_options(
        ReportOptionsParams(
            end_date=DATE_VALUE,
            kind="orgs",
            first_bbk_id="001",
            org_type="frs",
        ),
        "S",
        "100",
    )
    assert orgs.sync_date == DATE
    assert [item.value for item in orgs.items] == ["F01", "F02"]
    assert [item.label for item in orgs.items] == ["综合一", "综合二"]


@pytest.mark.asyncio
async def test_org_frs_name_resolution_and_ambiguous(env):
    env.raw.execute("DELETE FROM swe_rm_claw_list_ind_stat")
    env.raw.executemany(
        INSERT_SQL,
        [
            snapshot_row(
                "org_frs",
                {
                    "first_bbk_id": "001",
                    "frs_brn_org_id": "F01",
                    "frs_brn_org_nm": "同名综合",
                },
                "push_plan",
            ),
            snapshot_row(
                "org_frs",
                {
                    "first_bbk_id": "002",
                    "frs_brn_org_id": "F02",
                    "frs_brn_org_nm": "同名综合",
                },
                "push_plan",
            ),
        ],
    )
    with pytest.raises(cron_report.ReportError) as excinfo:
        await service().get_report(
            params(group_by="org", org_type="frs", org_name="同名综合"),
            "S",
            "100",
        )
    assert excinfo.value.code == "organization_name_ambiguous"
    resolved = await service().get_report(
        params(
            group_by="org",
            org_type="frs",
            first_bbk_id="001",
            org_name="同名综合",
        ),
        "S",
        "100",
    )
    assert resolved.resolved_filters.org_id == "F01"
    assert {row.org_id for row in resolved.items} == {"F01"}


@pytest.mark.asyncio
async def test_new_metrics_scope_and_task_type(env):
    branch = await service().get_report(
        params(group_by="branch", task_type="push_plan"), "S", "100"
    )
    plan = {row.first_bbk_id: row for row in branch.items}
    assert plan["001"].new_task_manager_count == 1
    assert plan["001"].total_execute_job == 3
    ask = await service().get_report(
        params(group_by="branch", task_type="ask_plan"), "S", "100"
    )
    assert all(row.total_execute_job is None for row in ask.items)
    manager = await service().get_report(
        params(group_by="manager", task_type="push_plan"), "S", "100"
    )
    assert all(row.new_task_manager_count is None for row in manager.items)
    assert all(row.total_execute_job == 3 for row in manager.items)
    overall = await service().get_report(params(), "S", "100")
    assert all(row.new_task_manager_count is None for row in overall.items)
    assert all(row.total_execute_job is None for row in overall.items)


@pytest.mark.asyncio
async def test_export_includes_new_columns_and_trims_by_combo(env):
    response = await request(
        path=f"{BASE_URL}/export",
        query={
            "end_date": DATE,
            "group_by": "branch",
            "task_type": "push_plan",
        },
    )
    assert response.status_code == 200
    headers = [cell.value for cell in load_workbook(BytesIO(response.content)).active[1]]
    assert "有推送任务客户经理人数" in headers
    assert "总推送任务数" in headers
    assert headers.index("有推送任务客户经理人数") == headers.index("有权限客户经理数") + 1
    assert headers.index("总推送任务数") == headers.index("成功任务数") - 1
    other = await request(
        path=f"{BASE_URL}/export",
        query={
            "end_date": DATE,
            "group_by": "branch",
            "task_type": "push_other",
        },
    )
    other_headers = [
        cell.value for cell in load_workbook(BytesIO(other.content)).active[1]
    ]
    assert "总推送任务数" not in other_headers
    manager = await request(
        path=f"{BASE_URL}/export",
        query={
            "end_date": DATE,
            "group_by": "manager",
            "task_type": "push_plan",
        },
    )
    manager_headers = [
        cell.value for cell in load_workbook(BytesIO(manager.content)).active[1]
    ]
    assert "有推送任务客户经理人数" not in manager_headers
    assert "总推送任务数" in manager_headers


@pytest.mark.asyncio
async def test_export_org_frs_uses_frs_headers(env):
    env.raw.execute("DELETE FROM swe_rm_claw_list_ind_stat")
    env.raw.executemany(
        INSERT_SQL,
        [
            snapshot_row(
                "org_frs",
                {
                    "first_bbk_id": "001",
                    "frs_brn_org_id": "F01",
                    "frs_brn_org_nm": "综合一支行",
                },
                "push_plan",
            ),
        ],
    )
    response = await request(
        path=f"{BASE_URL}/export",
        query={
            "end_date": DATE,
            "group_by": "org",
            "org_type": "frs",
            "task_type": "push_plan",
        },
    )
    assert response.status_code == 200
    sheet = load_workbook(BytesIO(response.content)).active
    headers = [cell.value for cell in sheet[1]]
    assert "综合支行号" in headers
    assert "综合支行名称" in headers
    assert "网点号" not in headers
    assert "网点名称" not in headers
    assert sheet["C1"].value == "综合支行号"
    assert sheet["D1"].value == "综合支行名称"


@pytest.mark.asyncio
async def test_batch_aggregate_does_not_read_wide_stat_columns(env):
    """batch/日期汇总只做覆盖索引的 COUNT(*)，起止日由 dw_dat_dt 推导。

    stat_start_dt/stat_end_dt 不在任何索引里，对它做 MIN/MAX 会让聚合逐行回表
    读宽行（本表 100+ 指标列），单日快照几十万行时就是这条慢 SQL 的主因。
    """
    env.raw.execute(
        "UPDATE swe_rm_claw_list_ind_stat SET stat_start_dt = '1999-01-01', "
        "stat_end_dt = '1999-12-31'"
    )
    queries = []
    env.raw.set_trace_callback(queries.append)
    report = await service().get_report(params(), "S", "100")
    batch_queries = [sql for sql in queries if "AS row_total" in sql]
    assert batch_queries
    for sql in batch_queries:
        assert "COUNT(*)" in sql
        assert "stat_start_dt" not in sql.split(" FROM ")[0]
        assert "stat_end_dt" not in sql.split(" FROM ")[0]
    # 出参起止日仍正确，且不取自被写坏的两列
    assert report.batch.row_total == env.row_count
    assert report.batch.stat_start_dt.isoformat() == "2026-09-01"
    assert report.batch.stat_end_dt.isoformat() == DATE


@pytest.mark.asyncio
async def test_legacy_schema_report_keeps_working(legacy_env):
    """表还没加新列时：报表照常出数，新指标为 null，权限人数回退实时口径。"""
    advanced = await snapshot_module.advanced_columns_available(
        legacy_env.connection
    )
    assert advanced is False
    report = await service().get_report(
        params(group_by="org", task_type="push_plan"), "S", "100"
    )
    assert report.rpt_combo == "org"
    assert report.total == 2
    for row in report.items:
        # 新列不存在 → 两个新增指标不下发
        assert row.new_task_manager_count is None
        assert row.total_execute_job is None
        # 有权限客户经理人数回退到 swe_cron_jobs + jkh_user_inf 的实时口径
        assert row.permission_manager_count == 1
        assert row.org_id == "01"
        assert row.suc_execute_job == 3
    overall = await service().get_report(params(), "S", "100")
    # overall 没有分维度，回退口径等同于整来源去重人数（alice + bob）
    assert {row.permission_manager_count for row in overall.items} == {2}
    manager = await service().get_report(
        params(group_by="manager"), "S", "100"
    )
    assert all(row.permission_manager_count is None for row in manager.items)


@pytest.mark.asyncio
async def test_legacy_schema_org_type_falls_back_to_zero_special(legacy_env):
    """表没升级时 org_type=frs 不允许打到 org_frs，按零专口径出数。"""
    report = await service().get_report(
        params(group_by="org", org_type="frs", task_type="push_plan"),
        "S",
        "100",
    )
    assert report.rpt_combo == "org"
    assert {row.org_id for row in report.items} == {"01"}
    # 诊断也保持零专，不会去读 frs_brn_org_nm
    drill = await service().get_report(
        params(
            group_by="org",
            org_type="frs",
            skill_detail=True,
            task_type="push_plan",
        ),
        "S",
        "100",
    )
    assert drill.rpt_combo == "org_skill"


@pytest.mark.asyncio
async def test_legacy_schema_options_ignore_org_type(legacy_env):
    orgs = await service().get_options(
        ReportOptionsParams(
            end_date=DATE_VALUE,
            kind="orgs",
            first_bbk_id="001",
            org_type="frs",
        ),
        "S",
        "100",
    )
    assert [item.value for item in orgs.items] == ["01"]


@pytest.mark.asyncio
async def test_legacy_schema_status_expects_seven_combos(legacy_env):
    assert len(LEGACY_EXPECTED_COMBOS) == 7
    status = await service().get_status(params(), "S", "100")
    # 不会因为缺 org_frs 系列组合而误报
    assert status.missing_combos == ["org_skill"]
    assert all(
        item.rpt_combo not in ("org_frs", "org_frs_skill")
        for item in status.combo_counts
    )


@pytest.mark.asyncio
async def test_legacy_schema_export_drops_new_columns(legacy_env):
    response = await request(
        path=f"{BASE_URL}/export",
        query={
            "end_date": DATE,
            "group_by": "org",
            "org_type": "frs",
            "task_type": "push_plan",
        },
    )
    assert response.status_code == 200
    sheet = load_workbook(BytesIO(response.content)).active
    headers = [cell.value for cell in sheet[1]]
    assert "有推送任务客户经理人数" not in headers
    assert "总推送任务数" not in headers
    # frs 下线 → 表头仍是网点号/网点名称
    assert "网点号" in headers and "综合支行号" not in headers
    # 老的权限人数列仍在，且有值（实时回退口径）
    assert "有权限客户经理数" in headers
    column = headers.index("有权限客户经理数") + 1
    assert sheet.cell(2, column).value == 1


@pytest.mark.asyncio
async def test_schema_probe_picks_up_ddl_upgrade(legacy_env):
    """探测结果带 TTL：DDL 上线后不需要重启就会切回新列。"""
    db = legacy_env.connection
    assert await snapshot_module.advanced_columns_available(db) is False
    for column, ddl in (
        ("auth_manager_cnt", "BIGINT DEFAULT NULL"),
        ("new_task_manager_cnt", "BIGINT DEFAULT NULL"),
        ("total_execute_job", "BIGINT NOT NULL DEFAULT 0"),
        ("frs_brn_org_id", "TEXT DEFAULT ''"),
        ("frs_brn_org_nm", "TEXT DEFAULT ''"),
    ):
        legacy_env.raw.execute(
            f"ALTER TABLE swe_rm_claw_list_ind_stat ADD COLUMN {column} {ddl}"
        )
    legacy_env.raw.commit()
    # 缓存未过期时仍读旧结论
    assert await snapshot_module.advanced_columns_available(db) is False
    snapshot_module._schema_probe["at"] = 0.0  # 模拟 TTL 过期
    assert await snapshot_module.advanced_columns_available(db) is True


@pytest.mark.asyncio
async def test_legacy_schema_env_switch_forces_fallback(env, monkeypatch):
    """MONITOR_TASK_TYPE_REPORT_LEGACY_SCHEMA=true 时即使列都在也按老口径出数。"""
    monkeypatch.setattr(
        snapshot_module, "TASK_TYPE_REPORT_LEGACY_SCHEMA", True
    )
    monkeypatch.setattr(
        snapshot_module, "_schema_probe", {"at": 0.0, "advanced": False}
    )
    assert (
        await snapshot_module.advanced_columns_available(env.connection) is False
    )
    report = await service().get_report(
        params(group_by="org", org_type="frs", task_type="push_plan"),
        "S",
        "100",
    )
    assert report.rpt_combo == "org"
    assert all(row.new_task_manager_count is None for row in report.items)
    assert all(row.total_execute_job is None for row in report.items)


@pytest.mark.asyncio
async def test_legacy_schema_all_endpoints_stay_available(legacy_env):
    """表未升级时五个接口都还能用，SQL 里不出现新增列。"""
    queries: list[str] = []
    legacy_env.raw.set_trace_callback(queries.append)
    report = await request(
        query={
            "end_date": DATE,
            "group_by": "org",
            "org_type": "frs",
            "task_type": "push_plan",
        }
    )
    assert report.status_code == 200, report.text
    body = report.json()
    assert body["rpt_combo"] == "org"
    assert all(
        row["new_task_manager_count"] is None
        and row["total_execute_job"] is None
        for row in body["items"]
    )
    for column in ADVANCED_COLUMNS:
        assert all(column not in sql for sql in queries), column
    listed = await request(path=f"{BASE_URL}/dates")
    assert listed.status_code == 200
    assert listed.json()["latest_ready_prt_dt"] == DATE
    options_response = await request(
        path=f"{BASE_URL}/options",
        query={
            "end_date": DATE,
            "kind": "orgs",
            "first_bbk_id": "001",
            "org_type": "frs",
        },
    )
    assert options_response.status_code == 200
    assert [item["value"] for item in options_response.json()["items"]] == ["01"]
    status = await request(path=f"{BASE_URL}/status", query={"end_date": DATE})
    assert status.status_code == 200
    assert "org_frs" not in status.json()["missing_combos"]
