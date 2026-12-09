"""Icons as kelso-ui draws them (its icons.py): line icons for the sidebar and
the back arrow, MDI's filled ones for the ribbon, and kelso's mark."""

from markupsafe import Markup

MDI = {
  "plus-box-outline": "M19,19V5H5V19H19M19,3A2,2 0 0,1 21,5V19A2,2 0 0,1 19,21H5A2,2 0 0,1 3,19V5C3,3.89 3.9,3 5,3H19M11,7H13V11H17V13H13V17H11V13H7V11H11V7Z",
  "pencil-outline": "M14.06,9L15,9.94L5.92,19H5V18.08L14.06,9M17.66,3C17.41,3 17.15,3.1 16.96,3.29L15.13,5.12L18.88,8.87L20.71,7.04C21.1,6.65 21.1,6 20.71,5.63L18.37,3.29C18.17,3.09 17.92,3 17.66,3M14.06,6.19L3,17.25V21H6.75L17.81,9.94L14.06,6.19Z",
  "logout": "M17 7L15.59 8.41L18.17 11H8V13H18.17L15.59 15.58L17 17L22 12M4 5H12V3H4C2.9 3 2 3.9 2 5V19C2 20.1 2.9 21 4 21H12V19H4V5Z",
  "play": "M8,5.14V19.14L19,12.14L8,5.14Z",
  "pause": "M14,19H18V5H14M6,19H10V5H6V19Z",
  "delete-outline": "M6,19A2,2 0 0,0 8,21H16A2,2 0 0,0 18,19V7H6V19M8,9H16V19H8V9M15.5,4L14.5,3H9.5L8.5,4H5V6H19V4H15.5Z",
}

STROKED = {
  "dune": "M12 2A10 10 0 1 1 12 22A10 10 0 1 1 12 2ZM2.4 15C8 15 9.5 10 14 10C16 11 18.5 13.5 21.6 15M8.5 4.8A1.8 1.8 0 1 1 8.5 8.4A1.8 1.8 0 1 1 8.5 4.8Z",
}

LINE = {
  "overview": "M3 4h18v7H3z M3 13h18v7H3z M7 7.5h.01 M7 16.5h.01",
  "routes": "M12 3a9 9 0 1 0 0 18a9 9 0 0 0 0-18z M3 12h18 M12 3c3 3 3 15 0 18 M12 3c-3 3-3 15 0 18",
  "settings": "M18.9 9.9L21.5 10.5L21.5 13.5L18.9 14.1L18.4 15.4L19.8 17.6L17.6 19.8L15.4 18.4L14.1 18.9L13.5 21.5L10.5 21.5L9.9 18.9L8.6 18.4L6.4 19.8L4.2 17.6L5.6 15.4L5.1 14.1L2.5 13.5L2.5 10.5L5.1 9.9L5.6 8.6L4.2 6.4L6.4 4.2L8.6 5.6L9.9 5.1L10.5 2.5L13.5 2.5L14.1 5.1L15.4 5.6L17.6 4.2L19.8 6.4L18.4 8.6Z M12 9a3 3 0 1 0 0 6a3 3 0 0 0 0-6z",
  "back": "M19 12H5 M11 6l-6 6 6 6",
  "menu": "M4 6h16 M4 12h16 M4 18h16",
  "external": "M14 4h6v6 M20 4l-9 9",
  "users": "M12 4a4 4 0 1 0 0 8a4 4 0 0 0 0-8z M4 21c0-4 3.6-6 8-6s8 2 8 6",
  "user-off": "M12 4a4 4 0 1 0 0 8a4 4 0 0 0 0-8z M4 21c0-4 3.6-6 8-6s8 2 8 6 M4 4l16 16",
  "user-on": "M10 4a4 4 0 1 0 0 8a4 4 0 0 0 0-8z M2 21c0-4 3.6-6 8-6c1.5 0 2.9.2 4 .7 M15 18l2.5 2.5L22 16",
  "passcodes": "M8 9a4 4 0 1 0 0 8a4 4 0 0 0 0-8z M12 13h9 M18 13v3 M21 13v3",
}


def glyph(name):
  """A ribbon entry's icon: a line icon by that name, otherwise a filled one."""
  return line_icon(name) if name in LINE else mdi(name)


def line_icon(name):
  return Markup(
    '<svg class="line-icon" viewBox="0 0 24 24" aria-hidden="true"><path d="{}" '
    'fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" '
    'stroke-linejoin="round"/></svg>'
  ).format(LINE[name])


def mdi(name):
  if name in STROKED:
    return Markup(
      '<svg class="mdi" viewBox="0 0 24 24" aria-hidden="true"><path d="{}" '
      'fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" '
      'stroke-linejoin="round"/></svg>'
    ).format(STROKED[name])
  return Markup(
    '<svg class="mdi" viewBox="0 0 24 24" aria-hidden="true"><path d="{}"/></svg>'
  ).format(MDI[name])
