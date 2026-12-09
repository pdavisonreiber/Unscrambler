# Unscrambler

A Python tool for unscrambling PDF documents, particularly useful for handling A3 booklets and rearranging pages.

## Installation

You can install the package using pip:

```bash
pip install unscrambler
```

PDF handling is provided by [PyMuPDF](https://pymupdf.readthedocs.io/), which is
installed automatically as a dependency. No external tools (such as Ghostscript)
are required.

Automatic page detection on scanned PDFs needs [Tesseract OCR](https://github.com/tesseract-ocr/tesseract):

```bash
brew install tesseract              # macOS
sudo apt install tesseract-ocr      # Debian, Ubuntu, Raspberry Pi OS
```

Without it, give the number of pages per document explicitly.

## Usage

The unscrambler tool can be used from the command line:

```bash
unscrambler input.pdf [numpages] [options]
```

`numpages` is the number of pages in each document (for `-b`, the number of
scanned sheets per booklet). It is optional: if you leave it out, unscrambler
works it out from the scan.

### Automatic page detection

A scan of a class set is the same document repeated, so page 1 of every copy
carries the same printed text. Unscrambler reads every page with Tesseract OCR
(in parallel across all CPU cores; pages that already have a text layer are
read directly), finds how often the printed text repeats, and prints what it
found:

```
Detected 20 pages per document (confidence: high)
```

Handwriting barely matters: it OCRs as junk that doesn't repeat between copies.
Reading takes roughly 8–20 seconds for a few hundred scanned pages on a
modern laptop, with a progress bar in the terminal while it runs.

It refuses rather than guesses when the scan does not clearly repeat, and says
what it could tell. In particular it checks that every copy lines up with the
next, so a missing, extra or out-of-order page is reported instead of silently
scrambling the output:

```
Error: The scan looks like 20 pages per document, but 479 pages isn't a
multiple of 20 (19 extra or 1 missing), and the copies stop lining up at
page 138. Check the scan, or give the number explicitly.
```

Give `numpages` explicitly for:

- `-D`, because its input is already collated and has no repeating pattern;
- documents whose pages genuinely repeat within one copy (e.g. a 4-page
  document whose pages 3–4 match pages 1–2 may be reported as ambiguous).

### Options

- `-b, --booklet`: Use this option if the original is an A3 booklet. Source PDF is expected to be in landscape with the middle pages coming first. Each sheet is split into its two halves; the cropped halves are flattened to raster so the discarded half is physically removed from the output. To avoid bloating the file, each half is rendered at the source's native resolution (never upsampling) and stored as JPEG. Pages that carry a rotation flag (common in scans) are handled correctly.
- `-s, --split`: Use this option if you would like the output to be split into multiple files.
- `-r, --rearrange`: Use this option to rearrange the pages.
- `-d, --double-page`: Use this option to rearrange pages so that double pages stay together. This assumes there is a front and back cover.
- `-D, --double-page-reversed`: Use this option when unscrambling a document for which the `-d` option was used.
- `-c, --config`: Read options from a YAML file. Command-line flags override values from the file.
- `--version`: Print the version and exit.

### Config file

Instead of passing flags, options can be supplied via a YAML file (`-c options.yaml`):

```yaml
numpages: 4  # optional; omit to detect from the scan
booklet: false
split: false
rearrange: true
double_page: false
double_page_reversed: false
```

### Examples

1. Split a scan, detecting the pages per document:
```bash
unscrambler document.pdf -s
```

2. Split a booklet:
```bash
unscrambler booklet.pdf 4 -b
```

3. Rearrange pages:
```bash
unscrambler document.pdf 4 -r
```

4. Split and rearrange:
```bash
unscrambler document.pdf 4 -s -r
```

## Watching a SharePoint folder

`unscrambler watch` runs on an always-on machine (such as a Raspberry Pi) and
unscrambles scans dropped into a SharePoint folder. The folder has one
subfolder per mode:

```
Unscrambler/
  booklet/     scan.pdf -> scan_output.pdf          (like -b)
  rearrange/   scan.pdf -> scan_output.pdf          (like -r)
  split/       scan.pdf -> scan/scan_1.pdf, ...     (like -s)
```

Outputs appear beside the scan, usually within a couple of minutes, and
whoever uploaded it gets an email with a link to them. The page count is always
detected; if a scan can't be unscrambled, the email gives the reason instead.
Uploading a corrected scan under the same name processes it again and replaces
the earlier outputs. A scan in `booklet/` with no repeating pages is treated as
a single booklet, and the email says so. Files are left alone until
they have been unchanged for 30 seconds, so half-uploaded scans aren't read.

It signs in to Microsoft Graph as an Entra app, with a certificate, and needs
write access to the site or library that holds the folder, and `Mail.Send` for
the emails (ideally limited to the one sending mailbox).

### Installing

On any Debian-based machine (Raspberry Pi OS included):

```bash
git clone https://github.com/pdavisonreiber/Unscrambler.git
cd Unscrambler
sudo deploy/install.sh
```

This installs Tesseract and the package (into a root-owned venv at
`/opt/unscrambler/venv`, linked as `/usr/local/bin/unscrambler`), and sets up
`unscrambler.service`. On first install it also:

- generates a private key and certificate in `/etc/unscrambler`, unless
  `graph.key.pem` and `graph.cert.pem` are already there. The key is readable
  by root only; the service runs as a throwaway systemd user that is handed a
  private copy when it starts.
- writes a template `/etc/unscrambler/config.toml`.

Then, once:

1. **Entra app.** Upload `/etc/unscrambler/graph.cert.pem` to the app
   registration (Certificates & secrets). The app needs the Microsoft Graph
   application permission `Sites.Selected` (or the narrower
   `Files.SelectedOperations.Selected`), with admin consent.
2. **Site access.** Grant the app write access to the site (or library) with a
   token that has `Sites.FullControl.All`, e.g. in Graph Explorer:

   ```
   POST https://graph.microsoft.com/v1.0/sites/{site-id}/permissions
   {"roles": ["write"],
    "grantedToIdentities": [{"application": {"id": "<client-id>", "displayName": "Unscrambler"}}]}
   ```
3. **Config.** Fill in `/etc/unscrambler/config.toml`: tenant, client ID, site
   URL, library and folder, and the mailbox to send emails from.
4. **Check and start.**

   ```bash
   sudo unscrambler watch --check    # signs in, finds the folders, tests writing
   sudo systemctl restart unscrambler
   journalctl -u unscrambler -f
   ```

To update, run `git pull && sudo deploy/install.sh` in the checkout, or from
another machine: `ssh -t banoffeepi 'cd Unscrambler && git pull && sudo
deploy/install.sh'`. The key, certificate and config are never overwritten.

The certificate lasts two years. To replace it, move the old key and
certificate aside, re-run `install.sh` to generate new ones, upload the new
certificate, and delete the old one from the app. If the machine is lost,
delete its certificate from the app.

## Development

Install in editable mode with the development dependencies, then run the
test suite and linter:

```bash
pip install -e ".[dev]"
pytest
ruff check .
ruff format .
```

## License

This project is licensed under the MIT License - see the LICENSE file for details. 