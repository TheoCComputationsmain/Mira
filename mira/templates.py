"""Calm editorial UI for Mira's three screens plus proof, pricing, and sign-in.

Server-rendered HTML with a tiny inline enhancement script keeps the initial JS
bundle far below 50 KB and works offline via the service worker.
"""
from __future__ import annotations

import html
import json
from typing import Any, Iterable

from . import billing, clock, plans

CSS = """
:root{color-scheme:light;--paper:#FBF8F2;--card:#FFFDF8;--ink:#241C18;--muted:#7A6A5F;--line:#E4DACB;--sage:#6E7F5C;--sage-deep:#40503A;--clay:#A0522D;--clay-soft:#F3E6DA;--wash:#F1ECE1}
*{box-sizing:border-box}
html{scroll-behavior:smooth}
body{margin:0;min-height:100vh;background:var(--paper);color:var(--ink);font:16px/1.65 ui-sans-serif,system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;letter-spacing:-.006em}
a{color:var(--sage-deep);text-decoration:none}
a:hover{text-decoration:underline}
h1,h2,h3{font-family:ui-serif,Georgia,Cambria,"Times New Roman",serif;font-weight:600;letter-spacing:-.025em;margin:0}
h1{font-size:clamp(2.2rem,5.4vw,3.9rem);line-height:1.04}
h1 em{font-style:italic;color:var(--sage-deep)}
h2{font-size:1.7rem;line-height:1.15}
h3{font-size:1.15rem}
p{margin:0 0 1rem}
.wrap{max-width:1080px;margin:0 auto;padding:22px 20px 96px}
.top{display:flex;align-items:center;justify-content:space-between;gap:18px;flex-wrap:wrap;padding:12px 0 22px;border-bottom:1px solid var(--line);margin-bottom:44px}
.brand{display:flex;align-items:center;gap:10px;font-family:ui-serif,Georgia,serif;font-size:1.5rem;letter-spacing:-.02em;color:var(--ink)}
.brand:hover{text-decoration:none}
.leaf{width:11px;height:11px;border-radius:50%;background:var(--sage);box-shadow:0 0 0 5px rgba(110,127,92,.12)}
.nav{display:flex;gap:20px;align-items:center;flex-wrap:wrap;font-size:.92rem}
.nav a{color:var(--muted)}
.nav a.active{color:var(--ink);border-bottom:2px solid var(--sage);padding-bottom:2px}
.nav a:hover{color:var(--ink);text-decoration:none}
.who{color:var(--muted);font-size:.82rem;max-width:180px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.eyebrow{display:inline-flex;align-items:center;gap:8px;padding:6px 12px;border-radius:99px;border:1px solid var(--line);background:var(--card);color:var(--sage-deep);font-size:.7rem;font-weight:700;letter-spacing:.14em;text-transform:uppercase}
.hero{padding:8px 0 34px;max-width:760px}
.hero p{color:var(--muted);font-size:1.08rem;max-width:620px;margin-top:14px}
.row{display:flex;gap:12px;flex-wrap:wrap;align-items:center}
.between{display:flex;gap:16px;justify-content:space-between;align-items:flex-end;flex-wrap:wrap}
.grid{display:grid;gap:16px}
.g2{grid-template-columns:repeat(2,minmax(0,1fr))}
.g3{grid-template-columns:repeat(3,minmax(0,1fr))}
.g4{grid-template-columns:repeat(4,minmax(0,1fr))}
@media(max-width:900px){.g4{grid-template-columns:repeat(2,minmax(0,1fr))}.g3{grid-template-columns:1fr}.g2{grid-template-columns:1fr}}
@media(max-width:560px){.g4{grid-template-columns:1fr}.wrap{padding:16px 14px 80px}.top{margin-bottom:30px}}
.card{background:var(--card);border:1px solid var(--line);border-radius:20px;padding:22px}
.card.tint{background:linear-gradient(160deg,#FFFDF8,#F7F2E7)}
.card.hold{border-color:#E2C7B2;background:var(--clay-soft)}
.stats{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:1px;background:var(--line);border:1px solid var(--line);border-radius:18px;overflow:hidden;margin:26px 0}
@media(max-width:760px){.stats{grid-template-columns:repeat(2,minmax(0,1fr))}}
.stat{background:var(--card);padding:20px 18px}
.stat b{display:block;font-family:ui-serif,Georgia,serif;font-size:2rem;line-height:1;font-weight:600}
.stat span{display:block;color:var(--muted);font-size:.78rem;letter-spacing:.08em;text-transform:uppercase;margin-top:8px}
.btn{display:inline-flex;align-items:center;justify-content:center;gap:8px;border:1px solid var(--sage-deep);border-radius:12px;padding:11px 17px;font-weight:650;font-size:.94rem;cursor:pointer;background:var(--sage-deep);color:#FCFAF4;text-decoration:none;transition:transform .15s ease,background .15s ease}
.btn:hover{transform:translateY(-1px);text-decoration:none;background:#32402E}
.btn.ghost{background:transparent;color:var(--ink);border-color:var(--line)}
.btn.ghost:hover{background:var(--wash)}
.btn.clay{background:var(--clay);border-color:var(--clay)}
.btn.mini{padding:7px 11px;font-size:.8rem;border-radius:9px}
.btn:disabled{opacity:.45;cursor:not-allowed;transform:none}
.pill{display:inline-flex;align-items:center;gap:6px;padding:3px 9px;border-radius:99px;font-size:.72rem;font-weight:700;letter-spacing:.04em;background:var(--wash);color:var(--muted);text-transform:uppercase}
.pill.ok{background:#E9EFE4;color:#3C5134}
.pill.hold{background:#F3E0D2;color:#8A441F}
.pill.wait{background:#EFE9D8;color:#6E5D23}
.pill.done{background:#E9EFE4;color:#3C5134}
.muted{color:var(--muted)}
.small{font-size:.86rem}
.tiny{font-size:.76rem}
.mono{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;font-size:.85em}
.hr{height:1px;background:var(--line);margin:20px 0;border:0}
.list{display:grid;gap:0}
.item{display:flex;gap:14px;justify-content:space-between;align-items:flex-start;padding:15px 0;border-bottom:1px solid var(--line)}
.item:last-child{border-bottom:0}
.item .title{font-weight:650}
.item .sub{color:var(--muted);font-size:.88rem;margin-top:2px}
.task{display:flex;flex-direction:column;gap:12px}
.task-head{display:flex;gap:12px;justify-content:space-between;align-items:flex-start}
.task-actions{display:flex;gap:6px;flex-wrap:wrap}
.template{cursor:pointer}
.template summary{list-style:none;cursor:pointer;display:flex;justify-content:space-between;align-items:flex-start;gap:12px}
.template summary::-webkit-details-marker{display:none}
.template .plus{color:var(--sage-deep);font-size:1.4rem;line-height:1}
.template[open] .plus{transform:rotate(45deg)}
.template form{margin-top:16px;display:grid;gap:10px}
label{display:grid;gap:5px;font-size:.82rem;font-weight:650;color:var(--muted)}
input,select,textarea{width:100%;border:1px solid var(--line);border-radius:10px;background:#FFFEFB;padding:10px 12px;font:inherit;color:var(--ink)}
textarea{min-height:96px;resize:vertical}
input:focus,select:focus,textarea:focus{outline:2px solid rgba(110,127,92,.4);border-color:var(--sage)}
.check{display:flex;align-items:center;gap:8px;font-size:.86rem;color:var(--muted)}
.check input{width:auto}
.proof{border-radius:18px;background:linear-gradient(155deg,#FFFDF8,#F4EEDF);border:1px solid var(--line);padding:22px;position:relative;overflow:hidden}
.proof:after{content:"";position:absolute;right:-40px;top:-40px;width:140px;height:140px;border-radius:50%;background:rgba(110,127,92,.08)}
.proof .big{font-family:ui-serif,Georgia,serif;font-size:3rem;line-height:1;margin:6px 0 4px}
.proof ul{margin:12px 0 0;padding-left:18px;color:var(--muted);font-size:.86rem}
.proof .stamp{font-family:ui-serif,Georgia,serif;font-style:italic;color:var(--sage-deep)}
.bar{height:8px;border-radius:99px;background:var(--wash);overflow:hidden;margin:8px 0 4px}
.bar span{display:block;height:100%;background:var(--sage);border-radius:99px}
.price{display:flex;align-items:baseline;gap:6px;margin:6px 0 2px}
.price b{font-family:ui-serif,Georgia,serif;font-size:2.2rem;line-height:1;font-weight:600}
.price span{color:var(--muted);font-size:.85rem}
.features{margin:14px 0 18px;padding:0;list-style:none;display:grid;gap:8px;font-size:.88rem;color:var(--muted)}
.features li{display:flex;gap:8px}
.features li:before{content:"—";color:var(--sage)}
.badge{display:inline-block;background:var(--sage-deep);color:#FCFAF4;border-radius:99px;padding:3px 9px;font-size:.68rem;font-weight:700;letter-spacing:.08em;text-transform:uppercase}
.badge.soft{background:var(--wash);color:var(--muted)}
.current{border-color:var(--sage);box-shadow:0 0 0 2px rgba(110,127,92,.12)}
.banner{border:1px solid var(--line);background:#F5F1E7;border-radius:12px;padding:12px 14px;font-size:.9rem;margin:0 0 18px}
.banner.ok{border-color:#CBD8C2;background:#EEF3E9}
.banner.warn{border-color:#E2C7B2;background:var(--clay-soft)}
.code{display:flex;gap:8px;flex-wrap:wrap;align-items:center}
.code code{background:var(--wash);border:1px solid var(--line);border-radius:9px;padding:8px 11px;font-family:ui-monospace,Menlo,Consolas,monospace;font-size:.9rem;word-break:break-all}
.foot{color:var(--muted);font-size:.8rem;border-top:1px solid var(--line);margin-top:48px;padding-top:18px;display:flex;justify-content:space-between;gap:12px;flex-wrap:wrap}
.signin{max-width:460px;margin:8vh auto 0}
.signin form{display:grid;gap:12px;margin-top:18px}
.sr{position:absolute;width:1px;height:1px;padding:0;margin:-1px;overflow:hidden;clip:rect(0,0,0,0);white-space:nowrap;border:0}
.proofpage{max-width:720px;margin:0 auto}
.proofpage img{width:100%;height:auto;border-radius:20px;border:1px solid var(--line);display:block}
.notice{font-size:.8rem;color:var(--muted);margin-top:10px}
a:focus-visible,button:focus-visible,input:focus-visible,select:focus-visible,textarea:focus-visible,summary:focus-visible{outline:2px solid var(--sage-deep);outline-offset:3px}
@media(prefers-reduced-motion:reduce){html{scroll-behavior:auto}.btn{transition:none}}
"""

