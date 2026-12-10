# Security policy

## Supported versions

pcb-router is before 1.0. Only the latest release gets fixes.

## Reporting a vulnerability

Please report security issues privately through GitHub: on the repository page, open the **Security** tab and choose
**Report a vulnerability**. Don't open a public issue for it.

Include what you ran (command or MCP tool call), the version (`pcb-router --version`) and, if you can, a small board or
config that shows the problem. We aim to answer within a week.

pcb-router reads and writes local KiCad files and runs KiCad's own tools. It never writes over your board: results go
to the config's out folder, and the board-change and `sync` commands refuse to write over their input or a project
KiCad has open. Reports about files written outside those places, or about commands run with input from a board or
config file, are especially welcome.
