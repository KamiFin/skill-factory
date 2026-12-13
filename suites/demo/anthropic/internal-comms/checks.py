import re
from pathlib import Path

MAX_WORDS = 150
SECTION = re.compile(r"(Progress|Plans|Problems): \S")
MARKDOWN = re.compile(r"\s*(#|[-*+] |\d+\. )")
QUESTION = re.compile(r"- \*Question\*: \S")
ANSWER = re.compile(r"- \*Answer\*: \S")


def _lines(workdir, name):
    path = Path(workdir) / name
    if not path.is_file():
        return None
    return [line.rstrip() for line in path.read_text(errors="replace").splitlines() if line.strip()]


def three_p(workdir, result):
    lines = _lines(workdir, "update.md")
    if lines is None:
        return {"update_written": (False, "update.md does not exist")}
    header = lines[0] if lines else ""
    labels = [m.group(1) for m in map(SECTION.match, lines) if m]
    marked = [line for line in lines if MARKDOWN.match(line) or "**" in line]
    words = sum(len(line.split()) for line in lines)
    header_ok = bool(header) and ord(header[0]) > 0x2000 and "Platform" in header and re.search(r"\([^)]*\d[^)]*\)", header) is not None
    return {
        "update_written": (True, "update.md exists"),
        "header_line": (header_ok, f"first line: {header[:80]!r} (wanted: emoji, team name, dates in parentheses)"),
        "three_sections": (labels == ["Progress", "Plans", "Problems"], f"section lines found: {labels}"),
        "plain_text": (not marked, f"{len(marked)} lines with markdown headings, bullets or bold"),
        "succinct": (words <= MAX_WORDS, f"{words} words, limit {MAX_WORDS}"),
    }


def faq(workdir, result):
    lines = _lines(workdir, "faq.md")
    if lines is None:
        return {"faq_written": (False, "faq.md does not exist")}
    kinds = ["Q" if QUESTION.match(line) else "A" if ANSWER.match(line) else None for line in lines]
    pairs = [k for k in kinds if k]
    questions = pairs.count("Q")
    alternating = bool(pairs) and pairs == ["Q", "A"] * questions
    return {
        "faq_written": (True, "faq.md exists"),
        "question_lines": (questions >= 3, f"{questions} '- *Question*:' lines, at least 3 wanted"),
        "answer_after_each": (alternating, f"order of question and answer lines: {''.join(pairs) or 'none'}"),
    }
