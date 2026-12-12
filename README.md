# `ves-a` v2.0 — self-contained `go/` shortlink redirector + DNS passthrough for Pico W

At work we can define short links of the form `http://go/somewhere`, which is extremely convenient. I missed having that at home, so I repurposed a Raspberry Pi Pico W to run it.

In **v1.0**, the Pico W only handled HTTP redirects and still needed a separate DNS resolver (`PiHole`, `dnsmasq`, or a local Mac resolver) just to point `go` at the Pico—cumbersome.

In **v2.0**, the Pico W is completely self-contained: it runs **both** the HTTP redirector (`:80`) and a lightweight split-horizon DNS passthrough (`:53`) in a single non-blocking MicroPython loop, with a dark-mode admin UI at **`http://go/admin`**.

> [!IMPORTANT]
> _ves a_ is Catalan for _go to_. It sometimes goes together with _a la merda_ or _a cagar_.

## What's new in v2.0

- **Built-in DNS passthrough (`UDP :53`)** ([dns.py](dns.py)):
  - Resolves bare `go` and `ves` (plus local search-domain variants like `go.lan`, `ves.lan`, `go.home`, `go.home.arpa`, `go.local`, `go.sunrise.box`) directly to the Pico W's IP (`A`), while returning immediate `NODATA` for `AAAA` and `HTTPS` queries so modern browsers don't stall.
  - Forwards all other DNS queries raw (up to 1280-byte EDNS0 packets) to `1.1.1.1:53`, automatically failing over to `8.8.8.8:53` on timeout.
  - Caches up to 64 recent upstream responses in RAM (respecting and decrementing TTLs, capped at 5 minutes).
- **Concurrent non-blocking server** ([http_app.py](http_app.py)):
  - Single `select.poll()` loop serving DNS (`:53`) and HTTP (`:80`) together with per-connection timeouts, so half-open browser sockets can't stall DNS or HTTP.
- **Dark-mode admin UI at `http://go/admin`** ([html_stuff.py](html_stuff.py)):
  - Hardcoded at `/admin` (`/` and `/settings` redirect there; `/admin` cannot be overwritten by a redirect).
  - Supports adding, editing, and multi-deleting redirects, properly escapes URLs with query params (`&`, `+`, etc.), and shows a live DNS stats footer (`local`, `cache`, `fwd`, `fallback`, `err`).
- **Headless reliability** ([main.py](main.py)):
  - Disables Pico W Wi-Fi power-saving (`PM_NONE`) to avoid 50–100+ ms wake-up latency spikes.
  - Automatically reconnects Wi-Fi and updates the DNS IP if it changes, recovers from `MemoryError` by shedding cache, and enables the RP2040 hardware watchdog (`ENABLE_WDT = True`, 8s timeout) so it self-recovers if anything ever hangs while tucked away.

## Deploying to a Pico W

> [!NOTE]
> If you want a Pico W, I always buy from Pimoroni. I don't get any commission or anything, I just like them 🏴‍☠️.

1. Upload these files to the Pico W:
   - `main.py`
   - `dns.py`
   - `http_app.py`
   - `html_stuff.py`
   - `unquote.py`
   - `redirects.txt` (optional starter file)
2. Add a `ssid.py` file on the Pico W with your Wi-Fi credentials (ignored by git):

```python
ssid = {"name": networkname, "password": password}
```

3. *(Optional, for USB debugging)* `ENABLE_WDT = True` is enabled by default for headless use. If you plug the Pico W into USB for interactive REPL work, set `ENABLE_WDT = False` temporarily—the RP2040 hardware watchdog cannot be stopped after starting, so sitting at the REPL prompt for >8s will reboot the board.

## Network & Browser Setup

1. **Static IP:** Reserve a static DHCP IP for the Pico W on your router.
2. **Router / device DNS:** Point your router's DHCP DNS (or individual devices) to the Pico W's IP.
   - **Don't list a public secondary DNS** (`1.1.1.1` / `8.8.8.8`) alongside the Pico W—OSes often race primary and secondary DNS, causing random `NXDOMAIN`s for `go/`.
   - **Router search domain:** If your router appends a custom search domain (check `scutil --dns` on macOS), add it to `DEFAULT_LOCAL_SUFFIXES` in `dns.py`.
