# Agent Cloud Backup

把聊天记录、Skills 和项目产物加密备份到百度网盘、自己的 SSH 服务器，或同时备份到两端。可用于 Codex、WorkBuddy 和其他有本地文件的工具。无需把聊天内容交给第三方 AI 服务。

| 选择 | 从这里开始 | 示例策略 |
| --- | --- | --- |
| 只用网盘 | [baidu.json](examples/baidu.json) | 保留选定目录里的视频等大文件 |
| 只用服务器 | [ssh.json](examples/ssh.json) | 优先保留文本、代码和技能 |
| 两端都用 | [both.json](examples/both.json) | 每端独立快照、队列和重试，任一端可单独恢复其范围内的数据 |

**先用几个测试文件走完备份和[还原演练](RESTORE.md)，再接入真实资料。** 这是初版。自动化测试使用真实 restic、临时目录和模拟百度接口。请用自己的应用确认网盘权限、上传和下载。软件不会自动清理历史版本。

## 1 · 选目录

客户端安装 Python 3.11+ 和 [restic](https://github.com/restic/restic/releases)，确保都在 PATH 内。无需 pip 安装依赖。以下命令在源码根目录的 Windows PowerShell 中运行。

```powershell
python --version
restic version
$cfg = Join-Path $HOME 'backup-private\config.json'
New-Item -ItemType Directory -Force (Split-Path $cfg) | Out-Null
# 按需把 both 换成 ssh 或 baidu
if (!(Test-Path $cfg)) { Copy-Item .\examples\both.json $cfg }
notepad $cfg
```

- 每个目标的 `sources` 都要单独填写。示例仅选 Codex 会话和 Skills。按实际位置加入归档会话、生成图片、WorkBuddy 项目、技能和独立的视频目录。只会备份已落盘且选中的内容。使用绝对路径或 `~/`，Windows JSON 可用正斜杠。
- `full` 保留媒体，`core` 额外排除常见视频、音频、图像、压缩包和编译目录等。两者都排除常见密钥、缓存和 Git 历史。详见 [DEFAULT_EXCLUDES 和 PROFILES](backup.py)。`exclude` 可追加 restic 排除模式。文件名过滤无法识别对话中粘贴的秘密。不要直接选整个用户目录。
- 运行中的 SQLite 库应在同一目标增加 `"sqlite": ["~/example/data.db"]`，程序会制作一致性副本，排除来源中所有同名数据库和旁文件。核对是否存在同名库。未配置的数据库请关掉应用后再备份，默认过滤部分 WAL 旁文件。其他文件没有跨文件事务保证。
- `state_dir` 存放本地加密仓库及私有状态。选空间充足的私人目录，放在代码和备份来源之外。双端会占用两套仓库空间，另需数据库临时副本空间。每个目标可设置 `local_reserve_gib`，默认 5。配置文件也应放在备份范围之外。限制其他用户读取状态和配置，临时数据库与本地路径清单为明文。

## 2 · 只准备选用的目标

**SSH**　客户端需要 OpenSSH。使用独立的普通 Linux 账号、Python 3.8+ 和支持硬链接的文件系统。在本机 SSH 配置中设置 `backup-host` 别名，指定自己的地址、用户和密钥。通过可信渠道核对主机指纹并完成首次连接，再验证 `ssh -o BatchMode=yes backup-host python3 --version`。程序通过 SSH 执行随附的 Python 接收端，纯 SFTP 账号不适用。目标为远端用户主目录下的 `folder`，`reserve_gib` 是远端磁盘保留量。

**百度网盘**　在[百度网盘开放平台](https://pan.baidu.com/union/)准备自己的个人应用，需支持设备授权及网盘读写。`app_name` 改成实际应用目录名，`folder` 为其下的独立目录。接口路径为 `/apps/<app_name>/<folder>`。Windows 上运行下节的 auth 后在本机终端输入 AppKey 和 SecretKey，再按浏览器提示授权。请勿分享设备码、授权截图和密钥。

每台设备、每个仓库使用不同的空目录。不要把现有 SSH 别名改指另一台主机，也不要在原状态下换网盘账号。迁移时使用全新的状态目录和远端目录。

## 3 · 首次运行

```powershell
python backup.py --config $cfg plan
# 确认所有来源存在。下列 password 只在首次创建仓库前运行一次
python backup.py --config $cfg password
# 仅使用 SSH 时跳过 auth
python backup.py --config $cfg auth
python backup.py --config $cfg snapshot
python backup.py --config $cfg sync
python backup.py --config $cfg audit
python backup.py --config $cfg status
```

每条命令成功后再继续。程序不额外限制密码长度。**把强密码另存到可信密码管理器，丢失后无法解密。** Windows 使用当前用户 DPAPI 保护密码、应用密钥和授权令牌。`RESTIC_PASSWORD` 环境变量会优先于保存的密码，请检查旧设置。

Linux 可用相同 Python 命令，跳过 password，由自己的凭据管理工具注入 `RESTIC_PASSWORD`，网盘另需 `BAIDU_APP_KEY` 和 `BAIDU_SECRET_KEY` 用于授权和刷新。Linux 令牌文件以 0600 权限保存，内容未额外加密。请勿将秘密写进命令行、仓库或工单。

## 4 · 定时和排障

[Windows 安装、预览和移除定时任务](docs/scheduling.md) · [新电脑还原提示词](RESTORE.md)

- `tick` 每天本地时间 02:30–04:00 优先备份。错过后在空闲 10 分钟或距上次快照至少 36 小时时补跑。首次没有记录时可能立即执行。关机时无法运行。Linux 请自行定时调用 snapshot、sync、audit 和 health。
- `snapshot` 生成本地增量快照，通过 restic 结构检查后入队。`sync --target ssh` 或 `sync --target baidu` 单独传输。中断后按已确认的对象续传，未完成的对象可能重传。先发数据再发快照，失败后按退避时间重试。双端独立调度上传。
- `status` 中 `local` 和 `cloud` 是本地与已上传快照的创建时间（Unix 秒），`queued` 是待传快照数。检查两端各自时间和失败次数。`audit` 按远端文件名和大小核对，缺失后再执行 sync 补传。同名内容冲突需人工检查。审计无法识别同大小损坏，`check` 只完整读取本地仓库，请定期从云端下载做恢复演练。
- `health` 检查连续失败、快照超过一天、上传超过两天和队列停滞。可在配置顶层加 `"alert_command": ["C:/Tools/notify.exe"]`，由自己的可信程序从标准输入读取 JSON 数组，例如 `["ssh.stalled"]`，自行接入 QQ 等通知渠道。相同告警一天内去重。电脑关机或任务本身停用时需另设外部监控。
- 本地和云端历史会持续增长。请监控配额。不要手工删除仓库对象、执行 prune 或让多个客户端共写。程序避免主动覆盖冲突文件，无法防止有权限的其他程序删除备份。

## 测试

```powershell
python -m unittest discover -v -s tests
```

缺少 restic 会跳过恢复集成测试。[Linux 接收端测试和可选自动测试配置](docs/linux-tests.md)与 Windows DPAPI 测试分别在对应平台运行。测试不需要真实账号。
