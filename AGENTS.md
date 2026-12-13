# legion-rgb

Build a native Linux controller for the 24-zone RGB keyboard on Lenovo Legion 5 and 5i Gen 10 laptops. Target CachyOS and Arch Linux on Wayland, including KDE Plasma 6 and wlroots compositors.

## Architecture

- Run `legion-rgbd` as a user-level daemon. Keep keyboard ownership, lighting state, animations and ambient capture in the daemon so closing a client lets effects continue.
- Expose controls through `legion-rgbctl` over a Unix socket. Use the same daemon interface for the lightweight system tray and graphical control panel.
- Use Python 3 with native-backed HID I/O and GStreamer/PipeWire processing. Prefer GTK4 and libadwaita for the control panel.
- Support static color, individual colors for all 24 zones, brightness scaling, simple animations, and off/restore. Preserve the selected lighting state while the output is off.

## Hardware and permissions

- Match the ITE Device(8258) by USB VID/PID `048d:c195` and hidraw uevent `HID_ID=0003:0000048D:0000C195`.
- Enumerate matching `/dev/hidraw*` nodes and inspect their HID report descriptors. Distinguish the standard LampArray collection (usage page `0x0059`) from the vendor-specific interface. Select an interface that supports the required writes, and provide a fallback and configuration override. Hidraw node numbers can change across boots.
- Install the device-specific rule at `/etc/udev/rules.d/99-legion-rgb.rules`. Grant the active local user access to the matching device. The daemon, CLI and GUI must run unprivileged.

## Ambient mode

- Request a screen or media source through `org.freedesktop.portal.ScreenCast`, then consume the selected stream through the portal's PipeWire remote.
- Downscale and sample in native code before handing colors to Python. Map the resulting colors to the 24 physical keyboard zones. Release the stream and portal session when ambient mode ends.
- Exclude X11-only capture paths, including mss, XShmGetImage, scrot and python-xlib.

## Packaging and verification

- Use pacman package names and Arch/CachyOS setup instructions. The requested stack includes python, python-gobject, gtk4, libadwaita, gstreamer, gst-plugins-base, gst-plugins-good, gst-plugin-pipewire, hidapi and python-hidapi.
- Exercise CLI and GUI changes through the daemon socket. Check brightness, zone order, animations and restore behavior. For ambient capture, check source selection, cancellation, session closure and mode switching.
- Distinguish simulated results from physical verification. Confirm visible colors and zone order on the target keyboard, since firmware can acknowledge a report and still override its output.
