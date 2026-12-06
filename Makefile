.PHONY: setup configure kernel verify usb-test usb-ubuntu rootfs usb-backup usb-debian usb-debian-ssh emmc-rehearsal

JOBS ?= 3

setup:
	./scripts/dev setup

configure:
	./scripts/dev run ./scripts/kernel configure

kernel:
	./scripts/dev run ./scripts/kernel build "$(JOBS)"

verify:
	./scripts/dev run ./scripts/kernel verify

usb-test:
	./scripts/dev run ./scripts/usb-test

usb-ubuntu:
	./scripts/dev --ubuntu setup
	./scripts/dev --ubuntu run ./scripts/kernel usb-build "$(JOBS)"

rootfs:
	./scripts/dev --lab setup
	./scripts/dev --lab run ./scripts/rootfs

usb-backup:
	./scripts/dev --lab setup
	./scripts/emmc-backup key
	./scripts/dev --lab run ./scripts/usb-test backup

usb-debian:
	./scripts/dev run ./scripts/usb-debian

usb-debian-ssh:
	bash ./scripts/pelican-ssh key
	./scripts/dev run ./scripts/usb-debian ssh

emmc-rehearsal:
	./scripts/emmc-rehearsal "$(BACKUP)"
