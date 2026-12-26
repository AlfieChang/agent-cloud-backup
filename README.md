# Agent Cloud Backup

把聊天记录、Skills 和项目产物加密备份到百度网盘、自己的 SSH 服务器，或同时备份到两端。可用于 Codex、WorkBuddy 和其他有本地文件的工具。无需把聊天内容交给第三方 AI 服务。

| 选择 | 从这里开始 | 示例策略 |
| --- | --- | --- |
| 只用网盘 | [baidu.json](examples/baidu.json) | 保留选定目录里的视频等大文件 |
| 只用服务器 | [ssh.json](examples/ssh.json) | 优先保留文本、代码和技能 |
| 两端都用 | [both.json](examples/both.json) | 每端独立快照、确认和重试，任一端可单独恢复其范围内的数据 |

**新示例默认使用云端直传。** Restic 在本机完成分块、去重、压缩和加密，再按对象上传。每端独立提交快照，不用在本机长期保留另一份完整仓库。源文件被删除后，历史快照仍可恢复。

已有配置未设置 `mode` 时继续使用本地镜像。升级前请阅读 [直传工作原理与迁移步骤](docs/direct.md)。先用测试文件完成[还原演练](RESTORE.md)，再接入真实资料。程序不会自动删除旧仓库或云端历史。

## 1 · 选目录

客户端安装 Python 3.11+ 和 [restic](https://github.com/restic/restic/releases) 0.18.1 或更新版本，确保都在 PATH 内。无需 pip 安装依赖。以下命令在源码根目录的 Windows PowerShell 中运行。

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
- `state_dir` 和配置文件均需放在源码及备份来源之外，限制其他用户访问。直传仅保留私有状态、初始仓库配置和加密密钥等小文件。数据库一致性副本和路径映射暂存为明文。每端的 `sqlite_limit_gib` 默认 2，`local_reserve_gib` 默认 5。只在该端使用 `"mode": "mirror"` 时才需要完整本地仓的空间。
- 每个远端目录限一台设备、一个状态目录负责写入。请勿让其他客户端、定时任务或原生 Restic 同时写入。直传的临时锁不会传播到其他机器。

## 2 · 只准备选用的目标

**SSH**　客户端需要 OpenSSH。使用独立的普通 Linux 账号、Python 3.8+ 和支持硬链接的文件系统。在本机 SSH 配置中设置 `backup-host` 别名，指定自己的地址、用户和密钥。通过可信渠道核对主机指纹并完成首次连接，再验证 `ssh -o BatchMode=yes backup-host python3 --version`。程序通过 SSH 执行随附的 Python 接收端，纯 SFTP 账号不适用。目标为远端用户主目录下的 `folder`，`reserve_gib` 是远端磁盘保留量。

**百度网盘**　在[百度网盘开放平台](https://pan.baidu.com/union/)准备自己的个人应用，需支持设备授权及网盘读写。`app_name` 改成实际应用目录名，`folder` 为其下的独立目录。接口路径为 `/apps/<app_name>/<folder>`。Windows 上运行下节的 auth 后在本机终端输入 AppKey 和 SecretKey，再按浏览器提示授权。请勿分享设备码、授权截图和密钥。

每台设备、每个仓库使用不同的空目录。不要把现有 SSH 别名改指另一台主机，也不要在原状态下换网盘账号。切换账号或主机时使用全新的状态目录和远端目录。原镜像升级直传请保留原配置绑定。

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
# 首次使用和切换前完整读检，可能产生较大下载流量
python backup.py --config $cfg check
python backup.py --config $cfg status
```

每条命令成功后再继续。程序不额外限制密码长度。**把强密码另存到可信密码管理器，丢失后无法解密。** Windows 使用当前用户 DPAPI 保护密码、应用密钥和授权令牌。`RESTIC_PASSWORD` 环境变量会优先于保存的密码，请检查旧设置。

Linux 可用相同 Python 命令，跳过 password，由自己的凭据管理工具注入 `RESTIC_PASSWORD`，网盘另需 `BAIDU_APP_KEY` 和 `BAIDU_SECRET_KEY` 用于授权和刷新。Linux 令牌文件以 0600 权限保存，内容未额外加密。请勿将秘密写进命令行、仓库或工单。

## 4 · 定时和排障

[Windows 安装、预览和移除定时任务](docs/scheduling.md) · [新电脑还原提示词](RESTORE.md)

- `tick` 每天本地时间 02:30–04:00 优先备份。错过后在空闲 10 分钟或距上次快照至少 36 小时时补跑。首次没有记录时可能立即执行。关机时无法运行。Linux 请自行定时调用 snapshot、sync、audit 和 health。
- 直传模式下，`snapshot` 直接向云仓写入。只有 Restic 成功退出且快照回读一致，才更新 `status` 的 `confirmed`。失败后由 `tick` 退避重试。`sync` 在新快照后或距上次成功复核满 6 小时检查最新回执。`audit` 检查仓库结构，`check` 从云端读取全部已索引数据。网盘接口调用、SSH 流量和耗时取决于仓库大小。
- 镜像模式下，`snapshot` 生成本地快照，`sync` 发送队列，`audit` 按名称和大小核对云端并重新排队，`check` 完整读取本地仓。两个模式都支持加 `--target ssh` 或 `--target baidu` 单独操作。
- `health` 检查连续失败、超过 48 小时未生成快照、镜像上传延迟及持续一小时无进展。可在配置顶层加 `"alert_command": ["C:/Tools/notify.exe"]`，由自己的可信程序从标准输入读取 JSON 数组，例如 `["ssh.stalled"]`，自行接入 QQ 等通知渠道。相同告警一天内去重。电脑关机或任务本身停用时需另设外部监控。
- 云端历史和镜像模式的本地仓会持续增长。请监控配额。不要手工删除仓库对象、执行 prune 或让多个客户端共写。程序避免主动覆盖冲突文件，无法防止有权限的其他程序删除备份。

## 测试

```powershell
python -m unittest discover -v -s tests
```

测试使用真实 Restic、临时目录和模拟存储。缺少 restic 会跳过恢复集成测试。请自行验证真实网盘授权和 Linux 主机权限。[Linux 接收端测试和可选自动测试配置](docs/linux-tests.md)与 Windows DPAPI 测试分别在对应平台运行。测试不需要真实账号。


## 参与维护

[Agent 协作规范](AGENTS.md) · [Git 工作流](docs/agent-workflow.md) · [贡献说明](CONTRIBUTING.md) · [变更记录](CHANGELOG.md) · [安全与隐私](SECURITY.md)

本地发布前按路径核对暂存区和敏感数据边界。以下命令仅检查代码仓库，不部署服务或变更远程设置。

~~~sh
python -B -X utf8 tools/test_check_repo.py -v
python -B -X utf8 tools/check_repo.py --head
~~~
