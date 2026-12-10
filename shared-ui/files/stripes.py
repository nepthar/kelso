"""The racing stripes' colors (visual-direction.md, "Racing stripes").

An instance id is hashed to six bytes, and the bytes pick a small palette:

  bytes 0-1  the first stripe's hue
  byte 2     the harmony: where the other two hues sit on the wheel
  bytes 3-5  one per stripe: its lightness nudge and its chroma

Three things keep any id's palette from looking like an accident:

- It is built in OKLCH, where equal steps look equal. A harmony's hues are
  evenly spaced to the eye, and no host's stripes are louder than another's,
  which HSL cannot promise (its 50% yellow is far brighter than its 50% blue).
- The stripes take three separate lightnesses, handed out in the hues' natural
  order: the one nearest yellow is the lightest, the one nearest violet the
  darkest. A dark yellow beside a pale blue reads as mud.
- Warm hues are lifted a little further, because a dark orange is brown.

Each color is then fitted to what a screen can show and written as hex.
"""

from hashlib import blake2s
from math import cos, radians, sin

# Hue offsets of the second and third stripes from the first.
HARMONIES = (
  (30, 60),  # analogous, stepping one way round the wheel
  (-30, -60),  # analogous, stepping the other way
  (30, 180),  # a neighbor, then the complement as an accent
  (150, 210),  # split complementary
  (120, 240),  # triadic
)
# Darkest to lightest. The steps are wide enough that the stripes separate
# even where their hues are close, and for an operator who cannot tell the
# hues apart.
LIGHTNESS = (0.54, 0.65, 0.76)
NUDGE = 0.05  # How far a byte moves a stripe's lightness, end to end.
YELLOW = 100  # The OKLCH hue that is lightest by nature.
LIFT = 0.1  # How much lighter yellow itself is drawn.
CHROMA = (0.1, 0.18)

# What an install with no id gets: a blue analogous set.
PLAIN = bytes([0, 255, 0, 0x8C, 0x8C, 0x8C])


def _warmth(hue):
  """1 at yellow, 0 opposite it."""
  return (1 + cos(radians(hue - YELLOW))) / 2


def _srgb(lightness, chroma, hue):
  """OKLCH to linear-light sRGB channels, which leave 0..1 when the color is
  outside what a screen can show."""
  a, b = chroma * cos(radians(hue)), chroma * sin(radians(hue))
  long = (lightness + 0.3963377774 * a + 0.2158037573 * b) ** 3
  mid = (lightness - 0.1055613458 * a - 0.0638541728 * b) ** 3
  short = (lightness - 0.0894841775 * a - 1.2914855480 * b) ** 3
  return (
    4.0767416621 * long - 3.3077115913 * mid + 0.2309699292 * short,
    -1.2684380046 * long + 2.6097574011 * mid - 0.3413193965 * short,
    -0.0041960863 * long - 0.7034186147 * mid + 1.7076147010 * short,
  )


def _shows(channels):
  return all(-1e-4 <= c <= 1 + 1e-4 for c in channels)


def _hex(lightness, chroma, hue):
  """The color as #rrggbb. One a screen cannot show gives up chroma, never
  lightness or hue, until it fits."""
  if not _shows(_srgb(lightness, chroma, hue)):
    low, high = 0.0, chroma
    for _ in range(16):
      chroma = (low + high) / 2
      if _shows(_srgb(lightness, chroma, hue)):
        low = chroma
      else:
        high = chroma
    chroma = low
  out = ""
  for c in _srgb(lightness, chroma, hue):
    c = min(max(c, 0.0), 1.0)
    c = 12.92 * c if c <= 0.0031308 else 1.055 * c ** (1 / 2.4) - 0.055
    out += f"{round(c * 255):02x}"
  return f"#{out}"


def palette(instance_id):
  """The three stripes as (lightness, chroma, hue), in OKLCH."""
  seed = blake2s(instance_id.encode(), digest_size=6).digest() if instance_id else PLAIN
  first = int.from_bytes(seed[:2]) % 360
  hues = [(first + step) % 360 for step in (0, *HARMONIES[seed[2] % len(HARMONIES)])]
  coolest_first = sorted(range(3), key=lambda n: _warmth(hues[n]))
  low, high = CHROMA
  out = []
  for n, hue in enumerate(hues):
    nudge, vivid = seed[3 + n] >> 4, seed[3 + n] & 15
    lightness = (
      LIGHTNESS[coolest_first.index(n)]
      + (nudge / 15 - 0.5) * NUDGE
      + LIFT * _warmth(hue) ** 2
    )
    out.append((lightness, low + (high - low) * vivid / 15, hue))
  return out


def colors(instance_id):
  """The three stripe colors for an instance, as #rrggbb."""
  return tuple(_hex(*stripe) for stripe in palette(instance_id))


def version(instance_id):
  """Names one set of colors, for the stylesheet's address."""
  return "".join(c[1:] for c in colors(instance_id))


def css(instance_id):
  """The stylesheet that hands the stripes their colors."""
  one, two, three = colors(instance_id)
  return f":root {{ --stripe-1: {one}; --stripe-2: {two}; --stripe-3: {three}; }}\n"
