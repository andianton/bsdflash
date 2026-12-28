#!/usr/bin/env python3.12
"""BSDFlash: a simple image flasher for FreeBSD (PyQt6 / PySide6). Must run as root."""

# Copyright (c) 2026, Andi-Mihai Anton
# SPDX-License-Identifier: BSD-2-Clause

import hashlib
import os
import re
import subprocess
import sys

try:
    from PyQt6.QtCore import QThread, pyqtSignal as Signal
    from PyQt6.QtWidgets import (QApplication, QCheckBox, QComboBox, QFileDialog,
                                 QHBoxLayout, QLabel, QLineEdit, QMessageBox,
                                 QProgressBar, QPushButton, QVBoxLayout, QWidget)
except ImportError:
    from PySide6.QtCore import QThread, Signal
    from PySide6.QtWidgets import (QApplication, QCheckBox, QComboBox, QFileDialog,
                                   QHBoxLayout, QLabel, QLineEdit, QMessageBox,
                                   QProgressBar, QPushButton, QVBoxLayout, QWidget)

MIB = 1024 * 1024
# Removable disks only: USB (da) and SD/MMC cards (mmcsd)
ALLOWED = re.compile(r"^(da|mmcsd)\d+$")
DISK_RE = re.compile(r"^(?:/dev/)?((?:ada|da|nda|nvd|mmcsd|vtbd)\d+)")
SYSTEM_MOUNTS = {"/", "/usr", "/var", "/boot", "/boot/efi", "/usr/local", "/home"}


def run(*cmd):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=30).stdout
    except (OSError, subprocess.TimeoutExpired):
        return ""


def label_map():
    """Map gpt/x, gptid/x, ufs/x, mirror/x etc. to the real partitions."""
    result = {}
    for cmd in (("glabel", "status", "-s"), ("gmirror", "status", "-s")):
        for line in run(*cmd).splitlines():
            parts = line.split()
            if len(parts) >= 3:
                result.setdefault(parts[0], set()).add(parts[-1].split()[0])
    return result


def disks_of(device, labels):
    name = device.removeprefix("/dev/").removesuffix(".eli")
    found = set()
    for real in labels.get(name, {name}):
        match = DISK_RE.match(real)
        if match:
            found.add(match.group(1))
    return found


def mounts():
    return [line.split()[:2] for line in run("mount", "-p").splitlines() if line.split()]


def protected_disks():
    """Disks holding the system, swap or imported ZFS pools."""
    labels = label_map()
    devices = [dev for dev, point in mounts() if point in SYSTEM_MOUNTS]
    devices += [l.split()[0] for l in run("swapinfo").splitlines() if l.startswith("/dev/")]
    devices += re.findall(r"/dev/\S+", run("zpool", "status", "-P"))
    return set().union(*(disks_of(d, labels) for d in devices))


def list_disks():
    disks, current = [], None
    for line in run("geom", "disk", "list").splitlines():
        line = line.strip()
        if line.startswith("Geom name:"):
            current = {"name": line.split(":", 1)[1].strip(), "size": 0,
                       "descr": "?", "ident": ""}
            disks.append(current)
        elif current and line.startswith("Mediasize:"):
            current["size"] = int(line.split()[1])
        elif current and line.startswith(("descr:", "ident:")):
            key, value = line.split(":", 1)
            current[key] = value.strip()
    blocked = protected_disks()
    return [d for d in disks
            if ALLOWED.match(d["name"]) and d["size"] > 0 and d["name"] not in blocked]


