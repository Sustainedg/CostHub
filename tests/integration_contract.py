# -*- coding: utf-8 -*-
"""业务出口（L4）契约测试套件（可被任意出口测试类复用）。

对标 ``tests/connector_contract.py``：子类只需提供 ``make_integration()``，
即可自动获得一整套「业务出口必须满足」的通用断言：

  1. 空 ``expenses`` 输入不报错，且返回含 ``ok`` / ``count`` 的报告；
  2. 仅统计 / 投递指定粒度，不把 DAY 与 MONTH 混在一起求和；
  3. 重复投递同一批 ``Expense`` 具备幂等性
     （快照型产物一致、追加型不重复入账）；
  4. 缺少必填项抛 :class:`IntegrationError`，且错误信息不含未脱敏密钥。

``EXPENSE`` 输出物差异很大，无法用一套逻辑读所有产物，因此第 2、3 条通过
两个**可选钩子**校验：

  * ``artifact_signature(integration)`` —— 投递后产物的稳定指纹（用于幂等）；
  * ``produced_granularity_amounts(integration)`` —— 产物里按粒度汇总的金额。

子类实现这两个钩子即可启用对应断言；未实现时该断言自动 ``skipTest``。
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from costhub.core.errors import IntegrationError
from costhub.core.models import Expense

CONTRACT_SECRET = "contract-secret-sentinel"

#: 契约样例：同一周期 DAY 明细 30 + 70（合计 100），另有 MONTH 明细 100。
DEFAULT_SAMPLE = (
    dict(transaction_id="day-a", granularity="DAY", period="2026-12-01",
         occurred_at="2026-12-01", amount=30.0),
    dict(transaction_id="day-b", granularity="DAY", period="2026-12-01",
         occurred_at="2026-12-01", amount=70.0),
    dict(transaction_id="mon-a", granularity="MONTH", period="2026-12-01",
         occurred_at="2026-12-01T00:00:00+00:00", amount=100.0),
)


def make_expense(**overrides: Any) -> Expense:
    """构造一条用于契约测试的 :class:`Expense`（默认 DAY 明细）。"""
    base: Dict[str, Any] = dict(
        transaction_id="txn-1",
        source="saas",
        vendor="saas",
        account="contract",
        occurred_at="2026-12-01",
        period="2026-12-01",
        granularity="DAY",
        record_type="detail",
        amount=10.0,
        currency="CNY",
        amount_base=10.0,
        base_currency="CNY",
        exchange_rate=1.0,
        category="other",
        fee_type="usage",
    )
    base.update(overrides)
    return Expense(**base)


class IntegrationContractMixin:
    """业务出口通用契约断言（与 unittest.TestCase 混用）。"""

    # ---- 子类必须实现 ----
    def make_integration(self) -> Any:  # pragma: no cover - 由子类提供
        """返回一个配置好临时路径 / 依赖的出口实例。"""
        raise NotImplementedError

    # ---- 可覆盖的夹具 ----
    def sample_expenses(self) -> List[Expense]:
        """契约样例费用（默认 DAY 明细 30+70 与 MONTH 明细 100）。"""
        return [make_expense(**spec) for spec in DEFAULT_SAMPLE]

    def contract_context(self) -> Dict[str, Any]:
        """投递时传给 ``deliver()`` 的上下文。"""
        return {"generated_at": "2026-12-01T00:00:00Z", "base_currency": "CNY"}

    def contract_secrets(self) -> List[str]:
        """本契约用例必须不能出现在错误信息里的敏感值。"""
        return [CONTRACT_SECRET]

    def contract_deliver(self, integration: Any, expenses: List[Expense]) -> Dict[str, Any]:
        """执行一次投递；需要模拟网络的子类可覆盖。"""
        return integration.deliver(expenses, context=self.contract_context())

    # ---- 可选钩子（子类实现即启用对应断言）----
    def artifact_signature(self, integration: Any) -> Any:
        """投递后产物的稳定指纹；返回 None 表示不校验幂等。"""
        return None

    def produced_granularity_amounts(self, integration: Any) -> Optional[Dict[str, float]]:
        """产物里按粒度汇总的金额 ``{granularity: amount_base}``；
        None 表示跳过。"""
        return None

    # ---- 断言 ----
    def test_contract_empty_batch_returns_ok_report(self):
        integration = self.make_integration()
        report = self.contract_deliver(integration, [])
        self.assertIsInstance(report, dict)
        self.assertIn("ok", report)
        self.assertIn("count", report)
        self.assertTrue(report.get("ok"), "空批次也应返回 ok=True")

    def test_contract_repeat_delivery_is_idempotent(self):
        integration = self.make_integration()
        self.contract_deliver(integration, self.sample_expenses())
        first = self.artifact_signature(integration)
        if first is None:
            self.skipTest("该出口未提供 artifact_signature 钩子")
        self.contract_deliver(integration, self.sample_expenses())
        second = self.artifact_signature(integration)
        self.assertEqual(
            first, second, "重复投递同一批数据，产物必须保持一致（幂等）"
        )

    def test_contract_granularity_not_mixed(self):
        integration = self.make_integration()
        self.contract_deliver(integration, self.sample_expenses())
        produced = self.produced_granularity_amounts(integration)
        if produced is None:
            self.skipTest("该出口未提供 produced_granularity_amounts 钩子")
        expected: Dict[str, float] = {}
        for expense in self.sample_expenses():
            if expense.record_type != "detail":
                continue
            key = (expense.granularity or "DAY").upper()
            expected[key] = expected.get(key, 0.0) + float(expense.amount_base or 0.0)
        for granularity, amount in expected.items():
            self.assertAlmostEqual(
                float(produced.get(granularity, 0.0)), amount, places=4,
                msg=f"粒度 {granularity} 的合计被串入其它粒度或漏算",
            )

    def test_contract_missing_required_options_is_safe(self):
        cls = type(self.make_integration())
        required = list(getattr(cls, "required_options", []) or [])
        if not required:
            self.skipTest("该出口没有必需配置项")
        # options 里塞一个含哨兵密钥的字段，验证报错信息不回显密钥。
        integration = cls(options={"token": CONTRACT_SECRET})
        with self.assertRaises(IntegrationError) as ctx:
            integration.deliver(self.sample_expenses(), context=self.contract_context())
        message = str(ctx.exception)
        for secret in self.contract_secrets():
            self.assertNotIn(secret, message, "错误信息泄露了未脱敏密钥")
        for key in required:
            self.assertIn(key, message)


__all__ = ["IntegrationContractMixin", "CONTRACT_SECRET", "make_expense", "DEFAULT_SAMPLE"]
