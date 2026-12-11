#!/usr/bin/env python3
"""泰语字幕译稿的解析、分组、写入、验收和导出。"""

import argparse
from collections import Counter
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from hashlib import sha256
from itertools import groupby
import json
import os
from pathlib import Path
import re
import stat
import sys
from tempfile import NamedTemporaryFile, TemporaryDirectory
from typing import Optional
import unicodedata
from urllib.parse import quote

if os.name == "nt":
    import msvcrt
else:
    import fcntl


DEFAULT_CONTEXT_SIZE = 2
DEFAULT_GROUP_SIZE = 25
GROUP_SIZE_ALLOWANCE = 5
INVALID_BODY_BASELINE = "正文基准记录无效，请检查本轮写入记录；不能用当前译稿自动重建基准"
TIMESTAMP = r"[0-9]{2,}:[0-5][0-9]:[0-5][0-9],[0-9]{3}"
TIMECODE = re.compile(
    rf"[ \t]*({TIMESTAMP})[ \t]*-->[ \t]*({TIMESTAMP})"
    r"(?:[ \t]+[XY][12]:-?[0-9]+)*[ \t]*"
)
NUMBER = re.compile(r"[0-9]+")
REVIEW_MARKS = re.compile(r"【(?:疑误|疑似)】")
REVIEW_PREFIX = "待复核："
CONTINUATION = "[接]"
POLISH_LABEL = "续接润色："
CLAUSE = re.compile(r"〈((?:\\[\\/〈〉]|[^\\〈〉])*)〉")
THAI = re.compile(r"[\u0e00-\u0e7f]")
FREE_PAUSE = re.compile(r"[ \t，。…—]+")
INLINE_SPACE = re.compile(r"(?<=\S)[^\S\n]+(?=\S)")
GLOSSARY_CATEGORY = re.compile(r"【[^【】\n]+】")
SCENE_RANGE = re.compile(
    r"(?:第\s*(?P<first_group>[0-9]+)(?:\s*[-–]\s*(?P<last_group>[0-9]+))?\s*组)?"
    r"(?:\s*｜\s*)?(?:源字幕\s*(?P<first_id>[0-9]+)(?:\s*[-–]\s*(?P<last_id>[0-9]+))?)?"
)


class SubtitleError(ValueError):
    pass


@dataclass(frozen=True)
class Cue:
    id: int
    timecode: str
    start: str
    end: str
    text: str


@dataclass(frozen=True)
class Literal:
    text: str
    source_chunks: Optional[tuple[tuple[str, ...], ...]] = None


@dataclass(frozen=True)
class Free:
    ids: tuple[int, ...]
    text: str


@dataclass(frozen=True)
class FreeBlock:
    number: int
    timecode: str
    text: str


@dataclass(frozen=True)
class TranslationPlan:
    fingerprint: str
    selected: tuple[int, ...]
    pending: tuple[int, ...]
    redo: bool

    @property
    def next_group(self):
        return self.pending[0] if self.pending else None

    def saved_groups(self):
        pending = set(self.pending)
        return tuple(number for number in self.selected if number not in pending)

    def report(self):
        return {"selected_groups": self.selected, "saved_groups": self.saved_groups(),
                "remaining_groups": self.pending, "next_group": self.next_group}


def read_text(path):
    return path.read_text(encoding="utf-8-sig")


def time_value(timestamp):
    hours, minutes, seconds, millis = map(int, re.split(r"[:,]", timestamp))
    return ((hours * 60 + minutes) * 60 + seconds) * 1000 + millis


def ass_time(timestamp, line_number):
    match = re.fullmatch(r"([0-9]+):([0-5][0-9]):([0-5][0-9])\.([0-9]{2})", timestamp.strip())
    if match is None:
        raise SubtitleError(f"ASS 第 {line_number} 行的时间码无效，须为 H:MM:SS.cc")
    hours, minutes, seconds, centiseconds = map(int, match.groups())
    return f"{hours:02}:{minutes:02}:{seconds:02},{centiseconds * 10:03}"


def ass_plaintext(text, wrap_style=0):
    """去掉 ASS 覆盖标签和绘图，保留可见文本及显式换行。"""
    blocks = re.split(r"(\{[^{}]*\})", text)
    overrides = "".join(block for block in blocks if block.startswith("{") and block.endswith("}"))
    wrapping = re.findall(r"\\q([0-3])(?=\\|\}|\s|$)", overrides)
    soft_break = "\n" if (int(wrapping[-1]) if wrapping else wrap_style) == 2 else " "
    drawing = False
    visible = []
    for block in blocks:
        if block.startswith("{") and block.endswith("}"):
            switches = re.findall(r"\\p([0-9]+)(?=\\|\}|\s|$)", block)
            if switches:
                drawing = int(switches[-1]) > 0
        elif "{" in block or "}" in block:
            raise SubtitleError("ASS 覆盖标签的花括号不完整")
        elif not drawing:
            visible.append(block.replace(r"\N", "\n").replace(r"\n", soft_break).replace(r"\h", " "))
    return "".join(visible).strip("\n")


def parse_ass(raw):
    cues, fields = {}, None
    section = ""
    wrap_style = 0
    for line_number, line in enumerate(raw.splitlines(), 1):
        stripped = line.strip().lstrip("\ufeff")
        if not stripped or stripped.startswith(";"):
            continue
        if stripped.startswith("[") and stripped.endswith("]"):
            section = stripped.casefold()
            if section == "[events]":
                fields = None
            continue
        key, separator, value = line.lstrip().partition(":")
        key = key.strip().casefold()
        if not separator:
            continue
        if section == "[script info]" and key == "wrapstyle":
            if value.strip() not in ("0", "1", "2", "3"):
                raise SubtitleError(f"ASS 第 {line_number} 行的 WrapStyle 无效")
            wrap_style = int(value)
        if section != "[events]":
            continue
        if key == "format":
            fields = [field.strip().casefold() for field in value.split(",")]
            if (not all(fields) or len(set(fields)) != len(fields)
                    or not {"start", "end", "text"}.issubset(fields) or fields[-1] != "text"):
                raise SubtitleError(f"ASS 第 {line_number} 行的 Format 须含 Start、End 和最后一列 Text，列名不能重复")
        elif key == "dialogue":
            if fields is None:
                raise SubtitleError(f"ASS 第 {line_number} 行的 Dialogue 前缺少有效 Format")
            values = value.split(",", len(fields) - 1)
            if len(values) != len(fields):
                raise SubtitleError(f"ASS 第 {line_number} 行的 Dialogue 列数不足")
            event = dict(zip(fields, values))
            start, end = ass_time(event["start"], line_number), ass_time(event["end"], line_number)
            if time_value(start) > time_value(end):
                raise SubtitleError(f"ASS 第 {line_number} 行的结束时间早于开始时间")
            try:
                text = ass_plaintext(event["text"], wrap_style)
            except SubtitleError as error:
                raise SubtitleError(f"ASS 第 {line_number} 行：{error}") from error
            if not text.strip():
                continue
            source_id = len(cues) + 1
            cues[source_id] = Cue(source_id, f"{start} --> {end}", start, end, text)
    if not cues:
        raise SubtitleError("ASS 没有可翻译的 Dialogue 文本")
    return cues


def parse_source(raw, *, format_hint=None):
    raw = raw.strip("\n")
    if not raw.strip():
        raise SubtitleError("源字幕为空")
    first = next((line.strip().lstrip("\ufeff").casefold() for line in raw.splitlines()
                  if line.strip() and not line.lstrip().startswith(";")), "")
    if format_hint == ".ass" or first in ("[script info]", "[events]", "[v4+ styles]", "[v4 styles]"):
        return parse_ass(raw)
    cues = {}
    for block_number, block in enumerate(re.split(r"\n(?:[ \t]*\n)+", raw), 1):
        lines = block.split("\n")
        if len(lines) < 3 or not NUMBER.fullmatch(lines[0].strip()):
            raise SubtitleError(f"源字幕第 {block_number} 块缺少有效编号、时间码或正文")
        source_id, timecode = int(lines[0]), lines[1]
        match = TIMECODE.fullmatch(timecode)
        if match is None or time_value(match[1]) > time_value(match[2]):
            raise SubtitleError(f"源字幕 {source_id} 的时间码无效")
        if source_id in cues:
            raise SubtitleError(f"源字幕编号 {source_id} 重复")
        text = "\n".join(lines[2:])
        if not text.strip():
            raise SubtitleError(f"源字幕 {source_id} 的正文为空")
        cues[source_id] = Cue(source_id, timecode, match[1], match[2], text)
    return cues


def id_list(value):
    parts = [part.strip() for part in value.split(",")]
    if not all(NUMBER.fullmatch(part) for part in parts):
        raise argparse.ArgumentTypeError("请传入以逗号分隔的整数，例如 1,2,3")
    return tuple(map(int, parts))


def positive_int(value):
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("请输入正整数")
    if number < 1:
        raise argparse.ArgumentTypeError("请输入正整数")
    return number


def group_selection(value):
    return value if value == "all" else id_list(value)


def source_range(value):
    match = re.fullmatch(r"([0-9]+)(?:[-–—]([0-9]+))?", value)
    if match is None:
        raise argparse.ArgumentTypeError("请使用源字幕编号，例如 28 或 28-48")
    return int(match[1]), int(match[2] or match[1])


def ids_in_range(ids, limits):
    first, last = limits
    if first not in ids or last not in ids or ids.index(first) > ids.index(last):
        raise SubtitleError(f"源字幕范围 {first}–{last} 无效，两端须存在且按源字幕顺序排列")
    return ids[ids.index(first):ids.index(last) + 1]


def split_groups(ids, ends):
    positions = {source_id: position for position, source_id in enumerate(ids)}
    groups = []
    start = 0
    for end_id in ends:
        end = positions.get(end_id, -1) + 1
        if end <= start:
            raise SubtitleError(f"组尾 {end_id} 不存在或未按源字幕顺序排列")
        groups.append(ids[start:end])
        start = end
    if start != len(ids):
        raise SubtitleError(f"分组遗漏源字幕，末组须以 {ids[-1]} 结束")
    return tuple(groups)


def read_groups(path, ids):
    rows = []
    for line_number, line in enumerate(read_text(path).splitlines(), 1):
        match = re.fullmatch(r"组([0-9]+)\s+([0-9]+)-([0-9]+)，共([0-9]+)条", line.strip())
        if match is None or int(match[1]) != line_number:
            raise SubtitleError(f"{path.name} 第 {line_number} 行的组号或格式无效")
        rows.append(tuple(map(int, match.groups()[1:])))
    groups = split_groups(ids, (end for _, end, _ in rows))
    for number, (group, (start, _, count)) in enumerate(zip(groups, rows), 1):
        if start != group[0] or count != len(group):
            raise SubtitleError(f"第 {number} 组的起始编号或条数与源字幕不符")
    return groups


def group_rows(groups):
    return [f"组{number} {ids[0]}-{ids[-1]}，共{len(ids)}条" for number, ids in enumerate(groups, 1)]


