"""
Minimal service to sync an Apple TVs power state with a Hue backlight.
Sidesteps the need to run a full Homebridge instance with the
"Apple TV Enhanced" plugin, for the very specific use-case of just turning on
and off an LED strip by directly commanding the Hue bridge.

Setup steps:
    1. Install this somewhere, install requirements.txt
    2. Pair one or more Apple TVs using the wizard:
        python3 -m atv_backlight_service atv pair
    3. Pair the Hue bridge using the wizard:
        python3 -m atv_backlight_service hue pair <bridge_address>
    4. Attach a backlight to each Apple TV using the wizard:
        python3 -m atv_backlight_service attach
    5. Run the service
        python3 -m atv_backlight_service run
    6. Probably make that last command into a systemd service, or run via
        Windows Task Manager / startup scripts, or whatever.
"""

import argparse
import asyncio
import logging
import random
import socket
import sys
import threading

import pyatv
from pyatv.storage.file_storage import FileStorage

from atv_backlight_service.libs import phue
from atv_backlight_service.utils.config import Config, AppleTVConfig, HueConfig
from atv_backlight_service.utils.hue import fetch_hue_settings, \
    register_hue_application

logging.basicConfig()
pyatv_logger = logging.getLogger("pyatv")
pyatv_logger.setLevel(logging.WARNING)

app_config = Config.load()

RECONNECT_DELAY_S = 5
ATV_HEALTH_CHECK_INTERVAL_S = 300
ATV_HEALTH_CHECK_TIMEOUT_S = 15


