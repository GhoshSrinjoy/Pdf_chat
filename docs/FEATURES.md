# Feature catalogue

What the leading PDF tools offer, merged into one deduplicated list with a priority and a feasibility
note for our stack (PySide6, PyMuPDF/MuPDF, pyHanko, Docling/RapidOCR). It covers paid desktop
editors, web tools, free viewers and AI-first apps as they stood in October 2026, and feeds the phase
plan in [ARCHITECTURE.md](ARCHITECTURE.md).

## 1. How to read this

**Priority**

- **P0**: expected by anyone switching from Acrobat or Preview.
- **P1**: strong value; common in paid tools.
- **P2**: differentiators.
- **P3**: niche.

**Found in** names only apps whose official pages (feature pages, plan comparisons, help centres,
release notes) or a reputable review confirmed the feature in October 2026. A missing app means "not
verified", not "absent"; "none verified" means no surveyed app was confirmed to have it.

- `$` = needs a paid product or plan from that vendor, as far as its pages say. `Acrobat$` needs
  Standard, Pro, Studio or the AI add-on (not the free Reader); `Foxit$` needs Foxit PDF Editor (not
  the free Reader). PDFelement, Nitro, ABBYY and UPDF's editor are paid products with trials, so they
  always carry `$`. Free web tiers (Smallpdf, iLovePDF, Xodo Web) are rate-limited.
- Apps: Acrobat (Reader, Standard, Pro, Studio, AI Assistant); Foxit (PDF Reader, PDF Editor 2026.2);
  PDF Expert (Readdle; Mac and iOS only, no Windows app); PDFelement (Wondershare, v13); Nitro (Nitro
  PDF Pro 26); ABBYY (FineReader PDF 16, no AI assistant); PDF-XChange (Windows; Editor 11, Editor
  Plus, PDF-XChange Pro); Smallpdf; iLovePDF; Xodo (Web, PDF Studio, Mobile); Drawboard (Drawboard PDF,
  Windows and iPad); Okular (26.08, Linux and Windows); SumatraPDF (Windows; 3.6.1, as the 3.7
  pre-release that adds editing, signing, OCR and AI chat is not counted); Preview (macOS); Edge
  (Microsoft Edge's PDF reader); Zotero (Zotero 10's reader, which keeps annotations in its database);
  ChatPDF; Humata; UPDF (editor and UPDF AI); AskYourPDF.

**Feasibility**: Easy = existing PyMuPDF/Qt APIs plus UI. Medium = our own logic on top, or an optional
dependency. Hard = a missing engine capability, native per-OS code, or a server. "(tested)" = checked
against PyMuPDF 1.28.2 in the project environment on 2026-10-17.

## 2. Features by category

### 2.1 View & navigate

| Feature | Found in | Priority | Feasibility with our stack |
| --- | --- | --- | --- |
| Continuous scroll; single, two-page and cover-page layouts | Acrobat, Foxit, PDF Expert, PDFelement$, Nitro$, ABBYY$, PDF-XChange, Xodo, Okular, SumatraPDF, Preview, Edge, Zotero, UPDF | P0 | Easy: tiled page view over engine renders (Phase 1) |
| Zoom: fit width/page, actual size, Ctrl+wheel and pinch, marquee zoom | Acrobat, Foxit, PDF Expert, PDFelement$, Nitro$, PDF-XChange, Xodo, Okular, SumatraPDF, Preview, Edge | P0 | Easy: re-render visible tiles at the new scale; pinch via Qt native gesture events |
| Page thumbnails sidebar | Acrobat, Foxit, PDF Expert, PDFelement$, Nitro$, ABBYY$, iLovePDF, Xodo, Okular, Preview, Zotero, UPDF | P0 | Easy: low-DPI `get_pixmap` in the engine, cached per page |
| Outline (bookmarks) panel | Acrobat, Foxit, PDF Expert, PDFelement$, Nitro$, ABBYY$, PDF-XChange, Xodo, Okular, SumatraPDF, Preview, Edge, Zotero, UPDF | P0 | Easy: `Document.get_toc(simple=False)` |
| Links with back/forward history | Acrobat, Foxit, Nitro$, ABBYY$, PDF-XChange, Okular, SumatraPDF | P0 | Easy: `Page.get_links()` + history stack; confirm before opening external URLs |
| Go to page by number or page label | Acrobat, Foxit, PDF Expert, Nitro$, ABBYY$, Okular, SumatraPDF, Preview, Edge | P0 | Easy: `Page.get_label()`, `Document.get_page_labels()` |
| Tabs for multiple documents | Acrobat, Foxit, PDF Expert, PDFelement$, Nitro$, ABBYY$, PDF-XChange, iLovePDF, Xodo, Okular, SumatraPDF, Preview, Zotero, UPDF | P0 | Easy (done in Phase 0) |
| Reopen at last position; restore the previous session | Acrobat, Foxit, Nitro$, PDF-XChange, Okular, SumatraPDF, Preview, Zotero | P0 | Easy: per-file view state in the SQLite profile |
| Rotate view (temporary, not saved) | Acrobat, Foxit, PDFelement$, Nitro$, ABBYY$, PDF-XChange, Xodo$, Okular, SumatraPDF, Preview, Edge | P1 | Easy: rotation matrix at render time |
| Split view: two places in one document, or two documents side by side | Acrobat, Foxit, PDF Expert, PDFelement$, Nitro$, PDF-XChange, Xodo$, Drawboard$, Zotero | P1 | Medium: second PageView on the same engine document; optional linked scrolling |
| Full screen and presentation mode | Acrobat, Foxit, PDF Expert, PDFelement$, Nitro$, ABBYY$, PDF-XChange, Xodo$, Okular, SumatraPDF, Preview, UPDF | P1 | Easy: frameless full-screen view; `/Trans` page transitions are P3 |
| Attachments panel: open and save embedded files | Foxit, Nitro$, ABBYY$, PDF-XChange, Okular | P1 | Easy: `embfile_names()`/`embfile_get()`, `Annot.get_file()` |
| Layers (optional content) panel | Acrobat, Foxit, Nitro$, PDF-XChange, Xodo$, Okular | P2 | Easy: `layer_ui_configs()`, `set_layer_ui_config()` |
| Open EPUB, XPS, CBZ, FB2, MOBI, SVG, images, TXT and Markdown | Okular, SumatraPDF, Preview (images), Zotero (EPUB, web snapshots) | P2 | Easy: MuPDF opens them; reflowable formats re-paginate via `Document.layout()` |
| Reload automatically when the file changes on disk | Okular, SumatraPDF | P2 | Easy: QFileSystemWatcher + reopen at the same position (LaTeX workflows) |
| DjVu files | Okular, SumatraPDF | P3 | Hard: not in MuPDF; needs DjVuLibre (GPL) bindings or an external converter |

### 2.2 Reading comfort

| Feature | Found in | Priority | Feasibility with our stack |
| --- | --- | --- | --- |
| Dark UI that follows the OS | Acrobat, Foxit, PDF Expert, Nitro$, ABBYY$, PDF-XChange, iLovePDF, Xodo, Drawboard, SumatraPDF, Zotero, UPDF | P0 | Easy (done in Phase 0) |
| Page colour modes: dark/inverted, sepia, custom paper and text colours | Acrobat, Foxit, PDF Expert, PDFelement$, PDF-XChange, Xodo, Okular, SumatraPDF, Zotero, UPDF | P1 | Easy: invert/tint pixmaps (`Pixmap.invert_irect`, `tint_with`); keeping photos un-inverted is Medium (mask rects from `get_image_info`) |
| Read aloud | Acrobat, Foxit, PDF Expert, PDFelement$, Nitro$, PDF-XChange, Xodo$, Okular, Edge, Zotero, UPDF | P1 | Medium: QtTextToSpeech is in PySide6-Addons, not Essentials; or SAPI / AVSpeechSynthesizer / speech-dispatcher directly; highlight the current word from `get_text("words")` |
| Reflow / reading mode (single column, adjustable font) | Acrobat, Foxit, PDF Expert, iLovePDF, Zotero | P2 | Medium: HTML from `get_text("dict")` or pymupdf4llm Markdown in a QTextBrowser; reading order is heuristic |
| Personal bookmarks and favourites (kept outside the PDF) | PDF Expert, Xodo, Drawboard, Okular, SumatraPDF, Preview | P2 | Easy: SQLite table keyed by file hash |
| Auto-scroll | Acrobat, Foxit, PDF-XChange, Xodo$, Okular, UPDF | P3 | Easy: timer-driven scrolling |
| Look up a selected word in a dictionary | Foxit, Drawboard, Preview | P3 | Medium: macOS Dictionary Services via PyObjC; elsewhere the AI "define" action |

