# -*- coding: utf-8 -*-
"""CostHub —— 多数据源费用归集与分析平台。

项目采用四层架构，每层职责单一、依赖单向：

    第一层 数据源连接器  costhub.connectors
        Alibaba Bailian · DeepSeek · OpenAI · AWS · Stripe · SaaS
        职责：跟外部系统打交道，把厂商原始响应翻译成 ``RawRecord``。

    第二层 数据标准化    costhub.normalization
        统一币种、时间、金额、供应商、费用类型、交易编号
        职责：把各家口径的 ``RawRecord`` 变成统一的 ``Expense``。

    第三层 费用管理中心  costhub.hub
        去重、核对、异常检测、账单归档、费用分类
        职责：落库、保证幂等、给出统一汇总口径。

    第四层 业务出口      costhub.integrations
        个人记账系统 · 企业财务系统 · Excel · API · 数据分析
        职责：把统一后的费用投递到真正的业务系统。

依赖方向是单向的：``core`` <- ``connectors`` / ``normalization`` / ``hub`` / ``integrations``。
业务出口只认 ``Expense``，既不落库，也不依赖连接器与标准化层。

其它模块：
    config      —— 应用配置（config.json + COSTHUB_* 环境变量）
    accounts    —— 多供应商账号与凭证解析
    cli         —— 命令行入口（python -m costhub）
    api         —— HTTP API（FastAPI）+ 看板
"""

__version__ = "1.0.0"

__all__ = ["__version__"]
