"""Screensaver Art: Decky backend (self-contained).

Steam's idle screensaver ("game slideshow") shows the library hero art of the 20
most recently played games. This plugin swaps that art for official in-game
screenshots from the Steam store, optionally AI-upscaled to 4K with Real-ESRGAN
(downloaded on first use, checksum-pinned), and reshuffles on a schedule.

Everything Steam-side goes through Steam's own browser (CEF remote debugging on
localhost:8080, which Decky already relies on). The original hero art of every
game is backed up before the first change and can be put back at any time.
"""
import asyncio
import base64
import hashlib
import json
import os
import random
import shutil
import ssl
import time
import zipfile
from pathlib import Path

import aiohttp

try:
    import decky
    log = decky.logger
    SETTINGS_DIR = Path(decky.DECKY_PLUGIN_SETTINGS_DIR)
    RUNTIME_DIR = Path(decky.DECKY_PLUGIN_RUNTIME_DIR)
    USER_HOME = Path(decky.DECKY_USER_HOME)
except Exception:  # older loader / manual testing
    import logging
    log = logging.getLogger("screensaver-art")
    USER_HOME = Path(os.environ.get("DECKY_USER_HOME", str(Path.home())))
    SETTINGS_DIR = Path(os.environ.get("DECKY_PLUGIN_SETTINGS_DIR", USER_HOME / "homebrew/settings/screensaver-art"))
    RUNTIME_DIR = Path(os.environ.get("DECKY_PLUGIN_RUNTIME_DIR", USER_HOME / "homebrew/data/screensaver-art"))

SETTINGS_FILE = SETTINGS_DIR / "settings.json"
STATE_FILE = RUNTIME_DIR / "state.json"
CACHE = RUNTIME_DIR / "cache"
BACKUP = RUNTIME_DIR / "original-heroes"
UPSCALER_DIR = RUNTIME_DIR / "realesrgan"
UPSCALER = UPSCALER_DIR / "realesrgan-ncnn-vulkan"

UPSCALER_URL = ("https://github.com/xinntao/Real-ESRGAN/releases/download/v0.2.5.0/"
                "realesrgan-ncnn-vulkan-20220424-ubuntu.zip")
UPSCALER_SHA256 = "e5aa6eb131234b87c0c51f82b89390f5e3e642b7b70f2b9bbe95b6a285a40c96"
UPSCALER_FILES = ("realesrgan-ncnn-vulkan", "models/realesrgan-x4plus.bin", "models/realesrgan-x4plus.param")

CEF = "http://localhost:8080/json"
HERO = 1          # ELibraryAssetType.Hero
POOL = 20         # Steam's screensaver uses the first 20 games of the Recent collection
INTERVALS = [3, 6, 12, 24]
NEW_CHECK_S = 30 * 60
START_DELAY_S = 5 * 60
KEEP_FILES = 18   # cached images per game
DEFAULTS = {"upscale": False, "interval_h": 6, "keep": [], "resolution": "auto"}
# store screenshots are 1920x1080; bigger screens get an AI upscale to the next size up
SIZES = {"1080": (1920, 1080), "1440": (2560, 1440), "2160": (3840, 2160)}
LABELS = {"1080": "1080p", "1440": "1440p", "2160": "4K"}


# ---------------------------------------------------------------- storage

def _read_json(path, default):
    try:
        return json.loads(path.read_text())
    except Exception:
        return json.loads(json.dumps(default))


def _write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1))
    tmp.replace(path)


def load_settings():
    s = _read_json(SETTINGS_FILE, DEFAULTS)
    for k, v in DEFAULTS.items():
        s.setdefault(k, v)
    s["keep"] = [str(x) for x in s["keep"]]
    return s


def save_settings(s):
    _write_json(SETTINGS_FILE, s)


def load_state():
    st = _read_json(STATE_FILE, {})
    st.setdefault("apps", {})       # appid -> {name, current, recent[], changed}
    st.setdefault("backed_up", {})  # appid -> original hero file name, or None = Steam default
    return st


def save_state(st):
    _write_json(STATE_FILE, st)


# ---------------------------------------------------------------- Steam (CEF)

class SteamUnavailable(Exception):
    pass