### 2.3 Select, copy & search

| Feature | Found in | Priority | Feasibility with our stack |
| --- | --- | --- | --- |
| Text selection and copy (character-accurate, reading order, across pages) | Acrobat, Foxit, PDF Expert, Nitro$, ABBYY$, PDF-XChange, Xodo, Okular, SumatraPDF, Preview, Edge, Zotero | P0 | Medium: char boxes from `get_text("rawdict")`, `TEXT_DEHYPHENATE`; right-to-left text needs bidi ordering |
| Find: case and whole-word options, results list with context, highlight all | Acrobat, Foxit, PDF Expert, PDFelement$, Nitro$, ABBYY$, PDF-XChange, Xodo, Okular, SumatraPDF, Preview, Edge | P0 | Easy: `search_for(quads=True)` per page in the engine, streamed to the UI |
| Snapshot: copy an area as an image | Acrobat, Foxit, PDF Expert, PDFelement$, Nitro$, ABBYY$, PDF-XChange, Xodo$, Drawboard$, Okular, Preview | P1 | Easy: `get_pixmap(clip=rect, dpi=...)` to the clipboard |
| Rectangular (column) text selection | Foxit, ABBYY$, Okular, SumatraPDF | P1 | Easy: `get_text(clip=rect)` |
| Search across many files (indexed folders/library) | Acrobat, Foxit, PDF Expert, PDF-XChange, Zotero | P1 | Medium: SQLite FTS5 index (planned) with page-level hits |
| Regex and pattern search (emails, phone numbers, dates) | Foxit, PDF-XChange$ | P2 | Medium: regex over extracted text, mapped back to character quads |
| Search comments and bookmarks | Acrobat, Foxit, PDF Expert, ABBYY$, PDF-XChange, Zotero | P2 | Easy: annotation `info` and TOC titles |
| Copy text from scanned pages on demand | Acrobat$, ABBYY$, PDF-XChange, Drawboard$, Preview | P2 | Medium: OCR the page or the selected rectangle with RapidOCR; cache per page |

### 2.4 Annotate & comment

| Feature | Found in | Priority | Feasibility with our stack |
| --- | --- | --- | --- |
| Highlight, underline, strikeout, squiggly | Acrobat, Foxit, PDF Expert, PDFelement$, Nitro$, ABBYY$, PDF-XChange, Smallpdf, iLovePDF, Xodo, Drawboard, Okular, SumatraPDF, Preview, Edge, Zotero, UPDF$ | P0 | Easy: `add_highlight_annot(quads)` etc.; MuPDF writes appearance streams |
| Sticky notes (comments) | Acrobat, Foxit, PDF Expert, PDFelement$, Nitro$, ABBYY$, PDF-XChange, Smallpdf, iLovePDF, Xodo, Drawboard, Okular, SumatraPDF, Preview, Edge, Zotero, UPDF$ | P0 | Easy: `add_text_annot`; reply threads via `set_irt_xref`, review status via `/State` |
| Free text, typewriter and callouts | Acrobat, Foxit, PDF Expert, PDFelement$, Nitro$, ABBYY$, PDF-XChange, Smallpdf, iLovePDF, Xodo, Drawboard, Okular, SumatraPDF, Preview, Edge, Zotero, UPDF$ | P0 | Easy: `add_freetext_annot(callout=..., richtext=...)` |
| Freehand ink and eraser | Acrobat, Foxit, PDF Expert, PDFelement$, Nitro$, ABBYY$, PDF-XChange, Smallpdf, iLovePDF, Xodo, Drawboard, Okular, Preview, Edge, Zotero, UPDF$ | P0 | Medium: `add_ink_annot`; PDF ink has one width, so pressure needs segmented strokes or a custom appearance; QTabletEvent gives pressure |
| Shapes: rectangle, ellipse, line, arrow, polygon, cloud | Acrobat, Foxit, PDF Expert, PDFelement$, Nitro$, ABBYY$, PDF-XChange, Smallpdf, iLovePDF, Xodo, Drawboard, Okular, Preview, UPDF$ | P0 | Easy: `add_rect_annot`, `add_line_annot` + `set_line_ends`, `add_polygon_annot`, `set_border(clouds=...)` |
| Comments panel: list and jump; filter and sort | Acrobat, Foxit, PDF Expert, PDFelement$, Nitro$, ABBYY$, PDF-XChange, Xodo$, Drawboard, Okular, Preview, Zotero, UPDF$ | P0 | Easy: list built from `page.annots()` in the engine; filter by type, author, colour, status |
| Stamps: standard, custom image, dynamic (name/date) | Acrobat, Foxit, PDF Expert, PDFelement$, Nitro$, ABBYY$, PDF-XChange, Xodo$, Drawboard$, Okular, UPDF$ | P1 | Easy: `add_stamp_annot(rect, stamp=...)` takes a stock stamp number or an image (tested); dynamic text rendered into the image |
| Area highlight (for images and scans) | Foxit, PDF-XChange, Zotero | P1 | Easy: square annotation with multiply blend (`set_blendmode`) |
| Tool presets and favourites | Foxit$, PDF Expert, PDF-XChange, Xodo$, Drawboard$, Okular | P1 | Easy: per-tool styles in settings |
| Hide/show and flatten annotations | Acrobat, Foxit, PDF Expert, PDFelement$, Nitro$, PDF-XChange, Xodo$, SumatraPDF, Preview | P1 | Easy: render with `annots=False`; flatten with `Document.bake()` |
| Export annotations as Markdown/notes with page links | Foxit$, PDF Expert, PDFelement$, Drawboard$, Zotero | P2 | Easy: annotation text + marked-up text via `get_text(clip=...)` |
| Import/export comments (FDF/XFDF) and comment summaries | Acrobat, Foxit, PDF Expert, PDFelement$, Nitro$, PDF-XChange, Xodo$, Zotero, UPDF$ | P2 | Medium: PyMuPDF has no XFDF; write our own serializer; summary PDF via `Story` |
| Measure distance, perimeter and area with scale calibration | Acrobat$, Foxit, PDF Expert$, PDFelement$, Nitro$, PDF-XChange, Xodo$, Drawboard$, UPDF$ | P2 | Medium: line/polygon annotations plus `/Measure` dictionaries via `xref_set_key` |
| Attach a file to a comment | Acrobat, Foxit, PDF Expert, PDFelement$, Nitro$, PDF-XChange, Xodo$, Drawboard$, UPDF$ | P3 | Easy: `add_file_annot` |
| Proofreading marks: insert and replace text | Acrobat, Foxit, Nitro$, ABBYY$, PDF-XChange, UPDF$ | P3 | Easy: `add_caret_annot` grouped with a strikeout |

### 2.5 Edit page content

