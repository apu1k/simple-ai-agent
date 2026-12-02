#!/usr/bin/env bash
# Seed a mounted disposable worker clone from a trusted, hash-locked wheelhouse.
# Run as root in WSL: bash install_worker_venv.sh ROOTFS WHEELHOUSE REQUIREMENTS_LOCK
set -euo pipefail
umask 022

if [[ $# != 3 || $EUID != 0 ]]; then
    printf 'Usage (root in WSL): %s MOUNTED_WORKER_CLONE WHEELHOUSE REQUIREMENTS_LOCK\n' "$0" >&2
    exit 2
fi
root=$(realpath -e -- "$1")
wheels=$(realpath -e -- "$2")
lock=$(realpath -e -- "$3")
worker_unit="$root/etc/systemd/system/night-shift-worker.service"
opt="$root/opt/night-shift"
venv="$opt/venv"
if [[ $root == / || $(findmnt -rn -M "$root" -o FSTYPE) != ext4 || ! -f $worker_unit \
      || $(realpath -e -- "$opt") != "$opt" || ! -d $wheels || ! -f $lock ]]; then
    echo 'Expected a separately mounted ext4 Night Shift worker clone and a wheelhouse/lock.' >&2
    exit 2
fi
if [[ -e $venv || -L $venv ]]; then
    echo 'Refusing to replace an existing worker venv; use a fresh clone.' >&2
    exit 2
fi
[[ $(realpath -e -- "$root/tmp") == "$root/tmp" ]]

# No DNS changes, host bind mounts, build hooks, index access, or host credential
# environment. The network namespace is mandatory, including for pip's own checks.
unshare_bin=$(command -v unshare)
chroot_bin=$(command -v chroot)
jail() {
    env -i PATH=/usr/sbin:/usr/bin:/sbin:/bin HOME=/tmp LC_ALL=C.UTF-8 \
        "$unshare_bin" --net -- "$chroot_bin" "$@"
}
uid=$(jail "$root" /usr/bin/id -u night-shift)
gid=$(jail "$root" /usr/bin/id -g night-shift)
[[ $uid =~ ^[1-9][0-9]*$ && $gid =~ ^[1-9][0-9]*$ ]]
stage=$(mktemp -d -- "$root/tmp/night-shift-wheelhouse.XXXXXXXX")
trap 'rm -rf -- "$stage"' EXIT
install -m 0644 -- "$lock" "$stage/requirements.lock"
shopt -s nullglob
wheel_files=("$wheels"/*.whl)
if (( ${#wheel_files[@]} == 0 )); then
    echo 'The supplied wheelhouse contains no wheels.' >&2
    exit 2
fi
for wheel in "${wheel_files[@]}"; do
    [[ -f $wheel && ! -L $wheel ]]
    install -m 0644 -- "$wheel" "$stage/"
done
inside_stage=${stage#"$root"}
inside_venv=/opt/night-shift/venv
mkdir -m 0755 -- "$venv"
jail "$root" /usr/bin/python3 -m venv --without-pip "$inside_venv"
pip_wheels=("$stage"/pip-*.whl)
if (( ${#pip_wheels[@]} != 1 )); then
    echo 'Expected exactly one pip wheel in wheelhouse for --without-pip bootstrap.' >&2
    exit 2
fi
inside_pip_wheel=${pip_wheels[0]#"$root"}
jail "$root" /usr/bin/env "PYTHONPATH=$inside_pip_wheel" \
    "$inside_venv/bin/python" -m pip --isolated --disable-pip-version-check install \
    --no-index --no-cache-dir --only-binary=:all: --require-hashes --find-links "$inside_stage" \
    -r "$inside_stage/requirements.lock"

# Root owns the toolchain; the unprivileged worker may execute but not modify it.
chown -Rh 0:0 -- "$venv"
chmod -R go-w -- "$venv"
jail --userspec="$uid:$gid" "$root" "$inside_venv/bin/python" -m pip --isolated --disable-pip-version-check check
for tool in pytest ruff mypy; do
    jail --userspec="$uid:$gid" "$root" "$inside_venv/bin/$tool" --version
done
echo 'worker_venv_verified=ok'
