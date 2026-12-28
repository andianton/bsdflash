# BSDFlash

A small Qt GUI for writing `.iso` / `.img` files to USB drives and SD cards on FreeBSD.
Inspired by balenaEtcher. Not affiliated with Balena.

> **Warning:** flashing erases all data on the selected disk. Double-check the target. Use at your own risk.

## Features

- Lists only `da*` and `mmcsd*` disks
- Hides disks holding the system, swap or imported ZFS pools
- Unmounts partitions and wipes old partition tables before writing
- Progress bar and optional SHA-256 verification

## Requirements

FreeBSD, Python 3.12 and PyQt6:

```sh
sudo pkg install py312-qt6-pyqt
```

## Usage

```sh
chmod +x bsdflash.py
sudo -E ./bsdflash.py
```

## Limitations

- External USB hard drives also appear as `da*`.
- Windows ISOs usually won't boot when written directly with `dd`.
- Compressed images must be extracted first.

![BSDFlash screenshot](preview.png)
