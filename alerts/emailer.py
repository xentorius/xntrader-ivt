"""
Alertes email — envoi d'un email HTML à chaque signal de trading validé.

Configuration via .env :
  ALERT_EMAIL_FROM     = adresse expéditeur (ex: trader@gmail.com)
  ALERT_EMAIL_TO       = adresse destinataire (peut être la même)
  ALERT_EMAIL_PASSWORD = mot de passe app Gmail (ou mot de passe SMTP)
  ALERT_SMTP_HOST      = smtp.gmail.com (défaut)
  ALERT_SMTP_PORT      = 587 (défaut)
  ALERT_EMAIL_ENABLED  = true (défaut)
"""

import os
import smtplib
from datetime import datetime
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from typing import Optional

import pytz
from loguru import logger

_CET = pytz.timezone("Europe/Paris")

_FROM     = os.getenv("ALERT_EMAIL_FROM", "")
_TO       = os.getenv("ALERT_EMAIL_TO",   "")
_PASSWORD = os.getenv("ALERT_EMAIL_PASSWORD", "")
_HOST     = os.getenv("ALERT_SMTP_HOST",  "smtp.gmail.com")
_PORT     = int(os.getenv("ALERT_SMTP_PORT", "587"))
_ENABLED  = os.getenv("ALERT_EMAIL_ENABLED", "true").lower() == "true"


def _color(action: str) -> str:
    return "#00c853" if action == "BUY" else "#f44336"


def _arrow(action: str) -> str:
    return "↑ ACHAT" if action == "BUY" else "↓ VENTE"


def _rr(entry: float, sl: float, tp: float) -> str:
    if not entry or not sl or not tp:
        return "—"
    risk   = abs(entry - sl)
    reward = abs(tp - entry)
    if risk == 0:
        return "—"
    return f"1 : {reward / risk:.1f}"


def build_html(
    strategy:     str,
    symbol:       str,
    action:       str,
    scenario:     str,
    entry:        float,
    sl:           float,
    tp1:          float,
    tp2:          Optional[float],
    tp3:          Optional[float],
    volume:       float,
    risk_usd:     float,
    leverage:     int,
    open_pos:     int,
    max_pos:      int,
    confidence:   int,
    reasoning:    str,
    source:       str = "XnTrader",
    coach:        str = "",
    image_url:    str = "",
) -> str:
    col   = _color(action)
    arrow = _arrow(action)
    now   = datetime.now(_CET).strftime("%d/%m/%Y %H:%M CET")

    sl_pts  = round(abs(entry - sl), 1) if entry and sl else "—"
    tp1_pts = round(abs(tp1 - entry), 1) if entry and tp1 else "—"
    tp2_pts = round(abs(tp2 - entry), 1) if entry and tp2 else "—"
    tp3_pts = round(abs(tp3 - entry), 1) if entry and tp3 else "—"

    def row(label, value, bold=False, color=""):
        style = f"font-weight:bold;color:{color}" if bold and color else ("font-weight:bold" if bold else "")
        return f"""<tr>
          <td style="padding:6px 12px;color:#888;white-space:nowrap">{label}</td>
          <td style="padding:6px 12px;{style}">{value}</td>
        </tr>"""

    coach_row = f'<p style="color:#aaa;margin:0 0 8px">Signal de <strong>@{coach}</strong></p>' if coach else ""
    img_block = f'<p><a href="{image_url}" style="color:#90caf9">📸 Voir le graphique</a></p>' if image_url else ""

    return f"""<!DOCTYPE html><html><body style="font-family:monospace;background:#1a1a1a;color:#eee;margin:0;padding:20px">
<div style="max-width:520px;margin:0 auto">

  <!-- Header -->
  <div style="background:{col};padding:16px 20px;border-radius:8px 8px 0 0">
    <div style="font-size:24px;font-weight:bold;color:#fff">{arrow} &nbsp; {symbol}</div>
    <div style="font-size:13px;color:rgba(255,255,255,0.85);margin-top:4px">
      {strategy} · Scénario {scenario} · {now}
    </div>
  </div>

  <!-- Corps -->
  <div style="background:#242424;padding:16px 20px;border-radius:0 0 8px 8px">
    {coach_row}

    <table style="width:100%;border-collapse:collapse;font-size:14px">
      {row("Prix d'entrée", f"<span style='font-size:18px;font-weight:bold'>{entry}</span>", bold=True)}
      <tr><td colspan="2"><hr style="border:none;border-top:1px solid #444;margin:4px 0"></td></tr>
      {row("Stop Loss",  f"{sl}  ({sl_pts} pts)", color="#f44336", bold=True)}
      {row("TP1",        f"{tp1}  (+{tp1_pts} pts)  R/R {_rr(entry,sl,tp1)}", color="#00c853", bold=True)}
      {row("TP2",        f"{tp2}  (+{tp2_pts} pts)" if tp2 else "—")}
      {row("TP3",        f"{tp3}  (+{tp3_pts} pts)" if tp3 else "—")}
      <tr><td colspan="2"><hr style="border:none;border-top:1px solid #444;margin:4px 0"></td></tr>
      {row("Taille",      f"{volume} lots")}
      {row("Risque",      f"~{risk_usd:.2f} $")}
      {row("Levier",      f"{leverage}x")}
      <tr><td colspan="2"><hr style="border:none;border-top:1px solid #444;margin:4px 0"></td></tr>
      {row("Positions",   f"{open_pos} / {max_pos} ouvertes")}
      {row("Confiance",   f"{confidence} / 10" if isinstance(confidence, int) else str(confidence))}
    </table>

    {img_block}

    <!-- Raisonnement -->
    <div style="margin-top:12px;padding:10px;background:#2e2e2e;border-radius:6px;font-size:12px;color:#aaa;line-height:1.6">
      {reasoning[:300]}
    </div>

    <!-- Bouton TV -->
    <div style="margin-top:16px;text-align:center">
      <a href="https://www.tradingview.com" style="background:{col};color:#fff;padding:10px 24px;
         border-radius:6px;text-decoration:none;font-weight:bold;display:inline-block">
        Ouvrir TradingView
      </a>
    </div>

    <p style="margin-top:16px;font-size:11px;color:#555;text-align:center">
      {source} · Alerte automatique — confirmez le signal sur votre graphique avant d'agir
    </p>
  </div>
</div>
</body></html>"""


