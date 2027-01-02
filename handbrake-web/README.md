# HandBrake Web on Unraid

[HandBrake Web](https://github.com/TheNickOfTime/handbrake-web) (AGPL-3.0) server and worker in one container. Video only.

## Install
1. Install the Nvidia Driver plugin.
2. In the Unraid terminal:

       wget -O /boot/config/plugins/dockerMan/templates-user/my-handbrake-web.xml https://raw.githubusercontent.com/paulio23/unraid_templates/main/paulio23-handbrake-web.xml

3. Docker tab > Add Container > pick **handbrake-web**, set Media, Apply.
4. Open `http://SERVER-IP:9999`.

## Updates
A GitHub workflow checks the upstream images daily and rebuilds when they change. A new image is published only if the web page and worker start. Update it from the Unraid Docker tab.

## Notes
- No sign-in: do not expose it to the internet.
- PUID:PGID (99:100) needs read and write access to the media folder.
- If Quick Sync jobs fail, add `lowpower=0` to the preset's advanced video options.
- GPU encodes are faster, but usually larger or lower quality than CPU encodes.