async def _cef_once(session, expr):
    async with session.get(CEF) as r:
        tabs = await r.json(content_type=None)
    tab = next((t for t in tabs if t.get("title") == "SharedJSContext"), None)
    if not tab:
        raise SteamUnavailable("SharedJSContext not found")
    async with session.ws_connect(tab["webSocketDebuggerUrl"], max_msg_size=0) as ws:
        await ws.send_json({"id": 1, "method": "Runtime.evaluate",
                            "params": {"expression": expr, "awaitPromise": True, "returnByValue": True}})
        async for m in ws:
            d = json.loads(m.data)
            if d.get("id") == 1:
                res = d.get("result", {})
                if "exceptionDetails" in res:
                    ex = res["exceptionDetails"]
                    raise RuntimeError((ex.get("exception") or {}).get("description") or ex.get("text"))
                return res.get("result", {}).get("value")
    raise SteamUnavailable("no answer")


async def cef(expr, tries=30):
    """Evaluate JS in Steam's SharedJSContext; waits up to ~60 s while Steam's UI restarts."""
    last = None
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=120)) as s:
        for _ in range(tries):
            try:
                return await _cef_once(s, expr)
            except (aiohttp.ClientError, OSError, SteamUnavailable, asyncio.TimeoutError) as e:
                last = e
                await asyncio.sleep(2)
    raise SteamUnavailable(f"Steam UI not reachable: {last}")


async def game_running():
    try:
        return bool(await cef("(window.SteamUIStore?.RunningApps?.length||0)", tries=2))
    except Exception:
        return False


async def get_pool():
    pool = json.loads(await cef(
        "JSON.stringify((collectionStore.GetCollection('recent')?.visibleApps||[])"
        f".slice(0,{POOL}).map(a=>[a.appid,a.display_name]))"))
    return [(int(a), n) for a, n in pool if int(a) < 2**31]  # non-Steam shortcuts have no store page


_grid = None


async def grid_dir():
    """<Steam>/userdata/<account id>/config/grid of the logged-in user."""
    global _grid
    if _grid:
        return _grid
    sid = await cef("window.App?.m_CurrentUser?.strSteamID||''")
    acct = int(sid) - 76561197960265728
    for root in (USER_HOME / ".local/share/Steam", USER_HOME / ".steam/steam", USER_HOME / ".steam/root"):
        d = root / "userdata" / str(acct)
        if d.is_dir():
            _grid = d / "config/grid"
            return _grid
    raise RuntimeError(f"Steam userdata for account {acct} not found")


async def screen_size():
    """Pixel size of the screen Steam's Big Picture / Game Mode window is on."""
    v = await cef("(()=>{const ws=(window.SteamUIStore?.WindowStore?.SteamUIWindows||[])"
                  ".map(w=>w.m_BrowserWindow).filter(Boolean);"
                  "const px=ws.map(w=>[Math.round(w.screen.width*w.devicePixelRatio),"
                  "Math.round(w.screen.height*w.devicePixelRatio)]);"
                  "px.sort((a,b)=>b[0]*b[1]-a[0]*a[1]);return JSON.stringify(px[0]||null)})()", tries=3)
    return tuple(json.loads(v)) if v and v != "null" else None


def pick_size(setting, screen):
    """Smallest standard size that covers the screen (16:9; Steam crops to fill)."""
    if setting in SIZES:
        return setting
    if not screen:
        return "2160"
    w, h = screen
    for key in ("1080", "1440", "2160"):
        tw, th = SIZES[key]
        if tw >= w * 0.98 and th >= h * 0.98:
            return key
    return "2160"


async def set_hero(appid, path):
    b64 = base64.b64encode(path.read_bytes()).decode()
    ext = "png" if path.suffix.lower() == ".png" else "jpg"
    await cef(f"SteamClient.Apps.SetCustomArtworkForApp({int(appid)},'{b64}','{ext}',{HERO}).then(()=>1)")


async def clear_hero(appid):
    await cef(f"SteamClient.Apps.ClearCustomArtworkForApp({int(appid)},{HERO}).then(()=>1)")


async def resize(src, dst, w, h):
    """Shrink the 4x upscale to the target size in Steam's browser (no image library needed)."""
    b64 = base64.b64encode(src.read_bytes()).decode()
    out = await cef(
        "(async()=>{"
        f"const bin=atob('{b64}');const u=new Uint8Array(bin.length);"
        "for(let i=0;i<bin.length;i++)u[i]=bin.charCodeAt(i);"
        "const bmp=await createImageBitmap(new Blob([u],{type:'image/jpeg'}),"
        f"{{resizeWidth:{w},resizeHeight:{h},resizeQuality:'high'}});"
        f"const c=new OffscreenCanvas({w},{h});c.getContext('2d').drawImage(bmp,0,0);bmp.close();"
        "const b=new Uint8Array(await (await c.convertToBlob({type:'image/jpeg',quality:0.92})).arrayBuffer());"
        "let s='';for(let i=0;i<b.length;i+=32768)s+=String.fromCharCode.apply(null,b.subarray(i,i+32768));"
        "return btoa(s);})()", tries=3)
    dst.write_bytes(base64.b64decode(out))