| Feature | Found in | Priority | Feasibility with our stack |
| --- | --- | --- | --- |
| Add text boxes as page content | Acrobat$, Foxit$, PDFelement$, Nitro$, ABBYY$, PDF-XChange$, Smallpdf, iLovePDF, Drawboard, UPDF$ | P1 | Easy: `insert_htmlbox` / `insert_textbox` with embedded fonts |
| Edit existing text in place (font matching, paragraph reflow) | Acrobat$, Foxit$, PDF Expert$, PDFelement$, Nitro$, ABBYY$, PDF-XChange$, Smallpdf$, iLovePDF, Xodo, UPDF$ | P1 | Hard: MuPDF has no layout engine for editing; approach: redact the span (keep images/graphics) + re-insert with `insert_htmlbox` in the original font if fully embedded, else a close fallback |
| Add, replace, delete and resize images | Acrobat$, Foxit$, PDF Expert$, PDFelement$, Nitro$, ABBYY$, PDF-XChange, Smallpdf, iLovePDF, Xodo$, Drawboard, UPDF$ | P1 | Medium: `insert_image`, `replace_image`, `delete_image`; moving one means rewriting its content-stream matrix or delete + re-insert |
| Add and edit links; turn URLs into links | Acrobat$, Foxit$, PDF Expert$, PDFelement$, Nitro$, ABBYY$, PDF-XChange, Xodo$, Drawboard$, UPDF$ | P1 | Easy: `insert_link`, `update_link`; URL regex over page text |
| Header/footer, page numbers, Bates numbering | Acrobat$, Foxit$, PDF Expert, PDFelement$, Nitro$, ABBYY$, PDF-XChange$, Smallpdf, iLovePDF, Xodo$, Drawboard, UPDF$ | P1 | Easy: `insert_htmlbox` per page; Bates across a file set is Medium |
| Watermark and background | Acrobat$, Foxit$, PDFelement$, Nitro$, ABBYY$, PDF-XChange$, Smallpdf, iLovePDF, Xodo$, Drawboard, UPDF$ | P1 | Easy: `insert_text(morph=..., fill_opacity=...)`; `show_pdf_page(overlay=False)` for backgrounds |
| Edit document properties and XMP metadata | Acrobat$, Foxit$, Nitro$, ABBYY$, PDF-XChange, Xodo$ | P1 | Easy: `set_metadata`, `set_xml_metadata` |
| Find and replace text | Acrobat$, Foxit$, PDFelement$, Nitro$, ABBYY$, PDF-XChange$, UPDF$ | P2 | Hard: built on in-place text editing |
| Spell check (comments, form fields, added text) | Acrobat$, Foxit, PDFelement$, Nitro$, PDF-XChange | P3 | Medium: Hunspell dictionaries + QSyntaxHighlighter |
| Edit vector graphics | Foxit$, PDFelement$, PDF-XChange$ | P3 | Hard: content-stream editing; `get_drawings` only reads paths |
| Edit text in scanned pages | Acrobat$, Foxit$, PDFelement$, Nitro$, ABBYY$, PDF-XChange$ | P3 | Hard: OCR + background inpainting + text editing |

### 2.6 Forms

| Feature | Found in | Priority | Feasibility with our stack |
| --- | --- | --- | --- |
| Fill interactive forms (text, check box, radio, list, combo) with tab order | Acrobat, Foxit, PDF Expert, PDFelement$, Nitro$, ABBYY$, PDF-XChange, Smallpdf, iLovePDF, Xodo, Drawboard, Okular, Preview, Edge, UPDF$ | P0 | Easy: PyMuPDF `Widget` + `update()`; MuPDF regenerates appearances |
| Fill flat forms: click to type, check marks, dates | Acrobat, Foxit, PDF Expert, PDF-XChange, Smallpdf, Preview | P0 | Easy: FreeText annotations; snap to lines and boxes from `get_drawings` |
| Calculations, formatting and validation scripts | Acrobat$, Foxit$, PDF Expert, Nitro$, ABBYY$, PDF-XChange$, Xodo$, UPDF$ | P1 | Medium: MuPDF's JavaScript via `pymupdf.mupdf.pdf_enable_js` + `pdf_calculate_form` (tested: runs a calculate script); wire keystroke/format events |
| Create and edit form fields manually (all types, properties) | Acrobat$, Foxit$, PDFelement$, Nitro$, ABBYY$, PDF-XChange$, Xodo$, UPDF$ | P1 | Medium: `add_widget` and Widget properties incl. `script_*`; property inspector UI |
| Flatten form fields | Acrobat$, Foxit$, PDF Expert, PDFelement$, Nitro$, PDF-XChange$, Smallpdf, Xodo, UPDF$ | P1 | Easy: `Document.bake(widgets=True)` |
| Detect fields automatically to make a flat form fillable | Acrobat$, Foxit$, PDFelement$, Nitro$, PDF-XChange$, iLovePDF, UPDF$ | P2 | Hard: heuristics on `get_drawings` lines/boxes plus an optional detection model; create with `add_widget` |
| Import/export form data (FDF, XFDF, XML, CSV, JSON) | Acrobat$, Foxit, PDFelement$, Nitro$, ABBYY$, PDF-XChange, Xodo$, UPDF$ | P2 | Medium: CSV/JSON from widgets is trivial; FDF/XFDF serializer is ours |
| Autofill from a saved profile | Acrobat, Preview | P2 | Medium: match field names/labels; optional AI mapping |
| XFA forms | Acrobat, Foxit, PDF Expert (static only), PDFelement$ | P3 | Hard: MuPDF does not support XFA (see out of scope) |

### 2.7 Sign (electronic + digital)

| Feature | Found in | Priority | Feasibility with our stack |
| --- | --- | --- | --- |
| Draw, type or import a signature and initials; reuse saved ones | Acrobat, Foxit, PDF Expert, PDFelement$, Nitro$, ABBYY$, PDF-XChange, Smallpdf, iLovePDF, Xodo, Drawboard, Preview, Edge (ink only), UPDF$ | P0 | Easy: ink/stamp annotation; store templates encrypted (keyring key) |
| Validate signatures: signature panel, signer, changes since signing | Acrobat, Foxit, PDFelement$, Nitro$, ABBYY$, PDF-XChange, Xodo$, Okular, Edge, UPDF$ | P0 | Medium: pyHanko validation with difference analysis; trust = OS roots, user imports, EU trusted lists (pyHanko supports them) |
| Sign with a certificate (.pfx/.p12), visible or invisible | Acrobat, Foxit, PDFelement$, Nitro$, ABBYY$, PDF-XChange, Xodo$, Okular, UPDF$ | P1 | Medium: pyHanko PKCS#12 signer; it appends an incremental update, so sign last and never full-rewrite afterwards |
| Timestamps and long-term validation (PAdES B-T, B-LT, B-LTA) | Acrobat, Foxit, Nitro$, ABBYY$, PDF-XChange, iLovePDF$, Xodo$ | P1 | Medium: pyHanko RFC 3161 timestamper and validation-info embedding |
| Add signature fields; several signers | Acrobat, Foxit$, PDFelement$, Nitro$, ABBYY$, PDF-XChange, Smallpdf, iLovePDF, Xodo$ | P2 | Easy: pyHanko signature-field helpers or PyMuPDF signature widgets (tested) |
| Certify a document (allowed changes) | Acrobat, Foxit$, Nitro$, PDF-XChange | P2 | Easy once signing works: pyHanko DocMDP certification |
| Create a self-signed digital ID | Acrobat, Foxit, PDFelement$, Nitro$, PDF-XChange, Xodo$ | P2 | Easy: `cryptography` X.509 builder exported as PKCS#12 |
| Smartcards, USB tokens and OS certificate stores | Acrobat, Foxit, PDFelement$, Nitro$, ABBYY$, PDF-XChange | P2 | Hard: PKCS#11 via pyHanko; Windows store and macOS keychain need native bridges |
| Request signatures from others (send, track, audit trail) | Acrobat, Foxit$, PDFelement$, Nitro$, PDF-XChange (via DocuSign), Smallpdf, iLovePDF, Xodo, UPDF | P3 | Hard: needs a hosted service (see out of scope) |

### 2.8 Protect & redact

