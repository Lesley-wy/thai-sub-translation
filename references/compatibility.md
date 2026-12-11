# 安装与运行环境

## 首次运行检查

需要 Python 3.9 或以上版本，以及读取文件、执行命令和保存成果的权限。通用流程只使用 Python 标准库。

1. 用 `python3 --version`、`python --version` 或 `py -3 --version` 确认可用解释器。
2. 按本次加载的 `SKILL.md` 位置确定技能目录，用该解释器运行 `"技能目录/scripts/subtitles.py" --help`，确认脚本能启动。
3. 用户选定模式和源字幕后运行 `prepare`，成功返回 JSON 后继续。失败时保留成果，报告错误并按当前环境的权限流程处理。
4. 分组模式按 `SKILL.md` 检查独立会话能力；不可用时，先让用户选择主会话逐组翻译或停止。

云端执行时须提供该环境可读的字幕文件，并交付可下载的成果，不能直接使用用户电脑的本地路径。

输入输出和 JSON 文件均使用 UTF-8，可带 BOM。优先通过 `--input "译稿.json"` 提交；程序调用子进程时显式设 `encoding="utf-8"`。源字幕旁的 `.thai-subtitle.lock` 用于并发写入保护，运行期间不要删除；锁失败时停止。

## 命令写法

Bash 示例见[译前准备命令](subtitle-cli.md)。PowerShell 用参数数组和调用运算符执行同样的子命令：

```powershell
$skillDir = '当前技能目录'
$sourcePath = '原始字幕路径'
$subtitleArgs = @('-3', '-X', 'utf8', "$skillDir/scripts/subtitles.py", $sourcePath, '--mode', 'grouped')
& py @subtitleArgs prepare
```

使用 `python` 时移除数组中的 `'-3'`，改用 `& python @subtitleArgs 子命令`。快速模式将 `grouped` 改为 `quick`；指定范围时在数组末尾加 `'--range', '28-48'`。后续沿用同一模式、范围和解释器。PowerShell 不使用 Bash 数组或 heredoc 写法。
