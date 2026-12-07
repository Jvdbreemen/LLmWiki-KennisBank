#!/usr/bin/env python3
"""Select and soft-hide Hermes sessions using the installed Hermes API.

Categorieën (kies er een of meer):
  --a2a-klein          door een ander proces gespawnde sessies (a2a, acp) met weinig berichten
  --ouder-dan-vandaag  alles zonder activiteit van vandaag
  --ouder-dan-uren N   alles zonder activiteit in de laatste N uren (b.v. 12)
  --ids <id> [...]     precieze sessies

Zonder --yes is het een proefrun. Sessies met een lopende beurt worden altijd
overgeslagen, net als gepinde sessies en de verborgen "Bot Chat" (de canonieke
bot-rij van de desktop; archiveren breekt Bot Mode). Niets wordt verwijderd:
berichten blijven staan, de sessie is alleen niet meer zichtbaar in de lijst.
Terugzetten kan met dezelfde functie en False.
"""
import argparse
import datetime as dt
import json
import math
import os
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

HERMES_HOME = os.path.expanduser(os.environ.get("HERMES_HOME") or "~/.hermes")
HERMES_AGENT = Path(HERMES_HOME) / "hermes-agent"
DB = os.path.join(HERMES_HOME, "state.db")
KLEIN = 30
BOT_CHAT = "Bot Chat"


def _session_db_class():
    # The preview only needs SQLite. Load Hermes and its dependencies on writes.
    sys.path.insert(0, str(HERMES_AGENT))
    try:
        if sys.version_info < (3, 10):
            raise ImportError("Hermes requires Python 3.10 or later")
        from hermes_state import SessionDB
    except ImportError as exc:
        # Windows and Unix Hermes installs use different venv layouts.
        for interpreter in ("venv/Scripts/python.exe", "venv/bin/python3"):
            python = HERMES_AGENT / interpreter
            if python.is_file() and not os.environ.get("OPRUIMEN_HERSTART"):
                os.environ["OPRUIMEN_HERSTART"] = "1"
                os.execv(str(python), [str(python), os.path.abspath(__file__), *sys.argv[1:]])
        raise SystemExit(f"Cannot load the Hermes session API: {exc}") from exc
    if not callable(getattr(SessionDB, "set_session_archived", None)):
        raise SystemExit("This Hermes version exposes no exact-ID archive API. "
                         "Archive the reviewed IDs in the Hermes app.")
    return SessionDB


def _positive_hours(value):
    hours = float(value)
    if not math.isfinite(hours) or hours <= 0:
        raise argparse.ArgumentTypeError("hours must be a positive finite number")
    return hours


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--a2a-klein", action="store_true")
    ap.add_argument("--ouder-dan-vandaag", action="store_true")
    ap.add_argument("--ouder-dan-uren", type=_positive_hours, metavar="N")
    ap.add_argument("--ids", nargs="*", default=[])
    ap.add_argument("--yes", action="store_true", help="doorvoeren; zonder dit alleen tonen")
    args = ap.parse_args()
    if not (args.a2a_klein or args.ouder_dan_vandaag or args.ouder_dan_uren or args.ids):
        sys.exit("kies een categorie: --a2a-klein, --ouder-dan-vandaag, --ouder-dan-uren N of --ids")

    nu = dt.datetime.now()
    vandaag = nu.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    grens = nu.timestamp() - args.ouder_dan_uren * 3600 if args.ouder_dan_uren else None
    with closing(sqlite3.connect(Path(DB).resolve().as_uri() + "?mode=ro", uri=True)) as c:
        c.row_factory = sqlite3.Row
        lopend = {r["conversation_id"] for r in c.execute(
            "select conversation_id from session_turn_leases where expires_at > ?", (nu.timestamp(),))}
        rijen = c.execute(
            "select id, source, title, message_count, started_at, last_activity_at, "
            "pinned, hidden from sessions where archived = 0").fetchall()
    ids = set(args.ids)

    kandidaten, overgeslagen = [], []
    for r in rijen:
        ref = float(r["last_activity_at"] or r["started_at"] or 0)
        raak = (r["id"] in ids
                or (args.a2a_klein and r["source"] in ("a2a", "acp") and (r["message_count"] or 0) <= KLEIN)
                or (args.ouder_dan_vandaag and ref < vandaag)
                or (grens is not None and ref < grens))
        if not raak:
            continue
        if r["id"] in lopend:
            overgeslagen.append((r["id"], "lopende beurt"))
            continue
        if (r["title"] or "") == BOT_CHAT or r["hidden"]:
            overgeslagen.append((r["id"], "bot-rij of verborgen, laten staan"))
            continue
        if r["pinned"]:
            overgeslagen.append((r["id"], "pinned"))
            continue
        kandidaten.append((r["id"], r["source"], r["message_count"],
                           dt.datetime.fromtimestamp(ref).strftime("%Y-%m-%d %H:%M"),
                           (r["title"] or "")[:52]))

    kandidaten.sort(key=lambda k: k[3])
    print(f"{len(kandidaten)} sessie(s) om te archiveren:")
    for k in kandidaten:
        print(f"  {k[0]:26} {k[1]:8} {k[2]:>4} ber.  laatst {k[3]}  {k[4]}")
    for sid, reden in overgeslagen:
        print(f"  overgeslagen: {sid} ({reden})")
    print(f"  berichten die blijven staan: {sum(k[2] for k in kandidaten)}")

    if not args.yes:
        print("\nProefrun, niets gewijzigd. Voeg --yes toe om te archiveren.")
        return

    if not kandidaten:
        return 0
    SessionDB = _session_db_class()
    db = SessionDB(Path(DB))
    gedaan = []
    try:
        for k in kandidaten:
            if db.set_session_archived(k[0], True):
                gedaan.append(k[0])
            else:
                print(f"  ! niet gearchiveerd: {k[0]}")
    finally:
        db.close()
    print(f"\nGearchiveerd: {len(gedaan)} van {len(kandidaten)}.")
    spoor = os.path.join(HERMES_HOME, "cache/scratch/opruimen-het-laatst.json")
    os.makedirs(os.path.dirname(spoor), exist_ok=True)
    with open(spoor, "w", encoding="utf-8") as f:
        json.dump(gedaan, f, indent=1)
    print(f"Id's voor terugzetten: {spoor}")
    return int(len(gedaan) != len(kandidaten))


if __name__ == "__main__":
    sys.exit(main())
