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
