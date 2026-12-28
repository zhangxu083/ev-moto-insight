#!/usr/bin/env python3
"""Read the issue history and publish one Markdown issue atomically."""

import argparse
import fcntl
import json
import os
import re
import subprocess
import sys
import tempfile
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo


DEFAULT_ROOT = Path.home() / "KnowledgeBase/02-Wiki/电动两轮车产品研究"
FIELDS = {"date", "model", "market", "year", "topic", "covered", "summary"}
DATE_PATTERN = re.compile(r"\d{4}-\d{2}-\d{2}")
SLUG_PATTERN = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
IMAGE_PATTERN = re.compile(r"!\[([^\]\n]*)\]\(([^)\n]*)\)")


def archive_path(root, day):
    return root / day / f"两轮车研究-{day}.md"


def scalar(value):
    if value.startswith('"'):
        return json.loads(value)
    if value.startswith("'") and value.endswith("'"):
        return value[1:-1].replace("''", "'")
    return value


def read_document(data):
    text = data.decode("utf-8-sig")
    lines = text.splitlines()
    if not lines or lines[0] != "---" or "---" not in lines[1:]:
        raise ValueError("报告必须以 --- 分隔的 frontmatter 开头")
    end = lines.index("---", 1)
    values = {}
    for line in lines[1:end]:
        match = re.match(r"^([a-zA-Z_][a-zA-Z0-9_-]*):\s*(.*)$", line)
        if match and match[1] in FIELDS | {"update"}:
            if match[1] in values:
                raise ValueError(f"frontmatter 字段重复：{match[1]}")
            values[match[1]] = match[2].strip()
    if FIELDS - values.keys():
        raise ValueError("缺少 frontmatter 字段：" + ", ".join(sorted(FIELDS - values.keys())))

    covered = json.loads(values.pop("covered"))
    metadata = {key: scalar(value) for key, value in values.items()}
    if any(not isinstance(value, str) or not value.strip() or "\n" in value or "\r" in value
           for value in metadata.values()):
        raise ValueError("frontmatter 字段必须是非空单行字符串")
    if not DATE_PATTERN.fullmatch(metadata["date"]):
        raise ValueError("date 必须为 YYYY-MM-DD")
    date.fromisoformat(metadata["date"])
    for key in ("model", "topic"):
        if not SLUG_PATTERN.fullmatch(metadata[key]):
            raise ValueError(f"{key} 必须为小写英文、数字和连字符组成的稳定标识")
    if not re.fullmatch(r"[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*", metadata["market"]):
        raise ValueError("market 必须为市场标识，例如 CN、EU")
    metadata["market"] = metadata["market"].upper()
    if not re.fullmatch(r"\d{4}", metadata["year"]):
        raise ValueError("year 必须为四位年款")
    metadata["year"] = int(metadata["year"])
    if (not isinstance(covered, list) or not covered or
            any(not isinstance(item, str) or not item.strip() for item in covered)):
        raise ValueError("covered 必须是非空 JSON 字符串数组")
    metadata["covered"] = [item.strip().casefold() for item in covered]
    if len(set(metadata["covered"])) != len(covered):
        raise ValueError("covered 中有重复要点")
    body = "\n".join(lines[end + 1:]).strip()
    if not body:
        raise ValueError("报告正文为空")
    return metadata, body


def read_history(root):
    issues = []
    if not root.exists():
        return issues
    for folder in sorted(root.iterdir()):
        if not DATE_PATTERN.fullmatch(folder.name):
            continue
        report = archive_path(root, folder.name)
        if folder.is_symlink() or report.is_symlink() or not report.is_file():
            raise ValueError(f"日期目录缺少有效归档报告：{folder}")
        metadata, body = read_document(report.read_bytes())
        if metadata["date"] != folder.name:
            raise ValueError(f"报告日期与目录不一致：{report}")
        metadata["path"] = str(report)
        issues.append((metadata, body))
    return issues


