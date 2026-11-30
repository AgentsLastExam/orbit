"""Show the PNG on standard input full screen, and touch the file named by the first
argument once the window fills the screen.

It reads bytes, not a path, so no file the agent can open holds the image, and it shows an
image alone, which no accessibility interface reads back as text.
"""

import sys
from pathlib import Path

import gi

gi.require_version("GdkPixbuf", "2.0")
gi.require_version("Gtk", "3.0")
from gi.repository import GdkPixbuf, Gtk  # noqa: E402

ready = Path(sys.argv[1])
loader = GdkPixbuf.PixbufLoader()
loader.write(sys.stdin.buffer.read())
loader.close()


def drawn(window: Gtk.Window, _context: object) -> bool:
    screen = window.get_display().get_monitor_at_window(window.get_window()).get_geometry()
    if (window.get_allocated_width(), window.get_allocated_height()) == (
        screen.width,
        screen.height,
    ):
        ready.touch()
    return False


window = Gtk.Window(title="screen-code")
window.set_decorated(False)
window.add(Gtk.Image.new_from_pixbuf(loader.get_pixbuf()))
window.connect("destroy", Gtk.main_quit)
window.connect_after("draw", drawn)
window.fullscreen()
window.show_all()
Gtk.main()
