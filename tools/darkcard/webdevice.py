#!/usr/bin/env python3
"""Browser-accessible virtual Cardputer Zero.

Runs a second, isolated DarkCard launcher with an in-memory screen and key
queue. The web page streams that screen as PNG and sends browser keypad events
into the same launcher code, so payloads, Wi-Fi setup and the Kali terminal all
behave exactly like the on-device session without touching the real framebuffer
or TCA8418 keyboard.
"""

from __future__ import annotations

import argparse
import base64
import binascii
import io
import json
import os
import re
import struct
import sys
import tempfile
import threading
import time
import urllib.parse
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from PIL import Image

try:
    from evdev import UInput, ecodes
    _EVDEV_OK = True
except Exception:
    UInput = None  # type: ignore[assignment]
    ecodes = None  # type: ignore[assignment]
    _EVDEV_OK = False

HERE = Path(__file__).resolve().parent
DEVICE_SHELL = HERE / "cp0-dark.png"
sys.path.insert(0, str(HERE))

import launcher  # noqa: E402
from ui import KEY_NAMES  # noqa: E402

PORT = int(os.environ.get("DARKCARD_WEB_PORT", "8080"))
DATA = Path(os.environ.get(
    "DARKCARD_DATA", str(Path.home() / ".local/share/darkcard")))
FILE_SUFFIXES = {".cap", ".pcap", ".csv", ".json", ".jsonl", ".log",
                 ".md", ".html", ".pdf", ".txt", ".zip"}
MODIFIERS = {"shift", "sym", "fn", "ctrl", "alt"}
MAX_BODY = 65536
MAX_DOWNLOAD = 64 * 1024 * 1024
KEY_CODES: dict[str, int] = {}
for _code, _name in KEY_NAMES.items():
    KEY_CODES.setdefault(_name, _code)
ALLOWED_KEYS = set(KEY_CODES)


def _real_fb_path() -> str | None:
    """Return the physical LCD framebuffer when running on a real Cardputer."""
    for candidate in (os.environ.get("DARKCARD_FB"),
                      "/dev/fb_lcd", "/dev/fb0", "/dev/fb1"):
        if candidate and os.path.exists(candidate):
            return candidate
    return None


def capture_real_frame() -> tuple[bytes, int] | None:
    """Read the physical framebuffer and return (png_bytes, mtime_ns).

    The device draws RGB565 to the ST7789 framebuffer; convert it to the same
    PNG the virtual screen serves so the web UI can mirror the actual Cardputer.
    """
    fb = _real_fb_path()
    if not fb:
        return None
    try:
        raw = Path(fb).read_bytes()[:launcher.W * launcher.H * 2]
        if len(raw) < launcher.W * launcher.H * 2:
            return None
        out = bytearray(launcher.W * launcher.H * 3)
        j = 0
        for i in range(0, len(raw) - 1, 2):
            pixel = struct.unpack_from("<H", raw, i)[0]
            out[j] = (pixel >> 11) * 255 // 31
            out[j + 1] = ((pixel >> 5) & 63) * 255 // 63
            out[j + 2] = (pixel & 31) * 255 // 31
            j += 3
        image = Image.frombytes("RGB", (launcher.W, launcher.H), bytes(out))
        buf = io.BytesIO()
        image.save(buf, format="PNG")
        return buf.getvalue(), time.monotonic_ns()
    except (OSError, ValueError, struct.error):
        return None


_PHYSICAL_KEY_LOCK = threading.Lock()
_PHYSICAL_KEY_DEV = None
_PHYSICAL_KEY_FAILED = False


def _physical_key_device():
    """Lazily create a uinput device the physical launcher can hot-plug.

    The device name contains "darkcard-web" so ui.keyboard_candidates() picks
    it up and the on-device Keyboard rescan opens it within a few seconds.
    """
    global _PHYSICAL_KEY_DEV, _PHYSICAL_KEY_FAILED
    if _PHYSICAL_KEY_DEV is not None or _PHYSICAL_KEY_FAILED:
        return _PHYSICAL_KEY_DEV
    if not _EVDEV_OK:
        _PHYSICAL_KEY_FAILED = True
        return None
    with _PHYSICAL_KEY_LOCK:
        if _PHYSICAL_KEY_DEV is not None or _PHYSICAL_KEY_FAILED:
            return _PHYSICAL_KEY_DEV
        try:
            caps = {ecodes.EV_KEY: sorted(set(KEY_CODES.values()))}
            _PHYSICAL_KEY_DEV = UInput(
                caps, name="darkcard-web-keypad", bustype=ecodes.BUS_USB)
        except Exception:
            _PHYSICAL_KEY_FAILED = True
            return None
        return _PHYSICAL_KEY_DEV


def inject_physical_key(name: str, value: int = 1) -> bool:
    """Inject a key press/release into the physical Cardputer input stack."""
    if name not in ALLOWED_KEYS and name not in MODIFIERS:
        return False
    dev = _physical_key_device()
    if dev is None:
        return False
    code = KEY_CODES.get(name)
    if not code:
        return False
    try:
        dev.write(ecodes.EV_KEY, code, int(value))
        dev.syn()
        return True
    except Exception:
        return False

HTML = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>DarkCard Virtual Zero</title>
<style>
:root{--bg:#0a0b0a;--panel:#121412;--line:#37423a;--green:#8eaa7e;
      --cyan:#688f89;--white:#c2c4b6;--red:#b05b4c;--dim:#55634f}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--white);
     font:13px/1.4 ui-monospace,DejaVu Sans Mono,monospace;
     background-image:repeating-linear-gradient(0deg,rgba(255,255,255,.018) 0 1px,transparent 1px 3px)}
header{display:flex;align-items:baseline;gap:16px;padding:10px 14px;
       border-bottom:1px solid var(--line);background:var(--panel);
       flex-wrap:wrap}
