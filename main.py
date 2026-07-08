"""
Foot Session — Serveur de licences
==================================
Petit service en ligne (FastAPI) qui :
  - reçoit les paiements Stripe (webhook) et génère un CODE unique par abonnement,
  - envoie le code par email au client,
  - active/vérifie les postes (1 pour solo, 3 pour club), avec limite de postes,
  - verrouille automatiquement si l'abonnement est annulé.

Aucune donnée bancaire ne transite ici : Stripe gère tout le paiement.
Stockage = PostgreSQL (base gratuite Neon/Supabase), via la variable DATABASE_URL.
Configuration = variables d'environnement (voir .env.example). Aucun secret dans le code.
"""
import os, secrets, string, smtplib, json, time, urllib.request
from email.mime.text import MIMEText
from contextlib import closing
from fastapi import FastAPI, Request, Form, HTTPException, Header
from fastapi.responses import JSONResponse
import stripe
import psycopg2
from psycopg2.extras import RealDictCursor

APP_NAME              = "Matchlyz"
STRIPE_SECRET_KEY     = os.environ.get("STRIPE_SECRET_KEY", "")
STRIPE_WEBHOOK_SECRET = os.environ.get("STRIPE_WEBHOOK_SECRET", "")
ADMIN_TOKEN           = os.environ.get("ADMIN_TOKEN", "change-me")
DATABASE_URL          = os.environ.get("DATABASE_URL", "").strip()  # ex: postgresql://user:pass@host/db?sslmode=require
DEFAULT_SEATS         = int(os.environ.get("DEFAULT_SEATS", "1"))
TRIAL_DAYS            = int(os.environ.get("TRIAL_DAYS", "15"))  # durée de l'essai gratuit
# Correspondance price Stripe -> offre. Ex : {"price_123":{"plan":"solo","seats":1}}
# Sinon on lit les metadata "plan"/"seats" posées sur le Price/Produit dans Stripe.
PLANS                 = json.loads(os.environ.get("PLANS_JSON", "{}"))
# Email (SMTP). Si non configuré, le code est juste imprimé dans les logs.
SMTP_HOST = os.environ.get("SMTP_HOST", "")
SMTP_PORT = int(os.environ.get("SMTP_PORT", "587"))
SMTP_USER = os.environ.get("SMTP_USER", "")
SMTP_PASS = os.environ.get("SMTP_PASS", "")
SMTP_FROM = os.environ.get("SMTP_FROM", SMTP_USER)
PORTAL_URL = os.environ.get("STRIPE_PORTAL_URL", "")  # lien portail client (annulation) optionnel
# Envoi d'e-mail via API HTTP Brevo (Render bloque le SMTP sortant). Clé = BREVO_API_KEY.
BREVO_API_KEY = os.environ.get("BREVO_API_KEY", "").strip()
SENDER_EMAIL  = os.environ.get("SENDER_EMAIL", SMTP_USER).strip()  # adresse expéditeur vérifiée dans Brevo

stripe.api_key = STRIPE_SECRET_KEY
app = FastAPI(title=f"{APP_NAME} — Licences")


class _Conn:
    """Petit adaptateur : garde le style c.execute(...).fetchone() du code d'origine."""
    def __init__(self, raw):
        self._raw = raw
    def execute(self, sql, params=()):
        cur = self._raw.cursor()
        cur.execute(sql, params)
        return cur
    def commit(self):
        self._raw.commit()
    def close(self):
        self._raw.close()


def db():
    dsn = DATABASE_URL
    if dsn and "sslmode=" not in dsn:
        sep = "&" if "?" in dsn else "?"
        dsn = f"{dsn}{sep}sslmode=require"
    return _Conn(psycopg2.connect(dsn, cursor_factory=RealDictCursor))


