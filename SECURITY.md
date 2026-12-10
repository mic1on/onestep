# Security Policy

## Supported versions

Only the latest release of each published package is supported. Fixes ship in a
new tagged release rather than as patches to older versions.

| Package | Registry | Latest | Supported |
|---|---|---|---|
| `onestep` (core runtime) | PyPI | 1.16.0 | Yes |
| `onestep-control-plane` | PyPI | 0.2.1 | Yes |
| `onestep-sql` | PyPI | 0.7.2 | Yes |
| `onestep-mysql` | PyPI | 0.7.0 | Yes |
| `onestep-postgres` | PyPI | 0.6.0 | Yes |
| `onestep-mq` | PyPI | 0.2.3 | Yes |
| `onestep-redis` | PyPI | 0.2.3 | Yes |
| `onestep-sqs` | PyPI | 0.2.5 | Yes |
| `onestep-cf-queues` | PyPI | 0.2.1 | Yes |
| `onestep-elasticsearch` | PyPI | 0.1.2 | Yes |
| `onestep-clickhouse` | PyPI | 0.1.1 | Yes |
| `onestep-mongodb` | PyPI | 0.1.3 | Yes |
| `onestep-feishu-bitable` | PyPI | 0.6.2 | Yes |
| `onestep-kafka` | PyPI | 0.1.4 | Yes |
| `@mic1on/onestep-client` | npm | 0.1.1 | Yes |
| Any release older than the above | — | — | No |

### Python versions

The Python packages require **Python 3.11 or newer**. Python 3.9 and 3.10 are no
longer supported and do not receive fixes; a report that only reproduces on
those interpreters will be closed as out of support.

The `@mic1on/onestep-client` npm package requires **Node.js 22.6 or newer**.

## Reporting a vulnerability

Please do not open a public issue, pull request, or discussion for a security
problem.

Use GitHub's private vulnerability reporting on this repository:

1. Go to the [Security tab](https://github.com/mic1on/onestep/security) and
   choose **Report a vulnerability**.
2. Describe the issue and the affected package and version.
3. Include the steps or proof of concept needed to reproduce it.

If the private report form is unavailable, contact the maintainer through the
email address listed on their [GitHub profile](https://github.com/mic1on)
instead of posting publicly.

Please include enough detail to reproduce: the affected package and version, the
deployment shape (worker, control plane, or a connector plugin), the relevant
configuration with secrets removed, and any logs or tracebacks.

## What to expect

- Acknowledgement of the report, usually within a few days.
- An assessment of severity and affected versions, and a coordination plan for
  the fix and disclosure.
- Credit in the release notes if you would like it.

Please give a reasonable window to ship a fix before disclosing the issue
publicly.

## Scope

This project is an async task runtime plus a set of connector plugins, so
reports about the following are in scope:

- Task execution escaping its sandbox or reaching resources the worker
  configuration did not grant.
- SQL, query, or filter construction in a connector that lets attacker-controlled
  input change the meaning of a statement rather than be treated as data.
- Credential or secret handling that leaks values into logs, error messages,
  task payloads, or the control plane's stored state.
- Authentication or authorization gaps in the control plane API or its WebSocket
  channel that let a client act beyond its own executions.
- Path traversal, unsafe deserialization, or template/YAML handling that lets a
  task definition execute code it was not meant to.
- Vulnerabilities in the build or release pipeline that could affect a published
  artifact on PyPI, npm, or GHCR.

Out of scope:

- Reports that require an already-compromised host, an attacker with write
  access to the repository, or a deliberately misconfigured deployment that
  grants broader credentials than the documentation describes.
- Denial of service from a task definition the operator wrote themselves.
- Issues that only reproduce on Python 3.9 or 3.10 (see supported versions).

Issues in third-party dependencies should be reported upstream as well; tell us
if this project needs to react to them.
