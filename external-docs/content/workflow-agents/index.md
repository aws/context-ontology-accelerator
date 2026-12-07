# Workflow Agents

The workflow agents let you drive a deployed Context Ontology Accelerator (COA)
in plain language from an MCP client such as Kiro or Claude Code. You run the
**coa-workflow** server yourself; it exposes one tool, `run_workflow`, and a
supervisor agent turns your request into COA REST calls made with your own
sign-in and your own grants.

| Page | Read it to |
|---|---|
| [Guide](guide.md) | Understand what the agents do, how a request is authorized, and how long runs behave. |
| [Tutorial](tutorial.md) | Build an ontology from an empty namespace, one step at a time. |
| [Cookbook](cookbook.md) | Find what to ask for a task, which role it needs, and a recipe for it. |
| [Tool Reference](reference.md) | Look up a tool, its arguments, what it returns, and every error. |
| [Runbook](runbook.md) | Run the server for yourself or a team, and recover from a change that stopped half way. |

New here? Start the server with the [runbook](runbook.md#run-it-locally), read
[Authorizing changes](guide.md#authorizing-changes), then follow the
[tutorial](tutorial.md).