# ---------------------------------------------------------------- store + upscaler

def _ssl_context():
    """Decky's bundled Python has no CA store of its own: use certifi, else the system bundle."""
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        pass
    for f in ("/etc/ssl/certs/ca-certificates.crt", "/etc/ssl/cert.pem", "/etc/pki/tls/certs/ca-bundle.crt"):
        if os.path.exists(f):
            return ssl.create_default_context(cafile=f)
    return ssl.create_default_context()


SSL = _ssl_context()


async def http_get(url, timeout=60):
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout),
                                     headers={"User-Agent": "decky-screensaver-art"},
                                     connector=aiohttp.TCPConnector(ssl=SSL)) as s:
        async with s.get(url) as r:
            r.raise_for_status()
            return await r.read()


async def screenshots(appid):
    d = json.loads(await http_get(f"https://store.steampowered.com/api/appdetails?appids={appid}&filters=screenshots"))
    d = d.get(str(appid)) or {}
    if not d.get("success"):
        return []
    return [{"full": s["path_full"].split("?")[0], "thumb": s.get("path_thumbnail", "").split("?")[0]}
            for s in (d.get("data") or {}).get("screenshots", [])]


upscaler_state = {"status": "missing", "error": ""}


def upscaler_ready():
    return all((UPSCALER_DIR / f).exists() for f in UPSCALER_FILES)


async def install_upscaler():
    if upscaler_ready():
        upscaler_state.update(status="ready", error="")
        return True
    upscaler_state.update(status="installing", error="")
    try:
        data = await http_get(UPSCALER_URL, timeout=600)
        if hashlib.sha256(data).hexdigest() != UPSCALER_SHA256:
            raise RuntimeError("download checksum mismatch")
        tmp = RUNTIME_DIR / "realesrgan.zip"
        tmp.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_bytes(data)
        with zipfile.ZipFile(tmp) as z:
            for f in UPSCALER_FILES:
                dst = UPSCALER_DIR / f
                dst.parent.mkdir(parents=True, exist_ok=True)
                with z.open(f) as src, open(dst, "wb") as out:
                    shutil.copyfileobj(src, out)
        tmp.unlink(missing_ok=True)
        UPSCALER.chmod(0o755)
        upscaler_state.update(status="ready", error="")
        log.info("upscaler installed")
        return True
    except Exception as e:
        upscaler_state.update(status="error", error=str(e))
        log.error("upscaler install failed: %s", e)
        return False