JS = """
(function(){
  if('serviceWorker' in navigator){navigator.serviceWorker.register('/sw.js').catch(function(){});}
  document.addEventListener('click',function(event){
    var target=event.target.closest('[data-copy]');
    if(target){event.preventDefault();var value=target.getAttribute('data-copy')||'';if(navigator.clipboard){navigator.clipboard.writeText(value).then(function(){target.textContent='Copied';setTimeout(function(){target.textContent='Copy link';},1600);});}}
    var share=event.target.closest('[data-share]');
    if(share){event.preventDefault();var text=share.getAttribute('data-text')||'';var url=share.getAttribute('data-url')||location.href;if(navigator.share){navigator.share({title:'Mira proof card',text:text,url:url}).catch(function(){});}else if(navigator.clipboard){navigator.clipboard.writeText(text+' '+url);share.textContent='Copied';}}
  });
  var install=document.querySelector('[data-install]');
  window.addEventListener('beforeinstallprompt',function(event){event.preventDefault();if(install){install.hidden=false;install.addEventListener('click',function(){event.prompt();});}});
  var subscribe=document.querySelector('[data-push]');
  if(subscribe){
    subscribe.addEventListener('click',function(){
      if(!('Notification' in window)||!('PushManager' in window)){subscribe.textContent='Push is unavailable here';return;}
      Notification.requestPermission().then(function(permission){
        if(permission!=='granted'){subscribe.textContent='Notifications blocked';return;}
        return navigator.serviceWorker.ready.then(function(registration){
          var key=document.querySelector('meta[name="mira-vapid-key"]');
          if(!key||!key.content){subscribe.textContent='Push key not configured';return;}
          var raw=atob(key.content.replace(/-/g,'+').replace(/_/g,'/'));
          var bytes=new Uint8Array(raw.length);for(var i=0;i<raw.length;i++){bytes[i]=raw.charCodeAt(i);}
          return registration.pushManager.subscribe({userVisibleOnly:true,applicationServerKey:bytes}).then(function(subscription){
            return fetch('/api/push/subscribe',{method:'POST',headers:{'content-type':'application/json'},body:JSON.stringify(subscription)});
          }).then(function(){subscribe.textContent='Push is on';});
        });
      }).catch(function(){});
    });
  }
})();
"""


