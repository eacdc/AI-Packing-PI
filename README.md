# Book Inspector

Two Raspberry Pi stations that share one codebase.

| Station | Config | What it checks |
|---|---|---|
| **Conveyor** | `config.yaml` | Every book on the conveyor is photographed when the photo sensor sees it. A **different title** in the running lot raises an alert. **Without cover** mode photographs the first page after the cover; **with cover** mode photographs the front cover. |
| **Packing** | `config.packing.yaml` | The **box label** must be in the job's label list from the ERP. The **books put in the box** must be that label's titles and quantities. |

## Conveyor station

### Wiring the sensor (Autonics BJ, PNP, 24 V)

Never connect the sensor's black wire to the Pi. The PC817 optocoupler keeps the 24 V side and the Pi side apart.

| From | To |
|---|---|
| Sensor brown | +24 V |
| Sensor blue | 0 V of the 24 V supply |
| Sensor black (output) | Optocoupler IN1 |
| Optocoupler G next to IN1 | 0 V of the 24 V supply |
| Optocoupler V1 | Pi GPIO17 (pin 11) |
| Optocoupler G next to V1 | Pi GND (pin 9) |

The optocoupler board (HY-M154, PC817) needs no VCC wire: the Pi's internal pull-up holds GPIO17 high, and the board pulls it low while a book is in front of the sensor. Pin 9 is used for GND because the touchscreen may take its power from pins 4 and 6.

Before connecting the Pi:
1. Power the sensor and measure IN1→G with the multimeter on DC volts. Expect about 23.5 V with a book in front and 0 V without; the channel's LED lights with the book.
2. Remove the channel's red jumper. It joins the input G to the output G, which would join the 24 V supply's 0 V to the Pi GND. With the power off, beep mode between the two G screws must stay silent.
3. Measure V1→G (output side) on the 20 kΩ range: a few kΩ with a book, "1" (open) without.

**The 15 mm gap:** mount the sensor close to the books (30–50 mm), with nothing shiny behind the gap, so it switches off cleanly in every gap. Set sensitivity with `scripts/bench_sensor.py` running. If the sensor ever sees two books as one, the app raises a "No gap between books" alert.

### Divert signal (books for the other conveyor)

The Pi gives **one pulse for every book that is not certainly good**. The line's own controller (PLC) opens the other route for that book and its neighbours: 2 before, the book itself, 2 after.

| From | To |
|---|---|
| Pi GPIO22 (pin 15) | Input of a relay or optocoupler module that switches on 3.3 V |
| Pi GND (pin 14) | GND of that module |
| Contact of the module | Input of the PLC |

Never connect the PLC, or 24 V, to the Pi itself.

- **When:** exactly `divert.delay_ms` (1000 ms, Settings → **Divert signal after sensor**) after the book reached the sensor. The pulse lasts `divert.pulse_ms` (200 ms).
- **For which books:** Different book, Not fully seen, every touching book after the first (they are not photographed), and a book whose photo was lost. Not while the first 5 books are being learned.
- **For the PLC:** with *T* = travel time from the sensor to the diverter and *P* = time from book to book, open at *T* − 2*P* − delay after the pulse and close at *T* + 2*P* − delay, with half a book of margin on both sides. *T* must therefore be longer than 2.5 *P* + the delay + the time the diverter needs to move. A second pulse while the route is open must extend it. Counting time only works at a steady belt speed; if the belt stops or changes speed, use an encoder or a second sensor at the diverter.
- **"divert signal N ms late"** in an alert means that the check took longer than the delay: raise the delay by more than that, and tell whoever set the PLC.
- **Test:** stop the lot, then Settings → **Test divert** turns the output on for 5 seconds.

### Speed (5000–6000 books per hour)

| | Value |
|---|---|
| Time per book | 600 ms |
| Gap passes the sensor in | about 30–40 ms |
| Sensor response | about 1 ms |
| Camera | 120 fps, so the photo is at most 8 ms late |
| Exposure | 400 µs, so the book moves under 0.2 mm during the photo |
| Comparison | about 50 ms per book on a PC; measure it on the Pi (the screen shows ms per book) |

### Daily use

