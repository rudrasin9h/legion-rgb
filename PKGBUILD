pkgname=legion-rgb
pkgver=0.1.1beta1
pkgrel=1
pkgdesc="Beta 24-zone Legion keyboard lighting and Wayland ambient sync"
arch=('any')
depends=(python python-gobject gtk4 libadwaita gstreamer gst-plugins-base gst-plugins-good gst-plugin-pipewire xdg-desktop-portal)
makedepends=(python-build python-setuptools python-wheel python-installer)
optdepends=('xdg-desktop-portal-kde: Plasma screen sharing' 'xdg-desktop-portal-wlr: wlroots screen sharing')
# Local checkout build, including the working tree's Python sources and integration files.
source=(pyproject.toml)
sha256sums=(SKIP)

prepare() {
    mkdir -p "$srcdir/legion_rgb" "$srcdir/packaging"
    cp "$startdir"/legion_rgb/*.py "$srcdir/legion_rgb/"
    cp "$startdir"/packaging/* "$srcdir/packaging/"
}

build() {
    cd "$srcdir"
    python -m build --wheel --no-isolation --outdir "dist/$pkgver"
}

package() {
    cd "$srcdir"
    python -m installer --destdir="$pkgdir" "dist/$pkgver"/*.whl
    install -Dm644 packaging/99-legion-rgb.rules "$pkgdir/etc/udev/rules.d/99-legion-rgb.rules"
    install -Dm644 packaging/legion-rgbd.service "$pkgdir/usr/lib/systemd/user/legion-rgbd.service"
    install -Dm644 packaging/io.github.legionrgb.Panel.desktop "$pkgdir/usr/share/applications/io.github.legionrgb.Panel.desktop"
}