h1{margin:0;font-size:15px;letter-spacing:2px;color:var(--green)}
#status{color:var(--cyan);font-size:11px}
#observer{margin-left:auto}
#api-keys{color:var(--cyan);border-color:var(--cyan)}
#token-panel{scroll-margin-top:12px}
main{display:grid;grid-template-columns:minmax(320px,1260px) 360px;
     gap:14px;padding:14px;align-items:start}
.side{display:grid;gap:14px;align-content:start}
@media(max-width:1400px){main{grid-template-columns:minmax(320px,960px) 360px}}
@media(max-width:1180px){main{grid-template-columns:1fr}}
@media(max-width:640px){main{padding:8px;gap:8px}
 header{padding:8px}h1{font-size:13px}button{min-height:34px}
 .row{grid-template-columns:repeat(6,1fr)}
 #lcd{image-rendering:auto}}
.panel{border:1px solid var(--line);background:var(--panel);padding:10px}
.device{position:relative;width:100%;max-width:1260px;margin:0 auto;
        line-height:0}
.device-shell{display:block;width:100%;height:auto;user-select:none;
              -webkit-user-drag:none}
.device-layer{position:absolute;inset:0;line-height:normal}
#lcd{position:absolute;left:24.6032%;top:5.1852%;width:50.7937%;
     height:41.9753%;image-rendering:pixelated;border:0;background:#000;
     box-shadow:0 0 0 2px #050705,0 0 14px rgba(0,0,0,.85);border-radius:2px}
#device-keys button{position:absolute;padding:0;margin:0;min-height:0;
     background:transparent;border:1px solid transparent;border-radius:4px;
     color:transparent;font-size:0;cursor:pointer}
#device-keys button:hover,#device-keys button:focus-visible{
     border-color:rgba(142,170,126,.85);background:rgba(142,170,126,.14);
     outline:none}
#device-keys button.active{border-color:rgba(104,143,137,.95);
     background:rgba(104,143,137,.22)}
#device-keys button.ok:hover,#device-keys button.ok:focus-visible{
     border-color:rgba(194,196,182,.9);background:rgba(194,196,182,.12)}
.help{margin:8px 0 0;color:var(--dim);font-size:11px}
.keys{display:grid;gap:4px}
.row{display:grid;grid-template-columns:repeat(12,1fr);gap:4px}
button{font:11px ui-monospace,monospace;color:var(--white);
       background:#171a16;border:1px solid var(--line);border-radius:2px;
       min-height:30px;cursor:pointer}
button:hover{border-color:var(--green);color:var(--green)}
button.active{background:#1c241d;border-color:var(--green);color:var(--green)}
button.wide{grid-column:span 2}
button.ok{color:var(--green);border-color:var(--dim)}
button.term{display:block;width:100%;min-height:38px;margin:8px 0 0;
       color:var(--green);border-color:var(--green);background:#182018;
       letter-spacing:1px}
.legend{margin-bottom:8px;color:var(--cyan);font-size:11px}
#url{display:block;padding:8px;border:1px dashed var(--line);color:var(--green);
     word-break:break-all;font-size:13px}
#files,#logs{max-height:150px;overflow:auto;font-size:11px;color:var(--white)}
#files a{display:block;color:var(--cyan);text-decoration:none;
     padding:2px 0;border-bottom:1px solid rgba(255,255,255,.04)}
#files a:hover{color:var(--green)}
#logs{margin:0;white-space:pre-wrap;color:var(--dim)}
.tokenrow{display:grid;gap:3px;margin:8px 0}
.tokenrow label{color:var(--cyan);font-size:11px}
.badge{color:var(--green);border:1px solid var(--line);padding:0 5px;
       margin-left:6px;font-size:10px}
input[type=password]{width:100%;padding:6px 8px;color:var(--white);
       background:#0d0f0d;border:1px solid var(--line);border-radius:2px;
       font:12px ui-monospace,DejaVu Sans Mono,monospace}
input[type=password]:focus{outline:none;border-color:var(--green)}
#save-tokens{width:100%;min-height:32px;margin-top:4px;color:var(--green);
       border-color:var(--green);background:#182018;letter-spacing:1px}
#config-status{min-height:16px;margin-top:6px;color:var(--dim);font-size:11px}
#wardrive-panel .metrics{display:grid;grid-template-columns:1fr 1fr;gap:4px 10px;margin:6px 0}
#wardrive-panel .metric{border-bottom:1px solid rgba(255,255,255,.05);padding:2px 0}
#wardrive-panel .metric b{color:var(--green);font-weight:normal}
#wardrive-live{color:var(--cyan)}
</style>
</head>
<body>
<header><h1>DARKCARD // VIRTUAL ZERO</h1><span id="status">connecting...</span>
  <span id="token-badge" class="badge">TOKENS: --</span>
  <button id="api-keys" type="button">API KEYS</button>
  <button id="mirror" type="button">MIRROR: VIRTUAL</button>
  <button id="observer" type="button">OBSERVER: OFF</button></header>
