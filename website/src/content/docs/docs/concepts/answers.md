---
title: Citations and verification
description: Understand how every sentence of an answer is tied to lines of code and checked, what the labels and grounding score mean, and why sentences are left out.
sidebar:
  order: 4
---

Glowfin shows a sentence only after checking it against the code it cites. This page explains
those checks: how citations become file and line spans, why some sentences are left out, what
the labels and the grounding score mean, and which settings change them. Knowing this tells you
how far to trust an answer and where to look when you don't.

## What the model is asked to do

The language model sees only the excerpts that [retrieval](/docs/concepts/retrieval/) chose,
each with line numbers under a short id (`C1`, `C2`, and so on), and the question. Its
instructions are strict:

- State only what the excerpts show, never what it remembers about this or any other project.
- End every sentence with a citation of the excerpt and lines behind it: `[C2:41-44]` means
  lines 41 to 44 of excerpt C2. Cite the fewest lines that support the sentence.
- Answer in 2 to 6 sentences of plain prose, in the language of the question.
- Only if no excerpt shows any of the code the question names or describes, reply with a fixed
  "not found" marker and name up to three things to look for. A question about speed, memory, a
  design reason or a change to make is never a reason to reply "not found" when its code is
  shown.
- If they hold that code but not everything the question asks, answer from what the code shows
  and end with one sentence starting "Not shown:" that says which part they don't show. A
  question asking why, how safe or how fast is answered with what the code does that bears on
  it, even when no comment states the reason.

The model cites excerpt ids rather than file paths: that takes fewer output tokens, and the
model can't invent a path. The instructions are identical for every question, so providers with
prompt caching serve them from their cache.

Instructions are not guarantees, so everything below is checked in code, sentence by sentence,
as the answer streams.

## From excerpt ids to file and line spans

Each citation is rewritten as a `[path:start-end]` span before the sentence is checked:

- **Clamped.** Line numbers are limited to the excerpt the citation names, so a citation can
  only point at lines that were shown.
- **Narrowed.** A citation of a whole excerpt (`[C2]`) or of more than 12 lines is narrowed to
  the lines holding the identifiers the sentence names, or its distinctive words when it names
  none. A citation then points at the few lines that matter, not at a whole function.
- **Repaired.** Some models drop the excerpt id (`[C155-160]`); such a citation counts when
  exactly one excerpt holds those lines. A sentence with no citation at all gets one when every
  identifier it names appears in one excerpt, within 12 lines, and in no other.

A citation of an excerpt id that wasn't shown is removed.

## Why a sentence is left out

A complete sentence is released as soon as it passes all of these checks:

1. **It has a citation**, after the repairs above.
2. **The cited file exists in the repository.** The file is opened on disk; a path that leads
   outside the repository is never read.
3. **The cited lines exist in that file.**
4. **The cited lines were shown to the model.** A citation of lines the model never saw can't
   be evidence for anything it wrote.
5. **It names no code the model wasn't shown.** A name shaped like an identifier (with an
   underscore or an inner capital letter, such as `max_retries` or `parseConfig`) that appears in
   none of the excerpts can only have come from the model's memory.

A sentence that fails is left out, with its reason, and the rest of the answer goes on. The web
app shows how many sentences were left out, and the API's `done` event counts them in
`dropped_sentences`. A left-out sentence is never shown unchecked.

Sentence boundaries are found with code in mind: a full stop ends a sentence only when
whitespace follows it, so `validator.py`, `os.path` or `0.5` never split one. Short lead-ins
("Here is how:") and fragments of fewer than three words claim nothing, so they are not shown.

**Regeneration.** Only when no sentence of an answer passes is the answer written again, with the
reasons as feedback (a missing citation, lines that weren't shown, and so on). This happens at most `max_retries` times (2 by default). If no attempt produces a sentence that
passes, the result is an error (`validation_failed`) with the first reason, not an unchecked
answer. Fixing citations locally, and dropping single sentences, replaces most of the full
regenerations that would otherwise resend the whole prompt.

## "Not shown" notes

When the excerpts answer only part of a question, the answer ends with a note such as "Not
shown: how the number of shards changes while running." The note makes no claim about the code,
so it carries no citation and isn't scored. It is held back until the answer's claims are done
and shown apart from them (in the web app under "Not in the code read", with a **Search
deeper** button).

A note is kept only when it names something the question asked. Notes like "Not shown: the exact
implementation details of `helper`" are true of every answer and are dropped. A reply made only
of notes counts as not found: Glowfin searches once more with what the notes name.

## Not-found answers

Glowfin would rather say it didn't find the answer than let the model fill it in:

- If retrieval finds no code at all, the answer is "No relevant code found in this repository."
  No LLM call is made.
- If the model says the excerpts don't hold the answer (a reworded marker such as "Not found in
  codebase." counts too), Glowfin looks once more. It searches with the question and the names
  the model suggested, adds the definitions of those names that it hadn't shown (often the
  method of a class whose other parts were shown), and tells the model where the excerpts show
  them and to answer from that code. It asks again if that changed what the model reads or found
  any of the names.
