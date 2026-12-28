# MKV Modifier

A small web page for editing the track headers of MKV files, made for Unraid.

- **Subtitles:** language, name, default, forced, original, hearing impaired, commentary
- **Audio:** language, name, original, commentary, and removing tracks

It uses [MKVToolNix](https://mkvtoolnix.download/). Video, audio and subtitles are never re-encoded.

## Install on Unraid

The image `ghcr.io/paulio23/mkv-modifier:latest` is published whenever this folder changes on `main`.

1. In the Unraid terminal, download the template:

   ```
   wget -O /boot/config/plugins/dockerMan/templates-user/my-mkv-modifier.xml https://raw.githubusercontent.com/paulio23/unraid_templates/main/paulio23-mkv-modifier.xml
   ```

2. Go to **Docker > Add Container** and choose **mkv-modifier** from the template list.
3. Set **Media** to the folder with your MKV files and select **Apply**.
4. Open `http://<your server>:8480`.

| Setting | Default | Meaning |
| --- | --- | --- |
| Port `8080` in the container | `8480` | Web page, HTTP only |
| Path `/media` | none | Folder with MKV files, writable |
| `PUID` / `PGID` | `99` / `100` | User and group that own the files |
| `WEB_USERNAME` / `WEB_PASSWORD` | empty | Sign-in for the web page, see below |
| `TZ` | `America/New_York` | Timezone for the log |
| Extra Parameters | `--memory=512m` | Memory limit (Advanced View). Rewriting a 9 GB test file worked with 128 MB and failed with 64 MB. |

## Signing in

Set `WEB_USERNAME` and `WEB_PASSWORD` and the browser asks for them (HTTP Basic authentication). With both empty there is no sign-in, and anyone who can open the page can change the files. With only one set, the container does not start.

- Open the page through an HTTPS proxy. On the plain HTTP port the password crosses the network unencrypted.
- The proxy must pass on the `Authorization` header, which is the usual default. Do not also turn on the proxy's own Basic authentication, because both use that header.
- Unraid stores the password unencrypted in the container's template, so use one that you use nowhere else.
- Browsers remember the sign-in until they are closed.

The page also works under a sub-path if the proxy strips that path and the address ends in `/`.

## How files are changed

- **Header changes** are written directly into the file and take a moment.
- **Removing audio tracks** rewrites the file. The new file is built next to the original and checked, and only then replaces it. This needs free space for a second copy. If anything fails, or you cancel, the original stays as it was.
- If the server loses power during a rewrite, a file named `mkv-modifier-….tmp` can be left in that folder. It is safe to delete.
- **Hard links** (for example with a torrent client): a header change also changes the other copy, because both are the same file. The page warns about this.

## Development

`docker build --target test .` runs the tests. `docker build -t mkv-modifier .` builds the image.
