import json
import subprocess  # nosec B404
import sys

import pytest

from meshhound.db import DB
from meshhound.kuma import import_backup
from meshhound.kuma_notify import Unmapped, to_apprise
from tests.test_web import client, csrf, setup_admin  # noqa: F401


def note(cfg: dict, name="N", active=1, **kw) -> dict:
    return {"id": 1, "name": name, "active": active, "config": json.dumps(cfg), **kw}


CASES = {
    "ntfy-default-server": ({"type": "ntfy", "ntfytopic": "home lab/alerts"}, "ntfys://ntfy.sh/home%20lab%2Falerts"),
    "ntfy-own-server-login": (
        {
            "type": "ntfy",
            "ntfyserverurl": "http://192.168.1.5:8080/",
            "ntfytopic": "lab",
            "ntfyPriority": 5,
            "ntfyAuthenticationMethod": "usernamePassword",
            "ntfyusername": "me@example.com",
            "ntfypassword": "p@ss:w/rd#1&x",
            "ntfyaccesstoken": "tk_unused",
        },
        "ntfy://me%40example.com:p%40ss%3Aw%2Frd%231%26x@192.168.1.5:8080/lab?priority=5",
    ),
    "ntfy-token": (
        {"type": "ntfy", "ntfyserverurl": "https://ntfy.example.com", "ntfytopic": "t", "ntfyaccesstoken": "tk_a+b"},
        "ntfys://ntfy.example.com/t?token=tk_a%2Bb",
    ),
    "telegram": (
        {"type": "telegram", "telegramBotToken": "123456:ABC-def_ghi", "telegramChatID": "-100123"},
        "tgram://123456%3AABC-def_ghi/-100123",
    ),
    "discord": (
        {"type": "discord", "discordWebhookUrl": "https://discordapp.com/api/webhooks/1234/ab-CD_ef"},
        "discord://1234/ab-CD_ef",
    ),
    "pushover": (
        {"type": "pushover", "pushoveruserkey": "uKey", "pushoverapptoken": "aTok/en"},
        "pover://uKey@aTok%2Fen",
    ),
    "gotify-https-path": (
        {"type": "gotify", "gotifyserverurl": "https://example.com/gotify/", "gotifyapplicationToken": "A.b"},
        "gotifys://example.com/gotify/A.b",
    ),
    "gotify-http": (
        {"type": "gotify", "gotifyserverurl": "http://nas.local:8081", "gotifyapplicationToken": "Tok"},
        "gotify://nas.local:8081/Tok",
    ),
    "slack": (
        {"type": "slack", "slackwebhookURL": "https://hooks.slack.com/services/T000/B000/XXXX"},
        "slack://T000/B000/XXXX",
    ),
    "smtp-secure": (
        {
            "type": "smtp",
            "smtpHost": "smtp.example.com",
            "smtpPort": 465,
            "smtpSecure": True,
            "smtpUsername": "alerts@example.com",
            "smtpPassword": "p&ss=w:rd?",
            "smtpFrom": "Lab <alerts@example.com>",
            "smtpTo": "me@example.com, you@example.com",
        },
        "mailtos://alerts%40example.com:p%26ss%3Dw%3Ard%3F@smtp.example.com:465?to=me%40example.com%2C%20you%40example.com"
        "&from=Lab%20%3Calerts%40example.com%3E&mode=ssl",
    ),
    "smtp-starttls-login": (
        {
            "type": "smtp",
            "smtpHost": "smtp.example.com",
            "smtpPort": "587",
            "smtpUsername": "u",
            "smtpTo": "a@example.com",
            "smtpFrom": "f@example.com",
        },
        "mailtos://u@smtp.example.com:587?to=a%40example.com&from=f%40example.com&mode=starttls",
    ),
    "smtp-relay": (
        {
            "type": "smtp",
            "smtpHost": "192.168.1.25",
            "smtpPort": 25,
            "smtpTo": "a@example.com",
            "smtpFrom": "f@example.com",
            "smtpCC": "b@example.com",
        },
        "mailto://192.168.1.25:25?to=a%40example.com&from=f%40example.com&cc=b%40example.com",
    ),
    "webhook-json": (
        {"type": "webhook", "webhookURL": "https://example.com/hook/a b?key=s3c&x=1", "webhookContentType": "json"},
        "jsons://example.com/hook/a%20b?-key=s3c&-x=1",
    ),
    "webhook-form-login-headers": (
        {
            "type": "webhook",
            "webhookURL": "http://bob:pa%40ss@192.168.1.9:8000/in",
            "webhookContentType": "form-data",
            "webhookAdditionalHeaders": '{"X-Token": "a b"}',
        },
        "form://bob:pa%40ss@192.168.1.9:8000/in?+X-Token=a%20b",
    ),
}


@pytest.mark.parametrize("cfg,url", list(CASES.values()), ids=list(CASES))
def test_provider_urls(cfg, url):
    assert to_apprise(note(cfg)) == ("N", url)


def test_apprise_accepts_every_url():
    """Apprise itself loads each URL (nothing is sent); in a child process, as the app keeps Apprise out of itself."""
    code = "import apprise, json, sys; print(json.dumps([apprise.Apprise().add(u) for u in json.load(sys.stdin)]))"
    urls = [u for _, u in CASES.values()]
    out = subprocess.run(
        [sys.executable, "-c", code], input=json.dumps(urls), capture_output=True, text=True, check=True
    )  # nosec B603
    assert dict(zip(CASES, json.loads(out.stdout.splitlines()[-1]), strict=True)) == dict.fromkeys(CASES, True)


