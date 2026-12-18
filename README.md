# ISS Tracker

My phone tells me when the space station flies over me, then I go outside and wave.

This is the small Python tool that does it. It works out when the International Space Station will be in your sky, figures out which passes you can actually see, and sends a push to your phone a few minutes before.

The station is about 400 km up, moves at roughly 28,000 km/h, and goes around the Earth about every 93 minutes.

## Run it in 3 steps

1. Install it.

   ```
   git clone <this repo>
   cd iss-tracker
   pip install -r requirements.txt
   ```

2. Set up your phone. Install the free [ntfy app](https://ntfy.sh) (iOS or Android, no account needed) and subscribe to a topic name you make up. Use something long and random, like `iss-k3v9x2-ansh`. Anyone who knows the name can read it or post to it.

3. Tell it where you are and start it.

   ```
   cp config.example.json config.json    # then edit lat, lon, timezone, ntfy_topic
   python iss_tracker.py test-push       # your phone should buzz
   python iss_tracker.py passes          # see what is coming
   python iss_tracker.py watch           # leave this running, it pings you
   ```

West longitudes and south latitudes are negative. Fredericton is `45.96, -66.64`.

## What the output looks like

This is real output for Fredericton, NB, made from the ISS orbit data saved in `tests/fixtures/iss.tle` (dated 16 Dec 2026):

```
$ python iss_tracker.py passes --all        (first day of the list)
Date       Rise      Peak      Set         Max  Look (rise > peak > set)  Length   Visible
Fri Dec 18 3:03 AM   3:06 AM   3:10 AM      5°  SSE > SE > E              6m 41s   no  (too low)
Fri Dec 18 4:37 AM   4:42 AM   4:47 AM     38°  SW > SE > ENE             10m 36s  no  (ISS in Earth's shadow)
Fri Dec 18 6:13 AM   6:19 AM   6:24 AM     46°  W > NNW > ENE             10m 47s  YES (210s)
Fri Dec 18 7:51 AM   7:56 AM   8:01 AM     29°  WNW > N > ENE             10m 30s  no  (sky too bright)
Fri Dec 18 9:28 AM   9:33 AM   9:39 AM     54°  WNW > NNE > ESE           10m 47s  no  (sky too bright)
Fri Dec 18 11:05 AM  11:10 AM  11:15 AM    29°  WNW > SW > SSE            10m 20s  no  (sky too bright)
Fri Dec 18 12:43 PM  12:46 PM  12:48 PM     2°  W > SW > SSW              4m 59s   no  (too low)
```

And the push that lands on your phone:

```
ISS over you in 5 min
Rises 6:13 AM in the W, highest at 6:19 AM (46 deg up, look NNW), sets ENE
at 6:24 AM. About 11 min. You should be able to see it. Go outside and wave.
```

## Being honest about "passes over me"

"Over me" here means **above the horizon where you are**. The station almost never goes straight over your head. In the table above it got 46 degrees up, about halfway between the horizon and straight up. Some passes barely clear the trees.

You also cannot see most passes. Seven went over Fredericton that day and one was visible. To see it with your eyes, three things have to line up:

- It has to get at least 10 degrees above the horizon.
- Your sky has to be dark (the Sun at least 6 degrees below your horizon).
- The station has to still be in sunlight, because it does not glow on its own. You are seeing sunlight bounce off it.

That only happens **near dawn or dusk**. In the middle of the night the station is in Earth's shadow. In the day the sky is too bright. So you get a run of good evening or morning passes for a week or two, then nothing for a while. That is normal.

By default you only get pinged for the visible ones. Add `--all` (or `"visible_only": false`) if you want every pass.

When you do see it, it looks like a very bright star moving steadily across the sky with no blinking lights. It often fades out partway across. That is the moment it slides into Earth's shadow.

## Run it free in the cloud (no computer left on)

`watch` needs a computer that stays awake. If you do not have one, GitHub Actions can do the job for free:

1. Fork this repo (the workflow is in `.github/workflows/iss-tracker.yml`).
2. In your fork go to Settings > Secrets and variables > Actions. Add three **secrets**: `ISS_LAT`, `ISS_LON`, `NTFY_TOPIC`. Optionally add **variables** `ISS_TZ` (like `America/Moncton`), `ISS_MINUTES_BEFORE`, and `ISS_VISIBLE_ONLY` (`false` to get every pass).
3. Open the Actions tab, enable workflows, and run "ISS tracker" once by hand to check it works.

How this works: GitHub's cron is not punctual, runs can start many minutes late. So the workflow does not try to fire at the exact minute. It runs four times a day, works out the passes for the next 6 hour block, and hands each alert to ntfy with a delivery time. ntfy holds the message and sends it at the right minute.

Things to know:

- Keep your location and topic in secrets, not in the code. On a public repo everyone can read the code and the logs. The workflow only logs how many alerts it queued.
- If GitHub skips a run or starts it more than about 6 hours late, you miss the alerts for that block.
- Running the workflow by hand as well as on the timer can give you a duplicate alert.
- GitHub turns off scheduled workflows on a repo that has had no activity for 60 days. It emails you, and you can turn it back on.

## How it works

- **Where the station is.** [CelesTrak](https://celestrak.org) publishes the station's orbit as a "TLE", two lines of numbers that get updated several times a day. The tool downloads it (at most once every 6 hours) and feeds it to the standard SGP4 orbit model through the [Skyfield](https://rhodesmill.org/skyfield/) library.
- **When it passes.** Skyfield finds each time the station rises above your horizon, peaks, and sets.
- **Can you see it.** Every 10 seconds along the pass the tool checks the three rules above. The Sun's position comes from a short formula out of the Astronomical Almanac, good to about 0.01 degrees, so there is no big data file to download. Earth's shadow is treated as a simple cylinder.
- **The push.** One HTTP POST to `https://ntfy.sh/<your topic>` with the message as the body and the title in a header. See the [ntfy publish docs](https://docs.ntfy.sh/publish/).

## Settings

| config.json | flag | env var | default |
| --- | --- | --- | --- |
| `lat`, `lon` | `--lat`, `--lon` | `ISS_LAT`, `ISS_LON` | required |
| `ntfy_topic` | `--topic` | `NTFY_TOPIC` | required for pushes |
| `minutes_before` | `--minutes-before` | `ISS_MINUTES_BEFORE` | 5 |
| `visible_only` | `--all` / `--visible-only` | `ISS_VISIBLE_ONLY` | true |
| `timezone` | `--tz` | `ISS_TZ` | your computer's timezone |
| `elevation_m` | | | 0 |

Flags win over env vars, env vars win over the file.

## Tests

```
pip install pytest
pytest
```

The tests run offline. They use a saved real TLE and a fake ntfy, and check that the orbit comes out right (period about 93 minutes, height 400 to 445 km, speed about 27,600 km/h) and that the push request has the right shape.

## Limits

- Times are predictions. With a fresh TLE they are usually within a few seconds. The station fires its engines now and then to boost its orbit, and after that an old TLE can be off until the next update.
- "Visible" is geometry only. It knows nothing about clouds, city lights, hills, or the building next door.
- The shadow model is simple, so the exact second it fades out can be a little off.
- The darkness cutoff (Sun 6 degrees down) is a choice. A very bright pass can be seen in a slightly brighter sky, and a faint low one may need it darker.
- It does not predict how bright a pass will be.
- ntfy.sh is a free public service run by someone else. If it is down, no push. Topics have no password, so pick a name nobody will guess.
- It depends on CelesTrak being reachable. If a download fails it keeps using the last TLE it saved.

## License

MIT. See [LICENSE](LICENSE).
