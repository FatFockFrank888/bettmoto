# Fas 6 – deploy av Apps Script-webhooken (engångsmoment)

Allt förarbete är redan gjort:
- De två arken finns i din Drive: **BettMoto – Tennis** och **BettMoto – NBA**, med flikarna
  `Bets` (loggen) och `Stats` (räknas automatiskt ur `Bets` med formler).
- `Code.gs` i den här mappen har redan rätt spreadsheet-ID:n och en genererad hemlighet ifyllda.
- Hemligheten är redan satt i din `.env` som `WEBHOOK_SHARED_SECRET` - rör inte den raden.

Det enda som återstår, och som bara du kan göra (Googles behörighetsgodkännande för en Apps
Script-webbapp är ditt eget konto-samtycke):

1. Öppna **BettMoto – Tennis** i Google Sheets.
2. Extensions (Tillägg) → Apps Script.
3. Markera allt i `Code.gs`-editorn som öppnas och ersätt det med **hela** innehållet i filen
   `Code.gs` i den här mappen (kopiera/klistra rakt av - rör inget).
4. Spara (Ctrl+S / Cmd+S).
5. Deploy → New deployment.
   - Select type (kugghjulet) → **Web app**.
   - Execute as: **Me**.
   - Who has access: **Anyone**.
   - Klicka **Deploy**.
6. Google ber dig godkänna behörigheter (att scriptet får skriva i dina Sheets) - godkänn med
   ditt eget konto. Detta steg kan inte göras åt dig.
7. Kopiera **Web app URL** som visas efter deploy.
8. Klistra in den som värdet för `GOOGLE_SHEETS_WEBHOOK_URL` i `.env` (hela raden, t.ex.
   `GOOGLE_SHEETS_WEBHOOK_URL=https://script.google.com/macros/s/XXXXX/exec`).
9. Säg till i chatten när URL:en är på plats - då kör jag ett live end-to-end-test (ett riktigt
   NEW_BET + en GRADE-uppdatering mot båda arken) innan Fas 6 räknas som klar.

**Om du behöver ändra scriptet senare:** samma Extensions → Apps Script, redigera, Deploy →
**Manage deployments** → redigera (pennan) → **Version: New version** → Deploy. En ren omdeploy
utan att välja "New version" uppdaterar INTE den redan publicerade webbapp-URL:en.

---

## FAS: "Ta spelet" (2026-11-30) - ytterligare engångssteg

`Code.gs` är redan uppdaterad (steg 3 ovan) med stöd för att en knapptryckning - på sajten ELLER i
Telegram - ska bekräfta ett föreslaget spel OMEDELBART (inte vänta på nästa 30-minanderskörning).
Två saker till krävs, båda engångsmoment bara du kan göra:

### A. Lägg en GitHub Personal Access Token i Apps Scripts Script Properties

Scriptet behöver kunna trigga en GitHub Actions-körning åt dig. Token:en lagras i Apps Scripts
EGNA, dolda inställningar (Script Properties) - ALDRIG i `Code.gs`-koden, där vem som helst med
redigeringsåtkomst annars skulle kunna läsa den.

