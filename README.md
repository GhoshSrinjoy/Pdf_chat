<p align="center">
  <img src="packaging/icons/pdfchat.png" width="112" alt="PDF Chat app icon">
</p>

<h1 align="center">PDF Chat</h1>

<p align="center">
  A fast, good-looking PDF editor for Windows, Mac and Linux, with AI chat built in.<br>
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

![PDF Chat showing a report with the tools on the left and AI chat on the right](docs/images/document-light.png)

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

## What it does

**Read**
- Tabs, page thumbnails, bookmarks and search with a results list.
- Scroll continuously or one page at a time, one or two pages side by side, with or without a
  cover page.
- Night and sepia page colors that leave photos alone, full screen, read mode and split view.
- Back and forward after following links, and every document reopens where you left off.

**Comment and mark up**
- Highlight, underline, strike through, sticky notes, text boxes, drawing, shapes and arrows.
- Stamps, including your own images and dated "Approved" stamps.
- A comments list to review, recolor or delete everything at once.

**Fill and sign**
- Fill in forms, or click anywhere to type, tick or cross on a flat form.
- Draw, type or import your signature once and place it with a click.
- Turn any PDF into a fillable form; fields can be found automatically.
- Sign with a digital certificate (.pfx or .p12), and check the signatures in a document.

**Organize and edit**
- Drag pages to reorder them; rotate, delete, insert, extract, replace or split pages.
- Combine PDFs and images into one file.
- Edit existing text; add text, pictures and links; add watermarks, headers and footers, page
  numbers and Bates numbers.

**Convert**
- Export to Word, PowerPoint, Excel, images, text, Markdown, HTML or RTF.
- Create PDFs from images, text files or blank pages.
- Recognize text in scanned pages so you can search and copy it. The recognition engine is an
  optional add-on that installs with one click from inside the app and uses your graphics card
  when it can (Apple silicon, any Windows graphics card, NVIDIA on Linux), or the processor.

**Protect and share**
- Passwords and permissions, redaction that really removes text, and removing hidden data.
- Compress large files, compare two versions side by side, measure distances and areas, and
  print with a preview.

**Ask AI**
- Chat with your document; answers cite the pages they come from.
- Use a free local model with [Ollama](https://ollama.com), or your own Claude or OpenAI API key.
- Select text and ask to explain it, or get a summary in one click.

It stays quick with big files: a 1,200-page PDF opens instantly, and a damaged PDF can't crash
the window.

<table>
  <tr>
    <td><img src="docs/images/document-dark.png" alt="Dark mode with the comments list"></td>
    <td><img src="docs/images/organize-light.png" alt="Organizing pages by dragging"></td>
  </tr>
  <tr>
    <td><img src="docs/images/form-light.png" alt="Preparing a fillable form"></td>
    <td><img src="docs/images/two-pages-night.png" alt="Two pages side by side in night mode"></td>
  </tr>
</table>

## Coming next

- Sign in with your ChatGPT or GitHub Copilot account instead of using an API key.
- Smarter table export for tables without ruled lines, using your graphics card when you have one.
- Signed installers, so Windows and macOS stop asking you to confirm the first launch.

## Privacy

PDF Chat runs on your computer and works offline. A document only leaves your computer when you
ask an online AI service about it, and the app asks before sending a document to one for the
first time. With a local model, nothing leaves your computer at all. API keys are kept in your
system's keychain.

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