@pytest.mark.parametrize(
    "cfg,reason",
    [
        ({"type": "telegram", "telegramBotToken": "1:x"}, "Telegram: the chat ID is missing"),
        ({"type": "ntfy", "ntfyserverurl": "https://ntfy.sh"}, "ntfy: the topic is missing"),
        (
            {"type": "ntfy", "ntfytopic": "t", "ntfyserverurl": "ftp://x"},
            "ntfy: the server URL isn't an http or https URL",
        ),
        (
            {"type": "discord", "discordWebhookUrl": "https://example.com/api/webhooks/1/s3cret"},
            "Discord: the webhook URL",
        ),
        ({"type": "slack", "slackwebhookURL": "https://hooks.slack.com/services/A/s3cret"}, "Slack: the webhook URL"),
        ({"type": "smtp", "smtpHost": "smtp.example.com", "smtpPassword": "s3cret"}, "Email (SMTP): the To address"),
        ({"type": "smtp", "smtpHost": "smtp.example.com", "smtpTo": "a@example.com"}, "Email (SMTP): the From address"),
        ({"type": "webhook", "webhookURL": "https://example.com", "webhookContentType": "custom"}, "Webhook: a custom"),
        ({"type": "matrix", "password": "s3cret"}, "provider 'matrix' isn't supported"),
    ],
)
def test_unmapped_reasons_name_no_secret(cfg, reason):
    with pytest.raises(Unmapped) as e:
        to_apprise(note(cfg))
    assert str(e.value).startswith(reason) and "s3cret" not in str(e.value)


def test_unreadable_settings():
    for bad in ("{oops", "[1]", None, 5):
        with pytest.raises(Unmapped, match="settings can't be read"):
            to_apprise({"name": "X", "config": bad})


BACKUP = {
    "monitorList": [{"name": "Printer", "type": "ping", "hostname": "192.168.1.20", "notificationIDList": {"1": True}}],
    "notificationList": [
        note({"type": "telegram", "telegramBotToken": "1:s3cretbot", "telegramChatID": "42"}, name="Phone"),
        note({"type": "pushover", "pushoveruserkey": "u", "pushoverapptoken": "s3cretapp"}, name="Old", active=0),
        note({"type": "telegram", "telegramBotToken": "1:s3cretbot", "telegramChatID": "42"}, name="Phone again"),
        note({"type": "telegram", "telegramBotToken": "1:s3cretbot"}, name="Broken"),
        note({"type": "signal", "signalNumber": "s3cret"}, name="Signal"),
        "junk",
    ],
}


async def test_import_creates_sealed_targets(tmp_path):
    db = DB(str(tmp_path / "k.db"))
    await db.open()
    try:
        await db.execute(
            "INSERT INTO targets(name, kind, config, created) VALUES(?,?,?,?)",
            ("Mine", "apprise", json.dumps({"url": db.vault.seal("pover://u@s3cretapp")}), 0),
        )
        res = await import_backup(db, json.dumps(BACKUP))
        assert res["added"] == ["Printer"] and res["targets_added"] == ["Phone"]
        assert res["targets_skipped"] == [
            "Old: an alert target with the same URL already exists",
            "Phone again: an alert target with the same URL already exists",
            "Broken: Telegram: the chat ID is missing",
            "Signal: provider 'signal' isn't supported",
        ]
        assert "s3cret" not in json.dumps(res)
        rows = await db.all("SELECT * FROM targets WHERE name='Phone'")
        cfg = json.loads(rows[0]["config"])
        assert cfg["url"].startswith("enc:v1:") and db.vault.open(cfg["url"]) == "tgram://1%3As3cretbot/42"
        assert (rows[0]["enabled"], rows[0]["min_criticality"], rows[0]["mode"]) == (1, "normal", "always")
        # the same backup again adds nothing new
        again = await import_backup(db, json.dumps(BACKUP))
        assert again["targets_added"] == [] and len(await db.all("SELECT id FROM targets")) == 2
    finally:
        await db.close()


async def test_inactive_notification_is_added_turned_off(tmp_path):
    db = DB(str(tmp_path / "k.db"))
    await db.open()
    try:
        backup = {"monitorList": [], "notificationList": [BACKUP["notificationList"][1]]}
        res = await import_backup(db, json.dumps(backup))
        assert res["targets_added"] == ["Old"] and "Old: this notification was off" in res["notes"][0]
        assert (await db.one("SELECT enabled FROM targets"))["enabled"] == 0
    finally:
        await db.close()


def test_import_page_lists_targets_without_secrets(client):  # noqa: F811
    setup_admin(client)
    t = csrf(client.get("/settings").text)
    r = client.post("/settings/import-kuma", data={"csrf": t}, files={"file": ("k.json", json.dumps(BACKUP))})
    assert "Alert targets added (2)" in r.text and "Notifications not imported (3)" in r.text
    assert "Broken: Telegram: the chat ID is missing" in r.text and "s3cret" not in r.text
    alerts = client.get("/alerts").text
    assert "Phone" in alerts and "Old" in alerts and "s3cret" not in alerts


@pytest.mark.parametrize("junk", [[1], {"a": 1}, 5, True, "", "http://[::1", "x" * 3000])
def test_junk_fields_are_unmapped_or_mapped_never_crash(junk):
    for cfg, _ in CASES.values():
        try:
            to_apprise(note({k: (v if k == "type" else junk) for k, v in cfg.items()}))
        except Unmapped:
            pass
