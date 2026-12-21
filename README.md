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

运行 `relay doctor` 可只读检查 Git 仓库和本地交接记录。首次使用时，还没有记录（`not_created`）属正常情况。路径被占用、记录损坏或 Git 不可用时，诊断会报告错误并以退出码 1 结束。工作区发生变化或已记录的命令返回非零退出码，都不会让格式正确的记录被判为损坏。诊断通过不代表测试通过。

`relay doctor --json` 输出一个 JSON 对象。即使当前目录不在仓库中或找不到 Git，也会返回 `healthy: false`，此时 `repository` 为 `null`，`git` 检查为 `error`，`checkpoint` 检查为 `skipped`。如果已定位到仓库但尚无提交，Git 检查会报错，交接记录仍会单独检查。

### 本地网页界面

在需要交接的 Git 仓库中运行：

```bash
relay ui
```

浏览器会打开本机页面，可填写任务、查看相对上次保存的工作区变化和命令记录。网页不执行验证命令；请继续用 `relay record -- ...` 记录命令结果。关闭页面后服务仍在运行，在启动它的终端按 `Ctrl+C` 停止。使用 `relay ui --no-browser` 可只打印地址，`--port 8765` 可指定本地端口。

如果打开表单后其他页面或命令行更新了交接记录，保存时会返回冲突提示（HTTP 409）。页面会保留可编辑的草稿，并列出已保存的任务目标、下一步、已完成和阻碍。请先核对、合并需要保留的内容，再确认覆盖这四项。命令记录会保留。核对期间若又有更新，提交时会再次提示冲突。表单经 URL 编码后上限为 32768 字节，包含页面令牌，另计版本字段。

启用 JavaScript 时，浏览器会在提交前检查编码后的长度，超限可直接在原页精简。服务器仍会拒绝超限请求，禁用脚本时超大请求可能无法恢复草稿。草稿校验未通过或写入失败时，页面会保留输入和原表单版本，方便更正后重试。请直接在出错页面修改，避免后退丢失输入。网页关闭了表单自动填充，防止浏览器把旧输入填进新版表单。

首次 `save` 需要 `--goal` 和 `--next`。`--done` 与 `--blocker` 可重复填写；再次保存时，未指定的字段和历史命令记录会保留，指定的重复字段会替换旧列表。
传入空字符串会保存一个空白条目。

用 `--clear-blockers` 清空阻碍，用 `--clear-done` 清空已完成的自述，也可同时使用两个选项。同一列表的清空和替换选项互斥。例如，测试通过后可运行 `relay save --clear-blockers --done "测试已通过"` 清空阻碍并更新完成自述。

`record` 先取得写锁并检查交接记录。检查失败时不会启动命令。检查通过后释放锁，执行 `--` 后的命令，再取得写锁复核版本并追加参数、退出码、时间和对应 Git 快照。如果命令已执行但结果未能写入，工具会提示并返回 2，不会自动重跑。请先核对命令产生的影响，再决定是否重试。

命令不经过 shell，管道、重定向和通配符不会自动展开。命令的输出直接显示在终端，不存入交接文件。退出码 0 表示命令返回 0，不能保证它覆盖了所有需求。请勿在命令参数或任务文字中填写密钥。

`resume` 展示任务、工作区变化和命令记录，不会重新运行命令。任务完成情况由填写者提供，显示为未验证自述。命令行和网页只有在快照指纹匹配且记录明确表明执行期间没有变化时，才会显示“对应当前快照”。旧记录的变化标记缺失或为 `null` 时，仍会显示原退出码，并提示结果可能过期。

`relay resume --json` 输出结构化 JSON，供其他工具读取：`self_reported` 是未经独立验证的任务描述，`git` 包含当前状态和变化，`records` 包含已执行命令的退出码及其 `current` 状态。执行期间的变化标记缺失或未知时，不会将结果认定为当前；退出码无效时命令报错。它同样不会重新执行命令。

`git` 下的 `drifted`、`branch_changed`、`head_changed` 和 `index_changed` 分别表示整体、分支、提交和暂存区的变化。无法确认的项为 `null`。只要有一项确认变化，整体就为 `true`。

记录保存在目标仓库的 `.agent-relay/checkpoint.json`。这里包含任务文字、文件路径和命令参数；请按需将 `.agent-relay/` 加入目标仓库的 `.gitignore` 或本地 Git 排除配置。工具不会自动修改这些文件。

### 暂存区快照与兼容性

