# SPDX-License-Identifier: MIT
# Copyright 2023 (c) MediaTek, Inc.
# Author: Pablo Sun <pablo.sun@mediatek.com>
#
# ftd2xx is Windows-only wrapper over FTDI's DLL
# https://pypi.org/project/ftd2xx/
#
# You need to install d2xx drivers on Windows:
# https://ftdichip.com/drivers/d2xx-drivers/
#
# Using this DLL wrapper allows us to remove dependencies
# to libusb and libgpiod, which requires additional
# installation on Windows.
#
# Reference: https://iosoft.blog/2018/12/02/ftdi-python-part-1/
#
# As an alternative, you could also use the utility FT_PROG
# to program the FTDI eeprom:
# https://www.ftdichip.com/old2020/Support/Utilities.htm#FT_PROG

import ctypes
import logging
import time
import winreg
from enum import IntEnum

# It is possible that FTDI driver DLL is not installed.
# In this case we should simply disable board control
# functions, instead of crash and exit.
try:
    import ftd2xx as ftd
except Exception as e:
    ftd = None

class FT232R_CBUS_OPTIONS(IntEnum):
    '''
    FT232R CBUS EEPROM OPTIONS - Ignored for FT245R
    '''
    FT_232R_CBUS_TXDEN = 0x00
    FT_232R_CBUS_PWRON = 0x01
    FT_232R_CBUS_RXLED = 0x02
    FT_232R_CBUS_TXLED = 0x03
    FT_232R_CBUS_TXRXLED = 0x04
    FT_232R_CBUS_SLEEP = 0x05
    FT_232R_CBUS_CLK48 = 0x06
    FT_232R_CBUS_CLK24 = 0x07
    FT_232R_CBUS_CLK12 = 0x08
    FT_232R_CBUS_CLK6 = 0x09
    FT_232R_CBUS_IOMODE = 0x0A
    FT_232R_CBUS_BITBANG_WR = 0x0B
    FT_232R_CBUS_BITBANG_RD = 0x0C

def get_model(t):
    if ftd:
        return ftd.defines.Device(t).name
    else:
        return ""

# FT_EEPROM_HEADER and FT_EEPROM_232R from ftd2xx.h.
#
# We use FT_EEPROM_Read/FT_EEPROM_Program instead of the legacy
# FT_EE_Read/FT_EE_Program (ftd2xx eeRead()/eeProgram()). With the 64-bit
# D2XX 3.2.16, FT_EE_Program writes an empty Manufacturer and a garbage
# Description into FT232R EEPROMs even when given valid strings, and
# FT_EE_Read crashes with an access violation on some factory-fresh chips.
class _EepromHeader(ctypes.Structure):
    _fields_ = [
        ("deviceType", ctypes.c_ulong),
        ("VendorId", ctypes.c_ushort),
        ("ProductId", ctypes.c_ushort),
        ("SerNumEnable", ctypes.c_ubyte),
        ("MaxPower", ctypes.c_ushort),
        ("SelfPowered", ctypes.c_ubyte),
        ("RemoteWakeup", ctypes.c_ubyte),
        ("PullDownEnable", ctypes.c_ubyte),
    ]

class _Eeprom232R(ctypes.Structure):
    _fields_ = [
        ("common", _EepromHeader),
        ("IsHighCurrent", ctypes.c_ubyte),
        ("UseExtOsc", ctypes.c_ubyte),
        ("InvertTXD", ctypes.c_ubyte),
        ("InvertRXD", ctypes.c_ubyte),
        ("InvertRTS", ctypes.c_ubyte),
        ("InvertCTS", ctypes.c_ubyte),
        ("InvertDTR", ctypes.c_ubyte),
        ("InvertDSR", ctypes.c_ubyte),
        ("InvertDCD", ctypes.c_ubyte),
        ("InvertRI", ctypes.c_ubyte),
        ("Cbus0", ctypes.c_ubyte),
        ("Cbus1", ctypes.c_ubyte),
        ("Cbus2", ctypes.c_ubyte),
        ("Cbus3", ctypes.c_ubyte),
        ("Cbus4", ctypes.c_ubyte),
        ("DriverType", ctypes.c_ubyte),
    ]

_FT_DEVICE_232R = 5
_STRING_SIZE = 64
# FT232R factory defaults, used to replace strings that an earlier
# genio-board version corrupted
_DEFAULT_STRINGS = {
    'Manufacturer': 'FTDI',
    'Description': 'FT232R USB UART',
}

