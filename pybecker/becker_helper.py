"""Helper for Becker centronic USB Stick."""
import logging
import re
import time
import threading
import queue
from typing import Any, Callable, Tuple
import os
import sys
import serial
import serial.tools.list_ports

STX = b'\x02'
ETX = b'\x03'

CODE_PREFIX = "0000000002010B"  # 0-23 (24 chars)
CODE_SUFFIX = "000000"
CODE_21 = "021"
CODE_REMOTE = "01"  # centronic remote control used "02" while contralControl seem to use "01"

DEFAULT_DEVICE_NAME = '/dev/serial/by-id/usb-BECKER-ANTRIEBE_GmbH_CDC_RS232_v125_Centronic-if00'

MESSAGE = re.compile(
      STX
    + CODE_PREFIX.encode()
    + rb'[0-9A-F]{4,4}'
    + CODE_SUFFIX.encode()
    + rb'(?P<unit_id>[0-9A-F]{5,5})'
    + rb'[0-9A-F]{6,6}'
    + rb'(?P<channel>[0-9A-F]{1,1})'
    + rb'00'
    + rb'(?P<command>[0-9A-F]{1,1})'
    + rb'(?P<argument>[0-9A-F]{1,1})'
    + rb'[0-9A-F]{2,2}'
    + ETX, re.I
)

COMMANDS = {b'0': 'RELEASE', b'1': 'HALT', b'2': 'UP', b'4': 'DOWN', b'8': 'TRAIN'}
COMMUNICATION_TIMEOUT = 0.3
MAX_READ_BUFFER_SIZE = 4096

_LOGGER = logging.getLogger(__name__)


def hex2(n):
    """Return word"""
    return '%02X' % (n & 0xFF)


def hex4(n):
    """Return dword"""
    return '%04X' % (n & 0xFFFF)


def checksum(code):
    """Calculate checksum"""
    code_length = len(code)
    if code_length != 40:
        _LOGGER.error("The code must be 40 characters long (without <STX>, <ETX> and checksum)")
        return
    code_sum = 0
    i = 0
    while i < code_length:
        hex_code = code[i] + code[i + 1]
        code_sum += int(hex_code, 16)
        i += 2
    return '%s%s' % (code.upper(), hex2(0x03 - code_sum))


def generate_code(channel, unit, cmd_code, with_checksum=True, remote_type=None):
    """Generate code"""
    unit_id = unit[0]  # contains the unit code in hex (5 chars)
    unit_inc = unit[1]  # contains the next increment (required to convert into hex4)
    if remote_type is None:
        remote_type = CODE_REMOTE

    if channel == 0:
        # channel 0 may be used for wall mounted sender (primary used as master sender)
        code = CODE_PREFIX + hex4(unit_inc) + CODE_SUFFIX + unit_id + CODE_21 + "00" + hex2(channel) + '00' + hex2(
            cmd_code)
    else:
        code = CODE_PREFIX + hex4(unit_inc) + CODE_SUFFIX + unit_id + CODE_21 + remote_type + hex2(channel) + '00' \
               + hex2(cmd_code)
    return checksum(code) if with_checksum else code

def finalize_code(code):
    """Add frame"""
    return b"".join([STX, code.encode(), ETX])


class BeckerConnectionError(Exception):
    """Error class for Becker centronic USB Stick."""
    pass