class Flasher(QThread):
    status = Signal(str)
    progress = Signal(int)
    done = Signal(bool, str)

    def __init__(self, image, disk, verify):
        super().__init__()
        self.image, self.disk, self.verify = image, disk, verify
        self.dev = "/dev/" + disk["name"]
        self.proc = None
        self.cancelled = False

    def cancel(self):
        self.cancelled = True
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()

    def check_cancel(self):
        if self.cancelled:
            raise RuntimeError("Cancelled by user. The drive is incomplete.")

    def dd(self, *args, total=0):
        self.check_cancel()
        self.proc = subprocess.Popen(["dd", *args, "status=progress"],
                                     stderr=subprocess.PIPE, env={**os.environ, "LC_ALL": "C"})
        tail = ""
        while chunk := self.proc.stderr.read1(4096):
            tail = (tail + chunk.decode(errors="replace"))[-2000:]
            found = re.findall(r"(\d+) bytes", tail)
            if found and total:
                self.progress.emit(min(100, int(found[-1]) * 100 // total))
        code = self.proc.wait()
        self.check_cancel()
        if code != 0:
            raise RuntimeError(f"dd failed:\n{tail.strip()}")

    def unmount(self):
        labels = label_map()
        for dev, point in reversed(mounts()):
            if self.disk["name"] in disks_of(dev, labels):
                result = subprocess.run(["umount", point], capture_output=True, text=True)
                if result.returncode != 0:
                    raise RuntimeError(f"Cannot unmount {point}: {result.stderr}")

    def verify_write(self, size):
        self.status.emit("Verifying written data...")
        expected, actual = hashlib.sha256(), hashlib.sha256()
        fd = os.open(self.dev, os.O_RDONLY)
        try:
            with open(self.image, "rb") as img:
                read = 0
                while block := img.read(MIB):
                    self.check_cancel()
                    # device reads must use whole blocks (a multiple of the sector size)
                    data = os.read(fd, MIB)
                    expected.update(block)
                    actual.update(data[:len(block)])
                    read += len(block)
                    self.progress.emit(read * 100 // size)
        finally:
            os.close(fd)
        if expected.digest() != actual.digest():
            raise RuntimeError("Verification failed: the data on the drive differs from the image.")

    def run(self):
        try:
            size = os.path.getsize(self.image)
            self.unmount()

            self.status.emit("Wiping partition table...")
            self.progress.emit(0)
            run("gpart", "destroy", "-F", self.disk["name"])  # may fail on a blank disk
            wipe = min(100, self.disk["size"] // MIB)
            self.dd("if=/dev/zero", f"of={self.dev}", "bs=1m", f"count={wipe}",
                    total=wipe * MIB)
            # backup GPT at the end of the disk
            end = self.disk["size"] // MIB - 1
            self.dd("if=/dev/zero", f"of={self.dev}", "bs=1m", f"oseek={end}", "count=1")

            self.status.emit("Writing image...")
            self.progress.emit(0)
            self.dd(f"if={self.image}", f"of={self.dev}", "bs=1m", "conv=sync", total=size)
            os.sync()

            if self.verify:
                self.progress.emit(0)
                self.verify_write(size)

            self.progress.emit(100)
            self.done.emit(True, "Done! You can remove the drive.")
        except Exception as error:
            self.done.emit(False, str(error))


class Window(QWidget):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("BSDFlash")
        self.setMinimumWidth(540)
        self.setAcceptDrops(True)
        self.worker = None

        self.path = QLineEdit(readOnly=True, placeholderText="Select or drop an .iso / .img here")
        self.path.setAcceptDrops(False)
        self.browse = QPushButton("Select file...")
        self.combo = QComboBox()
        self.refresh = QPushButton("Refresh")
        self.verify = QCheckBox("Verify after writing")
        self.verify.setChecked(True)
        self.status = QLabel("Ready.")
        self.status.setWordWrap(True)
        self.bar = QProgressBar()
        self.button = QPushButton("Flash!")
        self.button.setMinimumHeight(44)

        layout = QVBoxLayout(self)
        for title, widget, side in (("1. Image", self.path, self.browse),
                                    ("2. Target disk", self.combo, self.refresh)):
            layout.addWidget(QLabel(f"<b>{title}</b>"))
            row = QHBoxLayout()
            row.addWidget(widget, 1)
            row.addWidget(side)
            layout.addLayout(row)
        for widget in (self.verify, self.button, self.bar, self.status):
            layout.addWidget(widget)

        self.browse.clicked.connect(self.choose)
        self.refresh.clicked.connect(self.reload)
        self.button.clicked.connect(self.start_or_cancel)
        self.reload()

    def choose(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "Select image", "", "Disk images (*.iso *.img);;All files (*)")
        if path:
            self.path.setText(path)

    def dragEnterEvent(self, event):
        if event.mimeData().hasUrls() and self.browse.isEnabled():
            event.acceptProposedAction()

    def dropEvent(self, event):
        path = event.mimeData().urls()[0].toLocalFile()
        if path.lower().endswith((".iso", ".img")):
            self.path.setText(path)

    def reload(self):
        self.combo.clear()
        for d in list_disks():
            self.combo.addItem(
                f"/dev/{d['name']}  -  {d['descr']}  ({d['size'] / 1e9:.1f} GB)", d)
        if not self.combo.count():
            self.combo.addItem("No removable disk found", None)

    def set_busy(self, busy):
        for widget in (self.browse, self.combo, self.refresh, self.verify):
            widget.setEnabled(not busy)
        self.button.setText("Cancel" if busy else "Flash!")

    def start_or_cancel(self):
        if self.worker and self.worker.isRunning():
            self.worker.cancel()
            return
        image, disk = self.path.text(), self.combo.currentData()
        if not os.path.isfile(image) or not disk:
            QMessageBox.warning(self, "Missing selection", "Select an image and a disk.")
            return
        size = os.path.getsize(image)
        if size == 0 or (size + MIB - 1) // MIB * MIB > disk["size"]:
            QMessageBox.warning(self, "Invalid image", "The image is empty or too large.")
            return
        # the disk may have changed between refresh and click
        if disk not in list_disks():
            QMessageBox.warning(self, "Disk changed", "The disk list has changed. Select again.")
            self.reload()
            return
        buttons = QMessageBox.StandardButton
        answer = QMessageBox.question(
            self, "Confirm",
            f"ALL data on /dev/{disk['name']} ({disk['descr']}, "
            f"{disk['size'] / 1e9:.1f} GB) will be erased.\n\nContinue?",
            buttons.Yes | buttons.No, buttons.No)
        if answer != buttons.Yes:
            return
        self.worker = Flasher(image, disk, self.verify.isChecked())
        self.worker.status.connect(self.status.setText)
        self.worker.progress.connect(self.bar.setValue)
        self.worker.done.connect(self.finished_flash)
        self.set_busy(True)
        self.worker.start()

    def finished_flash(self, ok, message):
        self.worker.wait()
        self.set_busy(False)
        self.status.setText(message)
        box = QMessageBox.information if ok else QMessageBox.critical
        box(self, "Success" if ok else "Error", message)
        self.reload()

    def closeEvent(self, event):
        if self.worker and self.worker.isRunning():
            event.ignore()
            self.status.setText("Writing in progress. Press Cancel first.")


if __name__ == "__main__":
    app = QApplication(sys.argv)
    if not sys.platform.startswith("freebsd") or os.geteuid() != 0:
        QMessageBox.critical(None, "BSDFlash",
                             "Run this program on FreeBSD as root (sudo or doas).")
        sys.exit(1)
    window = Window()
    window.show()
    sys.exit(app.exec())
