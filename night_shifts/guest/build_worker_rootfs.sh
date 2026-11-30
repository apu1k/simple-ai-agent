#!/usr/bin/env bash
# Configure a cloned Ubuntu worker rootfs mounted in WSL for Night Shift Gate B/C.
# Usage (as root inside WSL):
#   build_worker_rootfs.sh <mounted_rootfs_dir> <repo_guest_dir>
set -euo pipefail

ROOTFS="$1"
GUEST_DIR="$2"

if [ ! -d "$ROOTFS/etc/systemd/system" ] || [ ! -f "$GUEST_DIR/prepare_workspace.py" ]; then
    echo "Invalid ROOTFS or GUEST_DIR" >&2
    exit 2
fi

install_lf() {
    local mode="$1" src="$2" dst="$3"
    tr -d '\r' < "$src" > "$dst"
    chmod "$mode" "$dst"
}

# 1. Install guest scripts (normalized to LF)
install -d -m 0755 "$ROOTFS/usr/local/lib/night-shift"
install_lf 0755 "$GUEST_DIR/prepare_workspace.py" "$ROOTFS/usr/local/lib/night-shift/prepare_workspace.py"
install_lf 0755 "$GUEST_DIR/worker_daemon.py" "$ROOTFS/usr/local/lib/night-shift/worker_daemon.py"

# 2. Create mount/work/runtime directories
install -d -m 0755 "$ROOTFS/mnt/input" "$ROOTFS/work" "$ROOTFS/workspace" "$ROOTFS/run/night-shift" "$ROOTFS/opt/night-shift"

# 3. Ensure hv_sock loads automatically at boot
install -d -m 0755 "$ROOTFS/etc/modules-load.d"
printf 'hv_sock\n' > "$ROOTFS/etc/modules-load.d/night-shift.conf"
chmod 0644 "$ROOTFS/etc/modules-load.d/night-shift.conf"

# 4. Mask systemd-networkd-wait-online so offline boot doesn't stall for 2 minutes
rm -f "$ROOTFS/etc/systemd/system/network-online.target.wants/systemd-networkd-wait-online.service"
ln -sf /dev/null "$ROOTFS/etc/systemd/system/systemd-networkd-wait-online.service"

# 5. Disable old Gate A serial test unit and enable the prepare + worker units
rm -f "$ROOTFS/etc/systemd/system/multi-user.target.wants/night-shift-protocol-test.service"
install_lf 0644 "$GUEST_DIR/night-shift-prepare.service" "$ROOTFS/etc/systemd/system/night-shift-prepare.service"
install_lf 0644 "$GUEST_DIR/night-shift-worker.service" "$ROOTFS/etc/systemd/system/night-shift-worker.service"
install -d -m 0755 "$ROOTFS/etc/systemd/system/multi-user.target.wants"
ln -sf /etc/systemd/system/night-shift-prepare.service \
    "$ROOTFS/etc/systemd/system/multi-user.target.wants/night-shift-prepare.service"
ln -sf /etc/systemd/system/night-shift-worker.service \
    "$ROOTFS/etc/systemd/system/multi-user.target.wants/night-shift-worker.service"

# 6. Verify syntax of installed Python scripts using host python3
python3 -m py_compile \
    "$ROOTFS/usr/local/lib/night-shift/prepare_workspace.py" \
    "$ROOTFS/usr/local/lib/night-shift/worker_daemon.py"
rm -rf "$ROOTFS/usr/local/lib/night-shift/__pycache__"

echo "worker_rootfs_configured=ok"
