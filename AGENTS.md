# Repository Guidelines

## 项目结构与模块组织

`app.py` 是 Flask 应用入口，负责路由、命令行参数和页面/API 组装。业务逻辑位于 `ledger_app/`：`parser.py` 解析微信账单，`db.py` 管理 SQLite 与导入，`analytics.py` 负责查询统计，`classifier.py` 和 `advice.py` 处理分类及外部模型建议。页面模板、浏览器脚本和样式分别放在 `templates/`、`static/`。测试集中于 `tests/`，配置位于 `config/`。账单、数据库、报告及构建产物均为私有数据，不得放入源码目录或提交到 Git。

## 构建、测试与开发命令

建议使用 Python 3.10 或更高版本，并在项目根目录执行：

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
python app.py --no-auto-import
python -m pytest -q
```

应用默认运行于 `http://127.0.0.1:8765`；Windows 也可双击 `start.bat`。调试其他数据库时使用 `python app.py --db "$env:TEMP\wx-ledger-test.db" --port 8766 --no-open`，避免污染默认账本和源码目录。

## 编码风格与命名约定

Python 使用 4 空格缩进、UTF-8、类型注解和 `from __future__ import annotations`。模块、函数和变量采用 `snake_case`，类采用 `PascalCase`，常量采用 `UPPER_SNAKE_CASE`。路由保持薄层，解析、存储和统计逻辑应进入对应的 `ledger_app` 模块。项目未配置自动格式化或 lint 工具；提交前应保持现有导入顺序、短函数和清晰的异常信息。JavaScript 与模板沿用现有文件的两层职责，不在模板中堆叠业务逻辑。

## 测试指南

测试框架为 pytest，文件命名为 `tests/test_*.py`，测试函数命名为 `test_<行为>`。新增解析、去重、迁移、筛选或 API 行为时必须增加回归测试；数据库测试使用 `tmp_path`，账单测试在运行时生成明确标记的固定合成数据，外部请求使用 `monkeypatch`，不得读取真实账单或访问真实模型服务。当前没有硬性覆盖率阈值，合并前至少确保 `python -m pytest -q` 全部通过。

## 提交与拉取请求

当前工作副本不含 Git 历史，无法提取既有约定。建议使用简短的祈使式提交标题，如 `fix: 修正重复导入统计`、`test: 覆盖退款筛选`。每个提交只处理一个主题。拉取请求需说明用户可见变化、测试结果及数据迁移影响；涉及页面变化时附截图，涉及接口时列出请求/响应示例，并关联相关问题。

## 安全与配置

微信账单、数据库、导入文件、报告和本地模型密钥均含敏感信息，禁止提交或粘贴到问题记录。API 密钥只放入环境变量或项目外的私有配置；服务只允许监听回环地址。提交前必须运行 `python scripts/privacy_gate.py --staged`，并确认门禁通过。
