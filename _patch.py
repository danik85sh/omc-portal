src = open("app.py").read()

if "import requests" not in src:
src = src.replace("from flask import",
"import requests\nfrom flask import", 1)

old = r'''def send_login_email(email, link):
host = os.environ.get("SMTP_HOST")
if not host:
# No SMTP configured: log the link (fine for local / lab testing).
print(f"\n[magic-link] for {email}:\n {link}\n")
return
msg = EmailMessage()
msg["Subject"] = "Your OMC Portal sign-in link"
msg["From"] = os.environ.get("SMTP_FROM", "omc-portal@example.com")
msg["To"] = email
msg.set_content(f"Click to sign in (valid {TOKEN_TTL_MIN} minutes):\n\n{link}\n")
with smtplib.SMTP(host, int(os.environ.get("SMTP_PORT", 587))) as s:
s.starttls()
user = os.environ.get("SMTP_USER")
if user:
s.login(user, os.environ.get("SMTP_PASSWORD", ""))
s.send_message(msg)'''

new = r'''def send_login_email(email, link):
"""Send magic-link via Brevo HTTP API (port 443; works where SMTP is blocked).
Falls back to SMTP, then to logging. Never raises so sign-in cannot 500."""
subject = "Your OMC Portal sign-in link"
text = f"Click to sign in (valid {TOKEN_TTL_MIN} minutes):\n\n{link}\n"
sender = os.environ.get("SMTP_FROM", "omc-portal@example.com")
try:
brevo_key = os.environ.get("BREVO_API_KEY")
if brevo_key:
r = requests.post(
"https://api.brevo.com/v3/smtp/email",
headers={"api-key": brevo_key,
"accept": "application/json",
"content-type": "application/json"},
json={"sender": {"email": sender, "name": "OMC Portal"},
"to": [{"email": email}],
"subject": subject,
"textContent": text},
timeout=15)
r.raise_for_status()
print(f"[mail] Brevo API: sent to {email}")
return True
host = os.environ.get("SMTP_HOST")
if host:
msg = EmailMessage()
msg["Subject"] = subject
msg["From"] = sender
msg["To"] = email
msg.set_content(text)
with smtplib.SMTP(host, int(os.environ.get("SMTP_PORT", 587)),
timeout=15) as s:
s.starttls()
user = os.environ.get("SMTP_USER")
if user:
s.login(user, os.environ.get("SMTP_PASSWORD", ""))
s.send_message(msg)
print(f"[mail] SMTP: sent to {email}")
return True
except Exception as exc:
print(f"[mail] send failed ({exc}); link logged below.")
print(f"\n[magic-link] for {email}:\n {link}\n")
return False'''

assert old in src, "Original function not found — app.py may differ from expected."
open("app.py", "w").write(src.replace(old, new))
print("Patched app.py OK")
