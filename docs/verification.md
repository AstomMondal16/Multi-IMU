# Verification — 7 December 2026

## Preserved starting project

The original project contained an empty `app_main` and root-level ESP-IDF project files; it was not a Git repository. Before editing, the starter, `main/`, `.vscode/`, `.devcontainer/` and `.gitignore` were archived to:

`.checkpoints/before-implementation.zip`

SHA-256: `AFC85FB17DB93BCD94A4586A86E1BA0D8A65C5F3FA032D63B2454EE49D964B46`.

To roll back, extract that archive into a separate folder and compare/copy its files deliberately. The archive contains the original starter, not credentials or generated build outputs. The existing root-level ESP-IDF layout and VS Code configuration were preserved.

## Firmware build: passed

- Installed ESP-IDF **6.0.1**, target **ESP32-C3**, RISC-V GCC **15.2.0**.
- Managed dependency `espressif/mdns` **1.11.1**, resolved from the installed Espressif component mirror; lockfile included.
- Full application compilation, linking, ESP32-C3 image generation and partition size checks passed.
- Final `build/Multi-IMU.bin`: **881,776 bytes**, `0xD7470`; fits the default 1 MiB application partition with 16% free.
- Binary SHA-256: `67661548BF889BB01F1026B4C5720E01333BA3157805F792CAEC701CCE46E92B`.
- Build output: `build-verification.log` in the workspace. The final application compile produced no compiler warnings/errors.

The build deliberately leaves Wi-Fi credentials empty and SDA/SCL at -1. The firmware contains the Wi-Fi/driver/transport implementations, but will refuse collection until configured for your board. No board was flashed.

The sandbox could not write the SDK's global component cache. Verification used `IDF_COMPONENT_CACHE_PATH` pointing to the project's ignored `.idf-component-cache/` instead. Git ownership allowances were process-local environment settings for the installed SDK and its OpenThread submodule; global Git settings were not changed. The ROM ELF directory and installed compiler tools were supplied from the installed SDK environment.

## Desktop and protocol tests: passed

Python **3.11.15**, Tk **8.6**, `zeroconf` **0.154.0**, installed into the workspace `.venv/`.

The complete suite passed **19 tests** (about 8 seconds):

- Partial TCP frames, multiple frames/read, oversized/unterminated messages, UTF-8/JSON errors and duplicate JSON fields.
- Required fields, protocol versions, IDs/names, numeric type/range/finite checks, huge integers and invalid sample validity.
- Delivery of a valid frame preceding a malformed frame in the same read.
- Manual IP identity discovery, unexpected device ID rejection and stale/deduplicated discovery entries.
- Independent simulated devices, duplicate readable names, disconnect/reconnect, device reboot, sequence/time regression detection and per-device gap counts.
- Frozen recording schema, multiple devices in raw CSV, exact row counts and boot IDs retained through a reboot.
- Bounded logger overflow counted, injected disk-write failure reported/counts saved, normal flushing/close and metadata.
- Wide export with missing values, no sample reuse, stable dynamic columns, receipt reordering and overwrite prevention.
- Inclusive **10,000 µs** alignment tolerance and rejection of a sample **10,001 µs** from an anchor.
- Actual mDNS multicast discovery, TXT/SRV updates and service removal on loopback.
- Tk dashboard creation, device/reading population, selection and clean asynchronous shutdown.

The multicast test passed outside the network sandbox; the sandbox's multicast restrictions prevent that test from passing inside it. This verifies Python mDNS behavior on the computer, not physical ESP firmware advertisements on your Wi-Fi.

Eight synthetic TCP devices requested **100 Hz each**. A three-second acquisition plus writer drain produced **2,402 rows in 3.125 s**, about **768.6 rows/s** including drain, with **zero logger queue drops**. This is a short localhost throughput check. The simulator generates ideal synthetic acquisition timestamps and catches up in bounded batches under Windows scheduling; it does not measure physical sensor timing, radio throughput or synchronization.

Run again from the repository root:

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

The captured complete test output is `test-verification.log`. `compileall` and imports also passed. [Synthetic raw CSV](synthetic_sample.csv), [session metadata](synthetic_sample.metadata.json) and [wide export](synthetic_sample_wide.csv) are included; all are fabricated examples.

## Hardware behavior still requires qualification

The IMU model/address were confirmed by the user; the ESP32-C3 board model and physical wiring were not provided. No physical I2C identity/register transactions, sensor scaling/signs, calibration motion rejection/bias stability, Wi-Fi association/recovery, timing jitter, long recording, radio backpressure or power/USB behavior were tested on hardware.

Before collecting real data, follow [setup.md](setup.md): verify the actual board/breakout schematics, supply/pullups and SDA/SCL; configure credentials, name, console, flash and sensor settings; build/flash; keep the sensor still through calibration; pair boards; check received rate and counters; record, stop, then inspect raw CSV and metadata. Qualify the desired board count/rate with your AP and disk. Wide rows align receipts and do not imply simultaneous acquisitions.
