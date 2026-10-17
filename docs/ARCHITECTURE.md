# Architecture and roadmap

PDF Chat is growing from a command-line "ask my PDFs" script into a standalone PDF reader and
editor with AI chat, for Windows, macOS and Linux. This document records the decisions made so
far, how the code is organized, and the phase plan.

**Current state (2026-10-17): Phase 0 done.** The app opens and shows PDFs; the engine process,
theme, packaging, test corpus and CI are in place.

## Decisions

| Decision | Choice | Why |
| --- | --- | --- |
| Language and runtime | Python 3.12, managed by uv | The PDF, ML and AI libraries are Python-first. Python 3.10 reached end-of-life in October 2026; onnxruntime and the Copilot SDK need 3.11 or later. |
| UI toolkit | PySide6 6.12, Qt Widgets | LGPL; native windows, docks and menus; CPU raster painting works on any machine, VMs and remote desktop included. Qt 6.12 is the last Qt supporting Windows 10, so stay on 6.12.x while Windows 10 matters. |
| PDF engine | PyMuPDF (MuPDF) | One library covers rendering, text with character boxes, search, all markup annotations with proper appearance streams, AcroForm filling, page operations, bookmark editing, original-format image extraction, journalled undo and incremental saves. |
| License | AGPL-3.0-or-later (from Apache-2.0, 2026-10-17) | Required by PyMuPDF for a distributed app. Staying open source also keeps the app eligible for OpenAI's self-service "Sign in with ChatGPT". |
| Process model | PDF engine in a child process | PyMuPDF isn't thread-safe, and a malformed PDF can crash native code. Behind a process boundary that kills a worker, not the window. |
| Look and feel | Apple-inspired theme on Qt's Fusion style | Fusion renders identically everywhere, so one palette and style sheet give the same quiet look on all three platforms. Icons are drawn for this project; SF Symbols' license only allows Apple platforms. |
| AI layer | Thin adapters over official SDKs, no LangChain | The original script depended on two LangChain APIs that were deprecated. Each provider needs its own features (streaming rules, caching, citations, sign-in). |

## How the code is organized

```text
src/pdfchat/
  core/                  no Qt allowed: usable from the CLI, tests and worker processes
    engine/              DocumentEngine protocol, types, errors, PyMuPDFEngine
    worker/              EngineClient (futures, crash restart), server loop, shared-memory slots
    retrieval.py         keyword search over a folder of PDFs (replaced in Phase 2)
    ai/                  Ollama client and prompts (grows into the provider layer in Phase 2)
    paths.py, log.py     per-user folders (overridable by PDFCHAT_*_DIR), logging
  ui/                    PySide6; talks to the engine only through EngineClient
    application.py       QApplication subclass, macOS "Open With"
    theme.py, icons.py   palette, style sheet, light/dark switching, themed SVG icons
    main_window.py       toolbar, tabs, sidebar and inspector panels, empty state
    document_view.py     page view (Phase 0 stand-in for the tiled viewer)
    single_instance.py   hands files to an already running window
    widgets.py, futures.py, settings.py
  app.py, cli.py         entry points: pdfchat (GUI), pdfchat-cli
  selftest.py            offscreen end-to-end check used by CI and installers
tools/make_corpus.py     generates 28 synthetic test PDFs (forms, encryption, damage, tables…)
packaging/               PyInstaller spec and frozen entry points
```

```text
┌─ UI process · PySide6 / Qt Widgets ────────────────────────────────────┐
│ Tabs + split view · PageView (tiles, selection, tool overlays)         │
│ Docks: thumbnails · outline · search · annotations · extract · chat    │
│ Commands + undo · AuthService + token vault · ComputeProfile           │
│ AI service: asyncio thread → provider adapters → Qt signals            │
└─────┬──────────────────────────┬────────────────────────────┬──────────┘
      │ IPC + shared memory      │ JSON-RPC, on demand        │ HTTPS
┌─────▼────────────────┐ ┌───────▼──────────────────┐ ┌───────▼──────────┐
│ Document engine      │ │ ML worker (optional)     │ │ Claude API       │
│ PyMuPDF: render,     │ │ own env: torch, Docling, │ │ OpenAI / ChatGPT │
│ text, search,        │ │ RapidOCR                 │ │ Copilot SDK      │
│ annotations, forms,  │ │ GPU if present, else CPU │ │ Ollama (local)   │
│ pages, images,       │ └──────────────────────────┘ └──────────────────┘
│ fast tables, pyHanko │
└──────────────────────┘
SQLite in the user profile: recents, sessions, chats, FTS5 + vectors
```

