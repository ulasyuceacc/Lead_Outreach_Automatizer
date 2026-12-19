import datetime as dt
import ipaddress
import socket
import ssl
import threading
import time

import pytest

from outreach_app import app as app_module
from outreach_app.crypto import encrypt_secret
from outreach_app.services import email_service as es
from outreach_app.services import settings_service as st


# --- settings -------------------------------------------------------------

def put(client, values=None, **kw):
    return client.put("/api/settings", json={"values": values or {}, **kw})


def test_secrets_are_never_returned(client, db):
    r = put(client, {"millionverifier_api_key": "topsecret"})
    assert "topsecret" not in r.text and "topsecret" not in client.get("/api/settings").text
    assert r.json()["settings"]["millionverifier_api_key_set"] == "true"
    put(client, {"millionverifier_api_key": ""})  # blank = keep
    assert st.get_setting(db, "millionverifier_api_key") == "topsecret"
    put(client, clear_secrets=["millionverifier_api_key"])
    db.expire_all()
    assert st.get_setting(db, "millionverifier_api_key") == ""


@pytest.mark.parametrize("start,end", [("8.30", "17:30"), ("25:00", "17:30"), ("", "17:30"), ("18:00", "17:30")])
def test_invalid_hours_change_nothing(client, db, start, end):
    values = {"default_daily_limit": "99", "business_hours_start": start, "business_hours_end": end}
    assert put(client, values).status_code == 400
    assert st.get_all_settings(db)["default_daily_limit"] == "20"


def test_hours_are_normalised_and_broken_value_never_means_always_open(client, monkeypatch):
    assert put(client, {"business_hours_start": "9:00"}).json()["settings"]["business_hours_start"] == "09:00"
    night = dt.datetime(2026, 12, 14, 3, 0, tzinfo=st.TR_TZ)  # Monday
    broken = {**st.DEFAULT_SETTINGS, "business_hours_start": "8.30"}
    monkeypatch.setattr(st, "tr_now", lambda: night)
    assert not st.is_within_business_hours(broken)
    monkeypatch.setattr(st, "tr_now", lambda: night.replace(hour=10))
    assert st.is_within_business_hours(broken)


# --- request guard --------------------------------------------------------

@pytest.mark.parametrize(
    "host,code", [("evil.example", 400), ("127.0.0.1:8050", 200), ("localhost:8050", 200), ("[::1]:8050", 200)]
)
def test_host_allow_list(client, host, code):
    assert client.get("/api/settings", headers={"Host": host}).status_code == code


@pytest.mark.parametrize("headers,code", [
    ({}, 200),
    ({"Origin": "http://127.0.0.1:8050", "Sec-Fetch-Site": "same-origin"}, 200),
    ({"Origin": "https://evil.example"}, 403),
    ({"Origin": "null"}, 403),
    ({"Origin": "http://127.0.0.1:3000"}, 403),
    ({"Sec-Fetch-Site": "cross-site"}, 403),
    ({"Sec-Fetch-Site": "same-site"}, 403),
])
def test_cross_site_writes_are_blocked(client, headers, code):
    assert client.put("/api/settings", json={"values": {}}, headers=headers).status_code == code


def test_cross_site_send_is_blocked(client, make, outbox):
    d = make.draft(make.campaign(make.account()))
    r = client.post(f"/api/drafts/{d.id}/send", headers={"Origin": "https://evil.example", "Content-Type": "text/plain"})
    assert r.status_code == 403 and outbox == []


def test_oauth_callback_needs_a_fresh_state(client, monkeypatch):
    def no_exchange(*args, **kwargs):
        raise AssertionError("token exchange must not start")

    monkeypatch.setattr(app_module, "build_google_oauth_flow", no_exchange)
    app_module._oauth_states["old"] = {"daily_limit": 20, "created": time.time() - 3600}
    for state in ("unknown", "old"):
        r = client.get(f"/api/oauth/google/callback?code=x&state={state}", follow_redirects=False)
        assert r.is_redirect and "oauth_error" in r.headers["location"]


# --- mail classification --------------------------------------------------

