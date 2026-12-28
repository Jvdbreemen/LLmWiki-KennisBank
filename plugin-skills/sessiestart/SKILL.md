---
name: sessiestart
description: Load KennisBank session-start context.
argument-hint: "[ARGUMENTS]"
---

Run the KennisBank `sessiestart` workflow for the active coding agent.
Use the active KENNISBANK_VAULT from the agent configuration; do not fall back to `~/KennisBank` when that environment variable exists.

Voer een sessie-check uit en geef een compact overzicht om de sessie mee te starten.

## Vault-root bepalen (VERPLICHT — lees dit eerst)

Bepaal de vault-root ÉÉN keer aan het begin van dit command en gebruik die overal:
`VAULT="${KENNISBANK_VAULT:-$HOME/KennisBank}"`

Gebruik `$VAULT` voor ELK pad hieronder. Gebruik NOOIT een letterlijk `~/KennisBank`- of `C:\...\KennisBank`-pad: dat negeert de `KENNISBANK_VAULT`-env-var en schrijft naar de verkeerde vault (de oorzaak van een eerdere skeleton-misser).


## Doel
Tegenhanger van `/sessielog`. Lees vault-context, memory, wiki-status en recente activiteit voordat je begint met werken. Read-only, snel, geen mutaties.

## Context-lagen (L0-L3)

Laad vault-context progressief op basis van wat de sessie nodig heeft. Standaard L1 (identity + actieve status):

```bash
python3 $VAULT/.claude/scripts/context-budget.py --level 1
```

Diepere niveaus op verzoek:
- `--level 2 --query "<onderwerp>"` voegt relevante wiki-artikelen toe (L2).
- `--level 3 --query "<onderwerp>"` voegt ook de volledige artikelteksten toe (L3).

Elk niveau laadt bewust meer context; kies het laagste dat de vraag beantwoordt.

## Stap 1: Lees vault-context
```bash
cat $VAULT/CLAUDE.md
```
Vat in één zin samen: vault-eigenaar en actieve projecten.

## Stap 2: Lees memory-index
```bash
MEMORY=$(ls ~/.claude/projects/*/memory/MEMORY.md 2>/dev/null | head -1)
[ -n "$MEMORY" ] && cat "$MEMORY"
```
Toon aantal memory-entries en hun titels. Geen memory gevonden: meld "geen memory gevonden, eerste sessie".

## Stap 3: Vault-orientatie (één helper)
Compacte orientatie uit de indexen: documentcounts per laag, recent gewijzigde
artikelen, veelgebruikte kennis en open backlog-taken in de huidige map. Puur
SQL, sub-seconde:
```bash
python3 $VAULT/.claude/scripts/kb-orientation.py
```
Neem de regels letterlijk over in de briefing. Lege uitvoer = indexen ontbreken
nog; meld dat kort.

## Stap 3b: Wiki-overzicht
Lees de index als die bestaat:
```bash
[ -f $VAULT/02-wiki/index.md ] && head -50 $VAULT/02-wiki/index.md
```
Tel artikelen per status:
```bash
grep -l "status: actief" $VAULT/02-wiki/*.md 2>/dev/null | wc -l
grep -l "status: concept" $VAULT/02-wiki/*.md 2>/dev/null | wc -l
grep -l "status: stabiel" $VAULT/02-wiki/*.md 2>/dev/null | wc -l
grep -l "status: archief" $VAULT/02-wiki/*.md 2>/dev/null | wc -l
```

## Stap 4: Recente sessies
Laatste 5 sessielogs, alleen filenames:
```bash
ls -1t $VAULT/01-raw/sessies/*.md 2>/dev/null | head -5
```

## Stap 5: Recente wiki-updates
Artikelen gewijzigd in de laatste 7 dagen:
```bash
find $VAULT/02-wiki/ -name "*.md" -mtime -7 -type f 2>/dev/null
```

## Stap 6: Inbox-status
```bash
ls -1 $VAULT/00-inbox/ 2>/dev/null | grep -v '^\.' | wc -l
```
Als > 0: suggereer `/intake`.

## Stap 7: Graphify-flag
```bash
[ -s "$VAULT/graphify-out/.needs-rebuild" ] && echo "stale" || echo "ok"
```
Als stale: meld "wiki-graph is stale, overweeg `/graphify` rebuild".

## Stap 8: Stale-status
Quick check, geen volledige `stale-check.py` run (te traag voor sessiestart):
```bash
find $VAULT/02-wiki/ -name "*.md" -mtime +60 -type f 2>/dev/null | wc -l
```
Als > 5: suggereer `/stale` om te reviewen.

## Stap 9: Research-overzicht (optioneel)
Recente research-bestanden in de laatste 7 dagen:
```bash
find ~/Claude/research/ -name "*.md" -mtime -7 2>/dev/null | head -3
```

## Stap 10: Briefing samenvatten
Lever een compact rapport in dit format:

```
Sessiestart-briefing
====================
Vault: <eigenaar>
Actieve projecten: <lijst>
Memory: N entries geladen
Wiki: A actief / C concept / S stabiel / X archief
Recente sessies (laatste 5): <bullets>
Wiki-updates (7d): N artikelen
Inbox: N items <(suggestie indien >0)>
Stale: N artikelen >60d <(suggestie indien >5)>
Graphify: <up-to-date | needs rebuild>
Research (7d): N bestanden
```

## Stap 11: Vraag aan gebruiker
Sluit af met: "Wat staat er op de agenda voor deze sessie?"

## Regels
- Alle commando's read-only. Geen schrijfacties, geen mutaties.
- Snel: streef naar < 2 seconden runtime. Alleen filesystem-checks, geen LLM-calls per file.
- Taal: volgt de prompt. Default Nederlands.
- Geen em dashes, geen emoji.
