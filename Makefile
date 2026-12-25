# =============================================================================
# Zion Yocto Build System
# =============================================================================

# --- Image names -------------------------------------------------------------
.DEFAULT_GOAL := all

KAS_IMAGE        ?= zion-kas:latest
SDK_IMAGE        ?= zion-sdk:latest
ESDK_IMAGE       ?= zion-esdk:latest

# Pin to a specific kas release — https://github.com/siemens/kas/releases
KAS_VERSION      ?= 4.5

# Yocto image recipes built by build / sdk / esdk / rebuild-image targets.
# kas/common.yaml lists the same two as its default targets.
IMAGE_TARGET     ?= zion-image-production zion-image-ivv
# Image that `make swu` packages (zion-image-ivv for an IV&V update).
SWU_IMAGE        ?= zion-image-production
# Image that `make flash` writes to the SD card.
FLASH_IMAGE      ?= zion-image-production

# One version for the image (/etc/os-release) and the OTA package, so that the
# device can tell an update from a downgrade: make swu ZION_VERSION=1.2.3
# Numbers and dots only. Releases use x.y.z, never a date: a date would outrank
# every later 1.x. The default marks a development build.
ZION_VERSION     ?= 0.0.0
ifdef SWU_VERSION
$(error SWU_VERSION is gone: use ZION_VERSION=x.y.z, which sets the version of the image too)
endif
ifneq ($(shell printf '%s' '$(subst ','\'',$(ZION_VERSION))' | grep -cxE '[0-9]+(\.[0-9]+)*'),1)
$(error ZION_VERSION must be numbers separated by dots, such as 1.2.3, not '$(ZION_VERSION)')
endif

# --- Positional board argument -----------------------------------------------
# The board name is typed directly after the target — no BOARD= needed:
#   make image kv260
#   make sdk   kv260
#   make esdk  kv260
#   make shell kv260
# This block MUST appear before the BOARD default and KAS_CONFIG / MACHINE
# definitions so those variables are derived from the correct board name.
_BOARD_TARGETS := image build rebuild-image sdk esdk sdk-image esdk-image shell swu flash check-board validate test-wiring test-boot test-device-hq test-update release cve

ifneq ($(filter $(_BOARD_TARGETS),$(firstword $(MAKECMDGOALS))),)
  _BOARD_ARG := $(word 2,$(MAKECMDGOALS))
  ifneq ($(_BOARD_ARG),)
    # Only apply when BOARD was not explicitly set on the command line
    ifeq ($(origin BOARD),undefined)
      BOARD := $(_BOARD_ARG)
    endif
    # Prevent make from treating the board name as a missing target
    $(eval $(_BOARD_ARG):;@true)
  endif
endif

# --- Board -------------------------------------------------------------------
# Select target board — must match a file in kas/boards/<BOARD>.yaml
# Boards: kv260 (default), kr260
# (_BOARD_GIVEN stays empty when no board was named: check-board then lists all)
_BOARD_GIVEN     := $(BOARD)
BOARD            ?= kv260
KAS_CONFIG       := kas/boards/$(BOARD).yaml

# Sub-make calls (deploy-*) must inherit BOARD and ZION_VERSION, otherwise
# they fall back to the defaults (BOARD=kv260, ZION_VERSION=0.0.0)
# and artifacts get deployed under the wrong board name / fail to find the
# .swu file.
export BOARD
export ZION_VERSION

# Derive MACHINE automatically from the kas yaml
MACHINE          := $(shell grep '^machine:' $(KAS_CONFIG) 2>/dev/null | awk '{print $$2}')

# --- Directories -------------------------------------------------------------
BUILD_DIR        ?= $(CURDIR)/build
DL_DIR           ?= $(CURDIR)/downloads
SSTATE_DIR       ?= $(CURDIR)/sstate-cache
DEPLOY_DIR       ?= $(CURDIR)/deploy

# Root of the locally committed meta-zion layer. kas pulls the layer from
# soccentric-zion/meta-zion into meta/meta-zion/ — the repository root IS the
# OE layer (conf/, recipes-*/, wic/, swupdate/), which is where the swupdate/,
# wic/ etc. content used by the swu target lives.
ZION_LAYER_DIR   := meta/meta-zion

# bitbake output for the selected machine
IMAGES_DIR        = $(BUILD_DIR)/tmp/deploy/images/$(MACHINE)
WIC               = $(IMAGES_DIR)/$(FLASH_IMAGE)-$(MACHINE).rootfs.wic.bz2
# SDK installers carry image and machine in their name; the sdk directory is
# shared by all boards, so always filter by machine.
SDK_GLOB          = *-$(MACHINE)-toolchain-[0-9]*.sh
ESDK_GLOB         = *-$(MACHINE)-toolchain-ext-*.sh

# Build timestamp stamped into manifest.txt and the generated flash/install
# scripts. Deploy folders are NOT timestamped — every deploy wipes and
# replaces deploy/<type>/<board>/ so exactly one copy is kept on disk.
DEPLOY_TS        := $(shell date +%Y%m%d_%H%M%S)

# SDK / eSDK install paths inside the Docker containers
SDK_INSTALL_DIR  ?= /opt/poky/sdk
ESDK_INSTALL_DIR ?= /opt/poky/esdk

# --- kas-container -----------------------------------------------------------
KAS_CONTAINER     := $(CURDIR)/kas-container
KAS_CONTAINER_URL  = https://raw.githubusercontent.com/siemens/kas/refs/tags/$(KAS_VERSION)/kas-container

# All KAS operations go through kas-container which handles Docker volume
# mounts, UID/GID remapping, and build-dir env vars automatically.
# Hosts without git: let kas-container still find the repo root.
KAS_NOGIT = $(if $(shell command -v git 2>/dev/null),,PATH="$(CURDIR)/scripts/nogit:$$PATH" KAS_REPO_ROOT=$(CURDIR))

KAS_ENV = \
	$(KAS_NOGIT) \
	KAS_CONTAINER_IMAGE=$(KAS_IMAGE) \
	KAS_BUILD_DIR=$(BUILD_DIR) \
	DL_DIR=$(DL_DIR) \
	SSTATE_DIR=$(SSTATE_DIR) \
	$(if $(wildcard $(HOME)/.ssh),KAS_SSH_DIR=$(HOME)/.ssh)

# Containers on the default bridge network copy the host's /etc/resolv.conf.
# On hosts whose resolver is Tailscale MagicDNS (nameserver 100.100.100.100)
# that resolver is unreachable from the bridge, so every lookup inside the
# container fails ("Temporary failure in name resolution") and kas cannot
# git-clone any repo. Point the container at a public resolver to work
# around it; set KAS_DNS= to disable the override.
KAS_DNS ?= 8.8.8.8

# meta-zion follows master with no commit pin (kas/repos/meta-zion.yaml).
# Without --update kas sees the local master branch, skips the fetch and
# silently builds whatever layer commit it cloned first. Set KAS_UPDATE= to
# build offline from the current checkouts.
KAS_UPDATE ?= --update

# Set by `make release`: a kas file with fixed revisions, added to KAS_CONFIG.
KAS_OVERLAY ?=
# ZION_VERSION reaches bitbake through the env: section of kas/common.yaml.
KAS_RUN = $(KAS_ENV) $(KAS_CONTAINER) \
	--docker-args "$(if $(strip $(KAS_DNS)),--dns $(KAS_DNS) )-e ZION_VERSION=$(ZION_VERSION)"

# --- Internal helpers --------------------------------------------------------
# Split IMAGE_NAME:TAG once so every sub-make call is consistent.
_KAS_IMAGE_NAME  := $(firstword $(subst :, ,$(KAS_IMAGE)))
_KAS_IMAGE_TAG   := $(lastword  $(subst :, ,$(KAS_IMAGE)))
_SDK_IMAGE_NAME  := $(firstword $(subst :, ,$(SDK_IMAGE)))
_SDK_IMAGE_TAG   := $(lastword  $(subst :, ,$(SDK_IMAGE)))
_ESDK_IMAGE_NAME := $(firstword $(subst :, ,$(ESDK_IMAGE)))
_ESDK_IMAGE_TAG  := $(lastword  $(subst :, ,$(ESDK_IMAGE)))

# =============================================================================
# Targets
# =============================================================================
.PHONY: all build rebuild-image \
        kas-image image ensure-image \
        sdk-image ensure-sdk-image \
        esdk-image ensure-esdk-image \
        kas-container-script shell test-wiring flash sdk esdk swu \
        deploy-images deploy-sdk deploy-esdk deploy-swu \
        clean clean-build clean-docker clean-all \
        check-board lint test test-scripts test-boot test-device-hq test-update validate release cve cve-scan \
        completion help

all: build

# -----------------------------------------------------------------------------
# kas-container helper script
# -----------------------------------------------------------------------------

## Download the kas-container script (once, cached in project root)
kas-container-script:
	@if [ ! -f $(KAS_CONTAINER) ]; then \
	    echo "Downloading kas-container $(KAS_VERSION) ..."; \
	    curl -fsSL $(KAS_CONTAINER_URL) -o $(KAS_CONTAINER); \
	    chmod +x $(KAS_CONTAINER); \
	    echo "  Saved: $(KAS_CONTAINER)"; \
	fi

# -----------------------------------------------------------------------------
# Docker image targets
# -----------------------------------------------------------------------------

## Build (or rebuild) the KAS Yocto build container (docker/yocto/)
kas-image: ## Build/rebuild KAS build container  (docker/yocto/)
	$(MAKE) -C docker/yocto \
	    IMAGE_NAME=$(_KAS_IMAGE_NAME) \
	    IMAGE_TAG=$(_KAS_IMAGE_TAG) \
	    KAS_VERSION=$(KAS_VERSION)

## Build the KAS image only when it is absent (used internally by build/shell/sdk/esdk)
ensure-image: ## Build KAS image only when absent
	@docker image inspect $(KAS_IMAGE) >/dev/null 2>&1 \
	    || { echo "KAS image $(KAS_IMAGE) not found — building ..."; \
	         $(MAKE) kas-image; }

## Build the Yocto SD card image for BOARD — alias for build
## Usage: make image kv260
image: build ## Build Yocto SD card image for BOARD  (alias for build)

## Full chain: Yocto SDK build → stage installer → docker build → deploy
##   Step 1  ensure the KAS build container is present
##   Step 2  run bitbake populate_sdk inside the container
##   Step 3  locate and stage the SDK installer into docker/sdk/sdk.sh
##   Step 4  build the SDK Docker image
##   Step 5  deploy SDK artifacts to deploy/sdk/
sdk-image: ensure-image kas-container-script ## Full chain: SDK build → stage → docker build → deploy
	@echo ""
	@echo "======================================================================"
	@echo " sdk-image: building Yocto SDK + Docker image for $(SDK_IMAGE)"
	@echo "======================================================================"
	@mkdir -p $(BUILD_DIR) $(DL_DIR) $(SSTATE_DIR)
	@echo ""
	@echo "[1/4] Building Yocto SDK (bitbake populate_sdk) ..."
	$(KAS_RUN) shell $(KAS_UPDATE) $(KAS_CONFIG)$(KAS_OVERLAY) -c "bitbake -c populate_sdk $(IMAGE_TARGET)"
	@echo ""
	@echo "[2/4] Staging SDK installer into docker/sdk/ ..."
	@_SDK_SH="$$(find $(BUILD_DIR)/tmp/deploy/sdk -maxdepth 1 \
	    -name '*-$(firstword $(IMAGE_TARGET))$(SDK_GLOB)' 2>/dev/null | sort -V | tail -1)"; \
	 test -n "$$_SDK_SH" || { echo "ERROR: SDK installer (.sh) not found in $(BUILD_DIR)/tmp/deploy/sdk"; exit 1; }; \
	 echo "  Source : $$_SDK_SH"; \
	 echo "  Dest   : docker/sdk/sdk.sh"; \
	 cp "$$_SDK_SH" docker/sdk/sdk.sh && chmod +x docker/sdk/sdk.sh
	@echo ""
	@echo "[3/4] Building SDK Docker image $(SDK_IMAGE) ..."
	$(MAKE) -C docker/sdk \
	    IMAGE_NAME=$(_SDK_IMAGE_NAME) \
	    IMAGE_TAG=$(_SDK_IMAGE_TAG) \
	    SDK_INSTALL_DIR=$(SDK_INSTALL_DIR)
	@echo ""
	@echo "[4/4] Deploying SDK artifacts to deploy/sdk/ ..."
	@$(MAKE) --no-print-directory deploy-sdk
	@echo ""
	@echo "======================================================================"
	@echo " sdk-image: complete → $(SDK_IMAGE)"
	@echo "======================================================================"
	@echo ""

## Full chain: Yocto eSDK build → stage installer → docker build → deploy
##   Step 1  ensure the KAS build container is present
##   Step 2  run bitbake populate_sdk_ext inside the container
##   Step 3  locate and stage the eSDK installer into docker/esdk/esdk.sh
##   Step 4  build the eSDK Docker image
##   Step 5  deploy eSDK artifacts to deploy/esdk/
esdk-image: ensure-image kas-container-script ## Full chain: eSDK build → stage → docker build → deploy
	@echo ""
	@echo "======================================================================"
	@echo " esdk-image: building Yocto eSDK + Docker image for $(ESDK_IMAGE)"
	@echo "======================================================================"
	@mkdir -p $(BUILD_DIR) $(DL_DIR) $(SSTATE_DIR)
	@echo ""
	@echo "[1/4] Building Yocto eSDK (bitbake populate_sdk_ext) ..."
	$(KAS_RUN) shell $(KAS_UPDATE) $(KAS_CONFIG)$(KAS_OVERLAY) -c "bitbake -c populate_sdk_ext $(IMAGE_TARGET)"
	@echo ""
	@echo "[2/4] Staging eSDK installer into docker/esdk/ ..."
	@_ESDK_SH="$$(find $(BUILD_DIR)/tmp/deploy/sdk -maxdepth 1 \
	    -name '*-$(firstword $(IMAGE_TARGET))$(ESDK_GLOB)' 2>/dev/null | sort -V | tail -1)"; \
	 test -n "$$_ESDK_SH" || { echo "ERROR: eSDK installer (*-ext-*.sh) not found in $(BUILD_DIR)/tmp/deploy/sdk"; exit 1; }; \
	 echo "  Source : $$_ESDK_SH"; \
	 echo "  Dest   : docker/esdk/esdk.sh"; \
	 cp "$$_ESDK_SH" docker/esdk/esdk.sh && chmod +x docker/esdk/esdk.sh
	@echo ""
	@echo "[3/4] Building eSDK Docker image $(ESDK_IMAGE) ..."
	$(MAKE) -C docker/esdk \
	    IMAGE_NAME=$(_ESDK_IMAGE_NAME) \
	    IMAGE_TAG=$(_ESDK_IMAGE_TAG) \
	    ESDK_INSTALL_DIR=$(ESDK_INSTALL_DIR)
	@echo ""
	@echo "[4/4] Deploying eSDK artifacts to deploy/esdk/ ..."
	@$(MAKE) --no-print-directory deploy-esdk
	@echo ""
	@echo "======================================================================"
	@echo " esdk-image: complete → $(ESDK_IMAGE)"
	@echo "======================================================================"
	@echo ""

## Build the SDK Docker image only when it is absent
ensure-sdk-image: ## Run sdk-image chain only when image is absent
	@docker image inspect $(SDK_IMAGE) >/dev/null 2>&1 \
	    || { echo "SDK image $(SDK_IMAGE) not found — running full sdk-image chain ..."; \
	         $(MAKE) sdk-image; }

## Build the eSDK Docker image only when it is absent
ensure-esdk-image: ## Run esdk-image chain only when image is absent
	@docker image inspect $(ESDK_IMAGE) >/dev/null 2>&1 \
	    || { echo "eSDK image $(ESDK_IMAGE) not found — running full esdk-image chain ..."; \
	         $(MAKE) esdk-image; }

# -----------------------------------------------------------------------------
# Yocto build targets
# -----------------------------------------------------------------------------

## Build the Yocto image for the selected BOARD (default target)
build: ensure-image kas-container-script ## Build Yocto SD card image for BOARD
	@mkdir -p $(BUILD_DIR) $(DL_DIR) $(SSTATE_DIR)
	$(KAS_RUN) build $(KAS_UPDATE) $(KAS_CONFIG)$(KAS_OVERLAY) $(foreach t,$(IMAGE_TARGET),--target $(t))
	@$(MAKE) --no-print-directory deploy-images

## Clean sstate for the image recipe then rebuild (use after adding packages)
rebuild-image: ensure-image kas-container-script ## cleansstate image recipe, then rebuild
	$(KAS_RUN) shell $(KAS_UPDATE) $(KAS_CONFIG)$(KAS_OVERLAY) -c "bitbake -c cleansstate $(IMAGE_TARGET)"
	$(KAS_RUN) build $(KAS_UPDATE) $(KAS_CONFIG)$(KAS_OVERLAY) $(foreach t,$(IMAGE_TARGET),--target $(t))
	@$(MAKE) --no-print-directory deploy-images

## Interactive shell inside the KAS build container
shell: ensure-image kas-container-script ## Interactive kas shell in the build container
	$(KAS_RUN) shell $(KAS_UPDATE) $(KAS_CONFIG)$(KAS_OVERLAY)

test-wiring: ensure-image kas-container-script ## Bitbake-build just WebConfig + Instrumentation (skips the full image)
	$(KAS_RUN) shell $(KAS_UPDATE) $(KAS_CONFIG)$(KAS_OVERLAY) -c "bitbake webconfigd instrumentation"

## Build the cross-toolchain SDK installer and deploy it (no Docker image)
## Use 'make sdk-image' to also build the SDK Docker image.
sdk: ensure-image kas-container-script ## Build cross-toolchain SDK → deploy/sdk/
	@mkdir -p $(BUILD_DIR) $(DL_DIR) $(SSTATE_DIR)
	$(KAS_RUN) shell $(KAS_UPDATE) $(KAS_CONFIG)$(KAS_OVERLAY) -c "bitbake -c populate_sdk $(IMAGE_TARGET)"
	@$(MAKE) --no-print-directory deploy-sdk

## Build the extensible SDK installer and deploy it (no Docker image)
## Use 'make esdk-image' to also build the eSDK Docker image.
esdk: ensure-image kas-container-script ## Build extensible SDK     → deploy/esdk/
	@mkdir -p $(BUILD_DIR) $(DL_DIR) $(SSTATE_DIR)
	$(KAS_RUN) shell $(KAS_UPDATE) $(KAS_CONFIG)$(KAS_OVERLAY) -c "bitbake -c populate_sdk_ext $(IMAGE_TARGET)"
	@$(MAKE) --no-print-directory deploy-esdk

## Build a .swu OTA update package from the latest rootfs.ext4 image
## Usage: make swu   or   make swu ZION_VERSION=1.2.3
swu: build ## Build .swu OTA package  [ZION_VERSION=x.y.z]
	@bash "$(CURDIR)/scripts/pack-swu.sh" \
	    "$(IMAGES_DIR)/$(SWU_IMAGE)-$(MACHINE).rootfs.ext4" \
	    "$(IMAGES_DIR)/Image" "$(IMAGES_DIR)/system.dtb" \
	    "$(ZION_LAYER_DIR)" "$(ZION_VERSION)" "$(BUILD_DIR)/swu" \
	    "$(BUILD_DIR)/$(BOARD)-$(ZION_VERSION).swu"
	@$(MAKE) --no-print-directory deploy-swu

## Build, sign and test a release. Usage: make release kv260 ZION_VERSION=1.2.3
## Refuses uncommitted or unpushed inputs, a missing signing key, and a release
## whose image does not pass the boot test. META_ZION_REV=<commit> releases
## another meta-zion commit than the tip of master.
RELEASE_DIR      = $(DEPLOY_DIR)/release/$(BOARD)-$(ZION_VERSION)
RELEASE_IMAGE   := zion-image-production
RELEASE_TESTS   ?= --reboot 2 --slot-switch --power-cut 2
SWU_KEY         ?= $(CURDIR)/$(ZION_LAYER_DIR)/swupdate/keys/swupdate-private.pem
META_ZION_REV   ?=
export SWU_KEY
release: ## Build, sign and test a release  ZION_VERSION=x.y.z [META_ZION_REV=...]
	@printf '%s' "$(ZION_VERSION)" | grep -qxE '[0-9]{1,3}\.[0-9]+\.[0-9]+' && [ "$(ZION_VERSION)" != 0.0.0 ] \
	    || { echo "ERROR: a release needs ZION_VERSION=x.y.z"; exit 1; }
	@test -f "$(SWU_KEY)" || { echo "ERROR: no signing key at $(SWU_KEY) (set SWU_KEY=)"; exit 1; }
	@test ! -e "$(RELEASE_DIR)" || { echo "ERROR: $(RELEASE_DIR) exists: a version is released once"; exit 1; }
	@mkdir -p "$(BUILD_DIR)"
	python3 scripts/release-check.py $(if $(META_ZION_REV),--meta-rev "$(META_ZION_REV)") > "$(BUILD_DIR)/release-inputs.txt"
	ZION_RELEASE=1 $(MAKE) --no-print-directory swu KAS_OVERLAY=:kas/release.yaml KAS_UPDATE=--update \
	    IMAGE_TARGET=$(RELEASE_IMAGE) SWU_IMAGE=$(RELEASE_IMAGE)
	@grep -qx "meta-zion=$$(git -C $(ZION_LAYER_DIR) rev-parse HEAD)" "$(BUILD_DIR)/release-inputs.txt" \
	    || { echo "ERROR: the build did not use the pinned meta-zion commit"; exit 1; }
	@$(MAKE) --no-print-directory validate
	$(MAKE) --no-print-directory test-boot IMAGE=$(RELEASE_IMAGE) TEST_BOOT_ARGS="$(RELEASE_TESTS)"
	@mkdir -p "$(DEPLOY_DIR)/release"; set -e; \
	 tmp=$$(mktemp -d "$(DEPLOY_DIR)/release/.new-XXXXXX"); \
	 cp -r "$(DEPLOY_DIR)/images/$(BOARD)/$(RELEASE_IMAGE)/." "$$tmp/"; \
	 cp "$(DEPLOY_DIR)/swu/$(BOARD)/$(BOARD)-$(ZION_VERSION).swu" "$(DEPLOY_DIR)/swu/$(BOARD)/install-ota.sh" "$$tmp/"; \
	 cp "$(BUILD_DIR)/release-inputs.txt" "$$tmp/"; \
	 cp test-boot/$(BOARD)/report.json test-boot/$(BOARD)/report.xml "$$tmp/"; \
	 cp -L "$(IMAGES_DIR)/$(RELEASE_IMAGE)-$(MACHINE).rootfs.spdx.tar.zst" "$$tmp/"; \
	 (cd "$$tmp" && sha256sum * > SHA256SUMS); \
	 chmod 755 "$$tmp"; mv -T "$$tmp" "$(RELEASE_DIR)"; echo "Release: $(RELEASE_DIR)"

## Every recipe is looked up in the NVD; the first run downloads that database.
## Has its own build directory, so image builds keep their state.
CVE_BUILD_DIR ?= $(CURDIR)/build-cve
cve: ensure-image kas-container-script ## Known vulnerabilities of the packages in a built image  [CVE_IMAGE=...]
	@test -e "$(IMAGES_DIR)/$(CVE_IMAGE)-$(MACHINE).rootfs.manifest" || { echo "ERROR: build $(CVE_IMAGE) first"; exit 1; }
	@mkdir -p $(CVE_BUILD_DIR) $(DL_DIR) $(SSTATE_DIR)
	$(MAKE) --no-print-directory cve-scan BUILD_DIR=$(CVE_BUILD_DIR) CVE_IMAGE=$(CVE_IMAGE)
	python3 scripts/cve-report.py --summary $(CVE_BUILD_DIR)/tmp/log/cve/cve-summary.json \
	    --manifest "$(IMAGES_DIR)/$(CVE_IMAGE)-$(MACHINE).rootfs.manifest" \
	    --pkgdata $(BUILD_DIR)/tmp/pkgdata/$(MACHINE) --output $(CVE_BUILD_DIR)/cve-$(BOARD).json

CVE_IMAGE ?= zion-image-production
cve-scan:
	$(KAS_RUN) shell $(KAS_UPDATE) $(KAS_CONFIG):kas/cve.yaml -c "bitbake --runall=cve_check $(CVE_IMAGE)"

## Flash to SD card.  Usage: make flash kv260 DEVICE=/dev/sdX
flash: ## Flash SD card  (requires DEVICE=/dev/sdX)
ifndef DEVICE
	$(error DEVICE is not set — example: make flash DEVICE=/dev/sdb)
endif
	@test -b "$(DEVICE)" || \
	    { echo "ERROR: '$(DEVICE)' is not a block device."; exit 1; }
	@test -f "$(WIC)" || { echo "ERROR: $(WIC) not found — run 'make image $(BOARD)'"; exit 1; }
	@echo "Flashing $(WIC) → $(DEVICE)"
	bmaptool copy --bmap "$(WIC:.bz2=.bmap)" "$(WIC)" "$(DEVICE)"

# -----------------------------------------------------------------------------
# Artifact deployment (called automatically; can also be invoked manually)
# -----------------------------------------------------------------------------

## Copy .wic SD card images → deploy/images/BOARD/
deploy-images: ## Copy .wic artifacts → deploy/images/BOARD/ (+ flash-sdcard.sh + manifest)
	@src="$(BUILD_DIR)/tmp/deploy/images/$(MACHINE)"; \
	 out="$(DEPLOY_DIR)/images/$(BOARD)"; \
	 test -d "$$src" || { echo "ERROR: No image artifacts at $$src"; exit 1; }; \
	 echo "Deploying SD card images → $$out (replacing previous copy) ..."; \
	 rm -rf "$$out"; \
	 for img in $(IMAGE_TARGET); do \
	   dir="$$out/$$img"; \
	   mkdir -p "$$dir"; \
	   find "$$src" -maxdepth 1 \( -type f -o -type l \) \
	       \( -name "BOOT-$(MACHINE).bin" -o -name "boot.bin" \) \
	       -exec cp -L {} "$$dir/" \;; \
	   for ext in wic.bz2 wic.bmap; do \
	     cp -L "$$src/$$img-$(MACHINE).rootfs.$$ext" "$$dir/" || exit 1; \
	   done; \
	   bash "$(CURDIR)/scripts/generate-flash-sdcard.sh" "$$dir" "$(BOARD)" "$(DEPLOY_TS)"; \
	   { printf 'board=%s\n' "$(BOARD)"; \
	     printf 'machine=%s\n' "$(MACHINE)"; \
	     printf 'version=%s\n' "$(ZION_VERSION)"; \
	     printf 'timestamp=%s\n' "$(DEPLOY_TS)"; \
	     printf 'image=%s\n' "$$img"; \
	     printf 'git-commit=%s\n' "$$(git -C $(CURDIR) rev-parse HEAD 2>/dev/null || echo unknown)"; \
	     printf 'meta-zion-commit=%s\n' "$$(git -C $(ZION_LAYER_DIR) rev-parse HEAD 2>/dev/null || echo unknown)"; \
	     _kv=$$(find "$$src" -maxdepth 1 -name 'Image--*.bin' | sort | tail -1); \
	     [ -n "$$_kv" ] && printf 'kernel=%s\n' "$$(basename "$$_kv")"; \
	   } > "$$dir/manifest.txt"; \
	   echo "  Flash: cd $$dir && sudo ./flash-sdcard.sh /dev/sdX"; \
	 done

## Copy cross-toolchain SDK installer → deploy/sdk/BOARD/
deploy-sdk: ## Copy SDK installer   → deploy/sdk/BOARD/
	@src="$(BUILD_DIR)/tmp/deploy/sdk"; \
	 out="$(DEPLOY_DIR)/sdk/$(BOARD)"; \
	 test -d "$$src" || { echo "ERROR: No SDK artifacts at $$src"; exit 1; }; \
	 echo "Deploying SDK → $$out (replacing previous copy) ..."; \
	 rm -rf "$$out"; \
	 mkdir -p "$$out"; \
	 find "$$src" -maxdepth 1 \( -type f -o -type l \) \
	     -name '$(SDK_GLOB)' \
	     -exec cp -L {} "$$out/" \;; \
	 ls "$$out"/*.sh >/dev/null 2>&1 || { echo "ERROR: no SDK installer for $(MACHINE) in $$src"; exit 1; }; \
	 echo "  Done: $$out"

## Copy extensible SDK installer → deploy/esdk/BOARD/
deploy-esdk: ## Copy eSDK installer  → deploy/esdk/BOARD/
	@src="$(BUILD_DIR)/tmp/deploy/sdk"; \
	 out="$(DEPLOY_DIR)/esdk/$(BOARD)"; \
	 test -d "$$src" || { echo "ERROR: No eSDK artifacts at $$src"; exit 1; }; \
	 echo "Deploying eSDK → $$out (replacing previous copy) ..."; \
	 rm -rf "$$out"; \
	 mkdir -p "$$out"; \
	 find "$$src" -maxdepth 1 \( -type f -o -type l \) \
	     -name '$(ESDK_GLOB)' \
	     -exec cp -L {} "$$out/" \;; \
	 ls "$$out"/*.sh >/dev/null 2>&1 || { echo "ERROR: no eSDK installer for $(MACHINE) in $$src"; exit 1; }; \
	 echo "  Done: $$out"

## Copy .swu OTA package → deploy/swu/BOARD/
deploy-swu: ## Copy .swu package    → deploy/swu/BOARD/ (+ install-ota.sh)
	@out="$(DEPLOY_DIR)/swu/$(BOARD)"; \
	 echo "Deploying SWU → $$out (replacing previous copy) ..."; \
	 rm -rf "$$out"; \
	 mkdir -p "$$out"; \
	 cp -L "$(BUILD_DIR)/$(BOARD)-$(ZION_VERSION).swu" "$$out/"; \
	 bash "$(CURDIR)/scripts/generate-install-ota.sh" "$$out" "$(BOARD)" "$(ZION_VERSION)"; \
	 echo "  Done: $$out"; \
	 echo "  Install: cd $$out && ./install-ota.sh --serve  (or --device <ip> / --copy <dir>)"

# -----------------------------------------------------------------------------
# Clean targets
# -----------------------------------------------------------------------------

## Remove build/  (alias for clean-build)
clean: clean-build ## Remove build/

## Remove the build output directory
clean-build:
	rm -rf $(BUILD_DIR)

## Remove all three Docker images (kas, sdk, esdk)
clean-docker: ## Remove kas/sdk/esdk Docker images
	docker rmi -f $(KAS_IMAGE) $(SDK_IMAGE) $(ESDK_IMAGE) 2>/dev/null || true

## Remove build/, downloads/, and sstate-cache/
clean-all: clean-build ## Remove build/, downloads/, sstate-cache/
	rm -rf $(DL_DIR) $(SSTATE_DIR)

# -----------------------------------------------------------------------------
# Utilities
# -----------------------------------------------------------------------------

## Validate a board config (or list all):  make check-board kv260
check-board: ## Validate board config / list boards  [BOARD=...]
	@bash "$(CURDIR)/scripts/check-board.sh" $(_BOARD_GIVEN)

## Makefile syntax + YAML sanity + build-container prerequisites
lint: ## Syntax-check Makefile, kas YAML and shell scripts
	@$(MAKE) -n image >/dev/null 2>&1 || { echo "ERROR: Makefile does not parse"; exit 1; }; \
	 echo "  ok    Makefile parses"; \
	 for f in kas/common.yaml kas/boards/*.yaml kas/repos/*.yaml; do \
	     python3 -c "import sys,yaml; yaml.safe_load(open(sys.argv[1]))" "$$f" \
	         && echo "  ok    $$f" || exit 1; \
	 done; \
	 for f in *.sh *.bash scripts/*.sh scripts/boottest/*.sh; do \
	     bash -n "$$f" && echo "  ok    $$f" || exit 1; \
	 done; \
	 for f in scripts/*.py scripts/boottest/*.py tests/*.py; do \
	     python3 -c "import ast,sys; ast.parse(open(sys.argv[1]).read())" "$$f" \
	         && echo "  ok    $$f" || exit 1; \
	 done

## Host prerequisite check (docker, curl, bmaptool, openssl, python3-yaml)
test: ## Check build host prerequisites (docker, curl, openssl, ...)
	@for tool in docker curl openssl python3 gzip cpio; do \
	     command -v $$tool >/dev/null 2>&1 \
	         && echo "  ok    $$tool" \
	         || { echo "  FAIL  $$tool not found"; exit 1; }; \
	 done; \
	 docker info >/dev/null 2>&1 \
	     && echo "  ok    docker daemon reachable" \
	     || { echo "  FAIL  docker daemon not reachable (is DOCKER_HOST set / is the daemon running?)"; exit 1; }; \
	 python3 -c "import yaml" 2>/dev/null \
	     && echo "  ok    python3-yaml" \
	     || echo "  WARN  python3-yaml missing (only needed for make lint)"; \
	 echo "test: all prerequisites OK"

## Tests of the scripts in this repository (no image needed)
test-scripts: ## Test the build and release scripts (no image needed)
	@python3 -m unittest discover -s tests

# IMAGE_DIR: a tmp/deploy/images/<machine>, or a copy of one. QEMU itself comes
# from the build tree it is in, else from BUILD_DIR.
# IMAGE: the image recipe to boot. TEST_BOOT_ARGS: see scripts/test-boot.py -h.
IMAGE          ?= $(FLASH_IMAGE)
IMAGE_DIR      ?= $(IMAGES_DIR)
TEST_BOOT_ARGS ?=

## Boot the built image in QEMU and fail on any fault
## Usage: make test-boot kv260 [TEST_BOOT_ARGS="--reboot 2 --slot-switch --power-cut 3"]
test-boot: ## Boot the built image in QEMU, fail on any fault  [IMAGE_DIR=... TEST_BOOT_ARGS=...]
	@python3 "$(CURDIR)/scripts/test-boot.py" --board "$(BOARD)" --image "$(IMAGE)" \
	    --image-dir "$(IMAGE_DIR)" --build-dir "$(BUILD_DIR)" --kas-image "$(KAS_IMAGE)" $(TEST_BOOT_ARGS)

# HQ_DIR: a Zion-HQ checkout. TEST_HQ_ARGS: see scripts/test-device-hq.py -h.
HQ_DIR       ?= $(CURDIR)/../Zion-HQ
TEST_HQ_ARGS ?=

## Boot the built image in QEMU against a real, throwaway HQ stack
## Usage: make test-device-hq kv260 [HQ_DIR=../Zion-HQ]
test-device-hq: ## Pair the built image (in QEMU) with a real HQ stack and use the link  [HQ_DIR=... TEST_HQ_ARGS=...]
	@python3 "$(CURDIR)/scripts/test-device-hq.py" --board "$(BOARD)" --image "$(IMAGE)" \
	    --image-dir "$(IMAGE_DIR)" --build-dir "$(BUILD_DIR)" --kas-image "$(KAS_IMAGE)" --hq-dir "$(HQ_DIR)" $(TEST_HQ_ARGS)

# OLD_IMAGE_DIR: the image that runs first; IMAGE_DIR: the one it is updated to.
OLD_IMAGE_DIR    ?=
TEST_UPDATE_ARGS ?=

## Update an older image to the built one in QEMU, with the real update agent and swupdate
## Usage: make test-update kv260 OLD_IMAGE_DIR=<dir> [TEST_UPDATE_ARGS="--cases update"]
test-update: ## Install a real .swu on the older image in QEMU, good and bad cases  OLD_IMAGE_DIR=... [TEST_UPDATE_ARGS=...]
	@test -n "$(OLD_IMAGE_DIR)" || { echo "ERROR: set OLD_IMAGE_DIR= to the directory of an older image"; exit 2; }
	@python3 "$(CURDIR)/scripts/test-update.py" --board "$(BOARD)" --image "$(IMAGE)" --old-dir "$(OLD_IMAGE_DIR)" \
	    --new-dir "$(IMAGE_DIR)" --build-dir "$(BUILD_DIR)" --kas-image "$(KAS_IMAGE)" $(TEST_UPDATE_ARGS)

## Static invariants: layer/OTA/signing/security chain lines up
validate: ## Validate image/OTA/signing/security invariants [BOARD=...]
	@bash "$(CURDIR)/scripts/validate.sh" $(BOARD)

## Install bash tab-completion (appends a source line to ~/.bashrc)
completion: ## Install bash tab-completion into ~/.bashrc
	@RCFILE="$$HOME/.bashrc"; \
	 LINE="source \"$(CURDIR)/zion-make-completion.bash\""; \
	 if grep -qF "$$LINE" "$$RCFILE" 2>/dev/null; then \
	     echo "Completion already enabled in $$RCFILE"; \
	 else \
	     printf '\n# Zion Makefile tab-completion\n%s\n' "$$LINE" >> "$$RCFILE"; \
	     echo "Added to $$RCFILE — run: source $$RCFILE"; \
	 fi

# -----------------------------------------------------------------------------
# Help
# -----------------------------------------------------------------------------

# ── Help ──────────────────────────────────────────────────────────────────────
# Targets are self-documenting: text after `## ` on a target line is picked up
# by `make help` automatically, so the listing can never drift from the rules.
.PHONY: help
help: ## Show this help
	@printf '\n  \033[1m%s\033[0m\n' 'Zion-OS'
	@printf '  Usage: make <target> [VAR=value ...]\n'
	@printf '\n'
	@awk 'BEGIN {FS = ":.*?## "} /^[a-zA-Z0-9_.\/-]+:.*?## / { printf "    \033[36m%-24s\033[0m %s\n", $$1, $$2 }' $(MAKEFILE_LIST)
	@printf '\n'

# Host prerequisites. Never uses sudo: Docker must already be installed and
# the current user must be in the docker group. Everything else (buildx,
# emulation, toolchains) is fetched through Docker into $$HOME.
.PHONY: setup docker-install
setup: docker-install ## Prepare host: Docker access, buildx, emulation (no sudo)
	@docker buildx version >/dev/null 2>&1 || { \
		echo "Installing docker buildx plugin into $$HOME/.docker/cli-plugins..."; \
		mkdir -p "$$HOME/.docker/cli-plugins" && \
		c=$$(docker create docker/buildx-bin /buildx) && \
		docker cp "$$c:/buildx" "$$HOME/.docker/cli-plugins/docker-buildx" && \
		docker rm "$$c" >/dev/null; }
	@echo "Host is ready."

docker-install: ## Verify Docker is installed and usable without sudo
	@command -v docker >/dev/null 2>&1 || { echo "ERROR: Docker is not installed. Ask an admin to install it and add $$(id -un) to the docker group."; exit 1; }
	@docker info >/dev/null 2>&1 || { echo "ERROR: cannot reach the Docker daemon as $$(id -un). Add this user to the docker group."; exit 1; }