def image_valid(data, suffix):
    # sips can decode a truncated PNG or one mislabeled as JPEG.
    if suffix == ".png":
        if not data.startswith(b"\x89PNG\r\n\x1a\n") or not data.endswith(b"\x00\x00\x00\x00IEND\xaeB`\x82"):
            return False
    elif suffix in {".jpg", ".jpeg"}:
        if not data.startswith(b"\xff\xd8\xff") or not data.endswith(b"\xff\xd9"):
            return False
    elif suffix == ".webp":
        if (data[:4] != b"RIFF" or data[8:12] != b"WEBP" or
                int.from_bytes(data[4:8], "little") + 8 != len(data)):
            return False
    else:
        return False

    with tempfile.TemporaryDirectory() as temporary:
        source = Path(temporary) / f"source{suffix}"
        decoded = Path(temporary) / "decoded.tiff"
        source.write_bytes(data)
        result = subprocess.run(["/usr/bin/sips", "-s", "format", "tiff", str(source),
                                 "--out", str(decoded)], capture_output=True)
        return result.returncode == 0 and decoded.is_file() and decoded.stat().st_size > 0


def read_images(body, assets):
    matches = IMAGE_PATTERN.findall(body)
    if not matches or len(matches) != body.count("!["):
        raise ValueError("正文至少需要一张 Markdown 本地图片，格式为 ![描述](assets/文件名.jpg)")
    if assets.is_symlink() or not assets.is_dir():
        raise ValueError(f"缺少 assets 目录或目录是符号链接：{assets}")
    images = {}
    for alt, reference in matches:
        if not alt.strip() or not re.fullmatch(r"assets/[^/\\%\s()]+", reference):
            raise ValueError(f"图片必须使用 assets 下的本地文件及非空描述：{reference}")
        name = reference[len("assets/"):]
        image = assets / name
        if image.is_symlink() or not image.is_file():
            raise ValueError(f"图片缺失或路径不安全：{reference}")
        content = image.read_bytes()
        if not image_valid(content, image.suffix.lower()):
            raise ValueError(f"图片内容损坏或与扩展名不符：{reference}")
        images[name] = content
    return images


def comparable_body(body):
    without_title = re.sub(r"(?m)^#\s+[^\n]+\n?", "", body, count=1)
    return " ".join(IMAGE_PATTERN.sub("", without_title).split())


def check_duplicate(metadata, body, issues):
    content = comparable_body(body)
    for prior, prior_body in issues:
        if comparable_body(prior_body) == content:
            raise ValueError(f"正文与已归档报告重复：{prior['path']}")
        if any(prior[key] != metadata[key] for key in ("model", "market", "year")):
            continue
        repeated = set(prior["covered"]) & set(metadata["covered"])
        if repeated:
            raise ValueError(f"已讲要点重复（{', '.join(sorted(repeated))}）：{prior['path']}")
        if prior["topic"] == metadata["topic"] and not metadata.get("update"):
            raise ValueError(f"专题已归档，重访需要 update 和新的 covered：{prior['path']}")


def publish(root, draft):
    data = draft.read_bytes()
    metadata, body = read_document(data)
    images = read_images(body, draft.parent / "assets")
    root.mkdir(parents=True, exist_ok=True)
    report = archive_path(root, metadata["date"])
    result = {"date": metadata["date"], "path": str(report), "summary": metadata["summary"]}
    directory = os.open(root, os.O_RDONLY)
    try:
        fcntl.flock(directory, fcntl.LOCK_EX)
        issues = read_history(root)
        if report.parent.exists() or report.parent.is_symlink():
            if (report.is_file() and report.read_bytes() == data and
                    read_images(body, report.parent / "assets") == images):
                return {**result, "status": "already_published"}
            raise ValueError(f"该日期已有归档，拒绝覆盖：{report}")
        check_duplicate(metadata, body, issues)
        with tempfile.TemporaryDirectory(prefix=".ev-moto-insight-", dir=root) as temporary:
            stage = Path(temporary)
            (stage / "assets").mkdir()
            (stage / report.name).write_bytes(data)
            for name, content in images.items():
                (stage / "assets" / name).write_bytes(content)
            stage.rename(report.parent)
        return {**result, "status": "published"}
    finally:
        os.close(directory)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    history = commands.add_parser("history")
    history.add_argument("--root", type=Path, default=DEFAULT_ROOT)
    publication = commands.add_parser("publish")
    publication.add_argument("draft", type=Path)
    publication.add_argument("--root", type=Path, default=DEFAULT_ROOT)
    args = parser.parse_args()
    root = args.root.expanduser().resolve()
    try:
        if args.command == "history":
            result = {"date": datetime.now(ZoneInfo("Asia/Shanghai")).date().isoformat(),
                      "issues": [issue for issue, _ in read_history(root)]}
        else:
            result = publish(root, args.draft.expanduser())
        print(json.dumps(result, ensure_ascii=False, indent=2))
    except (OSError, ValueError) as error:
        print(f"ev-moto-insight: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