def send_signal_email(
    strategy:   str,
    symbol:     str,
    action:     str,
    scenario:   str,
    entry:      float,
    sl:         float,
    tp1:        float,
    tp2:        Optional[float] = None,
    tp3:        Optional[float] = None,
    volume:     float = 0.01,
    risk_usd:   float = 0.0,
    leverage:   int = 1,
    open_pos:   int = 0,
    max_pos:    int = 2,
    confidence: int = 7,
    reasoning:  str = "",
    source:     str = "XnTrader",
    coach:      str = "",
    image_url:  str = "",
) -> bool:
    if not _ENABLED:
        return False
    if not _FROM or not _TO or not _PASSWORD:
        logger.debug("Email alert : ALERT_EMAIL_* non configuré — ignoré")
        return False

    subject = f"[{source}] {action} {symbol} @ {entry} — Scénario {scenario}"
    html    = build_html(
        strategy=strategy, symbol=symbol, action=action, scenario=scenario,
        entry=entry, sl=sl, tp1=tp1, tp2=tp2, tp3=tp3,
        volume=volume, risk_usd=risk_usd, leverage=leverage,
        open_pos=open_pos, max_pos=max_pos, confidence=confidence,
        reasoning=reasoning, source=source, coach=coach, image_url=image_url,
    )

    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"]    = _FROM
    msg["To"]      = _TO
    msg.attach(MIMEText(html, "html", "utf-8"))

    try:
        with smtplib.SMTP(_HOST, _PORT, timeout=10) as server:
            server.starttls()
            server.login(_FROM, _PASSWORD)
            server.sendmail(_FROM, _TO, msg.as_string())
        logger.success(f"Email alert envoyé : {subject}")
        return True
    except Exception as e:
        logger.warning(f"Email alert échec : {e}")
        return False