@pytest.mark.parametrize("sender,subject,body,headers,bounce", [
    ("mailer-daemon@googlemail.com", "Delivery Status Notification (Failure)", "", {}, True),
    ("postmaster@firm.test", "Undeliverable", "", {}, True),
    ("x@firm.test", "Undeliverable: Hello", "Remote server said: 550 5.1.1 no such user", {}, True),
    ("x@firm.test", "hi", "", {"Content-Type": "multipart/report; report-type=delivery-status"}, True),
    ("x@firm.test", "Okundu", "", {"Content-Type": "multipart/report; report-type=disposition-notification"}, False),
    ("ali@firm.test", "Re: Hello", "Bizi 0212 550 12 34 numarasından arayın", {}, False),
    ("ali@firm.test", "Re: Hello", "Kargo teslim edilemedi, 5.1.2026 tarihinde konuşalım", {}, False),
])
def test_bounce_classification(sender, subject, body, headers, bounce):
    assert es.classify_incoming_email(sender, subject, body, headers)[0] is bounce


# --- TLS ------------------------------------------------------------------

@pytest.fixture
def self_signed(tmp_path):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "127.0.0.1")])
    now = dt.datetime.now(dt.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(1)
        .not_valid_before(now - dt.timedelta(days=1))
        .not_valid_after(now + dt.timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), False)
        .sign(key, hashes.SHA256())
    )
    pem = tmp_path / "server.pem"
    pem.write_bytes(
        key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
        + cert.public_bytes(serialization.Encoding.PEM)
    )
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(pem)
    return ctx


def fake_server(ctx, protocol):
    """One-connection SMTP (STARTTLS) or IMAPS server; returns (port, data received after TLS, thread)."""
    sock = socket.create_server(("127.0.0.1", 0))
    sock.settimeout(10)
    received = []

    def run():
        try:
            conn, _ = sock.accept()
            conn.settimeout(5)
            if protocol == "smtp":
                conn.sendall(b"220 test\r\n")
                conn.recv(1000)
                conn.sendall(b"250-test\r\n250 STARTTLS\r\n")
                conn.recv(1000)
                conn.sendall(b"220 go\r\n")
            with ctx.wrap_socket(conn, server_side=True) as tls:
                if protocol == "imap":
                    tls.sendall(b"* OK IMAP4rev1\r\n")
                while data := tls.recv(1000):
                    received.append(data)
                    if protocol == "smtp":
                        ehlo = data.upper().startswith(b"EHLO")
                        tls.sendall(b"250-test\r\n250 AUTH PLAIN\r\n" if ehlo else b"535 no\r\n")
                    else:
                        tag = data.split(b" ")[0]
                        if b"CAPABILITY" in data:
                            tls.sendall(b"* CAPABILITY IMAP4rev1\r\n" + tag + b" OK done\r\n")
                        else:
                            tls.sendall(tag + b" NO bad\r\n")
        except OSError:
            pass
        finally:
            sock.close()

    t = threading.Thread(target=run, daemon=True)
    t.start()
    return sock.getsockname()[1], received, t


def attempt(protocol, port, make, db):
    if protocol == "smtp":
        acc = make.account(smtp_host="127.0.0.1", smtp_port=port)
        with pytest.raises(es.NotSentError):
            es._smtp_send(acc, "pw-secret", "x@y.test", "Subject: x\r\n\r\nx")
    else:
        acc = make.account(imap_host="127.0.0.1", imap_port=port, encrypted_password=encrypt_secret("pw-secret"))
        es.sync_account_inbox(acc, db)


@pytest.mark.parametrize("protocol", ["smtp", "imap"])
@pytest.mark.parametrize("verified", [True, False])
def test_password_is_not_sent_to_unverified_server(protocol, verified, self_signed, make, db, monkeypatch):
    if not verified:  # control: without verification the same fake server does get a login attempt
        insecure = ssl.create_default_context()
        insecure.check_hostname, insecure.verify_mode = False, ssl.CERT_NONE
        monkeypatch.setattr(es, "tls_context", lambda: insecure)
    port, received, thread = fake_server(self_signed, protocol)
    attempt(protocol, port, make, db)
    thread.join(10)
    assert any(b"AUTH" in d or b"LOGIN" in d for d in received) is (not verified)