class ATVListener(pyatv.interface.PowerListener, pyatv.interface.DeviceListener):
    def __init__(self, loop, identifier, bridge, shutdown_event: asyncio.Event):
        self.loop = loop
        self.identifier = identifier
        self.bridge = bridge
        self.atv = None
        self.shutdown_event = shutdown_event
        self.connection_lost_event = asyncio.Event()
        self.hue_tasks = set()
        self.hue_lock = threading.Lock()

    @property
    def name(self):
        return app_config.atv[self.identifier].name

    @property
    def light_id(self):
        return app_config.atv[self.identifier].light_id

    def set_light(self, parameter, value=None):
        with self.hue_lock:
            response = self.bridge.set_light(
                light_id=self.light_id,
                parameter=parameter,
                value=value,
                transitiontime=app_config.backlight_transition
            )
            if 'error' in list(response[-1][0].keys()):
                print(f"Error setting light, response={response}")

    def powerstate_update(
        self,
        old_state: pyatv.const.PowerState,
        new_state: pyatv.const.PowerState
    ):
        print(f"{self.name} {new_state.name} (light={self.light_id})")
        if new_state == pyatv.const.PowerState.On:
            task = self.loop.create_task(
                asyncio.to_thread(
                    self.set_light,
                    parameter="on",
                    value=True,
                )
            )
            self.hue_tasks.add(task)
        elif new_state == pyatv.const.PowerState.Off:
            task = self.loop.create_task(
                asyncio.to_thread(
                    self.set_light,
                    parameter="on",
                    value=False,
                )
            )
            self.hue_tasks.add(task)
        else:
            print(f"{self.name} ignoring state {new_state}")

    def connection_lost(self, exception):
        print(f"{self.name} lost connection:", str(exception))
        self.connection_lost_event.set()

    def connection_closed(self):
        print(f"{self.name} connection closed")
        self.connection_lost_event.set()

    async def persist(self, loop, storage):
        while not self.shutdown_event.is_set():
            self.connection_lost_event.clear()

            try:
                print(f"{self.name} connecting")
                try:
                    await self.connect(loop, storage)
                except ConnectionError as e:
                    print(e)
                    await asyncio.sleep(RECONNECT_DELAY_S)
                    continue
                else:
                    print(f"{self.name} connected")

                events = (self.shutdown_event, self.connection_lost_event)
                last_health_check = loop.time()
                while not any(e.is_set() for e in events):
                    if self.hue_tasks:
                        done, self.hue_tasks = await asyncio.wait(
                            fs=self.hue_tasks,
                            timeout=1
                        )
                        for hue_task in done:
                            try:
                                hue_task.result()
                            except Exception as e:
                                print(f"Failed to set light: {e}")
                    else:
                        await asyncio.sleep(0.1)

                    health_check_age = loop.time() - last_health_check
                    if health_check_age >= ATV_HEALTH_CHECK_INTERVAL_S:
                        last_health_check = loop.time()
                        try:
                            await asyncio.wait_for(
                                self.atv.metadata.playing(),
                                timeout=ATV_HEALTH_CHECK_TIMEOUT_S,
                            )
                        except asyncio.CancelledError:
                            raise
                        except Exception as e:
                            print(f"{self.name} health check failed, "
                                  f"reconnecting ({e})")
                            self.connection_lost_event.set()
                            
            except asyncio.CancelledError:
                self.shutdown_event.set()
            except Exception as e:
                print(f"{self.name} listener failed, reconnecting ({e})")
            finally:
                await self.close()

            if not self.shutdown_event.is_set():
                await asyncio.sleep(RECONNECT_DELAY_S)

    async def connect(self, loop, storage):
        try:
            configs = await pyatv.scan(
                loop=loop,
                identifier=self.identifier,
                storage=storage
            )
        except Exception as e:
            raise ConnectionError("Scan failed") from e

        if len(configs) == 1:
            conf = configs[0]
        elif len(configs) > 1:
            raise RuntimeError(f"{len(configs)} ATVs with id={self.identifier}")
        else:
            raise ConnectionError(f"{self.name} not reachable during scan")

        try:
            self.atv = await pyatv.connect(conf, loop)
        except Exception as e:
            raise ConnectionError("Connection failed") from e

        self.atv.listener = self  # Connection callbacks
        self.atv.power.listener = self  # Power state callbacks

        # Set initial state on service startup
        self.powerstate_update(
            old_state=pyatv.const.PowerState.Unknown,
            new_state=self.atv.power.power_state
        )

    async def close(self):
        if self.atv:
            atv_tasks = self.atv.close()
            try:
                await asyncio.wait_for(asyncio.gather(*atv_tasks), 10)
            except asyncio.TimeoutError:
                print(f"{self.name} timed out waiting for ATV tasks")
            except asyncio.CancelledError:
                pass
            except Exception as e:
                print(f"Error in ATV close tasks: {e}")
            self.atv = None

        if self.hue_tasks:
            hue_tasks, self.hue_tasks = self.hue_tasks, set()
            for hue_task in hue_tasks:
                hue_task.cancel()
            try:
                await asyncio.wait_for(asyncio.gather(*hue_tasks), 10)
            except asyncio.TimeoutError:
                print(f"{self.name} timed out waiting for Hue tasks")
            except asyncio.CancelledError:
                pass
            except Exception as e:
                print(f"Error in Hue close tasks: {e}")


async def _read_input(loop: asyncio.AbstractEventLoop, prompt: str):
    sys.stdout.write(prompt)
    sys.stdout.flush()
    user_input = await loop.run_in_executor(None, sys.stdin.readline)
    return user_input.strip()


async def _choose_from_list(loop, choices: list[str], prompt="Selection: ") -> int:
    for n, row in enumerate(choices, 1):
        print(f"{str(n):}: {row}")

    i = -1
    while not (0 <= i < len(choices)):
        choice = str(await _read_input(loop, prompt))
        if choice.isdecimal():
            i = int(choice) - 1

    return i


async def atv_list(loop):
    if not app_config.atv:
        print("No configured ATVs")
        return

    print("Paired ATVs:")
    for identifier, atv_info in app_config.atv.items():
        print(
            f"{atv_info.name:<16}  "
            f"{identifier:<17}  "
            f"light={str(atv_info.light_id).lower()}"
        )