def _load_d2xx():
    # Same DLL names and order as the ftd2xx package; returns the
    # module already loaded by ftd2xx.
    for name in ("ftd2xx64.dll", "ftd2xx.dll"):
        try:
            return ctypes.WinDLL(name)
        except OSError:
            continue
    raise RuntimeError("FTDI D2xx library not found")

def _is_valid_string(s):
    return len(s) > 0 and all(0x20 <= b <= 0x7e for b in s)

_FT_FLAGS_OPENED = 0x1
_CM_GETIDLIST_FILTER_ENUMERATOR = 0x1
_CM_GETIDLIST_FILTER_PRESENT = 0x100

def _present_ftdi_ports():
    '''
    Map the instance names, i.e. serial and interface letter, of present
    FTDIBUS devices to their COM port names, or None if unknown.

    Unlike FT_GetComPortNumber, this does not open the device. It also finds
    devices opened by other processes, whose serial D2XX does not report.
    '''
    cfgmgr = ctypes.WinDLL('cfgmgr32')
    flags = _CM_GETIDLIST_FILTER_ENUMERATOR | _CM_GETIDLIST_FILTER_PRESENT
    size = ctypes.c_ulong()
    if cfgmgr.CM_Get_Device_ID_List_SizeW(ctypes.byref(size), "FTDIBUS", flags) != 0:
        return {}
    buf = ctypes.create_unicode_buffer(size.value)
    if cfgmgr.CM_Get_Device_ID_ListW("FTDIBUS", buf, size, flags) != 0:
        return {}

    ports = {}
    # Device IDs are like "FTDIBUS\VID_0403+PID_6001+<serial>A\0000"
    for device_id in filter(None, buf[:size.value].split('\0')):
        name = device_id.split('\\')[1].split('+', 2)[-1]
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                                rf"SYSTEM\CurrentControlSet\Enum\{device_id}\Device Parameters") as params:
                ports[name] = winreg.QueryValueEx(params, "PortName")[0]
        except OSError:
            ports[name] = None
    return ports

def _call_d2xx(func, *args):
    status = func(*args)
    if status != 0:
        try:
            name = ftd.defines.Status(status).name
        except ValueError:
            name = str(status)
        raise RuntimeError(f"{func.__name__} failed: {name}")

