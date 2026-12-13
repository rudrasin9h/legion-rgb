# Legion RGB (beta)

Control a Lenovo Legion Gen 10 ITE 8258 keyboard (`048d:c195`) from a GTK4 panel, a system tray icon or a terminal. The user daemon owns the device and keeps effects running after the panel closes.

**Beta hardware support.** On the Legion 5 15IAX10 (83F0), static lighting worked through the vendor interface and the Wayland portal captured the screen. The LampArray interface accepted color changes without visibly updating the keys on that machine. Verify visible output on your model before relying on ambient sync. The optional vendor-profile mode saves keyboard profile 1 on each color change. Its flash endurance is unknown.

## Install on CachyOS or Arch

From this checkout, build and install the local package. Choose the screen-sharing backend for your compositor.

```sh
sudo pacman -S --needed base-devel
sudo pacman -S --needed xdg-desktop-portal-kde   # Plasma
# For a wlroots desktop using the wlr portal, install xdg-desktop-portal-wlr instead.
makepkg -si
sudo udevadm control --reload-rules
sudo udevadm trigger --action=add --subsystem-match=hidraw
udevadm settle
systemctl --user daemon-reload
systemctl --user enable --now legion-rgbd.service
legion-rgbctl devices
legion-rgbctl status
legion-rgb
```

The package installs the session service, desktop launcher and device-specific udev rule. The rule grants hidraw access to the active seat user. Log in locally and run all three application commands as your usual user. The driver uses the Linux hidraw feature-report ioctl through Python's native fcntl module.

## Controls

```sh
legion-rgbctl static ff6600
legion-rgbctl zone 24 2244ff
legion-rgbctl brightness 35
legion-rgbctl effect wave
legion-rgbctl effect breathe
legion-rgbctl ambient
legion-rgbctl off
legion-rgbctl restore
```

Zone numbers run from 1 to 24. To submit a whole palette in one command, pass 24 hex colors to `legion-rgbctl zones`. Brightness ranges from 0 to 100. Off preserves the palette, brightness and selected mode. Restore resumes that mode, including a new portal selection for ambient. State is saved in `$XDG_STATE_HOME/legion-rgb/state.json`, defaulting to `~/.local/state/legion-rgb/state.json`.

Each mode button takes effect immediately. The highlighted button tracks the daemon, including changes from the CLI. In Static, choose a zone and confirm a color to update it. Click Ambient once, select a monitor in the desktop picker and confirm sharing. The panel shows when media frames start arriving. The daemon passes the portal's PipeWire file descriptor and node ID to GStreamer. Native video filters reduce the full monitor image to a 64 × 36 RGB sample. Ambient averages those pixels and sets every zone to the same color. Ambient uses 100% keyboard brightness and applies the configured HSV saturation multiplier, clamped at full saturation. Leaving Ambient restores the normal brightness setting. A fullscreen video fills the sample. A windowed video contributes in proportion to the area it occupies. Switching mode or turning the lights off closes capture. Use `status` for capture errors, including a declined selection. The panel's tray icon reopens the controls on desktops that provide a StatusNotifier watcher. **Quit panel** exits the UI while lighting continues.

## Interfaces and configuration

The daemon reads the HID identity and feature report sizes from sysfs, then checks the identity and descriptor again on the open file descriptor. It tries LampArray first, reads the 24 lamp positions, orders them by horizontal position and takes host control. Each frame uses three eight-lamp updates. Clean shutdown returns the LampArray to autonomous mode.

If opening or initializing LampArray fails, the daemon tries the matching vendor interface. Its static protocol writes controller **profile 1**. It supports solid colors, per-zone colors, brightness and off/restore. Wave and breathe program a firmware effect once per change. By default with the vendor backend, the first captured media frame opens the LampArray sibling on the same USB keyboard. The daemon reads its lamp intensities, sends a paced host takeover, and routes live frames there until capture ends. Ambient applies the newest available color at most once per second by default. Set `ambient_hz` (1–165) to change the ceiling. Capture samples up to that rate. Slow HID transfers run sequentially and pending samples are coalesced to the newest color. The status field `ambient_device` identifies the output interface. If only vendor static colors work, `ambient_output = "vendor-profile"` with `backend = "vendor"` uses the static-color command for ambient. This saves profile 1 on each change, up to 3,600 saves per hour at the default rate, and potentially many more at higher settings. Flash endurance on this controller is unknown. Firmware on some models can acknowledge LampArray writes while continuing to display a built-in effect. In `legion-rgbctl status`, `capture_frames` counts incoming samples in the current or most recent ambient session, `sample_age_s` is the time since the latest sample, and `screen_color` is the sampled RGB before brightness scaling. The cumulative `frames` counter measures keyboard writes. Duplicate colors require only one write. [Vendor protocol measurements](https://github.com/ulrickpsp/legion-control-linux/blob/main/docs/RGB-PROTOCOL.md) · [C195 firmware report](https://github.com/xz-dev/hid-rgb-ctl/issues/10)

Optional configuration goes in `~/.config/legion-rgb/config.toml` (or under `$XDG_CONFIG_HOME`). Restart the user service after editing.

```toml
backend = "auto"  # auto, lamp, vendor
ambient_saturation = 1.5  # 1 preserves screen saturation; 0 gives grayscale
fps = 12          # 1–30
# device = "/dev/hidraw5"  # use the path reported by legion-rgbctl devices
# Each output slot takes its color from the listed logical zone.
zone_order = [1,2,3,4,5,6,7,8,9,10,11,12,13,14,15,16,17,18,19,20,21,22,23,24]
```

## Verification

Run `python -m unittest discover -s tests -v` from the checkout. For an interactive test without a keyboard, run `legion-rgbd --mock` with the normal service stopped, then use the same CLI and panel in your desktop session. Mock mode uses its own state file. The local IPC endpoint is `$XDG_RUNTIME_DIR/legion-rgb/control.sock`.

On hardware, apply a solid color, set zones 1 and 24 to distinct colors, then check off/restore. For ambient, share the monitor and play a fullscreen video with distinct color changes. Confirm that all zones follow the screen average together and the compositor's capture indicator disappears after switching to static. For startup or device-access failures inspect `journalctl --user -u legion-rgbd.service -b`.
# legion-rgb
