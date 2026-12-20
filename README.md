# Agent Relay

Agent Relay 是一个本地优先的命令行工具，帮助编码 Agent 在工作中断后交接任务。基础版支持一个 Git 仓库内保存一份当前任务记录；不依赖模型服务，也不会自动修改、提交或还原代码。

## 使用

需要 Python 3.10+ 和支持下述[暂存区快照功能](#暂存区快照与兼容性)的 Git。下载本项目后可安装：

```bash
python -m pip install .
```

Windows 用户也可以先不安装：在需要交接的仓库中运行 Agent Relay 目录里的 `relay.cmd`，后面加同样的参数，例如 `C:\path\to\agent-relay\relay.cmd save --goal "修复缓存错误" --next "检查测试"`。以下示例在**需要交接的 Git 仓库目录**执行；仓库必须已有至少一次提交。

```bash
relay save --goal "修复缓存错误" --next "检查失败的测试" --done "已修改缓存逻辑" --blocker "测试还未通过"
relay record -- python -m unittest
relay resume
```

### 本地网页界面

在需要交接的 Git 仓库中运行：

```bash
relay ui
```

浏览器会打开本机页面，可填写任务、查看相对上次保存的工作区变化和命令记录。网页不执行验证命令；请继续用 `relay record -- ...` 记录命令结果。关闭页面后服务仍在运行，在启动它的终端按 `Ctrl+C` 停止。使用 `relay ui --no-browser` 可只打印地址，`--port 8765` 可指定本地端口。

首次 `save` 需要 `--goal` 和 `--next`。`--done` 与 `--blocker` 可重复填写；再次保存时，未指定的字段和历史命令记录会保留，指定的重复字段会替换旧列表。

`record` 会立即执行 `--` 后的命令，并记录参数、退出码、时间和对应 Git 快照。命令不经过 shell：管道、重定向和通配符不会自动展开。命令的输出直接显示在终端，不存入交接文件。退出码 0 表示命令返回 0；不能保证它覆盖了所有需求。请勿在命令参数或任务文字中填写密钥。

`resume` 展示任务、工作区变化和命令记录，不会重新运行命令。任务完成情况由填写者提供，显示为未验证自述；命令记录是执行时观察到的退出码。如果仓库状态与执行时不同，或执行期间文件发生变化，结果会标为可能过期。

记录保存在目标仓库的 `.agent-relay/checkpoint.json`。这里包含任务文字、文件路径和命令参数；请按需将 `.agent-relay/` 加入目标仓库的 `.gitignore` 或本地 Git 排除配置。工具不会自动修改这些文件。

### 暂存区快照与兼容性

即使文件内容都是零字节，`git add -N`（意向添加）和 `git add`（正式暂存）也会产生不同的快照。仅刷新索引中的时间戳不会使记录过期。旧版交接只记录了 stage 摘要，无法区分这两种状态。若旧摘要仍匹配，命令行和网页会提示“旧格式无法确认”。重新保存可建立新的比较基准，历史命令和退出码会保留。要取得对应当前快照的结果，请用 `relay record` 重新执行验证命令。

每次快照通过一次 `git ls-files --cached --others --exclude-standard --stage -t -z --debug` 读取文件清单、各个 stage 和意向添加标志。Git 自行处理关联工作树、分离索引和调用者设置的 `GIT_INDEX_FILE`。读取索引时，Relay 不探测系统临时目录，也不写入索引副本。分支、提交和工作树文件仍分别读取，整个仓库没有加锁。

需要 Git 支持上述选项。[Git 手册](https://git-scm.com/docs/git-ls-files) 说明 `--debug` 输出供人工检查，格式可能改变。Relay 按 NUL 分隔路径，检查每个索引条目的调试字段，仅使用十六进制 `flags` 中的 [`CE_INTENT_TO_ADD` 位](https://github.com/git/git/blob/v2.54.0/read-cache-ll.h#L64)（`0x20000000`）补充 stage 摘要。时间戳、文件大小及其他标志不会写入指纹。

若 Git 拒绝选项或输出格式无法识别，CLI 会报错并返回 2，保留原交接。若 `record` 在命令前取快照失败，命令不会启动。若在命令后失败，命令已经执行，但不会追加记录。

## 当前边界

- 只比较 Git 已跟踪文件和未忽略的未跟踪文件的内容、文件类型、分支、提交及暂存区；忽略文件不纳入比较。大文件需要完整读取，可能耗时。
- 不保存源码或补丁，不提供源码还原、跨机器传输、进程检测、跨工具原生会话导入或自动发现秘密。符号链接记录目标文本的哈希，不跟踪目标内容；子模块内部状态未展开。
- `record` 命令可能改变项目或访问网络，请只运行你信任的命令。工具不会替用户执行交接记录中的命令。
- 本地文件是当前交接记录，暂不提供多写者事务或签名；若执行命令期间记录被其他进程改动，`record` 拒绝覆盖。

## 测试

测试使用 Python 标准库、真实临时 Git 仓库及本机回环 HTTP 端口。还需要 `git worktree`、`git replace`、分离索引，以及能创建目录联接（Windows）或符号链接的文件系统。测试依赖 `git diff --cached --quiet` 默认隐藏意向条目的行为。显式指定 `--ita-visible-in-index` 时，意向条目的检查结果可以从 0 变为 1。

实测环境为 Windows Python 3.13.14 / Git 2.54.0.windows.1 和 WSL Ubuntu Python 3.12.3 / Git 2.43.0。根据 [Git 2.19 源码](https://github.com/git/git/blob/v2.19.0/builtin/diff.c#L333-L337)，该版已默认在 `git diff --cached` 中隐藏意向条目。未运行旧版二进制，不能据此保证最低兼容版本。

```bash
python -B -m unittest discover -s tests -v
```

## 许可证

本项目采用 [MIT License](LICENSE)。
