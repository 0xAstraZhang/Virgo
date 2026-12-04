# Virgo

**A coding agent that works where your code lives.**

[English](README.md) · [简体中文](README.zh-CN.md) · [Examples](examples/README.md)

Virgo is a lightweight, extensible coding agent for your terminal. Its sandbox is a **guardrail** against occasional model mistakes (defaulting to **Workspace-Edit** on Linux `bubblewrap`, macOS Seatbelt, Windows 11 Standard AppContainer, and WSL2), not a fortress against malicious code or adversarial evasion.

## Get started

Requires **Python 3.11+** and [uv](https://docs.astral.sh/uv/).

```bash
git clone https://github.com/0xAstraZhang/Virgo.git
cd Virgo
uv sync --locked
uv run virgo
```

Run `uv run virgo --help` for CLI flags, `/help` for interactive commands, or `uv run virgo --model faux/demo` for an offline demo.

## License

[MIT](LICENSE).
