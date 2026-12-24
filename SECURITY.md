# Security

## Reporting a problem

Please do not open a public issue for a security problem. Use **Report a
vulnerability** under this repository's
[Security tab](https://github.com/gahingwoo/ezy_speech_translate/security),
which only the maintainer can read. Say which version, how EzySpeech is
installed, and how to see the problem.

Fixes go into the newest release; older ones are not patched. `sudo ezyspeech
update` installs it.

## What is checked

On every change, and every Monday: known vulnerabilities in the dependencies
(pip-audit), static analysis (Bandit, CodeQL) and committed secrets
(gitleaks). Every install made in the tests is also used as somebody who is
not signed in, who must be refused.
