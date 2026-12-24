#!/usr/bin/env bash
# pack-swu.sh — assemble a (signed) .swu OTA package.
#
# Called by `make swu`. Fills in the sw-description template from meta-zion
# (version, file names, per-artifact sha256), signs it when the private key
# is present, and packs everything in the order SWUpdate expects.
#
# The hardware revision and the version come from the root filesystem that is
# packed, so that a package always says what is in it. A version other than
# <version> is an error: the device compares it to refuse downgrades.
#
# SWU_KEY            private key (default: swupdate/keys/ in the layer)
# ZION_RELEASE=1     refuse to make an unsigned package
#
# Usage:
#   scripts/pack-swu.sh <rootfs.ext4> <Image> <system.dtb> <layer-dir> \
#                       <version> <workdir> <out.swu>

set -euo pipefail

[ $# -eq 7 ] || { sed -n '/^# Usage:/,/^$/p' "$0" >&2; exit 2; }
rootfs="$1" kernel="$2" dtb="$3" layer="$4" version="$5" work="$6" out="$7"

die() { echo "ERROR: $*" >&2; exit 1; }

[ -f "$rootfs" ] || die "rootfs '$rootfs' not found — is 'ext4' in IMAGE_FSTYPES?"
[ -f "$kernel" ] || die "kernel '$kernel' not found"
[ -f "$dtb" ]    || die "device tree '$dtb' not found"
# p2 and p3 are 8192 MiB (meta-zion/wic/sdimage-zynqmp.wks)
[ "$(stat -Lc %s "$rootfs")" -le $((8192 * 1024 * 1024)) ] || die "rootfs is larger than a slot"

PATH="$PATH:/usr/sbin:/sbin"
command -v debugfs >/dev/null || die "debugfs not found (package e2fsprogs)"
from_rootfs() { debugfs -R "cat $1" "$rootfs" 2>/dev/null; }
hwrev=$(from_rootfs /etc/hwrevision | awk 'NR == 1 { print $2 }')
[[ "$hwrev" =~ ^[A-Za-z0-9.-]+$ ]] || die "no hardware revision in /etc/hwrevision of $rootfs"
# /etc/os-release is a link to this file, and debugfs does not follow links.
image_version=$(from_rootfs /usr/lib/os-release | sed -n 's/^VERSION_ID="\{0,1\}\([^"]*\)"\{0,1\}$/\1/p')
[ "$image_version" = "$version" ] || \
    die "the image is version '$image_version', not '$version': rebuild it with ZION_VERSION=$version"

key="${SWU_KEY:-$layer/swupdate/keys/swupdate-private.pem}"
pub="$layer/recipes-swupdate/zion-swupdate-config/files/swupdate-public.pem"

rm -rf "$work"
mkdir -p "$work"
echo "Packaging OTA update from: $rootfs"
gzip -nc "$rootfs" > "$work/rootfs.ext4.gz"
cp -L "$kernel" "$work/Image"
cp -L "$dtb"    "$work/system.dtb"
cp "$layer/swupdate/pre-install.sh" "$layer/swupdate/post-install.sh" "$work/"

sha() { sha256sum "$work/$1" | cut -d' ' -f1; }
sed -e "s|@@VERSION@@|$version|g" \
    -e "s|@@HWREV@@|$hwrev|g" \
    -e "s|@@KERNEL@@|Image|g" \
    -e "s|@@DTB@@|system.dtb|g" \
    -e "s|@@SHA256_ROOTFS@@|$(sha rootfs.ext4.gz)|" \
    -e "s|@@SHA256_KERNEL@@|$(sha Image)|" \
    -e "s|@@SHA256_DTB@@|$(sha system.dtb)|" \
    -e "s|@@SHA256_PREINST@@|$(sha pre-install.sh)|" \
    -e "s|@@SHA256_POSTINST@@|$(sha post-install.sh)|" \
    "$layer/swupdate/sw-description" > "$work/sw-description"

# The device rejects any artifact without a hash, so never ship such a package.
if grep -q '@@' "$work/sw-description"; then
    die "unresolved placeholder in sw-description: $(grep -o '@@[A-Z0-9_]*@@' "$work/sw-description" | sort -u | xargs)"
fi
files=$(grep -c '^ *filename *=' "$work/sw-description")
hashes=$(grep -c '^ *sha256 *= *"[0-9a-f]\{64\}"' "$work/sw-description" || true)
[ "$files" -eq "$hashes" ] || \
    die "sw-description has $files artifacts but $hashes sha256 entries — update meta-zion"

members=(sw-description)
if [ -f "$key" ]; then
    openssl pkey -in "$key" -pubout | cmp -s - <(openssl pkey -pubin -in "$pub") || \
        die "$key does not match the public key baked into the image ($pub)"
    echo "Signing sw-description (RSA, SHA-256) ..."
    openssl dgst -sha256 -sign "$key" -out "$work/sw-description.sig" "$work/sw-description"
    members+=(sw-description.sig)
elif [ "${ZION_RELEASE:-0}" = 1 ]; then
    die "no private key at $key — a release must be signed (set SWU_KEY=)"
else
    echo "WARNING: no private key at $key — packing an UNSIGNED .swu." >&2
    echo "         Zion devices only accept signed packages and will reject it." >&2
fi
members+=(pre-install.sh post-install.sh rootfs.ext4.gz Image system.dtb)

(cd "$work" && printf '%s\n' "${members[@]}" | cpio -o --quiet -H newc) > "$out"
echo "OTA package: $out (version $version, hardware $hwrev)"