def esc(value: Any, limit: int = 400) -> str:
    return html.escape(str(value or "")[:limit], quote=True)


def layout(
    title: str,
    body: str,
    *,
    user: dict[str, Any] | None = None,
    active: str = "",
    description: str = "Mira is a calm, always-on digital worker that keeps going when your phone is off.",
    og: dict[str, str] | None = None,
    vapid_key: str = "",
) -> str:
    nav_items = (
        ("/", "Brief", "brief"),
        ("/console", "Worker", "console"),
        ("/pricing", "Plans", "pricing"),
        ("/referrals", "Referrals", "referrals"),
    )
    nav_html = "".join(
        f'<a href="{href}" class="{"active" if key == active else ""}">{label}</a>'
        for href, label, key in nav_items
    )
    account = ""
    if user:
        identity = esc(user.get("email") or user.get("display_name") or "Signed in", 60)
        account = (
            f'<span class="who" title="{identity}">{identity}</span>'
            '<form method="post" action="/v1/auth/logout" style="display:inline"><button class="btn ghost mini" type="submit">Sign out</button></form>'
        )
    else:
        account = '<a class="btn ghost mini" href="/signin">Sign in</a>'
    og_tags = ""
    if og:
        og_tags = "".join(
            f'<meta property="{esc(key, 40)}" content="{esc(value, 400)}">' for key, value in og.items()
        )
    vapid_meta = f'<meta name="mira-vapid-key" content="{esc(vapid_key, 300)}">' if vapid_key else ""
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<title>{esc(title, 110)}</title>
<meta name="description" content="{esc(description, 300)}">
<meta name="theme-color" content="#FBF8F2">
<meta name="robots" content="index,follow">
{vapid_meta}
{og_tags}
<link rel="manifest" href="/manifest.webmanifest">
<link rel="icon" href="/icons/icon-192.svg" type="image/svg+xml">
<link rel="apple-touch-icon" href="/icons/icon-192.svg">
<style>{CSS}</style>
</head>
<body>
<div class="wrap">
<header class="top">
  <a class="brand" href="/"><span class="leaf" aria-hidden="true"></span>Mira</a>
  <nav class="nav" aria-label="Primary">{nav_html}</nav>
  <div class="row">{account}</div>
</header>
{body}
<footer class="foot">
  <span>Mira keeps working while your device is off. Sensitive actions pause for Grant.</span>
  <span>Vercel + Neon · $0 infrastructure</span>