async def atv_pair(loop):
    print("Pairing flow started")

    storage = FileStorage.default_storage(loop)
    await storage.load()

    print("Scanning for Apple TVs...")
    confs = await pyatv.scan(loop)
    confs_paired = [conf.identifier in app_config.atv for conf in confs]
    choices = []
    for n, conf in enumerate(confs, 1):
        is_paired = confs_paired[n - 1]
        choices.append(
            f"{conf.name:<16}  "
            f"{conf.identifier:<17}  "
            f"{str(conf.address):<12}  "
            f"paired={str(is_paired).lower():<5}"
        )

    i = await _choose_from_list(loop, choices)
    conf = confs[i]

    print(f"Attempting to pair with {conf.name}")

    service = {service.protocol: service for service in conf.services}
    service = service[pyatv.Protocol.Companion]

    if service.pairing == pyatv.const.PairingRequirement.NotNeeded:
        print("Pairing not needed")
        service.credentials = None
        return

    # Do not pair if we already have credentials
    if service.credentials:
        print("Credentials already exist")
        return

    device_name = f"Backlight Service on {socket.gethostname()}"

    pairing = await pyatv.pair(
        config=conf,
        protocol=service.protocol,
        loop=loop,
        storage=storage,
        name=device_name
    )
    await pairing.begin()

    # Ask for PIN if present or just wait for pairing to end
    if pairing.device_provides_pin:
        pin = await _read_input(loop, "Enter PIN on screen: ")
        pairing.pin(pin)
    else:
        pin = random.randint(1000, 9999)
        pairing.pin(pin)

        print(f"Use pin {pin} to pair, then press ENTER")
        await loop.run_in_executor(None, sys.stdin.readline)

    await pairing.finish()

    if pairing.has_paired:
        await storage.save()
        app_config.atv[conf.identifier] = AppleTVConfig(name=conf.name)
        app_config.save()
        print(f"Successfully paired")
    else:
        print("Pairing failed!")

    await pairing.close()


async def atv_status(loop):
    print("Querying adopted ATVs...")
    storage = FileStorage.default_storage(loop)
    await storage.load()

    atv_ids = set(app_config.atv.keys())
    if not atv_ids:
        print("No paired ATVs found in config")
        return

    atvs = await pyatv.scan(loop, identifier=atv_ids, storage=storage)
    for conf in atvs:
        atv = await pyatv.connect(conf, loop, storage=storage)
        print(f"{conf.name}: {atv.power.power_state}")
        tasks = atv.close()
        await asyncio.gather(*tasks)


async def hue_pair(loop, address):
    if app_config.hue:
        bridge = phue.Bridge(
            ip=app_config.hue.address,
            username=app_config.hue.token
        )

        try:
            bridge.connect()
            fetch_hue_settings(bridge)
        except phue.PhueRegistrationException:
            pass
        else:
            print(f"Already paired.")
            return

    print("Press the button on the bridge, then press ENTER")
    await loop.run_in_executor(None, sys.stdin.readline)

    try:
        token = register_hue_application(address, app_config.bridge_username)
    except Exception as e:
        print(f"Failed to register application: {e}")
        return
    else:
        app_config.hue = HueConfig(address=address, token=token)
        app_config.save()
        print(f"Register OK")

    bridge = phue.Bridge(
        ip=app_config.hue.address,
        username=app_config.hue.token
    )

    try:
        bridge.connect()
        fetch_hue_settings(bridge)
    except Exception as e:
        print(f"Failed to connect after registration: {e}")
        return

    print(f"Successfully paired.")


async def hue_list(loop):
    bridge = phue.Bridge(
        ip=app_config.hue.address,
        username=app_config.hue.token
    )
    bridge.connect()
    api_resp = fetch_hue_settings(bridge)

    light_to_group = {}
    for group_id, group in api_resp["groups"].items():
        for light_id in group["lights"]:
            light_to_group[light_id] = group["name"]

    for light_id, light in api_resp["lights"].items():
        print(f"{light_id}: {light['name']} [{light_to_group[light_id]}]")


