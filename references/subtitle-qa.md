# 验收与导出命令

下文沿用[译前准备命令](subtitle-cli.md)中的原始字幕路径、模式和范围。

- 快速模式用 `qa --whole` 验收整个待译范围。
- 分组模式完成计划后用 `qa --plan` 验收并导出累计译稿。只导出本轮组时，加 `--selected-only`。
- 以返回的 `final_path` 为初版译文（SRT）路径；交付名称与说明见[验收与交付](../SKILL.md#验收与交付)。
- 时间轴预处理统计见 `prepare`。报告 `qa` 返回的 `overlaps`。明确需要主动截短余下重叠时，用 `qa --overlaps fix`。
