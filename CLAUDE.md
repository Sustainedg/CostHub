# CLAUDE.md

本仓库的所有 AI agent（含 Claude Code 会话）开始写代码前，必须遵守：

1. **先读 [CODING_STANDARDS.md](CODING_STANDARDS.md)**——它是本仓库的编码规范，
   其中第 1 节（铁律）与第 11 节（agent 行为约束）是硬性要求，违反 = 返工。
2. **改代码前先读 [ARCHITECTURE.md](ARCHITECTURE.md)** 相关章节，理解四层边界与数据流。
3. 任何 `.py` 改动后跑 `python -m pytest tests -q`（或 `python -m unittest discover -s tests -v`），红灯不算完成。
4. 密钥零接触：不读取、不打印、不提交 `accounts.json` / `config.json` 等真实配置的值。
5. 涉及口径（`detail`/`total` 与 `DAY`/`MONTH` 隔离）、`dedup_key`、`expenses` 表既有列、`.gitignore` 收缩时，先停下来确认，不得自作主张。
6. 口径/契约/配置/表结构变更必须同步 README.md + ARCHITECTURE.md，文档同步是任务完成条件的一部分。