| Feature | Found in | Priority | Feasibility with our stack |
| --- | --- | --- | --- |
| Password protection (AES-256) with permissions | Acrobat$, Foxit$, PDF Expert$, PDFelement$, Nitro$, ABBYY$, PDF-XChange, Smallpdf, iLovePDF, Xodo$, Preview, UPDF$ | P0 | Easy: `save(encryption=PDF_ENCRYPT_AES_256, owner_pw=..., user_pw=..., permissions=...)` (tested) |
| Redaction: mark text or areas, review, apply (true removal) | Acrobat$, Foxit$, PDF Expert$, PDFelement$, Nitro$, ABBYY$, PDF-XChange$, Smallpdf, iLovePDF, Xodo, Drawboard$, Preview, UPDF$ | P1 | Easy: `add_redact_annot` + `apply_redactions(images=PDF_REDACT_IMAGE_PIXELS)` (tested: text is removed) |
| Search and redact patterns (emails, phone numbers, IDs), whole pages | Acrobat$, Foxit$, PDF Expert$, PDFelement$, Nitro$, ABBYY$, PDF-XChange$, iLovePDF, UPDF$ | P1 | Medium: regex search mapped to quads, then a review list before applying |
| Remove security (with the owner password) | Acrobat$, Foxit$, PDF-XChange, Smallpdf, iLovePDF | P1 | Easy: authenticate as owner, save with `encryption=PDF_ENCRYPT_NONE` |
| Sanitize: metadata, JavaScript, attachments, hidden text, links | Acrobat$, Foxit$, Nitro$, ABBYY$, PDF-XChange$, Xodo$ | P1 | Easy: `Document.scrub()` |
| AI-assisted detection of sensitive information | Acrobat$, Foxit$, PDFelement$, Nitro$, iLovePDF$ | P2 | Medium: local NER (e.g. Presidio, MIT) or the model proposes redactions for review |
| Certificate (public-key) encryption | Acrobat$, Foxit$, Nitro$ | P3 | Medium: pyHanko public-key security handler |
| Microsoft Purview sensitivity labels | Acrobat$, Foxit$, Nitro$, PDF-XChange$, Edge$ | P3 | Hard: proprietary SDK (see out of scope) |

### 2.9 Organize pages

| Feature | Found in | Priority | Feasibility with our stack |
| --- | --- | --- | --- |
| Page grid: reorder by drag and drop, multi-select, rotate, delete, duplicate | Acrobat$, Foxit$, PDF Expert$, PDFelement$, Nitro$, ABBYY$, PDF-XChange$, Smallpdf, iLovePDF, Xodo, Drawboard, Preview, Zotero, UPDF$ | P0 | Easy: `move_page`, `set_rotation`, `delete_pages`, `fullcopy_page`; journalled undo |
| Insert pages: blank, from another file, from images, from the clipboard | Acrobat$, Foxit$, PDFelement$, Nitro$, ABBYY$, PDF-XChange$, Xodo$, Preview, UPDF$ | P0 | Easy: `new_page`, `insert_pdf`, `insert_file` |
| Merge files | Acrobat$, Foxit$, PDF Expert$, PDFelement$, Nitro$, ABBYY$, PDF-XChange$, Smallpdf, iLovePDF, Xodo$, Drawboard, Preview, UPDF$ | P0 | Easy: `insert_pdf` / `insert_file` (non-PDF converted by MuPDF) |
| Extract pages; split by ranges, every N pages, top-level bookmarks or file size | Acrobat$, Foxit$, PDF Expert$, PDFelement$, Nitro$, ABBYY$, PDF-XChange$, Smallpdf, iLovePDF, Xodo$, Drawboard, Preview, UPDF$ | P0 | Easy: `insert_pdf(from_page=..., to_page=...)` into new documents; size-based splitting is Medium (iterative saves) |
| Replace pages | Acrobat$, Foxit$, PDFelement$, PDF-XChange$, UPDF$ | P1 | Easy: delete + `insert_pdf` at the index |
| Crop pages and set page boxes; scale to A4/Letter | Acrobat$, Foxit$, PDF Expert, PDFelement$, Nitro$, ABBYY$, PDF-XChange$, iLovePDF, Xodo, Preview, UPDF$ | P1 | Easy: `set_cropbox`; scaling via `show_pdf_page` onto new pages |
| Edit bookmarks: add, rename, nest, reorder; generate from headings | Acrobat$, Foxit$, PDF Expert$, PDFelement$, Nitro$, ABBYY$, PDF-XChange, Xodo$ | P1 | Easy: `set_toc`; generation is Medium (font-size heuristics or pymupdf-layout, AGPL) |
| Drag pages between documents | Acrobat$, Nitro$, PDF-XChange$, Preview | P1 | Medium: cross-document `insert_pdf` + drag-and-drop between views |
| Edit page labels (i, ii, 1, A-1) | Acrobat$, Foxit$, PDF Expert, PDFelement$, Nitro$ | P2 | Easy: `set_page_labels` (tested) |
| Remove blank pages; interleave odd/even scans | Acrobat$, Foxit$, PDFelement$, ABBYY$, PDF-XChange$ | P3 | Easy: blank = no text and `Pixmap.is_unicolor`; interleave with `select()` |

### 2.10 Create, convert & export

| Feature | Found in | Priority | Feasibility with our stack |
| --- | --- | --- | --- |
| Images (JPG, PNG, TIFF, HEIC) to PDF | Acrobat$, Foxit$, PDF Expert$, PDFelement$, Nitro$, ABBYY$, PDF-XChange$, Smallpdf, iLovePDF, Xodo, Drawboard, Preview, UPDF$ | P0 | Easy: open image + `convert_to_pdf()`; HEIC needs pillow-heif |
| PDF to images (PNG, JPEG, TIFF) | Acrobat$, Foxit$, PDF Expert$, PDFelement$, Nitro$, ABBYY$, PDF-XChange, Smallpdf, iLovePDF, Xodo, Drawboard, Preview, UPDF$ | P0 | Easy: `get_pixmap(dpi=...)` |
| Compress / optimize with presets | Acrobat$, Foxit$, PDF Expert$, PDFelement$, Nitro$, ABBYY$, PDF-XChange$, Smallpdf, iLovePDF, Xodo, Drawboard, Preview, UPDF$ | P0 | Easy: `rewrite_images(dpi_target=..., quality=...)`, `subset_fonts()`, `ez_save(garbage=4, use_objstms=1)` |
| PDF to Word, Excel and PowerPoint | Acrobat$, Foxit$, PDF Expert$, PDFelement$, Nitro$, ABBYY$, PDF-XChange$, Smallpdf, iLovePDF, Xodo, Drawboard, UPDF$ | P1 | Medium: DOCX/ODT from MuPDF's built-in writer (Extract; tested via low-level `fz_new_document_writer`), or pdf2docx (MIT, unmaintained) for more layout; XLSX from detected tables; PPTX via python-pptx |
| Office (Word, Excel, PowerPoint) to PDF | Acrobat$, Foxit$, PDF Expert$, PDFelement$, Nitro$, ABBYY$, PDF-XChange, Smallpdf, iLovePDF, Xodo, Drawboard, UPDF$ | P1 | Medium: LibreOffice headless (`soffice --convert-to pdf`) when installed; MuPDF's Office import is PyMuPDF Pro (commercial) |
| PDF to text, HTML and Markdown | Acrobat, Foxit$, PDF Expert$, PDFelement$, Nitro$, ABBYY$, PDF-XChange, iLovePDF, Xodo, Drawboard, Okular, UPDF$ | P1 | Easy: `get_text("text")`, `get_text("html")`; Markdown via pymupdf4llm (AGPL, like PyMuPDF) |
| Extract images | Acrobat$, Foxit$, PDFelement$, Nitro$, iLovePDF | P1 | Easy: `extract_image(xref)` keeps the original format |
| Tables to CSV/XLSX (auto-detect or draw a box) | Acrobat$, Foxit$, Nitro$, ABBYY$, Okular (copy only), UPDF$ | P1 | Medium: `find_tables()` (tested) for ruled tables, Docling for borderless; openpyxl |
| Repair damaged PDFs | iLovePDF | P1 | Easy: MuPDF repairs on open; `ez_save(garbage=4)` writes a clean file |
| Other formats to PDF: EPUB, XPS, SVG, TXT, Markdown, CBZ | Acrobat$ (XPS), ABBYY$ (SVG), Smallpdf (EPUB, TXT), Xodo$ (SVG) | P2 | Easy: `convert_to_pdf()` (tested with TXT, SVG, Markdown) |
| HTML or web page to PDF | Acrobat$, Foxit$, PDFelement$, Nitro$, ABBYY$, PDF-XChange$, Smallpdf, iLovePDF, Drawboard | P2 | Medium: simple HTML via `Story`; real web pages need QtWebEngine (PySide6-Addons, large) |
| PDF/A conversion and validation; PDF/X, PDF/E preflight | Acrobat$, Foxit$, PDFelement$, Nitro$, ABBYY$, PDF-XChange, Smallpdf, iLovePDF, Xodo, Drawboard, UPDF$ | P2 | Hard: MuPDF writes no PDF/A; Ghostscript (AGPL) converts and veraPDF (Java) validates, both external |
| Convert to grayscale | Foxit$, PDF Expert, PDF-XChange$, Preview | P2 | Easy: `Document.recolor(1)` (tested) |
| Add and extract file attachments | Acrobat$, Foxit$, PDFelement$, ABBYY$, PDF-XChange, Okular | P2 | Easy: `embfile_add` / `embfile_get` |
| New blank PDF or PDF from clipboard | Acrobat$, Foxit$, PDFelement$, Nitro$, ABBYY$, PDF-XChange, Xodo$ | P2 | Easy: `new_page` / clipboard image to PDF |
| Virtual PDF printer | Acrobat$, Foxit$, PDFelement$, Nitro$, PDF-XChange (non-commercial), Xodo$ | P3 | Hard: a printer driver per OS; all three OSes already print to PDF |

