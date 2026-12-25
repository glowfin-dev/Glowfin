---
title: Choosing a language model
description: Pick the provider and model that write Glowfin's answers, set them up, and know what is sent to them.
sidebar:
  order: 4
---

Glowfin searches the code, checks every answer and runs its own models on your machine. A
language model writes the answer sentences from the code excerpts Glowfin picks, and you choose
which one. The default is Groq's free tier.

## The backends

| Backend | What it is | API key | Example model |
|---|---|---|---|
| `groq` (default) | Groq's hosted open models, with a free tier | `GROQ_API_KEY` | `openai/gpt-oss-120b` (the default) |
| `anthropic` | Anthropic's Claude models | `ANTHROPIC_API_KEY` | `claude-sonnet-5-5` |
| `openai` | OpenAI's models | `OPENAI_API_KEY` | `gpt-5-mini` |
| `openai-compatible` | Any server that speaks the OpenAI chat API: Google Gemini, OpenRouter, LM Studio, vLLM, llama.cpp | `GLOWFIN_LLM_API_KEY`, if the server needs one | depends on the server |
| `ollama` | Models running on your machine with [Ollama](https://ollama.com) | none | `qwen3:8b` |

The example models are the ones the web app's setup suggests. Any model the provider serves
works: set its id as the model. Changing the language model never means indexing again.

## Set the backend and model

```sh
glowfin config set backend anthropic
glowfin config set model claude-sonnet-5-5
glowfin config set-key anthropic
```

- `glowfin config set` checks the value, then saves it to your settings file,
  `~/.glowfin/config.toml`. `backend`, `model` and `endpoint` are short names for
  `generation.llm_backend`, `generation.llm_model` and `generation.base_url`.
- `glowfin config set-key` asks for the key without showing it (a key piped on standard input
  works too) and saves it to `~/.glowfin/credentials.env`, which only you can read. Without a
  backend name, it saves the key for the backend in use.
- `glowfin config show` lists every setting in effect, what sets the ones your file can't
  change, and which API keys are set. `glowfin config unset model` returns to the default.

Set the model whenever you change the backend: the default, `openai/gpt-oss-120b`, is Groq's
name for that model, and other providers name theirs differently.

Then run `glowfin doctor`. It asks the provider for its list of models, which costs no tokens,
and says whether the key works and the model is available. With Ollama, it checks that the
Ollama server is running and has the model.

In the web app, **Settings** has a **Language model** section with the same choices and a field
for the key.

### Environment variables and project files

Settings are read from several places, highest first: environment variables (and a `.env` file
in the current folder), saved API keys, the project's `.glowfin.toml` (in the folder you run
Glowfin from), your own `~/.glowfin/config.toml`, then the defaults. `glowfin config set` warns
you when a higher source sets the same key.

To switch for one shell or container without touching a file, use `GLOWFIN_LLM_BACKEND`,
`GLOWFIN_LLM_MODEL` and `GLOWFIN_LLM_BASE_URL`:

```sh
export GLOWFIN_LLM_BACKEND=anthropic
export GLOWFIN_LLM_MODEL=claude-sonnet-5-5
```

To fix the model for everyone working in a project, put it in the project's `.glowfin.toml`:

```toml
[generation]
llm_backend = "anthropic"
llm_model = "claude-sonnet-5-5"
```

