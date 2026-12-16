"""Request shifted mouse reports on POSIX and cell coordinates in Ghostty."""

from textual.drivers.linux_driver import LinuxDriver


class DataPugPosixDriver(LinuxDriver):
    """Keep XTSHIFTESCAPE scoped to Textual's mouse reporting lifetime."""

    def _enable_mouse_support(self) -> None:
        # Queue the request before Textual writes and flushes its mouse modes.
        if self._mouse:
            self.write("\x1b[>1s")  # Report Shift to the application.
        super()._enable_mouse_support()

    def _disable_mouse_support(self) -> None:
        if self._mouse:
            self.write("\x1b[>0s")  # Return Shift to terminal selection.
        super()._disable_mouse_support()


class GhosttyDriver(DataPugPosixDriver):
    def _query_in_band_window_resize(self) -> None:
        # Textual 8 couples in-band resize (2048) to pixel mouse reports (1016).
        # A cell report decoded as pixels lands near the top left, not on the
        # clicked widget. Keep SIGWINCH resizing and request SGR cells instead.
        self.write("\x1b[?2048l")
        if self._mouse:
            self.write("\x1b[?1016l\x1b[?1006h")