The diagram shows the target; Phase 0 implements the UI shell, the document engine and the
local Ollama path.

### Engine process protocol

`EngineClient` starts the engine with `multiprocessing` (spawn on every OS) and sends
`(request_id, method, kwargs)` tuples over a pipe; replies are
`(request_id, ok, result_or_exception)`. Rendered pixels go through a pool of shared-memory
slots instead of the pipe when they fit (16 MB slots; larger renders fall back to the pipe).
Every call returns a `concurrent.futures.Future`; the UI receives results on the GUI thread
through `ui.futures.on_done`. If the engine dies, waiting futures fail with `EngineCrashed` and
the next request starts a new engine that reopens the documents.

## Performance

Measured on the packaged Windows build (Windows 11, 2026-10-17):

| Measure | Result |
| --- | --- |
| Install size | 122 MB (PySide6 ~75 MB, PyMuPDF ~38 MB) |
| Launch to first rendered page | ~0.8 s warm, ~1.8 s on a cold disk cache |
| Memory with a 1,200-page PDF open | ~95 MB private (42 MB window + 53 MB engine) |
| Open a 1,200-page PDF and read all page sizes | ~22 ms |
| Render a simple page at 150 % | ~4 ms in-process, ~7 ms through the engine process |

Rendering, text and search run in MuPDF (C) and painting in Qt (C++); Python orchestrates. The
costs of Python are fixed: interpreter start-up, roughly 40 MB of extra memory per process, and
install size. Hot paths that ever show up in profiles can move to native code (Cython or a Rust
extension) behind the same interfaces.

## Libraries

| Need | Choice | Notes |
| --- | --- | --- |
| Digital signatures | pyHanko (MIT) | PAdES up to B-LTA, .pfx and smartcards, timestamps, validation. Self-described beta: keep opt-in. |
| Tables, fast | PyMuPDF `find_tables()` | Heuristic; strongest on ruled tables; let users draw a box around a table. |
| Tables, smart | Docling (MIT; models Apache-2.0 / CDLA-Permissive) | TableFormer for borderless and merged cells; needs torch, so it lives in the optional GPU pack. |
| OCR | RapidOCR (Apache-2.0, ONNX) | GPU through CUDA, DirectML or CoreML. |
| Export | pandas, openpyxl, tabulate | CSV as `utf-8-sig` for Excel, XLSX, Markdown, TSV/HTML clipboard. |
| Retrieval | SQLite FTS5 + fastembed (`bge-small-en-v1.5`) | numpy similarity is enough for one document. |
| Secrets | keyring + cryptography | Windows Credential Manager caps a secret at 2,560 bytes: keep a key in the keychain and encrypt the token file. |
| Packaging | PyInstaller in GitHub Actions | Every push builds and self-tests: Inno Setup installer and portable zip (Windows), disk images for Apple silicon and Intel (macOS 14+), AppImage and tarball (Linux, built on Ubuntu 22.04 for the oldest supported glibc). A `v*` tag publishes them as a GitHub release. Code signing and notarization come in Phase 9. |

## GPU strategy

| Workload | With a GPU | Without |
| --- | --- | --- |
| Page rendering | Not used; MuPDF rasterizes on the CPU | Same, spread across cores |
| OCR (ONNX Runtime) | CUDA, DirectML (any DX12 GPU on Windows), CoreML | CPU |
| Table structure (torch) | CUDA, MPS, Intel XPU | CPU, limited to selected pages |
| Local LLM (Ollama) | Ollama picks CUDA, ROCm, Metal or Vulkan | Small model on CPU |

- Detect GPU vendor, VRAM, RAM and battery on first launch, benchmark each candidate device for
  a few seconds, and keep what works. Settings: Auto, CPU only, or a specific device.
- The GPU pack installs on demand into its own uv-managed environment
  (`uv pip install --torch-backend=<detected>`), smoke-tests the device, and falls back to the CPU
  build. Note: `auto` maps any Intel display adapter to the XPU build, and the newest CUDA builds
  dropped some older NVIDIA cards.
- `onnxruntime-directml` is frozen at 1.24.4; plan a move to Windows ML.
- torch and onnxruntime no longer ship Intel-Mac builds, so the GPU pack is Apple Silicon only on
  macOS.

## AI providers and sign-in