class BeckerConnection():
    """
    Connection class for Becker centronic USB Stick.
    """
    # Minimum seconds between full teardown/rebuild attempts of the
    # underlying pyserial object once it gets stuck failing to open.
    RECONNECT_REBUILD_INTERVAL = 10
    RECONNECT_INITIAL_DELAY = 1.0
    RECONNECT_MAX_DELAY = 10.0

    def __init__(self, device: str) -> None:
        """Initialize connection."""
        self._device, self._is_serial = self._validate_device(device)
        self._connection = self._build_serial()
        self._last_rebuild_attempt = -self.RECONNECT_REBUILD_INTERVAL
        self._next_open_attempt = 0.0
        self._reconnect_delay = self.RECONNECT_INITIAL_DELAY
        self._was_disconnected = False
        self._open(force=True)

    def _build_serial(self):
        """Create a fresh pyserial Serial object for the configured device."""
        try:
            return serial.serial_for_url(
                self.device,
                baudrate=115200,
                timeout=0,
                do_not_open=True
            )
        except serial.SerialException as err:
            raise BeckerConnectionError(
                "Error when trying to establish connection using {}.".format(self.device)
            ) from err

    @property
    def is_serial(self) -> bool:
        """Return if device is serial port."""
        return self._is_serial

    @property
    def device(self) -> str:
        """Return device name."""
        return self._device

    def _close_quietly(self) -> None:
        """Close the underlying pyserial object without propagating errors."""
        try:
            self._connection.close()
        except Exception:  # pylint: disable=broad-except
            pass

    def _schedule_retry(self) -> None:
        """Schedule the next reconnect attempt with exponential backoff."""
        self._next_open_attempt = time.monotonic() + self._reconnect_delay
        self._reconnect_delay = min(self._reconnect_delay * 2, self.RECONNECT_MAX_DELAY)

    def write(self, packet: bytes) -> None:
        """Write data."""
        if not self._open(force=True):
            raise BeckerConnectionError(
                f"Connection to {self.device} is not open."
            )
        try:
            self._connection.write(packet)
        except Exception:  # pylint: disable=broad-except
            # Re-connect on error (covers SerialException and raw OSError on unplug)
            _LOGGER.debug("Write failed. Try to close and re-open connection to %s", self.device)
            self._was_disconnected = True
            self._close_quietly()
            self._maybe_rebuild()
            if not self._open(force=True):
                raise BeckerConnectionError(
                    f"Connection to {self.device} failed during write."
                )
            self._connection.write(packet)

    def read(self) -> bytes:
        """Read data."""
        if not self._open():
            return bytes()
        try:
            return self._connection.read(1024)
        except Exception as err:  # pylint: disable=broad-except
            # Re-connect on error (covers SerialException and raw OSError on unplug)
            if not self._was_disconnected:
                _LOGGER.warning(
                    "Read from %s failed (%s). Closing connection and retrying.",
                    self.device, err
                )
            else:
                _LOGGER.debug(
                    "Read from %s failed (%s). Closing connection and retrying.",
                    self.device, err
                )
            self._was_disconnected = True
            self._close_quietly()
            self._maybe_rebuild()
            self._schedule_retry()
            return bytes()

    def _open(self, force: bool = False) -> bool:
        if self._connection.is_open:
            return True
        if not force and time.monotonic() < self._next_open_attempt:
            return False
        _LOGGER.debug("Try to open connection to %s.", self.device)
        try:
            self._connection.open()
        except serial.SerialException as err:
            if self.is_serial:
                if not self._was_disconnected:
                    _LOGGER.warning(
                        "Establish connection to %s failed, will retry: %s", self.device, err
                    )
                else:
                    _LOGGER.debug(
                        "Retry opening connection to %s failed: %s", self.device, err
                    )
                self._was_disconnected = True
                self._maybe_rebuild()
            else:
                if not self._was_disconnected:
                    _LOGGER.error("Establish connection to %s failed: %s", self.device, err)
                else:
                    _LOGGER.debug("Retry opening connection to %s failed: %s", self.device, err)
                self._was_disconnected = True
            self._schedule_retry()
            return False
        except Exception as err:     # pylint: disable=broad-except
            if not self._was_disconnected:
                _LOGGER.warning(
                    "Establish connection to %s failed, will retry: %s", self.device, err
                )
            else:
                _LOGGER.debug(
                    "Retry opening connection to %s failed: %s", self.device, err
                )
            self._was_disconnected = True
            self._maybe_rebuild()
            self._schedule_retry()
            return False
        if self._was_disconnected:
            _LOGGER.info("Re-established connection to %s.", self.device)
        self._was_disconnected = False
        self._reconnect_delay = self.RECONNECT_INITIAL_DELAY
        self._next_open_attempt = 0.0
        return True

    def _maybe_rebuild(self) -> None:
        """Periodically tear down and recreate the underlying pyserial object.

        A stale pyserial Serial instance can end up wedged after the
        OS-level device path disappears and reappears (e.g. the USB stick
        was power-cycled). Simply retrying .open() on the same object can
        fail to recover even once the device is back, because the object
        may be holding onto stale internal file-descriptor state. Rebuilding
        it from scratch periodically works around this without requiring a
        full Home Assistant restart.
        """
        now = time.monotonic()
        if now - self._last_rebuild_attempt < self.RECONNECT_REBUILD_INTERVAL:
            return
        self._last_rebuild_attempt = now
        self._close_quietly()
        try:
            new_connection = self._build_serial()
        except BeckerConnectionError as err:
            _LOGGER.debug("Rebuild of serial connection to %s failed: %s", self.device, err)
            return
        self._connection = new_connection
        _LOGGER.info("Rebuilt serial connection object for %s after repeated failures.", self.device)

    def close(self) -> None:
        """Close connection"""
        if self._connection.is_open:
            self._connection.close()

    @staticmethod
    def _validate_device(device: str) -> Tuple[str, bool]:
        """Validate device name."""
        is_serial = False
        is_socket = True
        if device is None:
            device = DEFAULT_DEVICE_NAME
        if "/dev/" in device:
            if not os.path.exists(device):
                raise BeckerConnectionError("{} is not existing".format(device))
            is_serial = True
            is_socket = False
        elif sys.platform.startswith('win') and 'COM' in device.upper():
            if not device.upper() in [i.device for i in serial.tools.list_ports.comports()]:
                raise BeckerConnectionError("{} is not existing".format(device))
            is_serial = True
            is_socket = False
        elif "/" in device:
            is_socket = False
        if is_socket:
            if ':' in device:
                host, port = device.split(':', 1)
            else:
                host = device
                port = '5000'
            device = f'socket://{host}:{port}'
        return device, is_serial


