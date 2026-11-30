"""WorkTrace: an MCP server for cross-tool work intelligence."""

from __future__ import annotations

__version__ = "0.1.0"


def main(argv: list[str] | None = None) -> None:
    import argparse
    import json
    from datetime import datetime

    parser = argparse.ArgumentParser(prog="worktrace")
    parser.add_argument("--db", help="DuckDB path (default: $WORKTRACE_DB or data/worktrace.duckdb)")
    parser.add_argument("--tenant", help="Tenant id (default: $WORKTRACE_TENANT or 'demo')")
    sub = parser.add_subparsers(dest="command", required=True)

    seed = sub.add_parser("seed", help="Generate synthetic events with known ground truth")
    seed.add_argument("--domain", choices=["engineering", "support"], default="engineering",
                      help="engineering: Jira + GitHub; support: Zendesk-like helpdesk")
    seed.add_argument("--days", type=int, default=90)
    seed.add_argument("--seed", type=int, default=42)
    seed.add_argument("--end", help="ISO end datetime (UTC); default now")
    seed.add_argument("--reset", action="store_true", help="Delete the existing database first")

    imp = sub.add_parser("import", help="Import events from a source system")
    imp_sub = imp.add_subparsers(dest="source", required=True)
    jira = imp_sub.add_parser("jira", help="Backfill Jira issues and changelogs (REST API v2)")
    jira.add_argument("--base-url", required=True, help="e.g. https://issues.apache.org/jira")
    jira.add_argument("--project", required=True, help="Project key, e.g. KAFKA")
    jira.add_argument("--days", type=int, default=90, help="Import issues updated in the last N days")
    jira.add_argument("--incremental", action="store_true",
                      help="Only fetch issues updated since the last sync (1 day overlap)")

    zd = imp_sub.add_parser("zendesk", help="Backfill Zendesk Support tickets and audits")
    zd.add_argument("--subdomain", required=True, help="e.g. acme for acme.zendesk.com")
    zd.add_argument("--days", type=int, default=90, help="Import tickets changed in the last N days")
    zd.add_argument("--incremental", action="store_true",
                    help="Only fetch tickets changed since the last sync (1 day overlap)")

    serve = sub.add_parser("serve", help="Run the MCP server")
    serve.add_argument("--transport", choices=["stdio", "streamable-http"], default="stdio")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8000)

    args = parser.parse_args(argv)

    from worktrace.config import load_settings

    settings = load_settings(db_path=args.db, tenant_id=args.tenant)

    if args.command == "seed":
        from worktrace.db import connect
        from worktrace.ingest.synthetic import SynthConfig, generate
        from worktrace.ingest.synthetic_support import SupportConfig, generate_support

        if args.reset and settings.db_path.exists():
            settings.db_path.unlink()
        con = connect(settings.db_path)
        end = datetime.fromisoformat(args.end) if args.end else None
        try:
            if args.domain == "support":
                summary = generate_support(
                    con, SupportConfig(days=args.days, seed=args.seed, tenant_id=settings.tenant_id, end=end),
                    settings.pseudonym_key)
            else:
                summary = generate(
                    con, SynthConfig(days=args.days, seed=args.seed, tenant_id=settings.tenant_id, end=end),
                    settings.pseudonym_key)
        finally:
            con.close()
        print(json.dumps({"db": str(settings.db_path), **summary}, indent=2))
        return

    if args.command == "import":
        import sys
        from datetime import timedelta

        from worktrace.db import connect
        from worktrace.ingest.jira import JiraClient, JiraError, import_jira, last_sync

        if settings.using_dev_key:
            print("warning: WORKTRACE_PSEUDONYM_KEY is not set; using the insecure dev key.", file=sys.stderr)
        if args.source == "zendesk":
            from worktrace.ingest.zendesk import SOURCE, ZendeskClient, ZendeskError, import_zendesk

            con = connect(settings.db_path)
            try:
                client = ZendeskClient(args.subdomain)
                since = None
                if args.incremental and (previous := last_sync(con, settings.tenant_id, SOURCE)):
                    since = previous - timedelta(days=1)
                summary = import_zendesk(con, settings.tenant_id, client, settings.pseudonym_key, since=since,
                                         days=args.days, progress=lambda msg: print(f"  {msg}", file=sys.stderr))
                client.close()
            except ZendeskError as exc:
                raise SystemExit(f"import failed: {exc}") from exc
            finally:
                con.close()
            print(json.dumps({"db": str(settings.db_path), "tenant": settings.tenant_id, **summary}, indent=2))
            return

        con = connect(settings.db_path)
        client = JiraClient(args.base_url)
        try:
            since = None
            if args.incremental and (previous := last_sync(con, settings.tenant_id)):
                since = previous - timedelta(days=1)
            summary = import_jira(
                con, settings.tenant_id, client, args.project, settings.pseudonym_key,
                since=since, days=args.days,
                progress=lambda done, total: print(f"  {done}/{total} issues", file=sys.stderr),
            )
        except JiraError as exc:
            raise SystemExit(f"import failed: {exc}") from exc
        finally:
            client.close()
            con.close()
        print(json.dumps({"db": str(settings.db_path), "tenant": settings.tenant_id, **summary}, indent=2))
        return

    from worktrace.server import build_server

    server = build_server(settings)
    if args.transport == "stdio":
        server.run("stdio")
    else:
        server.run("streamable-http", host=args.host, port=args.port)