<main>
  <section class="device" id="device" aria-label="Virtual Cardputer Zero">
    <img class="device-shell" src="/device-shell.png" alt="Cardputer Zero shell">
    <div class="device-layer">
      <img id="lcd" src="/frame.png" alt="Virtual Cardputer Zero LCD">
      <div id="device-keys" aria-label="Cardputer Zero keypad"></div>
    </div>
  </section>
  <section class="panel" id="virtual-controls">
    <button id="term" class="term" type="button">OPEN KALI TERMINAL (T) // runs on the card</button>
    <p class="help">Same launcher, payloads and Kali terminal as the device.
       Click the printed keys on the shell, or use your keyboard. The button
       (or `T`) opens a real Kali shell on the card, not in the browser.
       F/X/Z/C are the original arrows; OK activates and ESC backs out.</p>
  </section>
  <section class="side">
  <section class="panel" id="token-panel">
    <div class="legend">WARDRIVE UPLOAD TOKENS // WiGLE + WDGoWars</div>
    <div class="tokenrow">
      <label for="wigle-name">WiGLE API NAME <span id="wigle-name-state" class="badge">...</span></label>
      <input id="wigle-name" type="password" autocomplete="off" spellcheck="false" placeholder="API Name from wigle.net/account">
    </div>
    <div class="tokenrow">
      <label for="wigle-token">WiGLE API TOKEN <span id="wigle-token-state" class="badge">...</span></label>
      <input id="wigle-token" type="password" autocomplete="off" spellcheck="false" placeholder="API Token from wigle.net/account">
    </div>
    <div class="tokenrow">
      <label for="wdg-key">WDGoWars API KEY <span id="wdg-state" class="badge">...</span></label>
      <input id="wdg-key" type="password" autocomplete="off" spellcheck="false" placeholder="64-character hex key">
    </div>
    <button id="save-tokens" type="button">SAVE TOKENS TO CARD</button>
    <div id="config-status">Reading saved state...</div>
    <p class="help">WiGLE has two separate values on
       <b>wigle.net/account</b>: enter the API Name and API Token above. The
       card combines them into HTTP Basic auth for uploads. Tokens stay on the
       card in an owner-only file and are never echoed to this page. Blank
       fields keep the existing value. Use WIGLE UPLOAD, WDG UPLOAD or
       UPLOAD BOTH in the wardrive payload. The header API KEYS button jumps
       back to this panel.</p>
  </section>
  <section class="panel" id="wardrive-panel">
    <div class="legend">WARDRIVE LIVE // read-only snapshot</div>
    <div class="metrics">
      <div class="metric">STATE <b id="wd-state">--</b></div>
      <div class="metric">IFACE <b id="wd-iface">--</b></div>
      <div class="metric">AP / BLE <b id="wd-ap">--</b></div>
      <div class="metric">CLIENTS <b id="wd-clients">--</b></div>
      <div class="metric">GPS <b id="wd-gps">--</b></div>
      <div class="metric">ACC <b id="wd-acc">--</b></div>
      <div class="metric">QUALITY <b id="wd-quality">--</b></div>
      <div class="metric">QUEUE <b id="wd-queue">--</b></div>
    </div>
    <div id="wardrive-live">no wardrive session yet</div>
    <p class="help">Published by the wardrive payload every few seconds.
       This panel is read-only: use the virtual keypad to control the card.</p>
  </section>
  <section class="panel">
    <div class="legend">Click a modifier once for a one-shot, or use your keyboard.</div>
    <div id="keys" class="keys"></div>
    <p class="help">Esc returns. OK opens/runs. SHIFT capitalises, CTRL/ALT
       send control prefixes, FN toggles function keys. SYM switches this
       keypad to the blue symbol layer; click SYM again (BASE) to return.</p>
  </section>
  <section class="panel">
    <div class="legend">ACCESS URL / evidence files</div>
    <code id="url">detecting...</code>
    <p class="help">No QR library is shipped on the device; open this URL on
       the same network, or scan a QR generated from it by another device.</p>
    <div id="files">loading files...</div>
  </section>
  <section class="panel">
    <div class="legend">LIVE DEVICE LOG</div>
    <pre id="logs">waiting...</pre>
  </section>
  </section>
