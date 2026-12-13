# qBittorrent Tiered Storage

**Tiered storage for qBittorrent: download to a fast SSD, keep the library on a big RAID.**

A home NAS full of large hard drives in RAID5/6 is great for storing media, but a poor place
to *download* to. A torrent writes small pieces scattered across every file at once, and
SMR drives in particular slow to a crawl under that kind of random writing. An SSD handles it
easily, but it is small.

tiered-qbit (the service in this repository) runs next to qBittorrent and gives you both:

- new torrents download to an **SSD staging area**, never using more than the space you allow;
- each file, once complete, is copied to the **RAID in one sequential write**, checked, and
  the SSD space is freed for the next file;
- the torrent **keeps seeding the whole time**, and once every file is on the RAID it is handed
  back to qBittorrent as a perfectly ordinary torrent at its original save path.

It talks to qBittorrent only through the WebUI API, so **Sonarr, Radarr and friends keep
talking to a normal qBittorrent** and need no changes.

> Status: working and tested against qBittorrent 5.3.1 (libtorrent 2.1.3), but young.
> Read [Limits](#limits-and-known-issues) before trusting it with anything you cannot
> download again.

---

## How it works

```
  torrent added            files admitted          file complete          all files on RAID
 (stops on metadata) ──▶  while they fit the  ──▶  copied to RAID,   ──▶  qBit pointed at the
  taken over, all files    SSD quota, oldest        verified, SSD copy     RAID folder, rechecked,
  set to "do not           torrent first            swapped for a          priorities, category
  download"                                         symlink                and ATM restored
```

1. **Intake.** qBittorrent stops each new torrent as soon as its file list is known (the
   *Torrent stop condition* setting). tiered-qbit remembers where the torrent was meant to go
   (its save path, category and Automatic Torrent Management), sets every file to *Do not
   download*, and moves the empty torrent to its own folder on the SSD.
2. **Quota queue.** Files are switched back on, oldest torrent first, as long as everything on
   the SSD stays within `TIERED_SSD_QUOTA_BYTES`. A file bigger than the whole quota either
   makes its torrent skip the SSD entirely (`direct`, the default) or is held back (`hold`).
3. **Move.** A finished file is copied to its final place on the RAID (one file at a time by
   default, which SMR drives like), flushed to disk and checked with a BLAKE2b hash. Then the
   SSD file is atomically replaced by a symlink to the RAID copy. qBittorrent never notices:
   it keeps seeding through the link, no stop, no lost peers. The SSD space is free again and
   the next files start.
4. **Hand-back.** When the last file is on the RAID, the torrent is pointed at the RAID folder
   (the files are already there, nothing is copied), rechecked, and its file priorities,
   category and ATM setting are restored. From then on it is a plain qBittorrent torrent and
   tiered-qbit leaves it alone.

Along the way:

- **Hidden from Sonarr/Radarr while staged.** A staged torrent sits in the `tiered-staging`
  category, so the ARR apps don't try to import half-moved files. It gets its own category
  back at hand-back, and the ARR apps see a completed download in the usual place.
- **Deleting follows you.** Remove a staged torrent *with its files* and the RAID copies
  tiered-qbit made are removed too (only those, and only if unchanged). Remove it *without*
  its files and they stay.
- **Your stops are respected.** Stop a torrent in qBittorrent and it stays stopped. The
  service only starts torrents it stopped itself.
- **Crash-safe.** Every step is recorded in a small SQLite database before it happens, and
  each step of a move can be recognised from the filesystem after a crash or power cut. The
  only copy of a file is never deleted before a verified copy exists.

## Quick start (Docker Compose)

You need Linux with Docker, qBittorrent 4.5 or newer (tested: 5.3.1) in Docker, an SSD
folder for staging and your RAID folder.

**The one rule:** both containers must see the disks at the **same paths**. tiered-qbit
creates symlinks that qBittorrent follows, so `/data/raid/...` must mean the same thing in
both containers.

```yaml
services:
  qbittorrent:
    image: lscr.io/linuxserver/qbittorrent:5.3.1
    environment:
      - PUID=1000
      - PGID=1000
      - WEBUI_PORT=8080
    volumes:
      - ./qbittorrent/config:/config
      - /mnt/ssd/qbt-staging:/data/ssd        # SSD: downloads in progress only
      - /mnt/raid:/data/raid                  # RAID: finished downloads and your library
      - tiered-webui:/tiered-webui:ro         # optional: "Overall Progress" column
    ports:
      - "8080:8080"
      - "6881:6881"
      - "6881:6881/udp"
    restart: unless-stopped

  tiered-qbit:
    image: ghcr.io/cdr-0000/qbittorrent-tiered-storage-service:latest
    depends_on: [qbittorrent]
    environment:
      - PUID=1000                             # same user as qBittorrent's files
      - PGID=1000
      - TIERED_QBIT_URL=http://qbittorrent:8080
      - TIERED_QBIT_USERNAME=admin
      - TIERED_QBIT_PASSWORD=change-me
      - TIERED_SSD_STAGING_PATH=/data/ssd/staging
      - TIERED_SSD_QUOTA_BYTES=400GiB         # leave headroom below the SSD's real size
    volumes:
      - ./tiered-qbit/config:/config          # state database (+ optional config.yaml)
      - /mnt/ssd/qbt-staging:/data/ssd
      - /mnt/raid:/data/raid
      - tiered-webui:/webui                   # optional: the patched WebUI is copied here
    restart: unless-stopped

volumes:
  tiered-webui:
```

A fuller, commented version is in [`docker/docker-compose.example.yml`](docker/docker-compose.example.yml).

### qBittorrent settings

In qBittorrent's WebUI, under **Options**:

| Where | Setting | Value | Why |
|---|---|---|---|
| Downloads → When adding a torrent | Torrent stop condition | **Metadata received** | new torrents wait for tiered-qbit instead of writing to the RAID at once |
| Downloads | Keep incomplete torrents in | **off** | otherwise downloads go to that folder, not the SSD |
| Downloads | Default Save Path, category paths | **on the RAID**, e.g. `/data/raid/downloads` | that is where finished files end up |
| Categories (right-click → Edit category) | incomplete save path | **empty** | same reason, per category |
| Advanced | Disk IO type | **POSIX-compliant** (recommended) | the configuration the full test suite runs on |
| BitTorrent → Torrent Queueing | Maximum active torrents | comfortably above *Maximum active downloads* | the total includes seeding torrents; files switched on for a torrent qBittorrent keeps queued hold SSD space |

tiered-qbit checks the first two when it starts and logs a warning for each one that is
wrong. With `TIERED_APPLY_QBIT_PREFS=true` it sets the stop condition itself.

### Adding it to an existing qBittorrent, step by step

Torrents that are already in qBittorrent when tiered-qbit first starts, finished or still
downloading, are **left alone**: only torrents added afterwards go through the SSD. Your
existing library is never touched.

1. *(Optional)* Set **Disk IO type** to POSIX-compliant and restart qBittorrent. Nothing
   else changes for your downloads.
2. Create the SSD staging folder, owned by the same user and group as qBittorrent's files
   (`PUID`/`PGID`), e.g. `sudo mkdir -p /mnt/ssd/qbt-staging && sudo chown 1000:1000 /mnt/ssd/qbt-staging`.
   It must **not** be inside the RAID folder.
3. Add the staging mount to qBittorrent and add the tiered-qbit service (as in the example
   above), with the same `PUID`, `PGID` and `UMASK` as qBittorrent.
4. **Right before you start it**, set the **Torrent stop condition** to *Metadata received*.
   (Not earlier: from then on every new torrent waits for tiered-qbit to start it, so
   without tiered-qbit running, new downloads would just sit there stopped.)
5. Start the stack, and watch the log:

   ```
   docker compose up -d
   docker compose logs -f tiered-qbit
   ```

   On the first start it reports how many existing torrents it left alone and warns about
   any qBittorrent setting from the table above that is wrong.
6. *(Optional)* Switch on the [Overall Progress column](#optional-the-overall-progress-column).

To stop using it, set the stop condition back to *None* and stop the container. Torrents
that are still staged are best finished first (or removed); finished ones are already plain
qBittorrent torrents.

### Day-to-day use

Use Sonarr, Radarr and qBittorrent as before: searching, grabbing and importing all work the
same, and torrents you add to qBittorrent by hand go through the SSD too. What looks
different:

- **The ARR queue looks empty while a torrent downloads.** It sits in the `tiered-staging`
  category, which the ARR apps don't watch, until every file is on the RAID and it is handed
  back. Then it shows up as completed and is imported. Follow its progress in qBittorrent.
- **qBittorrent's Progress bar jumps around** on big torrents, because only some files are
  switched on at a time. The [Overall Progress column](#optional-the-overall-progress-column)
  shows the real total.
- **Files bigger than the quota** download straight to their final folder, as without
  tiered-qbit (with the default `TIERED_OVERSIZE_POLICY=direct`).

While a torrent is in `tiered-staging`, **don't**:

- change its category or save location by hand;
- turn Automatic Torrent Management back on for it.

Both would move its files behind tiered-qbit's back. Stopping it is fine (it stays stopped
until you start it), and so is removing it: removed *with* its files, the copies already moved
to the RAID are cleaned up too.

### Optional: the "Overall Progress" column

qBittorrent's *Progress* bar only counts the files that are switched on. While tiered-qbit
feeds a big torrent through the SSD a few files at a time, that bar jumps between 100% and
much lower numbers. The image includes a copy of qBittorrent's own WebUI with one extra
column, **Overall Progress**: the share of the *whole* torrent that is done.

1. Mount the `tiered-webui` volume as in the example above.
2. After tiered-qbit has started once (it fills the volume when it starts), in qBittorrent:
   **Options → WebUI → Use alternative WebUI**, files location `/tiered-webui`.
3. Right-click any column header and tick **Overall Progress** (it is listed right under
   *Progress*).

Not in the list? Then the browser is still on the built-in WebUI: check that *Use
alternative WebUI* is ticked and saved, then reload the page with Ctrl+F5 (the old WebUI may
be cached). `docker exec qbittorrent ls /tiered-webui` should show `private` and `public`.

The WebUI is built from qBittorrent 5.3.1. For another qBittorrent version, build the image
with `--build-arg QBT_WEBUI_TAG=release-x.y.z` so the WebUI matches.

## Configuration

Every setting can be given as an environment variable `TIERED_<NAME>` or in a YAML file
(`/config/config.yaml` is read automatically; see [`config.example.yaml`](config.example.yaml)).
Environment variables win. Sizes accept `400GiB`, `1.5TB`, `500MB` or plain bytes.

| Setting | Default | What it does |
|---|---|---|
| `TIERED_QBIT_URL` | `http://localhost:8080` | qBittorrent WebUI address |
| `TIERED_QBIT_USERNAME` | `admin` | WebUI user |
| `TIERED_QBIT_PASSWORD` | | WebUI password |
| `TIERED_QBIT_VERIFY_TLS` | `true` | check the certificate on `https://` WebUIs |
| `TIERED_SSD_STAGING_PATH` | **required** | staging folder on the SSD, as qBittorrent sees it |
| `TIERED_SSD_QUOTA_BYTES` | **required** | most SSD space the service may use |
| `TIERED_OVERSIZE_POLICY` | `direct` | file bigger than the quota: `direct` = whole torrent downloads straight to its final path; `hold` = that file stays off, with a warning |
| `TIERED_MAX_CONCURRENT_MOVES` | `1` | copies to the RAID at once; keep 1 for SMR drives |
| `TIERED_MOVE_BANDWIDTH_BYTES` | unlimited | cap per copy, in bytes per second (e.g. `150MB`) |
| `TIERED_HIDE_FROM_ARR` | `true` | put staged torrents in the staging category |
| `TIERED_STAGING_CATEGORY` | `tiered-staging` | that category's name |
| `TIERED_DELETE_RAID_ON_TORRENT_DELETE` | `mirror` | `mirror`: a staged torrent deleted with its files loses the RAID copies too; `never`: they always stay |
| `TIERED_FINALIZE_ENABLED` | `true` | hand finished torrents back at their RAID path (off: they keep seeding through symlinks) |
| `TIERED_APPLY_QBIT_PREFS` | `false` | set qBittorrent's stop condition at startup instead of only warning |
| `TIERED_QBIT_PATH_MAP` | none | only if the service sees the disks at other paths than qBittorrent, e.g. `{"/data": "/mnt/data"}` |
| `TIERED_RAID_PATH_MAP` | none | only if finished files should live elsewhere than the torrent's save path, e.g. `{"/data/torrents": "/data/raid/torrents"}` |
| `TIERED_POLL_INTERVAL_SECONDS` | `10` | how often qBittorrent is checked |
| `TIERED_LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING`, ... |
| `PUID` / `PGID` | `1000` | user and group the service runs as; match qBittorrent's |
| `UMASK` | `022` | permissions of the files it creates |

The container has a health check: it reports unhealthy if the service has not completed a
step for a while.

## Limits and known issues

- **Tested with qBittorrent 5.3.1 / libtorrent 2.1.3** on Linux, POSIX and memory-mapped
  disk IO. Other versions will most likely work but are untested.
- **Linux only.** Symlinks and file locking are used; the Windows qBittorrent app is not
  supported.
- **One tiered-qbit per qBittorrent.** It manages every new torrent in that qBittorrent.
- **The quota is the service's accounting**, not a hard limit on the disk. It includes a
  margin for pieces that straddle two files, but leave some free space on the SSD.
- **Small torrents with huge pieces** can wait a little longer: a file is only switched on
  once the neighbouring file it shares a piece with has finished (qBittorrent errors out
  otherwise).
- **qBittorrent's queue** still applies. If files are switched on for a torrent that
  qBittorrent keeps queued, that SSD space waits until the torrent gets a slot.
- **If you stop a torrent within a second or two of the service starting it**, the service
  may take your stop for qBittorrent lagging behind and stop and start it once more.
- **Sonarr/Radarr**: hiding staged torrents and the hand-back were tested with Sonarr 4. An
  actual import of real media files after hand-back has not been tested yet.
- The state database has no migrations yet: after an upgrade that changes it, the service
  tells you to delete it (finish or remove staged torrents first).

## Development

The service is plain Python 3.12+ (`src/tiered_qbit/`). `testenv/` starts two throwaway
qBittorrent containers, one under test and one seeding generated test torrents to it, and
`tests/` holds unit tests (no containers needed) and end-to-end tests against those
containers:

```bash
python3 -m venv .venv && .venv/bin/pip install -e ".[dev]"
.venv/bin/pytest tests/unit                       # seconds, no containers

cd testenv && cp .env.example .env && docker compose up -d && cd ..
.venv/bin/python testenv/bootstrap.py             # sets passwords and test settings
.venv/bin/pytest tests/integration                # about 10 minutes
testenv/run-service.sh                            # run the service against the test qBit
```

`webui/build.sh` builds the patched WebUI on its own; `webui/overall-progress.patch` is the
whole change to qBittorrent's WebUI.

## Credits

Designed and tested by **CoDrift**, built together with **Claude** (Anthropic's AI model,
working in Claude Code), which wrote the code and tests, and ran the experiments behind
decisions like swapping files without stopping the torrent.

## Licence

[GPL-3.0](LICENSE). The bundled WebUI is qBittorrent's own WebUI with a small change
(`webui/overall-progress.patch`), and stays under qBittorrent's GPL licence; its licence
files and a note of the change ship with it.
