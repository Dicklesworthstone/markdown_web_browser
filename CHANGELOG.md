# Changelog

All notable changes to [Markdown Web Browser](https://github.com/Dicklesworthstone/markdown_web_browser) are documented here.

---

## [Unreleased]

### Installation
- **A new install can capture pages**: `install.sh` installs Tesseract and selects it unless you pass `--ocr-key`. Until now the settings pointed OCR at `http://localhost:8001`, where nothing runs, so every capture failed. Rerunning the installer repairs an untouched `.env` and keeps the original as `.env.bak-ocr-<timestamp>`; if you run your own server, set `OCR_LOCAL_URL`.
- **Installs as root without `sudo`**, as in containers and minimal Debian images. It stopped there with "sudo: command not found".
- **Updates no longer need `sudo` when the system packages are there already.** Where `sudo` asks for a password, every unattended update failed at `apt-get`. `--no-deps` no longer calls it either.
- **Fedora, RHEL and Arch get the libraries Chrome needs**. Playwright installs them only through `apt`, so a new install there ended with a Chrome that couldn't start.
- **`mdwb` works from any folder**: file arguments such as `--out page.pdf` now mean the folder you are in. Settings, job database and cache stay with the checkout.
- **Ready-made libvips**: `pyvips[binary]` brings libvips with the Python packages, so `install.sh` and the `Dockerfile` no longer install libvips from the system's packages (277 packages on a new Ubuntu 26.04 server) or compile `pyvips`.
- **Chrome for Testing 159.0.8154.112, also on ARM**: the installer and the `Dockerfile` fetch a verified build on x86_64 and aarch64. The previous pin, 130.0.6723.69, had no ARM build, so installs on ARM servers failed. An existing `.env` keeps the version it names; set `CFT_VERSION=chrome-159.0.8154.112` there and rerun `install.sh` to move to the new one.

- **HTML and PDF exports work after installation.** Their buttons, commands and API were there, but nothing installed fmd, the program that writes the documents, so every export ended with "Install fmd 0.11.1". `install.sh` and the `Dockerfile` now fetch it and verify its checksum; an existing install gets it by running `install.sh` again.
- **Each new install has its own `WEBHOOK_SECRET`.** Webhooks and share links were signed with the public default from `.env.example`, so anyone could forge them, and with `REQUIRE_API_KEY=true` sharing was refused. Existing installs keep their `.env`: set a random value of at least 32 characters there.

### Docker and workers
- **Docker reads pages without an account**: `.env.example` and `docker-compose.yml` select Tesseract, which the image contains. They pointed at the hosted olmOCR service, so without its key every capture failed. To use olmOCR, set its key and `MDWB_OCR_BACKEND=auto`.
- **Kubernetes needs no OCR account either.** The manifests select Tesseract, and `deploy.sh` no longer demands an olmOCR key. The secret template leaves `WEBHOOK_SECRET` empty, which `deploy.sh` refuses; it contained a public value. Git ignores the completed `k8s/secret.yaml`.
- **Kubernetes publishes nothing by itself.** `k8s/service.yaml` also created a load balancer that offered the API on ports 80 and 443, both without encryption. Use `k8s/ingress.yaml` for access from outside. An existing `mdwb-web-lb` service stays until you remove it: `kubectl delete service mdwb-web-lb -n mdwb`.
- **A busy worker isn't taken for a dead one.** Its health check had 5 seconds and needed up to 4.6 with four captures running; Kubernetes would then restart the worker. It now has 30 and runs less often, because every check costs almost 2 seconds of CPU time. `compose.workers.yaml` needs Docker Engine 25 or later for this.
- **Waiting captures survive a settings change or an upgrade.** They run with the new settings. Until now all of them failed with "Capture cache key disagrees with the request configuration". A capture whose page was already loaded under the old settings still fails, and the message now says to submit it again.
- **`GET /jobs` and `mdwb jobs list` say why a capture failed.** The `error` field was always empty.
- **`manage_api_keys` shows the real rate limit.** It called keys without their own limit "Unlimited", but the server allows them `RATE_LIMIT_PER_MINUTE`, 60 by default.
- **The deployment guide explains how to protect the API**: `REQUIRE_API_KEY=true` and a stored key. It said to set `MDWB_API_KEY`, which only the client reads.

### Security
- **A captured page can't send WebRTC traffic past the network policy.** Chrome 159 ignores the switch that blocked it, so a page could send UDP packets to private addresses.
- **The server's own public addresses need a grant** in `NETWORK_PRIVATE_CIDRS`, like `localhost`. Connections from a machine to itself bypass its firewall, so a capture could read services that are closed to the outside.
- **`docker-compose.yml` publishes its ports on `127.0.0.1` only.** Docker's published ports bypass `ufw`, so the API without keys, Redis without a password and Grafana with its default password were open to the internet. To reach the API from other machines, set `MDWB_PUBLISH_ADDRESS=0.0.0.0` and `REQUIRE_API_KEY=true`.
- **Refused and nonexistent addresses look alike** in capture errors and manifests, so a tenant can't list private names. Manifests count `connections_refused_or_failed`; the reasons are in the server log. That log no longer contains the query strings of page URLs.

### Captures
- **The address of a PDF gives its text.** Without `--capture-mode pdf` or `auto`, the browser opened its PDF viewer, and the capture was a picture of that: a part of page one at 40 % with the toolbar, without the other pages, and marked complete. Now all pages are captured, whatever the mode, also behind redirects, a login profile or a script. PDFs that the server offers as downloads work too; they failed with "Download is starting". Every page captured before the upgrade is captured once more.
- **Long PDFs no longer fail with Tesseract.** Drawing all pages had to be done in 60 seconds of computing time, and 100 dense pages needed more, so the capture ended with "PDF renderer failed"; slower computers reached that with fewer pages. The limit is now 90 seconds without another page. Four pictures are compressed at the same time, so these 100 pages are drawn in 22 seconds, and in 12 instead of 24 for the other OCR engines.
- **Captures with Tesseract take about half as long, long pages less.** With 16 cores, a page of 9 tiles took 19 seconds instead of 35, and Wikipedia's article about tides 61 instead of 159. Tesseract read two tiles at a time and began when the page was captured. Now it reads one per core, up to `OCR_MAX_CONCURRENCY`, and with four cores or more it begins during the capture. The browser no longer waits while a screenshot is cut and saved, which helps every OCR engine. The tiles are the same, byte for byte. A page captured before the upgrade is captured once more.
- **The server no longer stands still while it starts a program.** Each start of Tesseract or a browser stopped every request and capture for up to a quarter of a second, and longer the more memory the server used, because uvloop copies the memory tables of the process. `mdwb serve` now runs on Python's own event loop, with uvicorn and Granian. Three pages of 20 to 38 tiles took 15 to 21 % less time for it.
- **Pages that move their text while they are captured can be captured.** A header that gets smaller makes the page shorter; every attempt met the same change, and the capture failed with "Document kept shrinking". nodejs.org, cdc.gov, irs.gov and about.gitlab.com were among them. An advertisement that loads above the screen pushes the text down; allrecipes.com sometimes failed with "Viewport moved while taking the screenshot". The page is now moved so that the text that isn't captured yet stays where it was, and a screenshot during which the view jumped is taken again, up to five times. A page that loses text while it is captured still starts again.
- **The warning `overlap-low` means something now.** It compared the rows that two screenshots share byte for byte. A sidebar that stays on screen was enough to fail that, so most long pages had the warning, and a page whose text really had moved looked no different. It now checks whether the text is in the same place in both. One place that doesn't fit is enough for a warning: `OVERLAP_WARNING_RATIO` is `1.0` instead of `0.65`. An existing `.env` keeps its value; change it there.
- **Captures get a browser in the order they asked for one.** With more captures than `MAX_CONCURRENT_BROWSERS`, a freed browser went to whichever capture happened to look next, and some were passed over again and again: of 30 captures with four browsers, three waited 32 to 67 seconds while later ones started at once. Screenshots waiting for text recognition had the same problem.
- **Ads and visitor counters no longer make a capture incomplete.** Any request that a page sent while a screenshot was taken counted as missing data. That was so on 18 of 24 public pages: their captures never came from the cache, `mdwb agent` said `partial`, and readers were told to inspect the manifest. Now `viewport-data-pending` means that text or a picture appeared after its place was captured, that a request had no answer at the end, or that nobody can tell, as with a canvas or a large embedded page. A list that goes on at the end of a page is waited for.
- **`mdwb agent capture` returns a saved copy without waiting a second for it.** It slept a whole `--poll-interval` before it asked for the first time.
- **A finished capture no longer fails while it closes its network connections.** If the page opened one at that moment, or a website didn't take the rest of a request, the capture waited for two minutes and ended with "The browser stopped responding". This hit 1 of 48 captures.
- **A page that blocks the browser ends its capture after two minutes** without progress, with a message that says at which stage. Scripts that never end, or endless alerts, held the capture and its browser for an hour or longer. The server log names the line it was waiting at.
- **A capture no longer fails because Chrome had no picture yet.** On a busy computer, Chrome now and then refuses the first screenshot of a new page with "Unable to capture screenshot", and that ended the capture. It is rare: our test runs met it three times, and 300 captures in a row didn't. Chrome is now asked again. With browsers that had only just started, 15 of 455 refused, and the second try worked each time.
- **Long pages no longer get a warning for being captured well.** `duplicate-seam` appeared when neighboring screenshots matched, which is how they should be. It is gone, and so are the settings `SEAM_WARNING_RATIO` and `SEAM_WARNING_MIN_PAIRS`; a `.env` that still names them works as before.
- **The browser page and the dashboard no longer freeze on some code**: a block in C++ or C#, one with more than three backticks around it, or a heading without text kept their Markdown view in an endless loop. They also show code inside lists as code now, keep HTML comments that are part of it, and go on counting after it.
- **Pages on Linux are drawn with the fonts they ask for.** The browser's private font settings named no replacements, so Arial, Times, Courier, `serif` and `monospace` all became one font: a typewriter font in the Docker image, a serif font on a new Ubuntu install. Pages that bring their own fonts were fine. Captures saved before this look different from new ones. On Fedora, RHEL and Arch, `install.sh` now also installs the Liberation fonts; an existing install gets them by running it again.
- **Longer pages can finish with focr.** `MDWB_FOCR_TIMEOUT_SECONDS` was the limit for all tiles together, and they are saved only when the last one is read. At about 50 seconds per tile on a server without a graphics card, a page with more than five tiles always failed. The limit now applies to each tile. Inside the API server a capture still ends after ten minutes, so use the workers for more than about ten tiles.

### Tesseract
- **Pages in other scripts are read.** Tesseract read every page as English, so Russian, Greek, Arabic or Japanese came back as Latin gibberish, and such a capture could even be complete without a warning. Each web page is now read in the installed languages that fit its text. `install.sh` and the Docker image bring 20 more languages and the fonts the browser needs for them; an existing install gets them by running it again. This share of the letters that a page shows is right, measured on one to eight pages each: Thai and Hindi 99 %, German, Greek and Russian 98 %, Hebrew 96 %, Arabic 91 to 96 %, Japanese 96 to 98 %, Chinese 89 to 98 %, Korean 91 to 96 %. If a language is missing, the capture is partial and its warning names the one to install.
- **PDFs are read in their own language.** They were read as English unless you set another language. Now the text in the file tells the language, and for a scan Tesseract finds it from a few pages, which takes some seconds. On 22 PDFs of one to three pages in 15 languages, this share of the words is right, before and now: Russian 3 and 99 %, Hindi 1 and 98 %, Arabic 0 and 94 %, Greek 4 and 91 %, Hebrew 3 and 90 %, Polish 70 and 98 %, German 90 and 100 %, French 91 and 99 %, Spanish 90 and 99 %; of the pairs of letters in Japanese 4 to 12 and 98 to 99 %, in Chinese 5 to 37 and 88 to 99 %, in Korean 1 to 53 and 96 to 98 %. Scans of them do about as well. If the language isn't installed or Tesseract was unsure of most words, the capture is partial and says so. A scan that is mostly in Latin letters with a little of another script is still read without that script. On Fedora, RHEL and Arch, run `install.sh` again to get the data that recognizes the script of scans.
- **Misread words in PDFs are corrected from the PDF's own text**, as on web pages. On the same 22 PDFs, 98.6 % of the words or pairs of letters are right on average instead of 96.0 %, and 97.5 instead of 94.6 % in print of 7 points; none got worse. Greek gained most, from 91 to 99 %, and Swedish, whose language wasn't installed, from 78 to 99.7 %. In two papers from arXiv it corrects names, signs and table values, such as 746 to 7.46. The text counts only if it is visible and most of the line agrees with it, so scans stay as they were read. So do Arabic and the scripts of India, whose letters a PDF often has in another order. A citation now highlights the line of the PDF. Everything that Tesseract read before the upgrade, web pages too, is captured once more.
- **PDFs and scans have paragraphs.** Each printed line was a line of its own, and words divided at the end of a line stayed in two parts, so searching for them or quoting a sentence failed. Now lines that belong together are joined, "transduc-" and "tion" become "transduction", and "self-attention" keeps its hyphen if the rest of the document has it. Bullets become lists, and the numbers of a list that Tesseract read as a column of their own are back in front of their texts. In 22 PDFs of one to three pages in 15 languages, 963 of 1,000 lines are where they belong, 970 if read as scans; the others stay lines of their own. Two paragraphs became one only in print of 7 points, once in 670 lines. Of about 700 divided words in five long documents, some ten got a hyphen too few or too many, such as "sequencealigned". Narrow columns of fewer than about 25 letters, and paragraphs that go on across a page, stay apart. A sentence of several lines can be cited, and all of them are highlighted.
- **PDFs have headings.** They were plain lines, so a PDF had no table of contents, no sections and nothing for `mdwb agent heading` to read. Now its bookmarks name the headings and their levels: in six documents of 15 to 80 pages, 550 of 552 bookmarks became one. Headings without a bookmark are told by bold, large or capital letters, and their numbers or font sizes give the level. Without looking at the bookmarks this finds 537 of the 563 headings in the same documents; it also took four cells of a table for headings. The levels can differ from those of the bookmarks: in an RFC all were one higher, and the articles of the Grundgesetz came below their chapters, which its bookmarks don't do. The words and signs of a heading come from the PDF itself. A scan has no fonts, so it has no headings. Headings in normal letters without a bookmark stay plain text, and a title can lose a line that has something beside it. Labels that run sideways in figures no longer keep the lines of a caption apart. Everything that Tesseract read before the upgrade is captured once more.
- **PDFs have tables.** Their rows were plain lines without columns, and where cells were empty nothing told which ones. A PDF has no tables, only letters and lines, so now ruled lines or colored rows show where one is, and the places of the words tell its columns. It becomes a Markdown table that `extract` and `cite` can use. A title over several columns becomes part of each of their names, such as "Annual rate 2026 Q1". In 27 papers from arXiv with 298 tables, 31 aren't found and 3 are too many; of the neighboring cells 93 to 96 % are there, and 96 to 99 % of those given are right. Most of that was improved with these same papers: on 11 of them, when they were new, it was 88 and 95 %. Reports of the Federal Reserve and the EIA with tables of up to 65 rows and 16 columns work too. A wrong table is worse than none, so the lines stay as they were if the columns aren't clear, if Tesseract read something else there than the PDF has, or if nothing but space shows the table. Boxes with text across several columns, a caption close beside a small table, and the lines of cells that go on in the next row can still end up in the wrong cell. Scans have no tables. Everything that Tesseract read before the upgrade is captured once more.
- **Single characters are corrected in Chinese, Japanese, Korean and Thai.** These have sentences without spaces, so correcting whole words did little there, and it could replace a whole sentence by a similar one. Now one character is taken from the page where Tesseract wasn't sure and enough characters on both sides agree. On four Chinese pages, 3.3 to 11.3 % of the letters are wrong instead of 5.0 to 14.4 %, on three Korean pages 9.5 to 14.6 % instead of 10.9 to 16.0 %. Two Chinese captions beside each other are no longer read as one.
- **Korean and Chinese are read better.** Tesseract takes letters with many small strokes apart if their edges are sharp, so it now gets a slightly blurred copy of each picture; the saved pictures stay as they are. On seven Korean pages, 94 % of the letters are right on average instead of 84 %, on eight Chinese pages 95 % instead of 92 %. None of them got worse. Print as small as 7 points in PDFs is mixed: three of seven documents gained up to 27 points, four lost 1 to 4. Pages in these languages are captured once more after the upgrade.
- **Warnings say what went wrong.** `mdwb agent`, the browser page and the reading endpoint only pointed to the manifest when a capture had validation failures. They now name the first three.
- **Misread words are corrected from the page.** On fifteen public pages with 94,000 words, 4.2 % were wrong; now it is 0.8 %. Pages in other languages than English gain most, because the default language pack knows few of their accents: Wikipedia's German article about windmills had 1,259 wrong words of 8,800, now 80. A word is replaced only by the page's word at the same place, if they look alike and the words beside it agree, and if Tesseract itself wasn't sure or only an accent was missing. We compared 186 random replacements with the screenshot: 185 were right, and one couldn't be told. The manifest lists each one with what was read (`dom_assists`, reason `word`). Formulas, text beside captions and words that were read in another alphabet than the page's stay as they were read. A page captured before the upgrade is captured once more.
- **A sentence copied from the page is found and can be cited**, even if the browser wrapped it. Each paragraph is now one line, words the browser hyphenated are whole again, and the page's own line breaks stay. On twelve test pages `find` and `cite` missed a third of all eight-word quotations that Tesseract had read correctly; now they miss about 1%. The highlight covers all lines of the quotation. Text that a tile shows twice gets no highlight, even if Tesseract read it with different spaces.
- **Words are separated as on the page.** Tesseract returned "a citizen" as "acitizen", "HTML" as "HT ML" and "fetch," as "fetch ,". Where the letters are exactly those of the page, its spaces now count: 912 corrections on 43 saved pages. Scanned PDFs stay as they were read.
- **Text follows the order of the page.** Tesseract sometimes reads a column or a card last, so its text ended up far below. On those twelve pages 43 lines stood after text that is below them; now none does. (An earlier version of this entry said 75, a count from other captures.)
- **A sidebar no longer interrupts a sentence at the edge of a screenshot.** Each screenshot was written completely before the next, so the text of a sidebar landed inside a paragraph, list item, table or code block that began in one and ended in the other. On 31 saved pages 228 of these cross such an edge; 93 had other text between their two parts, now 36 do. If two columns both go on in the next screenshot, only the wider one stays whole.
- **Colored text beside a dark photo is read.** Tesseract judges each color channel on its own and ignores the unclear ones; blue links then looked like paper. On Wikipedia's article about lighthouses every link in the first paragraphs was missing. Such tiles are now read from a gray copy, 9 of 256 in our tests.
- **Dark code blocks keep their colored words.** On a light page, Tesseract took the red and pink words of a dark box for its background: `const maxId =` became `maxId =`. A Redux tutorial was missing 85 of its 525 visible code words; now 3 are missing. Dark areas are now read as dark text on white, and the saved screenshots keep their colors.
- **Paragraphs with dotted underlines are no longer missing.** Tesseract skipped a whole paragraph or code block, without a warning, if dots or dashes ran below its links or keywords. Such lines are now removed from the copy it reads. Of the 2,248 words on a page of Django's tutorial it now finds 2,100 (1,627 before), and the Dockerfile in Docker's Compose guide has its missing lines back. Of 847 screenshots of 61 pages, 37 are read differently; besides Django's no page gained or lost more than 2 words.
- **Icons are no longer read as letters.** Tesseract returned "©", "&" or "fe" for the small pictures beside links, buttons and file names, so GitHub's list of issues had "© Release 9.0" for "Release 9.0". The capture now notes where such pictures are, and what is read there is left out unless it is text of the page. On 17 public pages about 600 of these signs are gone, and the number of page words found is the same (48,075). Captures saved before this keep them.
- **Line numbers stay out of the code.** A block on eslint.org read `2    import { defineConfig }`, with `6)` for line 3, so nobody could copy and run it. Numbers that the page marks as such or draws by CSS are now left out, and the indentation is the page's. Digits that belong to the code stay.
- **Links, footnote marks and inline code are in the text.** Tesseract returns plain words, so links were only in the list at the end, and `model_dump()` came out as "model dump()". They now stand at their words in the Markdown for readers, in exports, on the web pages and in the text for the optional semantic pass, where the words in the screenshot agree with the page. On fourteen public pages we hadn't used before, 99.2% of 1,664 links and 98.8% of 1,382 pieces of inline code are right, and one link of 1,758 stands at the wrong words. The stored Markdown keeps whole sentences and gives the places in a comment; the [API reference](docs/api.md) describes it.
- **Code can be copied and run.** Tesseract returns curly quotes for straight ones and `¢` for `{`, and it overlooks pale comments and lone brackets. Lines of code are now written as the page has them, with their exact spaces and tabs, where the screenshot confirms them. If another word was read there or part of the line isn't visible, the reading stays. "Copy" buttons and the name of the language no longer end up in the code, and long lines in boxes that scroll sideways are complete. On twelve public pages we hadn't used before, 98.8% of 2,831 lines of code are exactly right, spaces included; before this change it was 72.2%. Such lines can still be cited. The [README](README.md) says what the check can't see.
- **Tasks keep their checkboxes**: `- [ ]` and `- [x]`, also where GitHub puts several into one list item. `/todos` couldn't tell open tasks from finished ones. Boxes that filter a list of products stay out.
- **Text inside a closed `<details>`** no longer gets mixed into the text below it.
- **Closed menus no longer get mixed into the text.** A menu that is transparent or folded up still has its place in the page, and visible text was taken for its entries. FastAPI's sidebar was therefore repeated on every screen.
- **Code is a code block** with its indentation, blank lines and, if the page names it, its language. Its lines were ordinary text with escapes, so nobody could copy them and `/extract` found no code. Lines of code can be cited like other lines.
- **Code longer than one screenshot is one block** in `/extract`, `export.md`, HTML and PDF exports and the web pages. On 29 test pages 88 of 455 code blocks came in two or more parts, some with a line of the sidebar between them. The stored Markdown keeps the parts beside their screenshots and marks them with `<!-- code-continued -->`. Captures saved before this have no marks and stay as they are.
- **`mdwb agent extract <job-id> --code`** and `GET /jobs/{id}/code` return every code block whole, a page at a time. `/extract` said nothing about blocks after the 50th; it now gives their number, and it cuts blocks after 2,000 characters and says so. Code inside nested lists and quotations is found too.
- **Headers and cookie notices no longer hide text.** Two screenshots share 120 pixels. If the bars at the top and bottom were taller than that together, the lines behind them were in no screenshot, whatever OCR engine read them and without a warning: a cookie notice of 240 pixels cost 9 of 150 paragraphs on a test page. A bar is now shown once, whole, and hidden in later screenshots. Where a bar hides lines, the next screenshot begins with them. Header words no longer end up inside code either: on 15 real pages, words that aren't on the page fell from 2,516 to 1,529. This also holds for bars that fade in and out: at first, those came back on every second screenshot and could still hide a line for good. What fills half of the screen, such as a sign-in dialog, stays, and the new warning `text-covered` says that text lies behind it.
- **A sidebar or banner that stays on screen is written once** instead of once per screenshot. It made up 39% of the text of FastAPI's tutorial.
- **Lines at the edge of two tiles are no longer doubled or cut in half.** Twelve test pages had 145 doubled lines; 6 are left, most of which the pages themselves repeat.
- **Text inside web components** gets its structure too, such as the code on MDN.
- **Web pages keep their lists, tables, headings and paragraphs.** Bullets came out as "¢" or "e", table rows as loose lines, and wrapped sentences as two paragraphs, so `/todos` found no tasks and `/extract` no tables. Each recognized word is now matched with the page element drawn around it. Wikipedia's article on ferries has 67 headings instead of 1, and GitHub's file list is a table.
- **A table beside a paragraph stays apart from it**, even if it can't be read as a table. A table that begins at the lower edge of a screenshot is now read from the next one, where its letters are whole. In Wikipedia's article on Markdown, 19 lines ran straight from a sentence into the info box beside it; the box is now a table and the sentences are whole.
- **Tables with tall rows stay tables.** Two screenshots share only 60 pixels of the page, so a row of three or more lines could be whole in neither of them, and then the whole table became loose lines. Such a row is now put together from both, and every word still names the screenshot that shows it. Of 30 tables on 45 saved pages, 27 are whole (24 before) and 2 are still loose lines (5 before).
- **Text standing side by side is no longer mixed up.** Tesseract often reads straight across two cards or columns; each is now finished before the next begins.
- **`/headings/{heading}` lists the links of its section** for these captures too. The list was always empty.
- **A page captured before is reused**, as with the other engines, for 24 hours if the Tesseract program and language files are still the same. Until now every capture with Tesseract was made anew. The commands and the browser page say when they show a saved copy; `--no-cache` or Refresh loads the page again.
- **Reads pages at full resolution**: tiles were shrunk to half size for vision models first. On jeffreysprompts.com it now finds 96% of the page's words instead of 89%.
- **Works with Tesseract 4.1.1**, the version of Ubuntu 22.04 and Enterprise Linux 9. Every capture there failed with "Unrecognized Tesseract language inventory".

### Summaries and tasks
- **Summaries begin with the article** instead of the menu above it. On 13 pages we hadn't used before, 58 of 63 summary sentences come from the page's main content (35 of 65 before), and 10 summaries begin with one of its first three paragraphs (3 before). Notices inside the main content, such as a sponsor's line or Wikipedia's maintenance banners, can still get in.
- **Only headings that announce tasks turn their list into tasks**, such as "Next steps" or "Action items". "GitHub Actions", "Next article" or "Links tab (domain grouping + actions)" did so too.
- **A list or quotation directly before a code block counts as text again.** It was taken for code, so its tasks were missing, and the saved search index of such a page was discarded at every read.

### Search
- **Find, search and cite take text as the page shows it.** In Tesseract captures, names such as `model_dump`, `[1]`, `<main>` or `@types/node` and web addresses are stored with escape signs outside of code, so looking for them found nothing. On fourteen public pages, all 102 such names are found now; before it was 30. A quotation may also run across a line break of the page, or be copied from the Markdown with its links and backticks. The answer contains the stored text, and code still needs an exact match.
- **Word search puts the page with the passage first.** It ranked by how densely one line matched, so a line "of the" beat the sentence that held every word. Of 301 quotations from eight public pages, 38 brought up another page first; now 2 do. The excerpt begins where the words stand closest together, also inside a long paragraph.
- **Vector search no longer slows down with every saved page**: 38 ms instead of 6.5 seconds over 4,000 sections of 200 pages, and 1 ms instead of 130 ms within one page. Saved embeddings move to an ordinary table the first time the new version opens the database.
- **Many searches at once no longer block everything else.** While 48 searches ran, opening a saved capture took 3 seconds, now a quarter of a second. Four searches run at a time and the others wait; together they take no longer. A single word search takes a third to a half less time, because it checks only the file it reads in each capture.

### Exports
- **A link to an Arabic or Hebrew edition no longer costs the whole PDF.** fmd has no letters for right-to-left scripts and refuses a document that contains one, which met 4 of 8 public pages in our tests, Wikipedia among them. The PDF now names the script, as in "(Arabic script)", and the export carries the warning `right_to_left_text`. HTML exports show the text itself.
- **HTML and PDF exports give the page's links as one paragraph.** Each link had a line of its own, with a note such as "source: DOM (DOM only)", which filled 26 of 31 PDF pages for a page of the Kubernetes documentation. Links to places on the captured page itself are left out. The Markdown keeps its list.
- **A busy server says when to ask again for the export of a crawl**, so `mdwb` waits instead of failing.

### Command line
- **`mdwb doctor`** replaces `mdwb ocr-doctor`: it starts the browser, sends a test image through the configured OCR engine, renders an export and says how to fix what fails. `mdwb agent doctor` gives agents the same result as one JSON object.
- **`mdwb fetch --watch` and `mdwb watch` exit 1 when the capture fails** or is cancelled, and print the reason. They exited 0 before, so scripts took a failed capture for a good one. Heartbeats and provisional text appear only with `--raw`.
- **`mdwb` waits when it reaches the rate limit**, as long as the server asks for, and then goes on. Two captures followed at the same time already need more than the default 60 requests per minute, and the command failed with "Rate limit exceeded".
- **Several agents can cite and read at the same time.** The third request at one moment was refused with "Article readers are busy", so a correct quotation looked impossible to cite. Requests now wait up to ten seconds for their turn, and a refusal says when to try again, which `mdwb` does by itself.
- **`mdwb discover` lists all commands as the program accepts them.** Its hand-written list and the one in `GET /schema` named commands, options and a file that don't exist, and left out `agent capture` and `agent read`. The README and `docs/` had the same mistakes.
- **`mdwb jobs extract`, `mdwb jobs toc` and `mdwb agent extract` say how many links a page has.** They took the first 200 (`toc`: 50) for all, so a page with 2,790 links had "200 outbound links". `/extract`, `/result.json` and `/queries` have the new field `total_links`, `/toc` has `total_outbound_links`, and the agent command names the next step to the whole list. `mdwb jobs toc --max-links 300` failed on such a page; the limit is now 200.
- **`mdwb agent heading` finds a heading without its number.** `Conclusion` gave "not found" if the heading was "7 Conclusion", as in most papers, RFCs and laws. A heading with exactly the wanted text still comes first. `mdwb jobs headings` and `GET /jobs/{id}/headings/{heading}` do the same.
- **`mdwb fetch --tag`** marks a capture when you submit it, as `mdwb batch` already could.
- **`mdwb serve` stops after Ctrl+C** even while its web page is open in a browser. It waited for that page's event stream forever.
- **A page that can't be opened** is reported in plain words, with the settings that allow `localhost`, instead of Playwright's call log. The server log says whether the address was refused or didn't answer.

---

## [0.1.1] - 2026-11-22

### Bug Fixes
- **Browser launch under long `TMPDIR` (#27)**: Normalize browser subprocess `TMPDIR` to a short writable POSIX directory (`/tmp`, falling back to `/var/tmp`) in `app/capture.py` when the caller's `TMPDIR` exceeds 52 encoded bytes, preventing Chromium `SIGTRAP` startup crashes from `sockaddr_un.sun_path` Unix socket path overflow (e.g., under per-installer temporary directories). Preserves short `TMPDIR` paths, Linux `FONTCONFIG_FILE` isolation, and all other caller environment variables.
- **Dockerfile Python 3.13 alignment**: Restore `python:3.13-slim` base images in `Dockerfile` (matching `pyproject.toml` `requires-python = ">=3.13,<3.14"`, `install.sh`, and `uv.lock`) and configure Dependabot to ignore Python `>=3.14` Docker base bumps.
- **SQLAlchemy 2.1 forward-compatibility & API fixes**: Expose `Connection` and `Cursor` attributes on the in-process async SQLite driver shim (`app/store.py`); fix `POST /jobs/batch` request construction and pass request owner through `rerun_job`/`job_replay` (`app/main.py`); accept optional `owner` parameter in `_profile_storage_state_path` (`app/capture.py`).

### Security & Dependencies
- **Zero known vulnerabilities in default + dev dependency set**: Upgraded locked Python dependencies (`anyio` 4.16.0, `certifi` 2026.11.20, `pillow` 13.0.0, `pyjwt` 2.15.1, `soupsieve` 4.1.3, `playwright` 1.65.2, `pyvips` 3.2.0, `sqlmodel` 0.0.44, `sqlalchemy` 2.0.58, `starlette` 1.10.0, `pydantic` 2.14.4, `uvicorn` 0.54.0, `granian` 2.8.9, `vllm` 0.33.0, and transitive packages), eliminating all 65 advisories in the default + dev dependency set (and reducing full all-extras advisories from 179 to 32 upstream `[local-ocr]` constraints).
- **Vendored browser UI security updates**: Updated vendored `DOMPurify` (`3.4.16` -> `3.4.18`, resolving 3 advisories) and `PrismJS` (`1.29.0` -> `1.30.0`, resolving DOM clobbering advisory `GHSA-x7hr-w5r2-h6wg`).

---

Earlier history (all 138 commits on `main` from 2025-11-07 through 2026-03-11, organized by capability):

---

## Core Capture Pipeline

The foundation of the project: a deterministic, screenshot-first pipeline that turns any URL into provenance-tracked Markdown.

### Initial Implementation (2025-11-07)

- Playwright-based deterministic viewport sweep (Chromium CfT, 1280x2000, DPR 2, reduced motion) with `pyvips` tiler slicing sweeps into <=1288px tiles with ~120px overlap; each tile carries offsets, DPR, and SHA256 hashes ([`7e571b9`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/7e571b9dc59acdfd4662fd9c53afff324f1da9a1))
- OCR client submitting tiles to hosted or local olmOCR with retries and concurrency control ([`7e571b9`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/7e571b9dc59acdfd4662fd9c53afff324f1da9a1))
- Stitcher merging tile Markdown, aligning headings with DOM outline, trimming overlaps via SSIM + fuzzy text comparisons, and injecting provenance comments linking back to exact pixel coordinates ([`7e571b9`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/7e571b9dc59acdfd4662fd9c53afff324f1da9a1))
- Content-addressed `Store` with SQLite + sqlite-vec metadata for embeddings search ([`7e571b9`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/7e571b9dc59acdfd4662fd9c53afff324f1da9a1))
- Pydantic request/response schemas, `python-decouple` settings (`app/settings.py`) with `.env` support, structured logging via structlog ([`7e571b9`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/7e571b9dc59acdfd4662fd9c53afff324f1da9a1))
- Complete capture pipeline with persistence layer ([`e640cc5`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/e640cc54b4bea084cab8450ea85ffc3674e8c1af))

### Seam Markers and Stitching Improvements (2025-11-08)

- Seam markers (`<!-- seam-marker ... -->`) at tile boundaries with enriched provenance (`viewport_y`, `overlap_px`) and highlight links (`/jobs/{id}/artifact/highlight?tile=X&y0=Y&y1=Z`) for visual tile-boundary review ([`2a406ba`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/2a406bad0620f9294b729e3012399066d9d675f0))
- Smart table header deduplication using overlap-aware similarity scoring ([`2a406ba`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/2a406bad0620f9294b729e3012399066d9d675f0))
- Seam watermark instrumentation and FlowLogger v2 integration ([`25eefd7`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/25eefd766ca5b0809d13aecf4103fa8e0eed41a8))
- Seam marker event tracking and persistence ([`af1b968`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/af1b968a4401d661ffb1b7ba9a3746de3fa48f6e), [`3106500`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/31065006278df275abcb43fe7f568d5aface2827))

### Intelligent Tile Overlap Deduplication (2025-11-09)

- Four-tier deduplication engine in `app/dedup.py` ([`a63e26c`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/a63e26cb9c2a8b98dac427a9d86428a16f6ceb76)):
  1. **Pixel verification** (O(1)) -- fast rejection via existing SHA256 hashes
  2. **Exact boundary matching** (O(n)) -- longest exact sequence at tile boundaries (~70% of real-world cases)
  3. **Sequence similarity** (O(n*m)) -- difflib SequenceMatcher with 90% threshold for OCR variation
  4. **Fuzzy line-by-line fallback** -- 85% threshold for worst-case OCR drift
- Safety limits: never removes >3x estimated overlap; configurable via `DeduplicationSettings` with telemetry in manifests; 22 tests covering all tiers ([`a63e26c`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/a63e26cb9c2a8b98dac427a9d86428a16f6ceb76))
- Sequence matching algorithm fix with comprehensive test coverage ([`7251503`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/725150340db54450a7486b6580d921280963e784))

### Content-Addressed Cache Reuse (2025-11-08)

- Deterministic cache key from `url + CfT + viewport + DSF + OCR model + profile`; identical requests return immediately with `cache_hit=true` and reuse existing artifacts ([`67bad76`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/67bad76e138a3c58407553af6de0a4fae08124aa))
- `POST /replay` endpoint for re-running captures from stored manifests ([`67bad76`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/67bad76e138a3c58407553af6de0a4fae08124aa))
- Cache-keyed storage paths ([`5a32136`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/5a321363c56870b9ae763d368556242f28e298d3))
- Cache key bumped to v8 after OCR prompt changes to invalidate stale results ([`777d082`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/777d082040c2ee8927fbcd135ea1d02b0ac50e57))

### Critical PNG Encoding Fix (2025-11-09)

- Replaced `image.write_to_buffer(".png")` with `image.pngsave_buffer()` to eliminate intermittent "VipsForeignSaveSpngTarget" errors across libvips 8.10-8.16+; unblocked the entire capture-tile-OCR-stitch pipeline for production ([`eeed9cb`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/eeed9cbcf36cce824ed3357c48937c0b266796dc))

---

## OCR Engine

Multi-provider OCR with adaptive concurrency, prompt engineering, and hybrid DOM recovery.

### OCR Client and OpenAI-Compatible API (2025-11-07 -- 2025-11-09)

- Initial olmOCR integration with retries and concurrency ([`7e571b9`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/7e571b9dc59acdfd4662fd9c53afff324f1da9a1))
- Migrated OCR client to OpenAI-compatible chat completions API format; auto-detects `/chat/completions` endpoints; supports GPT-4 Vision, Azure OpenAI, DeepInfra, and any OpenAI-compatible provider ([`7578541`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/75785417f89bb001338cad4a196004fc135e7a05))
- Batch processing with configurable concurrency, request telemetry (latency, status codes, request IDs), and quota tracking ([`0b391fe`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/0b391fe6a65b9a6e2fd96dc84a040f0475c9eea1))

### OCR Prompt Engineering (2025-11-09)

- Comprehensive OCR instruction prompt yielding 186% output increase (222 to 634+ lines on finviz.com) by mandating complete extraction of all UI elements, metadata, tabular data, lists, and text within graphical elements; GitHub Flavored Markdown formatting requirements; proper table syntax ([`417dc6c`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/417dc6c1f3eeee061a8133522087296a02c89727), [`d07f3b5`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/d07f3b52aee7bbc943eeb767b68d9e2bfe96b4b4))
- Switched to official olmOCR prompt from allenai/olmocr for simpler, more reliable extraction; increased `max_tokens` to 8000; set `temperature=0.1` for deterministic output ([`777d082`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/777d082040c2ee8927fbcd135ea1d02b0ac50e57))

### OCR Concurrency Autotune (2025-11-08)

- Adaptive concurrency controller: starts at `OCR_MIN_CONCURRENCY`, scales toward `OCR_MAX_CONCURRENCY` on healthy latency (<3.5s), throttles on 408/429/5xx or latency >7s ([`2a406ba`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/2a406bad0620f9294b729e3012399066d9d675f0))
- `AutotuneState` tracking initial/peak/final limits and adjustment events; manifest `ocr_autotune` section records scaling decisions ([`2a406ba`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/2a406bad0620f9294b729e3012399066d9d675f0))
- Race condition fix in `_AdaptiveLimiter.slot()` -- added lock protection around `_pending_reduction` in finally block ([`777d082`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/777d082040c2ee8927fbcd135ea1d02b0ac50e57))

### DOM-Assisted Hybrid Text Recovery (2025-11-08)

- Intelligent OCR confidence detection via multiple heuristics: replacement character detection, mixed numeric/punctuation bursts, hyphen-break patterns at line boundaries, low alpha-numeric ratio ([`2a406ba`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/2a406bad0620f9294b729e3012399066d9d675f0))
- DOM text overlay patches low-confidence OCR regions with DOM-derived text; `DOMAssist` dataclass tracks tile index, line number, reason, and replacements ([`2a406ba`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/2a406bad0620f9294b729e3012399066d9d675f0))
- Manifest `dom_assists` array; CLI `diag`/`watch` commands display DOM assist summaries with reasons and counts ([`2a406ba`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/2a406bad0620f9294b729e3012399066d9d675f0))
- Prometheus metrics for DOM assist density ([`d3ca56f`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/d3ca56fab9b95460b213f2057d58f22fc1ade5eb), [`4b83eda`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/4b83eda0d63e67a5b1765a13f330ef235e2bcf17))

### GLM (ZhipuAI) OCR Provider (2026-02-11)

- GLM OCR provider with both OpenAI-compatible chat API and native MaaS layout parsing API ([`94a1a70`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/94a1a70e165e31a1f6afd0f160806fd9296ac9d8))
  - `normalize_glm_file_reference()`, `build_glm_maas_payload()`, `build_glm_openai_chat_payload()`
  - `extract_glm_openai_markdown()`, `extract_glm_maas_markdown()` with multi-level fallback
- GLM provider documentation and expanded OCR test coverage ([`9df8f3a`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/9df8f3af9c56d32d04482c14d72a2e6669e6162b))
- OCR backend contract (`OcrBackend` protocol), hardware detection (`app/hardware.py`), and autopilot policy (`app/ocr_policy.py`) for automatic backend selection ([`50b66fa`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/50b66fadaa5571fb24f7b95b5e1f2d7e4720eaba))
- GLM MaaS/local GPU/CPU OCR adapter automation ([`eed5280`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/eed5280f2c984ec594dcb495096a50d42162b3d6))
- Local GLM OCR service lifecycle manager ([`5e312e4`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/5e312e44ce0e9572f58d6e302a904484755909d9))
- GLM OCR runtime provenance, anti-flap policy preventing rapid backend switching, and autopilot test suites ([`41d7b43`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/41d7b43393cad3aa138f2d56bcc12467157e75e5))
- Fix OpenAI OCR content-list extraction regression ([`6f79f68`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/6f79f68a08b05c81fd4cffa2b94de019e88e09d5))

---

## Bot Detection Evasion

Stealth techniques enabling reliable capture of sites protected by Cloudflare, PerimeterX, DataDome, and similar anti-bot systems.

### Multi-Layer Stealth (2025-11-09)

- 60+ lines of stealth JavaScript for navigator.webdriver, plugins, permissions API, hardware fingerprint masking ([`66f1128`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/66f11288fd97b97d0d03f4d06acb21eae041013f))
- Changed page load strategy from `networkidle` to `domcontentloaded` to avoid Cloudflare challenge hangs (3-5x faster page loads) ([`66f1128`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/66f11288fd97b97d0d03f4d06acb21eae041013f))
- String interpolation security fix in scroll evaluation ([`66f1128`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/66f11288fd97b97d0d03f4d06acb21eae041013f))
- Visual proof of Cloudflare bypass with finviz.com screenshots in docs ([`77b2e54`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/77b2e54941e2240cbb7043aef6dc4babbc7e9ce5))
- Simplified installation by removing Xvfb dependency ([`1939bf3`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/1939bf382e31db75ddea1140a5be5ffc987a7fb4))

### Browser Profiles (2025-11-08)

- Persistent browser profiles under `CACHE_ROOT/profiles/<id>/storage_state.json` for reusing login/storage state across captures ([`67bad76`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/67bad76e138a3c58407553af6de0a4fae08124aa))
- Profile IDs recorded in manifests, `RunRecord`, and exposed via API/SSE/CLI; profile-aware context creation with automatic slug sanitization ([`67bad76`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/67bad76e138a3c58407553af6de0a4fae08124aa))

---

## Browser UI

An interactive, Chrome-inspired web interface for browsing the web as clean Markdown.

### Full Browser Experience (2025-11-09)

- Complete browser interface at `/browser` with address bar (auto-detects URLs vs search terms), back/forward navigation history, refresh button, and dual rendered/raw Markdown views ([`a63e26c`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/a63e26cb9c2a8b98dac427a9d86428a16f6ceb76))
- Vanilla JavaScript (no framework); Stripe-quality CSS design system with dark mode; marked.js for Markdown rendering; Prism.js for syntax highlighting ([`a63e26c`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/a63e26cb9c2a8b98dac427a9d86428a16f6ceb76))
- Smart caching (1-hour TTL); real-time progress bars during tile processing ([`a63e26c`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/a63e26cb9c2a8b98dac427a9d86428a16f6ceb76))
- Keyboard shortcuts: `Alt+Left/Right` (navigate), `Ctrl+R` (refresh), `Ctrl+U` (toggle view), `Ctrl+L` (focus address bar) ([`a63e26c`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/a63e26cb9c2a8b98dac427a9d86428a16f6ceb76))
- Enhanced Prism syntax highlighting for markdown in Browser UI (bold, italic, lists) ([`777d082`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/777d082040c2ee8927fbcd135ea1d02b0ac50e57))
- Improved syntax highlighting reliability and optimized screenshot file size ([`a9d7c96`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/a9d7c96731c757fbd23f51e1c9b211b4a20ed396))
- Fixed browser CSS gradient rendering ([`12823cb`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/12823cb736bd6d65fe30b6646cfa99f731c83ddb))

---

## Job Dashboard and Event Streaming

The HTMX/Alpine.js web dashboard and SSE/NDJSON real-time event infrastructure.

### Dashboard Foundation (2025-11-07)

- Web UI foundation with SSE streaming and configuration framework ([`0998cdd`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/0998cdd2868e48682f97fa17de6c02916312bd9f))
- FastAPI `/jobs` endpoint with background `JobManager` for async job processing ([`7e571b9`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/7e571b9dc59acdfd4662fd9c53afff324f1da9a1))
- Job orchestration with real API endpoints and enhanced warning system ([`21930f8`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/21930f88c5ddcefc1cb6d659d7be572856b6127d))
- SSE/NDJSON event streaming (`/jobs/{id}/stream`, `/jobs/{id}/events`) ([`1019c41`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/1019c413ba5fdd381d5341042663fc278211d66d), [`481a085`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/481a085f45f2e01064723b13ff840730f439cf03))
- Webhook infrastructure for job lifecycle callbacks ([`badc66e`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/badc66e7a0afa5c6cf2aab7ce05e1df38541650e))
- Warning telemetry, web UI event handling, and OCR tooling ([`5cf0d88`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/5cf0d8820334f40b46f2381214bea7176df155ad))

### HTMX SSE Extension (2025-11-08)

- Replaced custom EventSource JavaScript with declarative HTMX SSE extension (`hx-ext="sse"`, `sse-connect`); JavaScript bridge for `htmx:sseMessage` events ([`2a406ba`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/2a406bad0620f9294b729e3012399066d9d675f0))
- DOM assist events render inline summaries in the Events tab ([`2a406ba`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/2a406bad0620f9294b729e3012399066d9d675f0))
- Health badge and reconnection cues integrated with HTMX lifecycle events ([`2a406ba`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/2a406bad0620f9294b729e3012399066d9d675f0))

### Enhanced Links Tab (2025-11-08)

- `LinkRecord` extended with `rel`, `target`, `kind`, `domain` metadata; domain-grouped display with `(relative)` and `(fragment)` buckets ([`2a406ba`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/2a406bad0620f9294b729e3012399066d9d675f0))
- Coverage badges (DOM vs OCR source with delta warnings), attribute badges (`target="_blank"`, `rel`) ([`2a406ba`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/2a406bad0620f9294b729e3012399066d9d675f0))
- Inline actions: "Open in new job" (triggers immediate capture), "Copy Markdown" (formatted anchor to clipboard), "Mark crawled" (localStorage persistence) ([`2a406ba`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/2a406bad0620f9294b729e3012399066d9d675f0))

---

## CLI (`scripts/mdwb_cli.py`)

The Typer-based command-line interface for programmatic interaction with the capture pipeline.

### Core Commands (2025-11-07)

- `fetch`, `show`, `stream`, `watch`, `events`, `diag`, `warnings`, `dom links`, `resume status`, `demo` subcommands ([`346a1aa`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/346a1aa9aaee25803fd95c862ce5255fccf66459), [`9972f7a`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/9972f7ae0ef3bfab412698d2f68246666c3d9c8b))
- `mdwb diag <job-id>` for detailed diagnostics: CfT/Playwright metadata, capture/OCR/stitch timings, warning summaries, blocklist hits ([`0b391fe`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/0b391fe6a65b9a6e2fd96dc84a040f0475c9eea1))
- `jobs embeddings search` for vector similarity search (inline or file-based vectors, configurable top-k, JSON/table output) ([`0b391fe`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/0b391fe6a65b9a6e2fd96dc84a040f0475c9eea1))
- `jobs ocr-metrics` with batch telemetry display ([`0b391fe`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/0b391fe6a65b9a6e2fd96dc84a040f0475c9eea1))
- `jobs replay manifest` for resubmitting stored manifests via `/replay` ([`67bad76`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/67bad76e138a3c58407553af6de0a4fae08124aa))
- `jobs agents bead-summary` for converting markdown checklists into bead-ready summaries ([`0b391fe`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/0b391fe6a65b9a6e2fd96dc84a040f0475c9eea1))
- `jobs bundle` for downloading tar archives of job artifacts ([`0b391fe`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/0b391fe6a65b9a6e2fd96dc84a040f0475c9eea1))

### Resume Functionality (2025-11-07)

- `fetch --resume` with `done_flags/` tracking for incremental batch processing; skip already-processed URLs automatically ([`9ad7612`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/9ad76125d47e17603d3198700799ad66e567b7f6))
- `resume status` with `--pending`, `--json`, progress percentage and ETA calculations ([`8f0ade2`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/8f0ade287588722c1e5ff71227f09b4f6b64fe18), [`60bf48f`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/60bf48fb3856ae0220d8ec478474f2c25f6d76f5))
- Resume orphan flag detection ([`4ce9e59`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/4ce9e59b5ad5d3462ec0c854cca047cd02980453))

### TOON Format Support (2026-01-25)

- Any `--json`-capable CLI command now also accepts `--format toon` for TOON output (falls back to JSON if `tru` unavailable) ([`d758646`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/d758646703c7ba76fb411b9ddfb6978782537183))

### --stats Flag and Output Format Env Vars (2026-01-28)

- `--stats` flag on `resume_status`, `demo_snapshot`, and `demo_links` showing TOON-vs-JSON savings ([`5d61852`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/5d61852f9e585086dca5a6645a90bc117a7905f0))
- Output format resolution chain: `--format` > `--json` > `MWB_OUTPUT_FORMAT` > `TOON_DEFAULT_FORMAT` > default ([`5d61852`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/5d61852f9e585086dca5a6645a90bc117a7905f0))

### CLI Bug Fixes

- CLI watch hooks in raw mode ([`38e3ed8`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/38e3ed82dc816e2a80d285585e94193da816ea80))
- CLI stream job terminal state handling ([`3106500`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/31065006278df275abcb43fe7f568d5aface2827))
- Format mdwb_cli.py to pass ruff format check ([`40df5f5`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/40df5f5f271a3f0848d23a784120fc84171ddafa))

---

## DOM and Links Pipeline

Extraction of structured link data from DOM snapshots and OCR output.

### DOM Snapshot and Links Extraction (2025-11-07)

- DOM snapshot capture and automated links extraction pipeline; `links.json` with anchors/forms/headings/meta from DOM ([`26675cb`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/26675cb14158317f47caaa2fbe0d9d968a6c4057))
- DOM link extraction (`app/dom_links.py`): blend DOM-extracted links with OCR-derived links; mark deltas between DOM-only and OCR-only sources for comparison ([`0b391fe`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/0b391fe6a65b9a6e2fd96dc84a040f0475c9eea1))
- `mdwb dom links --job-id <id>` renders stored links (anchors/forms/headings/meta) ([`0b391fe`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/0b391fe6a65b9a6e2fd96dc84a040f0475c9eea1))

---

## Agent Automation

Scripts and utilities for downstream LLM workflows consuming captured Markdown.

### Starter Scripts (2025-11-07)

- `scripts/agents/summarize_article.py` -- submit URL or reuse existing job, extract summary ([`9ad7612`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/9ad76125d47e17603d3198700799ad66e567b7f6), [`fc43319`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/fc43319947141939359d5c76cf5a0e1c710e299c))
- `scripts/agents/generate_todos.py` -- extract action items and TODOs from captured content ([`9ad7612`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/9ad76125d47e17603d3198700799ad66e567b7f6), [`fc43319`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/fc43319947141939359d5c76cf5a0e1c710e299c))
- Shared utilities with retry logic, exponential backoff, error handling, validation ([`fc43319`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/fc43319947141939359d5c76cf5a0e1c710e299c))
- All scripts are Typer CLIs accepting `--url`, `--job-id`, `--api-base`, `--json`, `--out` flags ([`fc43319`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/fc43319947141939359d5c76cf5a0e1c710e299c))

### Semantic Post-Processing (2025-11-09)

- Optional LLM-based Markdown refinement module (`app/semantic_post.py`): async HTTP client, configurable endpoint/model/timeout, telemetry (latency, token usage, delta chars), graceful fallback to original Markdown ([`9340fb9`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/9340fb951767e6cfcb2ec3c886016923dce72a06))

---

## Web Crawler

Depth-1 web crawling for link expansion and site capture.

### Crawler Implementation (2025-11-09)

- `app/crawler.py` (431 lines): `CrawlOrchestrator`, `RobotsChecker`, `CrawlConfig`, `CrawlState` ([`49e6466`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/49e6466ab8dba940dcfa4b290a0faa8fc7307fcc))
- Async implementation with robots.txt compliance, domain allowlisting, configurable crawl delay (default 1000ms), depth tracking, `capture_fn` callback integration ([`49e6466`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/49e6466ab8dba940dcfa4b290a0faa8fc7307fcc))

---

## Server and Production Infrastructure

Server runtime, auth, rate limiting, deployment, and Kubernetes support.

### FastAPI Server (2025-11-07)

- FastAPI application with REST API endpoints, background `JobManager`, SSE/NDJSON event feeds ([`7e571b9`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/7e571b9dc59acdfd4662fd9c53afff324f1da9a1))
- Blocklist system for domains and URL patterns ([`bee427a`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/bee427a98ea9145b805d481cfcdd14bc87dd8c6b))

### Granian ASGI Server (2025-11-08)

- `scripts/run_server.py` with `SERVER_IMPL` environment toggle (uvicorn default, Granian optional); `RunRecord` persists `server_runtime` in SQLite; manifests record `environment.server_runtime` ([`2a406ba`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/2a406bad0620f9294b729e3012399066d9d675f0))

### Production Auth, Rate Limiting, and Job Queue (2025-11-09)

- API key middleware for authentication, rate limiting, background job queue ([`687054e`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/687054e6867d63f84a56bfced7b13982927c9901))
- Hardened production auth with job watchdog for stuck jobs ([`883a96f`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/883a96f2ab9fc5443fe7014fef495aace9f71705))

### Database Performance (2025-11-09)

- Connection pooling via singleton `get_store()` pattern (eliminates per-request engine creation) ([`5ede8f9`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/5ede8f93504d24faaa76da354163a75bb0c8ec48))
- Throttled timestamp updates reducing write contention ([`5ede8f9`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/5ede8f93504d24faaa76da354163a75bb0c8ec48))
- Thread safety for `Store` singleton and datetime timezone comparison fix ([`3c3a619`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/3c3a619c655baa7ff81817cd12fd1c93d50d559f))
- Thread safety for rate limiter; division by zero prevention ([`c745d27`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/c745d2780fcf3e00b359ff9b15f80bb7f7d5c046))
- SQL correctness fixes, dead code removal ([`ec565a1`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/ec565a13141d8b0ac495984ec79cc174b9d84b87))

### Kubernetes and Deployment (2025-11-09)

- Kubernetes manifests and hardened installer with safety checks ([`dde5c06`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/dde5c06caf46ea24e8ad28331e485060513bce44))
- Production deployment documentation (DEPLOYMENT.md) covering Docker, Docker Compose, Kubernetes, scaling guidance (small/medium/large), SSL/TLS, monitoring, and security best practices ([`eeed9cb`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/eeed9cbcf36cce824ed3357c48937c0b266796dc))
- Complete cache implementation with API docs and local OCR infrastructure ([`2932a98`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/2932a989332b42443c77edbe5d3f78a534b12336))

---

## Security

Input validation, XSS prevention, injection hardening.

### Fixes (2025-11-09)

- Comprehensive input validation and additional XSS protections ([`2889e88`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/2889e8806abe10ed93503f6acc6c0f75cdb84f51))
- Prevent shell injection in CLI hooks ([`12823cb`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/12823cb736bd6d65fe30b6646cfa99f731c83ddb))
- Prevent XSS in seam marker rendering ([`3ef4854`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/3ef485402f9b35f0435fb7a97c22cbebf0dcc7e7))
- SQL injection prevention in `app/store.py` via column name regex validation and type whitelisting ([`a63e26c`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/a63e26cb9c2a8b98dac427a9d86428a16f6ceb76))
- URL validation error handling and iterator safety ([`23cf577`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/23cf577a9834217278a4ae2201833599d0fbe190))

---

## Installer

The one-command `install.sh` for automated setup.

### Initial Installer (2025-11-09)

- All-in-one `install.sh` (460 lines): multi-OS support (Debian/Ubuntu, RHEL/CentOS, Arch Linux, macOS), auto-installs uv/libvips/Playwright, creates `.env` from template, runs validation tests, generates launcher script (`./mdwb`) ([`9340fb9`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/9340fb951767e6cfcb2ec3c886016923dce72a06))
- Options: `--yes`/`-y` (non-interactive), `--dir=PATH`, `--no-deps`, `--no-browsers`, `--ocr-key=KEY` ([`9340fb9`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/9340fb951767e6cfcb2ec3c886016923dce72a06))
- Critical fix: install Chrome for Testing (`--channel=cft`) instead of regular Chromium ([`687054e`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/687054e6867d63f84a56bfced7b13982927c9901))

### --easy-mode Alias (2026-02-22)

- `--easy-mode` as alias for `--yes`, enabling the ACFS update orchestrator to call all managed tools uniformly; fixes [#9](https://github.com/Dicklesworthstone/markdown_web_browser/issues/9) ([`9603167`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/960316733b5ec73a2acd75c18c4d04f5a384d0fd))
- Fix hardcoded `anthropics` GitHub org URL; fixes [#10](https://github.com/Dicklesworthstone/markdown_web_browser/issues/10) ([`6914f84`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/6914f84a28e7e0f1d14035790c69b26cd58104ea))

### Playwright 1.57+ Compatibility (2026-02-25)

- Resolve three `install.sh` bugs: uv PATH (uv 0.10+ uses `~/.local/bin`), removed `--channel=cft` flag (incompatible with Playwright 1.57+), added `__main__` guard to `scripts/mdwb_cli.py` so launcher actually runs; closes [#12](https://github.com/Dicklesworthstone/markdown_web_browser/issues/12) ([`e6b098e`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/e6b098e35cf0a3ecf0b81611e5d5327eb015cc55))
- Replace "Chrome for Testing" / "CfT" terminology in installer messages with "Playwright Chromium" for clarity ([`3e8d71e`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/3e8d71e786d87bdd37aeeb6d46d04c2e3a37f48b))

### Documentation Fixes

- Correct install script URLs in README; fixes [#6](https://github.com/Dicklesworthstone/markdown_web_browser/issues/6) ([`aec0491`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/aec04918f35dfd9fe1af457e64061bd60dc4a10a))

---

## Observability and SLO Tracking

Prometheus metrics, SLO computation, smoke tests, and operational tooling.

### Prometheus Metrics (2025-11-07 -- 2025-11-08)

- Prometheus metrics for capture/OCR/stitch durations, warning/blocklist counts, job completions, SSE heartbeats via `prometheus-fastapi-instrumentator` ([`77cedfd`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/77cedfd2df4ae621ad14f627105ee632fea92d12))
- `scripts/check_metrics.py` for Prometheus endpoint validation with `--api-base`, `--exporter-url`, `--json`, `--check-weekly` options ([`0b391fe`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/0b391fe6a65b9a6e2fd96dc84a040f0475c9eea1))
- Prometheus metrics for DOM assist density ([`d3ca56f`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/d3ca56fab9b95460b213f2057d58f22fc1ade5eb))

### SLO Computation (2025-11-08)

- SLO tracking, DOM assist summaries, and seam marker persistence ([`af1b968`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/af1b968a4401d661ffb1b7ba9a3746de3fa48f6e))
- SLO computation pipeline consuming manifest indexes and benchmark budgets; JSON report and optional Prometheus textfile metrics output (`scripts/compute_slo.py`) ([`f64876b`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/f64876b125c47a59cc01670ba9a2c5d3a3b513ac))
- SLO validation in metrics checks ([`4ce9e59`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/4ce9e59b5ad5d3462ec0c854cca047cd02980453))

### Smoke Test Runner (2025-11-07 -- 2025-11-08)

- Smoke test automation framework (`scripts/run_smoke.py`, `scripts/smoke_runner.py`) with SLO computation ([`77cedfd`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/77cedfd2df4ae621ad14f627105ee632fea92d12))
- `scripts/show_latest_smoke.py` for quick pointers to latest smoke outputs, including `--weekly` view with seam marker percentiles and capture/OCR SLO status ([`0b391fe`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/0b391fe6a65b9a6e2fd96dc84a040f0475c9eea1))
- `scripts/update_smoke_pointers.py` for refreshing smoke dashboards with `--root`, `--weekly-source`, `--no-compute-slo`, `--budget-file` options ([`0b391fe`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/0b391fe6a65b9a6e2fd96dc84a040f0475c9eea1))
- Comprehensive project gap analysis and enhanced smoke test SLO tracking ([`5939591`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/5939591d44639407cfe3ec9950bfeaf76c83997c))

### Warning Telemetry (2025-11-07)

- `ops/warnings.jsonl` structured warning log for capture/blocklist incidents ([`5cf0d88`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/5cf0d8820334f40b46f2381214bea7176df155ad))
- `mdwb warnings --count N` to tail warning log via CLI ([`77cedfd`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/77cedfd2df4ae621ad14f627105ee632fea92d12))
- Empty pointer validation and seam marker telemetry documentation ([`d0caa24`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/d0caa2490cb7c8241db98497763663f4e8e78ae7))

---

## Testing Infrastructure

Test suites, frameworks, and quality gates.

### Test Suites (2025-11-07 -- 2025-11-09)

- Three-tiered integration testing: unit, integration, e2e ([`5637023`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/56370230e3dfc3f8dd8eb830026642350b0684cc))
- Test modules: `test_e2e_cli.py`, `test_mdwb_cli_events.py`, `test_check_metrics.py`, `test_store_manifest.py`, `test_manifest_contract.py`, `test_agent_scripts.py`, `test_dom_links.py`, `test_mdwb_cli_diag.py`, `test_mdwb_cli_embeddings.py`, `test_mdwb_cli_ocr.py`, `test_api_replay.py`, `test_capture_sweeps.py` ([`fc43319`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/fc43319947141939359d5c76cf5a0e1c710e299c), [`0b391fe`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/0b391fe6a65b9a6e2fd96dc84a040f0475c9eea1), [`67bad76`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/67bad76e138a3c58407553af6de0a4fae08124aa))
- Pytest summary reporting tool generating structured JSON summaries with JUnit XML reports ([`fc43319`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/fc43319947141939359d5c76cf5a0e1c710e299c))
- Playwright smoke tests (`playwright/smoke_capture.spec.ts`) with shared config ([`67bad76`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/67bad76e138a3c58407553af6de0a4fae08124aa))
- Validation test suite for installer: basic Playwright capture, viewport sweep, pyvips-independent browser tests ([`9340fb9`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/9340fb951767e6cfcb2ec3c886016923dce72a06))

### Quality Gates (`scripts/run_checks.sh`)

- Wraps `ruff check`, `ty check`, pytest, and Playwright test sequence ([`67bad76`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/67bad76e138a3c58407553af6de0a4fae08124aa))
- `MDWB_CHECK_METRICS=1` to include Prometheus health check ([`0b391fe`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/0b391fe6a65b9a6e2fd96dc84a040f0475c9eea1))
- `MDWB_RUN_E2E=1`, `MDWB_RUN_E2E_RICH=1`, `MDWB_RUN_E2E_GENERATED=1` toggles for different E2E tiers ([`fc43319`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/fc43319947141939359d5c76cf5a0e1c710e299c))
- `SKIP_LIBVIPS_CHECK=1` for minimal containers without libvips ([`0b391fe`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/0b391fe6a65b9a6e2fd96dc84a040f0475c9eea1))

### Test Fixes (2026-01-24)

- Resolve `ty` type checker and `ruff` lint errors ([`66b437c`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/66b437cb94310aa739250f3353f3b26e222f37f0))
- Fix CI test failures for capture sweeps and stitch ([`5d5a8af`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/5d5a8afa3cdbcad347e0dcf9685f98fd8224511b))
- Update browser capture and pyvips tests ([`f9b088d`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/f9b088d20a1f2eb95377c84501607388e3f267cf))

---

## CI/CD

GitHub Actions workflows, Dependabot, and release automation.

### Comprehensive CI Pipelines (2026-01-17)

- **CI workflow** (`ci.yml`): ruff check/format, `ty` type checker, pytest, Playwright tests, Docker build; concurrency control and uv dependency caching ([`c8fa588`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/c8fa5881d289f573d48bbed687a31584cb79db03))
- **Release workflow** (`release.yml`): multi-platform Docker images (amd64/arm64) to GHCR on version tags; auto-generated changelog ([`c8fa588`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/c8fa5881d289f573d48bbed687a31584cb79db03))
- **Dependabot** config for Python, GH Actions, and Docker with grouped minor/patch updates ([`c8fa588`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/c8fa5881d289f573d48bbed687a31584cb79db03))
- Improved nightly smoke workflow with uv caching, 60-min timeout, artifact retention, failure log upload ([`c8fa588`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/c8fa5881d289f573d48bbed687a31584cb79db03))

### ACFS Notification Workflows (2026-01-27)

- CI workflow to notify ACFS lesson registry on installer changes ([`77dcd30`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/77dcd301bd8a4d3cec9333614e4b0c7eefb89b0a))
- CI workflow for ACFS lesson registry sync ([`931edf6`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/931edf6cc1f83db4b5eb45a4e416fcd71249b7f8))

### Dependency Updates

- Bump GH Actions versions across all workflows ([`0cec4ff`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/0cec4ff7226de91cf27f6c71cb38fd7ae247d600))
- Bump the actions group with 9 updates ([`91eadaf`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/91eadaffb9b2a052c9e32a92b37bbb6633db5578))
- Bump the actions group with 4 updates ([`3b925f2`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/3b925f2db319dda611a55d7cff27974bc729c615), [`eeb2afd`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/eeb2afdea8235e72c9e7351af6714ec9c189cdf0))
- Bump the actions group with 3 updates ([`7eea2b4`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/7eea2b4f21fc7edea835c1bbb63a3bb2e01e6dab))
- Bump Python Docker base from 3.13-slim to 3.14-slim ([`894f80e`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/894f80eae1639fdecf03fd8c5c098933328191ab))
- Update Python dependencies to latest stable versions ([`842e6e2`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/842e6e29dd016d7beeb1af2b5640e33ccc84727d))
- Add missing required env vars to nightly smoke workflow ([`06e9d5d`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/06e9d5dc8b6903026c14e895d27da3ca277bf6e0))

---

## Playwright Configuration

Shared browser configuration for deterministic captures across the project.

### Config File (2025-11-08)

- `playwright.config.mjs` with environment-based configuration: shared viewport 1280x2000, deviceScaleFactor=2, colorScheme="light", reduced motion, caret hiding for stable screenshots ([`67bad76`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/67bad76e138a3c58407553af6de0a4fae08124aa))
- CDP/BiDi transport selection via `PLAYWRIGHT_TRANSPORT`; screenshot masking selectors via `PLAYWRIGHT_SCREENSHOT_MASKS`; channel fallback (`PLAYWRIGHT_CHANNEL`) ([`67bad76`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/67bad76e138a3c58407553af6de0a4fae08124aa))

---

## Licensing and Project Metadata

### License (2025-11-09 -- 2026-02-21)

- Add MIT License ([`be23e85`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/be23e85617f7f60aef81f6d315ef12f996a02d6b))
- Restore MIT LICENSE file ([`51c3a59`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/51c3a59ba9a56a5e279554dc18b9df3fc2e42f4d))
- Update license to MIT with OpenAI/Anthropic Rider ([`7b25d36`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/7b25d36620e7b72c260cad70c1df7947a29167fe))

### Branding

- GitHub social preview image (1280x640) ([`d7773ec`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/d7773ec9719c21aeda1b97872886b51f2311fb5c))

---

## Documentation

### README and Guides

- Initial README with architecture overview, CLI cheatsheet, configuration docs ([`7e571b9`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/7e571b9dc59acdfd4662fd9c53afff324f1da9a1))
- Updated README example to use Hacker News with actual screenshot ([`41ca91a`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/41ca91a27a32078f17bfc68a45d8821abf494e8d))
- Visual proof of Cloudflare bypass with finviz.com screenshots ([`77b2e54`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/77b2e54941e2240cbb7043aef6dc4babbc7e9ce5))
- Comprehensive gallery documentation (`docs/gallery.md`) ([`b501e66`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/b501e663c361d0c96b00ef2720c7f4dcef0feb4a))
- Production deployment documentation (DEPLOYMENT.md) ([`eeed9cb`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/eeed9cbcf36cce824ed3357c48937c0b266796dc))
- Replaced outdated planning documents with comprehensive project status audit ([`3703e6b`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/3703e6bd21fbfbbc62bb1a563a04eb83bcf0ace6))
- Correct install script URLs in README; fixes [#6](https://github.com/Dicklesworthstone/markdown_web_browser/issues/6) ([`aec0491`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/aec04918f35dfd9fe1af457e64061bd60dc4a10a))

### Operations Docs

- Operations documentation updates (`docs/ops.md`, `docs/config.md`) ([`dd75abe`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/dd75abeac52736e1b8c377a9ea0b16f552e1f700), [`653fc17`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/653fc1742bfe3b7f42e089d763c9d7c08a929ddd))
- Deduplication strategy documentation with production readiness assessment ([`891cdec`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/891cdec04581ec77dbceb5119ab8eafd6258166a), [`bb0c253`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/bb0c2537bdf1af9669edea61a35ce876cb56daa0))
- AGENTS.md updates ([`bf8cfc8`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/bf8cfc83aaab518d13b8a13c0fce8f9e72dad632), [`b71f926`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/b71f9268b31383390e35a1a0820551bbbd5fba2e), [`f2e432e`](https://github.com/Dicklesworthstone/markdown_web_browser/commit/f2e432e68c6c3ef64cff779a32853fe09086eed6))

---

## How to Read This Changelog

- **Commit links**: Every backtick-quoted hash links to `https://github.com/Dicklesworthstone/markdown_web_browser/commit/<full-sha>`.
- **Issue links**: `#N` references link to `https://github.com/Dicklesworthstone/markdown_web_browser/issues/N`.
- **No tags or releases exist** in this repository as of 2026-03-21. All history is on the `main` branch.
- **Module paths**: `app/` is the FastAPI application, `scripts/` contains the CLI and ops tooling, `web/` has the frontend, `tests/` has the test suites.