def send_balance_unavailable_alert(
    strategy: str,
    symbol:   str,
    action:   str,
    entry:    float,
    sl:       float,
    error:    str = "",
) -> bool:
    """Alerte : signal détecté mais trade REFUSÉ car balance Ouinex indispo.

    Sans balance live fiable on ne sait pas sizer en sécurité, donc le runner
    refuse plutôt que de fallback sur ACCOUNT_BALANCE config (qui a mené à un
    sizing 4× trop gros le 2026-05-13 → rejet Ouinex margin insuffisante).
    """
    if not _ENABLED or not _FROM or not _TO or not _PASSWORD:
        return False
    ts = datetime.now(_CET).strftime("%H:%M CET")
    subject = f"[XnTrader] ⚠ Trade REFUSÉ {action} {symbol} — balance Ouinex indispo"
    html = (
        f"<h3 style='color:#f44336'>⚠ Trade refusé : balance live indisponible</h3>"
        f"<p><strong>{ts}</strong> — {strategy} a détecté un signal <b>{action} {symbol}</b> "
        f"@ {entry} (SL {sl}) mais l'API Ouinex n'a pas retourné de balance fiable.</p>"
        f"<p>Le trade est refusé pour éviter un sizing erroné (fallback config "
        f"désactivé pour le sizing trade depuis le 2026-05-13).</p>"
        f"<p style='color:#888;font-size:12px'>Erreur : {error}</p>"
    )
    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"]    = _FROM
    msg["To"]      = _TO
    msg.attach(MIMEText(html, "html", "utf-8"))
    try:
        with smtplib.SMTP(_HOST, _PORT, timeout=10) as server:
            server.starttls()
            server.login(_FROM, _PASSWORD)
            server.sendmail(_FROM, _TO, msg.as_string())
        logger.success(f"Email alert envoyé : {subject}")
        return True
    except Exception as e:
        logger.warning(f"Email balance-unavailable échec : {e}")
        return False


def send_trade_refused_alert(
    strategy: str,
    symbol:   str,
    action:   str,
    entry:    float,
    sl:       float,
    reason:   str,
) -> bool:
    """Alerte rectificative : signal envoyé puis trade REFUSÉ après pré-flight.

    Évite la notif trompeuse où l'utilisateur reçoit "signal validé" puis le
    trade est silencieusement rejeté (sizing < step broker, margin guard,
    hors session, place_order broker error…).
    """
    if not _ENABLED or not _FROM or not _TO or not _PASSWORD:
        return False
    ts = datetime.now(_CET).strftime("%H:%M CET")
    subject = f"[XnTrader] ⚠ Trade REFUSÉ {action} {symbol} — {strategy}"
    html = (
        f"<h3 style='color:#f44336'>⚠ Trade refusé après signal</h3>"
        f"<p><strong>{ts}</strong> — Le signal <b>{action} {symbol}</b> "
        f"@ {entry} (SL {sl}) reçu de {strategy} n'a finalement pas été placé.</p>"
        f"<p><strong>Raison :</strong> {reason}</p>"
        f"<p style='color:#888;font-size:12px'>L'email signal précédent est donc "
        f"caduque pour ce trade — aucun ordre n'a été envoyé au broker.</p>"
    )
    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"]    = _FROM
    msg["To"]      = _TO
    msg.attach(MIMEText(html, "html", "utf-8"))
    try:
        with smtplib.SMTP(_HOST, _PORT, timeout=10) as server:
            server.starttls()
            server.login(_FROM, _PASSWORD)
            server.sendmail(_FROM, _TO, msg.as_string())
        logger.success(f"Email alert envoyé : {subject}")
        return True
    except Exception as e:
        logger.warning(f"Email trade-refused échec : {e}")
        return False


