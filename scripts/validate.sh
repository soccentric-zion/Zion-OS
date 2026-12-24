#!/usr/bin/env bash
# validate.sh — static invariants for the Zion-OS build system.
#
# Called by `make validate`. Checks that the pieces the build/OTA flow
# depends on actually line up — the class of bug where a file exists but
# is dead (e.g. a kernel fragment no bbappend references, or an fw_env
# config pointing at storage U-Boot never writes).
#
# Usage: scripts/validate.sh [board]

set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# ZION_LAYER can point at another meta-zion checkout (e.g. ../meta-zion).
ZION="${ZION_LAYER:-${ROOT}/meta/meta-zion}"
BOARD="${1:-}"

if [ ! -f "${ZION}/conf/layer.conf" ]; then
    echo "ERROR: meta-zion not found at ${ZION} — run 'make build' once (kas clones it)" >&2
    exit 1
fi

fails=0
check() {
    # check <description> <condition...>
    local desc="$1"; shift
    if "$@" >/dev/null 2>&1; then
        echo "  ok    ${desc}"
    else
        echo "  FAIL  ${desc}"
        fails=$((fails + 1))
    fi
}

echo "== Zion-OS validation ${BOARD:+(${BOARD})} =="

# --- layer integrity ---------------------------------------------------------
check "layer.conf has BBFILE_COLLECTIONS"        grep -q "BBFILE_COLLECTIONS += \"meta-zion\"" "${ZION}/conf/layer.conf"
check "LAYERSERIES_COMPAT set"                   grep -q "LAYERSERIES_COMPAT_meta-zion" "${ZION}/conf/layer.conf"
check "layer registered in kas meta-zion.yaml"   grep -q "kas/repos/meta-zion.yaml" "${ROOT}/kas/common.yaml"

# --- kas / board config ------------------------------------------------------
check "kas common.yaml exists"                   test -f "${ROOT}/kas/common.yaml"
check "kv260 board config exists"                test -f "${ROOT}/kas/boards/kv260.yaml"
check "kr260 board config exists"                test -f "${ROOT}/kas/boards/kr260.yaml"
check "kv260 declares a machine"                 grep -q "^machine:" "${ROOT}/kas/boards/kv260.yaml"
check "kr260 declares a machine"                 grep -q "^machine:" "${ROOT}/kas/boards/kr260.yaml"
check "meta-zion follows master, no commit pin"  bash -c "grep -q 'branch: master' '${ROOT}/kas/repos/meta-zion.yaml' && ! grep -q '^ *commit:' '${ROOT}/kas/repos/meta-zion.yaml'"

