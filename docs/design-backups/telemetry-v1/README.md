# Telemetry panel - v1 design backup

Saved 14 Oct 2026, before the panel was made about 20% shorter (v2 "compact").
A screenshot comparing v1 (left) and v2 (right) is in `compare-v1-vs-v2.png`.

## Revert to v1 (one-line change)

In `static/index.html`, remove the word `compact` from the Telemetry panel:

```html
<!-- v2 (current) -->
<div class="panel hud telemetry compact" id="telemPanel">
<!-- v1 (original) -->
<div class="panel hud telemetry" id="telemPanel">
```

Then press Ctrl+F5. Nothing else needs to change: the v1 CSS rules are still in `static/app.css`
untouched, and all v2 rules are scoped to `.telemetry.compact`.

To remove v2 completely, also delete the block starting `/* Telemetry v2 "compact"` in `static/app.css`.
Git alternative: the last v1 commit is `288d2be`.

## v1 original markup (static/index.html)

```html
<div class="panel hud">
  <div class="panel-h"><span class="ttl">Telemetry</span>
    <div class="h-actions"><span class="sub" id="telemSrc"></span><span class="upd" id="telemUpd">--</span><button class="icon-btn sm" id="telemRefresh" title="Refresh now"><svg><use href="#i-refresh"/></svg></button></div>
  </div>
  <div class="gauges">
    <div class="gauge" id="g-unread"><svg viewBox="0 0 100 100"><circle class="trk" cx="50" cy="50" r="42"/><circle class="val" cx="50" cy="50" r="42"/></svg><div class="g-num">0</div><div class="g-lbl">Unread</div></div>
    <div class="gauge" id="g-meet"><svg viewBox="0 0 100 100"><circle class="trk" cx="50" cy="50" r="42"/><circle class="val" cx="50" cy="50" r="42"/></svg><div class="g-num">0</div><div class="g-lbl">Meetings</div></div>
    <div class="gauge" id="g-task"><svg viewBox="0 0 100 100"><circle class="trk" cx="50" cy="50" r="42"/><circle class="val" cx="50" cy="50" r="42"/></svg><div class="g-num">0</div><div class="g-lbl">Open tasks</div></div>
    <div class="gauge" id="g-focus"><svg viewBox="0 0 100 100"><circle class="trk" cx="50" cy="50" r="42"/><circle class="val" cx="50" cy="50" r="42"/></svg><div class="g-num">0h</div><div class="g-lbl">Focus time</div></div>
  </div>
</div>
```

## v1 original CSS (static/app.css, still present and unchanged)

```css
.panel{background:linear-gradient(160deg,var(--glass2),var(--glass));border:1px solid var(--line);border-radius:var(--r);backdrop-filter:blur(16px);padding:18px;position:relative}
.panel-h{display:flex;justify-content:space-between;align-items:center;margin-bottom:14px;gap:10px}
.gauges{display:grid;grid-template-columns:1fr 1fr;gap:14px}
.gauge{position:relative;text-align:center}
.gauge svg{width:100%;height:auto;transform:rotate(-90deg)}
.gauge circle{fill:none;stroke-width:6}.gauge .trk{stroke:rgba(63,216,255,.1)}
.gauge .val{stroke:var(--cyan);stroke-linecap:round;stroke-dasharray:264;stroke-dashoffset:264;transition:stroke-dashoffset 1.4s cubic-bezier(.2,.8,.2,1);filter:drop-shadow(0 0 6px var(--cyan))}
#g-unread .val{stroke:var(--spark);filter:drop-shadow(0 0 6px var(--spark))}#g-task .val{stroke:var(--green);filter:drop-shadow(0 0 6px var(--green))}
.g-num{position:absolute;top:36%;left:0;right:0;font:700 22px Orbitron}
.g-lbl{font-size:11px;color:var(--mut);letter-spacing:.12em;text-transform:uppercase;margin-top:4px}
```

## Measured (headless Edge, real app.css)

| Side-column width | v1 height | v2 height | Reduction | "Next up" moves up |
|---|---|---|---|---|
| 340 px (desktop default) | 428 px | 342 px | **20.0%** | 86 px |
| 300 px | 388 px | 310 px | 20.0% | 78 px |
| 260 px | 348 px | 278 px | 20.0% | 70 px |
| 420 px | 508 px | 406 px | 20.0% | 102 px |

| Interior element | v1 | v2 |
|---|---|---|
| Gauge ring | 100% of gauge width (144 px at desktop) | 80% (115 px at desktop) |
| Number | 22 px, about 1-7 px off-centre | 19 px, exactly centred at every width |
| Label | 11 px | 10.5 px |
| Ring stroke | 6 | 6.5 (keeps the same visual weight on the smaller ring) |
| Panel padding top/bottom | 18 px | 14 px |
| Header gap | 14 px | 10 px |
| Gap between gauges | 14 px | 10 px vertical / 14 px horizontal |
