# Dalus API examples

Working examples for the [Dalus](https://dalus.io) public API (v1, alpha).

| Example | What it shows |
|---|---|
| [live-parameters](live-parameters) | Read parameters from your Dalus model where your code runs, with unit checks, so a change in Dalus reaches the next run without a copy in the repository |
| [live-checks](live-checks) | Run engineering checks declared in a JSON file against the live values of your Dalus model in CI, with a table in the log, a job summary and a JUnit test report |
| [parameter-sync](parameter-sync) | Check in CI that parameters in your code match the variables in your Dalus model, and write the repository's values into Dalus, refusing any write planned on an outdated read |

[![live-parameters demo](live-parameters/docs/demo.gif)](live-parameters)

[![live-checks demo](live-checks/docs/demo.gif)](live-checks)

[![parameter-sync demo](parameter-sync/docs/demo.gif)](parameter-sync)

[live-checks](live-checks) carries an [`AGENTS.md`](live-checks/AGENTS.md) for coding agents: copy the folder into
your repository and an agent can add checks and explain failures the same way CI runs them.

The API reference for your instance is at `<your Dalus origin>/api/v1/docs`, for example
`https://app.dalus.io/api/v1/docs`.

Licensed under the [MIT License](LICENSE).