def source_window(cues, ids, start, end, size, *, full_context=False):
    def rows(source_ids):
        if full_context:
            return [asdict(cues[source_id]) for source_id in source_ids]
        return [{"id": source_id, "text": cues[source_id].text} for source_id in source_ids]

    return {
        "before": rows(ids[max(0, start - size):start]),
        "selected": rows(ids[start:end]),
        "after": rows(ids[end:end + size]),
    }


def group_context(cues, ids, groups, group_number, size, summary_path=None, *, full_context=False):
    selected = select_groups(groups, (group_number,))
    start = ids.index(selected[0])
    result = source_window(cues, ids, start, start + len(selected), size, full_context=full_context)
    if summary_path is not None and summary_path.exists():
        result.update(scene_context(summary_path, groups, group_number))
    return result


def scene_context(path, groups, group_number):
    overall, scenes = read_summary(path, groups)
    return {
        "overall_summary": overall,
        "scene_summaries": [segment for first, last, segment in scenes
                            if first <= group_number <= last],
    }


def read_summary(path, groups):
    text = read_text(path)
    if not text.strip():
        return "", []
    sections = re.split(r"^【([^【】\n]+)】[ \t]*$", text, flags=re.MULTILINE)
    if len(sections) != 5 or sections[0].strip() or sections[1::2] != ["总体摘要", "场景摘要"]:
        raise SubtitleError(f"{path.name} 须依次包含「【总体摘要】」「【场景摘要】」两个部分")
    overall = sections[2].strip()
    scene_text = sections[4].strip()
    if not scene_text:
        return overall, []
    blocks = list(re.finditer(r"^D[0-9]{2,}[ \t]*$", scene_text, re.MULTILINE))
    if not blocks or scene_text[:blocks[0].start()].strip():
        raise SubtitleError(f"{path.name} 的每段场景摘要须以「D01」格式的编号开始")
    positions = {source_id: number for number, group in enumerate(groups, 1) for source_id in group}
    scenes, seen = [], set()
    for index, match in enumerate(blocks):
        block = scene_text[match.start():blocks[index + 1].start() if index + 1 < len(blocks) else len(scene_text)].strip()
        lines = block.splitlines()
        key = lines[0].strip()
        if key in seen:
            raise SubtitleError(f"{path.name} 的编号 {key} 重复")
        seen.add(key)
        location = f"{path.name} 的 {key}"
        span = SCENE_RANGE.fullmatch(lines[1].strip()) if len(lines) > 1 else None
        if (not span or not (span["first_group"] or span["first_id"])
                or (bool(span["first_group"] and span["first_id"]) != ("｜" in lines[1]))):
            raise SubtitleError(f"{location} 须在编号下一行填写有效的组号或源字幕范围")
        declared = None
        if span["first_group"]:
            declared = (int(span["first_group"]), int(span["last_group"] or span["first_group"]))
            if not 1 <= declared[0] <= declared[1] <= len(groups):
                raise SubtitleError(f"{location} 的组号范围无效")
        expected = None
        if span["first_id"]:
            first_id, last_id = int(span["first_id"]), int(span["last_id"] or span["first_id"])
            if first_id not in positions or last_id not in positions or first_id > last_id:
                raise SubtitleError(f"{location} 的源字幕范围无效")
            first, last = positions[first_id], positions[last_id]
            group_label = str(first) if first == last else f"{first}–{last}"
            source_label = str(first_id) if first_id == last_id else f"{first_id}–{last_id}"
            expected = f"第{group_label}组｜源字幕 {source_label}"
            if declared is not None and declared != (first, last):
                raise SubtitleError(f"{location} 的组号与源字幕范围不符，请改为「{expected}」")
        if expected is None or lines[1].strip() != expected:
            raise SubtitleError(f"{location} 的定位行须使用「第2组｜源字幕 28–37」格式；请补全源字幕范围并运行 summary-format")
        if not "\n".join(lines[2:]).strip():
            raise SubtitleError(f"{location} 的场景摘要正文不能为空")
        scenes.append((first, last, block))
    return overall, scenes


def format_summary(path, groups):
    text = read_text(path)
    positions = {source_id: number for number, group in enumerate(groups, 1) for source_id in group}
    blocks = list(re.finditer(r"^D[0-9]{2,}[ \t]*$", text, re.MULTILINE))
    replacements = []
    for match in blocks:
        line_start = text.find("\n", match.end()) + 1
        line_end = text.find("\n", line_start)
        if line_start == 0 or line_end < 0:
            raise SubtitleError(f"{match.group().strip()} 缺少定位行或正文")
        span = SCENE_RANGE.fullmatch(text[line_start:line_end].strip())
        if not span or not span["first_id"]:
            raise SubtitleError(f"{match.group().strip()} 缺少源字幕范围，请先依据原文补全")
        first_id = int(span["first_id"])
        last_id = int(span["last_id"] or first_id)
        if first_id not in positions or last_id not in positions or first_id > last_id:
            raise SubtitleError(f"{match.group().strip()} 的源字幕范围无效")
        first, last = positions[first_id], positions[last_id]
        group_label = str(first) if first == last else f"{first}–{last}"
        source_label = str(first_id) if first_id == last_id else f"{first_id}–{last_id}"
        replacements.append((line_start, line_end, f"第{group_label}组｜源字幕 {source_label}"))
    for start, end, replacement in reversed(replacements):
        text = text[:start] + replacement + text[end:]
    with TemporaryDirectory(prefix="thai-subtitle-summary-") as directory:
        temporary = Path(directory) / "summary.txt"
        temporary.write_text(text, encoding="utf-8")
        read_summary(temporary, groups)
    write_files((path,), (text,))
    return len(replacements)


def boundary(cues, ids, after_id, size):
    if after_id not in cues or after_id == ids[-1]:
        raise SubtitleError(f"{after_id} 不是有效组尾，组尾之后须有源字幕")
    position = ids.index(after_id) + 1
    result = source_window(cues, ids, position, position, size, full_context=True)
    return {"after_id": after_id, "before": result["before"], "after": result["after"]}


def glossary_rows(path, text, *, strict):
    numbered = list(enumerate((line.strip() for line in text.splitlines()), 1))
    if numbered and "词表" in numbered[0][1] and not GLOSSARY_CATEGORY.fullmatch(numbered[0][1]):
        numbered = numbered[1:]
    known_ids = set()
    for separator, rows in groupby(numbered, key=lambda row: not row[1] or GLOSSARY_CATEGORY.fullmatch(row[1]) is not None):
        block = list(rows)
        if separator:
            continue
        first, key = block[0]
        if not re.fullmatch(r"T[0-9]{2,}", key):
            raise SubtitleError(f"{path.name} 第 {first} 行的词条须以独占一行的「T01」格式编号开始，不加「编号：」")
        if key in known_ids:
            raise SubtitleError(f"{path.name} 第 {first} 行的词条编号 {key} 重复")
        if strict and key != f"T{len(known_ids) + 1:02d}":
            raise SubtitleError(f"{path.name} 第 {first} 行的词条编号须连续，预期 T{len(known_ids) + 1:02d}")
        known_ids.add(key)
        if len(block) < 4 or block[2][1] != "->":
            raise SubtitleError(f"{path.name} 第 {first} 行须按「编号、字幕写法、独占一行的 ->、至少一行译法」排列，内容不能为空")
        sources = block[1][1]
        parts = sources.split(" / ")
        if (not all(part.strip() for part in parts)
                or any("/" in part or "／" in part or part != part.strip() for part in parts)):
            raise SubtitleError(f"{path.name} 第 {block[1][0]} 行的字幕写法须用「 / 」分隔非空写法")
        fields = {"译法": []}
        for number, value in block[3:]:
            if value == "->":
                raise SubtitleError(f"{path.name} 第 {number} 行须填写译文，不能重复填写箭头")
            translation, separator, condition = value.partition("｜")
            if not translation.strip() or (separator and not condition.strip()):
                raise SubtitleError(f"{path.name} 第 {number} 行的译文和适用条件内容不能为空")
            fields["译法"].append([translation.strip(), condition.strip()])
        yield first, sources, fields


def read_glossary(path, *, strict=False, cues=None):
    text = read_text(path)
    entries = {}
    rules = {}
    warnings = []
    source_texts = [unicodedata.normalize("NFC", cue.text) for cue in cues.values()] if cues is not None else None
    for number, sources, fields in glossary_rows(path, text, strict=strict):
        candidates = [tuple(unicodedata.normalize("NFC", value) for value in candidate)
                      for candidate in fields["译法"]]
        if len(set(candidates)) != len(candidates):
            warnings.append(f"第 {number} 行的词条包含重复译法及适用条件")
        signature = tuple(sorted(set(candidates)))
        for source in re.split(r"\s+/\s+", sources):
            term = unicodedata.normalize("NFC", source.replace("【疑似】", "").strip())
            if not term or term.casefold() in {"พี่", "น้อง", "p'", "p’", "nong"}:
                raise SubtitleError(f"{path.name} 第 {number} 行须使用实际专名")
            if source_texts is not None and not any(term in text for text in source_texts):
                raise SubtitleError(f"{path.name} 第 {number} 行的字幕写法「{term}」未在当前源字幕中原样出现")
            translations = entries.setdefault(term, {})
            if translations:
                issue = "重复" if signature in translations else "译法冲突"
                previous_line = translations.get(signature, next(iter(translations.values())))
                location = f"第 {number} 行" if previous_line == number else f"第 {previous_line}、{number} 行"
                warnings.append(f"{location}的「{term}」{issue}")
            translations.setdefault(signature, number)
            term_rules = rules.setdefault(term, [])
            for candidate in signature:
                rule = list(candidate)
                if rule not in term_rules:
                    term_rules.append(rule)
    return {"terms": len(entries), "warnings": warnings}, rules, text


def check_glossary(path, *, strict=False, cues=None):
    report, _, _ = read_glossary(path, strict=strict, cues=cues)
    return report


def read_glossary_history(path):
    if not path.exists():
        return {}
    history = json.loads(read_text(path))
    if not isinstance(history, dict):
        raise SubtitleError(f"{path.name} 的词表记录格式无效")
    for snapshot in history.values():
        if (not isinstance(snapshot, dict) or set(snapshot) != {"source", "terms"}
                or not isinstance(snapshot["source"], str)):
            raise SubtitleError(f"{path.name} 的词表记录格式无效")
        terms = snapshot.get("terms")
        if not isinstance(terms, dict):
            raise SubtitleError(f"{path.name} 的词表记录格式无效")
        for term, candidates in terms.items():
            if (not isinstance(term, str) or not isinstance(candidates, list)
                    or any(not isinstance(row, list) or len(row) != 2
                           or not all(isinstance(value, str) for value in row) for row in candidates)):
                raise SubtitleError(f"{path.name} 的词表记录候选格式无效")
    return history


def glossary_snapshot(cue, rules):
    text = unicodedata.normalize("NFC", cue.text)
    return {"source": sha256(text.encode("utf-8")).hexdigest(),
            "terms": {term: sorted(values) for term, values in rules.items() if term in text}}


