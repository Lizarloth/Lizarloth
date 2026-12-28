"""
Emails Pricedge sends on its own: "alert me below" price alerts and the stale
data warnings (main._check_staleness). They go out through auth._send, the same
route as the sign-in codes (Brevo's web API; Railway blocks SMTP).
"""
import os
import time
from datetime import datetime
from typing import Optional

import auth
from database import PriceHistory

SITE_NAMES = {"kotsovolos": "Kotsovolos", "plaisio": "Plaisio", "public": "Public",
              "praktiker": "Praktiker", "apothema": "Apothema", "bestprice": "BestPrice"}

_PAUSE_AFTER_FAILURE = 600      # seconds: a mail outage must not slow the price upload down
_paused_until = 0.0


def recipient() -> Optional[str]:
    """ALERT_EMAIL when set, else the first admin address."""
    to = os.getenv("ALERT_EMAIL", "").strip()
    return to or next(iter(sorted(auth.ADMIN_EMAILS)), None)


def send_email(to: Optional[str], subject: str, body: str) -> bool:
    global _paused_until
    if not to or not auth.EMAIL_ENABLED:
        print("⚠ alert not emailed: email or its recipient (ALERT_EMAIL / ADMIN_EMAILS) is not set up", flush=True)
        return False
    if time.monotonic() < _paused_until:
        return False
    try:
        auth._send(to, subject, body)
        return True
    except Exception as e:
        _paused_until = time.monotonic() + _PAUSE_AFTER_FAILURE
        print(f"❌ alert email failed: {e}", flush=True)
        return False


def _already_told(product, price: float, db, Alert) -> bool:
    """True when this drop was already emailed: no lower price since that email,
    and the price hasn't gone back above the limit in between."""
    last = (db.query(Alert)
            .filter(Alert.product_id == product.id, Alert.email_sent == True)
            .order_by(Alert.triggered_at.desc(), Alert.id.desc()).first())
    if not last or last.threshold != product.alert_threshold or price < last.current_price:
        return False
    return not (db.query(PriceHistory.id)
                .filter(PriceHistory.product_id == product.id,
                        PriceHistory.scraped_at > last.triggered_at,
                        PriceHistory.price > product.alert_threshold).first())


def check_and_alert(product, latest_price: float, db, Alert):
    """Email once when a product reaches its "alert me below" price, and again
    only if it drops further or goes back above the limit and returns."""
    if not product.alert_threshold or latest_price is None or latest_price > product.alert_threshold:
        return
    if _already_told(product, latest_price, db, Alert):
        return
    site = SITE_NAMES.get(product.site, product.site)
    sent = send_email(
        recipient(),          # never product.alert_email: any signed-in person could point it at a stranger
        f"Pricedge: {product.name} is now €{latest_price:.2f}",
        f"{product.name}\n{site}: €{latest_price:.2f} (your limit: €{product.alert_threshold:.2f})\n\n"
        f"{product.url}\n\nPricedge · {auth.SITE_URL}")
    db.add(Alert(
        product_id=product.id,
        product_name=product.name,
        site=product.site,
        condition="price_below",
        threshold=product.alert_threshold,
        current_price=latest_price,
        email_sent=sent,
        triggered_at=datetime.utcnow(),
    ))
    db.commit()
