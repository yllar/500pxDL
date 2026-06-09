# 500pxDL

Download **full-resolution** photos from your own [500px](https://500px.com) account.
## Why

500px retired its public API in 2018, and the site offers no way to bulk-export
your originals. This script talks to the same private GraphQL endpoint the
website uses, authenticated with your own browser session, to back up the
full-resolution files you uploaded.
## Setup

1. Create a virtual environment and install the dependency:

   ```bash
   python3 -m venv .venv
   source .venv/bin/activate
   pip install requests
   ```

2. Log in to <https://500px.com> in your browser.
3. Open DevTools → **Network**, click any GraphQL request to `api.500px.com`.
4. Copy the entire `Cookie:` request header value.
5. Paste it into a single-line file named `cookie.txt` next to the script.

   The script automatically extracts the `x-csrf-token` and `x-500px-token`
   values from the cookie and sends them as request headers (500px rejects
   requests without them — `CSRF invalid`, HTTP 422).

   Optional: if requests still get rejected, copy any extra auth headers into a
   `headers.json` file, which is merged into the request headers:

   ```json
   { "authorization": "Bearer eyJ...", "x-csrf-token": "..." }
   ```

## Usage

```bash
python fetch.py
```

Photos are saved into the `downloads/` folder.

### Options

| Flag | Description | Default |
| --- | --- | --- |
| `-j`, `--concurrency N` | Number of parallel downloads | `4` |
| `--no-skip` | Re-download even if a file with that name already exists | off |
| `-o`, `--output DIR` | Output directory | `downloads` |

Examples:

```bash
# 8 parallel downloads
python fetch.py -j 8

# force re-download everything into a custom folder
python fetch.py --no-skip -o backup
```

## Notes

- When your session cookie expires, re-copy the `Cookie:` header into
  `cookie.txt` and run again.
- `cookie.txt`, `headers.json`, and `downloads/` are git-ignored so your
  credentials and photos are never committed.
- This script is for backing up **your own** photos. Respect 500px's terms and
  other photographers' copyright.
