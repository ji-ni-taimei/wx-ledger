# 微信账单分析器

这是一个只在本机运行的微信支付账单分析工具。账单会导入本地 SQLite 数据库，页面支持按人员查看、跨月统计、组合筛选、分类修正、交互式图表、模型切换、AI 资金分配建议以及离线 HTML/CSV 导出。

## 快速开始

1. 安装 Python 3.10 或更高版本。
2. 在当前目录执行：

   ```powershell
   python -m pip install -r requirements.txt
   python app.py --no-auto-import
   ```

3. 浏览器会自动打开 `http://127.0.0.1:8765`。

也可以双击 `start.bat` 启动。脚本会优先使用 `.venv` 中的 Python；应用已运行时，重复双击只会打开现有页面，不会再启动一个服务进程。启动后的命令窗口需要保持打开，关闭窗口会停止服务。

默认不会扫描当前目录，首次使用请在页面中上传账单。命令行调用批处理时可继续传入应用参数，例如 `start.bat --input 账单.xlsx`；支持 `.xlsx`、`.csv` 和 `.tsv` 文件。

## 人员归属

导入微信账单时，程序会读取账单 A2 单元格中的微信昵称，并自动归入同名人员；批量导入时，每个文件都会独立识别归属。总览页的“分析人员”只控制当前查看、统计、AI 分析和导出的人员范围，不会改变新账单的导入归属。不同人员导入相同账单时会分别保留，不会互相去重。

自动识别结果会显示在“导入记录”页。每条记录同时列出账单中的微信昵称和当前归属；识别结果需要调整时，可在记录右侧“更正归属”，相关流水会同步移动。需要自定义归属时，可在总览页“分析人员”中选择“＋ 新建自定义人员”，再回到导入记录中更正归属。总览页人员选择框旁的编辑按钮用于修改显示名称，也可以删除没有关联流水或导入记录的非系统人员。

从旧版数据库首次升级时，程序会尽量使用历史账单中保存的微信昵称归档旧流水；没有昵称的旧流水归入“未指定”。如果旧账单仍归在“未指定”，再次按昵称导入时会先阻止重复记账，请先在“导入记录”中更正原记录归属。

## 数据位置

- 默认数据目录（Windows）：`%LOCALAPPDATA%\WxLedger\`
- SQLite 数据库：`%LOCALAPPDATA%\WxLedger\wechat_ledger.db`
- 网页上传的原始账单：`%LOCALAPPDATA%\WxLedger\imports\`
- 导出的离线报告：`%LOCALAPPDATA%\WxLedger\output\`
- 消费分类规则：`config/categories.json`
- 外部模型配置：`config/model_providers.json`

应用默认不会在源码目录创建账单、数据库或报告。可用 `WX_LEDGER_DATA_DIR` 指定其他数据目录，例如
`$env:WX_LEDGER_DATA_DIR = 'D:\WxLedgerData'`；备份时关闭程序后复制该目录即可。同一人员重复导入同一账单不会重复记账；同一交易状态变化时会更新原记录并重算对应月份。

## 外部模型切换

程序不会运行任何本地模型。外部模型可用于处理本地规则无法分类的流水，以及生成账期资金分配建议；未配置或调用失败时，本地账单、图表和导出仍可正常使用。

在独立的“设置”页面可以随时切换 `config/model_providers.json` 中的模型配置。API 密钥优先使用配置中的 `api_key_env` 环境变量；也可以把模型配置和密钥 JSON 都放在项目外，并通过 `WX_LEDGER_MODEL_CONFIG` 选择该私有配置。密钥不会写入 SQLite 或导出的报告，仓库只提供脱敏的 `config/model_secrets.example.json`。

本地密钥文件格式：

```json
{
  "keys": {
    "供应商配置ID": "你的密钥"
  }
}
```

自定义 OpenAI 兼容模型时，在 `profiles` 中增加：

```json
{
  "id": "my-provider",
  "name": "我的模型",
  "base_url": "https://example.com/v1",
  "model": "model-name",
  "api_key_env": "MY_PROVIDER_API_KEY",
  "timeout": 20
}
```

保存配置并刷新页面后即可切换。所有模型地址必须使用 HTTPS；未配置密钥或地址不安全时不会发起请求。分类请求只发送交易类型、交易对方和商品，不发送金额、时间、备注或交易单号。AI 资金分析只发送所选账期的月度总计和分类汇总，不发送交易对方、商品、支付方式、来源文件或任何单笔流水。

## 启动参数

```text
python app.py --input 账单.xlsx
python app.py --input 账单目录 --no-open
python app.py --db "$env:LOCALAPPDATA\WxLedger\another.db" --port 8766
python app.py --classify
```

- `--input`：导入指定账单或目录，可重复指定。
- `--classify`：导入时使用当前外部模型处理未分类记录。
- `--no-auto-import`：不扫描当前目录中的账单。
- `--no-open`：不自动打开浏览器。
- `--db`：使用另一个 SQLite 数据库。
- `--host`：仅允许回环地址（如 `127.0.0.1`、`::1` 或 `localhost`），不会监听公网地址。

## 测试

```powershell
python -m pytest -q
```

## 发布

旧便携版或本机生成的 `成果物/` 不可直接发布。提交源码前先暂存候选文件并执行：

```powershell
python scripts/privacy_gate.py --staged
```

推送 `v*` 标签后，GitHub Actions 会在干净的 Windows 环境中运行测试和源码门禁，使用
`WxLedger.spec` 重新构建便携版，再用 `scripts/release_gate.py` 分别扫描构建目录和最终 ZIP。
只有两道门禁都通过时才会创建 GitHub Release。

本机需要验证构建流程时，可运行 `powershell.exe -File scripts/build_release.ps1 -KeepBuild`；输出只允许位于系统临时目录。

## 许可证

本项目采用 [MIT License](LICENSE) 开源。