0. **Online or Offline:** asked each time the station starts. **Online** finds jobs (and, at packing, box labels) in the ERP and needs internet. **Offline** uses no internet: the conveyor needs no job number (tap **Start lot**, then **Start**), and Find searches the jobs this station ran before. Offline, the packing station can only pack jobs whose label list it loaded online before. Tap Online / Offline at the top of the screen to change it. Checking books works the same in both.
   - **Minimize** (top right) hides the screen to use the desktop; the station keeps checking books. Bring it back from the taskbar, or the Raspberry menu → Accessories → **Book Inspector**.
1. **Start lot:** choose Without cover / With cover, type part of the job number on the keypad, tap **Find**, pick the job, and tap **Start**.
   - **Offline:** choose Without cover / With cover and tap **Start**. The lot is named by its date and time and learns its book from the first 5 books. Nothing tells the station which title it should be, so look at the reference photo yourself. To go on with the same book as an earlier lot, tap that lot in the list first; its photos are used again.
2. **New job:** the first 5 books teach the title, so they must be good books of that job. Their photos are saved and reused the next time the same job runs in the same mode.
3. **Different book:** the screen turns red and shows the odd book next to the reference. The book gets a divert signal.
   - The **buzzer** beeps for 3 seconds (`alarm.alert_seconds`) and the alert closes by itself; **OK, checked** closes it sooner. Books keep being checked all the time. Settings → **Test buzzer** turns the output on for 5 seconds.
   - Only the book is compared, not the belt or things beside it, so a book that lies a little further on still passes. This needs light paper on a darker belt; a dark cover is compared as a whole photo, as before.
   - **Not fully seen:** less than 80% of the book is in the photo, so it can't be checked. It is not counted as good and not called a different book, whatever its title. Every one beeps and gets a divert signal. The limits are `min_seen` and `partial_alert_after` in `config.yaml`.
   - **No gap between books:** the sensor stayed covered 1.5 times as long as one book usually takes (`sensor.gap_factor`). The station learns the usual time from the last books; for the first 5 it uses Settings → **Gap alarm after**.
   - **Sensor blocked:** covered for 3 seconds (`sensor.jam_ms`): a jam, or the belt stopped with a book in front of the sensor. It beeps until the sensor is clear or **OK, checked** is tapped.
   - **See the photos:** tap the **Alerts** or **Not fully seen** counter to list its photos for this lot. Tap a photo to enlarge it.
   - **One book, two signals:** the sensor can lose a book for a moment and see it again. After about 8 books the station knows the usual time between books. A signal much too soon is ignored; one that is a bit too soon is ignored if its photo shows a cut-off book, and checked like any other book if it shows a whole one. The limit is `sensor.second_signal` in `config.yaml` (0 = off).
   - **"photo taken N ms late"** in an alert means that the Pi was too busy to take the photo in time. Close other programs on it, such as a web browser.
4. **Re-teach:** use it when the reference was taught badly or the job's print changed.
5. **History:** shows every lot with its counts and alert photos.

## Packing station

### How it works

1. **Start packing:** pick the job on the keypad, as at the conveyor. The station loads **every packing-slip label of that job** from the ERP (`PackingSlipBarcodeEntry`), with every title in each box and its quantity per box.
   - Example: job J03704 has 426 labels, and each box holds 6 "Meus amigos" titles × 12 books.
2. **Show a box label to the camera.** The camera reads the barcode (no scanner).
   - If the label is not in the list: "Wrong box label".
   - If the box was already packed: "Box already done", with an **Open box again** button.
   - A label printed after the list was loaded is looked up in the ERP once.
3. **Pass each book under the camera** at the marked spot; the gate sensor takes the photo. The book is matched only against **this box's titles** and counted on screen.
4. **Alerts:**
   - **Wrong book?** The book is not one of this box's titles.
   - **Not sure** which of two titles: show the book again.
   - **Too many of one title.**
   - **No box open:** a book was shown before any label.
5. **Box complete** when every title reaches its quantity. Showing the next label while a box is short logs it as **short** and shows what is missing. **Boxes** lists complete and short boxes.

### Teaching titles at packing

Each title needs 3 reference photos from the packing camera. If a title has none, its row shows **Teach**: tap it, then pass 3 books of that title. They are counted into the box too.

Alternatively, set `packing.conveyor_url` to reuse the conveyor's **With cover** photos. Teaching at packing is more reliable, because the camera and light are different there.

### Hardware for packing (still to buy)

