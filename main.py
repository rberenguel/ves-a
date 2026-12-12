import gc
import machine
import network
import time

from dns import DEFAULT_LOCAL_HOSTS, DEFAULT_LOCAL_SUFFIXES, DEFAULT_UPSTREAMS, DNSServer
from http_app import ServerLoop, load_redirects, save_redirects
from ssid import ssid

LOCAL_HOSTS = DEFAULT_LOCAL_HOSTS
LOCAL_SUFFIXES = DEFAULT_LOCAL_SUFFIXES
UPSTREAMS = DEFAULT_UPSTREAMS
HTTP_PORT = 80
DNS_PORT = 53

# Hardware watchdog auto-reboots the Pico W if anything hangs for >8s.
# Set to False temporarily if you plug into USB for interactive REPL debugging
# (RP2040 WDT cannot be stopped after starting, so Ctrl-C will reboot after 8s).
ENABLE_WDT = True
WDT_TIMEOUT_MS = 8000  # RP2040 max hardware WDT timeout is 8388 ms


def _set_led(led, on):
    if led is not None:
        try:
            led.value(1 if on else 0)
        except Exception:
            pass


def _disable_wifi_pm(wlan):
    pm_none = getattr(network.WLAN, "PM_NONE", 0xA11140)
    try:
        wlan.config(pm=pm_none)
    except Exception as exc:
        print("Notice: could not set Wi-Fi PM_NONE:", exc)


def connect_wifi(wlan, wdt=None, led=None):
    wlan.active(True)
    _disable_wifi_pm(wlan)

    while not wlan.isconnected():
        print("Connecting to Wi-Fi:", ssid["name"])
        try:
            wlan.connect(ssid["name"], ssid["password"])
        except OSError as exc:
            print("Wi-Fi connect error:", exc)

        deadline = time.ticks_add(time.ticks_ms(), 15000)
        led_state = False
        while not wlan.isconnected() and time.ticks_diff(deadline, time.ticks_ms()) > 0:
            led_state = not led_state
            _set_led(led, led_state)
            if wdt is not None:
                wdt.feed()
            time.sleep_ms(250)

        if not wlan.isconnected():
            try:
                wlan.disconnect()
            except OSError:
                pass
            if wdt is not None:
                wdt.feed()
            time.sleep_ms(500)

    _disable_wifi_pm(wlan)
    _set_led(led, True)
    pico_ip = wlan.ifconfig()[0]
    print("Pico W IP address:", pico_ip)
    return pico_ip


def start():
    try:
        led = machine.Pin("LED", machine.Pin.OUT)
    except Exception:
        led = None

    wdt = machine.WDT(timeout=WDT_TIMEOUT_MS) if ENABLE_WDT else None
    wlan = network.WLAN(network.STA_IF)
    pico_ip = connect_wifi(wlan, wdt=wdt, led=led)

    redirects = load_redirects()
    dns_server = DNSServer(
        local_ip=pico_ip,
        local_hosts=LOCAL_HOSTS,
        local_suffixes=LOCAL_SUFFIXES,
        upstreams=UPSTREAMS,
        port=DNS_PORT,
    )
    server = ServerLoop(
        dns_server=dns_server,
        redirects=redirects,
        save_fn=save_redirects,
        http_port=HTTP_PORT,
    )

    last_wifi_check = time.ticks_ms()

    def on_tick():
        nonlocal last_wifi_check
        if wdt is not None:
            wdt.feed()
        now = time.ticks_ms()
        if time.ticks_diff(now, last_wifi_check) >= 5000:
            last_wifi_check = now
            if not wlan.isconnected():
                print("Wi-Fi disconnected, reconnecting...")
                new_ip = connect_wifi(wlan, wdt=wdt, led=led)
                dns_server.set_local_ip(new_ip)
                gc.collect()

    server.open()
    print("Serving HTTP on :%d (http://%s/admin) and DNS on :%d" % (HTTP_PORT, LOCAL_HOSTS[0], DNS_PORT))
    try:
        server.serve_forever(poll_timeout_ms=200, tick_hook=on_tick)
    finally:
        server.close()
        _set_led(led, False)


if __name__ == "__main__":
    start()
