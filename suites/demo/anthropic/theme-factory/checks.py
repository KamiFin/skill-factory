import re
from pathlib import Path

THEMES = Path(__file__).resolve().parent / "skill" / "themes"
MIN_COLORS = 3


def _theme(slug):
    text = (THEMES / f"{slug}.md").read_text()
    colors = [c.lower() for c in re.findall(r"`(#[0-9a-fA-F]{6})`", text)]
    header = re.search(r"\*\*Headers\*\*: (.+)", text).group(1).strip()
    return colors, re.sub(r"\s+Bold$", "", header)


def theme(workdir, result):
    name = result.case.vars["file"]
    path = Path(workdir) / name
    if not path.is_file():
        return {"deck_kept": (False, f"{name} does not exist")}
    text = path.read_text(errors="replace").lower()
    wanted = result.case.vars.get("theme")
    slugs = [wanted] if wanted else sorted(p.stem for p in THEMES.glob("*.md"))
    scored = []
    for slug in slugs:
        colors, font = _theme(slug)
        scored.append((len([c for c in colors if c in text]), font.lower() in text, slug, len(colors), font))
    hits, font_ok, slug, total, font = max(scored)
    slides = text.count("<section")
    return {
        "deck_kept": (slides >= 3, f"{slides} slide sections in {name}, 3 in the original"),
        "palette": (hits >= MIN_COLORS, f"{slug}: {hits} of {total} palette colors used, at least {MIN_COLORS} wanted"),
        "fonts": (font_ok, f"{slug}: header font {font} {'named' if font_ok else 'not named'}"),
    }