- A second Pi (Pi 4; a Pi 5 is about 2–3× faster for the title check)
- Raspberry Pi **Camera Module 3** (autofocus, 12 MP). A USB webcam also works: `camera.type: usb`.
- A second Autonics sensor plus optocoupler channel, mounted as a gate the books pass through
- An LED light and a screen

### Label reading

The barcode reader needs about **2 pixels per thinnest bar**. With a ~50 mm wide barcode at 2304 px across the view, show the label within roughly 30 cm of the camera.

### Speed

Checking one book against 6 titles took about 320 ms on a PC. Expect around 1 s on a Pi 4, which suits hand packing. The screen shows ms per book. If it is too slow, use a Pi 5.

## Setup on the Pi

1. Flash Raspberry Pi OS Bookworm 64-bit. Connect the camera ribbon and the touchscreen.
2. Get the code from GitHub (see "Updating the Pi" below for the read-only key), then run:
   - conveyor Pi: `bash scripts/install.sh`
   - packing Pi: `bash scripts/install.sh packing`
3. Edit `.env` and enter the **read-only** ERP login.
4. Reboot. The screen opens the station by itself. From the office, open `http://<pi-address>:8080`.

### Updating the Pi

The code lives in a private GitHub repository. Change it on the PC and push; the Pi pulls it.

**On the PC, after each change:**
```bash
git add -A
git commit -m "what changed"
git push
```

**On the Pi:** `bash scripts/update.sh`. It pulls the new code and restarts the station. It also tells you when to run `install.sh` again or to reboot for new screen pages.

**What an update never touches:** `.env` (ERP login), `data/` (photos, history, references, touchscreen settings) and `config.local.yaml`. Put settings that belong to this Pi only in `config.local.yaml`, for example:
```yaml
camera:
  rotate: 180
  crop: [100, 0, 1080, 800]
```
Don't edit `config.yaml` on the Pi: `update.sh` stops if it finds edited files.

**One-time setup on the Pi (read-only access to the repository):**
1. On the Pi: `ssh-keygen -t ed25519 -N "" -f ~/.ssh/id_ed25519`, then `cat ~/.ssh/id_ed25519.pub`.
2. On GitHub: repository → Settings → Deploy keys → Add deploy key. Paste the key and leave "Allow write access" off.
3. On the Pi: `git clone git@github.com:eacdc/AI-Packing-PI.git ~/book-inspector`.

For a Pi that already has a copied folder: move `.env` and `data/` into the cloned folder, and run `install.sh` from the clone so the service points there.

### First-time tuning (conveyor)

1. **Camera check:** run `python3 scripts/bench_camera.py --exposure 400 --gain 4`. It should report about 120 fps and a brightness of 80–200. If it's too dark, add light rather than raising the exposure.
2. **Sensor check:** stop the service (`sudo systemctl stop book-inspector`), then run `python3 scripts/bench_sensor.py` with the line running. Every book should print once, with gaps above 20 ms.
3. **On the screen:** Settings → Take test photo to aim and focus. Then run books and adjust **Photo delay after sensor** until the page is centred in "Last book".
4. If the photo includes belt edges or the machine frame, set `camera.crop` in `config.local.yaml`. If a fixed machine part still covers a corner, add it to `camera.ignore` (pixels of the photo before the crop). After a new crop, the next lot teaches its title again by itself. For example:
   ```yaml
   camera:
     crop: [330, 84, 950, 590]
     ignore: [[1130, 0, 150, 228]]
   ```

## Trials: record, then count false alarms and missed books

For test runs (at home or on the line), record every photo. Then replay the recording with any settings and count the mistakes, without running books again.

**1. Record.** Start the station with `--record`, or set `trial: {record: true}` in the config. The screen shows **● REC**. Each lot (or packing session) is saved to `data/trials/<date>_<job>_<mode>/`:

| File | Contents |
|---|---|
| `photos/000123.png` | Every book photo, lossless, named by the sensor count |
| `log.jsonl` | What the station decided for each photo; gap alarms, dropped photos, noise blips, labels, boxes |
| `refs/` | The reference photos each check used |
| `trial.json` | Job and the settings in use |

Size: about 0.7 MB per photo, so about 4 GB per hour at 6000 books/hr. Use a fast SD card or a USB drive. If the card can't keep up, photos are skipped (the report shows "Not saved"), and the station itself never slows down.

**2. Write the truth list.** Make a run sheet before the test (for example "odd books at 37, 81, 150"). Then put a `truth.txt` in the trial folder. The photo numbers are the file names in `photos/`.