def send_leverage_downgrade_alert(
    instrument:    str,
    side:          str,
    quantity:      float,
    requested_lev: int,
    actual_lev:    int,
    entry_price:   float,
    position_id:   str,
    closed:        bool,
    close_error:   str = "",
) -> bool:
    """Alerte critique : Ouinex a downgradé le levier silencieusement.

    Déclenché lorsque place_order constate un mismatch entre le leverage demandé
    et celui réellement assigné à la position résultante. La position est fermée
    immédiatement pour éviter une over-margin invisible (incident 2026-06-03 :
    OC #54 FRA40 SELL demandé lev=20, broker assigné lev=1 → 6.35 lots × 8190
    requiert €52K de marge sur compte $10K → auto-liquidation 19h plus tard).
    """
    if not _ENABLED or not _FROM or not _TO or not _PASSWORD:
        return False
    ts = datetime.now(_CET).strftime("%H:%M CET")
    status_html = (
        f"<p style='color:#00c853'><strong>✓ Position fermée immédiatement</strong> "
        f"pour éviter over-margin.</p>"
        if closed else
        f"<p style='color:#f44336'><strong>✗ Échec de fermeture automatique :</strong> "
        f"{close_error}<br>"
        f"→ <strong>ACTION MANUELLE REQUISE</strong> : ferme {position_id} sur Ouinex.</p>"
    )
    subject = f"[XnTrader] 🚨 LEVERAGE DOWNGRADE — {instrument} {side} lev={requested_lev}→{actual_lev}"
    html = (
        f"<h3 style='color:#f44336'>🚨 Leverage Downgrade détecté</h3>"
        f"<p><strong>{ts}</strong> — Ouinex a silencieusement réduit le levier "
        f"sur <b>{side.upper()} {instrument}</b>.</p>"
        f"<table style='border-collapse:collapse'>"
        f"<tr><td style='padding:4px 12px'>Quantity</td><td><b>{quantity}</b></td></tr>"
        f"<tr><td style='padding:4px 12px'>Entry</td><td><b>{entry_price}</b></td></tr>"
        f"<tr><td style='padding:4px 12px'>Levier demandé</td><td><b>{requested_lev}x</b></td></tr>"
        f"<tr><td style='padding:4px 12px'>Levier broker</td><td style='color:#f44336'><b>{actual_lev}x</b></td></tr>"
        f"<tr><td style='padding:4px 12px'>Position ID</td><td><code>{position_id}</code></td></tr>"
        f"</table>"
        f"{status_html}"
        f"<p style='color:#888;font-size:12px'>Causes possibles : cap leverage broker "
        f"sur l'instrument, position antérieure à levier différent (mémoire "
        f"ouinex_leverage_per_instrument), restriction par session/news. "
        f"Vérifier les paramètres compte Ouinex.</p>"
    )
    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"]    = _FROM
    msg["To"]      = _TO
    msg.attach(MIMEText(html, "html", "utf-8"))
    try:
        with smtplib.SMTP(_HOST, _PORT, timeout=10) as server:
            server.starttls()
            server.login(_FROM, _PASSWORD)
            server.sendmail(_FROM, _TO, msg.as_string())
        logger.success(f"Email alert envoyé : {subject}")
        return True
    except Exception as e:
        logger.warning(f"Email leverage-downgrade échec : {e}")
        return False


