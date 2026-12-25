Secrets are masked in more places before code goes to the language model provider: in JSON and
dictionaries, typed constants, `getenv` defaults, XML, `Bearer` and `Basic` headers, passwords in
addresses, and hexadecimal keys. Ordinary code is no longer masked by mistake, such as
`api_key=settings.OPENAI_API_KEY` or everything after a mention of a private key header.