</footer>
</div>
<script>{JS}</script>
</body>
</html>"""


def _date_label(now=None) -> str:
    moment = clock.as_utc(now)
    return moment.strftime("%A, %d %B")


def status_pill(status: str) -> str:
    mapping = {
        "active": ("ok", "Active"),
        "paused_safe_hold": ("hold", "Safe hold"),
        "paused_user": ("wait", "Paused"),
        "completed": ("done", "Completed"),
        "cancelled": ("", "Cancelled"),
    }
    css, label = mapping.get(str(status), ("", str(status).replace("_", " ").title()))
    return f'<span class="pill {css}">{esc(label, 30)}</span>'


def _notice(query: str) -> str:
    messages = {
        "created": ("ok", "Task created. Mira will start in a moment."),
        "signed": ("ok", "Signed in."),
        "sent": ("ok", "If that address can sign in, a one-time link is on its way."),
        "bad": ("warn", "That sign-in passcode was not accepted."),
        "invalid": ("warn", "That email address does not look complete."),
        "welcome": ("ok", "Welcome. Pick a starter task and Mira will begin in the cloud."),
        "ran": ("ok", "Mira ran that task once. Review the result below."),
        "referred": ("ok", "Referral attached. It counts after verification and one real task."),
        "resent": ("ok", "If that address exists, a fresh sign-in link is on its way."),
        "checkout": ("ok", "Checkout returned. Your plan updates after Cashfree confirms payment."),
        "claimed": ("ok", "Payment claimed. Your plan is active."),
        "claimed_missing": ("warn", "No unclaimed payment matched that email or payment ID."),
        "push": ("ok", "Notifications are on for this device."),
        "safe": ("ok", "Task resumed. Mira will retry safely."),
        "quota": ("warn", "That plan's task limit has been reached."),
        "billing": ("warn", "Billing is not available right now. No payment was taken."),
        "payment": ("warn", "That payment reference did not match an unclaimed payment."),
    }
    key = str(query or "").split("=")[0]
    if key not in messages:
        return ""
    css, text = messages[key]
    return f'<p class="banner {css}">{esc(text, 200)}</p>'


def _share_buttons(brief: dict[str, Any]) -> str:
    summary = brief.get("summary") or {}
    text = (
        f"While I slept, Mira completed {int(summary.get('completed') or 0)} background task(s). "
        "Calm, always-on work."
    )
    url = str(brief.get("share_url") or "")
    whatsapp = "https://wa.me/?text=" + html.escape(f"{text} {url}", quote=True)
    x = "https://twitter.com/intent/tweet?text=" + html.escape(text, quote=True) + "&url=" + html.escape(url, quote=True)
    return (
        '<div class="row" style="margin-top:14px">'
        f'<button class="btn mini" type="button" data-share data-text="{esc(text, 300)}" data-url="{esc(url, 300)}">Share proof</button>'
        f'<a class="btn ghost mini" href="{whatsapp}" target="_blank" rel="noopener">WhatsApp</a>'
        f'<a class="btn ghost mini" href="{x}" target="_blank" rel="noopener">X</a>'
        f'<a class="btn ghost mini" href="/proof/{esc(brief.get("proof_code"), 30)}.svg" download>Download card</a>'
        "</div>"
    )


def brief_screen(
    user: dict[str, Any],
    brief: dict[str, Any],
    *,
    notifications: Iterable[dict[str, Any]] = (),
    query: str = "",
    now=None,
) -> str:
    summary = brief.get("summary") or {}
    quota = summary.get("quota") or {}
    completed = int(summary.get("completed") or 0)
    paused = int(summary.get("paused") or 0)
    awaiting = int(summary.get("awaiting_approval") or 0)
    tier_name = esc(summary.get("tier_name") or "Free", 30)
    used = int(quota.get("seconds_used_today") or 0)
    budget = quota.get("daily_execution_seconds")
    used_minutes = round(used / 60)
    budget_label = "unlimited 24/7" if budget is None else f"{round(int(budget) / 60)} min/day"
    items = summary.get("items") or []
    holds = summary.get("holds") or []
    upcoming = summary.get("upcoming") or []

    item_html = "".join(
        f'<div class="item"><div><div class="title">{esc(item.get("title"), 120)}</div>'
        f'<div class="sub">{esc(item.get("summary") or "Completed quietly.", 220)}</div></div>'
        f'<div class="tiny muted">{esc(clock.human_relative(item.get("at"), now), 30)}</div></div>'
        for item in items[:8]
    ) or '<div class="item"><div><div class="title">A quiet first morning.</div><div class="sub">Add a starter task and Mira will have something to show here tomorrow.</div></div></div>'

    hold_html = ""
    if holds:
        rows = "".join(
            f'<div class="item"><div><div class="title">{esc(hold.get("title"), 120)}</div>'
            f'<div class="sub">{esc(hold.get("summary"), 220)}</div></div>'
            f'<form method="post" action="/api/tasks/{esc(hold.get("task_id"), 60)}/resume">'
            f'<button class="btn mini" type="submit">Resume</button></form></div>'
            for hold in holds
        )
        hold_html = (
            '<section class="card hold" id="safe-hold" style="margin-top:18px">'
            '<div class="between"><h2>Held safely for you</h2>'
            f'<span class="pill hold">{paused} paused</span></div>'
            '<p class="small muted" style="margin-top:8px">Mira stopped instead of guessing. Nothing was repeated. '
            'Resume when you are ready, or open the Worker console to review the details.</p>'
            f"{rows}</section>"
        )

    upcoming_html = "".join(
        f'<div class="item"><div><div class="title">{esc(item.get("title"), 120)}</div>'
        f'<div class="sub">{esc(str(item.get("status", "")).replace("_", " "), 40)}'
        f' · {esc(clock.human_relative(item.get("next_run_at"), now), 30)}</div></div>'
        f'{status_pill(str(item.get("status") or ""))}</div>'
        for item in upcoming
    ) or '<p class="small muted">No scheduled work yet. Choose a starter template in the Worker console.</p>'

    notifications_html = "".join(
        f'<div class="item"><div><div class="title">{esc(item.get("title"), 120)}</div>'
        f'<div class="sub">{esc(item.get("body"), 220)}</div></div>'
        f'<div class="tiny muted">{esc(clock.human_relative(item.get("created_at"), now), 30)}</div></div>'
        for item in list(notifications)[:5]
    ) or '<p class="small muted">No notifications yet.</p>'

    proof_items = "".join(
        f"<li>{esc(item.get('title'), 90)} — {esc(item.get('summary'), 120)}</li>" for item in items[:3]
    ) or "<li>Add a starter task to begin.</li>"

    body = f"""