即使文件内容都是零字节，`git add -N`（意向添加）和 `git add`（正式暂存）也会产生不同的快照。仅刷新索引中的时间戳不会使记录过期。旧版交接只记录了 stage 摘要，无法区分这两种状态。若旧摘要仍匹配，命令行和网页会提示“旧格式无法确认”。重新保存可建立新的比较基准，历史命令和退出码会保留。要取得对应当前快照的结果，请用 `relay record` 重新执行验证命令。

每次快照通过一次 `git ls-files --cached --others --exclude-standard --stage -t -z --debug` 读取文件清单、各个 stage 和意向添加标志。Git 自行处理关联工作树、分离索引和调用者设置的 `GIT_INDEX_FILE`。读取索引时，Relay 不探测系统临时目录，也不写入索引副本。分支、提交和工作树文件仍分别读取，整个仓库没有加锁。

需要 Git 支持上述选项。[Git 手册](https://git-scm.com/docs/git-ls-files) 说明 `--debug` 输出供人工检查，格式可能改变。Relay 按 NUL 分隔路径，检查每个索引条目的调试字段，仅使用十六进制 `flags` 中的 [`CE_INTENT_TO_ADD` 位](https://github.com/git/git/blob/v2.54.0/read-cache-ll.h#L64)（`0x20000000`）补充 stage 摘要。时间戳、文件大小及其他标志不会写入指纹。

若 Git 拒绝选项或输出格式无法识别，`save`、`record` 和 `resume` 会报错并返回 2，保留原交接。若 `record` 在命令前取快照失败，命令不会启动。若在命令后失败，命令已经执行，但不会追加记录。

## 当前边界

- 只比较 Git 已跟踪文件和未忽略的未跟踪文件的内容、文件类型、分支、提交及暂存区；忽略文件不纳入比较。大文件需要完整读取，可能耗时。
- 不保存源码或补丁，不提供源码还原、跨机器传输、进程检测、跨工具原生会话导入或自动发现秘密。符号链接记录目标文本的哈希，不跟踪目标内容；子模块内部状态未展开。
- `record` 命令可能改变项目或访问网络，请只运行你信任的命令。工具不会替用户执行交接记录中的命令。
- 同一仓库的网页、`save` 和 `record` 共用 `.agent-relay/checkpoint.lock` 协调写入，原子替换交接记录。锁文件会保留，不计入工作区快照，请勿在使用期间删除。执行外部命令时不持锁，期间交接记录若有变化，`record` 会拒绝写入结果。直接编辑文件和不使用这把锁的旧版工具不受保护，记录未签名。
- `resume` 和网页查看不需要写入锁文件，读取旧版记录时也不会创建锁文件。保存或追加命令记录仍需取得写锁。

## 测试

测试使用 Python 标准库、真实临时 Git 仓库及本机回环 HTTP 端口。还需要 `git worktree`、`git replace`、分离索引，以及能创建目录联接（Windows）或符号链接的文件系统。测试依赖 `git diff --cached --quiet` 默认隐藏意向条目的行为。显式指定 `--ita-visible-in-index` 时，意向条目的检查结果可以从 0 变为 1。

暂存区快照功能的实测环境为 Windows Python 3.13.14 / Git 2.54.0.windows.1 和 WSL Ubuntu Python 3.12.3 / Git 2.43.0。根据 [Git 2.19 源码](https://github.com/git/git/blob/v2.19.0/builtin/diff.c#L333-L337)，该版已默认在 `git diff --cached` 中隐藏意向条目。未运行旧版二进制，不能据此保证最低兼容版本。

向 `main` 提交或更新 PR，以及推送到 `main` 时，GitHub Actions 会在 Windows 和 Ubuntu 上使用 Python 3.12 运行测试。未发现测试时，检查也会失败。可在仓库根目录执行以下命令复跑。

```bash
python -B -m unittest discover -s tests -v
```

可选的浏览器回归测试使用 Playwright 和临时浏览器配置，检查双标签页保存、后退、超限和写锁失败后更正重提的实际输入与交接文件。可在独立测试环境中运行：

```bash
python -m pip install playwright
python -m playwright install chromium
python -B -m unittest discover -s tests -p browser_history.py -v
```

也可以将环境变量 `RELAY_BROWSER` 设为本机 Chromium 或 Edge 的可执行文件路径，或在执行 `python -m playwright install firefox` 后设为 `firefox`。输出中的 `pageshow.persisted=True` 表示浏览器直接恢复了缓存页面，是否命中缓存由浏览器决定。

## 许可证

本项目采用 [MIT License](LICENSE)。
