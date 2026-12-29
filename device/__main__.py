"""Run simulated presses: ``python -m device --all`` or ``python -m device press-01 press-02``.

``--degrade press-02:bearing`` makes that press wear fast with a failing bearing
(vibration rises); ``press-03:cooling`` makes the cooling circuit fail
(temperature rises). A degraded press reaches the watch band in about ten
readings and the act band in about sixteen (two readings confirm each band).
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import random
import signal

from azure.iot.device import X509
from azure.iot.device.aio import IoTHubDeviceClient

from device.config import ConfigError, DeviceConfig, load_config
from device.machine import FAULT_MODES, MachineSimulator, MachineState
from device.press import LocalPolicy, Press

logger = logging.getLogger("press.runner")
STAGGER_S = 3.0
DEGRADED_WEAR_RATE = 40.0


class _DeviceField(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        record.device = getattr(record, "device", "-")
        return True


def parse_degrade(values: list[str]) -> dict[str, str]:
    faults: dict[str, str] = {}
    for value in values:
        device_id, _, mode = value.partition(":")
        mode = mode or "bearing"
        if not device_id or mode not in FAULT_MODES:
            raise ConfigError(f"--degrade {value!r}: use ID or ID:MODE with MODE in {', '.join(FAULT_MODES)}")
        faults[device_id] = mode
    return faults


def build_press(config: DeviceConfig, device_id: str, fault: str | None, policy: LocalPolicy) -> Press:
    cert, key = config.cert_file(device_id), config.key_file(device_id)
    if not cert.exists() or not key.exists():
        raise ConfigError(f"{device_id}: missing {cert} or {key} (run 'linectl devices add {device_id}')")
    x509 = X509(cert_file=str(cert), key_file=str(key))

    def client() -> IoTHubDeviceClient:
        return IoTHubDeviceClient.create_from_x509_certificate(
            x509=x509, hostname=config.hub_hostname, device_id=device_id, connection_retry=False
        )

    state = MachineState()
    if fault:
        state.fault, state.wear_rate = fault, DEGRADED_WEAR_RATE
    return Press(device_id, client_factory=client, machine=MachineSimulator(state), policy=policy)


async def supervise(press: Press, stop: asyncio.Event, delay: float) -> None:
    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(stop.wait(), timeout=delay)
    try:
        await press.run(stop)
    except Exception:  # one press failing must not stop the others
        logger.exception("press stopped unexpectedly", extra={"device": press.device_id})


async def run(device_ids: list[str], all_devices: bool, degrade: dict[str, str], policy: LocalPolicy) -> None:
    config = load_config()
    ids = config.discover_devices() if all_devices else device_ids
    if not ids:
        raise ConfigError(f"no device certificates found in {config.certs_dir}")
    unknown = set(degrade) - set(ids)
    if unknown:
        raise ConfigError(f"--degrade names devices that are not running: {', '.join(sorted(unknown))}")
    presses = [build_press(config, device_id, degrade.get(device_id), policy) for device_id in ids]

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError, RuntimeError):
            loop.add_signal_handler(sig, stop.set)

    rng = random.Random()
    logger.info("starting %d press(es): %s", len(presses), ", ".join(ids))
    tasks = [asyncio.create_task(supervise(p, stop, rng.uniform(0, STAGGER_S))) for p in presses]
    try:
        await asyncio.gather(*tasks)
    finally:
        stop.set()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="device", description="Run simulated presses.")
    parser.add_argument("device_ids", nargs="*", help="device ids with certificates in CERTS_DIR")
    parser.add_argument("--all", action="store_true", help="run every device found in CERTS_DIR")
    parser.add_argument(
        "--degrade", action="append", default=[], metavar="ID[:MODE]", help="wear this press fast (bearing|cooling)"
    )
    parser.add_argument(
        "--max-derate", type=float, default=LocalPolicy.max_derate, help="largest derate accepted without an engineer"
    )
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args(argv)
    if not args.device_ids and not args.all:
        parser.error("give device ids or --all")
    if not 0.0 <= args.max_derate < 1.0:
        parser.error("--max-derate must be in [0, 1)")

    handler = logging.StreamHandler()
    handler.addFilter(_DeviceField())
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(device)-9s %(message)s"))
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO, handlers=[handler])
    logging.getLogger("azure").setLevel(logging.ERROR)
    try:
        asyncio.run(run(args.device_ids, args.all, parse_degrade(args.degrade), LocalPolicy(args.max_derate)))
    except ConfigError as exc:
        logger.error("configuration error: %s", exc)
        raise SystemExit(2) from exc
    except KeyboardInterrupt:
        logger.info("interrupted")


if __name__ == "__main__":
    main()