def init_db():
    with closing(db()) as c:
        c.execute("""CREATE TABLE IF NOT EXISTS licenses(
            code TEXT PRIMARY KEY, email TEXT, plan TEXT, seats INTEGER,
            stripe_customer TEXT, stripe_sub TEXT, status TEXT,
            created DOUBLE PRECISION, current_period_end DOUBLE PRECISION)""")
        c.execute("""CREATE TABLE IF NOT EXISTS devices(
            code TEXT, machine_id TEXT, machine_name TEXT,
            first_seen DOUBLE PRECISION, last_seen DOUBLE PRECISION,
            PRIMARY KEY(code, machine_id))""")
        # Essais gratuits : date de fin de l'essai (NULL pour les licences payantes).
        try:
            c.execute("ALTER TABLE licenses ADD COLUMN IF NOT EXISTS trial_end DOUBLE PRECISION")
        except Exception:
            pass
        c.commit()


try:
    init_db()
except Exception as e:
    print("[DB] init différée (DATABASE_URL pas encore prêt ?) :", e)


def gen_code():
    alphabet = string.ascii_uppercase + string.digits
    blk = lambda: "".join(secrets.choice(alphabet) for _ in range(4))
    while True:
        code = f"MLZ-{blk()}-{blk()}-{blk()}"
        with closing(db()) as c:
            if not c.execute("SELECT 1 FROM licenses WHERE code=%s", (code,)).fetchone():
                return code


def send_code_email(email, code, plan, seats):
    if not email:
        print("[EMAIL] pas d'email client — code :", code); return
    portal = f"\nGérer ou annuler ton abonnement à tout moment : {PORTAL_URL}\n" if PORTAL_URL else ""
    subject = f"Ton code {APP_NAME}"
    body = f"""Bonjour,

Merci pour ton abonnement {APP_NAME} !

Voici ton code d'activation :

    {code}

Offre : {plan}  ·  Postes autorisés : {seats}

Pour activer :
  1. Ouvre l'application {APP_NAME}.
  2. Colle ton code dans l'écran d'activation.
  3. C'est prêt sur cet ordinateur.
{portal}
Bonne analyse !
L'équipe {APP_NAME}
"""
    # 1) Brevo (API HTTP) — Render autorise le HTTPS sortant, contrairement au SMTP.
    if BREVO_API_KEY:
        try:
            payload = json.dumps({
                "sender": {"email": SENDER_EMAIL, "name": APP_NAME},
                "to": [{"email": email}],
                "subject": subject,
                "textContent": body,
            }).encode("utf-8")
            req = urllib.request.Request(
                "https://api.brevo.com/v3/smtp/email", data=payload,
                headers={"api-key": BREVO_API_KEY, "content-type": "application/json",
                         "accept": "application/json"})
            with urllib.request.urlopen(req, timeout=15) as r:
                print(f"[EMAIL] code envoyé via Brevo à {email} (HTTP {r.status})")
        except Exception as e:
            print(f"[EMAIL] échec Brevo à {email} : {e} — code : {code}")
        return

    # 2) SMTP classique (souvent bloqué chez l'hébergeur) — sinon simple log.
    if not SMTP_HOST:
        print(f"[EMAIL non configuré] code pour {email} : {code} (plan {plan}, {seats} poste(s))"); return
    msg = MIMEText(body, _charset="utf-8")
    msg["Subject"] = subject
    msg["From"] = SMTP_FROM
    msg["To"] = email
    try:
        with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=15) as s:
            s.starttls(); s.login(SMTP_USER, SMTP_PASS)
            s.sendmail(SMTP_FROM, [email], msg.as_string())
        print(f"[EMAIL] code envoyé à {email}")
    except Exception as e:
        print(f"[EMAIL] échec envoi à {email} : {e} — code : {code}")


def plan_for_price(price_id, price_obj=None):
    if price_id in PLANS:
        p = PLANS[price_id]; return p.get("plan", "solo"), int(p.get("seats", 1))
    plan, seats = "solo", DEFAULT_SEATS
    md = dict((price_obj or {}).get("metadata") or {})
    # repli : métadonnées du PRODUIT (on met plan/seats sur le produit dans Stripe ; le prix les hérite)
    prod = (price_obj or {}).get("product")
    if isinstance(prod, dict):
        pmd = prod.get("metadata") or {}
        for k, v in pmd.items():
            md.setdefault(k, v)
    try:
        seats = int(md.get("seats", seats))
    except Exception:
        pass
    return md.get("plan", plan), seats


