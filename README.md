# Dahua VTO on Home Assistant

My personal Dahua VTO doorbell setup in Home Assistant, with no VTH or cloud dependency.

## Demos

### The card when the doorbell is ringing

https://github.com/user-attachments/assets/cef14806-f0c4-4c4b-a5e0-5cdcab07ff95

### The card when the doorbell is not ringing

https://github.com/user-attachments/assets/0cc0a9d8-984f-4946-a7a1-14fab96c9920

### The card in a tablet, combined with phone and TV notifications

The card on this demo is slighty outdated.

https://github.com/felipecrs/dahua-vto-on-home-assistant/assets/29582865/3aa5be77-995b-4858-91db-e60be104a70e

## Goals

- No cloud services (no Dahua app)
- No VTH (indoor station)
- No communication over SIP
- Use Home Assistant for notifications
- Use Home Assistant for 2-way audio communication (accepting the call, talking to the visitor)
- Use Frigate for object detection of the doorbell camera
- Use Frigate for recording of the doorbell camera

While my own setup is working fine, this guide is work in progress, but I plan to explain every bit of it (even if just to myself).

## Why not SIP?

I was using a fully SIP setup before, using Asterisk and the [SIP card](https://github.com/TECH7Fox/sip-hass-card). I decided to move away because:

1. Asterisk is too complicated to manage. I don't want to deal with it.
2. I could not find a nice way to make it beautiful in my dashboard. It always felt out of place.
3. Answering the doorbell when outside home would require to open UDP ports in my router, which I don't want to do.

## Caveats

The VTO needs a SIP number to call when someone rings it, and since I don't have a VTH, I'm using Asterisk fill that gap.

In this setup, Asterisk will also be used to trigger the automation in Home Assistant once someone rings the doorbell. You can use Dahua Integration's `binary_sensor.button_pressed` as well, but I found Asterisk to be both more reliable and more importantly: faster.

## Components

- Dahua VTO Doorbell [VTO2202F-P-S2](https://www.dahuasecurity.com/products/All-Products/Discontinued-Products/Video-Intercoms/VTO2202F-P-S2) (firmware V4.600.0000000.2.R.240802)
- Home Assistant (running through Home Assistant Operating System in this setup)
- [Dahua Home Assistant integration](https://github.com/rroller/dahua) to cancel the VTO call and to unlock the door
- [Asterisk add-on](https://github.com/TECH7Fox/asterisk-hass-addons) to receive the VTO call when someone rings it, and fire the Home Assistant automation
- [Frigate](https://github.com/blakeblackshear/frigate) for object detection and recording
- [go2rtc](https://github.com/AlexxIT/go2rtc) for 2-way audio communication, running inside Frigate in this example
- [Frigate Home Assistant integration](https://github.com/blakeblackshear/frigate-hass-integration), which allows the Advanced Camera Card to communicate with go2rtc within Frigate without needing external exposure of the go2rtc server
- [Advanced Camera Card](https://github.com/dermotduffy/advanced-camera-card) for 2-way audio communication within the Home Assistant dashboard
- [Fully Kiosk Browser](https://www.fully-kiosk.com/) on a tablet for the doorbell interface
- [Fully Kiosk Browser Home Assistant official integration](https://www.home-assistant.io/integrations/fully_kiosk/) to control the tablet from Home Assistant, like turning its screen on, navigating to the doorbell dashboard page, and ringing
- [Home Assistant companion app](https://companion.home-assistant.io), to receive notifications when someone rings the doorbell
- [Notifications for Android TV Home Assistant integration](https://www.home-assistant.io/integrations/nfandroidtv/), to receive notifications on my TVs when someone rings the doorbell

## How to

This is not a step-by-step guide. This is just a reference for the specific configurations of each of the components above to make it work like in the demo.

### Configuring Asterisk

You need to [install the Asterisk add-on](https://github.com/TECH7Fox/asterisk-hass-addons/blob/main/asterisk/DOCS.md) and then add a PJSIP extension for the VTO. Also, you need a number/extension for the VTO to call to. The VTO connect to Asterisk and when someone rings it, it will call Asterisk using that number/extension.

When Asterisk receives the call, it will fire the Home Assistant automation. This is done through a script that calls Home Assistant's REST API to turn the `input_boolean.doorbell_calling` on, which then triggers the automation that handles the doorbell ring.

The relevant Asterisk files, including the script mentioned above, can be found at [`asterisk`](./asterisk/).

In my case, these files are added to `/addon_configs/b35499aa_asterisk`. Don't forget to add execution permission to the script with `chmod +x /addon_configs/b35499aa_asterisk/perform_homeassistant_action.sh`, otherwise Asterisk will not be able to execute it.

### Configuring the VTO

The VTO SIP server configuration should be as following:

![VTO SIP server configuration](./vto/sip-server-configuration.png)

Also, this is how I configure my video stream in the VTO:

![VTO video configuration](./vto/video-configuration.png)

It works well for me. I use the sub stream to record in Frigate.

### Configuring Frigate

I am using Frigate 0.18. Beyond that, nothing outside of the usual. You can check the [Frigate docs](https://docs.frigate.video/).

The relevant section of my Frigate configuration file can be found [here](./frigate/config.yaml).

Make sure the [Frigate Home Assistant integration](https://docs.frigate.video/integrations/home-assistant) is also configured, it is needed for Advanced Camera Card.

> **Note**
> Support for making this work without Frigate is being tracked [here](https://github.com/dermotduffy/advanced-camera-card/issues/1984). It can already be done (Advanced Camera Card supports arbitrary go2rtc URLs), but you would need to protect and expose your go2rtc server to the world, which is not ideal.

### Configuring go2rtc

go2rtc runs inside Frigate 0.18 in this setup. The go2rtc configuration is part of the Frigate configuration itself. The important thing here is to use the [`fix_vto_codecs.sh`](./frigate/fix_vto_codecs.sh) script to `echo` your VTO RTSP URLs.

Before you deploy it, check that your VTO allows AAC on the main stream, because the script sets it: `curl --digest -u admin:pass 'http://192.168.1.40/cgi-bin/encode.cgi?action=getConfigCaps&channel=0'` should list `AAC` in the `MainFormat` `Audio.CompressionTypes` line. If it doesn't, set the main stream back to `G.711A` in `fix_vto_codecs.sh` and add `rtsp://127.0.0.1:8554/doorbell_hd?audio=aac` as the first source of `doorbell`, so browsers and Home Assistant's stream still get AAC. On such a VTO the script's single `setConfig` request (it sets both streams) most likely fails, so `echo:` returns nothing and both doorbell streams drop.

In my case, I added such script to `/addon_configs/ccab4aaf_frigate-beta/fix_vto_codecs.sh`. Make sure it has execution permission with `chmod +x /addon_configs/ccab4aaf_frigate-beta/fix_vto_codecs.sh`, otherwise go2rtc will not be able to execute it.

The setup needs go2rtc 1.11.0 or later. The script sets AAC audio on both VTO streams, and go2rtc 1.11.0 converts it to G.722 for WebRTC viewers and converts the browser's microphone for the VTO speaker.

Frigate 0.18.4 bundles go2rtc 1.9.14, so run a newer one yourself: download [`go2rtc_linux_amd64`](https://github.com/AlexxIT/go2rtc/releases/tag/v1.11.0) (or `go2rtc_linux_arm64`, to match your CPU) to `/addon_configs/ccab4aaf_frigate-beta/go2rtc` (`go2rtc` in the `/config` volume with Docker), make it executable with `chmod +x /addon_configs/ccab4aaf_frigate-beta/go2rtc`, and restart Frigate. Frigate runs `/config/go2rtc` instead of its own copy when that file is executable, and logs a warning saying so. Delete it once Frigate ships go2rtc 1.11.0 or later.

> [!IMPORTANT]
> Frigate 0.16.4 and later disable go2rtc's `echo:` source unless you allow it. In the Frigate app, turn on the `go2rtc_allow_arbitrary_exec` option in its configuration tab (enable "Show unused optional configuration options" to see it). With Docker, set the `GO2RTC_ALLOW_ARBITRARY_EXEC=true` environment variable. Without it, Frigate drops the doorbell streams. See [Frigate's docs](https://docs.frigate.video/configuration/restream/#security-restricted-stream-sources).
>
> This lets anyone who can reach go2rtc's API run commands inside the Frigate container, which can read your Frigate and Home Assistant configuration. A native Dahua source in go2rtc ([AlexxIT/go2rtc#52](https://github.com/AlexxIT/go2rtc/issues/52)) would remove the need for it.

> [!NOTE]
> The script provides a `--https` flag in case your VTO has HTTPS enabled. Mine doesn't.

> [!IMPORTANT]
> Some VTOs like VTO2211G-WP did not support PCMA with 16000Hz (which yields better audio quality). If yours does not support AAC with 16000Hz either, try changing to 8000Hz in the `fix_vto_codecs.sh`:
>
> ```diff
> - query+="&Encode[0].MainFormat[0].Audio.Frequency=16000"
> + query+="&Encode[0].MainFormat[0].Audio.Frequency=8000"
> ```

### Configuring the Advanced Camera Card

The code for my dashboard with the Advanced Camera Card configured can be found [here](./home-assistant/dashboards/doorbell.yaml).

It needs Advanced Camera Card 8 or later, which added the call button used to answer and hang up.

It is a [sections view](https://www.home-assistant.io/dashboards/sections/) with two columns, so no custom layout card is needed. The card takes 18 of the section's 24 grid columns (about 770 px in a desktop browser), because a full-width video can push the gate buttons below the fold. Sections can't center a card narrower than their section, so it sits at the left edge of the centered block (about 130 px left of the page centre in my browser), and its width doesn't grow with the window. Both are known limits with open requests: [centering a narrower card](https://github.com/home-assistant/frontend/discussions/22750) and [a per-view column width](https://github.com/orgs/home-assistant/discussions/6012). I have not tried the sections layout on a phone or tablet yet.

On landscape touch screens with an aspect ratio from 1.68 to 1.88 (16:9 is 1.78), such as a 1024x600 wall tablet, the picture is stretched to fill the screen and the menu overlays it. Fully has no sidebar or header, so the distortion stays within about 6%. Desktop windows are left out because a media query can't tell whether the Home Assistant sidebar is expanded. Other screens keep the default `contain`.

> [!IMPORTANT]
> It is mandatory that you access your Home Assistant through HTTPS for microphone to work. This is a browser restriction for allowing websites to use your microphone.

### Configuring Fully Kiosk Browser

My [Fully Kiosk Browser](https://www.fully-kiosk.com) `settings.json` can be found [here](./fully-kiosk-browser/fully-settings.json). It only lists the settings that every tablet shares and that differ from Fully's defaults. Do not forget to have the [Fully Kiosk Browser official Home Assistant integration](https://www.home-assistant.io/integrations/fully_kiosk) configured, since it is used in the automations.

[`sync_settings.py`](./fully-kiosk-browser/sync_settings.py) keeps a tablet in step with the file over Fully's [REST API](https://www.fully-kiosk.com/docs/en/api/rest) on port 2323, with [python-fullykiosk](https://github.com/cgarwood/python-fullykiosk), the library Home Assistant's Fully integration uses. Put the tablet on Wi-Fi, turn Remote Admin on in Fully with any password, install [uv](https://docs.astral.sh/uv/) (it fetches Python and the library by itself), and run:

```sh
uv run fully-kiosk-browser/sync_settings.py diff tablet.local
uv run fully-kiosk-browser/sync_settings.py apply tablet.local
uv run fully-kiosk-browser/sync_settings.py apply tablet.local --yes
uv run fully-kiosk-browser/sync_settings.py pull tablet.local
```

- `diff` lists the settings that differ on the tablet, and exits with 1 when any does.
- `apply` only shows what would change until you add `--yes`. Then it changes those settings and reads the tablet back to check them.
- `pull` copies the tablet's values into the shared file, for the settings it already lists. In your own file it only fills values you left empty (`""`), and `apply` never sends an empty one. To manage another setting, add its key and run `pull`.

Your own values go into `fully-kiosk-browser/fully-settings.local.json`, which git ignores, so `apply` can set up a whole tablet. Its settings win over the shared file, and their values are never printed. Keep only the lines you want:

```json
{
  "kioskPin": "<your PIN>",
  "remoteAdminPassword": "<the password the tablet will have>",
  "wifiSSID": "<your Wi-Fi name>",
  "wifiKey": "<your Wi-Fi password>",
  "startURL": "<your dashboard URL>"
}
```

The script connects with the `remoteAdminPassword` of that file, and asks for the tablet's current one when it doesn't have it yet. A credential is compared only when the tablet reports it, and is never copied by `pull`. A read-back that doesn't show it isn't a failure, but a refusal is. The tablet only reports an encrypted copy of the PIN, which comes out different even for the same PIN, so it can't be compared and every `apply --yes` sends it. Fully's docs say Remote Admin can't switch kiosk mode on or off, so turn it on at the tablet if `apply` reports `kioskMode` as still different. It is one file for every tablet, so change `deviceName` before each new tablet if you add it.

The public file may not list a PIN, password or other credential, and the script compares, changes and prints only what the two files list. Fully takes the password in the URL, so use this only on a network you trust, or put an HTTPS certificate that your computer trusts on the tablet and pass `https://tablet.local:2323`.

A few settings worth knowing about:

- On the tablet itself, open the Home Assistant profile, go to "This browser" and turn "Suspend background connections" off (older versions call it "Automatically close connection"). It is stored in the browser, so turning it off for the same user on another device does nothing. Together with `lazy_unload: [unselected]` in the dashboard, which keeps the stream loaded while the page is hidden, it cut the time from screen on to video from 12.7 s to under 5 s for me.
- `enablePullToRefresh` reloads the page when you pull it down. The dashboard has no dragging, but [Fully's docs](https://www.fully-kiosk.com/docs/en/configuration/web-browsing) warn that the option can misbehave on pages that need dragging.
- `preventSleepWhileScreenOff` keeps the CPU awake while the screen is off, for a reliable Remote Admin or Fully Cloud connection if the device runs on battery.
- `motionDetection` is on, but on a 1 GB Android Go tablet it made Fully crash on every screen wake, so turn it off on low-memory tablets. `apply` turns it back on unless the local file says `"motionDetection": false`.

### Configuring Home Assistant

Make sure to have the [Home Assistant Dahua integration](https://github.com/rroller/dahua) configured, which is used to cancel the VTO call and to unlock the door.

Then, pretty much everything is orchestrated through Home Assistant automations.

I left a reference of my automations [here](./home-assistant/automations/).

You can pick the ones you want, and then edit them to fit your needs.

The main one is [`doorbell-ringed.yaml`](./home-assistant/automations/doorbell-ringed.yaml), which starts when someone rings the doorbell and performs the necessary actions like you saw in the demo video.

Its first action is to cancel the call in the VTO. This is important so that 2-way audio communication can work well within go2rtc and the Advanced Camera Card.

You will need to [create two `input_boolean`s](https://www.home-assistant.io/integrations/input_boolean/) as well. In my automations they are named `input_boolean.doorbell_calling` (suggested icon is `mdi:phone`) and `input_boolean.do_not_disturb` (suggested icon is `mdi:bell-off`).

The integration also uses the [`ringtone.mp3`](./home-assistant/www/asterisk/ringtone.mp3) to emulate a call by playing it on the tablet. Make sure such file is in your `/config/www/asterisk/` folder.

I created notification groups for my mobile devices and for my TVs to simplify my automation. If you want to do the same, check [`configuration.yaml`](./home-assistant/configuration.yaml) for a reference.
