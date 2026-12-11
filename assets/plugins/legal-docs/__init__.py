"""Hermes registration for the LegalDocs plugin."""

from . import schemas, tools


def register(ctx):
    ctx.register_tool(
        name="docsearch_check",
        toolset="docsearch",
        schema=schemas.DOCSEARCH_CHECK,
        handler=tools.docsearch_check,
        description="Check LegalDocs plugin readiness without exposing secrets",
        emoji="⚖️",
    )
    ctx.register_tool(
        name="docsearch_start_search",
        toolset="docsearch",
        schema=schemas.DOCSEARCH_START_SEARCH,
        handler=tools.docsearch_start_search,
        description="Start an authorized LegalDocs UI search",
        emoji="⚖️",
    )
    ctx.register_tool(
        name="docsearch_start_connection",
        toolset="docsearch",
        schema=schemas.DOCSEARCH_START_CONNECTION,
        handler=tools.docsearch_start_connection,
        description="Verify LegalDocs login and search controls without running a query",
        emoji="⚖️",
    )
    ctx.register_tool(
        name="docsearch_start_collection",
        toolset="docsearch",
        schema=schemas.DOCSEARCH_START_COLLECTION,
        handler=tools.docsearch_start_collection,
        description="Collect selected LegalDocs regulations, court decisions, or articles",
        emoji="⚖️",
    )
    ctx.register_tool(
        name="docsearch_job_status",
        toolset="docsearch",
        schema=schemas.DOCSEARCH_JOB_STATUS,
        handler=tools.docsearch_job_status,
        description="Read LegalDocs background job progress and results",
        emoji="⚖️",
    )
