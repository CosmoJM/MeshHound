# Testing MeshHound

```bash
pip install -e ".[dev]"
pytest -q                        # everything, a few seconds
coverage run -m pytest -q && coverage report
```

Tests never need a real radio, Bluetooth or the internet: everything talks to `127.0.0.1`.

## The fake radio
`tests/fakeradio.py` is a fake MeshCore companion radio: an asyncio TCP server that speaks the companion protocol
(the frames `meshcore_py` sends and reads), so `RadioManager` connects to it exactly as it would to a Wi-Fi companion
with `{"type": "tcp", "host": "127.0.0.1", "port": <port>}`.

What it covers: app start and self info, device query, battery, device time, contacts, reset path, channel get/set
(8 slots by default, `max_channels=` to change), channel messages, direct messages with MSG_SENT and an ACK (or no ACK),
inbound channel messages and DMs (MESSAGES_WAITING, then SYNC_NEXT_MESSAGE), advert pushes. Unknown commands get
`ERR_CODE_UNSUPPORTED_CMD`, so a client never waits for a reply that won't come.

```python
from tests.fakeradio import ADV_REPEATER, FakeCompanion

fake = FakeCompanion(name="Test Base")
fake.add_contact("Phone A")
fake.add_contact("Solar Repeater", type=ADV_REPEATER)
fake.set_channel(1, "Alerts")
port = await fake.start()

await fake.inject_channel_msg(1, "hello", sender="Phone A")   # arrives over the air
await fake.inject_dm(fake_key, "!status")
fake.set_ack(False)                                           # DMs go unacknowledged
await fake.drop()                                             # link lost (radio reboot, Wi-Fi drop)
await fake.power_off(); await fake.power_on()                 # connections refused while off
fake.sent_to_channel(1), fake.sent_dms(key)                   # what the app transmitted
fake.refuse_commands.add(32)                                  # answer a command code with ERROR
await fake.stop()
```

Run it on its own to click through the UI without a radio: `python tests/fakeradio.py --port 5000`, then choose
**Radio → Wi-Fi companion (TCP)** with host `127.0.0.1` and port `5000`.

It is a test double, not an emulator: no airtime, routing or encryption. Anything that depends on real radio behaviour
goes on the hardware checklist in the work plan.

## Route security matrix
`tests/test_route_security.py` lists every route with its access class: `public`, `token` (a secret in the URL or a
header), `user`, `chat` or `admin`. Adding a route without a row there fails the build, so each new route gets a
deliberate decision. For each class the test checks the promised behaviour: anonymous visitors are sent to the login
page, lower roles get 403, every POST needs the CSRF token, a GET changes nothing in the database, and the push and
webhook endpoints accept only their own token.

## Property tests
`tests/test_properties.py` uses [Hypothesis](https://hypothesis.readthedocs.io/) to throw generated input at the parts
that must never break: mesh messages (always within the byte limit and valid UTF-8, whatever the names), the monitor
state machine (checked step by step against a small reference model), monitor config cleaning and the Uptime Kuma
import (junk input gives a clear error, never a crash). Runs are derandomized: the same inputs every time, so a
failure seen once is seen every time. To explore more widely while working on that code:

```bash
MESHHOUND_EXPLORE=1 pytest tests/test_properties.py   # fresh random inputs, ten times as many
```
