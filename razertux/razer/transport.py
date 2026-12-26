"""Transport for Razer reports over Linux hidraw feature reports."""
import fcntl
import os
import time
from typing import Protocol

import pyudev

from .report import (
    REPORT_LEN,
    STATUS_BUSY,
    STATUS_OK,
    RazerResponse,
    parse_report,
)

RAZER_VID = "1532"
_IOC_WRITE, _IOC_READ = 1, 2
BUSY_RETRIES = 10


class RazerError(Exception):
    def __init__(self, message: str = "", response: RazerResponse | None = None):
        super().__init__(message)
        self.response = response  # the parsed non-OK response, if one was received


def _ioc(direction: int, nr: int, size: int) -> int:
    return (direction << 30) | (size << 16) | (ord("H") << 8) | nr


def HIDIOCSFEATURE(length: int) -> int:
    return _ioc(_IOC_WRITE | _IOC_READ, 0x06, length)


def HIDIOCGFEATURE(length: int) -> int:
    return _ioc(_IOC_WRITE | _IOC_READ, 0x07, length)


class Transport(Protocol):
    def query(self, report: bytes) -> RazerResponse: ...


class _FcntlIo:
    """Thin ioctl layer (replaced by a fake in tests)."""

    def set_feature(self, fd: int, buf: bytes) -> None:
        fcntl.ioctl(fd, HIDIOCSFEATURE(len(buf)), bytearray(buf))

    def get_feature(self, fd: int, length: int) -> bytes:
        buf = bytearray(length)  # buf[0] = report id 0
        fcntl.ioctl(fd, HIDIOCGFEATURE(length), buf)
        return bytes(buf)


class HidrawTransport:
    def __init__(self, path: str):
        self.path = path
        self._io = _FcntlIo()
        self._fd = os.open(path, os.O_RDWR)

    def close(self) -> None:
        if self._fd >= 0:
            os.close(self._fd)
            self._fd = -1

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def query(self, report: bytes) -> RazerResponse:
        self._io.set_feature(self._fd, b"\x00" + report)
        resp = None
        for _ in range(BUSY_RETRIES + 1):
            time.sleep(0.001)
            raw = self._io.get_feature(self._fd, REPORT_LEN + 1)
            resp = parse_report(raw[1:])
            if resp.status != STATUS_BUSY:
                break
        if resp.status != STATUS_OK:
            raise RazerError(
                f"command {resp.cmd_class:#04x}/{resp.cmd_id:#04x} "
                f"failed with status {resp.status:#04x}",
                response=resp,
            )
        return resp


def hidraw_pid(path: str) -> int | None:
    """USB product id of the device behind a hidraw node (None if unknown)."""
    real = os.path.realpath(path)
    if not os.path.basename(real).startswith("hidraw"):
        return None
    try:
        dev = pyudev.Devices.from_device_file(pyudev.Context(), real)
        usb_dev = dev.find_parent("usb", "usb_device")
        if usb_dev is None:
            return None
        return int(usb_dev.attributes.asstring("idProduct"), 16)
    except (pyudev.DeviceNotFoundError, OSError, KeyError, ValueError):
        return None


def _find_hidraw(interface: str, pid_filter) -> str | None:
    pids = {f"{p:04x}" for p in pid_filter}
    for dev in pyudev.Context().list_devices(subsystem="hidraw"):
        usb_if = dev.find_parent("usb", "usb_interface")
        usb_dev = dev.find_parent("usb", "usb_device")
        if usb_if is None or usb_dev is None:
            continue
        if (
            usb_dev.attributes.asstring("idVendor").lower() == RAZER_VID
            and usb_dev.attributes.asstring("idProduct").lower() in pids
            and usb_if.attributes.asstring("bInterfaceNumber") == interface
        ):
            return dev.device_node
    return None


# PIDs whose feature reports are answered on another interface than 0: the Naga V3 Pro
# dongle (00E8) answers only on interface 3; interfaces 0-2 echo the request with status
# 0x00 (probed 2026-11-12). Naga X, Basilisk V3 and Basilisk V3 35K: OpenRazer sends their
# reports to interface 3 as well (razer_get_report in razermouse_driver.c, #16).
CONTROL_INTERFACE = {0x00E8: "03", 0x0096: "03", 0x0099: "03", 0x00CB: "03"}


def find_control_hidraw(pid_filter=(0x00A7, 0x00A8, 0x00E7, 0x00E8)) -> str | None:
    """Return the hidraw node that answers Razer feature reports (interface 0, or the
    PID's entry in CONTROL_INTERFACE), or None."""
    special = [p for p in pid_filter if p in CONTROL_INTERFACE]
    for pid in special:
        node = _find_hidraw(CONTROL_INTERFACE[pid], (pid,))
        if node is not None:
            return node
    rest = tuple(p for p in pid_filter if p not in CONTROL_INTERFACE)
    return _find_hidraw("00", rest) if rest else None


def find_mouse_hidraw(pid_filter) -> str | None:
    """Return the hidraw node of interface 0 (mouse input reports), or None."""
    return _find_hidraw("00", pid_filter)


NAGA_V3_PRO_PIDS = (0x00E7, 0x00E8)


def naga_v3_pro_connected() -> bool:
    """The Naga V3 Pro shares the naga_v2_pro database entry; its body differs (DPI
    buttons top left, ring finger button, scroll wheel LED)."""
    try:
        return find_control_hidraw(NAGA_V3_PRO_PIDS) is not None
    except Exception:
        return False


def find_vendor_hidraw(pid_filter=(0x00A7, 0x00A8, 0x00E7, 0x00E8)) -> str | None:
    """Return the hidraw node of interface 1 (vendor input reports: top
    buttons in driver mode), or None."""
    return _find_hidraw("01", pid_filter)