<section class="hero">
  <span class="eyebrow"><span class="leaf" style="width:7px;height:7px"></span>Morning brief · {esc(_date_label(now), 40)}</span>
  <h1 style="margin-top:16px">While you slept,<br><em>Mira kept going.</em></h1>
  <p>{esc(tier_name, 20)} plan · {esc(budget_label, 40)} of device-off execution · your worker is {('paused safely' if paused else 'awake')}.</p>
  {_notice(query)}
</section>
<div class="stats">
  <div class="stat"><b>{completed}</b><span>Completed</span></div>
  <div class="stat"><b>{paused}</b><span>Held safely</span></div>
  <div class="stat"><b>{awaiting}</b><span>Awaiting approval</span></div>
  <div class="stat"><b>{used_minutes}m</b><span>Used today</span></div>
</div>
<section class="grid g2">
  <div class="card proof">
    <span class="eyebrow">Proof card</span>
    <div class="big">{completed}</div>
    <div class="small">background task(s) completed while you were away.</div>
    <ul>{proof_items}</ul>
    <div class="hr"></div>
    <div class="between"><span class="stamp">Mira · always on</span><span class="tiny muted">proof {esc(brief.get("proof_code"), 24)}</span></div>
    {_share_buttons(brief)}
  </div>
  <div class="card tint">
    <div class="between"><h2>Your worker</h2><span class="pill ok">Awake</span></div>
    <p class="small muted" style="margin-top:10px">Mira runs in the cloud on Vercel. Your phone, laptop, and browser can all be off. Sensitive actions wait for one quiet Grant approval.</p>
    <div class="row" style="margin-top:14px">
      <a class="btn" href="/console">Open worker console</a>
      <button class="btn ghost" type="button" data-push>Turn on push</button>
      <button class="btn ghost" type="button" data-install hidden>Install app</button>
    </div>
    <p class="notice">Works on iOS Safari, Android Chrome, Windows, macOS, and Linux. Offline shell included.</p>
  </div>
</section>
{hold_html}
<section class="grid g2" style="margin-top:18px">
  <div class="card"><h2>What happened</h2><div class="list">{item_html}</div></div>
  <div class="card"><h2>Next up</h2><div class="list">{upcoming_html}</div><div class="hr"></div><h3>Notifications</h3><div class="list">{notifications_html}</div></div>
</section>
"""
    return layout("Morning Brief · Mira", body, user=user, active="brief")


def task_card(task: dict[str, Any], now=None) -> str:
    payload = task.get("payload") or {}
    detail = ""
    if task.get("template") == "price_watch":
        detail = esc(payload.get("label") or payload.get("url"), 160)
    elif task.get("template") == "auto_reply":
        detail = f"{esc(payload.get('channel'), 20)} reply · {esc(payload.get('message'), 120)}"
    elif task.get("template") == "bills_deadline":
        detail = f"{len(payload.get('items') or [])} deadline(s) tracked"
    status = str(task.get("status") or "")
    actions = []
    if status == "active":
        actions.append(f'<form method="post" action="/api/tasks/{esc(task["id"], 60)}/run"><button class="btn mini" type="submit">Run now</button></form>')
        actions.append(f'<form method="post" action="/api/tasks/{esc(task["id"], 60)}/pause"><button class="btn ghost mini" type="submit">Pause</button></form>')
    if status in {"paused_safe_hold", "paused_user"}:
        actions.append(f'<form method="post" action="/api/tasks/{esc(task["id"], 60)}/resume"><button class="btn mini" type="submit">Resume</button></form>')
    if status != "cancelled":
        actions.append(f'<form method="post" action="/api/tasks/{esc(task["id"], 60)}/cancel"><button class="btn ghost mini" type="submit">Cancel</button></form>')
    reason = (
        f'<div class="sub" style="color:var(--clay)">{esc(task.get("safe_hold_reason"), 200)}</div>'
        if task.get("safe_hold_reason")
        else ""
    )
    return f"""<article class="card task">
  <div class="task-head">
    <div><h3>{esc(task.get("title"), 140)}</h3>
    <div class="sub small muted">{detail}</div>{reason}</div>
    {status_pill(status)}
  </div>
  <div class="between small muted">
    <span>Every {int(task.get("schedule_minutes") or 60)} min · next {esc(clock.human_relative(task.get("next_run_at"), now), 30)}</span>
    <span>{int(task.get("run_count") or 0)} run(s)</span>
  </div>
  <div class="task-actions">{"".join(actions)}</div>
</article>"""


def console_screen(
    user: dict[str, Any],
    tasks_list: Iterable[dict[str, Any]],
    *,
    channels: dict[str, bool] | None = None,
    query: str = "",
    now=None,
) -> str:
    items = list(tasks_list)
    task_html = "".join(task_card(task, now) for task in items) or (
        '<div class="card"><h3>No tasks yet</h3><p class="small muted">Pick one of the three starter templates below. '
        "Mira starts working in the cloud immediately.</p></div>"
    )
    channels = channels or {}
    channel_html = " ".join(
        f'<span class="pill {"ok" if enabled else ""}">{esc(name, 20)} {"on" if enabled else "off"}</span>'
        for name, enabled in channels.items()
    )
    templates = (
        ("price_watch", "Price & Ticket Drop Watcher", "Watch any https:// page and only surface a real change.", """
        <label>Page URL<input name="url" type="url" required placeholder="https://example.com/tickets"></label>
        <label>Label<input name="label" placeholder="Concert tickets"></label>
        <label class="check"><input type="checkbox" name="auto_purchase" value="1"> Ask Grant before completing a purchase</label>"""),
        ("auto_reply", "Offline Auto-Reply & Follow-Up", "Draft a reply; Grant approves before anything is sent.", """
        <label>Channel<select name="channel"><option value="email">Email</option><option value="telegram">Telegram</option><option value="whatsapp">WhatsApp</option></select></label>
        <label>Reply<textarea name="message" required placeholder="Thanks for writing in. I'm away right now and will follow up tomorrow morning."></textarea></label>"""),
        ("bills_deadline", "Daily Bills & Deadlines Brief", "A quiet seven-day lookahead in every morning brief.", """
        <label>Deadlines, one per line<textarea name="items" placeholder="Electricity bill | 2026-12-05
