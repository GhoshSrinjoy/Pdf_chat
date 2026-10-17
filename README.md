<p align="center">
  <img src="packaging/icons/pdfchat.png" width="112" alt="PDF Chat app icon">
</p>

<h1 align="center">PDF Chat</h1>

<p align="center">
  A fast, good-looking PDF reader for Windows, Mac and Linux, with AI chat on the way.<br>
  Free and open source.
</p>

<p align="center">
  <a href="https://github.com/GhoshSrinjoy/Llama3_pdf_chat/releases/latest/download/PDF-Chat-windows-x64-setup.exe"><img alt="Download for Windows" src="https://img.shields.io/badge/Download-Windows-0a84ff?style=for-the-badge"></a>
  <a href="https://github.com/GhoshSrinjoy/Llama3_pdf_chat/releases/latest/download/PDF-Chat-macos-arm64.dmg"><img alt="Download for Mac with Apple silicon" src="https://img.shields.io/badge/Download-Mac%20(Apple%20silicon)-0a84ff?style=for-the-badge"></a>
  <a href="https://github.com/GhoshSrinjoy/Llama3_pdf_chat/releases/latest/download/PDF-Chat-macos-x64.dmg"><img alt="Download for Mac with Intel" src="https://img.shields.io/badge/Download-Mac%20(Intel)-0a84ff?style=for-the-badge"></a>
  <a href="https://github.com/GhoshSrinjoy/Llama3_pdf_chat/releases/latest/download/PDF-Chat-linux-x86_64.AppImage"><img alt="Download for Linux" src="https://img.shields.io/badge/Download-Linux-0a84ff?style=for-the-badge"></a>
</p>

<p align="center">
  <a href="https://github.com/GhoshSrinjoy/Llama3_pdf_chat/releases"><img alt="Latest version" src="https://img.shields.io/github/v/release/GhoshSrinjoy/Llama3_pdf_chat?label=version"></a>
  <a href="https://github.com/GhoshSrinjoy/Llama3_pdf_chat/actions/workflows/ci.yml"><img alt="Build status" src="https://github.com/GhoshSrinjoy/Llama3_pdf_chat/actions/workflows/ci.yml/badge.svg"></a>
  <a href="LICENSE"><img alt="License: AGPL-3.0" src="https://img.shields.io/badge/license-AGPL--3.0-blue"></a>
</p>

![PDF Chat showing a report in light mode, with the chat panel open](docs/images/document-light.png)

> **Early preview.** PDF Chat opens and displays PDFs today. Smooth scrolling, search, highlights,
> forms, signatures, table and image extraction, and AI chat are being built next; see
> [what's coming](#whats-coming).

## Install

**Windows 10 or 11.** Download the installer and run it. Because the app isn't code-signed yet,
Windows may say "Windows protected your PC": click **More info → Run anyway**. Prefer not to
install anything? Use the
[portable zip](https://github.com/GhoshSrinjoy/Llama3_pdf_chat/releases/latest/download/PDF-Chat-windows-x64.zip)
instead.

**Mac (macOS 14 or later).** Pick the download that matches your Mac's chip (Apple menu →
**About This Mac** → **Chip**). Open the disk image and drag **PDF Chat** into **Applications**.
The first time you open it, macOS says it can't verify the app: go to **System Settings →
Privacy & Security** and click **Open Anyway**.

**Linux (Ubuntu 22.04 or newer, Debian 12, Fedora and others).** Download the AppImage,
right-click it → **Properties → Permissions → Allow executing as a program** (or run
`chmod +x PDF-Chat-linux-x86_64.AppImage`), then double-click it. If it won't start on an X11
desktop, install `libxcb-cursor0` (`sudo apt install libxcb-cursor0`).

Every download is also listed on the
[Releases page](https://github.com/GhoshSrinjoy/Llama3_pdf_chat/releases).

## What it does today

- Opens PDFs in tabs: drag them in, pick from recent files, or open password-protected files.
- Light and dark mode that follow your system.
- Stays quick with big files: a 1,200-page PDF opens instantly, and the app uses about 95 MB of
  memory.
- A damaged PDF can't crash the window; PDF Chat repairs what it can and keeps going.
- Works offline. Your documents stay on your computer.

## What's coming

| When | What |
| --- | --- |
| Next | Smooth scrolling and zoom, page thumbnails, bookmarks, search, copying text |
| Then | Chat with your PDF: summaries and answers with page references, using a local model or your own AI account, signed in through your browser |
| After that | Highlights, notes and drawing; forms and signatures; merge, split, rotate and reorder pages |
| Later | Table export to Excel or CSV, image extraction, text recognition for scanned pages |

<table>
  <tr>
    <td><img src="docs/images/document-dark.png" alt="PDF Chat in dark mode"></td>
    <td><img src="docs/images/start-light.png" alt="The start screen with recent files"></td>
  </tr>
</table>

## Privacy

PDF Chat runs entirely on your computer and doesn't send anything anywhere. When AI chat arrives,
a document will only leave your computer if you choose an online AI service, and the app will
show you what is about to be sent first.

## For developers

<details>
<summary>Run from source, use the command-line tools, build the apps</summary>

You need [uv](https://docs.astral.sh/uv/); it installs Python 3.12 for you.

```sh
git clone https://github.com/GhoshSrinjoy/Llama3_pdf_chat
cd Llama3_pdf_chat
uv sync
uv run pdfchat              # the desktop app
uv run pdfchat-cli --help   # the command-line tools
```

Ask questions about a folder of PDFs with a local model served by
[Ollama](https://ollama.com) (`ollama pull llama3` first):

```sh
uv run pdfchat-cli ask --folder ~/papers "How do I add keys to a Python dict?"
```

Other commands:

```sh
uv run pdfchat-cli info report.pdf
uv run pdfchat-cli text report.pdf --pages 1-3 -o report.txt
uv run pdfchat-cli render report.pdf --page 2 --dpi 200 -o page2.png
uv run pdfchat-cli self-test
```

Build the standalone app for the system you're on (output in `dist/`):

```sh
uv run pyinstaller packaging/pdfchat.spec --noconfirm
```

CI builds, packages and self-tests the Windows installer, both Mac disk images and the Linux
AppImage on every push; pushing a `v*` tag publishes them as a release. Tests, lint and the
generated test PDFs:

```sh
uv run pytest
uv run ruff check
uv run ruff format --check
```

Architecture, decisions and the roadmap: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

</details>

## License

GNU Affero General Public License v3.0 or later; see [LICENSE](LICENSE).
