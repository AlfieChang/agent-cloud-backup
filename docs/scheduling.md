# Windows 自动备份

在当前用户的 Windows PowerShell 5.1 中进入仓库根目录。先按 README 配好备份，手动跑通一次，再注册定时任务。计划任务使用与 `python.exe` 同目录的 `pythonw.exe` 在后台启动，要求 Python 3.11 或更高版本。

## 预览

把配置文件放在仓库外的私人目录。按实际位置修改第一行。

```powershell
$cfg = Join-Path $HOME 'backup-private\config.json'
$preview = .\schedule.ps1 -Config $cfg | ConvertFrom-Json
$preview.ConfigExists
$preview.EntryExists
$preview.Tasks | Format-Table Name, Calendar, IntervalMinutes, AtLogon
$preview.Tasks.Count
```

预览只检查路径、Python 版本并输出 JSON，不读取任务计划程序，不创建任务，不联网。准备安装时两项存在性检查应均为 `True`，任务数应为 7。预览包含当前用户名和本机绝对路径，请勿直接贴到公开工单。

如果默认 Python 来自应用商店别名或未指向预期环境，预览和安装时都可以加 `-Python (Resolve-Path '.\.venv\Scripts\python.exe').Path`。代码、解释器和配置文件路径需保持稳定，路径中勿使用百分号。请只在可信用户可写的目录运行。

## 安装与检查

从旧版升级时，先等待任务结束，再用相同入口、配置路径和实例名执行 Remove，然后重新安装。新版会识别原有的单个 tick，改为每端独立触发。不要同时保留两套计划。

```powershell
.\schedule.ps1 -Mode Install -Config $cfg
Get-ScheduledTask -TaskPath '\' -TaskName 'AgentCloudBackup-default-*' |
    Get-ScheduledTaskInfo | Format-Table TaskName, LastRunTime, LastTaskResult, NextRunTime
```

在 Windows 任务计划程序库根目录也能查看任务。仅使用当前用户的交互式登录会话，不保存 Windows 密码，不提权，不主动唤醒电脑。电脑关机或用户注销时不能创建本地快照。登录后会检查漏备。使用电池时也允许运行。

| 任务后缀 | 本地时间或周期 | 作用 | 单次时限 |
|---|---|---|---|
| tick-ssh、tick-baidu | 02:30、登录时、每 15 分钟 | 由程序判断是否应生成快照及补跑 | 24 小时 |
| sync-ssh、sync-baidu | 每 5 分钟 | 直传定期复核最新快照，镜像处理队列 | 36 小时 |
| health | 每 15 分钟 | 检查备份健康状态 | 1 小时 |
| audit-ssh | 周日 04:10 | 核对服务器备份 | 12 小时 |
| audit-baidu | 周日 04:40 | 核对网盘备份 | 12 小时 |

周期检查从安装后的第一个间隔开始。每个任务已配置错过时间后补启动和忽略重复实例。同一任务正在运行时不会再启动第二份，不同任务可以并行。单端模式也会注册全部七项，未配置的目标由程序跳过。任务返回成功不一定表示产生了新快照，请同时检查实际快照时间和上传记录。

计划任务无法读取当前终端临时设置的环境变量。请在计划任务使用的账户中准备好应用要求的无人值守凭据、程序路径与 SSH 配置，并在重新登录后验证一次。不要把密码、令牌或密钥粘贴到启动参数中。

## 移除和迁移

```powershell
.\schedule.ps1 -Mode Remove -Config $cfg
```

移除只针对匹配当前用户、脚本目录、配置路径、实例名和启动参数的注册项。脚本遇到同名冲突会中止。移除前等待活动任务结束，不会删除备份、配置或上传记录。变更安装目录、配置路径或 Python 环境前，先用原路径移除，再从新路径预览和安装。

可用 `-Instance lab` 指定另一组任务名，安装和移除使用相同实例名。各实例务必使用独立的配置、状态和远端仓库。
