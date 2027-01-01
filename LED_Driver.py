import asyncio
import datetime
import logging
import sys
import tkinter as tk
from tkinter.colorchooser import askcolor

import yaml
from bleak import BleakClient, BleakError, BleakScanner
from docopt import extras

logger = logging.getLogger(__name__)


def timestamp():
    return datetime.datetime.now().strftime("%H:%M:%S")


def color_command(rgb_hex: str) -> bytes:
    return bytes.fromhex(f"7e070503{rgb_hex}10ef")


def power_command(turnOn: bool) -> bytes:
    return bytes.fromhex("7e0404f00001ff00ef" if turnOn else "7e0404000000ff00ef")


def brightness_command(brightness: str = "100") -> bytes:
    return bytes.fromhex(f"7e0001{min(int(brightness), 100):02x}00000000ef")


def schedule_off_command(minutes: str = "60", disable=False) -> bytes:
    offtime = datetime.datetime.now() + datetime.timedelta(minutes=int(minutes))
    return bytes.fromhex(
        f"7e0082{offtime.hour:02x}{offtime.minute:02x}0001{255 if not disable else 127:02x}ef"
    )


def sync_time_command() -> bytes:
    offtime = datetime.datetime.now()
    return bytes.fromhex(
        f"7e0083{offtime.hour:02x}{offtime.minute:02x}{offtime.second:02x}{offtime.isoweekday():02x}00ef"
    )


def is_admin() -> bool:
    if sys.platform != "win32":
        return False
    try:
        import ctypes

        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


async def restart_bluetooth_service() -> bool:
    """Restarts the windows bluetooth service, nukes any zombie BLE links windows is still holding."""
    if sys.platform != "win32":
        logger.warning("Bluetooth service restart only works on windows, skipping.")
        return False
    if not is_admin():
        logger.warning(
            "Want to restart the bluetooth service but not running as admin. "
            "Run elevated or restart it yourself."
        )
        return False

    logger.warning("Restarting bluetooth service (bthserv).")
    proc = await asyncio.create_subprocess_exec(
        "powershell.exe",
        "-NoProfile",
        "-NonInteractive",
        "-Command",
        "Restart-Service -Name bthserv -Force -ErrorAction Stop",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    _, stderr = await proc.communicate()
    if proc.returncode != 0:
        logger.error(
            "Bluetooth service restart failed: %s", stderr.decode(errors="replace")
        )
        return False
    # give the stack a moment to wake up again
    await asyncio.sleep(5)
    logger.info("Bluetooth service restarted.")
    return True


def pick_color_hex() -> str | None:
    root = tk.Tk()
    root.withdraw()
    try:
        # Force the modal dialog to the foreground so it is not hidden behind the terminal.
        root.attributes("-topmost", True)
        root.update_idletasks()
        root.lift()
        _, color_hex = askcolor(parent=root, title="Choose LED color")
        return color_hex
    finally:
        root.destroy()


class LEDDriver:
    config: dict
    signal_received = asyncio.Event()
    client: BleakClient | None = None
    allow_ble_restart: bool = False  # flipped on via --allow-ble-restart

    def __init__(self, config_file="config.yml"):
        self.setup(config_file)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()

    def setup(self, config_file):
        self.config = yaml.safe_load(open(config_file, "r").read())

    async def send_command(self, command: bytes, retry: bool = True) -> None:
        # connect lazily, so nobody hogs the strip while idling
        if self.client is None or not self.client.is_connected:
            await self.led_connect_loop()
        try:
            logger.debug(f"Sending command: {command}")
            await self.client.write_gatt_char(
                self.config["gatt_char_uuid"], command, response=False
            )
        except BleakError as e:
            if not retry:
                raise
            logger.warning("Command failed. Reestablishing connection: %s", e)
            await self.disconnect()
            await self.send_command(command, retry=False)

    async def discover_device(self):
        return await BleakScanner.find_device_by_address(
            self.config["led_mac"], timeout=self.config["connection_timeout_sec"]
        )

    async def led_connect_loop(self):
        max_retries = int(self.config["connection_retries"])
        # 0 = never restart bluetooth, same as not passing --allow-ble-restart
        restart_every = (
            int(self.config.get("bt_restart_after_failures", 3))
            if self.allow_ble_restart
            else 0
        )
        logger.info(f"Connecting to BLE LED strip.")
        for retry in range(max_retries):
            try:
                await self.__led_connect()
                return
            except Exception as e:
                logger.error(
                    "Could not connect to BLE LED. Is there an existing or old connection? "
                    "Try restarting bluetooth. retry=%d/%d error=%s",
                    retry + 1,
                    max_retries,
                    e,
                )
                await self.disconnect()
                if restart_every > 0 and (retry + 1) % restart_every == 0:
                    await restart_bluetooth_service()
        raise ConnectionError(f"Gave up connecting to {self.config['led_mac']}.")

    async def await_connection(self):
        total_retries = 3
        for retry in range(total_retries):
            try:
                await self.client.connect(timeout=self.config["connection_timeout_sec"])
                break
            except Exception as e:
                logger.warning(
                    "BLE Device Service unavailable. retry=%d/%d error=%s",
                    retry + 1,
                    total_retries,
                    e,
                )

    async def __led_connect(self) -> None:
        # kill the old client first, a dangling one keeps the link open and the strip stops advertising
        await self.disconnect()
        device = await self.discover_device()
        if device is None:
            raise BleakError("Discovery of BLE device failed")
        logger.info(f"Device discovered.")
        self.client = BleakClient(device)
        await self.await_connection()

        if self.client.is_connected:
            logger.info(f"Connected!")
        else:
            err_msg = f"BLE Connection to {self.config["led_mac"]} failed after several retries."
            logger.error(err_msg)
            raise ConnectionError(err_msg)

    async def choose_color_change(self):
        try:
            color = pick_color_hex()
        except tk.TclError as e:
            logger.error("Color picker could not be opened: %s", e)
            return

        color = "ff0000" if color is None else str(color).replace("#", "").strip()
        await self.send_command(color_command(rgb_hex=color))

    async def disconnect(self) -> None:
        client, self.client = self.client, None
        if client is None:
            return
        try:
            await client.disconnect()
        except Exception as e:
            logger.debug("Disconnect failed, whatever: %s", e)

    async def close(self) -> None:
        await self.disconnect()

    async def cleanup(self) -> None:
        # only kill the lights when we got ctrl+c'd, normal exits leave them alone
        connected = self.client is not None and self.client.is_connected
        if self.signal_received.is_set() and connected:
            logger.info("Cleaning up.")
            try:
                await self.send_command(power_command(turnOn=False), retry=False)
            except Exception as e:
                logger.warning("Couldn't turn the strip off, whatever: %s", e)
        await self.disconnect()

    async def schedule_poweroff(self, minutes):
        await self.send_command(sync_time_command())
        await asyncio.sleep(3)
        await self.send_command(schedule_off_command(minutes=minutes))
