# BiDoc

BiDoc turns a printed invoice or receipt into a reviewed CSV record. It runs OCR on your computer and shows extracted amounts beside the source so you can check what was printed. Designed for Zimbabwean documents, BiDoc asks the reviewer to resolve ambiguous dollar amounts before export.

![Extracted financial fields and line items for the fictional North Star Traders invoice](docs/demo/invoice-review.png)

## Try one invoice

1. Start the app using the commands below. Create an account and upload the [fictional North Star Traders invoice](tests/fixtures/financial-invoice.pdf).
2. Open **Financial details** and choose **Show Total on source**. The printed invoice is A-052, in USD. Two units of paper clips at 3.50 and one line of notebooks at 5.00 give a subtotal of 12.00. Tax is 1.80 and the total is 13.80.
3. Open **Fields** to compare the entries against the original and save any corrections. Choose **Mark reviewed**, then **Preview CSV export**. Confirm the selection and download the ZIP.
4. Open `records.csv` for the reviewed total and `line_items.csv` for the two rows. Import columns as text in a spreadsheet to preserve identifiers and exact decimals. The manifest identifies the revision behind the export.

To see how review history works, edit a reviewed field and save again. BiDoc requires approval of the new revision before it can enter another reviewed export.

## Run locally

Use Ubuntu 24.04 x86-64 and system Python 3.12. From the project root, run

```bash
sudo apt-get update
sudo apt-get install python3.12-venv libtesseract5 libxcb1 libgl1 libglib2.0-0t64 ca-certificates
/usr/bin/python3.12 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python manage.py setup_ocr
.venv/bin/python manage.py setup_local
.venv/bin/python manage.py serve
```

Open [localhost](http://127.0.0.1:8000/) and select **Create account**. The launcher starts the web app and one processing worker. Setup downloads and verifies the English OCR model. The review and CSV workflow runs locally without an API key. Private uploads, account data and export history live under `var/bidoc/` by default.

## How review and export work

Django stores document and review state in SQLite. The worker preserves the original, runs Tesseract and saves OCR text and word positions. A reviewer can inspect source-linked fields, correct line items, resolve duplicate warnings and acknowledge discrepancies. Export captures an approved revision. Its CSV files and manifest stay tied to that revision even if someone later changes a field.

The implementation is split across [recognition](documents/recognition/), [financial extraction](documents/extraction.py), [review](documents/review.py) and [export](documents/exports.py). Optional hosted assistance requires separate configuration and consent. Live provider compatibility remains unverified.

## Supported documents and known limits

Use printed English PNGs, JPEGs or single-page PDFs. Handwriting and multi-page uploads are outside the supported scope. OCR may miss a quantity or associate a value with the wrong row. Check the source before approving a record.

BiDoc can also reconstruct a searchable PDF. In the [first independent evaluation](docs/results/first-holdout.json), 10 of 50 eligible cases passed every layout criterion. Six eligible inputs yielded no line-item candidates. Later changes raised the layout result to 13 of 50 on the same examples. Accuracy on new document families and time saved in actual bookkeeping remain open questions.

## Run the checks

After local setup, run

```bash
.venv/bin/python manage.py makemigrations --check --dry-run
.venv/bin/python manage.py test --noinput
```

The suite covers OCR and extraction, stale edits, duplicate decisions, account isolation, reconstruction and export. The GitHub Actions workflow runs these checks on Ubuntu. Third-party notices for packaged assets are retained under [docs](docs/implementation/third-party/) and alongside the [test fixtures](tests/fixtures/).
