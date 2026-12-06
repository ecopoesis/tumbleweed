"""The broker's notices as a strip in the trusted chrome region (#167, I5).

Labels only, set with `set_text`: our sentence, and the tool's own name apart, labelled as the
tool's words. Hidden while there is nothing to say. A button on each dismisses it.
"""

from typing import final

from tumbleweed.shell._gi import Gtk
from tumbleweed.shell._widgets import plain_label
from tumbleweed.shell.viewmodel.display import display_text
from tumbleweed.shell.viewmodel.notices import NoticeController, NoticeLine


@final
class NoticeBanner(Gtk.Box):
    def __init__(self) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        self.set_name("tumbleweed-notices")
        self.set_margin_start(12)
        self.set_margin_end(12)
        self.set_margin_top(6)
        self.set_margin_bottom(6)
        self.set_visible(False)
        self.controller = NoticeController(self)

    def present(self, lines: tuple[NoticeLine, ...]) -> None:
        while (child := self.get_first_child()) is not None:
            self.remove(child)
        for line in lines:
            row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            words = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
            words.set_hexpand(True)
            words.append(plain_label(line.text, wrap=True))
            words.append(
                plain_label(
                    "The tool's own name (its words, not checked):",
                    css_classes=["caption", "dim-label"],
                )
            )
            words.append(plain_label(display_text(line.tool_name), wrap=True))
            row.append(words)
            dismiss = Gtk.Button(label="Dismiss")
            dismiss.set_valign(Gtk.Align.START)
            dismiss.connect(
                "clicked",
                lambda _button, tool=line.tool, reason=line.reason: self.controller.dismiss(
                    tool, reason
                ),
            )
            row.append(dismiss)
            self.append(row)
        self.set_visible(bool(lines))