- If the model says "not found" again while every name it asks for is in front of it, what it
  can't find is the question's premise (a cost under load, a reason no comment states), not the
  code. Glowfin tells it so once, as a reply in the same conversation, and it answers from the
  code with a "Not shown:" note. When it asks for anything the excerpts don't show (a GraphQL
  view in a project without one), there is no such reply. If the answer still isn't found, it
  is "Not found in this codebase."

Both come as an error of type `not_found` in the API, never as an answer. The CLI suggests
trying the names the code uses, or a wider search with `--deep`.

## Labels and the grounding score

A citation can point at real lines that still don't say what the sentence says. So after the
answer is complete, a local model checks how well each sentence follows from the lines it cites,
re-read from the file. It combines two signals:

- **Entailment.** `cross-encoder/nli-deberta-v3-small`, a natural-language-inference model,
  reads the cited lines as the premise and the sentence (without its citations) as the
  hypothesis. The sentence takes its best entailment probability over its citations.
- **Identifier evidence.** The share of the code names in the sentence (in backticks,
  snake_case or camelCase) that appear in its cited lines. Inference models are trained on prose
  and often miss support that is obvious in code, while a name missing from the cited lines
  points to a misattributed claim.

A sentence that names identifiers scores the mean of the two; one that names none scores
entailment alone. Each sentence gets a label from its score:

| Score | Label | Web app | CLI |
|---|---|---|---|
| 0.5 or more | `verified` | Verified | counted as verified |
| 0.2 to 0.5 | `weak` | Partly supported | weak |
| below 0.2 | `unsupported` | Not confirmed | not supported |

The thresholds were calibrated on 91 sentences of real answers, each also paired with the lines
another answer cited: 75% of the real pairs score 0.5 or more against 4% of the misattributed
ones, and 92% of the misattributed ones score below 0.2. The check is good at catching a citation
that points at the wrong code. A wrong value in the right place is harder for it, so read the
cited lines of any sentence that matters to you, whatever its label.

The answer's **grounding score** is the mean over its sentences, with a verdict: `high` (0.75 or
more), `medium` (0.5 or more), `low` (0.25 or more) or `none`. It is computed for every answer,
cached answers included, and sent before the answer ends (the `grounding` event in the API).

`grounding_threshold` (0.5 by default) doesn't hide or reject anything: an answer scoring below
it is marked `below_threshold`, and the CLI then warns you to check the cited code before
relying on the answer. Sentences that fail the checks above are already left out, so the score
measures how well the remaining ones are supported.

## The answer cache

The same question, with the same excerpts, earlier turns and model, is answered from a local
cache under `~/.glowfin/cache/` without an LLM call; the CLI then prints "From the cache: no
tokens used." Any change to the code shown, the conversation or the model gives a new answer.
To ask the model again anyway, use **Answer again** in the web app or `"regenerate": true` in
the API.

## Secrets in the code

Code that answers a question can hold real credentials: a committed key, a test fixture with a
live token, a private key. Before excerpts are sent to a hosted LLM, Glowfin replaces them with
`[REDACTED]`:

- keys and tokens in well-known formats (AWS, GitHub, GitLab, Slack, Stripe, Anthropic, OpenAI,
  Groq, Google, Hugging Face, npm, PyPI, SendGrid, JSON Web Tokens), and Slack webhook addresses;
- private key blocks;
- long, random-looking literal values given to names such as `password`, `secret`, `token`,
  `api_key` or `private_key`, in code, JSON, YAML, `.env` files and XML;
- the values of `Bearer` and `Basic` authorization headers, and passwords in addresses such as
  `postgres://user:password@host`.

Ordinary code such as `api_key = settings.OPENAI_API_KEY` is left alone, since masking it would
hide what a question is about. So are short passwords and ones made of plain words, which look
like any other text: don't rely on masking alone for a file full of credentials, and list it in
`.glowfinignore`. Each secret is masked on its own line, so line numbers, and therefore
citations, are unchanged; citations are checked against the files on disk. Masking is on by
default (`redact_secrets`) and never applied with Ollama, which runs on your machine.

## Related pages

- [Reading an answer](/docs/getting-started/first-question/) walks through a real one, its
  labels and its notes.
- [Configuration: `[generation]`](/docs/reference/configuration/#generation) lists
  `max_retries`, `grounding_threshold`, `redact_secrets` and the other answer settings.
- [HTTP API](/docs/reference/http-api/) describes the `grounding`, `citation` and `done` events.
- [Privacy](/docs/concepts/privacy/) covers what is sent to the LLM provider.
- [Limitations](/docs/concepts/limitations/) lists what the checks can't catch.
