# OpenAudioBookProxy

A small HTTP proxy between an [ESPuino](https://github.com/biologist79/ESPuino) (or any small player) and an
[Audiobookshelf](https://www.audiobookshelf.org) server.

- **The box needs no API token.** The proxy holds it.
- **On-the-fly re-encoding** with ffmpeg to mono CBR MP3 (default 96 kbit/s, 32 kHz). CBR frames have a fixed size, so the
  exact `Content-Length` is known up front and `Range` requests work (seeking/resuming starts the encoder at the right frame).
  First audio arrives in about 0.1 s; nothing is pre-computed or cached.
- **Card assignment lives here** (`tag -> Audiobookshelf item id`, stored in `DATA_DIR/assignments.json`); Audiobookshelf stays untouched.
- **Quality is selectable in the web GUI** (`/`), only combinations with an integer frame size are offered.
- Speaks the subset of the Audiobookshelf API that the ESPuino firmware uses (libraries, search, items, file, progress);
  listening progress is passed through to Audiobookshelf.
- Audio is fetched through the Audiobookshelf API, the library is not mounted. Source format is whatever ffmpeg can read.

Access needs a **shared secret** (`SECRET_FILE`, min. 16 characters): the box sends it as `Authorization: Bearer` (or `?token=` for the audio stream), the web GUI asks for it via a browser login (any user name, secret as password). Cover images are public. Plain HTTP, meant for a trusted home network; Python standard library + ffmpeg only.

## Run

```
podman build -t openaudiobookproxy .
podman run --rm --network host --userns=keep-id --user 1000 \
  -e ABS_URL=http://127.0.0.1:13378 -e ABS_TOKEN_FILE=/run/secrets/abs-token \
  -v ./abs-token.txt:/run/secrets/abs-token:ro -v ./secret.txt:/run/secrets/proxy-secret:ro -v ./data:/data openaudiobookproxy
```

See `openaudiobookproxy.container.example` for a systemd (Quadlet) service.

| Variable | Default | |
|---|---|---|
| `ABS_URL` | required | Audiobookshelf base URL |
| `ABS_TOKEN_FILE` | `/run/secrets/abs-token` | file with an Audiobookshelf API token |
| `SECRET_FILE` | `/run/secrets/proxy-secret` | shared secret between box and proxy |
| `PORT` / `LISTEN` | `13390` / `0.0.0.0` | |
| `DATA_DIR` | `./data` (`/data` in the image) | assignments and settings |
| `MAX_PARALLEL_ENCODES` | `4` | |
| `AUDIO_BITRATE` / `AUDIO_SAMPLERATE` | `96000` / `32000` | initial quality, later set in the GUI |

In the ESPuino web UI, set the server URL to `http://<host>:13390`; enter the shared secret in the "token" field (Shared Secret).
