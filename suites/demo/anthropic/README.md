# Ablations on public Anthropic skills

Three suites, each comparing a public skill from [anthropics/skills](https://github.com/anthropics/skills) with the bare model on the same prompts.

| suite | skill | what the code checks |
|---|---|---|
| `brand-guidelines/` | brand-guidelines | the page uses the brand's dark, light and orange colors and names Poppins and Lora |
| `internal-comms/` | internal-comms | a 3P update and a FAQ follow the formats in the skill's `examples/` |
| `theme-factory/` | theme-factory | the deck uses the palette and header font of the named preset theme |

Run one:

    uv run skillfactory run suites/demo/anthropic/theme-factory/suite.yaml --runs 3 --workers 3 --max-usd 1.00

## Where the skills come from

Each `skill/` folder is an unmodified copy of `skills/<name>/` from anthropics/skills at commit `c82f95bc9d46711013adb11f692bcd915f559ce0` (2026-12-04), including its `LICENSE.txt` (Apache License 2.0). The suites, fixtures and `checks.py` files around them are part of skill-factory.

The skill arm installs the whole folder (`dir: skill`), so the supporting files the skill points to (`themes/`, `examples/`) are present only in that arm. The `none` arm gets the same prompt and fixture with no skill folder at all.
