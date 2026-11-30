"""repomem: shared, code-anchored repo memory for coding agents.

  repomem serve              MCP stdio server (repo = working directory, or REPOMEM_REPO)
  repomem dashboard [port]   review UI at http://127.0.0.1:8765
  repomem import [repo]      seed memories from AGENTS.md / CLAUDE.md / Copilot / Cursor rules
  repomem export [repo]      write agent rules + memory snapshot into AGENTS.md / CLAUDE.md
"""
import sys


def main(argv=None):
    cmd, *rest = (sys.argv[1:] if argv is None else argv) or ["serve"]
    if cmd == "serve":
        from .server import serve
        serve()
    elif cmd == "dashboard":
        from .dashboard import run
        run(int(rest[0]) if rest else 8765)
    elif cmd in ("import", "export"):
        from .agent_files import export, import_files
        from .store import repo_root
        repo = repo_root(rest[0] if rest else ".")
        if cmd == "import":
            print(f"imported {import_files(repo)} memories")
        else:
            print(f"exported {export(repo)} memories; rules written to AGENTS.md + CLAUDE.md")
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main()