class BeckerCommunicator(threading.Thread):
    """
    Communicator class for Becker centronic USB Stick.
    Handles sending and receiving RF commands with configurable queue and retry logic.
    """
    def __init__(
        self,
        device: str,
        callback: Callable[[re.Match], Any] = None,
        deamon: bool = True,
        queue_size: int = 100,
        retry_max: int = 3,
        retry_delay: float = 1.0
    ) -> None:
        '''Initialize communicator with configurable queue and retry parameters.'''
        super().__init__(daemon=deamon)
        
        # Store configuration
        self._queue_size = queue_size
        self._retry_max = retry_max
        self._retry_delay = retry_delay
        
        # Setup threading stop event and queue
        self._stop_flag = threading.Event()
        self._write_queue = queue.Queue(maxsize=queue_size)
        
        # Setup callback
        self._callback = callback
        
        # Setup interface
        self._connection = BeckerConnection(device=device)
        self._read_buffer = bytes()
        
        # timeout will be used within thread only
        self._timeout = time.time()
        
        _LOGGER.info(
            "BeckerCommunicator initialized: queue_size=%d, retry_max=%d, retry_delay=%.1fs",
            queue_size, retry_max, retry_delay
        )

    def run(self) -> None:
        '''Run BeckerCommunicator thread.'''
        _LOGGER.debug('BeckerCommunicator thread started.')
        callback_valid = False if self._callback is None else True    # pylint: disable=simplifiable-if-expression
        packet = None
        while True:
            # Read bytes from serial port
            if callback_valid:
                try:
                    data = self._connection.read()
                except Exception as err:   # pylint: disable=broad-except
                    _LOGGER.warning(
                        "BeckerCommunicator read failed (%s). Will keep retrying without killing the thread.", err
                    )
                    data = bytes()
                if len(data) > 0:
                    self._timeout = time.time() + COMMUNICATION_TIMEOUT
                self._read_buffer += data
                try:
                    self._parse()
                except Exception as err:   # pylint: disable=broad-except
                    _LOGGER.exception(
                        "BeckerCommunicator callback/parse failed (%s). Keeping thread alive.", err
                    )
            # Get packet from write queue if timeout expired
            if self._timeout < time.time():
                try:
                    packet = self._write_queue.get(block=False)
                except queue.Empty:
                    pass
                else:
                    try:
                        self._connection.write(packet)
                    except Exception as err:   # pylint: disable=broad-except
                        _LOGGER.warning(
                            "BeckerCommunicator failed to send packet (%s). Connection will be retried.", err
                        )
                    else:
                        self._timeout = time.time() + COMMUNICATION_TIMEOUT
                        self._log(packet, "Sent packet: ")

            # Sleep for thread switch and wait time between packets
            time.sleep(0.1)
            # Ensure all packets in queue are send before thread is stopped
            if self._stop_flag.is_set() and self._write_queue.empty():
                break
        _LOGGER.debug('BeckerCommunicator thread stopped.')

    def stop(self) -> None:
        '''Stop BeckerCommunicator thread.'''
        self._stop_flag.set()

    def _parse(self) -> None:
        """Parse received packets and run callback."""
        end = 0
        for data in MESSAGE.finditer(self._read_buffer):
            end = data.end()
            self._log(data.group(0), "Received packet: ")
            try:
                self._callback(data)
            except Exception as err:   # pylint: disable=broad-except
                _LOGGER.exception(
                    "BeckerCommunicator callback failed (%s). Keeping thread alive.", err
                )
        self._read_buffer = self._read_buffer[end:]
        if len(self._read_buffer) > MAX_READ_BUFFER_SIZE:
            last_stx = self._read_buffer.rfind(STX)
            if last_stx > 0:
                self._read_buffer = self._read_buffer[last_stx:]
            else:
                self._read_buffer = self._read_buffer[-1024:]

    def _log(self, packet: bytes, text: str = "") -> None:
        """Log packets."""
        if _LOGGER.getEffectiveLevel() <= logging.DEBUG:
            match = MESSAGE.search(packet)
            if match is not None:
                if match.group('command') in COMMANDS:
                    command = COMMANDS[match.group('command')]
                else:
                    command = match.group('command').decode()
                _LOGGER.debug(
                    "%sunit_id: %s, channel: %s, command: %s, argument: %s, packet: %s",
                    text,
                    match.group('unit_id').decode(),
                    match.group('channel').decode(),
                    command,
                    match.group('argument').decode(),
                    match.group(0),
                )

    def send(self, packet) -> None:
        """Send packet with retry logic and queue monitoring."""
        if not self.is_alive():
            raise BeckerConnectionError(
                "Error BeckerCommunicator thread not alive."
            )
        
        # Monitor queue status
        queue_size = self._write_queue.qsize()
        queue_percent = queue_size / self._queue_size * 100
        
        # Log with appropriate level based on queue fullness
        if queue_percent >= 80:
            _LOGGER.warning(
                "RF command queue is %.0f%% full (%d/%d commands waiting). "
                "Commands are being sent faster than they can be transmitted "
                "(%.1fs per command). Consider adding delays between commands.",
                queue_percent, queue_size, self._queue_size, COMMUNICATION_TIMEOUT
            )
        elif queue_percent >= 50:
            _LOGGER.info(
                "RF command queue is %.0f%% full (%d/%d commands waiting)",
                queue_percent, queue_size, self._queue_size
            )
        else:
            _LOGGER.debug(
                "Queueing RF command (queue: %d/%d, %.0f%% full)",
                queue_size, self._queue_size, queue_percent
            )
        
        # Retry logic
        for attempt in range(self._retry_max):
            try:
                self._write_queue.put(packet, timeout=5)
                
                # Log successful queue insertion
                if attempt > 0:
                    _LOGGER.info(
                        "RF command successfully queued after %d retry attempt(s)",
                        attempt
                    )
                else:
                    _LOGGER.debug("RF command successfully queued")
                
                return  # Success!
                
            except queue.Full as err:
                if attempt < self._retry_max - 1:
                    # Not the last attempt - retry
                    current_queue_size = self._write_queue.qsize()
                    _LOGGER.warning(
                        "Queue full, retrying in %.1fs... (attempt %d/%d, queue: %d/%d)",
                        self._retry_delay, attempt + 1, self._retry_max,
                        current_queue_size, self._queue_size
                    )
                    time.sleep(self._retry_delay)
                else:
                    # Last attempt failed - give up
                    _LOGGER.error(
                        "CRITICAL: RF command queue is FULL after %d retry attempts "
                        "(%d commands waiting). Commands are being sent faster than "
                        "they can be transmitted (%.1fs per command). "
                        "Stopping BeckerCommunicator thread. "
                        "To fix this issue: "
                        "1. Add delays between commands in your automations, or "
                        "2. Increase 'queue_size' in configuration.yaml, or "
                        "3. Use broadcast channel (15) for 'all covers' commands.",
                        self._retry_max, self._queue_size, COMMUNICATION_TIMEOUT
                    )
                    self.stop()
                    raise BeckerConnectionError(
                        f"Error sending packet after {self._retry_max} retries. "
                        f"Queue full ({self._queue_size} commands waiting). "
                        "BeckerCommunicator thread not responding."
                    ) from err

    def close(self) -> None:
        """Stop thread and close device"""
        self.stop()
        self.join(timeout=5)
        self._connection.close()