def send_arena_signal_email(
    strategy:   str,
    symbol:     str,
    action:     str,
    scenario:   str,
    entry:      float,
    sl:         float,
    tp1:        float,
    tp2:        Optional[float],
    tp3:        Optional[float],
    volume:     float,
    risk_usd:   float,
    notional:   float,
    capped:     bool = False,
    confidence: int = 7,
    reasoning:  str = "",
    leverage:   int = 1,
) -> bool:
    """
    Email Arena : signal à exécuter MANUELLEMENT sur l'interface Ouinex Arena.
    L'ordre prix d'achat / nb lot / levier / SL / TP est imposé
    (cf. feedback_arena_alert_format). TP UNIQUE = TP2 (Arena ne supporte pas
    le découpage TP1/TP2/TP3) — fallback TP1 si TP2 absent.
    """
    arena_tp = tp2 if tp2 else tp1
    if not _ENABLED or not _FROM or not _TO or not _PASSWORD:
        return False

    col   = _color(action)
    arrow = _arrow(action)
    now   = datetime.now(_CET).strftime("%d/%m/%Y %H:%M CET")
    cap_badge = (
        '<span style="display:inline-block;padding:2px 8px;border-radius:8px;'
        'background:#ff9800;color:#fff;font-size:11px;font-weight:bold;margin-left:8px">'
        'LOT CAPÉ 40%</span>'
    ) if capped else ""

    subject = f"[ARENA] {action} {symbol} @ {entry} — {volume} lot × {leverage}x — Scénario {scenario}"

    html = f"""<!DOCTYPE html><html><body style="font-family:monospace;background:#1a1a1a;color:#eee;margin:0;padding:20px">
<div style="max-width:520px;margin:0 auto">

  <!-- Header Arena -->
  <div style="background:{col};padding:16px 20px;border-radius:8px 8px 0 0">
    <div style="font-size:12px;color:rgba(255,255,255,0.85);text-transform:uppercase;letter-spacing:1px;margin-bottom:4px">
      🏆 SIGNAL ARENA — exécution manuelle
    </div>
    <div style="font-size:24px;font-weight:bold;color:#fff">{arrow} &nbsp; {symbol}{cap_badge}</div>
    <div style="font-size:13px;color:rgba(255,255,255,0.85);margin-top:4px">
      {strategy} · Scénario {scenario} · {now}
    </div>
  </div>

  <!-- Corps : ordre IMPOSÉ — prix / lot / SL / TP -->
  <div style="background:#242424;padding:20px;border-radius:0 0 8px 8px">

    <table style="width:100%;border-collapse:collapse;font-size:15px">
      <tr>
        <td style="padding:10px 12px;color:#888;width:40%">Prix d'achat</td>
        <td style="padding:10px 12px;font-weight:bold;font-size:20px;color:#fff">{entry}</td>
      </tr>
      <tr>
        <td style="padding:10px 12px;color:#888">Nb lot</td>
        <td style="padding:10px 12px;font-weight:bold;font-size:20px;color:#90caf9">{volume}</td>
      </tr>
      <tr>
        <td style="padding:10px 12px;color:#888">Levier</td>
        <td style="padding:10px 12px;font-weight:bold;font-size:18px;color:#ffb74d">{leverage}x</td>
      </tr>
      <tr>
        <td style="padding:10px 12px;color:#888">SL</td>
        <td style="padding:10px 12px;font-weight:bold;color:#f44336">{sl}</td>
      </tr>
      <tr>
        <td style="padding:10px 12px;color:#888">TP</td>
        <td style="padding:10px 12px;font-weight:bold;color:#00c853">{arena_tp}</td>
      </tr>
      <tr><td colspan="2"><hr style="border:none;border-top:1px solid #444;margin:6px 0"></td></tr>
      <tr>
        <td style="padding:6px 12px;color:#888;font-size:12px">Notional</td>
        <td style="padding:6px 12px;font-size:12px;color:#aaa">{notional:.0f} $ ({notional/2000*100:.0f}% capital Arena)</td>
      </tr>
      <tr>
        <td style="padding:6px 12px;color:#888;font-size:12px">Risque si SL</td>
        <td style="padding:6px 12px;font-size:12px;color:#aaa">~{risk_usd:.2f} $</td>
      </tr>
      <tr>
        <td style="padding:6px 12px;color:#888;font-size:12px">Confiance</td>
        <td style="padding:6px 12px;font-size:12px;color:#aaa">{confidence}/10</td>
      </tr>
    </table>

    <div style="margin-top:14px;padding:10px;background:#2e2e2e;border-radius:6px;font-size:12px;color:#aaa;line-height:1.5">
      {reasoning[:300]}
    </div>

    <p style="margin-top:14px;padding:8px 10px;background:#1a1a1a;border-left:3px solid {col};color:#bbb;font-size:12px">
      ⚠ XnTrader ne place PAS cet ordre — passe-le manuellement sur l'interface Ouinex Arena.
      Le tracker détectera la position automatiquement.
    </p>
  </div>
</div>
</body></html>"""

    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"]    = _FROM
    msg["To"]      = _TO
    msg.attach(MIMEText(html, "html", "utf-8"))

    try:
        with smtplib.SMTP(_HOST, _PORT, timeout=10) as server:
            server.starttls()
            server.login(_FROM, _PASSWORD)
            server.sendmail(_FROM, _TO, msg.as_string())
        logger.success(f"Arena email envoyé : {subject}")
        return True
    except Exception as e:
        logger.warning(f"Arena email échec : {e}")
        return False


def send_close_email(
    strategy: str,
    symbol:   str,
    reason:   str,
    pnl:      float,
    source:   str = "XnTrader",
) -> bool:
    """Email de notification de clôture de position."""
    if not _ENABLED or not _FROM or not _TO or not _PASSWORD:
        return False

    sign    = "+" if pnl >= 0 else ""
    subject = f"[{source}] CLÔTURE {symbol} — {sign}{pnl:.1f} pts — {reason}"
    color   = "#00c853" if pnl >= 0 else "#f44336"
    emoji   = "✅" if pnl >= 0 else "🛑"
    now     = datetime.now(_CET).strftime("%d/%m/%Y %H:%M CET")

    html = f"""<!DOCTYPE html><html><body style="font-family:monospace;background:#1a1a1a;color:#eee;padding:20px">
<div style="max-width:420px;margin:0 auto;background:#242424;border-radius:8px;overflow:hidden">
  <div style="background:{color};padding:14px 20px">
    <div style="font-size:20px;font-weight:bold;color:#fff">{emoji} CLÔTURE {symbol}</div>
    <div style="font-size:12px;color:rgba(255,255,255,0.8)">{strategy} · {now}</div>
  </div>
  <div style="padding:16px 20px">
    <div style="font-size:28px;font-weight:bold;color:{color}">{sign}{pnl:.1f} pts</div>
    <div style="color:#aaa;margin-top:8px">{reason}</div>
    <p style="font-size:11px;color:#555;margin-top:16px">{source} · Alerte automatique</p>
  </div>
</div>
</body></html>"""

    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"]    = _FROM
    msg["To"]      = _TO
    msg.attach(MIMEText(html, "html", "utf-8"))

    try:
        with smtplib.SMTP(_HOST, _PORT, timeout=10) as server:
            server.starttls()
            server.login(_FROM, _PASSWORD)
            server.sendmail(_FROM, _TO, msg.as_string())
        logger.success(f"Email clôture envoyé : {subject}")
        return True
    except Exception as e:
        logger.warning(f"Email clôture échec : {e}")
        return False