1. Gå till [github.com/settings/tokens](https://github.com/settings/tokens) → **Generate new
   token (classic)**.
2. Ge den ett namn (t.ex. "bettmoto-apps-script"), ingen utgångsdatum behövs men välj gärna ett.
3. Kryssa ENDAST i scopet **repo** (behövs för att trigga en körning i ett publikt repo via
   repository_dispatch - ett smalare "fine-grained" token med enbart "Contents: write" +
   "Actions: write" på just `FatFockFrank888/bettmoto` fungerar också om du föredrar det).
4. Generate token - kopiera den direkt (visas bara en gång).
5. I Apps Script-editorn (samma som förut): kugghjulet **Project Settings** (vänstermenyn) →
   scrolla ner till **Script Properties** → **Add script property**.
6. Property: `GITHUB_PAT`, Value: klistra in token:en. Spara.
7. Lägg till EN till rad samma väg: Property `TELEGRAM_BOT_TOKEN`, Value: din bot-token (samma
   värde som `TELEGRAM_BOT_TOKEN` i `.env`) - används bara för att svara Telegram när knappen
   trycks (`answerCallbackQuery`), aldrig för att skicka meddelanden (det gör Python).

### B. Telegram-knapptryck läses av genom POLLING, inte en webhook

**Uppdaterat 2026-11-30, efter live-test**: Telegrams egen webhook-leverans fungerar INTE
pålitligt mot Apps Script (`doPost(e)` svarar alltid med en 302-omdirigering, som Telegrams
webhook-leverans inte följer - bekräftat mot både en gammal och en helt färsk, korrekt deployad
URL). Ingen `setWebhook` behövs eller ska köras - GitHub Actions (`poll-telegram.yml`) frågar
istället Telegram var 5:e minut om något knapptryck kommit (`getUpdates`), helt utan Apps Script
inblandat i den vägen. Sajtens "Ta spelet"-knapp är opåverkad och förblir nästan direkt.

### C. Nya GitHub Secrets

Utöver de sex som redan finns (se huvud-README/CLAUDE.md), lägg till:
`TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, `TAKE_SECRET` (samma tre värden som i din `.env`).

---

## ETAPP 3 (2026-11-30) - nya kolumner + hemligheterna ut ur koden

**Varför:** `Code.gs` hade tidigare `SHARED_SECRET`/`TAKE_SECRET` hårdkodade, och filen ligger i
det PUBLIKA repot. Webhook-URL:en byggs in i den publika sajten (för "Ta spelet"-knappen). Med
båda kunde vem som helst skriva falska rader i arken eller ändra graderingar. Nu läses båda
hemligheterna ur Script Properties (som `GITHUB_PAT`), och de gamla värdena (som finns kvar i
git-historiken för alltid) byts ut.

Kolumnerna **P Linje, Q Bolag, R Spelbar till** är redan tillagda i `Bets` i båda arken.

Gör i den här ordningen (annars avvisas spel under tiden):

1. **Nya hemligheter i `.env`** (kör i PowerShell från projektmappen - skriver aldrig ut värdena):
   `python scripts/rotate_secrets.py`
2. Apps Script (BettMoto – Tennis → Extensions → Apps Script): ersätt hela `Code.gs` med den nya
   filen och spara.
3. Project Settings → Script Properties → lägg till två rader:
   `SHARED_SECRET` = värdet av `WEBHOOK_SHARED_SECRET` i `.env`, och
   `TAKE_SECRET` = värdet av `TAKE_SECRET` i `.env`.
4. Deploy → **Manage deployments** → pennan → **Version: New version** → Deploy (samma URL behålls).
5. Uppdatera GitHub Secrets direkt efteråt: `python scripts/rotate_secrets.py --push-github`
   (läser `.env` och kör `gh secret set` för de två hemligheterna).

---

## Pålitlig utlösare (2026-11-30) - två tidsstyrda utlösare i Apps Script

GitHubs eget schema startade nästan inga körningar för det här repot. Apps Script startar dem i
stället (gratis, garanterat), med samma `GITHUB_PAT` som "Ta spelet" redan använder.

1. Ersätt hela `Code.gs` i Apps Script med den nya filen och spara (ingen ny deploy behövs för
   utlösare - de körs direkt i projektet).
2. Klicka på klockan **Triggers** (Utlösare) i vänstermenyn -> **Add Trigger**:
   - Funktion: `tick30`, Deployment: **Head**, Event source: **Time-driven**,
     Type: **Minutes timer**, Interval: **Every 30 minutes** -> Save.
3. **Add Trigger** igen: funktion `tick5`, Time-driven, Minutes timer, **Every 5 minutes** -> Save.
4. Första gången ber Google om behörighet att anropa externa tjänster (UrlFetch) - godkänn med ditt
   eget konto.
4b. **Add Trigger** en tredje gång: funktion `tickDaily`, Time-driven, **Day timer**,
   **7am to 8am** -> Save (startar den dagliga uppdateringen + morgonsammanfattningen).
5. Kontroll: inom 5 minuter ska "Kolla Telegram-knapptryck" synas under Actions i repot med
   händelsen `repository_dispatch`.

### D. Slå på GitHub Pages för repot

Settings → Pages (i `FatFockFrank888/bettmoto` på GitHub) → **Source**: välj **GitHub Actions**
(inte en gren). Sajten publiceras sedan automatiskt av `live-and-grade.yml`/`bet-taken.yml`.
