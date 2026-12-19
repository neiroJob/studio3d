<p align="center">
  <img src="assets/github/logo.svg" width="440" alt="Studio3D — 3D print farm management">
</p>

<p align="center">
  <strong>English</strong> · <a href="README.ru.md">Русский</a>
</p>

<p align="center">
  Self-hosted management system for 3D printing studios and print farms: Klipper / Moonraker printers, cameras,
  G-code checks, machine hours and roles — on your local network, in Docker.
</p>

<p align="center">
  <a href="https://github.com/neiroJob/studio3d/actions/workflows/ci.yml"><img alt="CI" src="https://github.com/neiroJob/studio3d/actions/workflows/ci.yml/badge.svg"></a>
  <a href="LICENSE"><img alt="License: BSL 1.1" src="https://img.shields.io/badge/license-BSL%201.1-orange.svg"></a>
  <img alt="Python 3.12" src="https://img.shields.io/badge/python-3.12-3776AB.svg">
  <img alt="Django 5.2" src="https://img.shields.io/badge/django-5.2-0C4B33.svg">
  <img alt="Docker Compose" src="https://img.shields.io/badge/docker-compose-2496ED.svg">
  <img alt="Klipper / Moonraker" src="https://img.shields.io/badge/Klipper-Moonraker-B12F35.svg">
</p>

Studio3D shows everything that happens in a 3D printing studio in one place: which printers are printing, what is
on the bed, how much time is left, what failed and why, and how many hours each machine has worked. It runs on your
own server inside the studio network — no cloud account, no subscription, nothing installed on the printers.

> **Status: stage 3 — printers.** Pre-1.0, under active development. Available today:
> - foundation: Docker install, first-run wizard, login with brute-force protection, roles and permissions, users,
>   electricity tariffs, audit log, daily database backups;
> - printers: adding a printer, live dashboard, printer card with camera and light, pause / resume / cancel,
>   start a file, G-code upload with progress and compatibility check, model thumbnails, job history,
>   machine hours, filament-presence reporting, and printer faults that stay visible through restarts until acknowledged.
>   Informational `// Unknown command` notices stay in the diagnostic console and are omitted from dashboard cards.
>
> Verified on real hardware: **QIDI Q1 Pro** and **Creality K1C** (Moonraker), **Creality K1** (native
> WebSocket), **Bambu Lab A1** (LAN mode, MQTT). **QIDI Plus 4** is partially verified: connection, camera, light and file actions work; motion controls
> await a printer firmware fault being resolved. More models are added after they are tested on real printers. See
> [CHANGELOG.md](CHANGELOG.md) and [ROADMAP.md](ROADMAP.md).
>
> The user interface is in Russian today; English UI is on the roadmap.

## Android operator app

`main` includes a native **Kotlin + Jetpack Compose** client for Android 8.0+:
all printers, live status/remaining time, snapshots, temperatures/filament, history, machine hours,
active faults and idle heating warnings. The only printer control in the app is light on/off.
There are no push notifications; status refreshes while the app is open and snapshots refresh manually.