# ── Récap stratégie hebdomadaire ──────────────────────────────────────────────

def _direction_badge(direction: str) -> str:
    color = {"ACHAT": "#00c853", "VENTE": "#f44336"}.get(direction, "#888")
    return (f'<span style="display:inline-block;padding:2px 10px;border-radius:10px;'
            f'background:{color};color:#fff;font-weight:bold;font-size:12px">{direction}</span>')


def _table(title: str, rows: list[dict], n_coaches: int) -> str:
    if not rows:
        return f"<h3 style='color:#888'>{title}</h3><p style='color:#666'>Aucune donnée.</p>"
    body = ""
    for r in rows:
        levels = ", ".join(r.get("key_levels") or []) or "—"
        body += f"""<tr style="border-bottom:1px solid #2a2a2a">
            <td style="padding:8px 10px;font-weight:bold;color:#eee">{r.get('ticker','—')}</td>
            <td style="padding:8px 10px">{_direction_badge(r.get('direction','NEUTRE'))}</td>
            <td style="padding:8px 10px;color:#aaa">{r.get('consensus','—')}</td>
            <td style="padding:8px 10px;color:#888;font-size:12px">{levels}</td>
            <td style="padding:8px 10px;color:#888;font-size:12px;max-width:380px">{r.get('summary','')}</td>
        </tr>"""
    return f"""<h3 style="color:#fff;border-bottom:2px solid #444;padding-bottom:6px;margin-top:24px">{title}</h3>
        <table style="width:100%;border-collapse:collapse;font-size:13px">
            <thead><tr style="background:#2a2a2a">
                <th style="text-align:left;padding:8px 10px;color:#aaa">Ticker</th>
                <th style="text-align:left;padding:8px 10px;color:#aaa">Direction</th>
                <th style="text-align:left;padding:8px 10px;color:#aaa">Consensus</th>
                <th style="text-align:left;padding:8px 10px;color:#aaa">Niveaux clés</th>
                <th style="text-align:left;padding:8px 10px;color:#aaa">Justification</th>
            </tr></thead><tbody>{body}</tbody>
        </table>"""