### 2.11 OCR & scanning

| Feature | Found in | Priority | Feasibility with our stack |
| --- | --- | --- | --- |
| OCR scans into searchable PDF (invisible text layer), many languages | Acrobat$, Foxit$, PDF Expert$, PDFelement$, Nitro$, ABBYY$, PDF-XChange, Smallpdf, iLovePDF, Xodo, Drawboard$, UPDF$ | P1 | Medium: RapidOCR boxes + `insert_text(render_mode=3)` (tested: searchable); PyMuPDF's Tesseract path needs a Tesseract install |
| Detect image-only pages and offer OCR | Acrobat$, Foxit$, Nitro$, ABBYY$ | P1 | Easy: no text + full-page image (`get_image_info`) |
| OCR a selected region | Foxit$, ABBYY$, PDF-XChange | P2 | Easy once OCR exists: clip render + RapidOCR |
| Image clean-up: deskew, crop, perspective, despeckle, enhance | Acrobat$, Foxit$, PDF Expert, Nitro$, ABBYY$, PDF-XChange, Smallpdf, Xodo$ | P2 | Medium: OpenCV (Apache-2.0) in the optional ML pack |
| Scan from a scanner (TWAIN/WIA, ImageCapture, SANE) | Acrobat$, Foxit$, PDFelement$, Nitro$, ABBYY$, PDF-XChange$, Xodo$, Preview | P2 | Hard: a different backend per OS |
| Capture from a phone camera | Acrobat, PDF Expert, ABBYY$, Smallpdf, iLovePDF, Xodo, Preview | P3 | Hard: needs a companion app or local upload page; macOS Continuity Camera via PyObjC |
| Review and correct uncertain OCR words | Acrobat$, Foxit$, Nitro$, ABBYY$ | P3 | Medium: RapidOCR gives per-box confidence; editing UI |
| Batch and hot-folder OCR | Acrobat$, Foxit$, PDFelement$, Nitro$, ABBYY$, PDF-XChange$, Xodo$ | P3 | Medium: batch runner + folder watcher |

### 2.12 Compare

| Feature | Found in | Priority | Feasibility with our stack |
| --- | --- | --- | --- |
| Compare two versions: text changes, change list, report | Acrobat$, Foxit$, PDFelement$, Nitro$, ABBYY$, PDF-XChange$, iLovePDF, Xodo, UPDF$ | P1 | Medium: word diff (difflib) over `get_text("words")` with boxes; highlight in a split view |
| Visual overlay comparison (drawings, scans) | Acrobat$, Nitro$, iLovePDF, Xodo | P2 | Medium: render both at the same DPI, numpy pixel diff, coloured overlay |
| AI summary of the differences | Acrobat$, PDFelement$, Humata | P2 | Easy once diff + chat exist: send the diff, not the files |
| Compare across formats (Word vs PDF) and scans | Acrobat$, Nitro$, ABBYY$, Xodo | P3 | Hard: needs Office conversion and OCR first |

### 2.13 Batch & automation

| Feature | Found in | Priority | Feasibility with our stack |
| --- | --- | --- | --- |
| Run one action on many files (compress, OCR, watermark, convert, protect) | Acrobat$, Foxit$, PDFelement$, Nitro$, ABBYY$, PDF-XChange$, Smallpdf$, iLovePDF, Xodo$, UPDF$ | P1 | Medium: job queue over engine processes with progress and a report |
| Saved action sequences (Action Wizard style) | Acrobat$, Foxit$, Nitro$, ABBYY$, PDF-XChange$, iLovePDF$, Xodo$ | P2 | Medium: JSON recipes of engine operations |
| Command line | Acrobat$, Foxit$, Nitro$, ABBYY$, PDF-XChange, Xodo$, Okular, SumatraPDF | P2 | Easy: extend `pdfchat-cli` (exists) |
| Watched (hot) folders | Acrobat$, ABBYY$, PDF-XChange$ | P3 | Medium: folder watcher + recipes |
| Web API / Zapier-style integrations | Nitro$, iLovePDF, ChatPDF, Humata, AskYourPDF | P3 | Hard: needs a hosted service (out of scope) |

### 2.14 Accessibility

| Feature | Found in | Priority | Feasibility with our stack |
| --- | --- | --- | --- |
| Keyboard-operable, screen-reader-friendly UI | Acrobat, Foxit, ABBYY$, PDF-XChange, Okular, Preview, Edge, Zotero | P0 | Medium: Qt maps widgets to UIA / NSAccessibility / AT-SPI; we owe names, focus order, shortcuts |
| Expose page text to screen readers (tag order when present) | Acrobat, Foxit, Edge | P1 | Hard: custom `QAccessibleInterface` + `QAccessibleTextInterface` per page (PySide6 has `QAccessible.installFactory`); structure via `TEXT_COLLECT_STRUCTURE` |
| Honour OS high contrast and text scaling | Foxit, Xodo$, Okular, Edge | P1 | Easy: OS palette + page recolouring |
| Accessibility checker with report | Acrobat$, Foxit$, PDF-XChange | P3 | Hard: PDF/UA (Matterhorn) rule engine |
| Autotag; edit reading order, tags and alt text | Acrobat$, Foxit$, Nitro$, ABBYY$, PDF-XChange | P3 | Hard: write a structure tree via the low-level xref API; layout from Docling |

### 2.15 AI features

| Feature | Found in | Priority | Feasibility with our stack |
| --- | --- | --- | --- |
| Chat with a document, with page citations | Acrobat, Foxit, PDF Expert$, PDFelement$, Nitro$, PDF-XChange, Smallpdf, Xodo, Edge, ChatPDF, Humata, UPDF, AskYourPDF | P1 | Medium: planned Phase 2; citations jump to and highlight the quoted span (matched to char boxes) |
| One-click summary | Acrobat, Foxit, PDF Expert$, PDFelement$, Nitro$, PDF-XChange, Smallpdf, iLovePDF$, Xodo, Edge, ChatPDF, Humata, UPDF, AskYourPDF$ | P1 | Easy once chat exists; keep page references in the bullets |
| Ask about a selection: explain, define, rewrite | Acrobat$, Foxit, PDF Expert$, PDFelement$, Nitro$, PDF-XChange, Drawboard, Edge, UPDF | P1 | Easy: selection text as delimited context |
| Suggested questions | Acrobat, PDF Expert$, Nitro$, Smallpdf, Edge | P2 | Easy |
| Chat across several documents or a folder | Acrobat$, Foxit, PDFelement$, Smallpdf, ChatPDF, Humata, UPDF, AskYourPDF$ | P2 | Medium: FTS5 + fastembed vectors (planned) |
| Translate a document | Acrobat, Foxit, PDF Expert$, PDFelement$, Nitro$, Smallpdf, iLovePDF$, Xodo$, ChatPDF, UPDF | P2 | Easy as side-by-side text; Hard as a layout-preserving copy: redact + `insert_htmlbox` with fit-to-box, CJK fonts |
| Semantic search (by meaning) | PDF Expert$, UPDF | P2 | Medium: fastembed + SQLite vectors (planned) |
| Chat with scanned PDFs and images | Acrobat$, Foxit, PDFelement$, Smallpdf, ChatPDF, Humata$, UPDF, AskYourPDF$ | P2 | Medium: OCR first, or page images to vision models |
| Local/offline model, or the user's own key or account | Foxit, PDF-XChange | P2 | Medium (planned, Phases 2-3): Ollama, API keys, browser sign-in |
| Choose among several AI models | Foxit, PDFelement$, PDF-XChange, UPDF, AskYourPDF$ | P2 | Easy (planned): model picker over the provider adapters |
| Edit by chat: the model proposes edits or tool runs, the user applies them | Acrobat$, Foxit$, UPDF | P2 | Medium: engine operations as previewed proposals; ARCHITECTURE.md keeps model tools read-only because of prompt injection |
| Extract structured data (fields, tables) to CSV/JSON | Foxit, Nitro$, PDF-XChange | P2 | Medium: structured output + table extraction |
| Generate study aids and deliverables: outline, flashcards, quiz, mind map, slides | Acrobat, Foxit, PDF Expert$, PDFelement$, Smallpdf, ChatPDF, UPDF | P3 | Medium: prompts + export (Markdown; PPTX via python-pptx) |
| AI help writing comments and filling forms | Drawboard, AskYourPDF | P3 | Easy for comments; form filling Medium |