def license_active(lic):
    # Statut tenu à jour par les webhooks Stripe. active/trialing/past_due = utilisable.
    return bool(lic) and lic["status"] in ("active", "trialing", "past_due")


@app.get("/health")
def health():
    return {"ok": True, "app": APP_NAME}


@app.post("/stripe/webhook")
async def stripe_webhook(request: Request, stripe_signature: str = Header(None)):
    payload = await request.body()
    try:
        stripe.Webhook.construct_event(payload, stripe_signature, STRIPE_WEBHOOK_SECRET)
    except Exception:
        raise HTTPException(400, "signature invalide")
    # On travaille sur du JSON pur (dict) pour éviter les incompatibilités de version du SDK Stripe.
    evt = json.loads(payload)
    t = evt["type"]; obj = evt["data"]["object"]

    if t == "checkout.session.completed":
        sub_id = obj.get("subscription"); cust = obj.get("customer")
        email = (obj.get("customer_details") or {}).get("email") or obj.get("customer_email")
        plan, seats, cpe = "solo", DEFAULT_SEATS, 0
        if sub_id:
            sub = stripe.Subscription.retrieve(sub_id, expand=["items.data.price.product"])
            sub = sub.to_dict_recursive() if hasattr(sub, "to_dict_recursive") else json.loads(str(sub))
            price = sub["items"]["data"][0]["price"]
            plan, seats = plan_for_price(price["id"], price)
            cpe = sub.get("current_period_end") or sub["items"]["data"][0].get("current_period_end", 0)
        with closing(db()) as c:
            row = c.execute("SELECT code FROM licenses WHERE stripe_sub=%s", (sub_id,)).fetchone()
            if row:
                code = row["code"]
            else:
                code = gen_code()
                c.execute("""INSERT INTO licenses
                    (code,email,plan,seats,stripe_customer,stripe_sub,status,created,current_period_end)
                    VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                    (code, email, plan, seats, cust, sub_id, "active", time.time(), cpe))
                c.commit()
        send_code_email(email, code, plan, seats)

    elif t in ("customer.subscription.updated", "customer.subscription.deleted"):
        sub_id = obj.get("id")
        status = "canceled" if t == "customer.subscription.deleted" else obj.get("status", "canceled")
        cpe = obj.get("current_period_end", 0)
        with closing(db()) as c:
            c.execute("UPDATE licenses SET status=%s, current_period_end=%s WHERE stripe_sub=%s",
                      (status, cpe, sub_id)); c.commit()

    return {"received": True}


@app.post("/activate")
def activate(code: str = Form(...), machine_id: str = Form(...), machine_name: str = Form("")):
    code = code.strip().upper()
    with closing(db()) as c:
        lic = c.execute("SELECT * FROM licenses WHERE code=%s", (code,)).fetchone()
        if not lic:
            return JSONResponse({"ok": False, "error": "code_inconnu"}, status_code=404)
        if not license_active(lic):
            return JSONResponse({"ok": False, "error": "abonnement_inactif"}, status_code=402)
        dev = c.execute("SELECT 1 FROM devices WHERE code=%s AND machine_id=%s", (code, machine_id)).fetchone()
        if not dev:
            n = c.execute("SELECT COUNT(*) AS n FROM devices WHERE code=%s", (code,)).fetchone()["n"]
            if n >= lic["seats"]:
                return JSONResponse({"ok": False, "error": "postes_max", "seats": lic["seats"]}, status_code=409)
            c.execute("INSERT INTO devices(code,machine_id,machine_name,first_seen,last_seen) VALUES(%s,%s,%s,%s,%s)",
                      (code, machine_id, machine_name, time.time(), time.time()))
        else:
            c.execute("UPDATE devices SET last_seen=%s, machine_name=%s WHERE code=%s AND machine_id=%s",
                      (time.time(), machine_name, code, machine_id))
        c.commit()
        used = c.execute("SELECT COUNT(*) AS n FROM devices WHERE code=%s", (code,)).fetchone()["n"]
    return {"ok": True, "plan": lic["plan"], "seats": lic["seats"], "used": used}


@app.post("/trial")
def trial(email: str = Form(...), machine_id: str = Form(...), machine_name: str = Form("")):
    email = email.strip().lower()
    if "@" not in email or "." not in email:
        return JSONResponse({"ok": False, "error": "email_invalide"}, status_code=400)
    now = time.time()
    with closing(db()) as c:
        # 1 essai par e-mail
        row = c.execute("SELECT code, trial_end FROM licenses WHERE plan='trial' AND email=%s", (email,)).fetchone()
        if row:
            code = row["code"]; exp = row["trial_end"] or 0
            dev = c.execute("SELECT 1 FROM devices WHERE code=%s AND machine_id=%s", (code, machine_id)).fetchone()
            if dev:  # même ordinateur : on laisse reprendre l'essai s'il reste du temps
                if now > exp:
                    return JSONResponse({"ok": False, "error": "essai_termine"}, status_code=402)
                return {"ok": True, "plan": "trial", "trial_end": exp, "code": code}
            return JSONResponse({"ok": False, "error": "essai_deja_utilise"}, status_code=409)
        # 1 essai par ordinateur (empêche un nouvel essai avec un autre e-mail sur la même machine)
        used = c.execute("""SELECT 1 FROM devices d JOIN licenses l ON l.code=d.code
                            WHERE l.plan='trial' AND d.machine_id=%s""", (machine_id,)).fetchone()
        if used:
            return JSONResponse({"ok": False, "error": "essai_deja_utilise_ordinateur"}, status_code=409)
        code = gen_code()
        trial_end = now + TRIAL_DAYS * 86400
        c.execute("""INSERT INTO licenses
            (code,email,plan,seats,stripe_customer,stripe_sub,status,created,current_period_end,trial_end)
            VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            (code, email, "trial", 1, None, None, "trialing", now, 0, trial_end))
        c.execute("INSERT INTO devices(code,machine_id,machine_name,first_seen,last_seen) VALUES(%s,%s,%s,%s,%s)",
                  (code, machine_id, machine_name, now, now))
        c.commit()
    return {"ok": True, "plan": "trial", "trial_end": trial_end, "code": code}