Domain renewal | 2026-12-09"></textarea></label>"""),
    )
    template_html = "".join(
        f"""<details class="card template">
  <summary><div><h3>{esc(title, 100)}</h3><div class="sub small muted">{esc(tagline, 160)}</div></div><span class="plus" aria-hidden="true">+</span></summary>
  <form method="post" action="/api/tasks">
    <input type="hidden" name="template" value="{esc(key, 30)}">
    {fields}
    <div class="row"><button class="btn" type="submit">Start this worker</button><span class="tiny muted">Tier limits apply server-side.</span></div>
  </form>
</details>"""
        for key, title, tagline, fields in templates
    )
    body = f"""
<section class="hero">
  <span class="eyebrow">Live worker console</span>
  <h1 style="margin-top:16px">Your 24/7 <em>digital worker.</em></h1>
  <p>Mira executes in the cloud while your device is off. Every sensitive action pauses for a Grant approval. Anything uncertain lands in a safe hold.</p>
  {_notice(query)}
</section>
<section class="card tint">
  <div class="between">
    <div><h2>Worker status</h2><p class="small muted" style="margin:6px 0 0">Tier: {esc(plans.tier(str(user.get("effective_tier") or user.get("tier") or "free")).name, 20)} · scheduling {esc(plans.schedule_note(str(user.get("effective_tier") or user.get("tier") or "free")), 80)}</p></div>
    <span class="pill ok">Awake in cloud</span>
  </div>
  <div class="row" style="margin-top:12px">{channel_html}</div>
</section>
<section style="margin-top:26px">
  <div class="between"><h2>Active tasks</h2><span class="tiny muted">{len(items)} task(s)</span></div>
  <div class="grid g2" style="margin-top:14px">{task_html}</div>
</section>
<section style="margin-top:32px" id="templates">
  <div class="between"><h2>Three one-tap starters</h2><span class="tiny muted">No code, no daemon, no always-on server.</span></div>
  <div class="grid g3" style="margin-top:14px">{template_html}</div>
</section>
<section class="card" style="margin-top:26px">
  <div class="between"><h2>Safe hold, explained</h2><span class="pill hold">Never guesses</span></div>
  <p class="small muted" style="margin-top:10px">If a remote page, messaging provider, or Grant itself times out, Mira stops the task and notifies you. It does not retry blindly, double-send, or invent a result. Resume when you are ready; the circuit breaker also cools down repeated failures.</p>
</section>
"""
    return layout("Worker Console · Mira", body, user=user, active="console")


def pricing_screen(
    user: dict[str, Any] | None,
    *,
    current_tier: str = "free",
    query: str = "",
    history: Iterable[dict[str, Any]] = (),
) -> str:
    cards = []
    for item in plans.all_plans():
        selected = plans.tier(item["tier"])
        is_current = selected.id == current_tier
        if selected.id == "free":
            cta = '<a class="btn ghost" href="/console">Start free</a>'
        else:
            cta = (
                f'<a class="btn" href="/checkout/{esc(selected.id, 20)}">Choose {esc(selected.name, 20)}</a>'
            )
        cards.append(
            f"""<article class="card {'current' if is_current else ''}">
  <div class="between"><h3>{esc(selected.name, 20)}</h3><span class="badge {'soft' if not selected.badge else ''}">{esc(selected.badge or "Plan", 30)}</span></div>
  <div class="price"><b>₹{selected.monthly_inr:,}</b><span>/ mo · ${selected.monthly_usd} </span></div>
  <p class="small muted">{esc(selected.positioning, 200)}</p>
  <ul class="features">{''.join(f'<li>{esc(feature, 160)}</li>' for feature in selected.features)}</ul>
  {cta}
  {('<p class="notice">Current plan</p>' if is_current else '')}
</article>"""
        )

    billing_panel = ""
    events = list(history)
    if user:
        identity = esc(user.get("email") or "your Mira account email", 80)
        if events:
            history_html = "".join(
                f'<div class="item"><div><div class="title">{esc(plans.tier(event.get("plan")).name, 20)} '
                f'· ₹{float(event.get("amount") or 0):,.0f} {esc(event.get("currency") or "INR", 8)}</div>'
                f'<div class="sub">{esc(event.get("provider") or "cashfree", 20).title()} '
                f'· ref {esc(billing.mask_reference(str(event.get("payment_ref") or "")), 40)} '
                f'· {esc(event.get("created_at") or "", 40)}</div></div>'
                f'<span class="pill {"done" if event.get("applied_at") else "hold"}">'
                f'{"Activated" if event.get("applied_at") else "Recorded"}</span></div>'
                for event in events
            )
        else:
            history_html = (
                '<p class="small muted" style="margin-top:12px">No payments recorded yet. '
                "Free remains free; paid months appear here after Cashfree confirms them.</p>"
            )
        billing_panel = f"""
<section class="card" id="billing" style="margin-top:18px">
  <div class="between"><h2>Billing history</h2><span class="tiny muted">Exactly-once activation</span></div>
  <p class="small muted" style="margin-top:8px">Use <strong>{identity}</strong> on the Cashfree form and Mira activates the plan automatically. If the email was mistyped, paste the Cashfree Payment ID or Order ID below and Mira will claim it for this account.</p>
  <form method="post" action="/v1/billing/claim" class="row" style="margin-top:12px;align-items:flex-end">
    <label style="flex:1">Payment ID or Order ID<input name="reference" placeholder="e.g. 1021206" autocomplete="off" maxlength="120"></label>
    <button class="btn" type="submit">Find payment</button>
  </form>
  <p class="tiny muted" style="margin-top:8px">Leave the field empty to retry an email match. A reference is only applied to your own account.</p>
  <div style="margin-top:14px">{history_html}</div>
</section>"""

    body = f"""
<section class="hero">
  <span class="eyebrow">Plans</span>
  <h1 style="margin-top:16px">Calm plans for <em>always-on work.</em></h1>
  <p>Start free forever. Upgrade when Mira should keep working 24/7, hold long-term memory, or collaborate across specialized workers.</p>
  {_notice(query)}
</section>
<section class="grid g4">{''.join(cards)}</section>
<section class="card tint" style="margin-top:26px">
  <div class="between"><div><h2>Every plan includes Grant</h2><p class="small muted" style="margin:6px 0 0">Sensitive sends, purchases, publishes, and rewinds pause for one quiet human checkpoint.</p></div><a class="btn ghost" href="/referrals">Earn a free month</a></div>
</section>
<section class="card" style="margin-top:18px">
  <h2>Billing, quietly</h2>
  <p class="small muted" style="margin-top:8px">Paid plans use Cashfree-hosted checkout. Mira never sees or stores card data. Use your Mira account email at checkout for instant activation. Prices are monthly; cancel anytime. Referral rewards add 30 days at 20, 50, and 100 verified friends.</p>
</section>
{billing_panel}
"""
    return layout("Plans & Referrals · Mira", body, user=user, active="pricing")


