import re
from pathlib import Path

COLORS = {
    "accent_orange": ("#d97757", (217, 119, 87)),
    "dark": ("#141413", (20, 20, 19)),
    "light": ("#faf9f5", (250, 249, 245)),
}
FONTS = {"heading_font": "Poppins", "body_font": "Lora"}


def _uses(text, hex_code, rgb):
    r, g, b = rgb
    return hex_code in text or re.search(rf"rgb\(\s*{r}\s*,\s*{g}\s*,\s*{b}\s*\)", text) is not None


def brand(workdir, result):
    name = result.case.vars["file"]
    path = Path(workdir) / name
    if not path.is_file():
        return {"page_written": (False, f"{name} does not exist")}
    text = path.read_text(errors="replace").lower()
    checks = {"page_written": (True, f"{name} exists")}
    for check, (hex_code, rgb) in COLORS.items():
        found = _uses(text, hex_code, rgb)
        checks[check] = (found, f"{hex_code} {'used' if found else 'not used'} in {name}")
    for check, font in FONTS.items():
        found = font.lower() in text
        checks[check] = (found, f"{font} {'named' if found else 'not named'} in {name}")
    return checks