@app.post("/check")
def check(code: str = Form(...), machine_id: str = Form(...)):
    code = code.strip().upper()
    with closing(db()) as c:
        lic = c.execute("SELECT * FROM licenses WHERE code=%s", (code,)).fetchone()
        if not lic:
            return JSONResponse({"ok": False, "error": "code_inconnu"}, status_code=404)
        dev = c.execute("SELECT 1 FROM devices WHERE code=%s AND machine_id=%s", (code, machine_id)).fetchone()
        if lic["plan"] == "trial":
            if time.time() > (lic["trial_end"] or 0):
                return {"ok": False, "error": "essai_termine"}
        elif not license_active(lic):
            return {"ok": False, "error": "abonnement_inactif"}
        if not dev:
            return {"ok": False, "error": "poste_non_autorise"}
        c.execute("UPDATE devices SET last_seen=%s WHERE code=%s AND machine_id=%s",
                  (time.time(), code, machine_id)); c.commit()
    return {"ok": True, "plan": lic["plan"], "trial_end": lic["trial_end"]}


@app.post("/release")
def release(code: str = Form(...), machine_id: str = Form(...)):
    # Libère un poste (le client change d'ordinateur).
    code = code.strip().upper()
    with closing(db()) as c:
        c.execute("DELETE FROM devices WHERE code=%s AND machine_id=%s", (code, machine_id)); c.commit()
    return {"ok": True}


@app.get("/admin/licenses")
def admin_licenses(token: str):
    if token != ADMIN_TOKEN:
        raise HTTPException(403, "interdit")
    with closing(db()) as c:
        lics = [dict(r) for r in c.execute("SELECT * FROM licenses ORDER BY created DESC").fetchall()]
        for l in lics:
            l["devices"] = [dict(r) for r in c.execute(
                "SELECT machine_id,machine_name,last_seen FROM devices WHERE code=%s", (l["code"],)).fetchall()]
    return {"count": len(lics), "licenses": lics}
