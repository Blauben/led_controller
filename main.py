import argparse
import os.path
import random
from datetime import date, datetime as dt

import logging.handlers
import re
import signal
import threading
from functools import partial
from collections.abc import Callable, Awaitable
from typing import Any
from dataclasses import dataclass

from LED_Driver import *
from const import config_template
from util import get_sunset

run_main_loop = True

handlers = [
    logging.StreamHandler(),
    logging.handlers.TimedRotatingFileHandler(
        "LED_Controller.log", when="midnight", backupCount=2
    ),
]
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s:%(lineno)d - %(levelname)s - %(message)s",
    handlers=handlers,
)

logger = logging.getLogger("LED_Controller_main")

CommandHandler = Callable[[], Awaitable[Any]]


@dataclass(frozen=True)
class CommandEntry:
    doc: str
    command: CommandHandler


async def quit_main_loop():
    global run_main_loop
    run_main_loop = False


async def print_message(message: str) -> None:
    print(message)


def build_help_page(command_map: dict[str, CommandEntry]) -> str:
    lines = ["LED Controller Commands:", ""]
    for key, entry in command_map.items():
        command_name = "<enter>" if key == "" else key
        lines.append(f"  {command_name:<10} {entry.doc}")
    return "\n".join(lines)


def async_command_map(driver: LEDDriver, *args: Any) -> dict[str, CommandEntry]:
    random_color = CommandEntry(
        "Send a random color",
        partial(driver.send_command, color_command(rgb_hex=random.randbytes(3).hex())),
    )
    command_map: dict[str, CommandEntry] = {
        "off": CommandEntry(
            "Turn the LED off",
            partial(driver.send_command, power_command(turnOn=False)),
        ),
        "on": CommandEntry(
            "Turn the LED on", partial(driver.send_command, power_command(turnOn=True))
        ),
        "c": CommandEntry("Open the color picker dialog", driver.choose_color_change),
        "s": CommandEntry(
            "Schedule power-off in <minutes>", partial(driver.schedule_poweroff, *args)
        ),
        "b": CommandEntry(
            "Set brightness to <0-100>",
            partial(driver.send_command, brightness_command(*args)),
        ),
        "q": CommandEntry("Quit the controller", quit_main_loop),
        "": random_color,
        "r": random_color,
    }
    command_map["help"] = CommandEntry(
        "Show this help page", partial(print_message, build_help_page(command_map))
    )
    return command_map


async def parse_instr(driver: LEDDriver, instr: str) -> CommandHandler:
    """Parses the instruction and returns the corresponding command function. If the instruction is not recognized, returns a function that prints an error message. The returned function is not executed in this function, but intended to be awaited in the caller function."""
    command = instr.strip().split(" ")
    command_map = async_command_map(driver, *command[1:])
    for key, entry in command_map.items():
        if command[0].startswith(key):
            logger.debug(f"Received command: {key}")
            return entry.command
    logger.warning(f"Received unrecognized command: {instr}")
    return partial(
        print_message, f"Unknown command: {instr}\n\n{build_help_page(command_map)}"
    )


def generate_config():
    if os.path.exists("config.yml"):
        return

    with open("config.yml", "w") as f:
        f.write(config_template)
    logger.info("Sample config generated. Please specify values.")
    exit(0)


def sighandler(driver: LEDDriver, loop: asyncio.AbstractEventLoop, signum, frame):
    if driver.signal_received.is_set():
        # second ctrl+c, user's done waiting for cleanup
        logger.warning("Signal received again. Killing it.")
        os._exit(130)
    logger.info("Signal %d received. Stopping...", signum)
    # threadsafe so the loop actually wakes up instead of napping in select
    loop.call_soon_threadsafe(driver.signal_received.set)


def register_sighandlers(driver: LEDDriver):
    handler = partial(sighandler, driver, asyncio.get_running_loop())
    signal.signal(signal.SIGINT, handler)
    signal.signal(signal.SIGTERM, handler)


async def read_line(prompt: str) -> str:
    """input() but without freezing the event loop. Daemon thread so a pending input() doesn't keep us alive on exit."""
    loop = asyncio.get_running_loop()
    fut = loop.create_future()

    def deliver(setter, value):
        if not fut.done():  # might be cancelled already
            setter(value)

    def reader():
        try:
            result = (fut.set_result, input(prompt))
        except BaseException as e:
            result = (fut.set_exception, e)
        try:
            loop.call_soon_threadsafe(deliver, *result)
        except RuntimeError:
            pass  # loop's gone, nobody cares anymore

    threading.Thread(target=reader, daemon=True).start()
    return await fut


async def autostart_at_sunset_job(driver: LEDDriver, args: argparse.Namespace):
    await async_command_map(driver)["on"].command()
    if args.randomize:
        await async_command_map(driver)["r"].command()
    now = dt.now()
    poweroff_minutes = max(30, 24 * 60 - (now.hour * 60 + now.minute))
    logger.info("Powering off in %d minutes", poweroff_minutes)
    await async_command_map(driver, poweroff_minutes)["s"].command()