Verified against the providers' official pages on 2026-10-16:

| Provider | Sign-in | Notes |
| --- | --- | --- |
| OpenAI | "Sign in with ChatGPT": OIDC + PKCE in the system browser, loopback redirect `http://127.0.0.1:<port>/auth/callback` | Preview. Open-source local apps self-register (first authorize with `client_id=dynamic_agent_client`, then reuse the issued id). Responses API with `store:false`, `stream:true`, full history in `input`; no Files upload API. Keep an API-key fallback. |
| GitHub Copilot | GitHub device flow with this project's OAuth app; token passed to `github-copilot-sdk` (GA June 2026) | Gives Copilot's models, Claude and GPT included, on the user's plan. Disable the SDK's built-in shell and file tools. GitHub Models was retired on 2026-07-30. |
| Claude | API key (a "Get key" button opens the Console) | Anthropic does not permit third-party apps to offer Claude account sign-in or handle claude.ai credentials ([terms](https://code.claude.com/docs/en/legal-and-compliance)). Max and Team plans include monthly API credits through a linked Console org. Enterprise: Bedrock, Vertex or Foundry with their browser SSO. |
| Local | Ollama, no sign-in | Uses the GPU automatically. |

Tokens are stored encrypted (key in the OS keychain). No browser-cookie "session handoff": it
breaks provider terms. PDFs may contain prompt injections, so document text always goes to models
as delimited data, and AI tools exposed to models stay read-only.

## Phase plan

Each phase ends with automated checks ("done when").

- [x] **Phase 0: Foundation.** Package layout, UI-free core, CLI, engine process with
  shared-memory renders and crash restart, app shell and theme, single instance, test corpus,
  PyInstaller build, CI on three OSes. *Done when:* builds launch everywhere and the self-test
  renders a page offscreen.
- [ ] **Phase 1: Viewer.** Tiled continuous scrolling, zoom modes, HiDPI, thumbnails, bookmarks,
  links, find, text selection and copy, split view, session restore, printing. *Done when:*
  golden-image tests pass; page 1 of a 1,000-page file appears in under 0.5 s; a corrupt PDF only
  restarts the worker.
- [ ] **Phase 2: AI chat (local + API keys).** Provider interface; Ollama, Claude and OpenAI
  adapters; whole-document or retrieval context; streaming chat panel with clickable citations.
  *Done when:* contract tests pass on recorded responses and a 30-question eval meets its target.
- [ ] **Phase 3: Browser sign-in.** Auth service (loopback PKCE, device flow), encrypted vault,
  Sign in with ChatGPT, Copilot SDK. *Done when:* fake-OAuth-server tests cover failures and
  manual sign-in works with several default browsers on each OS.
- [ ] **Phase 4: Editing core + page management.** Undo stack, save/incremental save, autosave,
  rotate, delete, reorder, merge, split, bookmark editing.
- [ ] **Phase 5: Annotations.** Highlight, underline, strikethrough, sticky notes, ink.
  *Done when:* saved annotations render correctly in PDFium (pypdfium2) in CI and in Acrobat and
  Preview manually.
- [ ] **Phase 6: Forms and signatures.** AcroForm filling; drawn, typed and image signatures;
  pyHanko digital signing and validation.
- [ ] **Phase 7: Extraction (CPU).** Text export, image extraction in original format, snapshot
  tool, table detection and export.
- [ ] **Phase 8: Smart extraction pack (GPU).** Hardware profile, on-demand pack, Docling tables,
  OCR with an invisible text layer.
- [ ] **Phase 9: Ship.** Signed installers, file associations, auto-update, accessibility,
  fuzzing. Optional: an MCP server exposing the open PDF to the user's own AI apps.

## Known gaps

- CI has not run yet; it starts with the first push. The macOS, Linux and installer packaging steps
  have only been exercised there, not on a developer machine.
- Builds aren't code-signed: Windows SmartScreen and macOS Gatekeeper ask users to confirm the
  first launch (the README explains how). Signing and notarization are Phase 9.
- The app icon and README screenshots are generated: `tools/make_icons.py` and
  `tools/make_screenshots.py`.
- The test corpus lacks a digitally signed PDF (added with pyHanko in Phase 6) and right-to-left
  text (needs a bundled font; Phase 1).
- uv-managed Python 3.12 ships 3.12.10, the last 3.12 binary release; security fixes after that
  are source-only. Revisit 3.13 once the Phase 8 GPU stack supports it.
