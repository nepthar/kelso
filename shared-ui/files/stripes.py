from hashlib import blake2s
from math import cos, radians, sin

HARMONIES = (
  (30, 60),
  (-30, -60),
  (30, 180),
  (150, 210),
  (120, 240),
)
# Steps this wide keep the stripes apart for operators who cannot tell hues apart.
LIGHTNESS = (0.54, 0.65, 0.76)
NUDGE = 0.05
YELLOW = 100
LIFT = 0.1
CHROMA = (0.1, 0.18)

PLAIN = bytes([0, 255, 0, 0x8C, 0x8C, 0x8C])


def _warmth(hue):
  return (1 + cos(radians(hue - YELLOW))) / 2


def _srgb(lightness, chroma, hue):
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
  return tuple(_hex(*stripe) for stripe in palette(instance_id))


def version(instance_id):
  return "".join(c[1:] for c in colors(instance_id))


def css(instance_id):
  one, two, three = colors(instance_id)
  return f":root {{ --stripe-1: {one}; --stripe-2: {two}; --stripe-3: {three}; }}\n"