for f in "${ROOT}"/kas/repos/*.yaml; do
    name="$(basename "$f" .yaml)"
    [ "$name" = "meta-zion" ] || \
        check "${name} is pinned to a commit"    grep -Eq '^ *commit: [0-9a-f]{40}' "$f"
done

# --- image / OTA chain -------------------------------------------------------
WKS="${ZION}/wic/sdimage-zynqmp.wks"
wks_part() { # wks_part <number> <label>: that partition has that label
    local line; line=$(grep '^part ' "${WKS}" | sed -n "${1}p")
    [[ "${line}" =~ (--label |label=)"${2}"([\" ]|$) ]]
}
check "image recipe exists"                      test -f "${ZION}/recipes-core/images/zion-image.bb"
check "disk is GPT (five partitions)"            grep -Eq "^bootloader .*--ptable gpt" "${WKS}"
check "p1 boot, p2 rootfs-a, p3 rootfs-b"        eval "wks_part 1 boot && wks_part 2 rootfs-a && wks_part 3 rootfs-b"
check "p4 is pst, 2048 MiB"                      eval "wks_part 4 pst && grep -Eq 'label=pst.*--fixed-size 2048M?' '${WKS}'"
check "p5 is home and the last partition"        eval "wks_part 5 home && [ \$(grep -c '^part ' '${WKS}') -eq 5 ]"
check "fstab mounts /pst and /home by label"     eval "grep -q 'LABEL=pst' '${ZION}/recipes-core/images/zion-image.bb' && grep -q 'LABEL=home' '${ZION}/recipes-core/images/zion-image.bb'"
check "/home growth does not use parted -s"      bash -c "! grep -v '^ *#' '${ZION}/recipes-core/zion-data-init/files/zion-data-init.sh' | grep -q 'parted -s'"
check "update refuses the old disk layout"       grep -q "pst" "${ZION}/swupdate/pre-install.sh"
check "update labels the slot it wrote"          grep -Eq "e2label|tune2fs -L" "${ZION}/swupdate/post-install.sh"
check "update is tied to one board"              grep -q "@@HWREV@@" "${ZION}/swupdate/sw-description"
check "sw-description exists"                    test -f "${ZION}/swupdate/sw-description"
check "sw-description targets inactive slot"     grep -q "swupdate-inactive" "${ZION}/swupdate/sw-description"
check "sw-description includes kernel+dtb"       bash -c "grep -q '@@KERNEL@@' '${ZION}/swupdate/sw-description' && grep -q '@@DTB@@' '${ZION}/swupdate/sw-description'"
check "sw-description has a sha256 per artifact" bash -c "[ \$(grep -c '^ *filename *=' '${ZION}/swupdate/sw-description') -eq \$(grep -c '^ *sha256 *=' '${ZION}/swupdate/sw-description') ]"
check "pre-install leaves /boot writable"        bash -c "! grep -q '^mount.*remount,ro /boot' '${ZION}/swupdate/pre-install.sh'"
check "pre/post-install scripts exist"           bash -c "test -f '${ZION}/swupdate/pre-install.sh' && test -f '${ZION}/swupdate/post-install.sh'"
check "boot.cmd.zion has slot marker logic"      bash -c "grep -q 'slot_b' '${ZION}/recipes-bsp/u-boot/u-boot-xlnx-scr/boot.cmd.zion' && grep -q 'upgrade_pending' '${ZION}/recipes-bsp/u-boot/u-boot-xlnx-scr/boot.cmd.zion'"
check "boot.cmd.zion enforces boot counter"      grep -q "bootcount" "${ZION}/recipes-bsp/u-boot/u-boot-xlnx-scr/boot.cmd.zion"
check "u-boot-xlnx-scr bbappend selects zion script" bash -c "grep -q 'BOOTMODE:k26-smk-kv-sdt = \"zion\"' '${ZION}/recipes-bsp/u-boot/u-boot-xlnx-scr.bbappend' && grep -q 'BOOTMODE:k26-smk-kr-sdt = \"zion\"' '${ZION}/recipes-bsp/u-boot/u-boot-xlnx-scr.bbappend'"

# --- U-Boot env / userspace wiring (fw_printenv chain) ------------------------
check "fw_env.config references QSPI env symlinks" bash -c "grep -q '/dev/zion/uboot-env' '${ZION}/recipes-swupdate/zion-swupdate-config/files/fw_env.config'"
check "udev rule maps MTD names to env symlinks"   bash -c "grep -q 'U-Boot storage variables' '${ZION}/recipes-swupdate/zion-swupdate-config/files/60-zion-uboot-env.rules'"
check "recipe installs udev rule"                  grep -q "60-zion-uboot-env.rules" "${ZION}/recipes-swupdate/zion-swupdate-config/zion-swupdate-config.bb"
check "bootcheck writes /boot_ok handshake"        grep -q "boot_ok" "${ZION}/recipes-swupdate/zion-swupdate-config/files/swupdate-bootcheck.sh"

# --- kernel fragment is wired (not a dead file) ------------------------------
check "kernel fragment referenced by a bbappend"  bash -c "grep -rq 'zion-base.cfg' '${ZION}/recipes-kernel/linux/'*.bbappend"
check "kernel fragment has CONFIG_ lines"         grep -q "^CONFIG_" "${ZION}/recipes-kernel/linux/files/zion-base.cfg"

# --- swupdate signing --------------------------------------------------------
check "SIGNED_IMAGES enabled in swupdate bbappend" grep -q "CONFIG_SIGNED_IMAGES=y" "${ZION}/recipes-support/swupdate/files/zion-signing.cfg"
check "swupdate signature algorithm selected"      grep -q "^CONFIG_SIGALG_RAWRSA=y" "${ZION}/recipes-support/swupdate/files/zion-signing.cfg"
check "swupdate has systemd notify support"        grep -q "^CONFIG_SYSTEMD=y" "${ZION}/recipes-support/swupdate/files/zion-signing.cfg"
check "/etc/hwrevision is installed"               grep -q "sysconfdir}/hwrevision" "${ZION}/recipes-swupdate/zion-swupdate-config/zion-swupdate-config.bb"
check "swupdate-start validates public key"        grep -q "openssl pkey -pubin" "${ZION}/recipes-swupdate/zion-swupdate-config/files/swupdate-start.sh"
check "committed public key parses as PEM pub"     bash -c "openssl pkey -pubin -in '${ZION}/recipes-swupdate/zion-swupdate-config/files/swupdate-public.pem' -noout"
check "private key (if present) is outside recipes" bash -c "[ ! -e '${ZION}/recipes-swupdate/zion-swupdate-config/files/swupdate-private.pem' ]"
check "pack-swu.sh signs when private key exists"  grep -q "swupdate-private.pem" "${ROOT}/scripts/pack-swu.sh"

# --- security invariants ------------------------------------------------------
check "root has no usable password"               grep -q '|root:\*:|' "${ZION}/recipes-core/images/zion-image.bb"
check "production is not a developer image"       grep -qx 'ZION_DEVELOPER_IMAGE = "0"' "${ZION}/recipes-core/images/zion-image-production.bb"
check "openssh drop-in disables root login"        grep -q "PermitRootLogin no" "${ZION}/recipes-connectivity/openssh/files/50-zion.conf"
check "openssh bbappend exists"                    test -f "${ZION}/recipes-connectivity/openssh/openssh_%.bbappend"
check "operator user documented (zion)"            grep -q "useradd.*zion" "${ZION}/recipes-core/images/zion-image.bb"

# --- release -----------------------------------------------------------------
check "release revisions are all commits"         python3 -c "
import importlib.util, sys
spec = importlib.util.spec_from_file_location('rc', '${ROOT}/scripts/release-check.py')
m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
m.parse_revisions(open('${ZION}/conf/zion-release-revisions.inc').read())"
check "image version comes from ZION_VERSION"     bash -c "grep -q 'ZION_VERSION' '${ZION}/recipes-core/os-release/os-release.bbappend' && grep -q '^  ZION_VERSION:' '${ROOT}/kas/common.yaml'"
check "layer does not ship the boot test probe"   bash -c "! grep -rq 'zion-boottest' '${ZION}' --include=*.bb --include=*.bbappend --include=*.inc --include=*.service"

# --- docker / scripts ---------------------------------------------------------
check "docker/yocto Dockerfile exists"             test -f "${ROOT}/docker/yocto/Dockerfile"
check "docker/sdk Dockerfile exists"               test -f "${ROOT}/docker/sdk/Dockerfile"
check "docker/esdk Dockerfile exists"              test -f "${ROOT}/docker/esdk/Dockerfile"
check "kas-container script present"               test -f "${ROOT}/kas-container"
check "generate-swu-keys.sh present"               test -f "${ROOT}/scripts/generate-swu-keys.sh"

echo
if [ "${fails}" -eq 0 ]; then
    echo "ALL CHECKS PASSED"
else
    echo "${fails} CHECK(S) FAILED"
    exit 1
fi