</main>
<script>
const ROWS = [
  [["ESC","esc"],["1","1"],["2","2"],["3","3"],["4","4"],["5","5"],
   ["6","6"],["7","7"],["8","8"],["9","9"],["0","0"],["BS","bs"]],
  [["TAB","tab"],["Q","q"],["W","w"],["E","e"],["R","r"],["T","t"],
   ["Y","y"],["U","u"],["I","i"],["O","o"],["P","p"],["@","@"]],
  [["CTRL","ctrl","mod"],["A","a"],["S","s"],["D","d"],["F","f"],["G","g"],
   ["H","h"],["J","j"],["K","k"],["L","l"],["OK","ok","ok"]],
  [["SHIFT","shift","mod"],["Z","z"],["X","x"],["C","c"],["V","v"],["B","b"],
   ["N","n"],["M","m"],[",",","],[".","."],["/","/"],["FN","fn","mod"]],
  [["SYM","sym","mod"],["ALT","alt","mod"],["SPACE","space","wide"]]
];
const SYM_ROWS = [
  [["!","!"],["@","@"],["#","#"],["$","$"],["%","%"],["^","^"],
   ["&","&"],["*","*"],["(","("],[")",")"],["BS","bs"]],
  [["`","`"],["~","~"],["_","_"],["-","-"],["+","+"],["=","="],
   ["[","["],["]","]"],["{","{"],["}","}"],["ESC","esc"]],
  [["SYM","sym","mod"],[";",";"],[":",":"],["'","'"],["\"","\""],
   ["<","<"],[">",">"],["\\","\\"],["|","|"],[",",","],["?","?"]],
  [["BASE","sym","mod"],["FN","fn","mod"],["SHIFT","shift","mod"],
   ["CTRL","ctrl","mod"],["ALT","alt","mod"],["SPACE","space","wide"],
   ["OK","ok","ok"]]
];
const keypad = document.getElementById('keys');
const latched = new Set();
const DEVICE_KEYS = [
  ["1","1",8,195,50,47],["2","2",65,195,50,47],
  ["3","3",122,195,50,47],["4","4",179,195,50,47],
  ["5","5",236,195,50,47],["6","6",293,195,50,47],
  ["7","7",350,195,50,47],["8","8",407,195,50,47],
  ["9","9",464,195,50,47],["0","0",521,195,50,47],
  ["BS","bs",578,195,50,47],

  ["SYM","sym",8,244,50,47,"mod"],["Q","q",65,244,50,47],
  ["W","w",122,244,50,47],["E","e",179,244,50,47],
  ["R","r",236,244,50,47],["T","t",293,244,50,47],
  ["Y","y",350,244,50,47],["U","u",407,244,50,47],
  ["I","i",464,244,50,47],["O","o",521,244,50,47],
  ["P","p",578,244,50,47],

  ["SHIFT","shift",8,293,50,47,"mod"],["A","a",65,293,50,47],
  ["S","s",122,293,50,47],["D","d",179,293,50,47],
  ["F","f",236,293,50,47],["G","g",293,293,50,47],
  ["H","h",350,293,50,47],["J","j",407,293,50,47],
  ["K","k",464,293,50,47],["L","l",521,293,50,47],
  ["OK","ok",578,293,50,47,"ok"],

  ["FN","fn",8,342,50,47,"mod"],["CTRL","ctrl",65,342,50,47,"mod"],
  ["ALT","alt",122,342,50,47,"mod"],["Z","z",179,342,50,47],
  ["X","x",236,342,50,47],["C","c",293,342,50,47],
  ["V","v",350,342,50,47],["B","b",407,342,50,47],
  ["N","n",464,342,50,47],["M","m",521,342,50,47],
  ["SPACE","space",578,342,50,47],

  ["ESC","esc",8,142,67,52],["TAB","tab",575,142,48,52]
];
const deviceKeypad = document.getElementById('device-keys');
function renderDeviceKeys(){
  deviceKeypad.replaceChildren();
  for(const [label,key,x,y,w,h,kind] of DEVICE_KEYS){
    const b=document.createElement('button'); b.type='button';
    b.dataset.key=key; if(kind) b.dataset.kind=kind;
    b.style.left=(x/630*100).toFixed(4)+'%';
    b.style.top=(y/405*100).toFixed(4)+'%';
    b.style.width=(w/630*100).toFixed(4)+'%';
    b.style.height=(h/405*100).toFixed(4)+'%';
    b.setAttribute('aria-label',label); b.title=label;
    if(kind==='mod' && latched.has(key)) b.classList.add('active');
    if(kind==='ok') b.classList.add('ok');
    b.onclick=()=>pressButton(key,kind);
    deviceKeypad.appendChild(b);
  }
}
const NAMED = {Enter:'ok',Escape:'esc',Backspace:'bs',Tab:'tab',' ':'space',
  ArrowUp:'up',ArrowDown:'down',ArrowLeft:'left',ArrowRight:'right',
  Delete:'del',Insert:'insert',Home:'home',End:'end',PageUp:'pgup',PageDown:'pgdn'};

function renderKeys(){
  keypad.innerHTML='';
  for(const row of (latched.has('sym') ? SYM_ROWS : ROWS)){
    const div=document.createElement('div'); div.className='row';
    for(const [label,key,kind] of row){
      const b=document.createElement('button'); b.textContent=label;
      b.dataset.key=key; if(kind) b.dataset.kind=kind;
      if(kind==='mod' && latched.has(key)) b.classList.add('active');
      if(kind==='ok') b.classList.add('ok');
      if(label==='SPACE') b.classList.add('wide');
      b.onclick=()=>pressButton(key,kind);
      div.appendChild(b);
    }
    keypad.appendChild(div);
  }
}

let observer=false;
let mirrorDevice=false, mirrorInit=false;
function sendKey(key,mods){
  if(observer) return;
  const target = mirrorDevice ? 'device' : 'virtual';
  fetch('/api/key',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({key:key,mods:mods,target:target})}).catch(()=>{});
  latched.clear(); renderKeys(); renderDeviceKeys();
}

function pressButton(key,kind){
  if(kind==='mod'){
    if(latched.has(key)) latched.delete(key); else latched.add(key);
    renderKeys(); renderDeviceKeys(); return;
  }
  sendKey(key,[...latched]);
}

document.getElementById('term').onclick=()=>sendKey('t', []);
document.getElementById('api-keys').onclick=()=>{
  document.getElementById('token-panel').scrollIntoView(
    {behavior:'smooth',block:'start'});
  document.getElementById('wigle-name').focus({preventScroll:true});
};

window.addEventListener('keydown',e=>{
  if(e.target && /^(INPUT|TEXTAREA|SELECT)$/.test(e.target.tagName)) return;
  if(e.target && e.target.closest && e.target.closest('button')) return;
  if(['Shift','Control','Alt','Meta','Fn'].includes(e.key)){e.preventDefault();return;}
  let key=NAMED[e.key]; let mods=[];
  if(!key && /^F\d+$/.test(e.key)) key=e.key.toLowerCase();
  if(!key && e.key.length===1){
    key=e.key;
    if(e.shiftKey && /^[a-z]$/i.test(key)){mods.push('shift');key=key.toLowerCase();}
    if(e.ctrlKey) mods.push('ctrl');
    if(e.altKey) mods.push('alt');
    if(e.metaKey) mods.push('fn');
  }
  if(!key) return;
  e.preventDefault(); sendKey(key,mods);
});