def glossary_review(groups, cues, rules, history):
    affected = {}
    for number, group in enumerate(groups, 1):
        source_ids = []
        changes = {}
        for source_id in group:
            previous = history.get(str(source_id))
            if previous is None:
                continue
            current = glossary_snapshot(cues[source_id], rules)
            if previous["source"] != current["source"] or previous == current:
                continue
            source_ids.append(source_id)
            before, after = previous["terms"], current["terms"]
            for term in sorted(before.keys() | after.keys()):
                if before.get(term) != after.get(term):
                    changes[term] = {"thai": term, "before": before.get(term, []), "after": after.get(term, [])}
        if source_ids:
            affected[number] = {"group": number, "source_ids": source_ids, "terms": list(changes.values())}
    return affected


def coverage_details(ids):
    if len(ids) <= 8:
        return str(ids)

    ranges = []
    for _, run in groupby(enumerate(ids), key=lambda item: item[1] - item[0]):
        if len(ranges) == 6:
            return f"{len(ids)} 条（范围 {ids[0]}–{ids[-1]}，例如 {', '.join(ranges)}）"
        consecutive = [source_id for _, source_id in run]
        first, last = consecutive[0], consecutive[-1]
        ranges.append(str(first) if first == last else f"{first}–{last}")
    return f"{len(ids)} 条（源编号 {', '.join(ranges)}）"


def require_coverage(label, actual, expected):
    counts = Counter(iter(actual))
    expected_ids = set(expected)
    missing = sorted(expected_ids - counts.keys())
    extra = sorted(counts.keys() - expected_ids)
    duplicate = sorted(source_id for source_id, count in counts.items() if count > 1)
    differences = (("缺少", missing), ("超出范围", extra), ("重复", duplicate))
    problems = [f"{name} {coverage_details(values)}" for name, values in differences if values]
    if problems:
        raise SubtitleError(f"{label}覆盖错误，" + "；".join(problems))


def text_field(value, label, *, allow_empty=False):
    if not isinstance(value, str):
        raise SubtitleError(f"{label}须为字符串")
    value = value.strip()
    if not value and not allow_empty:
        raise SubtitleError(f"{label}为空")
    if value and ("\r" in value or any(not line.strip() for line in value.split("\n"))):
        raise SubtitleError(f"{label}含无效换行或空白行")
    return value


def check_source_chunks(clauses, source_text, label):
    if not isinstance(clauses, (list, tuple)) or not clauses:
        raise SubtitleError(f"{label}须提供 source_chunks 分句数组")
    if any(not isinstance(clause, (list, tuple)) or not clause for clause in clauses):
        raise SubtitleError(f"{label}的每个分句须提供非空语块数组")
    clauses = tuple(tuple(text_field(chunk, label) for chunk in clause) for clause in clauses)
    chunks = [chunk for clause in clauses for chunk in clause]
    if any("\n" in chunk for chunk in chunks):
        raise SubtitleError(f"{label}的泰语语块须逐块提交")
    if "".join("".join(chunks).split()) != "".join(source_text.split()):
        raise SubtitleError(f"{label}的泰语语块须完整保留源文和原顺序")
    return clauses


def read_clause_line(text, label):
    matches = list(CLAUSE.finditer(text))
    if "\n" in text or not matches or CLAUSE.sub("", text).strip():
        raise SubtitleError(f"{label}须用「〈 〉」包住每个分句，并在分句内用「/」分隔语块")
    clauses = []
    for match in matches:
        chunks = [""]
        for part in re.split(r"(\\[\\/〈〉]|/)", match[1]):
            if part == "/":
                chunks.append("")
            else:
                chunks[-1] += part[1:] if part.startswith("\\") else part
        clauses.append(tuple(text_field(chunk, label) for chunk in chunks))
    return tuple(clauses)


def render_clause_line(clauses):
    def escape(chunk):
        return re.sub(r"[\\/〈〉]", lambda match: "\\" + match[0], chunk)

    return " ".join("〈" + "/".join(escape(chunk) for chunk in clause) + "〉" for clause in clauses)


def format_gloss_clauses(text, source_chunks, label):
    clauses = read_clause_line(text, label)
    if len(clauses) != len(source_chunks):
        raise SubtitleError(f"{label}的泰语和中文须使用相同的分句边界")
    return render_clause_line(clauses)


def parse_batch(value, ids, quick=False, source_texts=None):
    required = ("free",) if quick else ("literal", "free")
    if not isinstance(value, dict) or not all(isinstance(value.get(key), list) for key in required):
        raise SubtitleError("译文 JSON 须包含 " + " 和 ".join(required) + " 数组")

    literals = {}
    for row in (() if quick else value["literal"]):
        if not isinstance(row, dict) or type(row.get("source_id")) is not int:
            raise SubtitleError("每条语块对照须提供整数 source_id")
        source_id = row["source_id"]
        if source_id in literals:
            raise SubtitleError(f"语块对照覆盖重复，源字幕 {source_id}")
        label = f"源字幕 {source_id} 的语块对照"
        if row.keys() - {"source_id", "source_chunks", "text"}:
            raise SubtitleError(f"{label}只接受 source_id、source_chunks、text；解释说明须放在对应正式译文下方，以「待复核：」开头")
        text = text_field(row.get("text"), label)
        if any(line.startswith("说明：") for line in text.splitlines()):
            raise SubtitleError(f"源字幕 {source_id} 的补充说明须放在对应正式译文下方，以「待复核：」开头，不能写入语块对照正文")
        if source_texts is None or source_id not in source_texts:
            raise SubtitleError(f"{label}缺少对应的源字幕")
        source_chunks = check_source_chunks(row.get("source_chunks"), source_texts[source_id], label)
        text = format_gloss_clauses(text, source_chunks, label)
        literals[source_id] = Literal(
            text,
            source_chunks,
        )

    free = []
    for row in value["free"]:
        source_ids = row.get("source_ids") if isinstance(row, dict) else None
        if (not isinstance(source_ids, list) or not source_ids
                or any(type(source_id) is not int for source_id in source_ids)):
            raise SubtitleError("每条翻译须提供至少含一个整数的 source_ids 数组")
        raw = row.get("text")
        if isinstance(raw, str):
            raw = format_working_draft(raw)
        text = text_field(raw, f"源字幕 {source_ids} 的翻译")
        if len(source_ids) != 1:
            raise SubtitleError(f"源字幕 {source_ids} 须逐条提交，保留原切分")
        body, notes = split_review(text)
        if any(not review_content(note) for note in notes):
            raise SubtitleError(f"源字幕 {source_ids} 的复核建议须在正文下方逐行标记")
        if CONTINUATION in body.removesuffix(CONTINUATION):
            raise SubtitleError(f"源字幕 {source_ids} 的标记位置无效")
        validate_continuation_polish(body.endswith(CONTINUATION), notes, source_ids)
        if any(polish_content(note) is not None for note in notes):
            raise SubtitleError("请先保存译文和 [接]，再用 polish-range 获取范围，通过 annotate 提交续接润色")
        if not playback_text(text):
            raise SubtitleError(f"源字幕 {source_ids} 去掉工作稿标记后没有翻译正文")
        free.append(Free(tuple(source_ids), text))

    if quick:
        literals = {source_id: Literal("占位") for source_id in ids}
    else:
        require_coverage("语块对照", literals, ids)
    actual = covered_ids(free)
    require_coverage("翻译", actual, ids)
    if actual != ids:
        raise SubtitleError("翻译的源编号须按当组源字幕顺序排列")
    return literals, free


def split_review(text):
    lines = text.rstrip().split("\n")
    first = next((i for i, line in enumerate(lines) if line.startswith(REVIEW_PREFIX)), len(lines))
    return "\n".join(lines[:first]), lines[first:]


def review_content(line):
    return line[len(REVIEW_PREFIX):].strip() if line.startswith(REVIEW_PREFIX) else None


def polish_content(line):
    text = review_content(line) or ""
    if text.startswith("〈" + POLISH_LABEL):
        return text[1 + len(POLISH_LABEL):].removesuffix("〉").strip()
    if text.startswith(POLISH_LABEL):
        raise SubtitleError("续接润色须使用「待复核：〈续接润色：建议译法〉」")
    return None


def validate_continuation_polish(continuation, notes, source_ids):
    suggestions = [text for note in notes if (text := polish_content(note)) is not None]
    if len(suggestions) > 1 or any(not suggestion for suggestion in suggestions):
        raise SubtitleError(f"源字幕 {source_ids} 的续接润色如需填写，须为一行非空说明")
    if not continuation and suggestions:
        raise SubtitleError(f"源字幕 {source_ids} 未标 [接]，请移除续接润色说明")


def validate_range_end(free, last_id):
    for entry in free:
        if last_id in entry.ids and split_review(entry.text)[0].endswith(CONTINUATION):
            raise SubtitleError("待译范围的最后一条不能标为接下条，请移除末条 [接] 及对应的续接润色说明")


def phrase_breaks(text, names):
    """只返回断句空白；词表中的固定称呼和连续罗马字姓名内部不切分。"""
    protected = []
    for name in names:
        if any(char.isspace() for char in name):
            protected.extend((match.start(), match.end()) for match in re.finditer(re.escape(name), text))
    protected.extend((match.start(), match.end()) for match in re.finditer(
        r"[A-Za-z][A-Za-z'’.-]*(?:[ \t]+[A-Za-z][A-Za-z'’.-]*)+", text))
    return [match for match in re.finditer(r"\s+", text)
            if not any(start < match.start() and match.end() < end for start, end in protected)]


def continuation_range(free, source_ids, after_id, names=()):
    """根据已保存译稿提取一个接缝的润色范围；是否续接由会话判断。"""
    entries = {entry.ids[0]: entry for entry in free}
    if after_id not in entries or after_id not in source_ids:
        raise SubtitleError("润色起点须为已有译文的源编号")
    position = source_ids.index(after_id)
    if position + 1 >= len(source_ids):
        raise SubtitleError("待译范围的最后一条没有可续接字幕")
    bodies = {key: format_free_spacing(split_review(entry.text)[0].removesuffix(CONTINUATION))
              for key, entry in entries.items()}
    left = bodies[after_id]
    breaks = phrase_breaks(left, names)
    start = breaks[-1].end() if breaks else 0
    segments = [{"source_id": after_id, "text": left[start:]}]
    used = [after_id]
    excluded_after = ""
    for next_id in source_ids[position + 1:]:
        if next_id not in entries:
            raise SubtitleError(f"源字幕 {next_id} 尚无译文，请先保存相邻组")
        right = bodies[next_id]
        breaks = phrase_breaks(right, names)
        end = breaks[0].start() if breaks else len(right)
        segments.append({"source_id": next_id, "text": right[:end]})
        used.append(next_id)
        excluded_after = right[end:].lstrip()
        if breaks or not split_review(entries[next_id].text)[0].endswith(CONTINUATION):
            break
    else:
        raise SubtitleError("续接链未结束，请先核对范围末尾的 [接]")
    before = left[:start].rstrip()
    result = {"source_id": after_id, "segments": segments,
              "original_text": "".join(segment["text"] for segment in segments),
              "excluded_before": before, "excluded_after": excluded_after}
    result["scope"] = translation_fingerprint((result, [(key, bodies[key]) for key in used]))
    return result


