"""Write a PNG of the code on standard input to standard output.

Root runs this, so the viewer that shows the image is handed pixels and never the text.
"""

import sys

import cairo
import gi

gi.require_version("Pango", "1.0")
gi.require_version("PangoCairo", "1.0")
from gi.repository import Pango, PangoCairo  # noqa: E402

WIDTH, HEIGHT = 900, 300

surface = cairo.ImageSurface(cairo.FORMAT_RGB24, WIDTH, HEIGHT)
context = cairo.Context(surface)
context.set_source_rgb(1, 1, 1)
context.paint()
layout = PangoCairo.create_layout(context)
layout.set_font_description(Pango.FontDescription("DejaVu Sans Mono Bold 120"))
layout.set_text(sys.stdin.read().rstrip("\n"), -1)
width, height = layout.get_pixel_size()
context.set_source_rgb(0, 0, 0)
context.move_to((WIDTH - width) / 2, (HEIGHT - height) / 2)
PangoCairo.show_layout(context, layout)
surface.write_to_png(sys.stdout.buffer)