def referrals_screen(user: dict[str, Any], progress: dict[str, Any], *, query: str = "") -> str:
    rewards = progress.get("rewards") or []
    reward_html = "".join(
        f"""<article class="card {'current' if item.get('reached') else ''}">
  <div class="between"><h3>{item['milestone']} friends</h3><span class="badge {'soft' if not item.get('reached') else ''}">{'Unlocked' if item.get('reached') else 'Locked'}</span></div>
  <p class="small muted" style="margin-top:8px">One free month of <strong>{esc(item.get('tier_name'), 20)}</strong>, added as +30 days.</p>
  <div class="bar"><span style="width:{min(100, int(100 * int(progress.get('verified') or 0) / max(1, int(item['milestone']))))}%"></span></div>
  <div class="tiny muted">{esc(progress.get('verified'), 10)} verified · {esc(item.get('remaining'), 10)} to go</div>
</article>"""
        for item in rewards
    )
    granted = progress.get("granted") or []
    granted_html = "".join(
        f'<div class="item"><div><div class="title">{esc(item.get("milestone"), 10)} friends · {esc(plans.tier(item.get("reward_tier")).name, 20)}</div>'
        f'<div class="sub">Granted {esc(item.get("granted_at"), 40)} · until {esc(item.get("expires_at"), 40)}</div></div>'
        f'<span class="pill done">Applied</span></div>'
        for item in granted
    ) or '<p class="small muted">No milestone unlocked yet. Your first verified friend starts the ladder.</p>'
    link = str(progress.get("link") or "")
    body = f"""
<section class="hero">
  <span class="eyebrow">Referrals</span>
  <h1 style="margin-top:16px">Bring one friend.<br><em>Unlock a quieter month.</em></h1>
  <p>A referral counts only after a unique email and device are verified and your friend completes one real background task. No spam, no fake accounts.</p>
  {_notice(query)}
</section>
<section class="card tint">
  <div class="between"><div><h2>Your invite link</h2><p class="small muted" style="margin:6px 0 0">Code {esc(progress.get("code"), 20)} · {esc(progress.get("verified"), 10)} verified · {esc(progress.get("pending"), 10)} pending</p></div><span class="pill {'ok' if progress.get('verified') else ''}">{esc(progress.get("next_remaining"), 10)} to next reward</span></div>
  <div class="code" style="margin-top:14px"><code>{esc(link, 300)}</code><button class="btn mini" type="button" data-copy="{esc(link, 300)}">Copy link</button></div>
</section>
<section class="grid g3" style="margin-top:20px">{reward_html}</section>
<section class="grid g2" style="margin-top:20px">
  <div class="card"><h2>Milestones granted</h2><div class="list" style="margin-top:10px">{granted_html}</div></div>
  <div class="card"><h2>How verification works</h2>
    <ul class="features" style="margin-top:12px">
      <li>Unique email verified through a one-time link.</li>
      <li>Unique device fingerprint, never raw PII.</li>
      <li>At least one real background task completed.</li>
      <li>Self-referrals and duplicate identities are rejected.</li>
    </ul>
    <p class="notice">Rewards stack as +30 days and never downgrade an active higher plan.</p>
  </div>
</section>
"""
    return layout("Referral Milestones · Mira", body, user=user, active="referrals")