### 2.16 Collaboration & sharing

| Feature | Found in | Priority | Feasibility with our stack |
| --- | --- | --- | --- |
| Share via the OS share sheet or as an email attachment | Acrobat, Foxit, PDF Expert, PDFelement$, Nitro$, ABBYY$, PDF-XChange, Okular, Preview | P2 | Medium: NSSharingServicePicker (PyObjC), Windows DataTransferManager; Linux `xdg-email --attach` |
| Merge comments from several reviewers' copies | Acrobat | P2 | Medium: copy annotations page-by-page from another copy, or via XFDF |
| Version history / restore an earlier save | Foxit$ | P2 | Medium: local snapshots on save |
| Cloud storage (OneDrive, Google Drive, Dropbox, iCloud) | Acrobat, Foxit, PDF Expert, PDFelement$, Nitro$, ABBYY$, PDF-XChange, iLovePDF, Xodo, Drawboard$, Preview, Zotero, UPDF | P3 | Easy through synced folders (works today); native APIs Hard |
| Share by link; shared review with live comments | Acrobat, Foxit$, PDF Expert, PDFelement$, Drawboard, Zotero, ChatPDF, UPDF | P3 | Hard: needs a hosted service (out of scope) |
| Team workspaces and group libraries (shared files and annotations) | iLovePDF$, Zotero | P3 | Hard: needs a sync service |

### 2.17 Printing

| Feature | Found in | Priority | Feasibility with our stack |
| --- | --- | --- | --- |
| Print: ranges, copies, scaling (fit/actual/shrink), auto-rotate, duplex | Acrobat, Foxit, Nitro$, PDF-XChange, Xodo, Okular, SumatraPDF, Preview, Edge | P0 | Medium: QtPrintSupport (in Essentials) + renders at printer DPI; raster printing everywhere, as Windows has no PDF spooling |
| Print with or without annotations and form fields | Acrobat, Foxit, PDFelement$, Nitro$, ABBYY$, PDF-XChange, Okular, Preview | P1 | Easy: render with `annots=False` |
| Print preview | Acrobat, PDF-XChange, Okular | P1 | Easy: QPrintPreviewDialog |
| Booklet, N-up and poster printing | Acrobat, Foxit, PDF-XChange, Xodo$, Preview, UPDF$ | P2 | Medium: impose with `show_pdf_page`, then print |
| Silent / command-line printing | Foxit$, PDF-XChange, SumatraPDF | P3 | Easy: `pdfchat-cli print` with QPrinter |
| Print as image, grayscale | Acrobat, Foxit, PDF-XChange, Okular | P3 | Easy: we print rasters anyway |

### 2.18 Settings & integration

| Feature | Found in | Priority | Feasibility with our stack |
| --- | --- | --- | --- |
| Default PDF app and file associations | Acrobat, Foxit, PDF Expert, Nitro$, ABBYY$, PDF-XChange, Okular, SumatraPDF, Edge | P0 | Medium: installer registry entries, Info.plist document types, .desktop MimeType; Windows 10/11 only lets the user pick the default |
| Customizable toolbar and keyboard shortcuts | Acrobat, Foxit, PDF Expert, PDFelement$, PDF-XChange, Xodo$, Drawboard$, Okular, SumatraPDF, Preview | P1 | Medium: central QAction registry + QKeySequenceEdit |
| Touch, pinch and pen input | Foxit, PDF Expert, PDF-XChange, iLovePDF, Xodo, Drawboard, SumatraPDF | P1 | Medium: QTabletEvent pressure, gestures; palm rejection is per OS |
| UI languages | Acrobat, Foxit, PDF Expert, PDFelement$, ABBYY$, PDF-XChange, iLovePDF, SumatraPDF | P1 | Medium: Qt Linguist files via `pyside6-lupdate`; right-to-left layouts |
| Auto-update | Acrobat, Foxit, Nitro$, PDF-XChange, SumatraPDF | P1 | Medium (planned, Phase 9): signed update feed per platform |
| Sandboxed handling of untrusted PDFs | Acrobat | P1 | Easy (done): the engine runs in a child process; OS sandboxes (AppContainer, App Sandbox, seccomp) would be Hard |
| Let the user's own AI apps and agents use the document (e.g. an MCP server) | Acrobat, PDFelement$ | P2 | Medium: read-only tools over the engine (optional in Phase 9) |
| Command palette | SumatraPDF | P2 | Easy: fuzzy search over the QAction registry |
| SyncTeX forward and inverse search | Okular, SumatraPDF | P2 | Medium: parse `.synctex.gz`; launch the editor command |
| Portable mode | PDF-XChange, SumatraPDF | P2 | Easy: data next to the executable (`PDFCHAT_*_DIR` exists) |
| OS thumbnails and previews (Explorer handler, Quick Look) | Acrobat, Foxit, ABBYY$, PDF-XChange, SumatraPDF | P3 | Hard: native shell extensions (COM, macOS app extension) |
| Plugins / scripting API | Foxit, Nitro$, PDF-XChange, Zotero | P3 | Hard: sandboxing and API stability |
| Enterprise deployment (MSI, policies) | Acrobat, Foxit, Nitro$, ABBYY$, PDF-XChange, iLovePDF, SumatraPDF, Edge | P3 | Medium: MSI via WiX + policy file |

## 3. Build order

The top features as an ordered checklist. Waves follow dependencies (viewer, then selection, annotations,
forms and signatures, organizing, conversion and OCR, AI, then advanced editing); a line may bundle
closely related rows from section 2. Basic chat (ARCHITECTURE.md Phase 2) needs only wave 1 (text
extraction and page navigation), so it can ship early in parallel; wave 5 completes the AI set, which
needs OCR (wave 4) for scans and the search index for multi-document chat.

### Wave 1: viewer (Phase 1)

- [ ] Tiled continuous scrolling; single, two-page and cover layouts. *Accept:* a 1,000-page file scrolls without blank tiles; page 1 shows in under 0.5 s.
- [ ] Zoom modes (fit width/page, actual size, Ctrl+wheel, pinch) with HiDPI rendering. *Accept:* the point under the cursor stays put; text is sharp at 200 % display scaling.
- [ ] Thumbnails sidebar. *Accept:* renders lazily, follows the current page while scrolling, click jumps.
- [ ] Outline panel, links, back/forward history. *Accept:* Alt+Left returns after following a link; external links ask first.
- [ ] Go to page by number or label. *Accept:* "iv" and "12" both land correctly; the status bar shows label and index.
- [ ] Find bar with results list. *Accept:* case/whole-word options; hits stream in on a 1,000-page file; F3/Shift+F3 cycle.
- [ ] Text selection and copy. *Accept:* copying across a page break keeps reading order and drops line-end hyphens (golden tests on the corpus).
- [ ] Session restore and last position. *Accept:* after a restart, tabs reopen at the same page and zoom.
- [ ] Print with preview: ranges, scaling, auto-rotate, with/without annotations. *Accept:* "1-3,7" at "fit" prints correctly on Letter and A4 printers.
- [ ] Default-app registration and file associations. *Accept:* double-clicking a PDF opens it in the running window on all three OSes.

