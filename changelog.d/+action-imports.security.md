The GitHub Actions no longer import Python files from the repository they check. Before, a file such as
`json.py` in its root ran inside the Action, with the job's token and LLM key.