A project can set the server's address (`base_url`) too. Each person has to [allow that
address](/docs/reference/configuration/#addresses-set-by-a-project) once before Glowfin sends
anything to it.

Every setting is listed under [`[generation]`](/docs/reference/configuration/#generation) and
in [Environment variables](/docs/reference/environment/).

:::caution
While `glowfin serve` is running, `glowfin ask` answers through the server, which keeps the
settings it started with (or the ones you change in the web app's Settings). After changing the
model on the command line, restart the server, or add `--local` to answer in the command itself.
:::

## Free options

### Groq (the default)

Create a key at [console.groq.com/keys](https://console.groq.com/keys) and save it:

```sh
glowfin config set-key groq
```

The free tier limits the tokens each model can use per day. `glowfin usage` shows how much of
Groq's free 200,000 tokens a day you have used on each gpt-oss model. When the default model's
quota is used up, answers come from `openai/gpt-oss-20b`, which has a quota of its own (see
[Fallback model](#fallback-model)). [Stay within free-tier limits](/docs/guides/free-tier/)
covers the rest.

### Google Gemini

Gemini's API has a free tier and an OpenAI-compatible endpoint. Create a key at
[aistudio.google.com/apikey](https://aistudio.google.com/apikey), then:

```sh
glowfin config set backend openai-compatible
glowfin config set endpoint https://generativelanguage.googleapis.com/v1beta/openai/
glowfin config set model gemini-3.5-flash-lite
glowfin config set-key openai-compatible
```

The same four settings work for OpenRouter and other hosted services with an OpenAI-compatible
API: their endpoint, their model id and their key.

### On your own machine

The `ollama` backend runs models locally, with no key and no network.
[Run fully offline](/docs/tutorials/offline/) walks through it. LM Studio, vLLM and llama.cpp's
server work through `openai-compatible`: set `endpoint` to the local server's address, for
example `http://localhost:1234/v1`. Local servers need no key.

:::caution
`endpoint` also replaces the Groq and OpenAI endpoints when it is set. When you switch back to
`groq` or `openai`, remove it with `glowfin config unset endpoint`.
:::

## Reasoning effort

Some models reason before they answer, and the reasoning counts as tokens.
`reasoning_effort` (`low`, `medium` or `high`) sets how much they reason. It applies to models
whose names start with `gpt-oss`, `o1`, `o3`, `o4`, `gpt-5` or `gemini-`, on the `groq`,
`openai` and `openai-compatible` backends. Left unset, the provider's default applies.
`anthropic` and `ollama` ignore it.

```sh
glowfin config set generation.reasoning_effort low
```

Reasoning tokens count against the provider's rate limits and within `max_answer_tokens`
(2,048 by default), so lower effort makes answers cheaper and leaves more of that cap for the
answer itself. Drift checks always ask with low effort, whatever this setting says.

## Fallback model

When the provider refuses a request because the model's daily quota is used up, Glowfin sends
the same request once to `fallback_model` and shows a notice such as "The daily limit for
openai/gpt-oss-120b is used up, so this answer comes from openai/gpt-oss-20b."

- On `groq`, the fallback is `openai/gpt-oss-20b` unless you set another. Groq gives each model
  its own quota.
- On `openai` and `openai-compatible` there is none until you set one. Choose a model from the
  same provider with a quota of its own and save it as `generation.fallback_model`.
- `anthropic` and `ollama` don't use it.
- `glowfin config set generation.fallback_model ""` turns it off.

Limits per minute are different: they clear by themselves, and the request is retried after the
wait the provider asks for. When there is no fallback, the answer stops with a message saying
when the daily limit resets and that you can set another model meanwhile.

## What is sent to the provider

For an answer, the request holds:

- Glowfin's instructions, the same for every question, so providers with prompt caching serve
  them from their cache.
- The code excerpts Glowfin picked, each with its file path and line numbers, up to
  `max_context_tokens` (3,000 by default, estimated at 4 characters a token; twice that with
  `--deep`).
- In a conversation, the last two questions and the start of their answers.
- What the project's own terms mean, when the question uses one from its
  [glossary](/docs/guides/glossary/).
- The question.

Nothing else from the repository, the index or your machine is sent. Secrets in the excerpts
(API keys, tokens, private keys) are masked first, for every backend except `ollama`, whose
model runs on your machine (`redact_secrets` in
[`[generation]`](/docs/reference/configuration/#generation), on by default). If
`OLLAMA_BASE_URL` points at another computer, the excerpts reach it unmasked.

Drift checks send documentation statements with the code they are checked against, and tours
send the definitions they stop at, masked in the same way. [Privacy](/docs/concepts/privacy/)
describes everything that stays on your machine.