def send_zone_alert_email(
    ticker:        str,
    ouinex_ticker: str,
    price:         float,
    level_type:    str,        # "support" | "resistance"
    level_value:   float,
    direction:     str,        # "ACHAT" | "VENTE" | "NEUTRE"
    advice_emoji:  str,
    advice_text:   str,
    strategy_summary: str = "",
    coach:         str = "coach IVT",
    is_arena:      bool = False,
    source:        str = "XnTrader",
) -> bool:
    """Email d'alerte quand une zone clé de la synthèse est touchée.
    Inclut le nom du coach qui a publié le niveau pour distinguer une zone
    info-à-surveiller d'un signal stratégie actionnable.
    """
    if not _ENABLED or not _FROM or not _TO or not _PASSWORD:
        return False

    type_label = "Support"  if level_type == "support" else "Résistance"
    type_color = "#00c853"  if level_type == "support" else "#f44336"
    dir_color  = {"ACHAT": "#00c853", "VENTE": "#f44336"}.get(direction, "#888")
    delta_pct  = (price - level_value) / level_value * 100 if level_value else 0
    sign       = "+" if delta_pct >= 0 else ""
    now        = datetime.now(_CET).strftime("%d/%m/%Y %H:%M CET")
    arena_tag  = " [Arena]" if is_arena else ""
    arena_banner = (
        '<div style="background:#ff9800;color:#000;padding:8px 16px;font-weight:bold;'
        'font-size:12px;text-align:center">🎯 INFO À SURVEILLER (pas un signal de stratégie)</div>'
    ) if is_arena else ""

    subject = f"[{source}] 🎯 Niveau {coach}{arena_tag} — {ticker} touche {type_label.lower()} {level_value:g} ({direction})"

    html = f"""<!DOCTYPE html><html><body style="font-family:Arial,sans-serif;background:#1a1a1a;color:#eee;padding:20px">
<div style="max-width:520px;margin:0 auto;background:#242424;border-radius:10px;overflow:hidden">
  {arena_banner}
  <div style="background:{type_color};padding:14px 22px">
    <div style="font-size:20px;font-weight:bold;color:#fff">🎯 Niveau {coach} — {type_label} {ticker} touché</div>
    <div style="font-size:12px;color:rgba(255,255,255,0.85);margin-top:2px">{now} · Ouinex {ouinex_ticker}</div>
  </div>
  <div style="padding:18px 22px">
    <table style="width:100%;font-size:14px;border-collapse:collapse">
      <tr><td style="padding:6px 0;color:#888">Coach</td>
          <td style="padding:6px 0;text-align:right;color:#fff;font-weight:bold">{coach}</td></tr>
      <tr><td style="padding:6px 0;color:#888">Niveau</td>
          <td style="padding:6px 0;text-align:right;color:#fff;font-weight:bold">{level_value:g}</td></tr>
      <tr><td style="padding:6px 0;color:#888">Prix actuel</td>
          <td style="padding:6px 0;text-align:right;color:#fff;font-weight:bold">{price:g}
              <span style="color:#888;font-size:11px">({sign}{delta_pct:.2f}%)</span></td></tr>
      <tr><td style="padding:6px 0;color:#888">Biais coach</td>
          <td style="padding:6px 0;text-align:right">
              <span style="display:inline-block;padding:2px 10px;border-radius:10px;background:{dir_color};color:#fff;font-weight:bold;font-size:12px">{direction}</span>
          </td></tr>
    </table>
    <div style="margin-top:14px;padding:12px;background:#1a1a1a;border-radius:6px">
      <div style="font-size:14px;color:#fff;margin-bottom:6px">{advice_emoji} Conseil</div>
      <div style="font-size:13px;color:#ccc;line-height:1.4">{advice_text}</div>
    </div>
    {f'<div style="margin-top:14px;font-size:11px;color:#666;font-style:italic">Contexte stratégie : {strategy_summary[:300]}</div>' if strategy_summary else ''}
    <p style="font-size:11px;color:#555;margin-top:18px">{source} · Alerte zone automatique — info à surveiller, pas un ordre</p>
  </div>
</div>
</body></html>"""

    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"]    = _FROM
    msg["To"]      = _TO
    msg.attach(MIMEText(html, "html", "utf-8"))

    try:
        with smtplib.SMTP(_HOST, _PORT, timeout=10) as server:
            server.starttls()
            server.login(_FROM, _PASSWORD)
            server.sendmail(_FROM, _TO, msg.as_string())
        logger.success(f"Email zone envoyé : {subject}")
        return True
    except Exception as e:
        logger.warning(f"Email zone échec : {e}")
        return False


def send_strategy_email(strategy_data: dict, source: str = "XnTrader") -> bool:
    """Email de récap hebdomadaire des positions à prendre par instrument."""
    if not _ENABLED or not _FROM or not _TO or not _PASSWORD:
        return False

    n_briefs  = strategy_data.get("n_briefs",  0)
    n_coaches = strategy_data.get("n_coaches", 0)
    n_days    = strategy_data.get("lookback_days", 3)
    today_str = datetime.now(_CET).strftime("%d/%m/%Y")
    subject   = f"[{source}] Stratégie semaine — {today_str}"

    indices_html = _table("📊 Indices",   strategy_data.get("indices", []), n_coaches)
    forex_html   = _table("💱 Forex",     strategy_data.get("forex",   []), n_coaches)
    crypto_html  = _table("₿ Crypto",     strategy_data.get("crypto",  []), n_coaches)

    html = f"""<!DOCTYPE html><html><body style="font-family:Arial,sans-serif;background:#1a1a1a;color:#eee;padding:20px">
<div style="max-width:780px;margin:0 auto;background:#242424;border-radius:10px;overflow:hidden">
  <div style="background:#1565c0;padding:18px 24px">
    <div style="font-size:22px;font-weight:bold;color:#fff">📈 Stratégie de la semaine</div>
    <div style="font-size:12px;color:rgba(255,255,255,0.85);margin-top:4px">
      Synthèse de {n_briefs} briefing(s) · {n_coaches} coachs · {n_days} derniers jours · {today_str}
    </div>
  </div>
  <div style="padding:8px 24px 24px">
    {indices_html}
    {forex_html}
    {crypto_html}
    <p style="font-size:11px;color:#555;margin-top:24px;border-top:1px solid #333;padding-top:12px">
      {source} · Synthèse IA hebdomadaire — pas de SL/TP suggéré, à calibrer manuellement avant exécution.
    </p>
  </div>
</div>
</body></html>"""

    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"]    = _FROM
    msg["To"]      = _TO
    msg.attach(MIMEText(html, "html", "utf-8"))

    try:
        with smtplib.SMTP(_HOST, _PORT, timeout=15) as server:
            server.starttls()
            server.login(_FROM, _PASSWORD)
            server.sendmail(_FROM, _TO, msg.as_string())
        logger.success(f"Email stratégie envoyé : {subject}")
        return True
    except Exception as e:
        logger.warning(f"Email stratégie échec : {e}")
        return False


