# 贡献说明

先读 [安全范围](SECURITY.md) 和 [协作流程](docs/agent-workflow.md)。使用 Python 3.11+、Git 和 Restic 0.18.1+。

1. 基于最新主分支建立小分支。用合成样例说明改动前的问题，保留无关的本地修改。
2. 运行以下检查，记录结果和环境限制。Windows 测试覆盖本机凭据保护，Linux 接收端测试需要 Linux。缺少 Restic 时集成测试会跳过。测试只用临时文件与模拟存储，不连接生产目标。

~~~sh
python -B -X utf8 -m unittest discover -s tests -v
python -B -X utf8 tools/test_check_repo.py -v
~~~

3. 按文件暂存后审查 git diff --cached，运行 git diff --cached --check 和 python -B -X utf8 tools/check_repo.py。增加公开文件时同步审查两个允许清单。不要绕过忽略规则。
4. 使用 PR 模板记录问题、改动、测试与回退方法。未经授权不对外上传或修改真实部署。

## 回退

Windows 可先按[调度说明](docs/scheduling.md)核对 Preview 与已存在的计划。回退前暂停对应调度，记录原参数，不影响其他任务。恢复程序后先核对 plan 与目标，再按 [恢复指南](RESTORE.md) 验证。网盘和 SSH 各自保有独立快照，在空目录还原并校验，不把恢复验证与清理仓库合并执行。
