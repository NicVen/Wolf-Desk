"""Server-side render for /proof — puts the track record into the HTML so
Google (and link previews) see real numbers, not "Loading…".

The page's own JS still runs after load and refreshes everything from
/proof.json, so visitors see exactly what they see today.

Use in serve.py, in the /proof route:

    import proof_ssr
    html = proof_ssr.render_page(_read("proof.html"), PROOF_JSON_PATH)
    self._send(200, html, "text/html; charset=utf-8")

render_page never raises: if proof.json is missing or broken it returns the
template unchanged, so /proof can't go down because of this.
"""
import html as _html
import json

esc = lambda s: _html.escape("" if s is None else str(s), quote=True)


def _n(v):
    return None if v in (None, "") else float(v)


def money(v):
    v = _n(v)
    if v is None: return "—"
    return ("-$" if v < 0 else "$") + f"{abs(v):,.0f}"


def pct(v):
    v = _n(v); return "—" if v is None else f"{v:.1f}%"


def pf(v):
    v = _n(v); return "—" if v is None else f"{v:.2f}"


def cnt(v):
    return "—" if v in (None, "") else esc(v)


def prov_badge(p):
    p = (p or "").lower()
    return {
        "live": '<span class="badge b-live">live</span>',
        "demo": '<span class="badge b-back" title="Results from a demo trading account, not real money">demo account</span>',
        "backtest": '<span class="badge b-back">backtest</span>',
        "shadow": '<span class="badge b-shadow">shadow</span>',
    }.get(p, "")


def status_badge(s):
    s = (s or "").lower()
    if s == "proven": return '<span class="badge b-proven">proven</span>'
    if s == "proving": return '<span class="badge b-proving">in proving</span>'
    return '<span class="badge b-parked">%s</span>' % esc(s or "parked")


def _plan_row(k, v):
    return '<tr><td class="muted" style="width:110px">%s</td><td>%s</td></tr>' % (k, esc(v)) if v else ""


def plan_html(plans):
    if not plans:
        return '<div class="empty">No plan published yet — check back before the London session.</div>'
    out = []
    for pl in plans:
        if pl.get("stand_aside"):
            out.append('<div class="planset"><div style="font-size:16px;font-weight:800;color:var(--amber)">'
                       '%s — STAND ASIDE</div><div class="muted" style="margin-top:4px">%s</div></div>'
                       % (esc(pl.get("asset")), esc(pl.get("reason") or "conditions not favourable")))
            continue
        d = (pl.get("bias") or "").upper()
        cls = "win" if ("LONG" in d or "BUY" in d) else ("loss" if ("SHORT" in d or "SELL" in d) else "muted")
        rr = '<span class="muted">R:R %s</span>' % esc(pl["rr"]) if pl.get("rr") else ""
        out.append('<div class="planset"><div style="display:flex;flex-wrap:wrap;align-items:baseline;gap:12px">'
                   '<div style="font-size:18px;font-weight:800">%s <span class="%s">%s</span></div>%s</div>'
                   '<table style="margin-top:8px"><tbody>%s%s%s%s</tbody></table></div>'
                   % (esc(pl.get("asset")), cls, esc(d or "—"), rr,
                      _plan_row("Entry", pl.get("entry")), _plan_row("Stop", pl.get("stop")),
                      _plan_row("Target 1", pl.get("tp1")), _plan_row("Target 2", pl.get("tp2"))))
    dt = plans[0].get("date") or ""
    if dt:
        out.append('<div class="desk-note" style="margin-top:10px">%s · signals, not advice</div>' % esc(dt))
    return "".join(out)


def hero_html(h):
    if not h:
        return '<div class="empty">No proven desk to feature yet — still building the record.</div>'
    net_cls = "pos" if (_n(h.get("net_usd")) or 0) >= 0 else "neg"
    return ('<div class="stat" style="min-width:150px"><div class="name">%s %s</div>'
            '<span class="muted" style="margin-top:4px">%s</span></div>'
            '<div class="stat"><b>%s</b><span>profit factor</span></div>'
            '<div class="stat"><b class="%s">%s</b><span>net</span></div>'
            '<div class="stat"><b>%s</b><span>trades</span></div>'
            '<div class="stat"><b>%s</b><span>win rate</span></div>'
            % (esc(h.get("name")), prov_badge(h.get("provenance")), esc(h.get("note")),
               pf(h.get("pf")), net_cls, money(h.get("net_usd")), cnt(h.get("trades")), pct(h.get("win_rate"))))


