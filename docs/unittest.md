# 在交接中区分 unittest 零用例、跳过和通过

接手者看到退出码 0 时，可能仍有用例因平台限制全部跳过。先在**目标测试环境**中安装 Agent Relay，然后在已保存交接的仓库运行。下面的 PowerShell 示例使用同一虚拟环境里的两个可执行文件，请换成实际路径。

```powershell
$python = 'D:\venvs\project\Scripts\python.exe'
$relay = 'D:\venvs\project\Scripts\relay.exe'
& $relay record -- $python -B -m relay.unittest_runner discover -s tests -v
& $relay checks
& $relay checks --json
```

在 Linux 或 macOS 上，例如 `relay record -- /home/me/venv/bin/python -B -m relay.unittest_runner discover -s tests -v`。保留虚拟环境里的路径，避免把符号链接展开到基础解释器。需要在当前子目录运行时，在 `--` 前加 `--here`。如果只使用源码树里的 `relay.cmd`，也要确保目标解释器从实际执行目录能导入该包。

在 Windows 上，即使已激活虚拟环境，子进程使用裸 `python` 也可能启动基础解释器。在外部项目中它可能找不到 Relay，在源码可导入时则可能用错环境却显示通过。因此计数入口要求 `python`、`python3` 或 `python3.X`（可带 `.exe`）的**绝对路径**，后接可选的 `-B` 和 `-m relay.unittest_runner`。对这种调用，裸命令、相对路径或 `py` 启动器会在执行前被拒绝，返回 2。其他启动方式不在计数协议内。Relay 不会替换用户指定的解释器。

`record` 按给定参数执行一次命令并显示结果。`checks` 按完整参数和目录显示最近一次记录。计数入口和普通 `-m unittest` 参数不同，分属两组。普通命令和旧记录沿用原来的显示方式，缺少 `unittest` 字段表示测试情况未知。旧计数记录中的解释器路径不明确时，计数结果也按未知处理。

## 怎样读结果

`checks --json` 的 `latest_checks` 条目可包含 `unittest` 对象。先核对 `cwd` 和完整 `command` 参数数组（含解释器路径和筛选条件），再确认 `current=true`、`exit_code=0`。如要求全部用例成功，还要确认 `unittest.status=passed`、`passed=ran>0`、`skipped=0` 和 `problems=0`，并核实数量及筛选范围符合预期。快照无法证明虚拟环境或依赖一直没变。

| `status` | 含义 |
| --- | --- |
| `no_tests` | 没有运行用例。接受零用例时退出 0 或 5 的 unittest 版本。 |
| `all_skipped` | 所有计入的用例都跳过，退出码仍为 0。 |
| `partial` | 有用例成功，也有用例跳过。 |
| `passed` | 至少一个用例成功，无跳过或失败。 |
| `failed` | 发生失败、错误或意外成功，子进程退出码非零。 |
| `unknown` | 快照可能过期，或无法核实完整且一致的计数。 |

除 `unknown` 外，同时给出 `ran`（unittest 的 `testsRun`，**包括跳过**）、`passed`（成功回调次数）、`skipped`（跳过的用例数）和 `problems`（失败、错误、意外成功的合计次数）。一个用例可有多个子测试失败，准备阶段也可能报错，因此问题数不一定等于失败用例数。预期失败、跳过子测试或在类和模块准备阶段跳过等不适合按整例计数的情况，保守显示未知。

### 命令验收和用例结果

在同时包含 [#20](https://github.com/KikiDaydream/agent-relay/pull/20) 的 `checks --require` 和 [#24](https://github.com/KikiDaydream/agent-relay/pull/24) 的 `verify` 的组合版本中，实测只有一个用例且被跳过时，两条命令都返回 0，`verify` 的命令项显示“通过”（`status=passed`）。此时查看对应条目的 `unittest` 才能发现没有成功用例。

| 实际情况 | `unittest.status` | `ran` | `passed` | `skipped` | `problems` |
| --- | --- | --- | --- | --- | --- |
| 唯一用例跳过 | `all_skipped` | 1 | 0 | 1 | 0 |
| 一项成功、一项跳过 | `partial` | 2 | 1 | 1 | 0 |

两项命令验收功能均可独立于本入口使用。此入口不改变它们的返回规则，也不改变 `resume` 或重试历史的命令级语义。

例如在本项目的 Windows 环境中执行下列命令，前两条子进程均返回 0。第一条选中两项依赖 FIFO 的测试，结果为 `all_skipped`。第二条多选一项成功用例，结果为 `partial`。第三条没有匹配的用例，Python 3.10.11 返回 0，Python 3.12.4 和 3.13.14 返回 5，结果均为 `no_tests`。

```powershell
& $relay record -- $python -B -m relay.unittest_runner discover -s tests -k fifo
& $relay record -- $python -B -m relay.unittest_runner discover -s tests -k fifo -k test_groups_use_argv
& $relay record -- $python -B -m relay.unittest_runner discover -s tests -k FIFO_MISSING
& $relay checks --json
```

成功记录后，`record` 对命令退出 0 返回 0，非零返回 1。`checks` 查询成功返回 0。脚本应查看条目的 `exit_code`、`current` 和 `unittest.status`，不要仅凭 Relay 的退出码验收。

## 证据的范围

入口在运行测试前取走专用环境变量，标准输出和标准错误仍直接交给调用者。测试结束后，它把固定格式的计数写入本次运行新建的临时文件。`record` 从原文件句柄校验长度和协议标识，随后清理文件。交接记录只增加计数或 `null`，不会收录日志、测试名、跳过原因或异常内容。命令参数仍会保存，请勿在其中填写秘密。

报告缺失、截断、格式不支持、计数与退出码冲突、执行期间文件变化或检查时快照已过期，都不能产生通过结论。查看时不会读旧报告或重跑测试。该机制用于可信本地命令，无法防止测试代码伪造结果或手动篡改交接文件。

命令启动后按 `Ctrl+C`，例如在读取计数时中断，Relay 会尝试给同目录、同参数的上次完整记录追加中断标记。标记成功后，旧退出码仍在，`current=false` 且用例结果为 `unknown`。锁忙、交接版本冲突或写入失败时，标准错误会提示不能沿用旧结果。**未能写下标记时，后来的查询仍可能看到旧的通过记录。** 强制终止或崩溃也可能来不及记录或清理。请先核对命令影响，再决定是否重新验证。

## 离线安装回归

在装有 pip（支持 `--python`）和 setuptools 构建依赖（含 wheel 构建支持）的环境中运行 `python -I -B tests/installed_unittest.py -v`。这项独立测试禁用包索引和构建隔离，用临时副本构建 wheel 并安装到新虚拟环境，在外部 Git 仓库根目录和子目录检查实际解释器、执行次数和临时文件清理。普通单测无需构建依赖。