### Wave 2: reading comfort, editing core, first annotations (Phases 4-5)

- [ ] Undo/redo, save, save as, incremental save, autosave and recovery (editing core). *Accept:* every edit is undoable; a killed app offers recovery; incremental saves keep existing signatures valid.
- [ ] Snapshot and rectangular selection. *Accept:* an area copies as an image (screen or 300 dpi) and as column text.
- [ ] Page colour modes (dark, sepia, custom). *Accept:* dark mode inverts text pages but keeps photos natural; setting persists per user.
- [ ] Full screen, presentation mode and split view. *Accept:* two panes of one document scroll independently; Esc leaves full screen.
- [ ] Keyboard and screen-reader pass over the viewer UI. *Accept:* every toolbar and panel action is reachable by keyboard and announced by Narrator, VoiceOver and Orca.
- [ ] Highlight, underline, strikeout, squiggly from a text selection. *Accept:* saved files render the same in PDFium (CI), Acrobat and Preview.
- [ ] Sticky notes with replies and author name. *Accept:* reply threads survive a round trip through Acrobat.
- [ ] Free text, typewriter and callouts. *Accept:* font, size, colour and border are editable after placement.
- [ ] Freehand ink with pen pressure and an eraser. *Accept:* a stylus draws pressure-sensitive strokes; the eraser removes whole or partial strokes.
- [ ] Shapes and arrows (rectangle, ellipse, line, polygon, cloud). *Accept:* shapes are resizable with handles and keep style presets.

### Wave 3: finishing annotations, forms and signatures (Phases 5-6)

- [ ] Comments panel with filter, sort, search and jump. *Accept:* filters by type, author, colour and status on a 500-comment file without lag.
- [ ] Stamps (standard, custom image, dated), area highlight and tool presets. *Accept:* a custom PNG stamp with today's date can be reused from the toolbar.
- [ ] Export annotations as Markdown with page links. *Accept:* the export lists highlighted text, notes and page numbers in document order.
- [ ] Fill interactive forms, including calculations and formatting scripts. *Accept:* corpus forms fill, recalculate totals and save; values show in Acrobat.
- [ ] Fill flat forms: click to type, check marks, dates. *Accept:* text snaps to underline/box rows found on the page.
- [ ] Handwritten signatures and initials (draw, type, image), saved for reuse. *Accept:* saved signatures are encrypted at rest and placed with one click.
- [ ] Signature panel with validation. *Accept:* valid, tampered and unknown-signer test files show the right status and the changes since signing.
- [ ] Sign with a .pfx/.p12 certificate, visible or invisible (pyHanko). *Accept:* Acrobat shows the signature as valid when the signer's certificate is trusted.
- [ ] Timestamps and long-term validation (PAdES B-T, B-LT, B-LTA). *Accept:* a B-LTA file validates offline with embedded revocation data.
- [ ] Password protection, permissions and removing security; flatten annotations/forms. *Accept:* AES-256 files open in Acrobat with the chosen permissions; flattened files have no widgets left.

### Wave 4: organize, redact, convert and OCR (Phases 4, 7, 8)

- [ ] Page grid: drag to reorder, rotate, delete, duplicate, multi-select. *Accept:* each operation is undoable and survives save/reopen.
- [ ] Insert and replace pages (blank, from file, from image, from clipboard). *Accept:* inserting a 300-page file takes under a second.
- [ ] Merge files by dropping them on the page grid. *Accept:* bookmarks of merged files are kept under one parent each.
- [ ] Extract pages and split (ranges, every N pages, by top-level bookmarks). *Accept:* split by bookmarks names files after bookmark titles.
- [ ] Edit bookmarks and page labels. *Accept:* drag to nest/reorder; labels like "i, ii, 1" round-trip through Acrobat.
- [ ] Redaction with search-and-redact patterns, plus sanitize. *Accept:* redacted text is absent from extracted text and the file bytes; metadata and scripts are gone after sanitizing.
- [ ] Images to PDF and PDF to images. *Accept:* JPG/PNG/TIFF in, PNG/JPEG at a chosen DPI out.
- [ ] Compress with presets. *Accept:* a scanned 50 MB file shrinks at least 50 % with the "standard" preset and stays legible.
- [ ] Export text/Markdown, extract images in original format, tables to CSV/XLSX. *Accept:* ruled tables from the corpus open in Excel with the right cells.
- [ ] OCR to searchable PDF with scan detection (RapidOCR). *Accept:* scanned pages are offered OCR; afterwards search and selection work on them.

### Wave 5: AI (Phases 2-3)

- [ ] Chat with a document; citations jump to and highlight the passage. *Accept:* every answer cites pages and clicking a citation highlights the quoted text.
- [ ] Model choice (local Ollama, API keys, browser sign-in) with a preview of what will be sent. *Accept:* nothing leaves the machine before the user confirms; offline works with a local model.
- [ ] One-click summary and suggested questions. *Accept:* summary bullets carry page references.
- [ ] Ask about a selection: explain, define, translate, rewrite. *Accept:* actions appear on the selection menu and stream answers into the chat panel.
- [ ] Multi-document chat, search across files and semantic search. *Accept:* a folder of 100 PDFs is indexed in the background and queried with page-level citations.
- [ ] Chat with scanned PDFs. *Accept:* scanned corpus files answer questions after OCR (or through a vision model, if chosen).
- [ ] Translate a document side by side. *Accept:* translation follows the page in a linked pane; layout-preserving output is a later step.

### Wave 6: advanced

- [ ] Compare two versions (text changes plus visual overlay). *Accept:* changes listed and highlighted in a synced split view; report exported as PDF.
- [ ] Add text, images and links; edit metadata. *Accept:* inserted content is real page content, selectable in other viewers.
- [ ] Header/footer, page numbers, Bates numbering, watermark. *Accept:* applies to page ranges and can be removed again.
- [ ] Edit existing text (redact and re-insert). *Accept:* single-line edits keep font, size and position on the corpus' embedded-font files.
- [ ] PDF to Word/ODT and Office to PDF (via LibreOffice when installed). *Accept:* paragraphs and images survive; the app explains when LibreOffice is missing.
- [ ] Batch actions (compress, OCR, watermark, protect, convert) over many files. *Accept:* 100 files run in the background with a per-file report.
- [ ] Read aloud and page text for screen readers. *Accept:* reads from the cursor with word highlighting; NVDA/VoiceOver can read page text.

## 4. Deliberately out of scope (for now)

| Feature | Offered by | Why not now |
| --- | --- | --- |
| 3D models, rich media, PDF Portfolios | Acrobat; portfolios also PDFelement, UPDF | Rare outside engineering workflows, and MuPDF renders none of them. The attachments panel already exposes a portfolio's files. |
| Dynamic XFA forms | Acrobat, Foxit (fill), PDFelement | Deprecated in PDF 2.0 and unsupported by MuPDF. Show a clear "this form needs Adobe Reader" message instead. |
| Prepress: preflight, PDF/X, output preview, separations, colour conversion | Acrobat Pro, Foxit, Xodo PDF Studio | A specialist market that needs a colour-managed pipeline we don't have. |
| Hosted e-signature requests, link sharing, shared and real-time reviews, team workspaces | Acrobat, Foxit, Nitro, PDFelement, Xodo, Smallpdf, iLovePDF, UPDF, Drawboard | Each needs servers, accounts, audit trails and e-signature compliance. Offline substitutes: merge reviewers' comments, share files through the OS. |
| Virtual PDF printer driver | Acrobat, Foxit, Nitro, PDFelement, PDF-XChange, Xodo | Every supported OS already prints to PDF; drivers are native per-OS code. |
| Microsoft Purview sensitivity labels | Acrobat, Foxit, Nitro, PDF-XChange, Edge | Proprietary SDKs and tenant integration. |
| Fast Web View (linearized output) | Foxit | MuPDF removed it: `save(linear=True)` raises "Linearisation is no longer supported". |
| Audio overviews / podcasts | Acrobat, Foxit, PDFelement | Needs high-quality multi-voice speech synthesis; read aloud covers listening. |
| Generative images inside documents | Acrobat, Foxit, PDFelement, UPDF | Needs image models and adds little to reading and editing PDFs. |
| Web API and Zapier-style integrations | Nitro, iLovePDF, ChatPDF, Humata, AskYourPDF | There is no server; the command line and an MCP server cover automation. |
| Mobile apps | Most of the paid tools | PDF Chat is a Qt Widgets desktop app. |

