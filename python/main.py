# SPDX-FileCopyrightText: Copyright (C) Arduino s.r.l. and/or its affiliated companies
#
# SPDX-License-Identifier: MPL-2.0

"""Monitorino: monitora server sulla rete locale, avvisa via email Gmail,
matrice LED e LED di stato quando uno risulta giu'."""

import logging
import os
import smtplib
import socket
import time
from collections import deque
from email.mime.text import MIMEText
from pathlib import Path

import yaml
from dotenv import load_dotenv

from arduino.app_utils import App, Bridge

# python/main.py -> risali di un livello per arrivare alla root dell'app
BASE_DIR = Path(__file__).resolve().parent.parent
CONFIG_PATH = BASE_DIR / "config.yaml"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger("monitorino")

SMTP_TIMEOUT = 15
EMAIL_RETRY_MAX_SECONDS = 900
HEARTBEAT_SECONDS = 3600


def load_config():
    with open(CONFIG_PATH, encoding="utf-8") as f:
        data = yaml.safe_load(f)
    servers = data.get("servers") or []
    if not servers:
        raise ValueError(f"Nessun server definito in {CONFIG_PATH}")
    return servers


class Settings:
    def __init__(self):
        load_dotenv(BASE_DIR / ".env")
        self.gmail_user = self._require("GMAIL_USER")
        self.gmail_app_password = self._require("GMAIL_APP_PASSWORD")
        self.gmail_to = [addr.strip() for addr in self._require("GMAIL_TO").split(",")]
        self.check_interval = int(os.environ.get("CHECK_INTERVAL_SECONDS", "60"))
        self.check_timeout = int(os.environ.get("CHECK_TIMEOUT_SECONDS", "3"))
        self.failure_threshold = int(os.environ.get("FAILURE_THRESHOLD", "3"))
        self.summary_hours = {
            int(h.strip())
            for h in os.environ.get("SUMMARY_HOURS", "8,20").split(",")
            if h.strip()
        }

        # The App's Docker container always runs on UTC regardless of the
        # board's system timezone, so SUMMARY_HOURS is interpreted against
        # TZ here (with automatic DST handling via the container's tzdata).
        tz = os.environ.get("TZ", "Europe/Rome")
        os.environ["TZ"] = tz
        if hasattr(time, "tzset"):
            time.tzset()

    @staticmethod
    def _require(name):
        value = os.environ.get(name)
        if not value:
            raise ValueError(
                f"Variabile d'ambiente {name} mancante. "
                f"Copia .env.example in .env e compilala."
            )
        return value


def check_port(host, port, timeout):
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def check_server(server, timeout):
    # Il ping ICMP non e' disponibile dentro il container dell'App (nessun
    # binario 'ping' ne' privilegi per raw socket), quindi la raggiungibilita'
    # si verifica con una connessione TCP sulla porta indicata (default 80).
    host = server["host"]
    port = server.get("port", 80)
    return check_port(host, port, timeout)


def send_email(settings, subject, body):
    msg = MIMEText(body)
    msg["Subject"] = subject
    msg["From"] = settings.gmail_user
    msg["To"] = ", ".join(settings.gmail_to)

    with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=SMTP_TIMEOUT) as smtp:
        smtp.login(settings.gmail_user, settings.gmail_app_password)
        smtp.sendmail(settings.gmail_user, settings.gmail_to, msg.as_string())

    log.info("Email inviata: %s", subject)


# Email in attesa di invio, in ordine cronologico: se l'invio fallisce restano
# in coda e vengono ritentate ai giri successivi.
pending_emails = deque(maxlen=50)
email_failures = 0
next_email_attempt = 0.0


def queue_email(subject, body):
    pending_emails.append((subject, body))


def flush_emails(settings):
    global email_failures, next_email_attempt

    if time.monotonic() < next_email_attempt:
        return
    while pending_emails:
        subject, body = pending_emails[0]
        try:
            send_email(settings, subject, body)
        except OSError as exc:  # errori di rete e smtplib.SMTPException
            # Attesa crescente, per non insistere su Gmail a ogni giro
            delay = min(
                settings.check_interval * 2 ** min(email_failures, 10),
                EMAIL_RETRY_MAX_SECONDS,
            )
            email_failures += 1
            next_email_attempt = time.monotonic() + delay
            log.error(
                "Invio email fallito (%s): %s. %d in coda, nuovo tentativo tra %ds",
                subject, exc, len(pending_emails), delay,
            )
            return
        pending_emails.popleft()
        email_failures = 0


def format_time(timestamp):
    return time.strftime("%d/%m/%Y alle %H:%M:%S", time.localtime(timestamp))