let lastSeq=-1;
let auxAt=0;
async function refreshAux(){
  try{
    const [u,f,l]=await Promise.all([
      fetch('/api/url',{cache:'no-store'}).then(r=>r.json()),
      fetch('/api/files',{cache:'no-store'}).then(r=>r.json()),
      fetch('/api/logs',{cache:'no-store'}).then(r=>r.json())]);
    document.getElementById('url').textContent=u.url||'device-ip';
    const list=document.getElementById('files');
    list.replaceChildren();
    for(const x of (f.files||[])){
      const a=document.createElement('a');
      a.href='/api/download?path='+encodeURIComponent(x.path);
      a.textContent=x.name;
      list.appendChild(a);
    }
    if(!(f.files||[]).length) list.textContent='no evidence files yet';
    document.getElementById('logs').textContent=(l.lines||[]).slice(-20).join('\n')||'no log lines';
    refreshWardrive();
  }catch(_){}
}
async function refreshWardrive(){
  try{
    const w=await fetch('/api/wardrive',{cache:'no-store'}).then(r=>r.json());
    const set=(id,text)=>{document.getElementById(id).textContent=text;};
    set('wd-state', w.available?((w.running?'LIVE':w.note||'IDLE')+' '+w.source):'--');
    set('wd-iface', w.interface||'--');
    set('wd-ap', (w.observations||0)+' / '+(w.ble||0));
    set('wd-clients', w.clients||0);
    const g=w.gps||{};
    set('wd-gps', g.indicator||'--');
    set('wd-acc', g.usable?((g.accuracy||0).toFixed(0)+'m'):'--');
    const c=w.capture||{};
    set('wd-quality', (c.confidence||0)+'/100');
    const p=c.pending||{};
    set('wd-queue', 'W'+(p.wigle||0)+'D'+(p.wdg||0));
    set('wardrive-live', w.available?
      ('v'+w.version+' // '+w.adapter+' // '+(w.last_upload||'idle')):
      'no wardrive session yet');
  }catch(_){}
}
async function poll(){
  try{
    const r=await fetch('/api/status',{cache:'no-store'});
    const s=await r.json();
    observer=!!s.observer;
    if(!mirrorInit){
      mirrorDevice=!!s.real_fb;
      mirrorInit=true;
    }
    document.getElementById('observer').textContent=
      `OBSERVER: ${observer?'ON':'OFF'}`;
    document.getElementById('mirror').textContent=
      `MIRROR: ${mirrorDevice?'DEVICE':'VIRTUAL'}`;
    const mode = mirrorDevice ? 'device mirror' :
      (observer ? 'read-only' : 'virtual session');
    document.getElementById('status').textContent=
      `v${s.version} // ${s.status} // ${mode}`;
    if(mirrorDevice){
      document.getElementById('lcd').src='/frame.png?source=device&t='+Date.now();
    }else if(s.screen!==lastSeq){
      lastSeq=s.screen;
      document.getElementById('lcd').src='/frame.png?seq='+s.screen+'&t='+Date.now();
    }
    if(Date.now()-auxAt>2000){auxAt=Date.now();refreshAux();}
  }catch(_){document.getElementById('status').textContent='offline';}
  setTimeout(poll, mirrorDevice ? 350 : 150);
}
document.getElementById('mirror').onclick=()=>{
  mirrorDevice=!mirrorDevice;
  document.getElementById('mirror').textContent=
    `MIRROR: ${mirrorDevice?'DEVICE':'VIRTUAL'}`;
};
document.getElementById('observer').onclick=()=>{
  fetch('/api/observer',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({observer:!observer})}).then(r=>r.json()).then(s=>{
    observer=!!s.observer;
    document.getElementById('observer').textContent=
      `OBSERVER: ${observer?'ON':'OFF'}`;
  }).catch(()=>{});
};
async function loadConfig(){
  try{
    const c=await fetch('/api/config',{cache:'no-store'}).then(r=>r.json());
    const wn=!!c.wigle_api_name, wt=!!c.wigle_api_token;
    const d=!!c.wdgwars_key, w=!!c.wigle_ready;
    document.getElementById('wigle-name-state').textContent=wn?'SET':'EMPTY';
    document.getElementById('wigle-token-state').textContent=wt?'SET':'EMPTY';
    document.getElementById('wdg-state').textContent=d?'SET':'EMPTY';
    document.getElementById('token-badge').textContent=
      `TOKENS: ${w?'W':'-'}${d?'D':'-'}`;
  }catch(_){
    document.getElementById('config-status').textContent='token status unavailable';
    document.getElementById('token-badge').textContent='TOKENS: ??';
  }
}
async function saveTokens(){
  const name=document.getElementById('wigle-name').value.trim();
  const token=document.getElementById('wigle-token').value.trim();
  const wdg=document.getElementById('wdg-key').value.trim();
  const body={};
  if(name) body.wigle_api_name=name;
  if(token) body.wigle_api_token=token;
  if(wdg) body.wdgwars_key=wdg;
  const out=document.getElementById('config-status');
  if(!Object.keys(body).length){out.textContent='ENTER AT LEAST ONE TOKEN';return;}
  try{
    const r=await fetch('/api/config',{method:'POST',
      headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
    const s=await r.json();
    out.textContent=s.ok?('SAVED '+(s.saved||[]).join(' + ')):
      ('FAILED '+(s.error||r.status));
    if(s.ok){
      document.getElementById('wigle-name').value='';
      document.getElementById('wigle-token').value='';
      document.getElementById('wdg-key').value='';
    }
  }catch(_){out.textContent='SAVE FAILED';}
  loadConfig();
}
document.getElementById('save-tokens').onclick=saveTokens;
renderKeys(); renderDeviceKeys(); poll(); loadConfig();
</script>
</body>
</html>
"""

class WebScreen:
    """In-memory replacement for /dev/fb{lcd} that the browser can poll."""

    path = "web://lcd"

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.image = Image.new("RGB", (launcher.W, launcher.H), (10, 11, 10))
        self.version = 0

    def show(self, image: Image.Image) -> None:
        with self.lock:
            self.image = image.convert("RGB")
            self.version += 1

    def clear(self) -> None:
        self.show(Image.new("RGB", (launcher.W, launcher.H), (0, 0, 0)))

    def png(self) -> tuple[bytes, int]:
        with self.lock:
            buffer = io.BytesIO()
            self.image.save(buffer, format="PNG")
            return buffer.getvalue(), self.version

    def close(self) -> None:
        pass


class WebKeys:
    """Thread-safe key queue that mirrors evdev press/release events."""

    path = "/dev/input/virtual-cardputer"
    paths = [path]
    last_code = 0

    def __init__(self) -> None:
        self.events: deque[tuple[str, int, int]] = deque()
        self.condition = threading.Condition()
        self.closed = False

    def push(self, name: str, value: int = 1) -> None:
        if name not in ALLOWED_KEYS and name not in MODIFIERS:
            raise ValueError(f"unknown virtual key: {name}")
        with self.condition:
            self.events.append((name, value, KEY_CODES.get(name, 0)))
            self.condition.notify()

    def read_event(self, timeout: float = 0.2) -> tuple[str, int, int] | None:
        deadline = time.monotonic() + timeout
        with self.condition:
            while not self.events:
                if self.closed:
                    return None
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                self.condition.wait(remaining)
            event = self.events.popleft()
            self.last_code = event[2]
            return event

    def read(self, timeout: float = 0.2) -> str | None:
        """App-compatible view: next pressed key name (modifiers included)."""
        deadline = time.monotonic() + timeout
        while True:
            event = self.read_event(max(0.0, deadline - time.monotonic()))
            if event is None:
                return None
            name, value, _code = event
            if value in (1, 2):
                return name

    def close(self) -> None:
        with self.condition:
            self.closed = True
            self.condition.notify_all()


def local_address(port: int) -> str:
    raw = launcher.run(["ip", "-4", "-brief", "addr"], timeout=4)
    match = re.search(
        r"\b(10\.\d+|172\.(?:1[6-9]|2\d|3[01])\.|192\.168\.)\S*", raw)
    host = match.group(0).split("/", 1)[0] if match else "device-ip"
    return f"http://{host}:{port}"


def _data_root() -> Path:
    root = DATA if DATA.is_dir() else Path("/tmp/darkcard-data")
    root.mkdir(parents=True, exist_ok=True)
    return root


def _list_files() -> list[dict[str, str]]:
    root = _data_root()
    found: list[dict[str, str]] = []
    try:
        for path in root.rglob("*"):
            if not path.is_file() or path.suffix.lower() not in FILE_SUFFIXES:
                continue
            if _is_hidden_file(path, root):
                continue
            try:
                relative = path.relative_to(root).as_posix()
            except ValueError:
                continue
            found.append({"name": relative, "path": relative})
            if len(found) >= 200:
                break
    except OSError:
        pass
    return sorted(found, key=lambda item: item["name"])


def _safe_file(raw: str) -> Path | None:
    if not raw:
        return None
    root = _data_root().resolve()
    candidate = (root / urllib.parse.unquote(raw)).resolve()
    if root not in candidate.parents and candidate != root:
        return None
    if not candidate.is_file() or candidate.suffix.lower() not in FILE_SUFFIXES:
        return None
    if _is_hidden_file(candidate, root):
        return None
    return candidate


def _log_lines() -> list[str]:
    try:
        text = Path(launcher.DEBUG_LOG).read_text(
            encoding="utf-8", errors="replace")
        return [line.strip() for line in text.splitlines() if line.strip()][-50:]
    except OSError:
        return []


WARDROVE_CONFIG = Path("wardrive") / "config.json"
WARDROVE_STATUS = Path("wardrive") / "status.json"
TOKEN_KEYS = ("wigle_api_name", "wigle_api_token", "wigle_token",
              "wdgwars_key")
# The HTTP server is threaded: serialise the read-modify-write cycle so two
# simultaneous token saves cannot clobber each other or share one temp file.
_TOKEN_LOCK = threading.RLock()


def _wardrive_config() -> Path:
    return _data_root() / WARDROVE_CONFIG


def _is_hidden_file(path: Path, root: Path) -> bool:
    """Keep the wardrive token file out of the unauthenticated file browser."""
    try:
        relative = path.relative_to(root).as_posix()
    except ValueError:
        return True
    return relative in (WARDROVE_CONFIG.as_posix(),
                        WARDROVE_STATUS.as_posix())


def _int(value) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _float(value) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def _wardrive_status() -> dict:
    """Read the payload's snapshot as an allow-listed, read-only response."""
    try:
        raw = json.loads(
            (_data_root() / WARDROVE_STATUS).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"ok": True, "available": False}
    if not isinstance(raw, dict):
        return {"ok": True, "available": False}
    gps = raw.get("gps") if isinstance(raw.get("gps"), dict) else {}
    capture = raw.get("capture") if isinstance(raw.get("capture"), dict) else {}
    pending = capture.get("pending") if isinstance(
        capture.get("pending"), dict) else {}
    return {
        "ok": True, "available": True,
        "tool": str(raw.get("tool") or "Wardrive"),
        "version": str(raw.get("version") or ""),
        "running": bool(raw.get("running")),
        "source": str(raw.get("source") or "-"),
        "interface": str(raw.get("interface") or ""),
        "note": str(raw.get("note") or ""),
        "adapter": str(raw.get("adapter") or ""),
        "observations": _int(raw.get("observations")),
        "wifi": _int(raw.get("wifi")), "ble": _int(raw.get("ble")),
        "clients": _int(raw.get("clients")),
        "gps": {
            "indicator": str(gps.get("indicator") or "--"),
            "mode": _int(gps.get("mode")), "sats": _int(gps.get("sats")),
            "latitude": _float(gps.get("latitude")),
            "longitude": _float(gps.get("longitude")),
            "accuracy": _float(gps.get("accuracy")),
            "fresh": bool(gps.get("fresh")), "usable": bool(gps.get("usable")),
            "cap": str(gps.get("cap") or "N/A"),
        },
        "capture": {
            "files": _int(capture.get("files")),
            "confidence": _int(capture.get("confidence")),
            "pending": {"wigle": _int(pending.get("wigle")),
                        "wdg": _int(pending.get("wdg"))},
            "health": capture.get("health") if isinstance(
                capture.get("health"), dict) else {},
        },
        "last_upload": str(raw.get("last_upload") or ""),
    }


def _read_tokens() -> dict:
    with _TOKEN_LOCK:
        try:
            value = json.loads(_wardrive_config().read_text(encoding="utf-8"))
            return value if isinstance(value, dict) else {}
        except (OSError, ValueError):
            return {}


def _token_flags() -> dict[str, bool]:
    """Report presence only; never send stored token values to the browser."""
    cfg = _read_tokens()
    name = bool(str(cfg.get("wigle_api_name") or "").strip())
    token = bool(str(cfg.get("wigle_api_token") or "").strip())
    combined = bool(cfg.get("wigle_token") or cfg.get("wigle"))
    return {
        "wigle_api_name": name,
        "wigle_api_token": token,
        "wigle_token": combined,
        "wigle_ready": (name and token) or combined,
        "wdgwars_key": bool(cfg.get("wdgwars_key") or cfg.get("wdg_key") or
                            cfg.get("wdg")),
    }


def _normalise_wigle(value: str) -> str:
    value = value.strip()
    if any(c in value for c in "\r\n"):
        raise ValueError("token contains a line break")
    if value.lower().startswith("basic "):
        encoded = value[6:].strip()
        try:
            base64.b64decode(encoded, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ValueError("invalid Basic token") from exc
        if not encoded:
            raise ValueError("invalid Basic token")
        return "Basic " + encoded
    if ":" in value:
        token = base64.b64encode(value.encode("utf-8")).decode("ascii")
        return "Basic " + token
    return value


def _save_tokens(updates: dict[str, str]) -> list[str]:
    """Merge only supported token keys and preserve unrelated config values."""
    with _TOKEN_LOCK:
        cfg = _read_tokens()
        saved: list[str] = []
        for key in ("wigle_api_name", "wigle_api_token"):
            value = updates.get(key)
            if value:
                value = value.strip()
                if any(c in value for c in "\r\n"):
                    raise ValueError("token contains a line break")
                cfg[key] = value
                saved.append(key)
        if updates.get("wigle_token"):
            cfg["wigle_token"] = _normalise_wigle(updates["wigle_token"])
            saved.append("wigle_token")
        if updates.get("wdgwars_key"):
            key = updates["wdgwars_key"].strip()
            if any(c in key for c in "\r\n"):
                raise ValueError("token contains a line break")
            cfg["wdgwars_key"] = key
            saved.append("wdgwars_key")
        if not saved:
            return []
        path = _wardrive_config()
        path.parent.mkdir(parents=True, exist_ok=True)
        # mkstemp creates the file 0600 before any secret is written.
        fd, tmp_name = tempfile.mkstemp(
            prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
        tmp = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(json.dumps(cfg, indent=2) + "\n")
            os.replace(tmp, path)
        finally:
            try:
                tmp.unlink()
            except OSError:
                pass
        return saved


def build_handler(screen: WebScreen, keys: WebKeys, ui: launcher.Launcher):
    state = {"observer": False, "lock": threading.RLock()}

    class Handler(BaseHTTPRequestHandler):
        server_version = "DarkCardVirtual/1.0"
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args) -> None:
            launcher.debug("web " + fmt % args)

        def reply(self, status: int, body: bytes, ctype: str,
                  extra: dict[str, str] | None = None) -> None:
            # Never reuse a connection after an error: the request body may not
            # have been consumed, and leaving it in the socket allows the next
            # pipelined request to bypass observer mode.
            if status >= 400:
                self.close_connection = True
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            for name, value in (extra or {}).items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(body)

        def fail_json(self, status: int, error: str) -> None:
            body = json.dumps({"ok": False, "error": error}).encode("utf-8")
            self.reply(status, body, "application/json")

        def json_body(self) -> dict | None:
            """Read one bounded JSON object, rejecting desync-prone requests."""
            transfer = self.headers.get("Transfer-Encoding", "").strip().lower()
            if transfer and transfer != "identity":
                self.fail_json(400, "chunked bodies are not supported")
                return None
            ctype = self.headers.get(
                "Content-Type", "").split(";", 1)[0].strip().lower()
            if ctype != "application/json":
                self.fail_json(400, "application/json required")
                return None
            try:
                length = int(self.headers.get("Content-Length") or "0")
            except (TypeError, ValueError):
                self.fail_json(400, "invalid content length")
                return None
            if length < 0 or length > MAX_BODY:
                self.fail_json(400, "invalid content length")
                return None
            data = self.rfile.read(length)
            if len(data) != length:
                self.fail_json(400, "short request body")
                return None
            try:
                payload = json.loads(data.decode("utf-8"))
            except (ValueError, UnicodeDecodeError) as exc:
                self.fail_json(400, str(exc))
                return None
            if not isinstance(payload, dict):
                self.fail_json(400, "JSON object required")
                return None
            return payload

        def get_response(self):
            raw_path, _, query = self.path.partition("?")
            path = raw_path
            params = urllib.parse.parse_qs(query)
            if path in ("/", "/index.html"):
                return 200, HTML.encode("utf-8"), "text/html; charset=utf-8", {}
            if path == "/frame.png":
                source = (params.get("source") or [""])[0]
                if source == "device":
                    captured = capture_real_frame()
                    if captured is not None:
                        data, seq = captured
                        return 200, data, "image/png", {"X-Screen-Seq": str(seq)}
                data, seq = screen.png()
                return 200, data, "image/png", {"X-Screen-Seq": str(seq)}
            if path == "/device-shell.png":
                try:
                    data = DEVICE_SHELL.read_bytes()
                except OSError:
                    return 404, b"not found", "text/plain", {}
                return 200, data, "image/png", {}
            if path == "/api/status":
                body = json.dumps({
                    "ok": True,
                    "version": launcher.ota.current_version(),
                    "screen": screen.version,
                    "status": ui.status,
                    "observer": state["observer"],
                    "real_fb": _real_fb_path() is not None,
                }).encode("utf-8")
                return 200, body, "application/json", {}
            if path == "/api/wardrive":
                body = json.dumps(_wardrive_status()).encode("utf-8")
                return 200, body, "application/json", {}
            if path == "/api/url":
                body = json.dumps(
                    {"url": local_address(self.server.server_port)}).encode()
                return 200, body, "application/json", {}
            if path == "/api/config":
                body = json.dumps(_token_flags()).encode("utf-8")
                return 200, body, "application/json", {}
            if path == "/api/files":
                body = json.dumps({"files": _list_files()}).encode()
                return 200, body, "application/json", {}
            if path == "/api/logs":
                body = json.dumps({"lines": _log_lines()}).encode()
                return 200, body, "application/json", {}
            if path == "/api/download":
                query = urllib.parse.parse_qs(
                    urllib.parse.urlsplit(self.path).query)
                target = _safe_file((query.get("path") or [""])[0])
                if target is None:
                    return 404, b"not found", "text/plain", {}
                try:
                    with target.open("rb") as handle:
                        data = handle.read(MAX_DOWNLOAD + 1)
                except OSError:
                    return 404, b"not found", "text/plain", {}
                if len(data) > MAX_DOWNLOAD:
                    return 413, b"file too large", "text/plain", {}
                name = urllib.parse.quote(target.name)
                extra = {"Content-Disposition":
                         f"attachment; filename*=UTF-8''{name}"}
                return 200, data, "application/octet-stream", extra
            return 404, b"not found", "text/plain", {}

        def do_GET(self) -> None:  # noqa: N802
            status, body, ctype, extra = self.get_response()
            self.reply(status, body, ctype, extra)

        def do_HEAD(self) -> None:  # noqa: N802
            status, body, ctype, extra = self.get_response()
            if status >= 400:
                self.close_connection = True
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            for name, value in (extra or {}).items():
                self.send_header(name, value)
            self.end_headers()

        def do_POST(self) -> None:  # noqa: N802
            path = self.path.split("?", 1)[0]
            if path == "/api/observer":
                payload = self.json_body()
                if payload is None:
                    return
                desired = payload.get("observer")
                if not isinstance(desired, bool):
                    self.fail_json(400, "observer must be a boolean")
                    return
                with state["lock"]:
                    state["observer"] = desired
                    if desired:
                        with keys.condition:
                            keys.events.clear()
                body = json.dumps({"ok": True, "observer": desired}).encode()
                self.reply(200, body, "application/json")
                return
            if path == "/api/config":
                with state["lock"]:
                    if state["observer"]:
                        self.fail_json(403, "observer mode")
                        return
                    payload = self.json_body()
                    if payload is None:
                        return
                    updates: dict[str, str] = {}
                    for key in TOKEN_KEYS:
                        value = payload.get(key)
                        if value is None:
                            continue
                        if not isinstance(value, str) or len(value) > 256:
                            self.fail_json(400, "invalid token")
                            return
                        value = value.strip()
                        if value:
                            updates[key] = value
                    if not updates:
                        self.fail_json(400, "no tokens supplied")
                        return
                    try:
                        saved = _save_tokens(updates)
                    except (OSError, ValueError) as exc:
                        status = 400 if isinstance(exc, ValueError) else 500
                        self.fail_json(status, str(exc))
                        return
                    result = {"ok": True, "saved": saved}
                    result.update(_token_flags())
                body = json.dumps(result).encode()
                self.reply(200, body, "application/json")
                return
            if path != "/api/key":
                self.fail_json(404, "not found")
                return
            with state["lock"]:
                if state["observer"]:
                    self.fail_json(403, "observer mode")
                    return
                payload = self.json_body()
                if payload is None:
                    return
                key = payload.get("key")
                mods = payload.get("mods") or []
                target = str(payload.get("target") or "virtual")
                if key not in ALLOWED_KEYS or not isinstance(mods, list):
                    self.fail_json(400, "invalid key")
                    return
                if any(mod not in MODIFIERS for mod in mods):
                    self.fail_json(400, "invalid modifier")
                    return
                if target == "device":
                    ok = True
                    for mod in mods:
                        ok = inject_physical_key(mod, 1) and ok
                    ok = inject_physical_key(key, 1) and ok
                    ok = inject_physical_key(key, 0) and ok
                    for mod in reversed(mods):
                        ok = inject_physical_key(mod, 0) and ok
                    if not ok:
                        self.fail_json(503, "physical key injection unavailable")
                        return
                else:
                    for mod in mods:
                        keys.push(mod, 1)
                    keys.push(key, 1)
                    keys.push(key, 0)
                    for mod in reversed(mods):
                        keys.push(mod, 0)
            body = json.dumps({"ok": True, "key": key, "mods": mods,
                               "target": target}).encode()
            self.reply(200, body, "application/json")

    return Handler


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=PORT)
    args = parser.parse_args()

    screen = WebScreen()
    keys = WebKeys()
    ui = launcher.Launcher(screen=screen, keys=keys)
    threading.Thread(target=ui.run, name="virtual-launcher",
                     daemon=True).start()
    server = ThreadingHTTPServer((args.host, args.port),
                                 build_handler(screen, keys, ui))
    launcher.debug(f"virtual web UI {local_address(args.port)}")
    print(f"DarkCard virtual Zero: {local_address(args.port)}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        keys.close()
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