3. **macOS notes:**
   - If you previously ran a local resolver, check `scutil --dns` for a stale `/etc/resolver/go` file pointing at `127.0.0.1` (`sudo rm /etc/resolver/go` to use the Pico W via Wi-Fi DNS).
   - Alternatively, if you want macOS to send *only* `go` queries to the Pico W while keeping your normal DNS for everything else, put `nameserver <pico-ip>` into `/etc/resolver/go`.
   - Flush macOS DNS cache after changing settings: `sudo dscacheutil -flushcache && sudo killall -HUP mDNSResponder`.
4. **Preventing Chrome from searching on plain `go/foo`:**
   - In `chrome://settings/security`, set **Use secure DNS** to **Off** or **"With your current service provider"** (a custom DoH provider bypasses the Pico W and makes Chrome think `go` doesn't exist).
   - Clear Chrome's DNS cache once at `chrome://net-internals/#dns`.
   - Visit `http://go/admin` once, then type plain `go/foo`—if Chrome searches on the first try, click the **"Did you mean to go to http://go/foo?"** prompt at the top and Chrome will remember `go` as a local host from then on. (A trailing slash like `go/foo/` also always forces navigation.)
5. **Safari Quick Website Search (`go. foo` or `ves foo`):**
   - Safari doesn't auto-learn single-word intranet hosts like Chrome does, and Safari's Quick Website Search requires **at least 3 characters** to trigger (so 2-letter `go foo` won't fire even when `go` is registered).
   - To make Quick Website Search work cleanly, `/admin` includes an OpenSearch `<link rel="search">` pointing to `/redirect_search.xml` plus a **Jump to shortlink** `GET` form targeting `/q?to=<shortlink>`. Crucially, `/q` responds with **`200 OK`** HTML + an immediate client-side redirect (`location.replace`) instead of an HTTP `302`—Safari ignores `302` redirects when detecting search engines and only registers a site once it commits a `200 OK` page on that host with the search term in the URL.
   - **How to teach Safari:**
     1. Ensure **Safari → Settings → Search → Enable Quick Website Search** is enabled (and if using iCloud Private Relay, disable **Limit IP Address Tracking** for your home Wi-Fi under System Settings → Wi-Fi → Details).
     2. Open **`http://go.lan/admin`** (for `go. foo`) and/or **`http://ves/admin`** (for `ves foo`) in Safari.
     3. Submit **`test`** (any non-existent shortlink so Safari stays on the `200 OK` `/q?to=test` page) in the **Jump to shortlink** box once.
     4. Confirm `go.lan` / `ves` appears in **Safari → Settings → Search → Manage Websites...**. From then on, typing **`go. yt`** or **`ves yt`** in Safari's address bar triggers Quick Website Search and jumps straight to your shortlink (and syncs via iCloud). Direct **`go.lan/yt`** and **`ves.lan/yt`** URLs also work without Quick Website Search.

> [!TIP]
> **Performance note:** On a Pico W with `PM_NONE`, local/cached DNS lookups take ~9–15 ms and uncached lookups via `1.1.1.1` take ~23–35 ms—plenty snappy for a light household. MicroPython's lwIP UDP socket on RP2040 buffers one incoming datagram at a time, so heavy simultaneous bursts rely on normal OS UDP retries.

## Using

Open **`http://go/admin`** in your browser to manage shortlinks (or edit `redirects.txt` directly, one `shortname URL_WITH_PROTOCOL` per line):

- **Add / edit:** update any row or fill in the blank bottom row and click **Save Changes**.
- **Delete:** check one or more rows in the delete section and click **Delete Selected**.
- Once defined, typing `go/twi` or `go/yt` in your browser redirects immediately.

## Local tests

Run the DNS + HTTP unit and live loopback tests locally without a Pico W:

```sh
python3 -m unittest discover -s tests -v
```

## Acknowledgements

- Placido for telling me he was running a redirection server in his home network. I didn't even think of that until then.
- Gemini for helping me write parts of v1.0 and build v2.0.