async def run_autostart_at_sunset(driver: LEDDriver, args: argparse.Namespace):
    try:
        sunset_time = dt.strptime(get_sunset(), "%I:%M:%S %p").time()
    except Exception as e:
        logger.warning("Error getting sunset time. Setting to 07.00 PM: %s", e)
        sunset_time = dt.strptime("7:00:00 PM", "%I:%M:%S %p").time()

    sunset = dt.combine(date.today(), sunset_time)
    logger.debug("Sunset time: %s", sunset)

    if dt.now() < sunset:
        wait_seconds = (sunset - dt.now()).total_seconds()
        logger.info(
            "Scheduling autostart at sunset: sunset=%s wait_seconds=%.0f",
            sunset,
            wait_seconds,
        )
        await asyncio.sleep(wait_seconds)

    await autostart_at_sunset_job(driver, args)


async def execute_instr(driver: LEDDriver, instr: str):
    command_call = await parse_instr(driver, instr)
    try:
        await command_call()
    except Exception as e:
        logger.exception("Unhandled exception! Continuing: %s", e)
        pass


async def handle_cli_args(driver: LEDDriver, args: argparse.Namespace):
    if args.autostart:
        await run_autostart_at_sunset(driver, args)
        return

    parsed_commands = []
    for instr in args.commands:
        instr = instr.strip().replace(";", " ")
        if instr == "":
            continue
        elif instr.isdigit() is False:
            parsed_commands.append(instr)
        elif instr.strip().isdigit():
            # If the argument is a number, append it to the last command in the list as it is likely an argument for that command
            parsed_commands[-1] = f"{parsed_commands[-1]} {instr}"

    for instr in parsed_commands:
        await execute_instr(driver, instr)


async def cli_loop(driver: LEDDriver):
    print(f"{build_help_page(async_command_map(driver))}\n")
    while run_main_loop:
        try:
            instr = await read_line("> ")
        except EOFError:
            return  # stdin closed / ctrl+z, treat like q
        await execute_instr(driver, instr)


async def parse_stdin_stream(driver: LEDDriver, instructions: str = ""):
    pruned_instructions = (
        re.sub(r"\s+", " ", instructions)
        .replace("\n", "")
        .replace("\r", "")
        .replace('"', "")
        .replace("'", "")
    )
    for instr in pruned_instructions.split(";"):
        instr = instr.strip()
        if instr == "":
            continue
        await execute_instr(driver, instr)


async def argparser(driver: LEDDriver):
    parser = argparse.ArgumentParser(
        prog="LED_Controller",
        description="This program is a BLE LED Controller for ELKBLE-DOM LED devices. This program allows you to control the LED device via command-line interface (CLI) or by piping commands directly into the program as well as functioning as an autostart daemon to start the LED at sunset.",
        epilog=f"""\
    If no arguments are provided, the program will enter an interactive command-line interface (CLI) mode.
    In this mode, you can enter commands to control the LED device.
    Commands can be entered one at a time, or multiple commands can be separated by semicolons (;).

    Alternatively, you can pipe commands seperated by semicolons (;) directly into the program. For example:
    echo "on; s 60; c" | python main.py

    {build_help_page(async_command_map(driver))}

    Authored by: Ben Frauenknecht""",
        formatter_class=argparse.RawTextHelpFormatter,
    )
    parser.add_argument(
        "--autostart",
        action="store_true",
        help="Automatically start the LED at sunset and schedule power-off at midnight.",
    )
    parser.add_argument(
        "--randomize",
        action="store_true",
        help="Randomize the LED color on startup. This option is only effective when used with --autostart.",
    )
    parser.add_argument(
        "--allow-ble-restart",
        action="store_true",
        help="Restart the Windows bluetooth service after repeated failed connects (needs admin). Off by default.",
    )
    parser.add_argument(
        "commands", nargs=argparse.REMAINDER, help="Commands to execute in CLI mode."
    )
    return parser.parse_args()


async def main():
    driver = LEDDriver()
    args = await argparser(driver)
    driver.allow_ble_restart = args.allow_ble_restart
    logger.info("Starting LED Controller")
    generate_config()
    logger.info("Using config parameters: %s", driver.config)
    register_sighandlers(driver)
    # race the actual work against the signal, whoever finishes first wins
    work = asyncio.create_task(run(driver, args))
    stop = asyncio.create_task(driver.signal_received.wait())
    try:
        await asyncio.wait({work, stop}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        stop.cancel()
        work.cancel()  # no-op if it's done already
        await asyncio.gather(work, return_exceptions=True)
        # always let go of the strip, otherwise the next run can't find it
        await driver.cleanup()
    if not work.cancelled() and (err := work.exception()) is not None:
        raise err
    logger.info("Exiting...")


async def run(driver: LEDDriver, args: argparse.Namespace):
    if not args.autostart:
        # autostart connects at sunset, no point blocking the strip for hours
        await driver.led_connect_loop()
    if not sys.stdin.isatty():
        logger.debug(f"Reading from stdin...")
        instr = sys.stdin.read()
        logger.debug(
            f"Received piped data: %s. Treating as instruction and exiting...", instr
        )
        await parse_stdin_stream(driver, instr)
    elif (
        args.autostart or args.commands
    ):  # plain flags alone still get the interactive cli
        await handle_cli_args(driver, args)
    else:
        await cli_loop(driver)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except Exception as e:
        logger.exception("Unhandled exception! Exiting: %s", e)
        exit(1)
