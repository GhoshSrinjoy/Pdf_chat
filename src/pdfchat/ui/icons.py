"""Icons: the app icon, and 24 px line drawings in ``currentColor`` recolored per theme."""

APP_ICON = """\
<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1024 1024">
  <defs>
    <linearGradient id="tile" x1="0" y1="0" x2="0" y2="1">
      <stop offset="0" stop-color="#4c9bff"/>
      <stop offset="1" stop-color="#0a5fdb"/>
    </linearGradient>
    <linearGradient id="sheet" x1="0" y1="0" x2="0" y2="1">
      <stop offset="0" stop-color="#ffffff"/>
      <stop offset="1" stop-color="#e8f0ff"/>
    </linearGradient>
  </defs>
  <rect x="64" y="64" width="896" height="896" rx="200" fill="url(#tile)"/>
  <path d="M290 200h260l150 150v420a40 40 0 0 1-40 40H290a40 40 0 0 1-40-40V240a40 40 0 0 1 40-40z"
        fill="url(#sheet)"/>
  <path d="M550 200v110a40 40 0 0 0 40 40h110z" fill="#b9d3ff"/>
  <path d="M330 470h270M330 550h270M330 630h170" stroke="#9db8e8" stroke-width="28"
        stroke-linecap="round"/>
  <path d="m720 560 36 104 104 36-104 36-36 104-36-104-104-36 104-36z" fill="#ffd60a"
        stroke="#0b5fdb" stroke-width="20" stroke-linejoin="round"/>
</svg>
"""
"""The application icon (1024 px): a page with a spark. Source of every packaged icon format."""

_LINE = (
    'fill="none" stroke="currentColor" stroke-width="1.75" '
    'stroke-linecap="round" stroke-linejoin="round"'
)


def _line(body: str) -> str:
    return f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" {_LINE}>{body}</svg>'


