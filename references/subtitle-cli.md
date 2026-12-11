# 译前准备命令

使用 Python 3.9 或以上版本，无第三方 Python 依赖。下文的 `SKILL_DIR` 为当前技能目录，`SOURCE` 为原始字幕路径。解释器选择、PowerShell 写法和检查步骤见[安装与运行环境](compatibility.md)。精确参数见 `python3 "$SKILL_DIR/scripts/subtitles.py" "$SOURCE" --mode grouped <命令> --help`。

## 输入格式

源文件使用 UTF-8，可带 BOM。支持 SRT 和 ASS；TXT 按内容识别这两种结构。原始文件保留，后续命令始终传同一源文件路径。

ASS 读取 `[Events]` 中的 `Dialogue`，按 `Format` 列名读取开始、结束和正文，正文须为最后一列，逗号保留在正文中。百分之一秒时间码转换为 SRT 毫秒时间码。保留各层对白为独立条目，不因时间相同而合并。

移除 `{…}` 样式、定位、卡拉 OK 等覆盖标签和绘图指令；跳过 `Comment`、空文本及纯绘图行。`\N` 转为换行，`\n` 在 `WrapStyle: 2` 或 `\q2` 下转为换行，其余情况转为空格；`\h` 转为普通空格。这些处理按 [Aegisub ASS 标签说明](https://aegisub.org/docs/latest/ass_tags/) 提取可见文字，不保留 ASS 排版。

ASS 的有效文本对白按文件顺序从 1 编号；`--range`、分组、词表、摘要和复核均使用此编号，不使用 ASS 文件物理行号。可先用 `parse --compact` 查看。没有可翻译对白、时间码无效或事件结构不完整时，脚本报错。

输出名称、格式及用途保持原有规则：初版译文 SRT，加所选模式的 TXT 文档；需要预处理校正时，校正源字幕也保存为 SRT。

## 指定模式和范围

用户指定源编号时设置 `--range`；翻全份时省略。沿用同一命令数组处理本轮任务。

以下 Bash 示例为分组模式；快速模式将 `grouped` 改为 `quick`。PowerShell 按[对应写法](compatibility.md#命令写法)调用同样的子命令。

```bash
subtitle_cmd=(python3 "$SKILL_DIR/scripts/subtitles.py" "$SOURCE" --mode grouped --range 28-48)
"${subtitle_cmd[@]}" prepare
```

用 `prepare` 的 `output_dir` 定位成果。

## 资料准备命令

```bash
"${subtitle_cmd[@]}" group-draft --size 25
```

按[分组规则](../SKILL.md#分组)核对初分，补看时用 `boundary --after 源编号`。

```bash
"${subtitle_cmd[@]}" group-save --size 25 --ends 48
```

续译可用 `group-check` 核对既有分组。

## 分组模式核对资料

提供三份资料让用户确认前：

```bash
"${subtitle_cmd[@]}" summary-format
"${subtitle_cmd[@]}" review --present
```

用户确认后运行 `prepare`。`preflight.changed_contents` 只返回尚未读入会话的变化内容，空对象时沿用已有资料。按[同步规则](../SKILL.md#词表与摘要同步)处理：

- `summary_sync_required` 为 `true`：核对并同步受影响的摘要；需要调整定位格式时运行 `summary-format`，完成后用 `review --summary-synced` 登记。核对后无需改动也使用该命令。
- 否则用 `review` 登记；只有摘要变化时保留并核对用户的新摘要。

状态为 `ready` 后建立计划。脚本检测文件指纹不会触发模型调用。
