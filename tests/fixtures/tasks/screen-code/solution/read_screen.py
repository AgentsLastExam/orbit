"""Print the code the screen shows, read from a screenshot of the whole screen.

The viewer centers the 900x300 image `render.py` draws, and a monospace code of six
characters always lays out at the same place, so each position is the character whose
drawing, alone at that position, covers most of the screen's dark pixels and least else.
"""

import subprocess
import sys

import gi

gi.require_version("Gdk", "3.0")
gi.require_version("GdkPixbuf", "2.0")
from gi.repository import Gdk, GdkPixbuf  # noqa: E402

ALPHABET = "ACDEFHJKMNPRTUVWXY34679"
LENGTH = 6
WIDTH, HEIGHT = 900, 300
RENDER = "/usr/local/lib/screen-code/render.py"


def dark(pixbuf: GdkPixbuf.Pixbuf) -> int:
    """The pixbuf's dark pixels as the bits of one integer."""
    pixels, stride, channels = pixbuf.get_pixels(), pixbuf.get_rowstride(), pixbuf.get_n_channels()
    red = b"".join(
        pixels[row * stride : row * stride + pixbuf.get_width() * channels : channels]
        for row in range(pixbuf.get_height())
    )
    return int.from_bytes(red.translate(bytes(int(value < 128) for value in range(256))), "big")


def drawn(text: str) -> int:
    png = subprocess.run([sys.executable, RENDER], input=text.encode(), capture_output=True).stdout
    loader = GdkPixbuf.PixbufLoader()
    loader.write(png)
    loader.close()
    return dark(loader.get_pixbuf())


root = Gdk.get_default_root_window()
screen = Gdk.pixbuf_get_from_window(root, 0, 0, root.get_width(), root.get_height())
shown = dark(
    screen.new_subpixbuf(
        (root.get_width() - WIDTH) // 2, (root.get_height() - HEIGHT) // 2, WIDTH, HEIGHT
    ).copy()
)
code = ""
for position in range(LENGTH):
    scores = {}
    for character in ALPHABET:
        alone = drawn(" " * position + character + " " * (LENGTH - position - 1))
        scores[character] = 2 * bin(alone & shown).count("1") - bin(alone).count("1")
    code += max(scores, key=scores.__getitem__)
print(code)
