# HandBrake Web on Unraid

Templates for [HandBrake Web](https://github.com/TheNickOfTime/handbrake-web) (AGPL-3.0): a server (web page) and a worker (encoder). Video only.

## Requirements
- Nvidia Driver plugin installed
- Intel iGPU visible at `/dev/dri`

## Install
1. In the Unraid terminal:

       mkdir -p /mnt/user/appdata/handbrake-web
       chown 99:100 /mnt/user/appdata/handbrake-web
       cd /boot/config/plugins/dockerMan/templates-user
       for n in server worker; do
         wget -O my-handbrake-web-$n.xml https://raw.githubusercontent.com/paulio23/unraid_templates/main/paulio23-handbrake-web-$n.xml
       done

2. Docker tab > Add Container > pick **handbrake-web-server**, set Media, Apply.
3. Add **handbrake-web-worker**, set Server IP and the same Media folder, Apply.
4. Open `http://SERVER-IP:9999`.

## Notes
- No sign-in: do not expose it to the internet.
- The user 99:100 needs read and write access to the media folder.
- `ls -ln /dev/dri` shows the group number of `renderD128`. If it is not 18, change `--group-add` in the worker's Extra Parameters.
- If Quick Sync jobs fail, add `lowpower=0` to the preset's advanced video options.
- GPU encodes are faster, but usually larger or lower quality than CPU encodes.