async def attach_backlight(loop):
    if not app_config.atv:
        print("No configured ATVs")
        return

    atv_choices = []
    for identifier, atv_info in app_config.atv.items():
        atv_choices.append(
            f"{atv_info.name:<16}  "
            f"{identifier:<17}  "
            f"light={str(atv_info.light_id).lower()}"
        )

    i = await _choose_from_list(
        loop=loop,
        choices=atv_choices,
        prompt="Choose Apple TV: "
    )
    atv_id = list(app_config.atv.keys())[i]

    hue_choices = []
    bridge = phue.Bridge(
        ip=app_config.hue.address,
        username=app_config.hue.token
    )
    bridge.connect()
    api_resp = fetch_hue_settings(bridge)
    light_to_group = {}
    for group_id, group in api_resp["groups"].items():
        for light_id in group["lights"]:
            light_to_group[light_id] = group["name"]
    for light_id, light in api_resp["lights"].items():
        hue_choices.append(f"{light['name']} [{light_to_group[light_id]}]")

    i = await _choose_from_list(
        loop=loop,
        choices=hue_choices,
        prompt="Choose backlight: "
    )
    light_id = list(api_resp["lights"].keys())[i]
    assert str(i + 1) == light_id

    storage = FileStorage.default_storage(loop)
    await storage.load()

    app_config.atv[atv_id].light_id = int(light_id)
    app_config.save()

    print("Config saved")


async def run_service(loop):
    print("ATV backlight service started")
    shutdown_event = asyncio.Event()

    if not app_config.atv:
        print("No ATVs configured")
        shutdown_event.set()
        return

    if app_config.hue is None:
        print("No Hue bridge configured")
        shutdown_event.set()
        return

    print("Connecting to Hue bridge")
    bridge = phue.Bridge(
        ip=app_config.hue.address,
        username=app_config.hue.token  # hash returned by registering username
    )
    bridge.connect()
    fetch_hue_settings(bridge)  # raises if not authorized
    print("Bridge connected")

    storage = FileStorage.default_storage(loop)
    await storage.load()

    print(f"Connecting to {len(app_config.atv)} ATV(s)")
    connections = []
    tasks = []

    for atv_id, atv_info in app_config.atv.items():
        if atv_info.light_id is None:
            print(f"{atv_info.name} has no attached lights, skipping")
            continue

        connection = ATVListener(loop, atv_id, bridge, shutdown_event)
        connections.append(connection)
        task = asyncio.create_task(connection.persist(loop, storage))
        tasks.append(task)

    try:
        await asyncio.gather(*tasks)
    finally:
        shutdown_event.set()

        for task in tasks:
            if not task.done():
                task.cancel()

        for result in await asyncio.gather(*tasks, return_exceptions=True):
            not_a_cancelled_error = (
                isinstance(result, BaseException)
                and not isinstance(result, asyncio.CancelledError)
            )
            if not_a_cancelled_error:
                print(f"Task failed during shutdown: {result.__traceback__}")

    print("Service stopped")


def get_args():
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers()

    # atv
    atv = subparsers.add_parser("atv")
    atv_command = atv.add_subparsers()

    # --> atv list
    atv_command_scan = atv_command.add_parser("list")
    atv_command_scan.set_defaults(fn=atv_list)

    # --> atv pair
    atv_command_pair = atv_command.add_parser("pair")
    atv_command_pair.set_defaults(fn=atv_pair)

    # --> atv status
    atv_command_status = atv_command.add_parser("status")
    atv_command_status.set_defaults(fn=atv_status)

    # hue
    hue_parser = subparsers.add_parser("hue")
    hue_command = hue_parser.add_subparsers()

    # --> hue pair
    hue_command_pair = hue_command.add_parser("pair")
    hue_command_pair.set_defaults(fn=hue_pair)
    hue_command_pair.add_argument("address")

    # --> hue list
    hue_command_list = hue_command.add_parser("list")
    hue_command_list.set_defaults(fn=hue_list)

    # attach
    attach_parser = subparsers.add_parser("attach")
    attach_parser.set_defaults(fn=attach_backlight)

    # run
    run_parser = subparsers.add_parser("run")
    run_parser.set_defaults(fn=run_service)

    if not sys.argv[1:]:
        parser.print_help()
        parser.exit(-1, "No arguments specified")

    return vars(parser.parse_args())


async def main():
    loop = asyncio.get_event_loop()

    args = get_args()
    run_command = args.pop("fn")
    await run_command(loop, **args)

    return 0


def test():
    bridge = phue.Bridge(
        ip=app_config.hue.address,
        username=app_config.hue.token
    )
    bridge.connect()
    bridge.set_light(
        light_id=6,
        parameter='on',
        value=True,
        transitiontime=app_config.backlight_transition
    )
    return


if __name__ == '__main__':
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