def desks_html(desks):
    if not desks:
        return '<div class="empty">No desks reported yet.</div>'
    rows = []
    for x in desks:
        note = '<div class="desk-note">%s</div>' % esc(x["note"]) if x.get("note") else ""
        net_cls = "win" if (_n(x.get("net_usd")) or 0) >= 0 else "loss"
        net = "—" if x.get("net_usd") is None else money(x.get("net_usd"))
        rows.append('<tr><td><span class="desk-name">%s</span> %s%s%s</td><td class="num">%s</td>'
                    '<td class="num">%s</td><td class="num">%s</td><td class="num %s">%s</td></tr>'
                    % (esc(x.get("name")), status_badge(x.get("status")), prov_badge(x.get("provenance")), note,
                       cnt(x.get("trades")), pct(x.get("win_rate")), pf(x.get("pf")), net_cls, net))
    return ('<table><thead><tr><th>Desk</th><th class="num">Trades</th><th class="num">Win rate</th>'
            '<th class="num">PF</th><th class="num">Net</th></tr></thead><tbody>%s</tbody></table>' % "".join(rows))


def research_html(r):
    if not r:
        return '<div class="empty">—</div>'
    return ('<div class="hero"><div class="stat"><b>%s</b><span>calls</span></div>'
            '<div class="stat"><b>%s</b><span>accuracy</span></div>'
            '<div class="stat"><b>%s</b><span>profit factor</span></div></div>'
            '<div class="desk-note" style="margin-top:10px">%s</div>'
            % (cnt(r.get("calls")), pct(r.get("accuracy")), pf(r.get("pf")),
               esc(r.get("note") or "Shadow research — scored on real price, nothing is traded off it.")))


def summary_text(d):
    """One honest sentence for the meta description and the intro line."""
    h = d.get("headline")
    if not h:
        return "STAALWAG's append-only trading track record, scored on real price and never edited — wins and losses."
    kind = {"demo": "demo forward-test", "live": "live", "backtest": "backtest"}.get((h.get("provenance") or "").lower(), "record")
    return ("%s: %s trades, %s win rate, profit factor %s (%s). Every result scored on real price, append-only, never edited."
            % (h.get("name"), h.get("trades"), pct(h.get("win_rate")), pf(h.get("pf")), kind))


# --- fill the template -------------------------------------------------------
SLOTS = {
    'id="plan"><div class="empty">—</div></div>': lambda d: 'id="plan">%s</div>' % plan_html(d.get("plans") or ([d["plan"]] if d.get("plan") else [])),
    'id="hero"><div class="empty">Loading…</div></div>': lambda d: 'id="hero">%s</div>' % hero_html(d.get("headline")),
    '<ul class="rules" id="rules"></ul>': lambda d: '<ul class="rules" id="rules">%s</ul>' % "".join("<li>%s</li>" % esc(r) for r in (d.get("rules") or [])),
    '<div id="desks"><div class="empty">Loading…</div></div>': lambda d: '<div id="desks">%s</div>' % desks_html(d.get("desks")),
    '<div id="research"><div class="empty">—</div></div>': lambda d: '<div id="research">%s</div>' % research_html(d.get("research")),
    '<div class="asof" id="asof">loading…</div>': lambda d: '<div class="asof" id="asof">%s</div>' % (("as of %s · updates daily" % esc(str(d["generated"]).replace("T", " ")[:16])) if d.get("generated") else ""),
    '__PROOF_SUMMARY__': lambda d: esc(summary_text(d)),
}


def render(template: str, data: dict) -> str:
    out = template
    for marker, fn in SLOTS.items():
        if marker in out:
            out = out.replace(marker, fn(data), -1 if marker == "__PROOF_SUMMARY__" else 1)
    return out


def render_page(template, json_path) -> str:
    if isinstance(template, bytes):
        template = template.decode("utf-8")
    try:
        with open(json_path, encoding="utf-8") as f:
            data = json.load(f)
        try:
            import proof_labels                 # same relabelling /proof.json applies
            data = proof_labels.label_demo(data)
        except Exception:
            pass
        return render(template, data)
    except Exception:
        return template.replace("__PROOF_SUMMARY__",
                                "STAALWAG's append-only trading track record, scored on real price and never edited.")
