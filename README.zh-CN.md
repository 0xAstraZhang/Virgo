# Virgo

**在代码所在之处工作的终端编程助手。**

[English](README.md) · [简体中文](README.zh-CN.md) · [示例](examples/README.zh-CN.md)

Virgo 是一个轻量、可扩展的终端编程助手。其沙箱是防范模型偶发失误的**护栏**（在 Linux `bubblewrap`、macOS Seatbelt、Windows 11 Standard AppContainer 与 WSL2 上默认使用 **Workspace-Edit**），并非抵御恶意代码或对抗绕过的安全边界。

## 快速开始

需要 **Python 3.11+** 与 [uv](https://docs.astral.sh/uv/)。

```bash
git clone https://github.com/0xAstraZhang/Virgo.git
cd Virgo
uv sync --locked
uv run virgo
```

使用 `uv run virgo --help` 查看命令行参数，`/help` 查看交互命令，或运行 `uv run virgo --model faux/demo` 体验离线演示。

## 许可证

[MIT](LICENSE)。