def send_ibeam_restart_invitation(
    restart_url: str,
    age_hours: float,
    *,
    session_warn_hours: float = 144.0,
    validity_hours: float = 48.0,
) -> bool:
    """
    Email d'invitation à déclencher un restart IBeam.

    L'utilisateur clique sur `restart_url` qui appelle l'endpoint Flask
    `/ibeam/restart-trigger?token=...`. Le serveur valide le token HMAC
    (single-use, expiry validity_hours), déclenche `docker restart ibeam`,
    et l'utilisateur reçoit un push MFA sur IBKR Mobile à valider.

    Le pattern email/click → restart → push MFA permet à l'utilisateur de
    choisir le bon moment (par exemple soir, pas en plein cycle trading).
    """
    if not _ENABLED or not _FROM or not _TO or not _PASSWORD:
        return False
    ts = datetime.now(_CET).strftime("%d/%m %H:%M CET")
    days = age_hours / 24
    subject = f"[XnTrader] Renouveler session IBeam ({days:.1f}j) — click 'Valider'"
    html = (
        f"<div style='font-family:Arial,sans-serif;max-width:560px'>"
        f"<h3 style='color:#ff9800'>🔄 Session IBeam Gateway à renouveler</h3>"
        f"<p>La session IBKR Client Portal est ouverte depuis "
        f"<strong>{days:.1f} jours</strong> (seuil d'alerte : "
        f"{session_warn_hours/24:.1f}j). Une session est valide ~7 jours ; "
        f"il faut renouveler avant expiration sinon le feed cash DAX s'arrête "
        f"et la stratégie IVT_INTRADAY_CASH ne reçoit plus de bars.</p>"
        f"<p>Quand <strong>tu es prêt</strong> à recevoir le push 2FA sur ton "
        f"iPhone (IBKR Mobile), clique le bouton ci-dessous. Tu auras "
        f"quelques secondes après le clic pour valider le push.</p>"
        f"<p style='margin:28px 0'>"
        f"<a href='{restart_url}' "
        f"style='background:#ff9800;color:white;padding:12px 24px;"
        f"text-decoration:none;border-radius:4px;font-weight:bold'>"
        f"Valider maintenant — Redémarrer IBeam</a>"
        f"</p>"
        f"<p style='color:#888;font-size:12px'>"
        f"Lien valide {validity_hours:.0f}h, à usage unique. "
        f"Envoyé à {ts}.<br>"
        f"Si tu ignores cet email pendant 24h, un autre sera envoyé "
        f"(cooldown anti-spam). À 0j de marge, le feed s'interrompt."
        f"</p>"
        f"</div>"
    )
    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"]    = _FROM
    msg["To"]      = _TO
    msg.attach(MIMEText(html, "html", "utf-8"))
    try:
        with smtplib.SMTP(_HOST, _PORT, timeout=10) as server:
            server.starttls()
            server.login(_FROM, _PASSWORD)
            server.sendmail(_FROM, _TO, msg.as_string())
        logger.success(f"Email IBeam restart-invitation envoyé ({days:.1f}j de session)")
        return True
    except Exception as e:
        logger.warning(f"Email IBeam restart-invitation échec : {e}")
        return False
