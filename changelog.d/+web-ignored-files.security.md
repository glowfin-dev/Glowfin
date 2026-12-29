The web app's API no longer returns files that `.gitignore` or `.glowfinignore` hides, such as a local
`.env` with real keys. Before, any program on your computer could read them through `glowfin serve`.
