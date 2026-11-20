"""SQL Guard 加固回归：未知库跨库、字面量 tenant 绕过、正常字面量误杀。"""
from __future__ import annotations

import unittest

from sqlguard import (
    MYSQL_FACT_TABLES,
    SQLGuardError,
    rewrite_or,
    validate_readonly_sql,
)

FORBIDDEN = frozenset({"rongyao", "rongyao_dm", "nwdy_dm", "information_schema"})


def guard(sql: str, *, require_tenant: bool = True, database: str = "nwdy") -> str:
    return validate_readonly_sql(
        sql,
        database=database,
        tenant_id=1026,
        fact_tables=MYSQL_FACT_TABLES,
        require_tenant=require_tenant,
        forbidden_databases=FORBIDDEN,
    )


class CrossDatabaseTest(unittest.TestCase):
    def test_rejects_unknown_database_in_join(self) -> None:
        with self.assertRaises(SQLGuardError):
            guard(
                "SELECT a.id FROM nwdy.eo_devices a "
                "JOIN secret_other.orders b ON b.id = a.id "
                "WHERE a.tenant_id = 1026 LIMIT 10"
            )

    def test_rejects_unknown_database_in_comma_list(self) -> None:
        with self.assertRaises(SQLGuardError):
            guard(
                "SELECT a.id FROM nwdy.eo_devices a, secret_other.orders b "
                "WHERE a.tenant_id = 1026 LIMIT 10"
            )

    def test_rejects_unknown_database_in_subquery(self) -> None:
        with self.assertRaises(SQLGuardError):
            guard(
                "SELECT id FROM nwdy.eo_devices WHERE id IN "
                "(SELECT id FROM secret_other.orders) AND tenant_id = 1026 LIMIT 10"
            )

    def test_allows_same_database_join(self) -> None:
        sql = guard(
            "SELECT a.id FROM nwdy.eo_devices a "
            "JOIN nwdy.eo_energy_meters m ON m.device_id = a.id "
            "WHERE a.tenant_id = 1026 LIMIT 10"
        )
        self.assertIn("nwdy.eo_devices", sql)

    def test_allows_alias_qualified_columns(self) -> None:
        sql = guard(
            "SELECT a.id, a.device_name FROM nwdy.eo_devices a "
            "WHERE a.tenant_id = 1026 AND a.deleted = 0 LIMIT 10"
        )
        self.assertIn("deleted = 0", sql)


class TenantFilterTest(unittest.TestCase):
    def test_rejects_tenant_only_inside_string_literal(self) -> None:
        with self.assertRaises(SQLGuardError):
            guard(
                "SELECT COUNT(*) FROM nwdy.eo_devices "
                "WHERE CONCAT('tenant_id = 1026') = '' LIMIT 1"
            )

    def test_rejects_other_tenant_value(self) -> None:
        with self.assertRaises(SQLGuardError):
            guard("SELECT id FROM nwdy.eo_devices WHERE tenant_id = 1033 LIMIT 10")

    def test_allows_real_tenant_filter(self) -> None:
        sql = guard("SELECT id FROM nwdy.eo_devices WHERE tenant_id = 1026 LIMIT 10")
        self.assertIn("tenant_id = 1026", sql)


class WithClauseTest(unittest.TestCase):
    """Archery 不认 CTE，守卫要提前拒绝并给出改写建议。"""

    def test_with_is_rejected_with_hint(self) -> None:
        with self.assertRaises(SQLGuardError) as caught:
            validate_readonly_sql(
                "WITH t AS (SELECT meter_id FROM nwdy_dm.dm_eo_e_meter_di "
                "WHERE tenant_id = 1026 AND data_time >= '2026-11-18') "
                "SELECT * FROM t",
                database="nwdy_dm",
                tenant_id=1026,
                fact_tables={"dm_eo_e_meter_di"},
                require_tenant=True,
            )
        message = str(caught.exception)
        self.assertIn("WITH", message)
        self.assertIn("子查询", message)


class RewriteOrTest(unittest.TestCase):
    """模型爱写的 OR 形态要能自动改写成 IN/RLIKE，改不了的要给出可操作提示。"""

    def test_like_group_becomes_rlike(self) -> None:
        sql = (
            "SELECT id FROM nwdy.eo_devices WHERE tenant_id = 1026 "
            "AND (name LIKE '%35%' OR name LIKE '%36%') LIMIT 10"
        )
        rewritten = rewrite_or(sql)
        self.assertNotIn(" OR ", rewritten.upper())
        self.assertIn("RLIKE '35|36'", rewritten)
        self.assertIn("tenant_id = 1026", rewritten)

    def test_equality_group_becomes_in(self) -> None:
        sql = "SELECT id FROM nwdy.eo_devices WHERE (level = 'A' OR level = 'B') LIMIT 10"
        self.assertIn("level IN ('A', 'B')", rewrite_or(sql))

    def test_rlike_group_merged(self) -> None:
        sql = "SELECT id FROM nwdy.eo_devices WHERE (name RLIKE '35' OR name RLIKE '36') LIMIT 10"
        self.assertIn("name RLIKE '35|36'", rewrite_or(sql))

    def test_mixed_columns_left_alone_with_hint(self) -> None:
        sql = (
            "SELECT id FROM nwdy.eo_devices WHERE tenant_id = 1026 "
            "AND (name LIKE '%35%' OR space_name LIKE '%36%') LIMIT 10"
        )
        self.assertEqual(rewrite_or(sql), sql)
        with self.assertRaises(SQLGuardError) as caught:
            guard(sql)
        self.assertIn("RLIKE", str(caught.exception))
        self.assertIn("IN (", str(caught.exception))

    def test_literal_or_is_untouched(self) -> None:
        sql = "SELECT id FROM nwdy.eo_ticket WHERE remark = 'A OR B' LIMIT 5"
        self.assertEqual(rewrite_or(sql), sql)

    def test_rewritten_sql_passes_guard(self) -> None:
        sql = (
            "SELECT id FROM nwdy.eo_devices WHERE tenant_id = 1026 "
            "AND (name LIKE '%35%' OR name LIKE '%36%') LIMIT 10"
        )
        self.assertIn("RLIKE", guard(rewrite_or(sql)))


class LiteralSafetyTest(unittest.TestCase):
    def test_allows_danger_words_inside_string_literal(self) -> None:
        sql = guard(
            "SELECT id FROM nwdy.eo_ticket "
            "WHERE created_at > '2026-01-01' AND remark <> 'or # union delete' LIMIT 10",
            require_tenant=False,
        )
        self.assertIn("eo_ticket", sql)

    def test_still_rejects_or_operator(self) -> None:
        with self.assertRaises(SQLGuardError):
            guard(
                "SELECT id FROM nwdy.eo_devices "
                "WHERE tenant_id = 1026 OR 1 = 1 LIMIT 10"
            )

    def test_still_rejects_write_statements(self) -> None:
        with self.assertRaises(SQLGuardError):
            guard("DELETE FROM nwdy.eo_devices WHERE tenant_id = 1026")


if __name__ == "__main__":
    unittest.main()
