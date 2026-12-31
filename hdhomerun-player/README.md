# HDHomeRun Player

A web page for watching the channels of an [HDHomeRun](https://www.silicondust.com/) on a computer or phone, made for Unraid. It lists the channels, and plays the one you select.

It is meant for your home network only: it uses HTTP and has no sign-in.

## Install on Unraid

The image `ghcr.io/paulio23/hdhomerun-player:latest` is published whenever this folder changes on `main`.

1. In the Unraid terminal, download the template:

   ```
   wget -O /boot/config/plugins/dockerMan/templates-user/my-hdhomerun-player.xml https://raw.githubusercontent.com/paulio23/unraid_templates/main/paulio23-hdhomerun-player.xml
   ```

2. Go to **Docker > Add Container** and choose **hdhomerun-player** from the template list.
3. Set **HDHomeRun address** to the IP address of your HDHomeRun and select **Apply**.
4. Open `http://<your server>:8580`.

| Setting | Default | Meaning |
| --- | --- | --- |
| `HDHOMERUN_HOST` | none | IP address of the HDHomeRun |
| Port `8080` in the container | `8580` | Web page, HTTP only |
| Device `/dev/dri` | `/dev/dri` | Graphics devices for converting video. Remove it if the server has none. |
| `VIDEO_BITRATE` | `8` | Bandwidth in megabits per second for devices that have not chosen one on the page |
| `USE_GPU` | `yes` | `no` always converts on the CPU |
| `TZ` | `America/New_York` | Timezone for the log |
| Path `/config` in the container | `/mnt/user/appdata/hdhomerun-player` | Folder with the channel names file |
| `PUID` / `PGID` | `99` / `100` | User and group that the player runs as |
| Extra Parameters | `--shm-size=1g --memory=3g` | Memory limits (Advanced View). `--shm-size` is the most that video may use. Docker's own limit of 64 MB is only enough for one channel at 8 Mbps. `--memory` is the most that the whole container may use, video included. Two channels at 20 Mbps, converted on the CPU, used 640 MB in a test. |

## How it works

- TV channels are usually MPEG-2, which most browsers cannot play. FFmpeg converts them to H.264 or H.265 with stereo AAC sound while you watch. Interlaced channels become 60 frames a second.
- At the start, the container tries each graphics device with a short conversion and uses the first that works, so an Nvidia card next to the Intel one does no harm. Without a working one it uses the CPU, and says so on the page and in the log. The Nvidia card itself is not used.
- Everyone who watches the same channel with the same codec, bandwidth and advanced settings shares one tuner. A different choice takes another tuner. The tuner is released when the last one stops, or 30 seconds after their browser goes away.
- Video stays in memory (`/dev/shm`). Only about the last 30 seconds of each channel are kept, and they are deleted when it stops. Nothing is written to the Docker image or a disk, apart from the small channel names file and short text lines in the container log.
- Copy protected and ATSC 3.0 channels are left out of the list.
- Closed captions are not shown, and only the first sound track is played.

## Channel names

The names in the channel list come from `/mnt/user/appdata/hdhomerun-player/channels.conf`, which the container creates when it starts. Each line is a channel number and the name to show:

```
3.1 = CBS (WFSB)
```

Save the file and reload the page to see a change. A channel without a line keeps the name that the HDHomeRun gives it. The container log mentions lines that it cannot read.

The file comes filled in for West Hartford, Connecticut. **Anywhere else, replace its lines**, because the same numbers belong to other stations there. An update of the container never changes your file. To get the newest prefilled one, delete yours and restart the container.

If you installed the player before it had this file, check that the container has the **Channel names folder** setting. If not, edit the container and select **Add another Path, Port, Variable, Label or Device**: type *Path*, container path `/config`, host path `/mnt/user/appdata/hdhomerun-player`. Until then the prefilled names are used, and cannot be changed.

## Signal

- **Bars in the channel list** show the signal quality that the HDHomeRun saved at its last channel scan. Point at them to see the numbers. To update them, scan for channels again on the HDHomeRun and reload the page.
- **Under the picture** is the quality and strength of the channel that is playing, updated every 2 seconds.

Quality says how clean the signal is and matters more than strength. Four bars mean a quality of at least 80%, three 65%, two 50%, and one less than that. These limits are this player's own choice.

If the list has no bars, the HDHomeRun has not saved readings. Update its firmware (2025-05-06 or later) and scan for channels again. Only antenna scans save them, not cable ones.

## Codec and bandwidth

The menus next to the picture apply to the device you use, which remembers them. Changing one while watching tunes to the channel again, which takes a few seconds.

- **H.264** plays everywhere. **H.265** needs less bandwidth for the same picture. It is offered only if the server's graphics can make it, and only on devices whose browser can play it.
- With little bandwidth the picture is made smaller, because that looks better: up to 480 lines at 1 Mbps, and up to 720 lines at 2 or 4 Mbps (2 Mbps with H.265).

## Advanced settings

The box under the picture also applies to the device you use. It shows how long the last channel took to start, so you can see what a setting does.

- **Quicker channel changes:** choose less video under **Start after**, shorter **video pieces**, and less time to **examine the channel**. With a simulated tuner, the defaults took 1.2 to 1.5 seconds and the lowest values 0.7 to 0.8 seconds. A real tuner also needs time to lock on to the signal. If playing stutters or a channel has no sound, go back up.
- **Keep the last channel running** and **Tune the next and previous channel ahead** use extra tuners and are off by default. A channel that someone chooses on the page takes a tuner back from them if all are in use. Other apps, such as a recorder, cannot take one back.
- **Picture and sound:** picture size, pictures per second, encoder effort and sound quality.

## If the page says it uses the CPU

Check that `ls /dev/dri` in the Unraid terminal lists a `renderD…` device, and that the container has the **Intel graphics** setting. The container log says why a device was rejected.

## Development

`docker build --target test .` runs the tests. `docker build -t hdhomerun-player .` builds the image. `python3 tests/fake_hdhomerun.py 9100` starts a simulated HDHomeRun on `127.0.0.1:9100`.

The page includes [hls.js](https://github.com/video-dev/hls.js) 1.7.5 (Apache License 2.0).
