# -*- coding: utf-8 -*-
"""第四层：业务出口包。

业务出口是整条链路的「最后一公里」：把第三层「费用管理中心」产出的统一
``Expense`` 投递到真正的业务系统。

内置业务出口：
    personal     个人记账系统（CSV 账本 + 纯文本流水账）
    enterprise   企业财务系统（总账 CSV + 凭证 JSON 台账 + webhook）
    excel        Excel 导出（xlsx，无 openpyxl 时降级为 csv）
    api          API 推送（JSON 报文，POST/PUT，支持分批）
    analytics    数据分析（JSON 报告 + Markdown 报告）
    custom_webhook  零代码自定义 Webhook / 财务 API
    custom_tabular  零代码自定义财务表格 / 凭证导出

导入本包即完成全部内置业务出口注册。注册表见
``costhub.integrations.base.INTEGRATIONS``。

分层规则：业务出口只认 ``Expense``，不写数据库，不依赖连接器 / 标准化层。
"""

from .base import (  # noqa: F401
    INTEGRATIONS,
    BaseIntegration,
    create_integration,
    get_integration_class,
    list_integrations,
    register,
)
from ..core.errors import IntegrationError  # noqa: F401

# 触发注册（顺序即 README 里的展示顺序）
from . import personal  # noqa: F401,E402
from . import enterprise  # noqa: F401,E402
from . import excel  # noqa: F401,E402
from . import api  # noqa: F401,E402
from . import analytics  # noqa: F401,E402
from . import custom_webhook  # noqa: F401,E402
from . import custom_tabular  # noqa: F401,E402


__all__ = [
    "BaseIntegration",
    "IntegrationError",
    "INTEGRATIONS",
    "create_integration",
    "get_integration_class",
    "list_integrations",
    "register",
    "personal",
    "enterprise",
    "excel",
    "api",
    "analytics",
    "custom_webhook",
    "custom_tabular",
]