def notify_down(settings, name, host, down_since):
    queue_email(
        subject=f"[monitorino] {name} NON RAGGIUNGIBILE",
        body=(
            f"Il server '{name}' ({host}) non risponde da "
            f"{settings.failure_threshold} controlli consecutivi.\n\n"
            f"Primo controllo fallito: {format_time(down_since)}"
        ),
    )


def notify_up(name, host, down_since, up_at):
    queue_email(
        subject=f"[monitorino] {name} di nuovo raggiungibile",
        body=(
            f"Il server '{name}' ({host}) e' tornato raggiungibile.\n\n"
            f"Primo controllo fallito: {format_time(down_since)}\n"
            f"Di nuovo raggiungibile: {format_time(up_at)}"
        ),
    )


def build_summary_body(servers, state):
    lines = ["Riepilogo dello stato dei server monitorati:", ""]
    for server in servers:
        name = server["name"]
        host = server["host"]
        port = server.get("port", 80)
        status = "OK"
        if state[name]["is_down"]:
            status = f"DOWN dal {format_time(state[name]['down_since'])}"
        lines.append(f"- {name} ({host}:{port}): {status}")
    return "\n".join(lines)


def notify_summary(servers, state):
    all_ok = all(not s["is_down"] for s in state.values())
    subject = (
        "[monitorino] Riepilogo: tutti gli host sono OK"
        if all_ok
        else "[monitorino] Riepilogo: alcuni host in allarme"
    )
    queue_email(subject=subject, body=build_summary_body(servers, state))


servers = load_config()
settings = Settings()

log.info(
    "Avvio monitorino: %d server, intervallo %ds, soglia guasto %d controlli",
    len(servers), settings.check_interval, settings.failure_threshold,
)

state = {s["name"]: {"failures": 0, "is_down": False, "down_since": None} for s in servers}
monitor_status = "ok"
previous_monitor_status = "ok"
last_summary_date = {}
last_alarm_tone_date = {}
ok_count = len(servers)
ko_count = 0
last_heartbeat = None


def get_monitor_status():
    return monitor_status


def get_host_counts():
    return f"{ok_count},{ko_count}"


Bridge.provide("get_monitor_status", get_monitor_status)
Bridge.provide("get_host_counts", get_host_counts)

buzzer_checked = False


def check_buzzer_status():
    global buzzer_checked
    buzzer_checked = True
    try:
        ready = Bridge.call("get_buzzer_status")
        if ready:
            log.info("Modulino Buzzer rilevato: allarme sonoro attivo")
        else:
            log.info("Modulino Buzzer non rilevato: allarme sonoro disabilitato")
    except (ValueError, TimeoutError) as exc:
        log.warning("Impossibile determinare lo stato del Modulino Buzzer: %s", exc)


def check_loop():
    global monitor_status, previous_monitor_status, ok_count, ko_count
    global last_heartbeat

    if not buzzer_checked:
        check_buzzer_status()

    for server in servers:
        name = server["name"]
        host = server["host"]
        up = check_server(server, settings.check_timeout)
        st = state[name]

        if up:
            if st["is_down"]:
                log.info("%s (%s) e' tornato su", name, host)
                notify_up(name, host, st["down_since"], time.time())
            st["failures"] = 0
            st["is_down"] = False
            st["down_since"] = None
        else:
            if st["failures"] == 0:
                st["down_since"] = time.time()
            st["failures"] += 1
            log.warning(
                "%s (%s) non risponde (%d/%d)",
                name, host, st["failures"], settings.failure_threshold,
            )
            if st["failures"] >= settings.failure_threshold and not st["is_down"]:
                st["is_down"] = True
                notify_down(settings, name, host, st["down_since"])

    monitor_status = "alarm" if any(s["is_down"] for s in state.values()) else "ok"
    ko_count = sum(1 for s in state.values() if s["is_down"])
    ok_count = len(state) - ko_count

    if previous_monitor_status == "ok" and monitor_status == "alarm":
        Bridge.notify("play_alarm_tone")
    elif previous_monitor_status == "alarm" and monitor_status == "ok":
        Bridge.notify("play_recovery_tone")
    previous_monitor_status = monitor_status

    now = time.localtime()
    if now.tm_hour in settings.summary_hours:
        today = (now.tm_year, now.tm_yday)
        if last_summary_date.get(now.tm_hour) != today:
            notify_summary(servers, state)
            last_summary_date[now.tm_hour] = today
        if monitor_status == "alarm" and last_alarm_tone_date.get(now.tm_hour) != today:
            Bridge.notify("play_alarm_tone")
            last_alarm_tone_date[now.tm_hour] = today

    flush_emails(settings)

    if last_heartbeat is None or time.monotonic() - last_heartbeat >= HEARTBEAT_SECONDS:
        log.info("Stato: %d server OK, %d KO", ok_count, ko_count)
        last_heartbeat = time.monotonic()

    time.sleep(settings.check_interval)


App.run(user_loop=check_loop)