class FtdiControl:
    def __init__(self, serial = None):
        self.logger = logging.getLogger('aiot')
        if ftd:
            self.logger.debug(f"FTDI D2xx library version: {ftd.getLibraryVersion()}")
        self.serial = serial

    def find_device(self, serial = None):
        if not ftd:
            raise RuntimeError("FTDI D2xx library not found")

        if serial:
            d = ftd.openEx(serial.encode('utf-8'))
        else:
            devices = ftd.listDevices()
            if not devices:
                raise RuntimeError("Cannot find any FTDI device")
            elif len(devices) > 1:
                raise RuntimeError("More than one FTDI device connected. Assign device by serial with option '-s SERIAL'.")
            d = ftd.open(0)

        com = d.getComPortNumber()
        info = d.getDeviceInfo()
        self.logger.info(f"Found FTDI device {get_model(d.type)} in COM{com}: {info}")
        if d.type != ftd.defines.Device.FT_232R:
            raise RuntimeError("Only FT232R is supported for now")
        return d

    def print_device_list(self):
        '''
        Print a table of serial, COM port and description of all found FTDI devices to STDOUT
        '''
        devices = self.list_devices()
        if not devices:
            self.logger.info("No FTDI device found")
            return

        def printable(s):
            return ''.join(c if c.isprintable() else '?' for c in s)

        rows = [('SERIAL', 'PORT', 'DESCRIPTION')]
        rows += [(printable(s) or '-', p or '-', printable(d)) for s, p, d in devices]
        widths = [max(len(r[i]) for r in rows) for i in range(2)]
        for serial, port, description in rows:
            print(f"{serial:<{widths[0]}}  {port:<{widths[1]}}  {description}".rstrip())

    def list_devices(self):
        '''
        Return a list of (serial, COM port, description) of all found FTDI devices.
        The COM port is None if it is unknown.
        '''
        if not ftd:
            return []

        ports = _present_ftdi_ports()
        devices = []
        in_use = 0
        for i in range(ftd.createDeviceInfoList()):
            d = ftd.getDeviceInfoDetail(i, update = False)
            serial = d['serial'].decode('utf-8', errors = 'replace')
            if not serial and d['flags'] & _FT_FLAGS_OPENED:
                # Opened by another process, D2XX does not report its serial
                in_use += 1
                continue
            # FTDIBUS appends the interface letter to the serial
            name = serial + 'A' if serial + 'A' in ports else serial
            devices.append((serial, ports.pop(name, None),
                            d['description'].decode('utf-8', errors = 'replace')))

        # Leftover devices are the ones in use. Skip the instance names that
        # Windows generates for devices without a serial, e.g. "5&30244b90&0&4".
        for name, port in ports.items():
            if in_use and '&' not in name:
                devices.append((name[:-1] if name.endswith('A') else name, port, '(in use)'))
                in_use -= 1
        return devices

    def config_cbus_iomode(self, eeprom, bus_pin):
        setattr(eeprom, f'Cbus{bus_pin}', FT232R_CBUS_OPTIONS.FT_232R_CBUS_IOMODE)

    def _eeprom_read(self, lib, device):
        eeprom = _Eeprom232R()
        eeprom.common.deviceType = _FT_DEVICE_232R
        bufs = {k: ctypes.create_string_buffer(_STRING_SIZE)
                for k in ('Manufacturer', 'ManufacturerId', 'Description', 'SerialNumber')}
        _call_d2xx(lib.FT_EEPROM_Read, device.handle, ctypes.byref(eeprom),
                   ctypes.sizeof(eeprom), *bufs.values())
        return eeprom, {k: b.value for k, b in bufs.items()}

    def _eeprom_program(self, lib, device, eeprom, strings):
        bufs = [ctypes.create_string_buffer(strings[k], _STRING_SIZE)
                for k in ('Manufacturer', 'ManufacturerId', 'Description', 'SerialNumber')]
        _call_d2xx(lib.FT_EEPROM_Program, device.handle, ctypes.byref(eeprom),
                   ctypes.sizeof(eeprom), *bufs)

    def program(self, product_name, reset_gpio, download_gpio, power_gpio, new_serial = None,
                dry_run = False):
        device = self.find_device(self.serial)
        try:
            self._program(device, reset_gpio, download_gpio, power_gpio, new_serial, dry_run)
        except Exception:
            device.close()
            raise

    def _program(self, device, reset_gpio, download_gpio, power_gpio, new_serial, dry_run):
        lib = _load_d2xx()

        eeprom, strings = self._eeprom_read(lib, device)
        self.logger.info(f"Current EEPROM strings: {strings}")

        # Never write back strings that are not plain ASCII, such as
        # the garbage left by earlier genio-board versions.
        for k, default in _DEFAULT_STRINGS.items():
            if not _is_valid_string(strings[k]):
                self.logger.warning(f"Invalid {k} {strings[k]!r} in EEPROM, replacing with {default!r}")
                strings[k] = default.encode('ascii')

        if new_serial:
            strings['SerialNumber'] = new_serial.encode('ascii')
        if not _is_valid_string(strings['SerialNumber']):
            raise RuntimeError(f"Invalid serial number {strings['SerialNumber']!r}, use '--ftdi-serial' to set a new one")
        # D2XX derives ManufacturerId from the serial number prefix
        strings['ManufacturerId'] = strings['SerialNumber'][:2]

        # HighDrive IO is required to drive Genio 350 EVK reset pin
        eeprom.IsHighCurrent = 1

        for pin in (reset_gpio, download_gpio, power_gpio):
            self.config_cbus_iomode(eeprom, pin)

        self.logger.info(f"New EEPROM strings: {strings}")
        if dry_run:
            device.close()
            self.logger.info("Dry run, EEPROM not programmed")
            return

        self._eeprom_program(lib, device, eeprom, strings)

        readback, readback_strings = self._eeprom_read(lib, device)
        mismatches = [k for k in ('Manufacturer', 'Description', 'SerialNumber')
                      if readback_strings[k] != strings[k]]
        mismatches += [n for n, _ in _EepromHeader._fields_
                       if getattr(readback.common, n) != getattr(eeprom.common, n)]
        mismatches += [n for n, _ in _Eeprom232R._fields_[1:]
                       if getattr(readback, n) != getattr(eeprom, n)]
        if mismatches:
            raise RuntimeError(f"EEPROM verification failed on {mismatches}, read back {readback_strings}")

        # reset & cycle port is required for
        # FTD driver to update the new serial number
        device.resetDevice()
        device.cyclePort()
        device.close()
        self.logger.info("FTDI device programmed successfully, resetting device")
        time.sleep(3)


if __name__ == "__main__":
    logging.basicConfig(level=logging.DEBUG)
    c = FtdiControl()
    c.find_device().close()
    c.print_device_list()
    # c.program("", 1, 2, 0)