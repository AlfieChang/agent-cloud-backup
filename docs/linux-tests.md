# Linux 测试

在 Linux 上安装 Python 3.11+ 和 restic 0.18.1 或更新版，进入仓库根目录运行以下命令。测试使用临时目录和模拟凭据，不需要真实服务器或百度账号。

```sh
set -eu
restic version
python3 -m unittest discover -v -s tests
```

其中 `test_real_receiver_in_temporary_home` 应当通过，Windows 专用的 DPAPI 测试会跳过。

如需 GitHub Actions 自动运行，可在自己的仓库中把以下内容保存为 `.github/workflows/test.yml`。默认不启用。

```yaml
name: Backup tests
on: [push, pull_request]
permissions:
  contents: read
jobs:
  linux:
    runs-on: ubuntu-24.04
    timeout-minutes: 10
    steps:
      - uses: actions/checkout@v4
        with:
          persist-credentials: false
      - uses: actions/setup-go@v5
        with:
          go-version: "1.25.x"
      - run: go install github.com/restic/restic/cmd/restic@v0.18.1
      - run: restic version && python3 -m unittest discover -v -s tests
```
