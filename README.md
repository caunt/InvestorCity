# InvestorCity

Keeps a Roblox client in [Investor City](https://www.roblox.com/games/70476134485723) around the clock, inside a
[dockur](https://github.com/dockur/windows) Windows VM. One public image holds the VM, the watchdog and an HTTP API.

```sh
docker run -it --rm --name investorcity \
  --device=/dev/kvm --device=/dev/net/tun --cap-add NET_ADMIN --stop-timeout 120 \
  -p 8080:8080 -p 8006:8006 \
  -v ./investorcity:/storage \
  --pull always ghcr.io/caunt/investorcity
```

That is all: every VM setting is in the image, and everything else lives in the volume. The `--device` /
`--cap-add` flags give the container KVM and its own network; Docker only grants those on the command line.
`--stop-timeout 120` lets Windows shut down cleanly.

## What happens

1. **First start:** dockur installs Windows 11 (Tiny11 Core) into the volume. The image's OEM setup (`oem/`) then
   sets the clock to UTC, turns off sleep, installs OpenSSH and Roblox.
2. **Log in to Roblox once:** open dockur's web viewer on port 8006 and sign in. That is the only manual step.
3. **From then on:** the watchdog keeps Roblox in the game:
   - It reconnects after disconnects, server shutdowns, crashes and hangs, and backs off when Roblox is down.
   - When another device takes over the account, it waits for it.
   - It collects offline earnings and uses an Income Boost every ~10 minutes.
   - It keeps Roblox from idling out.
   - When asked, it runs workers jobs, including the endless 6★ hunt.

The volume keeps the Windows disk, the watchdog's state (`investorcity/`: log, account, API token, hunt progress)
and failure evidence. A new server only needs the same command; an existing volume carries everything over.

## Settings

| Variable | Default | |
|---|---|---|
| `API_TOKEN` | random, saved in the volume | the API's bearer token (printed on first start; `investorcity/api-token`) |
| `USERNAME` / `PASSWORD` | `Docker` / random, saved in the volume | the Windows account (dockur's own variables) |
| `PLACE_ID` | `70476134485723` | the game |
| `USE_INCOME_BOOSTS` | `1` | use one Income Boost per anti-idle tick |
| `OCR_THREADS` | `4` | CPU threads for OCR (runs in the container, not the VM) |
| `RAM_SIZE`, `CPU_CORES`, ... | `16G`, `8`, ... | any [dockur setting](https://github.com/dockur/windows) |

To move an existing dockur VM over, start once with its `-e USERNAME=... -e PASSWORD=...`: they are saved from then on.
If you set `HOST_PORTS` yourself, keep `8080` in it (ports listed there stay in the container instead of going to Windows).

## API

Every endpoint needs `Authorization: Bearer <API_TOKEN>` (except `/healthz`). Interactive docs: `/docs`.

| | |
|---|---|
| `GET /status` | state, Roblox, pauses, safety lock, workers progress |
| `GET /screenshot[?window=true]` | the VM's screen (or the Roblox window) as PNG |
| `GET /log?lines=200` | the watchdog's recent log |
| `POST /workers` `{"min_stars": 6, "forever": true}` | start a workers run; `forever` = the endless hunt |
| `GET /workers` / `DELETE /workers` | progress and last report / stop |
| `POST /pause` `{"minutes": 20}` / `DELETE /pause` | pause / resume the in-game tasks (someone driving by hand) |
| `POST /relaunch` | restart Roblox |
| `POST /windows/minimize` `{"name": "TeamViewer"}` | minimize another program's window |

The endless hunt goes round every building one at a time, up to 30 minutes of applicants per building per round. It
always finds a good applicant before anyone is let go, and replaces one worker at a time. Its running totals (hours
hunting, hires, applicants seen per rating) are logged after every building.

## How it works

- **The container** (`src/investorcity`) runs QEMU (dockur), the watchdog and the API side by side.
  - It sees the screen through QEMU's monitor socket (no CPU inside Windows) and reads it with RapidOCR on spare host cores.
  - Everything is found by its text, so window size and position don't matter.
- **Inside Windows** a small PowerShell agent (`agent.ps1`) runs in the desktop session. The watchdog installs and
  updates it over SSH and reaches it through an SSH tunnel. It handles Roblox's window, the mouse and keys, and
  Roblox's process, log and settings.
- **Robux safety:** purchase text, prices and destructive buttons are never clicked. Nothing is clicked while a
  purchase prompt is open, and a prompt after one of its clicks stops all clicking for a day.
- **Updates:** CI tests and publishes the image on every push. Every 6 hours it rebuilds when dockurr/windows has a
  new version, so `--pull always` brings both. Dependabot keeps the Python and Actions dependencies current.

## Development

```sh
uv venv -p 3.13 && uv pip install -e '.[dev]'
ruff check . && pytest
```