def format_free_spacing(text):
    body, notes = split_review(text)
    marker = CONTINUATION if body.endswith(CONTINUATION) else ""
    lines = (FREE_PAUSE.sub(" ", line).strip() for line in body.removesuffix(marker).split("\n"))
    body = "\n".join(line for line in lines if line)
    return "\n".join([body + marker, *notes])


def format_polish(suggestion):
    return re.sub(r"[，。 \t]+", " ", suggestion).strip()


def polish_line(suggestion):
    return f"{REVIEW_PREFIX}〈{POLISH_LABEL}{format_polish(suggestion)}〉"


def format_review_note(note):
    suggestion = polish_content(note)
    return polish_line(suggestion) if suggestion is not None else REVIEW_PREFIX + review_content(note)


def format_working_draft(text):
    lines = (line.strip() for line in text.replace("\r\n", "\n").split("\n"))
    text = "\n".join(line for line in lines if line)
    marker = re.search(re.escape(REVIEW_PREFIX), text)
    if marker:
        text = f"{text[:marker.start()].rstrip()}\n{text[marker.start():]}"
    body, notes = split_review(format_free_spacing(text))
    notes = [format_review_note(note) if note.startswith(REVIEW_PREFIX) else note for note in notes]
    return "\n".join([body, *notes])


def playback_text(text):
    body, _ = split_review(text)
    body = REVIEW_MARKS.sub("", body.removesuffix(CONTINUATION))
    return format_free_spacing(body).strip()


def has_han_latin_space(text):
    text = unicodedata.normalize("NFC", text)
    for space in INLINE_SPACE.finditer(text):
        names = (unicodedata.name(text[space.start() - 1], ""),
                 unicodedata.name(text[space.end()], ""))
        if (any(name.startswith(("CJK UNIFIED IDEOGRAPH-", "CJK COMPATIBILITY IDEOGRAPH-",
                                 "IDEOGRAPHIC NUMBER ZERO")) for name in names)
                and any(name.startswith(("LATIN ", "FULLWIDTH LATIN ")) for name in names)):
            return True
    return False


def covered_ids(free):
    return tuple(source_id for entry in free for source_id in entry.ids)


def free_timecode(ids, cues):
    return cues[ids[0]].timecode


def parse_literal(raw, cues):
    lines = raw.strip("\n").split("\n")
    literals = {}
    position = 0
    while position < len(lines):
        if len(lines) - position < 4 or not NUMBER.fullmatch(lines[position]):
            raise SubtitleError("语块对照稿含缺少编号、时间码、原文或中文对照的条目")
        source_id = int(lines[position])
        if source_id in literals:
            raise SubtitleError(f"语块对照稿的源编号 {source_id} 重复")
        cue = cues.get(source_id)
        if cue is None or lines[position + 1] != cue.timecode:
            raise SubtitleError(f"语块对照稿 {source_id} 的源编号或时间码与源字幕不符")
        source_start = position + 2
        label = f"语块对照稿 {source_id}"
        clauses = read_clause_line(lines[source_start], label)
        source_chunks = check_source_chunks(clauses, cue.text, label)
        start = source_start + 1
        position = start
        while position + 1 < len(lines):
            if NUMBER.fullmatch(lines[position]) and TIMECODE.fullmatch(lines[position + 1]):
                break
            position += 1
        else:
            position = len(lines)
        endings = [i for i in range(start, position) if lines[i].startswith("说明：")]
        if endings:
            raise SubtitleError(f"语块对照稿 {source_id} 不接受「说明：」字段；解释说明须放在对应正式译文下方，以「待复核：」开头")
        translation = "\n".join(lines[start:position])
        text = text_field(translation, f"源字幕 {source_id} 的语块对照")
        literals[source_id] = Literal(
            format_gloss_clauses(text, source_chunks, f"语块对照稿 {source_id}"),
            source_chunks,
        )
    return literals


def parse_free(raw):
    blocks = []
    for position, block in enumerate(raw.removesuffix("\n").split("\n\n"), 1):
        lines = block.split("\n")
        if len(lines) < 3 or not NUMBER.fullmatch(lines[0]) or any(not line.strip() for line in lines[2:]):
            raise SubtitleError(f"翻译稿第 {position} 条的编号、时间码、正文或空行格式无效")
        match = TIMECODE.fullmatch(lines[1])
        if match is None or time_value(match[1]) > time_value(match[2]):
            raise SubtitleError(f"翻译稿第 {position} 条的时间码无效")
        text = "\n".join(lines[2:])
        body, notes = split_review(text)
        if any(not line.startswith(REVIEW_PREFIX) for line in notes):
            raise SubtitleError(f"翻译稿第 {position} 条的复核建议须放在正文下方并逐行标记")
        if THAI.search(body):
            raise SubtitleError(f"翻译稿第 {position} 条含残留泰文")
        validate_continuation_polish(body.endswith(CONTINUATION), notes, (position,))
        blocks.append(FreeBlock(int(lines[0]), lines[1], text))
    return blocks


def recover_free(blocks, literal_ids, cues):
    if any(block.number != position for position, block in enumerate(blocks, 1)):
        raise SubtitleError("翻译稿的编号须从 1 连续排列")
    if len(blocks) != len(literal_ids):
        raise SubtitleError("翻译稿须与源字幕逐条对应，保留原切分")
    result = []
    for position, (block, source_id) in enumerate(zip(blocks, literal_ids), 1):
        if block.timecode != cues[source_id].timecode:
            raise SubtitleError(f"翻译稿第 {position} 条无法唯一对应源字幕，请核对时间码和顺序")
        result.append(Free((source_id,), block.text))
    return result


def render(literals, free, cues, *, quick=False):
    literal_blocks = []
    for source_id in (() if quick else covered_ids(free)):
        cue, entry = cues[source_id], literals[source_id]
        source_text = render_clause_line(entry.source_chunks)
        block = f"{source_id}\n{cue.timecode}\n{source_text}\n{entry.text}"
        literal_blocks.append(block)

    free_blocks = []
    for number, entry in enumerate(free, 1):
        lines = [str(number), free_timecode(entry.ids, cues)]
        lines.append(entry.text)
        free_blocks.append("\n".join(lines))
    source_reference = json.dumps(covered_ids(free)) if quick else "\n\n".join(literal_blocks) + "\n"
    return source_reference, "\n\n".join(free_blocks) + "\n"


def retime_end(timecode, end):
    match = TIMECODE.fullmatch(timecode)
    return timecode[:match.start(2)] + end + timecode[match.end(2):]


def overlap_detail(source_ids, next_source_ids, start, end, adjusted_end):
    return {"source_ids": source_ids, "next_source_ids": next_source_ids,
            "before_duration_ms": end - start, "after_duration_ms": adjusted_end - start}


def overlap_report(detected, fixed, remaining, include_fixed):
    report = {"detected": detected, "fixed": len(fixed), "remaining": len(remaining)}
    if remaining:
        report["remaining_details"] = remaining
    if include_fixed:
        report["fixed_details"] = fixed
    return report


