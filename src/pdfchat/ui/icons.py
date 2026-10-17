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
}