ICONS = {
    "sidebar": _line('<rect x="3" y="4.5" width="18" height="15" rx="3"/><path d="M9 4.5v15"/>'),
    "inspector": _line('<rect x="3" y="4.5" width="18" height="15" rx="3"/><path d="M15 4.5v15"/>'),
    "open": _line(
        '<path d="M3.5 8V6.5a2 2 0 0 1 2-2h3.6l2 2.2h7.4a2 2 0 0 1 2 2v8.8a2 2 0 0 1-2 2h-13'
        'a2 2 0 0 1-2-2z"/>'
    ),
    "chevron-left": _line('<path d="M14.5 6 8.5 12l6 6"/>'),
    "chevron-right": _line('<path d="m9.5 6 6 6-6 6"/>'),
    "sparkles": _line(
        '<path d="m11 3.5 1.6 4.4L17 9.5l-4.4 1.6L11 15.5l-1.6-4.4L5 9.5l4.4-1.6z"/>'
        '<path d="m18 14.5.8 2.2 2.2.8-2.2.8-.8 2.2-.8-2.2-2.2-.8 2.2-.8z"/>'
    ),
    "more": (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="currentColor">'
        '<circle cx="5.5" cy="12" r="1.6"/><circle cx="12" cy="12" r="1.6"/>'
        '<circle cx="18.5" cy="12" r="1.6"/></svg>'
    ),
    "close": _line('<path d="m7 7 10 10M17 7 7 17"/>'),
    "document": _line(
        '<path d="M13.5 3.5H7a2 2 0 0 0-2 2v13a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V9z"/>'
        '<path d="M13.5 3.5V9H19M8.5 13h7M8.5 16.5h5"/>'
    ),
    "thumbnails": _line(
        '<rect x="4" y="4" width="6.5" height="7" rx="1.5"/>'
        '<rect x="13.5" y="4" width="6.5" height="7" rx="1.5"/>'
        '<rect x="4" y="13" width="6.5" height="7" rx="1.5"/>'
        '<rect x="13.5" y="13" width="6.5" height="7" rx="1.5"/>'
    ),
    "bookmark": _line('<path d="M7 3.5h10a1 1 0 0 1 1 1v16l-6-4-6 4v-16a1 1 0 0 1 1-1z"/>'),
    "search": _line('<circle cx="10.5" cy="10.5" r="6"/><path d="m15 15 5 5"/>'),
    "annotate": _line(
        '<path d="M4.5 19.5h4l10.2-10.2a2 2 0 0 0 0-2.8l-1.2-1.2a2 2 0 0 0-2.8 0L4.5 15.5z"/>'
        '<path d="m13.5 6.5 4 4"/>'
    ),
    # Tools
    "cursor": _line('<path d="M6 3.5 18.5 11l-5.6 1.6-2.4 5.4z"/>'),
    "highlight": _line('<path d="m14.5 4.5 5 5-8 8h-5v-5z"/><path d="M4 20.5h8"/>'),
    "underline": _line('<path d="M7 4v6a5 5 0 0 0 10 0V4M5 20h14"/>'),
    "strikethrough": _line(
        '<path d="M16 6.5c-1-1.5-2.4-2-4-2-2.5 0-4.5 1.3-4.5 3.4 0 4.6 9 2.6 9 7.5 0 2.2-2 3.6'
        '-4.5 3.6-1.9 0-3.4-.6-4.5-2"/><path d="M4 12h16"/>'
    ),
    "note": _line(
        '<path d="M5 5h14a1.5 1.5 0 0 1 1.5 1.5v9A1.5 1.5 0 0 1 19 17h-8l-4.5 3.5V17H5a1.5 1.5'
        ' 0 0 1-1.5-1.5v-9A1.5 1.5 0 0 1 5 5z"/>'
    ),
    "draw": _line('<path d="M3.5 17c2.5-6 4.5-9 6-9s1 6 3 6 3.5-7 5.5-7 1.5 4 2.5 5"/>'),
    "text": _line('<path d="M5 6.5V5h14v1.5M12 5v14M9 19h6"/>'),
    "shape": _line('<rect x="4" y="5" width="16" height="14" rx="2"/>'),
    "ellipse": _line('<ellipse cx="12" cy="12" rx="8.5" ry="6.5"/>'),
    "line": _line('<path d="M5 19 19 5"/>'),
    "arrow": _line('<path d="M5 19 19 5M10 5h9v9"/>'),
    "signature": _line(
        '<path d="M3.5 17.5c2-3 3.5-8 5.5-8 1.5 0 0 6 1.5 6s2-3 3.5-3 1 2 2.5 2h4"/>'
        '<path d="M3.5 20.5h17"/>'
    ),
    "stamp": _line('<path d="M9 4.5h6v4l2 4H7l2-4z"/><path d="M4.5 15.5h15v3h-15zM6 20.5h12"/>'),
    "snapshot": _line('<path d="M7 3.5V17h13.5M3.5 7H17v13.5"/>'),
    "eraser": _line(
        '<path d="m8.5 19.5-4-4a1.5 1.5 0 0 1 0-2.1l8.9-8.9a1.5 1.5 0 0 1 2.1 0l4 4a1.5 1.5'
        ' 0 0 1 0 2.1l-8.3 8.9z"/><path d="M8.5 19.5h11M9.5 9.5l6 6"/>'
    ),
    "redact": _line('<rect x="3.5" y="7" width="17" height="10" rx="1.5"/><path d="M7 12h10"/>'),
    "form": _line(
        '<rect x="3.5" y="4.5" width="17" height="15" rx="2"/><path d="M7 9h10M7 12.5h10M7 16h5"/>'
    ),
    # Editing and view
    "undo": _line('<path d="M9 14 4.5 9.5 9 5"/><path d="M4.5 9.5H15a4.5 4.5 0 0 1 0 9h-3"/>'),
    "redo": _line('<path d="m15 14 4.5-4.5L15 5"/><path d="M19.5 9.5H9a4.5 4.5 0 0 0 0 9h3"/>'),
    "zoom-in": _line('<circle cx="10.5" cy="10.5" r="6"/><path d="m15 15 5 5M10.5 8v5M8 10.5h5"/>'),
    "zoom-out": _line('<circle cx="10.5" cy="10.5" r="6"/><path d="m15 15 5 5M8 10.5h5"/>'),
    "fit-width": _line('<path d="M3.5 12h17M7 8.5 3.5 12 7 15.5M17 8.5l3.5 3.5-3.5 3.5"/>'),
    "fit-page": _line('<rect x="6" y="3.5" width="12" height="17" rx="1.5"/>'),
    "save": _line(
        '<path d="M5.5 3.5h10l3 3v12a2 2 0 0 1-2 2h-11a2 2 0 0 1-2-2v-13a2 2 0 0 1 2-2z"/>'
        '<path d="M8 3.5v5h7v-5M8 20.5v-6h8v6"/>'
    ),
    "print": _line(
        '<path d="M7 9V3.5h10V9"/><rect x="3.5" y="9" width="17" height="8" rx="2"/>'
        '<path d="M7 14.5h10v6H7z"/>'
    ),
    "copy": _line(
        '<rect x="8.5" y="8.5" width="12" height="12" rx="2"/>'
        '<path d="M15.5 8.5v-3a2 2 0 0 0-2-2h-8a2 2 0 0 0-2 2v8a2 2 0 0 0 2 2h3"/>'
    ),
    "link": _line(
        '<path d="M10 13.5a4 4 0 0 0 5.7 0l3-3a4 4 0 0 0-5.7-5.7l-1 1M14 10.5a4 4 0 0 0-5.7 0'
        'l-3 3a4 4 0 0 0 5.7 5.7l1-1"/>'
    ),
    "info": _line('<circle cx="12" cy="12" r="8.5"/><path d="M12 11v5M12 8h.01"/>'),
    "dot": (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="currentColor">'
        '<circle cx="12" cy="12" r="3.5"/></svg>'
    ),
    "check": _line('<path d="m5 12.5 4.5 4.5L19 7.5"/>'),
    "plus": _line('<path d="M12 5v14M5 12h14"/>'),
    "minus": _line('<path d="M5 12h14"/>'),
    # Chat
    "send": _line('<path d="M12 19V5M6 11l6-6 6 6"/>'),
    "stop": _line('<rect x="6.5" y="6.5" width="11" height="11" rx="2"/>'),
    "settings": _line(
        '<circle cx="12" cy="12" r="3"/><path d="M12 2.5v3M12 18.5v3M2.5 12h3M18.5 12h3M5.3 5.3'
        'l2.1 2.1M16.6 16.6l2.1 2.1M5.3 18.7l2.1-2.1M16.6 7.4l2.1-2.1"/>'
    ),
    "new-chat": _line(
        '<path d="M12 20.5a8.5 8.5 0 1 0-7.4-4.3L3.5 20.5l4.3-1.1A8.5 8.5 0 0 0 12 20.5z"/>'
        '<path d="M12 8.5v7M8.5 12h7"/>'
    ),
    # Pages and files
    "rotate-left": _line('<path d="M4.5 9.5A8 8 0 1 1 6 16"/><path d="M4.5 4v5.5H10"/>'),
    "rotate-right": _line('<path d="M19.5 9.5A8 8 0 1 0 18 16"/><path d="M19.5 4v5.5H14"/>'),
    "trash": _line(
        '<path d="M4.5 6.5h15M9.5 6.5v-2h5v2M6.5 6.5l1 13h9l1-13M10 10.5v6M14 10.5v6"/>'
    ),
    "insert": _line(
        '<path d="M13.5 3.5H7a2 2 0 0 0-2 2v13a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V9z"/>'
        '<path d="M13.5 3.5V9H19M12 11.5v6M9 14.5h6"/>'
    ),
    "extract": _line(
        '<path d="M13.5 3.5H7a2 2 0 0 0-2 2v13a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V9z"/>'
        '<path d="M13.5 3.5V9H19M12 17.5v-6M9 14.5l3-3 3 3"/>'
    ),
    "merge": _line(
        '<path d="M6 4v4a4 4 0 0 0 4 4h4a4 4 0 0 0 4-4V4M12 12v8.5M8.5 17l3.5 3.5 3.5-3.5"/>'
    ),
    "split": _line(
        '<path d="M12 3.5V11M12 11l-6 7.5M12 11l6 7.5M4 15.5l2 3 3-1M20 15.5l-2 3-3-1"/>'
    ),
    "export": _line(
        '<path d="M12 15V3.5M7.5 8 12 3.5 16.5 8"/>'
        '<path d="M5 12.5v6a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2v-6"/>'
    ),
    "download": _line('<path d="M12 4v11M7.5 10.5 12 15l4.5-4.5M5 19.5h14"/>'),
    "image": _line(
        '<rect x="3.5" y="4.5" width="17" height="15" rx="2"/><circle cx="9" cy="10" r="1.75"/>'
        '<path d="m4.5 18 5-5 3 3 3-3 4 4"/>'
    ),
    "table": _line(
        '<rect x="3.5" y="4.5" width="17" height="15" rx="2"/>'
        '<path d="M3.5 9.5h17M3.5 14.5h17M9.5 9.5v10M15 9.5v10"/>'
    ),
    "lock": _line(
        '<rect x="5" y="10.5" width="14" height="10" rx="2"/><path d="M8 10.5v-3a4 4 0 0 1 8 0v3"/>'
    ),
    "ocr": _line(
        '<path d="M4 8V5.5A1.5 1.5 0 0 1 5.5 4H8M16 4h2.5A1.5 1.5 0 0 1 20 5.5V8M20 16v2.5'
        'a1.5 1.5 0 0 1-1.5 1.5H16M8 20H5.5A1.5 1.5 0 0 1 4 18.5V16M8 9h8M8 12h8M8 15h5"/>'
    ),
    "compare": _line(
        '<rect x="3.5" y="4.5" width="7.5" height="15" rx="1.5"/>'
        '<rect x="13" y="4.5" width="7.5" height="15" rx="1.5"/>'
    ),
    "page-layout": _line(
        '<rect x="3" y="5" width="7.5" height="14" rx="1.2"/>'
        '<rect x="13.5" y="5" width="7.5" height="14" rx="1.2"/>'
        '<path d="M5.5 9h2.5M5.5 12h2.5M16 9h2.5M16 12h2.5"/>'
    ),
    "fullscreen": _line(
        '<path d="M4 9V5.5A1.5 1.5 0 0 1 5.5 4H9M15 4h3.5A1.5 1.5 0 0 1 20 5.5V9'
        'M20 15v3.5a1.5 1.5 0 0 1-1.5 1.5H15M9 20H5.5A1.5 1.5 0 0 1 4 18.5V15"/>'
    ),
    "book": _line(
        '<path d="M12 6.5C10.2 5.2 7.4 4.5 4 4.5v13c3.4 0 6.2.7 8 2 1.8-1.3 4.6-2 8-2v-13'
        'c-3.4 0-6.2.7-8 2zM12 6.5v13"/>'
    ),
    "moon": _line('<path d="M19.5 14.5A7.5 7.5 0 0 1 9.5 4.5a7.5 7.5 0 1 0 10 10z"/>'),
    "back": _line('<path d="M19 12H5.5M11 6l-6 6 6 6"/>'),
    "forward": _line('<path d="M5 12h13.5M13 6l6 6-6 6"/>'),
    "auto-scroll": _line('<path d="M12 4v15M7 14l5 5 5-5M8 4h8"/>'),
}