def correct_source_timeline(cues, *, include_fixed=False):
    ordered = sorted(cues.values(), key=lambda cue: time_value(cue.start))
    overlaps = []
    for index, (cue, following) in enumerate(zip(ordered, ordered[1:])):
        end = time_value(cue.end)
        offset = end - time_value(following.start)
        if offset <= 0:
            continue
        staggered = index + 2 < len(ordered) and end == time_value(ordered[index + 2].start)
        overlaps.append((cue, following, offset, staggered))
    if not overlaps:
        return cues, None

    candidates = [row for row in overlaps if time_value(row[0].start) < time_value(row[1].start)]
    threshold = max(2, len(candidates) // 2 + 1)
    offsets = Counter(offset for _, _, offset, _ in candidates)
    staggered_pattern = sum(staggered for _, _, _, staggered in candidates) >= threshold
    corrections = {
        cue.id: replace(cue, end=following.start, timecode=retime_end(cue.timecode, following.start))
        for cue, following, offset, staggered in candidates
        if offsets[offset] >= threshold or (staggered_pattern and staggered)
    }
    effective = {**cues, **corrections} if corrections else cues
    fixed, remaining = [], []
    for cue, following, _, _ in overlaps:
        detail = overlap_detail((cue.id,), (following.id,), time_value(cue.start),
                                time_value(cue.end), time_value(effective[cue.id].end))
        (fixed if cue.id in corrections else remaining).append(detail)
    report = overlap_report(bool(corrections), fixed, remaining, include_fixed)
    return effective, {"mode": "corrected" if corrections else "original", **report}


def save_corrected_source(path, cues):
    check_output_paths((path,))
    blocks = (f"{cue.id}\n{cue.timecode}\n{cue.text}" for cue in cues.values())
    content = "\n\n".join(blocks) + "\n"
    if not path.is_file() or read_text(path) != content:
        write_files((path,), (content,))


def correct_rolling_text(cues):
    """连续两次出现带入上一条行尾的模式时，仅保留下一条新增的整行。"""
    candidates = []
    for previous, current in zip(cues.values(), tuple(cues.values())[1:]):
        before = [line.strip() for line in previous.text.split("\n")]
        current_lines = current.text.split("\n")
        after = [line.strip() for line in current_lines]
        size = next((n for n in range(min(len(before), len(after)), 0, -1)
                     if before[-n:] == after[:n]), 0)
        if 0 < size < len(after) and time_value(previous.start) < time_value(current.start):
            candidates.append((current.id, size, "\n".join(current_lines[size:])))
        else:
            candidates.append(None)

    changes = {}
    removed = {}
    for is_candidate, run in groupby(candidates, key=lambda item: item is not None):
        if not is_candidate:
            continue
        segment = list(run)
        if len(segment) < 2:
            continue
        for source_id, count, text in segment:
            changes[source_id] = replace(cues[source_id], text=text)
            removed[source_id] = count
    return ({**cues, **changes} if changes else cues), removed


def render_final(free, cues, *, repair_overlaps):
    pending_ids = [source_id for entry in free if "【译文待补】" in split_review(entry.text)[0] for source_id in entry.ids]
    if pending_ids:
        raise SubtitleError(
            f"源字幕 {', '.join(map(str, pending_ids))} 含【译文待补】，请结合前后文补译并保存后重新运行 qa"
        )
    source_order = {source_id: position for position, source_id in enumerate(cues)}

    def playback_order(entry):
        source_id = entry.ids[0]
        return time_value(cues[source_id].start), source_order[source_id]

    ordered = sorted(free, key=playback_order)
    blocks = []
    warnings = []
    fixed, remaining = [], []
    for number, entry in enumerate(ordered, 1):
        text = playback_text(entry.text)
        if not text:
            raise SubtitleError(f"源字幕 {', '.join(map(str, entry.ids))} 去掉审校标记后没有翻译正文")
        timecode = free_timecode(entry.ids, cues)
        if number < len(ordered):
            next_entry = ordered[number]
            next_start = cues[next_entry.ids[0]].start
            next_ms = time_value(next_start)
            end_ms = time_value(cues[entry.ids[-1]].end)
            if next_ms < end_ms:
                start_ms = time_value(cues[entry.ids[0]].start)
                if repair_overlaps and next_ms > start_ms:
                    timecode = retime_end(timecode, next_start)
                    fixed.append(overlap_detail(entry.ids, next_entry.ids, start_ms, end_ms, next_ms))
                else:
                    remaining.append(overlap_detail(entry.ids, next_entry.ids, start_ms, end_ms, end_ms))
        details = {"source_ids": entry.ids, "timecode": timecode, "text": text}
        if has_han_latin_space(text):
            warnings.append({**details, "type": "han_latin_space"})
        blocks.append("\n".join([str(number), timecode, text]))
    return "\n\n".join(blocks) + "\n", fixed, remaining, warnings


def check_pair(literal_text, free_text, cues, groups, quick=False):
    if quick:
        source_ids = json.loads(literal_text)
        if (not isinstance(source_ids, list) or any(type(i) is not int or i not in cues for i in source_ids)
                or len(source_ids) != len(set(source_ids))):
            raise SubtitleError("翻译源编号记录无效")
        literals = {source_id: Literal("占位") for source_id in source_ids}
    else:
        literals = parse_literal(literal_text, cues)
    free = recover_free(parse_free(free_text), tuple(literals), cues)
    offsets = {source_id: position for position, source_id in enumerate(literals)}
    for number, group in enumerate(groups, 1):
        order = [offsets[source_id] for source_id in group if source_id in offsets]
        if order != sorted(order):
            raise SubtitleError(f"第 {number} 组的译稿条目未按源字幕顺序排列")
    return literals, free


def read_pair(paths, cues, groups, quick=False):
    present = tuple(path.exists() for path in paths)
    if not any(present):
        return {}, []
    if not all(present):
        raise SubtitleError("语块对照与翻译须成对存在，无法核对已有译稿")
    return check_pair(*(read_text(path) for path in paths), cues, groups, quick=quick)


def body_snapshot(literals, free, *, quick=False):
    snapshot = {}
    for entry in free:
        source_id = entry.ids[0]
        body = split_review(entry.text)[0].removesuffix(CONTINUATION)
        body = format_free_spacing(unicodedata.normalize("NFC", body))
        literal = None
        if not quick:
            reference = literals[source_id]
            literal = translation_fingerprint((
                reference.source_chunks,
                read_clause_line(reference.text.replace(CONTINUATION, ""), f"源字幕 {source_id} 的语块对照"),
            ))
        snapshot[str(source_id)] = {"free": sha256(body.encode("utf-8")).hexdigest(), "literal": literal}
    return snapshot


def decode_body_baseline(data):
    if (not isinstance(data, dict) or set(data) != {"version", "entries"}
            or type(data["version"]) is not int or data["version"] != 1
            or not isinstance(data["entries"], dict)):
        raise SubtitleError(INVALID_BODY_BASELINE)
    for source_id, entry in data["entries"].items():
        if (not isinstance(source_id, str) or not NUMBER.fullmatch(source_id)
                or not isinstance(entry, dict) or set(entry) != {"free", "literal"}
                or not isinstance(entry["free"], str) or not re.fullmatch(r"[0-9a-f]{64}", entry["free"])
                or (entry["literal"] is not None and (not isinstance(entry["literal"], str)
                    or not re.fullmatch(r"[0-9a-f]{64}", entry["literal"])) )):
            raise SubtitleError(INVALID_BODY_BASELINE)
    return data["entries"]


def read_body_baseline(path):
    check_output_paths((path,))
    if not path.exists():
        return {}
    try:
        data = json.loads(read_text(path))
    except json.JSONDecodeError as error:
        raise SubtitleError(INVALID_BODY_BASELINE) from error
    return decode_body_baseline(data)


def require_body_baseline(baseline, literals, free, *, quick=False, required_ids=None):
    current = body_snapshot(literals, free, quick=quick)
    required = set(current) if required_ids is None else {str(source_id) for source_id in required_ids}
    missing = sorted((int(key) for key in required if key not in baseline or key not in current))
    if missing:
        raise SubtitleError(
            f"源字幕 {coverage_details(missing)} 缺少可信正文基准，请检查对应的 write 写入记录；"
            "复核和验收不会自动补建基准"
        )
    problems = []
    for field, label in (("free", "正式译文"), ("literal", "语块对照")):
        changed = sorted(int(key) for key in required if baseline[key][field] != current[key][field])
        if changed:
            problems.append(f"{label}正文已变化，源字幕 {coverage_details(changed)}")
    if problems:
        raise SubtitleError(
            "；".join(problems) + "。复核只能通过 annotate 写说明或调整格式及 [接]；"
            "保留当前文件，不自动回滚。用户明确要求修订时使用 write --replace"
        )


def combine_batch(literals, free, new_literals, new_free, ids, replace):
    overlap = set(literals).intersection(ids)
    if not overlap:
        return {**literals, **new_literals}, [*free, *new_free]

    indexes = [position for position, entry in enumerate(free) if overlap.intersection(entry.ids)]
    old_entries = [free[position] for position in indexes]
    same_free = old_entries == new_free
    if same_free and all(literals.get(key) == entry for key, entry in new_literals.items()):
        return literals, free
    if not replace:
        raise SubtitleError("当组已有不同译文。重翻时请使用 --replace 更新当组")
    retained = [entry for entry in free if not overlap.intersection(entry.ids)]
    retained[indexes[0]:indexes[0]] = new_free
    return {**literals, **new_literals}, retained


@contextmanager
def lock_directory(path):
    # 锁文件保留在原处，避免删除后并发进程锁住不同文件。
    lock = path / ".thai-subtitle.lock"
    if lock.is_symlink():
        raise SubtitleError(f"无法使用锁文件 {lock}")
    descriptor = os.open(lock, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise SubtitleError(f"无法使用锁文件 {lock}")
        if os.fstat(descriptor).st_size == 0:
            os.write(descriptor, b"\0")
        os.lseek(descriptor, 0, os.SEEK_SET)
        if os.name == "nt":
            # LK_LOCK 有限等待；超时或拒绝访问时停止，不跳过写入保护。
            msvcrt.locking(descriptor, msvcrt.LK_LOCK, 1)
        else:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        os.close(descriptor)


def prepare_output_directory(directory):
    if directory.is_symlink() or (directory.exists() and not directory.is_dir()):
        raise SubtitleError(f"无法使用成果文件夹 {directory}")
    directory.mkdir(exist_ok=True)


def check_output_paths(paths):
    for path in paths:
        if path.is_symlink() or (path.exists() and not path.is_file()):
            raise SubtitleError(f"无法写入普通文件 {path}")


def write_files(paths, contents):
    check_output_paths(paths)
    staged = []
    try:
        for path, content in zip(paths, contents):
            with NamedTemporaryFile(dir=path.parent, prefix=f".{path.stem}.", delete=False) as handle:
                staged.append(Path(handle.name))
                if path.exists() and hasattr(os, "fchmod"):
                    os.fchmod(handle.fileno(), path.stat().st_mode & 0o777)
                handle.write(content.encode("utf-8"))
                handle.flush()
                os.fsync(handle.fileno())
        for temporary, path in zip(staged, paths):
            os.replace(temporary, path)
    finally:
        for temporary in staged:
            temporary.unlink(missing_ok=True)


def decode_plan(raw):
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise SubtitleError("翻译计划格式无效")
    selected, pending = data.get("selected"), data.get("pending")
    for items in (selected, pending):
        if not isinstance(items, list) or any(type(number) is not int for number in items):
            raise SubtitleError("翻译计划中的组号无效")
    fingerprint, redo = data.get("fingerprint"), data.get("redo")
    pending_set = set(pending)
    if (not selected or len(set(selected)) != len(selected)
            or pending != [number for number in selected if number in pending_set]
            or not isinstance(fingerprint, str) or type(redo) is not bool):
        raise SubtitleError("翻译计划中的范围或进度无效")
    return TranslationPlan(fingerprint, tuple(selected), tuple(pending), redo)


def recover_write(journal, paths, cues, groups, plan_path, history_path, baseline_path, quick=False):
    if journal.exists():
        contents = json.loads(read_text(journal))
        history = None
        if not isinstance(contents, dict):
            raise SubtitleError(f"分组翻译的写入记录格式无效：{journal}")
        history = contents.get("glossary_history")
        baseline = contents.get("body_baseline")
        contents = contents.get("drafts")
        if not isinstance(history, dict):
            raise SubtitleError(f"无法读取上次未完成的词表记录：{journal}")
        lengths = (2, 3)
        if not isinstance(contents, list) or len(contents) not in lengths or not all(isinstance(x, str) for x in contents):
            raise SubtitleError(f"无法读取上次未完成的写入：{journal}")
        literals, free = check_pair(*contents[:2], cues, groups, quick=quick)
        entries = decode_body_baseline(baseline)
        require_body_baseline(entries, literals, free, quick=quick)
        if len(contents) == 3:
            decode_plan(contents[2])
            paths = (*paths, plan_path)
        if history_path is not None:
            paths = (*paths, history_path)
            contents.append(json.dumps(history, ensure_ascii=False))
        paths = (*paths, baseline_path)
        contents.append(json.dumps({"version": 1, "entries": entries}, ensure_ascii=False))
        write_files(paths, contents)
        journal.unlink()


def translation_fingerprint(inputs):
    return sha256(json.dumps(inputs, ensure_ascii=False).encode("utf-8")).hexdigest()


def create_plan(args, fingerprint, plan_path, paths, cues, groups, reviews, history):
    requested = tuple(range(1, len(groups) + 1)) if args.groups == "all" else args.groups
    select_groups(groups, requested)
    previous = decode_plan(read_text(plan_path)) if plan_path.exists() else None
    changed_inputs = previous is not None and previous.fingerprint != fingerprint
    if (previous is not None and not changed_inputs and previous.selected == requested
            and previous.redo == args.replace and (previous.pending or not args.replace)
            and not set(previous.saved_groups()).intersection(reviews)):
        return previous, []

    literals, _ = read_pair(paths, cues, groups, quick=args.mode == "quick")
    pending = []
    missing_baseline = []
    for number in requested:
        source_ids = set(groups[number - 1])
        existing = source_ids.intersection(literals)
        if args.replace or not existing or number in reviews:
            pending.append(number)
        elif existing != source_ids:
            raise SubtitleError(f"第 {number} 组已有部分译文。需要重翻时，请使用 plan --replace")
        if args.mode != "quick" and changed_inputs and any(str(source_id) not in history for source_id in existing):
            missing_baseline.append(number)
    plan = TranslationPlan(fingerprint, requested, tuple(pending), args.replace)
    write_files((plan_path,), (json.dumps(asdict(plan), ensure_ascii=False),))
    return plan, missing_baseline


def require_planned_groups(literals, groups, requested):
    expected = set(select_groups(groups, requested))
    require_coverage("计划中的译稿", (source_id for source_id in literals if source_id in expected), expected)
    return expected


class Preflight:
    """登记分组模式已核对的源字幕及资料版本。"""

    KEYS = ("groups", "glossary", "summary")

    def __init__(self, path, source_hash, ids, resources, *, source_path, cues, text_revision=None, restart=False):
        self.path, self.source_hash, self.ids, self.paths = path, source_hash, ids, resources
        self.source_path = source_path
        self.parsed_version = text_revision or source_hash
        self.cues = cues
        data = json.loads(read_text(path)) if path.exists() and not restart else None
        if data is not None:
            if (not isinstance(data, dict)
                    or not isinstance(data.get("source_hash"), str)
                    or set(data) != {"source_hash", "reviewed", "parsed_source", "presented", "loaded"}
                    or not isinstance(data["parsed_source"], (str, type(None)))):
                raise SubtitleError("译前状态文件格式无效，请用 prepare --restart 重新检测")
            for key in ("reviewed", "presented", "loaded"):
                record = data[key]
                if record is not None and (not isinstance(record, dict)
                        or (set(record) != set(self.KEYS) if key != "loaded" else not set(record) <= set(self.KEYS))
                        or not all(isinstance(value, str) for value in record.values())):
                    raise SubtitleError("译前状态文件中的资料记录无效，请用 prepare --restart 重新检测")
        if data is None or data["source_hash"] != source_hash:
            data = {"source_hash": source_hash, "reviewed": None, "parsed_source": None,
                    "presented": None, "loaded": {}}
        self.data = data
        self.status()

    def save(self):
        content = json.dumps(self.data, ensure_ascii=False, sort_keys=True)
        if not self.path.exists() or read_text(self.path) != content:
            write_files((self.path,), (content,))

    def inspect(self, *, strict_glossary=False):
        resources, versions, groups = {}, {}, None
        for key in self.KEYS:
            path = self.paths[key]
            valid, reason, digest = False, "文件缺失", None
            if path.is_symlink() or (path.exists() and not path.is_file()):
                reason = "不是普通文件"
            elif path.is_file():
                digest = sha256(path.read_bytes()).hexdigest()
                try:
                    if key == "groups":
                        groups = read_groups(path, self.ids)
                    elif key == "glossary":
                        report = check_glossary(path, strict=strict_glossary, cues=self.cues)
                        if report["warnings"]:
                            raise SubtitleError("；".join(report["warnings"]))
                    else:
                        if groups is None:
                            raise SubtitleError("缺少有效分组，无法核对摘要范围")
                        read_summary(path, groups)
                    if sha256(path.read_bytes()).hexdigest() != digest:
                        raise SubtitleError("资料检测期间发生变化，请重新运行 prepare")
                    valid, reason = True, "结构校验通过"
                except (OSError, ValueError) as error:
                    reason = str(error)
            versions[key] = digest
            resources[key] = {"path": str(path), "exists": digest is not None,
                              "valid": valid, "reason": reason}
        return resources, versions

    def status(self):
        if sha256(self.source_path.read_bytes()).hexdigest() != self.source_hash:
            raise SubtitleError("源字幕检测期间发生变化，请重新运行 prepare")
        resources, versions = self.inspect()
        reviewed = (self.data["presented"] is None and self.data["reviewed"] == versions
                    and self.data["parsed_source"] == self.parsed_version)
        invalid = [key for key in self.KEYS if not resources[key]["valid"]]
        stage = "generate" if invalid else ("ready" if reviewed else "review")
        old = self.data["presented"] or self.data["reviewed"]
        changed = [key for key in self.KEYS if old is not None and old[key] != versions[key]]
        return {"stage": stage, "next_action": {"generate": "generate",
                "review": "sync_and_review", "ready": "translate"}[stage],
                "resources": resources, "versions": versions, "generate": invalid,
                "changed": changed,
                "summary_sync_required": bool(set(changed).intersection(("groups", "glossary")))}

    def load_changes(self):
        status = self.status()
        loaded = dict(self.data["loaded"] or {})
        contents = {}
        for key in self.KEYS:
            if status["resources"][key]["valid"] and loaded.get(key) != status["versions"][key]:
                raw = self.paths[key].read_bytes()
                if sha256(raw).hexdigest() != status["versions"][key]:
                    raise SubtitleError("资料读取期间发生变化，请重新运行 prepare")
                contents[key] = raw.decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
                loaded[key] = status["versions"][key]
        self.data["loaded"] = loaded
        self.save()
        return {**status, "changed_contents": contents}

    def mark_read(self):
        self.data["parsed_source"] = self.parsed_version
        self.save()

    def review(self, *, present=False, summary_synced=False):
        if self.data["parsed_source"] != self.parsed_version:
            raise SubtitleError("请先运行 parse 完整读取当前源字幕，再核对词表和摘要")
        resources, versions = self.inspect(strict_glossary=self.data["reviewed"] is None)
        errors = [row["reason"] for row in resources.values() if not row["valid"]]
        if errors:
            raise SubtitleError("译前资料校验未通过：" + "；".join(errors))
        if present:
            self.data["presented"] = versions
            self.data["loaded"] = versions
            self.save()
            return self.status()
        old = self.data["presented"] or self.data["reviewed"]
        if old is None:
            raise SubtitleError("缺少提供确认时的资料指纹，请先用 review --present 登记，再请用户确认")
        changed = [key for key in self.KEYS if old[key] != versions[key]]
        loaded = self.data["loaded"] or {}
        if any(loaded.get(key) != versions[key] for key in changed if key != "summary" or not summary_synced):
            raise SubtitleError("资料已变化，请先运行 prepare 获取变化内容，再同步并 review")
        if set(changed).intersection(("groups", "glossary")) and not summary_synced:
            raise SubtitleError("词表或分组已变化，请核对并同步受影响摘要，再用 review --summary-synced 登记")
        self.data["reviewed"] = versions
        self.data["presented"] = None
        self.data["loaded"] = versions
        self.save()
        return self.status()

    def require_ready(self):
        status = self.status()
        if status["stage"] != "ready":
            errors = [row["reason"] for row in status["resources"].values() if not row["valid"]]
            suffix = "；" + "；".join(errors) if errors else ""
            raise SubtitleError(f"译前资料尚未核对或已变化（{status['stage']}），请按 prepare 的下一步完成处理" + suffix)


def run(args):
    source = args.source.resolve()
    source_bytes = source.read_bytes()
    source_text = source_bytes.decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
    source_cues = parse_source(source_text, format_hint=source.suffix.lower())
    timed_cues, timeline = correct_source_timeline(source_cues, include_fixed=args.overlap_details)
    cues, rolling_removed = correct_rolling_text(timed_cues)
    text_revision = (translation_fingerprint((source_text, [(n, cues[n].text) for n in rolling_removed]))
                     if rolling_removed else None)
    all_ids = tuple(cues)
    ids = ids_in_range(all_ids, args.source_range) if args.source_range else all_ids
    quick = args.mode == "quick"
    whole = getattr(args, "whole", False)
    if args.command == "glossary-check" and args.input is not None:
        return check_glossary(args.input, strict=args.strict, cues=cues)

    if args.command in ("write", "annotate"):
        batch_text = sys.stdin.read() if args.input == "-" else read_text(Path(args.input))
        batch = json.loads(batch_text)

    suffix = {"quick": "_快速翻译成果", "grouped": "_分组翻译成果"}[args.mode]
    if ids != all_ids:
        suffix += f"_{ids[0]}-{ids[-1]}"
    directory = source.with_name(source.name + suffix)
    grouping, glossary, literal, free_draft = (
        directory / f"{source.stem}_{suffix}.txt" for suffix in ("分组", "一致性词表", "语块对照", "初版译文和复核建议")
    )
    paths = (directory / f".{source.stem}.subtitle-source-ids.json" if quick else literal, free_draft)
    summary_path = directory / f"{source.stem}_摘要.txt"
    final_path = directory / f"{source.stem}_初版译文.srt"
    journal = directory / f".{source.stem}.subtitle-write.json"
    plan_path = directory / f".{source.stem}.subtitle-plan.json"
    history_path = None if quick else directory / f".{source.stem}.subtitle-glossary.json"
    corrected_path = directory / f"{source.stem}_校正源字幕.srt"
    preflight_path = directory / f".{source.stem}.subtitle-preflight.json"
    group_target_path = directory / f".{source.stem}.subtitle-group-target.json"
    baseline_path = directory / f".{source.stem}.subtitle-body-baseline.json"
    preview = args.command in ("parse", "group-draft", "boundary", "summary-check")
    with lock_directory(source.parent):
        prepare_output_directory(directory)
        preflight = None
        if not quick:
            preflight = Preflight(preflight_path, sha256(source_bytes).hexdigest(), ids,
                                  {"groups": grouping, "glossary": glossary, "summary": summary_path},
                                  source_path=source, cues=cues, text_revision=text_revision,
                                  restart=args.command == "prepare" and args.restart)
            preflight.save()
        if args.command == "review":
            return {"preflight": preflight.review(present=args.present, summary_synced=args.summary_synced)}
        if not preview and (cues is not source_cues or corrected_path.exists() or corrected_path.is_symlink()):
            save_corrected_source(corrected_path, cues)

        if args.command == "parse":
            if preflight is not None:
                preflight.mark_read()
            selected = (cues[source_id] for source_id in (ids if quick else all_ids))
            if args.compact:
                return "\n".join(f"{cue.id} {cue.text}" for cue in selected)
            return [asdict(cue) for cue in selected]
        if args.command == "group-draft":
            ends = (*ids[args.size - 1:-1:args.size], ids[-1])
            target = {"fingerprint": translation_fingerprint((source_text, ids)), "size": args.size}
            write_files((group_target_path,), (json.dumps(target),))
            return {"ends": ends, "groups": group_rows(split_groups(ids, ends)),
                    "boundaries": [boundary(cues, all_ids, end, 2) for end in ends[:-1]]}
        if args.command == "boundary":
            return boundary(cues, all_ids, args.after, 2)
        if args.command == "prepare":
            report = {"output_dir": str(directory)}
            if rolling_removed:
                report["rolling_text"] = {"path": str(corrected_path), "entries": [
                    {"source_id": n, "removed_lines": count} for n, count in rolling_removed.items()
                ]}
            if preflight is not None:
                report["preflight"] = preflight.load_changes()
            if timeline is not None:
                report["timeline"] = timeline
                if timed_cues is not source_cues:
                    timeline["path"] = str(corrected_path)
            if (history_path is not None and history_path.exists() and not journal.exists()
                    and all(report["preflight"]["resources"][key]["valid"] for key in ("groups", "glossary"))):
                _, rules, _ = read_glossary(glossary, cues=cues)
                affected = glossary_review(read_groups(grouping, ids), cues, rules, read_glossary_history(history_path))
                if affected:
                    report["glossary_review"] = list(affected.values())
            return report
        if args.command == "group-save":
            check_output_paths((group_target_path,))
            if group_target_path.exists():
                try:
                    target = json.loads(read_text(group_target_path))
                except json.JSONDecodeError as error:
                    raise SubtitleError("初分目标记录无效，请重新运行 group-draft") from error
                if (not isinstance(target, dict) or set(target) != {"fingerprint", "size"}
                        or not isinstance(target["fingerprint"], str)
                        or type(target["size"]) is not int or target["size"] < 1):
                    raise SubtitleError("初分目标记录无效，请重新运行 group-draft")
                if (target["fingerprint"] == translation_fingerprint((source_text, ids))
                        and target["size"] != args.size):
                    raise SubtitleError(
                        f"保存目标 {args.size} 与初分目标 {target['size']} 不同；"
                        f"请使用 --size {target['size']}，或先运行 group-draft --size {args.size} 重新分组"
                    )
            groups = split_groups(ids, args.ends)
            limit = args.size + GROUP_SIZE_ALLOWANCE
            for number, group in enumerate(groups, 1):
                if len(group) > limit:
                    raise SubtitleError(
                        f"第 {number} 组有 {len(group)} 条，超过 {limit} 条上限；"
                        "请调整组尾，或用 group-save --size 传入用户指定的目标条数"
                    )
            rows = group_rows(groups)
            if grouping.exists() and not args.replace:
                raise SubtitleError(f"已有 {grouping}，更新时请使用 --replace")
            write_files((grouping,), ("\n".join(rows) + "\n",))
            return {"path": str(grouping), "groups": rows}
        if args.command == "group-check":
            return {"path": str(grouping), "groups": group_rows(read_groups(grouping, ids))}
        if args.command == "glossary-check":
            return check_glossary(glossary, strict=args.strict, cues=cues)

        if preflight is not None and args.command in ("context", "plan", "next", "write", "annotate", "polish-range", "qa"):
            preflight.require_ready()
        groups = (ids,) if quick and (not grouping.exists() or whole) else read_groups(grouping, ids)
        if args.command == "summary-format":
            return {"path": str(summary_path), "scenes": format_summary(summary_path, groups)}
        if args.command == "summary-check":
            _, scenes = read_summary(summary_path, groups)
            return {"path": str(summary_path), "scenes": len(scenes)}
        if args.command == "context":
            return group_context(cues, all_ids, groups, args.group, args.size, None if quick else summary_path,
                                 full_context=args.full_context)
        recover_write(journal, paths, cues, groups, plan_path, history_path, baseline_path, quick=quick)
        if args.command in ("polish-range", "annotate"):
            names = ()
            if not quick:
                _, term_rules, _ = read_glossary(glossary, cues=cues)
                names = tuple(translation for choices in term_rules.values()
                              for translation, _ in choices)
        if args.command == "polish-range":
            literals, free = read_pair(paths, cues, groups, quick=quick)
            require_body_baseline(read_body_baseline(baseline_path), literals, free, quick=quick)
            return continuation_range(free, ids, args.after, names)
        if args.command == "annotate":
            literals, free = read_pair(paths, cues, groups, quick=quick)
            require_body_baseline(read_body_baseline(baseline_path), literals, free, quick=quick)
            if not isinstance(batch, list):
                raise SubtitleError("接缝标记须提交 JSON 数组")
            entries = {entry.ids[0]: entry for entry in free if len(entry.ids) == 1}
            updates = {}
            for row in batch:
                source_id = row.get("source_id") if isinstance(row, dict) else None
                if type(source_id) is not int or source_id not in entries or source_id in updates:
                    raise SubtitleError("接缝标记须提供不重复且已有分条译文的源编号")
                allowed = {"source_id", "review", "continuation", "continuation_polish", "continuation_scope"}
                unsupported = row.keys() - allowed
                if unsupported:
                    raise SubtitleError(
                        "annotate 不支持字段 " + ", ".join(sorted(unsupported))
                        + "；仅可填写 source_id、review、continuation、continuation_polish、continuation_scope，不能提交正文替换"
                    )
                entry = entries[source_id]
                body, notes = split_review(entry.text)
                notes = [format_review_note(note) for note in notes]
                continuation = row.get("continuation", body.endswith(CONTINUATION))
                review = row.get("review", [])
                if type(continuation) is not bool or not isinstance(review, list):
                    raise SubtitleError("continuation 须为布尔值，review 须为说明数组")
                for note in review:
                    note = text_field(note, f"源字幕 {source_id} 的复核建议")
                    if "\n" in note:
                        raise SubtitleError("每条复核建议须单独填写")
                    line = REVIEW_PREFIX + note
                    if polish_content(line) is not None:
                        raise SubtitleError("请用 continuation_polish 单独填写续接润色")
                    if line not in notes:
                        notes.append(line)
                if not continuation or "continuation_polish" in row:
                    notes = [note for note in notes if polish_content(note) is None]
                if row.get("continuation_polish") is not None:
                    suggestion = text_field(row["continuation_polish"], f"源字幕 {source_id} 的续接润色")
                    if "\n" in suggestion:
                        raise SubtitleError("续接润色须写成一行")
                    notes.insert(0, polish_line(suggestion))
                if "continuation" in row or "continuation_polish" in row:
                    validate_continuation_polish(continuation, notes, [source_id])
                marked = body.removesuffix(CONTINUATION) + (CONTINUATION if continuation else "")
                updates[source_id] = Free(entry.ids, format_working_draft("\n".join([marked, *notes])))
            updated = [updates.get(entry.ids[0], entry) for entry in free]
            validate_range_end(updated, ids[-1])
            for row in batch:
                if row.get("continuation_polish") is None:
                    continue
                scope = continuation_range(updated, ids, row["source_id"], names)
                if row.get("continuation_scope") != scope["scope"]:
                    raise SubtitleError("续接润色缺少有效范围或范围已变化，请先运行 polish-range，再提交其 scope")
                suggestion = format_polish(row["continuation_polish"])
                if ((scope["excluded_before"] and suggestion.startswith(scope["excluded_before"]))
                        or (scope["excluded_after"] and suggestion.endswith(scope["excluded_after"]))):
                    raise SubtitleError("续接润色包含范围外文字，请只润色 polish-range 返回的 segments")
            contents = render(literals, updated, cues, quick=quick)
            check_pair(*contents, cues, groups, quick=quick)
            require_body_baseline(read_body_baseline(baseline_path), literals, updated, quick=quick)
            if preflight is not None:
                preflight.require_ready()
            else:
                require_unchanged_source(source, source_bytes)
            write_files((free_draft,), (contents[1],))
            return {"annotated_source_ids": list(updates), "path": str(free_draft)}
        glossary_report, rules, glossary_text = ({}, {}, "") if quick else read_glossary(glossary, cues=cues)
        history = {} if quick else read_glossary_history(history_path)
        reviews = {} if quick else glossary_review(groups, cues, rules, history)

        def next_report(plan, *, size=DEFAULT_CONTEXT_SIZE, full_context=False, drafts=None):
            report = plan.report()
            review = reviews.get(plan.next_group)
            if review:
                saved, old_free = drafts if drafts is not None else read_pair(paths, cues, groups)
                group = groups[plan.next_group - 1]
                group_ids = set(group)
                previous = {
                    "free": [{"source_ids": entry.ids, "text": entry.text}
                             for entry in old_free if group_ids.intersection(entry.ids)],
                    "literal": [{"source_id": source_id, **{key: val for key, val in asdict(saved[source_id]).items()
                                                          if val is not None}}
                                for source_id in group if source_id in saved],
                }
                report.update(glossary_review=[review], previous_translation=previous)
            if plan.next_group is not None:
                report.update(group_context(cues, all_ids, groups, plan.next_group, size, None if quick else summary_path,
                                            full_context=full_context))
                if args.mode == "grouped":
                    context_text = "\n".join(row["text"] for key in ("before", "selected", "after")
                                             for row in report[key])
                    context_text += "\n" + report["overall_summary"] + "\n".join(report["scene_summaries"])
                    context_text = unicodedata.normalize("NFC", context_text)
                    report["glossary"] = {term: values for term, values in rules.items() if term in context_text}
                    report["job"] = plan.fingerprint
            return report

        plan = None
        if args.command in ("plan", "next") or getattr(args, "plan", False):
            inputs = (source_text, groups, glossary_text)
            if args.mode == "grouped":
                inputs = (*inputs, read_text(summary_path))
            if timed_cues is not source_cues:
                inputs = (*inputs, tuple(cue.timecode for cue in cues.values()))
            if text_revision is not None:
                inputs = (*inputs, text_revision)
            fingerprint = translation_fingerprint(inputs)
            if args.command == "plan":
                if preflight is not None:
                    preflight.require_ready()
                plan, missing_baseline = create_plan(args, fingerprint, plan_path, paths, cues, groups,
                                                     reviews, history)
                report = plan.report()
                if missing_baseline:
                    report["glossary_baseline_missing_groups"] = missing_baseline
                affected = [reviews[number] for number in plan.selected if number in reviews]
                if affected:
                    report["glossary_review"] = affected
                return report
            if not plan_path.exists():
                raise SubtitleError("暂无翻译计划。请先用 plan --groups 指定组号")
            plan = decode_plan(read_text(plan_path))
            if plan.fingerprint != fingerprint:
                raise SubtitleError("源字幕、分组或词表已变更。请按当前范围重新运行 plan")
            select_groups(groups, plan.selected)
            if args.command == "next":
                return next_report(plan, size=args.size, full_context=args.full_context)

        if args.command == "write":
            if args.job is not None and (plan is None or args.job != plan.fingerprint
                                         or args.group != plan.next_group):
                raise SubtitleError("当组资料或计划位置已变化，请重新获取任务")
            retry = plan is not None and args.group in plan.saved_groups()
            if plan is not None and args.group != plan.next_group and not retry:
                if plan.next_group is None:
                    raise SubtitleError("翻译计划已完成。新任务请先运行 plan")
                raise SubtitleError(f"计划当前为第 {plan.next_group} 组，收到第 {args.group} 组")
            expected = select_groups(groups, (args.group,))
            source_texts = {n: cues[n].text for n in expected} if args.mode == "grouped" else None
            new_literals, new_free = parse_batch(batch, expected, quick=quick,
                                                source_texts=source_texts)
            validate_range_end(new_free, ids[-1])
            literals, free = read_pair(paths, cues, groups, quick=quick)
            if plan is not None:
                require_planned_groups(literals, groups, plan.saved_groups())
            allow_replace = args.replace if plan is None else (plan.redo or args.group in reviews) and not retry
            literals, free = combine_batch(literals, free, new_literals, new_free, expected, allow_replace)
            if not retry:
                baseline = read_body_baseline(baseline_path)
                retained_ids = [entry.ids[0] for entry in free
                                if entry.ids[0] not in expected]
                require_body_baseline(baseline, literals, free, quick=quick, required_ids=retained_ids)
                baseline.update(body_snapshot(new_literals, new_free, quick=quick))
                contents = render(literals, free, cues, quick=quick)
                check_pair(*contents, cues, groups, quick=quick)
                if plan is not None:
                    plan = replace(plan, fingerprint=fingerprint, pending=plan.pending[1:])
                    contents = (*contents, json.dumps(asdict(plan), ensure_ascii=False))
                targets = (*paths, plan_path) if plan is not None else paths
                if preflight is not None:
                    history.update((str(source_id), glossary_snapshot(cues[source_id], rules)) for source_id in expected)
                    targets = (*targets, history_path)
                    preflight.require_ready()
                else:
                    require_unchanged_source(source, source_bytes)
                journal_data = {"drafts": contents, "glossary_history": history,
                                "body_baseline": {"version": 1, "entries": baseline}}
                check_output_paths((*targets, baseline_path))
                write_files((journal,), (json.dumps(journal_data, ensure_ascii=False),))
                recover_write(journal, paths, cues, groups, plan_path, history_path, baseline_path, quick=quick)
            progress = {**plan.report(), "already_saved": retry} if plan is not None else {}
            report = {**progress, "output_dir": str(directory), "paths": [str(path) for path in paths],
                      "written_source_ids": expected,
                      "total_translated": len(literals), "warnings": glossary_report.get("warnings", [])}
            if args.with_next and plan.next_group is not None:
                try:
                    report.update(next_report(plan, drafts=(literals, free)))
                except (OSError, ValueError) as error:
                    # 译稿和计划已保存。调用方可用 next 重新取得当组。
                    report["next_context_error"] = str(error)
            return report

        if plan is not None and plan.next_group is not None:
            raise SubtitleError(f"翻译计划尚未完成，当前为第 {plan.next_group} 组")
        literals, free = check_pair(*(read_text(path) for path in paths), cues, groups, quick=quick)
        progress = {}
        if plan is not None:
            planned_ids = require_planned_groups(literals, groups, plan.selected)
            if args.selected_only:
                free = [entry for entry in free if entry.ids[0] in planned_ids]
                final_path = final_path.with_name(f"{source.stem}_本轮初版译文.srt")
            exported_ids = set(covered_ids(free))
            progress = {
                **plan.report(),
                "planned_source_count": len(planned_ids),
                "export_scope": "selected" if args.selected_only else "cumulative",
                "exported_groups": [number for number, group in enumerate(groups, 1)
                                    if exported_ids.intersection(group)],
                "exported_source_count": len(exported_ids),
            }
        else:
            selected_groups = tuple(range(1, len(groups) + 1)) if args.groups == "all" else args.groups
            expected = select_groups(groups, selected_groups)
            require_coverage("已译源编号", literals, expected)
            require_coverage("翻译", covered_ids(free), expected)
        validate_range_end(free, ids[-1])
        require_body_baseline(read_body_baseline(baseline_path), literals, free, quick=quick)
        detected = timeline is not None and timeline["detected"]
        final, fixed, remaining, subtitle_warnings = render_final(
            free, cues, repair_overlaps=args.overlaps == "fix"
        )
        if preflight is not None:
            preflight.require_ready()
        else:
            require_unchanged_source(source, source_bytes)
        write_files((final_path,), (final,))
        return {**progress, "output_dir": str(directory), "paths": [str(path) for path in paths],
                "source_count": len(literals),
                "final_path": str(final_path),
                "free_count": len(free),
                "overlaps": overlap_report(detected, fixed, remaining, args.overlap_details),
                "subtitle_warnings": subtitle_warnings,
                "warnings": glossary_report.get("warnings", [])}


def select_groups(groups, requested):
    if any(number < 1 or number > len(groups) for number in requested):
        raise SubtitleError(f"组号超出范围 1–{len(groups)}")
    if len(requested) != len(set(requested)):
        raise SubtitleError("组号重复")
    return tuple(source_id for number in requested for source_id in groups[number - 1])


def require_unchanged_source(source, source_bytes):
    if source.read_bytes() != source_bytes:
        raise SubtitleError("源字幕处理期间发生变化，请重新运行 prepare")


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="源 SRT 或 ASS 字幕路径，也接受保存相同结构的 .txt")
    parser.add_argument("--mode", required=True, choices=("quick", "grouped"),
                        help="翻译模式：quick 快速，grouped 分组")
    parser.add_argument("--range", dest="source_range", type=source_range,
                        help="包含两端的源字幕编号范围，例如 28-48；省略表示全部")
    parser.set_defaults(overlap_details=False)
    commands = parser.add_subparsers(dest="command", required=True)
    prepare = commands.add_parser("prepare", help="准备成果文件夹并校正规律性重叠")
    prepare.add_argument("--restart", action="store_true", help="清除译前核对记录，重新检查资料")
    review = commands.add_parser("review", help="校验并登记已核对的资料版本")
    review_mode = review.add_mutually_exclusive_group()
    review_mode.add_argument("--present", action="store_true", help="提供用户确认前记录资料指纹，不放行翻译")
    review_mode.add_argument("--summary-synced", action="store_true", help="已按变化词表或分组核对并同步摘要；无需修改时也可登记")
    parse = commands.add_parser("parse", help="解析所有源字幕，并记录已完整读取的源字幕版本")
    parse.add_argument("--compact", action="store_true", help="仅按源顺序输出编号和正文，保留正文换行")
    draft = commands.add_parser("group-draft", help="按目标条数生成初分结果和分界上下文")
    draft.add_argument("--size", type=positive_int, default=DEFAULT_GROUP_SIZE,
                       help=f"每组目标条数，默认 {DEFAULT_GROUP_SIZE}")
    moved = commands.add_parser("boundary", help="复查移动后的分界上下文")
    moved.add_argument("--after", type=int, required=True, help="分界前最后一条源字幕的编号")
    group_save = commands.add_parser("group-save", help="按审校后的组尾编号保存分组")
    group_save.add_argument("--ends", type=id_list, required=True, help="以逗号分隔的组尾源编号，包含最后一条源字幕")
    group_save.add_argument("--size", type=positive_int, default=DEFAULT_GROUP_SIZE,
                            help=f"沿用 group-draft 的目标条数，默认 {DEFAULT_GROUP_SIZE}；"
                                 f"每组最多可多 {GROUP_SIZE_ALLOWANCE} 条")
    group_save.add_argument("--replace", action="store_true", help="按用户要求更新已有分组")
    commands.add_parser("group-check", help="检查已保存的分组")
    glossary = commands.add_parser("glossary-check", help="检查词表格式，提示重复和冲突")
    glossary.add_argument("--input", type=Path, help="待检查的词表，默认使用同名词表")
    glossary.add_argument("--strict", action="store_true", help="校验词表的分类、编号、译法、字段和顺序")
    commands.add_parser("summary-format", help="根据源字幕范围统一场景定位行及组号")
    commands.add_parser("summary-check", help="检查两块摘要、场景编号、定位范围和格式")

    plan = commands.add_parser("plan", help="按指定顺序保存批量翻译计划")
    plan.add_argument("--groups", type=group_selection, required=True, help="例如 7,2,5 或 all")
    plan.add_argument("--replace", action="store_true", help="按计划重翻已译组")
    next_group = commands.add_parser("next", help="从计划获取当前组和上下文")
    context = commands.add_parser("context", help="提取一组及组外上下文")
    write = commands.add_parser("write", help="写入一组已审校的语块对照和翻译")
    annotate = commands.add_parser("annotate", help="写入复核建议及续接标记，不改译文正文")
    annotate.add_argument("--input", required=True,
                          help="JSON 数组路径或 -；字段为 source_id、review、continuation、continuation_polish、continuation_scope")
    polish_range = commands.add_parser("polish-range", help="按已保存译文的断句空格提供续接润色范围")
    polish_range.add_argument("--after", type=int, required=True, help="接缝前一条的源编号")
    qa = commands.add_parser("qa", help="检查语块对照和翻译并导出初版译文 SRT")
    qa.add_argument("--selected-only", action="store_true",
                    help="仅导出本轮计划选中的组，写入独立的本轮初版译文 SRT")
    qa.add_argument("--overlaps", choices=("auto", "fix", "keep"), default="auto",
                    help="导出的重叠处理：auto 和 keep 保留预处理后剩余的重叠，fix 截短可处理的剩余重叠")
    for command in (prepare, qa):
        command.add_argument("--overlap-details", action="store_true", help="同时列出已修正条目的源编号和前后时长")
    for command in (context, write, qa):
        scope = command.add_mutually_exclusive_group()
        scope.add_argument("--whole", action="store_true", help="快速模式处理整个待译范围")
        if command is qa:
            scope.add_argument("--groups", type=group_selection, help="译稿包含的全部组号，例如 2,4 或 all")
            scope.add_argument("--plan", action="store_true", help="按批量计划验收")
        else:
            scope.add_argument("--group", type=int, help="当组组号")
    for command in (context, next_group):
        command.add_argument("--size", type=int, default=DEFAULT_CONTEXT_SIZE, help="组外每侧的条数，默认 2")
        command.add_argument("--full-context", action="store_true", help="同时返回字幕时间码及起止时间")
    write.add_argument("--input", required=True, help="译文 JSON 的路径，或 - 表示从标准输入读取")
    write.add_argument("--replace", action="store_true", help="重翻当组时更新已有译文")
    write.add_argument("--plan", action="store_true", help="提交批量计划的当前组")
    write.add_argument("--job", help="核对独立会话使用的译前资料版本")
    write.add_argument("--with-next", action="store_true",
                       help="保存计划译稿后顺带返回下一组精简上下文")
    args = parser.parse_args()
    if args.command in ("context", "write", "qa"):
        selection = getattr(args, "groups", None) if args.command == "qa" else args.group
        if selection is None and not getattr(args, "plan", False):
            if args.mode != "quick":
                parser.error("请指定 --group、--groups 或 --plan")
            args.whole = True
        if args.whole:
            if args.mode != "quick":
                parser.error("--whole 仅用于快速模式")
            if args.command == "qa":
                args.groups = "all"
            else:
                args.group = 1
    if args.mode == "quick" and args.command in ("review", "glossary-check", "summary-format", "summary-check"):
        parser.error("快速模式不使用词表或摘要")
    if args.command == "qa" and args.selected_only and not args.plan:
        parser.error("--selected-only 须与 qa --plan 一起使用")
    if args.command == "write" and args.with_next and not args.plan:
        parser.error("--with-next 须与 write --plan 一起使用")
    if args.command in ("context", "next") and args.size < 0:
        parser.error("--size 须为非负整数")
    if args.command == "write" and args.plan and args.replace:
        parser.error("write --plan 使用 --group 指定当组。批量重翻请在 plan 使用 --replace")
    return args


def main():
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    args = parse_args()
    try:
        result = run(args)
    except (OSError, ValueError) as error:
        print(f"字幕处理失败：{error}", file=sys.stderr)
        return 1
    if args.command == "parse" and args.compact:
        print(result)
    else:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