```
odd: 37, 81, 150-152        # conveyor: books that are NOT the lot's title (all others are)
skip: 55                    # leave out: a hand in view, two books together...
J03698_26_27: 12, 40-51     # packing: the real title of these photos
odd: 300                    # packing: a book that is no title of its box
```

If there is no `truth.txt` yet, the replay writes `truth.draft.txt` from its own decisions. Check it against the report's contact sheet, correct it and save it as `truth.txt`. Mock trials write their own `truth.txt`.

**3. Replay** (faster on a PC: copy the trial folder over):

```bash
python scripts/replay.py data/trials/<folder>                     # the recorded settings: should match the live run
python scripts/replay.py "data/trials/*" --config config.yaml       # all trials, with this station's current settings
python scripts/replay.py <folder> --set matching.inlier_ratio=0.3
python scripts/replay.py <folder> --sweep matching.diff_min_patch=50,100,150,200,300
```

It prints:
- **Conveyor:** missed odd books, false alarms, odd books caught and good books passed.
- **Packing:** books counted as the wrong title, foreign books counted, good books rejected, foreign books caught and right titles.
- **Safety margins:**
  - how close the worst good book came to the limit, and how close the nearest odd book came;
  - the range of the changed-patch limit that makes no mistake on this recording;
  - which setting controls the limit right now (`diff_min_patch` or `diff_factor`);
  - for packing, the tightest win over the runner-up title.

`report/report.html` in the trial folder has:
- the counts, speed figures (books/hr, dropped photos, gap alarms, check time) and margins;
- every mistake, with its photo;
- a contact sheet of all photos. On the conveyor station the most different books come first, so the odd ones should all be at the top. On the packing station photos are grouped by the title chosen.

**How long a sweep takes:** sweeping a limit (`diff_factor`, `diff_min_patch`, `patch_factor`, `min_patch_gap`) takes seconds, because the scores are reused. Sweeping any other setting checks every photo again, using all CPU cores.

## Run on a PC without the Pi (mock mode)

```bash
pip install -r requirements.txt
python -m app --mock --config config.mock.yaml          # conveyor, http://localhost:8080
python -m app --mock --config config.mock-packing.yaml --port 8081   # packing
```

- **Mock conveyor:** runs at 6000 books/hr and sends a different book every 25th book.
- **Mock packer:** packs 8 boxes of 6 titles × 3. Box 2 is one book short, and box 3 gets a foreign book.

Add `--record` to either command to try the trial tools. Mock trials know which books were odd, so they write their own `truth.txt`.

Tests:
```bash
python tests/test_matcher.py
python tests/test_packing.py
python tests/test_trial.py
```

## Files

| File | What it does |
|---|---|
| `app/matcher.py` | Title check: ORB print points + changed-patch check, calibrated from the reference photos |
| `app/station.py` | Shared by both stations: sensor → photo on separate threads, so the camera never waits |
| `app/inspector.py`, `app/server.py`, `static/index.html`, `static/app.js` | Conveyor station |
| `app/packing.py`, `app/packing_server.py`, `static/packing.html`, `static/packing.js` | Packing station |
| `app/barcode.py` | Reads the Code 39 box label (zxing-cpp) |
| `app/erp.py` | Read-only IndusEnterprise (Kolkata) lookups: job search, a job's label list, one label's titles |
| `app/camera.py`, `app/trigger.py`, `app/alarm.py`, `app/divert.py` | Pi hardware (ribbon or USB camera, sensor input, optional buzzer, divert signal) |
| `app/store.py` | SQLite log, packed boxes, alert photos, reference photos (`data/`) |
| `app/trial.py`, `app/replay.py`, `scripts/replay.py` | Trial recording, and replay with scoring against a truth list |
| `scripts/install.sh`, `scripts/update.sh` | One-time Pi setup; pull the latest code and restart |

## Not done yet

- The buzzer itself: the output (GPIO27, pin 13, ground pin 14) is ready, but the buzzer needs a relay or transistor module between it and the pin. Pick it once the buzzer's voltage is known.
- The divert signal: the output (GPIO22, pin 15, ground pin 14) is ready, but it needs a relay or optocoupler module, and the PLC side is up to the line's engineer.
- Matching covered books against uncovered books.
- Nothing has run on the real Pi, cameras, sensor or books yet.