async def upscale(raw, big, size):
    tmp = big.with_suffix(".x4.jpg")
    p = await asyncio.create_subprocess_exec(
        str(UPSCALER), "-i", str(raw), "-o", str(tmp), "-n", "realesrgan-x4plus", "-s", "4", "-f", "jpg",
        cwd=str(UPSCALER_DIR), stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
    try:
        _, err = await asyncio.wait_for(p.communicate(), 600)
        if p.returncode != 0 or not tmp.exists():
            log.error("upscale failed: %s", err.decode(errors="replace")[-300:])
            return False
        await resize(tmp, big, *SIZES[size])
        return big.exists() and big.stat().st_size > 0
    except Exception as e:
        log.error("upscale failed: %s", e)
        return False
    finally:
        tmp.unlink(missing_ok=True)


# ---------------------------------------------------------------- rotation

async def backup_original(appid, st):
    key = str(appid)
    if key in st["backed_up"]:
        return
    grid = await grid_dir()
    BACKUP.mkdir(parents=True, exist_ok=True)
    found = None
    for ext in ("png", "jpg", "jpeg", "webp"):
        f = grid / f"{appid}_hero.{ext}"
        if f.exists():
            shutil.copy2(f, BACKUP / f.name)
            found = f.name
            break
    st["backed_up"][key] = found


async def put_back(appid, st):
    orig = st["backed_up"].get(str(appid))
    await clear_hero(appid)
    if orig and (BACKUP / orig).exists():
        await set_hero(appid, BACKUP / orig)
    st["apps"].pop(str(appid), None)


async def rotate_app(appid, name, st, do_upscale, size):
    shots = await screenshots(appid)
    if not shots:
        log.info("%s: no store screenshots", name)
        return
    await backup_original(appid, st)
    app = st["apps"].setdefault(str(appid), {})
    app["name"] = name
    recent = app.get("recent", [])
    fresh = [s for s in shots if s["full"] not in recent] or shots
    pick = random.choice(fresh)
    app["recent"] = (recent + [pick["full"]])[-max(1, len(shots) // 2):]
    d = CACHE / str(appid)
    d.mkdir(parents=True, exist_ok=True)
    stem = pick["full"].rsplit("/", 1)[1].split(".")[0]
    raw, thumb = d / f"{stem}.jpg", d / f"{stem}.thumb.jpg"
    big = d / f"{stem}.{size}p.jpg"
    if not raw.exists():
        raw.write_bytes(await http_get(pick["full"]))
    if pick["thumb"] and not thumb.exists():
        try:
            thumb.write_bytes(await http_get(pick["thumb"]))
        except Exception:
            pass
    use = raw
    if size != "1080":
        if big.exists():
            use = big
        elif do_upscale and await upscale(raw, big, size):
            use = big
    await set_hero(appid, use)
    app["current"] = use.name
    app["changed"] = int(time.time())
    log.info("%s: %s", name, use.name)


def tidy(st):
    if not CACHE.exists():
        return
    for d in CACHE.iterdir():
        if not d.is_dir():
            continue
        cur = st["apps"].get(d.name, {}).get("current", "").split(".")[0]
        files = sorted(d.glob("*.jpg"), key=lambda f: f.stat().st_mtime, reverse=True)
        for f in files[KEEP_FILES:]:
            if f.name.split(".")[0] != cur:
                f.unlink(missing_ok=True)


class Engine:
    def __init__(self):
        self.lock = asyncio.Lock()
        self.task = None
        self.last_error = ""
        self.started = time.time()
        self.last_new_check = time.time()

    @property
    def busy(self):
        return self.lock.locked()

    async def rotate(self, only_new=False, only=None):
        settings = load_settings()
        running = await game_running()
        size = pick_size(settings["resolution"], await screen_size())
        do_upscale = settings["upscale"] and not running and size != "1080"
        if do_upscale and not upscaler_ready():
            do_upscale = await install_upscaler()
        st = load_state()
        pool = await get_pool()
        names = dict(pool)
        if only is not None:
            todo = [(only, names.get(only) or st["apps"].get(str(only), {}).get("name") or str(only))]
        else:
            todo = [(a, n) for a, n in pool if str(a) not in settings["keep"]]
            if only_new:
                todo = [(a, n) for a, n in todo if "current" not in st["apps"].get(str(a), {})]
        done, errors = 0, []
        for appid, name in todo:
            try:
                await rotate_app(appid, name, st, do_upscale, size)
                done += 1
            except SteamUnavailable:
                raise
            except Exception as e:
                log.error("%s: %s", name, e)
                errors.append(f"{name}: {e}")
            save_state(st)
        if todo and not done and errors:
            raise RuntimeError(errors[0])
        now = int(time.time())
        if only is None and not only_new:
            st["last_full"] = now
        if todo:
            st["last_run"] = now
        save_state(st)
        tidy(st)

    async def restore(self, only=None):
        st = load_state()
        keys = [str(only)] if only is not None else list(st["backed_up"])
        for key in keys:
            if key in st["backed_up"]:
                await put_back(int(key), st)
                if only is None:
                    st["backed_up"].pop(key, None)
                save_state(st)

    async def keep(self, appid, on):
        s = load_settings()
        k = str(appid)
        s["keep"] = [x for x in s["keep"] if x != k] + ([k] if on else [])
        save_settings(s)
        if on:
            st = load_state()
            if k in st["backed_up"]:
                await put_back(int(appid), st)
                save_state(st)
        else:
            await self.rotate(only=int(appid))

    async def _run(self, label, coro_fn, wait=True):
        if not wait and self.lock.locked():
            return
        async with self.lock:
            try:
                await coro_fn()
                self.last_error = ""
            except Exception as e:
                self.last_error = f"{label}: {e}"
                log.error("%s failed: %s", label, e)

    def start(self, label, coro_fn):
        """Queue a user action (runs after any job in progress)."""
        asyncio.get_event_loop().create_task(self._run(label, coro_fn))

    async def scheduler(self):
        while True:
            await asyncio.sleep(60)
            try:
                if time.time() - self.started < START_DELAY_S or self.busy:
                    continue
                if await game_running():
                    continue  # never touch art (or the GPU) while a game runs
                st = load_state()
                interval = load_settings()["interval_h"] * 3600
                if time.time() - st.get("last_full", 0) >= interval:
                    await self._run("scheduled shuffle", lambda: self.rotate(), wait=False)
                elif time.time() - self.last_new_check >= NEW_CHECK_S:
                    self.last_new_check = time.time()
                    await self._run("new games", lambda: self.rotate(only_new=True), wait=False)
            except Exception as e:
                log.error("scheduler: %s", e)


engine = Engine()


# ---------------------------------------------------------------- Decky API

class Plugin:
    async def status(self, thumbs=False):
        settings = load_settings()
        st = load_state()
        if upscaler_state["status"] != "installing":
            upscaler_state["status"] = "ready" if upscaler_ready() else (
                "error" if upscaler_state["error"] else "missing")
        try:
            screen = await screen_size()
        except Exception:
            screen = None
        size = pick_size(settings["resolution"], screen)
        out = {"upscale": settings["upscale"], "resolution": settings["resolution"],
               "screen": list(screen) if screen else None, "size": size, "size_label": LABELS[size], "upscaler": upscaler_state["status"],
               "upscaler_error": upscaler_state["error"], "busy": engine.busy,
               "error": engine.last_error, "last_run": st.get("last_run"),
               "interval": settings["interval_h"], "intervals": INTERVALS,
               "next": (st.get("last_full") or int(engine.started)) + settings["interval_h"] * 3600,
               "games": []}
        try:
            pool = await get_pool()
        except Exception as e:
            out["error"] = out["error"] or str(e)
            pool = [(int(k), v.get("name", k)) for k, v in st["apps"].items()]
        for appid, name in pool:
            a = st["apps"].get(str(appid), {})
            g = {"appid": appid, "name": name, "keep": str(appid) in settings["keep"],
                 "current": a.get("current"), "had_own_art": bool(st["backed_up"].get(str(appid)))}
            cur_parts = (a.get("current") or "").split(".")
            g["quality"] = LABELS.get(cur_parts[1][:-1], "1080p") if len(cur_parts) == 3 else (
                "1080p" if a.get("current") else None)
            cur = a.get("current")
            if thumbs and cur and not g["keep"]:
                t = CACHE / str(appid) / (cur.split(".")[0] + ".thumb.jpg")
                if t.exists():
                    g["img"] = "data:image/jpeg;base64," + base64.b64encode(t.read_bytes()).decode()
            out["games"].append(g)
        return out

    async def shuffle(self):
        engine.start("shuffle", lambda: engine.rotate())
        return {"ok": True}

    async def shuffle_one(self, appid):
        engine.start("shuffle game", lambda: engine.rotate(only=int(appid)))
        return {"ok": True}

    async def keep(self, appid, on):
        engine.start("keep", lambda: engine.keep(int(appid), bool(on)))
        return {"ok": True}

    async def restore(self):
        engine.start("restore", lambda: engine.restore())
        return {"ok": True}

    async def set_upscale(self, on):
        s = load_settings()
        s["upscale"] = bool(on)
        save_settings(s)
        if on and not upscaler_ready() and upscaler_state["status"] != "installing":
            asyncio.get_event_loop().create_task(install_upscaler())
        return {"ok": True}

    async def set_resolution(self, value):
        if value != "auto" and value not in SIZES:
            return {"ok": False, "error": "unsupported size"}
        s = load_settings()
        s["resolution"] = value
        save_settings(s)
        return {"ok": True}

    async def set_interval(self, hours):
        hours = int(hours)
        if hours not in INTERVALS:
            return {"ok": False, "error": "unsupported interval"}
        s = load_settings()
        s["interval_h"] = hours
        save_settings(s)
        return {"ok": True}

    async def _main(self):
        RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
        try:
            st = load_state()
            for f in CACHE.glob("*/*.4k.jpg"):
                f.rename(f.with_name(f.name.replace(".4k.jpg", ".2160p.jpg")))
            for a in st["apps"].values():
                if a.get("current", "").endswith(".4k.jpg"):
                    a["current"] = a["current"].replace(".4k.jpg", ".2160p.jpg")
            save_state(st)
        except Exception as e:
            log.error("cache migration: %s", e)
        engine.task = asyncio.get_event_loop().create_task(engine.scheduler())
        log.info("Screensaver Art started (data in %s)", RUNTIME_DIR)

    async def _unload(self):
        if engine.task:
            engine.task.cancel()
            try:
                await asyncio.wait_for(engine.task, 2)
            except (asyncio.CancelledError, asyncio.TimeoutError, Exception):
                pass
        log.info("Screensaver Art stopped")
