---
title: Use the web app
description: Start the web app, add a repository, write briefs, and use tours, the map, the drift page and settings.
sidebar:
  order: 1
---

The web app shows every answer as a **brief**: each claim sits in a numbered row beside the
lines of code it cites, with the result of its check. It also has code tours, a call and module
map, the documentation drift report and your settings. It runs in the same process as the API,
on one port.

## Start the server

```sh
glowfin serve
```

Then open [http://localhost:8000](http://localhost:8000) in your browser. The command doesn't
open a browser for you.

| Option | What it does | Default |
|---|---|---|
| `--port`, `-p` | Port to listen on. | `8000` |
| `--host` | Address to listen on. | `127.0.0.1` |

On the first start, `glowfin serve` downloads the local models it needs (about 1 GB) before the
server comes up. After that it starts without the network and loads the search models in the
background.

While the server runs, `glowfin ask` in a terminal answers through it, so the models don't load
twice. The server only accepts requests from this computer by default. To use it from other
machines, read [Expose the server safely](/docs/guides/exposing-the-server/) first.

:::note
If `glowfin doctor` says "The web app isn't built in this install, so glowfin serve only
offers the API", you are running from a source checkout. Run `scripts/build.sh` once to build
the app into the package.
:::

## First run

With no repository yet, the app opens a **Welcome to Glowfin** page with three steps. Each one
shows a tick when it is done, and the first unfinished one is open.

1. **Choose a language model.** Pick a provider and a model, and paste an API key. Groq and
   Google Gemini have free tiers; Ollama runs on your computer and needs no key. See
   [Choosing a language model](/docs/getting-started/models/).
2. **Download the local models.** Search, ranking and answer checking run on your computer.
   The models are about 1 GB and download once.
3. **Add a repository.** See the next section.

You can open the same page later from **Settings**, with **Open the setup guide**.

## Add and index a repository

Open **Add a repository** from the repository menu in the top bar, from the **Repositories**
page, or from the command bar. Choose where the code is:

- **Folder on this computer.** Enter the **Path to the folder**. The folder is read in place and
  nothing is copied. Files matched by `.glowfinignore` are skipped (see
  [Ignore files and folders](/docs/guides/ignore-files/)). The optional **Version** field takes
  a tag, branch or commit, to index that version instead of the working tree (see
  [Ask about an older version](/docs/guides/older-versions/)).
- **Git URL to clone.** Enter the **Clone URL**. Glowfin clones it into its data folder. Only
  `https://`, `ssh://` and `git@host:path` URLs are accepted.

**Name** is optional; it defaults to the folder or repository name. Press **Add and index**.

The app moves to the repository and shows **Indexing** with the current step, a progress bar
and the time left. Adding a folder that is already indexed indexes it again in place, keeping
its briefs and drift history.

You can write briefs as soon as indexing finishes. Search by meaning (the embeddings) may still
be filling in: a notice above the briefs says "Adding search by meaning" with a percentage.
Until it is done, briefs find code by its words and names. If an earlier run stopped before it
finished, the notice offers **Finish indexing**.

### The Repositories page

Open it with **Manage repositories** in the repository menu, or press `g` then `r`. Each
repository shows a status dot (green when ready, amber while indexing, red on error), its
folder or URL, the number of files and code sections, its languages, the indexed commit and
when it was indexed. Its menu (the three dots) has:

- **Check the docs**: opens the drift page.
- **Index again**: re-reads only the files that changed. For a cloned URL this re-reads the
  clone as it is; `glowfin index <url>` in a terminal pulls the latest commits first.
- **Remove**: deletes the index, briefs and drift reports from Glowfin, and any clone or
  snapshot Glowfin made. A folder of yours is not touched.

## Ask a question

Each repository opens on **New brief**: "What do you want to know about *name*?". Choose what
to do:

- **Ask a question**, then **Write the brief**.
- **Check a statement**, then **Check it** (see [Check a statement](#check-a-statement)).
- **Tour a feature**, then **Start the tour** (opens [Tours](#tours)).

Enter sends, Shift Enter starts a new line. Under the box:

- **Focus on a definition**: type part of a name and pick a function, method or class. The
  answer is built around that definition and its callers and callees.
- **Deep search**: searches wider and reads about twice as much code, for about twice the
  tokens. The setting is remembered in your browser.
- The model name links to the model settings.

**Starting points from this code** lists questions drawn from the repository itself. **Get
oriented** asks for what the project does, how it is organised and where to start reading. The
side column shows the indexed commit, file counts, languages, links to **Map the code** and
**Doc drift**, your recent briefs, and today's token use.

### The command bar

Press Ctrl K (⌘K on a Mac) anywhere, or click the search box in the top bar. Type a question and
press Enter to write a brief. The bar also offers:

- **Check this statement against the code**, when the text has three or more words.
- **Tour:** the text, to start a tour.
- **Definitions** and **Files** whose names match, which open in the code drawer.
- **Briefs** that mention the text, or **Recent briefs** when the box is empty.
- **Go to**: New brief, Tours, Map the code, Doc drift, All briefs, Repositories, Add a
  repository, Settings, Keyboard shortcuts.

When the text is exactly a definition name or the end of a file path, the jumps come first.

## Read a brief

A brief starts with a line saying when it was asked and the commit it was answered from, then
the question as its title.

The **summary strip** shows progress while the answer is written ("Searching the code",
"Writing the answer", "Checking the answer against the code") with a **Stop** button. When it is
done, it shows:

- the verdict in words, for example "3 claims, 2 verified, 1 partly supported";
- how many excerpts were read, from how many files;
- "N sentences set aside" when some sentences' citations didn't hold up (they are left out,
  never shown unchecked);
- **Deep search** when it was on;
- the tokens used, or **Saved answer, no tokens** when the same question about the same code
  was answered before;
- the time it took.

### Claims and their code

Each claim is a numbered row. The claim is on the left, under the heading **What the code says**;
the code it cites is on the right, under **Where it says it** (stacked on narrow screens). The
claim you are on has its number and cited lines in yellow.

Under each claim is its check:

| Label | Meaning |
|---|---|
| **Verified** | The cited lines support this sentence. |
| **Partly supported** | The cited lines only partly support it: read them before relying on it. |
| **Not confirmed** | The checker couldn't confirm it from its cited lines: read them before relying on it. |
| **Citation checked** | The citation was checked; the support score is still being computed. |

Hover a label to see the support score. What the labels and score mean is explained in
[How answers are checked](/docs/concepts/answers/).

Each cited block shows the file, the line range and the definition it sits in, one line of
context around the cited lines, and:

- **Open in editor**: opens the lines in the editor chosen in Settings.
- The link icon: a permalink to these lines at the indexed commit, when the repository's
  `origin` remote is a web host such as GitHub, GitLab or Bitbucket.
- The expand icon: opens the code drawer.

Up to two sources show per claim; **Show N more sources** reveals the rest. Ranges longer than
20 lines fold, with **Show N more lines**.

### The code drawer

The drawer slides in from the right with the cited lines highlighted in their file. Its title
reads "Citation 2 of 5" and `[` and `]` move between all the citations of the answer. It has
**Open in editor**, **Permalink**, a **Cited for** note listing the claims that cite these lines,
and two buttons:

- **Ask about** the definition shown: opens a new brief focused on it.
- **Call flow**: opens the [Map](#map) at that definition.

Press Esc or click outside it to close it. The drawer also opens from tour stops, map boxes,
drift findings and the command bar.

### When the code doesn't say

- **Not in the code read:** notes say what the excerpts didn't show. **Search deeper** asks
  again with Deep search.
- **Not found in this codebase** means no code that answers the question came up. Glowfin
  doesn't answer from the model's memory. Try the names the code uses, or press **Search
  wider**.
- **No answer could be verified** means every draft cited lines that didn't hold up, so nothing
  is shown.

Other problems (a missing API key, a used-up budget, rate limits, an index that needs
rebuilding) appear in the brief with a button to fix them. See
[Troubleshooting](/docs/guides/troubleshooting/).

## Keep digging

Below the last answer, **Keep digging** takes a follow-up. Follow-ups know what was asked
before, and each one appears as a new section with its own heading. Press `/` to jump to the box.
You can switch it to **Check** a statement instead. Under it:

- **Call flow of** *name*: the map for a definition the answer cited.
- **Tour this in reading order**: a tour on the brief's question.
- **Check a statement about this**.

**Answer again** under the last answer asks the model again, skipping the saved answer.

### Rate answers

Each finished answer has **Useful?** with a thumbs up and a thumbs down. Click again to clear a
rating. Ratings are saved with the brief. `glowfin eval` uses the answers you rated useful to
check that their code is still found after an upgrade or a settings change, with no tokens. See
[Build your own benchmark](/docs/guides/personal-benchmark/).

## Check a statement

Paste a sentence from the docs, a pull request or a chat answer and choose **Check a
statement**. The result sits beside the code that decides it:

- **Supported by the code**
- **Contradicted by the code**
- **Names something the code doesn't have**
- **Not settled by the code**

When no code in the index speaks to the statement, the result says so. `glowfin check` does the
same in a terminal.

## Briefs, tabs and history

Open briefs appear as tabs under the top bar, per repository. A brief still being written shows
a spinner. Close a tab with its × or a middle click. **New brief** sits at the end of the tabs.
Alt ← and Alt → move between tabs. Up to 12 tabs are kept in your browser.

The brief's header has **Copy as Markdown** (citations linked to the code) and a menu with
**Rename**, **Download as Markdown** and **Delete**.

**All briefs** (the history icon at the right of the tabs, or `g` then `h`) lists every brief
about the repository, newest first and grouped by day. Search covers titles and answers. Each
brief's menu has **Rename**, **Export as Markdown** and **Delete**.

Briefs are saved on this computer, in Glowfin's data folder. Questions asked with
`glowfin ask`, `glowfin chat` and `glowfin explain` appear here too.

## Tours

**Tours** (`g` then `t`) walks through a feature in reading order. Name a feature or a flow and
press **Start the tour**. Glowfin finds the code behind it and lays out the stops to read. Each
stop shows the definition's name and kind, a short note checked against its lines (**Verified**
or "Partly supported: read the code"), and its code beside it. Citations in a note highlight
their lines.

The summary shows the number of stops and how many note sentences were verified. A tour costs
one model call and is saved, so opening it again shows **Saved tour, no tokens**. Topics you
toured appear under **Recent:**.

Download a tour with **CodeTour** (a `.tour` file for VS Code's CodeTour extension; put it in
the repository's `.tours` folder) or **Markdown**. `j` and `k` move between stops. More in
[Tours and diagrams](/docs/guides/tours-and-diagrams/).

## Map

**Map** (`g` then `m`) draws diagrams from the index, with no language model:

- **Module map**: the most central files and how they depend on each other. Thicker arrows
  carry more calls.
- **Call flow**: what calls a function or method and what it calls, two levels deep. Press
  **Choose a definition** to pick one. The legend shows **Calls it**, **This definition** and
  **What it calls**.

Click a box (or focus it and press Enter) to open its code in the drawer, with what it uses and
what uses it. The buttons at the bottom right zoom out, fit the diagram to the window and zoom
in. **Copy as Mermaid** copies the diagram as Mermaid, which GitHub renders in Markdown. **Back
to the module map** leaves a call flow.

## Doc drift

**Doc drift** (`g` then `d`) shows where the documentation and the code disagree. The number of
open findings appears next to it in the top bar.

The first time, press **Check the docs**. The checks that need no language model (names, flags,
paths, defaults) finish first and their findings appear right away; then the language model
checks selected statements. **Stop** ends the run. **Check again** runs it later.

The summary strip says how many findings need a look and how sure they are, how many
statements were checked, which kinds of docs were not checked, and the tokens used. Findings sit
in tabs:

- **Needs attention**: out of date or contradicted, most certain first.
- **Not settled**: statements the code doesn't decide.
- **Supported**: statements the code confirms.
- **Dismissed**: findings you dismissed (shown only when there are some).

Filter by check (**All checks**, **Names**, **Values**, **Statements**) and by documentation file.

Each finding has **What the docs say** on the left: the status (**Out of date**, **Contradicted
by the code**, **Contradicted by another page**, **Not settled**, **Supported**), how sure it is (**Certain**, **Likely**,
**Possible**; hover for what each means), which check decided it, the doc file and line, the
quoted text and the reason. When the fix is certain, a small diff shows the edit with **Copy the
fixed line**. **What the code says** is on the right: the code that settles it, or for a name the
code dropped, the commit that removed it and where the name was right before that commit.

**Dismiss** hides a finding from this and later reports on this computer; **Restore** brings it
back. To dismiss a finding for everyone, add its ID to `[drift.dismissed]` in `.glowfin.toml`;
such findings show "Dismissed in .glowfin.toml". Less certain findings (names the project only
used, not defined) stay folded under **Show N less certain findings**. `j` and `k` move between
findings.

What the checks do is explained in [Documentation drift](/docs/concepts/drift/); reports,
baselines and dismissals are in [Drift reports](/docs/guides/drift-reports/).

## Settings

**Settings** (the gear, or `g` then `s`) has these sections:

- **Language model**: the **Provider** (Groq, Google Gemini, Anthropic, OpenAI, Ollama or
  **Other server** for any OpenAI-compatible endpoint), the **Model**, the **Endpoint** for other
  servers, and the **API key**. A key is saved only on this computer, in a file only you can
  read, and never shown again.
- **Usage today**: tokens per model (calls, prompt, cached, answer) and the **Daily token
  budget**. Glowfin stops calling the model once today's use reaches the budget; empty means no
  limit. See [Stay within free-tier limits](/docs/guides/free-tier/).
- **Editor**: **Open cited code in** VS Code, Cursor, Windsurf, Zed, IntelliJ IDEA, PyCharm,
  Sublime Text, or nowhere.
- **Local models**: whether each model is downloaded, with **Download the models**.
- **Where settings are kept**: the paths of `config.toml` and `credentials.env`.

Settings are written to the same files as `glowfin config`. A setting fixed by an environment
variable or by the project's `.glowfin.toml` is shown read-only with what sets it. See
[Configuration](/docs/reference/configuration/).

## Keyboard shortcuts

Press `?` to see these in the app. Letter shortcuts are ignored while you type in a field or a
dialog is open. Sequences such as `g b` mean: press `g`, then `b`.

| Keys | Where | Action |
|---|---|---|
| Ctrl K (⌘K) | Everywhere | Open or close the command bar |
| Ctrl Shift O (⌘⇧O) | Everywhere | New brief |
| `g` `b` / `t` / `m` / `d` | Everywhere | Briefs, Tours, Map, Doc drift |
| `g` `h` | Everywhere | All briefs |
| `g` `s` / `r` | Everywhere | Settings, Repositories |
| `?` | Everywhere | Keyboard shortcuts |
| `j` / `k` | Brief, tour, drift page | Next and previous claim, stop or finding |
| `o` | Brief | Open the current claim's code in the drawer |
| `e` | Brief | Open the current claim's code in your editor |
| `/` | Brief | Write a follow-up |
| Esc | Brief | Stop the answer being written |
| Alt ← / Alt → | Brief | Previous and next tab |
| `[` / `]` | Code drawer | Previous and next span |
| Esc | Code drawer | Close |
