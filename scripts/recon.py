"""Phone notifications for Reconnaissance, the concept-a-day app (its own repository).

Called for every account by the loop in notify.py. The app keeps, under users/<uid>:
  recon_meta/settings  daily, at, evening, eveningAt, tz, testAt
  recon_meta/state     title and hook of the next concept, last (day of the last reading), lang
  recon                one document per concept, "due" being its next recall day
  recon_devices        the phones that turned notifications on
server/recon remembers what went out, so nothing is sent twice.

Local check, no Firebase and no network:  python scripts/recon.py
"""

import json
import re
import sys
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

WINDOW_MIN = 3 * 60  # a late run may still send this long after the chosen time


TEXT = {
    "en": {"test": "The server can reach this phone.", "recall": "Time to recall", "unlit": "Today's match is still unlit", "about": "{}, about 3 minutes.",
           "count": lambda n: f"{n} question{'' if n == 1 else 's'} to recall."},
    "fr": {"test": "Le serveur arrive bien à joindre ce téléphone.", "recall": "C\u2019est l\u2019heure de réviser", "unlit": "L\u2019allumette du jour attend toujours", "about": "{}, environ 3 minutes.",
           "count": lambda n: f"{n} question{'' if n == 1 else 's'} à revoir."},
}


def due_now(local, hhmm, default):
    m = re.match(r"^([01]\d|2[0-3]):([0-5]\d)$", str(hhmm or "")) or re.match(r"^(\d\d):(\d\d)$", default)
    start = int(m.group(1)) * 60 + int(m.group(2))
    return start <= local.hour * 60 + local.minute < start + WINDOW_MIN


def plan(now_utc, settings, state, log, count_due):
    """[(log field, value to store, title, body, url)] due at this moment."""
    try:
        tz = ZoneInfo(settings.get("tz") or "Europe/Paris")
    except Exception:
        tz = ZoneInfo("Europe/Paris")
    local = now_utc.astimezone(tz)
    today = local.date().isoformat()
    title, read = state.get("title") or "", state.get("last") == today
    text = TEXT.get(state.get("lang"), TEXT["en"])
    out = []
    if settings.get("testAt") and settings["testAt"] != log.get("test"):
        out.append(("test", settings["testAt"], "Reconnaissance", text["test"], "./#settings"))
    if settings.get("daily", True) and log.get("daily") != today and due_now(local, settings.get("at"), "09:00"):
        n = count_due(today)
        recall = text["count"](n) if n else ""
        if title and not read:
            out.append(("daily", today, title, " ".join(x for x in (state.get("hook"), recall) if x), "./#today"))
        elif n:
            out.append(("daily", today, text["recall"], recall, "./#recall"))
    if settings.get("evening") and title and not read and log.get("evening") != today and due_now(local, settings.get("eveningAt"), "20:30"):
        out.append(("evening", today, text["unlit"], text["about"].format(title), "./#today"))
    return out


def run_user(ref, now, key, subject, dry_run, label="account"):
    from pywebpush import WebPushException, webpush

    snap = ref.collection("recon_meta").document("settings").get()
    if not snap.exists:  # this account does not use the app
        return
    settings = snap.to_dict() or {}
    log_ref = ref.collection("server").document("recon")
    log = log_ref.get().to_dict() or {}
    state = ref.collection("recon_meta").document("state").get().to_dict() or {}
    count = lambda today: sum(1 for s in ref.collection("recon").stream() if (s.to_dict() or {}).get("due", "9") <= today)
    messages = plan(now, settings, state, log, count)
    if not messages:
        return
    devices = [(s.id, s.to_dict() or {}) for s in ref.collection("recon_devices").stream()]
    done = {}
    for field, value, title, body, url in messages:
        payload = json.dumps({"title": title, "body": body, "url": url, "tag": "test" if field == "test" else "daily"})
        for did, d in list(devices):
            if dry_run:
                print(f"  [{label}] recon would send: {title} | {body}")
                continue
            try:
                webpush(subscription_info={"endpoint": d["endpoint"], "keys": d["keys"]}, data=payload, vapid_private_key=key,
                        vapid_claims={"sub": subject}, ttl=6 * 3600, timeout=20, headers={"Urgency": "high"})
                done[field] = value
            except WebPushException as e:
                status = getattr(getattr(e, "response", None), "status_code", None)
                if status in (404, 410):
                    ref.collection("recon_devices").document(did).delete()
                    devices.remove((did, d))
                else:  # the log is public: the status only
                    print(f"  [{label}] recon {field}: push refused (HTTP {status})", file=sys.stderr)
            except Exception as e:
                print(f"  [{label}] recon {field}: push failed ({type(e).__name__})", file=sys.stderr)
    if done:
        log_ref.set({**log, **done})
        print(f"  [{label}] recon sent: {', '.join(done)}")


def self_test():
    at = lambda s: datetime.fromisoformat(s).replace(tzinfo=ZoneInfo("Europe/Paris")).astimezone(timezone.utc)
    st = {"title": "Anchoring", "hook": "A number moves you.", "last": "2026-12-28"}
    s = {"tz": "Europe/Paris", "at": "09:00"}
    go = lambda t, s=s, st=st, log={}, n=0: [(m[0], m[2], m[3]) for m in plan(at(t), s, st, log, lambda d: n)]
    assert go("2026-12-29T08:55") == []
    assert go("2026-12-29T09:02", n=1) == [("daily", "Anchoring", "A number moves you. 1 question to recall.")]
    assert go("2026-12-29T09:02") == [("daily", "Anchoring", "A number moves you.")]
    assert go("2026-12-29T09:07", log={"daily": "2026-12-29"}) == []
    assert go("2026-12-29T12:30") == []
    assert go("2026-12-28T09:02") == [] and go("2026-12-28T09:02", n=2) == [("daily", "Time to recall", "2 questions to recall.")]
    assert go("2026-12-29T09:02", {**s, "daily": False}) == []
    ev = {**s, "evening": True, "eveningAt": "20:30"}
    assert [m[0] for m in go("2026-12-29T20:31", ev)] == ["evening"] and go("2026-12-28T20:31", ev) == []
    assert go("2026-12-29T09:02", st={}) == []
    assert [m[0] for m in go("2026-12-29T15:00", {**s, "testAt": 5})] == ["test"] and go("2026-12-29T15:00", {**s, "testAt": 5}, log={"test": 5}) == []
    assert go("2026-07-01T09:02", {"tz": "nope", "at": "xx"})[0][0] == "daily"
    fr = {**st, "title": "L'effet d'ancrage", "hook": "Un nombre vous déplace.", "lang": "fr"}
    assert go("2026-12-29T09:02", st=fr, n=2) == [("daily", "L'effet d'ancrage", "Un nombre vous déplace. 2 questions à revoir.")]
    assert go("2026-12-28T09:02", st=fr, n=1) == [("daily", "C\u2019est l\u2019heure de réviser", "1 question à revoir.")]
    assert go("2026-12-29T20:31", ev, st=fr)[0][2] == "L'effet d'ancrage, environ 3 minutes."
    assert go("2026-12-29T09:02", st={**st, "lang": "xx"}) == go("2026-12-29T09:02")
    print("recon self-test passed")


if __name__ == "__main__":
    self_test()