## 5. Sources

Checked between 2026-10-16 and 2026-10-17.

- **Acrobat:** [plan comparison](https://www.adobe.com/acrobat/pricing/compare-versions.html), [Acrobat Pro and Studio](https://www.adobe.com/acrobat/acrobat-pro.html), [Reader](https://www.adobe.com/acrobat/pdf-reader.html), [what's new](https://helpx.adobe.com/acrobat/desktop/whats-new/whats-new-acrobat-desktop.html), [edit PDFs via chat](https://helpx.adobe.com/acrobat/desktop/use-acrobat-ai/get-started-with-smart-actions/edit-pdfs-via-chat-overview.html), [compare documents](https://helpx.adobe.com/acrobat/using/compare-documents.html), [accessibility checks](https://helpx.adobe.com/acrobat/using/create-verify-pdf-accessibility.html), [search](https://helpx.adobe.com/acrobat/using/searching-pdfs.html), [translate](https://helpx.adobe.com/acrobat/using/translate-pdf.html)
- **Foxit:** [pricing and plans](https://www.foxit.com/pdf-editor/pricing/), [version history](https://www.foxit.com/pdf-editor/version-history.html), [PDF Reader 2026.2 manual](https://cdn01.foxitsoftware.com/pub/foxit/manual/reader/en_us/foxit-pdf-reader-user-manual-2026.2.pdf), [PDF Editor 2026.1 manual](https://cdn01.foxitsoftware.com/pub/foxit/manual/phantom/en_us/foxit-pdf-editor-user-manual-2026.1.pdf), [AI Assistant](https://www.foxit.com/ai/pdf-ai-assistant/), [AI pricing](https://www.foxit.com/ai/pricing/), [2026.2 announcement (Business Wire)](https://martechseries.com/?p=406801)
- **PDF Expert:** [features](https://pdfexpert.com/features), [PDF Copilot](https://pdfexpert.com/pdf-copilot), [pricing](https://pdfexpert.com/pricing), [no Windows version](https://support.readdle.com/pdfexpert/en_US/billing-subscription/is-pdf-expert-available-on-windows), [annotation summary export](https://support.readdle.com/pdfexpert/en_US/annotate-pdfs/export-annotation-summary), [PCWorld review](https://www.pcworld.com/article/819837/pdf-expert-pdf-editor-review.html)
- **PDFelement:** [tech specs](https://pdf.wondershare.com/pdfelement/tech-spec.html), [release notes](https://pdf.wondershare.com/pdfelement-release-notes.html), [AI Space](https://pdf.wondershare.com/guide/ai-space.html)
- **Nitro:** [pricing](https://www.gonitro.com/pricing), [features](https://www.gonitro.com/pdf), [release notes](https://www.gonitro.com/documentation/release-notes), [Windows user guide](https://www.gonitro.com/user-guide/pro), [Document Assistant](https://www.gonitro.com/user-guide/nitro-workspace/document-assistant)
- **ABBYY:** [pricing](https://pdf.abbyy.com/pricing/), [FineReader PDF 16](https://pdf.abbyy.com/the-new-fr16/), [user guide](https://help.abbyy.com/en-us/finereader/16/user_guide/newfeatures/), [Mac](https://pdf.abbyy.com/finereader-pdf-for-mac/)
- **PDF-XChange:** [Editor features, free vs licensed](https://www.pdf-xchange.com/product/pdf-xchange-editor), [version history](https://www.pdf-xchange.com/product/pdf-xchange-editor/history), [v11 manual](https://help.pdf-xchange.com/pdfxe11/)
- **Smallpdf:** [all tools](https://smallpdf.com/pdf-tools), [chat with PDF](https://smallpdf.com/chat-pdf), [translate PDF](https://smallpdf.com/translate-pdf)
- **iLovePDF:** [pricing and plan table](https://www.ilovepdf.com/pricing), [features](https://www.ilovepdf.com/features), [compare PDF](https://www.ilovepdf.com/compare-pdf)
- **Xodo:** [pricing](https://xodo.com/pricing), [plans explained](https://xodo.com/blog/xodo-plans-explained), [AskPDF](https://xodo.com/ask-pdf), [PDF Studio user guide](https://support.apryse.com/support/solutions/35000149376)
- **Drawboard:** [pricing](https://www.drawboard.com/pricing), [product tour](https://drawboard.com/pdf/tour)
- **Okular:** [handbook](https://docs.kde.org/stable_kf6/en/okular/okular/index.html), [formats](https://okular.kde.org/formats/), [KDE Gear 25.04](https://kde.org/announcements/gear/25.04.0/), [KDE Gear 26.08](https://kde.org/announcements/gear/26.08.0/)
- **SumatraPDF:** [version history](https://www.sumatrapdfreader.org/docs/Version-history), [command line](https://www.sumatrapdfreader.org/docs/Command-line-arguments), [LaTeX integration](https://www.sumatrapdfreader.org/docs/LaTeX-integration), [AI chat (3.7 pre-release)](https://www.sumatrapdfreader.org/docs/AI-Chat-with-document)
- **Preview:** [user guide](https://support.apple.com/guide/preview/welcome/mac), [annotate a PDF](https://support.apple.com/guide/preview/annotate-a-pdf-prvw11580/mac), [fill out and sign forms](https://support.apple.com/guide/preview/fill-out-and-sign-pdf-forms-prvw35725/mac)
- **Edge:** [PDF reader features and policies](https://learn.microsoft.com/en-us/deployedge/microsoft-edge-pdf), [PDF reader overview](https://explore.microsoft.com/en-us/edge/features/pdf-reader)
- **Zotero:** [PDF reader](https://www.zotero.org/support/pdf_reader), [annotations in the database](https://www.zotero.org/support/kb/annotations_in_database), [Zotero 9](https://www.zotero.org/blog/zotero-9/), [Zotero 10](https://www.zotero.org/blog/zotero-10/)
- **ChatPDF:** [home and FAQ](https://www.chatpdf.com/), [API](https://www.chatpdf.com/docs/api/backend)
- **Humata:** [home](https://www.humata.ai/), [pricing](https://www.humata.ai/pricing), [security](https://www.humata.ai/security), [Ask All](https://docs.humata.ai/guides/readme/how-to-ask-all.md)
- **UPDF:** [Mac App Store listing](https://apps.apple.com/us/app/updf-ai-pdf-editor-converter/id1619925971), [free vs paid](https://updf.com/comparison/updf-free-vs-paid/), [what's new](https://updf.com/whats-new/). updf.com blocks automated reading, so most UPDF entries rest on search excerpts of these pages plus the App Store listing.
- **AskYourPDF:** [pricing](https://askyourpdf.com/pricing), [API docs](https://docs.askyourpdf.com/askyourpdf-docs)
- **Our stack:** [PyMuPDF formats and Pro](https://pymupdf.readthedocs.io/en/latest/about.html), [pyHanko](https://github.com/MatthiasValvekens/pyHanko), [pdf2docx](https://pypi.org/project/pdf2docx/), [pymupdf4llm](https://pypi.org/project/pymupdf4llm/), [pymupdf-layout](https://pypi.org/project/pymupdf-layout/); "(tested)" notes come from running PyMuPDF 1.28.2 and PySide6-Essentials 6.12 in the project environment.