1. Update the server from `main`: `git switch main`, then `bash update.sh`.
2. Download **Studio3D-Android** from a successful [Android workflow](https://github.com/neiroJob/studio3d/actions/workflows/android.yml).
   GitHub sign-in is required. The ZIP contains the APK and SHA256SUMS.txt, retained for 30 days.
3. Install the APK, enter the server address and sign in with an existing Studio3D account.
   Local HTTP requires an explicit opt-in. Passwords are not stored; the session/cache use Android Keystore.

This is an internal debug build; stable distribution needs a persistent release signing key.
Different CI builds may require uninstalling the previous debug version. A separate demo works without equipment.
See [installation, build and API details](android/README.md).
Off-site access needs an external HTTPS endpoint, which has not been configured. Printer addresses and keys
stay on the server. Server-side K1C/WebRTC snapshots still require hardware verification.

## Updating after Telegram removal

The Telegram bot was removed on 2026-11-04: no bot service, admin pages or notification code remains.
Shared camera capture is preserved for Android. Migration `core 0013` deletes bot tables, including its
stored token and chat bindings; printer history, CRM and mobile sessions are preserved.
Historical migrations `0010`/`0011` remain so deployed databases can upgrade correctly.

Back up the database before updating. If `.env` uses `COMPOSE_FILE` with the old
`docker-compose.telegram-lan.yml`, remove only that override from the list. Obsolete `TELEGRAM_*` settings
can be removed; optional camera STUN now uses `CAMERA_STUN`.
`bash update.sh` applies migrations and removes the obsolete bot container with `--remove-orphans`.

## Screenshots

![Studio3D dashboard: six printers in different states](assets/github/dashboard.png)

<table>
  <tr>
    <td><img src="assets/github/printer.png" alt="Printer card: camera, current job, light, temperatures"></td>
    <td><img src="assets/github/printer-error.png" alt="Print error explained in plain language with Klipper messages"></td>
  </tr>
  <tr>
    <td><img src="assets/github/gcode-check.png" alt="G-code check before upload: file sliced for another printer"></td>
    <td><img src="assets/github/add-printer.png" alt="Adding a printer: model, IP address, connection check"></td>
  </tr>
</table>

<p align="center"><img src="assets/github/mobile-dark.png" width="300" alt="Dashboard on a phone, dark theme"></p>

All screenshots use synthetic demo data (`python manage.py demo_data`); they contain no real addresses or orders.

## What Studio3D does

- **Live dashboard** for the whole farm: status, progress, layer, time left, temperatures and a camera preview for
  every printer; filters by state and an "attention needed" list (errors, paused prints, parts waiting to be
  removed, heaters left on without a print).
- **Printer card**: camera, current job, grams of filament from G-code metadata, temperatures of nozzle, bed and
  chamber, case light, pause / resume / cancel, files on the printer, upload with a two-stage progress bar.
- **G-code compatibility check** before upload and start: missing start macro (e.g. `PRINT_START` on QIDI), foreign
  start macros (`START_PRINT`), tool changes on a single-extruder printer, `; printer_model` mismatch.
- **Errors in plain language**: common Klipper errors are explained, unknown commands from the file are listed,
  recent Klipper responses are shown in the card.
- **"Part removed" workflow**: after a successful print the printer waits until an operator confirms the bed is
  clear; starting a new job is blocked until then.
- **Machine hours**: print hours (history imported from the printer + jobs recorded by the system) and power-on
  hours.
- **Roles**: admin, manager, operator and custom roles; several roles per login.
- **Audit log**, **daily PostgreSQL backups** with download from the web UI, **dark and light theme**, mobile layout.
- **Extensible printer support**: a new model on a supported protocol is a YAML profile, not code.

### Roadmap highlights

CRM: customers with legal details and contacts, orders with files (3mf, G-code, STL), receipts and contracts,
kanban board, global search · price calculator and quotes, payments · stock: filament spools with automatic
consumption after each print, parts, finished goods, purchasing, QR labels · product catalog with print recipes ·
print queue and scheduler, AI failure detection · camera streaming and timelapses ·
statistics · order status link and request form for customers · more printer models · maintenance · MQTT devices ·
off-site backups · English UI. The order is not fixed yet. Full plan: [ROADMAP.md](ROADMAP.md).

## Supported printers

Studio3D connects to the firmware already installed on each printer. Choose the matching model and firmware below.

| Vendor | Model | Driver | Status |
| --- | --- | --- | --- |
| QIDI | Q1 Pro | moonraker | ✅ profile verified on a real printer |
| QIDI | Plus 4 | moonraker | ⚠️ connection, camera, light and file actions verified; motion controls pending |
| QIDI | Q2 | moonraker | planned, after testing on hardware |
| Elegoo | Neptune 4 Max (OpenNept4une) | moonraker | Tested with a simulator. Hardware verification pending |
| Creality | K1C (2025 revision) | moonraker + port 9999 for the light | ✅ verified on two printers, incl. starting prints |
| Creality | K1 | creality_native (WebSocket 9999) | ✅ verified on a real printer, incl. starting prints |
| Creality | early K1C revisions | creality_native | planned, after testing on hardware |
| Bambu Lab | A1 | bambu (MQTT 8883, camera 6000, FTPS 990) | ✅ verified on a real printer in LAN-only mode with Developer mode: status, camera, light, pause/resume/cancel, starting `.3mf`, files |

For **Neptune 4 Max**, select the OpenNept4une profile and use Moonraker port `7125`. Enable the
`[history]` component for job history and print hours. The profile uses the
[OpenNept4une defaults](https://github.com/OpenNeptune3D/OpenNept4une/blob/main/printer-confs/base.cfg)
for `PRINT_START`, the filament switch and the frame light. The camera is unconfigured.

Any Klipper printer with Moonraker should work with a new profile — see
[adding a printer model](README.ru.md#125-новая-модель-принтера-и-тесты-драйвера) and the
[printer support request](https://github.com/neiroJob/studio3d/issues/new?template=printer_support.yml) template.

## Quick start

Requirements: Ubuntu Server 22.04 / 24.04 / 26.04 (any Linux with Docker should work), Docker Engine with the
Compose plugin, and network access from the server to the printers.

> **Give every printer a fixed IP address** (a DHCP reservation in your router is the easiest way). Studio3D
> connects to the address entered when the printer was added; if the router hands out a different one, the
> printer shows as offline.

```bash
git clone https://github.com/neiroJob/studio3d.git
cd studio3d
bash install.sh
```

`install.sh` creates `.env` with random secrets, builds and starts the containers and prints the address to open.
Open `http://<server-ip>` and complete the first-run wizard (administrator, studio name, time zone, electricity
tariff). Then use **«Добавить принтер»** (Add printer): choose the model, enter the IP address and press
**«Проверить связь»** (Check connection).

Update to the latest version:

```bash
bash update.sh
```

The detailed guide — Docker installation, backups and restore, `.env` settings, development mode, troubleshooting —
is in [README.ru.md](README.ru.md) (Russian).

## Architecture

```
  browser (LAN) ──:80──► proxy (Caddy) ──► web (Django + HTMX, gunicorn)
                                              │           │
                                              ▼           ▼
                                        db (PostgreSQL)  redis ◄── collector (asyncio) ◄──► printers
                                              ▲                     WebSocket / HTTP (Moonraker)
                                        backup (pg_dump daily)
```

| Container | Role |
| --- | --- |
| `web` | Django 5.2 + HTMX UI, roles, audit log, commands to printers |
| `collector` | Keeps a WebSocket connection to every printer, writes live state to Redis and finished jobs to PostgreSQL, reconnects automatically |
| `db` | PostgreSQL 16 |
| `redis` | Live state, login throttling, cache |
| `proxy` | Caddy on port 80, static files |
| `backup` | Daily `pg_dump` with retention |

## Security

- Designed for the studio's **local network**; no inbound access from the internet is required.
- Passwords are hashed; printer API keys are encrypted in the database.
- Login throttling per IP, CSRF protection, audit log of every printer command.
- Report vulnerabilities privately — see [SECURITY.md](SECURITY.md).

## Print removal and maintenance

Moonraker history is recovered on connection, through notifications and every 30 seconds.
Studio3D filters by completion time so long prints are not excluded by Moonraker's
start-time filter. If the printer clock differs by more than five minutes, timestamps
are estimated using its HTTP Date offset and marked in the existing history table.
Reported print duration remains unchanged. Verify recovered dates if the printer clock
changed between jobs, and configure time synchronization while the printer is idle.

A subsequent fault does not hide removal of an already completed print. Warehouse,
clock and disabled filament-reaction warnings appear under “Needs attention”. Filament
presence and firmware protection activity are separate readings; Studio3D does not
automatically enable protection during a print.

Moonraker history is recovered on connection, through notifications and every 30 seconds.
Studio3D filters by completion time so long prints are not excluded by Moonraker's
start-time filter. If the printer clock differs by more than five minutes, timestamps
are estimated using its HTTP Date offset and marked in the existing history table.
Reported print duration remains unchanged. Verify recovered dates if the printer clock
changed between jobs, and configure time synchronization while the printer is idle.

A subsequent fault does not hide removal of an already completed print. Warehouse,
clock and disabled filament-reaction warnings appear under “Needs attention”. Filament
presence and firmware protection activity are separate readings; Studio3D does not
automatically enable protection during a print.

- Record print quality in the existing part removal dialog. A defect requires a reason, and the “Other” and “Printer fault” reasons also require a comment.
- Open the printer's Maintenance page to log one or more completed jobs. Select the exact stock items and quantities used. The log stores the printer's current print-hour reading, and stock documents are posted in the same transaction.
- Administrators can edit the maintenance catalog and optionally restrict each stock-consuming job to a stock group.
- On the Files tab, choose the installed spool before starting a file or uploading with immediate start. Different jobs can use different materials under the existing one-spool-per-printer accounting model.

## Repeating an order

With full order access, search by customer or filename as well as order number and title.
Include closed orders if necessary. Open an order, choose **Repeat order**, and compare
the file selected for each item with the recorded runs. Check the previous selling price,
cost entries including tax and the separate filament cost from stock. Reconcile the latter
with manually entered costs to avoid double counting.

Confirm the new price and due date. The new order gets its own number, items and independent
copies of the selected attachments. Payments, expenses and progress stay on the original.
An active material and unit weight create demand. Printing requires a separate action.

Run attribution requires an assigned spool and order item, a matching attachment digest
on upload with immediate start, and a matching new job observed within two minutes.
This compares the outgoing file with telemetry. Panel starts and files already on the
printer can have an unknown revision even if the filename matches.

## Printer permissions and manual accounting

Select the firmware profile and check the connection. Limit commands to monitoring,
light, current print controls with light, or all profile commands. Available actions
also depend on user rights and printer state. Existing printers keep their previous permissions.

For disconnected equipment choose **Other → Manual accounting**. Optionally select a spool
and output, then enter the job name, duration in minutes, outcome and actual grams consumed.
The entry time is the end time. A configured spool requires write-off permission. Without
a spool, only history and print hours change. Record quality in the existing part removal
dialog after a completed print. Manual printers send no device requests.

## Automatic warehouse

Stock units use a dropdown with pieces, grams and kilograms. Use grams for filament
and pieces for nozzles or silicone socks. Existing custom units remain available when
editing an old item. Changing a unit does not convert existing balances, reorder levels
or the quantity covered by a purchase price; reconcile those values first.

The existing Stock page now includes balances/reservations, individual filament spools,
posted movements and drafts, print accounting, replenishment and existing groups/archive.
Store the supplier, reorder product URL and purchase price **per specified quantity**.
Each spool has its own nominal/net remaining/tare weight, purchase cost and location.

Before use, verify legacy stock units and weights. A piece is never assumed to mean 1 kg.
Register existing spools using the opening-balance option to avoid receiving stock twice.
Kilogram positions are converted to grams when the first spool is registered for 0.01 g precision.
In each printer's **Spool and output** settings, select its spool, optional order item,
finished-goods stock item (unit: pieces), and pieces per build plate. Settings persist until
changed: update them before printing a different product. A spool belongs to one printer.

The collector snapshots these settings and slicer estimates when printing is observed,
including printer-panel starts. Success consumes the full file estimate; errors/manual
cancellation consume a capped time proportion, excluding observed pauses and preparation
before filament feed. Missing estimates or incomplete time observations require administrator
review instead of an invented weight. Sampling precision follows printer telemetry.
Unconfigured printers show a warning and do not consume unassigned stock.

Finished goods are received only after **Part removed**; defective output is excluded.
Demand follows accepted units. For two 50 g parts, rejecting the first 50 g print leaves
700 g on a 750 g spool, 100 g reserved and 600 g available. The stock item shows both
the reservation breakdown and the single 50 g movement.
Events are idempotent; the legacy order progress counter does not consume material again
for orders with automatically tracked prints. Administrators can correct total consumed
grams with a reason; the adjustment, actor and original movement remain in the ledger.
Material cost uses the spool's price snapshot, not a later catalog price.

Operators can write off stock, managers can receive/manage the catalog, and studio-settings
administrators can count inventory/correct print consumption. Drafts do not change balances;
posting rechecks current stock and reservations. Update normally with `bash update.sh` on the
intended branch (through core 0016 and printers 0007). Validate a real cycle on an idle printer after setup;
development tests do not constitute physical printer acceptance or a live-server deployment.

## License

Studio3D is **source-available** under the [Business Source License 1.1](LICENSE). It is not an OSI-approved open
source license. In short:

- ✅ **Free** to install and run your own studio or print farm — including when your studio earns money by printing.
- ✅ Read, modify and fork the code; send improvements.
- ❌ A **commercial license** is required to sell Studio3D or a product built on it, offer it as a hosted / SaaS
  service, charge for installation or support based on it, or bundle it with hardware you sell.
- ⏳ Each version converts to the Apache License 2.0 four years after its release.

Plain-language explanation: [LICENSING.md](LICENSING.md). Commercial licensing: open an issue labelled
"commercial license" or contact Telegram [@free_bird1987](https://t.me/free_bird1987).

## Contributing

Bug reports, printer profiles and pull requests are welcome — see [CONTRIBUTING.md](CONTRIBUTING.md). Contributions
require agreeing to the [Contributor License Agreement](CLA.md) so the project can keep offering commercial licenses.

## Support

Questions and ideas: [GitHub Issues](https://github.com/neiroJob/studio3d/issues) · Telegram
[@free_bird1987](https://t.me/free_bird1987). See [SUPPORT.md](SUPPORT.md).

<sub>Klipper, Moonraker, QIDI, Creality, Elegoo and other names are trademarks of their respective owners; Studio3D is
not affiliated with them.</sub>