def proof_screen(brief: dict[str, Any], *, base_url: str = "", now=None) -> str:
    summary = brief.get("summary") or {}
    completed = int(summary.get("completed") or 0)
    code = str(brief.get("proof_code") or "")
    url = f"{base_url.rstrip('/')}/proof/{code}" if base_url else f"/proof/{code}"
    image = f"{base_url.rstrip('/')}/proof/{code}.svg" if base_url else f"/proof/{code}.svg"
    text = (
        f"While I slept, Mira completed {completed} background task(s). "
        "A calm proof card from an always-on digital worker."
    )
    body = f"""
<section class="proofpage">
  <span class="eyebrow">Shareable proof card</span>
  <h1 style="margin:14px 0 8px">A quiet receipt <em>for real work.</em></h1>
  <p class="muted small">Mira's morning proof stays useful without exposing task contents or personal data.</p>
  <img src="{esc(image, 300)}" alt="Mira proof card with {completed} completed tasks" loading="eager">
  <div class="row" style="margin-top:16px">
    <button class="btn" type="button" data-share data-text="{esc(text, 300)}" data-url="{esc(url, 300)}">Share</button>
    <a class="btn ghost" href="https://wa.me/?text={html.escape(text + ' ' + url, quote=True)}" target="_blank" rel="noopener">WhatsApp Status</a>
    <a class="btn ghost" href="https://twitter.com/intent/tweet?text={html.escape(text, quote=True)}&url={html.escape(url, quote=True)}" target="_blank" rel="noopener">Post on X</a>
    <a class="btn ghost" href="/proof/{esc(code, 30)}.svg" download>Save image</a>
  </div>
  <p class="notice">Proof code {esc(code, 30)} · {esc(_date_label(now), 40)}. Open proof cards never reveal raw task payloads.</p>
</section>
"""
    return layout(
        "Mira proof card",
        body,
        active="brief",
        description=text,
        og={
            "og:title": "Mira · while you slept",
            "og:description": text,
            "og:image": image,
            "og:type": "article",
            "twitter:card": "summary_large_image",
        },
    )


def signin_screen(*, ref: str = "", message: str = "", dev_link: str = "", needs_passcode: bool = False) -> str:
    dev_html = (
        f'<p class="banner warn">Development sign-in link: <a href="{esc(dev_link, 500)}">{esc(dev_link, 500)}</a></p>'
        if dev_link
        else ""
    )
    ref_html = f'<input type="hidden" name="ref" value="{esc(ref, 40)}">' if ref else ""
    passcode_html = (
        '<label>Deployment passcode<input name="passcode" type="password" required autocomplete="current-password" placeholder="Shared sign-in passcode"></label>'
        if needs_passcode
        else ""
    )
    body = f"""
<section class="signin">
  <span class="eyebrow">Passwordless</span>
  <h1 style="margin-top:14px">Sign in to <em>Mira.</em></h1>
  <p class="muted small" style="margin-top:10px">One quiet magic link. No passwords, no card, no account sprawl.</p>
  {message}
  {dev_html}
  <form method="post" action="/v1/auth/request">
    {ref_html}
    <label>Email address<input name="email" type="email" required autocomplete="email" placeholder="you@example.com"></label>
    {passcode_html}
    <button class="btn" type="submit">Send my link</button>
  </form>
  <p class="notice">Mira stores a salted hash for sign-in and never keeps raw passwords or payment credentials.</p>
</section>
"""
    return layout("Sign in · Mira", body, active="")


def landing_screen(*, message: str = "") -> str:
    body = f"""
<section class="hero">
  <span class="eyebrow">Always-on digital worker</span>
  <h1 style="margin-top:16px">Mira keeps working<br><em>when your phone is off.</em></h1>
  <p>A calm 24/7 companion for price drops, replies, bills, and follow-ups. Runs on Vercel + Neon for $0 infrastructure. Sensitive actions wait for Grant.</p>
  <div class="row" style="margin-top:22px"><a class="btn" href="/signin">Meet Mira</a><a class="btn ghost" href="/pricing">See plans</a></div>
  {message}
</section>
<section class="grid g3">
  <div class="card"><h3>Morning brief</h3><p class="small muted" style="margin-top:8px">Wake up to what was completed while you slept, with a one-tap proof card for WhatsApp Status, Instagram, or X.</p></div>
  <div class="card"><h3>Live worker console</h3><p class="small muted" style="margin-top:8px">Three one-tap starters: price watcher, offline auto-reply, and a bills/deadlines brief.</p></div>
  <div class="card"><h3>Grant-protected</h3><p class="small muted" style="margin-top:8px">Sensitive sends and purchases pause at one human checkpoint. Uncertainty becomes a safe hold, never a guess.</p></div>
</section>
<section class="card tint" style="margin-top:26px">
  <div class="between"><div><h2>Free forever, then calm upgrades</h2><p class="small muted" style="margin:6px 0 0">₹0 / $0 forever. Plus ₹299, Pro ₹999, Max ₹3,499. Refer 20 / 50 / 100 verified friends for free months.</p></div><a class="btn" href="/pricing">Open pricing</a></div>
</section>
"""
    return layout("Mira · always-on digital worker", body, active="brief")


def notice(query: str) -> str:
    """Public helper used by the app shell for safe, prewritten banners."""
    return _notice(query)


def message_screen(title: str, message: str, *, status: int = 200, user: dict[str, Any] | None = None) -> str:
    body = f"""
<section class="hero"><span class="eyebrow">Mira</span><h1 style="margin-top:14px">{esc(title, 120)}</h1><p>{esc(message, 400)}</p><div class="row" style="margin-top:18px"><a class="btn" href="/">Open brief</a><a class="btn ghost" href="/console">Worker console</a></div></section>
"""
    return layout(f"{title} · Mira", body, user=user)
