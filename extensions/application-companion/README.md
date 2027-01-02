# Radius Application Companion

Thin Chrome MV3 extension for applying directly in your own desktop browser without duplicating profiles or CV storage outside Radius.

## Install in Chrome

1. In Radius, open **Settings → AI & Models → Chrome companion → Download extension** (or build locally with `python scripts/build_extension.py`).
2. Extract `radius-application-companion.zip`.
3. Open `chrome://extensions`, turn on **Developer mode**, choose **Load unpacked**, and select the extracted `extension/` folder.
4. Click the Radius Companion icon, enter your Radius HTTPS address (e.g. `https://radius.example.com`), and click **Connect**. Sign in to Radius in Chrome first if your server uses authentication.

## Daily workflow

1. Open an employer's application page in your normal Chrome tab.
2. Open **Radius Companion**: Radius matches the active tab to your tracked job automatically, or lets you pick from your active Journey jobs.
   - If you clicked through from `arbeitsagentur.de` to the employer's real application page, click **Link this page to job** so Radius saves the direct employer URL for future preparation and inspection.
3. Click **Fill form & attach PDFs** to fill standard contact/preference fields, reuse any pre-drafted custom field answers, and attach your tailored CV and cover letter PDFs.
4. Click **Answer extra questions** to draft grounded answers for any remaining free-text or screening fields (such as *"Erzähl uns bitte etwas von dir"*) in the page's *Du/Sie* tone, without inventing missing facts.
5. Review every field, check required privacy/consent boxes yourself, press the employer's Submit button yourself, and click **Mark as applied** to update Journey.
