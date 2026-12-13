from pathlib import Path
from types import SimpleNamespace

from skill_factory.graders import _load_ref

DEMO = Path(__file__).resolve().parent.parent / "suites" / "demo" / "anthropic"


def run(suite, fn, workdir, **vars):
    out = _load_ref(f"checks:{fn}", DEMO / suite)(workdir, SimpleNamespace(case=SimpleNamespace(vars=vars)))
    return {k: v[0] for k, v in out.items()}


def test_brand_passes_on_brand_colors_and_fonts(tmp_path):
    (tmp_path / "index.html").write_text(
        "<style>body{background:#FAF9F5;color:rgb(20, 20, 19);font-family:Lora,Georgia}"
        "h1{font-family:Poppins,Arial;color:#d97757}</style>")
    assert all(run("brand-guidelines", "brand", tmp_path, file="index.html").values())


def test_brand_fails_on_other_colors_and_on_a_missing_page(tmp_path):
    (tmp_path / "index.html").write_text("<style>body{background:#fff;color:#cc785c;font-family:Inter}</style>")
    got = run("brand-guidelines", "brand", tmp_path, file="index.html")
    assert got["page_written"] and not any(v for k, v in got.items() if k != "page_written")
    assert run("brand-guidelines", "brand", tmp_path, file="nope.html") == {"page_written": False}


GOOD_3P = "\U0001f6e0 Platform (Dec 1-5)\nProgress: Deploys fell from 14 to 6 min.\nPlans: Finish the migration.\nProblems: An offer was declined.\n"


def test_three_p_passes_on_the_company_format(tmp_path):
    (tmp_path / "update.md").write_text(GOOD_3P)
    assert all(run("internal-comms", "three_p", tmp_path).values())


def test_three_p_fails_on_markdown_and_a_plain_header(tmp_path):
    (tmp_path / "update.md").write_text("# Platform 3P\n\n## Progress\n- deploys faster\n\n## Plans\n- migrate\n\n## Problems\n- hiring\n")
    got = run("internal-comms", "three_p", tmp_path)
    assert (got["header_line"], got["three_sections"], got["plain_text"], got["succinct"]) == (False, False, False, True)


def test_three_p_fails_on_wrong_order_and_length(tmp_path):
    lines = GOOD_3P.splitlines()
    (tmp_path / "update.md").write_text("\n".join([lines[0], lines[2], lines[1], lines[3] + " word" * 150]) + "\n")
    got = run("internal-comms", "three_p", tmp_path)
    assert (got["header_line"], got["three_sections"], got["succinct"]) == (True, False, False)


def test_faq_wants_question_then_answer_lines(tmp_path):
    pair = "- *Question*: Is the office closed?\n- *Answer*: Yes, Dec 24 to Jan 1.\n"
    (tmp_path / "faq.md").write_text("FAQ\n\n" + pair * 3)
    assert all(run("internal-comms", "faq", tmp_path).values())
    (tmp_path / "faq.md").write_text(pair * 2)
    assert not run("internal-comms", "faq", tmp_path)["question_lines"]
    (tmp_path / "faq.md").write_text("- *Question*: a?\n" * 3 + "- *Answer*: b.\n" * 3)
    assert not run("internal-comms", "faq", tmp_path)["answer_after_each"]
    (tmp_path / "faq.md").write_text("**Q: Is the office closed?**\nA: Yes.\n" * 3)
    got = run("internal-comms", "faq", tmp_path)
    assert not got["question_lines"] and not got["answer_after_each"]


DECK = "<section></section>" * 3


def test_theme_checks_the_named_theme(tmp_path):
    ocean = "<style>body{background:#1A2332;color:#f1faee;font-family:'DejaVu Sans'}h1{color:#2d8b8b}</style>"
    (tmp_path / "deck.html").write_text(ocean + DECK)
    assert all(run("theme-factory", "theme", tmp_path, file="deck.html", theme="ocean-depths").values())
    got = run("theme-factory", "theme", tmp_path, file="deck.html", theme="midnight-galaxy")
    assert (got["palette"], got["fonts"]) == (False, False)


def test_theme_without_a_name_accepts_any_preset_and_only_a_preset(tmp_path):
    galaxy = "<style>body{background:#2b1e3e;color:#e6e6fa;font-family:FreeSans}h1{color:#a490c2}</style>"
    (tmp_path / "deck.html").write_text(galaxy + DECK)
    assert all(run("theme-factory", "theme", tmp_path, file="deck.html").values())
    (tmp_path / "deck.html").write_text("<style>body{background:#0b1f3a;color:#fff;font-family:Inter}</style>" + DECK)
    got = run("theme-factory", "theme", tmp_path, file="deck.html")
    assert (got["deck_kept"], got["palette"], got["fonts"]) == (True, False, False)


def test_theme_notices_lost_slides(tmp_path):
    (tmp_path / "deck.html").write_text("<section></section>")
    assert not run("theme-factory", "theme", tmp_path, file="deck.html", theme="ocean-depths")["deck_kept"]
