Files that `.gitignore` hides are no longer indexed or checked when git refuses to read a repository, for
example a folder mounted in Docker that another user owns. Before, Glowfin read every file there, so local
secrets in ignored files could end up in the index. If that applies to you, run `glowfin index --full` on
the repository to clear them.
