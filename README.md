# FrameIT — Home Assistant Integration

Controls and monitors [FrameIT](https://github.com/your-repo/frameit) digital
photo-frame kiosks from Home Assistant.

## Features

Each registered FrameIT frame appears as a **device** in Home Assistant with
the following entities:

| Entity | Type | Description |
|--------|------|-------------|
| Display | Switch | Turn the monitor on/off via DPMS (requires agent) |
| Next | Button | Advance to the next poster or trailer |
| Refresh | Button | Reload the frame's browser |
| Reboot | Button | Reboot the Raspberry Pi (requires agent) |
| Content Mode | Select | Switch between `pool` and `pinned` mode |
| Now Playing | Switch | Show what the now-playing source is playing on this frame |
| CPU | Sensor | CPU usage % (requires agent) |
| RAM | Sensor | RAM usage % (requires agent) |
| Disk | Sensor | Disk usage % (requires agent) |
| CPU Temperature | Sensor | CPU temp in °C (requires agent, Pi only) |

> **"Requires agent"** means the FrameIT agent must be installed and registered
> on the Raspberry Pi. Frames accessed only via the browser (no agent) still
> get Next, Refresh, Content Mode, and Now Playing.

## Now playing

The integration can mirror what a media player is playing onto your frames:
Home Assistant posts the state, the title and the artwork to the FrameIT
server, and the server shows it on every frame whose **Now Playing** switch is
on. One source player feeds all of them.

Films and television are the main case; music works too.

| Playing | Shown on the frame |
|---------|--------------------|
| A television episode | The **series** name |
| A film | The film title |
| A track | The track title |
| Anything else | Whatever title the player reports |

Episode numbers are deliberately left off: a frame showing *Breaking Bad*
right through a run of episodes reads better than one that changes to
*S05E14* every forty minutes.

The frame's bottom banner is a fixed **Now Playing** label. It used to show
the source app, but not every integration publishes one — Home Assistant's
Plex `media_player` has no `app_name` attribute at all — so on those sources
the banner was simply blank. The app name is still sent to the server and
stored; it just no longer decides what the frame reads.

### When there is no artwork

Not every player publishes a cover. YouTube through an Apple TV is the clearest
case: Home Assistant's `apple_tv` integration publishes no `entity_picture` for
it, because pyatv has none to offer. That is an upstream limitation, not
something this integration can work around.

What it does instead is tell the server explicitly that this item has no art,
so the server drops whatever it was holding and the frame draws a placeholder
under the title. Without that signal the *previous* item's cover stayed on the
wall behind the new title, which read as the wrong thing playing.

The signal is only ever sent when the item itself changes. Heartbeats and
pause/resume reposts of something already on the wall deliberately say nothing
about the artwork, so a cover that is still valid never blinks off.

Two log lines are worth knowing about, both at default log levels:

- **Info**, once per title: a player is publishing no artwork at all and the
  frame will show a placeholder.
- **Warning**, once per URL: an artwork download came back with a non-200
  status. A repeatedly failing URL is logged once, not once per heartbeat.

Which title you get depends on what your player actually publishes, and players
vary a lot. A series name is used whenever `media_series_title` is set. Some
streaming apps — Netflix through an Apple TV, for instance — publish only a
plain title with no series fields at all; that title is then shown as-is
rather than being taken apart to guess a series name out of it.

To set it up:

1. On the FrameIT server, **Settings → Now Playing**, or via the integration:
   **Settings → Devices & Services → FrameIT → Configure**, tick
   **Generate a new token** and submit. The token is stored in the config
   entry — the server shows it only once, so generating a new one invalidates
   whatever was in use before.
2. In the same options dialog, choose the **Media player** to mirror.
3. Turn on the **Now Playing** switch for each frame that should show it.

Leaving the media player blank turns reporting off.

Two details worth knowing:

- Nothing is re-sent for a position tick — only an actual state or metadata
  change posts, so playing something does not hammer the server. A new episode
  of the same series does count as a change, even though the banner reads the
  same, because the artwork behind it is different.
- While something is playing the integration re-posts on a heartbeat at half
  the server's `now_playing_stale_seconds` (120 s by default, so every 60 s).
  The server treats art older than that window as cleared, which is what makes
  a frame fall back to its normal rotation when Home Assistant stops reporting.

## FrameIT v1 and v2

The integration works with both versions of the FrameIT server. v2 is signed in
to with an **API token**, v1 with the admin username and password.

### When you upgrade the server to v2

v2 doesn't accept the username and password any more, so the integration stops
working until it has a token. Home Assistant then shows a repair issue,
**FrameIT needs an API token**:

1. In the FrameIT admin UI, open **Settings → API tokens** and create a token.
   It is shown only once.
2. In Home Assistant, open **Settings → Devices & Services → FrameIT →
   Configure**, paste it into **New API token** and submit.

Devices, entities and the now-playing settings are kept. The stored username and
password are deleted. What is different with v2:

- The entities that require the agent are unavailable until the v2 installer has
  run on the frame's Pi. They come back by themselves, as long as you use
  **Re-enroll this frame**: **Add frame** makes a new frame, and so a new device.
- The **IP Address** sensor is removed. v2 doesn't track addresses.
- **Online agents** counts the agents that are connected. With v1 it counts all
  that were ever registered.

The token has full admin rights on the FrameIT server, and Home Assistant stores
it as it does other credentials: unencrypted, in its configuration directory and
its backups. To replace a revoked token, do step 2 again with a new one.

If you go back to a v1 server, delete the integration and add it again.

## Upgrading from 1.x

Version 2.0.0 is a breaking change. In 1.x the integration faked now-playing by
uploading album art as a poster and pinning it to a frame. The server now owns
this properly, so:

- The **now-playing** option is gone from the Content Mode select. Content
  Mode is `pool` or `pinned`, matching the server. Any automation selecting
  `now-playing` needs updating to the Now Playing switch instead.
- The per-frame **Now Playing Source** text entities are gone. The source is
  now one media player set in the integration options, and the token is stored
  there too rather than in an entity anyone can read off a dashboard.
- On first start, the posters 1.x left behind in your library are deleted
  automatically.

## Installation

### Via HACS (recommended)

1. In HACS → **Integrations** → ⋮ → **Custom repositories**
2. Add the URL of this repo, category **Integration**
3. Search for **FrameIT** and install
4. Restart Home Assistant

### Manual

Copy `custom_components/frameit/` into your
`<config>/custom_components/` directory, then restart Home Assistant.

## Running the tests

The test suite runs on **Python 3.14.2 or newer**, against the Home Assistant
release pinned in `requirements_test.txt`. The Home Assistant pytest plugin is
installed separately, without its dependencies, because it pins an older
Home Assistant of its own:

```sh
pip install -r requirements_test.txt
pip install --no-deps -r requirements_phacc.txt
pytest tests/
```

## Configuration

1. **Settings → Devices & Services → Add Integration → FrameIT**
2. Enter your FrameIT server URL (e.g. `http://192.168.1.10:5000`)
3. For FrameIT v2, enter an API token, created in the FrameIT admin UI under
   **Settings → API tokens**. For FrameIT v1, enter your admin username and
   password instead.

## Automations

Example: turn the living-room display off at midnight and back on at 8 am.

```yaml
automation:
  - alias: "FrameIT display off at midnight"
    trigger:
      platform: time
      at: "00:00:00"
    action:
      service: switch.turn_off
      target:
        entity_id: switch.living_room_display

  - alias: "FrameIT display on at 8am"
    trigger:
      platform: time
      at: "08:00:00"
    action:
      service: switch.turn_on
      target:
        entity_id: switch.living_room_display
```

Example: advance to the next poster when a movie night scene is activated.

```yaml
automation:
  - alias: "FrameIT next on movie night"
    trigger:
      platform: state
      entity_id: input_select.scene
      to: "Movie Night"
    action:
      service: button.press
      target:
        entity_id: button.living_room_next
```
